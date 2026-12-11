"""#44: three small fixes from the adversarial review."""

import contextlib
import fcntl
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanshape import cli, host, privilege
from wanshape.errors import PrerequisiteError, WanshapeError
from wanshape.profiles import Direction, ProfileError, _profile_from, load_profiles

FAKE_SUDO = '#!/bin/sh\n[ "$1" = "--" ] && shift\nexec "$@"\n'


class SudoLockTests(unittest.TestCase):
    """A --sudo run takes the root lock through `sudo flock`, like a root run takes it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        bindir = Path(tmp.name) / "bin"
        bindir.mkdir()
        (bindir / "sudo").write_text(FAKE_SUDO)      # runs the command as us
        os.chmod(bindir / "sudo", 0o755)
        self.dir = Path(tmp.name) / "run-wanshape"
        real_lstat = os.lstat

        def lstat(path):                             # the fake "root" owns the lock dir
            st = real_lstat(path)
            return mock.Mock(st_mode=st.st_mode, st_uid=0)
        for patch in (mock.patch.object(host, "LOCK_DIR", self.dir),
                      mock.patch.dict(os.environ, {"PATH": f"{bindir}:{os.environ['PATH']}"}),
                      mock.patch("os.geteuid", return_value=1000),
                      mock.patch.object(host.os, "lstat", side_effect=lstat)):
            patch.start()
            self.addCleanup(patch.stop)
        privilege.enable(True)
        self.addCleanup(privilege.enable, False)

    def held(self) -> bool:
        fd = os.open(self.dir / "lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def test_the_lock_is_held_for_the_run_and_released_after(self):
        with host.host_lock():
            self.assertTrue(self.held())
        self.assertFalse(self.held())
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)

    def test_a_held_lock_times_out(self):
        self.dir.mkdir(mode=0o700)
        fd = os.open(self.dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)                # another run holds it
        with self.assertRaisesRegex(WanshapeError, "held the lock"):
            with host.host_lock(timeout=0.3):
                pass

    def test_a_lock_dir_others_can_write_is_refused(self):
        self.dir.mkdir()
        os.chmod(self.dir, 0o777)
        with self.assertRaisesRegex(WanshapeError, "root-owned"):
            with host.host_lock():
                pass

    def test_without_sudo_or_root_no_lock_is_taken(self):
        privilege.enable(False)
        with host.host_lock():
            pass
        self.assertFalse(self.dir.exists())

    def test_a_missing_flock_is_a_prerequisite_error(self):
        with mock.patch.object(host.subprocess, "Popen", side_effect=FileNotFoundError("flock")):
            with self.assertRaises(PrerequisiteError):
                with host.host_lock():
                    pass


class RawNetemQuoteTests(unittest.TestCase):
    def test_an_unbalanced_quote_is_a_profile_error(self):
        with self.assertRaisesRegex(ProfileError, "No closing quotation"):
            Direction(delay="10ms", raw="ecn 'x").validate("inline.up")

    def test_a_balanced_quote_still_works(self):
        direction = Direction(delay="10ms", raw="ecn 'x'")
        direction.validate("inline.up")
        self.assertEqual(direction.netem_args()[-2:], ["ecn", "x"])

    def test_the_cli_reports_it_without_a_traceback(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["apply-host", "lbl", "--ports", "5060", "--delay", "10ms",
                             "--raw-netem", "ecn 'x", "--dry-run"])
        self.assertNotEqual(code, 0)
        self.assertIn("No closing quotation", err.getvalue())


class BooleanSettingTests(unittest.TestCase):
    def test_a_quoted_false_is_refused(self):
        with self.assertRaisesRegex(ProfileError, "true or false"):
            _profile_from("mine", {"reorder_on_jitter": "false"})

    def test_real_booleans_and_the_default_still_work(self):
        self.assertFalse(_profile_from("a", {"reorder_on_jitter": False}).reorder_on_jitter)
        self.assertTrue(_profile_from("b", {"reorder_on_jitter": True}).reorder_on_jitter)
        self.assertTrue(_profile_from("c", {}).reorder_on_jitter)

    def test_a_user_profile_with_a_quoted_boolean_is_skipped(self):
        with tempfile.TemporaryDirectory() as config:
            (Path(config) / "wanshape").mkdir()
            (Path(config) / "wanshape" / "profiles.toml").write_text(
                '[profiles.mine]\nreorder_on_jitter = "false"\n[profiles.mine.up]\n'
                'delay = "10ms"\n')
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": config}), \
                    contextlib.redirect_stderr(err):
                profiles = load_profiles()
        self.assertNotIn("mine", profiles)
        self.assertIn("true or false", err.getvalue())


if __name__ == "__main__":
    unittest.main()
