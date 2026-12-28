# wanshape

[![CI](https://github.com/chrisnock-personal/wanshape/actions/workflows/ci.yml/badge.svg)](https://github.com/chrisnock-personal/wanshape/actions/workflows/ci.yml)

Apply netem/tc WAN impairments (latency, jitter, packet loss including bursty loss, bandwidth) to **one container, one service's ports, or one libvirt virtual machine**, without changing the container image or the VM, and without touching the rest of the machine's traffic.

Three modes:

| Mode | For | How | Needs |
|---|---|---|---|
| `apply` | containers with their own network (bridge, pasta, slirp4netns) | netem inside the container's network namespace, entered from the host with the host's `tc` | nothing for your own rootless containers; root for rootful ones |
| `apply-host` | **host-network containers**, or any set of local ports | `flower` filters on a host interface pick out the target's ports and send only those packets through netem | root (`sudo`) |
| `apply-vm` | **libvirt VMs** on a `network`, `bridge` or `direct` (macvtap) interface | all traffic on the VM's host-side tap or macvtap device goes through netem | root (`sudo`) |

Status: early but working (v0.5.0). Container and host modes are tested end to end on Fedora, WSL2 and GitHub's Ubuntu runners, with rootless Podman and rootful Docker, and host mode has been used on live SIP calls through FreePBX. VM mode is tested on libvirt VMs under WSL2. Details: [docs/SPIKE-RESULTS.md](docs/SPIKE-RESULTS.md).

## Requirements

- Linux with `tc` and `ip` (iproute2), `nsenter`, and `podman` and/or `docker`.
- For VM mode: libvirt's `virsh`, and VMs on a `network`, `bridge` or `direct` (macvtap) interface.
- Kernel support for `sch_netem`, `ifb`, `act_mirred`, `cls_matchall` and (host mode) `cls_flower`, built in or loadable. They normally load on first use.
- Python 3.11+, no third-party packages.

Run `wanshape doctor` to check the host.

## Install

Into its own environment, with [pipx](https://pipx.pypa.io/) (or `uv tool install`):

```sh
pipx install wanshape
wanshape doctor
```

It's on [PyPI](https://pypi.org/project/wanshape/). For the latest unreleased code, use `pipx install git+https://github.com/chrisnock-personal/wanshape`, or run it straight from a checkout: `./bin/wanshape ...`. The libvirt VM hook needs a root-owned copy instead of pipx: see [VM mode](docs/VM-MODE.md).

Host and VM modes need root: see [Root and sudo](docs/ROOT-AND-SUDO.md).

## Quick start

```sh
wanshape list                                                    # built-in profiles
wanshape apply my-container --profile 3g --dry-run               # print the plan, change nothing
wanshape apply my-container --profile 3g                         # a container with its own network
sudo "$(command -v wanshape)" apply-host callraven --profile lossy-sip   # a host-network container's ports
sudo "$(command -v wanshape)" apply-vm freepbx --profile lossy-sip       # a libvirt VM
wanshape play scenario.toml my-container --dry-run               # a timeline of profiles; drop --dry-run to run it
wanshape view scenario.toml -o scenario.html                 # a read-only page of the same timeline, for the browser
wanshape run my-container --profile 3g -- pytest tests/    # apply, run the command as you, always clear; exits with its status
wanshape echo                                                    # on the far side: reflect UDP probes
wanshape measure 192.0.2.20:9999 3g                             # compare the measured path with a profile
wanshape status                                                  # what's shaped, read from the kernel
wanshape clear my-container                                      # and clear-host / clear-vm
ping -c 60 192.0.2.10 > ping.txt && wanshape profile from-ping ping.txt --name lab   # build a profile from ping (read only)
wanshape profile from-capture call.pcapng --name site --direction up --delay 40ms          # from RTP in a capture
```

Every command takes several targets (`wanshape apply web api worker --profile 3g`, or `web,api,worker`). wanshape plans them all before changing anything, so an unknown name, a stopped container or a clash stops the command with nothing changed; if one apply then fails, the others are undone (`--keep-going` keeps them). Containers in the list that share a network namespace are shaped once. `--duration 10m` clears the shaping on its own.

A scenario file for `play` lists steps that must not overlap; a gap between steps leaves the container unshaped:

```toml
[[step]]
start = "0s"
duration = "2m"
profile = "office"

[[step]]
start = "2m"
duration = "30s"
profile = "bad-wifi"
```

## Scenario page

`wanshape view scenario.toml -o scenario.html` writes one static HTML file: the timeline, the steps, and the checks in words (overlaps refused, gaps with no shaping, unknown profiles). It works at desktop and phone widths and needs no scripts.

`wanshape view --edit -o editor.html` writes an editable page. Open it in a browser (no server, no network): change the steps, pick a profile (built-in or your own), open a scenario file, and save it as a TOML file that `wanshape play` accepts. The same checks run live while you edit, and saving is refused while there are errors. The scenario file is optional with `--edit`; without one you start from a blank page. Times must be whole seconds in the editor.

The read-only page has no editing, and wanshape does not serve either page.

## Documentation

| Page | What's in it |
|---|---|
| [Container mode](docs/CONTAINERS.md) | `apply`, pods and shared namespaces, pasta's loopback gap, and `--persist` with `wanshape follow` to survive restarts |
| [Host mode](docs/HOST-MODE.md) | `apply-host`: shaping a host-network container by its ports, `--remote-ports`, `--peer` |
| [VM mode](docs/VM-MODE.md) | `apply-vm` for libvirt VMs, restarts and the libvirt hook, user-mode (passt) VMs |
| [Root and sudo](docs/ROOT-AND-SUDO.md) | when root is needed, full sudo vs `--sudo` |
| [Profiles](docs/PROFILES.md) | the built-in profiles and what they measured, inline settings, extra netem options, your own profiles |
| [Status and recovery](docs/STATUS.md) | `status`, `--all`, `--prune`, `--watch`, `--json`, and `reapply` for stale targets |
| [Tests](docs/TESTING.md) | unit and integration tests, and what CI runs |
| [Agent skill](skills/network-impairment-testing/SKILL.md) | a `SKILL.md` that teaches AI coding agents (Claude Code, Cursor, Copilot...) to run wanshape tests safely: dry run, time limit, status, clear. Copy the folder into your agent's skills directory |
| [Design](docs/DESIGN.md), [measurements](docs/SPIKE-RESULTS.md), [JSON fields](docs/STATUS-JSON.md), [releasing](docs/RELEASING.md) | background and reference |

## Exit codes

0 success, 1 error, 2 unsupported target (e.g. `apply` on a host-network container), 3 prerequisite missing (e.g. host mode without root), 4 conflict (another tool's tc state, or overlapping host targets).

## Limitations

- A rootful container needs root: rootful Docker works with `--sudo` if you can run `docker` yourself; rootful Podman needs full `sudo` ([root and sudo](docs/ROOT-AND-SUDO.md)).
- Shaping is lost when a container or VM restarts (its namespace or tap goes away). `status` marks it stale; `wanshape reapply` restores it once, and `--persist` brings it back automatically ([containers](docs/CONTAINERS.md#keeping-shaping-across-restarts---persist-and-follow), [VMs](docs/VM-MODE.md)). The VM hook runs as root, so it installs only from a copy of wanshape that only root can change, not from pipx.
- Host mode matches by port: a port the container uses but doesn't declare isn't shaped, and loopback traffic never is.
- User-mode (passt) VMs have no host device: only their forwarded ports can be shaped, through host mode ([details](docs/VM-MODE.md#user-mode-vms-passt-and-qemusession)).

## Security

Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).
