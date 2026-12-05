"""RFC 9112 §3.2 — request-target forms + §7.1 chunk framing, on the wire.

Http11Probe hardening.  These drive a live BlackBull server with
byte-exact requests — the probe vectors that higher-level clients refuse to
send — and assert the status BlackBull actually returns.
"""
import pytest

from blackbull import BlackBull
from tests.harness import exchange

from .conftest import send_raw

# RFC 9112 §3.2.3: CONNECT names ``host ":" port``, and RFC 9110 §9.3.6 rejects
# an empty or invalid port.  HTTP/2's CONNECT ``:authority`` is the same
# (RFC 9113 §8.5).
CONNECT_TARGETS = [b'example.com:443', b'[::1]:443', b'192.0.2.1:80',
                   b'example.com:1', b'example.com:65535']
BAD_CONNECT_TARGETS = [b'example.com', b'example.com:', b'example.com:abc', b':443',
                       b'example.com:0', b'example.com:65536', b'[::1]', b'::1:443',
                       b'user@example.com:443', b'/path', b'*', b'443']


@pytest.mark.integration
class TestRequestTargetForms:
    def test_absolute_form_routes_as_origin_form(self, h1_app):
        # COMP-ABSOLUTE-FORM — GET http://host/path must reach the /echo route.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'GET http://localhost/echo HTTP/1.1\r\n'
                     b'Host: localhost\r\n\r\n')
        assert r.status == 200

    def test_absolute_form_authority_overrides_spoofed_host(self, h1_app):
        # SMUG-ABSOLUTE-URI-HOST-MISMATCH — the request-target authority is
        # definitive; a mismatched Host must not change routing.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'GET http://localhost/echo HTTP/1.1\r\n'
                     b'Host: evil.example\r\n\r\n')
        assert r.status == 200

    def test_options_asterisk_answered_at_server_level(self, h1_app):
        # COMP-OPTIONS-STAR — server-wide OPTIONS is answered (2xx) with Allow,
        # not routed to a 404.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'OPTIONS * HTTP/1.1\r\nHost: localhost\r\n\r\n')
        assert 200 <= r.status < 300
        assert r.header(b'allow') is not None

    def test_get_asterisk_rejected(self, h1_app):
        # COMP-ASTERISK-WITH-GET — '*' target is valid only for OPTIONS.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'GET * HTTP/1.1\r\nHost: localhost\r\n\r\n')
        assert r.status == 400

    def test_non_ascii_request_target_rejected(self, h1_app):
        # MAL-NON-ASCII-URL — raw non-ASCII bytes in the target.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'GET /caf\xc3\xa9 HTTP/1.1\r\nHost: localhost\r\n\r\n')
        assert r.status == 400

    def test_userinfo_in_host_rejected(self, h1_app):
        # COMP-HOST-WITH-USERINFO.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'GET /echo HTTP/1.1\r\nHost: user@localhost\r\n\r\n')
        assert r.status == 400

    def test_duplicate_content_type_rejected(self, h1_app):
        # COMP-DUPLICATE-CT.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Content-Length: 0\r\n'
                     b'Content-Type: text/plain\r\n'
                     b'Content-Type: text/html\r\n\r\n')
        assert r.status == 400


async def _connect(request: bytes) -> int:
    [response] = await exchange(BlackBull(), request)
    return response.status


@pytest.mark.asyncio
@pytest.mark.parametrize('target', CONNECT_TARGETS)
async def test_a_well_formed_connect_is_not_implemented(target):
    # COMP-METHOD-CONNECT — tunneling is not implemented.
    assert await _connect(
        b'CONNECT ' + target + b' HTTP/1.1\r\nHost: ' + target + b'\r\n\r\n') == 501


@pytest.mark.asyncio
@pytest.mark.parametrize('target', BAD_CONNECT_TARGETS + [b'example.com:' + b'9' * 4400],
                         ids=lambda target: target[:20].decode())
async def test_a_connect_target_other_than_host_and_port_is_rejected(target):
    assert await _connect(
        b'CONNECT ' + target + b' HTTP/1.1\r\nHost: example.com:443\r\n\r\n') == 400


@pytest.mark.asyncio
@pytest.mark.parametrize('rest,status', [
    (b'HTTP/1.1\r\n', 400),
    (b'HTTP/1.0\r\n', 501),
    (b'HTTP/1.1\r\nHost: user@example.com\r\n', 400),
    (b'HTTP/1.1\r\nHost: example.com:443\r\nContent-Length: abc\r\n', 400),
    (b'HTTP/1.1\r\nHost: example.com:443\r\nTransfer-Encoding: chunked, gzip\r\n', 400),
], ids=['no Host', 'HTTP/1.0 without Host', 'invalid Host', 'invalid Content-Length',
        'chunked not final'])
async def test_a_connect_head_is_graded_as_any_other(rest, status):
    assert await _connect(b'CONNECT example.com:443 ' + rest + b'\r\n') == status


