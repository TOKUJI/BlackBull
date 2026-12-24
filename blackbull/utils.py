"""Shared utilities and enumerations.
"""
from contextvars import copy_context
from enum import StrEnum, auto
from http import HTTPStatus

import asyncio
import sys
import types
from typing import Any


_EAGER_TASKS = sys.version_info >= (3, 12)


def create_eager_task(coro, loop=None):
    loop = loop or asyncio.get_running_loop()
    if _EAGER_TASKS:
        return asyncio.Task(coro, loop=loop, eager_start=True)
    return loop.create_task(coro)


_FINISHED = object()


def start_in_own_context(coro) -> Any:
    """Run *coro*, whose result is dropped, in a copy of the current context.

    It runs at once as far as its first wait.  The caller awaits the rest,
    unless that was the end and this returns ``None``.
    """
    run = copy_context().run
    steps = coro.__await__()
    waited = run(next, steps, _FINISHED)
    return None if waited is _FINISHED else _continue(run, steps, waited)


@types.coroutine
def _continue(run, steps, waited):
    while waited is not _FINISHED:
        thrown = None
        try:
            yield waited
        except BaseException as exc:
            thrown = [exc]
        # Let go of both before the step: a traceback through this frame would
        # make a reference cycle.
        waited = None
        # After the except block, or the step would run as that exception's handler.
        waited = run(_throw, steps, thrown) if thrown else run(next, steps, _FINISHED)


def _throw(steps, thrown):
    try:
        return steps.throw(thrown.pop())
    except StopIteration:
        return _FINISHED


async def in_own_context(coro) -> None:
    """[`start_in_own_context`][], awaited to its end."""
    if (rest := start_in_own_context(coro)) is not None:
        await rest


def is_client_error(status: HTTPStatus | int) -> bool:
    return 400 <= int(status) <= 499


def is_server_error(status: HTTPStatus | int) -> bool:
    return 500 <= int(status) <= 599


async def do_nothing(*args, **kwargs):
    pass


class Scheme(StrEnum):
    """Which of the two request kinds a route serves.

    Passed to ``@app.route(scheme=...)`` and matched against a request's
    ``Connection.type``.  It names the shape of the exchange, not the URL
    scheme: ``http`` covers both plaintext and TLS, and HTTP/1.1, HTTP/2 and
    gRPC alike, because all of them are one request and one response.
    ``websocket`` is the long-lived one, which is why it routes separately.

    A ``StrEnum``, so ``Scheme.http == 'http'`` holds and either spelling can
    be handed to the router.
    """

    http = auto()
    websocket = auto()


def pop_safe(key, source: dict, target: dict, *, new_key=None) -> dict:
    """Move ``source[key]`` into *target* (under *new_key* if given), if present.

    Returns *target* unchanged when *key* is absent from *source*.
    """
    if key in source:
        if new_key:
            target[new_key] = source.pop(key)
        else:
            target[key] = source.pop(key)
    return target


# HTTP/2 client connection preface (RFC 9113 §3.4).
HTTP2 = b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n'
# 0x505249202a20485454502f322e300d0a0d0a534d0d0a0d0a
