"""Tests for static file serving middleware (P3)
================================================

P3 item: Static file serving middleware — stream files from a directory with
support for Range requests / 206 Partial Content (RFC 7233).

Expected location: blackbull.middleware.static.StaticFiles

StaticFiles is an ASGI callable:
    app = StaticFiles(directory='/var/www/static')
    # mounts as a stand-alone ASGI app or wraps another app
"""

import pathlib
import pytest

from blackbull.headers import Headers


def _scope(method: str = 'GET', path: str = '/',
           headers: dict[str, str] | None = None) -> 'Connection':
    # BlackBull threads a native Connection (not an ASGI scope dict)
    # through the middleware/handler pipeline for HTTP.
    from blackbull.connection import Connection
    raw = [(k.lower().encode(), v.encode())
           for k, v in (headers or {}).items()]
    return Connection(method=method, path=path, raw_path=path.encode(),
                      headers=Headers(raw), type='http')


async def _noop_receive():
    return {'type': 'http.disconnect'}


def _native_collecting_send(events):
    """Send wrapper normalising the native seam away for assertion purposes.

    ``StaticFiles`` is a native producer — it emits ``NativeResponse``.  These
    tests assert on the ASGI event shape (status, headers, body bytes), which
    is what ``to_asgi()`` expands to, so the representation is normalised here
    rather than in every test.  Same convention as
    ``test_middlewares._collect``.
    """
    from blackbull.native import NativeResponse

    async def send(event):
        if isinstance(event, NativeResponse):
            events.extend(event.to_asgi())
        else:
            events.append(event)
    return send


async def _collect(app, scope) -> tuple[dict, bytes]:
    """Run *app* and return (start_event, concatenated_body)."""
    events = []
    send = _native_collecting_send(events)

    await app(scope, _noop_receive, send)
    start = next(e for e in events if e.get('type') == 'http.response.start')
    body = b''.join(e.get('body', b'')
                    for e in events if e.get('type') == 'http.response.body')
    return start, body


@pytest.fixture
def static_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    (tmp_path / 'hello.txt').write_bytes(b'Hello, static world!')
    (tmp_path / 'style.css').write_bytes(b'body { color: red; }')
    sub = tmp_path / 'sub'
    sub.mkdir()
    (sub / 'page.html').write_bytes(b'<html><body>sub</body></html>')
    return tmp_path


