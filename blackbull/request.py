"""Request-body and cookie helpers.

read_body buffers; use streaming for bodies that should not accumulate.
read_json returns None for an empty or invalid body. Request is a deprecated
Connection alias, not an independent request model.
"""
import asyncio
import json
from typing import Any, AsyncIterator

from .asgi import ASGIEvent
from .native import ReceiveChannel, raw_receive


class ClientDisconnected(Exception):
    """Raised when the client disconnects before the request body is complete,
    and by ``send`` once a write has found the client gone.

    ASGI signals a mid-body disconnect with an ``http.disconnect`` event that
    carries no ``body``/``more_body`` keys.  Treating it as end-of-message
    would return a *truncated* upload as if it were whole, so
    [`read_body`][] raises this instead — the handler must not process a
    partial body as complete.  The ``partial`` attribute holds whatever body
    bytes had arrived before the disconnect.
    """

    def __init__(self, partial: bytes = b''):
        super().__init__('client disconnected before the request body completed')
        self.partial = partial


def client_gone(reason: str) -> ClientDisconnected:
    exc = ClientDisconnected()
    exc.args = (reason,)
    return exc


class OneReader:
    """A body read by one task at a time; the others wait for the read to end.

    A read sets ``_reading``, and when it ends clears it and calls
    ``_pass_turn`` if ``_turn`` is set.
    """

    _reading = False
    _turn: asyncio.Future | None = None

    async def _next_turn(self) -> None:
        """Wait until the read underway ends; another may begin before this returns."""
        if self._turn is None:
            self._turn = asyncio.get_running_loop().create_future()
        await asyncio.shield(self._turn)

    def _pass_turn(self) -> None:
        turn, self._turn = self._turn, None
        if turn is not None:
            turn.set_result(None)


async def read_body(receive: ReceiveChannel) -> bytes:
    """Read the complete request body from *receive*, native or ASGI.

    Raises [`ClientDisconnected`][] if an ``http.disconnect`` arrives
    before the body is complete, so a truncated upload is never silently
    returned as if whole.  A call that is cancelled drops what it had read;
    ``Connection.body()`` keeps it.
    """
    chunks: list[bytes] = []
    await collect_body(receive, chunks)
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


async def collect_body(receive: ReceiveChannel, chunks: list[bytes]) -> None:
    """Add the rest of the body to *chunks*, which callers may share."""
    receive = raw_receive(receive)
    next_chunk = getattr(receive, 'next_chunk', None)
    if next_chunk is not None:
        # Native channel (BlackBull's own recipients): the chunk *is* the
        # bytes, so nothing is built here to be taken apart again.  The
        # ``http.request`` dict below exists for an external ASGI host, which
        # hands us a plain callable with no native arm.
        try:
            while (chunk := await next_chunk()) is not None:
                chunks.append(chunk)
        except ClientDisconnected as exc:
            # The recipient does not accumulate; the partial is ours.
            exc.partial = b''.join(chunks)
            raise
    else:
        while True:
            event = await receive()
            if event.get('type') == ASGIEvent.HTTP_DISCONNECT:
                # Peer went away mid-body — the accumulated bytes are a partial
                # upload, not a complete one.  Surface it rather than returning
                # the truncated body as if it were the whole message.
                raise ClientDisconnected(b''.join(chunks))
            chunk = event.get('body', b'')
            if chunk:
                chunks.append(chunk)
            if not event.get('more_body', False):
                break


async def stream_body(receive: ReceiveChannel) -> AsyncIterator[bytes]:
    """Yield the request body one ``http.request`` chunk at a time.

    The streaming counterpart to [`read_body`][]: it never accumulates the
    whole payload, so a handler that only needs to *process* the body (count
    bytes, hash it, forward it, parse incrementally) holds one chunk at a time
    instead of the entire upload.

    Empty chunks are skipped.  A peer that vanishes mid-body raises
    [`ClientDisconnected`][] (with no ``partial`` — chunks already yielded
    are the caller's to keep), so a truncated upload is never silently treated
    as complete.
    """
    receive = raw_receive(receive)
    next_chunk = getattr(receive, 'next_chunk', None)
    if next_chunk is not None:
        # Native channel — see [`read_body`][].  ``None`` ends the body;
        # the disconnect propagates as it is raised.
        while (chunk := await next_chunk()) is not None:
            if chunk:
                yield chunk
        return
    while True:
        event = await receive()
        if event.get('type') == ASGIEvent.HTTP_DISCONNECT:
            raise ClientDisconnected()
        chunk = event.get('body', b'')
        if chunk:
            yield chunk
        if not event.get('more_body', False):
            break


