"""Measure the path to a UDP echo responder and compare it with what a profile asks for (#59).

The probe sends numbered datagrams at a fixed rate and times each reply, so the figures are
round trip: the asked round trip is the sum of both directions' delays, and the asked loss is
the combined loss of both directions. A profile's loss_model has no single asked percentage,
so its loss is reported but not compared.

No root is needed. Run `wanshape echo` on the far side, then `wanshape measure HOST:PORT`.
"""

from __future__ import annotations

import math
import select
import socket
import statistics
import time
from dataclasses import dataclass

from .profiles import Profile, _to_ms

DELAY_TOLERANCE_MS = 5.0
# Losses are sampled: a path set to 1 % loss measured over 500 datagrams can read a little higher.
# The allowed margin is this many standard errors of the sampled loss rate.
LOSS_MARGIN_SIGMAS = 3.0


def _percent(value: str | None) -> float | None:
    if not value:
        return None
    return float(value.rstrip("%"))


@dataclass
class Asked:
    delay_ms: float
    loss_pct: float | None          # None when the profile uses a loss_model


def asked(profile: Profile) -> Asked:
    """The round trip a profile asks for: both directions' delays added, losses combined."""
    delay = sum(_to_ms(d.delay) for d in (profile.up, profile.down) if d.delay)
    if profile.up.loss_model or profile.down.loss_model:
        return Asked(delay, None)
    keep = 1.0
    for d in (profile.up, profile.down):
        keep *= 1 - (_percent(d.loss) or 0.0) / 100
    return Asked(delay, round((1 - keep) * 100, 3))


@dataclass
class Measured:
    sent: int
    median_ms: float | None
    p95_ms: float | None
    loss_pct: float


def summarize(sent: int, rtts_ms: list[float]) -> Measured:
    if not sent:
        return Measured(0, None, None, 0.0)
    loss = round(100 * (sent - len(rtts_ms)) / sent, 3)
    if not rtts_ms:
        return Measured(sent, None, None, loss)
    ordered = sorted(rtts_ms)
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    return Measured(sent, round(statistics.median(ordered), 2), round(p95, 2), loss)


def probe(host: str, port: int, count: int = 500, interval_s: float = 0.02,
          settle_s: float = 1.0) -> Measured:
    """Send `count` numbered datagrams to host:port and time the replies that come back."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", 0))
    sock.setblocking(False)
    sent_at: dict[int, float] = {}
    rtts: list[float] = []

    def drain(until: float) -> None:
        while True:
            left = until - time.monotonic()
            if left <= 0:
                return
            ready, _, _ = select.select([sock], [], [], left)
            if not ready:
                return
            try:
                data, _ = sock.recvfrom(64)
            except BlockingIOError:
                continue
            try:
                seq = int(data)
            except ValueError:
                continue
            if seq in sent_at:
                rtts.append((time.monotonic() - sent_at.pop(seq)) * 1000)

    start = time.monotonic()
    try:
        for i in range(count):
            drain(start + i * interval_s)
            sock.sendto(str(i).encode(), (host, port))
            sent_at[i] = time.monotonic()
        drain(time.monotonic() + settle_s)
    finally:
        sock.close()
    return summarize(count, rtts)


def echo(bind: str, port: int, stop=None) -> None:
    """Reflect every datagram back to its sender until `stop()` returns True (or Ctrl+C)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((bind, port))
    sock.settimeout(0.2)
    try:
        while not (stop and stop()):
            try:
                data, addr = sock.recvfrom(2000)
            except socket.timeout:
                continue
            sock.sendto(data, addr)
    finally:
        sock.close()


def verdict_delay(asked_ms: float, measured_ms: float | None) -> str:
    if measured_ms is None:
        return "No reply to time"
    off = measured_ms - asked_ms
    if abs(off) <= DELAY_TOLERANCE_MS:
        return f"Within {DELAY_TOLERANCE_MS:g} ms"
    return f"{abs(off):.0f} ms {'over' if off > 0 else 'under'} the asked delay"


def loss_margin_pct(asked_pct: float, sent: int) -> float:
    """Sampling noise allowed on a measured loss, in percentage points, for `sent` datagrams."""
    p = asked_pct / 100
    if p <= 0 or p >= 1 or sent <= 0:
        return 0.0
    return LOSS_MARGIN_SIGMAS * 100 * math.sqrt(p * (1 - p) / sent)


def verdict_loss(asked_pct: float | None, measured_pct: float, sent: int | None = None) -> str:
    if asked_pct is None:
        return f"Loss {measured_pct:g} % (loss model, not compared)"
    margin = loss_margin_pct(asked_pct, sent) if sent else 0.0
    if measured_pct > asked_pct + margin:
        return f"Loss {measured_pct:g} % over the {asked_pct:g} % limit"
    return f"Loss {measured_pct:g} % within the {asked_pct:g} % limit"


def report(profile: Profile, m: Measured) -> list[str]:
    a = asked(profile)
    loss_ask = "model" if a.loss_pct is None else f"{a.loss_pct:g} %"
    verdict = "; ".join([verdict_delay(a.delay_ms, m.median_ms),
                         verdict_loss(a.loss_pct, m.loss_pct, m.sent)])
    measured = "no reply" if m.median_ms is None else f"{m.median_ms:g} ms"
    return [profile.name, f"{a.delay_ms:g} ms", loss_ask, measured, f"{m.loss_pct:g} %", verdict]


def table(rows: list[list[str]]) -> str:
    header = ["step", "asked delay", "asked loss", "measured delay", "measured loss", "verdict"]
    grid = [header] + rows
    widths = [max(len(r[i]) for r in grid) for i in range(len(header))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)).rstrip() for r in grid]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)
