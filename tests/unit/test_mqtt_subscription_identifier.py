"""MQTT 5 Subscription Identifiers: stored with each subscription and sent in
every PUBLISH that subscription causes (§3.8.2.1.2, §3.3.4).

The broker runs on its own mailbox; a PINGREQ sent last is answered only after
everything before it, so its PINGRESP, or the broker closing the connection,
marks the earlier messages handled."""
import asyncio
import contextlib

import pytest
import pytest_asyncio

from blackbull.mqtt.broker import (
    Attach,
    BrokerActor,
    ClientPing,
    ClientPuback,
    ClientPublish,
    ClientSubscribe,
    Close,
)
from blackbull.mqtt.messages import (
    MQTTConnack,
    MQTTConnect,
    MQTTDisconnect,
    MQTTPingresp,
    MQTTPublish,
    MQTTSuback,
    MQTTSubscribe,
    ReasonCode,
)
from tests.unit.test_mqtt_send_quota import RecordingConn

pytestmark = pytest.mark.asyncio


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


async def _handled(broker, conn, *messages):
    """Send *messages* from *conn*, then wait until the broker has handled them."""
    pongs = sum(isinstance(p, MQTTPingresp) for p in conn.packets())
    for message in (*messages, ClientPing(sender=conn)):
        await broker.send(message)
    async with asyncio.timeout(2):
        while (sum(isinstance(p, MQTTPingresp) for p in conn.packets()) == pongs
               and not any(isinstance(m, Close) for m in conn.outbox)):
            await asyncio.sleep(0)


def _attach(conn, client_id, **properties):
    return Attach(connect=MQTTConnect(client_id=client_id, clean_start=True, keep_alive=60,
                                      properties=properties), sender=conn)


def _subscribe(conn, topic, identifiers=(), **options):
    properties = {'subscription_identifier': list(identifiers)} if identifiers else {}
    return ClientSubscribe(subscribe=MQTTSubscribe(
        packet_id=1, subscriptions=[(topic, 1)], properties=properties,
        subscription_options=[options] if options else None), sender=conn)


def _publish(conn, packet_id=1, retain=False):
    return ClientPublish(publish=MQTTPublish(
        topic='a/x', payload=b'x', qos=1, packet_id=packet_id, retain=retain), sender=conn)


def _carried(conn) -> list[list[int]]:
    """The identifiers each PUBLISH delivered to *conn* carried, sorted."""
    return sorted(sorted(p.properties.get('subscription_identifier', []))
                  for p in conn.publishes())


#: (filter, identifier or None, subscription options) -> what a/x delivers
DELIVERIES = {
    'overlapping, both identified': ([('a/#', 7, {}), ('a/+', 9, {})], [[7, 9]]),
    'overlapping, one identified': ([('a/#', 7, {}), ('a/+', None, {})], [[7]]),
    'none identified': ([('a/#', None, {})], [[]]),
    'the same identifier twice': ([('a/#', 7, {}), ('a/+', 7, {})], [[7, 7]]),
    'resubscribed without one': ([('a/#', 7, {}), ('a/#', None, {})], [[]]),
    'shared and not shared, one copy each': (
        [('$share/g/a/#', 5, {}), ('a/+', 9, {})], [[5], [9]]),
}


@pytest.mark.parametrize('subscriptions,carried', DELIVERIES.values(), ids=DELIVERIES.keys())
async def test_a_publish_carries_the_identifiers_of_the_subscriptions_it_matched(
        broker, subscriptions, carried):
    pub, sub = RecordingConn(), RecordingConn()
    await _handled(broker, pub, _attach(pub, 'pub'))
    await _handled(broker, sub, _attach(sub, 'sub'), *(
        _subscribe(sub, topic, () if identifier is None else (identifier,), **options)
        for topic, identifier, options in subscriptions))
    await _handled(broker, pub, _publish(pub))
    await _handled(broker, sub)
    assert _carried(sub) == carried


async def test_a_subscription_no_local_skips_adds_no_identifier(broker):
    own = RecordingConn()
    await _handled(broker, own, _attach(own, 'own'), _subscribe(own, 'a/#', (7,), no_local=True),
                   _subscribe(own, 'a/+', (9,)), _publish(own))
    assert _carried(own) == [[9]]


async def test_a_retained_replay_carries_the_identifier_of_the_subscription_that_asked(broker):
    pub, sub = RecordingConn(), RecordingConn()
    await _handled(broker, pub, _attach(pub, 'pub'), _publish(pub, retain=True))
    await _handled(broker, sub, _attach(sub, 'sub'), _subscribe(sub, 'a/#', (3,)))
    assert _carried(sub) == [[3]]


async def test_a_publish_held_for_window_room_keeps_its_identifiers(broker):
    pub, sub = RecordingConn(), RecordingConn()
    await _handled(broker, pub, _attach(pub, 'pub'))
    await _handled(broker, sub, _attach(sub, 'sub', receive_maximum=1),
                   _subscribe(sub, 'a/#', (7,)))
    await _handled(broker, pub, _publish(pub, 1), _publish(pub, 2))
    await _handled(broker, sub)
    assert len(sub.publishes()) == 1
    await _handled(broker, sub, ClientPuback(packet_id=sub.publishes()[0].packet_id, sender=sub))
    assert _carried(sub) == [[7], [7]]


@pytest.mark.parametrize('identifiers', [(0,), (1, 2)], ids=['zero', 'more than once'])
async def test_a_subscribe_with_an_invalid_identifier_is_a_protocol_error(broker, identifiers):
    sub = RecordingConn()
    await _handled(broker, sub, _attach(sub, 'sub'), _subscribe(sub, 'a/#', identifiers))
    replies = [p for p in sub.packets() if isinstance(p, (MQTTSuback, MQTTDisconnect))]
    assert [(type(p), getattr(p, 'reason_code', None)) for p in replies] == [
        (MQTTDisconnect, ReasonCode.PROTOCOL_ERROR)]


async def test_a_will_naming_a_subscription_identifier_is_refused(broker):
    """§3.1.3.2 — not a Will Property; delivered, it would claim a subscription
    of each Will subscriber (§3.3.4)."""
    conn = RecordingConn()
    await _handled(broker, conn, Attach(connect=MQTTConnect(
        client_id='c', clean_start=True, keep_alive=60, will_topic='a/x', will_payload=b'w',
        will_properties={'subscription_identifier': [5]}), sender=conn))
    assert [(type(p), p.reason_code) for p in conn.packets()] == [
        (MQTTConnack, ReasonCode.MALFORMED_PACKET)]