# ---------------------------------------------------------------------------
# Basic file serving
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStaticFilesBasic:
    """StaticFiles must serve files from a configured directory."""

    @pytest.mark.parametrize('path,expected', [
        pytest.param('/hello.txt', 200, id='existing-file'),
        pytest.param('/missing.html', 404, id='missing-file'),
    ])
    async def test_existing_file_returns_200(self, static_dir, path, expected):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path=path))
        assert start['status'] == expected, f'Expected {expected}; got {start["status"]}'

    async def test_existing_file_body_matches_content(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        _, body = await _collect(app, _scope(path='/hello.txt'))
        assert body == b'Hello, static world!', (
            f'Expected file content; got {body!r}'
        )

    async def test_subdirectory_file_served(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, body = await _collect(app, _scope(path='/sub/page.html'))
        assert start['status'] == 200, f'Expected 200; got {start["status"]}'
        assert b'sub' in body, f'Expected sub-page content; got {body!r}'

    @pytest.mark.parametrize('path,ctype', [
        pytest.param('/style.css', 'text/css', id='css'),
        pytest.param('/sub/page.html', 'text/html', id='html'),
    ])
    async def test_content_type_css(self, static_dir, path, ctype):
        """CSS files must carry Content-Type: text/css; HTML files must
        carry Content-Type: text/html."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path=path))
        headers = {k.lower(): v.lower() for k, v in start.get('headers', [])}
        assert ctype.encode() in headers.get(b'content-type', b''), (
            f'Expected {ctype}; got {headers.get(b"content-type")!r}'
        )

    @pytest.mark.parametrize('filename,expected_ct', [
        ('asset.woff',  b'font/woff'),
        ('asset.woff2', b'font/woff2'),
        ('asset.webp',  b'image/webp'),
        ('asset.avif',  b'image/avif'),
        ('asset.wasm',  b'application/wasm'),
    ])
    async def test_content_type_web_assets_independent_of_system_db(
            self, static_dir, filename, expected_ct):
        """Common web asset MIME types must resolve correctly even when
        the host's ``/etc/mime.types`` is missing or sparse (e.g.
        ``python:3.13-slim`` containers).  A phase trace attributed
        a 30-60 ms per-request CPU tail on woff2 files to this case:
        no mime entry → ``application/octet-stream`` Content-Type →
        Compression middleware brotli-encoded already-compressed bytes.
        ``blackbull.middleware.static`` registers these at import to
        keep the deployed Content-Type accurate without forcing
        operators to install ``mime-support``."""
        from blackbull.middleware.static import StaticFiles
        (static_dir / filename).write_bytes(b'opaque-bytes' * 200)
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path=f'/{filename}'))
        headers = {k.lower(): v for k, v in start.get('headers', [])}
        assert headers.get(b'content-type') == expected_ct, (
            f'{filename}: expected {expected_ct!r}, '
            f'got {headers.get(b"content-type")!r}'
        )

    async def test_content_length_header_present(self, static_dir):
        """Response must include Content-Length matching the file size."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        headers = {k.lower(): v for k, v in start.get('headers', [])}
        assert b'content-length' in headers, 'Expected Content-Length header'
        assert headers[b'content-length'] == b'20', (
            f'Expected content-length: 20; got {headers.get(b"content-length")!r}'
        )


# ---------------------------------------------------------------------------
# Path traversal security
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStaticFilesPathSecurity:
    """StaticFiles must reject paths that escape the configured directory."""

    @pytest.mark.parametrize('path,label', [
        pytest.param('/../etc/passwd', 'Path traversal', id='plain-dot-dot'),
        pytest.param('/%2F..%2Fetc%2Fpasswd', 'Encoded path traversal',
                     id='encoded-dot-dot'),
    ])
    async def test_path_traversal_dot_dot_rejected(self, static_dir, path, label):
        """Path traversal is rejected."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path=path))
        assert start['status'] in (400, 403, 404), (
            f'{label} must be rejected; got {start["status"]}'
        )

    @pytest.mark.parametrize('path', ['/\x00', '/hello.txt\x00.png'],
                             ids=['nul', 'nul-before-suffix'])
    async def test_a_nul_in_the_path_is_a_bad_request(self, static_dir, path):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path=path))
        assert start['status'] == 400

    async def test_a_nul_on_the_wire_is_a_bad_request(self, static_dir):
        from blackbull import BlackBull
        from tests.harness import served
        app = BlackBull()
        app.static('/static', str(static_dir))
        async with served(app) as s:
            w = await s.wire()
            await w.send(b'GET /static/%00 HTTP/1.1\r\nHost: x\r\n\r\n')
            assert (await w.response()).status == 400

    @pytest.mark.parametrize('target, body', [
        (b'/static/%2541.txt', b'LITERAL'),   # names the file called %41.txt
        (b'/static/%41.txt', b'AAA'),         # names A.txt
    ])
    async def test_the_request_path_is_decoded_once(self, tmp_path, target, body):
        from blackbull import BlackBull
        from tests.harness import served
        (tmp_path / 'A.txt').write_bytes(b'AAA')
        (tmp_path / '%41.txt').write_bytes(b'LITERAL')
        app = BlackBull()
        app.static('/static', str(tmp_path))
        async with served(app) as s:
            w = await s.wire()
            await w.send(b'GET ' + target + b' HTTP/1.1\r\nHost: x\r\n\r\n')
            reply = await w.response()
        assert (reply.status, reply.body) == (200, body)

    async def test_directory_listing_not_served(self, static_dir):
        """Requesting a bare directory path must return 404 (no directory listing)."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/sub/'))
        assert start['status'] in (403, 404), (
            f'Directory listing must not be served; got {start["status"]}'
        )


# ---------------------------------------------------------------------------
# Range requests — RFC 7233
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStaticFilesRangeRequests:
    """StaticFiles must support Range requests per RFC 7233.

    A valid Range: bytes=<start>-<end> request must return:
      - 206 Partial Content
      - Content-Range: bytes <start>-<end>/<total> header
      - Only the requested byte slice in the body
    """

    FILE = b'Hello, static world!'   # 20 bytes

    async def test_range_body_is_correct_slice(self, static_dir):
        """Range: bytes=0-3 body must be the first 4 bytes of the file."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        _, body = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=0-3'})
        )
        assert body == b'Hell', f'Expected b"Hell"; got {body!r}'

    async def test_range_content_range_header(self, static_dir):
        """206 response must include Content-Range: bytes 0-3/20."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=0-3'})
        )
        headers = {k.lower(): v for k, v in start.get('headers', [])}
        assert b'content-range' in headers, 'Expected Content-Range header in 206'
        assert headers[b'content-range'] == b'bytes 0-3/20', (
            f'Expected "bytes 0-3/20"; got {headers.get(b"content-range")!r}'
        )

    async def test_range_content_length_is_slice_size(self, static_dir):
        """Content-Length in a 206 response must equal the slice length, not the
        full file size."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=0-3'})
        )
        headers = {k.lower(): v for k, v in start.get('headers', [])}
        assert headers.get(b'content-length') == b'4', (
            f'Content-Length must be 4 (slice size); got {headers.get(b"content-length")!r}'
        )

    async def test_mid_file_range(self, static_dir):
        """Range: bytes=7-12 must return bytes 7 through 12 inclusive."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        _, body = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=7-12'})
        )
        expected = self.FILE[7:13]
        assert body == expected, f'Expected {expected!r}; got {body!r}'

    async def test_suffix_range(self, static_dir):
        """Range: bytes=-5 (last 5 bytes) must return the file tail."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        _, body = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=-5'})
        )
        assert body == self.FILE[-5:], (
            f'Expected last 5 bytes {self.FILE[-5:]!r}; got {body!r}'
        )

    @pytest.mark.parametrize('cache', [False, True])
    @pytest.mark.parametrize('first', [0, 7, 19])
    @pytest.mark.parametrize('last', [20, 999])
    async def test_range_end_beyond_file_serves_remainder(
            self, static_dir, cache, first, last):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir), cache=cache)
        if cache:
            await _collect(app, _scope(path='/hello.txt'))

        start, body = await _collect(
            app, _scope(path='/hello.txt',
                        headers={'Range': f'bytes={first}-{last}'})
        )

        assert start['status'] == 206
        assert body == self.FILE[first:]
        headers = dict(start['headers'])
        assert headers[b'content-range'] == f'bytes {first}-19/20'.encode()
        assert headers[b'content-length'] == str(len(body)).encode()

    @pytest.mark.parametrize('rng,expected', [
        pytest.param('bytes=0-3', 206, id='in-range-206'),
        pytest.param('bytes=20-20', 416, id='start-at-eof'),
        pytest.param('bytes=20-999', 416, id='start-at-eof-oversized-end'),
        pytest.param('bytes=100-', 416, id='start-beyond-eof-open-end'),
        pytest.param('bytes=100-200', 416, id='out-of-range-416'),
        pytest.param('bytes=-0', 416, id='zero-suffix'),
    ])
    async def test_out_of_range_returns_416(self, static_dir, rng, expected):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': rng})
        )
        assert start['status'] == expected

    @pytest.mark.parametrize('rng,expected', [
        pytest.param('bytes=-5', 200, id='suffix-ignored'),
        pytest.param('bytes=0-0', 416, id='int-range-unsatisfiable'),
    ])
    async def test_range_on_empty_file(self, tmp_path, rng, expected):
        from blackbull.middleware.static import StaticFiles
        (tmp_path / 'empty.txt').write_bytes(b'')
        app = StaticFiles(directory=str(tmp_path))
        start, body = await _collect(
            app, _scope(path='/empty.txt', headers={'Range': rng}))
        assert start['status'] == expected
        assert body == b''

    async def test_no_range_returns_full_file(self, static_dir):
        """Without a Range header the full file must be served with status 200."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, body = await _collect(app, _scope(path='/hello.txt'))
        assert start['status'] == 200
        assert body == self.FILE, f'Expected full file; got {body!r}'


