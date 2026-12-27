"""Unit tests for the Compression middleware's ``Vary: Accept-Encoding``
emission.

A compressed response's body depends on the request ``Accept-Encoding``;
without ``Vary: Accept-Encoding`` a shared cache may replay the encoded
body to a client that sent ``identity`` / no ``Accept-Encoding``
(RFC 9110 §12.5.5).
"""
from __future__ import annotations

import pytest

from blackbull.middleware.compression import Compression


async def _noop_receive():
    return {'type': 'http.disconnect'}


def _scope(accept: bytes = b'gzip'):
    from blackbull.connection import Connection
    return Connection.from_scope({
        'type': 'http',
        'method': 'GET',
        'path': '/',
        'headers': [(b'accept-encoding', accept)],
    })


def _collecting_send(events):
    """Send wrapper that expands NativeResponse to its ASGI event list.

    The middleware under test is ``@as_middleware``-decorated, so its sends
    are normalised to the H1 native contract (NativeResponse); the tests
    inspect the ASGI event shape, so the seam is normalised away here.
    """
    from blackbull.native import NativeResponse

    async def send(event):
        if isinstance(event, NativeResponse):
            events.extend(event.to_asgi())
        else:
            events.append(event)
    return send


async def _run(mw, body: bytes, resp_headers, accept: bytes = b'gzip') -> dict:
    events: list[dict] = []
    send = _collecting_send(events)

    async def call_next(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': list(resp_headers)})
        await send({'type': 'http.response.body', 'body': body, 'more_body': False})

    await mw(_scope(accept), _noop_receive, send, call_next)
    start = next(e for e in events if e['type'] == 'http.response.start')
    return {'status': start['status'], 'headers': start['headers']}


# A body over the default _MIN_SIZE (100) so compression actually runs.
_BODY = b'the quick brown fox jumps over the lazy dog ' * 20


def _vary_values(headers) -> list[bytes]:
    return [v for k, v in headers if k.lower() == b'vary']


@pytest.mark.asyncio
async def test_compressed_response_emits_vary():
    mw = Compression()
    res = await _run(mw, _BODY, [(b'content-type', b'text/plain')])
    assert res['headers']  # sanity
    assert dict(res['headers']).get(b'content-encoding') == b'gzip'
    varies = _vary_values(res['headers'])
    assert len(varies) == 1
    assert b'accept-encoding' in varies[0].lower()


@pytest.mark.asyncio
async def test_vary_folds_into_existing():
    """An upstream Vary must be extended, not duplicated with a 2nd header."""
    mw = Compression()
    res = await _run(mw, _BODY, [
        (b'content-type', b'text/plain'),
        (b'vary', b'Accept-Language'),
    ])
    varies = _vary_values(res['headers'])
    assert len(varies) == 1, f'expected one folded Vary; got {varies}'
    tokens = {t.strip().lower() for t in varies[0].split(b',')}
    assert tokens == {b'accept-language', b'accept-encoding'}


@pytest.mark.asyncio
async def test_vary_not_duplicated_when_already_present():
    mw = Compression()
    res = await _run(mw, _BODY, [
        (b'content-type', b'text/plain'),
        (b'vary', b'accept-encoding'),
    ])
    varies = _vary_values(res['headers'])
    assert len(varies) == 1
    tokens = [t.strip().lower() for t in varies[0].split(b',')]
    assert tokens.count(b'accept-encoding') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('content_type,compress', [
    (b'IMAGE/PNG; charset=binary', False),
    (b'font/woff', False),
    (b'font/woff2', False),
    (b'application/font-woff', False),
    (b'application/x-gzip', False),
    (b'font/ttf', True),
    (b'text/plain; charset=utf-8', True),
    (b'', True),
])
async def test_content_type_compression_policy(content_type, compress):
    res = await _run(Compression(), _BODY, [(b'content-type', content_type)])
    assert (dict(res['headers']).get(b'content-encoding') == b'gzip') is compress


def _has_vary_accept_encoding(headers) -> bool:
    return any(k.lower() == b'vary' and b'accept-encoding' in v.lower()
               for k, v in headers)


class TestVaryOnCompressibleButUncompressedPaths:
    """1.21f — a *compressible* response must carry ``Vary: Accept-Encoding``
    even on the exit paths that do not actually compress, so a downstream
    shared cache never stores an un-varied entry it then replays to a client
    that does accept an encoding."""

    @pytest.mark.asyncio
    async def test_no_matching_codec_still_varies(self):
        # Client accepts nothing we offer → we forward verbatim (Branch 1).
        mw = Compression()
        res = await _run(mw, _BODY, [(b'content-type', b'text/plain')], accept=b'')
        assert dict(res['headers']).get(b'content-encoding') is None
        assert _has_vary_accept_encoding(res['headers'])

    @pytest.mark.asyncio
    async def test_small_body_still_varies(self):
        # Body under _MIN_SIZE → not compressed, but still compressible (2c).
        mw = Compression()
        res = await _run(mw, b'tiny', [(b'content-type', b'text/plain')], accept=b'gzip')
        assert dict(res['headers']).get(b'content-encoding') is None
        assert _has_vary_accept_encoding(res['headers'])

    @pytest.mark.asyncio
    async def test_executor_at_cap_still_varies(self):
        # Executor-offload cap hit → served uncompressed but must vary (2d).
        mw = Compression(executor_max_inflight=1, executor_threshold=1)
        mw._executor_inflight = 1
        res = await _run(mw, _BODY, [(b'content-type', b'text/plain')], accept=b'gzip')
        assert dict(res['headers']).get(b'content-encoding') is None
        assert _has_vary_accept_encoding(res['headers'])

    @pytest.mark.asyncio
    @pytest.mark.parametrize('ctype,accept', [
        pytest.param(b'image/png', b'gzip', id='uncompressible-type'),
        pytest.param(b'video/mp4', b'', id='no-codec-path'),
    ])
    async def test_uncompressible_content_type_does_not_vary(self, ctype, accept):
        # An already-compressed Content-Type must NOT gain a spurious Vary (2a);
        # branch 1 with an uncompressible type and no codec → no Vary either.
        mw = Compression()
        res = await _run(mw, _BODY, [(b'content-type', ctype)], accept=accept)
        assert not _has_vary_accept_encoding(res['headers'])

    @pytest.mark.asyncio
    async def test_precompressed_response_does_not_vary(self):
        # A pre-existing Content-Encoding means we don't touch the body — and
        # must not add our own Vary (2b).
        mw = Compression()
        res = await _run(mw, _BODY, [
            (b'content-type', b'text/plain'),
            (b'content-encoding', b'br'),
        ], accept=b'gzip')
        assert not _has_vary_accept_encoding(res['headers'])


@pytest.mark.asyncio
@pytest.mark.parametrize('encoding', [b'identity', b'gzip'])
@pytest.mark.parametrize('vary', [b'Accept-Encoding', b'*'])
async def test_existing_vary_passes_uncompressed_response_through(encoding, vary):
    from blackbull.native import NativeResponse

    response = NativeResponse(header=[(b'vary', b'Origin'), (b'vary', vary)], body=b'ok')
    sent = []

    async def send(event):
        sent.append(event)

    async def next_(conn, receive, send):
        await send(response)

    await Compression(min_size=128)(_scope(encoding), _noop_receive, send, next_)
    [result] = sent
    assert result is response


@pytest.mark.asyncio
@pytest.mark.parametrize('vary', [b'Accept-Encoding', b'*'])
async def test_compressing_already_varying_response_keeps_original(vary):
    from blackbull.native import NativeResponse

    fields = [(b'vary', vary), (b'content-length', b'1024')]
    response = NativeResponse(header=fields, body=b'x' * 1024)
    events = []

    async def next_(conn, receive, send):
        await send(response)

    await Compression()(_scope(), _noop_receive, _collecting_send(events), next_)
    assert list(response.header) == fields
    start, body = events
    assert start['headers'].count((b'vary', vary)) == 1
    assert (b'content-encoding', b'gzip') in start['headers']
    assert [v for k, v in start['headers'] if k == b'content-length'] == [str(len(body['body'])).encode()]


class TestMergeVary:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('hdrs_in,hdrs_out', [
        pytest.param([], [(b'vary', b'Accept-Encoding')], id='absent'),
        pytest.param([(b'vary', b'Accept-Language')],
                     [(b'vary', b'Accept-Language, Accept-Encoding')], id='folds-into-existing'),
        pytest.param([(b'vary', b'Accept-Encoding')],
                     [(b'vary', b'Accept-Encoding')], id='no-dup'),
        pytest.param([(b'vary', b'*')],
                     [(b'vary', b'*')], id='star-untouched'),
    ])
    async def test_folds_into_existing(self, hdrs_in, hdrs_out):
        result = await _run(Compression(), b'ok', hdrs_in, accept=b'identity')
        assert result['headers'] == hdrs_out


class TestNoCodecPathForwardsBodiesUntouched:
    """The no-codec send wrapper exists to stamp ``Vary`` on the response
    start.  It must be transparent to everything else — in particular a
    streamed body, whose chunks pass through the wrapper one by one."""

    @pytest.mark.asyncio
    async def test_streamed_body_chunks_are_forwarded_verbatim(self):
        events: list[dict] = []
        send = _collecting_send(events)

        chunks = [b'alpha', b'beta', b'gamma']

        async def call_next(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/plain')]})
            for i, chunk in enumerate(chunks):
                await send({'type': 'http.response.body', 'body': chunk,
                            'more_body': i < len(chunks) - 1})

        # accept=b'' → no codec overlap, so the Vary-only wrapper is in play.
        await Compression()(_scope(b''), _noop_receive, send, call_next)

        bodies = [e for e in events if e['type'] == 'http.response.body']
        assert [e['body'] for e in bodies] == chunks
        assert [e['more_body'] for e in bodies] == [True, True, False]
        # The start event still carries Vary — the wrapper's actual job.
        start = next(e for e in events if e['type'] == 'http.response.start')
        assert _has_vary_accept_encoding(start['headers'])

    @pytest.mark.asyncio
    async def test_unknown_event_types_pass_through(self):
        events: list[dict] = []
        send = _collecting_send(events)

        async def call_next(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/plain')]})
            await send({'type': 'http.response.trailers', 'headers': [(b'x-t', b'1')]})
            await send({'type': 'http.response.body', 'body': b'x', 'more_body': False})

        await Compression()(_scope(b''), _noop_receive, send, call_next)
        trailers = [e for e in events if e['type'] == 'http.response.trailers']
        assert trailers == [{'type': 'http.response.trailers',
                             'headers': [(b'x-t', b'1')]}]
