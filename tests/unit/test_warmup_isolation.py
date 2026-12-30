"""What a warm-up hook leaves behind does not reach the workers, and nothing it does stops the start."""
import asyncio
import gc
import ssl
import time

import pytest

from blackbull import BlackBull, Connection, Headers, Response
from blackbull.env import reset_settings_cache
from blackbull.server.warmup import run_warmup, warmup_inline
from blackbull.testing import TestClient
from tests.unit.test_warmup import _server_ssl_context


@pytest.fixture(autouse=True)
def _thaw_after():
    yield
    gc.unfreeze()


@pytest.fixture
def budget(monkeypatch):
    monkeypatch.setenv('BB_WARMUP_BUDGET_S', '0.2')
    reset_settings_cache()
    yield
    monkeypatch.undo()
    reset_settings_cache()


def _request(**fields) -> Connection:
    return Connection(**{'method': 'GET', 'path': '/', 'raw_path': b'/', 'headers': Headers([]), **fields})


def _run(app, inline):
    if inline:
        asyncio.run(warmup_inline(app))
    else:
        run_warmup(app)


# -- what is left behind ------------------------------------------------------

def test_no_task_of_a_hook_outlives_the_warm_up_loop():
    app, tasks = BlackBull(), []

    @app.on('request_completed')
    async def audit(event):
        tasks.append(asyncio.current_task())
        await asyncio.sleep(60)

    @app.route(path='/')
    async def home():
        return b'ok'

    @app.on_warmup
    async def warm(app):
        tasks.append(asyncio.create_task(asyncio.sleep(60)))
        await app.warm_request(_request(), n=2)
        await asyncio.sleep(0)

    run_warmup(app)
    assert len(tasks) == 3 and all(task.cancelled() for task in tasks)

    async def stop():
        started = time.monotonic()
        assert await app.drain_events(timeout=2.0)
        return time.monotonic() - started

    assert asyncio.run(stop()) < 1


def test_the_loop_of_the_app_is_the_one_that_serves():
    app = BlackBull()

    @app.on_warmup
    async def warm(app):
        assert app.loop is asyncio.get_running_loop()

    @app.route(path='/')
    async def home():
        return str(app.loop is asyncio.get_running_loop())

    run_warmup(app)
    for _ in range(2):
        with TestClient(app) as client:
            assert client.get('/').text == 'True'


# -- the budget ---------------------------------------------------------------

@pytest.mark.parametrize('inline', [False, True])
@pytest.mark.parametrize('kind', ['tidies up', 'goes on', 'waits for ever'])
def test_a_hook_that_outlasts_its_budget_does_not_hold_up_the_start(kind, inline, budget, caplog):
    app = BlackBull()

    @app.on_warmup
    async def warm(app):
        try:
            await asyncio.sleep(60)
        finally:
            if kind == 'tidies up':
                await asyncio.sleep(60)
            while kind == 'goes on':
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    pass

    started = time.monotonic()
    if inline:
        # Not asyncio.run, which would itself wait for the hook that goes on.
        loop = asyncio.new_event_loop()
        loop.run_until_complete(warmup_inline(app))
    else:
        run_warmup(app)
    assert time.monotonic() - started < 2
    assert len([r for r in caplog.records if 'budget' in r.getMessage()]) == 1


# -- a synthetic request ------------------------------------------------------

@pytest.mark.parametrize('inline', [False, True])
def test_a_warm_request_ends_like_a_real_one(inline):
    app, seen = BlackBull(), []

    @app.route(path='/until', methods=['POST'])
    async def until(conn, receive, send):
        while (event := await receive())['type'] != 'http.disconnect':
            seen.append(event['body'])
        await send(Response(b''))

    @app.route(path='/listens', methods=['POST'])
    async def listens(conn, receive, send):
        body = await conn.body()
        seen.append((body, (await asyncio.create_task(receive()))['type']))
        await send(Response(b''))

    @app.on_warmup
    async def warm(app):
        async with asyncio.timeout(2):
            for path in ('/until', '/listens'):
                await app.warm_request(_request(method='POST', path=path), body=b'abc')

    _run(app, inline)
    assert seen == [b'abc', (b'abc', 'http.disconnect')]


def test_a_warm_request_keeps_the_connection_it_was_given():
    app, seen = BlackBull(), []
    state = {'user': 'alice'}

    @app.route(path='/')
    async def home(conn):
        seen.append((conn.client, conn.server, conn.root_path, dict(conn.state)['user']))
        conn.state['user'] = 'changed'

    @app.on_warmup
    async def warm(app):
        await app.warm_request(_request(client=('10.0.0.1', 5), server=('a', 80),
                                        root_path='/api', state=state), n=2)

    run_warmup(app)
    assert seen == [(('10.0.0.1', 5), ('a', 80), '/api', 'alice')] * 2
    assert state == {'user': 'alice'}


# -- TLS ----------------------------------------------------------------------

@pytest.mark.parametrize('hooks', [0, 1])
def test_every_context_is_warmed_with_or_without_a_hook(hooks, monkeypatch, caplog):
    monkeypatch.setenv('BB_WARMUP_TLS_N', '3')
    reset_settings_cache()
    app = BlackBull()
    if hooks:
        @app.on_warmup
        async def warm(app):
            pass
    first, second, mutual = (_server_ssl_context() for _ in range(3))
    mutual.verify_mode = ssl.CERT_REQUIRED
    try:
        run_warmup(app, [first, second, mutual, first])
    finally:
        monkeypatch.undo()
        reset_settings_cache()
    assert [c.session_stats()['accept_good'] for c in (first, second, mutual)] == [3, 3, 0]
    assert not [r for r in caplog.records if r.levelname == 'WARNING']
