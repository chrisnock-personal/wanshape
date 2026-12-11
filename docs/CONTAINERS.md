# Container mode: `apply`

For containers with their own network namespace (bridge, pasta, slirp4netns). wanshape enters the namespace from the host and uses the host's `tc`, so the image is never changed. Host-network containers need [host mode](HOST-MODE.md).

```sh
# Print the exact commands without changing anything.
wanshape apply my-container --profile 3g --dry-run

wanshape apply my-container --profile 3g                  # both directions
wanshape apply my-container --delay 100ms --direction ingress
wanshape apply my-container --profile 3g --duration 10m    # clears itself after 10 minutes
wanshape status [my-container]                            # read from the kernel, with counters
wanshape status --all                                     # also scan every running container
wanshape status --prune                                   # forget containers that are gone
wanshape status --json [my-container]                     # one JSON document for scripts
wanshape status --watch [my-container] --interval 1s      # live counters until Ctrl-C
wanshape clear my-container
```

`--duration` (on `apply`, `apply-host` and `apply-vm`) sets a one-shot systemd timer that runs wanshape's own `clear`: your user's systemd for rootless containers, the system's under sudo. `status` shows the time left; `clear`, or applying again without `--duration`, cancels it.

Applying again replaces the settings. `--force` replaces another tool's root qdisc or ingress filter; without it, wanshape refuses to change them.

If one direction fails (for example the kernel has no `ifb` module, so incoming traffic can't be shaped), wanshape undoes everything it set and the container is left unshaped. `--allow-partial` keeps the direction that worked instead.

Containers in a Podman pod, or started with `--network container:X`, share one network namespace: shaping one of them shapes all of them. `apply` says which other containers are affected, and the namespace has one state entry, so `status` and `clear` work through any member.

With pasta (rootless Podman's default network), connections from the host to a published port on `127.0.0.1` skip the container's interface and are **not shaped**. Reach the container on a non-loopback address.

To see what's applied, watch counters, or get JSON for scripts, see [STATUS.md](STATUS.md).

## Keeping shaping across restarts: `--persist` and `follow`

A restart gives a container a new network namespace, so its shaping is lost. To get it back automatically, opt in per container:

```sh
wanshape apply my-container --profile 3g --persist   # shape now, and remember the settings
wanshape follow                                      # re-apply whenever a saved container starts
wanshape follow --once                               # or: re-apply what's pending now, then exit
wanshape forget my-container                         # stop re-applying; current shaping stays
wanshape clear my-container                          # clear now and forget the settings
```

`--persist` saves the resolved settings (the profile itself, not just its name) in `persist.json` under `$XDG_STATE_HOME/wanshape/` (default `~/.local/state/wanshape/`; root's home under `sudo`), apart from the state file, so `status --prune` doesn't drop them. `follow` reads the same file, so it must run as the user who applied: for Docker or rootful Podman (applied with `sudo`) that means a root service. Containers don't have a start hook like libvirt's, so `wanshape follow` listens to `podman events` and/or `docker events` and re-applies a saved container when it starts. Anything already restarted is handled when `follow` starts. Only saved containers are touched. Ctrl-C or SIGTERM stops it cleanly. To make it automatic, run it as a systemd user service (for rootless Podman; use the system's systemd and root for Docker or rootful Podman):

```ini
# ~/.config/systemd/user/wanshape-follow.service
[Unit]
Description=wanshape: re-apply --persist container shaping after restarts

[Service]
ExecStart=/path/to/wanshape follow
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload && systemctl --user enable --now wanshape-follow
journalctl --user -u wanshape-follow     # what it re-applied, or why it refused
```

`status` shows a saved container as `persist` while it's shaped, and as `PENDING REAPPLY` after a restart until it's re-applied (also when it isn't running); `status --json` gives `"persist": true` and `"state": "pending"`.

wanshape re-applies only when it's safe. It refuses, with the reason on stderr (and exit 1 from `follow --once`), when the container with that name now runs a **different image**, uses host networking, matches several containers, or has another tool's qdisc on its interface. A recreated container (new ID, same name and image, as `docker compose up` does) is re-applied. To accept a new image, apply again with `--persist`. `--persist` can't be combined with `--duration`. Applying again without `--persist` keeps the old saved settings and says so; add `--persist` to replace them, or `forget` them.

For a one-off recovery without `--persist`, use [`wanshape reapply`](STATUS.md#re-applying-once-by-hand-reapply).
