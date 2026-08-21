#!/usr/bin/env python3
"""
Measure the SC64 USB link: round-trip latency and throughput.

Run this against the echo-benchmark example ROM to characterise your own setup.
Numbers vary by console -- an FPGA console emulates PI timing rather than
reproducing it, so its figures are its own.

    cd examples/echo-benchmark && ../../tools/build.sh
    sc64deployer upload --reboot echo.z64
    python3 ../../host/benchmark.py

Reference figures measured on a ModRetro M64 (SC64 firmware v2.20.2):

      size    min ms   median ms      KiB/s
         4     2.332       2.388        3.3
      1024   109.144     109.802       18.2
     65536  6859.143    6859.940       18.7

which fit  RTT_ms = 2.3 + bytes / 9.56  -- a 2.3 ms fixed overhead plus
19.1 bytes/ms shared across both directions.

sc64deployer must NOT be running; it holds the same port.
"""

import argparse
import statistics
import sys
import time

from sc64link import SC64Link, LinkError, ShortRead, expected_rtt_ms


def make_payload(size: int) -> bytes:
    return bytes((i * 7 + 13) & 0xFF for i in range(size))


def round_trip(link: SC64Link, payload: bytes) -> float:
    """Send the payload, wait for it back, return elapsed milliseconds."""
    start = time.perf_counter()
    link.send(payload)
    got = link.recv()
    elapsed = time.perf_counter() - start

    if got != payload:
        raise LinkError(
            f"echo mismatch at {len(payload)} B: got {len(got)} bytes back")
    return elapsed * 1000.0


def main() -> None:
    ap = argparse.ArgumentParser(description="SC64 USB link benchmark")
    ap.add_argument("--port", default=None, help="serial port (auto-detected)")
    ap.add_argument("--iterations", type=int, default=20,
                    help="round trips per payload size (default 20)")
    ap.add_argument("--sizes", default="4,64,256,1024,4096,16384,32768,65536",
                    help="comma-separated payload sizes in bytes")
    args = ap.parse_args()

    sizes = [int(s) for s in args.sizes.split(",") if s.strip()]

    try:
        link = SC64Link(args.port)
    except LinkError as exc:
        sys.exit(str(exc))

    with link:
        print(f"port       : {link.port}")
        print(f"iterations : {args.iterations} per size\n")
        link.reset()

        # One warm-up exchange so first-packet cost does not skew the first row.
        try:
            round_trip(link, make_payload(4))
        except (ShortRead, LinkError) as exc:
            sys.exit(f"link check failed: {exc}\n"
                     "Is the echo-benchmark ROM running on the console?")

        print(f"{'size':>8} {'min ms':>9} {'median ms':>11} {'max ms':>9} {'KiB/s':>10}")
        print("-" * 51)

        for size in sizes:
            # Budget for a pessimistic 5 KiB/s floor so a big payload is not
            # reported as a failure when it is merely slow.
            link.set_timeout(3.0 + expected_rtt_ms(size) / 1000.0 * 3)
            payload = make_payload(size)

            samples = []
            try:
                for _ in range(args.iterations):
                    samples.append(round_trip(link, payload))
            except (ShortRead, LinkError) as exc:
                print(f"{size:>8}  {exc}")
                link.reopen()      # clears a host-side FTDI stall
                continue

            median = statistics.median(samples)
            # A round trip moves the payload twice, down and back.
            kib_s = (size * 2) / (median / 1000.0) / 1024.0
            print(f"{size:>8} {min(samples):>9.3f} {median:>11.3f} "
                  f"{max(samples):>9.3f} {kib_s:>10.1f}")


if __name__ == "__main__":
    main()
