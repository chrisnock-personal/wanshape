import json
import unittest

import tests  # noqa: F401  (stubbed timers, throw-away state directory)
from wanshape.errors import ConflictError, UnsupportedTarget, WanshapeError
from wanshape.host import HostLive, HostSlot, IfaceState, build_host_apply, parse_alias, parse_ports
from wanshape.profiles import load_profiles
from wanshape.vm import (
    check_tap_mac,
    choose_interface,
    parse_domiflist,
    parse_user_network,
    resolve_vm,
)

# `virsh -q domiflist` as printed by libvirt 11 on the laptop (direct) plus tap cases.
DIRECT = " -   direct   enp0s13f0u1u2c2   e1000   00:0c:29:85:e5:1d\n"
TWO = (" vnet3   network   default   virtio   52:54:00:aa:bb:01\n"
       " vnet4   bridge    br0       virtio   52:54:00:aa:bb:02\n")


class DomiflistTests(unittest.TestCase):
    def test_parse(self):
        [one] = parse_domiflist(DIRECT)
        self.assertEqual((one.device, one.type, one.source), ("-", "direct", "enp0s13f0u1u2c2"))
        self.assertEqual(len(parse_domiflist(TWO)), 2)

    def test_header_lines_ignored(self):
        text = (" Interface   Type      Source    Model    MAC\n"
                "-------------------------------------------------------\n" + TWO)
        self.assertEqual([i.device for i in parse_domiflist(text)], ["vnet3", "vnet4"])

    def test_direct_is_macvtap(self):
        from wanshape.vm import device_kind
        running = parse_domiflist(" macvtap3   direct   wsdummy0   virtio   52:54:00:7d:17:9c\n")
        chosen = choose_interface("m2", running)
        self.assertEqual((chosen.device, device_kind(chosen.type)), ("macvtap3", "macvtap"))
        with self.assertRaises(WanshapeError):   # not running: no device yet
            choose_interface("freepbx", parse_domiflist(DIRECT))

    def test_user_networking_refused(self):
        ifaces = parse_domiflist(" -   user   -   virtio   52:54:00:00:00:01\n")
        with self.assertRaises(UnsupportedTarget):
            choose_interface("vm", ifaces)

    def test_several_need_mac(self):
        with self.assertRaises(WanshapeError):
            choose_interface("vm", parse_domiflist(TWO))
        self.assertEqual(choose_interface("vm", parse_domiflist(TWO), "52:54:00:AA:BB:02").device,
                         "vnet4")

    def test_not_running(self):
        ifaces = parse_domiflist(" -   network   default   virtio   52:54:00:00:00:01\n")
        with self.assertRaises(WanshapeError):
            choose_interface("vm", ifaces)

    def test_tap_mac_check(self):
        def ok(args):
            return json.dumps([{"address": "fe:54:00:aa:bb:01"}])

        def other(args):
            return json.dumps([{"address": "fe:54:00:99:99:99"}])

        check_tap_mac("vnet3", "52:54:00:aa:bb:01", run=ok)
        with self.assertRaises(WanshapeError):
            check_tap_mac("vnet3", "52:54:00:aa:bb:01", run=other)
        with self.assertRaises(WanshapeError):
            check_tap_mac("vnet3", "52:54:00:aa:bb:01", run=lambda args: "")

    def test_resolve_uses_uri(self):
        calls = []

        def virsh(uri, *args):
            calls.append((uri, args))
            return " vnet3   network   default   virtio   52:54:00:aa:bb:01\n"

        import wanshape.vm as vm
        original = vm.check_tap_mac
        vm.check_tap_mac = lambda device, mac: None
        try:
            self.assertEqual(resolve_vm("web", "qemu:///session", virsh=virsh).device, "vnet3")
        finally:
            vm.check_tap_mac = original
        self.assertEqual(calls, [("qemu:///session", ("domiflist", "web"))])


class MacvtapPlanTests(unittest.TestCase):
    def test_macvtap_hooks_run_like_a_container_interface(self):
        plan = build_host_apply("m2", load_profiles()["3g"], [], "macvtap3", "both", HostLive(),
                                kind="vm", device="macvtap")
        f = {c[5]: c[-1] for c in plan.commands if c[:3] == ["tc", "filter", "add"]}
        self.assertEqual(f, {"egress": "wsh0up", "ingress": "wsh0dn"})
        alias = next(c[-1] for c in plan.commands if "alias" in c)
        self.assertEqual(parse_alias(0, alias).device, "macvtap")

    def test_macvtap_mac_is_the_guest_mac(self):
        same = lambda args: json.dumps([{"address": "52:54:00:7d:17:9c"}])  # noqa: E731
        check_tap_mac("macvtap3", "52:54:00:7d:17:9c", run=same)