# ---------------------------------------------------------------------------
# Environment-gated serving
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStaticFilesEnv:
    """BLACKBULL_ENV controls whether static files are served."""

    @pytest.mark.parametrize('env,expected,label', [
        pytest.param('production', 404, '404 in production', id='production'),
        pytest.param('development', 200, '200 in development', id='development'),
        pytest.param('test', 200, '200 in test env', id='test-env'),
    ])
    async def test_production_returns_404(self, static_dir, monkeypatch,
                                          env, expected, label):
        monkeypatch.setenv('BLACKBULL_ENV', env)
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        assert start['status'] == expected, f'Expected {label}; got {start["status"]}'

    async def test_production_true_serves_in_production(self, static_dir, monkeypatch):
        monkeypatch.setenv('BLACKBULL_ENV', 'production')
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir), production=True)
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        assert start['status'] == 200


# ---------------------------------------------------------------------------
# app.use() + app.static() integration
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestBlackBullStaticRegistration:
    """app.use() and app.static() register global middleware."""

    async def test_use_registers_global_middleware(self):
        from blackbull import BlackBull
        app = BlackBull()
        sentinel = object()
        app.use(sentinel)
        assert app._global_middlewares == [sentinel]

    async def test_static_roots_tracked(self, static_dir, tmp_path):
        from blackbull import BlackBull
        app = BlackBull()
        other = tmp_path / 'other'
        other.mkdir()
        app.static('/a', str(static_dir))
        app.static('/b', str(other))
        assert len(app._static_roots) == 2

    async def test_static_adds_no_global_middleware(self, static_dir):
        # `app.static()` registers a route, so requests that are not for a
        # static path never run this middleware at all.  Nothing global.
        from blackbull import BlackBull
        app = BlackBull()
        app.static('/assets', str(static_dir))
        assert app._global_middlewares == []

    async def test_prefix_file_served_end_to_end(self, static_dir):
        """/assets/hello.txt is served through the route registered by static()."""
        from blackbull import BlackBull
        from blackbull.testing import TestClient
        app = BlackBull()
        app.static('/assets', str(static_dir))
        with TestClient(app) as client:
            response = client.get('/assets/hello.txt')
        assert response.status_code == 200
        assert response.content == b'Hello, static world!'


