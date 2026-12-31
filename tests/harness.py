"""Raw bytes to BlackBull's real server over loopback, and the bytes it answers."""
from __future__ import annotations

import asyncio
import pathlib
import socket
import ssl
import struct
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from hpack import Decoder, Encoder

from blackbull import ASGIApp, BlackBull
from blackbull.server import Server
from blackbull.server.connection_protocol import ConnectionProtocol
from blackbull.server.listener import Listener, Tcp

TIMEOUT = 5.0
_HERE = pathlib.Path(__file__).parent


@dataclass
class Response:
    status: int
    headers: list[tuple[bytes, bytes]]
    body: bytes = b''
    trailers: list[tuple[bytes, bytes]] = field(default_factory=list)
    whole: bool = True

    def header(self, name: bytes) -> bytes | None:
        """The first value of *name* (lowercase), or None."""
        return next((v for n, v in self.headers if n == name), None)

    def all(self, name: bytes) -> list[bytes]:
        return [v for n, v in self.headers if n == name]


def _fields(block: bytes) -> list[tuple[bytes, bytes]]:
    out = []
    for line in block.split(b'\r\n'):
        if line:
            name, _, value = line.partition(b':')
            out.append((name.lower(), value.strip(b' \t')))
    return out


async def read_h2_frame(reader: asyncio.StreamReader | LazyWire) -> tuple[int, int, int, bytes]:
    async with asyncio.timeout(TIMEOUT):
        head = await reader.readexactly(9)
        payload = await reader.readexactly(int.from_bytes(head[:3], 'big'))
    return head[3], head[4], int.from_bytes(head[5:], 'big') & 0x7fffffff, payload


