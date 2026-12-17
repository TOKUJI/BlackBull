"""Every deprecation is one registry entry, warned about one way, and listed once.

``docs/reference/deprecations.md`` is compared with the registry here, so the
published list cannot drift from the code.
"""
import ast
import asyncio
import pathlib
import warnings

import pytest

import blackbull
import blackbull.client
import blackbull.fault_injection
import blackbull.middleware
from blackbull import BlackBullDeprecationWarning
from blackbull.deprecations import DEPRECATIONS, table
from blackbull.fault_injection import (
    scenario_h1,
    scenario_h1_server,
    scenario_h2,
    scenario_h2_client,
)
from blackbull.middleware import CORS
from blackbull.middleware.static import StaticFiles
from blackbull.native import DictReceive
from blackbull.response import wrap_native_send

ROOT = pathlib.Path(blackbull.__file__).parent
PAGE = ROOT.parent / 'docs' / 'reference' / 'deprecations.md'
_WARNING_CATEGORIES = {'DeprecationWarning', 'PendingDeprecationWarning', 'FutureWarning',
                       'BlackBullDeprecationWarning'}


def _calls():
    for path in sorted(ROOT.rglob('*.py')):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', None)
                yield path, node, name


def test_no_deprecation_warning_is_raised_outside_the_registry():
    stray = [f'{path.relative_to(ROOT.parent)}:{node.lineno}'
             for path, node, name in _calls()
             if name == 'warn' and path.name != 'deprecations.py'
             and any(isinstance(n, (ast.Name, ast.Attribute))
                     and (n.id if isinstance(n, ast.Name) else n.attr) in _WARNING_CATEGORIES
                     for arg in [*node.args, *(k.value for k in node.keywords)]
                     for n in ast.walk(arg))]
    assert stray == [], 'warn through blackbull.deprecations._warn_deprecated'


def test_every_warning_entry_is_used_and_every_use_is_an_entry():
    used = {node.args[0].value for _path, node, name in _calls()
            if name == '_warn_deprecated' and node.args
            and isinstance(node.args[0], ast.Constant)}
    assert used == {key for key, entry in DEPRECATIONS.items() if entry.warns}


_CLOSING = ('The table is generated from `blackbull/deprecations.py`; a test fails when\n'
            'the two differ.\n')


def test_the_published_list_is_the_registry():
    # Everything after the heading, so no row Markdown would render can slip in.
    section = PAGE.read_text().split('## Current deprecations\n', 1)[1]
    assert section == f'\n{table()}\n\n{_CLOSING}', (
        f'after its heading, {PAGE.relative_to(ROOT.parent)} must hold exactly '
        f'what blackbull.deprecations.table() returns and the closing sentence:\n{table()}')


async def _discard(event):
    pass


async def _request():
    return {'type': 'http.request', 'body': b'', 'more_body': False}


async def _scope_declared(scope, receive, send, call_next):
    await call_next(scope, receive, send)


async def _downstream(conn, receive, send):
    pass


#: entry -> an access that warns, and whether the warning names the caller's line.
TRIGGERS = {
    'BBD001': (lambda: blackbull.middleware.CacheMiddleware, True),
    'BBD002': (lambda: blackbull.middleware.compress, True),
    'BBD004': (lambda: blackbull.Request, True),
    'BBD005': (lambda: blackbull.client.SendBytes, True),
    # Driven by asyncio.run, so the awaiting frame is the event loop's.
    'BBD010': (lambda: asyncio.run(wrap_native_send(_discard)(
        {'type': 'http.response.start', 'status': 200})), False),
    'BBD011': (lambda: asyncio.run(DictReceive(_request)()), False),
    'BBD012': (lambda: blackbull.as_middleware(_scope_declared), True),
    # beartype wraps the annotated WebSocketResponse, which moves a fixed
    # stacklevel off the caller.
    'BBD013': (lambda: blackbull.WebSocketResponse('x'), False),
    'BBD014': (lambda: asyncio.run(StaticFiles(directory='.')({'type': 'http'}, _request,
                                                               _discard)), False),
    'BBD015': (lambda: asyncio.run(CORS()({'type': 'http'}, _request, _discard,
                                          _downstream)), False),
    'BBD016': (lambda: blackbull.fault_injection.StepOp, True),
    'BBD017': (lambda: blackbull.fault_injection.scenario_h2_to_json, True),
    'BBD018': (lambda: blackbull.client.WebSocketH2Session, True),
}


