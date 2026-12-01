"""Single-owner MQTT routing and session state.

Per-connection actors send commands through the serial broker inbox. Keep
admission, retirement and session mutations on that FIFO boundary.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable
from dataclasses import dataclass, field, replace
from math import ceil
from random import getrandbits
from time import monotonic as _message_clock
from typing import Any
from weakref import WeakSet

from ..actor import Actor, Message as ActorMessage
from ..server.cap_log import log_cap_hit
from .mailbox import Mailbox, MailboxClosed, MailboxTooLarge
from .messages import (
    MQTTConnect, MQTTConnack, MQTTDisconnect, MQTTReasonCode,
    MQTTPublish, MQTTPuback, MQTTPubrec, MQTTPubrel, MQTTPubcomp,
    MQTTSubscribe, MQTTSuback,
    MQTTUnsubscribe, MQTTUnsuback, MQTTPingresp, MQTTAuth,
    ProtocolLevel, ReasonCode, SESSION_EXPIRY_NEVER,
    split_shared, topic_matches_filter, validate_topic_name, validate_topic_filter, encode_packet,
    encode_short_ack, _matches_filter,
)

logger = logging.getLogger(__name__)

# QoS 2 flow states (§4.3.3).  Named so every transition — inbound
# PUBLISH→PUBREC, outbound PUBLISH→PUBREL — reads as one word rather than a
# bare string literal scattered across the handlers.
_QOS2_IN_PUBREC_SENT = 'PUBREC_SENT'      # inbound: PUBREC sent, awaiting PUBREL

_QOS2_OUT_PUBLISH_SENT = 'PUBLISH_SENT'   # outbound: PUBLISH sent, awaiting PUBREC
_QOS2_OUT_PUBREL_SENT = 'PUBREL_SENT'     # outbound: PUBREL sent, awaiting PUBCOMP


class _ExpiringProperties(dict[str, Any]):
    def __init__(self, properties: dict[str, Any], deadline: float) -> None:
        super().__init__(properties)
        self.deadline = deadline

    def remaining(self) -> int:
        return max(0, ceil(self.deadline - _message_clock()))


class _TimedPublish:
    __slots__ = ('topic', 'payload', 'qos', 'retain', 'properties')

    def __init__(self, packet: MQTTPublish, deadline: float) -> None:
        self.topic = packet.topic
        self.payload = packet.payload
        self.qos = packet.qos
        self.retain = packet.retain
        self.properties = _ExpiringProperties(packet.properties, deadline)


def _delivery_properties(properties, identifiers=(), *, track_delivery=False, redrive=False):
    if not properties:
        return {'subscription_identifier': list(identifiers)} if identifiers else {}
    if not isinstance(properties, _ExpiringProperties):
        outbound = dict(properties)
    else:
        remaining = properties.remaining()
        if not remaining and not redrive:
            return None
        outbound = (_ExpiringProperties(properties, properties.deadline)
                    if track_delivery else properties.copy())
        outbound['message_expiry_interval'] = remaining
    if identifiers:
        outbound['subscription_identifier'] = list(identifiers)
    return outbound


# -- Level A messages: connection actor -> broker ---------------------------

@dataclass
class Attach(ActorMessage):
    """A client's CONNECT arrived; register it and reply with CONNACK."""
    connect: MQTTConnect | None = field(default=None, compare=False, repr=False)


@dataclass
class ClientSubscribe(ActorMessage):
    """A SUBSCRIBE arrived; record its filters and reply with SUBACK."""

    subscribe: MQTTSubscribe | None = field(default=None, compare=False, repr=False)


@dataclass
class ClientUnsubscribe(ActorMessage):
    """An UNSUBSCRIBE arrived; drop its filters and reply with UNSUBACK."""

    unsubscribe: MQTTUnsubscribe | None = field(default=None, compare=False, repr=False)


