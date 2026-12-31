"""Multipart uploads parsed by python-multipart (``blackbull[multipart]``)."""
import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from functools import partial
from http import HTTPStatus
from typing import BinaryIO

from ._cleanup import wait_for_cleanup
from .errors import HTTPException
from .protocol.field_grammar import media_type

#: A file part moves from memory to a temporary file past this size.
_SPOOL_BYTES = 1 << 20
_BATCH_BYTES = 512 << 10


def _write_batch(write, chunks):
    for chunk in chunks:
        write(chunk)


class UploadFile:
    """A file part of a multipart form.  ``file`` is rewound and stays open
    until the handler's response is sent; an error handler sees it closed."""
    __slots__ = ('content_type', 'file', 'filename', 'size')

    def __init__(self, filename: str | None, content_type: str, size: int, file: BinaryIO):
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self.file = file

    async def _io(self, fn, *args):
        if getattr(self.file, '_rolled', True):
            return await _disk(fn, *args)
        return fn(*args)

    async def read(self, size: int = -1) -> bytes:
        return await self._io(self.file.read, size)

    async def seek(self, offset: int) -> int:
        return await self._io(self.file.seek, offset)

    async def chunks(self, size: int = 65536) -> AsyncIterator[bytes]:
        """Read from the current position in blocks of at most size bytes."""
        if size <= 0:
            raise ValueError('chunk size must be positive')
        while chunk := await self.read(size):
            yield chunk

    async def close(self) -> None:
        if not self.file.closed:
            await self._io(self.file.close)


async def _disk(fn, *args):
    # A cancelled await must not race the worker with request teardown.
    return await wait_for_cleanup(asyncio.get_running_loop().run_in_executor(None, fn, *args))


class _MultipartForm:
    """A multipart body bound to a model or a single named file field."""
    __slots__ = ('files', '_max_field_size', '_max_file_size', '_max_parts', '_mp', '_spool',
                 '_texts', 'model', 'constraints')

    def __init__(self, model: type | None, files: dict[str, bool], texts: frozenset[str], max_parts: int,
                 max_field_size: int, max_file_size: int | None, *, constraints: tuple):
        try:
            from python_multipart import multipart
        except ImportError as exc:
            raise ImportError("UploadFile fields need python-multipart: "
                              "pip install 'blackbull[multipart]'") from exc
        self.model = model
        self.constraints = constraints
        self.files = files
        self._texts = texts
        self._max_parts = max_parts
        self._max_field_size = max_field_size
        self._max_file_size = max_file_size
        self._mp = multipart
        import tempfile  # kept off `import blackbull`: it loads random
        self._spool = partial(tempfile.SpooledTemporaryFile, max_size=_SPOOL_BYTES)

    async def read(self, conn, stack: AsyncExitStack) -> dict:
        """The declared fields of *conn*'s body: text as ``str`` (the last of a
        repeated name), files as [`UploadFile`][] (a list for a list field)."""
        mp = self._mp
        content_type = conn.headers.get(b'content-type', b'')
        if media_type(content_type) != b'multipart/form-data':
            raise HTTPException(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, 'expected a multipart/form-data body')
        boundary = mp.parse_options_header(content_type)[1].get(b'boundary')
        if not boundary:
            raise HTTPException(HTTPStatus.BAD_REQUEST, 'multipart body without a boundary')
        parts = _Parts(self, stack)
        try:
            parser = mp.MultipartParser(boundary, parts.callbacks())
            received = 0
            batch = []
            size = 0
            async for chunk in conn._body_chunks():
                received += len(chunk)
                # Only a body larger than the spool threshold can touch disk.
                if received <= _SPOOL_BYTES:
                    parser.write(chunk)
                else:
                    batch.append(chunk)
                    size += len(chunk)
                    if size >= _BATCH_BYTES or len(batch) >= 64:
                        await _disk(_write_batch, parser.write, batch)
                        batch.clear()
                        size = 0
            if batch:
                await _disk(_write_batch, parser.write, batch)
            parser.finalize()
        except mp.FormParserError as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, f'malformed multipart body: {exc}') from exc
        if not parts.ended:   # finalize() accepts a body without its close delimiter
            raise HTTPException(HTTPStatus.BAD_REQUEST, 'multipart body ended before its close delimiter')
        return parts.data


class _Parts:
    """python-multipart callbacks collecting one request's declared parts."""

    def __init__(self, form: _MultipartForm, stack: AsyncExitStack):
        self.form = form
        self.stack = stack
        self.data: dict = {}
        self.ended = False
        self.count = 0
        self.headers: dict[bytes, bytes] = {}
        self.field = bytearray()
        self.value = bytearray()
        self.name = ''
        self.filename: str | None = None
        self.sink = None
        self.limit: int | None = None
        self.size = 0

    def callbacks(self) -> dict:
        return {name: getattr(self, name) for name in (
            'on_part_begin', 'on_header_field', 'on_header_value', 'on_header_end',
            'on_headers_finished', 'on_part_data', 'on_part_end', 'on_end')}

    def on_part_begin(self):
        self.count += 1
        if self.count > self.form._max_parts:
            raise HTTPException(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f'more than {self.form._max_parts} parts')
        self.headers = {}
        self.sink = None
        self.size = 0

    def on_header_field(self, data, start, end):
        self.field += data[start:end]

    def on_header_value(self, data, start, end):
        self.value += data[start:end]

    def on_header_end(self):
        self.headers[bytes(self.field).lower()] = bytes(self.value).strip(b' \t')
        self.field.clear()
        self.value.clear()

    def on_headers_finished(self):
        form = self.form
        _, params = form._mp.parse_options_header(self.headers.get(b'content-disposition', b''))
        self.name = params.get(b'name', b'').decode('utf-8', 'replace')
        filename = params.get(b'filename')
        self.filename = None if filename is None else filename.decode('utf-8', 'replace')
        if self.name in form.files:
            ctype = self.headers.get(b'content-type', b'text/plain').decode('latin-1')
            self.sink = UploadFile(self.filename, ctype, 0, form._spool())
            self.stack.push_async_callback(self.sink.close)
            self.limit = form._max_file_size
        elif self.name in form._texts:
            if filename is not None:
                from .validation import ValidationError
                raise ValidationError({self.name: 'expected a text field'})
            self.sink = bytearray()
            self.limit = form._max_field_size

    def on_part_data(self, data, start, end):
        if self.sink is None:
            return
        self.size += end - start
        if self.limit is not None and self.size > self.limit:
            raise HTTPException(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f'part {self.name!r} is over {self.limit} bytes')
        if isinstance(self.sink, bytearray):
            self.sink += data[start:end]
        else:
            self.sink.file.write(data[start:end])

    def on_part_end(self):
        sink = self.sink
        if sink is None:
            return
        if isinstance(sink, bytearray):
            self.data[self.name] = sink.decode('utf-8', 'replace')
            return
        if self.filename == '' and not self.size:   # a file input left empty
            return
        sink.file.seek(0)
        sink.size = self.size
        if self.form.files[self.name]:
            self.data.setdefault(self.name, []).append(sink)
        else:
            replaced = self.data.get(self.name)
            if replaced is not None:
                replaced.file.close()
            self.data[self.name] = sink

    def on_end(self):
        self.ended = True
