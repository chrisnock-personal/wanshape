---
name: network-impairment-testing
description: Test how an app behaves on a bad network by adding latency, jitter, packet loss (including bursty loss) or a bandwidth cap to one container, one service's ports or one libvirt VM, using wanshape (netem/tc) without touching the rest of the machine. Use for resilience and timeout testing, reproducing "works on my machine but not on mobile/Wi-Fi/satellite" bugs, VoIP and WebRTC call-quality tests, and checking retries, reconnects and degraded modes. Linux only.
license: MIT
compatibility: Linux with iproute2 (tc, ip), nsenter and Podman or Docker; libvirt for VMs; Python 3.11+. Host and VM modes need root.
---

# Network impairment testing with wanshape

[wanshape](https://github.com/chrisnock-personal/wanshape) applies Linux
`netem` impairments to **one target**: a container, a set of ports, or a
libvirt VM. The rest of the machine's traffic is untouched, and the container
image or VM needs no changes. Built-in profiles cover common networks (3G,
congested LTE, bad Wi-Fi, satellite, VoIP poor/bad), and every setting can be
given inline.

## When to use it

- "How does the app behave on a slow or lossy connection?"
- Reproduce a bug that only shows up on mobile, Wi-Fi or satellite users.
- Check timeouts, retries, reconnects, buffering and degraded modes.
- VoIP, SIP and WebRTC: measure call quality (MOS, jitter buffer, packet loss
  concealment) under known conditions.
- Regression tests that need the same bad network every run (`--seed`, with
  inline settings).

## Setup

```sh
pipx install wanshape     # or: uv tool install wanshape
wanshape doctor           # checks tc, ip, nsenter, runtimes, kernel modules, root
```

Python 3.11+, no third-party packages. Fix anything `doctor` reports as
missing for the mode you will use before going further. If an install was
interrupted and `wanshape` is missing or broken, run `pipx uninstall wanshape`,
then install it again.

## Pick the mode

| Target | Command | Root? |
|---|---|---|
| A container with its own network (bridge, pasta, slirp4netns) | `wanshape apply NAME` | No for your own rootless containers; yes for rootful ones |
| A host-network container, or any set of local ports | `wanshape apply-host NAME` (ports from labels/env, or `--ports`) | Yes |
| A libvirt VM on a `network`, `bridge` or `direct` interface | `wanshape apply-vm NAME` | Yes |

For root modes, run the installed binary through sudo:
`sudo "$(command -v wanshape)" apply-host ...`. If only `ip`/`tc` should run as
root, use `--sudo` instead (rootful Docker works this way; rootful Podman
needs full sudo).

## The safe loop

Always in this order:

1. **Plan:** add `--dry-run` to print the `tc` commands without changing
   anything. Show them to the user when the target is shared or production-like.
2. **Apply** with a time limit, so a forgotten test cleans itself up:
   ```sh
   wanshape apply web --profile 3g --duration 15m
   ```
3. **Confirm** what is really in the kernel: `wanshape status` (add `--json`
   for scripts, `--watch` for live counters).
4. **Test**: run the user's scenario, load test or call, and record results.
   Measure a baseline without shaping first so there's something to compare.
5. **Clear**: `wanshape clear web` (or `clear-host` / `clear-vm`), then
   `wanshape status` to confirm nothing is left.

Never leave shaping on a target you didn't create for the test without the
user agreeing. Shaping disappears when a container or VM restarts, and
`status` marks it STALE. After a timed apply (`--duration`), run the same
`apply` command again: `wanshape reapply` refuses timed applies. Untimed
applies can be restored once with `wanshape reapply`. For shaping that should
survive restarts on its own, use `--persist` (not with `--duration`) plus
`wanshape follow` for containers, or `wanshape install-vm-hook` for VMs.

## Profiles

`wanshape list` shows them; `wanshape show NAME` prints every setting. Delay
is **one-way and applied in each direction**, so the round trip gains twice
the delay.

| Profile | One-way delay / jitter | Loss | Down / up |
|---|---|---|---|
| `office` | 5 / 1 ms | 0 | 100 / 100 mbit |
| `dsl` | 15 / 2 ms | 0 | 16 / 1 mbit |
| `4g` | 25 / 10 ms | 0.1% | 10 / 5 mbit |
| `transatlantic` | 32 / 1 ms | 0 | unlimited |
| `leo-satellite` | 22 / 8 ms | bursty ~0.5% | 100 / 15 mbit |
| `wifi-roaming` | 10 / 10 ms, correlated | bursty ~3.2% | 20 / 10 mbit |
| `lte-congested` | 40 / 20 ms, slotted | bursty ~1% | 5 / 1 mbit |
| `bad-wifi` | 40 / 60 ms | 5% | 2 / 1 mbit |
| `3g` | 150 / 30 ms | 1% | 1600 / 768 kbit |
| `2g-edge` | 200 / 50 ms | 1% | 200 / 100 kbit |
| `satellite` | 300 / 20 ms | 0.5% | 5 / 1 mbit |
| `lossy-sip` | 50 / 15 ms | bursty ~3.8% | 512 / 512 kbit |
| `voip-poor` | 100 / 30 ms | bursty ~2% | unlimited |
| `voip-bad` | 200 / 60 ms | bursty ~5.7% | unlimited |

`voip-poor` stays under the ITU-T G.114 150 ms one-way comfort limit and
`voip-bad` goes past it, so together they bracket "usable" and "not".

**Inline settings** instead of a profile (they apply to both directions and
can't be mixed with `--profile`):

```sh
wanshape apply api --delay 150ms --jitter 30ms --distribution normal \
  --loss-model gemodel:1%,25%,100%,0% --rate 768kbit
```

- `--delay` is always needed with inline settings. For loss or a bandwidth cap
  without added delay, use `--delay 0ms`.
- Bursty loss: use `--loss-model gemodel:P,R,100%,0%`. Average loss is
  P / (P + R), in bursts of about 1 / R packets. Don't use netem's
  `loss P CORRELATION`: it drops far fewer packets than asked.
- One direction only: `--direction egress` (from the target, "upload") or
  `ingress` (to the target, "download").
- Repeatable runs: `--seed 42` (needs a recent iproute2). Like the other
  netem options it only works with inline settings, not `--profile`. Inline
  settings use one `--rate` for both directions, so an asymmetric profile
  (such as `3g`: 768kbit up, 1600kbit down) can't be copied exactly: write it
  in `profiles.toml` with `.up` / `.down` sections and a `seed` instead (see
  the repo's `docs/PROFILES.md`), or copy only delay and loss from
  `wanshape show NAME`.
- Steadier bandwidth caps: `--rate-mode accurate`.
- Other netem options: `--delay-correlation`, `--reorder`, `--duplicate`,
  `--corrupt`, `--slot`, `--raw-netem`.

Team profiles go in `~/.config/wanshape/profiles.toml` (see the repo's
`docs/PROFILES.md`).

## Recipes

**Several services at once.** They're all planned before anything changes,
and if one fails the rest are undone:
```sh
wanshape apply web,api,worker --profile lte-congested --duration 10m
```

**A SIP client or PBX on host networking.** Ports come from the container's
`wanshape.ports` label or its `*SIP_PORT` and `*PORT_LOW/HIGH` variables, or
give them:
```sh
sudo "$(command -v wanshape)" apply-host softphone --ports 5060,10000-20000 --profile voip-poor
```
`--peer ADDRESS` limits shaping to traffic with one far end (on its own, it
shapes everything with that host: the simplest way to put one leg of a call
on a bad network), and `--remote-ports` matches the far end's ports, such as
a PBX's WebSocket port. In host mode on a remote machine, `--peer` alone or a
wide `--ports` can shape your own SSH session: keep `--duration` as the
safety net.

**A VM** (e.g. a PBX or appliance under libvirt):
```sh
sudo "$(command -v wanshape)" apply-vm pbx --profile lossy-sip --duration 30m
```

**A degradation ladder.** Run the same test at `office`, `4g`, `3g`,
`voip-poor`, `voip-bad` and plot the metric against the profile, to find where
the app stops coping.

## Reading results and reporting

- Report the profile or inline settings used, the direction, the duration and
  the baseline next to the shaped result.
- Remember the round trip is twice the one-way delay, plus the real network.
- Loss with a burst model varies run to run; repeat short runs and give a
  range.
- `wanshape status --json` is a stable record to attach to a test report.

## Limits and gotchas

- Exit codes: 0 ok, 1 error, 2 unsupported target (e.g. `apply` on a
  host-network container: use `apply-host`) or a usage error (check stderr), 3 prerequisite missing (e.g. no
  root), 4 conflict (another tool's `tc` state, or overlapping host targets).
  On 4, don't use `--force` without asking: it replaces someone else's
  shaping.
- Host mode matches by port: undeclared ports aren't shaped, and loopback
  traffic never is.
- With pasta (rootless Podman's default), connections from the host to a
  published port on `127.0.0.1` skip the container's interface and aren't
  shaped. Test through a non-loopback address.
- User-mode (passt) VMs have no host device; shape their forwarded ports with
  host mode.
- `--duration` uses a one-shot systemd timer; without systemd, clear by hand.
  With `--sudo` it needs passwordless sudo, because the clear runs unattended.
- Containers in one Podman pod, or on `--network container:X`, share a
  network namespace: shaping one shapes them all.
