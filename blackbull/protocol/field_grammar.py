"""Shared HTTP field, authority and URI scheme grammar."""
from functools import lru_cache
import ipaddress
from operator import itemgetter
import re
from typing import Iterable

#: RFC 9112 §2.1 / RFC 3986 — a request-target may carry only visible ASCII.
TARGET_ALLOWED_OCTETS = bytes(range(0x21, 0x7F))

#: RFC 9110 §5.6.2 tchar — a field name's octets.
TCHAR_OCTETS = (b"!#$%&'*+-.^_`|~"
                b'0123456789'
                b'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
                b'abcdefghijklmnopqrstuvwxyz')

#: The same, for per-octet membership.
TCHAR_SET: frozenset[int] = frozenset(TCHAR_OCTETS)

#: tchar without uppercase: the octets of a name already in the lowercase
#: form HTTP/2 requires (RFC 9113 §8.2) and BlackBull sends on both transports.
LOWERCASE_TCHAR_OCTETS = TCHAR_OCTETS.translate(None, b'ABCDEFGHIJKLMNOPQRSTUVWXYZ')

#: RFC 9110 §5.5 field-content — a field value's octets: HTAB, SP, VCHAR,
#: obs-text.
FIELD_VALUE_ALLOWED_OCTETS = bytes(
    c for c in range(256) if c == 0x09 or 0x20 <= c <= 0x7E or c >= 0x80)

#: The same, for per-octet membership.
FIELD_VALUE_ALLOWED_SET: frozenset[int] = frozenset(FIELD_VALUE_ALLOWED_OCTETS)

#: RFC 6265 §4.1.1 cookie-octet: VCHAR except DQUOTE, ',', ';' and '\\'.
COOKIE_OCTETS = bytes(c for c in range(0x21, 0x7F) if c not in b'",;\\')

#: RFC 6265 §4.1.1 path-value: any CHAR except CTLs and ';'.
COOKIE_PATH_OCTETS = bytes(c for c in range(0x20, 0x7F) if c != 0x3B)

#: RFC 3986 §3.1 — URI scheme, also used in HTTP absolute-form targets.
URI_SCHEME_RE = re.compile(rb'[A-Za-z][A-Za-z0-9+.-]*')


def method_token_is_valid(value: bytes) -> bool:
    """RFC 9110 §9.1 method = token (§5.6.2 token = 1*tchar).

    Both transports grade their method with this — HTTP/1.1 its request line,
    HTTP/2 ``:method`` — so a method one of them refuses cannot run on the
    other.
    """
    return bool(value) and not value.translate(None, TCHAR_OCTETS)


#: Methods, versions and schemes nearly every request carries, as received,
#: each mapped to the one ``str`` every request shares.  A listed method or
#: scheme already satisfies its rule, so a hit skips the grammar; anything else
#: is graded and decoded as before, so the accept set is unchanged.  One table
#: serves both transports, so they cannot accept different methods.
METHOD_TEXT = {m: m.decode('ascii') for m in (
    b'GET', b'HEAD', b'POST', b'PUT', b'DELETE', b'OPTIONS', b'PATCH',
    b'CONNECT', b'TRACE', b'QUERY')}
#: The HTTP/1.x version field (``HTTP/1.1``) to the number after the slash.
VERSION_TEXT = {b'HTTP/1.1': '1.1', b'HTTP/1.0': '1.0'}
SCHEME_TEXT = {b'http': 'http', b'https': 'https'}


class FieldError(ValueError):
    """A field section that breaks the field grammar; the request gets 400."""


def field_value(raw: bytes, *, check: bool = True) -> bytes:
    """Return *raw* without its edge SP/HTAB.

    The result carries no CTL: raises [`FieldError`][] for one, unless *check*
    is false because the caller has already proved the octets clean.
    """
    value = raw.strip(b' \t')
    if check and value.translate(None, FIELD_VALUE_ALLOWED_OCTETS):
        raise FieldError(f'control octet in field value {value!r}')
    return value


def field_line(line: bytes, *, check: bool = True) -> tuple[bytes, bytes]:
    """Split one HTTP/1.1 field line (no CRLF) into its lowercase tchar name and
    its value without edge SP/HTAB (RFC 9112 §5).

    The value carries no CTL unless *check* is false because the caller has
    already proved the octets clean.  Raises [`FieldError`][] for obs-fold, a
    missing colon, whitespace before the colon, a name outside tchar, or a CTL.
    """
    if line and line[0] in (0x20, 0x09):
        raise FieldError(f'obsolete line folding rejected: {line!r}')
    colon = line.find(b':')
    if colon < 1:
        raise FieldError(f'malformed field line: {line!r}')
    name = line[:colon]
    if name.translate(None, TCHAR_OCTETS):
        if name[-1] in (0x20, 0x09):
            raise FieldError(f'whitespace before colon (smuggling vector): {line!r}')
        raise FieldError(f'invalid field name {name!r}')
    # field_value inlined: this runs once per request line.
    value = line[colon + 1:].strip(b' \t')
    if check and value.translate(None, FIELD_VALUE_ALLOWED_OCTETS):
        raise FieldError(f'control octet in field value {value!r}')
    return name.lower(), value


