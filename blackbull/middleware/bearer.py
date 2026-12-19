"""Bearer JWT verification against an OIDC issuer's JWKS (RFC 7519, RFC 6750)."""
import asyncio
import base64
import binascii
import json
import logging
import math
import ssl
import time
from urllib.parse import urlsplit

from ..response import Response
from .utils import as_middleware

logger = logging.getLogger(__name__)

_monotonic = time.monotonic
#: Seconds a fetched key set is trusted before the next request refetches it.
_KEYS_TTL = 3600.0
#: Minimum seconds between fetch attempts, so unknown kids cannot flood the issuer.
_FETCH_INTERVAL = 30.0
_FETCH_TIMEOUT = 10.0
_B64URL = b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'


class _Invalid(Exception):
    pass


class _Unavailable(Exception):
    pass


def _https(url: str, what: str) -> str:
    if urlsplit(url).scheme != 'https':
        raise ValueError(f'BearerAuth: {what} must be an https URL, got {url!r}')
    return url


def _b64(segment: object) -> bytes:
    if not isinstance(segment, str):
        raise _Invalid('not base64url')
    data = segment.encode('ascii', 'replace')
    if data.translate(None, _B64URL) or len(data) % 4 == 1:
        raise _Invalid('not base64url')
    try:
        return base64.urlsafe_b64decode(data + b'=' * (-len(data) % 4))
    except binascii.Error as exc:
        raise _Invalid('not base64url') from exc


def _object(segment: str) -> dict:
    try:
        value = json.loads(_b64(segment))
    except ValueError as exc:
        raise _Invalid('not JSON') from exc
    if not isinstance(value, dict):
        raise _Invalid('not a JSON object')
    return value


def _number(value) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)) or \
        (isinstance(value, float) and math.isfinite(value))


async def _get_json(url: str) -> dict:
    from ..client import Client  # noqa: PLC0415 — keeps the client stack off `import blackbull`
    parts = urlsplit(url)
    target = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
    async with asyncio.timeout(_FETCH_TIMEOUT), \
            Client(parts.hostname, parts.port or 443, ssl=ssl.create_default_context()) as client:
        response = await client.request('GET', target, headers=[(b'accept', b'application/json')])
    if response.status != 200:
        raise ValueError(f'{url} answered {response.status}')
    value = json.loads(response.body)
    if not isinstance(value, dict):
        raise TypeError(f'{url} did not answer a JSON object')
    return value


@as_middleware
class BearerAuth:
    """Admit a request only with a verified ``Authorization: Bearer`` JWT.

    The token must be RS256 or ES256, signed by a key in the issuer's JWKS,
    unexpired, from *issuer*, and for *audience*: its ``aud``, or for a token
    without ``aud`` (a Cognito access token) its ``client_id``.  The verified
    claims are in ``conn.state['claims']``.  Otherwise the answer is ``401``
    with ``WWW-Authenticate: Bearer``, or ``503`` when the key set cannot be
    fetched; a WebSocket handshake is refused the same way.

    *jwks_url* defaults to the ``jwks_uri`` of the issuer's OpenID discovery
    document.  Requires the ``jwt`` extra.
    """

    def __init__(self, issuer: str, audience: str, jwks_url: str | None = None) -> None:
        try:
            from . import _signatures  # noqa: PLC0415 — keeps cryptography off `import blackbull`
        except ImportError as exc:  # pragma: no cover — exercised without the jwt extra
            raise ImportError("BearerAuth needs the 'jwt' extra: pip install 'blackbull[jwt]'") from exc
        self._verifies = _signatures.verifies
        self._issuer = _https(issuer, 'issuer')
        self._audience = audience
        self._key_set = _KeySet(self._issuer, jwks_url, _signatures)

    async def __call__(self, conn, receive, send, call_next) -> None:
        fields = conn.headers.getlist(b'authorization')
        scheme, _, token = fields[0][1].partition(b' ') if len(fields) == 1 else (b'', b'', b'')
        if scheme.lower() != b'bearer' or not token:
            await self._refuse(conn, receive, send, 401, b'Bearer')
            return
        try:
            conn.state['claims'] = await self._verify(token.decode('ascii', 'replace').strip())
        except _Invalid as exc:
            logger.debug(f'bearer token refused: {exc}')
            await self._refuse(conn, receive, send, 401, b'Bearer error="invalid_token"')
            return
        except _Unavailable:
            await self._refuse(conn, receive, send, 503, None)
            return
        await call_next(conn, receive, send)

    @staticmethod
    async def _refuse(conn, receive, send, status: int, challenge: bytes | None) -> None:
        response = Response(b'', status=status, content_type='text/plain; charset=utf-8',
                            headers=[(b'www-authenticate', challenge)] if challenge else None)
        if conn.type == 'websocket':
            from ..websocket import WebSocket  # noqa: PLC0415 — cycle-safe
            await WebSocket(conn, receive, send).reject(response)
        else:
            await send(response.to_native())

    async def _verify(self, token: str) -> dict:
        segments = token.split('.')
        if len(segments) != 3:
            raise _Invalid('not a JWS compact serialization')
        header, claims, signature = _object(segments[0]), _object(segments[1]), _b64(segments[2])
        if 'crit' in header:
            raise _Invalid('crit header')
        alg, kid = header.get('alg'), header.get('kid')
        entry = await self._key_set.get(kid) if isinstance(kid, str) else None
        # A key is held only as RS256 or ES256, so this also refuses every other alg.
        if entry is None or entry[0] != alg:
            raise _Invalid(f'no {alg!r} key for this kid')
        if not self._verifies(alg, entry[1], signature, f'{segments[0]}.{segments[1]}'.encode('ascii')):
            raise _Invalid('bad signature')
        self._check(claims)
        return claims

    def _check(self, claims: dict) -> None:
        now = time.time()
        exp, nbf = claims.get('exp'), claims.get('nbf')
        if not _number(exp) or now >= exp:
            raise _Invalid('expired or no exp')
        if nbf is not None and (not _number(nbf) or now < nbf):
            raise _Invalid('not yet valid')
        if claims.get('iss') != self._issuer:
            raise _Invalid('other issuer')
        aud = claims['aud'] if 'aud' in claims else claims.get('client_id')
        if not (aud == self._audience or (isinstance(aud, list) and self._audience in aud)):
            raise _Invalid('other audience')


