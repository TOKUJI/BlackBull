"""blackbull imports and serves under ``python -bb``.

``-bb`` turns every bytes/str comparison into an error, including ones made
inside dict lookups, so it is checked for the whole package in a child process.
"""
import pathlib
import subprocess
import sys
import textwrap

import pytest

_SCRIPT = textwrap.dedent('''
    import asyncio
    from http import HTTPMethod

    from blackbull import BlackBull, Response
    from blackbull.client import HTTP1Client, HTTP2Client
    from tests.harness import read_h2_frame, served

    app = BlackBull()

    @app.route(path='/ok')
    async def ok():
        return 'ok'

    @app.route(path='/teapot')
    async def teapot():
        return Response(b'tea', status=418)

    async def main():
        async with served(app) as server:
            for client in (HTTP1Client, HTTP2Client):
                async with client('127.0.0.1', server.server.port) as c:
                    for path in ('/ok', '/teapot'):
                        res = await c.request(HTTPMethod.GET, path)
                        print(client.__name__, path, res.status, res.body.decode())
            # RFC 9113 6.5.2: an unknown SETTINGS identifier is ignored.
            wire = await server.wire()
            await wire.send(b'PRI * HTTP/2.0\\r\\n\\r\\nSM\\r\\n\\r\\n'
                            b'\\x00\\x00\\x06\\x04\\x00\\x00\\x00\\x00\\x00\\x00\\xff\\x00\\x00\\x00\\x01'
                            b'\\x00\\x00\\x08\\x06\\x00\\x00\\x00\\x00\\x00' + b'12345678')
            while (frame := await read_h2_frame(wire.reader))[0] != 6:
                pass
            print('PING ACK', frame[1] == 1 and frame[3] == b'12345678')

    asyncio.run(main())
''')


_ROOT = pathlib.Path(__file__).parents[2]  # so the script imports tests.harness


@pytest.mark.integration
def test_serves_http1_and_http2_under_bb():
    proc = subprocess.run([sys.executable, '-bb', '-c', _SCRIPT], cwd=_ROOT,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert 'BytesWarning' not in proc.stderr
    assert proc.stdout.split('\n')[:-1] == [
        "HTTP1Client /ok 200 ok",
        "HTTP1Client /teapot 418 tea",
        "HTTP2Client /ok 200 ok",
        "HTTP2Client /teapot 418 tea",
        "PING ACK True",
    ]
