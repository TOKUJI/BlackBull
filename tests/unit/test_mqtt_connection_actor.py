"""End-to-end wiring tests for the two-actor MQTT topology.

These drive ``serve_connection`` against a live ``BrokerActor`` task using fake
reader/writer pairs — proving the per-connection actor, its reader loop, and the
broker exchange messages correctly over the inbox seam.  The full MQTT-5 wire
contract is covered by the conformance oracle (Phase 4); these are focused
topology smoke tests.
"""
import asyncio
import contextlib
from dataclasses import replace

import pytest

from blackbull import BlackBull
from blackbull.mqtt import MQTTExtension
from blackbull.mqtt.broker import BrokerActor
from blackbull.mqtt.connection import PacketFramer, serve_connection
from blackbull.mqtt.messages import (
    ReasonCode,
    MQTTConnect, MQTTConnack, MQTTPublish, MQTTPuback, MQTTPubcomp, MQTTPubrec,
    MQTTPubrel,
    MQTTSubscribe, MQTTSuback, MQTTPingreq, MQTTPingresp, MQTTDisconnect, MQTTPacketType,
    encode_packet, decode_packet,
)
from blackbull.server.cap_log import log_cap_hit
from blackbull.server.protocol_registry import ProtocolContext
from blackbull.server.recipient import AbstractReader
from blackbull.server.sender import AbstractWriter
from tests.harness import served
from tests.unit.test_mqtt_session_bounds import _advance

pytestmark = pytest.mark.asyncio


class _FakeReader(AbstractReader):
    def __init__(self):
        self._buf = bytearray()
        self._closed = False

    async def read(self, n: int) -> bytes:
        if not self._buf:
            await asyncio.sleep(0.005)
            return b''
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk

    def feed_packet(self, packet) -> None:
        self._buf.extend(encode_packet(packet))


class _FakeWriter(AbstractWriter):
    def __init__(self):
        self.written = bytearray()

    async def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def drain(self) -> None:
        pass

    def pop_packets(self) -> list:
        out, offset, buf = [], 0, bytes(self.written)
        while offset < len(buf):
            packet, consumed = decode_packet(buf[offset:])
            out.append(packet)
            offset += consumed
        self.written = self.written[offset:]
        return out


def _ctx(conn_id='c'):
    return ProtocolContext(peername=('127.0.0.1', 5), sockname=('0.0.0.0', 1883),
                           ssl=False, aggregator=None, connection_id=conn_id,
                           protocol='mqtt')


@contextlib.asynccontextmanager
async def _running_broker():
    broker = BrokerActor()
    task = asyncio.create_task(broker.run())
    try:
        yield broker
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _serve(broker, reader, ctx, app_handlers=None):
    """Spawn serve_connection as a background task; caller drives the reader."""
    writer = _FakeWriter()
    task = asyncio.create_task(
        serve_connection(reader, writer, ctx, broker, app_handlers=app_handlers))
    return writer, task


async def _drain(*tasks):
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# --------------------------------------------------------------------------

async def test_connect_round_trips_connack():
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        await asyncio.sleep(0.1)
        pkts = writer.pop_packets()
        await _drain(task)
    assert any(isinstance(p, MQTTConnack) and p.reason_code == ReasonCode.SUCCESS for p in pkts)


async def test_pingreq_answered_locally():
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTPingreq())
        await asyncio.sleep(0.1)
        pkts = writer.pop_packets()
        await _drain(task)
    assert any(isinstance(p, MQTTPingresp) for p in pkts)


async def test_a_small_maximum_packet_size_gets_the_short_puback_on_the_wire():
    """§3.4.2.1 — the 4-byte Success form reaches a peer whose limit is 5."""
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60,
                                       properties={'maximum_packet_size': 5}))
        reader.feed_packet(MQTTPublish(topic='t', payload=b'', qos=1, packet_id=5))
        await asyncio.sleep(0.1)
        wire = bytes(writer.written)
        await _drain(task)
    assert wire.endswith(bytes((0x40, 2, 0, 5)))


