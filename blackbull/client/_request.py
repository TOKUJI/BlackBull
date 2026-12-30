"""Request components shared by the HTTP and WebSocket clients."""
from collections.abc import Iterable

from ..protocol.field_grammar import (
    METHOD_TEXT, TARGET_ALLOWED_OCTETS, authority_is_valid, method_token_is_valid, validate_fields)
from ..protocol.frame_types import _HOP_BY_HOP_HEADERS

RequestHeaders = Iterable[tuple[str | bytes, str | bytes]]


def authority(host: str, port: int) -> bytes:
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    raw = f'{host}:{port}'.encode()
    if not authority_is_valid(raw):
        raise ValueError('invalid HTTP authority')
    return raw


def method_bytes(method: str) -> bytes:
    raw = method.encode()
    if raw not in METHOD_TEXT and not method_token_is_valid(raw):
        raise ValueError('invalid HTTP method')
    return raw


def target_bytes(path: str) -> bytes:
    raw = path.encode()
    if not raw or raw.translate(None, TARGET_ALLOWED_OCTETS):
        raise ValueError('invalid HTTP request target')
    return raw


def request_fields(headers: RequestHeaders, *, http2: bool = False) -> list[tuple[bytes, bytes]]:
    fields = []
    for name, value in headers:
        if not isinstance(name, bytes):
            name = str.encode(name)
        if not isinstance(value, bytes):
            value = str.encode(value)
        if http2:
            name = name.lower()
            if (name in _HOP_BY_HOP_HEADERS or name == b'te' and value != b'trailers'
                    or value.strip(b' \t') != value):
                raise ValueError(f'invalid HTTP/2 request field: {name!r}')
        fields.append((name, value))
    validate_fields(fields)
    return fields
