"""Regex routes at registration: URL reversal and OpenAPI."""
import re

import pytest

from blackbull import BlackBull
from blackbull.openapi import generate_spec


def test_regex_route_has_no_reverse_template():
    app = BlackBull()

    @app.route(path=re.compile(r'^/items/(?P<n>\d+)$'), name='item')
    async def item(n: int):
        return str(n)

    with pytest.raises(ValueError, match='regex'):
        app.url_path_for('item', n=1)


def test_openapi_leaves_out_regex_routes():
    app = BlackBull()

    @app.route(path=re.compile(r'^/items/(?P<item_id>\d+)$'))
    async def item(item_id: int):
        return str(item_id)

    @app.route(path='/plain/{item_id}')
    async def plain(item_id: int):
        return str(item_id)

    spec = generate_spec(app)
    assert list(spec['paths']) == ['/plain/{item_id}']
    osv = pytest.importorskip('openapi_spec_validator')
    osv.validate(spec)
