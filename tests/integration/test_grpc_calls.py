"""How a gRPC call is answered on the wire: one status, in the shape the specification
gives it, whatever the handler does."""
import asyncio
import logging

import grpc
import pytest

from blackbull import BlackBull
from blackbull.grpc import GrpcServiceRegistry, GrpcStatus, decode_messages, encode_message
from tests.harness import served
from tests.integration.test_connection_close import LOOPS
from tests.integration.test_h2_send_order import WINDOW, Client, time_limit  # noqa: F401

pytestmark = pytest.mark.integration

FIELDS = [('content-type', 'application/grpc'), ('te', 'trailers')]
SHAPES = pytest.mark.parametrize('streaming', [False, True], ids=['unary', 'streaming'])


def _app(handler, *, streaming=False, client_streaming=False):
    app, registry = BlackBull(), GrpcServiceRegistry()

    async def ok(request, context):
        return b'ok'

    async def stream(request, context):
        yield await handler(request, context)

    registry.add_method('/s.S/M', stream if streaming else handler, client_streaming=client_streaming)
    registry.add_method('/s.S/Ok', ok)
    app.enable_grpc(registry)
    return app


async def _call(client, stream, fields=(), body=None, path='/s.S/M'):
    await client.post(stream, path, encode_message(b'') if body is None else body, fields=[*FIELDS, *fields])
    assert await client.finish(stream) == 'end'


def _answer(client, stream):
    """(status, message, the fields of the status, the messages), and the shape checked."""
    head, trailers = client.heads[stream], client.trailers.get(stream)
    assert head[':status'] == '200' and head['content-type'] == 'application/grpc'
    body = bytes(client.body.get(stream, b''))
    if trailers is None:
        assert stream not in client.body                    # Trailers-Only: not even an empty DATA
        trailers = head
    else:
        assert 'grpc-status' not in head
    return (int(trailers['grpc-status']), trailers.get('grpc-message', ''), trailers,
            [message for _, message in decode_messages(body)])


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


# -- what the handler does wrong ----------------------------------------------

async def _wrong_metadata_type(context):
    context.set_trailing_metadata([('k', 1)])


async def _broken_metadata(context):
    context.set_trailing_metadata([('k', 'a\nb')])


async def _bad_name(context):
    context.set_trailing_metadata([('k k', 'v')])


async def _text_for_binary(context):
    context.set_trailing_metadata([('k-bin', 'text')])


async def _surrogate(context):
    context.set_details('\udc80')


async def _abort_with(context, details):
    context.abort(GrpcStatus.NOT_FOUND, details)


async def _raises(context):
    raise ValueError('/etc/secret')


async def _times_out(context):
    raise TimeoutError('/etc/secret')


FAULTS = pytest.mark.parametrize('fault', [
    _wrong_metadata_type, _broken_metadata, _bad_name, _text_for_binary, _surrogate,
    lambda context: _abort_with(context, ValueError('/etc/secret')), lambda context: _abort_with(context, b'x'),
    lambda context: _abort_with(context, 5), _raises, _times_out,
], ids=['a number', 'a line break', 'a space in the name', 'text for -bin', 'a surrogate',
        'abort with an exception', 'abort with bytes', 'abort with a number', 'raises', 'times out'])


@SHAPES
@FAULTS
@pytest.mark.parametrize('fields', [(), [('grpc-timeout', '5S')]], ids=['', 'with a deadline'])
def test_a_fault_of_the_handler_is_unknown_to_the_client_and_logged(fault, streaming, fields, caplog):
    async def handler(request, context):
        await fault(context)
        return b'late'

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1, fields)
            status, message, _, messages = _answer(client, 1)
            assert (status, messages) == (GrpcStatus.UNKNOWN, [])
            assert message and 'secret' not in message
            assert 1 not in client.trailers             # one HEADERS with END_STREAM
            await _call(client, 3, path='/s.S/Ok')
            assert _answer(client, 3)[0] == 0

    asyncio.run(main())
    [record] = _errors(caplog)
    assert record.exc_info


@SHAPES
@pytest.mark.parametrize('attribute, value', [('details', '\udc80'), ('details', b'x'), ('code', 'x')])
def test_an_assigned_status_that_cannot_be_sent_is_unknown(attribute, value, streaming, caplog):
    async def handler(request, context):
        setattr(context, attribute, value)
        return b'late'

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            assert _answer(client, 1)[0] == GrpcStatus.UNKNOWN

    asyncio.run(main())
    assert len(_errors(caplog)) == 1


@SHAPES
@pytest.mark.parametrize('early', [True, False], ids=['initial', 'trailing'])
@pytest.mark.parametrize('name', ['grpc-status', 'Grpc-Message', b'content-type', 'content-length',
                                  'grpc-encoding', 'grpc-accept-encoding'])
