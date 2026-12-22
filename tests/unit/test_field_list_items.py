"""Members of a comma-separated field value (RFC 9110 §5.6.1, §5.6.4)."""
import time

import pytest

from blackbull.protocol.field_grammar import field_list_items


@pytest.mark.parametrize('value,items', [
    ('a, b ,,c', ['a', 'b', 'c']),
    ('"a,b", c', ['"a,b"', 'c']),
    (r'"a\",b", c', [r'"a\",b"', 'c']),
    ('W/"x,y",z', ['W/"x,y"', 'z']),
    ('"a""b,c",d', ['"a""b,c"', 'd']),
    # A quoted string that never closes runs to the end of the value.
    ('a, "b, c', ['a', '"b, c']),
    ('a"b, c', ['a"b, c']),
    ('"a\\', ['"a\\']),
    ('"', ['"']),
])
def test_members(value, items):
    assert field_list_items(value) == items


@pytest.mark.parametrize('unit', ['\\"', '"\\', '"', '",', '"a\\"'])
def test_time_is_linear_in_the_value(unit):
    value = '"' + unit * (65_536 // len(unit))
    started = time.process_time()
    field_list_items(value)
    assert time.process_time() - started < 0.5
