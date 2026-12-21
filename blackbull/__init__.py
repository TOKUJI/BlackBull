"""BlackBull public API. MINOR releases may change contracts.

Importing blackbull loads the server stack. Use blackbull.server.ASGIServer
to embed it, or pass a BlackBull instance to an external ASGI host.
Request is a deprecated Connection alias; new code should use Connection.
"""
# Keep implementation imports private; __all__ alone does not hide package attributes.
import logging as _logging
_logging.getLogger('blackbull').addHandler(_logging.NullHandler())

# Runtime version comes from installed metadata; a source-only checkout
# without an install uses the sentinel.
from importlib.metadata import (PackageNotFoundError as _PackageNotFoundError,
                                version as _pkg_version)

try:
    __version__ = _pkg_version('blackbull')
except _PackageNotFoundError:
    __version__ = '0.0.0+unknown'

from .deprecations import BlackBullDeprecationWarning, _warn_deprecated
from .app import BlackBull, serve
from .asgi_app import ASGIApp
from .di import Depends
from .multipart import UploadFile
from .params import Cookie, Form, Header, Query
from .router import RouteInfo, HTTPException, UnprocessableQuery, QUERY
from .validation import ValidationError
from .config import AppConfig
from .headers import Headers
from .request import (
    read_body, read_json, read_text, parse_cookies, cookies_from_headers,
    ClientDisconnected)
from .connection import Connection
from .websocket import WebSocket, WebSocketDisconnect
from .response import (
    Response, JSONResponse, RedirectResponse, StreamingResponse,
    EventSourceResponse, WebSocketResponse, cookie_header,
)
from .event import Event, EventHandler
from .asgi import (
    ResponseStart, ResponseBody, parse_response_event,
    ASGIReceiveEvent, ASGISendEvent, ASGIReceiveCallable, ASGISendCallable,
)
from .middleware.cors import CORS
from .middleware.utils import as_middleware
from .middleware.proxy import TrustedProxy

# Exclude Request from __all__ so import * cannot trigger its deprecation warning.
from .server.listener import InheritedFd, Listener, Tcp, Unix

__all__ = [
    # application + entry points
    'BlackBull', 'serve', 'AppConfig', 'ASGIApp', '__version__',
    # routing
    'RouteInfo', 'HTTPException', 'UnprocessableQuery', 'ValidationError', 'QUERY',
    # request side
    'Connection', 'Headers', 'read_body', 'read_json', 'read_text',
    'parse_cookies', 'cookies_from_headers', 'ClientDisconnected',
    'Header', 'Cookie', 'Query', 'Form', 'UploadFile',
    # response side
    'Response', 'JSONResponse', 'RedirectResponse', 'StreamingResponse',
    'EventSourceResponse', 'WebSocketResponse', 'cookie_header',
    # websocket
    'WebSocket', 'WebSocketDisconnect',
    # dependency injection
    'Depends',
    # events
    'Event', 'EventHandler',
    # ASGI interop
    'ResponseStart', 'ResponseBody', 'parse_response_event',
    'ASGIReceiveEvent', 'ASGISendEvent',
    'ASGIReceiveCallable', 'ASGISendCallable',
    # writing middleware; CORS and TrustedProxy are deprecated here (BBD019)
    'CORS', 'as_middleware', 'TrustedProxy',
    # deprecations
    'BlackBullDeprecationWarning',
    # the sockets a deployment asks for
    'Listener', 'Tcp', 'Unix', 'InheritedFd',
]


def __getattr__(name):
    """Deprecated Request alias for Connection (BBD004).
    """
    if name == 'Request':
        _warn_deprecated('BBD004')
        return Connection
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