# ---------------------------------------------------------------------------
# Precompressed-variant serving
# ---------------------------------------------------------------------------

@pytest.fixture
def precompressed_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    """Static dir with both original and precompressed siblings."""
    (tmp_path / 'app.js').write_bytes(b'console.log("hi");' * 200)
    (tmp_path / 'app.js.br').write_bytes(b'BR-COMPRESSED-BYTES')
    (tmp_path / 'app.js.gz').write_bytes(b'GZ-COMPRESSED-BYTES')
    (tmp_path / 'app.js.zst').write_bytes(b'ZST-COMPRESSED-BYTES')
    # File without precompressed siblings
    (tmp_path / 'manifest.json').write_bytes(b'{}')
    return tmp_path


@pytest.mark.asyncio
class TestSiblingCache:
    """With cache=True, which siblings exist is remembered per file, bounded
    and rechecked after BB_STATIC_STAT_TTL_S."""

    @staticmethod
    async def _encoding(app, path):
        start, _ = await _collect(app, _scope(path=path, headers={'accept-encoding': 'br'}))
        return dict(start['headers']).get(b'content-encoding')

    async def test_a_sibling_added_later_is_served_after_the_ttl(self, tmp_path):
        from unittest.mock import patch

        from blackbull.middleware.static import StaticFiles
        (tmp_path / 'app.js').write_bytes(b'js')
        app = StaticFiles(directory=str(tmp_path), cache=True)
        with patch('blackbull.middleware.static.time.monotonic', return_value=1000.0):
            assert await self._encoding(app, '/app.js') is None
        (tmp_path / 'app.js.br').write_bytes(b'br')
        with patch('blackbull.middleware.static.time.monotonic', return_value=1000.5):
            assert await self._encoding(app, '/app.js') is None
        with patch('blackbull.middleware.static.time.monotonic', return_value=1002.0):
            assert await self._encoding(app, '/app.js') == b'br'

    @pytest.mark.parametrize('others,expected', [
        pytest.param(['b.js'], None, id='within-the-bound-remembered'),
        pytest.param(['b.js', 'c.js'], b'br', id='beyond-the-bound-forgotten'),
    ])
    async def test_the_answers_are_bounded(self, tmp_path, others, expected):
        from blackbull.middleware.static import StaticFiles

        class TwoEntries(StaticFiles):
            _CACHE_MAX_ENTRIES = 2

        for name in ('a.js', *others):
            (tmp_path / name).write_bytes(b'js')
        app = TwoEntries(directory=str(tmp_path), cache=True)
        for name in ('a.js', *others):
            assert await self._encoding(app, '/' + name) is None
        (tmp_path / 'a.js.br').write_bytes(b'br')
        assert await self._encoding(app, '/a.js') == expected


