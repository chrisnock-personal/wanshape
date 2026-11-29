"""#14: --sudo wraps ip/tc, not the whole tool."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanshape import cli, privilege
from wanshape.backends import NsenterBackend
from wanshape.errors import PrerequisiteError
from wanshape.host import HostBackend
from wanshape.target import Target


def target(rootless: bool = True) -> Target:
    return Target(
        name="test", id="abc", runtime="podman", rootless=rootless, pid=1,
        netns_inode=42, userns_inode=43, network_mode="bridge", iface="eth0",
        owner_uid=1000,
    )


class SudoOptionTests(unittest.TestCase):
    def tearDown(self):
        privilege.enable(False)

    def test_sudo_accepted_before_and_after_the_command(self):
        before = cli._parser().parse_args(
            ["--sudo", "apply-host", "web", "--delay", "10ms"])
        after = cli._parser().parse_args(
            ["apply-host", "web", "--delay", "10ms", "--sudo"])
        plain = cli._parser().parse_args(["apply-host", "web", "--delay", "10ms"])
        self.assertTrue(before.sudo)
        self.assertTrue(after.sudo)
        self.assertFalse(plain.sudo)

    def test_only_ip_and_tc_are_wrapped(self):
        privilege.enable(True)
        backend = HostBackend()
        self.assertEqual(backend.command(["tc", "qdisc", "show"]),
                         ["sudo", "--", "tc", "qdisc", "show"])
        self.assertEqual(backend.command(["ip", "link", "show"]),
                         ["sudo", "--", "ip", "link", "show"])
        for command in (["podman", "ps"], ["virsh", "list"], ["systemctl", "--user"]):
            self.assertEqual(backend.command(command), command)

    def test_without_sudo_nothing_is_wrapped(self):
        backend = HostBackend()
        self.assertEqual(backend.command(["tc", "qdisc"]), ["tc", "qdisc"])

    def test_sudo_backend_reports_the_real_command_on_failure(self):
        privilege.enable(True)
        backend = HostBackend()
        with mock.patch.object(privilege.subprocess, "run", return_value=(
                subprocess.CompletedProcess(["sudo", "--", "tc"], 1, "", "denied"))):
            with self.assertRaises(Exception) as raised:
                backend.run(["tc", "qdisc"])
        self.assertIn("sudo -- tc", str(raised.exception))
        self.assertIn("denied", str(raised.exception))

    def test_rootless_container_keeps_its_own_namespace(self):
        privilege.enable(True)
        self.assertEqual(NsenterBackend(target()).command(["ip", "route"]),
                         ["nsenter", "-U", "-n", "-t", "1", "--", "ip", "route"])

    def test_rootful_container_enters_its_namespace_as_root(self):
        privilege.enable(True)
        backend = NsenterBackend(target(rootless=False))
        self.assertEqual(backend.command(["tc", "qdisc"]),
                         ["sudo", "--", "nsenter", "-n", "-t", "1", "--", "tc", "qdisc"])

    def test_require_root_accepts_sudo_for_kernel_changes(self):
        with mock.patch.object(os, "geteuid", return_value=1000):
            with self.assertRaises(PrerequisiteError):
                privilege.require_root("test change")
            privilege.enable(True)
            privilege.require_root("test change")

    def test_root_owned_files_need_full_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vms.json"
            with mock.patch.object(os, "geteuid", return_value=1000):
                privilege.require_direct_root("test write", path)   # writable parent
            blocked = Path("/proc/definitely-not-writable/vms.json")
            with mock.patch.object(os, "geteuid", return_value=1000):
                with self.assertRaises(PrerequisiteError):
                    privilege.require_direct_root("test write", blocked)

    def test_timer_needs_passwordless_sudo(self):
        with mock.patch.object(os, "geteuid", return_value=1000):
            privilege.enable(True)
            with mock.patch.object(privilege.subprocess, "run", return_value=(
                    subprocess.CompletedProcess(["sudo"], 1, "", "password required"))):
                with self.assertRaises(PrerequisiteError):
                    privilege.check_noninteractive()
            with mock.patch.object(privilege.subprocess, "run", return_value=(
                    subprocess.CompletedProcess(["sudo"], 0, "", ""))):
                privilege.check_noninteractive()

    def test_main_resets_sudo_after_the_command(self):
        seen = []
        with mock.patch.object(cli._Commands, "doctor", side_effect=lambda a: seen.append(
                privilege.enabled()) or 0):
            self.assertEqual(cli.main(["--sudo", "doctor"]), 0)
        self.assertEqual(seen, [True])
        self.assertFalse(privilege.enabled())

    def test_scheduled_clear_keeps_sudo(self):
        privilege.enable(True)
        calls = []
        schedule = mock.patch.object(cli.timer, "schedule",
                                     side_effect=lambda u, s, a: calls.append(a))
        with schedule, \
                mock.patch.object(cli.timer, "cancel"), \
                mock.patch.object(cli.timer, "cancel_legacy"), \
                mock.patch.object(cli.timer, "until", return_value=1), \
                mock.patch.object(cli, "require_root"):
            cli._host_timer("ports", "web", 60)
        self.assertEqual(calls, [["clear-host", "web", "--sudo"]])


if __name__ == "__main__":
    unittest.main()
