"""One gRPC call over a real HTTP/2 connection."""
from typing import NamedTuple

from blackbull import BlackBull
from blackbull.client import HTTP2Client
from blackbull.grpc import GrpcServiceRegistry, GrpcStatus, decode_messages, encode_message
from tests.harness import served


class Answer(NamedTuple):
    status: GrpcStatus
    message: str
    fields: dict[bytes, bytes]      # those beside the status
    messages: list[bytes]


def answer_of(response) -> Answer:
    """What *response* says, in its trailers or, without a body, in its only HEADERS."""
    assert response.status == 200
    if response.trailers:
        assert b'grpc-status' not in dict(response.headers)
    else:
        assert response.body == b''
    fields = dict(response.trailers or response.headers)
    return Answer(GrpcStatus(int(fields[b'grpc-status'])), fields.get(b'grpc-message', b'').decode(),
                  fields, [message for _, message in decode_messages(response.body)])


async def call(registry: GrpcServiceRegistry, path: str, body: bytes | None = None, *fields) -> Answer:
    app = BlackBull()
    app.enable_grpc(registry)
    async with served(app) as server, HTTP2Client('127.0.0.1', server.server.port) as client:
        return answer_of(await client.request(
            'POST', path, headers=[(b'content-type', b'application/grpc'), *fields],
            body=encode_message(b'') if body is None else body))
