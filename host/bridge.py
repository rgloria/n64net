#!/usr/bin/env python3
"""
Host-side network bridge: gives a ROM running on the N64 real TCP sockets.

The N64 has no network hardware. What it does have is a bidirectional USB data
channel through the SC64, so this process sits on the host and proxies:

    ROM  <->  SC64  <->  USB  <->  bridge.py  <->  TCP/IP

The ROM speaks the framed protocol in netproto.py (CONNECT / SEND / CLOSE /
PING); the bridge owns the actual sockets and relays bytes both ways.

Measured budget on an M64: ~2.3 ms fixed overhead per round trip and ~19.1
bytes/ms of bandwidth. That is roughly 137 bytes round-tripped per frame at
60 Hz -- fine for inputs, state deltas, lobby and leaderboard traffic; nowhere
near enough for assets or audio. Outbound socket reads are therefore chunked
small so one bulk response cannot stall the link for hundreds of milliseconds.

Run --selftest to exercise the whole path against a loopback TCP server with no
N64 attached.
"""

import argparse
import queue
import socket
import sys
import threading
import time

import netproto as P
from sc64link import SC64Link, LinkError, ShortRead

# Keep single socket reads well under one frame's worth of link time.
SOCKET_CHUNK = 1024
CONNECT_TIMEOUT = 10.0


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Connection:
    def __init__(self, handle: int, sock: socket.socket):
        self.handle = handle
        self.sock = sock
        self.closed = False


