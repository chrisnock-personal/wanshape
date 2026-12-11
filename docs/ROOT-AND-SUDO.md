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

A sidecar-container backend for docker-group users without sudo was designed but isn't planned: with root, wanshape already shapes rootful containers directly.
