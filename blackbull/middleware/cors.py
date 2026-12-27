"""CORS response headers and preflight handling.

CORS is browser enforcement, not server authorization. Unallowed origins
pass through without granting cross-origin access.
"""
from ..native import NativeResponse, _inject_response_headers
from ..connection import Connection
from ..deprecations import _warn_deprecated
from ..headers import Headers, _MinimalResponseHeaders, _as_response_fields, _varies_on
from .utils import as_middleware

_MANAGED = frozenset({b'access-control-allow-origin', b'access-control-allow-credentials',
                      b'access-control-expose-headers'})


@as_middleware
class CORS:
    """Cross-Origin Resource Sharing (CORS) middleware.

    Handles preflight OPTIONS requests and sets the CORS policy on responses.

    Args:
        allow_origins: Explicit origin strings or ``['*']`` for wildcard.
        allow_methods: HTTP methods permitted in cross-origin requests.
            Defaults to ``['GET', 'POST', 'HEAD', 'OPTIONS']``.
        allow_headers: Request headers permitted; ``['*']`` allows all.
        allow_credentials: Emit ``Access-Control-Allow-Credentials: true``.
            Cannot be combined with ``allow_origins=['*']``.
        expose_headers: Response headers the browser JS may read.
        max_age: Preflight cache lifetime in seconds.  ``None`` omits the header.

    Usage::

        app = BlackBull()
        app.use(CORS(
            allow_origins=['https://myapp.example.com'],
            allow_credentials=True,
            max_age=3600,
        ))
    """

    def __init__(
        self,
        allow_origins: list[str] | str = '*',
        allow_methods: list[str] | None = None,
        allow_headers: list[str] | str = '*',
        allow_credentials: bool = False,
        expose_headers: list[str] | None = None,
        max_age: int | None = 600,
    ) -> None:
        """Build the middleware.

        ``allow_credentials=True`` cannot be combined with
        ``allow_origins=['*']``: the pair raises ``ValueError``.  A wildcard
        origin with credentials is what the CORS specification forbids, not
        something this middleware chooses to refuse.
        """
        if isinstance(allow_origins, str):
            allow_origins = [allow_origins]
        if isinstance(allow_headers, str):
            allow_headers = [allow_headers]
        if allow_credentials and '*' in allow_origins:
            raise ValueError(
                "allow_credentials=True cannot be combined with allow_origins=['*']. "
                "List explicit origins instead."
            )
        self._reflect_headers = allow_credentials and allow_headers == ['*']
        fields = []
        if allow_credentials:
            fields.append((b'access-control-allow-credentials', b'true'))
        if exposed := ','.join(expose_headers or []).encode():
            fields.append((b'access-control-expose-headers', exposed))
        origins = [b'*'] if '*' in allow_origins else [o.encode() for o in allow_origins if o]
        self._origins = {
            origin: _as_response_fields([*fields, (b'access-control-allow-origin', origin)])
            for origin in origins
        }
        self._wildcard = self._origins.get(b'*')
        preflight = _as_response_fields(fields)
        if not self._wildcard:
            preflight.add(b'vary', b'Origin, Access-Control-Request-Headers'
                          if self._reflect_headers else b'Origin')
        preflight.add(b'access-control-allow-methods',
                      ','.join(allow_methods or ['GET', 'POST', 'HEAD', 'OPTIONS']).encode())
        if not self._reflect_headers and (allowed := ','.join(allow_headers).encode()):
            preflight.add(b'access-control-allow-headers', allowed)
        if max_age is not None:
            preflight.add(b'access-control-max-age', str(max_age).encode())
        self._preflight_fields = preflight

    def _preflight_headers(self, fields: _MinimalResponseHeaders, headers: Headers) -> _MinimalResponseHeaders:
        """Build the CORS headers for this preflight."""
        hdrs = self._preflight_fields.copy()
        hdrs.add_valid(*fields[-1])  # The validated Allow-Origin pair.
        if self._reflect_headers:
            allowed = headers.get_combined(b'access-control-request-headers')
            if allowed:
                hdrs.add(b'access-control-allow-headers', allowed)
        return hdrs

    def _actual_headers(self, header, extra):
        if self._wildcard:
            fields = header.without(_MANAGED)
        else:
            kept = []
            vary = True
            first = None
            for pair in header:
                name = pair[0]
                if name in _MANAGED:
                    continue
                if name == b'vary' and vary:
                    vary = not _varies_on(pair[1], b'origin')
                    if first is None:
                        first = len(kept)
                kept.append(pair)
            if not extra and not vary and len(kept) == len(header):
                return header
            fields = header.without(_MANAGED, kept=kept)
            if vary:
                fields.add_vary(first, b'Origin')
        if extra:
            fields.extend(extra)
        return fields

    async def __call__(self, conn, receive, send, call_next) -> None:
        if not isinstance(conn, Connection) or conn.type != 'http':
            if not isinstance(conn, Connection):
                _warn_deprecated('BBD015', 'calling CORS with a scope dict', stacklevel=None)
            await call_next(conn, receive, send)
            return

        headers = conn.headers

        origin = headers.get(b'origin', b'')
        fields = self._wildcard or self._origins.get(origin)

        if (conn.method == 'OPTIONS' and origin and fields
                and headers.get(b'access-control-request-method')):
            await send(NativeResponse(status=200,
                                      header=self._preflight_headers(fields, headers),
                                      body=b''))
            return

        await call_next(conn, receive, _inject_response_headers(send, fields, self._actual_headers))
