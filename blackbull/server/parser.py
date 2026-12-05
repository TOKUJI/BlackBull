"""HTTP request parsing into native Connection objects.

Keep framing and field validation in shared grammar helpers. Fast paths may
reuse validated bytes but cannot weaken checks or change error scope.
"""
import re
import string
from ipaddress import IPv6Address

from ..protocol.frame_types import PseudoHeaders
from ..protocol.field_grammar import (METHOD_TEXT, SCHEME_TEXT, URI_SCHEME_RE,
                                      method_token_is_valid)
from ..protocol.framing import method_is, parse_content_length
from ..connection import Connection
from ..headers import Headers
from ..protocol.field_grammar import (FieldError, authority_is_valid, connect_target_is_valid,
                                      host_field_value, split_host)
from .request_target import split_path_query


# Plain HTTP shares this empty dictionary only until _apply_priority_and_extensions
# replaces it before dispatch. WebSocket branches need their own dictionary.
_EMPTY_H2_EXTENSIONS: dict = {}


def _build_h2_connection(method: str, path: str, raw_path: bytes,
                         query_string: bytes, headers: Headers,
                         scheme: str) -> Connection:
    """Build the native HTTP/2 Connection without the dataclass initializer.

    Keep every field synchronized with Connection. The parity gate is
    tests/architecture/test_h2_connection_builder.py.
    """
    c = object.__new__(Connection)
    c.method = method
    c.path = path
    c.raw_path = raw_path
    c.headers = headers
    c.query_string = query_string
    c.http_version = '2'
    c.scheme = scheme
    c.client = None
    c.server = None
    c.state = {}
    c._path_params = None
    c.root_path = ''
    c.type = 'http'
    c.extensions = _EMPTY_H2_EXTENSIONS
    c.connection_id = ''
    c._asterisk_form = False
    c._body = None
    c._body_read = False
    c._cookies = None
    c._query = None
    c._query_list = None
    c._form = None
    c._receive = None
    c._disconnected = False
    c._ws = None
    return c


_DEFAULT_PORTS = {'http': 80, 'https': 443}


def _same_entity(host: bytes, authority: bytes, scheme: str) -> bool:
    """RFC 3986 §6.2.3 scheme-based normalisation: a default or empty port,
    and the host as a registered name or, if an IPv6 literal, as an address
    (RFC 5952 §2)."""
    default = _DEFAULT_PORTS.get(scheme)
    host_name, host_port = split_host(host, default)
    name, port = split_host(authority, default)
    if host_port != port:
        return False
    if host.startswith(b'[') and authority.startswith(b'['):
        return IPv6Address(host_name) == IPv6Address(name)
    return _reg_name_key(host_name) == _reg_name_key(name)


_PERCENT_ESCAPE = re.compile(r'%([0-9A-Fa-f]{2})')
_UNRESERVED = frozenset(string.ascii_letters + string.digits + '-._~')


def _reg_name_key(name: str) -> str:
    """RFC 3986 §6.2.2: case-insensitive, with percent-encoded unreserved
    octets decoded; a reserved octet's escape stays distinct from it (§2.2)."""
    if '%' in name:
        name = _PERCENT_ESCAPE.sub(
            lambda m: c if (c := chr(int(m[1], 16))) in _UNRESERVED else m[0], name)
    return name.lower()