async def test_a_rejected_pubrec_on_the_wire_frees_the_window():
    """§4.9 — a PUBREC carrying an error code stops charging the window,
    so the next message goes out without waiting for a PUBCOMP."""
    async with _running_broker() as broker:
        sub_reader, pub_reader = _FakeReader(), _FakeReader()
        sub_writer, sub_task = await _serve(broker, sub_reader, _ctx('s'))
        _pub_writer, pub_task = await _serve(broker, pub_reader, _ctx('p'))
        sub_reader.feed_packet(MQTTConnect(
            client_id='c1', clean_start=True, keep_alive=60,
            properties={'receive_maximum': 1}))
        sub_reader.feed_packet(MQTTSubscribe(
            packet_id=1, subscriptions=[('t', 2)]))
        pub_reader.feed_packet(MQTTConnect(
            client_id='pub', clean_start=True, keep_alive=60))
        pub_reader.feed_packet(MQTTPublish(
            topic='t', payload=b'a', qos=2, packet_id=1))
        pub_reader.feed_packet(MQTTPublish(
            topic='t', payload=b'b', qos=2, packet_id=2))
        await asyncio.sleep(0.1)
        first = [p for p in sub_writer.pop_packets()
                 if isinstance(p, MQTTPublish)]
        assert [p.payload for p in first] == [b'a']

        sub_reader.feed_packet(MQTTPubrec(
            packet_id=first[0].packet_id,
            reason_code=ReasonCode.QUOTA_EXCEEDED))
        await asyncio.sleep(0.1)
        pkts = sub_writer.pop_packets()
        await _drain(sub_task, pub_task)

    assert not any(isinstance(p, MQTTPubrel) for p in pkts), (
        'the exchange ends at the rejected PUBREC (§2.2.1); no PUBREL follows')
    assert [p.payload for p in pkts if isinstance(p, MQTTPublish)] == [b'b'], (
        'a rejected PUBLISH kept charging the window')
    assert not any(isinstance(p, MQTTPubcomp) for p in pkts), (
        'the broker invented a PUBCOMP for an exchange it only acknowledged')


async def test_disconnect_detaches_client():
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTDisconnect(reason_code=ReasonCode.SUCCESS))
        await asyncio.sleep(0.1)
        await _drain(task)
        # Graceful disconnect with default expiry → session pruned, no live client.
        assert broker._clients == {}
        assert 'c1' not in broker._sessions


async def test_two_connections_publish_subscribe_routing():
    async with _running_broker() as broker:
        sub_reader = _FakeReader()
        sub_writer, sub_task = await _serve(broker, sub_reader, _ctx('sub'))
        sub_reader.feed_packet(MQTTConnect(client_id='sub', clean_start=True, keep_alive=60))
        sub_reader.feed_packet(MQTTSubscribe(packet_id=1, subscriptions=[('chat/+', 1)]))
        await asyncio.sleep(0.05)

        pub_reader = _FakeReader()
        pub_writer, pub_task = await _serve(broker, pub_reader, _ctx('pub'))
        pub_reader.feed_packet(MQTTConnect(client_id='pub', clean_start=True, keep_alive=60))
        pub_reader.feed_packet(MQTTPublish(topic='chat/general', payload=b'hi',
                                           qos=1, packet_id=100))
        await asyncio.sleep(0.1)

        sub_pkts = sub_writer.pop_packets()
        pub_pkts = pub_writer.pop_packets()
        await _drain(sub_task, pub_task)

    delivered = [p for p in sub_pkts if isinstance(p, MQTTPublish)]
    assert delivered and delivered[0].topic == 'chat/general'
    assert delivered[0].payload == b'hi'
    assert any(isinstance(p, MQTTPuback) and p.packet_id == 100 for p in pub_pkts)


async def test_on_message_tap_receives_message_object():
    from blackbull.mqtt import Message
    seen = []

    async def tap(msg):
        seen.append(msg)

    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx(),
                                    app_handlers=[('sensors/#', tap)])
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTPublish(topic='sensors/a/temp', payload=b'21', qos=0))
        await asyncio.sleep(0.1)
        await _drain(task)

    assert len(seen) == 1
    assert isinstance(seen[0], Message)
    assert seen[0].topic == 'sensors/a/temp'
    assert seen[0].payload == b'21'
    assert seen[0].qos == 0