class Bridge:
    def __init__(self, link, allow: list[str] | None = None):
        self.link = link
        self.allow = allow
        self.conns: dict[int, Connection] = {}
        self.tx: queue.Queue[P.Message] = queue.Queue()
        self.write_lock = threading.Lock()
        self.lock = threading.Lock()
        self.running = True
        self.stats = {"rx": 0, "tx": 0, "flushed": 0, "stalls": 0}

    # -- outbound ----------------------------------------------------------

    def queue_tx(self, msg: P.Message) -> None:
        self.tx.put(msg)

    def tx_loop(self) -> None:
        """Coalesce everything pending into one packet, then write it."""
        pending: list[P.Message] = []
        while self.running:
            if not pending:
                try:
                    pending.append(self.tx.get(timeout=0.1))
                except queue.Empty:
                    continue
            # Drain whatever else is waiting so it rides in the same packet.
            while len(pending) < 64:
                try:
                    pending.append(self.tx.get_nowait())
                except queue.Empty:
                    break

            packet, used = P.coalesce(pending)
            if not used:
                pending.pop(0)
                continue
            pending = pending[used:]

            try:
                with self.write_lock:
                    self.link.send(packet)
                self.stats["tx"] += used
            except (LinkError, OSError) as exc:
                log(f"tx failed: {exc}")
                self.running = False

    # -- inbound -----------------------------------------------------------

    def rx_loop(self) -> None:
        while self.running:
            try:
                packet = self.link.recv()
            except ShortRead as exc:
                if exc.got == 0:
                    # Nothing arrived at all -- the link is simply idle (no ROM
                    # running yet, or no traffic). Keep listening.
                    continue
                # A *partial* packet means the host-side FTDI stall: the stream
                # dies on an FTDI packet boundary and only a fresh file
                # descriptor clears it. The console is fine, no power cycle.
                self.stats["stalls"] += 1
                log(f"link stalled ({exc}) -- reopening port")
                try:
                    with self.write_lock:
                        self.link.reopen()
                except (LinkError, OSError) as reopen_exc:
                    log(f"reopen failed: {reopen_exc}")
                    self.running = False
                    return
                continue
            except LinkError as exc:
                if "DATA_FLUSHED" in str(exc):
                    # The N64 did not pick up our last packet in time.
                    self.stats["flushed"] += 1
                    log("warning: DATA_FLUSHED (N64 not polling fast enough)")
                    continue
                log(f"rx stopped: {exc}")
                self.running = False
                return
            except OSError as exc:
                log(f"rx stopped: {exc}")
                self.running = False
                return

            try:
                messages = P.decode_all(packet)
            except P.ProtocolError as exc:
                log(f"bad packet from N64: {exc}")
                continue

            for msg in messages:
                self.stats["rx"] += 1
                self.dispatch(msg)

    def dispatch(self, msg: P.Message) -> None:
        if msg.opcode == P.OP_CONNECT:
            self.do_connect(msg)
        elif msg.opcode == P.OP_SEND:
            self.do_send(msg)
        elif msg.opcode == P.OP_CLOSE:
            self.do_close(msg)
        elif msg.opcode == P.OP_PING:
            self.queue_tx(P.Message(P.OP_PONG, msg.handle, msg.payload))
        else:
            self.fail(msg.handle, f"unknown opcode 0x{msg.opcode:02x}")

    # -- operations --------------------------------------------------------

    def fail(self, handle: int, reason: str) -> None:
        log(f"h{handle}: {reason}")
        self.queue_tx(P.Message(P.OP_ERROR, handle, reason.encode()[:P.MAX_PAYLOAD]))

    def permitted(self, target: str) -> bool:
        return self.allow is None or target in self.allow

    def do_connect(self, msg: P.Message) -> None:
        target = msg.payload.decode("utf-8", "replace")
        if msg.handle in self.conns:
            return self.fail(msg.handle, "handle already in use")
        if ":" not in target:
            return self.fail(msg.handle, f"bad target {target!r}, want host:port")
        if not self.permitted(target):
            return self.fail(msg.handle, f"{target} not in allowlist")

        host, _, port = target.rpartition(":")
        try:
            sock = socket.create_connection((host, int(port)), CONNECT_TIMEOUT)
        except (OSError, ValueError) as exc:
            return self.fail(msg.handle, f"connect {target} failed: {exc}")

        conn = Connection(msg.handle, sock)
        with self.lock:
            self.conns[msg.handle] = conn

        peer = sock.getpeername()
        log(f"h{msg.handle}: connected to {peer[0]}:{peer[1]}")
        self.queue_tx(P.Message(P.OP_CONNECTED, msg.handle,
                                f"{peer[0]}:{peer[1]}".encode()))
        threading.Thread(target=self.socket_reader, args=(conn,), daemon=True).start()

    def do_send(self, msg: P.Message) -> None:
        conn = self.conns.get(msg.handle)
        if conn is None:
            return self.fail(msg.handle, "send on unknown handle")
        try:
            conn.sock.sendall(msg.payload)
        except OSError as exc:
            self.fail(msg.handle, f"send failed: {exc}")
            self.drop(msg.handle)

    def do_close(self, msg: P.Message) -> None:
        if msg.handle not in self.conns:
            return
        log(f"h{msg.handle}: closed by N64")
        self.drop(msg.handle)

    def socket_reader(self, conn: Connection) -> None:
        try:
            while self.running and not conn.closed:
                data = conn.sock.recv(SOCKET_CHUNK)
                if not data:
                    break
                self.queue_tx(P.Message(P.OP_DATA, conn.handle, data))
        except OSError:
            pass
        finally:
            if not conn.closed:
                log(f"h{conn.handle}: remote closed")
                self.queue_tx(P.Message(P.OP_CLOSED, conn.handle))
                self.drop(conn.handle)

    def drop(self, handle: int) -> None:
        with self.lock:
            conn = self.conns.pop(handle, None)
        if conn:
            conn.closed = True
            try:
                conn.sock.close()
            except OSError:
                pass

    # -- lifecycle ---------------------------------------------------------

    def run(self) -> None:
        tx = threading.Thread(target=self.tx_loop, daemon=True)
        tx.start()
        try:
            self.rx_loop()
        except KeyboardInterrupt:
            pass
        finally:
            self.running = False
            for handle in list(self.conns):
                self.drop(handle)
            log(f"stats: {self.stats}")


# --- self test ------------------------------------------------------------

