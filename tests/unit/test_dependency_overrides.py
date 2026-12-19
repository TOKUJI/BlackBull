"""``app.dependency_overrides`` swaps a provider for every route that uses it."""
import pytest

from blackbull import BlackBull, Depends, WebSocket
from blackbull.testing import TestClient, override_dependencies
from blackbull.utils import Scheme


def real_db():
    return 'real'


async def _gen_original():
    yield 'real'


def _sync_fake():
    return 'fake'


async def _async_fake():
    return 'fake'


@pytest.mark.parametrize('original', [real_db, _gen_original], ids=['sync-original', 'gen-original'])
@pytest.mark.parametrize('fake', [_sync_fake, _async_fake], ids=['sync-fake', 'async-fake'])
def test_override_of_any_kind_replaces_the_provider(original, fake):
    app = BlackBull()

    @app.route(path='/')
    async def handler(db=Depends(original)):
        return db

    app.dependency_overrides[original] = fake
    with TestClient(app) as client:
        assert client.get('/').text == 'fake'


@pytest.mark.parametrize('original', [real_db, _gen_original], ids=['sync-original', 'gen-original'])
def test_async_generator_override_is_torn_down_after_the_response(original):
    app = BlackBull()
    events = []

    async def fake():
        try:
            yield 'fake'
        finally:
            events.append('teardown')

    @app.route(path='/')
    async def handler(db=Depends(original)):
        events.append('handler')
        return db

    app.dependency_overrides[original] = fake
    with TestClient(app) as client:
        assert client.get('/').text == 'fake'
    assert events == ['handler', 'teardown']


def test_clearing_the_map_restores_the_provider_on_the_next_request():
    app = BlackBull()

    @app.route(path='/')
    async def handler(db=Depends(real_db)):
        return db

    with TestClient(app) as client:
        app.dependency_overrides[real_db] = _sync_fake
        assert client.get('/').text == 'fake'
        app.dependency_overrides.clear()
        assert client.get('/').text == 'real'


def test_a_cached_provider_override_is_called_once_per_request():
    app = BlackBull()
    calls = []

    def fake():
        calls.append(1)
        return 'fake'

    @app.route(path='/')
    async def handler(a=Depends(real_db), b=Depends(real_db)):
        return f'{a},{b}'

    app.dependency_overrides[real_db] = fake
    with TestClient(app) as client:
        assert client.get('/').text == 'fake,fake'
        assert client.get('/').text == 'fake,fake'
    assert len(calls) == 2


def test_websocket_handler_uses_the_override():
    app = BlackBull()

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def chat(ws: WebSocket, db=Depends(real_db)):
        await ws.accept()
        await ws.send_text(db)
        await ws.close()

    app.dependency_overrides[real_db] = _async_fake
    with TestClient(app) as client, client.websocket_connect('/ws') as ws:
        assert ws.receive_text() == 'fake'


def test_override_dependencies_restores_the_previous_map():
    app = BlackBull()

    def other():
        return 'other'

    @app.route(path='/')
    async def handler(db=Depends(real_db)):
        return db

    app.dependency_overrides[other] = _sync_fake
    with TestClient(app) as client:
        with pytest.raises(RuntimeError), override_dependencies(app, {real_db: _async_fake}):
            assert client.get('/').text == 'fake'
            raise RuntimeError
        assert client.get('/').text == 'real'
    assert app.dependency_overrides == {other: _sync_fake}


def test_override_dependencies_refuses_an_unusable_replacement():
    app = BlackBull()

    def needs_an_argument(x):
        return x

    with pytest.raises(TypeError, match='parameter'), \
            override_dependencies(app, {real_db: needs_an_argument}):
        pass
    assert app.dependency_overrides == {}
