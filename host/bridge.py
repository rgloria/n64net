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


def parse_target(entry: str) -> tuple[str, int]:
    """Validate and normalise one "host:port" string.

    Used for both --allow values and the console's CONNECT payloads, so the two
    normalise identically -- otherwise "EXAMPLE.COM:80" would slip past an
    allowlist entry of "example.com:80".

    IPv6 literals must be bracketed, "[::1]:80", since a bare "::1:80" cannot be
    split unambiguously.
    """
    entry = entry.strip()
    host, sep, port = entry.rpartition(":")

    if not sep or not host:
        raise ValueError(f"bad target {entry!r}: expected HOST:PORT")

    try:
        port_num = int(port)
    except ValueError:
        raise ValueError(f"bad target {entry!r}: port {port!r} is not a number")

    if not 1 <= port_num <= 65535:
        raise ValueError(f"bad target {entry!r}: port {port_num} out of range 1-65535")

    host = host.lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]                     # unwrap IPv6 literal
    if not host:
        raise ValueError(f"bad target {entry!r}: empty host")

    return host, port_num


class Connection:
    def __init__(self, handle: int, sock: socket.socket):
        self.handle = handle
        self.sock = sock
        self.closed = False


class Bridge:
    def __init__(self, link, allow: set[tuple[str, int]] | None = None):
        """allow is a set of (host, port). None means "any" and is only
        reachable via an explicit --allow-any on the command line."""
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

    def permitted(self, host: str, port: int) -> bool:
        """self.allow is None only when --allow-any was passed explicitly."""
        return self.allow is None or (host, port) in self.allow

    def do_connect(self, msg: P.Message) -> None:
        raw = msg.payload.decode("utf-8", "replace")
        if msg.handle in self.conns:
            return self.fail(msg.handle, "handle already in use")

        try:
            host, port = parse_target(raw)
        except ValueError as exc:
            return self.fail(msg.handle, str(exc))

        if not self.permitted(host, port):
            return self.fail(msg.handle, f"{host}:{port} not in allowlist")

        try:
            sock = socket.create_connection((host, port), CONNECT_TIMEOUT)
        except OSError as exc:
            return self.fail(msg.handle, f"connect {host}:{port} failed: {exc}")

        # create_connection leaves its timeout ON the socket, so a quiet
        # connection would raise socket.timeout in socket_reader and be
        # reported as "remote closed". CONNECT_TIMEOUT bounds connecting, not
        # the life of the session -- a lobby waiting for a second player is
        # idle for as long as it likes.
        sock.settimeout(None)
        # Inputs are tiny and latency-sensitive; do not sit in Nagle's buffer.
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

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
        self.closed = False

    def send(self, packet: bytes) -> None:
        self.to_n64.put(packet)

    def recv(self) -> bytes:
        # Poll rather than block forever, so close() can retire the rx thread.
        # A daemon thread parked in a blocking get() gets killed mid-print at
        # interpreter shutdown, which aborts the process after the tests pass.
        while not self.closed:
            try:
                return self.from_n64.get(timeout=0.05)
            except queue.Empty:
                continue
        raise LinkError("fake link closed")

    def close(self) -> None:
        self.closed = True

    # test-side helpers
    def n64_sends(self, *messages: P.Message) -> None:
        self.from_n64.put(b"".join(m.encode() for m in messages))

    def n64_receives(self, timeout: float = 5.0) -> list[P.Message]:
        return P.decode_all(self.to_n64.get(timeout=timeout))


