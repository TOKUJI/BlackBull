"""WebSocket frame codec (RFC 6455).

Shared by the server-side sender/recipient and the client.  Protocol-specific
callers (WebSocketSender, WebSocketRecipient, WebSocketSession) import the
module-level functions directly.
"""
import os
from enum import IntEnum
from typing import NamedTuple


#: RFC 6455 §5.5.
MAX_CONTROL_PAYLOAD = 125


class WSOpcode(IntEnum):
    """WebSocket frame opcodes (RFC 6455 §5.2).

    ``CONTINUATION``, ``TEXT`` and ``BINARY`` are data frames and may be
    fragmented across several frames.  ``CLOSE``, ``PING`` and ``PONG`` are
    control frames: §5.5 caps their payload at 125 bytes and forbids
    fragmenting them, and one may arrive between the fragments of a message.
    """
    CONTINUATION = 0x0
    TEXT         = 0x1
    BINARY       = 0x2
    CLOSE        = 0x8
    PING         = 0x9
    PONG         = 0xA


class WSFrameBits(IntEnum):
    """Bit masks for the two-byte WebSocket frame header (RFC 6455 §5.2).

    RSV1 marks a message compressed with permessage-deflate, and is set on the
    first frame of it only (RFC 7692 §7).  RSV2 and RSV3 have no negotiated
    meaning, so a peer setting either is a protocol error.
    """
    FIN         = 0x80  # FIN bit in byte 0
    RSV1        = 0x40  # RSV1 bit in byte 0 (per-message deflate, RFC 7692)
    RSV2        = 0x20  # RSV2 bit in byte 0 (reserved)
    RSV3        = 0x10  # RSV3 bit in byte 0 (reserved)
    OPCODE_MASK = 0x0F  # opcode bits in byte 0
    MASK_BIT    = 0x80  # mask bit in byte 1
    LENGTH_MASK = 0x7F  # payload length bits in byte 1


def _is_valid_close_code(code: int) -> bool:
    """RFC 6455 §7.4 — which close codes may appear on the wire.

    Allowed: 1000–1011 (defined), 3000–4999 (registered + private use).
    Disallowed even though numerically in 1000-range: 1004 (reserved),
    1005 (no status), 1006 (abnormal — TCP-only marker), 1015 (TLS-only
    marker).  1012-1014 are defined but accepting them is fine.
    """
    if code in (1004, 1005, 1006, 1015):
        return False
    if 1000 <= code <= 1015:
        return True
    if 3000 <= code <= 4999:
        return True
    return False


def close_payload(code: int | None, reason: str | None = None) -> bytes:
    """What a CLOSE frame carries; ``None`` is no code.

    Raises ``ValueError`` for a code that RFC 6455 §7.4 keeps off the wire, and
    for a reason that does not fit a control frame.
    """
    if code is None:
        return b''
    if not isinstance(code, int):
        raise TypeError(f'a close code is an int, not {type(code).__name__}')
    if not _is_valid_close_code(code):
        raise ValueError(f'close code {code} must not be sent (RFC 6455 section 7.4)')
    payload = code.to_bytes(2, 'big') + (reason or '').encode()
    if len(payload) > MAX_CONTROL_PAYLOAD:
        raise ValueError('a close reason holds at most 123 octets of UTF-8')
    return payload


def parse_close(payload: bytes) -> tuple[int, str | None] | None:
    """The code and reason of a CLOSE, 1005 for one without a code; ``None``
    for a payload that RFC 6455 §5.5.1 does not allow."""
    if not payload:
        return 1005, None
    code = int.from_bytes(payload[:2], 'big')
    if len(payload) == 1 or not _is_valid_close_code(code):
        return None
    try:
        return code, payload[2:].decode() or None
    except UnicodeDecodeError:
        return None


class WSFrameHeader(NamedTuple):
    """Decoded fields from the two-byte WebSocket frame header (RFC 6455 §5.2).

    The raw codec accepts either mask bit; ``WebSocketRecipient`` enforces
    endpoint roles (RFC 6455 §5.1).
    """
    opcode: int
    masked: bool
    length: int
    fin:    bool
    rsv1:   bool
    rsv2:   bool
    rsv3:   bool


