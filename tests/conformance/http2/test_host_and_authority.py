"""RFC 9113 §8.3.1: a Host naming another entity than ``:authority`` makes the
request malformed, compared after scheme-based normalisation (RFC 3986 §6.2.3:
host case, and a default or empty port), percent-encoded unreserved octets
decoded (§6.2.2.2), and as addresses for IPv6 literals."""
import pytest

from tests.caps._drive import h2
from tests.conformance.http2._harness import _make_headers_frame

pytestmark = pytest.mark.asyncio

RESET = 'RST_STREAM PROTOCOL_ERROR'

#: (:scheme, :authority, Host fields) -> the server's answer
CASES = {
    'the same host': (b'http', b'a', [b'a'], 'complete'),
    'another host': (b'http', b'a', [b'b'], RESET),
    'host case': (b'http', b'example.COM', [b'Example.com'], 'complete'),
    'the default port': (b'http', b'a', [b'a:80'], 'complete'),
    'an empty port': (b'http', b'a:', [b'a'], 'complete'),
    'the default port of https': (b'https', b'a:443', [b'a'], 'complete'),
    'another port': (b'http', b'a', [b'a:8080'], RESET),
    'the default port of the other scheme': (b'https', b'a', [b'a:80'], RESET),
    'an IP literal and its default port': (b'http', b'[::1]', [b'[::1]:80'], 'complete'),
    'an IPv6 address spelled out': (b'http', b'[::1]', [b'[0:0:0:0:0:0:0:1]'], 'complete'),
    'an IPv4-mapped address in hex': (
        b'http', b'[::ffff:1.2.3.4]', [b'[::FFFF:0102:0304]'], 'complete'),
    'another IPv6 address': (b'http', b'[::1]', [b'[::2]'], RESET),
    'an IPv6 address on another port': (b'http', b'[::1]', [b'[0::1]:8080'], RESET),
    'an IPv6 address and a name': (b'http', b'[::1]', [b'localhost'], RESET),
    'a percent-encoded unreserved octet': (b'http', b'%65xample.com', [b'example.com'], 'complete'),
    'an encoded capital': (b'http', b'example.com', [b'ex%41mple.com'], 'complete'),
    'an encoded dot': (b'http', b'a%2Eb', [b'a.b'], 'complete'),
    'a reserved escape in either hex case': (b'http', b'a%2Fb', [b'a%2fb'], 'complete'),
    'a reserved escape against its octet': (b'http', b'a%21b', [b'a!b'], RESET),
    'one of two Host fields differs': (b'http', b'a', [b'a', b'b'], RESET),
    'a Host that is no authority': (b'http', b'a', [b'a:80:80'], RESET),
    'an IPv6 address with a word for a port': (b'http', b'[::1]:abc', [], RESET),
    # Past the interpreter's digit limit: read, never raised out of the stream.
    'a zero-padded port past the digit limit': (
        b'http', b'a', [b'a:' + b'0' * 4301 + b'80'], 'complete'),
    'a zero-padded other port past the digit limit': (
        b'https', b'a', [b'a:' + b'0' * 4301 + b'80'], RESET),
    'a port past the digit limit': (
        b'http', b'a', [b'a:' + b'1' * 4301], RESET),
}


@pytest.mark.parametrize('scheme,authority,hosts,answer', CASES.values(), ids=CASES.keys())
async def test_the_server(scheme, authority, hosts, answer):
    fields = [(b':method', b'GET'), (b':scheme', scheme), (b':path', b'/'),
              (b':authority', authority), *((b'host', h) for h in hosts)]
    assert await h2(_make_headers_frame(1, end_stream=True, fields=fields)) == answer