@pytest.mark.asyncio
class TestPrecompressedVariant:
    async def test_serves_br_sibling_when_accept_br(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        start, body = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'br, gzip'}))
        assert start['status'] == 200
        assert body == b'BR-COMPRESSED-BYTES'
        hdrs = dict(start['headers'])
        assert hdrs[b'content-encoding'] == b'br'
        assert hdrs[b'content-type'] == b'text/javascript'    # mime from .js, not .js.br
        assert hdrs[b'vary'] == b'Accept-Encoding'

    async def test_serves_gzip_when_only_gzip_offered(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        start, body = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'gzip'}))
        assert start['status'] == 200
        assert body == b'GZ-COMPRESSED-BYTES'
        hdrs = dict(start['headers'])
        assert hdrs[b'content-encoding'] == b'gzip'

    async def test_prefers_br_over_gzip_when_both_offered(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        start, body = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'gzip, br'}))
        # Server preference br > zstd > gzip overrides client list order
        hdrs = dict(start['headers'])
        assert hdrs[b'content-encoding'] == b'br'
        assert body == b'BR-COMPRESSED-BYTES'

    async def test_falls_through_when_no_sibling_exists(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        # manifest.json has no .br/.gz/.zst sibling
        start, body = await _collect(
            app, _scope(path='/manifest.json',
                        headers={'accept-encoding': 'br, gzip'}))
        assert start['status'] == 200
        assert body == b'{}'
        hdrs = dict(start['headers'])
        assert b'content-encoding' not in hdrs

    async def test_zero_q_value_does_not_match(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        # client offers br but with q=0 (explicitly refuses)
        start, body = await _collect(
            app, _scope(path='/app.js',
                        headers={'accept-encoding': 'br;q=0, gzip'}))
        hdrs = dict(start['headers'])
        assert hdrs[b'content-encoding'] == b'gzip'

    async def test_range_request_skips_sibling(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        # Range requests must be served from the uncompressed file because
        # the encoded sibling has a different size (start/end would be wrong).
        start, body = await _collect(
            app, _scope(path='/app.js',
                        headers={'accept-encoding': 'br',
                                 'range': 'bytes=0-9'}))
        assert start['status'] == 206
        hdrs = dict(start['headers'])
        assert b'content-encoding' not in hdrs
        assert hdrs[b'content-type'] == b'text/javascript'
        assert body == b'console.lo'

    async def test_no_accept_encoding_serves_uncompressed(self, precompressed_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        start, body = await _collect(app, _scope(path='/app.js'))
        hdrs = dict(start['headers'])
        assert b'content-encoding' not in hdrs
        assert hdrs[b'content-type'] == b'text/javascript'
        # uncompressed body is what we wrote
        assert body == b'console.log("hi");' * 200

    async def test_cache_hit_returns_same_sibling(self, precompressed_dir):
        """Opting in to caching (``cache=True``): the second request
        serves the cached body of the first, no re-read from disk."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir), cache=True)
        # First request fills the cache
        start1, body1 = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'br'}))
        # Second request — cache hit
        start2, body2 = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'br'}))
        assert body1 == body2 == b'BR-COMPRESSED-BYTES'
        assert dict(start1['headers'])[b'content-encoding'] == b'br'
        assert dict(start2['headers'])[b'content-encoding'] == b'br'

    async def test_different_encoding_uses_different_cache_entries(self, precompressed_dir):
        """With caching opted in, requesting a different encoding
        than the previously-cached one still serves the right
        sibling (cache key includes the served path)."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir), cache=True)
        # Fill cache with br
        _, body_br = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'br'}))
        # Then request gzip — should hit gzip sibling, not the cached br
        _, body_gz = await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'gzip'}))
        assert body_br == b'BR-COMPRESSED-BYTES'
        assert body_gz == b'GZ-COMPRESSED-BYTES'

    async def test_default_cache_off_no_body_stored(self, precompressed_dir):
        """Default (``cache=False``): the ``_cache`` dict stays empty
        even after multiple requests — every response is freshly read
        from disk."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir))
        assert app._cache_enabled is False
        for _ in range(3):
            _, body = await _collect(
                app, _scope(path='/app.js', headers={'accept-encoding': 'br'}))
            assert body == b'BR-COMPRESSED-BYTES'
        assert len(app._cache) == 0
        assert len(app._sibling_cache) == 0

    async def test_cache_true_populates_cache(self, precompressed_dir):
        """Sanity-check the opt-in: a single request with
        ``cache=True`` leaves an entry in ``_cache``."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(precompressed_dir), cache=True)
        assert app._cache_enabled is True
        await _collect(
            app, _scope(path='/app.js', headers={'accept-encoding': 'br'}))
        assert len(app._cache) == 1