@dataclass
class ClientPublish(ActorMessage):
    """A PUBLISH arrived; route it to matching subscribers.

    ``admitted`` is an optional future the broker resolves with whether the
    sender still held a session when this packet reached the front of the
    inbox.  A reader may pipeline PUBLISH ahead of CONNACK, and only the
    broker's own FIFO knows whether a rejection or a takeover overtook it, so
    a caller that must act after the packet is accepted awaits this rather
    than assuming the send succeeded.
    """

    publish: MQTTPublish | None = field(default=None, compare=False, repr=False)
    admitted: asyncio.Future[bool] | None = field(default=None, compare=False, repr=False)
    deadline: float | None = field(init=False, default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.publish is not None and self.publish.properties:
            if (expiry := self.publish.properties.get('message_expiry_interval')) is not None:
                self.deadline = _message_clock() + expiry


@dataclass
class ClientPing(ActorMessage):
    """A PINGREQ whose reply must follow CONNECT admission."""


@dataclass
class ClientAuth(ActorMessage):
    """An AUTH packet; it does not grant or renew connection admission."""


@dataclass
class ClientProtocolError(ActorMessage):
    """A terminal wire or client-direction error, ordered after admission."""

    reason_code: int = ReasonCode.PROTOCOL_ERROR


@dataclass
class ClientPuback(ActorMessage):
    """The client's PUBACK; the outbound QoS 1 message for this packet id is
    delivered and its slot is free."""

    packet_id: int | None = field(default=None, compare=False, repr=False)


@dataclass
class ClientPubrec(ActorMessage):
    """The client's PUBREC for an outbound QoS 2 message.

    A ``reason_code`` below 0x80 is answered with PUBREL and the flow waits
    for PUBCOMP (§4.3.3-4); an error code (§2.4) ends the exchange — no
    PUBREL, and the packet identifier and window slot are released (§2.2.1,
    §4.9). A successful PUBREC keeps its window slot until PUBCOMP.
    """

    packet_id: int | None = field(default=None, compare=False, repr=False)
    reason_code: int = ReasonCode.SUCCESS


@dataclass
class ClientPubrel(ActorMessage):
    """The client's PUBREL for an inbound QoS 2 message; the broker releases
    the held message and answers with PUBCOMP."""

    packet_id: int | None = field(default=None, compare=False, repr=False)


@dataclass
class ClientPubcomp(ActorMessage):
    """The client's PUBCOMP; the outbound QoS 2 exchange for this packet id is
    finished and its slot is free."""

    packet_id: int | None = field(default=None, compare=False, repr=False)


@dataclass
class Detach(ActorMessage):
    """A client's connection is ending (``graceful=False`` keeps its Will due).

    ``session_expiry_interval`` carries the property of the same name from
    the client's DISCONNECT (§3.14.2.2.2), which may shorten — but never
    lengthen — what its CONNECT declared.  ``None`` means the packet did
    not carry one, or the connection ended without a DISCONNECT at all.
    """
    graceful: bool = field(default=True, compare=False, repr=False)
    session_expiry_interval: int | None = field(
        default=None, compare=False, repr=False)
    processed: asyncio.Event | None = field(default=None, compare=False, repr=False)


@dataclass
class _SweepExpired(ActorMessage):
    """Self-message posted by the expiry timer.

    The timer callback must not touch ``_sessions`` directly: the actor
    model makes the inbox loop the only writer of an actor's state, and a
    ``TimerHandle`` fires outside it.  So the callback only enqueues this.
    """


# -- Level A messages: broker -> connection actor ---------------------------

@dataclass
class Send(ActorMessage):
    """Offer *packet* to the connection's bounded, sole-writer handoff."""
    packet: Any = field(default=None, compare=False, repr=False)
    _encoded: bytes | None = field(default=None, init=False, compare=False, repr=False)

    def wire_bytes(self) -> bytes:
        if self._encoded is None:
            self._encoded = encode_packet(self.packet)
        return self._encoded


@dataclass
class Close(ActorMessage):
    """Tell the connection actor to close (e.g. CONNECT rejected)."""
    reason_code: int | None = field(default=None, compare=False, repr=False)


def _input_size(msg: ActorMessage) -> int:
    """Charge retained packet data; compact lifecycle/ACK messages cost a slot.

    Decoded packets carry their wire size. In-process packets use the same
    codec to account for topic strings and properties as well as payloads.
    ACK envelopes retain only an identifier, not the peer's property map.
    """
    packet = None
    if isinstance(msg, Attach):
        packet = msg.connect
    elif isinstance(msg, ClientPublish):
        packet = msg.publish
    elif isinstance(msg, ClientSubscribe):
        packet = msg.subscribe
    elif isinstance(msg, ClientUnsubscribe):
        packet = msg.unsubscribe
    if packet is not None:
        return packet[1] or len(encode_packet(packet))
    return 1


def _valid_filter(topic_filter: str) -> bool:
    """Bool wrapper over [`validate_topic_filter`][].

    The validator has a mixed contract — it returns ``False`` for a null char
    but *raises* ``ValueError`` for structural violations.  The broker only
    needs a yes/no, so normalise both failure shapes to ``False`` here.
    """
    try:
        return validate_topic_filter(topic_filter)
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class _Held:
    """One delivery waiting for room in a client's Receive Maximum window.

    Deliberately not an ``MQTTPublish``: the packet does not exist yet.
    Its Packet Identifier is allocated when it is finally sent, so a
    long-waiting message never occupies an identifier.
    """
    publish: Any
    qos: int
    retain: bool
    identifiers: tuple[int, ...]


@dataclass
class _Window:
    """§4.9 — one Network Connection's outbound quota.

    ``limit`` is the Receive Maximum this connection declared (65535 when
    the property is absent), ``awaiting`` the packet ids awaiting PUBACK,
    PUBCOMP or error PUBREC on this connection — never the session's stored
    pending count, which spans connections — ``redrives`` what it still owes from the
    session, in send order.
    """
    limit: int = 65535
    awaiting: set[int] = field(default_factory=set)
    redrives: deque[int] = field(default_factory=deque)

    def has_room(self) -> bool:
        return len(self.awaiting) < self.limit


def _new_broker_session() -> dict[str, Any]:
    """Per-client session state owned by the broker (§3.1.2.11)."""
    return {
        # list[tuple[str, int, dict]] — (filter, qos, options).  §3.1.2.11
        # requires subscription *options* (No Local / Retain As Published /
        # Retain Handling) to be session state, so each entry carries the full
        # options dict and survives a Clean Start = 0 reconnect.
        'subscriptions': [],
        'pending_qos1_out': {},     # packet_id -> MQTTPublish awaiting PUBACK
        'pending_qos2_in': {},      # packet_id -> state str (PUBREC sent ...)
        # packet_id -> {'state': _QOS2_OUT_*, 'packet': MQTTPublish}.  The
        # PUBLISH itself is kept (not just the state) so §4.4 reconnect replay
        # can retransmit it with DUP=1 while still awaiting PUBREC.
        'pending_qos2_out': {},
        # Bound pending messages separately from the peer Receive Maximum window.
        'outbound_queue': deque(),
        # packet_id -> None: unacknowledged outbound sends in send order.
        # §4.4 (MQTT-4.4.0-2) requires retransmissions in that order, which
        # spans both QoS buckets while each bucket only knows its own.
        '_send_order': {},
        # The interval the client declared (§3.1.2.11.2), and the monotonic
        # instant it resolves to.  They are separate because the interval is
        # session state that survives a reconnect, while the deadline only
        # exists while the client is *away*: ``None`` means either connected
        # or never expires, and both are states no sweep may collect.
        '_expiry': 0,
        '_expires_at': None,
        '_next_pid': 0,
    }


class BrokerActor(Actor):
    """Single owner of all MQTT routing state (one per app/worker).

    Connection actors ``send`` it client events; it ``send``s ``Send``/``Close``
    back to them.  Serial inbox processing means no locks and no shared mutable
    state — the design goal of the actor split.
    """

    def __init__(self, *, max_retained: int | None = None,
                 max_queued: int | None = None,
                 receive_maximum: int | None = None,
                 max_packet_size: int | None = None,
                 max_subscriptions: int | None = None,
                 max_sessions: int | None = None,
                 inbox_maxsize: int | None = None,
                 inbox_max_bytes: int | None = None) -> None:
        super().__init__()
        # The broker advertises ``maximum_packet_size`` but does not enforce it
        # — the framer does, one layer down, because that is where the bytes
        # are.  It is read here so CONNACK states the same number the
        # connection actually applies.
        from ..env import get_settings  # noqa: PLC0415
        settings = get_settings()
        self._mailbox = Mailbox(
            settings.mqtt_broker_inbox_maxsize if inbox_maxsize is None else inbox_maxsize,
            settings.mqtt_broker_inbox_max_bytes if inbox_max_bytes is None else inbox_max_bytes,
            _input_size)
        self._sweep_pending = False
        self._max_retained = (settings.mqtt_max_retained
                              if max_retained is None else max_retained)
        self._max_queued = (settings.mqtt_max_queued_messages
                            if max_queued is None else max_queued)
        self._receive_maximum = (settings.mqtt_receive_maximum
                                 if receive_maximum is None else receive_maximum)
        self._max_packet_size = (settings.mqtt_max_packet_size
                                 if max_packet_size is None else max_packet_size)
        # Bound per-session state, total sessions and expiry independently.
        self._max_subscriptions = (settings.mqtt_max_subscriptions
                                   if max_subscriptions is None
                                   else max_subscriptions)
        self._max_sessions = (settings.mqtt_max_sessions
                              if max_sessions is None else max_sessions)
        self._clients = {}          # client_id -> live connection Actor
        self._client_by_conn = {}   # id(conn) -> client_id
        # conn -> Maximum Packet Size declared in CONNECT; absent = no limit.
        self._peer_max_packet_size: dict[Actor, int] = {}
        # §4.9 — one window per Network Connection.  A session outlives
        # connections, so it holds QoS flows and never a window.
        self._window: dict[Actor, _Window] = {}
        self._sessions = {}         # client_id -> session dict
        self._retained = {}         # topic -> MQTTPublish
        self._next_retained_expiry: float | None = None
        self._wills = {}            # client_id -> (Will template, Will Delay Interval)
        # §3.1.3.2.2 — client_id -> (Will, loop time it falls due) for a
        # session that outlived its connection.
        self._pending_wills: dict[str, tuple[MQTTPublish, float]] = {}
        # Derive share-group membership from live subscriptions; retain only rotation position.
        self._share_rotation: dict[tuple[str, str], int] = {}
        # Armed at the earliest session expiry or pending Will; unarmed while none is due.
        self._expiry_timer: asyncio.TimerHandle | None = None
        # CONNECT is allowed once per transport, including failed attempts.
        # Weak references retain that fact while queued messages can name the
        # actor, without retaining a history of disconnected clients.
        self._seen_connections: WeakSet[Actor] = WeakSet()

    def close(self) -> None:
        """Release the timer and wake producers whose consumer has stopped."""
        while not self._mailbox.empty():
            msg = self._mailbox.get_nowait()
            if isinstance(msg, Detach) and msg.processed is not None:
                msg.processed.set()
            self._publish_admission(msg, False)
            self._mailbox.task_done()
        self._mailbox.close(discard=True)
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
            self._expiry_timer = None

    @property
    def _inbox(self) -> Mailbox:
        return self._mailbox

    async def send(self, msg: ActorMessage) -> None:
        try:
            self._inbox.put_nowait(msg)
        except (asyncio.QueueFull, MailboxTooLarge) as exc:
            size = _input_size(msg)
            byte_cap = self._inbox.queued_bytes + size > self._inbox.max_bytes
            log_cap_hit(
                'mqtt_broker_inbox_max_bytes' if byte_cap else 'mqtt_broker_inbox_maxsize',
                requested=self._inbox.queued_bytes + size if byte_cap else self._inbox.qsize() + 1,
                limit=self._inbox.max_bytes if byte_cap else self._inbox.maxsize,
                protocol='mqtt')
            if isinstance(exc, MailboxTooLarge):
                raise
            await self._inbox.put(msg)

    async def run(self) -> None:
        try:
            while True:
                msg = await self._inbox.get()
                try:
                    if self._sweep_pending and not isinstance(msg, _SweepExpired):
                        self._sweep_pending = False
                        for will in self._sweep_expired():
                            await self._publish_will(will)
                    await self._handle(msg)
                finally:
                    self._inbox.task_done()
                # A buffered producer/consumer pair must still let admission,
                # cancellation and expiry callbacks run.
                await asyncio.sleep(0)
        except MailboxClosed:
            logger.debug("Broker mailbox closed; stopping run loop.")
        finally:
            self.close()

    # -- dispatch -----------------------------------------------------------

    async def _handle(self, msg: ActorMessage) -> None:
        if isinstance(msg, Attach):
            await self._on_attach(msg.sender, msg.connect)
            return
        if isinstance(msg, Detach):
            try:
                await self._on_detach(msg.sender, msg.graceful,
                                      msg.session_expiry_interval)
            finally:
                if msg.processed is not None:
                    msg.processed.set()
            return
        if isinstance(msg, _SweepExpired):
            self._sweep_pending = False
            for will in self._sweep_expired():
                await self._publish_will(will)
            return

        # Admission belongs to the broker's FIFO, not to the reader that
        # queued the packet. A CONNECT rejection or takeover may precede a
        # packet already in this inbox while the old writer is closing.
        session = self._session_for(msg.sender)
        self._publish_admission(msg, session is not None)
        if session is None:
            if msg.sender is not None and msg.sender not in self._seen_connections:
                self._seen_connections.add(msg.sender)
                await msg.sender.send(Close(reason_code=ReasonCode.PROTOCOL_ERROR))
            return

        if isinstance(msg, ClientPublish):
            await self._on_publish(msg.sender, msg.publish, msg.deadline, session)
        elif isinstance(msg, ClientSubscribe):
            await self._on_subscribe(msg.sender, msg.subscribe)
        elif isinstance(msg, ClientUnsubscribe):
            await self._on_unsubscribe(msg.sender, msg.unsubscribe)
        elif isinstance(msg, ClientPubrel):
            await self._on_pubrel(msg.sender, msg.packet_id)
        elif isinstance(msg, ClientPubrec):
            await self._on_pubrec(msg.sender, msg.packet_id, msg.reason_code)
        elif isinstance(msg, ClientPubcomp):
            await self._clear_pending(msg.sender, 'pending_qos2_out',
                                      msg.packet_id)
        elif isinstance(msg, ClientPuback):
            await self._clear_pending(msg.sender, 'pending_qos1_out',
                                      msg.packet_id)
        elif isinstance(msg, ClientPing):
            await msg.sender.send(Send(packet=MQTTPingresp()))
        elif isinstance(msg, ClientAuth):
            await msg.sender.send(Send(packet=MQTTAuth(reason_code=ReasonCode.SUCCESS)))
        elif isinstance(msg, ClientProtocolError):
            await self._disconnect(msg.sender, msg.reason_code)
        else:  # pragma: no cover - connection actor sends only the above
            logger.debug('BrokerActor ignoring %s', type(msg).__name__)

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _publish_admission(msg: ActorMessage, admitted: bool) -> None:
        if isinstance(msg, ClientPublish) and msg.admitted is not None:
            if not msg.admitted.done():
                msg.admitted.set_result(admitted)

    def _session_for(self, conn):
        client_id = self._client_by_conn.get(id(conn))
        if client_id is None or self._clients.get(client_id) is not conn:
            return None
        return self._sessions.get(client_id)

    async def _disconnect(self, conn, reason_code) -> None:
        # Retire before the next inbox command, independently of how long the
        # sole writer needs to flush DISCONNECT and its preceding packets.
        await self._on_detach(conn, graceful=False)
        await conn.send(Send(packet=MQTTDisconnect(reason_code=reason_code)))
        await conn.send(Close(reason_code=reason_code))

    async def _refuse(self, conn, reason_code, *, limit: int | None = None) -> None:
        # [MQTT-3.14.0-1] — DISCONNECT only ever follows CONNACK.
        reject = Send(packet=MQTTConnack(
            session_present=False, reason_code=reason_code))
        if limit is None or len(reject.wire_bytes()) <= limit:
            await conn.send(reject)
        await conn.send(Close(reason_code=reason_code))

    async def _fit_or_refuse(self, conn, ack: Send, limit: int) -> Send | None:
        """The CONNACK *ack* shrunk to the peer's Maximum Packet Size.

        Full first, then one without our advertised limits — [MQTT-3.2.2-16]
        an assigned identifier is not optional.  ``None`` ⇒ neither fits and
        the connection is refused here ([MQTT-3.1.2-24]).
        """
        if len(ack.wire_bytes()) <= limit:
            return ack
        packet = ack.packet
        assigned = (packet.properties or {}).get('assigned_client_identifier')
        trimmed = Send(packet=MQTTConnack(
            session_present=packet.session_present,
            reason_code=ReasonCode.SUCCESS,
            properties={'assigned_client_identifier': assigned}
            if assigned is not None else {}))
        if len(trimmed.wire_bytes()) <= limit:
            return trimmed
        await self._refuse(conn, ReasonCode.PACKET_TOO_LARGE, limit=limit)
        return None

    def _fits_peer(self, peer_limit: int, send: Send) -> bool:
        """Whether *send* fits *peer_limit*. Call before booking anything."""
        return len(send.wire_bytes()) <= peer_limit

    def _reply(self, conn, packet) -> Awaitable[None]:
        """Send an acknowledgement within the peer's Maximum Packet Size:
        full, else its short form, else end the connection (§3.1.2-24).

        Only a SUBACK or UNSUBACK can reach the last: every admitted limit
        holds the smallest CONNACK, and with it every short PUBACK–PUBCOMP,
        DISCONNECT, AUTH and PINGRESP.  Await the result.
        """
        send = Send(packet=packet)
        limit = self._peer_max_packet_size.get(conn)
        if limit is not None and len(send.wire_bytes()) > limit:
            short = encode_short_ack(packet)
            if short is None or len(short) > limit:
                return self._disconnect(conn, ReasonCode.PACKET_TOO_LARGE)
            send._encoded = short
        return conn.send(send)

    @staticmethod
    def _has_free_pid(session) -> bool:
        return (len(session['pending_qos1_out'])
                + len(session['pending_qos2_out'])) < 65535

    @staticmethod
    def _alloc_pid(session) -> int:
        """Allocate a nonzero packet id excluding ids awaiting acknowledgement in either outbound QoS bucket.
        """
        pending1 = session.get('pending_qos1_out') or {}
        pending2 = session.get('pending_qos2_out') or {}
        pid = session.get('_next_pid', 0)
        for _ in range(65535):
            pid = (pid % 65535) + 1
            if pid not in pending1 and pid not in pending2:
                session['_next_pid'] = pid
                return pid
        # All 65535 identifiers are in flight — far past any conformant bound.
        raise RuntimeError('No free MQTT packet identifier (65535 in flight)')

    def _store_retained(self, publish) -> bool:
        """Store, update or delete a retained message.  ``False`` = refused.

        The return value is what lets the acknowledgement carry the truth:
        a refusal that only reaches the log leaves the publisher believing
        its retained message is live.
        """
        # §3.3.2.3 — a zero-length retained payload deletes the retained message.
        properties = publish.properties
        deadline = (properties.deadline
                    if isinstance(properties, _ExpiringProperties) else None)
        if publish.payload == b'' or (deadline is not None and deadline <= _message_clock()):
            self._retained.pop(publish.topic, None)
            return True
        # The cap counts *topics*, so it only binds a topic that is not already
        # retained.  Updating and deleting stay available at the cap on
        # purpose: a client locked out of correcting its own retained state
        # would be worse off than one that could never set it, and deletion is
        # the operation that frees the very room being contended for.
        if (self._max_retained
                and publish.topic not in self._retained
                and len(self._retained) >= self._max_retained):
            self._reap_retained()
            if len(self._retained) >= self._max_retained:
                log_cap_hit('mqtt_max_retained',
                            requested=len(self._retained) + 1,
                            limit=self._max_retained,
                            scope_path=publish.topic,
                            protocol='mqtt')
                return False
        self._retained[publish.topic] = publish
        if deadline is not None and (self._next_retained_expiry is None
                                     or deadline < self._next_retained_expiry):
            self._next_retained_expiry = deadline
        return True

    def _reap_retained(self) -> None:
        deadline = self._next_retained_expiry
        if deadline is None or (now := _message_clock()) < deadline:
            return
        next_expiry = None
        for topic, retained in list(self._retained.items()):
            properties = retained.properties
            if isinstance(properties, _ExpiringProperties):
                expires = properties.deadline
                if expires <= now:
                    del self._retained[topic]
                elif next_expiry is None or expires < next_expiry:
                    next_expiry = expires
        self._next_retained_expiry = next_expiry

    @staticmethod
    def _book(session, window, packet_id) -> None:
        """Book a new QoS>0 PUBLISH: its place in send order (§4.4) and one
        window slot (§4.9).  A re-drive only takes the slot."""
        session['_send_order'][packet_id] = None
        window.awaiting.add(packet_id)

    @staticmethod
    def _forget(session, bucket, packet_id) -> None:
        """A flow that is done: drop its state and its place in send order."""
        session[bucket].pop(packet_id, None)
        session['_send_order'].pop(packet_id, None)

    async def _clear_pending(self, conn, bucket, packet_id) -> None:
        """The client acknowledged this flow: free its slot, drop its state,
        and let one more send through."""
        session = self._session_for(conn)
        if session is None or packet_id not in session[bucket]:
            return
        if (bucket == 'pending_qos2_out'
                and session[bucket][packet_id]['state'] != _QOS2_OUT_PUBREL_SENT):
            return
        window = self._window[conn]
        window.awaiting.discard(packet_id)
        self._forget(session, bucket, packet_id)
        await self._drain_outbound(conn, session, window)

    # -- handlers -----------------------------------------------------------

    async def _on_attach(self, conn, connect) -> None:
        if conn is None:
            return
        if conn in self._seen_connections:
            if self._session_for(conn) is not None:
                await self._disconnect(conn, ReasonCode.PROTOCOL_ERROR)
            return
        self._seen_connections.add(conn)
        limit = connect.properties.get('maximum_packet_size')
        if connect.proto_level != ProtocolLevel.V5_0:
            await self._refuse(conn, ReasonCode.UNSUPPORTED_PROTOCOL_VERSION,
                               limit=limit)
            return
        # §3.1.2.11.3 — a declared zero is a Protocol Error, not "no limit";
        # 65535 is the answer only to an absent property.
        if connect.properties.get('receive_maximum') == 0:
            await self._refuse(conn, ReasonCode.PROTOCOL_ERROR, limit=limit)
            return
        # §3.1.3.2 — not a Will Property; delivered, it would name a
        # subscription of each Will subscriber (§3.3.4).
        if 'subscription_identifier' in connect.will_properties:
            await self._refuse(conn, ReasonCode.MALFORMED_PACKET, limit=limit)
            return

        client_id = connect.client_id
        assigned_id = None
        if not client_id:
            client_id = self._allocate_client_id()
            assigned_id = client_id

        for will in self._sweep_expired():
            await self._publish_will(will)

        ack: Send | None = None
        if limit is not None:
            # §3.1.2-24 — the peer's Maximum Packet Size binds the CONNACK:
            # full, then trimmed of our advertised limits, and only when
            # neither fits a refusal — before anything is registered below,
            # so a refusal leaves no half-attached client behind.  A CONNECT
            # without the property has no limit to answer for and keeps the
            # plain path.
            session_present = (not connect.clean_start
                               and client_id in self._sessions)
            props = self._connack_properties()
            if assigned_id is not None:
                props['assigned_client_identifier'] = assigned_id
            ack = Send(packet=MQTTConnack(
                session_present=session_present,
                reason_code=ReasonCode.SUCCESS, properties=props))
            ack = await self._fit_or_refuse(conn, ack, limit)
            if ack is None:
                return

        # Check the session cap before registration; resuming existing state needs no new slot.
        if (self._max_sessions
                and client_id not in self._sessions
                and len(self._sessions) >= self._max_sessions):
            log_cap_hit('mqtt_max_sessions',
                        requested=len(self._sessions) + 1,
                        limit=self._max_sessions,
                        scope_path=client_id,
                        protocol='mqtt')
            await self._refuse(conn, ReasonCode.QUOTA_EXCEEDED, limit=limit)
            return

        # §3.1.4-3 — a second CONNECT for a Client Identifier that is already
        # connected takes the session over: the previous Network Connection
        # MUST be disconnected (DISCONNECT with SESSION_TAKEN_OVER, then
        # close).  Dropping its id(conn) → client_id mapping first also
        # neutralises that connection's teardown Detach (it early-returns on the
        # missing id), so the new session is left untouched and the old Will is
        # decided here.
        # [MQTT-3.1.2-8] — a Will is withdrawn only by a connection that resumes
        # its session within the Will Delay Interval; Clean Start ends the session.
        wills = ()
        pending = self._pending_wills.pop(client_id, None)
        if pending is not None and connect.clean_start:
            wills += (pending[0],)
        existing_conn = self._clients.get(client_id)
        if existing_conn is not None and existing_conn is not conn:
            taken = self._wills.pop(client_id, None)
            if taken is not None and (connect.clean_start or not taken[1]):
                wills += (taken[0],)
            self._client_by_conn.pop(id(existing_conn), None)
            self._peer_max_packet_size.pop(existing_conn, None)
            self._window.pop(existing_conn, None)
            await existing_conn.send(Send(packet=MQTTDisconnect(
                reason_code=ReasonCode.SESSION_TAKEN_OVER)))
            await existing_conn.send(Close(
                reason_code=ReasonCode.SESSION_TAKEN_OVER))

        self._clients[client_id] = conn
        self._client_by_conn[id(conn)] = client_id
        if limit is not None:
            self._peer_max_packet_size[conn] = limit

        if connect.will_topic is not None:
            properties = dict(connect.will_properties)
            # Decides when the Will goes out; not a PUBLISH property.
            delay = properties.pop('will_delay_interval', 0)
            self._wills[client_id] = (MQTTPublish(
                topic=connect.will_topic,
                payload=connect.will_payload or b'',
                qos=connect.will_qos,
                # Placeholder id only to satisfy the QoS>0 invariant; the real id
                # is allocated per subscriber at delivery time.
                packet_id=1 if connect.will_qos > 0 else None,
                retain=connect.will_retain,
                properties=properties,
            ), delay)
        else:
            self._wills.pop(client_id, None)

        expiry = connect.properties.get('session_expiry_interval', 0)
        session_present = False
        if connect.clean_start:
            if client_id in self._sessions:
                self._drop_session(client_id)
            session = _new_broker_session()
            session['_expiry'] = expiry
            self._sessions[client_id] = session
        else:
            existing = self._sessions.get(client_id)
            if existing is not None:
                session_present = True
                session = existing
                # Normalise a possibly partial session (e.g. one seeded directly
                # by a test) so the rest of the broker can rely on all keys.
                for key, default in _new_broker_session().items():
                    session.setdefault(key, default)
                # §3.1.2.11.2: this CONNECT replaces the session expiry interval.
                session['_expiry'] = expiry
            else:
                session = _new_broker_session()
                session['_expiry'] = expiry
                self._sessions[client_id] = session

        # Connected again: the away-clock stops.  A session with a live
        # connection is not a candidate for the sweep at any interval.
        session['_expires_at'] = None
        self._arm_expiry_timer()

        # §4.9 — the quota belongs to this Network Connection: absent means
        # 65535 *now*, not what the previous connection declared.
        self._window[conn] = _Window(
            limit=connect.properties.get('receive_maximum') or 65535)
        session.setdefault('outbound_queue', deque())

        if ack is None:
            props = self._connack_properties()
            if assigned_id is not None:
                props['assigned_client_identifier'] = assigned_id
            ack = Send(packet=MQTTConnack(
                session_present=session_present,
                reason_code=ReasonCode.SUCCESS, properties=props))
        await conn.send(ack)

        # §4.4 — retransmit any unacknowledged outbound messages queued while
        # the client was offline (QoS 1 + QoS 2, with DUP set on PUBLISH frames).
        if session_present:
            await self._replay_pending(conn, session)
        for will in wills:
            await self._publish_will(will)

    async def _replay_pending(self, conn, session) -> None:
        """§4.4 — re-drive the outbound state of a session-present reconnect.

        A QoS 2 exchange already past PUBREC re-drives its PUBREL at once: a
        control packet, never gated by the send quota (§4.9).  The PUBLISH
        re-drives owe in send order (MQTT-4.4.0-2) and share this
        connection's window with live delivery — see ``_drain_outbound``.
        """
        for packet_id, entry in list(session['pending_qos2_out'].items()):
            if entry.get('state') != _QOS2_OUT_PUBREL_SENT:
                continue
            await self._reply(conn, MQTTPubrel(
                packet_id=packet_id, reason_code=ReasonCode.SUCCESS))
        redrives = self._window[conn].redrives
        booked = session['_send_order']
        redrives.extend(booked)
        for name in ('pending_qos1_out', 'pending_qos2_out'):
            redrives.extend(pid for pid in session[name] if pid not in booked)
        await self._drain_outbound(conn, session, self._window[conn])

    async def _on_subscribe(self, conn, subscribe) -> None:
        session = self._session_for(conn)
        if session is None:
            return
        identifiers = tuple(subscribe.properties.get('subscription_identifier', ()))
        # §3.8.2.1.2 — at most one, and not 0.
        if len(identifiers) > 1 or 0 in identifiers:
            await self._disconnect(conn, ReasonCode.PROTOCOL_ERROR)
            return
        reason_codes = []
        options = subscribe.subscription_options or []
        for index, (topic_filter, qos) in enumerate(subscribe.subscriptions):
            # §3.8.3 / §4.7 / §4.8.2 — a syntactically invalid Topic Filter
            # (including a malformed ``$share`` form) is rejected per-entry
            # with TOPIC_FILTER_INVALID; the SUBACK still carries one reason
            # code per requested filter, so ordering with the remaining
            # entries is kept.
            if not _valid_filter(topic_filter):
                reason_codes.append(ReasonCode.TOPIC_FILTER_INVALID)
                continue
            opts = dict(options[index]) if index < len(options) else {}
            share = split_shared(topic_filter)
            # §3.8.3.1 [MQTT-3.8.3-4] — No Local on a Shared Subscription is a
            # Protocol Error: per §4.13 the server sends DISCONNECT with
            # PROTOCOL_ERROR and closes the connection (no SUBACK).
            if share is not None and opts.get('no_local'):
                await self._disconnect(conn, ReasonCode.PROTOCOL_ERROR)
                return
            opts['qos'] = qos
            if identifiers:
                opts['subscription_identifier'] = identifiers
            # §3.8.4 — a SUBSCRIBE for an existing Topic Filter replaces its
            # prior subscription (and its options) rather than adding a second.
            existed = any(s[0] == topic_filter for s in session['subscriptions'])
            # The *unit* column: one session's own size.  The cap binds only
            # a filter the session does not already hold — a replacement
            # occupies no new slot, and locking a client out of changing the
            # QoS of a subscription it already has would leave it worse off
            # than one that never subscribed while freeing nothing.  §3.9.3
            # makes QUOTA_EXCEEDED a valid SUBACK reason code, so the refusal travels
            # in the acknowledgement the client is already waiting for.
            if (self._max_subscriptions
                    and not existed
                    and len(session['subscriptions']) >= self._max_subscriptions):
                log_cap_hit('mqtt_max_subscriptions',
                            requested=len(session['subscriptions']) + 1,
                            limit=self._max_subscriptions,
                            scope_path=topic_filter,
                            protocol='mqtt')
                reason_codes.append(ReasonCode.QUOTA_EXCEEDED)
                continue
            subs = [s for s in session['subscriptions'] if s[0] != topic_filter]
            subs.append((topic_filter, qos, opts))
            session['subscriptions'] = subs
            reason_codes.append(qos)  # granted QoS == requested QoS
            # §3.3.1.3 Retain Handling — 0: send retained on every SUBSCRIBE;
            # 1: only when the subscription did not already exist; 2: never.
            # Shared subscriptions never receive retained messages (§4.8.2).
            retain_handling = int(opts.get('retain_handling', 0))
            if share is None and retain_handling != 2 \
                    and not (retain_handling == 1 and existed):
                await self._deliver_retained(conn, session, topic_filter, qos, identifiers)
        await self._reply(conn, MQTTSuback(
            packet_id=subscribe.packet_id, reason_codes=reason_codes))

    async def _deliver_retained(self, conn, session, topic_filter, qos, identifiers) -> None:
        self._reap_retained()
        for topic, retained in list(self._retained.items()):
            if topic_matches_filter(topic, topic_filter):
                await self._deliver(conn, session, retained, qos, identifiers, retain=True)

    def _prune_share_rotation(self, removed_filters) -> None:
        """§4.8.2 — drop rotation cursors for share groups that no session
        subscribes to any more, so the cursor dict cannot grow without bound
        as groups come and go."""
        stale = {f: share for f in removed_filters
                 if (share := split_shared(f)) is not None}
        if not stale:
            return
        for session in self._sessions.values():
            for topic_filter, _qos, _opts in session['subscriptions']:
                stale.pop(topic_filter, None)
            if not stale:
                return
        for share in stale.values():
            self._share_rotation.pop(share, None)

    # -- session expiry (§3.1.2.11.2) ---------------------------------------

    def _drop_session(self, client_id: str) -> None:
        session = self._sessions.pop(client_id, None)
        if session is not None and session['subscriptions']:
            self._prune_share_rotation([s[0] for s in session['subscriptions']])

    def _sweep_expired(self) -> tuple:
        """Drop elapsed sessions before resume or total-cap decisions and from
        the expiry timer; return the Wills now due, for the caller to publish."""
        now = asyncio.get_running_loop().time()
        expired = [cid for cid, session in self._sessions.items()
                   if (at := session.get('_expires_at')) is not None and at <= now]
        for client_id in expired:
            self._drop_session(client_id)
            logger.debug('MQTT session %r expired', client_id)
        wills = ()
        if self._pending_wills:
            # [MQTT-3.1.2-8] — when the delay elapses or the session ends, whichever is first.
            due = [cid for cid, (_, at) in self._pending_wills.items()
                   if at <= now or cid in expired]
            wills = tuple(self._pending_wills.pop(cid)[0] for cid in due)
        self._arm_expiry_timer()
        return wills

    def _arm_expiry_timer(self) -> None:
        """Arm the earliest session expiry; leave no timer when none is pending.
        """
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
            self._expiry_timer = None
        deadlines = [at for session in self._sessions.values()
                     if (at := session.get('_expires_at')) is not None]
        if self._pending_wills:
            deadlines += [at for _will, at in self._pending_wills.values()]
        if not deadlines:
            return
        loop = asyncio.get_running_loop()
        delay = max(0.0, min(deadlines) - loop.time())
        self._expiry_timer = loop.call_later(delay, self._post_sweep)

    def _post_sweep(self) -> None:
        """Coalesce expiry work; only the actor loop mutates session state."""
        self._expiry_timer = None
        if self._inbox.closed or self._sweep_pending:
            return
        self._sweep_pending = True
        try:
            self._inbox.put_nowait(_SweepExpired())
        except asyncio.QueueFull:
            # A queued message already guarantees a wakeup. The actor handles
            # the coalesced deadline before that message, without a spare slot.
            pass

    async def _on_unsubscribe(self, conn, unsubscribe) -> None:
        session = self._session_for(conn)
        if session is None:
            return
        # §3.10.4 / §4.7.3 — the same per-entry check as SUBSCRIBE (§3.8.3):
        # an invalid filter is answered TOPIC_FILTER_INVALID and removes
        # nothing.  The codec bounds the field's length; what a legal filter
        # *is* stays one rule,
        # in `validate_topic_filter`.
        accepted = {t for t in unsubscribe.topics if _valid_filter(t)}
        session['subscriptions'] = [
            s for s in session['subscriptions'] if s[0] not in accepted
        ]
        self._prune_share_rotation(accepted)
        await self._reply(conn, MQTTUnsuback(
            packet_id=unsubscribe.packet_id,
            reason_codes=[ReasonCode.SUCCESS if t in accepted
                          else ReasonCode.TOPIC_FILTER_INVALID
                          for t in unsubscribe.topics]))

    async def _on_publish(self, conn, publish, deadline, session) -> None:
        # §3.3.1-4 — both QoS bits set is a Malformed Packet.  The codec
        # refuses it, so this only fires for a PUBLISH built in-process, but
        # the broker is the thing that would route it and the rule belongs
        # where the routing decision is.  §4.13: DISCONNECT then close.
        if publish.qos > 2:
            await self._disconnect(conn, ReasonCode.MALFORMED_PACKET)
            return
        properties = publish.properties
        if properties:
            if 'subscription_identifier' in properties:
                await self._disconnect(conn, ReasonCode.PROTOCOL_ERROR)
                return
            if 'topic_alias' in properties:
                await self._disconnect(conn, ReasonCode.TOPIC_ALIAS_INVALID)
                return
        # §3.3.2.1 — a Topic Name is literal: non-empty, no wildcards, no null.
        # An invalid one is rejected (TOPIC_NAME_INVALID) and neither routed
        # nor retained.
        if not validate_topic_name(publish.topic):
            await self._reject_publish(conn, publish, ReasonCode.TOPIC_NAME_INVALID)
            return
        pending = None
        if publish.qos == 2:
            pending = session['pending_qos2_in']
            if publish.packet_id in pending:
                await self._reply(conn, MQTTPubrec(
                    packet_id=publish.packet_id, reason_code=ReasonCode.SUCCESS))
                return
        # Retain is decided *before* the acknowledgement, so the acknowledgement
        # can tell the truth.  Acknowledging SUCCESS and then silently declining
        # to store leaves the publisher believing its retained message is live —
        # the one failure mode a retained message cannot recover from, since
        # nobody re-publishes what they think already worked.
        routed = publish if deadline is None else _TimedPublish(publish, deadline)
        retain_refused = publish.retain and not self._store_retained(routed)
        ack = ReasonCode.QUOTA_EXCEEDED if retain_refused else ReasonCode.SUCCESS

        if publish.qos == 1:
            await self._reply(conn, MQTTPuback(
                packet_id=publish.packet_id, reason_code=ack))
        elif publish.qos == 2:
            await self._reply(conn, MQTTPubrec(
                packet_id=publish.packet_id, reason_code=ack))
            if pending is not None and not retain_refused:
                pending[publish.packet_id] = _QOS2_IN_PUBREC_SENT
        # QoS 0 retain refusal has no acknowledgement: log it, keep live delivery,
        # and do not disconnect. Only retained storage is refused.
        await self._route(routed, source_conn=conn)

    async def _reject_publish(self, conn, publish, reason) -> None:
        """Reject an invalid inbound PUBLISH — no routing, no retain (§3.3.2.1).

        QoS 1/2 signal the failure in the normal acknowledgement (PUBACK/PUBREC
        with the error reason code); QoS 0 has no ack channel, so §4.13 applies —
        send a DISCONNECT carrying the reason and close the connection.
        """
        if publish.qos == 1:
            await self._reply(conn, MQTTPuback(
                packet_id=publish.packet_id, reason_code=reason))
        elif publish.qos == 2:
            await self._reply(conn, MQTTPubrec(
                packet_id=publish.packet_id, reason_code=reason))
        else:
            await self._disconnect(conn, reason)

    async def _route(self, publish, source_conn=None) -> None:
        """Deliver *publish* to every live client with a matching subscription.

        *source_conn* is the connection that published (``None`` for a Will),
        used to honour the No Local subscription option (§3.8.3.1).

        Non-shared subscriptions broadcast (one merged copy per client).
        Shared subscriptions (§4.8.2) are grouped by ``(ShareName, filter)``;
        each group receives exactly one copy per message, round-robin across
        its *connected* members — a member with a live session but no
        connection is skipped while any other member is connected (§4.8.2.3).
        When no member is connected the message is not queued, matching the
        broker's existing no-offline-queue behaviour for non-shared
        subscriptions.
        """
        share_groups: dict[tuple[str, str], list] = {}
        for client_id, conn in self._clients.items():
            session = self._sessions.get(client_id)
            if session is None:
                continue
            granted = None
            rap = False
            identifiers = ()
            for topic_filter, qos, opts in session['subscriptions']:
                share = split_shared(topic_filter)
                if not _matches_filter(publish.topic, share[1] if share else topic_filter):
                    continue
                if share is not None:
                    # §4.8.2 — an independent delivery channel: collect the
                    # connected members; exactly-one delivery happens below.
                    share_groups.setdefault(share, []).append(
                        (conn, session, qos, opts))
                    continue
                # §3.8.3.1 No Local — do not echo a client's own message back to
                # it on a subscription that set the No Local option.
                if opts.get('no_local') and conn is source_conn:
                    continue
                granted = qos if granted is None else max(granted, qos)
                rap = rap or bool(opts.get('retain_as_published'))
                if 'subscription_identifier' in opts:
                    identifiers += opts['subscription_identifier']
            if granted is None:
                continue
            # §3.3.1.3 Retain As Published — forward the publisher's RETAIN flag
            # only when a matching subscription requested it; otherwise a routed
            # (non-retained-replay) message always carries RETAIN=0.
            # [MQTT-3.3.4-4] — the one copy names every subscription it serves.
            await self._deliver(conn, session, publish, granted, identifiers,
                                retain=(rap and publish.retain))
        # §4.8.2 — exactly one copy per share group, rotating across the
        # members that are connected right now.  The cursor is normalised
        # against the current member count, so membership churn between
        # messages cannot index out of range.
        for share, members in share_groups.items():
            cursor = self._share_rotation.get(share, 0) % len(members)
            self._share_rotation[share] = cursor + 1
            # Deliver to the first member that can receive it.
            for conn, session, qos, opts in members[cursor:] + members[:cursor]:
                rap = bool(opts.get('retain_as_published'))
                if await self._deliver(conn, session, publish, qos,
                                       opts.get('subscription_identifier', ()),
                                       retain=(rap and publish.retain)):
                    break

    def _allocate_client_id(self) -> str:
        """§3.2.2.3.7 [MQTT-3.2.2-16] — an identifier no session holds.

        Random rather than sequential: held names cannot make the search
        walk, and squats cannot be aimed at the next candidates.
        """
        while True:
            candidate = f'auto-{getrandbits(48):012x}'
            if (candidate not in self._sessions
                    and candidate not in self._clients):
                return candidate

    def _connack_properties(self) -> dict[str, Any]:
        """§3.2.2.3 — state the limits, so a conforming client stays inside them.

        A conforming client that reads these never sends an over-size
        packet or over-fills the window, so the enforcement paths become
        the answer to a misbehaving peer rather than a surprise for a
        well-behaved one.  Omit what is disabled: advertising "no limit"
        and advertising nothing mean the same thing to a client, and only
        one of them can go stale.

        The two properties differ in what backs them, and the difference
        matters when reading this code as a security claim:

        * ``maximum_packet_size`` is **enforced** — by ``PacketFramer``,
          one layer down where the bytes are.  It is read here only so the
          advertised number and the applied one cannot drift.
        * ``receive_maximum`` is a **promise**, not a gate.  Nothing counts
          a non-conforming client's in-flight QoS>0 PUBLISHes towards it.
          What bounds that direction today is the packet-identifier space
          (``pending_qos2_in`` is keyed by a 16-bit id) and the packet size
          cap — real bounds, but not this number.  The outbound direction,
          where the *client's* Receive Maximum applies, **is** enforced.
        """
        props: dict[str, Any] = {}
        if self._max_packet_size:
            props['maximum_packet_size'] = self._max_packet_size
        if self._receive_maximum:
            props['receive_maximum'] = self._receive_maximum
        return props

    async def _deliver(self, conn, session, publish, granted_qos, identifiers=(), *,
                       retain=False) -> bool:
        """One message to one client, naming the subscriptions that caused it
        (§3.3.4); False when §3.1.2-25 discarded it for this peer (the shared
        fan-out then tries another member)."""
        peer_limit = self._peer_max_packet_size.get(conn)
        qos = min(publish.qos, granted_qos)
        if qos == 0:
            properties = _delivery_properties(publish.properties, identifiers)
            if properties is None:
                return True
            # Receive Maximum governs QoS>0 acknowledgements, not writer
            # capacity. QoS 0 uses the connection's separate mailbox budget.
            send = Send(packet=MQTTPublish(
                topic=publish.topic, payload=publish.payload, qos=0,
                retain=retain, properties=properties))
            if peer_limit is not None and not self._fits_peer(peer_limit, send):
                return False
            await conn.send(send)
            return True

        if not self._window[conn].has_room() or not self._has_free_pid(session):
            # Packet ID and Message Expiry Interval have fixed wire widths.
            properties = _delivery_properties(publish.properties, identifiers)
            if properties is None:
                return True
            if peer_limit is not None and not self._fits_peer(
                    peer_limit, Send(packet=MQTTPublish(
                        topic=publish.topic, payload=publish.payload, qos=qos,
                        packet_id=1, retain=retain,
                        properties=properties))):
                return False
            self._enqueue_outbound(session, publish, qos, retain, identifiers)
            return True
        return await self._send_qos(conn, session, publish, qos, retain,
                                    peer_limit, identifiers)

    def _enqueue_outbound(self, session, publish, qos, retain, identifiers) -> None:
        """Queue within the outbound bound; refuse newest on overflow without evicting promised messages.
        """
        queue = session['outbound_queue']
        if self._max_queued and len(queue) >= self._max_queued:
            log_cap_hit('mqtt_max_queued_messages',
                        requested=len(queue) + 1,
                        limit=self._max_queued,
                        scope_path=publish.topic,
                        protocol='mqtt')
            return
        # Held as a *decision*, not a packet: a QoS>0 PUBLISH is invalid
        # without a Packet Identifier (§3.3.2-2), and the identifier belongs to
        # the moment of sending — allocating one now would burn an id from a
        # 65535-wide space for a message that may wait indefinitely.
        queue.append(_Held(publish=publish, qos=qos, retain=retain, identifiers=identifiers))

    async def _send_qos(self, conn, session, publish, qos, retain,
                        peer_limit, identifiers) -> bool:
        properties = _delivery_properties(publish.properties, identifiers, track_delivery=True)
        if properties is None:
            return True
        cursor = session.get('_next_pid', 0) if peer_limit is not None else 0
        packet_id = self._alloc_pid(session)
        out = MQTTPublish(
            topic=publish.topic, payload=publish.payload, qos=qos,
            packet_id=packet_id, retain=retain, properties=properties)
        send = Send(packet=out)
        if peer_limit is not None and not self._fits_peer(peer_limit, send):
            # Dropped: restore the id cursor; nothing is booked.
            session['_next_pid'] = cursor
            return False
        if qos == 1:
            session['pending_qos1_out'][packet_id] = out
        else:
            session['pending_qos2_out'][packet_id] = {
                'state': _QOS2_OUT_PUBLISH_SENT, 'packet': out}
        self._book(session, self._window[conn], packet_id)
        await conn.send(send)
        return True

    async def _drain_outbound(self, conn, session, window) -> None:
        """Fill this connection's send window — re-drives first.

        A pending PUBLISH this connection still owes goes out with DUP=1
        (§4.4) before anything the held queue: it was promised first.  One
        freed slot releases one send, which keeps the window a window.
        """
        if session is None or (not window.redrives
                               and not session['outbound_queue']):
            return
        peer_limit = self._peer_max_packet_size.get(conn)
        while window.has_room():
            redrive = self._next_redrive(session, window)
            if redrive is not None:
                bucket_name, packet_id, send = redrive
                if peer_limit is not None \
                        and not self._fits_peer(peer_limit, send):
                    # §3.1.2-25 — dropped and its flow completed: this peer
                    # cannot receive it at any window size.
                    self._forget(session, bucket_name, packet_id)
                    continue
                window.awaiting.add(packet_id)  # send order already booked
                await conn.send(send)
                continue
            queue = session['outbound_queue']
            if not queue or not self._has_free_pid(session):
                return
            held = queue.popleft()
            await self._send_qos(conn, session, held.publish, held.qos,
                                 held.retain, peer_limit, held.identifiers)

    @staticmethod
    def _next_redrive(session, window):
        """The next pending PUBLISH this connection owes, or ``None``.

        What a transmitted message waits for is its answer, not another copy,
        so an entry already sent on this connection is skipped, and one
        acknowledged while still owed here is simply gone.
        """
        pending1 = session['pending_qos1_out']
        pending2 = session['pending_qos2_out']
        awaiting = window.awaiting
        while window.redrives:
            packet_id = window.redrives.popleft()
            if packet_id in awaiting:
                continue
            bucket_name = 'pending_qos1_out'
            publish = pending1.get(packet_id)
            if publish is None:
                bucket_name = 'pending_qos2_out'
                entry = pending2.get(packet_id)
                if (entry is None
                        or entry.get('state') != _QOS2_OUT_PUBLISH_SENT):
                    continue  # done, or re-driven as a PUBREL
                publish = entry.get('packet')
                if publish is None:
                    continue
            properties = publish.properties
            if isinstance(properties, _ExpiringProperties):
                properties = _delivery_properties(properties, redrive=True)
            return (bucket_name, packet_id,
                    Send(packet=replace(publish, dup=True, properties=properties)))
        return None

    async def _on_pubrel(self, conn, packet_id) -> None:
        session = self._session_for(conn)
        held = session['pending_qos2_in'].pop(packet_id, None)
        await self._reply(conn, MQTTPubcomp(
            packet_id=packet_id,
            reason_code=(ReasonCode.SUCCESS if held is not None
                         else ReasonCode.PACKET_IDENTIFIER_NOT_FOUND)))

    async def _on_pubrec(self, conn, packet_id,
                         reason_code=ReasonCode.SUCCESS) -> None:
        session = self._session_for(conn)
        entry = (session['pending_qos2_out'].get(packet_id)
                 if session is not None else None)
        window = self._window[conn]
        if MQTTReasonCode(reason_code).is_error:
            # §2.2.1 — an error PUBREC acknowledges the PUBLISH and ends the
            # exchange: no PUBREL follows, and the packet identifier is free.
            if entry is None or entry['state'] != _QOS2_OUT_PUBLISH_SENT:
                return
            self._forget(session, 'pending_qos2_out', packet_id)
            window.awaiting.discard(packet_id)
            await self._drain_outbound(conn, session, window)
            return
        await self._reply(conn, MQTTPubrel(
            packet_id=packet_id, reason_code=(ReasonCode.SUCCESS if entry is not None
                                             else ReasonCode.PACKET_IDENTIFIER_NOT_FOUND)))
        if entry is not None:
            # §4.3.3 — advance the outbound flow to await PUBCOMP; the PUBLISH is
            # now acknowledged so we no longer need to keep it for replay.
            entry['state'] = _QOS2_OUT_PUBREL_SENT
            entry.pop('packet', None)

    async def _on_detach(self, conn, graceful, session_expiry_interval=None) -> None:
        if conn is not None:
            self._seen_connections.add(conn)
        self._peer_max_packet_size.pop(conn, None)
        self._window.pop(conn, None)
        client_id = self._client_by_conn.pop(id(conn), None)
        if client_id is None:
            return
        # Drop the live connection first so a routed Will is not echoed to it.
        if self._clients.get(client_id) is conn:
            self._clients.pop(client_id, None)
        will, delay = self._wills.pop(client_id, (None, 0))
        if graceful:
            will = None
        session = self._sessions.get(client_id)
        if session is None:
            if will is not None:
                await self._publish_will(will)
            return
        # §3.14.2.2.2 — DISCONNECT may carry its own Session Expiry Interval.
        # It may shorten what CONNECT declared but not lengthen it: raising a
        # zero interval is a Protocol Error there, and honouring it would let
        # a client resurrect, at the moment of leaving, a session it had told
        # the broker to discard.
        declared = session.get('_expiry', 0)
        if session_expiry_interval is not None:
            if declared > 0:
                declared = session['_expiry'] = session_expiry_interval
            else:
                logger.debug(
                    'MQTT %r sent a non-zero Session Expiry Interval in '
                    'DISCONNECT for a session that declared 0 — ignored '
                    '(§3.14.2.2.2 Protocol Error)', client_id)
        if declared <= 0:
            self._drop_session(client_id)
            self._arm_expiry_timer()
            if will is not None:
                await self._publish_will(will)
            return
        # The session outlives the connection from here.  SESSION_EXPIRY_NEVER
        # never expires (§3.1.2.11.2), so it gets no deadline — the *total*
        # cap, not the clock, is what bounds that case.
        now = asyncio.get_running_loop().time()
        if declared != SESSION_EXPIRY_NEVER:
            session['_expires_at'] = now + declared
        if will is not None and delay:
            self._pending_wills[client_id] = (will, now + delay)
        self._arm_expiry_timer()
        if will is not None and not delay:
            await self._publish_will(will)

    async def _publish_will(self, will) -> None:
        """§3.1.2.5 — Message Expiry and retention start from publication."""
        expiry = will.properties.get('message_expiry_interval')
        if expiry is not None:
            will = _TimedPublish(will, _message_clock() + expiry)
        if will.retain:
            # Return deliberately ignored: the client whose Will this is has
            # already gone, so there is no acknowledgement left to carry a
            # refusal.  The cap hit still reaches the log.
            self._store_retained(will)
        await self._route(will)