def stop(bridge: "Bridge", link: "FakeLink") -> None:
    """Retire a test bridge's threads before the interpreter shuts down."""
    bridge.running = False
    link.close()
    time.sleep(0.2)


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

    print("target parsing")
    check("host:port", parse_target("Example.COM:80") == ("example.com", 80),
          "also lowercases the host")
    check("ipv6 literal unwrapped", parse_target("[::1]:9999") == ("::1", 9999))
    for bad, why in [("example.com", "no port"), ("example.com:http", "port not a number"),
                     ("example.com:0", "port out of range"),
                     ("example.com:70000", "port out of range"), (":80", "empty host")]:
        try:
            parse_target(bad)
            check(f"rejects {bad!r} ({why})", False)
        except ValueError:
            check(f"rejects {bad!r} ({why})", True)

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

    # Regression: create_connection leaves its timeout on the socket, which
    # made socket_reader report "remote closed" after 10 idle seconds and broke
    # any long-lived session. Assert it is cleared rather than waiting 10s.
    sock_obj = bridge.conns.get(1)
    check("connected socket has no read timeout",
          sock_obj is not None and sock_obj.sock.gettimeout() is None,
          f"timeout={sock_obj.sock.gettimeout() if sock_obj else 'no conn'}")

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

    link.n64_sends(P.Message(P.OP_CONNECT, 3, b"not-a-target"))
    got = link.n64_receives()
    check("malformed target reports ERROR",
          got and got[0].opcode == P.OP_ERROR, f"got {got}")

    stop(bridge, link)
    server.close()

    print("allowlist enforcement")
    gated_link = FakeLink()
    gated = Bridge(gated_link, allow={("127.0.0.1", port)})
    threading.Thread(target=gated.tx_loop, daemon=True).start()
    threading.Thread(target=gated.rx_loop, daemon=True).start()

    # A destination that is NOT on the list must never reach a socket.
    gated_link.n64_sends(P.Message(P.OP_CONNECT, 0, b"example.com:80"))
    got = gated_link.n64_receives()
    blocked = (got and got[0].opcode == P.OP_ERROR
               and b"not in allowlist" in got[0].payload)
    check("blocks a destination not on the list", blocked, f"got {got}")

    # Case differences must not defeat the list.
    gated_link.n64_sends(P.Message(P.OP_CONNECT, 1, b"EXAMPLE.COM:80"))
    got = gated_link.n64_receives()
    check("blocks it in a different case",
          got and got[0].opcode == P.OP_ERROR, f"got {got}")

    # And a listed destination must still work.
    server2 = socket.socket()
    server2.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server2.bind(("127.0.0.1", port))
    server2.listen(1)
    threading.Thread(target=lambda: server2.accept(), daemon=True).start()

    gated_link.n64_sends(
        P.Message(P.OP_CONNECT, 2, f"127.0.0.1:{port}".encode()))
    got = gated_link.n64_receives()
    check("permits a destination on the list",
          got and got[0].opcode == P.OP_CONNECTED, f"got {got}")

    stop(gated, gated_link)
    server2.close()

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


def main() -> None:
    ap = argparse.ArgumentParser(description="N64 network bridge over SC64 USB")
    ap.add_argument("--selftest", action="store_true",
                    help="run the loopback test suite, no hardware needed")
    ap.add_argument("--port", default=None, help="serial port (auto-detected)")
    ap.add_argument("--allow", action="append", default=[], metavar="HOST:PORT",
                    help="permit this destination (repeatable). Required, "
                         "unless --allow-any is given.")
    ap.add_argument("--allow-any", action="store_true",
                    help="permit ANY destination reachable from this machine, "
                         "including your LAN. Only for ROMs you wrote yourself.")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(selftest())

    if args.allow and args.allow_any:
        ap.error("--allow and --allow-any are mutually exclusive")

    if not args.allow and not args.allow_any:
        ap.error(
            "no destinations permitted.\n\n"
            "bridge.py opens TCP connections FROM THIS MACHINE on the console's\n"
            "instruction, so it will not start without an explicit allowlist:\n\n"
            "    bridge.py --allow example.com:80 --allow 127.0.0.1:9999\n\n"
            "To permit everything -- only sensible for a ROM you wrote yourself:\n\n"
            "    bridge.py --allow-any")

    allow = None
    if not args.allow_any:
        allow = set()
        for entry in args.allow:
            try:
                allow.add(parse_target(entry))
            except ValueError as exc:
                ap.error(f"--allow: {exc}")

    with SC64Link(args.port) as link:
        link.reset()
        if allow is None:
            log("WARNING: --allow-any -- this ROM may reach any address, "
                "including your LAN")
        else:
            log(f"allowlist: {', '.join(f'{h}:{p}' for h, p in sorted(allow))}")
        log(f"bridge up on {link.port}")
        Bridge(link, allow).run()


if __name__ == "__main__":
    main()
