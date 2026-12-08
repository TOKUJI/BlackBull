"""Query-param resolution in the simplified handler model.

Handler parameters that are neither path params, ``body``, ``scope``,
``Request``, a dataclass body, nor ``Depends(...)`` resolve from
``scope['query_string']`` with the same annotation-coercion rules path
params use.  A default makes the param optional; a missing required param
or a failed coercion surfaces as a 400 (``HTTPException``), never a 500.
"""
import warnings
from http import HTTPStatus
from unittest.mock import AsyncMock

import pytest

from blackbull import BlackBull
from blackbull.router import HTTPException, _adapt_handler
from blackbull.testing import TestClient


def _scope(query: bytes = b'') -> dict:
    return {'type': 'http', 'method': 'GET', 'path': '/', 'headers': [],
            'query_string': query}


async def _qp_page_int(page: int):
    pass


async def _qp_active_bool(active: bool):
    pass


async def _qp_search_q(q: str):
    return {'q': q}


async def _qp_search_page(page: int):
    return {'page': page}


class TestQueryParamResolution:
    @pytest.mark.asyncio
    async def test_unannotated_param_resolves_as_str(self):
        captured = {}
        async def fn(q): captured['q'] = q
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'q=42'), None, AsyncMock())
        assert captured['q'] == '42'
        assert isinstance(captured['q'], str)

    @pytest.mark.asyncio
    async def test_int_param(self):
        captured = {}
        async def fn(page: int): captured['page'] = page
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'page=7'), None, AsyncMock())
        assert captured['page'] == 7
        assert isinstance(captured['page'], int)

    @pytest.mark.asyncio
    async def test_float_param(self):
        captured = {}
        async def fn(ratio: float): captured['ratio'] = ratio
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'ratio=0.5'), None, AsyncMock())
        assert captured['ratio'] == 0.5

    @pytest.mark.asyncio
    @pytest.mark.parametrize('raw,expected', [
        pytest.param(r, True, id=f'bool-true-{r}')
        for r in ['1', 'true', 'yes', 'on', 'True', 'YES']
    ] + [
        pytest.param(r, False, id=f'bool-false-{r}')
        for r in ['0', 'false', 'no', 'off', 'False', 'NO']
    ])
    async def test_bool_true_forms(self, raw, expected):
        captured = {}
        async def fn(active: bool): captured['active'] = active
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(f'active={raw}'.encode()), None, AsyncMock())
        assert captured['active'] is expected

    @pytest.mark.asyncio
    async def test_default_used_when_absent(self):
        captured = {}
        async def fn(q: str, page: int = 1): captured.update(q=q, page=page)
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'q=bull'), None, AsyncMock())
        assert captured == {'q': 'bull', 'page': 1}

    @pytest.mark.asyncio
    async def test_default_overridden_when_present(self):
        captured = {}
        async def fn(page: int = 1): captured['page'] = page
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'page=3'), None, AsyncMock())
        assert captured['page'] == 3

    @pytest.mark.asyncio
    async def test_optional_annotation_missing_gives_none(self):
        captured = {}
        async def fn(limit: int | None = None): captured['limit'] = limit
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b''), None, AsyncMock())
        assert captured['limit'] is None

    @pytest.mark.asyncio
    async def test_optional_annotation_present_coerces(self):
        captured = {}
        async def fn(limit: int | None = None): captured['limit'] = limit
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'limit=9'), None, AsyncMock())
        assert captured['limit'] == 9

    @pytest.mark.asyncio
    @pytest.mark.parametrize('qs,expected', [
        pytest.param(b'q=first&q=second', 'second', id='repeated-key-last-wins'),
        pytest.param(b'q=', '', id='blank-value-empty-string'),
        pytest.param(b'q=hello%20big+world', 'hello big world', id='percent-and-plus-decoding'),
        pytest.param(b'q=bull', 'bull', id='str-param'),
    ])
    async def test_repeated_key_last_occurrence_wins(self, qs, expected):
        captured = {}
        async def fn(q: str): captured['q'] = q
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(qs), None, AsyncMock())
        assert captured['q'] == expected

    @pytest.mark.asyncio
    async def test_query_alongside_path_params(self):
        captured = {}
        async def fn(item_id: int, q: str, page: int = 1):
            captured.update(item_id=item_id, q=q, page=page)
        wrapper = _adapt_handler(fn, '/items/{item_id}')
        scope = _scope(b'q=bull&page=2')
        scope['path_params'] = {'item_id': '5'}
        await wrapper(scope, None, AsyncMock())
        assert captured == {'item_id': 5, 'q': 'bull', 'page': 2}

    @pytest.mark.asyncio
    async def test_missing_query_string_key_entirely(self):
        # scope without a 'query_string' key at all (defensive parity with
        # minimal test scopes) — defaults still apply.
        captured = {}
        async def fn(page: int = 4): captured['page'] = page
        wrapper = _adapt_handler(fn, '/search')
        await wrapper({'type': 'http', 'headers': []}, None, AsyncMock())
        assert captured['page'] == 4


