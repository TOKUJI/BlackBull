"""``multipart/form-data`` bodies (RFC 7578) for a ``Form()`` dataclass with
[`UploadFile`][] fields, parsed by python-multipart (``blackbull[multipart]``)."""
from contextvars import ContextVar
from functools import partial, wraps
from http import HTTPStatus
from typing import BinaryIO

from .errors import HTTPException
from .protocol.field_grammar import media_type

#: A file part moves from memory to a temporary file past this size.
_SPOOL_BYTES = 1 << 20


class UploadFile:
    """A file part of a multipart form.  ``file`` is rewound and stays open
    until the handler's response is sent; an error handler sees it closed."""
    __slots__ = ('content_type', 'file', 'filename', 'size')

    def __init__(self, filename: str | None, content_type: str, size: int, file: BinaryIO):
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self.file = file


#: Every upload the current request opened, closed by [`_closes_uploads`][].
_OPENED: ContextVar[list] = ContextVar('_OPENED')


def _closes_uploads(wrapper):
    """*wrapper*, closing every upload its request opened once it returns."""
    @wraps(wrapper)
    async def with_uploads(conn, receive, send):
        opened: list = []
        token = _OPENED.set(opened)
        try:
            return await wrapper(conn, receive, send)
        finally:
            _OPENED.reset(token)
            for f in opened:
                f.close()
    return with_uploads


class _MultipartForm:
    """The registration-time plan of one multipart ``Form()`` parameter."""
    __slots__ = ('_files', '_max_field_size', '_max_file_size', '_max_parts', '_mp', '_spool', '_texts', 'model')

    def __init__(self, model: type, files: dict[str, bool], texts: frozenset[str], max_parts: int,
                 max_field_size: int, max_file_size: int | None):
        try:
            from python_multipart import multipart
        except ImportError as exc:
            raise ImportError("UploadFile fields need python-multipart: "
                              "pip install 'blackbull[multipart]'") from exc
        self.model = model
        self._files = files
        self._texts = texts
        self._max_parts = max_parts
        self._max_field_size = max_field_size
        self._max_file_size = max_file_size
        self._mp = multipart
        import tempfile  # kept off `import blackbull`: it loads random
        self._spool = partial(tempfile.SpooledTemporaryFile, max_size=_SPOOL_BYTES)

    async def read(self, conn) -> dict:
        """The declared fields of *conn*'s body: text as ``str`` (the last of a
        repeated name), files as [`UploadFile`][] (a list for a list field)."""
        mp = self._mp
        content_type = conn.headers.get(b'content-type', b'')
        if media_type(content_type) != b'multipart/form-data':
            raise HTTPException(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, 'expected a multipart/form-data body')
        boundary = mp.parse_options_header(content_type)[1].get(b'boundary')
        if not boundary:
            raise HTTPException(HTTPStatus.BAD_REQUEST, 'multipart body without a boundary')
        parts = _Parts(self, _OPENED.get())
        try:
            parser = mp.MultipartParser(boundary, parts.callbacks())
            async for chunk in conn._body_chunks():
                parser.write(chunk)
            parser.finalize()
        except mp.FormParserError as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, f'malformed multipart body: {exc}') from exc
        if not parts.ended:   # finalize() accepts a body without its close delimiter
            raise HTTPException(HTTPStatus.BAD_REQUEST, 'multipart body ended before its close delimiter')
        return parts.data


class _Parts:
    """python-multipart callbacks collecting one request's declared parts."""

    def __init__(self, form: _MultipartForm, opened: list):
        self.form = form
        self.opened = opened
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
        self.headers[bytes(self.field).lower()] = bytes(self.value)
        self.field.clear()
        self.value.clear()

    def on_headers_finished(self):
        form = self.form
        _, params = form._mp.parse_options_header(self.headers.get(b'content-disposition', b''))
        self.name = params.get(b'name', b'').decode('utf-8', 'replace')
        filename = params.get(b'filename')
        self.filename = None if filename is None else filename.decode('utf-8', 'replace')
        if self.name in form._files:
            self.sink = form._spool()
            self.opened.append(self.sink)
            self.limit = form._max_file_size
        elif self.name in form._texts:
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
            self.sink.write(data[start:end])

    def on_part_end(self):
        sink = self.sink
        if sink is None:
            return
        if isinstance(sink, bytearray):
            self.data[self.name] = sink.decode('utf-8', 'replace')
            return
        if self.filename == '' and not self.size:   # a file input left empty
            return
        sink.seek(0)
        ctype = self.headers.get(b'content-type', b'text/plain').decode('latin-1')
        upload = UploadFile(self.filename, ctype, self.size, sink)
        if self.form._files[self.name]:
            self.data.setdefault(self.name, []).append(upload)
        else:
            replaced = self.data.get(self.name)
            if replaced is not None:
                replaced.file.close()
            self.data[self.name] = upload

    def on_end(self):
        self.ended = True
