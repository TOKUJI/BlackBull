"""The server's certificate, and the one it asks of clients, on every port that uses it.

The certificates come from the commands in docs/deployment/tls.md.
"""
import asyncio
import logging
import re
import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from blackbull import BlackBull, Listener, Tcp
from blackbull.mqtt import MQTTExtension
from blackbull.server import Server
from tests.harness import running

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


def _client(certificate=None):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.set_alpn_protocols(['http/1.1'])
    if certificate is not None:
        ctx.load_cert_chain(certificate / 'client.pem', certificate / 'client.key')
    return ctx


async def _connect(served, port, client=None, session=None):
    """A connection *port* has answered on, or ``None`` if it refused the client."""
    server = served.server
    number = server.port if port == 'https' else server.protocol_ports[port]
    try:
        wire = await served.lazy_wire(port=number, tls=client or _client(), session=session)
        await wire.send(_ASK[port])
        assert await wire.readexactly(len(_ANSWER[port])) == _ANSWER[port]
    except (ssl.SSLError, ConnectionError, asyncio.IncompleteReadError):
        return None
    assert port == 'https' or wire.tls.selected_alpn_protocol() is None
    return wire


async def _ask(served, port, client=None):
    """The certificate *port* shows, or ``None`` if it refuses the client."""
    wire = await _connect(served, port, client)
    return wire and ssl.DER_cert_to_PEM_cert(wire.tls.getpeercert(True))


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
    async with running(server) as served:
        assert await _ask(served, port) is None
        assert await _ask(served, port, _client(other)) is None
        assert await _ask(served, port, _client(ours)) == _certificate(ours)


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
    async with running(server) as served:
        if when == 'while running':
            assert await _ask(served, 'raw') == _certificate(ours)
            replace()
        assert {await _ask(served, port) for port in _ASK} == {_certificate(other)}


@pytest.mark.parametrize('version', [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3],
                         ids=['TLSv1.2', 'TLSv1.3'])
@pytest.mark.parametrize('context', ['built', 'given'])
async def test_a_client_from_before_mtls_needs_a_certificate_too(pki, version, context):
    ours, _ = pki
    server = Server(_app(), **_files(ours)) if context == 'built' else Server(
        _app(), ssl_context=_context(ours))
    before, certified = _client(), _client(ours)
    for ctx in before, certified:
        ctx.minimum_version = ctx.maximum_version = version

    async with running(server) as served:
        earlier = await _connect(served, 'https', before)
        server.configure_mtls(str(ours / 'ca.pem'))
        assert await _connect(served, 'https', before, earlier.tls.session) is None
        assert served.lazy_wires[-1].tls.session_reused
        first = await _connect(served, 'https', certified)
        again = await _connect(served, 'https', certified, first.tls.session)
        assert again.tls.session_reused


async def test_a_context_chosen_by_name_does_not_ask_for_what_the_handshake_did_not(pki):
    ours, _ = pki
    context, chosen = _context(ours), _context(ours)
    chosen.load_verify_locations(ours / 'ca.pem')
    chosen.verify_mode = ssl.CERT_REQUIRED

    def choose(ssl_object, name, _context):
        ssl_object.context = chosen
    context.sni_callback = choose
    server = Server(_app(), ssl_context=context)
    async with running(server) as served:
        assert await _ask(served, 'https') == _certificate(ours)


async def test_a_raw_port_cannot_lose_its_tls(pki):
    server = Server(_app(), **_files(pki[0]))
    server.open_socket()
    with pytest.raises(RuntimeError, match='requires TLS'):
        server.ssl_context = None
    server.ssl_context = server.ssl_context
    async with running(server) as served:
        assert {await _ask(served, port) for port in _ASK} == {_certificate(pki[0])}


async def test_a_cleartext_port_stays_cleartext(pki):
    app = BlackBull()

    @app.raw_handler('clear', port=0)
    async def clear(reader, writer, ctx):
        await reader.read(1024)
        await writer.write(b'pong')

    server = Server(app)
    server.open_socket()
    server.ssl_context = _context(pki[0])
    async with running(server) as served:
        wire = await served.lazy_wire(port=server.protocol_ports['clear'], tls=False)
        await wire.send(b'ping')
        assert await wire.readexactly(4) == b'pong'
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
    async with running(server) as served:
        await _ask(served, 'https')
        await _ask(served, 'https', _client(other))
    refused = [r.getMessage() for r in caplog.records if 'client certificate' in r.getMessage()]
    assert len(refused) == 2 and all('127.0.0.1' in line for line in refused)
    assert 'did not return a certificate' in refused[0] and 'verify failed' in refused[1]
