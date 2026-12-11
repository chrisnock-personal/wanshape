# Status, watching and recovery

```sh
wanshape status [target ...]                         # read from the kernel, with counters; no root needed
wanshape status --all                                # also scan every running container
wanshape status --prune                              # forget containers that are gone
wanshape status --json [target]                      # one JSON document for scripts
wanshape status --watch [target] --interval 1s       # live counters until Ctrl-C
wanshape reapply target | --all                      # bring back shaping on stale targets
```

`status` lists the containers in wanshape's state file (`~/.local/state/wanshape/state.json`). `status --all` also checks every running container you can shape, so it finds shaping applied by another user, by root, or before the state file was lost. `status --prune` forgets entries whose container was removed or recreated.

`status --json` prints the same snapshot as one JSON document for scripts and CI, without the `tc` counters; the fields are documented in [docs/STATUS-JSON.md](STATUS-JSON.md). Without `--json`, the text output is unchanged.

`status --watch` repeats the same view every `--interval` (default `2s`; `500ms`, `5s` and `1m` work too) with the `tc -s` counters (bytes and packets sent, drops, backlog), so you can watch shaping act during a test. Name targets to narrow it; it works for container, host-mode and VM targets and needs no more privilege than `status` itself. On a terminal it redraws the screen; piped, each refresh is appended under a `wanshape status --watch, every ...` header. It only reads: Ctrl-C exits 0 and leaves shaping and state as they are. `--count N` stops after N refreshes, and `--watch --json` prints one compact JSON document per line per refresh. If a named target doesn't exist it exits 1 straight away, as `status` does.

## Re-applying once by hand: `reapply`

Without `--persist`, a target that `status` marks STALE (restarted or recreated container, restarted VM) can be brought back in one step:

```sh
wanshape reapply my-container        # or a VM / apply-host name; several names are fine
wanshape reapply --all               # every stale target; active ones are left alone
wanshape reapply my-vm --dry-run     # show the plan only
```

It re-applies the settings wanshape recorded at the last apply, and only to stale targets: an active one is a no-op. A container that is only stopped, or deleted but not yet pruned, counts as refused, so `reapply --all` exits 1 while such entries remain; `status --prune` (or `forget` for a `--persist` container) clears them. It refuses (exit 1, reason and the `apply` command to run on stderr) when it can't be sure: the container now runs a different image, the settings weren't recorded (applied by an older version), the apply was timed with `--duration`, or a host-mode interface is gone. Host and VM settings are kept in `~/.local/state/wanshape/host-settings.json` (root's, under `sudo`).

To have container shaping come back on its own after every restart, use [`apply --persist` and `wanshape follow`](CONTAINERS.md#keeping-shaping-across-restarts---persist-and-follow); for VMs, `apply-vm --persist` with the libvirt hook ([VM-MODE.md](VM-MODE.md)).