def test_metadata_cannot_contradict_the_call(name, early, streaming):
    async def handler(request, context):
        with pytest.raises(ValueError):
            if early:
                await context.send_initial_metadata([(name, '0')])
            else:
                context.set_trailing_metadata([(name, '0')])
        context.abort(GrpcStatus.NOT_FOUND, 'gone')

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            assert _answer(client, 1)[:2] == (GrpcStatus.NOT_FOUND, 'gone')
            assert client.heads[1]['content-type'] == 'application/grpc'

    asyncio.run(main())


@pytest.mark.parametrize('signature', ['unary', 'streaming'])
def test_a_handler_that_cannot_be_called_is_unknown_and_logged(signature, caplog):
    async def unary(request):
        return b''

    async def streaming(request):
        yield b''

    app, registry = BlackBull(), GrpcServiceRegistry()
    registry.add_method('/s.S/M', unary if signature == 'unary' else streaming)
    app.enable_grpc(registry)

    async def main():
        async with served(app) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            status, message, _, _ = _answer(client, 1)
            assert status == GrpcStatus.UNKNOWN and 'argument' not in message

    asyncio.run(main())
    assert len(_errors(caplog)) == 1


@SHAPES
def test_a_response_that_is_no_bytes_is_internal_and_logged(streaming, caplog):
    async def handler(request, context):
        return 'text'

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            assert _answer(client, 1)[0] == GrpcStatus.INTERNAL

    asyncio.run(main())
    assert len(_errors(caplog)) == 1


def test_what_the_handler_means_to_say_reaches_the_client(caplog):
    async def handler(request, context):
        context.set_trailing_metadata([('text', 'é'.encode().hex()), (b'octets', b'v'), ('raw-bin', b'\0\xff')])
        context.abort(GrpcStatus.NOT_FOUND, 'no such é')

    async def main():
        async with served(_app(handler)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            status, message, fields, _ = _answer(client, 1)
            assert (status, message) == (GrpcStatus.NOT_FOUND, 'no such %C3%A9')
            assert (fields['text'], fields['octets'], fields['raw-bin']) == ('c3a9', 'v', 'AP8')

    asyncio.run(main())
    assert not _errors(caplog)


# -- the first HEADERS --------------------------------------------------------

@SHAPES
@pytest.mark.parametrize('then', ['abort', 'return'])
def test_the_head_is_whole_after_refused_initial_metadata(streaming, then):
    async def handler(request, context):
        with pytest.raises((TypeError, ValueError)):
            await context.send_initial_metadata([('k', 'a\nb')])
        if then == 'abort':
            context.abort(GrpcStatus.NOT_FOUND, 'gone')
        return b'fine'

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1)
            status, _, _, messages = _answer(client, 1)
            assert (status, messages) == ((GrpcStatus.NOT_FOUND, []) if then == 'abort' else (0, [b'fine']))
            assert 'k' not in client.heads[1]

    asyncio.run(main())


@SHAPES
def test_a_deadline_that_passes_as_the_answer_starts_leaves_a_whole_response(streaming):
    async def handler(request, context):
        loop = asyncio.get_running_loop()
        until = loop.time() + context.time_remaining() - next(before)
        while loop.time() < until:
            pass
        return b'x'

    before = iter([n * 2e-6 for n in range(300)])

    async def main():
        async with served(_app(handler, streaming=streaming)) as server:
            client = Client(await server.wire())
            await client.start()
            await client.allow(0, 1 << 24)
            for stream in range(1, 601, 2):
                await _call(client, stream, [('grpc-timeout', '1m')])
                assert _answer(client, stream)[0] in (0, GrpcStatus.DEADLINE_EXCEEDED)

    asyncio.run(main())


@pytest.mark.parametrize('ends', [False, True], ids=['still sending', 'has sent'])
@pytest.mark.parametrize('early', [False, True], ids=['refused', 'refused after metadata'])
def test_a_call_refused_while_the_client_sends_stops_it(ends, early):
    async def handler(request_iter, context):
        async for _ in request_iter:
            if early:
                await context.send_initial_metadata([('k', 'v')])
            context.abort(GrpcStatus.PERMISSION_DENIED, 'no')

    async def main():
        async with served(_app(handler, client_streaming=True)) as server:
            client = Client(await server.wire())
            await client.start()
            await client.get(1, '/s.S/M', end=False, method='POST', fields=FIELDS)
            await client.data(1, encode_message(bytes(100)), end=ends)
            assert await client.finish(1) == 'end'
            assert _answer(client, 1)[0] == GrpcStatus.PERMISSION_DENIED
            assert (1 in client.trailers) is early
            async with asyncio.timeout(1):
                if not ends:
                    await client.read(lambda: client.stopped)
            await _call(client, 3, path='/s.S/Ok')
            assert client.stopped == (set() if ends else {1})

    asyncio.run(main())


