import argparse
import io
import json
import time
import unittest
from dataclasses import asdict, replace
from unittest import mock

from tests.fakes import FakeBackend
from tests.test_persist import StateDir, container, live
from wanshape import cli, persist, reapply
from wanshape.errors import CommandError, ConflictError, WanshapeError
from wanshape.host import HostLive, HostSlot, IfaceState, parse_ports
from wanshape.profiles import Direction, Profile, load_profiles
from wanshape.state import load_state, make_entry, save_state
from wanshape.vm import VmInterface

IMAGE = "sha256:" + "1" * 64


def inline(**kw) -> Profile:
    direction = Direction(**{"delay": "40ms", **kw})
    return Profile(name="inline", description="inline CLI settings", up=direction,
                   down=direction)


class ProfileForTests(unittest.TestCase):
    def setUp(self):
        self.profiles = load_profiles()

    def test_saved_settings_win(self):
        profile, note = reapply.profile_for("inline", asdict(inline()), self.profiles)
        self.assertEqual((profile.up.delay, note), ("40ms", ""))

    def test_named_profile_without_settings_comes_from_the_file(self):
        profile, note = reapply.profile_for("3g", None, self.profiles)
        self.assertEqual(profile.name, "3g")
        self.assertIn("profiles file", note)

    def test_inline_without_settings_is_not_guessed(self):
        for name in ("inline", "unknown", None):
            profile, note = reapply.profile_for(name, None, self.profiles)
            self.assertIsNone(profile)
            self.assertIn("inline options", note)

    def test_missing_named_profile(self):
        profile, note = reapply.profile_for("gone", None, self.profiles)
        self.assertIsNone(profile)
        self.assertIn("no longer", note)

    def test_unreadable_settings(self):
        profile, note = reapply.profile_for("inline", {"up": {"bogus": 1}}, self.profiles)
        self.assertIsNone(profile)
        self.assertIn("can't be read", note)


class CommandTests(unittest.TestCase):
    def test_named_profile(self):
        self.assertEqual(reapply.profile_options("3g", None), ["--profile", "3g"])
        settings = asdict(load_profiles()["3g"])
        settings["rate_mode"] = "accurate"
        self.assertEqual(reapply.profile_options("3g", settings),
                         ["--profile", "3g", "--rate-mode", "accurate"])

    def test_inline_settings_round_trip_through_the_cli(self):
        original = inline(jitter="10ms", loss_model="gemodel 1% 25% 100% 0%",
                          reorder="25% 50%", rate="1mbit", slot="10ms 30ms")
        original.reorder_on_jitter = False
        options = reapply.profile_options("inline", asdict(original))
        self.assertIn("gemodel:1%,25%,100%,0%", options)
        self.assertIn("--no-reorder", options)
        parsed = cli._parser().parse_args(["apply", "x", *options])
        self.assertEqual(cli._profile_from_args(parsed), original)

    def test_unknown_inline_settings_get_a_placeholder(self):
        self.assertEqual(reapply.profile_options("inline", None), [reapply.INLINE_PLACEHOLDER])
        asymmetric = asdict(inline())
        asymmetric["down"]["delay"] = "80ms"
        self.assertEqual(reapply.profile_options("inline", asymmetric),
                         [reapply.INLINE_PLACEHOLDER])

    def test_container_command(self):
        self.assertEqual(
            reapply.container_command("web", "3g", None, "egress", "docker", "eth1"),
            "wanshape apply web --profile 3g --direction egress --runtime docker --iface eth1")
        self.assertEqual(reapply.container_command("web", "inline", None, "both"),
                         f"wanshape apply web {reapply.INLINE_PLACEHOLDER}")

    def test_host_and_vm_commands(self):
        slot = HostSlot(slot=0, name="pbx", profile="3g", iface="eth0",
                        ports=parse_ports("5060"), direction="both", added_clsact=True,
                        remote_ports=parse_ports("8088"), peer="192.0.2.1")
        self.assertEqual(reapply.host_command(slot),
                         "sudo wanshape apply-host pbx --ports 5060 --remote-ports 8088 "
                         "--peer 192.0.2.1 --iface eth0 --profile 3g")
        vm = HostSlot(slot=1, name="vm1", profile="inline", iface="vnet0", ports=[],
                      direction="ingress", added_clsact=True, kind="vm", mac="52:54:00:00:00:01")
        self.assertEqual(reapply.host_command(vm, asdict(inline())),
                         "sudo wanshape apply-vm vm1 --mac 52:54:00:00:00:01 --delay 40ms "
                         "--direction ingress")


