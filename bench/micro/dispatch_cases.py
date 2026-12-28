"""One application dispatch per call. No sockets or transport parsing."""
from blackbull import ASGIApp, BlackBull
from blackbull.grpc import GrpcServiceRegistry, encode_message
from blackbull.testing.native import build_connection
from blackbull.utils import Scheme


def dispatch(name, path, root=''):
    native = name in ('native', 'native-mount')
    app = BlackBull(asgi=not native)
    observed = []
    events = []

    async def item():
        return 'ok'

    async def child(scope, receive, send):
        observed.append((scope['path'], scope['root_path']))
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})

    @app.route(path='/ws', scheme=Scheme.websocket)
    async def ws(ws):
        await ws.accept()
        await ws.send('ok')
        await ws.close()

    async def unary(request, context):
        return request

    app.route(path='/item')(item)
    if name == 'control':
        app.route(path='/api/item')(item)
    if name.endswith('-mount'):
        app.mount('/child', ASGIApp(child, mounted=True))

    body = b''
    if name == 'grpc':
        registry = GrpcServiceRegistry()
        registry.add_method(path, unary)
        app.enable_grpc(registry)
        body = encode_message(b'ok')
        scope = build_connection('POST', path, http_version='2', body=body,
                                 headers=[(b'content-type', b'application/grpc')]).as_scope()
        scope['extensions'] = {'http.response.trailers': {}}
    else:
        scope = build_connection('GET', path, root_path=root,
                                 http_version='2' if name == 'h2' else '1.1').as_scope()
        if name == 'ws':
            scope.update(type='websocket', scheme='ws', subprotocols=[])
    if not native:
        app = app.to_asgi()

    async def receive():
        if name == 'ws':
            return {'type': 'websocket.connect'}
        return {'type': 'http.request', 'body': body, 'more_body': False}

    async def send(event):
        events.append(event)

    def outcome():
        sent = [part for event in events for part in event.to_asgi()] if native else events
        return repr(sent), observed

    async def invoke(arg):
        await app(build_connection('GET', path) if arg is None else arg, receive, send)
        return outcome

    def operation():
        events.clear()
        observed.clear()
        if name == 'native-mount':
            return invoke(build_connection('GET', path))
        return invoke(None if native else scope.copy())

    return operation


def cases():
    return {name: dispatch(name, path, root) for name, path, root in [
        ('native', '/item', ''), ('h1', '/item', ''), ('h2', '/item', ''),
        ('stripped', '/item', '/api'), ('control', '/api/item', '/api'),
        ('grpc', '/svc/M', ''), ('ws', '/ws', ''),
        ('native-mount', '/child/item', ''), ('external-mount', '/child/item', ''),
    ]}
