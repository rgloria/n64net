# Wire protocol

Two protocols stack here. The lower one belongs to the SummerCart64 and is
documented by that project; the upper one is n64net's own.

```
 your ROM
   │   n64net messages          <- this document, "Bridge protocol"
 SummerCart64
   │   SC64 serial protocol     <- SummerCart64 docs/03_usb_interface.md
 bridge.py
   │   TCP
 the internet
```

---

## Bridge protocol

One SC64 USB packet carries **one or more messages laid end to end**. Framing is
4 bytes, big-endian to match the N64:

| offset | type | field |
|---|---|---|
| 0 | `u8` | opcode |
| 1 | `u8` | handle |
| 2 | `u16` | payload length |
| 4 | `u8[]` | payload |

Batching is the point of allowing several messages per packet. The link costs
~2.3 ms per round trip regardless of size, so one packet per message wastes the
budget on overhead. Coalesce everything pending into a single packet.

### Console → host

| opcode | name | payload |
|---|---|---|
| `0x01` | `CONNECT` | `"host:port"` — the host resolves names |
| `0x02` | `SEND` | bytes to write to the socket |
| `0x03` | `CLOSE` | none |
| `0x04` | `PING` | arbitrary; echoed back in `PONG` |

### Host → console

| opcode | name | payload |
|---|---|---|
| `0x81` | `CONNECTED` | `"ip:port"` actually connected to |
| `0x82` | `DATA` | bytes read from the socket |
| `0x83` | `CLOSED` | none |
| `0x84` | `ERROR` | UTF-8 reason |
| `0x85` | `PONG` | echoed from `PING` |

Handles are chosen by the console (0 … `N64NET_MAX_HANDLES-1`) and are valid
from `CONNECT` until `CLOSE` or `CLOSED`.

### Notes

- **Packets are capped at 8 KiB** (`MAX_PACKET`). That keeps them clear of the
  ~32 KiB region where the host-side FTDI stall appears, and well inside a
  frame's budget. Split larger payloads across messages.
- **The console must poll.** If it does not acknowledge a host write within one
  second, the cart discards the data and reports `DATA_FLUSHED` to the host.
  Call `n64net_poll()` once a frame.
- **`PING` is not a network ping.** It round-trips through the bridge process
  only, so it measures the cart link plus the host software — about 2.9 ms in
  practice, against a 2.4 ms bare-link floor. It tells you the bridge is alive.
- **`CONNECT` targets are validated and allowlisted** by the bridge before any
  socket is opened. A refused target comes back as `ERROR` with
  `not in allowlist`; a malformed one as `ERROR` with `expected HOST:PORT`.
  Neither closes the link, so a ROM can recover and try something else.
- **Unknown opcodes are skipped**, not fatal. The framing stays valid because
  the length field is always present.

---

## SC64 layer

`sc64link.py` implements the cart's serial protocol. All values big-endian.

```
PC   -> SC64   "CMD" + <id> + u32 arg0 + u32 arg1 + data
SC64 -> PC     "CMP"/"ERR"/"PKT" + <id> + u32 length + data
```

n64net uses exactly two of its commands:

- `U` **USB_WRITE** (`arg0` = datatype, `arg1` = length) to push down
- the asynchronous `PKT`/`U` **DATA** packet coming up

### Datatype filtering matters

A `DATA` packet's body starts with a datatype byte, then a `u24` length, then
the payload. **Only `DATATYPE_RAWBINARY` (0x02) carries application data.**

`usb_initialize()` on the N64 emits a `DATATYPE_HEARTBEAT` (0x05) packet
automatically, and libdragon's debug logging emits `DATATYPE_TEXT` (0x01).
Feeding either to a message decoder produces spurious framing errors — this bit
us during development, showing up as `truncated payload at offset 4: need 1,
have 0` once per run. `SC64Link.recv()` filters on datatype.

### Resynchronising

Serial framing can desync if a transfer is abandoned mid-stream. The documented
recovery is a DTR/DSR handshake, implemented as `SC64Link.reset()`.

That does **not** clear the host-side FTDI stall, which is a different failure:
the driver drops the stream mid-transfer and only a fresh file descriptor
recovers it. `SC64Link.reopen()` handles that case. See
[link-budget.md](link-budget.md).

---

## AUX channel

Separate from the data channel, and independent of networking — `sc64aux.c` is
useful in any SC64 ROM.

`sc64deployer upload --reboot` sends `Halt`, overwrites the ROM, then sends
`Reboot`. A ROM that answers can be re-flashed without a power cycle.

| register | address | use |
|---|---|---|
| `SCR` | `0x1FFF_0000` | bit 23 = `AUX_IRQ_PENDING` |
| `IRQ` | `0x1FFF_0014` | bit 28 = `AUX_CLEAR`, bit 8 = `AUX_IRQ_ENABLE` |
| `AUX` | `0x1FFF_0018` | the 32-bit message, read and write |

Flow: poll `SCR` bit 23 → read `AUX` → write `AUX_CLEAR` to `IRQ` → **write the
same value back to `AUX`** as the reply.

| message | value | meaning |
|---|---|---|
| `Ping` | `0xFF000000` | no-op liveness check |
| `Halt` | `0xFF000001` | stop touching the cart; an upload is coming |
| `Reboot` | `0xFF000002` | soft reboot into the new ROM |

All `0xFFxxxxxx` values are reserved by the SC64. The AUX register is otherwise
a free 32-bit ping-pong channel to the host, with no flow control.

### The reboot

`Reboot` means reloading IPL3 from ROM and re-entering it. `sc64aux_reboot()`:

1. Disables interrupts, halts the RSP, waits for DMA to finish
2. Quiesces VI and AI
3. Resets the PI and adopts the timing from ROM header word 0
4. Copies ROM `0x40 … 0x1000` into SP DMEM
5. Restores the register state IPL3 expects and jumps to `0xA4000040`

Step 5 needs `t1=0, t2=0x40, t3=0xA4000040, ra=0xA4001550` (NTSC) plus
`s3`=boot device, `s4`=TV type, `s5`=reset type, `s6`=CIC seed, `s7`=version.

**It declares reset type = NMI**, which tells IPL3 to skip RDRAM
re-initialisation. That is what keeps this simple: implementations that let IPL3
reset RDRAM must first stage a trampoline into SP IMEM, because the reset would
destroy the very code performing it. Leaving RDRAM alone lets the hand-off run
from ordinary RAM, which removes about 90 lines of assembly.

The CIC seed defaults to `0x3F` (CIC-6102/7101). Override with
`sc64aux_set_cic_seed()` if yours differs.
