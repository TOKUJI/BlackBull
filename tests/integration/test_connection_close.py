"""The end of a connection: what was written arrives, and the seat is freed.

Each test runs on the selector loop and on uvloop.
"""
import asyncio
import contextlib
import logging
import socket
import ssl
import struct
import time
from pathlib import Path

import pytest

from blackbull import BlackBull, Response, StreamingResponse
from blackbull.env import reset_settings_cache
from blackbull.utils import Scheme
from tests.harness import served

pytestmark = pytest.mark.integration


def _runners():
    yield pytest.param(asyncio.run, id='asyncio')
    try:
        import uvloop
    except ImportError:
        yield pytest.param(None, id='uvloop', marks=pytest.mark.skip('uvloop missing'))
    else:
        yield pytest.param(uvloop.run, id='uvloop')


LOOPS = pytest.mark.parametrize('run', list(_runners()))


@pytest.fixture
def write_timeout(monkeypatch):
    def set_to(seconds):
        monkeypatch.setenv('BB_WRITE_TIMEOUT', str(seconds))
        reset_settings_cache()
    yield set_to
    reset_settings_cache()


class Peer:
    """A client that decides when it reads and how it leaves."""

    def __init__(self, sock):
        self.sock, self.session = sock, None

    @classmethod
    async def connect(cls, server, *, tls=False, alpn='http/1.1', rcvbuf=None, port=None):
        loop = asyncio.get_running_loop()
        sock = socket.socket()
        sock.setblocking(False)
        if rcvbuf:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        await loop.sock_connect(sock, ('127.0.0.1', port or server.port))
        peer = cls(sock)
        if tls:
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            context.set_alpn_protocols([alpn])
            peer.incoming, peer.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
            peer.session = context.wrap_bio(peer.incoming, peer.outgoing)
            while True:
                with contextlib.suppress(ssl.SSLWantReadError):
                    peer.session.do_handshake()
                    await peer.flush()
                    break
                await peer.flush()
                peer.incoming.write(await loop.sock_recv(sock, 65536))
        return peer

    async def flush(self):
        if data := self.outgoing.read():
            await asyncio.get_running_loop().sock_sendall(self.sock, data)

    async def send(self, data):
        if self.session is None:
            await asyncio.get_running_loop().sock_sendall(self.sock, data)
        else:
            self.session.write(data)
            await self.flush()

    async def recv(self, n=65536):
        """Up to *n* octets, or ``b''`` once the server ended the stream."""
        loop = asyncio.get_running_loop()
        if self.session is None:
            return await loop.sock_recv(self.sock, n)
        while True:
            try:
                return self.session.read(n)
            except ssl.SSLWantReadError:
                if not (data := await loop.sock_recv(self.sock, n)):
                    return b''
                self.incoming.write(data)
            except ssl.SSLZeroReturnError:
                return b''

    async def recv_all(self, rate=None, until=float('inf')):
        """Everything until the end or *until* octets, at *rate* octets a second."""
        got, start = 0, time.monotonic()
        tail = b''
        while got < until and (data := await self.recv(65536 if rate is None else 16384)):
            got += len(data)
            tail = (tail + data)[-256:]
            if rate and (ahead := got / rate - (time.monotonic() - start)) > 0:
                await asyncio.sleep(ahead)
        return got, tail

    async def leave(self, how):
        if 'notify' in how:
            with contextlib.suppress(ssl.SSLWantReadError):
                self.session.unwrap()
            await self.flush()
        if 'FIN' in how:
            self.sock.shutdown(socket.SHUT_WR)

    def close(self):
        self.sock.close()


async def _freed(server, within):
    """Seconds until the server holds no connection, or ``None``."""
    start = time.monotonic()
    while server.held_connections:
        if time.monotonic() - start > within:
            return None
        await asyncio.sleep(0.02)
    return time.monotonic() - start


@contextlib.contextmanager
def _log():
    """The messages of ``blackbull`` loggers at WARNING and above."""
    lines, logger, handler = [], logging.getLogger('blackbull'), logging.Handler(logging.WARNING)
    handler.emit = lambda record: lines.append(record.getMessage())
    logger.addHandler(handler)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)


BIG = 20_000_000


def _frame(kind, flags, stream, payload=b''):
    return (len(payload).to_bytes(3, 'big') + bytes((kind, flags))
            + stream.to_bytes(4, 'big') + payload)


