"""Form() reads a dataclass with UploadFile fields from multipart/form-data on
HTTP/1.1 and HTTP/2.  A limit refuses with 413, a malformed or cut-off body
with 400, and every upload is closed once the response is sent, whatever the
outcome."""
import asyncio
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
from typing import Annotated

import pytest
from annotated_types import Ge, MinLen
from openapi_spec_validator import validate

from blackbull import BlackBull, Connection, Depends, Form, UploadFile
from blackbull.client import HTTP1Client, HTTP2Client
from blackbull.openapi import generate_spec
from blackbull.testing import native
from tests.harness import served

pytestmark = pytest.mark.integration

MP = [(b'content-type', b'multipart/form-data; boundary=bNd')]


def part(name: bytes, value: bytes, filename: bytes | None = None, ctype: bytes | None = None) -> bytes:
    head = b'Content-Disposition: form-data; name="' + name + b'"'
    if filename is not None:
        head += b'; filename="' + filename + b'"'
    head += b'\r\n'
    if ctype is not None:
        head += b'Content-Type: ' + ctype + b'\r\n'
    return b'--bNd\r\n' + head + b'\r\n' + value + b'\r\n'


def body(*parts: bytes, end: bool = True) -> bytes:
    return b''.join(parts) + (b'--bNd--\r\n' if end else b'')


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclasses.dataclass
class Report:
    note: Annotated[str, MinLen(2)]
    attachment: UploadFile
    pages: int = 1


@dataclasses.dataclass
class Album:
    photos: list[UploadFile] = dataclasses.field(default_factory=list)
    cover: UploadFile | None = None


def described(f: UploadFile) -> dict:
    return {'filename': f.filename, 'type': f.content_type, 'size': f.size, 'sha': sha(f.file.read())}


def _app():
    app = BlackBull()

    @app.route(methods=['POST'], path='/report')
    async def report(form: Annotated[Report, Form()]):
        return {'note': form.note, 'pages': form.pages, 'attachment': described(form.attachment)}

    @app.route(methods=['POST'], path='/album')
    async def album(form: Annotated[Album, Form()]):
        return {'photos': [described(p) for p in form.photos],
                'cover': described(form.cover) if form.cover else None}

    @app.route(methods=['POST'], path='/small')
    async def small(form: Annotated[Report, Form(max_parts=3, max_field_size=4, max_file_size=8)]):
        return {'size': form.attachment.size}

    return app


DATA = part(b'attachment', b'data', b'a.txt', b'text/plain')
DATA_SEEN = {'filename': 'a.txt', 'type': 'text/plain', 'size': 4, 'sha': sha(b'data')}
BIG = bytes(range(256)) * 160   # 40 KiB: several HTTP/2 DATA frames

