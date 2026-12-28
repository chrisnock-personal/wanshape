"""Build a profile from ping output (issue #60, first slice).

Reads the text of one `ping` run (Linux iputils format) and works out one
direction of a profile from it:

  delay   = median round-trip time / 2
  jitter  = standard deviation of round-trip times / 2
  loss    = round-trip loss turned into one-way loss, 1 - sqrt(1 - p)

Halving assumes the two directions behave alike. The result is printed as
TOML for review; nothing is shaped by this step.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field

_REPLY = re.compile(r"icmp_seq=(\d+)\b.*?\btime=([\d.]+)\s*ms")
_SENT = re.compile(r"(\d+) packets transmitted")
MIN_SAMPLES = 30


@dataclass
class PingStats:
    rtts_ms: list[float] = field(default_factory=list)
    sent: int | None = None
    seqs: set[int] = field(default_factory=set)

    @property
    def received(self) -> int:
        return len(self.rtts_ms)

    def round_trip_loss(self) -> float:
        sent = self.sent if self.sent else (max(self.seqs) if self.seqs else 0)
        if sent <= 0:
            return 0.0
        return max(0.0, min(1.0, (sent - self.received) / sent))


def parse(text: str) -> PingStats:
    stats = PingStats()
    seen: set[int] = set()
    for line in text.splitlines():
        m = _REPLY.search(line)
        if m:
            seq = int(m.group(1))
            if seq in seen:  # DUP! replies count once
                continue
            seen.add(seq)
            stats.seqs.add(seq)
            stats.rtts_ms.append(float(m.group(2)))
            continue
        s = _SENT.search(line)
        if s:
            stats.sent = int(s.group(1))
    if not stats.rtts_ms:
        raise ValueError("no ping replies with a time= value found")
    return stats


def _ms(value: float) -> str:
    return f"{value:.2f}ms"


def to_profile(stats: PingStats, name: str) -> tuple[str, list[str]]:
    """Return (TOML text, warnings) for a profile called `name`."""
    rtts = stats.rtts_ms
    delay = statistics.median(rtts) / 2
    jitter = (statistics.pstdev(rtts) if len(rtts) > 1 else 0.0) / 2
    p_rt = stats.round_trip_loss()
    p_one = 1 - math.sqrt(1 - p_rt)
    loss = f"{p_one * 100:.2f}%"
    direction = (f'delay = "{_ms(delay)}"\n'
                 f'jitter = "{_ms(jitter)}"\n'
                 f'distribution = "normal"\n'
                 f'loss = "{loss}"\n')
    toml = (f'[profiles.{name}]\n'
            f'description = "Measured with ping: {stats.received} replies, '
            f'round trip {p_rt * 100:.2f}% lost"\n'
            f'reorder_on_jitter = false\n\n'
            f'[profiles.{name}.up]\n{direction}\n'
            f'[profiles.{name}.down]\n{direction}')
    warnings = []
    if stats.received < MIN_SAMPLES:
        warnings.append(f"only {stats.received} replies; {MIN_SAMPLES}+ give a steadier profile")
    warnings.append("halved from round trip: assumes both directions behave alike")
    return toml, warnings