ASK_H1 = b'GET /big HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n'
#: Windows of 2^31-1, so that only TCP stops the server; then GET /big.
ASK_H2 = (b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
          + _frame(4, 0, 0, struct.pack('>HI', 4, 2**31 - 1))
          + _frame(8, 0, 0, struct.pack('>I', 2**31 - 1 - 65535))
          + _frame(1, 5, 1, b'\x82\x87\x04\x04/big\x41\x01x'))
ASK_WS = (b'GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
          b'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n')


def _app():
    app = BlackBull()

    @app.route(path='/big')
    async def big():
        return bytes(BIG)

    @app.route(path='/ok')
    async def ok():
        return 'ok'

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        await send({'type': 'websocket.send', 'bytes': bytes(BIG)})

    return app


# -- a peer that stops reading (BLA-939) ----------------------------------------------

async def _stopped_readers(server, tls):
    """One peer per protocol and way of leaving, none of which reads."""
    async def one(alpn, request, how):
        peer = await Peer.connect(server, tls=tls, alpn=alpn, rcvbuf=4096)
        await peer.send(request)
        await asyncio.sleep(0.1)
        await peer.leave(how)
        return peer
    ways = ['', 'FIN', *(['notify', 'notify, FIN'] if tls else [])]
    return await asyncio.gather(*[
        one(alpn, request, how) for how in ways
        for alpn, request in (('http/1.1', ASK_H1), ('h2', ASK_H2), ('http/1.1', ASK_WS))])


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_peer_that_stops_reading_loses_its_seat(run, tls, write_timeout):
    write_timeout(0.5)

    async def main():
        async with served(_app(), tls=tls, max_connections=10) as s:
            peers = await _stopped_readers(s.server, tls)
            assert s.server.held_connections == len(peers)
            freed = await _freed(s.server, 5)
            for peer in peers:
                peer.close()
            return freed

    assert run(main()) is not None


@LOOPS
def test_stop_cuts_a_tls_peer_that_stopped_reading(run, write_timeout):
    write_timeout(1)

    async def main():
        async with served(_app(), tls=True) as s:
            peers = await _stopped_readers(s.server, True)
            await asyncio.sleep(1.5)            # the write has timed out; closing has not
            assert s.server.held_connections
            await s.server.stop(drain_timeout=0.6)
            assert not s.server.held_connections
            for peer in peers:
                peer.close()

    run(main())


# -- a peer that reads slowly (BLA-874) ------------------------------------------------

