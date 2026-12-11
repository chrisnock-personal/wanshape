"""VM mode: find a libvirt VM's host-side network device.

A libvirt VM on a `network` or `bridge` interface (and `ethernet`) is
connected by a tap device on the host, vnetN. wanshape shapes the whole tap
through the host-mode engine (host.py, kind="vm").

A `direct` interface is a macvtap device, also on the host. Its hooks run the
other way round from a tap's (measured: docs/SPIKE-RESULTS.md), which the
host-mode engine handles with `device="macvtap"`.

Not supported:
- `user` / passt (typical for qemu:///session): there is no host device; the
  VM's traffic leaves from host sockets. The refusal says which host ports its
  `<portForward>` entries open and gives the `apply-host --ports` command for
  them. Ports that libvirt doesn't list are never guessed.
"""

from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Callable, Sequence

from .errors import PrerequisiteError, UnsupportedTarget, WanshapeError

DEFAULT_URI = "qemu:///system"
TAP_TYPES = ("network", "bridge", "ethernet")
MACVTAP_TYPES = ("direct",)
USER_TYPES = ("user",)


def device_kind(iface_type: str) -> str:
    return "macvtap" if iface_type in MACVTAP_TYPES else "tap"


@dataclass
class VmInterface:
    device: str  # host-side device, "-" when the VM isn't running
    type: str
    source: str
    model: str
    mac: str


@dataclass
class HostForward:
    """A host port range libvirt forwards into a user-mode interface."""
    proto: str   # "tcp" or "udp"
    ports: str   # host ports as apply-host --ports takes them: "2222" or "5060-5062"
    guest: str   # the guest port the range goes to ("to" in libvirt), or ""


@dataclass
class UserNetwork:
    passt: bool                  # the interface uses the passt backend
    forwards: list[HostForward]  # empty when the VM forwards no ports


def parse_user_network(xml_text: str, mac: str) -> UserNetwork | None:
    """The user-mode interface with this MAC from `virsh dumpxml`; None if the XML doesn't parse.

    Only the interface's own <portForward> ranges are read. The VM's outbound
    traffic uses ephemeral ports, which the XML doesn't name, so it isn't guessed.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    interfaces = [el for el in root.iter("interface") if el.get("type") in USER_TYPES]

    def mac_of(el: ET.Element) -> str:
        node = el.find("mac")
        return (node.get("address") or "").lower() if node is not None else ""

    matches = [el for el in interfaces if mac_of(el) == mac.lower()] or interfaces[:1]
    if not matches:
        return UserNetwork(passt=False, forwards=[])
    el = matches[0]
    backend = el.find("backend")
    forwards: list[HostForward] = []
    for forward in el.findall("portForward"):
        for rng in forward.findall("range"):
            start = rng.get("start") or ""
            end = rng.get("end") or start
            if not (start.isdigit() and end.isdigit()):
                continue
            ports = start if start == end else f"{start}-{end}"
            forwards.append(HostForward(forward.get("proto") or "", ports, rng.get("to") or ""))
    return UserNetwork(passt=backend is not None and backend.get("type") == "passt",
                       forwards=forwards)


def user_refusal(domain: str, iface: VmInterface, network: UserNetwork | None,
                 uri: str = DEFAULT_URI) -> str:
    """Why apply-vm can't shape a user-mode interface, and the host-mode command to use."""
    head = (f"VM {domain!r} uses user-mode networking ({iface.mac}), which has no host "
            "device, so apply-vm can't shape it.")
    if network is None:
        return (head + f"\nwanshape couldn't read the VM's XML, so it doesn't know which host "
                f"ports carry its traffic and won't guess. Check its <portForward> entries with "
                f"`virsh -c {uri} dumpxml {domain}`, then run `wanshape apply-host --ports "
                f"PORTS {domain}` with the host ports they list.")
    if network.forwards:
        ports = ",".join(sorted({f.ports for f in network.forwards},
                                key=lambda p: int(p.split("-")[0])))
        listed = ", ".join(f"{f.proto} {f.ports}" for f in network.forwards)
        return (head + f"\nIts portForward entries forward these host ports to it: {listed}.\n"
                f"Shape them in host mode instead: wanshape apply-host --ports {ports} {domain}\n"
                "(the name is only a label here; add --iface NAME if the forwards arrive on "
                "another host interface)")
    return (head + "\nIt forwards no host ports, so wanshape doesn't know which host ports "
            "carry its traffic and won't guess.\n"
            f"Add a portForward to it (`virsh -c {uri} edit {domain}`), then run "
            f"`wanshape apply-host --ports PORTS {domain}`.\n"
            f"To shape its traffic to one server instead: wanshape apply-host --peer ADDRESS "
            f"{domain}\n"
            "(this also shapes the host's own traffic, and any other VM's or container's, "
            "to that address)")