class FakeLink:
    """Loopback stand-in for SC64Link so the bridge can be tested with no N64."""

    def __init__(self):
        self.to_n64: queue.Queue[bytes] = queue.Queue()
        self.from_n64: queue.Queue[bytes] = queue.Queue()

    def send(self, packet: bytes) -> None:
        self.to_n64.put(packet)

    def recv(self) -> bytes:
        return self.from_n64.get()

    # test-side helpers
    def n64_sends(self, *messages: P.Message) -> None:
        self.from_n64.put(b"".join(m.encode() for m in messages))

    def n64_receives(self, timeout: float = 5.0) -> list[P.Message]:
        return P.decode_all(self.to_n64.get(timeout=timeout))


def selftest() -> int:
    failures = 0

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal failures
        if cond:
            print(f"  PASS  {name}")
        else:
            failures += 1
            print(f"  FAIL  {name} {detail}")

    print("codec")
    m = P.Message(P.OP_SEND, 3, b"hello")
    check("round trip", P.decode_all(m.encode()) == [m])

    batch = [P.Message(P.OP_PING, 0, b"a"), P.Message(P.OP_SEND, 1, b"bc")]
    check("multi-message packet",
          P.decode_all(b"".join(x.encode() for x in batch)) == batch)

    try:
        P.decode_all(b"\x01\x00\x00\x10short")
        check("truncated payload rejected", False)
    except P.ProtocolError:
        check("truncated payload rejected", True)

    packet, used = P.coalesce([P.Message(P.OP_SEND, 0, b"x" * 5000)] * 3)
    check("coalesce respects limit", used == 1 and len(packet) <= P.MAX_PACKET,
          f"used={used} len={len(packet)}")

    parts = P.split_payload(P.OP_DATA, 0, b"y" * 20000)
    check("split_payload chunks", sum(len(p.payload) for p in parts) == 20000
          and all(len(p.encode()) <= P.MAX_PACKET for p in parts))

    print("bridge against loopback TCP")
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def echo_server():
        conn, _ = server.accept()
        with conn:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                conn.sendall(data.upper())

    threading.Thread(target=echo_server, daemon=True).start()

    link = FakeLink()
    bridge = Bridge(link)
    threading.Thread(target=bridge.tx_loop, daemon=True).start()
    threading.Thread(target=bridge.rx_loop, daemon=True).start()

    link.n64_sends(P.Message(P.OP_CONNECT, 1, f"127.0.0.1:{port}".encode()))
    got = link.n64_receives()
    check("CONNECT acknowledged", got and got[0].opcode == P.OP_CONNECTED,
          f"got {got}")

    link.n64_sends(P.Message(P.OP_SEND, 1, b"ping over tcp"))
    got = link.n64_receives()
    check("DATA relayed back",
          got and got[0].opcode == P.OP_DATA and got[0].payload == b"PING OVER TCP",
          f"got {got}")

    link.n64_sends(P.Message(P.OP_PING, 0, b"xyz"))
    got = link.n64_receives()
    check("PING answered", got and got[0].opcode == P.OP_PONG
          and got[0].payload == b"xyz", f"got {got}")

    link.n64_sends(P.Message(P.OP_CONNECT, 2, b"127.0.0.1:1"))
    got = link.n64_receives()
    check("refused connect reports ERROR",
          got and got[0].opcode == P.OP_ERROR, f"got {got}")

    bridge.running = False
    server.close()

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


def main() -> None:
    ap = argparse.ArgumentParser(description="N64 network bridge over SC64 USB")
    ap.add_argument("--selftest", action="store_true",
                    help="run the loopback test suite, no hardware needed")
    ap.add_argument("--port", default=None, help="serial port (auto-detected)")
    ap.add_argument("--allow", action="append", default=None,
                    metavar="HOST:PORT",
                    help="restrict the ROM to these targets (repeatable). "
                         "Without it the ROM may open any TCP address.")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(selftest())

    if args.allow is None:
        log("warning: no --allow given; the ROM may open any TCP address")

    with SC64Link(args.port) as link:
        link.reset()
        log(f"bridge up on {link.port}")
        Bridge(link, args.allow).run()


if __name__ == "__main__":
    main()
