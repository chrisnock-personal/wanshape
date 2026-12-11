# `wanshape status --json`

`wanshape status --json [target...]` prints one JSON document on stdout. It reads the same live state as the text `status` (the kernel, plus wanshape's state file for containers) and takes the same `--all` and `--prune` options. Messages that are not data, such as "container is gone" or `--prune`'s "pruned ..." lines, go to stderr, so stdout always parses.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Status was read. `targets` may be empty: nothing is shaped. |
| 1 | A target named on the command line has no shaping and is not a running container, host target or VM target. The JSON for the other targets is still printed; the message is on stderr. |
| 2 | Usage error (unknown option). |

## Document

```json
{
  "schema_version": 1,
  "targets": [
    {
      "id": "sip",
      "name": "sip",
      "mode": "host",
      "runtime": null,
      "network_mode": null,
      "profile": "lossy-sip",
      "direction": "both",
      "interface": "eth1",
      "device": null,
      "netns_inode": null,
      "active": true,
      "stale": false,
      "persist": false,
      "state": "active",
      "shaping": {"egress": true, "ingress": true},
      "ports": ["5060", "10000-10010"],
      "remote_ports": ["8088"],
      "peer": "192.0.2.10",
      "until": 1765400000,
      "ifbs": {"egress": "wsh0up", "ingress": "wsh0dn"}
    }
  ]
}
```

`schema_version` changes only when a field is removed or changes meaning. New fields can be added within a version, so ignore fields you don't know.

Host and VM targets come first (in slot order), then containers. Every record has every field; a field that doesn't apply is `null` or an empty list.

## Target fields

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Container: the full container id. Host/VM: the target name. |
| `name` | string | Name as shown by the text `status`. |
| `mode` | `"container"`, `"host"` or `"vm"` | Which wanshape mode shaped it (`apply`, `apply-host`, `apply-vm`). |
| `runtime` | string or null | Container runtime (`podman`, `docker`); null for host/VM. |
| `network_mode` | string or null | Container network mode as the runtime reports it; null for host/VM. |
| `profile` | string | Profile name, `inline` for flag-only settings, or `unknown` for a container with no state entry (shaped by another user or before the state file was lost, or already cleared). |
| `direction` | `"egress"`, `"ingress"`, `"both"` or null | Direction applied. Null for a container with no state entry. |
| `interface` | string | Container: the interface inside its namespace (usually `eth0`). Host: the host interface. VM: the tap/macvtap device. |
| `device` | string or null | VM only: the tap/macvtap device (same as `interface`). |
| `netns_inode` | integer or null | Container: inode of its current network namespace. |
| `active` | boolean | Shaping is in place right now. |
| `stale` | boolean | The state no longer matches the target: the container was recreated (new namespace), or a host/VM target's interface is gone (for a VM, usually a restart). A known container whose namespace has no wanshape shaping (the kernel reused the inode) is stale too. `wanshape reapply NAME` restores it. |
| `persist` | boolean | Container: saved with `apply --persist`, so `wanshape follow` re-applies it after a restart. VM: recorded with `apply-vm --persist` (when the VM file is readable). |
| `state` | `"active"`, `"stale"`, `"pending"` or `"unshaped"` | One-word summary: `stale` wins over `active`; `unshaped` means a known container with no wanshape qdiscs. `pending` is a `persist` container that isn't shaped right now (restarted, or not running) and will be re-applied. |
| `shaping.egress` / `shaping.ingress` | boolean | Which directions are live. Container: read from its qdiscs. Host/VM: from the recorded direction while the interface exists. |
| `ports` | list of strings | Host mode: local ports or ranges matched (`"5060"`, `"10000-10010"`). Empty for containers and VMs. |
| `remote_ports` | list of strings | Host mode: remote ports matched. |
| `peer` | string or null | Host/VM: only traffic with this address is shaped. |
| `until` | integer or null | Epoch seconds when a `--duration` timer clears the shaping. |
| `ifbs.egress` / `ifbs.ingress` | string or null | IFB devices wanshape uses. Host/VM: `wsh<N>up` and `wsh<N>dn`. Container: `wanshape0` inside the namespace when ingress is shaped. |

A saved (`--persist`) container that isn't running is still listed, with `"state": "pending"`, `"active": false`, its saved `profile`, `direction` and `id`, and `null` for what only a running container has (`network_mode`, `netns_inode`). Naming it doesn't exit 1.

## After `clear`

- `clear <container>` removes the qdiscs, the state entry and any `--persist` record, so the container drops out of `status --json` and `status --all --json`. Naming it (`status --json web`) still reports it, as `"state": "unshaped"`, `"active": false`, `"profile": "unknown"`.
- A container whose qdiscs were removed some other way, but which is still in the state file, is listed as `"unshaped"` too.
- `clear-host` / `clear-vm` remove the target's slot, so it no longer appears in `targets`. Naming it then (`status --json sip`) exits 1 with a message on stderr, unless it is a running container.

## With `--watch`

`status --watch --json` prints one compact document (the same schema, on one line) per refresh, so a script can read it line by line. It exits 0 on Ctrl-C or after `--count N` refreshes.
