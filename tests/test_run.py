"""`wanshape run NAME [profile options] -- CMD`: apply, run CMD, always clear."""

import io
import signal
import sys
import unittest
from unittest import mock

from tests.fakes import FakeBackend
from tests.test_cli import target
from wanshape import cli
from wanshape.errors import ConflictError, WanshapeError
from wanshape.inspector import LiveState
from wanshape.target import Target

PY = sys.executable


def run_args(**overrides):
    values = dict(
        container=["test"], run_cmd=[PY, "-c", "pass"], profile=None, delay="10ms",
        jitter=None, loss=None, loss_model=None, rate=None, runtime=None, iface=None,
        direction="both", no_reorder=False, backend="nsenter", dry_run=False, force=False,
        duration=None, allow_partial=False, distribution=None, keep_going=False,
        persist=False,
    )
    values.update(overrides)
    import argparse
    return argparse.Namespace(**values)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.state = {}
        self.events = []
        self.clean = LiveState(root_kind="noqueue", root_handle="0:",
                               clsact=False, our_filter=False, ifb=False)
        self.patches = [
            mock.patch.object(cli, "resolve", return_value=target()),
            mock.patch.object(cli, "get_backend", return_value=self.backend),
            mock.patch.object(cli, "inspect_live", return_value=self.clean),
            mock.patch.object(cli, "load_state", side_effect=lambda: self.state),
            mock.patch.object(cli, "save_state", side_effect=lambda s: self.state.update(s)),
            mock.patch.object(cli, "make_entry", return_value={"profile": "inline"}),
            mock.patch.object(Target, "verify", return_value=None),
            mock.patch.object(cli, "netns_members", return_value=[]),
            mock.patch.object(cli._Commands, "clear",
                              side_effect=lambda ns: self.events.append("clear")),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch("sys.stderr", new_callable=io.StringIO),
        ]
        for patch in self.patches:
            patch.start()
        self.addCleanup(self.stop_patches)

    def stop_patches(self):
        for patch in reversed(self.patches):
            patch.stop()

    def test_command_runs_after_apply_and_clear_follows(self):
        def fake_exec(cmd, popen=None):
            self.events.append("run")
            self.assertTrue(any("netem" in c for c in self.backend.commands))
            self.assertEqual(cmd, [PY, "-c", "pass"])
            return 0

        with mock.patch.object(cli, "_exec_command", side_effect=fake_exec):
            self.assertEqual(cli._Commands.run(run_args()), 0)
        self.assertEqual(self.events, ["run", "clear"])

    def test_failing_command_status_is_passed_on_and_cleared(self):
        cmd = [PY, "-c", "import sys; sys.exit(3)"]
        self.assertEqual(cli._Commands.run(run_args(run_cmd=cmd)), 3)
        self.assertEqual(self.events, ["clear"])

    def test_clear_failure_wins_over_a_passing_command(self):
        with mock.patch.object(cli._Commands, "clear", side_effect=WanshapeError("boom")):
            self.assertEqual(cli._Commands.run(run_args()), cli.EXIT_ERROR)

    def test_apply_failure_means_no_command_and_no_clear(self):
        conflict = LiveState(root_kind="htb", root_handle="1:",
                             clsact=False, our_filter=False, ifb=False)
        with mock.patch.object(cli, "inspect_live", return_value=conflict), \
                mock.patch.object(cli, "_exec_command") as ran:
            with self.assertRaises(ConflictError):
                cli._Commands.run(run_args())
        ran.assert_not_called()
        self.assertEqual(self.events, [])

    def test_dry_run_changes_nothing_and_runs_nothing(self):
        with mock.patch.object(cli, "_exec_command") as ran:
            self.assertEqual(cli._Commands.run(run_args(dry_run=True)), 0)
        ran.assert_not_called()
        self.assertEqual(self.backend.commands, [])

    def test_missing_command_is_refused_before_any_change(self):
        with mock.patch.object(cli._Commands, "apply") as apply:
            with self.assertRaises(WanshapeError):
                cli._Commands.run(run_args(run_cmd=[]))
        apply.assert_not_called()

    def test_unknown_program_is_refused_before_any_change(self):
        with self.assertRaises(WanshapeError):
            cli._Commands.run(run_args(run_cmd=["no-such-program-wanshape"]))
        self.assertEqual(self.backend.commands, [])

    def test_persist_is_refused(self):
        with self.assertRaises(WanshapeError):
            cli._Commands.run(run_args(persist=True))

    def test_end_to_end_through_main(self):
        argv = ["run", "test", "--delay", "10ms", "--backend", "nsenter",
                "--", PY, "-c", "import sys; sys.exit(5)"]
        self.assertEqual(cli.main(argv), 5)
        self.assertEqual(self.events, ["clear"])


class ExecCommandTests(unittest.TestCase):
    def test_killed_command_gives_128_plus_signal(self):
        proc = mock.Mock()
        proc.wait.return_value = -signal.SIGTERM
        self.assertEqual(cli._exec_command(["x"], popen=lambda c: proc), 143)

    def test_ctrl_c_is_sent_once_and_the_command_status_is_kept(self):
        proc = mock.Mock()
        proc.wait.side_effect = [KeyboardInterrupt(), KeyboardInterrupt(), 0]
        self.assertEqual(cli._exec_command(["x"], popen=lambda c: proc), 0)
        proc.send_signal.assert_called_once_with(signal.SIGINT)

    def test_sigterm_handler_is_restored(self):
        before = signal.getsignal(signal.SIGTERM)
        proc = mock.Mock()
        proc.wait.return_value = 0
        cli._exec_command(["x"], popen=lambda c: proc)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)


class RunParserTests(unittest.TestCase):
    """`run` is a real subcommand: it is in --help, has its own -h, and refuses a missing `--`."""

    def test_help_lists_run(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), self.assertRaises(SystemExit) as stop:
            cli.main(["--help"])
        self.assertEqual(stop.exception.code, 0)
        self.assertRegex(out.getvalue(), r"\n\s+run\s+apply a profile, run a command, then clear")

    def test_run_help_shows_its_options_and_the_separator(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), self.assertRaises(SystemExit) as stop:
            cli.main(["run", "-h"])
        self.assertEqual(stop.exception.code, 0)
        text = out.getvalue()
        self.assertIn("--profile", text)
        self.assertIn("--backend", text)
        self.assertIn("-- pytest", text)

    def test_missing_separator_is_refused_before_any_change(self):
        err = io.StringIO()
        with mock.patch.object(cli, "load_profiles", lambda: {"3g": object()}), \
                mock.patch.object(cli._Commands, "apply",
                                  side_effect=AssertionError("must not apply")), \
                mock.patch.object(cli._Commands, "clear",
                                  side_effect=AssertionError("must not clear")), \
                mock.patch("sys.stderr", err):
            status = cli.main(["run", "web", "--profile", "3g"])
        self.assertNotEqual(status, 0)
        self.assertIn("give the command after `--`", err.getvalue())


class SplitRunTests(unittest.TestCase):
    def test_splits_options_from_the_command(self):
        head, command = cli._split_run(
            ["--sudo", "run", "c", "--profile", "3g", "--", "pytest", "-q"])
        self.assertEqual(head, ["--sudo", "run", "c", "--profile", "3g"])
        self.assertEqual(command, ["pytest", "-q"])

    def test_other_commands_are_not_split(self):
        self.assertIsNone(cli._split_run(["apply", "c", "--", "x"]))
        self.assertIsNone(cli._split_run(["apply", "c", "--profile", "3g"]))


if __name__ == "__main__":
    unittest.main()