def parse_domiflist(text: str) -> list[VmInterface]:
    """Parse `virsh -q domiflist` (no header lines)."""
    result: list[VmInterface] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 5 and fields[0] != "Interface" and not fields[0].startswith("-" * 3):
            result.append(VmInterface(*fields))
    return result


def _virsh(uri: str, *args: str) -> str:
    try:
        result = subprocess.run(["virsh", "-c", uri, "-q", *args],
                                text=True, capture_output=True)
    except FileNotFoundError as exc:
        raise PrerequisiteError("virsh not found: VM mode needs libvirt's client") from exc
    if result.returncode != 0:
        raise WanshapeError(f"virsh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def choose_interface(domain: str, interfaces: Sequence[VmInterface],
                     mac: str | None = None,
                     network: Callable[[VmInterface], UserNetwork | None] | None = None,
                     uri: str = DEFAULT_URI) -> VmInterface:
    if mac:
        matches = [i for i in interfaces if i.mac.lower() == mac.lower()]
        if not matches:
            raise WanshapeError(
                f"VM {domain!r} has no interface with MAC {mac}; it has "
                + ", ".join(i.mac for i in interfaces)
            )
        chosen = matches[0]
    elif len(interfaces) == 1:
        chosen = interfaces[0]
    elif not interfaces:
        raise UnsupportedTarget(f"VM {domain!r} has no network interfaces")
    else:
        raise WanshapeError(
            f"VM {domain!r} has {len(interfaces)} interfaces; pick one with --mac: "
            + ", ".join(f"{i.mac} ({i.type} {i.source})" for i in interfaces)
        )
    if chosen.type in USER_TYPES:
        details = network(chosen) if network else None
        raise UnsupportedTarget(user_refusal(domain, chosen, details, uri))
    if chosen.type not in TAP_TYPES + MACVTAP_TYPES:
        raise UnsupportedTarget(
            f"VM {domain!r} uses a {chosen.type!r} interface with no host-side device; "
            "use `wanshape apply-host --ports ...` for the ports it forwards"
        )
    if chosen.device in ("-", ""):
        raise WanshapeError(f"VM {domain!r} is not running (its interface has no device)")
    return chosen


def check_tap_mac(device: str, guest_mac: str,
                  run: Callable[[list[str]], str] | None = None) -> None:
    """libvirt gives a tap the guest's MAC with the first byte set to fe; a
    macvtap device has the guest's MAC itself.

    Checking it guards against a vnetN/macvtapN name that now belongs to another VM.
    """
    run = run or (lambda args: subprocess.run(args, text=True, capture_output=True).stdout)
    try:
        link = json.loads(run(["ip", "-j", "link", "show", "dev", device]) or "[]")
    except json.JSONDecodeError:
        link = []
    if not link:
        raise WanshapeError(f"host device {device} doesn't exist (did the VM just restart?)")
    tap_mac = str(link[0].get("address", "")).lower()
    expected = "fe" + guest_mac.lower()[2:]
    if tap_mac not in (expected, guest_mac.lower()):
        raise WanshapeError(
            f"{device} has MAC {tap_mac}, not the {expected} libvirt gives this VM's tap; "
            "refusing to shape what may be another VM"
        )


def canonical_name(domain: str, uri: str = DEFAULT_URI,
                   virsh: Callable[..., str] | None = None) -> str:
    """The VM's name, also when it was given by UUID or ID (records use the name)."""
    virsh = virsh or _virsh
    try:
        name = virsh(uri, "domname", domain).strip()
    except WanshapeError:
        return domain   # resolve_vm reports the real problem
    return name or domain


def resolve_vm(domain: str, uri: str = DEFAULT_URI, mac: str | None = None,
               virsh: Callable[..., str] | None = None) -> VmInterface:
    virsh = virsh or _virsh

    def user_network(iface: VmInterface) -> UserNetwork | None:
        # Read only when the interface is user-mode: the refusal needs its forwards.
        try:
            xml_text = virsh(uri, "dumpxml", domain)
        except WanshapeError:
            return None
        return parse_user_network(xml_text, iface.mac)

    chosen = choose_interface(domain, parse_domiflist(virsh(uri, "domiflist", domain)), mac,
                              network=user_network, uri=uri)
    check_tap_mac(chosen.device, chosen.mac)
    return chosen
