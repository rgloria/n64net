"""
Shared SC64 USB link layer.

Implements the serial protocol from SummerCart64/docs/03_usb_interface.md so the
probe, the stall hunt and the network bridge all speak it the same way.

sc64deployer must NOT be running -- it holds the same serial port.

Wire format, all big-endian:
  PC   -> SC64   "CMD" + <id> + u32 arg0 + u32 arg1 + data
  SC64 -> PC     "CMP"/"ERR"/"PKT" + <id> + u32 length + data

The N64-facing data channel is command 'U' (USB_WRITE) downward, and the
asynchronous 'PKT'/'U' DATA packet upward.
"""

import struct
import sys
import time

import serial
from serial.tools import list_ports

SC64_VID = 0x0403          # FTDI
SC64_PID = 0x6014          # FT232H

DATATYPE_TEXT = 0x01
DATATYPE_RAWBINARY = 0x02

# Measured on an M64: ~2.3 ms fixed overhead, ~19.1 bytes/ms of link bandwidth.
LINK_BYTES_PER_MS = 19.1
LINK_OVERHEAD_MS = 2.3


def find_port() -> str:
    """Locate the SC64 on any platform.

    The cart enumerates as an FTDI FT232H (VID 0x0403, PID 0x6014) whose USB
    serial number starts with "SC64". Matching on that rather than on a device
    path keeps this working on Linux (/dev/ttyUSB*), Windows (COM*) and macOS
    (/dev/cu.usbserial-*) alike, and picks the right device when other FTDI
    adapters are plugged in.
    """
    candidates = []
    for port in list_ports.comports():
        serial_number = (port.serial_number or "")
        if port.vid == SC64_VID and port.pid == SC64_PID:
            if serial_number.startswith("SC64"):
                return port.device
            candidates.append(port.device)

    if candidates:
        # Right chip, unexpected serial -- most likely still the cart.
        return candidates[0]

    raise LinkError(
        "No SC64 found. Checked every serial port for an FTDI FT232H "
        f"(VID 0x{SC64_VID:04X}, PID 0x{SC64_PID:04X}) with an SC64 serial "
        "number.\n"
        "  - Is the cart connected with a USB-C *data* cable? Charge-only "
        "cables are the usual culprit.\n"
        "  - Is sc64deployer still running? It holds the same port."
    )


def expected_rtt_ms(size: int) -> float:
    """Model fitted to the echo sweep; used to size timeouts sensibly."""
    return LINK_OVERHEAD_MS + (size * 2) / LINK_BYTES_PER_MS


class LinkError(RuntimeError):
    """Protocol-level failure (desync, flush, truncated packet)."""


class ShortRead(LinkError):
    def __init__(self, got: int, want: int):
        super().__init__(f"short read: got {got} of {want} bytes")
        self.got = got
        self.want = want


class SC64Link:
    def __init__(self, port: str | None = None, timeout: float = 5.0):
        self.port = port or find_port()
        self.ser = serial.Serial(self.port, 115200, timeout=timeout)

    def close(self) -> None:
        self.ser.close()

    def __enter__(self) -> "SC64Link":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- framing -----------------------------------------------------------

    def reset(self) -> None:
        """DTR/DSR handshake from the docs -- resyncs framing."""
        deadline = time.time() + 3.0

        self.ser.dtr = True
        while not self.ser.dsr:
            if time.time() > deadline:
                raise LinkError("timeout waiting for DSR high during link reset")
            time.sleep(0.001)

        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()

        self.ser.dtr = False
        while self.ser.dsr:
            if time.time() > deadline:
                raise LinkError("timeout waiting for DSR low during link reset")
            time.sleep(0.001)

    def reopen(self) -> None:
        """Close and reopen the port, then resync.

        The macOS FTDI driver wedges mid-transfer on long reads: the stream stops
        on an exact FTDI packet boundary and never resumes, while the N64 carries
        on polling 0x1FFF0000 quite happily. A DTR/DSR reset does NOT clear it --
        that resyncs the SC64's framing, not the host's stuck read pipeline. Only
        a fresh file descriptor does, and it recovers without touching the console.
        """
        timeout = self.ser.timeout
        try:
            self.ser.close()
        except OSError:
            pass
        time.sleep(0.2)
        self.ser = serial.Serial(self.port, 115200, timeout=timeout)
        self.reset()

    def _read_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = self.ser.read(n - len(out))
            if not chunk:
                raise ShortRead(len(out), n)
            out += chunk
        return bytes(out)

    # -- data channel ------------------------------------------------------

    def send(self, payload: bytes, datatype: int = DATATYPE_RAWBINARY) -> None:
        """Push bytes down to the N64 via 'U' USB_WRITE (no response packet)."""
        self.ser.write(b"CMD" + b"U"
                       + struct.pack(">II", datatype, len(payload))
                       + payload)
        self.ser.flush()

    def recv(self, datatype: int = DATATYPE_RAWBINARY) -> bytes:
        """Wait for one PKT/U DATA packet of `datatype`; skip other traffic.

        Filtering on datatype matters: usb_initialize() on the N64 emits a
        DATATYPE_HEARTBEAT packet automatically, and libdragon's debug logging
        emits DATATYPE_TEXT. Neither is application data, and feeding them to a
        message decoder produces spurious framing errors.
        """
        while True:
            header = self._read_exact(8)
            ident, pid = header[0:3], header[3:4]
            length = struct.unpack(">I", header[4:8])[0]
            body = self._read_exact(length) if length else b""

            if ident == b"PKT" and pid == b"U":
                if not body or body[0] != datatype:
                    continue          # heartbeat, text log, or someone else's
                inner_len = int.from_bytes(body[1:4], "big")
                return body[4:4 + inner_len]
            if ident == b"PKT" and pid == b"G":
                raise LinkError(
                    "DATA_FLUSHED -- the N64 did not acknowledge within 1s. "
                    "Is the expected ROM actually running on the console?")
            # Button presses, IS-Viewer text, etc. are not ours; ignore.

    def set_timeout(self, seconds: float) -> None:
        self.ser.timeout = seconds
