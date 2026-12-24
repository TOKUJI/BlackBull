"""Ownership on failed entry, cancellation and terminal notifications."""
import asyncio
import gc
import ssl
import weakref
from unittest.mock import Mock

import pytest

from blackbull import BlackBull
from blackbull.asgi_app import ASGIApp
from blackbull.client.client import Client
from blackbull.client.http2 import HTTP2Client
from blackbull.connection import mark_disconnected
from blackbull.event import Event, EventDispatcher
from blackbull.grpc import GrpcServiceRegistry, encode_message
from blackbull.server.deadline import Deadline, TICK_S
from blackbull.server.server import LifespanManager
from blackbull.testing.grpc import GrpcTestServer
from blackbull.testing.native import get, post


@pytest.mark.asyncio
@pytest.mark.parametrize(('terminal', 'protocol'), [
    ('request_completed', '1.1'), ('request_completed', '2'),
    ('request_completed', 'grpc'), ('request_disconnected', '1.1'),
    ('request_disconnected', '2'), ('after_handler', 'asgi'),
])
async def test_failed_notification_still_ends_scope(terminal, protocol):
    async def foreign(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})

    if protocol == 'asgi':
        app = ASGIApp(foreign)
    elif protocol == 'grpc':
        app = BlackBull()
        registry = GrpcServiceRegistry()

        @registry.method('/example.Service/Echo')
        async def echo(request, context):
            return request

        app.enable_grpc(registry)
    else:
        app = BlackBull()

        @app.route(path='/')
        async def index(conn):
            if terminal == 'request_disconnected':
                mark_disconnected(conn)
            return 'ok'

    seen = []

    @app.intercept(terminal)
    async def fail(event):
        raise RuntimeError(terminal)

    @app.on('scope_completed', blocking=True)
    async def cleanup(event):
        seen.append(event.name)

    with pytest.raises(RuntimeError, match=terminal):
        if protocol == 'grpc':
            await post(app, '/example.Service/Echo', body=encode_message(b'x'),
                       headers={'content-type': 'application/grpc'}, http_version='2')
        else:
            await get(app, '/', http_version='1.1' if protocol == 'asgi' else protocol)
    assert seen == ['scope_completed']


@pytest.mark.asyncio
async def test_observer_cleanup_cannot_extend_shutdown():
    dispatcher = EventDispatcher(shutdown_timeout=0.02)
    started, release = asyncio.Event(), asyncio.Event()

    async def observe(event):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await release.wait()

    dispatcher.on('shutdown', observe)
    await dispatcher.emit(Event('shutdown'))
    await started.wait()
    closing = asyncio.create_task(dispatcher.aclose())
    try:
        done, _ = await asyncio.wait({closing}, timeout=0.5)
        assert closing in done
        assert not await dispatcher.drain(0.0)
    finally:
        release.set()
        await closing
    assert await dispatcher.drain()


def test_deadlines_fire_on_their_own_live_loop():
    fired = []

    async def arm():
        deadline = Deadline(lambda: fired.append(asyncio.get_running_loop()))
        deadline.arm(0.001)
        return deadline

    with asyncio.Runner() as first, asyncio.Runner() as second:
        one = first.run(arm())
        two = second.run(arm())
        first.run(asyncio.sleep(TICK_S * 2))
        second.run(asyncio.sleep(TICK_S * 2))
        assert fired == [first.get_loop(), second.get_loop()]
        assert one.when() == two.when() == float('inf')


def test_timer_does_not_keep_a_closed_loop_alive():
    async def arm():
        Deadline(lambda: None).arm(60.0)
        return weakref.ref(asyncio.get_running_loop())

    loop = asyncio.run(arm())
    gc.collect()
    assert loop() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('client_type', [HTTP2Client, Client])
