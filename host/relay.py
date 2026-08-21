#!/usr/bin/env python3
"""
Match relay for the netplay-pong example.

Two consoles cannot see each other -- each is tethered to its own host. This
process sits in the middle, pairs them, and forwards input frames:

    N64 A -- SC64 -- bridge.py --\\
                                  relay.py
    N64 B -- SC64 -- bridge.py --/

It relays; it does not simulate. Both consoles run the same deterministic
simulation over the same inputs, so they stay in step without any game state
crossing the wire. That is what keeps this inside the link budget: 6 bytes of
input per frame rather than a snapshot of the world.

Run it anywhere both hosts can reach:

    python3 relay.py --port 7777

Then point each console's bridge at it:

    bridge.py --allow <relay-host>:7777

Only one console? host/virtual_player.py stands in for the second.

Wire format, big-endian, fixed size per type:

    client -> relay                     relay -> client
    0x01 HELLO   u8 room                0x81 WELCOME    u8 player, u32 seed
    0x02 INPUT   u32 frame, u16 buttons 0x82 START
    0x03 CHECK   u32 frame, u32 sum     0x83 INPUT      u32 frame, u16 buttons
                                        0x84 CHECK      u32 frame, u32 sum
                                        0x85 PEER_GONE
"""

import argparse
import socket
import struct
import threading
import time

C_HELLO, C_INPUT, C_CHECK = 0x01, 0x02, 0x03
S_WELCOME, S_START, S_INPUT, S_CHECK, S_PEER_GONE = 0x81, 0x82, 0x83, 0x84, 0x85

CLIENT_SIZES = {C_HELLO: 1, C_INPUT: 6, C_CHECK: 8}   # payload bytes after type

# Fixed so both consoles start from an identical world.
MATCH_SEED = 0x5C64A17E


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Player:
    def __init__(self, sock: socket.socket, addr, index: int):
        self.sock = sock
        self.addr = addr
        self.index = index
        self.peer: "Player | None" = None
        self.alive = True

    def send(self, blob: bytes) -> None:
        if not self.alive:
            return
        try:
            self.sock.sendall(blob)
        except OSError:
            self.alive = False

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass


class Room:
    """One match: at most two players, paired in arrival order."""

    def __init__(self, room_id: int):
        self.room_id = room_id
        self.players: list[Player] = []
        self.lock = threading.Lock()

    def join(self, player: Player) -> bool:
        with self.lock:
            if len(self.players) >= 2:
                return False
            player.index = len(self.players)
            self.players.append(player)
            if len(self.players) == 2:
                a, b = self.players
                a.peer, b.peer = b, a
            return True

    def leave(self, player: Player) -> None:
        with self.lock:
            if player in self.players:
                self.players.remove(player)
            if player.peer:
                player.peer.send(bytes([S_PEER_GONE]))
                player.peer.peer = None


rooms: dict[int, Room] = {}
rooms_lock = threading.Lock()


def get_room(room_id: int) -> Room:
    with rooms_lock:
        return rooms.setdefault(room_id, Room(room_id))


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def handle(sock: socket.socket, addr) -> None:
    player = Player(sock, addr, -1)
    room: Room | None = None

    try:
        header = recv_exact(sock, 1)
        if not header or header[0] != C_HELLO:
            log(f"{addr}: expected HELLO, got {header!r}")
            return
        body = recv_exact(sock, CLIENT_SIZES[C_HELLO])
        if body is None:
            return

        room = get_room(body[0])
        if not room.join(player):
            log(f"{addr}: room {body[0]} is full")
            return

        log(f"{addr}: joined room {body[0]} as player {player.index}")
        player.send(bytes([S_WELCOME]) + struct.pack(">BI", player.index, MATCH_SEED))

        # Both here? Start them together.
        with room.lock:
            ready = len(room.players) == 2
            members = list(room.players)
        if ready:
            log(f"room {body[0]}: both players present, starting")
            for member in members:
                member.send(bytes([S_START]))

        while player.alive:
            head = recv_exact(sock, 1)
            if head is None:
                break
            kind = head[0]
            if kind not in CLIENT_SIZES:
                log(f"{addr}: unknown message 0x{kind:02x}")
                break
            payload = recv_exact(sock, CLIENT_SIZES[kind])
            if payload is None:
                break

            peer = player.peer
            if peer is None:
                continue                       # nobody to relay to yet
            if kind == C_INPUT:
                peer.send(bytes([S_INPUT]) + payload)
            elif kind == C_CHECK:
                peer.send(bytes([S_CHECK]) + payload)

    except OSError as exc:
        log(f"{addr}: {exc}")
    finally:
        log(f"{addr}: disconnected")
        player.close()
        if room:
            room.leave(player)


def main() -> None:
    ap = argparse.ArgumentParser(description="netplay-pong match relay")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=7777)
    args = ap.parse_args()

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((args.host, args.port))
    server.listen(8)
    log(f"relay listening on {args.host}:{args.port}")

    try:
        while True:
            sock, addr = server.accept()
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=handle, args=(sock, addr), daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()


if __name__ == "__main__":
    main()