async def test_on_message_tap_skips_non_matching_topic():
    seen = []

    async def tap(msg):
        seen.append(msg)

    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx(),
                                    app_handlers=[('sensors/#', tap)])
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTPublish(topic='other/topic', payload=b'x', qos=0))
        await asyncio.sleep(0.1)
        await _drain(task)

    assert seen == []


async def test_on_message_capture_param_injected_inline():
    """A ``{name}`` segment in the filter is injected as a keyword argument."""
    seen = {}

    async def tap(msg, room):
        seen['topic'] = msg.topic
        seen['room'] = room

    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx(),
                                    app_handlers=[('sensors/{room}/temp', tap)])
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTPublish(topic='sensors/kitchen/temp', payload=b'21', qos=0))
        await asyncio.sleep(0.1)
        await _drain(task)

    assert seen == {'topic': 'sensors/kitchen/temp', 'room': 'kitchen'}


async def test_on_message_dispatched_through_tap_actor():
    """In actor mode the connection offers to a decoupled TapActor."""
    from blackbull.mqtt import Message, TapActor
    seen = []

    async def tap(msg):
        seen.append(msg)

    tap_actor = TapActor([('sensors/#', tap)])
    tap_task = asyncio.create_task(tap_actor.run())
    try:
        async with _running_broker() as broker:
            reader = _FakeReader()
            writer = _FakeWriter()
            task = asyncio.create_task(
                serve_connection(reader, writer, _ctx(), broker, tap=tap_actor))
            reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
            reader.feed_packet(MQTTPublish(topic='sensors/a/temp', payload=b'9', qos=0))
            await asyncio.sleep(0.1)
            await _drain(task)
    finally:
        tap_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(tap_task)

    assert len(seen) == 1
    assert isinstance(seen[0], Message)
    assert seen[0].topic == 'sensors/a/temp'
    assert tap_actor.dropped == 0


async def test_on_message_tap_exception_is_isolated():
    async with _running_broker() as broker:
        reader = _FakeReader()

        async def boom(msg):
            raise RuntimeError('tap failure')

        writer, task = await _serve(broker, reader, _ctx(),
                                    app_handlers=[('#', boom)])
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True, keep_alive=60))
        reader.feed_packet(MQTTPublish(topic='a', payload=b'x', qos=1, packet_id=5))
        await asyncio.sleep(0.1)
        pkts = writer.pop_packets()
        await _drain(task)
    # Broker still acked despite the tap raising (isolation).
    assert any(isinstance(p, MQTTPuback) and p.packet_id == 5 for p in pkts)


async def test_unsupported_version_rejected():
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        reader.feed_packet(MQTTConnect(client_id='c1', clean_start=True,
                                       keep_alive=60, proto_level=4))
        await asyncio.sleep(0.1)
        pkts = writer.pop_packets()
        await _drain(task)
    assert any(isinstance(p, MQTTConnack) and p.reason_code == ReasonCode.UNSUPPORTED_PROTOCOL_VERSION for p in pkts)


@pytest.mark.parametrize('connected', [False, True])
@pytest.mark.parametrize('wire,reason', [
    (b'\x00\x00', ReasonCode.MALFORMED_PACKET),
    (b'\xc1\x00', ReasonCode.MALFORMED_PACKET),
    (b'\x30\x80\x80\x80\x80', ReasonCode.MALFORMED_PACKET),
    (b'\x10\x06\x00\x04MQTT', ReasonCode.MALFORMED_PACKET),
    (b'\x30\xff\xff\xff\x7f', ReasonCode.PACKET_TOO_LARGE),
])
async def test_invalid_wire_ends_connection_without_forwarding_trailing_packet(connected, wire, reason):
    async with _running_broker() as broker:
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx())
        if connected:
            reader.feed_packet(MQTTConnect(client_id='bad-wire', clean_start=True, keep_alive=60))
        reader._buf.extend(wire)
        reader.feed_packet(MQTTPingreq())
        try:
            await asyncio.wait_for(asyncio.shield(task), 1)
            packets = writer.pop_packets()
            if connected:
                assert [type(p) for p in packets] == [MQTTConnack, MQTTDisconnect]
                assert packets[-1].reason_code == reason
            else:
                # §4.13 — only a CONNECT in error is answered, with its reason.
                answered = wire[0] >> 4 == MQTTPacketType.CONNECT
                assert [(type(p), p.reason_code) for p in packets] == (
                    [(MQTTConnack, reason)] if answered else [])
            assert not broker._clients
        finally:
            await _drain(task)


