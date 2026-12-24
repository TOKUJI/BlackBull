"""Raw bytes to BlackBull's real server over loopback, and the bytes it answers."""
from __future__ import annotations

import asyncio
import pathlib
import socket
import ssl
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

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

    async def response(self, *, head: bool = False) -> Response:
        """Read one HTTP/1.1 response; interim 1xx responses are skipped."""
        while True:
            status_line, _, block = (await self.recv_until()).partition(b'\r\n')
            status = int(status_line.split(b' ', 2)[1])
            resp = Response(status, _fields(block))
            if status >= 200 or status == 101:
                break
        if head or status in (101, 204, 304):
            return resp
        if resp.header(b'transfer-encoding') == b'chunked':
            body = bytearray()
            while size := int((await self.recv_until(b'\r\n')).split(b';')[0], 16):
                body += (await self.recv_exactly(size + 2))[:-2]
            trailer = bytearray()
            while (line := await self.recv_until(b'\r\n')) != b'\r\n':
                trailer += line
            resp.body, resp.trailers = bytes(body), _fields(bytes(trailer))
        elif (length := resp.header(b'content-length')) is not None:
            resp.body = await self.recv_exactly(int(length))
        else:
            resp.body = await self.recv_all()
        return resp

    async def aclose(self) -> None:
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except ConnectionError:
            pass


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
                   listener: int = 0, tls: bool | None = None) -> Wire:
        """*listener* indexes ``raw_sockets``; *tls* overrides the ``served`` default for it."""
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
            streams = await asyncio.open_connection(host, sock.getsockname()[1], ssl=ctx)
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
        w = await server.wire()
        out = []
        for raw in requests:
            await w.send(raw)
            out.append(await w.response(head=raw.startswith(b'HEAD ')))
        return out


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
