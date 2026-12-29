"""#3: re-apply VM shaping when libvirt starts the VM."""

import contextlib
import importlib
import io
import os
import syslog
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanshape import cli
from wanshape.errors import WanshapeError
from wanshape.profiles import load_profiles

XML = """<domain type='kvm'><name>web</name><devices>
  <interface type='network'><mac address='52:54:00:AA:BB:01'/><source network='default'/>
    <target dev='vnet7'/><model type='virtio'/></interface>
  <interface type='network'><mac address='52:54:00:aa:bb:02'/><target dev='vnet8'/></interface>
</devices></domain>"""


class VmHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WANSHAPE_VM_CONFIG"] = str(Path(self.tmp.name) / "vms.json")
        os.environ["WANSHAPE_LIBVIRT_HOOKS"] = str(Path(self.tmp.name) / "hooks")
        self.addCleanup(os.environ.pop, "WANSHAPE_VM_CONFIG")
        self.addCleanup(os.environ.pop, "WANSHAPE_LIBVIRT_HOOKS")
        from wanshape import vmhook
        self.vmhook = importlib.reload(vmhook)

    def test_tap_from_xml_matches_mac_case_insensitively(self):
        self.assertEqual(self.vmhook.tap_from_xml(XML, "52:54:00:aa:bb:01"), "vnet7")
        self.assertEqual(self.vmhook.tap_from_xml(XML, "52:54:00:AA:BB:02"), "vnet8")
        self.assertIsNone(self.vmhook.tap_from_xml(XML, "52:54:00:00:00:00"))

    def test_remember_and_forget_round_trip_the_profile(self):
        profile = load_profiles()["lte-congested"]
        profile.rate_mode = "accurate"
        self.vmhook.remember("web", profile, "both", "52:54:00:AA:BB:01")
        entry = self.vmhook.load()["web"]
        back = self.vmhook.profile_from(entry)
        self.assertEqual(back, profile)
        self.assertEqual(entry["mac"], "52:54:00:aa:bb:01")
        self.assertTrue(self.vmhook.forget("web"))
        self.assertFalse(self.vmhook.forget("web"))

    def test_run_hook_dispatch(self):
        self.vmhook.remember("web", load_profiles()["3g"], "egress", "52:54:00:aa:bb:01")
        applied, released = [], []
        apply_fn = lambda *a: applied.append(a)  # noqa: E731
        release_fn = released.append
        self.assertEqual(self.vmhook.run_hook("web", "started", "begin", XML, apply_fn, release_fn),
                         "re-applied to vnet7")
        self.assertEqual(applied[0][0], "web")
        self.assertEqual(applied[0][2:], ("egress", "vnet7", "tap", "52:54:00:aa:bb:01"))
        self.vmhook.run_hook("web", "release", "end", XML, apply_fn, release_fn)
        self.assertEqual(released, ["web"])
        self.assertEqual(self.vmhook.run_hook("other", "started", "begin", XML, apply_fn,
                                              release_fn), "not a wanshape VM")
        self.assertIn("nothing to do", self.vmhook.run_hook("web", "prepare", "begin", XML,
                                                            apply_fn, release_fn))

    def test_install_writes_an_executable_wrapper(self):
        path = self.vmhook.install()
        self.assertTrue(os.access(path, os.X_OK))
        text = path.read_text()
        self.assertIn("-m wanshape.cli vm-hook", text)
        self.assertIn("PYTHONPATH=", text)
        self.assertTrue(self.vmhook.uninstall())
        self.assertFalse(path.exists())

    def test_log_reaches_the_journal_and_stderr(self):
        err = io.StringIO()
        with mock.patch("syslog.openlog") as opened, \
                mock.patch("syslog.syslog") as written, \
                mock.patch("syslog.closelog"), \
                mock.patch("sys.stderr", err):
            self.vmhook.log("web started begin: re-applied to vnet9")
        self.assertIn("wanshape vm-hook: web started begin", err.getvalue())
        opened.assert_called_once_with(ident="wanshape-vm-hook")
        written.assert_called_once_with(
            syslog.LOG_INFO,
            "wanshape vm-hook: web started begin: re-applied to vnet9")

    def test_log_survives_a_missing_syslog(self):
        err = io.StringIO()
        with mock.patch("syslog.openlog", side_effect=OSError("no socket")), \
                mock.patch("sys.stderr", err):
            self.vmhook.log("a VM still starts")
        self.assertIn("a VM still starts", err.getvalue())

    def test_successful_hook_call_is_recorded(self):
        self.vmhook.remember("web", load_profiles()["3g"], "both", "52:54:00:aa:bb:01")
        logs = []
        record = lambda message, *_: logs.append(message)  # noqa: E731
        plan = mock.Mock(commands=[])
        plan.slot.added_clsact = False
        with mock.patch("sys.stdin", io.StringIO(XML)), \
                mock.patch.object(cli.vmhook, "log", side_effect=record), \
                mock.patch.object(cli, "host_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(cli, "inspect_host"), \
                mock.patch.object(cli, "build_host_apply", return_value=plan), \
                mock.patch.object(cli, "run_plan"):
            self.assertEqual(cli.main(["vm-hook", "web", "started", "begin", "-"]), 0)
        self.assertTrue(any("re-applied to vnet7" in line for line in logs), logs)

    def test_hook_always_exits_zero_when_reapply_fails(self):
        self.vmhook.remember("web", load_profiles()["3g"], "both", "52:54:00:aa:bb:01")
        logs = []
        record = lambda message, *_: logs.append(message)  # noqa: E731
        with mock.patch("sys.stdin", io.StringIO(XML)), \
                mock.patch.object(cli.vmhook, "log", side_effect=record) as logged, \
                mock.patch.object(cli, "host_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(cli, "inspect_host", side_effect=RuntimeError("boom")):
            self.assertEqual(cli.main(["vm-hook", "web", "started", "begin", "-"]), 0)
        self.assertTrue(any("boom" in line for line in logs), logs)
        self.assertEqual(logged.call_args.args[1], self.vmhook.LOG_ERR)

    def test_other_vms_are_logged_without_taking_the_lock(self):
        logs = []
        record = lambda message, *_: logs.append(message)  # noqa: E731
        with mock.patch("sys.stdin", io.StringIO(XML)), \
                mock.patch.object(cli.vmhook, "log", side_effect=record), \
                mock.patch.object(cli, "host_lock", side_effect=AssertionError("lock taken")):
            self.assertEqual(cli.main(["vm-hook", "other", "started", "begin", "-"]), 0)
        self.assertTrue(any("not a wanshape VM" in line for line in logs), logs)


if __name__ == "__main__":
    unittest.main()


class UnreadableConfigTests(unittest.TestCase):
    """A damaged VM config must stop a write, not be replaced by an empty one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WANSHAPE_VM_CONFIG"] = str(Path(self.tmp.name) / "vms.json")
        os.environ["WANSHAPE_LIBVIRT_HOOKS"] = str(Path(self.tmp.name) / "hooks")
        self.addCleanup(os.environ.pop, "WANSHAPE_VM_CONFIG")
        self.addCleanup(os.environ.pop, "WANSHAPE_LIBVIRT_HOOKS")
        from wanshape import vmhook
        self.vmhook = importlib.reload(vmhook)

    def test_corrupt_config_refuses_remember_and_forget(self):
        config = self.vmhook.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("{oops")
        profile = load_profiles()["lte-congested"]
        with self.assertRaises(WanshapeError):
            self.vmhook.remember("web", profile, "both", "52:54:00:AA:BB:01")
        with self.assertRaises(WanshapeError):
            self.vmhook.forget("web")
        self.assertEqual(config.read_text(), "{oops")

    def test_save_does_not_follow_a_planted_fixed_temp_name(self):
        config = self.vmhook.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        victim = Path(self.tmp.name) / "victim.txt"
        victim.write_text("keep me")
        config.with_suffix(".tmp").symlink_to(victim)  # the name the old save wrote to
        profile = load_profiles()["lte-congested"]
        self.vmhook.remember("web", profile, "both", "52:54:00:AA:BB:01")
        self.assertEqual(victim.read_text(), "keep me")
        self.assertIn('"web"', config.read_text())
        self.assertEqual(os.stat(config).st_mode & 0o777, 0o644)
        # no leftover temp file: only the config, the planted link and the victim file remain
        left = sorted(p.name for p in config.parent.iterdir())
        self.assertEqual(left, ["victim.txt", "vms.json", "vms.tmp"])

    def test_hook_still_treats_a_corrupt_config_as_no_vm(self):
        config = self.vmhook.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("{oops")
        self.assertEqual(self.vmhook.run_hook("web", "started", "begin", XML,
                                              lambda *a: None, lambda *a: None),
                         "not a wanshape VM")
