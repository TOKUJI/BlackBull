"""Unit tests for the MQTT tap layer.

Covers the ``{name}`` capture compilation/binding, the shared ``run_taps``
dispatch path, and the decoupled bounded :class:`TapActor` (drop-newest).
"""
import asyncio
import contextlib
import copy
import dataclasses
import json
import pickle

import pytest

from blackbull import BlackBull
from blackbull.mqtt import Message, MQTTExtension, TapActor
from blackbull.mqtt.messages import MQTTConnect, MQTTDisconnect, MQTTPublish, encode_packet
from blackbull.mqtt.tap import Tap, compile_tap, compile_taps, run_taps
from blackbull.testing.mqtt import MQTTTestBroker
from tests.harness import served

asyncio_test = pytest.mark.asyncio


def _msg(topic, payload=b'x'):
    return Message(topic=topic, payload=payload)


# -- {name} capture compilation / binding -----------------------------------

def test_compile_plain_filter_has_no_captures():
    tap = compile_tap('sensors/+/temperature', lambda m: None)
    assert tap.match_filter == 'sensors/+/temperature'
    assert tap.captures == ()


def test_compile_named_segment_becomes_plus_and_records_name():
    tap = compile_tap('sensors/{room}/temperature', lambda m: None)
    assert tap.match_filter == 'sensors/+/temperature'
    assert tap.captures == ((1, 'room'),)


def test_bind_returns_captured_values_on_match():
    tap = compile_tap('sensors/{room}/{metric}', lambda m: None)
    assert tap.bind('sensors/kitchen/humidity') == {'room': 'kitchen',
                                                     'metric': 'humidity'}


def test_bind_returns_none_on_mismatch():
    tap = compile_tap('sensors/{room}/temperature', lambda m: None)
    assert tap.bind('other/kitchen/temperature') is None


def test_bind_empty_dict_when_no_captures():
    tap = compile_tap('sensors/#', lambda m: None)
    assert tap.bind('sensors/a/b') == {}


@pytest.mark.parametrize('topic_filter', ['#', '$share/group/#'])
def test_catch_all_excludes_empty_and_system_topics(topic_filter):
    tap = compile_tap(topic_filter, None)
    assert tap.bind('room/$temp') == {}
    assert tap.bind('$SYS/uptime') is None
    assert tap.bind('') is None


def test_compile_taps_accepts_tuples_and_tap_objects():
    async def cb(m):
        return None

    pre = compile_tap('a/{x}', cb)
    taps = compile_taps([('b/+', cb), pre])
    assert all(isinstance(t, Tap) for t in taps)
    assert taps[1] is pre


# -- run_taps ---------------------------------------------------------------

@asyncio_test
async def test_run_taps_injects_captures_as_kwargs():
    seen = {}

    async def handler(msg, room, metric):
        seen['args'] = (msg.topic, room, metric)

    await run_taps([compile_tap('sensors/{room}/{metric}', handler)],
                   _msg('sensors/bed/co2'))
    assert seen['args'] == ('sensors/bed/co2', 'bed', 'co2')


@asyncio_test
async def test_run_taps_calls_captureless_handler_with_message_only():
    seen = []

    async def handler(msg):
        seen.append(msg.topic)

    await run_taps([compile_tap('sensors/#', handler)], _msg('sensors/a'))
    assert seen == ['sensors/a']


@asyncio_test
async def test_run_taps_isolates_a_raising_handler_by_default():
    """A matching tap that raises is logged and skipped, not propagated —
    the best-effort observer contract.  A later matching tap still runs."""
    hits = []

    async def boom(msg):
        raise RuntimeError('tap blew up')

    async def ok(msg):
        hits.append(msg.topic)

    # Both taps match; boom raising must not stop ok (default isolation).
    await run_taps([compile_tap('#', boom), compile_tap('sensors/#', ok)],
                   _msg('sensors/temp'))
    assert hits == ['sensors/temp']


@asyncio_test
async def test_run_taps_raise_exceptions_propagates_first_failure():
    """raise_exceptions=True is the test-instrumentation mode: the exception
    surfaces and the remaining taps in the same dispatch are skipped."""
    hits = []

    async def boom(msg):
        raise RuntimeError('tap blew up')

    async def ok(msg):
        hits.append(msg.topic)

    with pytest.raises(RuntimeError, match='tap blew up'):
        await run_taps([compile_tap('#', boom), compile_tap('#', ok)],
                       _msg('sensors/temp'), raise_exceptions=True)
    assert hits == []   # first matching tap raised; ok never ran