# ---------------------------------------------------------------------------
# ``http.response.pathsend`` extension wiring
# ---------------------------------------------------------------------------

@pytest.fixture
def large_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    """Directory with one file larger than the cache threshold so the
    middleware takes the streaming/pathsend branch."""
    from blackbull.middleware.static import StaticFiles
    large = b'L' * (StaticFiles._CACHE_MAX_BYTES_PER_FILE + 1024)
    (tmp_path / 'big.bin').write_bytes(large)
    return tmp_path


def _scope_with_pathsend(path: str, headers: dict | None = None) -> 'Connection':
    conn = _scope(path=path, headers=headers)
    conn.extensions = {'http.response.pathsend': {}}
    return conn


@pytest.mark.asyncio
class TestStaticFilesPathsend:
    async def test_range_end_beyond_large_file_streams_remainder(self, large_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(large_dir))
        size = (large_dir / 'big.bin').stat().st_size
        first = size - 100
        events = []

        await app(
            _scope_with_pathsend('/big.bin',
                                 headers={'Range': f'bytes={first}-{size + 100}'}),
            _noop_receive, _native_collecting_send(events))

        start = next(e for e in events if e['type'] == 'http.response.start')
        assert start['status'] == 206
        headers = dict(start['headers'])
        assert headers[b'content-range'] == f'bytes {first}-{size - 1}/{size}'.encode()
        assert headers[b'content-length'] == b'100'
        assert all(e['type'] != 'http.response.pathsend' for e in events)
        chunks = [e for e in events if e['type'] == 'http.response.body']
        assert b''.join(e['body'] for e in chunks) == b'L' * 100
        assert chunks[-1]['more_body'] is False

    async def test_emits_pathsend_when_extension_advertised(self, large_dir):
        """Above-cache file + cleartext H1 scope → pathsend event."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(large_dir))
        events: list = []
        send = _native_collecting_send(events)

        await app(_scope_with_pathsend('/big.bin'), _noop_receive, send)

        types = [e.get('type') for e in events]
        assert 'http.response.pathsend' in types
        ps = next(e for e in events if e['type'] == 'http.response.pathsend')
        assert ps['path'].endswith('big.bin')
        # No body events on the pathsend path — the sender takes over.
        assert 'http.response.body' not in types

    async def test_falls_back_to_streaming_when_extension_absent(self, large_dir):
        """No pathsend in scope (TLS or HTTP/2) → chunked streaming."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(large_dir))
        # No 'extensions' key — same as TLS HTTP/1.1.
        start, body = await _collect(app, _scope(path='/big.bin'))
        assert start['status'] == 200
        assert len(body) == StaticFiles._CACHE_MAX_BYTES_PER_FILE + 1024

    async def test_range_request_does_not_use_pathsend(self, large_dir):
        """ASGI pathsend extension has no offset/count — Range requests
        must keep using the chunked streaming path so we honour the
        Content-Range response correctly."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(large_dir))
        events: list = []
        send = _native_collecting_send(events)

        scope = _scope_with_pathsend('/big.bin',
                                     headers={'range': 'bytes=0-99'})
        await app(scope, _noop_receive, send)

        start = next(e for e in events if e['type'] == 'http.response.start')
        assert start['status'] == 206
        assert all(e.get('type') != 'http.response.pathsend' for e in events)

    async def test_small_file_does_not_use_pathsend(self, static_dir):
        """Small files (≤ ``_CACHE_MAX_BYTES_PER_FILE``) stay on the
        in-memory body path even when pathsend is advertised — the body
        is read into memory either way, so there's no point handing
        the file path to the sender for a second open."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        events: list = []
        send = _native_collecting_send(events)

        await app(_scope_with_pathsend('/hello.txt'), _noop_receive, send)

        assert all(e.get('type') != 'http.response.pathsend' for e in events)
        body = b''.join(e.get('body', b'') for e in events
                        if e.get('type') == 'http.response.body')
        assert body == b'Hello, static world!'


