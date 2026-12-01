"""MQTT 5 property and CONNECT-flag validation, at the codec and on the wire.

§2.2.2.2: an Identifier not valid for its packet type is a Malformed Packet.
Each property but User Property, and Subscription Identifier in PUBLISH, is a
Protocol Error to repeat; Table 2-4's per-property rules bound some values.
§3.1.2.6: Will QoS 3 is a Malformed Packet.  A CONNECT refused this way is
answered with CONNACK and its reason; a later packet with DISCONNECT."""
import pytest

from blackbull.mqtt.messages import (
    RESERVED_FLAGS_0010,
    WILL_QOS_SHIFT,
    ConnectFlags,
    MQTTConnack,
    MQTTDecodeError,
    MQTTDisconnect,
    MQTTPacketType,
    PropertyId,
    ReasonCode,
    decode_packet,
    encode_variable_byte_integer,
)
from tests.caps._drive import connect, mqtt

P = PropertyId
MALFORMED, PROTOCOL = ReasonCode.MALFORMED_PACKET, ReasonCode.PROTOCOL_ERROR
CLEAN, WILL, RETAIN = ConnectFlags.CLEAN_START, ConnectFlags.WILL_FLAG, ConnectFlags.WILL_RETAIN


def props(*entries: bytes) -> bytes:
    body = b''.join(entries)
    return encode_variable_byte_integer(len(body)) + body


def prop(pid: PropertyId, value: int, width: int = 1) -> bytes:
    return bytes((pid,)) + value.to_bytes(width, 'big')


def vbi(pid: PropertyId, value: int) -> bytes:
    return bytes((pid,)) + encode_variable_byte_integer(value)


def text(pid: PropertyId, *strings: str) -> bytes:
    return bytes((pid,)) + b''.join(len(s).to_bytes(2, 'big') + s.encode() for s in strings)


def packet(kind: MQTTPacketType, body: bytes, flags: int = 0) -> bytes:
    return bytes((kind << 4 | flags,)) + encode_variable_byte_integer(len(body)) + body


def CONNECT(properties: bytes = b'\0', *, flags: int = CLEAN, will: bytes = b'\0') -> bytes:
    """Client id 'c'; a Will (topic 'w', payload 'x') when *flags* carry one."""
    tail = will + b'\0\1w\0\1x' if flags & WILL else b''
    return packet(MQTTPacketType.CONNECT, b'\0\4MQTT\5' + bytes((flags,)) + b'\0\x3c'
                  + properties + b'\0\1c' + tail)


def PUBLISH(properties: bytes) -> bytes:
    return packet(MQTTPacketType.PUBLISH, b'\0\3a/x' + properties + b'x')


def SUBSCRIBE(properties: bytes) -> bytes:
    return packet(MQTTPacketType.SUBSCRIBE, b'\0\1' + properties + b'\0\3a/x\0',
                  RESERVED_FLAGS_0010)


def CONNACK(properties: bytes) -> bytes:
    return packet(MQTTPacketType.CONNACK, b'\0\0' + properties)


