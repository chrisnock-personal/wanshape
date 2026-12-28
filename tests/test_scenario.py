"""wanshape play (#58): scenario parsing, checks, ordering, timing and clean-up.

Time is faked: `sleep` only advances a fake clock, so no test waits in real time.
Written as unittest so the CI unit job (which does not install pytest) runs them.
"""

import contextlib
import io
import os
import re
import signal
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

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


def write(directory: Path, body: str) -> Path:
    path = directory / "s.toml"
    path.write_text(textwrap.dedent(body))
    return path


class ScenarioTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def file(self, body: str) -> Path:
        return write(self.tmp, body)


class ParsingTests(ScenarioTestCase):
    def test_load_reads_steps_and_times(self):
        sc = scenario.load(self.file(GOOD_FILE))
        self.assertEqual(sc.name, "bad call")
        self.assertEqual([(s.start, s.duration, s.profile) for s in sc.steps],
                         [(0, 120, "good"), (120, 30, "outage")])
        self.assertEqual(sc.total, 150)

    def test_name_defaults_to_the_file_name(self):
        body = GOOD_FILE.replace('name = "bad call"\n', "")
        self.assertEqual(scenario.load(self.file(body)).name, "s")

    def test_bad_files_are_refused_with_a_reason(self):
        cases = [
            ("", "needs at least one [[step]]"),
            ('[[step]]\nstart="0s"\nduration="0s"\nprofile="good"\n', "must be more than 0"),
            ('[[step]]\nstart="soon"\nduration="1m"\nprofile="good"\n', "is not a time"),
            ('[[step]]\nstart="0s"\nduration="1m"\n', "missing profile"),
            ('[[step]]\nstart="0s"\nduration="1m"\nprofile="good"\ncolour="red"\n',
             "unknown key colour"),
            ("this is = not toml [", "not valid TOML"),
        ]
        for body, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(
                    WanshapeError, re.escape(message)):
                scenario.load(self.file(body))

    def test_a_missing_file_is_refused(self):
        with self.assertRaisesRegex(WanshapeError, "no such scenario file"):
            scenario.load(self.tmp / "nope.toml")

    def test_unknown_profiles_and_overlaps_are_errors_gaps_are_notes(self):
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
        sc = scenario.load(self.file(body))
        errors, notes = scenario.problems(sc, {"good": 1, "lossy": 1})
        self.assertTrue(any("unknown profile 'typo'" in e for e in errors))
        self.assertTrue(any("step 2 starts at 1 min, before step 1 ends at 2 min" in e
                            for e in errors))
        self.assertEqual(notes, ["gap from 2 min to 5 min: no shaping"])

    def test_a_clean_file_has_no_errors(self):
        sc = scenario.load(self.file(GOOD_FILE))
        self.assertEqual(scenario.problems(sc, {"good": 1, "outage": 1}), ([], []))