async def test_malformed_connection_fires_will_once_and_leaves_no_tasks():
    async with _running_broker() as broker:
        subscriber = _FakeReader()
        sub_writer, sub_task = await _serve(broker, subscriber, _ctx('sub'))
        subscriber.feed_packet(MQTTConnect(client_id='sub', clean_start=True, keep_alive=60))
        subscriber.feed_packet(MQTTSubscribe(packet_id=1, subscriptions=[('will', 0)]))
        async with asyncio.timeout(1):
            while not any(isinstance(p, MQTTSuback) for p in sub_writer.pop_packets()):
                await asyncio.sleep(0)
        tasks_before = asyncio.all_tasks()
        reader = _FakeReader()
        writer, task = await _serve(broker, reader, _ctx('bad'))
        reader.feed_packet(MQTTConnect(client_id='bad', clean_start=True, keep_alive=60,
                                       will_topic='will', will_payload=b'gone'))
        reader._buf.extend(b'\xc1\x00')
        try:
            await asyncio.wait_for(asyncio.shield(task), 1)
            await asyncio.sleep(0)
            delivered = [p for p in sub_writer.pop_packets() if isinstance(p, MQTTPublish)]
            assert [(p.topic, p.payload) for p in delivered] == [('will', b'gone')]
            assert 'bad' not in broker._clients
            assert asyncio.all_tasks() <= tasks_before
            assert writer.pop_packets()[-1].reason_code == ReasonCode.MALFORMED_PACKET
        finally:
            await _drain(task, sub_task)


@pytest.mark.parametrize('cap', [0, 1048576])
async def test_four_remaining_length_continuations_close_without_more_input(cap, monkeypatch):
    from blackbull.env import reset_settings_cache

    monkeypatch.setenv('BB_MQTT_MAX_PACKET_SIZE', str(cap))
    reset_settings_cache()
    try:
        async with _running_broker() as broker:
            reader = _FakeReader()
            writer, task = await _serve(broker, reader, _ctx())
            reader.feed_packet(MQTTConnect(client_id='bad-length', clean_start=True, keep_alive=0))
            reader._buf.extend(b'\x30\x80\x80\x80\x80')
            try:
                await asyncio.wait_for(asyncio.shield(task), 1)
                packets = writer.pop_packets()
                assert [type(p) for p in packets] == [MQTTConnack, MQTTDisconnect]
                assert packets[-1].reason_code == ReasonCode.MALFORMED_PACKET
                assert not broker._clients
            finally:
                await _drain(task)
    finally:
        reset_settings_cache()


def mqtt_app(monkeypatch):
    monkeypatch.setenv('BB_MQTT_RECEIVE_MAXIMUM', '302')
    app = BlackBull()
    app.add_extension(MQTTExtension(port=0))
    return app


@pytest.fixture
def cap_server(caplog, monkeypatch, request):
    monkeypatch.setenv('BB_MQTT_MAX_SUBSCRIPTIONS', str(getattr(request, 'param', 1)))
    monkeypatch.setenv('BB_MQTT_MAX_QUEUED_MESSAGES', '1')
    monkeypatch.setenv('BB_MQTT_MAX_RETAINED', '1')
    app = mqtt_app(monkeypatch)

    @app.intercept('connection_accepted')
    async def record_identity(event):
        # Capture the server's ambient connection ID before MQTT handles CONNECT.
        log_cap_hit('accept_probe', 1, 0, peer=event.detail['peername'])

    def records(cap):
        return [r for r in caplog.records if getattr(r, 'cap', None) == cap]

    return app, records