class Wire:
    """One client connection: send anything, read what comes back."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader = reader
        self.writer = writer

    async def send(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    def half_close(self) -> None:
        self.writer.write_eof()

    async def recv_until(self, sep: bytes = b'\r\n\r\n') -> bytes:
        return await asyncio.wait_for(self.reader.readuntil(sep), TIMEOUT)

    async def recv_exactly(self, n: int) -> bytes:
        return await asyncio.wait_for(self.reader.readexactly(n), TIMEOUT)

    async def recv_all(self) -> bytes:
        """Everything until the server closes."""
        return await asyncio.wait_for(self.reader.read(), TIMEOUT)

    async def recv_paced(self, rate: int, *, buffer: int = 131072) -> int:
        """Read at *rate* bytes a second until the server closes; the number read.

        *buffer* bounds what the kernel takes ahead of the reader.
        """
        self.writer.get_extra_info('socket').setsockopt(
            socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        clock = asyncio.get_running_loop().time
        got, start = 0, clock()
        while chunk := await asyncio.wait_for(self.reader.read(1 << 16), TIMEOUT):
            got += len(chunk)
            await asyncio.sleep(max(0, got / rate - (clock() - start)))
        return got

    def was_reset(self) -> bool:
        """True if the server reset the connection, even after its FIN was
        read: the reader stops reading at EOF, so a later reset raises nothing."""
        sock = self.writer.get_extra_info('socket')
        return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0

    async def closed(self) -> bool:
        """True once the server has closed (EOF or reset), without data first."""
        try:
            return await asyncio.wait_for(self.reader.read(1), TIMEOUT) == b''
        except ConnectionError:
            return True

    async def response(self, *, head: bool = False, cut: bool = False) -> Response:
        """Read one HTTP/1.1 response; interim 1xx responses are skipped.  With *cut*,
        one that the server ended early is returned as far as it came, not ``whole``."""
        resp = Response(0, [])
        try:
            await self._read(resp, head)
        except asyncio.IncompleteReadError:
            if not cut:
                raise
            resp.whole = False
        return resp

    async def _read(self, resp: Response, head: bool) -> None:
        while resp.status < 200 and resp.status != 101:
            status_line, _, block = (await self.recv_until()).partition(b'\r\n')
            resp.status, resp.headers = int(status_line.split(b' ', 2)[1]), _fields(block)
        if head or resp.status in (101, 204, 304):
            return
        if resp.header(b'transfer-encoding') == b'chunked':
            while size := int((await self.recv_until(b'\r\n')).split(b';')[0], 16):
                resp.body += (await self.recv_exactly(size + 2))[:-2]
            trailer = bytearray()
            while (line := await self.recv_until(b'\r\n')) != b'\r\n':
                trailer += line
            resp.trailers = _fields(bytes(trailer))
        elif (length := resp.header(b'content-length')) is not None:
            resp.body = await self.recv_exactly(int(length))
        else:
            resp.body = await self.recv_all()

    def reset(self) -> None:
        """Leave with a RST."""
        self.writer.get_extra_info('socket').setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
        self.writer.transport.abort()

    async def aclose(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except ConnectionError:
            pass


class WebSocketWire:
    """A client's WebSocket over HTTP/1.1, or over stream 1 of an HTTP/2 connection."""

    H2_FIELDS = [(':method', 'CONNECT'), (':protocol', 'websocket'), (':scheme', 'http'),
                 (':path', '/ws'), (':authority', 'a'), ('sec-websocket-version', '13')]

    def __init__(self, wire: Wire, http2: bool) -> None:
        self.wire = wire
        self.http2 = http2
        self._buf = bytearray()
        self._ended = False
        self.head: list[tuple[str, str]] = []       # of the handshake's answer

    async def ask(self, path: str, fields: dict[str, str] | None = None) -> None:
        """Send the handshake, and do not wait for its answer."""
        fields = fields or {}
        if not self.http2:
            return await self.wire.send(
                f'GET {path} HTTP/1.1\r\nHost: a\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n'
                .encode() + b''.join(f'{k}: {v}\r\n'.encode() for k, v in fields.items()) + b'\r\n')
        block = Encoder().encode({**dict(self.H2_FIELDS), ':path': path, **fields})
        await self.wire.send(b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n' + self.h2_frame(4, 0, 0)
                             + self.h2_frame(1, 4, 1, block))

    async def open(self, path: str, fields: dict[str, str] | None = None) -> int:
        """Ask for the WebSocket; the status of the answer."""
        await self.ask(path, fields)
        return await self.answered()

    async def answered(self) -> int:
        if not self.http2:
            response = await self.wire.response(head=True)
            self.head = [(k.decode(), v.decode()) for k, v in response.headers]
            return response.status
        while True:
            kind, _, stream, payload = await read_h2_frame(self.wire.reader)
            if kind == 1 and stream == 1:
                self.head = Decoder().decode(payload)
                return int(dict(self.head)[':status'])

    @staticmethod
    def h2_frame(kind: int, flags: int, stream: int, payload: bytes = b'') -> bytes:
        return (len(payload).to_bytes(3, 'big') + bytes((kind, flags))
                + stream.to_bytes(4, 'big') + payload)

    async def send(self, opcode: int, payload: bytes = b'', *,
                   cut: slice = slice(None)) -> None:
        """One masked frame, or the part *cut* of it; *opcode* may carry RSV bits."""
        size = len(payload)
        length = (bytes((0x80 | size,)) if size < 126 else b'\xfe' + size.to_bytes(2, 'big')
                  if size < 65536 else b'\xff' + size.to_bytes(8, 'big'))
        data = (bytes((0x80 | opcode,)) + length + bytes(4) + payload)[cut]
        if not self.http2:
            return await self.wire.send(data)
        await self.wire.send(b''.join(self.h2_frame(0, 0, 1, data[at:at + 16384])
                                      for at in range(0, len(data), 16384)))

    async def allow(self, octets: int) -> None:
        """Let the server send so much more on HTTP/2 before it needs credit."""
        credit = octets.to_bytes(4, 'big')
        await self.wire.send(self.h2_frame(8, 0, 0, credit) + self.h2_frame(8, 0, 1, credit))

    async def _fill(self, n: int) -> bool:
        while len(self._buf) < n:
            if self._ended:
                return False
            if not self.http2:
                chunk = await asyncio.wait_for(self.wire.reader.read(65536), TIMEOUT)
                self._ended = not chunk
                self._buf += chunk
                continue
            kind, flags, stream, payload = await read_h2_frame(self.wire.reader)
            if stream == 1 and kind == 0:
                self._buf += payload
                self._ended = bool(flags & 1)
                if payload:
                    await self.allow(len(payload))
            elif stream == 1 and kind == 3:
                self._ended = True
            elif kind == 6 and not flags & 1:
                await self.wire.send(self.h2_frame(6, 1, 0, payload))
        return True

    async def recv(self, *, complete: bool = False) -> tuple[int, bytes] | None:
        """The next frame's opcode and payload; ``None`` once the server ended the session."""
        if not await self._fill(2):
            return None
        assert not self._buf[1] & 0x80
        if complete:
            assert self._buf[0] & 0xf0 == 0x80
        extended = {126: 2, 127: 8}.get(self._buf[1], 0)
        await self._fill(2 + extended)
        size = int.from_bytes(self._buf[2:2 + extended], 'big') if extended else self._buf[1]
        end = 2 + extended + size
        if not await self._fill(end):
            return None
        opcode, payload = self._buf[0] & 0x0F, bytes(self._buf[2 + extended:end])
        del self._buf[:end]
        return opcode, payload

    async def leave(self, how: str) -> None:
        """``close`` sends CLOSE 1000, ``eof`` closes the socket, ``reset`` resets
        it, and ``rst_stream`` resets the stream."""
        if how == 'close':
            await self.send(8, (1000).to_bytes(2, 'big'))
        elif how == 'rst_stream':
            await self.wire.send(self.h2_frame(3, 0, 1, (8).to_bytes(4, 'big')))
        else:
            if how == 'reset':
                self.wire.reset()
            await self.wire.aclose()


