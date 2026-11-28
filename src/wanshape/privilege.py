"""Privilege handling for `--sudo`: only `ip` and `tc` are wrapped in sudo.

Running the whole tool under sudo changes whose profiles, state and timers it
uses, and makes libvirt/container lookups run as root. Instead, the CLI records
the flag here and the command backends prefix just the tools that change the
kernel's qdiscs. Everything else (podman, docker, virsh, systemctl, config
files) still runs as the invoking user.

The flag is process-wide because the CLI is single-threaded and the backends
are constructed deep in the call tree. `cli.main` turns it off in a finally
block, so tests and repeated invocations in one process don't inherit it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from .errors import PrerequisiteError

PRIVILEGED = {"ip", "tc"}

_enabled = False


def enable(enabled: bool = True) -> None:
    global _enabled
    _enabled = enabled


def enabled() -> bool:
    return _enabled


def check_available() -> None:
    if os.geteuid() != 0 and not shutil.which("sudo"):
        raise PrerequisiteError("--sudo needs the sudo command")


def command(args: Sequence[str]) -> list[str]:
    """Run ip/tc through sudo, leaving every other command as the user."""
    args = list(args)
    if not _enabled or os.geteuid() == 0 or not args or args[0] not in PRIVILEGED:
        return args
    return ["sudo", "--", *args]


def nsenter_prefix(prefix: Sequence[str]) -> list[str]:
    """Entering a rootful container's netns also needs root."""
    prefix = list(prefix)
    if _enabled and os.geteuid() != 0 and prefix and prefix[0] == "nsenter":
        return ["sudo", "--", *prefix]
    return prefix


def require_root(what: str) -> None:
    """Allow a change through --sudo, but not without either kind of root."""
    if os.geteuid() != 0 and not _enabled:
        raise PrerequisiteError(
            f"{what} needs root: run wanshape with sudo, or add --sudo"
        )


def require_direct_root(what: str, path: Path) -> None:
    """A root-owned config file can't be written by wrapping ip/tc alone."""
    if os.geteuid() == 0:
        return
    parent = path.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK):
        raise PrerequisiteError(
            f"{what} writes {path}, which you can't write as this user; "
            "run that command with full sudo (e.g. `sudo wanshape ...`)"
        )


def check_noninteractive() -> None:
    """An unattended --duration timer can't answer a sudo password prompt."""
    if not _enabled or os.geteuid() == 0:
        return
    try:
        ok = subprocess.run(["sudo", "-n", "true"], text=True,
                            capture_output=True).returncode == 0
    except OSError:
        ok = False
    if not ok:
        raise PrerequisiteError(
            "--duration with --sudo needs passwordless sudo: the clear timer runs "
            "unattended and can't ask for a password"
        )