class TestQueryParam400s:
    @pytest.mark.asyncio
    async def test_missing_required_raises_400(self):
        async def fn(q: str): pass
        wrapper = _adapt_handler(fn, '/search')
        with pytest.raises(HTTPException) as exc_info:
            await wrapper(_scope(b''), None, AsyncMock())
        assert exc_info.value.status == HTTPStatus.BAD_REQUEST
        assert 'q' in exc_info.value.detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize('fn,qs', [
        pytest.param(_qp_page_int, b'page=abc', id='int-coercion-failure'),
        pytest.param(_qp_page_int, b'page=', id='blank-int-value'),
        pytest.param(_qp_active_bool, b'active=maybe', id='bool-bad-value'),
    ])
    async def test_int_coercion_failure_raises_400(self, fn, qs):
        wrapper = _adapt_handler(fn, '/search')
        with pytest.raises(HTTPException) as exc_info:
            await wrapper(_scope(qs), None, AsyncMock())
        assert exc_info.value.status == HTTPStatus.BAD_REQUEST

    @pytest.mark.asyncio
    async def test_the_400_names_the_decoded_value(self):
        wrapper = _adapt_handler(_qp_page_int, '/search')
        with pytest.raises(HTTPException) as exc_info:
            await wrapper(_scope(b'page=x%20y'), None, AsyncMock())
        assert "'x y'" in exc_info.value.detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize('qs,path_params,error', [
        pytest.param(b'', {'item_id': '5'}, HTTPException, id='missing-query'),
        pytest.param(b'q=x', {'item_id': 'abc'}, TypeError, id='bad-path'),
    ])
    async def test_a_bind_failure_never_reads_the_body(self, qs, path_params, error):
        async def fn(item_id: int, body, q: str): pass
        wrapper = _adapt_handler(fn, '/items/{item_id}')
        scope = _scope(qs)
        scope['path_params'] = path_params
        unreadable = object()
        with pytest.raises(error):
            await wrapper(scope, unreadable, AsyncMock())


class TestQueryParamRegistration:
    def test_unsupported_annotation_raises_at_registration(self):
        async def fn(x: dict): pass
        with pytest.raises(TypeError, match="cannot resolve parameter 'x'"):
            _adapt_handler(fn, '/search')


    def test_path_param_with_default_warns_shadowing(self):
        async def fn(item_id: int = 3): pass
        with pytest.warns(UserWarning, match='shadow'):
            _adapt_handler(fn, '/items/{item_id}')

    def test_path_param_without_default_does_not_warn(self):
        async def fn(item_id: int): pass
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            _adapt_handler(fn, '/items/{item_id}')

    def test_query_param_never_warns(self):
        async def fn(page: int = 1): pass
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            _adapt_handler(fn, '/search')

    @pytest.mark.asyncio
    async def test_request_name_with_scalar_annotation_is_query_param(self):
        # Spec change: a param named 'request' with a scalar
        # annotation used to be a registration-time TypeError; it is now an
        # ordinary query param.  Request injection still requires the Request
        # annotation or the bare name 'request' (unannotated).
        captured = {}
        async def fn(request: int): captured['request'] = request
        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'request=8'), None, AsyncMock())
        assert captured['request'] == 8

    @pytest.mark.asyncio
    async def test_query_params_do_not_touch_receive(self):
        async def fn(q: str): pass
        called = []

        async def should_not_be_called():
            called.append(True)
            return {'type': 'http.request', 'body': b'', 'more_body': False}

        wrapper = _adapt_handler(fn, '/search')
        await wrapper(_scope(b'q=x'), should_not_be_called, AsyncMock())
        assert called == []