class LazyWire:
    """A client that takes from the kernel only what is asked for.

    asyncio's streams read ahead, and over TLS stop writing once the server's
    close_notify has come.
    """

    def __init__(self, sock: socket.socket, tls: ssl.SSLContext | None,
                 session: ssl.SSLSession | None = None):
        self._sock = sock
        self._incoming, self._outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = tls and tls.wrap_bio(self._incoming, self._outgoing, session=session)

    async def connect(self, address) -> None:
        async with asyncio.timeout(TIMEOUT):
            await asyncio.get_running_loop().sock_connect(self._sock, address)
            while self.tls is not None:
                try:
                    self.tls.do_handshake()
                    return await self._flush()
                except ssl.SSLWantReadError:
                    await self._flush()
                    if not await self._fill(65536):
                        self._incoming.write_eof()

    async def _flush(self) -> None:
        await asyncio.get_running_loop().sock_sendall(self._sock, self._outgoing.read())

    async def _fill(self, n: int) -> bool:
        data = await asyncio.get_running_loop().sock_recv(self._sock, n)
        self._incoming.write(data)
        return bool(data)

    async def send(self, data: bytes) -> None:
        async with asyncio.timeout(TIMEOUT):
            if self.tls is None:
                await asyncio.get_running_loop().sock_sendall(self._sock, data)
            else:
                self.tls.write(data)
                await self._flush()

    async def recv(self, n: int = 65536) -> bytes:
        """Up to *n* octets, or ``b''`` once the server has ended its side."""
        async with asyncio.timeout(TIMEOUT):
            if self.tls is None:
                return await asyncio.get_running_loop().sock_recv(self._sock, n)
            while True:
                try:
                    return self.tls.read(n)
                except ssl.SSLWantReadError:
                    if not await self._fill(n):
                        return b''
                except ssl.SSLZeroReturnError:
                    return b''

    async def readexactly(self, n: int) -> bytes:
        got = b''
        while len(got) < n:
            if not (data := await self.recv(n - len(got))):
                raise asyncio.IncompleteReadError(got, n)
            got += data
        return got

    async def recv_all(self, *, rate: float = float('inf'), until: float = float('inf')) -> bytes:
        """Everything until the server closes, or *until* octets, at *rate* octets a second."""
        clock = asyncio.get_running_loop().time
        got, start = bytearray(), clock()
        while len(got) < until and (data := await self.recv(16384)):
            got += data
            await asyncio.sleep(max(0, len(got) / rate - (clock() - start)))
        return bytes(got)

    async def closed(self) -> bool:
        """True once the server has closed (EOF or reset), without data first."""
        try:
            return await self.recv(1) == b''
        except ConnectionError:
            return True

    async def close_notify(self) -> None:
        try:
            self.tls.unwrap()
        except ssl.SSLWantReadError:
            await self._flush()

    def half_close(self) -> None:
        self._sock.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self._sock.close()