# -- TapActor (decoupled, bounded, drop-newest) -----------------------------

@contextlib.asynccontextmanager
async def _running(actor):
    task = asyncio.create_task(actor.run())
    try:
        yield actor
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(task)


@asyncio_test
async def test_tap_actor_dispatches_offered_messages():
    seen = []

    async def handler(msg):
        seen.append(msg.topic)

    async with _running(TapActor([('sensors/#', handler)])) as tap:
        tap.offer(_msg('sensors/a/temp'))
        tap.offer(_msg('other/topic'))   # filtered out by run_taps
        for _ in range(20):
            await asyncio.sleep(0)
            if seen:
                break
    assert seen == ['sensors/a/temp']
    assert tap.dropped == 0


@asyncio_test
async def test_tap_actor_drops_newest_on_overflow_and_counts():
    seen = []
    drained = asyncio.Event()

    async def handler(msg):
        seen.append(msg.topic)
        if len(seen) == 2:
            drained.set()

    # No consumer task running, so the bounded inbox fills and overflows.
    tap = TapActor([('#', handler)], queue_size=2)
    for i in range(5):
        tap.offer(_msg(f'sensors/{i}'))
    assert tap.dropped == 3          # remaining three dropped (newest)
    async with _running(tap):
        await asyncio.wait_for(drained.wait(), 1)
    assert seen == ['sensors/0', 'sensors/1']


@asyncio_test
async def test_extension_tap_registered_after_construction_fires():
    """Regression: MQTTExtension builds its TapActor in
    __init__, but ``@mqtt.on_message`` registrations happen afterwards —
    the actor must pick them up, not act on a snapshot of the (empty)
    handler list taken at construction time."""
    from blackbull.mqtt import MQTTExtension

    ext = MQTTExtension(port=0)
    seen = []

    @ext.on_message(topic='sensors/{room}/temperature')
    async def on_temp(msg, room):
        seen.append((room, msg.payload))

    async with _running(ext._tap) as tap:
        tap.offer(_msg('sensors/kitchen/temperature', b'21.5'))
        for _ in range(20):
            await asyncio.sleep(0)
            if seen:
                break
    assert seen == [('kitchen', b'21.5')]


@asyncio_test
async def test_extension_tap_registered_while_running_fires():
    """iter_subscriptions documents at-call-time semantics; delivery must
    match: a tap registered after the actor started draining still fires."""
    from blackbull.mqtt import MQTTExtension

    ext = MQTTExtension(port=0)
    seen = []

    async with _running(ext._tap) as tap:
        @ext.on_message(topic='#')
        async def late(msg):
            seen.append(msg.topic)

        tap.offer(_msg('a/b'))
        for _ in range(20):
            await asyncio.sleep(0)
            if seen:
                break
    assert seen == ['a/b']


_PROPS = {'user_properties': [('k', 'v')], 'subscription_identifier': [7],
          'content_type': 'text/plain'}
_FROZEN = {'user_properties': (('k', 'v'),), 'subscription_identifier': (7,),
           'content_type': 'text/plain'}


async def _observed(mode: str, message, count: int = 2) -> list:
    """The properties each of *count* matching taps saw for *message*."""
    seen: list = []
    done = asyncio.Event()

    async def observe(msg):
        seen.append(msg.properties)
        if len(seen) == count:
            done.set()

    handlers = [('unrelated', observe)] + [('#', observe)] * count
    if mode == 'actor':
        async with _running(TapActor(handlers)) as tap:
            tap.offer(message)
            await asyncio.wait_for(done.wait(), 1)
    elif mode == 'inline':
        await run_taps(compile_taps(handlers), message)
    else:
        app = BlackBull()
        mqtt = app.add_extension(MQTTExtension(port=1883))
        for _ in range(count):
            mqtt.on_message(topic='#')(observe)
        async with MQTTTestBroker(app) as broker:
            await broker.publish(topic=message.topic, payload=message.payload,
                                 properties=dict(message.properties))
    return seen