# RFC 3986 §3.2.2 — the bracket forms, on both H1 authority paths.  The first
# five are what a bracketed string with no IPv6 grammar behind it looks like,
# the next two are a doubled bracket and a bracket in the port; the last three
# are real and must stay accepted.
_BAD_IP_LITERALS = [b'[::1', b'[]', b'[zz]', b'[::1]x', b'[1.2.3.4]',
                    b'[[]', b'[::1]:80]']
_GOOD_IP_LITERALS = [b'[::1]', b'[::1]:8100', b'[fe80::1%25eth0]']


def _absolute_form(authority: bytes) -> bytes:
    return (b'GET http://' + authority + b'/echo HTTP/1.1\r\n'
            b'Host: localhost\r\n\r\n')


def _host_field(authority: bytes) -> bytes:
    return b'GET /echo HTTP/1.1\r\nHost: ' + authority + b'\r\n\r\n'


@pytest.mark.integration
class TestAuthorityIpLiteral:
    @pytest.mark.parametrize('build,authority,expected', [
        pytest.param(_absolute_form, a, 400, id=f'bad-absolute-form-{a.decode()}')
        for a in _BAD_IP_LITERALS
    ] + [
        pytest.param(_host_field, a, 400, id=f'bad-host-field-{a.decode()}')
        for a in _BAD_IP_LITERALS
    ] + [
        pytest.param(_absolute_form, a, 200, id=f'good-absolute-form-{a.decode()}')
        for a in _GOOD_IP_LITERALS
    ] + [
        pytest.param(_host_field, a, 200, id=f'good-host-field-{a.decode()}')
        for a in _GOOD_IP_LITERALS
    ])
    def test_bad_ip_literal_in_absolute_form_is_400(self, h1_app, build, authority, expected):
        """RFC 3986 §3.2.2 — bracket forms on both H1 authority paths: bad
        literals are rejected, good literals stay accepted."""
        r = send_raw('127.0.0.1', h1_app.port, build(authority))
        assert r.status == expected


@pytest.mark.integration
class TestTransferEncodingValidation:
    def test_te_chunked_not_final_is_400(self, h1_app):
        # SMUG-TE-NOT-FINAL-CHUNKED — chunked is present but not the final
        # coding ⇒ unframeable ⇒ 400 (not 501).
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: chunked, gzip\r\n\r\n'
                     b'5\r\nhello\r\n0\r\n\r\n')
        assert r.status == 400

    def test_te_unknown_coding_is_501(self, h1_app):
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: gzip\r\n\r\n')
        assert r.status == 501

    # BLA-459 — these used to split into members the validator named wrongly
    # and answer 501.  The one reading puts each where it belongs: 400 for a
    # length no reading can determine.

    @pytest.mark.parametrize('te', [
        b'gzip;bad',                 # a parameter the grammar refuses
        b'chunked; ext=1, gzip',     # parametered chunked, not final
        b'chunked; ext=1, chunked',  # parametered chunked, doubled
        b',' * 16,                    # 17 empty members: over the bound
    ])
    def test_te_undeterminable_is_400_and_closes(self, h1_app, te):
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: ' + te + b'\r\n\r\n'
                     b'5\r\nhello\r\n0\r\n\r\n')
        assert r.status == 400
        assert r.closed                  # the next request's boundary is unknown
        assert b'hello' not in r.body    # the application never ran

    def test_te_parametered_chunked_alone_is_501(self, h1_app):
        # The refusal vocabulary stays the server's own: a coding it cannot
        # decode is 501, not 400.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: chunked; ext=1\r\n\r\n'
                     b'5\r\nhello\r\n0\r\n\r\n')
        assert r.status == 501

    def test_te_chunked_alone_runs_the_app(self, h1_app):
        # The control: the one accepted form reaches the application.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: chunked\r\n\r\n'
                     b'5\r\nhello\r\n0\r\n\r\n')
        assert r.status == 200
        assert r.body == b'hello'


@pytest.mark.integration
class TestChunkFramingOnTheWire:
    """Malformed chunk framing must answer 400, not 500 or a silent 200."""

    @pytest.mark.parametrize('size_line', [
        b'-1', b'0x5', b'+0', b'1_0', b' 5', b'5 ', b'5;', b'5;a@b=c',
    ])
    def test_malformed_chunk_size_is_400(self, h1_app, size_line):
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: chunked\r\n\r\n'
                     + size_line + b'\r\nhello\r\n0\r\n\r\n')
        assert r.status == 400, f'{size_line!r} should be 400, got {r.status}'

    def test_chunk_data_spill_is_400(self, h1_app):
        # SMUG-CHUNK-SPILL — data longer than the declared chunk-size.
        r = send_raw('127.0.0.1', h1_app.port,
                     b'POST /echo HTTP/1.1\r\nHost: localhost\r\n'
                     b'Transfer-Encoding: chunked\r\n\r\n'
                     b'5\r\nhelloEXTRA\r\n0\r\n\r\n')
        assert r.status == 400