class _KeySet:
    """An issuer's signing keys, fetched on demand with at most one fetch in flight."""

    def __init__(self, issuer: str, jwks_url: str | None, signatures) -> None:
        self._issuer = issuer
        self._jwks_url = None if jwks_url is None else _https(jwks_url, 'jwks_url')
        self._signatures = signatures
        self._keys: dict[str, tuple[str, object]] = {}
        self._fetched = self._attempted = float('-inf')
        self._fetching: asyncio.Future | None = None

    async def get(self, kid: str):
        """The ``(alg, key)`` held for *kid*, fetching the key set when it is missing or stale."""
        now = _monotonic()
        if self._fetching is None and (kid not in self._keys or now - self._fetched >= _KEYS_TTL) \
                and now - self._attempted >= _FETCH_INTERVAL:
            self._attempted = now
            self._fetching = asyncio.ensure_future(self._refresh())
            self._fetching.add_done_callback(self._done)
        # Only a kid not yet held waits; others use the held keys meanwhile.
        if self._fetching is not None and kid not in self._keys:
            try:
                await asyncio.shield(self._fetching)
            except Exception:
                pass  # logged once by _done; keep any keys already held
        if not self._keys:
            raise _Unavailable
        return self._keys.get(kid)

    def _done(self, future: asyncio.Future) -> None:
        self._fetching = None
        if not future.cancelled() and future.exception() is not None:
            logger.warning(f'BearerAuth: cannot fetch the key set: {future.exception()!r}')

    async def _refresh(self) -> None:
        if self._jwks_url is None:
            document = await _get_json(self._issuer.rstrip('/') + '/.well-known/openid-configuration')
            if document.get('issuer') != self._issuer:
                raise ValueError(f'discovery names issuer {document.get("issuer")!r}')
            self._jwks_url = _https(str(document.get('jwks_uri')), 'jwks_uri')
        keys = {}
        for jwk in (await _get_json(self._jwks_url)).get('keys', ()):
            if isinstance(jwk, dict) and (entry := self._entry(jwk)) is not None:
                keys[jwk['kid']] = entry
        self._keys, self._fetched = keys, _monotonic()

    def _entry(self, jwk: dict):
        """``(alg, key)`` for a usable RS256 or ES256 signing key, else ``None``."""
        if not isinstance(jwk.get('kid'), str) or jwk.get('use', 'sig') != 'sig':
            return None
        kty, alg = jwk.get('kty'), jwk.get('alg')
        try:
            if kty == 'RSA' and alg in (None, 'RS256'):
                n = int.from_bytes(_b64(jwk['n']))
                if n.bit_length() >= 2048:
                    return 'RS256', self._signatures.rsa_key(n, int.from_bytes(_b64(jwk['e'])))
            elif kty == 'EC' and jwk.get('crv') == 'P-256' and alg in (None, 'ES256'):
                x, y = int.from_bytes(_b64(jwk['x'])), int.from_bytes(_b64(jwk['y']))
                return 'ES256', self._signatures.p256_key(x, y)
        except (KeyError, TypeError, ValueError, _Invalid):
            return None  # a malformed key is skipped; the rest of the set stays usable
        return None