class IdentityTests(unittest.TestCase):
    def entry(self, **kw):
        return {"id": "abc", "runtime": "podman", "image": IMAGE, **kw}

    def test_restart_keeps_the_id(self):
        self.assertIsNone(reapply.entry_identity_problem(self.entry(image=None),
                                                         container(netns_inode=99)))

    def test_recreated_with_the_same_image(self):
        self.assertIsNone(reapply.entry_identity_problem(self.entry(),
                                                         container(id="new", image=IMAGE)))

    def test_recreated_with_another_image(self):
        problem = reapply.entry_identity_problem(self.entry(),
                                                 container(id="new", image="sha256:" + "2" * 64))
        self.assertIn("now runs image 222222222222", problem)

    def test_recreated_without_a_recorded_image(self):
        problem = reapply.entry_identity_problem(self.entry(image=None), container(id="new"))
        self.assertIn("doesn't record its image", problem)


class StateEntryTests(StateDir):
    def test_entry_records_settings_image_and_iface(self):
        entry = make_entry(container(), "inline", "both", "noqueue", True,
                           settings=asdict(inline()), iface="eth1")
        self.assertEqual((entry["image"], entry["iface"]), (IMAGE, "eth1"))
        self.assertEqual(entry["settings"]["up"]["delay"], "40ms")

    def test_new_apply_replaces_the_entry_of_a_recreated_container(self):
        save_state({"old": {"id": "old", "name": "test", "runtime": "podman",
                            "netns_inode": 7},
                    "other": {"id": "other", "name": "db", "runtime": "podman",
                              "netns_inode": 8}})
        plan = mock.Mock(prior_root_qdisc="noqueue", added_clsact=True)
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            cli._save_and_report(container(), "inline", "both", live(), plan,
                                 profile=inline(), iface=None)
        entries = load_state()
        self.assertEqual(sorted(entries), ["abc", "other"])
        self.assertEqual(entries["abc"]["settings"]["up"]["delay"], "40ms")


def ns(*names, all=False, dry_run=False):
    return argparse.Namespace(name=list(names), all=all, dry_run=dry_run,
                              connect="qemu:///system")