@pytest.mark.parametrize('failure', [OSError, asyncio.CancelledError])
@pytest.mark.parametrize('write_number', [1, 2])
async def test_h2_start_failure_closes_transport(monkeypatch, client_type, failure, write_number):
    transport = Mock(spec=asyncio.Transport)
    transport.is_closing.return_value = False
    transport.get_extra_info.return_value.selected_alpn_protocol.return_value = 'h2'
    error = failure('startup')
    transport.write.side_effect = [None] * (write_number - 1) + [error]
    closed = asyncio.Event()

    async def connect(factory, host, port, **kwargs):
        protocol = factory()
        protocol.connection_made(transport)

        def lost():
            protocol.connection_lost(None)
            closed.set()

        transport.close.side_effect = lambda: asyncio.get_running_loop().call_soon(lost)
        return transport, protocol

    monkeypatch.setattr(asyncio.get_running_loop(), 'create_connection', connect)
    with pytest.raises(failure) as raised:
        async with client_type('localhost', 443, ssl=ssl.create_default_context()):
            pytest.fail('startup succeeded')
    assert raised.value is error
    transport.close.assert_called_once()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_cancelled_grpc_startup_reclaims_lifespan():
    app = BlackBull()
    started, stopped = asyncio.Event(), asyncio.Event()

    @app.intercept('app_startup')
    async def startup(event):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    server = GrpcTestServer(app)
    entering = asyncio.create_task(server.__aenter__())
    try:
        await asyncio.wait_for(started.wait(), 2)
        entering.cancel()
        with pytest.raises(asyncio.CancelledError):
            await entering
        assert stopped.is_set()
    finally:
        if not stopped.is_set():
            await server.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_grpc_startup_error_reaches_caller():
    app = BlackBull()

    @app.intercept('app_startup')
    async def startup(event):
        raise ValueError('failed startup')

    with pytest.raises(RuntimeError, match='failed startup') as exc:
        async with GrpcTestServer(app):
            pytest.fail('entered after startup failure')
    assert isinstance(exc.value.__cause__, ValueError)


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_cleanup', [False, True])
async def test_cancel_at_lifespan_handover_releases_started_app(cancel_cleanup):
    app = BlackBull()
    seen = []

    @app.intercept('app_startup')
    async def acquire(event):
        seen.append('started')
        asyncio.get_running_loop().call_soon(owner.cancel, 'entry')

    @app.intercept('app_shutdown')
    async def release(event):
        seen.append('stopped')
        if cancel_cleanup:
            raise asyncio.CancelledError('cleanup')

    async def serve():
        async with LifespanManager(app):
            pytest.fail('entered after cancellation')

    owner = asyncio.create_task(serve())
    with pytest.raises(asyncio.CancelledError, match='entry'):
        await owner
    assert seen == ['started', 'stopped']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [ValueError, asyncio.CancelledError])
async def test_shutdown_failure_still_drains_observers(failure):
    app = BlackBull(observer_shutdown_timeout=0.01)
    started, stopped = asyncio.Event(), asyncio.Event()
    error = failure('shutdown')

    @app.on('app_startup')
    async def observe(event):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            stopped.set()

    @app.intercept('app_shutdown')
    async def fail(event):
        raise error

    with pytest.raises(RuntimeError if failure is ValueError else failure) as caught:
        async with LifespanManager(app):
            await started.wait()
    assert (caught.value.__cause__ if failure is ValueError else caught.value) is error
    assert stopped.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_bounded_handler_reports_late_error_without_waiting(cancel, caplog):
    dispatcher = EventDispatcher()
    started, release = asyncio.Event(), asyncio.Event()
    error = ValueError('late cleanup')

    async def handle(event):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await release.wait()
            raise error

    dispatcher.intercept('example', handle)
    task = asyncio.create_task(dispatcher.emit(Event('example'), timeout=5.0 if cancel else 0.01))
    await asyncio.wait_for(started.wait(), 2)
    try:
        if cancel:
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done
        assert task.cancelled() is cancel
    finally:
        release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert any(r.name == 'blackbull.event' and r.exc_info and r.exc_info[1] is error
               for r in caplog.records)