SENT = [
    ('/report', MP, body(part(b'note', b'hi'), DATA, part(b'pages', b'2')), 200,
     {'note': 'hi', 'pages': 2, 'attachment': DATA_SEEN}),
    # The last of a repeated field wins; undeclared parts are ignored.
    ('/report', MP, body(part(b'note', b'aa'), part(b'csrf', b't'), DATA, part(b'note', b'bb'),
                         part(b'other', b'zzz', b'o.bin', b'application/octet-stream')), 200,
     {'note': 'bb', 'pages': 1, 'attachment': DATA_SEEN}),
    # RFC 7578: filename is optional and Content-Type defaults to text/plain.
    ('/report', MP, body(part(b'note', b'hi'), part(b'attachment', b'raw')), 200,
     {'note': 'hi', 'pages': 1, 'attachment': {'filename': None, 'type': 'text/plain', 'size': 3,
                                               'sha': sha(b'raw')}}),
    ('/report', MP, body(part(b'note', b'hi'), part(b'attachment', BIG, b'big.bin', b'application/octet-stream')),
     200, {'note': 'hi', 'pages': 1, 'attachment': {'filename': 'big.bin', 'type': 'application/octet-stream',
                                                    'size': len(BIG), 'sha': sha(BIG)}}),
    ('/report', [(b'content-type', b'Multipart/Form-Data; boundary=bNd')], body(part(b'note', b'hi'), DATA), 200,
     {'note': 'hi', 'pages': 1, 'attachment': DATA_SEEN}),
    ('/report', MP, body(part(b'note', b'hi')), 422, {'errors': {'attachment': 'required'}}),
    ('/report', MP, body(part(b'note', b'hi'), DATA, part(b'pages', b'x')), 422, None),
    ('/report', MP, body(part(b'note', b'h'), DATA), 422, {'errors': {'note': 'length must be at least 2'}}),
    ('/report', [(b'content-type', b'application/x-www-form-urlencoded')], b'note=hi', 415, None),
    ('/report', [(b'content-type', b'multipart/form-data')], body(part(b'note', b'hi'), DATA), 400, None),
    ('/report', MP, body(part(b'note', b'hi'), DATA, end=False), 400, None),
    ('/report', MP, b'not multipart at all', 400, None),
    # A file input left empty sends an empty part with an empty filename.
    ('/album', MP, body(part(b'photos', b'p1', b'1.png', b'image/png'), part(b'photos', b'p2', b'2.png', b'image/png'),
                        part(b'cover', b'', b'', b'application/octet-stream')), 200,
     {'photos': [{'filename': '1.png', 'type': 'image/png', 'size': 2, 'sha': sha(b'p1')},
                 {'filename': '2.png', 'type': 'image/png', 'size': 2, 'sha': sha(b'p2')}], 'cover': None}),
    ('/album', MP, body(part(b'cover', b'c', b'c.png', b'image/png')), 200,
     {'photos': [], 'cover': {'filename': 'c.png', 'type': 'image/png', 'size': 1, 'sha': sha(b'c')}}),
    ('/small', MP, body(part(b'note', b'abcd'), part(b'attachment', b'12345678', b'f'), part(b'pages', b'1')), 200,
     {'size': 8}),
    ('/small', MP, body(part(b'note', b'abcd'), part(b'attachment', b'1', b'f'), part(b'pages', b'1'),
                        part(b'csrf', b't')), 413, None),
    ('/small', MP, body(part(b'note', b'abcde'), part(b'attachment', b'1', b'f')), 413, None),
    ('/small', MP, body(part(b'note', b'abcd'), part(b'attachment', b'123456789', b'f')), 413, None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('client_cls', [HTTP1Client, HTTP2Client])
async def test_an_upload_binds_or_is_refused_with_its_status(client_cls):
    async with (served(_app()) as server,
                client_cls('127.0.0.1', server.server.port) as client):
        for path, headers, payload, status, expected in SENT:
            response = await client.request('POST', path, headers=headers, body=payload)
            assert response.status == status, (path, payload[:80], response.body)
            if expected is not None:
                assert json.loads(response.body) == expected, (path, payload[:80])


@pytest.mark.asyncio
async def test_an_upload_split_across_chunks_binds_the_same():
    payload = body(part(b'note', b'hi'), part(b'attachment', BIG, b'big.bin'), part(b'pages', b'2'))

    async def chunks():
        for i in range(0, len(payload), 5):
            yield payload[i:i + 5]

    async with served(_app()) as server, HTTP1Client('127.0.0.1', server.server.port) as client:
        response = await client.request('POST', '/report', headers=MP, body=chunks())
    assert response.status == 200, response.body
    assert json.loads(response.body)['attachment']['sha'] == sha(BIG)


@pytest.mark.asyncio
async def test_an_upload_already_read_by_a_middleware_binds_the_same():
    app = BlackBull()

    async def reads_body(conn, receive, send, call_next):
        await conn.body()
        await call_next(conn, receive, send)

    @app.route(methods=['POST'], path='/report', middlewares=[reads_body])
    async def report(form: Annotated[Report, Form()]):
        return {'note': form.note, 'attachment': described(form.attachment)}

    response = await native.post(app, '/report', headers=MP, body=body(part(b'note', b'hi'), DATA))
    assert response.status == 200, response.body
    assert json.loads(response.body) == {'note': 'hi', 'attachment': DATA_SEEN}


ON_DISK = b'x' * (2 << 20)   # past the 1 MiB spool threshold


def _fds() -> int:
    return len(os.listdir('/proc/self/fd'))


def _outcome_app(kept: list):
    app = BlackBull()

    def failing():
        raise RuntimeError('provider failed')

    @app.route(methods=['POST'], path='/ok')
    async def ok(form: Annotated[Report, Form()]):
        kept.append(form.attachment)
        return 'ok'

    @app.route(methods=['POST'], path='/raises')
    async def raises(form: Annotated[Report, Form()]):
        kept.append(form.attachment)
        raise RuntimeError('handler failed')

    @app.route(methods=['POST'], path='/dependency')
    async def dependency(form: Annotated[Report, Form()], dep=Depends(failing)):
        return 'unreachable'

    @app.route(methods=['POST'], path='/few')
    async def few(form: Annotated[Report, Form(max_parts=2)]):
        return 'unreachable'

    return app


HEAD = part(b'note', b'hi') + part(b'attachment', ON_DISK, b'big.bin')

OUTCOMES = [
    ('/ok', part(b'pages', b'1') + b'--bNd--\r\n', 'tail'),
    ('/raises', b'--bNd--\r\n', 'tail'),
    ('/dependency', b'--bNd--\r\n', 'tail'),
    ('/ok', part(b'pages', b'x') + b'--bNd--\r\n', 'tail'),       # 422 after parsing
    ('/few', part(b'pages', b'1') + b'--bNd--\r\n', 'tail'),      # 413 on the third part
    ('/ok', b'', 'tail'),                                         # cut off: 400
    ('/ok', b'', 'disconnect'),
    ('/ok', b'', 'cancel'),
]


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='counts /proc/self/fd')
@pytest.mark.asyncio
@pytest.mark.parametrize(('path', 'tail', 'then'), OUTCOMES, ids=[
    'ok', 'raises', 'dependency', 'invalid', 'too-many-parts', 'cut-off', 'disconnect', 'cancel'])
async def test_an_upload_on_disk_is_released_whatever_the_outcome(path, tail, then):
    kept: list = []
    app = _outcome_app(kept)
    conn = native.build_connection('POST', path, headers=MP, body=HEAD + tail)
    base = _fds()
    during = []
    stalled = asyncio.Event()
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        if calls == 1:
            return {'type': 'http.request', 'body': HEAD, 'more_body': True}
        if calls == 2:
            during.append(_fds())
            if then == 'tail':
                return {'type': 'http.request', 'body': tail, 'more_body': False}
            if then == 'cancel':
                stalled.set()
                await asyncio.Event().wait()
        return {'type': 'http.disconnect'}

    async def send(*args, **kwargs):
        pass

    task = asyncio.ensure_future(app(conn, receive, send))
    if then == 'cancel':
        await stalled.wait()
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert during == [base + 1]   # the upload was on disk mid-request
    assert _fds() == base
    assert all(f.file.closed for f in kept)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='counts /proc/self/fd')