@asyncio_test
@pytest.mark.parametrize('mode', ['actor', 'inline', 'test_broker'])
async def test_every_tap_shares_one_read_only_view(mode):
    seen = await _observed(mode, Message(topic='a', payload=b'x', properties=_PROPS))
    first, second = seen
    assert first is second
    assert first == _FROZEN
    with pytest.raises(TypeError):
        first['content_type'] = 'other'
    with pytest.raises(AttributeError):
        first['user_properties'].append(('extra', 'value'))


@asyncio_test
@pytest.mark.parametrize('mode', ['actor', 'inline'])
async def test_a_publish_keeps_its_own_properties(mode):
    publish = MQTTPublish(topic='a', payload=b'x', properties={
        key: list(value) if isinstance(value, list) else value for key, value in _PROPS.items()})
    [seen] = await _observed(mode, publish, count=1)
    assert seen == _FROZEN
    assert publish.properties == _PROPS


@pytest.mark.parametrize('properties', [{}, _PROPS])
def test_a_message_still_serializes_and_copies(properties):
    message = Message(topic='a', payload=b'x', properties=properties)
    assert json.loads(json.dumps(dict(message.properties))) == json.loads(json.dumps(_FROZEN if properties else {}))
    assert pickle.loads(pickle.dumps(message)) == message
    assert copy.deepcopy(message) == message
    assert dataclasses.asdict(message)['properties'] == message.properties


def test_every_edit_is_refused():
    properties = Message(topic='a', payload=b'x', properties=_PROPS).properties
    for method in ('update', 'pop', 'setdefault', 'clear', 'popitem'):
        assert not hasattr(properties, method)
    with pytest.raises(TypeError):
        del properties['content_type']
    assert properties == _FROZEN


def test_nested_lists_are_frozen():
    message = Message(topic='a', payload=b'x', properties={'user_properties': [['k', 'v']]})
    assert message.properties['user_properties'] == (('k', 'v'),)


@asyncio_test
async def test_a_message_without_properties_has_an_empty_view():
    [seen] = await _observed('inline', Message(topic='a', payload=b'x'), count=1)
    assert seen == {}
    with pytest.raises(TypeError):
        seen['k'] = 'v'


@asyncio_test
async def test_queued_properties_are_a_snapshot():
    seen = asyncio.get_running_loop().create_future()

    async def observe(msg):
        seen.set_result(msg.properties)

    properties = {'user_properties': [('k', 'v')]}
    publish = MQTTPublish(topic='a', payload=b'x', properties=properties)
    async with _running(TapActor([('#', observe)])) as tap:
        tap.offer(publish)
        properties['user_properties'].clear()
        assert await asyncio.wait_for(seen, 1) == {'user_properties': (('k', 'v'),)}


def test_shared_empty_properties_cannot_be_reinitialized():
    props = Message('a', b'').properties
    with pytest.raises(TypeError):
        props.__init__({'k': 123})
    with pytest.raises(TypeError):
        dict.update(props, k=123)
    assert Message('b', b'').properties == {}


def test_user_pairs_in_a_tuple_are_snapshotted():
    pair = ['k', 'v']
    msg = Message('a', b'', properties={'user_properties': (pair,)})
    pair[1] = 'changed'
    assert msg.properties['user_properties'] == (('k', 'v'),)


@asyncio_test
async def test_tap_overflow_summary(caplog):
    app = BlackBull()
    mqtt = app.add_extension(MQTTExtension(port=0, tap_queue_size=1))
    started = asyncio.Event()

    @mqtt.on_message('x')
    async def block(msg):
        started.set()
        await asyncio.Event().wait()

    def totals():
        return [r.args[-1] for r in caplog.records if r.name == 'blackbull.mqtt.tap']

    async with served(app) as server:
        wire = await server.lazy_wire(port=server.server.protocol_ports['mqtt'])
        connect = MQTTConnect(client_id='pub', clean_start=True, keep_alive=60)
        publish = encode_packet(MQTTPublish(topic='x', payload=b'x'))
        await wire.send(encode_packet(connect) + publish)
        await asyncio.wait_for(started.wait(), 2)
        await wire.send(publish * 301 + encode_packet(MQTTDisconnect()))
        await wire.recv_all()
        assert totals() == [1, 101, 201]
    assert mqtt._tap.dropped == 300
    assert totals() == [1, 101, 201, 300]