def _http_only(app):
    async def wrapped(conn, receive, send):
        if not (isinstance(conn, dict) and conn.get('type') == 'lifespan'):
            await app(conn, receive, send)
    return wrapped


class Served:
    """A running server; ``wire()`` opens a raw connection to it."""

    def __init__(self, server: Server, tls: bool):
        self.server = server
        self.tls = tls
        self.wires: list[Wire] = []
        self.lazy_wires: list[LazyWire] = []

    async def wire(self, *, alpn: list[str] | None = None,
                   host: str = '127.0.0.1',
                   local_path: str | bytes | None = None,
                   listener: int = 0, port: int | None = None, tls: bool | None = None) -> Wire:
        """*listener* indexes ``raw_sockets``, or *port* names another; *tls* overrides
        the ``served`` default for it."""
        ctx = self._client_tls(alpn, tls)
        sock = self.server.raw_sockets[listener]
        if sock.family == socket.AF_UNIX:
            address = sock.getsockname()
            if isinstance(address, bytes) or local_path is not None:
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                client.setblocking(False)
                try:
                    if local_path is not None:
                        client.bind(local_path)
                    await asyncio.get_running_loop().sock_connect(client, address)
                    streams = await asyncio.open_unix_connection(sock=client, ssl=ctx)
                except BaseException:
                    client.close()
                    raise
            else:
                streams = await asyncio.open_unix_connection(address, ssl=ctx)
        else:
            streams = await asyncio.open_connection(host, port or sock.getsockname()[1], ssl=ctx)
        w = Wire(*streams)
        self.wires.append(w)
        return w

    async def lazy_wire(self, *, alpn: list[str] | None = None, rcvbuf: int | None = None,
                        port: int | None = None, tls: bool | ssl.SSLContext | None = None,
                        session: ssl.SSLSession | None = None) -> LazyWire:
        """[`wire`][] for a client that reads late, or resumes *session*; *rcvbuf*
        bounds what its kernel takes."""
        sock = socket.socket()
        sock.setblocking(False)
        if rcvbuf is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        w = LazyWire(sock, self._client_tls(alpn, tls), session)
        self.lazy_wires.append(w)
        await w.connect(('127.0.0.1', port or self.server.port))
        return w

    async def websocket(self, path: str = '/ws', *, http2: bool = False,
                        fields: dict[str, str] | None = None) -> WebSocketWire:
        """An accepted WebSocket; over HTTP/2 the server needs BB_H2_ENABLE_WEBSOCKET."""
        ws = WebSocketWire(await self.wire(), http2)
        assert await ws.open(path, fields) == (200 if http2 else 101)
        return ws

    def _client_tls(self, alpn: list[str] | None,
                    tls: bool | ssl.SSLContext | None) -> ssl.SSLContext | None:
        if isinstance(tls, ssl.SSLContext):
            return tls
        if not (self.tls if tls is None else tls):
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        ctx.set_alpn_protocols(alpn or ['http/1.1'])
        return ctx


@asynccontextmanager
async def served(app, *, tls: bool = False, **server_kwargs):
    """Serve *app* through ``Server.run`` on a loopback port for the block.

    A plain ASGI callable never sees the lifespan scope.
    """
    if not isinstance(app, (BlackBull, ASGIApp)):
        app = _http_only(app)
    ctx = None
    if tls:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.set_alpn_protocols(['h2', 'http/1.1'])
        ctx.load_cert_chain(_HERE / 'cert.pem', _HERE / 'key.pem')
    server_kwargs.setdefault('listeners', [Listener(Tcp(0, '127.0.0.1'), tls=ctx)])
    async with running(Server(app, **server_kwargs), tls=tls) as s:
        yield s


@asynccontextmanager
async def running(server: Server, *, tls: bool = False):
    """Run *server* for the block."""
    server.open_socket()
    task = asyncio.create_task(server.run())
    s = Served(server, tls)
    try:
        yield s
    finally:
        for w in s.wires:
            await w.aclose()
        for lw in s.lazy_wires:
            lw.close()
        await server.stop(drain_timeout=TIMEOUT)
        await task