@pytest.mark.asyncio
async def test_a_replaced_upload_is_released_before_the_handler_runs():
    app = BlackBull()
    during = []

    @app.route(methods=['POST'], path='/report')
    async def report(form: Annotated[Report, Form()]):
        during.append(_fds())
        return form.attachment.filename

    base = _fds()
    response = await native.post(app, '/report', headers=MP, body=body(
        part(b'note', b'hi'), part(b'attachment', ON_DISK, b'first'), part(b'attachment', ON_DISK, b'second')))
    assert response.body == b'second'
    assert during == [base + 1]


@pytest.mark.asyncio
async def test_an_urlencoded_value_never_binds_to_an_upload_field():
    app = BlackBull()

    @app.route(methods=['POST'], path='/')
    async def by_hand(conn: Connection):
        return {'note': (await conn.form(Report)).note}

    response = await native.post(app, '/', headers={'content-type': 'application/x-www-form-urlencoded'},
                                 body=b'note=hi&attachment=zzz')
    assert response.status == 422
    assert json.loads(response.body) == {'errors': {'attachment': 'must be a file'}}


@pytest.mark.asyncio
async def test_an_error_handler_sees_the_uploads_closed():
    app = _app()

    @app.on_error(422)
    async def invalid(conn, receive, send):
        upload = conn.state['error_exception'].values['attachment']
        await send(json.dumps({'filename': upload.filename, 'closed': upload.file.closed}).encode(), 422, [])

    response = await native.post(app, '/report', headers=MP, body=body(part(b'note', b'h'), DATA))
    assert response.status == 422
    assert json.loads(response.body) == {'filename': 'a.txt', 'closed': True}


