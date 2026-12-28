"""Cloned response headers preserve their fields and can be edited independently."""
import copy
import pickle

import pytest

from blackbull.native import NativeResponse


@pytest.mark.parametrize('fields', [
    [(b'content-length', b'3'), (b'date', b'x')],
    [(b'transfer-encoding', b'chunked'), (b'connection', b'close')],
    [(b'x-a', b'1')],
], ids=['content-length', 'connection-specific', 'plain'])
@pytest.mark.parametrize('clone', [
    lambda h: pickle.loads(pickle.dumps(h)), copy.copy, copy.deepcopy,
], ids=['pickle', 'copy', 'deepcopy'])
def test_a_cloned_section_equals_the_original(fields, clone):
    head = NativeResponse(status=200, header=fields, body=b'abc').to_asgi()[0]['headers']
    twin = clone(head)
    assert twin == fields
    twin.append((b'x-extra', b'4'))
    assert twin == [*fields, (b'x-extra', b'4')]
    assert head == fields


def test_pickled_native_response_keeps_editable_headers():
    fields = [(b'content-length', b'3'), (b'connection', b'close')]
    response = NativeResponse(status=200, header=fields, body=b'abc')
    restored = pickle.loads(pickle.dumps(response))
    restored.header.append(b'X-Extra', b'4')
    assert restored.to_asgi()[0]['headers'] == [*fields, (b'x-extra', b'4')]
    assert response.to_asgi()[0]['headers'] == fields