def encode_frame_header(length: int, opcode: WSOpcode | int = WSOpcode.TEXT,
                        *, rsv1: bool = False) -> bytes:
    """Encode an unmasked, final server-to-client frame header (RFC 6455 §5.2).

    RSV1 belongs only on the first frame of a compressed message. Pass header
    and payload parts to the sender; its shared size gate chooses the write.
    """
    first_byte = WSFrameBits.FIN | opcode
    if rsv1:
        first_byte |= WSFrameBits.RSV1
    if length < 126:
        # Common case: single 2-byte header built in one allocation.
        return bytes((first_byte, length))
    elif length < 65536:
        return bytes((first_byte, 126)) + length.to_bytes(2, 'big')
    else:
        return bytes((first_byte, 127)) + length.to_bytes(8, 'big')


def encode_frame(payload: bytes, opcode: WSOpcode | int = WSOpcode.TEXT,
                 *, mask: bool = False, rsv1: bool = False) -> bytes:
    """Encode *payload* as a WebSocket data frame (RFC 6455 §5).

    ``opcode`` defaults to ``WSOpcode.TEXT``; pass ``WSOpcode.BINARY`` for
    binary frames, ``WSOpcode.CLOSE`` for close frames, etc.

    Masking (RFC 6455 §5.1):
    - Server → client frames MUST NOT be masked: keep ``mask=False`` (default).
    - Client → server frames MUST be masked: pass ``mask=True``, which prepends
      a random 4-byte masking key and XORs the payload with it.

    RSV1 (RFC 7692 §7): pass ``rsv1=True`` on the FIRST frame of a message
    whose payload has been compressed with permessage-deflate.  Continuation
    frames in the same message keep ``rsv1=False``.
    """
    if not mask:
        return encode_frame_header(len(payload), opcode, rsv1=rsv1) + payload

    length = len(payload)
    first_byte = WSFrameBits.FIN | opcode
    if rsv1:
        first_byte |= WSFrameBits.RSV1
    header = bytes([first_byte])
    mask_bit = WSFrameBits.MASK_BIT
    if length < 126:
        header += bytes([mask_bit | length])
    elif length < 65536:
        header += bytes([mask_bit | 126]) + length.to_bytes(2, 'big')
    else:
        header += bytes([mask_bit | 127]) + length.to_bytes(8, 'big')
    mask_key = os.urandom(4)
    return header + mask_key + _mask(mask_key, payload, length)