async def read_json(receive: ReceiveChannel) -> Any:
    """Read the request body and parse it as JSON.

    Returns the parsed JSON value (``dict``, ``list``, ``str``, ``int``,
    ``float``, ``bool``), or ``None`` when the body is empty, not valid JSON,
    or not decodable.  Callers should treat ``None`` as a client error and
    respond ``400``::

        data = await read_json(receive)
        if data is None:
            await send(JSONResponse({'error': 'invalid JSON'},
                                    status=HTTPStatus.BAD_REQUEST))
            return

    Note that a literal JSON ``null`` body also parses to ``None``; if that
    distinction matters, read the body yourself with [`read_body`][].

    A mid-body client disconnect propagates as [`ClientDisconnected`][]
    rather than being reported as invalid JSON — a truncated body is a
    transport failure, not a parse error.
    """
    body = await read_body(receive)
    return _json_or_none(body)


def _json_or_none(body: bytes) -> Any:
    """Parse *body* as JSON, returning ``None`` on empty/invalid input."""
    if not body:
        return None
    try:
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None


async def read_text(receive: ReceiveChannel, encoding: str = 'utf-8') -> str:
    """Read the request body and decode it as text.

    Uses ``errors='replace'`` so undecodable bytes become U+FFFD rather than
    raising — a malformed body never crashes the handler.  Override
    *encoding* for non-UTF-8 payloads.

    A mid-body client disconnect still propagates as
    [`ClientDisconnected`][]: a truncated upload must not be decoded and
    returned as if it were the complete text.
    """
    body = await read_body(receive)
    return body.decode(encoding, errors='replace')


def parse_cookies(source) -> dict[str, str]:
    """Parse the ``Cookie`` request header into a dict.

    *source* is a mapping carrying a ``'headers'`` key — an ASGI scope dict, or
    the ``{'headers': conn.headers}`` wrapper ``Connection.cookies`` passes.
    Works identically for HTTP/1.1, HTTP/2, and WebSocket. HTTP/1.1 sends a
    single combined ``Cookie`` header; HTTP/2 may split it into multiple fields
    (RFC 7540 §8.1.2.5).  All ``cookie`` fields are collected and joined before
    parsing, so both wire formats produce the same result.

    Accepts either of the two header shapes that may appear on
    ``source['headers']``:

    - A plain list/iterable of ``(name, value)`` bytes tuples — the
      standard ASGI 3.0 form, used by external servers (uvicorn,
      hypercorn, ``httpx.ASGITransport``).
    - A [`blackbull.headers.Headers`][blackbull.headers.Headers] instance — what BlackBull's
      own server attaches as a handler ergonomics enhancement.
    """
    return cookies_from_headers(source.get('headers', ()))


def cookies_from_headers(headers) -> dict[str, str]:
    """Parse the ``Cookie`` header(s) into a dict, straight from a headers
    object/iterable — no ASGI scope dict involved.

    This is the native core: [`Connection.cookies`][Connection.cookies] calls it directly on
    ``conn.headers``; [`parse_cookies`][] is the ASGI-scope-shaped wrapper kept
    for external callers that hold a scope dict. Accepts a
    [`blackbull.headers.Headers`][blackbull.headers.Headers] instance (uses ``getlist``) or a plain
    iterable of ``(name, value)`` bytes tuples (the ASGI 3.0 form)."""
    getlist = getattr(headers, 'getlist', None)
    if getlist is not None:
        cookie_values = [v for _, v in getlist(b'cookie')]
    else:
        cookie_values = [v for (k, v) in headers if k.lower() == b'cookie']
    if not cookie_values:
        return {}
    raw = b'; '.join(cookie_values)
    result = {}
    for part in raw.split(b';'):
        k, _, v = part.strip().partition(b'=')
        result[k.strip().decode(errors='replace')] = v.strip().decode(errors='replace')
    return result