class VmPlanTests(unittest.TestCase):
    def plan(self, direction="both", live=None):
        return build_host_apply("web", load_profiles()["3g"], [], "vnet3", direction,
                                live or HostLive(), kind="vm")

    def filters(self, plan):
        return [c for c in plan.commands if c[:3] == ["tc", "filter", "add"]]

    def test_tap_hooks_are_reversed(self):
        f = self.filters(self.plan())
        self.assertEqual(len(f), 2)
        by_hook = {c[5]: c for c in f}
        self.assertIn("matchall", by_hook["ingress"])
        self.assertEqual(by_hook["ingress"][-1], "wsh0up")   # from the VM = its upload
        self.assertEqual(by_hook["egress"][-1], "wsh0dn")    # to the VM = its download

    def test_direction(self):
        [only] = self.filters(self.plan("egress"))
        self.assertEqual((only[5], only[-1]), ("ingress", "wsh0up"))

    def test_alias_round_trip(self):
        alias = next(c[-1] for c in self.plan().commands if "alias" in c)
        slot = parse_alias(0, alias)
        self.assertEqual((slot.kind, slot.name, slot.ports, slot.iface), ("vm", "web", [], "vnet3"))

    def test_ports_not_allowed(self):
        with self.assertRaises(WanshapeError):
            build_host_apply("web", load_profiles()["3g"], parse_ports("5060"), "vnet3",
                             "both", HostLive(), kind="vm")

    def test_device_already_shaped(self):
        other = HostSlot(0, "x", "3g", "vnet3", parse_ports("5060"), "both", True)
        with self.assertRaises(ConflictError):
            self.plan(live=HostLive(slots={0: other}, ifbs={"wsh0up", "wsh0dn"}))

    def test_ingress_qdisc_conflict(self):
        live = HostLive(ifaces={"vnet3": IfaceState(ingress_qdisc=True)})
        with self.assertRaises(ConflictError):
            self.plan(live=live)

    def test_restart_moves_to_new_device(self):
        old = HostSlot(0, "web", "3g", "vnet3", [], "both", True, kind="vm")
        live = HostLive(slots={0: old}, ifbs={"wsh0up", "wsh0dn"},
                        ifaces={"vnet3": IfaceState(exists=False)})
        plan = build_host_apply("web", load_profiles()["4g"], [], "vnet7", "both", live,
                                kind="vm")
        self.assertEqual(plan.slot.iface, "vnet7")
        self.assertFalse(any(c[:3] == ["tc", "filter", "del"] for c in plan.commands))
        self.assertIn(["ip", "link", "del", "wsh0up"], plan.commands)


# `virsh dumpxml` of a defined (never started) qemu:///session domain with a passt
# user interface, as libvirt 12.6 writes it: portForward ranges and the backend.
USER_XML = """<domain type='qemu'><name>wsprobe-user</name><devices>
  <interface type='user'>
    <mac address='52:54:00:00:00:01'/>
    <portForward proto='tcp'><range start='2222' to='22'/></portForward>
    <portForward proto='udp'><range start='5060' end='5062'/></portForward>
    <model type='virtio'/>
    <backend type='passt'/>
  </interface>
</devices></domain>"""

BARE_USER_XML = """<domain type='qemu'><name>plain</name><devices>
  <interface type='user'>
    <mac address='52:54:00:00:00:01'/>
    <model type='virtio'/>
  </interface>
</devices></domain>"""

USER_LINE = " -   user   -   virtio   52:54:00:00:00:01\n"


