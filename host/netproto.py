"""
N64 <-> host network bridge wire protocol.

One SC64 USB packet carries one or more messages laid end to end. Framing is
4 bytes, big-endian to match the N64:

    u8  opcode
    u8  handle      socket id, 0 .. MAX_HANDLES-1 (ignored where meaningless)
    u16 length      payload byte count
    u8  payload[length]

Batching matters. The link costs ~2.3 ms of fixed overhead per round trip and
only carries ~19.1 bytes/ms, so one packet per message would burn the budget on
headers. Coalescing everything pending into a single packet is the whole point
of allowing multiple messages per packet.
"""

import struct
from dataclasses import dataclass

HEADER = struct.Struct(">BBH")
HEADER_SIZE = HEADER.size  # 4
MAX_PAYLOAD = 0xFFFF
MAX_HANDLES = 32

# Keep packets clear of the ~32 KiB region where the intermittent stall was
# seen, and well inside a 60 Hz frame budget for interactive use.
MAX_PACKET = 8192

# --- N64 -> host ---
OP_CONNECT = 0x01   # payload: "host:port"
OP_SEND    = 0x02   # payload: bytes to write to the socket
OP_CLOSE   = 0x03   # no payload
OP_PING    = 0x04   # payload echoed back in PONG

# --- host -> N64 ---
OP_CONNECTED = 0x81  # payload: "ip:port" actually connected to
OP_DATA      = 0x82  # payload: bytes read from the socket
OP_CLOSED    = 0x83  # no payload
OP_ERROR     = 0x84  # payload: utf-8 reason
OP_PONG      = 0x85  # payload: echoed from PING

NAMES = {
    OP_CONNECT: "CONNECT", OP_SEND: "SEND", OP_CLOSE: "CLOSE", OP_PING: "PING",
    OP_CONNECTED: "CONNECTED", OP_DATA: "DATA", OP_CLOSED: "CLOSED",
    OP_ERROR: "ERROR", OP_PONG: "PONG",
}


class ProtocolError(ValueError):
    pass


@dataclass
class Message:
    opcode: int
    handle: int
    payload: bytes = b""

    def encode(self) -> bytes:
        if len(self.payload) > MAX_PAYLOAD:
            raise ProtocolError(
                f"payload {len(self.payload)} exceeds {MAX_PAYLOAD}")
        return HEADER.pack(self.opcode, self.handle, len(self.payload)) + self.payload

    def __repr__(self) -> str:
        name = NAMES.get(self.opcode, f"0x{self.opcode:02x}")
        return f"<{name} h={self.handle} len={len(self.payload)}>"


def decode_all(buf: bytes) -> list[Message]:
    """Parse every message in a packet. The packet must contain whole messages."""
    out: list[Message] = []
    offset = 0
    while offset < len(buf):
        if len(buf) - offset < HEADER_SIZE:
            raise ProtocolError(
                f"truncated header at offset {offset}: {len(buf) - offset} bytes left")
        opcode, handle, length = HEADER.unpack_from(buf, offset)
        offset += HEADER_SIZE
        if len(buf) - offset < length:
            raise ProtocolError(
                f"truncated payload at offset {offset}: "
                f"need {length}, have {len(buf) - offset}")
        out.append(Message(opcode, handle, buf[offset:offset + length]))
        offset += length
    return out


def coalesce(messages: list[Message], limit: int = MAX_PACKET) -> tuple[bytes, int]:
    """Pack as many messages as fit under `limit`.

    Returns (packet_bytes, count_consumed). A single message larger than the
    limit is emitted alone rather than being dropped -- callers that care about
    packet size should split payloads before queueing them.
    """
    parts: list[bytes] = []
    total = 0
    used = 0

    for msg in messages:
        blob = msg.encode()
        if used and total + len(blob) > limit:
            break
        parts.append(blob)
        total += len(blob)
        used += 1

    return b"".join(parts), used


def split_payload(opcode: int, handle: int, data: bytes,
                  limit: int = MAX_PACKET) -> list[Message]:
    """Chop an oversized payload into messages that each fit in one packet."""
    room = limit - HEADER_SIZE
    return [Message(opcode, handle, data[i:i + room])
            for i in range(0, len(data), room)] or [Message(opcode, handle, b"")]
