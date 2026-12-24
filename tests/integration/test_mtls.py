"""The server's certificate, and the one it asks of clients, on every port that uses it.

The certificates come from the commands in docs/deployment/tls.md.
"""
import asyncio
import logging
import re
import shutil
import socket
import ssl
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from blackbull import BlackBull, Listener, Tcp
from blackbull.mqtt import MQTTExtension
from blackbull.server import Server

pytestmark = [
    pytest.mark.asyncio, pytest.mark.integration,
    pytest.mark.skipif(shutil.which('openssl') is None, reason='needs the openssl command'),
]

_GUIDE = Path(__file__).parents[2] / 'docs/deployment/tls.md'
_ASK = {
    'https': b'GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n',
    'raw': b'ping',
    'mqtt': b'\x10\x0e\x00\x04MQTT\x05\x02\x00\x3c\x00\x00\x01c',
}
_ANSWER = {'https': b'HTTP/1.1 200', 'raw': b'pong', 'mqtt': b'\x20'}


@pytest.fixture(scope='module')
def pki(tmp_path_factory):
    """Two directories, each with a CA and what it signed."""
    recipe = re.search(r'### Generating a test CA.*?```bash\n(.*?)```',
                       _GUIDE.read_text(), re.S)[1].replace('rsa:4096', 'rsa:2048')
    dirs = [tmp_path_factory.mktemp(name) for name in ('ours', 'other')]
    for d in dirs:
        subprocess.run(['sh', '-e'], input=recipe, cwd=d, text=True, check=True,
                       capture_output=True, timeout=30)
    return dirs


def _app():
    app = BlackBull()

    @app.route(path='/')
    async def index():
        return 'ok'

    @app.raw_handler('raw', port=0, tls=True)
    async def raw(reader, writer, ctx):
        await reader.read(1024)
        await writer.write(b'pong')

    @app.raw_handler('clear', port=0)
    async def clear(reader, writer, ctx):
        await reader.read(1024)
        await writer.write(b'pong')

    app.add_extension(MQTTExtension(port=0, tls=True))
    return app


def _files(d):
    return {'certfile': str(d / 'cert.pem'), 'keyfile': str(d / 'key.pem')}


def _context(d):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*_files(d).values())
    return ctx


@asynccontextmanager
async def _running(server):
    server.open_socket()
    task = asyncio.create_task(server.run())
    try:
        yield
    finally:
        await server.stop(drain_timeout=1.0)
        await task


