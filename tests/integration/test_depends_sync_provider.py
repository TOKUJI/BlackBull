"""A sync Depends provider runs on the event loop thread, not a thread pool."""
import threading

import pytest

from blackbull import BlackBull, Depends
from blackbull.client import HTTP1Client
from tests.harness import served


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_sync_provider_runs_on_the_handler_thread():
    app = BlackBull()

    def provider():
        return threading.get_ident()

    @app.route(path='/')
    async def handler(tid=Depends(provider)):
        return {'same': tid == threading.get_ident()}

    async with (served(app) as server,
                HTTP1Client('127.0.0.1', server.server.port) as client):
        response = await client.request('GET', '/')
    assert response.body == b'{"same": true}'