def _request_headers_with_host(frame, scheme: str) -> list | None:
    """Return the request's fields with at most one ``host``: ``:authority``
    when present (replacing any Host, which must name the same entity), else
    the one Host field; either is a valid authority.

    An http or https request must carry one of them (RFC 9113 §8.3.1).
    Returns ``None`` after marking the frame malformed (RST_STREAM
    PROTOCOL_ERROR).
    """
    value = frame.pseudo_headers.get(PseudoHeaders.AUTHORITY)
    if value is not None:
        if not value:
            frame._mark_malformed('empty :authority')
            return None
        if not authority_is_valid(value):
            frame._mark_malformed(f'invalid :authority {value!r}')
            return None
        fields = [f for f in frame.headers if f[0] != b'host']
        if len(fields) != len(frame.headers):
            # RFC 9113 §8.3.1 (SHOULD).
            for name, host in frame.headers:
                if name == b'host' and not (authority_is_valid(host)
                                            and _same_entity(host, value, scheme)):
                    frame._mark_malformed(f'Host {host!r} differs from :authority {value!r}')
                    return None
        fields.append((b'host', value))
        return fields

    try:
        host = host_field_value([f for f in frame.headers if f[0] == b'host'])
    except FieldError as exc:
        frame._mark_malformed(str(exc))
        return None
    if host is None and scheme in _DEFAULT_PORTS:
        frame._mark_malformed('missing :authority and Host')
        return None
    return frame.headers