#: wire packet -> the reason it is refused with, or None when it is valid
CODEC = {
    'User Property repeated': (PUBLISH(props(text(P.USER_PROPERTY, 'k', 'v'), text(P.USER_PROPERTY, 'k', 'w'))), None),
    'Subscription Identifier repeated in PUBLISH': (PUBLISH(props(vbi(P.SUBSCRIPTION_IDENTIFIER, 1), vbi(P.SUBSCRIPTION_IDENTIFIER, 2))), None),
    'Content Type repeated': (PUBLISH(props(text(P.CONTENT_TYPE, 'a'), text(P.CONTENT_TYPE, 'b'))), PROTOCOL),
    'Session Expiry Interval repeated': (CONNECT(props(prop(P.SESSION_EXPIRY_INTERVAL, 1, 4), prop(P.SESSION_EXPIRY_INTERVAL, 2, 4))), PROTOCOL),
    'Subscription Identifier repeated in SUBSCRIBE': (SUBSCRIBE(props(vbi(P.SUBSCRIPTION_IDENTIFIER, 1), vbi(P.SUBSCRIPTION_IDENTIFIER, 2))), PROTOCOL),
    'Session Expiry Interval in PUBLISH': (PUBLISH(props(prop(P.SESSION_EXPIRY_INTERVAL, 1, 4))), MALFORMED),
    'Will Delay Interval in PUBLISH': (PUBLISH(props(prop(P.WILL_DELAY_INTERVAL, 1, 4))), MALFORMED),
    'Topic Alias in CONNECT': (CONNECT(props(prop(P.TOPIC_ALIAS, 1, 2))), MALFORMED),
    'Topic Alias in SUBSCRIBE': (SUBSCRIBE(props(prop(P.TOPIC_ALIAS, 1, 2))), MALFORMED),
    'Topic Alias in Will Properties': (CONNECT(flags=CLEAN | WILL, will=props(prop(P.TOPIC_ALIAS, 1, 2))), MALFORMED),
    'Subscription Identifier in Will Properties': (CONNECT(flags=CLEAN | WILL, will=props(vbi(P.SUBSCRIPTION_IDENTIFIER, 5))), MALFORMED),
    'Will Delay Interval in Will Properties': (CONNECT(flags=CLEAN | WILL, will=props(prop(P.WILL_DELAY_INTERVAL, 1, 4))), None),
    'Receive Maximum 0': (CONNECT(props(prop(P.RECEIVE_MAXIMUM, 0, 2))), PROTOCOL),
    'Maximum Packet Size 0': (CONNECT(props(prop(P.MAXIMUM_PACKET_SIZE, 0, 4))), PROTOCOL),
    'Request Problem Information 2': (CONNECT(props(prop(P.REQUEST_PROBLEM_INFORMATION, 2))), PROTOCOL),
    'Request Response Information 2': (CONNECT(props(prop(P.REQUEST_RESPONSE_INFORMATION, 2))), PROTOCOL),
    'Subscription Identifier 0': (SUBSCRIBE(props(vbi(P.SUBSCRIPTION_IDENTIFIER, 0))), PROTOCOL),
    'Maximum QoS 2': (CONNACK(props(prop(P.MAXIMUM_QOS, 2))), PROTOCOL),
    'Authentication Data without Authentication Method': (
        CONNECT(props(text(P.AUTHENTICATION_DATA, 'x'))), PROTOCOL),
    'Will QoS 3': (CONNECT(flags=CLEAN | WILL | 3 << WILL_QOS_SHIFT), MALFORMED),
    'Will QoS without a Will': (CONNECT(flags=CLEAN | 1 << WILL_QOS_SHIFT), MALFORMED),
    'Will Retain without a Will': (CONNECT(flags=CLEAN | RETAIN), MALFORMED),
}


@pytest.mark.parametrize('wire,refused', CODEC.values(), ids=CODEC.keys())
def test_the_codec(wire, refused):
    if refused is None:
        decode_packet(wire)
        return
    with pytest.raises(MQTTDecodeError) as error:
        decode_packet(wire)
    assert error.value.reason_code == refused


#: packets of one session -> the broker's refusal
WIRE = {
    'a CONNECT Protocol Error': ([CONNECT(props(prop(P.RECEIVE_MAXIMUM, 0, 2)))], MQTTConnack, 'CONNACK 0x82'),
    'a malformed CONNECT': ([CONNECT(flags=CLEAN | WILL | 3 << WILL_QOS_SHIFT)], MQTTConnack, 'CONNACK 0x81'),
    'a Will naming a Subscription Identifier': (
        [CONNECT(flags=CLEAN | WILL, will=props(vbi(P.SUBSCRIPTION_IDENTIFIER, 5)))], MQTTConnack, 'CONNACK 0x81'),
    'a malformed first packet that is not a CONNECT': (
        [PUBLISH(props(prop(P.SESSION_EXPIRY_INTERVAL, 1, 4)))], MQTTConnack, 'close'),
    'a later Protocol Error': (
        [connect(), PUBLISH(props(text(P.CONTENT_TYPE, 'a'), text(P.CONTENT_TYPE, 'b')))], MQTTDisconnect, 'DISCONNECT 0x82'),
    'a later malformed packet': (
        [connect(), SUBSCRIBE(props(prop(P.TOPIC_ALIAS, 1, 2)))], MQTTDisconnect, 'DISCONNECT 0x81'),
    'a later invalid Subscription Identifier': (
        [connect(), SUBSCRIBE(props(vbi(P.SUBSCRIPTION_IDENTIFIER, 0)))], MQTTDisconnect, 'DISCONNECT 0x82'),
}


@pytest.mark.asyncio
@pytest.mark.parametrize('packets,answer,refusal', WIRE.values(), ids=WIRE.keys())
async def test_the_broker(packets, answer, refusal):
    assert await mqtt(packets, answer=answer) == refusal