class ReapplyContainerTests(StateDir):
    def entry(self, **kw):
        entry = {"id": "abc", "name": "test", "runtime": "podman", "netns_inode": 42,
                 "profile": "inline", "direction": "both", "image": IMAGE, "iface": None,
                 "settings": asdict(inline()), "until": None,
                 "applied_at": "2026-12-01T00:00:00+00:00"}
        entry.update(kw)
        return entry

    def run_reapply(self, args, resolved=None, live_state=None, plan_error=None,
                    apply_ok=True, host=None, entries=None):
        if entries is not None:
            save_state(entries)
        resolve = mock.patch.object(
            cli, "resolve",
            side_effect=resolved if isinstance(resolved, (Exception, type(lambda: 0))) else None,
            return_value=resolved)
        with resolve, \
                mock.patch.object(cli, "build_apply_plan", side_effect=plan_error,
                                  return_value="plan") as plan, \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live",
                                  side_effect=live_state if isinstance(live_state, list) else None,
                                  return_value=live_state or live()), \
                mock.patch.object(cli, "inspect_host", return_value=host or HostLive()), \
                mock.patch.object(cli, "_print_plan"), \
                mock.patch.object(cli, "_apply_container", return_value=apply_ok) as apply, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            code = cli._reapply(args)
        return code, apply, plan, out.getvalue(), err.getvalue()

    def test_all_carries_on_after_an_entry_that_cannot_be_inspected(self):
        # #40: one entry whose interface is gone must not stop the others.
        entries = {"a1": self.entry(id="a1", name="a", netns_inode=1),
                   "b1": self.entry(id="b1", name="b", netns_inode=2, iface="eth9"),
                   "c1": self.entry(id="c1", name="c", netns_inode=3)}

        def resolved(name, _runtime, iface):
            return container(name=name, id=name + "1", netns_inode=99, iface=iface or "eth0")

        def inspect(_backend, iface):
            if iface == "eth9":
                raise CommandError(["tc"], 1, 'Cannot find device "eth9"')
            return live()
        with mock.patch.object(cli, "inspect_live", side_effect=inspect):
            save_state(entries)
            with mock.patch.object(cli, "resolve", side_effect=resolved), \
                    mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                    mock.patch.object(cli, "build_apply_plan", return_value="plan"), \
                    mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                    mock.patch.object(cli, "_apply_container", return_value=True) as apply, \
                    mock.patch("sys.stdout", new_callable=io.StringIO), \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as err:
                code = cli._reapply(ns(all=True))
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertEqual([c.args[0][0].name for c in apply.call_args_list], ["a", "c"])
        self.assertIn('b: cannot inspect eth9', err.getvalue())

    def test_needs_names_or_all(self):
        for args in (ns(), ns("test", all=True)):
            with self.assertRaises(WanshapeError):
                cli._reapply(args)

    def test_restarted_container_is_reapplied_with_the_saved_settings(self):
        restarted = container(netns_inode=99)
        code, apply, plan, _, _ = self.run_reapply(ns("test"), restarted,
                                                   entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        prep, args, profile, seconds = apply.call_args.args
        self.assertIs(prep[0], restarted)
        self.assertEqual((args.direction, profile.up.delay, seconds), ("both", "40ms", None))
        _, iface, direction, _, force = plan.call_args.args
        self.assertEqual((iface, direction, force), ("eth0", "both", False))

    def test_named_profile_from_an_older_entry(self):
        entry = self.entry(profile="3g", settings=None, image=None)
        code, apply, _, _, err = self.run_reapply(ns("test"), container(netns_inode=99),
                                                  entries={"abc": entry})
        self.assertEqual(code, 0)
        self.assertEqual(apply.call_args.args[2].name, "3g")
        self.assertIn("from the profiles file", err)

    def test_active_container_is_left_alone(self):
        code, apply, _, out, _ = self.run_reapply(ns("test"), container(),
                                                  live_state=live(shaped=True),
                                                  entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        apply.assert_not_called()
        self.assertIn("test: active; nothing to reapply", out)

    def test_reused_namespace_inode_without_shaping_is_stale(self):
        """The kernel can give the restarted container the same inode number."""
        code, apply, _, _, _ = self.run_reapply(ns("test"), container(),
                                                entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        apply.assert_called_once()

    def test_inline_without_saved_settings_is_refused_with_the_command(self):
        entry = self.entry(settings=None)
        code, apply, _, _, err = self.run_reapply(ns("test"), container(netns_inode=99),
                                                  entries={"abc": entry})
        self.assertEqual(code, 1)
        apply.assert_not_called()
        self.assertIn("not guessing", err)
        self.assertIn(f"`wanshape apply test {reapply.INLINE_PLACEHOLDER} --runtime podman`",
                      err)

    def test_recreated_with_another_image_is_refused(self):
        other = container(id="new", netns_inode=99, image="sha256:" + "2" * 64)
        code, apply, _, _, err = self.run_reapply(ns("test"), other,
                                                  entries={"abc": self.entry()})
        self.assertEqual(code, 1)
        apply.assert_not_called()
        self.assertIn("now runs image", err)
        self.assertIn("`wanshape apply test --delay 40ms --runtime podman`", err)

    def test_recreated_with_the_same_image_is_reapplied(self):
        code, apply, _, _, _ = self.run_reapply(
            ns("test"), container(id="new", netns_inode=99), entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        apply.assert_called_once()

    def test_timed_apply_is_refused(self):
        entry = self.entry(until=int(time.time()) + 600)
        code, apply, _, _, err = self.run_reapply(ns("test"), container(netns_inode=99),
                                                  entries={"abc": entry})
        self.assertEqual(code, 1)
        apply.assert_not_called()
        self.assertIn("--duration TIME", err)

    def test_not_running(self):
        code, apply, _, _, err = self.run_reapply(ns("test"), WanshapeError("no such container"),
                                                  entries={"abc": self.entry()})
        self.assertEqual(code, 1)
        apply.assert_not_called()
        self.assertIn("not running; start it", err)

    def test_ambiguous_name(self):
        code, _, _, _, err = self.run_reapply(
            ns("test"), WanshapeError("'test' is ambiguous"), entries={"abc": self.entry()})
        self.assertEqual(code, 1)
        self.assertIn("ambiguous", err)

    def test_conflicts_are_refused(self):
        stale = {"abc": self.entry()}
        code, apply, _, _, err = self.run_reapply(
            ns("test"), container(netns_inode=99), plan_error=ConflictError("foreign qdisc"),
            entries=stale)
        self.assertEqual(code, 1)
        self.assertIn("foreign qdisc", err)
        code, apply, _, _, err = self.run_reapply(
            ns("test"), container(netns_inode=99), live_state=live(shaped=True), entries=stale)
        self.assertEqual(code, 1)
        apply.assert_not_called()
        self.assertIn("no state entry for this namespace", err)

    def test_failed_apply(self):
        code, _, _, _, err = self.run_reapply(ns("test"), container(netns_inode=99),
                                              apply_ok=False, entries={"abc": self.entry()})
        self.assertEqual(code, 1)
        self.assertIn("reapply failed", err)

    def test_dry_run_changes_nothing(self):
        code, apply, _, out, _ = self.run_reapply(ns("test", dry_run=True),
                                                  container(netns_inode=99),
                                                  entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        apply.assert_not_called()
        self.assertIn("would re-apply inline to both", out)

    def test_all_only_touches_stale_targets(self):
        targets = {"test": container(netns_inode=99), "db": container(name="db", id="db1",
                                                                       netns_inode=50)}
        entries = {"abc": self.entry(),
                   "db1": self.entry(id="db1", name="db", netns_inode=50)}
        code, apply, _, out, _ = self.run_reapply(
            ns(all=True), lambda name, *_: targets[name], entries=entries,
            live_state=[live(shaped=True), live()])     # db, then test
        self.assertEqual(code, 0)
        apply.assert_called_once()
        self.assertEqual(apply.call_args.args[0][0].name, "test")
        self.assertNotIn("db", out)

    def test_all_with_nothing_stale(self):
        code, _, _, out, _ = self.run_reapply(ns(all=True), container(),
                                              live_state=live(shaped=True),
                                              entries={"abc": self.entry()})
        self.assertEqual(code, 0)
        self.assertIn("no stale targets", out)

    def test_unknown_name(self):
        code, _, _, _, err = self.run_reapply(ns("nosuch"), container(), entries={})
        self.assertEqual(code, 1)
        self.assertIn("no wanshape target by that name", err)

    def test_persisted_container_uses_the_follow_path(self):
        persist.remember(container(), load_profiles()["3g"], "both", None)
        with mock.patch.object(cli, "_reapply_persisted",
                               return_value=("waiting", "w")) as persisted, \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(cli._reapply(ns("test", dry_run=True)), 1)
        self.assertEqual(persisted.call_args.args, (persist.load()["test"], True))
        self.assertIn("not running; start it first", err.getvalue())


class ReapplySlotTests(StateDir):
    def host(self, slot, exists=False):
        return HostLive(slots={slot.slot: slot},
                        ifaces={slot.iface: IfaceState(exists=exists)})

    def vm_slot(self, **kw):
        values = dict(slot=0, name="vm1", profile="3g", iface="vnet0", ports=[],
                      direction="both", added_clsact=True, kind="vm", mac="52:54:00:00:00:01")
        values.update(kw)
        return HostSlot(**values)

    def run_slot(self, slot, exists=False, vm=None, saved=None, code=0, dry_run=False):
        resolve_vm = mock.patch.object(
            cli, "resolve_vm", side_effect=vm if isinstance(vm, Exception) else None,
            return_value=vm)
        with resolve_vm as resolved, \
                mock.patch.object(cli, "inspect_host", return_value=self.host(slot, exists)), \
                mock.patch.object(cli.vmhook, "load", return_value=saved or {}), \
                mock.patch.object(cli, "host_lock"), \
                mock.patch.object(cli, "_plan_and_run_vms", return_value=code) as run, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            result = cli._reapply(ns(slot.name, dry_run=dry_run))
        return result, resolved, run, out.getvalue(), err.getvalue()

    def test_restarted_vm_is_reapplied_on_its_new_tap(self):
        tap = VmInterface(device="vnet5", type="network", source="default", model="virtio",
                          mac="52:54:00:00:00:01")
        code, resolved, run, _, _ = self.run_slot(self.vm_slot(), vm=tap)
        self.assertEqual(code, 0)
        self.assertEqual(resolved.call_args.args, ("vm1", "qemu:///system", "52:54:00:00:00:01"))
        args, profile, seconds, _, vms = run.call_args.args
        self.assertEqual((args.direction, profile.name, seconds, vms),
                         ("both", "3g", None, [("vm1", tap)]))

    def test_persisted_vm_uses_its_saved_settings(self):
        tap = VmInterface("vnet5", "network", "default", "virtio", "52:54:00:00:00:01")
        saved = {"vm1": {"profile": asdict(inline()), "direction": "both",
                         "mac": "52:54:00:00:00:01"}}
        code, _, run, _, _ = self.run_slot(self.vm_slot(profile="inline"), vm=tap, saved=saved)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[1].up.delay, "40ms")

    def test_inline_vm_uses_the_settings_saved_at_apply(self):
        tap = VmInterface("vnet5", "network", "default", "virtio", "52:54:00:00:00:01")
        reapply.remember_host("vm1", inline())
        code, _, run, _, _ = self.run_slot(self.vm_slot(profile="inline"), vm=tap)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[1].up.delay, "40ms")

    def test_active_vm_is_left_alone(self):
        code, resolved, run, out, _ = self.run_slot(self.vm_slot(), exists=True)
        self.assertEqual(code, 0)
        run.assert_not_called()
        self.assertIn("active; nothing to reapply", out)

    def test_inline_vm_without_saved_settings_is_refused(self):
        code, _, run, _, err = self.run_slot(self.vm_slot(profile="inline"))
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertIn(f"`sudo wanshape apply-vm vm1 --mac 52:54:00:00:00:01 "
                      f"{reapply.INLINE_PLACEHOLDER}`", err)

    def test_vm_not_running(self):
        code, _, run, _, err = self.run_slot(self.vm_slot(),
                                             vm=WanshapeError("vm1 is not running"))
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertIn("start the VM", err)

    def test_timed_vm_is_refused(self):
        code, _, run, _, err = self.run_slot(self.vm_slot(until=int(time.time()) + 60))
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertIn("--duration TIME", err)

    def test_host_mode_target_gets_the_command(self):
        slot = HostSlot(slot=0, name="pbx", profile="3g", iface="wg0",
                        ports=parse_ports("5060"), direction="both", added_clsact=True)
        code, _, run, _, err = self.run_slot(slot)
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertIn("interface wg0 is gone", err)
        self.assertIn("`sudo wanshape apply-host pbx --ports 5060 --iface wg0 --profile 3g`", err)

    def test_failed_vm_apply(self):
        tap = VmInterface("vnet5", "network", "default", "virtio", "52:54:00:00:00:01")
        code, _, _, _, err = self.run_slot(self.vm_slot(), vm=tap, code=1)
        self.assertEqual(code, 1)
        self.assertIn("reapply failed", err)


class ParserTests(unittest.TestCase):
    def test_reapply_arguments(self):
        args = cli._parser().parse_args(["reapply", "a,b", "--dry-run", "-c", "qemu:///session"])
        self.assertEqual((args.name, args.dry_run, args.connect, args.all),
                         (["a,b"], True, "qemu:///session", False))


class StatusNamesTests(StateDir):
    def test_named_recreated_container_shows_stale(self):
        from tests.test_persist import StatusTests
        entries = {"old": {"id": "old", "name": "test", "runtime": "podman", "netns_inode": 7,
                           "profile": "3g", "direction": "both"}}
        helper = StatusTests("test_unpersisted_restart_is_still_stale")
        code, raw = helper.status(container(), live(), entries, True, names=["test"])
        record, = json.loads(raw)["targets"]
        self.assertEqual((code, record["state"]), (0, "stale"))
        _, text = helper.status(container(), live(), entries, False, names=["test"])
        self.assertIn("`wanshape reapply test`", text)

    def test_reused_namespace_inode_without_shaping_shows_stale(self):
        from tests.test_persist import StatusTests
        entries = {"old": {"id": "old", "name": "test", "runtime": "podman", "netns_inode": 42,
                           "profile": "3g", "direction": "both"}}
        helper = StatusTests("test_unpersisted_restart_is_still_stale")
        _, raw = helper.status(container(), live(), entries, True, names=["test"])
        self.assertEqual(json.loads(raw)["targets"][0]["state"], "stale")
        _, raw = helper.status(container(), live(shaped=True), entries, True, names=["test"])
        self.assertEqual(json.loads(raw)["targets"][0]["state"], "active")


class HostSettingsTests(StateDir):
    def test_remember_and_forget(self):
        reapply.remember_host("vm1", inline())
        slot = HostSlot(slot=0, name="vm1", profile="inline", iface="vnet0", ports=[],
                        direction="both", added_clsact=True, kind="vm")
        self.assertEqual(reapply.host_settings(slot)["up"]["delay"], "40ms")
        self.assertTrue(str(reapply.settings_path()).startswith(self.tmp.name))
        # Settings for another profile than the slot shows are not used.
        self.assertIsNone(reapply.host_settings(replace(slot, profile="3g")))
        reapply.forget_host("vm1")
        reapply.forget_host("vm1")
        self.assertIsNone(reapply.host_settings(slot))

    def test_clear_host_forgets_the_settings(self):
        slot = HostSlot(slot=0, name="pbx", profile="inline", iface="eth0",
                        ports=parse_ports("5060"), direction="both", added_clsact=True)
        reapply.remember_host("pbx", inline())
        host = HostLive(slots={0: slot}, ifaces={"eth0": IfaceState()})
        args = argparse.Namespace(all=False, dry_run=False)
        with mock.patch.object(cli, "inspect_host", return_value=host), \
                mock.patch.object(cli, "HostBackend"), \
                mock.patch.object(cli, "build_host_clear", return_value=[]), \
                mock.patch.object(cli, "run_plan"), \
                mock.patch.object(cli, "require_root"), \
                mock.patch.object(cli.vmhook, "load", return_value={}), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            cli._clear_host_locked(args, ["pbx"])
        self.assertEqual(reapply.load_host_settings(), {})