async def exchange(app, *requests: bytes, **server_kwargs) -> list[Response]:
    """Send each request on one connection and read one response for each."""
    async with served(app, **server_kwargs) as server:
        return await _ask(await server.wire(), requests)


async def _ask(wire: Wire, requests) -> list[Response]:
    out = []
    for raw in requests:
        await wire.send(raw)
        out.append(await wire.response(head=raw.startswith(b'HEAD ')))
    return out


def get(port: int, path: str) -> tuple[int, bytes] | None:
    """The status and body a server in another process, on *port*, answers; ``None``
    without an answer in a second."""
    async def ask():
        wire = Wire(*await asyncio.open_connection('127.0.0.1', port))
        try:
            return await _ask(wire, [f'GET {path} HTTP/1.1\r\nhost: a\r\n\r\n'.encode()])
        finally:
            await wire.aclose()

    try:
        [response] = asyncio.run(asyncio.wait_for(ask(), 1))
    except (OSError, EOFError):
        return None
    return response.status, response.body


class Program:
    """A server in a process of its own, for the block: *command* run in *cwd*."""

    def __init__(self, command: list[str], port: int, cwd: pathlib.Path, env: dict[str, str]):
        self.port = port
        self._log = cwd / 'program.log'
        with open(self._log, 'w') as log:
            self.process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                            stdout=log, stderr=subprocess.STDOUT)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        self.process.terminate()
        try:
            self.process.wait(3 * TIMEOUT)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(TIMEOUT)
            raise

    @property
    def log(self) -> str:
        return self._log.read_text()

    def get(self, path: str) -> tuple[int, bytes] | None:
        return get(self.port, path)

    def until(self, reached, seconds: float = 20):
        """Wait for *reached()* to be true, and return it."""
        deadline = time.monotonic() + seconds
        while not (got := reached()):
            assert time.monotonic() < deadline, self.log[-3000:]
            time.sleep(0.05)
        return got


@asynccontextmanager
async def peer(handler, *, ssl: ssl.SSLContext | None = None):
    """A loopback origin whose every connection runs *handler(reader, writer)*.

    Yields the port.  The block ends once each handler has seen its client go.
    """
    async def serve(reader, writer):
        try:
            await handler(reader, writer)
        finally:
            # Server.wait_closed waits for every connection (3.12+).
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(serve, '127.0.0.1', 0, ssl=ssl)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await asyncio.wait_for(server.wait_closed(), TIMEOUT)


def feed(proto: ConnectionProtocol, data: bytes) -> None:
    """Deliver *data* the way a transport does."""
    while data:
        buf = proto.get_buffer(len(data))
        n = min(len(buf), len(data))
        buf[:n] = data[:n]
        proto.buffer_updated(n)
        data = data[n:]


def fed(*chunks: bytes, eof: bool = True) -> ConnectionProtocol:
    """A connection with no socket, already holding *chunks*; its ``.reader`` is the production reader."""
    proto = ConnectionProtocol()
    for chunk in chunks:
        feed(proto, chunk)
    if eof:
        proto.eof_received()
    return proto


class _OnDemand(ConnectionProtocol):
    def __init__(self, script, pause) -> None:
        super().__init__()
        self.script, self.pause = iter(script), pause

    async def wait_for_arrival(self) -> None:
        step = next(self.script, None)
        if step is None:
            self.eof_received()
            return
        await self.pause(step[0])
        feed(self, step[1])


def paced(script, pause=asyncio.sleep):
    """A production reader whose peer sends the next ``(gap, data)`` of the
    *script* iterable each time the reader waits, after ``await pause(gap)``;
    EOF once it is exhausted."""
    return _OnDemand(script, pause).reader


def free_port() -> int:
    """A loopback TCP port for a child process to bind.

    It is left in TIME_WAIT: the kernel's own search for a port (``bind`` to 0,
    a client's ``connect``) skips it, so no parallel test is handed it, while a
    listener setting SO_REUSEADDR, as every BlackBull listener does, takes it.
    """
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.create_connection(('127.0.0.1', port)):
            # The accepted side closes first, so the TIME_WAIT is on *port*.
            listener.accept()[0].close()
    return port