# ---------------------------------------------------------------------------
# 1.21c — malformed / unsupported Range must never 500
# ---------------------------------------------------------------------------

def _headers_of(start: dict) -> dict[bytes, bytes]:
    return {k.lower(): v for k, v in start.get('headers', [])}


@pytest.mark.asyncio
class TestStaticFilesMalformedRange:
    """A crafted Range header must be ignored (200) or answered 416 — never 500.

    Bare ``int()`` on the range bounds raised ``ValueError`` out
    of ``_serve`` on inputs like ``bytes=abc-def``.
    """

    FILE = b'Hello, static world!'  # 20 bytes, matches static_dir fixture

    @pytest.mark.parametrize('bad_range', [
        'bytes=abc-def',
        'bytes=1-2-3',
        'bytes=xyz',
        'bytes=',
        'items=0-3',          # non-bytes unit
        'bytes=0-1,5-9',      # multi-range (we don't emit multipart/byteranges)
        'bytes=5-3',          # last-pos before first-pos: invalid, RFC 9110 §14.1.1
        'bytes=+2-5',         # positions are 1*DIGIT: no sign ...
        'bytes=--5',
        'bytes=1_0-12',       # ... no underscore ...
        'bytes=2 - 5',        # ... and no whitespace inside a range-spec
    ])
    async def test_malformed_range_serves_full_200(self, static_dir, bad_range):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, body = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': bad_range})
        )
        assert start['status'] == 200, (
            f'{bad_range!r} must be ignored → 200; got {start["status"]}'
        )
        assert body == self.FILE

    @pytest.mark.parametrize('bad_range', [
        'bytes=-',
        'bytes= - ',
        'bytes=9999999999999999999999-',
        'bytes=0x10-0x20',
        'bytes=\x00-\x01',
    ])
    async def test_odd_range_never_500(self, static_dir, bad_range):
        """The RFC contract is ignore→200 *or* 416, never a crash."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': bad_range})
        )
        assert start['status'] in (200, 416), (
            f'{bad_range!r} must not 500; got {start["status"]}'
        )

    async def test_non_utf8_range_is_ignored(self, static_dir):
        """obs-text is legal in a field value; it is not a range-spec."""
        from blackbull.connection import Connection
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        conn = Connection(method='GET', path='/hello.txt', raw_path=b'/hello.txt',
                          headers=Headers([(b'range', b'bytes=\xff-1')]), type='http')
        start, body = await _collect(app, conn)
        assert start['status'] == 200
        assert body == self.FILE

    async def test_unsatisfiable_range_still_416(self, static_dir):
        """A well-formed but out-of-bounds range stays a 416 (not 200/500)."""
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(
            app, _scope(path='/hello.txt', headers={'Range': 'bytes=100-200'})
        )
        assert start['status'] == 416


# ---------------------------------------------------------------------------
# 1.21d — validators (ETag / Last-Modified) + conditional GET
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestStaticFilesConditional:
    FILE = b'Hello, static world!'

    @pytest.mark.parametrize('cache', [False, True], ids=['no-cache', 'cache'])
    @pytest.mark.parametrize('headers,status', [
        pytest.param('etag', 304, id='304'),
        pytest.param({'Range': 'bytes=100-'}, 416, id='416'),
    ])
    async def test_a_bodiless_answer_reads_no_file(self, static_dir, cache, headers, status):
        import builtins
        from unittest.mock import patch

        from blackbull.middleware.static import StaticFiles
        if headers == 'etag':
            start, _ = await _collect(StaticFiles(directory=str(static_dir)),
                                      _scope(path='/hello.txt'))
            headers = {'If-None-Match': _headers_of(start)[b'etag'].decode()}
        app = StaticFiles(directory=str(static_dir), cache=cache)
        with patch('blackbull.middleware.static.open', create=True,
                   wraps=builtins.open) as spy:
            start, body = await _collect(app, _scope(path='/hello.txt', headers=headers))
        assert (start['status'], body) == (status, b'')
        assert spy.call_count == 0

    async def test_emits_etag_and_last_modified(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        h = _headers_of(start)
        assert b'etag' in h, 'StaticFiles must emit an ETag'
        assert b'last-modified' in h, 'StaticFiles must emit Last-Modified'

    async def test_if_none_match_returns_304(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        etag = _headers_of(start)[b'etag']

        start2, body2 = await _collect(
            app, _scope(path='/hello.txt',
                        headers={'If-None-Match': etag.decode()})
        )
        assert start2['status'] == 304
        assert body2 == b''

    async def test_if_none_match_star_returns_304(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, body = await _collect(
            app, _scope(path='/hello.txt', headers={'If-None-Match': '*'})
        )
        assert start['status'] == 304
        assert body == b''

    async def test_if_modified_since_returns_304(self, static_dir):
        from email.utils import formatdate
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        last_mod = _headers_of(start)[b'last-modified'].decode()

        start2, body2 = await _collect(
            app, _scope(path='/hello.txt',
                        headers={'If-Modified-Since': last_mod})
        )
        assert start2['status'] == 304
        assert body2 == b''

    @pytest.mark.parametrize('headers', [
        pytest.param({'If-None-Match': '"stale-tag"'}, id='if-none-match-mismatch'),
        pytest.param({'If-Modified-Since': 'Thu, 01 Jan 1970 00:00:00 GMT'},
                     id='if-modified-since-old-date'),
        pytest.param({'If-Modified-Since': 'not-a-date'},
                     id='malformed-if-modified-since'),
    ])
    async def test_if_modified_since_old_date_serves_200(self, static_dir, headers):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, body = await _collect(
            app, _scope(path='/hello.txt', headers=headers)
        )
        assert start['status'] == 200
        assert body == self.FILE

    async def test_304_carries_validators(self, static_dir):
        from blackbull.middleware.static import StaticFiles
        app = StaticFiles(directory=str(static_dir))
        start, _ = await _collect(app, _scope(path='/hello.txt'))
        etag = _headers_of(start)[b'etag']
        start2, _ = await _collect(
            app, _scope(path='/hello.txt',
                        headers={'If-None-Match': etag.decode()})
        )
        h = _headers_of(start2)
        assert h.get(b'etag') == etag
        assert b'last-modified' in h