def _mask(key: bytes, data: bytes | memoryview, length: int) -> bytes:
    """XOR the *length* bytes of *data* with the repeated 4-byte *key*; masks
    and unmasks (RFC 6455 §5.3)."""
    extended = key * ((length + 3) // 4)
    if len(extended) > length:
        extended = extended[:length]
    return (int.from_bytes(data, 'big')
            ^ int.from_bytes(extended, 'big')).to_bytes(length, 'big')


async def read_frame_header(reader) -> WSFrameHeader:
    """Read the two-byte WebSocket frame header (RFC 6455 §5.2).

    Returns a ``WSFrameHeader`` with all decoded flag and length fields.
    RSV1 signals per-message deflate (RFC 7692 §7); RSV2 and RSV3 are
    reserved for future extensions.
    Raises ``asyncio.IncompleteReadError`` on EOF.
    """
    header = await reader.readexactly(2)
    return WSFrameHeader(
        opcode = header[0] & WSFrameBits.OPCODE_MASK,
        masked = bool(header[1] & WSFrameBits.MASK_BIT),
        length = header[1] & WSFrameBits.LENGTH_MASK,
        fin    = bool(header[0] & WSFrameBits.FIN),
        rsv1   = bool(header[0] & WSFrameBits.RSV1),
        rsv2   = bool(header[0] & WSFrameBits.RSV2),
        rsv3   = bool(header[0] & WSFrameBits.RSV3),
    )


class FramePayloadTooLarge(Exception):
    """Raised by [`read_payload`][] when *max_length* is set and the
    declared payload length exceeds it.  The caller is responsible for
    translating this into a WebSocket-level CLOSE (RFC 6455 §7.4.1
    code 1009 MESSAGE_TOO_BIG) — the codec stays protocol-agnostic.
    """

    def __init__(self, declared: int, maximum: int):
        super().__init__(
            f'frame payload {declared} exceeds maximum {maximum}')
        self.declared = declared
        self.maximum = maximum


class InvalidFrameLength(Exception):
    """Raised by [`read_extended_length`][] when the length field breaks RFC 6455 §5.2.

    Two rules, both about the *encoding* rather than the size: the 16-bit and
    64-bit forms carry only values that do not fit the shorter form, and the
    most significant bit of the 64-bit form is zero.  The caller translates
    this into a protocol-error CLOSE (RFC 6455 §7.4.1 code 1002); like
    [`FramePayloadTooLarge`][], the codec stays protocol-agnostic.
    """

    def __init__(self, code: int, declared: int):
        form = '16-bit' if code == 126 else '64-bit'
        reason = ('has the most significant bit set'
                  if declared >> 63 else 'is not minimal')
        super().__init__(f'{form} payload length {declared} {reason}')
        self.code = code
        self.declared = declared


class MessageTooLarge(Exception):
    """Raised when a *message* outgrows its bound.

    Sibling of [`FramePayloadTooLarge`][], one layer up: that one is
    about a frame on the wire, this one about what the application would
    be handed once fragments are joined and permessage-deflate has
    inflated.  A frame small enough to pass the frame cap can still
    produce a message that does not — which is the whole reason both
    exist.  Same division of labour: the caller translates this into
    CLOSE 1009 (RFC 6455 §7.4.1); the codec stays protocol-agnostic.

    *produced* is what the message had reached when the bound tripped,
    not what it would eventually have been — nothing here ever computes
    the size of a payload it refused to build.
    """

    def __init__(self, produced: int, maximum: int):
        super().__init__(
            f'message reached {produced} bytes, over the maximum {maximum}')
        self.produced = produced
        self.maximum = maximum


async def read_extended_length(reader, code: int) -> int:
    """Read and validate an extended payload-length field (RFC 6455 §5.2).

    *code* is the 7-bit wire indicator: 126 selects the 16-bit form, 127 the
    64-bit one.  Each form carries only values that do not fit the shorter
    form, and the 64-bit form's most significant bit is 0.
    """
    width, minimal = (2, 126) if code == 126 else (8, 65536)
    declared = int.from_bytes(await reader.readexactly(width), 'big')
    if declared < minimal or declared >> 63:
        raise InvalidFrameLength(code, declared)
    return declared


async def read_payload(
    reader, masked: bool, length: int, *, max_length: int | None = None,
) -> bytes:
    """Read the *length* octets of a WebSocket frame's payload from *reader*.

    *length* is the size itself: a header's 126 or 127 goes through
    [`read_extended_length`][] first.
    If *masked* is True, also read the 4-byte mask and unmask the payload.
    Raises ``asyncio.IncompleteReadError`` on EOF.

    A *length* over *max_length* raises [`FramePayloadTooLarge`][] *before*
    reading any body bytes off the wire.  Defends against
    post-handshake OOM where the peer advertises a 2**63 - 1 payload
    and the server tries to buffer it.
    """
    if max_length is not None and length > max_length:
        raise FramePayloadTooLarge(length, max_length)

    if not masked:
        return await reader.readexactly(length)
    data = memoryview(await reader.readexactly(4 + length))
    return _mask(bytes(data[:4]), data[4:], length)


async def read_frame(reader) -> tuple[int, bytes]:
    """Read one WebSocket frame from *reader*.

    Returns ``(opcode, payload)`` where *payload* is already unmasked.
    Raises ``asyncio.IncompleteReadError`` on EOF.
    """
    h = await read_frame_header(reader)
    length = h.length if h.length < 126 else await read_extended_length(reader, h.length)
    payload = await read_payload(reader, h.masked, length)
    return h.opcode, payload