def _streaming_app(size):
    app = BlackBull()

    async def parts():
        for _ in range(size // 65536):
            yield bytes(65536)

    @app.route(path='/s')
    async def stream():
        return StreamingResponse(parts(), headers=[(b'content-length', b'%d' % size)])

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        async for part in parts():
            await send({'type': 'websocket.send', 'bytes': part})
        await send({'type': 'websocket.close', 'code': 4000})

    return app


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
@pytest.mark.parametrize('ask', [b'GET /%d HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n', ASK_WS],
                         ids=['http', 'websocket'])
def test_a_slow_reader_gets_the_end(run, tls, ask, write_timeout, monkeypatch):
    """The body is a little more than the kernel takes, so closing waits for the
    kernel to have room again, which takes longer than BB_WRITE_TIMEOUT."""
    monkeypatch.setenv('BB_SOCKET_SNDBUF', '200000')     # the same for both peers
    write_timeout(0.5)
    app, piece, sent = BlackBull(), bytes(8192), []

    async def pieces(count):
        at = len(sent)
        sent.append(0)
        for _ in range(count):
            yield piece
            sent[at] += 1

    @app.route(path='/{count:int}')
    async def http(count: int):
        return StreamingResponse(pieces(count))

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        async for part in pieces(sent[0] - 3 if sent else 10_000):
            await send({'type': 'websocket.send', 'bytes': part})
        await send({'type': 'websocket.close', 'code': 4000})

    async def main():
        async with served(app, tls=tls) as s:
            stopped = await Peer.connect(s.server, tls=tls, rcvbuf=16384)
            await stopped.send(ask.replace(b'%d', b'10000'))
            await asyncio.sleep(0.3)
            count = sent[0] - 3
            slow = await Peer.connect(s.server, tls=tls, rcvbuf=16384)
            await slow.send(ask.replace(b'%d', b'%d' % count))
            got, tail = await slow.recv_all(rate=170_000)
            stopped.close()
            slow.close()
            return got > count * len(piece), tail

    whole, tail = run(main())
    assert whole and tail.endswith(b'\x88\x02\x0f\xa0' if ask is ASK_WS else b'0\r\n\r\n')


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_reader_below_the_floor_is_cut_and_logged(run, tls, write_timeout):
    write_timeout(0.4)

    async def main():
        with _log() as lines:
            async with served(_streaming_app(96 * 65536), tls=tls) as s:
                peer = await Peer.connect(s.server, tls=tls, rcvbuf=4096)
                await peer.send(b'GET /s HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n')
                await peer.recv_all(rate=20_000, until=40_000)
                freed = await _freed(s.server, 5)
                peer.close()
        return freed, [line for line in lines if 'unsent' in line]

    freed, lines = run(main())
    assert freed is not None and len(lines) == 1


# -- a peer that is still sending (BLA-899, 921, 928) ----------------------------------

@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
@pytest.mark.parametrize('request_head', [
    b'GET / HTTP/1.1\r\nHost: x\r\nCookie: ' + b'a' * 90_000 + b'\r\n\r\n',
    b'POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 90000\r\nTransfer-Encoding: chunked\r\n\r\n'
    + b'a' * 90_000], ids=['oversized', 'two framings'])
def test_a_refused_request_still_arriving_gets_its_answer(run, tls, request_head):
    async def main():
        async with served(_app(), tls=tls) as s:
            peer = await Peer.connect(s.server, tls=tls)
            for start in range(0, len(request_head), 9_000):
                await peer.send(request_head[start:start + 9_000])
                await asyncio.sleep(0.004)
            got = await peer.recv()
            peer.close()
            return got[:12]

    assert run(main()) in (b'HTTP/1.1 431', b'HTTP/1.1 400')


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
@pytest.mark.parametrize('chunked', [False, True], ids=['length', 'chunked'])
@pytest.mark.parametrize('size', [100, 1_000_000])
def test_a_client_that_uploads_before_it_reads_gets_the_answer(run, tls, chunked, size):
    app = BlackBull()

    @app.route(path='/up', methods=['POST'])
    async def up():
        return Response(bytes(size), status=401)

    async def main():
        async with served(app, tls=tls) as s:
            peer = await Peer.connect(s.server, tls=tls, rcvbuf=65536)
            await peer.send(b'POST /up HTTP/1.1\r\nHost: x\r\n' + (
                b'Transfer-Encoding: chunked\r\n\r\n' if chunked else b'Content-Length: 3000000\r\n\r\n'))
            for sent in range(30):
                if sent == 15:
                    await asyncio.sleep(0.8)    # a link that has to retransmit
                await peer.send((b'186a0\r\n%b\r\n' if chunked else b'%b') % bytes(100_000))
                await asyncio.sleep(0.02)
            if chunked:
                await peer.send(b'0\r\n\r\n')
            got, _ = await peer.recv_all(until=size)
            peer.close()
            return got

    assert run(main()) > size


@LOOPS
def test_an_announced_close_does_not_wait_for_the_upload(run):
    app = BlackBull()

    @app.route(path='/up', methods=['POST'])
    async def up():
        return Response(b'no', status=401)

    async def main():
        async with served(app) as s:
            peer = await Peer.connect(s.server)
            await peer.send(b'POST /up HTTP/1.1\r\nHost: x\r\nContent-Length: 300000\r\n\r\nhalf')
            start = time.monotonic()
            _, tail = await peer.recv_all()
            peer.close()
            return time.monotonic() - start, tail

    took, answer = run(main())
    assert took < 1 and b'connection: close' in answer.lower() and answer.endswith(b'no')


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_websocket_closed_while_the_client_sends_delivers_its_end(run, tls):
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(conn, receive, send):
        await receive()
        await send({'type': 'websocket.accept'})
        await receive()
        await send({'type': 'websocket.send', 'text': 'bye'})
        await send({'type': 'websocket.close', 'code': 4000})

    async def main():
        async with served(app, tls=tls) as s:
            peer = await Peer.connect(s.server, tls=tls)
            await peer.send(ASK_WS)
            while b'\r\n\r\n' not in (head := await peer.recv()):
                pass
            frame = b'\x82\xfe\x0f\xa0' + bytes(4) + bytes(4000)
            for _ in range(100):                # a client that is not reading yet
                await peer.send(frame)
                await asyncio.sleep(0.004)
            got = head.partition(b'\r\n\r\n')[2]
            while data := await peer.recv():
                got += data
            await peer.leave('FIN')
            assert await _freed(s.server, 1) is not None
            peer.close()
            return got

    assert run(main()) == b'\x81\x03bye\x88\x02\x0f\xa0'


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_client_that_pipelines_into_the_end_gets_every_answer(run, tls):
    app, answered, tenth = BlackBull(), [], asyncio.Event()

    @app.route(path='/')
    async def index():
        answered.append(1)
        if len(answered) == 10:
            tenth.set()
            await asyncio.sleep(0.02)           # stop() begins before this answer
        return 'answer'

    async def main():
        async with served(app, tls=tls) as s:
            async def stop():
                await tenth.wait()
                await s.server.stop(drain_timeout=4.0)

            stopping = asyncio.ensure_future(stop())
            peer = await Peer.connect(s.server, tls=tls)
            for _ in range(40):                 # a client that is not reading yet
                await peer.send(b'GET / HTTP/1.1\r\nHost: x\r\n\r\n')
                await asyncio.sleep(0.004)
            got = b''
            while data := await peer.recv():
                got += data
            peer.close()
            await stopping
            return got.count(b'answer')

    assert run(main()) == len(answered) == 10


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_raw_handler_that_ends_first_delivers_its_end(run, tls):
    app = BlackBull()

    @app.raw_handler('bye', port=0, tls=tls)
    async def bye(reader, writer, ctx):
        await reader.read(1024)
        await writer.write(b'bye')

    async def main():
        tests = Path(__file__).parent.parent
        async with served(app, certfile=tests / 'cert.pem', keyfile=tests / 'key.pem') as s:
            peer = await Peer.connect(s.server, tls=tls, port=s.server.protocol_ports['bye'])
            for _ in range(20):
                await peer.send(bytes(1000))
                await asyncio.sleep(0.004)
            got, tail = await peer.recv_all()
            peer.close()
            return tail

    assert run(main()) == b'bye'


@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_a_peer_that_never_stops_sending_is_cut(run, tls, monkeypatch):
    from blackbull.server import closing
    monkeypatch.setattr(closing, 'LINGER_S', 0.5)

    async def main():
        async with served(_app(), tls=tls) as s:
            peer = await Peer.connect(s.server, tls=tls)
            await peer.send(b'POST /ok HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n')

            async def flood():
                while True:
                    await peer.send(b'2710\r\n' + bytes(10_000) + b'\r\n')
                    await asyncio.sleep(0.001)

            sending = asyncio.ensure_future(flood())
            freed = await _freed(s.server, 5)
            sending.cancel()
            await asyncio.wait({sending})
            peer.close()
            return freed

    assert run(main()) is not None


# -- stop() (BLA-927) -------------------------------------------------------------------

@LOOPS
@pytest.mark.parametrize('tls', [False, True], ids=['cleartext', 'tls'])
def test_stop_does_not_wait_for_an_idle_client(run, tls):
    async def main():
        with _log() as lines:
            async with served(_app(), tls=tls) as s:
                peer = await Peer.connect(s.server, tls=tls)
                await peer.send(b'GET /ok HTTP/1.1\r\nHost: x\r\n\r\n')
                assert b'200' in await peer.recv()
                start = time.monotonic()
                await s.server.stop(drain_timeout=4.0)
                took = time.monotonic() - start
                peer.close()
        return took, lines

    took, lines = run(main())
    assert took < 1 and lines == []


@LOOPS
def test_stop_waits_for_the_response_a_tls_client_is_still_reading(run):
    size = 16 * 65536

    async def main():
        async with served(_streaming_app(size), tls=True) as s:
            peer = await Peer.connect(s.server, tls=True, rcvbuf=65536)
            await peer.send(b'GET /s HTTP/1.1\r\nHost: x\r\n\r\n')
            reading = asyncio.ensure_future(peer.recv_all(rate=700_000))
            await asyncio.sleep(0.2)
            await s.server.stop(drain_timeout=6.0)
            got, _ = await reading
            peer.close()
            return got

    assert run(main()) > size