def test_importing_blackbull_leaves_the_multipart_extra_unloaded():
    probe = 'import sys, blackbull; print("python_multipart" in sys.modules)'
    out = subprocess.run([sys.executable, '-c', probe], capture_output=True, text=True,
                         timeout=60, check=True).stdout
    assert out.strip() == 'False'


@dataclasses.dataclass
class Derived:
    note: str
    cached: UploadFile | None = dataclasses.field(default=None, init=False)


@pytest.mark.asyncio
async def test_an_upload_field_outside_init_leaves_the_form_urlencoded():
    app = BlackBull()

    @app.route(methods=['POST'], path='/')
    async def derived(form: Annotated[Derived, Form()]):
        return form.note

    response = await native.post(app, '/', headers={'content-type': 'application/x-www-form-urlencoded'},
                                 body=b'note=hi')
    assert (response.status, response.body) == (200, b'hi')


def test_the_spec_describes_a_multipart_body():
    spec = generate_spec(_app())
    validate(spec)
    report = spec['paths']['/report']['post']
    schema = report['requestBody']['content']['multipart/form-data']['schema']
    assert schema['properties']['attachment'] == {'type': 'string', 'contentMediaType': 'application/octet-stream'}
    assert schema['required'] == ['note', 'attachment']
    assert {'400', '413', '415', '422'} <= set(report['responses'])
    album = spec['paths']['/album']['post']['requestBody']['content']['multipart/form-data']['schema']
    assert album['properties']['photos']['type'] == 'array'
    assert 'required' not in album


def _register(fn):
    BlackBull().route(methods=['POST'], path='/')(fn)


@dataclasses.dataclass
class Plain:
    name: str


@dataclasses.dataclass
class ConstrainedUpload:
    attachment: Annotated[UploadFile, Ge(1)]


async def _limits_without_files(form: Annotated[Plain, Form(max_parts=3)]): ...
async def _constrained_upload(form: Annotated[ConstrainedUpload, Form()]): ...
async def _non_positive_limit(form: Annotated[Report, Form(max_parts=0)]): ...
async def _json_body_with_file(body: Report): ...
async def _unmarked_file(attachment: UploadFile): ...


@pytest.mark.parametrize('fn', [_limits_without_files, _constrained_upload, _non_positive_limit,
                                _json_body_with_file, _unmarked_file])
def test_an_upload_declaration_that_cannot_hold_is_refused_at_registration(fn):
    with pytest.raises(TypeError):
        _register(fn)


def test_an_upload_form_needs_the_multipart_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, 'python_multipart', None)
    monkeypatch.setitem(sys.modules, 'python_multipart.multipart', None)

    async def upload(form: Annotated[Report, Form()]): ...

    with pytest.raises(ImportError, match=r'blackbull\[multipart\]'):
        _register(upload)
