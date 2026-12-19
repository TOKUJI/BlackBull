"""``BearerAuth`` admits only requests whose bearer JWT verifies against the issuer."""
import asyncio
import base64
import json
import pathlib
import threading
import time

import pytest

pytest.importorskip('cryptography')
from cryptography.hazmat.primitives import hashes, hmac
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from blackbull import BlackBull, Connection, WebSocket
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.grpc import GrpcServiceRegistry, GrpcStatus
from blackbull.middleware import BearerAuth
from blackbull.middleware import bearer as bearer_module
from blackbull.server import ASGIServer
from blackbull.testing import HandshakeError, NativeTestServer, TestClient
from blackbull.testing.grpc import GrpcTestServer
from blackbull.utils import Scheme

pytestmark = pytest.mark.integration

_CERT = pathlib.Path(__file__).parent.parent / 'cert.pem'
_KEY = pathlib.Path(__file__).parent.parent / 'key.pem'
AUDIENCE = 'client-123'

RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
ROTATED_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
WEAK_KEY = rsa.generate_private_key(public_exponent=65537, key_size=1024)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def _int(n: int, size: int) -> str:
    return _b64(n.to_bytes(size, 'big'))


def _rsa_jwk(key, kid):
    n = key.public_key().public_numbers()
    return {'kty': 'RSA', 'kid': kid, 'use': 'sig', 'alg': 'RS256',
            'n': _int(n.n, key.key_size // 8), 'e': _int(n.e, 3)}


def _ec_jwk(key, kid):
    n = key.public_key().public_numbers()
    return {'kty': 'EC', 'kid': kid, 'crv': 'P-256', 'x': _int(n.x, 32), 'y': _int(n.y, 32)}


def _sign(input_: bytes, alg: str, key) -> bytes:
    if alg == 'RS256':
        return key.sign(input_, padding.PKCS1v15(), hashes.SHA256())
    if alg == 'ES256':
        r, s = decode_dss_signature(key.sign(input_, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, 'big') + s.to_bytes(32, 'big')
    if alg == 'HS256':
        mac = hmac.HMAC(key, hashes.SHA256())
        mac.update(input_)
        return mac.finalize()
    return b''


def _token(issuer, *, alg='RS256', kid='rsa', key=RSA_KEY, header=None, **claims) -> str:
    now = int(time.time())
    body = {'iss': issuer, 'aud': AUDIENCE, 'sub': 'alice', 'exp': now + 300, **claims}
    body = {k: v for k, v in body.items() if v is not None}
    head = {'alg': alg, 'kid': kid, 'typ': 'JWT', **(header or {})}
    input_ = f'{_b64(json.dumps(head).encode())}.{_b64(json.dumps(body).encode())}'.encode()
    return f'{input_.decode()}.{_b64(_sign(input_, alg, key))}'


class Issuer:
    """An OIDC issuer stub over TLS: discovery document plus a JWKS it can rotate."""

    def __init__(self):
        self.keys = [_rsa_jwk(RSA_KEY, 'rsa'), _ec_jwk(EC_KEY, 'ec')]
        self.jwks_hits = 0
        self.issuer_claim = None
        app = BlackBull()

        @app.route(path='/.well-known/openid-configuration')
        async def discovery():
            return {'issuer': self.issuer_claim or self.url, 'jwks_uri': f'{self.url}/keys'}

        @app.route(path='/keys')
        async def keys():
            self.jwks_hits += 1
            return {'keys': self.keys}

        self._server = ASGIServer(app, certfile=str(_CERT), keyfile=str(_KEY))

    def __enter__(self):
        # In-process, so a test can rotate keys and count fetches.
        self._server.open_socket(0)
        self._loop = asyncio.new_event_loop()
        self._task = self._loop.create_task(self._server.run())
        self._thread = threading.Thread(
            target=lambda: self._loop.run_until_complete(asyncio.wait([self._task])), daemon=True)
        self._thread.start()
        self._server.wait_for_port(timeout=10.0)
        self.url = f'https://localhost:{self._server.port}'
        return self

    def __exit__(self, *exc):
        self._loop.call_soon_threadsafe(self._task.cancel)
        self._thread.join(timeout=5)
        self._loop.close()


@pytest.fixture
def issuer(monkeypatch):
    monkeypatch.setenv('SSL_CERT_FILE', str(_CERT))
    with Issuer() as running:
        yield running


def _protected(issuer_url, **kwargs) -> tuple[BlackBull, list]:
    app = BlackBull()
    seen = []
    app.use(BearerAuth(issuer=issuer_url, audience=AUDIENCE, **kwargs))

    @app.route(path='/me')
    async def me(conn: Connection):
        seen.append(conn.state['claims'])
        return conn.state['claims']['sub']

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws_route(ws: WebSocket):
        await ws.accept()
        await ws.close()

    return app, seen


async def _get(app, client_cls, authorization=None):
    headers = [(b'authorization', authorization.encode())] if authorization else []
    async with NativeTestServer(app) as server, client_cls('127.0.0.1', server.port) as client:
        return await client.request('GET', '/me', headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client], ids=['h1', 'h2'])
@pytest.mark.parametrize('alg,kid,key', [('RS256', 'rsa', RSA_KEY), ('ES256', 'ec', EC_KEY)],
                         ids=['RS256', 'ES256'])
async def test_a_valid_token_reaches_the_handler_with_its_claims(issuer, client_cls, alg, kid, key):
    app, seen = _protected(issuer.url)
    response = await _get(app, client_cls, 'Bearer ' + _token(issuer.url, alg=alg, kid=kid, key=key))
    assert (response.status, response.body) == (200, b'alice')
    assert seen[0]['aud'] == AUDIENCE


@pytest.mark.asyncio
@pytest.mark.parametrize('claims', [
    pytest.param({'aud': ['other', AUDIENCE]}, id='audience-in-list'),
    pytest.param({'aud': None, 'client_id': AUDIENCE, 'token_use': 'access'}, id='cognito-access-token'),
])
async def test_accepted_audience_shapes(issuer, claims):
    app, _ = _protected(issuer.url)
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(issuer.url, **claims))
    assert response.status == 200


def _refusals(url):
    now = int(time.time())
    good = _token(url)
    head, _, sig = good.split('.')
    tampered = _b64(json.dumps({'iss': url, 'aud': AUDIENCE, 'sub': 'mallory', 'exp': now + 300}).encode())
    rsa_public_pem = RSA_KEY.public_key().public_numbers().n.to_bytes(256, 'big')
    return [
        pytest.param(None, 'Bearer', id='missing'),
        pytest.param('Basic YWxpY2U6c2VjcmV0', 'Bearer', id='other-scheme'),
        pytest.param('Bearer not-a-jwt', 'Bearer error="invalid_token"', id='malformed'),
        pytest.param(f'Bearer {head}.{tampered}.{sig}', 'Bearer error="invalid_token"', id='tampered'),
        pytest.param('Bearer ' + _token(url, alg='none'), 'Bearer error="invalid_token"', id='alg-none'),
        pytest.param('Bearer ' + _token(url, alg='HS256', key=rsa_public_pem),
                     'Bearer error="invalid_token"', id='hs256-key-confusion'),
        pytest.param('Bearer ' + _token(url, alg='ES256', kid='rsa', key=EC_KEY),
                     'Bearer error="invalid_token"', id='alg-does-not-match-key'),
        pytest.param('Bearer ' + _token(url, kid='unknown'), 'Bearer error="invalid_token"', id='unknown-kid'),
        pytest.param('Bearer ' + _token(url, header={'crit': ['exp']}),
                     'Bearer error="invalid_token"', id='crit-header'),
        pytest.param('Bearer ' + _token(url, exp=now - 1), 'Bearer error="invalid_token"', id='expired'),
        pytest.param('Bearer ' + _token(url, exp=None), 'Bearer error="invalid_token"', id='no-exp'),
        pytest.param('Bearer ' + _token(url, exp=float('nan')), 'Bearer error="invalid_token"', id='exp-nan'),
        pytest.param('Bearer ' + _token(url, nbf=float('nan')), 'Bearer error="invalid_token"', id='nbf-nan'),
        pytest.param('Bearer ' + _token(url, nbf=now + 300), 'Bearer error="invalid_token"', id='not-yet-valid'),
        pytest.param('Bearer ' + _token(url, iss='https://evil.example'),
                     'Bearer error="invalid_token"', id='other-issuer'),
        pytest.param('Bearer ' + _token(url, aud='other'), 'Bearer error="invalid_token"', id='other-audience'),
        pytest.param('Bearer ' + _token(url, aud=['other']), 'Bearer error="invalid_token"',
                     id='audience-not-in-list'),
        pytest.param('Bearer ' + _token(url, aud=None, client_id='other'), 'Bearer error="invalid_token"',
                     id='other-client-id'),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client], ids=['h1', 'h2'])