class TestQueryParamsEndToEnd:
    def test_query_params_through_the_full_stack(self):
        app = BlackBull()

        @app.route(path='/search')
        async def search(q: str, page: int = 1, active: bool = False):
            return {'q': q, 'page': page, 'active': active}

        with TestClient(app) as client:
            r = client.get('/search?q=bull&page=2&active=yes')
            assert r.status_code == 200
            assert r.json() == {'q': 'bull', 'page': 2, 'active': True}

    @pytest.mark.parametrize('handler,url', [
        pytest.param(_qp_search_q, '/search', id='missing-required'),
        pytest.param(_qp_search_page, '/search?page=xyz', id='coercion-failure'),
    ])
    def test_missing_required_is_400_not_500(self, handler, url):
        app = BlackBull()
        app.route(path='/search')(handler)

        with TestClient(app) as client:
            r = client.get(url)
            assert r.status_code == 400


class TestPathPlaceholderNamedBody:
    """A ``{body}`` path placeholder wins over the reserved ``body`` name.

    Regression: the plain (zero-overhead-pin) wrapper used to dispatch a
    parameter literally named ``body`` to the request-body branch even when
    ``{body}`` was declared as a path placeholder — binding the request body
    where the extended wrapper (and the path-param classifier, which gives
    path placeholders top precedence) bound the path value.  The two wrappers
    must agree: the placeholder wins.
    """

    def test_body_placeholder_binds_path_value_in_plain_wrapper(self):
        app = BlackBull()

        @app.route(path='/x/{body}')
        async def h(body):
            return f'body={body!r}'

        with TestClient(app) as client:
            r = client.get('/x/abc', content=b'RAW-BODY')
            assert r.status_code == 200
            assert r.text == "body='abc'"

    def test_body_placeholder_binds_path_value_in_extended_wrapper(self):
        app = BlackBull()

        @app.route(path='/y/{body}')
        async def h(body, q: str = 'q'):
            return f'body={body!r} q={q!r}'

        with TestClient(app) as client:
            r = client.get('/y/abc', params={'q': 'Q'}, content=b'RAW-BODY')
            assert r.status_code == 200
            assert r.text == "body='abc' q='Q'"

    def test_bare_body_param_still_binds_request_body(self):
        """Without a ``{body}`` placeholder the reserved ``body`` name keeps
        binding the request body — the fix must not disturb the normal case."""
        app = BlackBull()

        @app.route(path='/normal')
        async def h(body):
            return f'body={body!r}'

        with TestClient(app) as client:
            r = client.get('/normal', content=b'RAW-BODY')
            assert r.status_code == 200
            assert r.text == "body=b'RAW-BODY'"


class TestDeclaredQueryFastPath:
    """The declared-name scanner must agree with the full parse it replaced."""

    @pytest.mark.asyncio
    async def test_percent_encoded_name_matches(self):
        captured = {}
        async def fn(q: str): captured['q'] = q
        await _adapt_handler(fn, '/search')(_scope(b'%71=hello'), None, AsyncMock())
        assert captured['q'] == 'hello'

    @pytest.mark.asyncio
    async def test_extra_fields_are_not_decoded_or_bound(self):
        captured = {}
        async def fn(q: str): captured['q'] = q
        await _adapt_handler(fn, '/search')(_scope(b'q=hello&unused=%zz'), None, AsyncMock())
        assert captured == {'q': 'hello'}

    @pytest.mark.asyncio
    @pytest.mark.parametrize('qs,expected', [
        pytest.param(b'page=7', 7, id='plain-digits'),
        pytest.param(b'page=+7', 7, id='leading-plus'),
        pytest.param(b'page=-7', -7, id='leading-minus'),
        pytest.param(b'page=%37', 7, id='percent-encoded-digit'),
        pytest.param(b'page=1_0', 10, id='underscore-integer'),
        pytest.param(b'page=7 ', 7, id='trailing-space'),
    ])
    async def test_int_coercion_forms_match_the_full_parse(self, qs, expected):
        captured = {}
        async def fn(page: int): captured['page'] = page
        await _adapt_handler(fn, '/search')(_scope(qs), None, AsyncMock())
        assert captured['page'] == expected

    @pytest.mark.asyncio
    async def test_plus_separated_digits_still_fail(self):
        async def fn(page: int): pass
        wrapper = _adapt_handler(fn, '/search')
        with pytest.raises(HTTPException) as exc_info:
            await wrapper(_scope(b'page=1+2'), None, AsyncMock())
        assert exc_info.value.status == HTTPStatus.BAD_REQUEST