def normalized_fields(pairs: Iterable) -> list[tuple[bytes, bytes]]:
    """Return *pairs* with every name lowercased and every value's edge SP/HTAB
    removed, in order.

    Every returned name is lowercase tchar and every value is free of CTL.
    Raises [`FieldError`][] for a pair that is not two ``bytes``, a name
    outside tchar, or a value with a CTL.
    """
    try:
        # The unbound methods refuse anything that is not bytes.
        fields = [(bytes.lower(name), bytes.strip(value, b' \t'))
                  for name, value in pairs]
    except (TypeError, ValueError) as exc:
        raise FieldError(f'field is not two bytes strings: {exc}') from None
    validate_fields(fields)
    return fields


def validate_fields(fields: list[tuple[bytes, bytes]]) -> None:
    """Check the octets without changing field spelling or whitespace."""
    names = [*map(_NAME, fields)]
    # One scan per section; only a refusal walks the fields to name the culprit.
    if (b'' in names or b''.join(names).translate(None, TCHAR_OCTETS)
            or b''.join(map(_VALUE, fields)).translate(None, FIELD_VALUE_ALLOWED_OCTETS)):
        for name, value in fields:
            if not name or name.translate(None, TCHAR_OCTETS):
                raise FieldError(f'invalid field name {name!r}')
            field_value(value)


_NAME, _VALUE = itemgetter(0), itemgetter(1)


def media_type(value: bytes) -> bytes:
    """Return the lowercase ``type/subtype`` of a media type or media range,
    without its parameters (RFC 9110 §8.3.1); ``b''`` for an empty value."""
    return value.split(b';', 1)[0].strip(b' \t').lower()


def list_members(value: bytes) -> list[bytes]:
    """Return the lowercase members of a comma-separated list value without
    OWS, empty members dropped (RFC 9110 §5.6.1).  Not for case-sensitive
    members such as entity-tags."""
    if b',' not in value:
        member = value.strip(b' \t').lower()
        return [member] if member else []
    return [m for m in (p.strip(b' \t').lower() for p in value.split(b',')) if m]


# RFC 9110 §8.8.3: commas and backslashes inside an opaque tag are literal.
_ENTITY_TAG = re.compile(rb'[ \t,]*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")[ \t]*(?:,|\Z)')


def if_none_match_hit(value: bytes, etag: bytes) -> bool:
    """Whether an If-None-Match *value* matches *etag* by weak comparison:
    ``*``, or any listed entity-tag with ``W/`` ignored (RFC 9110 §13.1.2)."""
    value = value.strip(b' \t')
    if value == b'*' or value == etag:
        return True
    target = etag.removeprefix(b'W/')
    if value.find(b',') < 0:
        return value.removeprefix(b'W/') == target
    pos = 0
    while match := _ENTITY_TAG.match(value, pos):
        if match[1] == target:
            return True
        pos = match.end()
    return False


#: RFC 9110 §6.5.1 — fields a trailer section may not carry: framing, routing,
#: authentication, request modifiers, response control and content handling.
PROHIBITED_TRAILER_FIELDS = frozenset((
    b'transfer-encoding', b'content-length', b'host', b'content-type',
    b'content-encoding', b'content-range', b'trailer', b'te',
    b'authorization', b'proxy-authorization', b'cookie', b'set-cookie',
    b'cache-control', b'expect', b'max-forwards', b'pragma', b'range',
))


# RFC 3986 §3.2 — authority = [userinfo "@"] host [":" port]; these octets are
# not in one.  ``@`` is the deprecated userinfo component, the controls are
# CTL/DEL and the high bytes non-ASCII.
HOST_FORBIDDEN_BYTES = (
    frozenset(b'/?# \t@') | frozenset(range(0x20)) | frozenset({0x7F})
    | frozenset(range(0x80, 0x100)))

# RFC 3986 §3.2.2: brackets enclose IPv6, and an unbracketed colon starts
# a numeric port.
_AUTHORITY_SCAN_BYTES = HOST_FORBIDDEN_BYTES | {0x5B, 0x5D}  # '[' ']'
_AUTHORITY_SCAN_RE = re.compile(
    b'[' + re.escape(bytes(sorted(_AUTHORITY_SCAN_BYTES))) + b']'
    b'|\\A:|:[0-9]*[^0-9]')