async def test_every_unverifiable_request_is_refused_with_401(issuer, client_cls):
    app, seen = _protected(issuer.url)
    async with NativeTestServer(app) as server, client_cls('127.0.0.1', server.port) as client:
        for case in _refusals(issuer.url):
            authorization, challenge = case.values
            headers = [(b'authorization', authorization.encode())] if authorization else []
            response = await client.request('GET', '/me', headers=headers)
            assert response.status == 401, case.id
            assert response.headers.get(b'www-authenticate') == challenge.encode(), case.id
    assert seen == []


@pytest.mark.asyncio
async def test_two_authorization_fields_are_refused(issuer):
    app, seen = _protected(issuer.url)
    token = ('Bearer ' + _token(issuer.url)).encode()
    async with NativeTestServer(app) as server, HTTP1Client('127.0.0.1', server.port) as client:
        response = await client.request('GET', '/me', headers=[(b'authorization', token)] * 2)
    assert response.status == 401
    assert seen == []


def test_websocket_handshake_without_a_token_is_refused(issuer):
    app, _ = _protected(issuer.url)
    with TestClient(app) as client, pytest.raises(HandshakeError, match='HTTP 401'), \
            client.websocket_connect('/ws'):
        pass


@pytest.mark.asyncio
async def test_grpc_calls_are_refused_as_unauthenticated(issuer):
    app, _ = _protected(issuer.url)
    registry = GrpcServiceRegistry()

    async def hello(request, context):
        return b'hi'

    registry.add_method('/demo.Greeter/SayHello', hello)
    app.enable_grpc(registry)
    async with GrpcTestServer(app) as grpc:
        refused = await grpc.unary('/demo.Greeter/SayHello')
        admitted = await grpc.unary('/demo.Greeter/SayHello',
                                    metadata=[('authorization', 'Bearer ' + _token(issuer.url))])
    assert refused.status == GrpcStatus.UNAUTHENTICATED
    assert (admitted.status, admitted.message) == (GrpcStatus.OK, b'hi')


