#!/usr/bin/env python3
"""
Stand-in for the second console in netplay-pong.

Two consoles is the real configuration, but most people have one. This connects
to relay.py as the other player and supplies inputs, so a single console has
something to play against and the whole netplay path can be exercised.

    python3 relay.py &
    python3 virtual_player.py          # joins as the second player

It is an *input source*, not a second simulation: it does not model the ball,
so it cannot chase it. Pick a movement pattern with --style. Because it never
simulates, it also never reports a checksum, so it cannot detect desync -- only
two real consoles can do that.

    --style sweep    paddle sweeps up and down (default)
    --style idle     never moves, easy target
    --style jitter   deterministic pseudo-random twitching
"""

import argparse
import socket
import struct
import sys
import time

C_HELLO, C_INPUT, C_CHECK = 0x01, 0x02, 0x03
S_WELCOME, S_START, S_INPUT, S_CHECK, S_PEER_GONE = 0x81, 0x82, 0x83, 0x84, 0x85

SERVER_SIZES = {S_WELCOME: 5, S_START: 0, S_INPUT: 6, S_CHECK: 8, S_PEER_GONE: 0}

BTN_UP, BTN_DOWN = 0x0001, 0x0002
INPUT_DELAY = 3          # must match the ROM
FRAME_SECONDS = 1.0 / 60.0


def buttons_for(frame: int, style: str) -> int:
    if style == "idle":
        return 0
    if style == "jitter":
        # Deterministic, so runs are reproducible.
        v = (frame * 1103515245 + 12345) >> 16
        return BTN_UP if v & 1 else BTN_DOWN
    period = 120           # sweep: two seconds down, two seconds up
    return BTN_DOWN if (frame % period) < period // 2 else BTN_UP


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    if n == 0:
        return b""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)


def main() -> None:
    ap = argparse.ArgumentParser(description="virtual second player")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7777)
    ap.add_argument("--room", type=int, default=0)
    ap.add_argument("--style", choices=("sweep", "idle", "jitter"),
                    default="sweep")
    args = ap.parse_args()

    sock = socket.create_connection((args.host, args.port), 10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print(f"connected to relay {args.host}:{args.port}", flush=True)

    sock.sendall(bytes([C_HELLO, args.room]))

    index = None
    started = False
    peer_frames = set()

    # Frames below INPUT_DELAY are neutral on both sides; the ROM assumes it,
    # so our first transmitted input is for frame INPUT_DELAY.
    frame = 0

    # Non-blocking with our own buffer. The earlier version handled one
    # message per loop iteration and only then checked the frame gate, so
    # incoming traffic starved the send tick and capped the pair at ~45 fps.
    # In lockstep the console cannot outrun its peer, so that throttled the
    # console too -- the harness looked like a netplay problem.
    sock.setblocking(False)
    buf = bytearray()
    last_tick = time.monotonic()

    while True:
        try:
            chunk = sock.recv(4096)
            if not chunk:
                print("relay closed the connection")
                return
            buf += chunk
        except BlockingIOError:
            pass
        except OSError as exc:
            print(f"relay error: {exc}")
            return

        # Drain every complete message currently buffered.
        while buf:
            kind = buf[0]
            if kind not in SERVER_SIZES:
                print(f"unknown message 0x{kind:02x}")
                return
            need = 1 + SERVER_SIZES[kind]
            if len(buf) < need:
                break
            body = bytes(buf[1:need])
            del buf[:need]

            if kind == S_WELCOME:
                index, seed = struct.unpack(">BI", body)
                print(f"joined as player {index}, seed 0x{seed:08X}", flush=True)
            elif kind == S_START:
                started = True
                print("both players present -- starting", flush=True)
            elif kind == S_INPUT:
                peer_frame, _ = struct.unpack(">IH", body)
                peer_frames.add(peer_frame)
            elif kind == S_PEER_GONE:
                print("peer disconnected", flush=True)
                started = False
                frame = 0
                peer_frames.clear()

        if not started:
            time.sleep(0.002)
            continue

        now = time.monotonic()
        if now - last_tick < FRAME_SECONDS:
            time.sleep(0.0005)
            continue
        last_tick = now

        target = frame + INPUT_DELAY
        try:
            sock.sendall(bytes([C_INPUT])
                         + struct.pack(">IH", target,
                                       buttons_for(target, args.style)))
        except OSError as exc:
            print(f"send failed: {exc}")
            return
        frame += 1

        if frame % 300 == 0:
            print(f"frame {frame}, {len(peer_frames)} inputs from the console",
                  flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
