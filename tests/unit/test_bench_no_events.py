import runpy

import pytest

from blackbull.event import EventDispatcher
from blackbull.testing import native


@pytest.mark.asyncio
async def test_no_events_preserves_native_responses_and_skips_guards(monkeypatch):
    async def responses(app):
        for path in ('/plaintext', '/json', '/missing'):
            response = await native.get(app, path)
            yield response.status, tuple(response.headers), response.body

    monkeypatch.delenv('BB_NO_EVENTS', raising=False)
    app = runpy.run_module('bench.apps.native_app')['app']
    normal = [r async for r in responses(app)]
    assert [r[0] for r in normal] == [200, 200, 404]
    monkeypatch.setenv('BB_NO_EVENTS', '1')
    bare = runpy.run_module('bench.apps.native_app')['app']
    calls = []
    for name in ('has_listeners', 'has_any_listeners'):
        monkeypatch.setattr(EventDispatcher, name, lambda *args: calls.append(args))
    assert [r async for r in responses(bare)] == normal
    assert not calls
    assert [r async for r in responses(app)] == normal
    assert calls
