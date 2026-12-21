"""Every deprecation BlackBull announces, and the one way it warns about one.

``docs/reference/deprecations.md`` publishes [`table`][]; a test keeps the page
and this registry equal.
"""
from __future__ import annotations

import importlib
import os
import sys
import warnings
from typing import NamedTuple

#: Frames to look past for ``stacklevel=None``: BlackBull's own (unresolved, as
#: co_filename is), and beartype's.
_INTERNAL = (os.path.dirname(__file__) + os.sep, '<@beartype')
#: importlib's hasattr probe for ``from package import name``; private, so optional.
_FROMLIST_PROBE = getattr(getattr(importlib._bootstrap, '_handle_fromlist', None),
                          '__code__', None)


class BlackBullDeprecationWarning(DeprecationWarning):
    """A BlackBull feature that is going away; the message names its entry."""


class Deprecation(NamedTuple):
    subject: str
    replacement: str
    since: str
    removal: str
    issue: str
    #: False for an announcement with nothing to warn from at runtime.
    warns: bool = True


DEPRECATIONS: dict[str, Deprecation] = {
    'BBD001': Deprecation(
        'blackbull.middleware.CacheMiddleware, CompressionMiddleware and '
        'TrustedProxyMiddleware', 'Cache, Compression and TrustedProxy',
        'v0.28.0', 'no earlier than 2027-05-20', 'BLA-581'),
    'BBD002': Deprecation(
        'the pre-built blackbull.middleware.compress instance',
        'an explicit Compression()', 'v0.28.0', 'no earlier than 2027-05-20',
        'BLA-581'),
    'BBD004': Deprecation(
        'blackbull.Request', 'blackbull.Connection, which has the same members',
        'v0.60.0', 'no earlier than 2027-08-01', 'BLA-582'),
    'BBD005': Deprecation(
        'SendBytes and H2CSendBytes',
        'SendRawBytes (H1CSendRawBytes and H2CSendRawBytes in '
        'blackbull.fault_injection)', 'v0.78.0', 'no earlier than 2027-08-19',
        'BLA-583'),
    'BBD008': Deprecation(
        'the BLACKBULL_* environment variables', 'the same names with the BB_ prefix',
        'v0.82.0', 'no earlier than October 2027', 'BLA-559', warns=False),
    'BBD009': Deprecation(
        'Python 3.11 support', 'Python 3.12 or later', 'v0.82.0',
        'in the first release from October 2027', 'BLA-586', warns=False),
    'BBD010': Deprecation(
        'sending ASGI event dicts from handlers and middleware',
        'Response or NativeResponse for HTTP; the WebSocket object or '
        'NativeWSMessage for WebSocket', 'v0.83.0', 'no earlier than 2027-12-01',
        'BLA-672'),
    'BBD011': Deprecation(
        'reading ASGI event dicts from receive() in handlers and middleware',
        'conn.body(), conn.stream() or read_body(); the WebSocket object',
        'v0.83.0', 'no earlier than 2027-12-01', 'BLA-672'),
    'BBD012': Deprecation(
        'as_middleware on a middleware whose first parameter is scope',
        'native (conn, receive, send, call_next) middleware; wrap the whole app '
        'for ASGI middleware', 'v0.83.0', 'no earlier than 2027-12-01', 'BLA-672'),
    'BBD013': Deprecation(
        'WebSocketResponse', 'ws.send_text(), ws.send_bytes() or ws.send_json()',
        'v0.83.0', 'no earlier than 2027-12-01', 'BLA-672'),
    'BBD014': Deprecation(
        'StaticFiles called as a standalone ASGI app', 'app.static() on a BlackBull app',
        'v0.83.0', 'no earlier than 2027-12-01', 'BLA-588'),
    'BBD015': Deprecation(
        'calling CORS, Compression, TrustedProxy or StaticFiles with a scope dict',
        'register them with app.use() or app.static() on a BlackBull app',
        'v0.83.0', 'no earlier than 2027-12-01', 'BLA-588'),
    'BBD016': Deprecation(
        'StepOp, StepOpH1Server, StepOpH2 and StepOpH2Client, the step tags of '
        'the v1 scenario JSON', 'the step classes, which name each step in the JSON',
        'v0.84.0', 'no earlier than 2027-12-12', 'BLA-584'),
    'BBD017': Deprecation(
        'the scenario_*_to_json and scenario_*_from_json functions',
        'the scenario class methods to_json() and from_json()', 'v0.85.0',
        'no earlier than 2027-12-17', 'BLA-403'),
    'BBD018': Deprecation(
        'blackbull.client.WebSocketH2Session', 'blackbull.client.WebSocketSession',
        'v0.85.0', 'no earlier than 2027-12-17', 'BLA-556'),
    'BBD019': Deprecation(
        'blackbull.CORS and blackbull.TrustedProxy',
        'blackbull.middleware.CORS and blackbull.middleware.TrustedProxy',
        'v0.86.1', 'no earlier than 2027-12-21', 'BLA-805', warns=False),
}


# Unannotated: see tests/unit/test_deprecated_send_bytes_spellings.py::test_the_warning_is_attributed_to_the_callers_line.
def _warn_deprecated(key, what=None, instead=None, stacklevel=2):
    """Warn about entry *key*; *stacklevel* counts from the caller, as in ``warnings.warn``.

    ``stacklevel=None`` names the first frame outside BlackBull and any
    beartype wrapper, for a warning raised below a decorator.  *what* and
    *instead* name the spelling the caller reached, when it is narrower than
    the entry.
    """
    if stacklevel is None:
        stacklevel, frame = 1, sys._getframe(1)
        while frame is not None and frame.f_code.co_filename.startswith(_INTERNAL):
            stacklevel, frame = stacklevel + 1, frame.f_back
    else:
        try:
            frame = sys._getframe(stacklevel)
        except ValueError:      # deeper than the stack, which warn() tolerates
            frame = None
    if frame is not None and frame.f_code is _FROMLIST_PROBE:
        # ``from package import name`` probes with hasattr before the import
        # itself fetches the name, which warns at the caller.
        return
    entry = DEPRECATIONS[key]
    warnings.warn(
        f'{what or entry.subject} is deprecated; use {instead or entry.replacement}. '
        f'Removed {entry.removal} ({key}).',
        BlackBullDeprecationWarning, stacklevel=stacklevel + 1)


def table() -> str:
    """The registry as the Markdown table the deprecations page publishes."""
    rows = ['| ID | Deprecated | Use instead | Since | Removal | Warns | Issue |',
            '|---|---|---|---|---|---|---|']
    rows += [f'| {key} | {e.subject} | {e.replacement} | {e.since} | {e.removal} '
             f'| {"yes" if e.warns else "no"} | {e.issue} |'
             for key, e in DEPRECATIONS.items()]
    return '\n'.join(rows)
