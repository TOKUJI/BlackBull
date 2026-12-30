"""Exceptions that carry the HTTP status to answer with, and what counts as a failure."""
import asyncio
from http import HTTPStatus


def ends_the_task(exc: BaseException) -> bool:
    """Whether *exc* stops the task that raised it: its own cancellation, Ctrl-C,
    or the closing of a coroutine.  Any other exception is a failure of the
    code that raised it, a ``CancelledError`` of an awaited task included, unless
    the task swallowed a cancellation of its own without ``uncancel()``."""
    if isinstance(exc, asyncio.CancelledError):
        task = asyncio.current_task()
        return task is None or task.cancelling() > 0
    return isinstance(exc, (KeyboardInterrupt, GeneratorExit))


class HTTPException(Exception):
    """An exception carrying the HTTP status the dispatcher should report.

    Raising this from a handler — or from the framework's own request-body
    adapter — makes ``BlackBull._dispatch`` answer with ``status`` instead of
    the generic 500, and (for 4xx) log it quietly as a client error rather
    than dumping a server traceback.  ``detail`` is an optional
    human-readable message surfaced in development-mode error pages.  An
    ``int`` that is no ``HTTPStatus`` is a ``ValueError``.
    """

    def __init__(self, status: HTTPStatus | int, detail: str = ''):
        status = HTTPStatus(status)
        super().__init__(detail or f'{int(status)} {status.phrase}')
        self.status = status
        self.detail = detail