class UserNetworkingTests(unittest.TestCase):
    def refusal(self, xml_text=None, unreadable=False, mac=None):
        ifaces = parse_domiflist(USER_LINE)
        network = None
        if xml_text is not None:
            network = lambda iface: parse_user_network(xml_text, iface.mac)  # noqa: E731
        if unreadable:
            network = lambda iface: None  # noqa: E731
        with self.assertRaises(UnsupportedTarget) as caught:
            choose_interface("vm", ifaces, mac, network=network)
        self.assertEqual(caught.exception.exit_code, 2)
        return str(caught.exception)

    def test_refusal_gives_the_host_mode_command_for_listed_ports(self):
        message = self.refusal(USER_XML)
        self.assertIn("user-mode networking", message)
        self.assertIn("tcp 2222, udp 5060-5062", message)
        self.assertIn("wanshape apply-host --ports 2222,5060-5062 vm", message)

    def test_no_forwards_guesses_no_ports(self):
        message = self.refusal(BARE_USER_XML)
        self.assertIn("forwards no host ports", message)
        self.assertIn("won't guess", message)
        self.assertIn("apply-host --ports PORTS vm", message)
        self.assertIn("apply-host --peer ADDRESS vm", message)
        self.assertNotIn("--ports 2", message)

    def test_unreadable_xml_says_so_and_guesses_nothing(self):
        message = self.refusal(unreadable=True)
        self.assertIn("couldn't read the VM's XML", message)
        self.assertIn("virsh -c qemu:///system dumpxml vm", message)
        self.assertNotIn("apply-host --ports 2", message)

    def test_refusal_without_xml_callable_still_exits_2(self):
        with self.assertRaises(UnsupportedTarget):
            choose_interface("vm", parse_domiflist(USER_LINE))

    def test_parse_reads_passt_and_forwards(self):
        net = parse_user_network(USER_XML, "52:54:00:00:00:01")
        self.assertTrue(net.passt)
        self.assertEqual([(f.proto, f.ports, f.guest) for f in net.forwards],
                         [("tcp", "2222", "22"), ("udp", "5060-5062", "")])

    def test_parse_plain_user_interface_has_no_passt_and_no_forwards(self):
        net = parse_user_network(BARE_USER_XML, "52:54:00:00:00:01")
        self.assertFalse(net.passt)
        self.assertEqual(net.forwards, [])

    def test_parse_picks_the_interface_with_the_chosen_mac(self):
        two = ("<domain><devices>"
               "<interface type='user'><mac address='52:54:00:00:00:09'/>"
               "<portForward proto='tcp'><range start='8080' to='80'/></portForward></interface>"
               "<interface type='user'><mac address='52:54:00:00:00:01'/>"
               "<portForward proto='tcp'><range start='2222' to='22'/></portForward></interface>"
               "</devices></domain>")
        net = parse_user_network(two, "52:54:00:00:00:01")
        self.assertEqual([f.ports for f in net.forwards], ["2222"])

    def test_bad_xml_is_unknown_not_empty(self):
        self.assertIsNone(parse_user_network("<domain", "52:54:00:00:00:01"))

    def test_resolve_reads_xml_only_for_user_interfaces(self):
        calls = []

        def virsh(uri, *args):
            calls.append((uri, args))
            if args[0] == "dumpxml":
                return USER_XML
            return USER_LINE

        with self.assertRaises(UnsupportedTarget) as caught:
            resolve_vm("vm", "qemu:///session", virsh=virsh)
        self.assertEqual(caught.exception.exit_code, 2)
        self.assertIn("wanshape apply-host --ports 2222,5060-5062 vm", str(caught.exception))
        self.assertEqual(calls, [("qemu:///session", ("domiflist", "vm")),
                                 ("qemu:///session", ("dumpxml", "vm"))])

    def test_tap_resolve_never_reads_xml(self):
        calls = []

        def virsh(uri, *args):
            calls.append(args)
            return " vnet3   network   default   virtio   52:54:00:aa:bb:01\n"

        import wanshape.vm as vm
        original = vm.check_tap_mac
        vm.check_tap_mac = lambda device, mac: None
        try:
            self.assertEqual(resolve_vm("web", virsh=virsh).device, "vnet3")
        finally:
            vm.check_tap_mac = original
        self.assertEqual(calls, [("domiflist", "web")])

    def test_cli_apply_vm_on_user_networking_exits_2(self):
        import contextlib
        import io

        import wanshape.vm as vm
        from wanshape.cli import main

        def fake(uri, *args):
            return USER_XML if args[0] == "dumpxml" else USER_LINE

        original = vm._virsh
        vm._virsh = fake
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                code = main(["apply-vm", "vm", "--delay", "10ms", "--dry-run"])
        finally:
            vm._virsh = original
        self.assertEqual(code, 2)
        self.assertIn("wanshape apply-host --ports 2222,5060-5062 vm", err.getvalue())


if __name__ == "__main__":
    unittest.main()
