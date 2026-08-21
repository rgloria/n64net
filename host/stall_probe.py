#!/usr/bin/env python3
"""
Hunt the intermittent large-transfer stall.

Background: three large echoes stalled during early sweeps, each time after
exactly 18862 body bytes. 18862 + the 8-byte packet header = 18870 = 37 * 510,
i.e. exactly 37 FTDI high-speed packets' worth of payload (512-byte USB packets
less the 2-byte status header) -- which points at host-side USB buffering rather
than the cart. It never reproduced when large sizes were run in isolation, so
this replays the *full ascending sweep*, which is the shape that did fail.

On a stall we record where it stopped and then keep waiting far longer than the
normal budget, to separate "stopped forever" from "went very slow".

Writes a running log so progress can be checked while it runs.
"""

import argparse
import struct
import sys
import time

from sc64link import SC64Link, ShortRead, LinkError, expected_rtt_ms

SWEEP = [4, 64, 256, 1024, 4096, 16384, 32768, 65536]

# How long to keep listening after a stall before declaring it dead.
LINGER_SECONDS = 45.0


def make_payload(size: int) -> bytes:
    return bytes((i * 7 + 13) & 0xFF for i in range(size))


def timed_recv(link: SC64Link):
    """Read one PKT/U packet, recording the arrival timeline.

    Returns (ok, body, announced_length, chunks) where chunks is a list of
    (offset, nbytes, gap_ms) describing how the body trickled in.
    """
    ser = link.ser
    header = link._read_exact(8)
    ident, pid = header[0:3], header[3:4]
    length = struct.unpack(">I", header[4:8])[0]

    if ident != b"PKT" or pid != b"U":
        raise LinkError(f"unexpected packet {ident!r}/{pid!r}")

    out = bytearray()
    chunks = []
    last = time.perf_counter()

    while len(out) < length:
        chunk = ser.read(length - len(out))
        now = time.perf_counter()
        if not chunk:
            return False, bytes(out), length, chunks
        chunks.append((len(out), len(chunk), (now - last) * 1000.0))
        out += chunk
        last = now

    return True, bytes(out), length, chunks


def linger(link: SC64Link, want: int, have: int, log) -> int:
    """After a stall, keep listening much longer to see if anything else lands."""
    link.set_timeout(LINGER_SECONDS)
    start = time.perf_counter()
    extra = link.ser.read(want - have)
    waited = (time.perf_counter() - start) * 1000.0
    log(f"      linger: waited {waited:.0f} ms, got {len(extra)} more bytes")
    return len(extra)


def main() -> None:
    ap = argparse.ArgumentParser(description="SC64 large-transfer stall hunt")
    ap.add_argument("--rounds", type=int, default=20, help="full sweeps to run")
    ap.add_argument("--iterations", type=int, default=2, help="per size per sweep")
    ap.add_argument("--log", default="stall_log.txt")
    args = ap.parse_args()

    logfile = open(args.log, "w", buffering=1)

    def log(msg: str) -> None:
        print(msg)
        logfile.write(msg + "\n")

    attempts = 0
    failures = []

    with SC64Link() as link:
        link.reset()
        log(f"port    : {link.port}")
        log(f"plan    : {args.rounds} sweeps x {args.iterations} iterations x {len(SWEEP)} sizes")
        log("")

        for rnd in range(1, args.rounds + 1):
            t_round = time.perf_counter()
            for size in SWEEP:
                payload = make_payload(size)
                link.set_timeout(3.0 + expected_rtt_ms(size) / 1000.0 * 3)

                for it in range(args.iterations):
                    attempts += 1
                    try:
                        link.send(payload)
                        ok, body, length, chunks = timed_recv(link)
                    except (ShortRead, LinkError) as exc:
                        log(f"  round {rnd} size {size} iter {it}: {exc}")
                        failures.append((rnd, size, -1))
                        link.reset()
                        continue

                    if ok:
                        inner = int.from_bytes(body[1:4], "big")
                        if body[4:4 + inner] != payload:
                            log(f"  round {rnd} size {size} iter {it}: CONTENT MISMATCH")
                            failures.append((rnd, size, -2))
                            link.reset()
                        continue

                    # Stalled mid-body -- this is the case we are hunting.
                    got = len(body)
                    log(f"  ROUND {rnd} SIZE {size} ITER {it}: STALLED "
                        f"at {got} of {length} body bytes")
                    if chunks:
                        tail = chunks[-3:]
                        log(f"      last chunks (offset, n, gap_ms): {tail}")
                        biggest = max(chunks, key=lambda c: c[2])
                        log(f"      largest gap: {biggest[2]:.1f} ms at offset {biggest[0]}")
                    log(f"      note: got+8 = {got + 8}"
                        f"{' = 37*510 (FTDI packet boundary)' if got + 8 == 18870 else ''}")
                    linger(link, length, got, log)
                    failures.append((rnd, size, got))
                    link.reset()

            log(f"round {rnd} done in {time.perf_counter() - t_round:.1f}s "
                f"({attempts} attempts, {len(failures)} failures)")

    log("")
    log(f"TOTAL: {attempts} attempts, {len(failures)} failures")
    for rnd, size, got in failures:
        log(f"  round {rnd} size {size} stalled_at {got}")
    logfile.close()


if __name__ == "__main__":
    main()
