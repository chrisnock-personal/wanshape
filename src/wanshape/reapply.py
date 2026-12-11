"""`wanshape reapply`: bring back the shaping of a stale target (issue #32).

A target goes stale when what it was applied to is replaced: a container
restarted or recreated (new network namespace), or a VM restarted (new tap
device). This module holds the decisions that need no system access: which
settings to use, and the exact `apply*` command to give when wanshape refuses
to guess. The command itself is in cli.py.
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .host import HostSlot, format_ports
from .persist import short_image
from .profiles import Profile, ProfileError, load_profiles
from .state import state_path
from .vmhook import profile_from

INLINE_PLACEHOLDER = "<the inline options you used, e.g. --delay 40ms>"


# Host-mode and VM targets keep their settings in the kernel (the IFB alias),
# but an alias has no room for a whole profile: the resolved profile is saved
# here, next to state.json, for `reapply`. Containers keep it in state.json.
def settings_path() -> Path:
    return state_path().with_name("host-settings.json")


def load_host_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_host_settings(data: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="host-settings.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def remember_host(name: str, profile: Profile) -> None:
    data = load_host_settings()
    data[name] = {"profile": asdict(profile),
                  "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _save_host_settings(data)


def forget_host(name: str) -> None:
    data = load_host_settings()
    if data.pop(name, None) is not None:
        _save_host_settings(data)


def host_settings(slot: HostSlot) -> dict | None:
    """Saved settings for this slot, if they are for the profile it shows."""
    saved = load_host_settings().get(slot.name) or {}
    settings = saved.get("profile")
    return settings if settings and settings.get("name") == slot.profile else None

# Inline CLI option for each Direction field.
_FLAGS = (("delay", "--delay"), ("jitter", "--jitter"), ("distribution", "--distribution"),
          ("loss", "--loss"), ("loss_model", "--loss-model"), ("rate", "--rate"),
          ("delay_correlation", "--delay-correlation"), ("reorder", "--reorder"),
          ("duplicate", "--duplicate"), ("corrupt", "--corrupt"), ("slot", "--slot"),
          ("seed", "--seed"), ("raw", "--raw-netem"))


def profile_for(name: str | None, settings: dict | None,
                profiles: dict | None = None) -> tuple[Profile | None, str]:
    """The profile to re-apply, and a note on where it came from.

    Saved settings win (they are exactly what was applied). Without them a
    named profile comes from the profiles file; an inline profile can't be
    rebuilt, so the result is (None, reason).
    """
    if settings:
        try:
            return profile_from({"profile": settings}), ""
        except (ProfileError, KeyError, TypeError) as exc:
            return None, f"its saved settings can't be read ({exc})"
    if not name or name in ("inline", "unknown"):
        return None, ("it was applied with inline options, and wanshape didn't save "
                      "them (it was applied by an older version)")
    profiles = load_profiles() if profiles is None else profiles
    if name not in profiles:
        return None, f"its profile {name!r} is no longer in the profiles file"
    return profiles[name], (f"no saved settings (it was applied by an older version): "
                            f"using profile {name!r} from the profiles file")


def profile_options(name: str | None, settings: dict | None) -> list[str]:
    """`apply` options that give this profile again; a placeholder when unknown."""
    if name and name not in ("inline", "unknown"):
        options = ["--profile", name]
        if settings and settings.get("rate_mode", "netem") != "netem":
            options += ["--rate-mode", settings["rate_mode"]]
        return options
    if not settings:
        return [INLINE_PLACEHOLDER]
    up, down = settings.get("up") or {}, settings.get("down") or {}
    if up != down:
        return [INLINE_PLACEHOLDER]   # inline options are the same both ways
    options: list[str] = []
    for key, flag in _FLAGS:
        value = up.get(key)
        if value is None:
            continue
        if key == "loss_model":   # profile form "gemodel P R ..." -> CLI "gemodel:P,R,..."
            kind, *values = value.split()
            value = f"{kind}:{','.join(values)}" if values else kind
        elif key in ("reorder", "slot"):
            value = ",".join(value.split())
        options += [flag, value]
    if not settings.get("reorder_on_jitter", True):
        options.append("--no-reorder")
    if settings.get("rate_mode", "netem") != "netem":
        options += ["--rate-mode", settings["rate_mode"]]
    return options or [INLINE_PLACEHOLDER]


def _join(words: list[str]) -> str:
    return " ".join(w if w == INLINE_PLACEHOLDER else shlex.quote(w) for w in words)


def container_command(name: str, profile_name: str | None, settings: dict | None,
                      direction: str, runtime: str | None = None, iface: str | None = None,
                      persisted: bool = False) -> str:
    words = ["wanshape", "apply", name, *profile_options(profile_name, settings)]
    if direction != "both":
        words += ["--direction", direction]
    if runtime:
        words += ["--runtime", runtime]
    if iface:
        words += ["--iface", iface]
    if persisted:
        words.append("--persist")
    return _join(words)


def host_command(slot: HostSlot, settings: dict | None = None) -> str:
    """The apply-host / apply-vm command that recreates this host or VM target."""
    if slot.kind == "vm":
        words = ["wanshape", "apply-vm", slot.name]
        if slot.mac:
            words += ["--mac", slot.mac]
    else:
        words = ["wanshape", "apply-host", slot.name]
        if slot.ports:
            words += ["--ports", format_ports(slot.ports)]
        if slot.remote_ports:
            words += ["--remote-ports", format_ports(slot.remote_ports)]
        if slot.peer:
            words += ["--peer", slot.peer]
        words += ["--iface", slot.iface]
    words += profile_options(slot.profile, settings)
    if slot.direction != "both":
        words += ["--direction", slot.direction]
    return _join(["sudo", *words])


def entry_identity_problem(entry: dict, target) -> str | None:
    """Why a recreated container may not be the one a state entry was applied to."""
    if entry.get("runtime") and entry["runtime"] != target.runtime:
        return (f"{target.name} is now a {target.runtime} container, but the shaping was "
                f"applied to a {entry['runtime']} one")
    if entry.get("id") in (None, target.id):
        return None   # restarted: same container
    image = entry.get("image")
    if not image:
        return (f"{target.name} was recreated (new container ID) and the state doesn't record "
                "its image (applied by an older version), so wanshape can't tell it's the "
                "same container")
    if target.image and target.image != image:
        return (f"{target.name} now runs image {short_image(target.image)}, but the shaping "
                f"was applied to image {short_image(image)}")
    return None