def test_grpcio_s_asyncio_client_sees_why_it_was_refused():
    async def handler(request_iter, context):
        context.abort(GrpcStatus.PERMISSION_DENIED, 'no')

    async def main():
        async with served(_app(handler, client_streaming=True)) as server:
            async with grpc.aio.insecure_channel(f'127.0.0.1:{server.server.port}') as channel:
                call = channel.stream_unary('/s.S/M')
                for _ in range(40):
                    with pytest.raises(grpc.aio.AioRpcError) as refused:
                        await call(iter([bytes(100_000)] * 2))
                    assert refused.value.code() is grpc.StatusCode.PERMISSION_DENIED

    asyncio.run(main())


# -- the request --------------------------------------------------------------

@pytest.mark.parametrize('encoding,status', [
    (None, GrpcStatus.INTERNAL), ('identity', GrpcStatus.INTERNAL), ('deflate', GrpcStatus.UNIMPLEMENTED)])
def test_a_compressed_message_needs_its_encoding(encoding, status):
    async def handler(request, context):
        return b''

    async def main():
        async with served(_app(handler)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1, [('grpc-encoding', encoding)] if encoding else [],
                        encode_message(b'x', compressed=True))
            assert _answer(client, 1)[0] == status

    asyncio.run(main())


def test_binary_metadata_is_decoded():
    seen = []

    async def handler(request, context):
        seen.append((context.metadata(b'm-bin'), context.metadata(b'none-bin', b'd'),
                     [(k, v) for k, v in context.invocation_metadata() if k.endswith(b'-bin') or k == b'plain']))
        return b''

    async def main():
        async with served(_app(handler)) as server:
            client = Client(await server.wire())
            await client.start()
            await _call(client, 1, [('m-bin', 'AP8'), ('plain', 'AP8'), ('two-bin', 'AP8=,YQ, YWI='), ('m-bin', ''),
                                    ('bad-bin', '!')])

    asyncio.run(main())
    assert seen == [(b'\0\xff', b'd', [
        (b'm-bin', b'\0\xff'), (b'plain', b'AP8'), (b'two-bin', b'\0\xff'), (b'two-bin', b'a'),
        (b'two-bin', b'ab'), (b'm-bin', b''), (b'bad-bin', b'!')])]


def test_grpcio_s_binary_metadata_comes_and_goes_as_octets():
    async def handler(request, context):
        context.set_trailing_metadata([('back-bin', context.metadata(b'm-bin')), ('text', 'plain')])
        return b''

    async def main():
        async with served(_app(handler)) as server:
            async with grpc.aio.insecure_channel(f'127.0.0.1:{server.server.port}') as channel:
                call = channel.unary_unary('/s.S/M')(b'', metadata=[('m-bin', b'\0\xffx')])
                await call
                assert dict(await call.trailing_metadata()) == {'back-bin': b'\0\xffx', 'text': 'plain'}

    asyncio.run(main())


def test_the_peer_of_a_unix_socket(tmp_path):
    from blackbull.server import Server
    from blackbull.server.listener import Listener, Unix
    from tests.harness import running
    seen = []

    async def handler(request, context):
        seen.append(context.peer())
        return b''

    async def main():
        path = tmp_path / 's'
        server = Server(_app(handler), listeners=[Listener(Unix(str(path)))])
        async with running(server):
            async with grpc.aio.insecure_channel(f'unix:{path}') as channel:
                await channel.unary_unary('/s.S/M')(b'')

    asyncio.run(main())
    assert seen == ['unix:']


# -- a stream whose client pauses ---------------------------------------------

@LOOPS
@pytest.mark.parametrize('every', [0, 0.004], ids=['at once', 'now and then'])
def test_a_stream_that_could_not_be_sent_does_not_end_well(run, every, time_limit):  # noqa: F811
    time_limit(0.5)
    ended = asyncio.Event()

    async def stream(request, context):
        try:
            for _ in range(2000):
                yield bytes(1000)
                await asyncio.sleep(every)
        finally:
            ended.set()

    app, registry = BlackBull(), GrpcServiceRegistry()
    registry.add_method('/s.S/M', stream, streaming=True)
    app.enable_grpc(registry)

    async def main():
        async with served(app) as server:
            client = Client(await server.wire())
            await client.start()
            await client.post(1, '/s.S/M', encode_message(b''), fields=FIELDS)
            await asyncio.wait_for(ended.wait(), 3)         # though no credit has come
            await client.allow(0, 1 << 24)
            await client.allow(1, 1 << 24)
            end = await client.finish(1)
            assert end != 'end' or client.trailers[1]['grpc-status'] != '0'
            assert len(client.body[1]) <= WINDOW            # nothing behind the part that was cut

    run(main())
