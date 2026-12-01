"""MQTT 5 Will Delay Interval: a Will is published after its connection closes
without DISCONNECT 0x00, once its delay has elapsed or its Session has ended,
whichever is first, and never once a new connection resumes the Session
within the delay ([MQTT-3.1.2-8], §3.1.3.2.2).

The broker runs on its own mailbox; a watcher's PINGREQ sent last is answered
only after everything before it, so its PINGRESP marks the earlier messages
handled."""
import asyncio
import contextlib

import pytest
import pytest_asyncio

from blackbull.mqtt.broker import (
    Attach,
    BrokerActor,
    ClientPing,
    ClientSubscribe,
    Detach,
)
from blackbull.mqtt.messages import MQTTConnect, MQTTPingresp, MQTTSubscribe
from tests.unit.test_mqtt_send_quota import RecordingConn

pytestmark = pytest.mark.asyncio

WILL = 'will/t'


@pytest_asyncio.fixture
async def broker():
    actor = BrokerActor()
    task = asyncio.create_task(actor.run())
    try:
        yield actor
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _handled(broker, watcher, *messages):
    """Send *messages*, then wait until the broker has handled them."""
    pongs = sum(isinstance(p, MQTTPingresp) for p in watcher.packets())
    for message in (*messages, ClientPing(sender=watcher)):
        await broker.send(message)
    async with asyncio.timeout(2):
        while sum(isinstance(p, MQTTPingresp) for p in watcher.packets()) == pongs:
            await asyncio.sleep(0)


def _attach(conn, client_id='c', *, clean=True, expiry=60, delay=None, retain=False, **will):
    if delay is not None:
        will['will_delay_interval'] = delay
    return Attach(connect=MQTTConnect(
        client_id=client_id, clean_start=clean, keep_alive=60,
        properties={'session_expiry_interval': expiry},
        will_topic=WILL, will_payload=b'gone', will_retain=retain, will_properties=will),
        sender=conn)


def _resume(conn, *, clean):
    return Attach(connect=MQTTConnect(client_id='c', clean_start=clean, keep_alive=60,
                                      properties={'session_expiry_interval': 60}), sender=conn)


def _subscribe(conn, topic=WILL):
    return ClientSubscribe(subscribe=MQTTSubscribe(packet_id=1, subscriptions=[(topic, 0)]),
                           sender=conn)


async def _watcher(broker, client_id='w'):
    watcher = RecordingConn()
    await _handled(broker, watcher, Attach(connect=MQTTConnect(
        client_id=client_id, clean_start=True, keep_alive=60), sender=watcher),
        _subscribe(watcher))
    return watcher


def _wills(watcher):
    return [p for p in watcher.publishes() if p.topic == WILL]


async def _arrives(watcher, count=1, within=3.0):
    async with asyncio.timeout(within):
        while len(_wills(watcher)) < count:
            await asyncio.sleep(0.02)


async def test_a_will_waits_for_its_delay_and_carries_only_publish_properties(broker):
    watcher, subject = await _watcher(broker), RecordingConn()
    await _handled(broker, watcher, _attach(subject, delay=1, content_type='text/plain',
                                            message_expiry_interval=5),
                   Detach(graceful=False, sender=subject))
    assert _wills(watcher) == []
    await _arrives(watcher)
    # Message Expiry counts from publication, not from the disconnect.
    assert _wills(watcher)[0].properties == {'content_type': 'text/plain',
                                             'message_expiry_interval': 5}


@pytest.mark.parametrize('ending', ['resumed with Clean Start 0', 'DISCONNECT 0x00'])
async def test_a_will_is_never_sent(broker, ending):
    watcher, subject, again = await _watcher(broker), RecordingConn(), RecordingConn()
    graceful = ending == 'DISCONNECT 0x00'
    await _handled(broker, watcher, _attach(subject, delay=1),
                   Detach(graceful=graceful, sender=subject))
    if not graceful:
        await _handled(broker, watcher, _resume(again, clean=False))
    await asyncio.sleep(1.5)
    assert _wills(watcher) == []


async def test_a_session_that_ends_first_sends_the_will_then(broker):
    watcher, subject = await _watcher(broker), RecordingConn()
    await _handled(broker, watcher, _attach(subject, expiry=1, delay=60),
                   Detach(graceful=False, sender=subject))
    assert _wills(watcher) == []
    await _arrives(watcher)


@pytest.mark.parametrize('ending', ['Session Expiry 0', 'resumed with Clean Start 1'])
async def test_a_session_that_ends_at_once_sends_the_will_at_once(broker, ending):
    watcher, subject, again = await _watcher(broker), RecordingConn(), RecordingConn()
    await _handled(broker, watcher,
                   _attach(subject, expiry=0 if ending == 'Session Expiry 0' else 60, delay=60),
                   Detach(graceful=False, sender=subject))
    if ending.startswith('resumed'):
        await _handled(broker, watcher, _resume(again, clean=True))
    assert len(_wills(watcher)) == 1


#: (Will Delay, the new connection's Clean Start) -> Wills of the taken-over connection
TAKEOVERS = {
    'no delay, resumed': (None, False, 1),
    'a delay, resumed': (60, False, 0),
    'a delay, a new session': (60, True, 1),
}


@pytest.mark.parametrize('delay,clean,sent', TAKEOVERS.values(), ids=TAKEOVERS.keys())
async def test_a_taken_over_connection_sends_its_will_unless_resumed_in_time(
        broker, delay, clean, sent):
    watcher, first, second = await _watcher(broker), RecordingConn(), RecordingConn()
    await _handled(broker, watcher, _attach(first, delay=delay), _resume(second, clean=clean),
                   Detach(graceful=False, sender=first))
    assert len(_wills(watcher)) == sent


async def test_a_retained_will_is_retained_when_published(broker):
    watcher, subject = await _watcher(broker), RecordingConn()
    await _handled(broker, watcher, _attach(subject, delay=1, retain=True),
                   Detach(graceful=False, sender=subject))
    early = await _watcher(broker, 'early')
    assert _wills(early) == []
    await _arrives(watcher)
    late = await _watcher(broker, 'late')
    assert [p.retain for p in _wills(late)] == [True]
