"""Re-apply VM shaping when libvirt starts a VM (issue #3).

`apply-vm --persist` records the VM's settings in /etc/wanshape/vms.json, with
the resolved profile itself, so the hook doesn't depend on anyone's profile
file. libvirt runs /etc/libvirt/hooks/qemu.d/wanshape as

    wanshape <domain> <operation> <sub-operation> <extra>    (domain XML on stdin)

and on "started begin" wanshape re-applies the recorded shaping to the VM's new
tap device; on "release end" it removes the IFBs left from the old one. The tap
is read from the domain XML: libvirt's docs forbid calling back into libvirt
(virsh) from a hook, which can deadlock. The hook must never fail a VM start,
so it always exits 0 and logs what it did to stderr (libvirt's log).
"""

from __future__ import annotations

import json
import os
import pwd
import shlex
import stat
import sys
import syslog
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

from .errors import WanshapeError
from .profiles import Direction, Profile

CONFIG = Path(os.environ.get("WANSHAPE_VM_CONFIG", "/etc/wanshape/vms.json"))
HOOK_DIR = Path(os.environ.get("WANSHAPE_LIBVIRT_HOOKS", "/etc/libvirt/hooks")) / "qemu.d"
HOOK = HOOK_DIR / "wanshape"
LOG_ERR = syslog.LOG_ERR
LOG_WARNING = syslog.LOG_WARNING


def log(message: str, level: int = syslog.LOG_INFO) -> None:
    """Record a hook call where an operator can see it afterwards.

    libvirt waits for hooks and ignores their stderr when they exit 0, so a
    successful re-apply would otherwise leave no trace in its log. syslog goes
    to the journal on Fedora; stderr is kept for interactive invocations (the
    integration test reads it). Neither may fail the VM start.
    """
    line = f"wanshape vm-hook: {message}"
    try:
        print(line, file=sys.stderr)
    except Exception:  # noqa: BLE001 - a closed stderr must not fail the VM start
        pass
    try:
        syslog.openlog(ident="wanshape-vm-hook")
        try:
            syslog.syslog(level, line)
        finally:
            syslog.closelog()
    except Exception:  # noqa: BLE001 - no syslog socket, no audit trail, still no failure
        pass


def load() -> dict:
    try:
        data = json.loads(CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_for_write() -> dict:
    """Like load(), but refuses to treat an unreadable or corrupt file as empty.

    A write built on an empty dict would overwrite every other record. A missing
    file is still a valid empty store.
    """
    target = CONFIG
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
    # A unique temp file in the same folder: a fixed name could be pre-created or linked by someone else,
    # and the write would then land somewhere other than the config (the root-owned /etc folder).
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONFIG.parent, prefix="vms.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, CONFIG)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def remember(domain: str, profile: Profile, direction: str, mac: str,
             device: str = "tap") -> None:
    data = _load_for_write()
    data[domain] = {"profile": asdict(profile), "direction": direction, "mac": mac.lower(),
                    "device": device}
    _save(data)


def forget(domain: str) -> bool:
    data = _load_for_write()
    if domain not in data:
        return False
    del data[domain]
    _save(data)
    return True


def profile_from(entry: dict) -> Profile:
    raw = dict(entry["profile"])
    up, down = Direction(**raw.pop("up")), Direction(**raw.pop("down"))
    profile = Profile(**raw, up=up, down=down)
    profile.validate()
    return profile


def tap_from_xml(xml_text: str, mac: str) -> str | None:
    """The host-side device of the interface with this MAC, from libvirt's domain XML."""
    root = ET.fromstring(xml_text)
    for iface in root.iter("interface"):
        mac_el, target = iface.find("mac"), iface.find("target")
        if (mac_el is not None and target is not None
                and mac_el.get("address", "").lower() == mac.lower()):
            return target.get("dev")
    return None


def hook_script() -> str:
    package_root = Path(__file__).resolve().parent.parent
    return (
        "#!/bin/sh\n"
        "# Installed by `wanshape install-vm-hook`: re-applies wanshape VM shaping\n"
        "# when libvirt starts a VM. Remove with `wanshape uninstall-vm-hook`.\n"
        f"PYTHONPATH={shlex.quote(str(package_root))} exec {shlex.quote(sys.executable)} "
        "-m wanshape.cli vm-hook \"$@\"\n"
    )


def code_paths() -> list[Path]:
    """What the hook makes root run: the wanshape package and the Python interpreter."""
    package = Path(__file__).resolve().parent
    files = sorted(p for p in package.rglob("*") if p.is_file())
    exe = Path(sys.executable)
    return [package, *files, package.parent, exe, exe.resolve()]


def _owner(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid {uid}"


def writable_without_root(paths: list[Path] | None = None) -> list[str]:
    """The paths that let someone other than root change what the hook runs (#43).

    The hook runs as root on every VM start, so each file it runs, and every
    directory above it, must be owned by root and not writable by group or
    others (a sticky directory such as /tmp is fine). A pipx install in a home
    directory fails this: the user, or anything running as the user, could
    edit the code and gain root at the next VM start.
    """
    found: list[str] = []
    seen: set[Path] = set()
    for path in paths if paths is not None else code_paths():
        for item in (path, *path.parents):
            if item in seen:
                continue
            seen.add(item)
            try:
                info = os.lstat(item)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue    # a link's own mode means nothing; its directory and target count
            if info.st_uid != 0:
                found.append(f"{item} (owned by {_owner(info.st_uid)})")
            elif info.st_mode & 0o022 and not (stat.S_ISDIR(info.st_mode)
                                               and info.st_mode & stat.S_ISVTX):
                found.append(f"{item} (writable by group or others)")
    return found


def install() -> Path:
    HOOK_DIR.mkdir(parents=True, exist_ok=True)
    HOOK.write_text(hook_script())
    os.chmod(HOOK, 0o755)
    return HOOK


def uninstall() -> bool:
    if HOOK.exists():
        HOOK.unlink()
        return True
    return False


def run_hook(domain: str, operation: str, sub_operation: str, xml_text: str,
             apply_fn, release_fn) -> str:
    """Dispatch one libvirt hook call; returns what was done, for the log."""
    entry = load().get(domain)
    if not entry:
        return "not a wanshape VM"
    if (operation, sub_operation) == ("started", "begin"):
        device = tap_from_xml(xml_text, entry["mac"])
        if not device:
            raise WanshapeError(f"no interface with MAC {entry['mac']} in the domain XML")
        apply_fn(domain, profile_from(entry), entry["direction"], device,
                 entry.get("device", "tap"), entry["mac"])
        return f"re-applied to {device}"
    if (operation, sub_operation) == ("release", "end"):
        release_fn(domain)
        return "removed the old IFBs"
    return f"nothing to do for {operation} {sub_operation}"
