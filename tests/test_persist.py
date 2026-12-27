import argparse
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest import mock

from tests.fakes import FakeBackend
from tests.test_cli import args as apply_args
from tests.test_cli import target
from wanshape import cli, persist
from wanshape.errors import WanshapeError
from wanshape.errors import (
    CommandError,
    ConflictError,
    PrerequisiteError,
    UnsupportedTarget,
    WanshapeError,
)
from wanshape.host import HostLive
from wanshape.inspector import LiveState
from wanshape.profiles import load_profiles

PODMAN_EVENT = json.dumps({"ID": "abc", "Name": "test", "Status": "start",
                           "Type": "container", "Image": "img"})
DOCKER_EVENT = json.dumps({"status": "start", "id": "def", "Type": "container",
                           "Actor": {"ID": "def", "Attributes": {"name": "web"}}})


def live(shaped=False):
    return LiveState(root_kind="netem" if shaped else "noqueue",
                     root_handle="5753:" if shaped else "0:",
                     clsact=shaped, our_filter=shaped, ifb=shaped)


def container(**kw):
    return replace(target(), **{"image": "sha256:" + "1" * 64, **kw})


class StateDir(unittest.TestCase):
    """Each test gets its own XDG_STATE_HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.profile = load_profiles()["3g"]

    def save(self, **kw):
        return persist.remember(container(**kw), self.profile, "both", None)


class RecordTests(StateDir):
    def test_remember_load_forget(self):
        record = self.save()
        self.assertEqual(persist.load(), {"test": record})
        self.assertEqual(record["image"], "sha256:" + "1" * 64)
        self.assertEqual(persist.profile_from(record).name, "3g")
        self.assertTrue(persist.path().is_file())
        self.assertTrue(persist.forget("test"))
        self.assertFalse(persist.forget("test"))
        self.assertEqual(persist.load(), {})

    def test_separate_from_the_state_file(self):
        self.save()
        self.assertNotEqual(persist.path(), cli.load_state.__globals__["state_path"]())
        self.assertEqual(cli.load_state(), {})

    def test_identity(self):
        record = self.save()
        self.assertIsNone(persist.identity_problem(record, container()))
        self.assertIsNone(persist.identity_problem(record, container(id="new-id")))
        other = container(image="sha256:" + "2" * 64)
        self.assertIn("now runs image 222222222222", persist.identity_problem(record, other))
        docker = container(runtime="docker")
        self.assertIn("docker container", persist.identity_problem(record, docker))

    def test_parse_events(self):
        self.assertEqual(persist.parse_event(PODMAN_EVENT), ("test", "abc"))
        self.assertEqual(persist.parse_event(DOCKER_EVENT), ("web", "def"))
        self.assertIsNone(persist.parse_event("not json"))
        self.assertIsNone(persist.parse_event(json.dumps({"Type": "image", "Name": "x"})))
        self.assertIsNone(persist.parse_event("[]"))


class ReapplyTests(StateDir):
    def reapply(self, record, resolved=None, live_state=None, entry=None,
                apply_ok=True, plan_error=None):
        resolve = mock.patch.object(
            cli, "resolve", side_effect=resolved if isinstance(resolved, Exception) else None,
            return_value=resolved)
        plan = mock.patch.object(cli, "build_apply_plan",
                                 side_effect=plan_error, return_value="plan")
        with resolve, plan, \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live", return_value=live_state or live()), \
                mock.patch.object(cli, "load_state",
                                  return_value={"abc": entry} if entry else {}), \
                mock.patch.object(cli, "_apply_container", return_value=apply_ok) as apply, \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            outcome = cli._reapply_persisted(record)
        return outcome, apply

    def test_restarted_container_is_reapplied(self):
        record = self.save()
        restarted = container(netns_inode=99)
        (outcome, message), apply = self.reapply(
            record, restarted, entry={"netns_inode": 42, "profile": "3g"})
        self.assertEqual(outcome, "applied")
        self.assertIn("re-applied 3g to both", message)
        prep, ns, profile, seconds = apply.call_args.args
        self.assertIs(prep[0], restarted)
        self.assertEqual((ns.direction, profile.name, seconds), ("both", "3g", None))

    def test_recreated_container_with_same_image_gets_new_id(self):
        record = self.save()
        (outcome, _), _ = self.reapply(record, container(id="new-id", netns_inode=99))
        self.assertEqual(outcome, "applied")
        self.assertEqual(persist.load()["test"]["id"], "new-id")

    def test_not_running_waits(self):
        record = self.save()
        (outcome, _), apply = self.reapply(record, WanshapeError("container 'test' is not running"))
        self.assertEqual(outcome, "waiting")
        apply.assert_not_called()

    def test_different_image_is_refused(self):
        record = self.save()
        (outcome, message), apply = self.reapply(
            record, container(image="sha256:" + "2" * 64, netns_inode=99))
        self.assertEqual(outcome, "refused")
        self.assertIn("wanshape forget test", message)
        apply.assert_not_called()

    def test_host_network_and_ambiguous_names_are_refused(self):
        record = self.save()
        for error in (UnsupportedTarget("uses host networking"),
                      WanshapeError("ambiguous container name 'test': 2 matches")):
            (outcome, _), apply = self.reapply(record, error)
            self.assertEqual(outcome, "refused")
            apply.assert_not_called()

    def test_foreign_qdisc_is_refused(self):
        record = self.save()
        (outcome, message), apply = self.reapply(
            record, container(netns_inode=99), plan_error=ConflictError("foreign root qdisc"))
        self.assertEqual(outcome, "refused")
        self.assertIn("foreign root qdisc", message)
        apply.assert_not_called()

    def test_already_shaped_is_left_alone(self):
        record = self.save()
        (outcome, _), apply = self.reapply(
            record, container(), live_state=live(shaped=True), entry={"netns_inode": 42})
        self.assertEqual(outcome, "shaped")
        apply.assert_not_called()

    def test_shaped_without_matching_state_is_refused(self):
        record = self.save()
        (outcome, _), apply = self.reapply(
            record, container(netns_inode=99), live_state=live(shaped=True),
            entry={"netns_inode": 42})
        self.assertEqual(outcome, "refused")
        apply.assert_not_called()

    def test_failed_apply(self):
        record = self.save()
        (outcome, _), _ = self.reapply(record, container(netns_inode=99), apply_ok=False)
        self.assertEqual(outcome, "failed")


class FollowTests(StateDir):
    def test_event_for_a_persisted_container(self):
        self.save()
        with mock.patch.object(cli, "_reapply_persisted",
                               return_value=("applied", "test: re-applied")) as reapply, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cli._handle_event(PODMAN_EVENT), "applied")
        self.assertEqual(reapply.call_args.args[0]["name"], "test")
        self.assertIn("re-applied", out.getvalue())

    def test_event_matches_a_recorded_id_too(self):
        self.save(name="old-name", id="def")
        with mock.patch.object(cli, "_reapply_persisted",
                               return_value=("shaped", "")) as reapply, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            cli._handle_event(DOCKER_EVENT)
        reapply.assert_called_once()

    def test_other_containers_are_ignored(self):
        self.save()
        with mock.patch.object(cli, "_reapply_persisted") as reapply:
            self.assertIsNone(cli._handle_event(DOCKER_EVENT))
            self.assertIsNone(cli._handle_event("garbage"))
        reapply.assert_not_called()

    def test_waits_for_the_container_to_be_ready(self):
        self.save()
        outcomes = iter([("waiting", "w"), ("applied", "a")])
        sleeps = []
        with mock.patch.object(cli, "_reapply_persisted", side_effect=lambda _: next(outcomes)), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(cli._handle_event(PODMAN_EVENT, sleep=sleeps.append), "applied")
        self.assertEqual(sleeps, [1])

    def test_refusal_is_reported(self):
        self.save()
        with mock.patch.object(cli, "_reapply_persisted",
                               return_value=("refused", "test: different image")), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cli._handle_event(PODMAN_EVENT), "refused")
        self.assertIn("different image", err.getvalue())

    def test_once_reports_refusals_in_the_exit_code(self):
        self.save()
        self.save(name="other")
        results = {"test": ("applied", "a"), "other": ("refused", "r")}
        with mock.patch.object(cli, "_reapply_persisted",
                               side_effect=lambda r: results[r["name"]]), \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            code = cli._follow(argparse.Namespace(once=True, runtime=None))
        self.assertEqual(code, 1)

    def run_follow(self, popen, runtime=None):
        # _follow blocks while a reader is alive; run it in a thread so a hang fails fast.
        import threading
        result = {}
        with mock.patch.object(cli.shutil, "which", return_value="/usr/bin/x"), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            t = threading.Thread(target=lambda: result.setdefault("code", cli._follow(
                argparse.Namespace(once=False, runtime=runtime), popen=popen)), daemon=True)
            t.start()
            t.join(5)
        return result.get("code"), err.getvalue()

    def test_follow_exits_when_no_event_reader_starts(self):
        def popen(*_a, **_k):
            raise FileNotFoundError("no such runtime")
        code, err = self.run_follow(popen)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("cannot follow podman events", err)
        self.assertIn("cannot follow docker events", err)
        self.assertIn("no container event reader could start", err)

    def test_follow_named_runtime_that_cannot_start(self):
        def popen(*_a, **_k):
            raise PermissionError("denied")
        code, _err = self.run_follow(popen, runtime="docker")
        self.assertEqual(code, cli.EXIT_ERROR)

    def test_follow_keeps_running_while_one_reader_works(self):
        import threading
        release = threading.Event()

        class Proc:
            returncode = 0
            def __init__(self):
                self.stdout = self
            def __iter__(self):
                release.wait()   # a live event stream: never ends during the test
                return iter(())
            def wait(self):
                return 0
            def terminate(self):
                release.set()
            def kill(self):
                release.set()

        def popen(cmd, **_k):
            if cmd[0] == "docker":
                raise FileNotFoundError("docker missing")
            return Proc()
        code, err = self.run_follow(popen)
        self.assertIsNone(code)   # still following podman when the join timed out
        self.assertIn("cannot follow docker events", err)
        self.assertNotIn("no container event reader could start", err)

    def three_records_one_bad(self, inspect_error):
        # a, b and c saved with --persist; b's saved --iface is gone (#40).
        for name in ("a", "b", "c"):
            persist.remember(container(name=name, id=name, iface="eth9" if name == "b"
                                       else "eth0"), self.profile, "both",
                             "eth9" if name == "b" else None)

        def inspect(_backend, iface):
            if iface == "eth9":
                raise inspect_error
            return live()
        return mock.patch.multiple(
            cli, resolve=mock.DEFAULT, get_backend=mock.DEFAULT, inspect_live=inspect,
            build_apply_plan=mock.DEFAULT, _apply_container=mock.DEFAULT), inspect

    def test_once_carries_on_after_a_broken_record(self):
        patches, _ = self.three_records_one_bad(
            CommandError(["ip", "link"], 1, 'Cannot find device "eth9"'))
        with patches as m, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            m["resolve"].side_effect = lambda name, _rt, iface: container(
                name=name, id=name, netns_inode=99, iface=iface or "eth0")
            m["get_backend"].return_value = FakeBackend()
            m["_apply_container"].return_value = True
            code = cli._follow(argparse.Namespace(once=True, runtime=None))
        self.assertEqual(code, cli.EXIT_ERROR)
        applied = [c.args[0][0].name for c in m["_apply_container"].call_args_list]
        self.assertEqual(applied, ["a", "c"])   # c, after the bad record, is still handled
        self.assertIn('b: cannot inspect eth9: ', err.getvalue())
        self.assertIn('Cannot find device', err.getvalue())

    def test_an_unexpected_error_in_one_record_is_contained(self):
        self.save(name="a", id="a")
        self.save(name="b", id="b")

        def reapply(record, dry_run=False):
            if record["name"] == "a":
                raise KeyError("direction")
            return "applied", "b: re-applied"
        with mock.patch.object(cli, "_reapply_persisted", side_effect=reapply) as call, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            code = cli._reapply_pending()
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertEqual(call.call_count, 2)
        self.assertIn("a: 'direction'; skipped", err.getvalue())

    def test_follow_starts_listening_despite_a_broken_record(self):
        patches, _ = self.three_records_one_bad(PrerequisiteError("tc not found"))

        def popen(*_a, **_k):
            raise FileNotFoundError("no runtime")   # ends follow right after startup
        with patches as m, mock.patch.object(cli.shutil, "which", return_value="/x"), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            m["resolve"].side_effect = lambda name, _rt, iface: container(
                name=name, id=name, netns_inode=99, iface=iface or "eth0")
            m["get_backend"].return_value = FakeBackend()
            m["_apply_container"].return_value = True
            cli._follow(argparse.Namespace(once=False, runtime="podman"), popen=popen)
        self.assertIn("following podman container starts", out.getvalue())
        self.assertIn("b: cannot inspect eth9: tc not found", err.getvalue())

    def test_event_commands(self):
        self.assertIn("event=start", cli._event_command("podman"))
        self.assertIn("{{json .}}", cli._event_command("docker"))


class ApplyClearForgetTests(StateDir):
    def test_persist_and_duration_refused(self):
        with self.assertRaises(WanshapeError):
            cli._Commands.apply(apply_args(persist=True, duration="5m"))

    def test_record_persist_saves(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cli._record_persist([container()], apply_args(persist=True), self.profile)
        self.assertIn("test", persist.load())
        self.assertIn("wanshape follow", out.getvalue())

    def test_dry_run_saves_nothing(self):
        cli._record_persist([container()], apply_args(persist=True, dry_run=True), self.profile)
        self.assertEqual(persist.load(), {})

    def test_plain_apply_warns_about_an_old_record(self):
        self.save()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            cli._record_persist([container()], apply_args(persist=False), self.profile)
        self.assertIn("still has saved --persist settings", err.getvalue())

    def clear(self, resolved, **kw):
        values = dict(container=["test"], runtime=None, iface=None, dry_run=False,
                      direction="both", only_netns=None, only_pid=None)
        values.update(kw)
        resolve = mock.patch.object(
            cli, "resolve", side_effect=resolved if isinstance(resolved, Exception) else None,
            return_value=resolved)
        with resolve, mock.patch.object(cli, "_clear_container") as clear, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._Commands.clear(argparse.Namespace(**values))
        return code, clear, out.getvalue()

    def test_clear_forgets_a_running_container(self):
        self.save()
        code, clear, out = self.clear(container())
        self.assertEqual(code, 0)
        clear.assert_called_once()
        self.assertEqual(persist.load(), {})
        self.assertIn("forgot", out)

    def test_clear_forgets_a_stopped_container(self):
        self.save()
        code, clear, out = self.clear(WanshapeError("container 'test' is not running"))
        self.assertEqual(code, 0)
        clear.assert_not_called()
        self.assertEqual(persist.load(), {})
        self.assertIn("not running; forgot", out)

    def test_dry_run_and_timer_clears_keep_the_record(self):
        self.save()
        self.clear(container(), dry_run=True)
        self.clear(container(), only_netns=42)
        self.assertIn("test", persist.load())

    def test_forget_command(self):
        self.save()
        with mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(cli._Commands.forget(argparse.Namespace(container=["test"])), 0)
            self.assertEqual(cli._Commands.forget(argparse.Namespace(container=["test"])), 1)
        self.assertEqual(persist.load(), {})

    def test_parser(self):
        parsed = cli._parser().parse_args(["apply", "web", "--profile", "3g", "--persist"])
        self.assertTrue(parsed.persist)
        self.assertTrue(cli._parser().parse_args(["follow", "--once"]).once)
        self.assertEqual(cli._parser().parse_args(["forget", "web"]).container, ["web"])


class StatusTests(StateDir):
    def status(self, resolved, live_state, entries, as_json, names=()):
        values = dict(container=list(names), all=False, prune=False, json=as_json)
        resolve = mock.patch.object(
            cli, "resolve", side_effect=resolved if isinstance(resolved, Exception) else None,
            return_value=resolved)
        with resolve, mock.patch.object(cli, "load_state", return_value=entries), \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live", return_value=live_state), \
                mock.patch.object(cli, "stats", return_value="tc stats"), \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._status_once(argparse.Namespace(**values))
        return code, out.getvalue()

    def test_restarted_persisted_container_is_pending(self):
        self.save()
        entries = {"abc": {"id": "abc", "name": "test", "netns_inode": 42, "profile": "3g"}}
        _, text = self.status(container(netns_inode=99), live(), entries, False)
        self.assertIn("test: profile=3g egress=off ingress=off PENDING REAPPLY", text)
        _, raw = self.status(container(netns_inode=99), live(), entries, True)
        record, = json.loads(raw)["targets"]
        self.assertEqual((record["state"], record["persist"], record["stale"]),
                         ("pending", True, True))

    def test_shaped_persisted_container(self):
        self.save()
        entries = {"abc": {"id": "abc", "name": "test", "netns_inode": 42, "profile": "3g"}}
        _, text = self.status(container(), live(shaped=True), entries, False)
        self.assertIn("egress=on ingress=on persist", text)
        _, raw = self.status(container(), live(shaped=True), entries, True)
        record, = json.loads(raw)["targets"]
        self.assertEqual((record["state"], record["persist"]), ("active", True))

    def test_stopped_persisted_container(self):
        self.save()
        stopped = WanshapeError("container 'test' is not running")
        code, text = self.status(stopped, live(), {}, False, names=["test"])
        self.assertEqual(code, 0)
        self.assertIn("test: profile=3g direction=both PENDING REAPPLY (container not running",
                      text)
        _, raw = self.status(stopped, live(), {}, True)
        record, = json.loads(raw)["targets"]
        self.assertEqual((record["state"], record["active"], record["profile"]),
                         ("pending", False, "3g"))

    def test_unpersisted_restart_is_still_stale(self):
        entries = {"abc": {"id": "abc", "name": "test", "netns_inode": 42, "profile": "3g"}}
        _, text = self.status(container(netns_inode=99), live(), entries, False)
        self.assertIn("STALE (container recreated; `wanshape reapply test`)", text)
        _, raw = self.status(container(netns_inode=99), live(), entries, True)
        record, = json.loads(raw)["targets"]
        self.assertEqual((record["state"], record["persist"]), ("stale", False))


if __name__ == "__main__":
    unittest.main()


class UnreadableStoreTests(StateDir):
    """A damaged store must stop a write, not be replaced by an empty one."""

    def store(self, text):
        path = persist.path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_corrupt_store_refuses_remember_and_keeps_the_file(self):
        path = self.store("{not json")
        with self.assertRaises(WanshapeError):
            self.save()
        self.assertEqual(path.read_text(), "{not json")

    def test_corrupt_store_refuses_forget_and_keeps_the_file(self):
        path = self.store("{not json")
        with self.assertRaises(WanshapeError):
            persist.forget("test")
        self.assertEqual(path.read_text(), "{not json")

    def test_non_table_store_refuses_update_id_and_keeps_the_file(self):
        path = self.store("[1, 2]")
        with self.assertRaises(WanshapeError):
            persist.update_id("test", "abc")
        self.assertEqual(path.read_text(), "[1, 2]")

    def test_missing_store_is_still_an_empty_store(self):
        self.assertEqual(persist.load(), {})
        self.assertTrue(self.save())

    def test_read_only_load_stays_lenient(self):
        self.store("{not json")
        self.assertEqual(persist.load(), {})
