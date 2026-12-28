"""Build one direction of a profile from a packet capture of RTP (issue #60).

Reads a pcap or pcapng file, picks one RTP stream and works out, for the
direction you name:

  loss    = packets missing from the RTP sequence numbers
  bursts  = runs of missing packets, kept as netem's Gilbert-Elliott model
  jitter  = standard deviation of (arrival time - RTP timestamp), with any
            steady drift between the two clocks removed

A capture taken at one point cannot show the one-way delay, so it is given
by the user. Only the standard library is used.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import BinaryIO, Iterator

# A pause this long with packets missing across it may be the capture stopping
# rather than the network losing them, so it is counted only when asked.
GAP_SECONDS = 1.0
MIN_PACKETS = 10
# Payload types with a fixed clock (RFC 3551); G.722 (9) is 8000 on the wire.
_STATIC_CLOCKS = {0: 8000, 3: 8000, 4: 8000, 8: 8000, 9: 8000, 10: 44100, 11: 44100,
                  15: 8000, 18: 8000, 26: 90000, 31: 90000, 32: 90000, 34: 90000}
_CLOCKS = (8000, 16000, 32000, 44100, 48000, 90000)

StreamKey = tuple[str, int, str, int, int]  # source, port, destination, port, SSRC


class CaptureError(ValueError):
    pass


@dataclass
class Stream:
    key: StreamKey
    # (arrival time in seconds, extended sequence number, extended timestamp)
    packets: list[tuple[float, int, int]] = field(default_factory=list)
    payload_type: int = 0

    def add(self, at: float, seq: int, ts: int) -> None:
        if self.packets:
            _, last_seq, last_ts = self.packets[-1]
            seq = last_seq + ((seq - last_seq + 0x8000) & 0xFFFF) - 0x8000
            ts = last_ts + ((ts - last_ts + 0x80000000) & 0xFFFFFFFF) - 0x80000000
        self.packets.append((at, seq, ts))

    def describe(self) -> str:
        src, sport, dst, dport, ssrc = self.key
        return (f"{src}:{sport} -> {dst}:{dport} ssrc 0x{ssrc:08x} "
                f"({len(self.packets)} packets)")


def _read(fh: BinaryIO, size: int) -> bytes:
    data = fh.read(size)
    if len(data) != size:
        raise EOFError
    return data


def _pcap(fh: BinaryIO, magic: bytes) -> Iterator[tuple[float, int, bytes]]:
    order = "<" if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1") else ">"
    scale = 1e-9 if magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d") else 1e-6
    link = struct.unpack(order + "I", _read(fh, 20)[16:])[0] & 0xFFFF
    while True:
        sec, frac, length, _ = struct.unpack(order + "IIII", _read(fh, 16))
        yield sec + frac * scale, link, _read(fh, length)


def _pcapng(fh: BinaryIO) -> Iterator[tuple[float, int, bytes]]:
    order = "<"
    interfaces: list[tuple[int, float]] = []  # link type, seconds per tick
    kind = b"\x0a\x0d\x0d\x0a"
    while True:
        raw_length = _read(fh, 4)
        if kind == b"\x0a\x0d\x0d\x0a":  # section header: sets the byte order
            bom = _read(fh, 4)
            order = "<" if bom == b"\x4d\x3c\x2b\x1a" else ">"
            length = struct.unpack(order + "I", raw_length)[0]
            _read(fh, max(0, length - 12))
            interfaces = []
        else:
            length = struct.unpack(order + "I", raw_length)[0]
            if length < 12:
                raise CaptureError("damaged pcapng block")
            body = _read(fh, length - 8)[:-4]
            block = struct.unpack(order + "I", kind)[0]
            if block == 1 and len(body) >= 8:  # interface description
                link = struct.unpack(order + "H", body[:2])[0]
                interfaces.append((link, _resolution(body[8:], order)))
            elif block == 6 and len(body) >= 20:  # enhanced packet
                index, high, low, captured, _ = struct.unpack(order + "IIIII", body[:20])
                if index < len(interfaces):
                    link, tick = interfaces[index]
                    yield ((high << 32) | low) * tick, link, body[20:20 + captured]
        kind = _read(fh, 4)


def _resolution(options: bytes, order: str) -> float:
    """Seconds per timestamp tick, from the if_tsresol option (default 1 us)."""
    while len(options) >= 4:
        code, length = struct.unpack(order + "HH", options[:4])
        if code == 0:
            break
        if code == 9 and length >= 1:
            value = options[4]
            return 2.0 ** -(value & 0x7F) if value & 0x80 else 10.0 ** -value
        options = options[4 + (length + 3) // 4 * 4:]
    return 1e-6


def packets(fh: BinaryIO) -> Iterator[tuple[float, int, bytes]]:
    """(time, link type, frame) for each packet; a cut-off last one is ignored."""
    magic = fh.read(4)
    if magic == b"\x0a\x0d\x0d\x0a":
        reader = _pcapng(fh)
    elif magic in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4",
                   b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        reader = _pcap(fh, magic)
    else:
        raise CaptureError("not a pcap or pcapng file")
    try:
        yield from reader
    except EOFError:
        return


def _ip_packet(link: int, frame: bytes) -> bytes | None:
    if link == 1:  # Ethernet, with any VLAN tags
        offset = 12
        while frame[offset:offset + 2] in (b"\x81\x00", b"\x88\xa8"):
            offset += 4
        ethertype, start = frame[offset:offset + 2], offset + 2
    elif link == 113:  # Linux cooked ("-i any")
        ethertype, start = frame[14:16], 16
    elif link == 276:  # Linux cooked v2
        ethertype, start = frame[0:2], 20
    elif link in (101, 228, 229):  # raw IP
        return frame
    elif link == 0:  # BSD loopback
        return frame[4:]
    else:
        raise CaptureError(f"unsupported capture link type {link}")
    return frame[start:] if ethertype in (b"\x08\x00", b"\x86\xdd") else None


def _udp(link: int, frame: bytes) -> tuple[str, int, str, int, bytes] | None:
    ip = _ip_packet(link, frame)
    if not ip:
        return None
    version = ip[0] >> 4
    if version == 4 and len(ip) >= 20:
        header = (ip[0] & 0x0F) * 4
        fragment = struct.unpack("!H", ip[6:8])[0] & 0x3FFF
        if ip[9] != 17 or fragment:
            return None
        src, dst, udp = ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20])), ip[header:]
    elif version == 6 and len(ip) >= 40:
        if ip[6] != 17:
            return None
        src, dst = (":".join(f"{h:x}" for h in struct.unpack("!8H", part))
                    for part in (ip[8:24], ip[24:40]))
        src, dst, udp = f"[{src}]", f"[{dst}]", ip[40:]
    else:
        return None
    if len(udp) < 8:
        return None
    sport, dport = struct.unpack("!HH", udp[:4])
    return src, sport, dst, dport, udp[8:]


def rtp_streams(fh: BinaryIO) -> list[Stream]:
    """The RTP streams in a capture, the longest first."""
    streams: dict[StreamKey, Stream] = {}
    for at, link, frame in packets(fh):
        found = _udp(link, frame)
        if not found:
            continue
        src, sport, dst, dport, data = found
        # RTP version 2, and not RTCP (packet types 200-204).
        if len(data) < 12 or data[0] >> 6 != 2 or 72 <= data[1] & 0x7F <= 76:
            continue
        seq, ts, ssrc = struct.unpack("!HII", data[2:12])
        key = (src, sport, dst, dport, ssrc)
        stream = streams.get(key)
        if stream is None:
            stream = streams[key] = Stream(key, payload_type=data[1] & 0x7F)
        stream.add(at, seq, ts)
    found_streams = [s for s in streams.values() if len(s.packets) >= MIN_PACKETS]
    return sorted(found_streams, key=lambda s: len(s.packets), reverse=True)


def clock_rate(stream: Stream) -> int:
    if stream.payload_type in _STATIC_CLOCKS:
        return _STATIC_CLOCKS[stream.payload_type]
    first, last = stream.packets[0], stream.packets[-1]
    if last[0] - first[0] < 1:
        raise CaptureError("the stream is too short to work out its clock rate; "
                           "give --clock-rate")
    measured = (last[2] - first[2]) / (last[0] - first[0])
    nearest = min(_CLOCKS, key=lambda rate: abs(rate - measured))
    if abs(nearest - measured) > nearest * 0.04:
        raise CaptureError(f"cannot tell the clock rate of payload type "
                           f"{stream.payload_type}; give --clock-rate")
    return nearest


@dataclass
class CaptureStats:
    received: int
    expected: int
    lost: int          # counted as loss
    bursts: int        # runs of counted losses
    jitter_ms: float
    gap_lengths: list[float]  # seconds, pauses with packets missing
    gaps_counted: bool = False

    @property
    def loss(self) -> float:
        total = self.received + self.lost
        return self.lost / total if total else 0.0

    @property
    def bursty(self) -> bool:
        return self.bursts > 0 and self.lost / self.bursts >= 2


def _jitter_ms(samples: list[tuple[float, float]]) -> float:
    """Spread of transit time around a straight line (clock drift removed)."""
    n = len(samples)
    mean_x = sum(x for x, _ in samples) / n
    mean_y = sum(y for _, y in samples) / n
    var_x = sum((x - mean_x) ** 2 for x, _ in samples)
    slope = (sum((x - mean_x) * (y - mean_y) for x, y in samples) / var_x) if var_x else 0.0
    squares = sum((y - mean_y - slope * (x - mean_x)) ** 2 for x, y in samples)
    return math.sqrt(squares / n) * 1000


def measure(stream: Stream, rate: int, count_gaps: bool = False) -> CaptureStats:
    first: dict[int, tuple[float, int]] = {}
    for at, seq, ts in stream.packets:
        first.setdefault(seq, (at, ts))  # duplicates count once
    ordered = sorted(first)
    lost = bursts = 0
    gaps: list[float] = []
    for before, after in zip(ordered, ordered[1:], strict=False):
        missing = after - before - 1
        if not missing:
            continue
        pause = first[after][0] - first[before][0]
        if pause >= GAP_SECONDS:
            gaps.append(pause)
            if not count_gaps:
                continue
        lost += missing
        bursts += 1
    start_at, start_ts = first[ordered[0]]
    transit = [(at - start_at, (at - start_at) - (ts - start_ts) / rate)
               for at, ts in first.values()]
    return CaptureStats(received=len(first), expected=ordered[-1] - ordered[0] + 1,
                        lost=lost, bursts=bursts, jitter_ms=_jitter_ms(transit),
                        gap_lengths=gaps, gaps_counted=count_gaps)


def to_profile(stats: CaptureStats, name: str, direction: str,
               delay_ms: float) -> tuple[str, list[str]]:
    """Return (TOML text, warnings): a profile that shapes one direction."""
    warnings = []
    lines = [f'delay = "{delay_ms:.2f}ms"']
    jitter = round(stats.jitter_ms, 2)
    if jitter:
        lines.append(f'jitter = "{jitter:.2f}ms"')
        if jitter <= delay_ms:
            lines.append('distribution = "normal"')
        else:
            warnings.append(f"jitter ({jitter:.2f}ms) is larger than the delay, so netem "
                            "cuts off the early half; give a larger --delay if you can")
    if stats.bursty:
        # netem's Gilbert-Elliott model: P enters a burst, R leaves it.
        p = stats.bursts / stats.received
        r = stats.bursts / stats.lost
        lines.append(f'loss_model = "gemodel {p * 100:.2f}% {r * 100:.2f}% 100% 0%"')
    else:
        lines.append(f'loss = "{stats.loss * 100:.2f}%"')
    toml = (f'[profiles.{name}]\n'
            f'description = "Measured from a capture: {stats.received} RTP packets, '
            f'{stats.loss * 100:.2f}% lost"\n'
            f'reorder_on_jitter = false\n\n'
            f'[profiles.{name}.{direction}]\n' + "\n".join(lines) + "\n")
    if stats.gap_lengths:
        count = len(stats.gap_lengths)
        note = ("counted as loss (--count-gaps)" if stats.gaps_counted
                else "they are counted as loss only with --count-gaps")
        warnings.append(f"{count} gap{'s' if count > 1 else ''} of up to "
                        f"{max(stats.gap_lengths):.1f} s with no packets; {note}")
    other = "down" if direction == "up" else "up"
    warnings.append(f"only '{direction}' is shaped; '{other}' is not measured by this capture")
    return toml, warnings