def _client(certificate=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.set_alpn_protocols(['http/1.1'])
    if certificate is not None:
        ctx.load_cert_chain(certificate / 'client.pem', certificate / 'client.key')
    return ctx


async def _ask(server, port, *, client=None, tls=True):
    """The certificate *port* shows, or ``None`` if it refuses the client."""
    def ask():
        ctx = _client(client)
        number = server.port if port == 'https' else server.protocol_ports[port]
        with socket.create_connection(('127.0.0.1', number), timeout=5) as sock:
            try:
                if not tls:
                    sock.sendall(b'ping')
                    return sock.recv(1024)
                with ctx.wrap_socket(sock) as wrapped:
                    wrapped.sendall(_ASK[port])
                    if not (answer := wrapped.recv(1024)):
                        return None
                    assert answer.startswith(_ANSWER[port])
                    assert port == 'https' or wrapped.selected_alpn_protocol() is None
                    return ssl.DER_cert_to_PEM_cert(wrapped.getpeercert(True))
            except (ssl.SSLError, ConnectionError):
                return None
    return await asyncio.to_thread(ask)


def _certificate(d):
    pem = (d / 'cert.pem').read_text()
    return pem[pem.index('-----BEGIN'):]


@pytest.mark.parametrize('port', _ASK)
@pytest.mark.parametrize('when', ['before binding', 'after binding', 'before a new certificate',
                                  'before a new context'])
async def test_every_port_asks_for_the_client_certificate(pki, port, when):
    ours, other = pki
    server = Server(_app(), **_files(ours))
    if when != 'before binding':
        server.open_socket()
    server.configure_mtls(str(ours / 'ca.pem'))
    if when == 'before a new certificate':
        server.make_ssl_context()
    if when == 'before a new context':
        server.ssl_context = _context(ours)
    async with _running(server):
        assert await _ask(server, port) is None
        assert await _ask(server, port, client=other) is None
        assert await _ask(server, port, client=ours) == _certificate(ours)


@pytest.mark.parametrize('change', ['files', 'context'])
@pytest.mark.parametrize('when', ['before binding', 'after binding', 'while running'])
async def test_every_port_shows_the_new_certificate(pki, change, when):
    ours, other = pki
    server = Server(_app(), **_files(ours))

    def replace():
        if change == 'files':
            server.certfile, server.keyfile = _files(other).values()
            server.make_ssl_context()
        else:
            server.ssl_context = _context(other)

    if when == 'after binding':
        server.open_socket()
    if when != 'while running':
        replace()
    async with _running(server):
        if when == 'while running':
            assert await _ask(server, 'raw') == _certificate(ours)
            replace()
        assert {await _ask(server, port) for port in _ASK} == {_certificate(other)}


@pytest.mark.parametrize('version', [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
@pytest.mark.parametrize('context', ['built', 'given'])
async def test_a_client_from_before_mtls_needs_a_certificate_too(pki, version, context):
    ours, _ = pki
    server = Server(_app(), **_files(ours)) if context == 'built' else Server(
        _app(), ssl_context=_context(ours))
    before, certified = _client(), _client(ours)
    for ctx in before, certified:
        ctx.minimum_version = ctx.maximum_version = version

    def ask(ctx, session=None):
        with socket.create_connection(('127.0.0.1', server.port), timeout=5) as sock:
            try:
                with ctx.wrap_socket(sock, session=session) as wrapped:
                    wrapped.sendall(_ASK['https'])
                    return wrapped.recv(12), wrapped.session
            except (ssl.SSLError, ConnectionError):
                return b'', None

    async with _running(server):
        answer, session = await asyncio.to_thread(ask, before)
        assert answer == _ANSWER['https']
        server.configure_mtls(str(ours / 'ca.pem'))
        answer, _ = await asyncio.to_thread(ask, before, session)
        assert answer == b''
        answer, session = await asyncio.to_thread(ask, certified)
        assert answer == _ANSWER['https']
        answer, _ = await asyncio.to_thread(ask, certified, session)
        assert answer == _ANSWER['https']


async def test_a_context_chosen_by_name_does_not_ask_for_what_the_handshake_did_not(pki):
    ours, _ = pki
    context, chosen = _context(ours), _context(ours)
    chosen.load_verify_locations(ours / 'ca.pem')
    chosen.verify_mode = ssl.CERT_REQUIRED

    def choose(ssl_object, name, _context):
        ssl_object.context = chosen
    context.sni_callback = choose
    server = Server(_app(), ssl_context=context)
    async with _running(server):
        assert await _ask(server, 'https') == _certificate(ours)


async def test_a_raw_port_cannot_lose_its_tls(pki):
    server = Server(_app(), **_files(pki[0]))
    server.open_socket()
    with pytest.raises(RuntimeError, match='requires TLS'):
        server.ssl_context = None
    server.ssl_context = server.ssl_context
    async with _running(server):
        assert {await _ask(server, port) for port in _ASK} == {_certificate(pki[0])}


async def test_a_cleartext_port_stays_cleartext(pki):
    app = BlackBull()

    @app.raw_handler('clear', port=0)
    async def clear(reader, writer, ctx):
        await reader.read(1024)
        await writer.write(b'pong')

    server = Server(app)
    server.open_socket()
    server.ssl_context = _context(pki[0])
    async with _running(server):
        assert await _ask(server, 'clear', tls=False) == b'pong'
        assert server.bound_listeners[0][0].tls is server.ssl_context


async def test_a_stated_listener_keeps_what_it_states(pki):
    server = Server(BlackBull(), listeners=[Listener(Tcp(0))])
    server.open_socket()
    server.ssl_context = _context(pki[0])
    try:
        assert server.bound_listeners[0][0].tls is None
    finally:
        server.close_socket()


async def test_a_refused_client_certificate_is_logged(pki, caplog):
    ours, other = pki
    caplog.set_level(logging.INFO, logger='blackbull')
    server = Server(_app(), **_files(ours))
    server.configure_mtls(str(ours / 'ca.pem'))
    async with _running(server):
        await _ask(server, 'https')
        await _ask(server, 'https', client=other)
    refused = [r.getMessage() for r in caplog.records if 'client certificate' in r.getMessage()]
    assert len(refused) == 2 and all('127.0.0.1' in line for line in refused)
    assert 'did not return a certificate' in refused[0] and 'verify failed' in refused[1]