async def closed_session(server, *packets):
    wire = await server.lazy_wire(port=server.server.protocol_ports['mqtt'])
    await wire.send(b''.join(encode_packet(p) for p in packets))
    ack = decode_packet(await wire.recv_all())
    assert isinstance(ack, MQTTConnack) and ack.reason_code == ReasonCode.SUCCESS
    return ack


async def test_delayed_will_keeps_original_connection_on_retained_refusal(cap_server):
    app, records = cap_server
    async with served(app) as server:
        await closed_session(
            server,
            MQTTConnect(client_id='c', clean_start=True, keep_alive=60,
                        properties={'session_expiry_interval': 60},
                        will_topic='will', will_payload=b'gone', will_retain=True,
                        will_properties={'will_delay_interval': 30}),
            MQTTPublish(topic='seed', payload=b'x', retain=True),
            MQTTDisconnect(reason_code=ReasonCode.DISCONNECT_WITH_WILL),
        )
        assert not records('mqtt_max_retained')
        await closed_session(server, MQTTConnect(client_id='c', clean_start=True, keep_alive=60),
                             MQTTDisconnect())

    original, replacement = records('accept_probe')
    assert original.connection_id and original.connection_id != replacement.connection_id
    hit, = records('mqtt_max_retained')
    assert hit.connection_id == original.connection_id
    assert original.peer and hit.peer == original.peer
    assert hit.scope_path == 'will'


async def read_packets(wire, count):
    framer = PacketFramer()
    replies = []
    while len(replies) < count:
        data = await wire.recv()
        assert data
        framer.feed(data)
        replies.extend(framer)
    return replies


async def connect_mqtt(server, client_id, *packets, clean_start=True,
                       session_present=False, **properties):
    wire = await server.lazy_wire(port=server.server.protocol_ports['mqtt'])
    connect_packet = MQTTConnect(client_id=client_id, clean_start=clean_start, keep_alive=60,
                                 properties=properties)
    await wire.send(b''.join(encode_packet(p) for p in (connect_packet, *packets)))
    replies = await read_packets(wire, 1 + len(packets))
    ack, *rest = replies
    assert isinstance(ack, MQTTConnack) and ack.reason_code == ReasonCode.SUCCESS
    assert ack.session_present is session_present
    assert ack.properties['receive_maximum'] == 302
    return wire, rest


async def detach_session(server, client_id, expiry):
    return await closed_session(server, MQTTConnect(
        client_id=client_id, clean_start=False, keep_alive=60,
        properties={'session_expiry_interval': expiry}), MQTTDisconnect())


async def test_later_deadlines_do_not_reschedule_the_earliest(caplog, monkeypatch):
    caplog.set_level('DEBUG', logger='blackbull.mqtt.broker')
    loop = asyncio.get_running_loop()
    call_at = loop.call_at
    scheduled = []

    def record_timer(when, callback, *args, **kwargs):
        if isinstance(getattr(callback, '__self__', None), BrokerActor):
            scheduled.append(when)
        return call_at(when, callback, *args, **kwargs)

    monkeypatch.setattr(loop, 'call_at', record_timer)
    async with served(mqtt_app(monkeypatch)) as server:
        watcher, _ = await connect_mqtt(server, 'watcher')
        await detach_session(server, 'early', 10)
        await detach_session(server, 'late', 20)
        assert len(scheduled) == 1

        # A CONNECT would sweep overdue sessions itself. Keep the observer connected.
        for elapsed, expired in [(15, ['early']), (10, ['early', 'late'])]:
            _advance(monkeypatch, elapsed)
            await watcher.send(encode_packet(MQTTPingreq()))
            assert await read_packets(watcher, 1) == [MQTTPingresp()]
            observed = [m for m in caplog.messages
                        if m.startswith('MQTT session ') and m.endswith(' expired')]
            assert observed == [f'MQTT session {cid!r} expired' for cid in expired]
        for cid in ('early', 'late'):
            await connect_mqtt(server, cid, clean_start=False, session_present=False)