def test_every_warning_entry_has_a_trigger_here():
    assert set(TRIGGERS) == {key for key, entry in DEPRECATIONS.items() if entry.warns}


@pytest.mark.parametrize('key', sorted(TRIGGERS))
def test_a_warning_names_its_entry_the_replacement_and_the_removal(key):
    access, at_caller = TRIGGERS[key]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        access()
    [warning] = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    entry = DEPRECATIONS[key]
    assert warning.category is BlackBullDeprecationWarning
    message = str(warning.message)
    assert f'({key})' in message and entry.removal in message
    if at_caller:
        assert warning.filename == __file__


@pytest.mark.parametrize('module, name', [
    (blackbull.fault_injection, 'StepOp'), (blackbull.fault_injection, 'StepOpH1Server'),
    (blackbull.fault_injection, 'StepOpH2'), (blackbull.fault_injection, 'StepOpH2Client'),
    (scenario_h1, 'StepOp'), (scenario_h1_server, 'StepOpH1Server'),
    (scenario_h2, 'StepOpH2'), (scenario_h2_client, 'StepOpH2Client')])
def test_every_step_op_enum_warns_and_still_works(module, name):
    with pytest.warns(BlackBullDeprecationWarning, match=rf'{name}.*BBD016') as caught:
        enum = getattr(module, name)
    assert caught[0].filename == __file__
    assert enum.__name__ == name and list(enum)


#: (module, deprecated free function, the class whose method replaces it, method)
_JSON_FUNCTIONS = [
    *[(blackbull.fault_injection, f'scenario_{tag}_{method}', cls, method)
      for tag, cls in (('h1_server', scenario_h1_server.ScenarioH1Server),
                       ('h2', scenario_h2.ScenarioH2),
                       ('h2_client', scenario_h2_client.ScenarioH2Client))
      for method in ('to_json', 'from_json')],
    *[(module, f'scenario_{method}', cls, method)
      for module, cls in ((scenario_h1, scenario_h1.Scenario),
                          (scenario_h1_server, scenario_h1_server.ScenarioH1Server),
                          (scenario_h2, scenario_h2.ScenarioH2),
                          (scenario_h2_client, scenario_h2_client.ScenarioH2Client))
      for method in ('to_json', 'from_json')],
]


@pytest.mark.parametrize('module, name, cls, method', _JSON_FUNCTIONS,
                         ids=[f'{m.__name__}.{n}' for m, n, _, _ in _JSON_FUNCTIONS])
def test_every_free_json_function_warns_and_still_works(module, name, cls, method):
    with pytest.warns(BlackBullDeprecationWarning,
                      match=rf'{name} is deprecated; use {cls.__name__}\.{method}\b.*BBD017') as caught:
        function = getattr(module, name)
    assert caught[0].filename == __file__
    scenario = cls(steps=(), name='n')
    text = scenario.to_json()
    argument, result = ((scenario, text) if method == 'to_json' else (text, scenario))
    keyword = 'scenario' if method == 'to_json' else 'src'
    assert function(argument) == function(**{keyword: argument}) == result


def _import_step_op():
    from blackbull.fault_injection import StepOp


def _import_send_bytes():
    from blackbull.fault_injection import SendBytes


def _import_json_function():
    from blackbull.fault_injection import scenario_h2_to_json


@pytest.mark.parametrize('do_import', [_import_step_op, _import_send_bytes,
                                       _import_json_function])
def test_a_from_import_of_a_deprecated_name_warns_once_at_the_caller(do_import):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        do_import()
    found = [w for w in caught if issubclass(w.category, BlackBullDeprecationWarning)]
    assert [w.filename for w in found] == [__file__]