def _ip_literal_is_valid(value: bytes) -> bool:
    """RFC 3986 §3.2.2 — whether *value*'s bracketed host is an IPv6 address
    (IPvFuture is unsupported)."""
    if (
        not value.startswith(b'[')
        or value.count(b'[') != 1
        or value.count(b']') != 1
    ):
        return False

    close = value.find(b']', 1)
    tail = value[close + 1:]

    if tail and (tail[:1] != b':' or tail[1:].strip(b'0123456789')):
        return False

    try:
        # ``UnicodeDecodeError`` is a ``ValueError``: a high byte inside the
        # bracket reaches this decode.
        ipaddress.IPv6Address(value[1:close].decode('ascii'))
    except ValueError:
        return False
    return True


def authority_is_valid(value: bytes) -> bool:
    """Whether *value* is a URI authority ``host [":" port]`` (RFC 3986 §3.2):
    ASCII, no userinfo, a reg-name, IPv4 or bracketed IPv6 host."""
    match = _AUTHORITY_SCAN_RE.search(value)
    if match is None:
        return True
    return match[0] in (b'[', b']') and _ip_literal_is_valid(value)


# Bounded cache: the bytes are the peer's, and a client repeats its authority.
authority_is_valid = lru_cache(maxsize=256)(authority_is_valid)


def connect_target_is_valid(value: bytes) -> bool:
    """Whether *value* is CONNECT's ``host ":" port`` (RFC 9112 §3.2.3) with a
    port a connection can name, 1 to 65535 (RFC 9110 §9.3.6)."""
    port = value.rpartition(b':')[2]
    digits = port.lstrip(b'0')
    return (port != value and port.isdigit() and 0 < len(digits) <= 5
            and int(digits) <= 65535 and authority_is_valid(value))


DEFAULT_PORTS = {'http': 80, 'https': 443}


def _long_port(digits: bytes) -> int:
    """A port past the interpreter's digit limit: its value without leading
    zeros, or 65536, which no port has, when even that is too long to read."""
    try:
        return int(digits.lstrip(b'0') or b'0')
    except ValueError:
        return 65536


# An unmatched quote consumes the rest of the field without rescanning it.
_LIST_MEMBER = re.compile(r'(?:"(?:[^"\\]++|\\.)*+"?|[^,"]++)+', re.DOTALL)


def field_list_items(value: str) -> list[str]:
    """The non-empty members of a comma-separated field value, OWS stripped
    and quoted strings kept as written."""
    parts = _LIST_MEMBER.findall(value) if '"' in value else value.split(',')
    return [item for raw in parts if (item := raw.strip(' \t'))]


def split_host(value: bytes, default_port: int | None) -> tuple[str, int | None]:
    """Split a Host header value into ``(host, port)``; never raises.

    Handles the RFC 3986 §3.2.2 IPv6 bracket form ``[::1]:8100``, where a naive
    ``value.split(b':')`` yields ``int(b'')`` → ``ValueError``.  A missing
    or non-numeric port falls back to *default_port*; the reg-name path cuts the
    host at the first ``:`` (§3.2.2 — a reg-name carries none), so no port text
    survives in the host.
    """
    # ``host_field_value`` rejects non-ASCII on the request path; ``replace``
    # keeps this total for every other caller.
    if value.startswith(b'['):
        end = value.find(b']')
        if end == -1:
            return value.decode('utf-8', 'replace'), default_port
        host = value[1:end]
        port = value[end + 2:] if value[end + 1:end + 2] == b':' else b''
    else:
        host, _, port = value.partition(b':')
    if port and port.isdigit():
        try:
            default_port = int(port)
        except ValueError:
            default_port = _long_port(port)
    return host.decode('utf-8', 'replace'), default_port


def host_field_value(fields: list[tuple[bytes, bytes]] | None) -> bytes | None:
    """Return the value of the one ``host`` field in *fields*, or ``None`` when
    there is none.

    *fields* are ``(name, value)`` pairs whose values carry no edge SP/HTAB.
    Raises [`FieldError`][] for more than one field, an empty value, or a value
    that is not an authority.
    """
    if not fields:
        return None
    if len(fields) > 1:
        raise FieldError(f'multiple Host fields ({len(fields)})')
    value = fields[0][1]
    if not value:
        raise FieldError('empty Host field')
    if not authority_is_valid(value):
        raise FieldError(f'invalid Host authority {value!r}')
    return value
