"""#43: the libvirt hook must not run, as root, code a user can change."""

import contextlib
import importlib
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanshape import cli, privilege

DIR = stat.S_IFDIR
FILE = stat.S_IFREG


def fake_lstat(tree):
    """os.lstat over a {path: (mode, uid)} map; anything else is a root-owned 0755 dir."""
    def lstat(path):
        mode, uid = tree.get(str(path), (DIR | 0o755, 0))
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
    return lstat


class WritableWithoutRootTests(unittest.TestCase):
    def setUp(self):
        from wanshape import vmhook
        self.vmhook = vmhook

    def check(self, tree, *paths):
        with mock.patch.object(self.vmhook.os, "lstat", side_effect=fake_lstat(tree)):
            return self.vmhook.writable_without_root([Path(p) for p in paths])

    def test_a_root_owned_install_passes(self):
        self.assertEqual(self.check({"/opt/ws/cli.py": (FILE | 0o644, 0)}, "/opt/ws/cli.py"), [])

    def test_a_pipx_install_in_a_home_is_flagged(self):
        tree = {"/home/chris": (DIR | 0o700, 1000),
                "/home/chris/.local/pipx/cli.py": (FILE | 0o644, 1000)}
        found = self.check(tree, "/home/chris/.local/pipx/cli.py")
        self.assertIn("/home/chris/.local/pipx/cli.py (owned by", found[0])
        self.assertTrue(any(item.startswith("/home/chris (owned by") for item in found), found)

    def test_a_root_owned_file_in_a_user_owned_directory_is_flagged(self):
        tree = {"/srv/ws": (DIR | 0o755, 1000), "/srv/ws/cli.py": (FILE | 0o644, 0)}
        self.assertEqual(len(self.check(tree, "/srv/ws/cli.py")), 1)

    def test_group_or_world_writable_is_flagged_but_a_sticky_directory_is_not(self):
        tree = {"/opt/ws": (DIR | 0o775, 0), "/tmp": (DIR | 0o1777, 0),
                "/tmp/x.py": (FILE | 0o666, 0)}
        self.assertEqual(self.check(tree, "/opt/ws/a.py"),
                         ["/opt/ws (writable by group or others)"])
        self.assertEqual(self.check(tree, "/tmp/x.py"),
                         ["/tmp/x.py (writable by group or others)"])

    def test_a_symlink_counts_through_its_directory_not_its_own_mode(self):
        tree = {"/usr/bin/python3": (stat.S_IFLNK | 0o777, 0)}
        self.assertEqual(self.check(tree, "/usr/bin/python3"), [])

    def test_the_default_paths_cover_the_package_and_the_interpreter(self):
        paths = [str(p) for p in self.vmhook.code_paths()]
        self.assertTrue(any(p.endswith(os.path.join("wanshape", "cli.py")) for p in paths))
        self.assertIn(str(Path(sys.executable)), paths)


class InstallVmHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WANSHAPE_LIBVIRT_HOOKS"] = str(Path(self.tmp.name) / "hooks")
        self.addCleanup(os.environ.pop, "WANSHAPE_LIBVIRT_HOOKS")
        from wanshape import vmhook
        self.vmhook = importlib.reload(vmhook)
        for patch in (mock.patch.object(privilege, "require_direct_root"),
                      mock.patch.object(cli, "require_root")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *args, unsafe=()):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.vmhook, "writable_without_root", return_value=list(unsafe)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["install-vm-hook", *args])
        return code, out.getvalue(), err.getvalue()

    def test_refuses_a_user_writable_install(self):
        code, _out, err = self.run_cli(unsafe=["/home/chris/.local (owned by chris)"])
        self.assertEqual(code, 3)
        self.assertIn("/home/chris/.local (owned by chris)", err)
        self.assertIn("--allow-user-writable", err)
        self.assertFalse(self.vmhook.HOOK.exists())

    def test_the_override_installs_with_a_warning(self):
        code, out, err = self.run_cli("--allow-user-writable",
                                      unsafe=["/home/chris/.local (owned by chris)"])
        self.assertEqual(code, 0)
        self.assertIn("WARNING", err)
        self.assertIn("installed", out)
        self.assertTrue(self.vmhook.HOOK.exists())

    def test_a_root_owned_install_is_quiet(self):
        code, out, err = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(self.vmhook.HOOK.exists())

    def test_a_long_list_is_shortened(self):
        code, _out, err = self.run_cli(unsafe=[f"/p{i} (owned by chris)" for i in range(9)])
        self.assertEqual(code, 3)
        self.assertIn("...and 4 more", err)
        self.assertNotIn("/p5 ", err)


class HookRunWarningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["WANSHAPE_VM_CONFIG"] = str(Path(self.tmp.name) / "vms.json")
        self.addCleanup(os.environ.pop, "WANSHAPE_VM_CONFIG")
        from wanshape import vmhook
        self.vmhook = importlib.reload(vmhook)
        self.vmhook._save({"web": {}})

    def test_an_installed_hook_on_user_writable_code_warns_in_the_journal(self):
        logs = []
        with mock.patch("sys.stdin", io.StringIO("<domain/>")), \
                mock.patch.object(cli.vmhook, "log",
                                  side_effect=lambda m, *a: logs.append((m, *a))), \
                mock.patch.object(cli.vmhook, "writable_without_root",
                                  return_value=["/home/chris (owned by chris)"]), \
                mock.patch.object(cli, "host_lock", return_value=contextlib.nullcontext()), \
                mock.patch.object(cli.vmhook, "run_hook", return_value="re-applied to vnet7"):
            self.assertEqual(cli.main(["vm-hook", "web", "started", "begin", "-"]), 0)
        warned = [entry for entry in logs if "WARNING" in entry[0]]
        self.assertEqual(len(warned), 1, logs)
        self.assertEqual(warned[0][1], self.vmhook.LOG_WARNING)


if __name__ == "__main__":
    unittest.main()
