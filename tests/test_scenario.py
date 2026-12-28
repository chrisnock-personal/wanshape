"""wanshape play (#58): scenario parsing, checks, ordering, timing and clean-up.

Time is faked: `sleep` only advances a fake clock, so no test waits in real time.
"""

import re
import textwrap

import pytest

from wanshape import cli, scenario
from wanshape.errors import WanshapeError


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def write(tmp_path, body):
    path = tmp_path / "s.toml"
    path.write_text(textwrap.dedent(body))
    return path


GOOD_FILE = """
name = "bad call"
[[step]]
start = "0s"
duration = "2m"
profile = "good"

[[step]]
start = "2m"
duration = "30s"
profile = "outage"
"""


def test_load_reads_steps_and_times(tmp_path):
    sc = scenario.load(write(tmp_path, GOOD_FILE))
    assert sc.name == "bad call"
    assert [(s.start, s.duration, s.profile) for s in sc.steps] == [(0, 120, "good"), (120, 30, "outage")]
    assert sc.total == 150


def test_name_defaults_to_the_file_name(tmp_path):
    body = GOOD_FILE.replace('name = "bad call"\n', "")
    assert scenario.load(write(tmp_path, body)).name == "s"


@pytest.mark.parametrize("body, message", [
    ("", "needs at least one [[step]]"),
    ('[[step]]\nstart="0s"\nduration="0s"\nprofile="good"\n', "must be more than 0"),
    ('[[step]]\nstart="soon"\nduration="1m"\nprofile="good"\n', "is not a time"),
    ('[[step]]\nstart="0s"\nduration="1m"\n', "missing profile"),
    ('[[step]]\nstart="0s"\nduration="1m"\nprofile="good"\ncolour="red"\n', "unknown key colour"),
    ("this is = not toml [", "not valid TOML"),
])
def test_bad_files_are_refused_with_a_reason(tmp_path, body, message):
    with pytest.raises(WanshapeError, match=re.escape(message)):
        scenario.load(write(tmp_path, body))


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(WanshapeError, match="no such scenario file"):
        scenario.load(tmp_path / "nope.toml")


def test_unknown_profiles_and_overlaps_are_errors_gaps_are_notes(tmp_path):
    body = """
    [[step]]
    start = "0s"
    duration = "2m"
    profile = "good"

    [[step]]
    start = "1m"
    duration = "1m"
    profile = "lossy"

    [[step]]
    start = "5m"
    duration = "1m"
    profile = "typo"
    """
    sc = scenario.load(write(tmp_path, body))
    errors, notes = scenario.problems(sc, {"good": 1, "lossy": 1})
    assert any("unknown profile 'typo'" in e for e in errors)
    assert any("step 2 starts at 1 min, before step 1 ends at 2 min" in e for e in errors)
    assert notes == ["gap from 2 min to 5 min: no shaping"]


def test_a_clean_file_has_no_errors(tmp_path):
    sc = scenario.load(write(tmp_path, GOOD_FILE))
    assert scenario.problems(sc, {"good": 1, "outage": 1}) == ([], [])


def test_steps_run_in_start_order_with_the_right_waits_and_clear_at_the_end(tmp_path):
    sc = scenario.load(write(tmp_path, GOOD_FILE))
    fake = FakeClock()
    applied, cleared, log = [], [], []
    status = scenario.run(sc, apply=lambda p: applied.append((fake.now, p)),
                          clear=lambda: cleared.append(fake.now),
                          sleep=fake.sleep, clock=fake.clock, log=log.append)
    assert status == 0
    assert applied == [(0.0, "good"), (120.0, "outage")]
    assert cleared == [150.0]            # once, at the end, after the last step
    assert log[-1] == "cleared"


def test_a_gap_clears_the_shaping_before_the_next_step(tmp_path):
    body = """
    [[step]]
    start = "0s"
    duration = "1m"
    profile = "good"

    [[step]]
    start = "3m"
    duration = "1m"
    profile = "lossy"
    """
    sc = scenario.load(write(tmp_path, body))
    fake = FakeClock()
    events = []
    scenario.run(sc, apply=lambda p: events.append(("apply", p, fake.now)),
                 clear=lambda: events.append(("clear", None, fake.now)),
                 sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
    assert events == [("apply", "good", 0.0), ("clear", None, 60.0),
                      ("apply", "lossy", 180.0), ("clear", None, 240.0)]


def test_a_failed_step_stops_the_run_and_still_clears(tmp_path):
    sc = scenario.load(write(tmp_path, GOOD_FILE))
    fake = FakeClock()
    calls = []

    def apply(profile):
        calls.append(profile)
        if profile == "outage":
            raise WanshapeError("container went away")

    cleared = []
    status = scenario.run(sc, apply=apply, clear=lambda: cleared.append(fake.now),
                          sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
    assert status == 1
    assert calls == ["good", "outage"]
    assert cleared == [120.0]            # cleared once, when the failure ended the run


def test_ctrl_c_mid_step_clears_and_returns_130(tmp_path):
    sc = scenario.load(write(tmp_path, GOOD_FILE))
    fake = FakeClock()

    def interrupted(seconds):
        raise KeyboardInterrupt

    cleared = []
    status = scenario.run(sc, apply=lambda p: None, clear=lambda: cleared.append(True),
                          sleep=interrupted, clock=fake.clock, log=lambda _m: None)
    assert status == 130
    assert cleared == [True]


def test_play_dry_run_prints_the_timeline_and_changes_nothing(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, GOOD_FILE)
    monkeypatch.setattr(cli, "load_profiles", lambda: {"good": object(), "outage": object()})
    monkeypatch.setattr(cli.scenario, "run", lambda *a, **k: pytest.fail("must not run"))
    assert cli.main(["play", str(path), "web", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "bad call: 2 step(s), 2 min 30 s in all" in out
    assert "step 2: 2 min to 2 min 30 s  outage" in out


def test_play_refuses_an_unknown_profile_before_touching_anything(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, GOOD_FILE)
    monkeypatch.setattr(cli, "load_profiles", lambda: {"good": object()})
    monkeypatch.setattr(cli.scenario, "run", lambda *a, **k: pytest.fail("must not run"))
    assert cli.main(["play", str(path), "web"]) != 0
    assert "unknown profile 'outage'" in capsys.readouterr().err
