"""Stable, machine-readable records for ``wanshape status --json``.

Keep this module free of command execution: the CLI gathers live state and these
functions only translate it. JSON is versioned independently of the human output.
"""

from __future__ import annotations

from .host import HostSlot
from .inspector import IFB, LiveState
from .target import Target

SCHEMA_VERSION = 1


def container_record(target: Target, entry: dict | None, live: LiveState) -> dict:
    stale = bool(entry and entry.get("netns_inode") != target.netns_inode)
    egress = bool(live.egress)
    ingress = bool(live.ingress)
    active = egress or ingress
    return {
        "id": target.id,
        "name": target.name,
        "mode": "container",
        "runtime": target.runtime,
        "network_mode": target.network_mode,
        "profile": (entry or {}).get("profile", "unknown"),
        "direction": (entry or {}).get("direction"),
        "interface": target.iface,
        "device": None,
        "netns_inode": target.netns_inode,
        "active": active,
        "stale": stale,
        "state": "stale" if stale else "active" if active else "unshaped",
        "shaping": {"egress": egress, "ingress": ingress},
        "ports": [],
        "remote_ports": [],
        "peer": None,
        "until": (entry or {}).get("until"),
        "ifbs": {"egress": None, "ingress": IFB if ingress else None},
    }


def host_record(slot: HostSlot, gone: bool) -> dict:
    active = not gone
    return {
        "id": slot.name,
        "name": slot.name,
        "mode": "vm" if slot.kind == "vm" else "host",
        "runtime": None,
        "network_mode": None,
        "profile": slot.profile,
        "direction": slot.direction,
        "interface": slot.iface,
        "device": slot.iface if slot.kind == "vm" else None,
        "netns_inode": None,
        "active": active,
        "stale": gone,
        "state": "stale" if gone else "active",
        "shaping": {
            "egress": active and slot.direction in ("egress", "both"),
            "ingress": active and slot.direction in ("ingress", "both"),
        },
        "ports": [str(r) for r in slot.ports],
        "remote_ports": [str(r) for r in slot.remote_ports],
        "peer": slot.peer,
        "until": slot.until,
        "ifbs": {"egress": slot.up, "ingress": slot.down},
    }
