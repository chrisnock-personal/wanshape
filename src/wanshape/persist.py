"""Opt-in shaping that comes back after a container restart (issue #27).

A restart gives a container a new network namespace, and the shaping goes with
the old one. `apply --persist` records the container's settings here, with the
resolved profile itself, so a later re-apply doesn't depend on the profile file.
`wanshape follow` listens for the runtime's container start events and re-applies
the record when that container starts again; `follow --once` does one pass now.

Records live next to the state file, but apart from it: `status --prune` drops
state entries for recreated containers, and a persisted record must outlive
that. `clear` and `forget` remove a record.

A record is keyed by container name, since a recreated container (compose,
`podman run --replace`) keeps its name but not its ID. Before re-applying, the
container must run the recorded image: a different image under the same name
is not silently shaped.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .errors import WanshapeError
from .profiles import Profile
from .state import state_path
from .vmhook import profile_from  # same record format as `apply-vm --persist`

__all__ = ["path", "load", "remember", "forget", "profile_from", "identity_problem",
           "parse_event", "short_image"]


def path() -> Path:
    return state_path().parent / "persist.json"


def load() -> dict[str, dict]:
    try:
        data = json.loads(path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_for_write() -> dict:
    """Like load(), but refuses to treat an unreadable or corrupt file as empty.

    A write built on an empty dict would overwrite every other record. A missing
    file is still a valid empty store.
    """
    target = path()
    try:
        text = target.read_text()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise WanshapeError(f"cannot read {target} ({exc}); not overwriting it") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WanshapeError(f"{target} is not valid JSON ({exc}); not overwriting it") from exc
    if not isinstance(data, dict):
        raise WanshapeError(f"{target} does not hold a record table; not overwriting it")
    return data


def _save(data: dict) -> None:
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix="persist.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def remember(target, profile: Profile, direction: str, iface: str | None) -> dict:
    """Record (or update) a container's settings; returns the record."""
    data = _load_for_write()
    record = {
        "name": target.name,
        "runtime": target.runtime,
        "id": target.id,
        "image": target.image,
        "profile": asdict(profile),
        "direction": direction,
        "iface": iface,  # only an explicit --iface; otherwise resolved again
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    data[target.name] = record
    _save(data)
    return record


def update_id(name: str, container_id: str) -> None:
    data = _load_for_write()
    if name in data and data[name].get("id") != container_id:
        data[name]["id"] = container_id
        _save(data)


def forget(name: str) -> bool:
    data = _load_for_write()
    if name not in data:
        return False
    del data[name]
    _save(data)
    return True


def short_image(image: str | None) -> str:
    image = (image or "").removeprefix("sha256:")
    return image[:12] if image else "unknown"


def identity_problem(record: dict, target) -> str | None:
    """Why re-applying this record to this container would be unsafe, or None."""
    if record.get("runtime") and record["runtime"] != target.runtime:
        return (f"{target.name} is now a {target.runtime} container, recorded under "
                f"{record['runtime']}")
    recorded, current = record.get("image") or "", target.image or ""
    if recorded and current and recorded != current:
        return (f"{target.name} now runs image {short_image(current)}, but the shaping was "
                f"recorded for image {short_image(recorded)}")
    return None


def parse_event(line: str) -> tuple[str, str] | None:
    """(name, id) from one `podman events --format json` or `docker events
    --format '{{json .}}'` line, for a container event; None otherwise."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(event, dict):
        return None
    if (event.get("Type") or "container") != "container":
        return None
    actor = event.get("Actor") or {}
    attributes = actor.get("Attributes") or {}
    name = event.get("Name") or attributes.get("name") or ""
    container_id = event.get("ID") or event.get("id") or actor.get("ID") or ""
    if not name and not container_id:
        return None
    return str(name).lstrip("/"), str(container_id)
