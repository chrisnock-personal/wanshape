"""Stable, machine-readable records for ``wanshape status --json``.

Keep this module free of command execution: the CLI gathers live state and these
functions only translate it. JSON is versioned independently of the human output.
"""

from __future__ import annotations

from .host import HostSlot
from .inspector import IFB, LiveState
from .target import Target

SCHEMA_VERSION = 1


def _container_state(active: bool, stale: bool, persisted: bool) -> str:
    if persisted and (stale or not active):
        return "pending"    # a --persist record waits to be re-applied
    if stale:
        return "stale"
    return "active" if active else "unshaped"


def container_record(target: Target, entry: dict | None, live: LiveState,
                     persisted: bool = False, record: dict | None = None) -> dict:
    stale = bool(entry and entry.get("netns_inode") != target.netns_inode)
    egress = bool(live.egress)
    ingress = bool(live.ingress)
    active = egress or ingress
    saved = record or {}
    return {
        "id": target.id,
        "name": target.name,
        "mode": "container",
        "runtime": target.runtime,
        "network_mode": target.network_mode,
        "profile": (entry or {}).get("profile")
        or (saved.get("profile") or {}).get("name") or "unknown",
        "direction": (entry or {}).get("direction") or saved.get("direction"),
        "interface": target.iface,
        "device": None,
        "netns_inode": target.netns_inode,
        "active": active,
        "stale": stale,
        "persist": persisted,
        "state": _container_state(active, stale, persisted),
        "shaping": {"egress": egress, "ingress": ingress},
        "ports": [],
        "remote_ports": [],
        "peer": None,
        "until": (entry or {}).get("until"),
        "ifbs": {"egress": None, "ingress": IFB if ingress else None},
    }


def pending_record(record: dict) -> dict:
    """A --persist container that isn't running: re-applied when it starts."""
    return {
        "id": record.get("id") or record["name"],
        "name": record["name"],
        "mode": "container",
        "runtime": record.get("runtime"),
        "network_mode": None,
        "profile": (record.get("profile") or {}).get("name", "unknown"),
        "direction": record.get("direction"),
        "interface": record.get("iface"),
        "device": None,
        "netns_inode": None,
        "active": False,
        "stale": False,
        "persist": True,
        "state": "pending",
        "shaping": {"egress": False, "ingress": False},
        "ports": [],
        "remote_ports": [],
        "peer": None,
        "until": None,
        "ifbs": {"egress": None, "ingress": None},
    }


def host_record(slot: HostSlot, gone: bool, persisted: bool = False) -> dict:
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
        "persist": persisted,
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
