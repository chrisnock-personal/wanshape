"""#42: a rootful container's /proc/PID/ns links are EACCES to a normal user."""

import io
import os
import subprocess
import unittest
from unittest import mock

from tests.test_persist import StateDir
from wanshape import cli, privilege, target
from wanshape.errors import NamespaceAccessError
from wanshape.state import load_state, save_state

INSPECT = {"Id": "abc123", "Name": "/web", "State": {"Running": True, "Pid": 4242},
           "HostConfig": {"NetworkMode": "bridge"}, "Image": "sha256:1"}


def stat_denied(path, *args, **kwargs):
    """os.stat as a normal user sees a root-owned process."""
    if "/ns/" in str(path):
        raise PermissionError(13, "Permission denied", path)
    return mock.Mock(st_ino=1, st_uid=0)


def sudo_stat(cmd, **_kw):
    assert cmd[:5] == ["sudo", "--", "stat", "-L", "-c"], cmd
    inode = {"net": "4026532001", "user": "4026531837"}[cmd[-1].rsplit("/", 1)[1]]
    return subprocess.CompletedProcess(cmd, 0, inode + "\n", "")


class NsInodeTests(unittest.TestCase):
    def tearDown(self):
        privilege.enable(False)

    @unittest.skipIf(os.geteuid() == 0, "root can read every namespace")
    def test_real_root_process_without_sudo_is_an_access_error(self):
        with self.assertRaises(NamespaceAccessError) as ctx:
            target.ns_inode(1)
        self.assertIn("add --sudo", str(ctx.exception))

    @unittest.skipIf(os.geteuid() == 0, "root can read every namespace")
    def test_build_target_for_a_root_process_says_why(self):
        obj = dict(INSPECT, State={"Running": True, "Pid": 1})
        with self.assertRaises(NamespaceAccessError):
            target._build_target("docker", obj, "web", "eth0")

    def test_with_sudo_the_inode_is_read_through_sudo(self):
        privilege.enable(True)
        with mock.patch.object(target.os, "stat", side_effect=stat_denied), \
                mock.patch.object(target.os, "geteuid", return_value=1000), \
                mock.patch.object(target.subprocess, "run", side_effect=sudo_stat) as run, \
                mock.patch.object(target, "_is_rootless", return_value=False):
            t = target._build_target("docker", INSPECT, "web", "eth0")
        self.assertEqual((t.netns_inode, t.userns_inode, t.pid), (4026532001, 4026531837, 4242))
        self.assertEqual(run.call_args_list[0].args[0][-1], "/proc/4242/ns/net")

    def test_verify_reads_through_sudo_too(self):
        privilege.enable(True)
        t = target.Target(name="web", id="abc", runtime="docker", rootless=False, pid=4242,
                          netns_inode=4026532001, userns_inode=1, network_mode="bridge",
                          iface="eth0", owner_uid=0)
        with mock.patch.object(target.os, "stat", side_effect=stat_denied), \
                mock.patch.object(target.os, "geteuid", return_value=1000), \
                mock.patch.object(target.subprocess, "run", side_effect=sudo_stat):
            t.verify()   # same inode: no error

    def test_process_gone_under_sudo_is_not_an_access_error(self):
        privilege.enable(True)
        failed = subprocess.CompletedProcess([], 1, "", "stat: cannot statx: No such file")
        with mock.patch.object(target.os, "stat", side_effect=stat_denied), \
                mock.patch.object(target.os, "geteuid", return_value=1000), \
                mock.patch.object(target.os.path, "exists", return_value=False), \
                mock.patch.object(target.subprocess, "run", return_value=failed):
            with self.assertRaises(FileNotFoundError):
                target.ns_inode(4242)


class NotGoneTests(StateDir):
    """A root-owned container is running: status and --prune mustn't call it gone."""

    def denied(self, *_a, **_k):
        raise NamespaceAccessError("PID 4242 belongs to root (a rootful container)")

    def test_prune_keeps_a_root_owned_container(self):
        save_state({"abc": {"id": "abc", "name": "web", "runtime": "docker",
                            "netns_inode": 7}})
        out = io.StringIO()
        with mock.patch.object(cli, "resolve", side_effect=self.denied):
            cli._prune(load_state(), stream=out)
        self.assertIn("abc", load_state())
        self.assertIn("kept web: can't check it", out.getvalue())
        self.assertNotIn("gone", out.getvalue())

    def test_status_name_says_it_cannot_check(self):
        args = cli._parser().parse_args(["status", "web"])
        with mock.patch.object(cli, "resolve", side_effect=self.denied), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            cli._Commands.status(args)
        text = out.getvalue() + err.getvalue()
        self.assertIn("web: can't check it", text)
        self.assertNotIn("not a running container", text)

    def test_status_entries_are_not_reported_gone(self):
        save_state({"abc": {"id": "abc", "name": "web", "runtime": "docker",
                            "netns_inode": 7}})
        args = cli._parser().parse_args(["status"])
        with mock.patch.object(cli, "resolve", side_effect=self.denied), \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            cli._Commands.status(args)
        self.assertIn("web: can't check it", err.getvalue())
        self.assertNotIn("container is gone", err.getvalue())


if __name__ == "__main__":
    unittest.main()
