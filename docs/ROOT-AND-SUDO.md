# Root and sudo

Host and VM modes change the host's `tc`/`ip` state and need root. There are
two ways to do that:

```sh
# Keep the whole tool under sudo. sudo resets PATH, so give its full path;
# a pipx install keeps working because it doesn't depend on your home.
sudo "$(command -v wanshape)" apply-host callraven --profile lossy-sip

# Or let wanshape wrap only the ip/tc commands it runs through sudo:
wanshape --sudo apply-host callraven --profile lossy-sip
wanshape apply-vm freepbx --profile 3g --sudo     # either side of the command
```

`--sudo` keeps wanshape itself as you: your profiles, state, timers and
container/libvirt lookups stay in your environment, and `--dry-run` prints the
`sudo -- tc …` lines it would run. A rootless container apply needs no sudo at
all. For a rootful one, `--sudo` also wraps `nsenter` and reads the container's
namespace (`/proc/PID/ns/net`, root-only for a root process) with
`sudo -- stat`. The runtime lookup itself still runs as you: rootful Docker
works if you can run `docker inspect` (the `docker` group), but rootful Podman
containers aren't visible to your own `podman`, so shape those with full sudo.

Without `--sudo` or root, a rootful container is reported as "can't check it:
… add --sudo", not as gone, and `status --prune` keeps its entry.

Three operations write root-owned files, so they still need the executable
under full sudo rather than `--sudo`: `install-vm-hook`, `uninstall-vm-hook`,
and `apply-vm --persist` (or `clear-vm` of a persisted VM) when
`/etc/wanshape/vms.json` isn't writable by you. `--duration` with `--sudo`
needs passwordless sudo, because its clear timer runs unattended; wanshape
checks that before changing anything.

Root that outlives the command runs code from wherever wanshape is installed,
so it matters who can write there (#43):

- **The libvirt hook** runs wanshape as root on every VM start, unattended. A
  pipx install or a git checkout in your home can be changed by you, or by
  anything running as you, without a password, which would turn into root at
  the next VM start. `install-vm-hook` therefore refuses unless the package,
  the Python interpreter and every directory above them are owned by root and
  not group- or world-writable. Use a root-owned copy for the hook, e.g. a venv
  under `/opt/wanshape` created and filled with `sudo`, or pass
  `--allow-user-writable` to accept the risk on a test machine.
- **A `--duration` timer under full sudo** is a root systemd timer that runs the
  same interpreter and package once, when it fires. It is no new privilege (you
  just ran that code as root yourself), but the code can change in between, so
  on a shared machine use the same root-owned copy for timed runs as well.
  With `--sudo` the timer is your own user timer: wanshape runs as you, and
  only its ip/tc commands go through sudo.

A sidecar-container backend for docker-group users without sudo was designed but isn't planned: with root, wanshape already shapes rootful containers directly.
