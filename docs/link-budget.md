# Link budget

What the SC64 USB channel can actually carry, measured rather than assumed.

**Test setup:** SummerCart64 firmware v2.20.2, ModRetro M64 console, macOS host.
20 round trips per size, every payload verified byte-exact.

An FPGA console emulates PI timing rather than reproducing it, so these figures
are specific to this hardware. Measure your own with
`examples/echo-benchmark` + `host/benchmark.py`.

## Results

```
    size    min ms   median ms    max ms      KiB/s
---------------------------------------------------
       4     2.332       2.388     2.521        3.3
      64     8.227       8.841     9.131       14.1
     256    28.240      29.103    30.171       17.2
    1024   109.144     109.802   110.994       18.2
    4096   429.968     431.202   435.074       18.6
   16384  1714.573    1715.441  1716.518       18.7
   32768  3429.196    3430.107  3433.261       18.7
   65536  6859.143    6859.940  6862.037       18.7
```

The whole curve is one straight line:

```
RTT_ms  =  2.3  +  bytes / 9.56
```

**2.3 ms fixed overhead** per exchange, **19.1 bytes/ms** of bandwidth shared
across both directions (≈18.7 KiB/s, ≈153 kbit/s). Predicted vs measured at
65,536 B: 6857.5 vs 6859.9 ms — 0.03% error. The link is also very consistent:
max minus min stays under 3 ms even on a 6.8-second transfer.

## Efficiency by payload size

Fixed overhead dominates below ~256 B. By 1 KiB you are within 3% of the
ceiling; past that, larger packets buy nothing but latency.

| Payload | KiB/s | % of ceiling |
|---|---|---|
| 4 B | 3.3 | 18% |
| 64 B | 14.1 | 75% |
| 256 B | 17.2 | 92% |
| 1 KiB | 18.2 | 97% |
| 4 KiB+ | 18.7 | 100% |

At 4 bytes per exchange, **82% of capacity is lost to overhead**. Batch small
messages; keep bulk transfers near 1 KiB.

```mermaid
xychart-beta
    title "Effective throughput vs payload size"
    x-axis ["4 B", "64 B", "256 B", "1 KiB", "4 KiB", "16 KiB", "32 KiB", "64 KiB"]
    y-axis "KiB/s (both directions)" 0 --> 20
    line [3.3, 14.1, 17.2, 18.2, 18.6, 18.7, 18.7, 18.7]
```

The curve is the whole design argument: it climbs steeply out of the
overhead-dominated region, then flattens hard. Everything to the right of
1 KiB is latency you pay for no extra bandwidth.

## End-to-end overhead

The figures above are a bare echo ROM. Through the full stack — framed
protocol, bridge queueing, Python sockets — a `PING` round trip measured
**2,920 µs** against the 2,388 µs bare-link floor.

**The entire software stack costs about 530 µs.** The budget survives contact
with a real transport.

## Methodology note

The first run reported a 16.7 ms floor at small payloads — suspiciously close to
one NTSC frame (16.683 ms). It was exactly that: `console_render()` waits for
vsync, and the echo ROM's status redraw was landing between back-to-back
packets. Gating the redraw on 250 ms of link silence dropped the 4 B median from
16.687 ms to 2.388 ms.

Throughput was unaffected — a constant additive term is ~1% of a 16 KiB
transfer but 100% of a 4-byte one. Worth remembering if you benchmark your own
ROM: anything that waits for vsync in the measured path will show up as a
suspiciously round latency floor.

## The large-transfer stall

Transfers above ~16 KiB occasionally stop dead partway through. Roughly 1 in 137
under continuous large transfers; never seen below 16 KiB.

**It is the host's FTDI driver, not the cart or the console.** Every observed
stall point lands on an exact FTDI packet boundary — each 512-byte USB packet
carries a 2-byte status header, so the driver delivers 510 payload bytes per
packet:

| stall point | + 8 B header | FTDI packets |
|---|---|---|
| 18,862 B | 18,870 | 37 × 510 |
| 53,542 B | 53,550 | 105 × 510 |

Three further observations place it on the host:

- **The N64 never crashes.** Throughout the wedge the cart still reports
  `PI I/O access: 0x1FFF0000` — the ROM is polling exactly as it should.
- **The cart stays healthy**, 3.241 V / 48.2 °C, boot mode and SD unchanged.
- **Closing and reopening the serial port fully restores it** — no power cycle,
  no cart reset. A file descriptor on the host cannot repair wedged hardware, so
  the hardware was never wedged.

Note that the documented DTR/DSR reset does **not** clear it: that resyncs the
SC64's framing, not a stuck read pipeline in the host driver. Once wedged, every
subsequent exchange fails — including 4-byte ones — until the descriptor is
replaced.

`SC64Link.reopen()` does this, and `bridge.py` calls it automatically on a
partial read. A stall costs a few hundred milliseconds instead of the session.

Networking payloads are hundreds of bytes, so this should never arise in normal
use. `host/stall_probe.py` reproduces it if you want to investigate.

## Implementation gotcha

`SC64_WRITE_TIMEOUT` in libdragon's `usb.c` is 100 ms, and
`usb_sc64_write()` returns `-1` if the cart is still busy when it expires. At
19.1 bytes/ms anything over ~1,900 bytes exceeds that window, so **`usb_write()`
reports a timeout on large writes even though the data arrives intact** — proven
here, since every 64 KiB echo came back byte-perfect.

Any code that trusts that return value sees phantom failures. Treat it as
advisory above ~1.9 KB, or chunk writes below that threshold. `n64net` already
does the former: only a `0` return is treated as a real failure.
