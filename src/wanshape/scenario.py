"""Scenario timelines (#58): a TOML list of steps, each applying a named profile for a while.

File format:

    name = "call drops on a bad link"        # optional

    [[step]]
    start = "0s"        # from the start of the run
    duration = "2m"
    profile = "good"

    [[step]]
    start = "2m"
    duration = "30s"
    profile = "outage"

Steps may not overlap. A gap between steps leaves the container unshaped for that time.
"""

from __future__ import annotations

import contextlib
import re
import signal
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import WanshapeError

_TIME = re.compile(r"^(\d+(?:\.\d+)?)(s|m|h)?$")
_UNITS = {"s": 1, "m": 60, "h": 3600}


@dataclass(frozen=True)
class Step:
    number: int          # 1-based, as written in the file
    start: int           # seconds from the start of the run
    duration: int        # seconds
    profile: str

    @property
    def end(self) -> int:
        return self.start + self.duration


@dataclass(frozen=True)
class Scenario:
    name: str
    steps: list[Step]

    @property
    def total(self) -> int:
        return max((s.end for s in self.steps), default=0)


def _seconds(text: object, label: str, *, allow_zero: bool) -> int:
    if isinstance(text, bool) or not isinstance(text, (str, int, float)):
        raise WanshapeError(f"{label}: use a time such as 0s, 90s, 5m or 1h")
    match = _TIME.match(str(text).strip())
    if not match:
        raise WanshapeError(f"{label}: {text!r} is not a time (use 0s, 90s, 5m or 1h)")
    value = round(float(match.group(1)) * _UNITS[match.group(2) or "s"])
    if value < 0 or (value == 0 and not allow_zero):
        raise WanshapeError(f"{label}: must be more than 0")
    return int(value)


def load(path: str | Path) -> Scenario:
    """Read and parse a scenario file. Profile names are checked later, in `problems`."""
    path = Path(path)
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise WanshapeError(f"no such scenario file: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise WanshapeError(f"{path}: not valid TOML: {exc}") from None
    raw_steps = data.get("step")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise WanshapeError(f"{path}: needs at least one [[step]] table")
    steps = []
    for number, raw in enumerate(raw_steps, 1):
        label = f"step {number}"
        if not isinstance(raw, dict):
            raise WanshapeError(f"{label}: must be a [[step]] table")
        unknown = set(raw) - {"start", "duration", "profile"}
        if unknown:
            raise WanshapeError(f"{label}: unknown key {', '.join(sorted(unknown))}")
        for key in ("start", "duration", "profile"):
            if key not in raw:
                raise WanshapeError(f"{label}: missing {key}")
        profile = raw["profile"]
        if not isinstance(profile, str) or not profile:
            raise WanshapeError(f"{label}: profile must be a profile name")
        steps.append(Step(
            number=number,
            start=_seconds(raw["start"], f"{label} start", allow_zero=True),
            duration=_seconds(raw["duration"], f"{label} duration", allow_zero=False),
            profile=profile,
        ))
    name = data.get("name", path.stem)
    if not isinstance(name, str):
        raise WanshapeError(f"{path}: name must be text")
    return Scenario(name=name, steps=steps)


def _fmt(seconds: int) -> str:
    h, rest = divmod(int(seconds), 3600)
    m, sec = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((h, "h"), (m, "min"), (sec, "s")) if n]
    return " ".join(parts) or "0 s"


def problems(scenario: Scenario, profiles: dict) -> tuple[list[str], list[str]]:
    """Return (errors, notes) for the whole file. Any error stops the run before it starts."""
    errors, notes = [], []
    for step in scenario.steps:
        if step.profile not in profiles:
            errors.append(f"step {step.number}: unknown profile {step.profile!r}")
    ordered = sorted(scenario.steps, key=lambda s: (s.start, s.number))
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if cur.start < prev.end:
            errors.append(f"step {cur.number} starts at {_fmt(cur.start)}, before step "
                          f"{prev.number} ends at {_fmt(prev.end)}: the steps overlap")
        elif cur.start > prev.end:
            notes.append(f"gap from {_fmt(prev.end)} to {_fmt(cur.start)}: no shaping")
    return errors, notes


def plan_lines(scenario: Scenario) -> list[str]:
    lines = [f"scenario {scenario.name}: {len(scenario.steps)} step(s), "
             f"{_fmt(scenario.total)} in all"]
    for step in sorted(scenario.steps, key=lambda s: (s.start, s.number)):
        lines.append(f"  step {step.number}: {_fmt(step.start)} to {_fmt(step.end)}  "
                     f"{step.profile}")
    return lines


@contextlib.contextmanager
def _term_as_interrupt():
    """SIGTERM (a `kill`, a stopping service, a CI job) ends the run like Ctrl+C: it clears."""
    def stop(_signum, _frame):
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, stop)
    except ValueError:                        # not the main thread: nothing to hook
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run(scenario: Scenario, apply: Callable[[str, int], None], clear: Callable[[], None],
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = print) -> int:
    """Walk the steps in order. `apply(profile, seconds)` is given each step's length, so the
    container also has a safety timer that clears it if this process is killed hard.

    Only what this run applied is cleared: a container shaped before the run is left alone.
    Returns 0 when every step ran, 1 when a step failed (the rest are skipped), 130 on Ctrl+C
    or SIGTERM.
    """
    base = clock()
    ordered = sorted(scenario.steps, key=lambda s: (s.start, s.number))
    status = 0
    shaped = False
    try:
        with _term_as_interrupt():
            for step in ordered:
                wait = base + step.start - clock()
                if wait > 0:
                    sleep(wait)
                log(f"step {step.number}: {_fmt(step.start)}: {step.profile} "
                    f"for {_fmt(step.duration)}")
                try:
                    apply(step.profile, step.duration)
                except Exception as exc:      # a failed step stops the run; nothing of it is left
                    log(f"step {step.number} failed: {exc}")
                    return 1
                shaped = True
                sleep(max(0.0, base + step.end - clock()))
                if step is not ordered[-1]:
                    nxt = ordered[ordered.index(step) + 1]
                    if nxt.start > step.end:
                        clear()
                        shaped = False
                        log(f"step {step.number} ended: unshaped until step {nxt.number}")
    except KeyboardInterrupt:
        log("interrupted")
        status = 130
    finally:
        if shaped:
            clear()
            log("cleared")
    return status