@pytest.mark.parametrize('elapsed', [15, 25])
async def test_cancelling_earliest_deadline_preserves_later_session(
        caplog, monkeypatch, elapsed):
    caplog.set_level('DEBUG', logger='blackbull.mqtt.broker')
    async with served(mqtt_app(monkeypatch)) as server:
        await detach_session(server, 'early', 10)
        await detach_session(server, 'late', 20)
        early, _ = await connect_mqtt(server, 'early', clean_start=False, session_present=True)

        _advance(monkeypatch, elapsed)
        await early.send(encode_packet(MQTTPingreq()))
        assert await read_packets(early, 1) == [MQTTPingresp()]
        assert "MQTT session 'early' expired" not in caplog.messages
        assert ("MQTT session 'late' expired" in caplog.messages) is (elapsed >= 20)
        await connect_mqtt(server, 'late', clean_start=False, session_present=elapsed < 20)


async def test_repeated_resumes_discard_stale_deadlines(monkeypatch):
    monkeypatch.setenv('BB_MQTT_MAX_SESSIONS', '2')
    async with served(mqtt_app(monkeypatch)) as server:
        await detach_session(server, 'early', 1)
        for i in range(100):
            ack = await detach_session(server, 'late', 5)
            assert ack.session_present is (i > 0)
        _advance(monkeypatch, 3)
        resumed = await detach_session(server, 'late', 60)
        assert resumed.session_present
        _advance(monkeypatch, 4)
        await connect_mqtt(server, 'late', clean_start=False, session_present=True)


async def test_will_deadline_leaves_later_session_expiry_armed(cap_server, caplog, monkeypatch):
    caplog.set_level('DEBUG', logger='blackbull.mqtt.broker')
    app, _ = cap_server
    async with served(app) as server:
        watcher, (suback,) = await connect_mqtt(server, 'watcher', MQTTSubscribe(
            packet_id=1, subscriptions=[('w', 0)]))
        assert isinstance(suback, MQTTSuback)
        await closed_session(server, MQTTConnect(
            client_id='c', clean_start=True, keep_alive=60,
            properties={'session_expiry_interval': 30},
            will_topic='w', will_payload=b'gone',
            will_properties={'will_delay_interval': 10}),
            MQTTDisconnect(reason_code=ReasonCode.DISCONNECT_WITH_WILL))

        _advance(monkeypatch, 15)
        will, = await read_packets(watcher, 1)
        assert (will.topic, will.payload) == ('w', b'gone')
        assert "MQTT session 'c' expired" not in caplog.messages

        _advance(monkeypatch, 20)
        await watcher.send(encode_packet(MQTTPingreq()))
        assert await read_packets(watcher, 1) == [MQTTPingresp()]
        # CONNECT itself sweeps overdue sessions.
        assert "MQTT session 'c' expired" in caplog.messages
        await connect_mqtt(server, 'c', clean_start=False)


