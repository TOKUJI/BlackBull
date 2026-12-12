"""Exceptions that carry the HTTP status to answer with."""
from http import HTTPStatus


class HTTPException(Exception):
    """An exception carrying the HTTP status the dispatcher should report.

    Raising this from a handler — or from the framework's own request-body
    adapter — makes ``BlackBull._dispatch`` answer with ``status`` instead of
    the generic 500, and (for 4xx) log it quietly as a client error rather
    than dumping a server traceback.  ``detail`` is an optional
    human-readable message surfaced in development-mode error pages.
    """

    def __init__(self, status: HTTPStatus, detail: str = ''):
        super().__init__(detail or f'{int(status)} {status.phrase}')
        self.status = status
        self.detail = detail