@pytest.mark.asyncio
async def test_concurrent_first_requests_share_one_key_fetch(issuer):
    app, seen = _protected(issuer.url)
    authorization = [(b'authorization', ('Bearer ' + _token(issuer.url)).encode())]
    async with NativeTestServer(app) as server, HTTP2Client('127.0.0.1', server.port) as client:
        responses = await asyncio.gather(*(client.request('GET', '/me', headers=authorization)
                                           for _ in range(8)))
    assert [r.status for r in responses] == [200] * 8
    assert issuer.jwks_hits == 1


@pytest.mark.asyncio
async def test_a_rotated_key_is_fetched_but_unknown_kids_do_not_flood_the_issuer(issuer, monkeypatch):
    app, _ = _protected(issuer.url)
    clock = [1000.0]
    monkeypatch.setattr(bearer_module, '_monotonic', lambda: clock[0])
    async with NativeTestServer(app) as server, HTTP1Client('127.0.0.1', server.port) as client:
        async def status(token):
            return (await client.request('GET', '/me', headers=[(b'authorization', f'Bearer {token}'.encode())])).status

        assert await status(_token(issuer.url)) == 200
        for i in range(5):
            assert await status(_token(issuer.url, kid=f'forged-{i}')) == 401
        assert issuer.jwks_hits == 1

        issuer.keys.append(_rsa_jwk(ROTATED_KEY, 'rotated'))
        clock[0] += 60
        assert await status(_token(issuer.url, kid='rotated', key=ROTATED_KEY)) == 200
        assert issuer.jwks_hits == 2


@pytest.mark.asyncio
async def test_a_malformed_key_does_not_spoil_the_rest_of_the_set(issuer):
    issuer.keys.insert(0, {'kty': 'RSA', 'kid': 'broken', 'n': 123, 'e': 'AQAB'})
    app, _ = _protected(issuer.url)
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(issuer.url))
    assert response.status == 200


@pytest.mark.asyncio
async def test_a_key_below_2048_bits_is_not_trusted(issuer):
    issuer.keys.append(_rsa_jwk(WEAK_KEY, 'weak'))
    app, seen = _protected(issuer.url)
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(issuer.url, kid='weak', key=WEAK_KEY))
    assert response.status == 401
    assert seen == []


@pytest.mark.asyncio
async def test_an_explicit_jwks_url_skips_discovery(issuer):
    app, _ = _protected(issuer.url, jwks_url=f'{issuer.url}/keys')
    issuer.issuer_claim = 'https://not-this-issuer.example'
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(issuer.url))
    assert response.status == 200


@pytest.mark.asyncio
async def test_a_discovery_document_for_another_issuer_is_unavailable(issuer):
    app, seen = _protected(issuer.url)
    issuer.issuer_claim = 'https://not-this-issuer.example'
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(issuer.url))
    assert response.status == 503
    assert seen == []


@pytest.mark.asyncio
async def test_an_unreachable_issuer_is_unavailable(monkeypatch):
    monkeypatch.setenv('SSL_CERT_FILE', str(_CERT))
    url = 'https://localhost:9'
    app, seen = _protected(url)
    response = await _get(app, HTTP1Client, 'Bearer ' + _token(url))
    assert response.status == 503
    assert seen == []


@pytest.mark.parametrize('kwargs', [
    pytest.param({'issuer': 'http://issuer.example'}, id='http-issuer'),
    pytest.param({'issuer': 'https://issuer.example', 'jwks_url': 'http://issuer.example/keys'},
                 id='http-jwks-url'),
])
def test_plain_http_endpoints_are_refused(kwargs):
    with pytest.raises(ValueError, match='https'):
        BearerAuth(audience=AUDIENCE, **kwargs)