@pytest.mark.parametrize('later_session', [False, True])
async def test_due_wills_preserve_detach_order_without_pairwise_search(cap_server, monkeypatch, later_session):
    comparisons = 0

    class ClientId(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

    frames = PacketFramer.__iter__

    def tracked_client_ids(framer):
        for packet in frames(framer):
            if isinstance(packet, MQTTConnect):
                packet = replace(packet, client_id=ClientId(packet.client_id))
            yield packet

    monkeypatch.setattr(PacketFramer, '__iter__', tracked_client_ids)
    count = 48
    app, _ = cap_server
    async with served(app) as server:
        watcher, (suback,) = await connect_mqtt(server, 'watcher', MQTTSubscribe(
            packet_id=1, subscriptions=[('w', 0)]))
        assert isinstance(suback, MQTTSuback)
        if later_session:
            await closed_session(server, MQTTConnect(
                client_id='later', clean_start=True, keep_alive=60,
                properties={'session_expiry_interval': 60}), MQTTDisconnect())

        async def disconnect_with_will(i):
            await closed_session(server, MQTTConnect(
                client_id=str(i), clean_start=True, keep_alive=60,
                properties={'session_expiry_interval': 10 + 10 * (i % 2)},
                will_topic='w', will_payload=bytes([i]),
                will_properties={'will_delay_interval': 60}),
                MQTTDisconnect(reason_code=ReasonCode.DISCONNECT_WITH_WILL))

        for i in range(count):
            await disconnect_with_will(i)
        await watcher.send(encode_packet(MQTTPingreq()))
        assert await read_packets(watcher, 1) == [MQTTPingresp()]
        comparisons = 0
        _advance(monkeypatch, 30)
        publications = await read_packets(watcher, count)
        assert [(p.topic, p.payload) for p in publications] == [('w', bytes([i])) for i in range(count)]
        assert comparisons < count * 4

        # A second expiry must publish only the new Will.
        await disconnect_with_will(count)
        _advance(monkeypatch, 15)
        last, = await read_packets(watcher, 1)
        assert (last.topic, last.payload) == ('w', bytes([count]))
        await watcher.send(encode_packet(MQTTPingreq()))
        assert await read_packets(watcher, 1) == [MQTTPingresp()]


async def test_shared_replacement_with_no_local_disconnects_without_suback(cap_server):
    app, _ = cap_server
    async with served(app) as server:
        wire, (seed,) = await connect_mqtt(server, 'sub', MQTTSubscribe(
            packet_id=1, subscriptions=[('$share/g/t', 1)]))
        assert isinstance(seed, MQTTSuback) and seed.packet_id == 1
        assert seed.reason_codes == [ReasonCode.GRANTED_QOS_1]

        await wire.send(encode_packet(MQTTSubscribe(
            packet_id=2, subscriptions=[('$share/g/t', 0)],
            subscription_options=[{'no_local': True}])))
        assert await wire.recv_all() == encode_packet(
            MQTTDisconnect(reason_code=ReasonCode.PROTOCOL_ERROR))

        fresh, _ = await connect_mqtt(server, 'sub', clean_start=False)
        await fresh.send(encode_packet(MQTTDisconnect()))
        assert await fresh.closed()


@pytest.mark.parametrize('cap_server', [100], indirect=True)
async def test_filter_search_scales_with_entries_at_capacity(cap_server, monkeypatch):
    comparisons = 0

    class Topic(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            nonlocal comparisons
            comparisons += 1
            return super().__eq__(other)

    def count_filter_comparisons(data):
        packet = decode_packet(data)
        if isinstance(packet, MQTTSubscribe) and packet.packet_id == 2:
            packet.subscriptions[:] = [(Topic(name), qos) for name, qos in packet.subscriptions]
        return packet

    monkeypatch.setattr('blackbull.mqtt.connection.decode_packet', count_filter_comparisons)
    app, _ = cap_server
    entries = [('new', 0), ('99', 1), ('99', 2)] * 100
    async with served(app) as server:
        wire, (seed, result) = await connect_mqtt(
            server, 'sub',
            MQTTSubscribe(packet_id=1, subscriptions=[(str(i), 0) for i in range(100)]),
            MQTTSubscribe(packet_id=2, subscriptions=entries),
        )
        assert isinstance(seed, MQTTSuback) and seed.packet_id == 1
        assert seed.reason_codes == [0] * 100
        assert isinstance(result, MQTTSuback) and result.packet_id == 2
        assert result.reason_codes == [ReasonCode.QUOTA_EXCEEDED, 1, 2] * 100
        assert 0 < comparisons < 5 * len(entries)
        await wire.send(encode_packet(MQTTDisconnect()))
        await wire.recv_all()


async def test_cap_summary_by_responsible_connection(cap_server):
    app, records = cap_server

    def check_summary(cap, owner, *, closed):
        hits = records(cap)
        expected = [0, 100, 100] + ([99] if closed else [])
        assert [getattr(r, 'suppressed', 0) for r in hits] == expected
        assert owner.connection_id and all(r.connection_id == owner.connection_id for r in hits)
        assert owner.peer and hits[0].peer == owner.peer
        if closed:
            assert hits[-1].peer == owner.peer

    async with served(app) as server:
        sub, (granted,) = await connect_mqtt(server, 'sub', MQTTSubscribe(
            packet_id=1, subscriptions=[('t', 1)] + [('extra', 1)] * 300
        ), receive_maximum=1)
        assert isinstance(granted, MQTTSuback)
        assert granted.reason_codes == [1] + [ReasonCode.QUOTA_EXCEEDED] * 300

        pub, _ = await connect_mqtt(server, 'pub')
        await pub.send(encode_packet(MQTTPublish(topic='seed', payload=b'x', retain=True)))
        extra = encode_packet(MQTTPublish(topic='other', payload=b'x', retain=True))
        await pub.send(b''.join(
            (extra if i > 2 else b'') +
            encode_packet(MQTTPublish(topic='t', payload=b'x', qos=1, packet_id=i))
            for i in range(1, 303)
        ))
        await pub.send(encode_packet(MQTTDisconnect()))
        await pub.recv_all()

        subscriber, publisher = records('accept_probe')
        assert subscriber.connection_id != publisher.connection_id
        check_summary('mqtt_max_retained', publisher, closed=True)
        caps = ('mqtt_max_subscriptions', 'mqtt_max_queued_messages')
        for cap in caps:
            check_summary(cap, subscriber, closed=False)
        await sub.send(encode_packet(MQTTDisconnect()))
        await sub.recv_all()
        for cap in caps:
            check_summary(cap, subscriber, closed=True)


@pytest.mark.parametrize('fields,reason', [
    (dict(will_topic='t', will_payload=b'\xff',
          will_properties={'payload_format_indicator': 1}), ReasonCode.PAYLOAD_FORMAT_INVALID),
    (dict(will_topic='a/+'), ReasonCode.TOPIC_NAME_INVALID),
    (dict(will_topic='#'), ReasonCode.TOPIC_NAME_INVALID),
    (dict(will_topic=''), ReasonCode.TOPIC_NAME_INVALID),
    (dict(will_topic='a\0b'), ReasonCode.MALFORMED_PACKET),
    (dict(username='a\0b'), ReasonCode.MALFORMED_PACKET),
])
async def test_bad_will_or_username_cannot_take_over(cap_server, fields, reason):
    app, _ = cap_server
    async with served(app) as server:
        owner, _ = await connect_mqtt(server, 'c')
        other = await server.lazy_wire(port=server.server.protocol_ports['mqtt'])
        await other.send(encode_packet(MQTTConnect(
            client_id='c', clean_start=True, keep_alive=60, **fields)))
        ack = decode_packet(await other.recv_all())
        assert isinstance(ack, MQTTConnack) and ack.reason_code == reason
        await owner.send(encode_packet(MQTTPingreq()))
        pong, = await read_packets(owner, 1)
        assert isinstance(pong, MQTTPingresp)
        await connect_mqtt(server, 'new')


@pytest.mark.parametrize('properties', [
    {'content_type': 'a\0b'}, {'response_topic': 'a\0b'},
    {'user_properties': [('a\0b', 'v')]}, {'user_properties': [('k', 'a\0b')]},
])
async def test_nul_text_never_reaches_subscriber(cap_server, properties):
    app, _ = cap_server
    async with served(app) as server:
        observer, (ack,) = await connect_mqtt(
            server, 'sub', MQTTSubscribe(packet_id=1, subscriptions=[('t', 0)]))
        assert isinstance(ack, MQTTSuback) and ack.reason_codes == [ReasonCode.SUCCESS]
        publisher, _ = await connect_mqtt(server, 'pub')
        await publisher.send(encode_packet(MQTTPublish(
            topic='t', payload=b'\0', properties=properties)))
        refusal = decode_packet(await publisher.recv_all())
        assert isinstance(refusal, MQTTDisconnect)
        assert refusal.reason_code == ReasonCode.MALFORMED_PACKET
        await observer.send(encode_packet(MQTTPingreq()))
        pong, = await read_packets(observer, 1)
        assert isinstance(pong, MQTTPingresp)