class RunTests(ScenarioTestCase):
    def test_steps_run_in_start_order_with_the_right_waits_and_clear_at_the_end(self):
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()
        applied, cleared, log = [], [], []
        status = scenario.run(sc, apply=lambda p, s: applied.append((fake.now, p, s)),
                              clear=lambda: cleared.append(fake.now),
                              sleep=fake.sleep, clock=fake.clock, log=log.append)
        self.assertEqual(status, 0)
        self.assertEqual(applied, [(0.0, "good", 120), (120.0, "outage", 30)])
        self.assertEqual(cleared, [150.0])  # once, at the end, after the last step
        self.assertEqual(log[-1], "cleared")

    def test_a_gap_clears_the_shaping_before_the_next_step(self):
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
        sc = scenario.load(self.file(body))
        fake = FakeClock()
        events = []
        scenario.run(sc, apply=lambda p, s: events.append(("apply", p, fake.now)),
                     clear=lambda: events.append(("clear", None, fake.now)),
                     sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(events, [("apply", "good", 0.0), ("clear", None, 60.0),
                                  ("apply", "lossy", 180.0), ("clear", None, 240.0)])

    def test_a_failed_step_stops_the_run_and_still_clears(self):
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()
        calls = []

        def apply(profile, _seconds):
            calls.append(profile)
            if profile == "outage":
                raise WanshapeError("container went away")

        cleared = []
        status = scenario.run(sc, apply=apply, clear=lambda: cleared.append(fake.now),
                              sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(status, 1)
        self.assertEqual(calls, ["good", "outage"])
        self.assertEqual(cleared, [120.0])  # cleared once, when the failure ended the run

    def test_a_failed_first_step_does_not_clear_a_container_shaped_before_play(self):
        # Only what this run applied is cleared: shaping that was there before play stays.
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()
        cleared = []

        def refuse(_profile, _seconds):
            raise WanshapeError("already shaped")

        status = scenario.run(sc, apply=refuse, clear=lambda: cleared.append(fake.now),
                              sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(status, 1)
        self.assertEqual(cleared, [])

    def test_ctrl_c_mid_step_clears_and_returns_130(self):
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()

        def interrupted(_seconds):
            raise KeyboardInterrupt

        cleared = []
        status = scenario.run(sc, apply=lambda p, s: None, clear=lambda: cleared.append(True),
                              sleep=interrupted, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(status, 130)
        self.assertEqual(cleared, [True])

    def test_sigterm_mid_step_clears_and_returns_130(self):
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()

        def term(_seconds):
            os.kill(os.getpid(), signal.SIGTERM)

        cleared = []
        status = scenario.run(sc, apply=lambda p, s: None, clear=lambda: cleared.append(True),
                              sleep=term, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(status, 130)
        self.assertEqual(cleared, [True])

    def test_the_sigterm_handler_is_put_back_after_the_run(self):
        sc = scenario.load(self.file(GOOD_FILE))
        fake = FakeClock()
        before = signal.getsignal(signal.SIGTERM)
        scenario.run(sc, apply=lambda p, s: None, clear=lambda: None,
                     sleep=fake.sleep, clock=fake.clock, log=lambda _m: None)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)


class PlayTests(ScenarioTestCase):
    def test_play_dry_run_prints_the_timeline_and_changes_nothing(self):
        path = self.file(GOOD_FILE)
        out = io.StringIO()
        profiles = {"good": object(), "outage": object()}
        with mock.patch.object(cli, "load_profiles", lambda: profiles), \
                mock.patch.object(cli.scenario, "run",
                                  side_effect=AssertionError("must not run")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["play", str(path), "web", "--dry-run"]), 0)
        self.assertIn("bad call: 2 step(s), 2 min 30 s in all", out.getvalue())
        self.assertIn("step 2: 2 min to 2 min 30 s  outage", out.getvalue())

    def test_play_refuses_an_unknown_profile_before_touching_anything(self):
        path = self.file(GOOD_FILE)
        err = io.StringIO()
        with mock.patch.object(cli, "load_profiles", lambda: {"good": object()}), \
                mock.patch.object(cli.scenario, "run",
                                  side_effect=AssertionError("must not run")), \
                contextlib.redirect_stderr(err):
            self.assertNotEqual(cli.main(["play", str(path), "web"]), 0)
        self.assertIn("unknown profile 'outage'", err.getvalue())

    def test_play_gives_each_step_its_length_so_the_container_has_a_safety_timer(self):
        path = self.file(GOOD_FILE)
        applied = []

        def fake_run(sc, apply, clear, **_kwargs):
            apply("good", 120)
            apply("outage", 30)
            return 0

        def fake_apply(ns):
            applied.append((ns.profile, ns.duration))
            return 0

        profiles = {"good": object(), "outage": object()}
        with mock.patch.object(cli, "load_profiles", lambda: profiles), \
                mock.patch.object(cli.scenario, "run", side_effect=fake_run), \
                mock.patch.object(cli._Commands, "apply", side_effect=fake_apply), \
                mock.patch.object(cli._Commands, "clear", side_effect=lambda ns: 0), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["play", str(path), "web"]), 0)
        self.assertEqual(applied, [("good", "120s"), ("outage", "30s")])

    def test_play_clears_through_the_real_parser_with_backend_given(self):
        # Regression: play passed --backend to `clear`, which does not take it, so the
        # clean-up exited with an argument error. Only the parser is real here; the
        # ip/tc work under `clear` is mocked.
        path = self.file(GOOD_FILE)
        profiles = {"good": object(), "outage": object()}

        def fake_run(sc, apply, clear, **_kwargs):
            apply("good", 120)
            clear()
            return 0

        cleared = []

        def fake_clear(ns):
            cleared.append((ns.container, ns.runtime, ns.iface))
            return 0

        with mock.patch.object(cli, "load_profiles", lambda: profiles), \
                mock.patch.object(cli.scenario, "run", side_effect=fake_run), \
                mock.patch.object(cli._Commands, "apply", side_effect=lambda ns: 0), \
                mock.patch.object(cli._Commands, "clear", side_effect=fake_clear), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["play", str(path), "web", "--runtime", "podman",
                                       "--iface", "eth0", "--backend", "nsenter"]), 0)
        self.assertEqual(cleared, [(["web"], "podman", "eth0")])


if __name__ == "__main__":
    unittest.main()