def parse_headers(frame, extended_connect: bool = False) -> Connection | None:
    """Build a native HTTP or WebSocket Connection, or None for a malformed head
    (``frame.malformed`` is set) or for one the server answers itself: a
    CONNECT BlackBull does not implement, or ``OPTIONS *``.

    *extended_connect* is whether this endpoint advertised
    SETTINGS_ENABLE_CONNECT_PROTOCOL (RFC 8441 §3).
    The Connection's header names are lowercase tchar, its values carry no edge
    SP/HTAB and no CTL, ``host`` is one valid authority taken from
    ``:authority`` or Host, and ``scheme`` is lowercase.
    Never expose partial connections.
    Validate required pseudo-fields and request-target octets (RFC 9113 §8.3.1)
    after field-level checks in parse_payload, and the declared length
    (§8.1.1) before deciding anything else; it is left in ``frame.content_length``.
    """
    # Short-circuit if the frame parser already flagged this malformed.
    if getattr(frame, 'malformed', False):
        return None

    # RFC 9113 §8.3.1 — ":status" is a response pseudo-header and MUST NOT
    # appear in a request.  ``parse_payload`` accepted it as a known pseudo-
    # header; we reject it here at the request layer.
    if PseudoHeaders.STATUS in frame.pseudo_headers:
        frame._mark_malformed('response pseudo-header in request: :status')
        return None

    # RFC 9113 §8.3.1 — required request pseudo-headers.
    # CONNECT (RFC 9113 §8.5) omits :scheme and :path; the WebSocket
    # extension (RFC 8441) is detected below.
    method_octets = frame.pseudo_headers.get(PseudoHeaders.METHOD)
    if method_octets is None:
        frame._mark_malformed('missing :method')
        return None
    # RFC 9110 §9.1 — method = token.  HTTP/1.1 grades its request line with
    # the same rule (``http1_actor._parse``), so the two transports cannot
    # disagree about which methods exist.
    method = METHOD_TEXT.get(method_octets)
    if method is None:
        if not method_token_is_valid(method_octets):
            frame._mark_malformed(f'invalid :method {method_octets!r}')
            return None
        method = method_octets.decode('ascii')

    path_pseudo = frame.pseudo_headers.get(PseudoHeaders.PATH)
    scheme_pseudo = frame.pseudo_headers.get(PseudoHeaders.SCHEME)
    protocol = frame.pseudo_headers.get(PseudoHeaders.PROTOCOL)
    connect = method_is(method, 'CONNECT')
    if connect and protocol is None:
        # RFC 9113 §8.5: a tunnel to ``:authority``, which BlackBull does not open.
        if scheme_pseudo is not None or path_pseudo is not None:
            frame._mark_malformed('CONNECT with :scheme or :path')
            return None
        authority = frame.pseudo_headers.get(PseudoHeaders.AUTHORITY)
        if authority is None:
            frame._mark_malformed('CONNECT without :authority')
            return None
        if not connect_target_is_valid(authority):
            frame._mark_malformed(f'CONNECT :authority is not host:port: {authority!r}')
            return None
        headers = Headers.from_lowered(frame.headers)
    else:
        # RFC 9113 §8.3.1, and RFC 8441 §4 for Extended CONNECT.
        if scheme_pseudo is None:
            frame._mark_malformed('missing :scheme')
            return None
        if not path_pseudo:
            frame._mark_malformed('missing :path' if path_pseudo is None else 'empty :path')
            return None

        # RFC 3986 §3.1: grade the scheme before using it for authority or
        # transport mapping.
        if (scheme := SCHEME_TEXT.get(scheme_pseudo)) is None:
            if URI_SCHEME_RE.fullmatch(scheme_pseudo) is None:
                frame._mark_malformed(f'invalid :scheme {scheme_pseudo!r}')
                return None
            scheme = scheme_pseudo.decode('ascii').lower()

        # RFC 9113 §8.3.1: origin-form, or ``*`` for OPTIONS; absolute-form is
        # HTTP/1.1 only (RFC 9112 §3.2.2).  The same split and octet rule as
        # HTTP/1.1.
        try:
            path, raw_path, query_string = split_path_query(path_pseudo)
        except ValueError:
            if path_pseudo != b'*' or method != 'OPTIONS':
                frame._mark_malformed(f'invalid :path {path_pseudo!r}')
                return None
            path = None     # OPTIONS *, which names no resource to route

        if protocol is not None:
            # RFC 8441 §3: Extended CONNECT, and only once advertised; §5 for WebSocket.
            if not (connect and extended_connect):
                frame._mark_malformed(':protocol outside an advertised Extended CONNECT')
                return None
            if protocol == b'websocket' and scheme not in ('http', 'https'):
                frame._mark_malformed(f'WebSocket over :scheme {scheme!r}')
                return None

        # ``from_lowered`` is safe on every H/2 path: §8.2.1 makes an uppercase
        # field name malformed and ``HeadersFrame.parse_payload`` rejects the
        # frame before the pair reaches ``frame.headers``, so the list is
        # lowercase by protocol.  The injected ``host`` is a lowercase literal.
        raw_headers = _request_headers_with_host(frame, scheme)
        if raw_headers is None:
            return None
        headers = Headers.from_lowered(raw_headers)

    # RFC 9113 §8.1.1, before anything answers the request.
    try:
        declared = parse_content_length(headers._index.get(b'content-length', ()),
                                        canonical=True)
    except ValueError as exc:
        frame._mark_malformed(str(exc))
        return None
    if declared and frame.end_stream:
        frame._mark_malformed('nonzero Content-Length on a head that ends the stream')
        return None
    frame.content_length = declared

    if protocol is None:
        if connect or path is None:
            return None
    elif protocol != b'websocket':
        return None
    else:
        # RFC 8441 §4 — Extended CONNECT bootstrapping WebSocket over HTTP/2.
        # ``method`` is the true wire value, never a placeholder: it IS read
        # for websocket-typed Connections, by ``AccessLogRecord.from_conn``
        # and by any global middleware whose method gate lacks a ``conn.type``
        # guard (``Cache``'s cacheable-methods check, for one).  Routing and
        # lifecycle events are unaffected — ``BlackBull._dispatch`` branches on
        # ``conn.type`` before any method-based dispatch.  ``subprotocols`` is
        # derived from the request headers by the actor bridge.
        return Connection(
            type='websocket', method=method,
            scheme='wss' if scheme == 'https' else 'ws',
            path=path, raw_path=raw_path, query_string=query_string,
            headers=headers, http_version='2',
        )

    # ``root_path`` is NOT taken from the client-controlled X-Forwarded-Prefix;
    # only TrustedProxy sets it after verifying the peer.  It stays at the
    # field default ('') — the RFC-safe empty mount.
    return _build_h2_connection(method, path, raw_path,
                                query_string, headers, scheme)
