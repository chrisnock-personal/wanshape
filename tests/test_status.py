import argparse
import io
import json
import unittest
from unittest import mock

from tests.fakes import FakeBackend
from tests.test_cli import target
from wanshape import cli
from wanshape.host import HostLive, HostSlot, IfaceState, parse_ports
from wanshape.inspector import LiveState
from wanshape.status import container_record, host_record


def live(egress=True, ingress=True):
    return LiveState(
        root_kind="netem" if egress else "noqueue",
        root_handle="5753:" if egress else "0:",
        clsact=ingress,
        our_filter=ingress,
        ifb=ingress,
    )


def slot():
    return HostSlot(
        slot=0, name="sip", profile="lossy-sip", iface="eth1",
        ports=parse_ports("5060,10000-10010"), direction="both", added_clsact=True,
        remote_ports=parse_ports("8088"), peer="192.0.2.10", until=123456,
    )


def status_args(**kw):
    values = dict(container=[], all=False, prune=False, json=True)
    values.update(kw)
    return argparse.Namespace(**values)


class StatusRecordTests(unittest.TestCase):
    def test_container_active_and_stale(self):
        entry = {"profile": "3g", "direction": "egress", "netns_inode": 7,
                 "until": 12345}
        record = container_record(target(), entry, live(ingress=False))
        self.assertEqual(record["mode"], "container")
        self.assertEqual(record["interface"], "eth0")
        self.assertEqual(record["state"], "stale")
        self.assertTrue(record["stale"])
        self.assertTrue(record["active"])
        self.assertEqual(record["shaping"], {"egress": True, "ingress": False})
        self.assertEqual(record["until"], 12345)

    def test_container_unshaped(self):
        entry = {"profile": "3g", "netns_inode": 42}
        record = container_record(target(), entry, live(egress=False, ingress=False))
        self.assertEqual(record["state"], "unshaped")
        self.assertFalse(record["active"])
        self.assertFalse(record["stale"])

    def test_host_ports_and_peer(self):
        record = host_record(slot(), gone=False)
        self.assertEqual(record["mode"], "host")
        self.assertEqual(record["ports"], ["5060", "10000-10010"])
        self.assertEqual(record["remote_ports"], ["8088"])
        self.assertEqual(record["peer"], "192.0.2.10")
        self.assertEqual(record["ifbs"], {"egress": "wsh0up", "ingress": "wsh0dn"})
        self.assertEqual(record["state"], "active")

    def test_vm_device_and_stale(self):
        vm = slot()
        vm.kind = "vm"
        vm.ports = []
        vm.iface = "vnet0"
        record = host_record(vm, gone=True)
        self.assertEqual(record["mode"], "vm")
        self.assertEqual(record["device"], "vnet0")
        self.assertEqual(record["state"], "stale")
        self.assertFalse(record["active"])
        self.assertEqual(record["shaping"], {"egress": False, "ingress": False})


class StatusJsonCliTests(unittest.TestCase):
    def run_status(self, args, host_live=None, container_live=None, entries=None):
        host_live = host_live or HostLive()
        container_live = container_live or live()
        with mock.patch.object(cli, "load_state", return_value=entries or {}), \
                mock.patch.object(cli, "resolve", return_value=target()), \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live", return_value=container_live), \
                mock.patch.object(cli, "inspect_host", return_value=host_live), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._Commands.status(args)
        return code, out.getvalue(), err.getvalue()

    def test_json_covers_host_vm_and_container(self):
        host_live = HostLive(slots={0: slot()}, ifaces={"eth1": IfaceState(exists=True)})
        entry = {"abc": {"id": "abc", "name": "test", "runtime": "podman",
                          "netns_inode": 42, "profile": "3g", "direction": "both"}}
        code, output, _ = self.run_status(status_args(), host_live, entries=entry)
        self.assertEqual(code, 0)
        document = json.loads(output)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual([r["mode"] for r in document["targets"]], ["host", "container"])
        self.assertEqual(document["targets"][0]["ports"], ["5060", "10000-10010"])
        self.assertEqual(document["targets"][1]["state"], "active")

    def test_named_missing_target_is_an_error_and_stdout_stays_json(self):
        with mock.patch.object(cli, "resolve", side_effect=cli.WanshapeError("missing")), \
                mock.patch.object(cli, "load_state", return_value={}), \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._Commands.status(status_args(container=["missing"]))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out.getvalue()), {"schema_version": 1, "targets": []})
        self.assertIn("no wanshape shaping", err.getvalue())

    def test_text_output_is_unchanged(self):
        entry = {"abc": {"id": "abc", "name": "test", "netns_inode": 7, "profile": "3g"}}
        with mock.patch.object(cli, "load_state", return_value=entry), \
                mock.patch.object(cli, "resolve", return_value=target()), \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live", return_value=live()), \
                mock.patch.object(cli, "stats", return_value="tc stats"), \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._Commands.status(status_args(json=False))
        self.assertEqual(code, 0)
        self.assertEqual(
            out.getvalue(),
            "test: profile=3g egress=on ingress=on STALE (container recreated; "
            "`wanshape reapply test`)\ntc stats\n",
        )

    def test_parser_keeps_json_opt_in(self):
        self.assertFalse(cli._parser().parse_args(["status"]).json)
        self.assertTrue(cli._parser().parse_args(["status", "--json"]).json)


def watch_args(**kw):
    values = dict(container=[], all=False, prune=False, json=False, watch=True,
                  interval="1s", count=None)
    values.update(kw)
    return argparse.Namespace(**values)


class StatusWatchTests(unittest.TestCase):
    def watch(self, args, once_codes=None, interrupt_after=None):
        calls = []
        codes = iter(once_codes or [])

        def once(a, compact=False):
            calls.append((a.prune, compact))
            print(f"snapshot {len(calls)}")
            return next(codes, 0)

        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if interrupt_after is not None and len(sleeps) >= interrupt_after:
                raise KeyboardInterrupt

        with mock.patch.object(cli, "_status_once", side_effect=once), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._status_watch(args, sleep=sleep, clock=lambda _: "12:00:00")
        return code, calls, sleeps, out.getvalue()

    def test_refreshes_until_count(self):
        code, calls, sleeps, out = self.watch(watch_args(count=3, interval="500ms"))
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(out.count("wanshape status --watch, every 500ms (12:00:00"), 3)
        self.assertIn("snapshot 3", out)

    def test_ctrl_c_exits_zero(self):
        code, calls, _, _ = self.watch(watch_args(), interrupt_after=2)
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)

    def test_ctrl_c_during_a_refresh_exits_zero(self):
        with mock.patch.object(cli, "_status_once", side_effect=KeyboardInterrupt), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(cli._status_watch(watch_args(), sleep=lambda _: None), 0)

    def test_prune_runs_once(self):
        _, calls, _, _ = self.watch(watch_args(prune=True, count=3))
        self.assertEqual([prune for prune, _ in calls], [True, False, False])

    def test_missing_named_target_stops_with_its_exit_code(self):
        code, calls, sleeps, _ = self.watch(watch_args(container=["nope"]), once_codes=[1])
        self.assertEqual(code, 1)
        self.assertEqual((len(calls), sleeps), (1, []))

    def test_json_is_one_compact_document_per_refresh_without_headers(self):
        code, calls, _, out = self.watch(watch_args(json=True, count=2))
        self.assertEqual(code, 0)
        self.assertTrue(all(compact for _, compact in calls))
        self.assertNotIn("--watch", out)

    def test_json_watch_lines_parse(self):
        with mock.patch.object(cli, "load_state", return_value={}), \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._status_watch(watch_args(json=True, count=2), sleep=lambda _: None)
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual([json.loads(line) for line in lines],
                         [{"schema_version": 1, "targets": []}] * 2)

    def test_watch_reads_live_counters_each_refresh(self):
        entry = {"abc": {"id": "abc", "name": "test", "netns_inode": 42, "profile": "3g"}}
        counters = iter(["Sent 100 bytes", "Sent 900 bytes"])
        with mock.patch.object(cli, "load_state", return_value=entry), \
                mock.patch.object(cli, "resolve", return_value=target()), \
                mock.patch.object(cli, "get_backend", return_value=FakeBackend()), \
                mock.patch.object(cli, "inspect_live", return_value=live()), \
                mock.patch.object(cli, "stats", side_effect=lambda *_: next(counters)), \
                mock.patch.object(cli, "inspect_host", return_value=HostLive()), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = cli._status_watch(watch_args(count=2), sleep=lambda _: None)
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertLess(text.index("Sent 100 bytes"), text.index("Sent 900 bytes"))

    def test_interval_parsing(self):
        self.assertEqual(cli._parse_interval("2"), 2)
        self.assertEqual(cli._parse_interval("1.5s"), 1.5)
        self.assertEqual(cli._parse_interval("250ms"), 0.25)
        self.assertEqual(cli._parse_interval("1m"), 60)
        for bad in ("fast", "100ms", "-1s", ""):
            with self.assertRaises(cli.WanshapeError):
                cli._parse_interval(bad)

    def test_count_needs_watch_and_parser_defaults(self):
        args = cli._parser().parse_args(["status"])
        self.assertFalse(args.watch)
        self.assertEqual(args.interval, "2s")
        self.assertEqual(cli.main(["status", "--count", "2"]), 1)


if __name__ == "__main__":
    unittest.main()
