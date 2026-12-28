"""Command-line interface for wanshape."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import __version__, persist, privilege, reapply, scenario, timer, vmhook
from . import status as status_view
from .backends import get_backend
from .errors import NamespaceAccessError, PrerequisiteError, UnsupportedTarget, WanshapeError
from .host import (
    HostBackend,
    build_host_apply,
    build_host_clear,
    host_lock,
    host_ports_for,
    inspect_host,
    parse_ports,
    remote_ports_from_container,
    require_root,
    resolve_host_iface,
    run_plan,
)
from .inspector import HANDLE, inspect_live, stats
from .planner import build_apply_plan, build_clear_plan
from .profiles import Direction, Profile, ProfileError, load_profiles
from .state import load_state, make_entry, save_state
from .target import Target, netns_members, resolve
from .vm import canonical_name, device_kind, resolve_vm

EXIT_ERROR = 1
EXIT_UNSUPPORTED = 2
EXIT_PREREQ = 3
EXIT_CONFLICT = 4


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wanshape",
        description="Apply netem/tc WAN impairments to one container, one service's "
        "ports (host mode) or one libvirt VM",
    )
    parser.add_argument("--version", action="version", version=f"wanshape {__version__}")
    parser.add_argument(
        "--sudo", action="store_true",
        help="run only the ip/tc commands through sudo, leaving this process, "
        "its config and its timers as the invoking user",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="check tools, kernel modules and runtimes")
    sub.add_parser("list", help="list available profiles")
    show = sub.add_parser("show", help="expand a profile")
    show.add_argument("profile")
    measure_cmd = sub.add_parser(
        "measure",
        help="probe a UDP echo responder and compare with profiles "
        "(run `echo` on the far side)")
    measure_cmd.add_argument("target", metavar="HOST:PORT")
    measure_cmd.add_argument("profile", nargs="+",
                             help="profile(s) to compare the measured path with")
    measure_cmd.add_argument("--count", type=int, default=500,
                             help="datagrams to send (default 500)")
    measure_cmd.add_argument("--interval-ms", type=float, default=20.0,
                             help="gap between datagrams in ms (default 20)")
    echo_cmd = sub.add_parser(
        "echo", help="reflect UDP datagrams back, for `measure` on the far side")
    echo_cmd.add_argument("--bind", default="0.0.0.0")
    echo_cmd.add_argument("--port", type=int, default=9999)

    prof = sub.add_parser("profile", help="build a profile from measurements")
    prof_sub = prof.add_subparsers(dest="profile_command", required=True)
    from_ping = prof_sub.add_parser(
        "from-ping", help="build a profile from a saved ping run (read only)")
    from_ping.add_argument("file", help="ping output file, or - for stdin")
    from_ping.add_argument("--name", required=True, help="name for the new profile")
    from_ping.add_argument("--save", action="store_true",
                           help="append it to your profiles.toml (never overwrites)")
    from_capture = prof_sub.add_parser(
        "from-capture", help="build one direction of a profile from RTP in a pcap (read only)")
    from_capture.add_argument("file", help="pcap or pcapng file")
    from_capture.add_argument("--name", required=True, help="name for the new profile")
    from_capture.add_argument("--direction", required=True, choices=("up", "down"),
                              help="which way the captured stream travelled")
    from_capture.add_argument("--delay", required=True, metavar="TIME",
                              help="one-way delay, e.g. 40ms (a capture cannot show it)")
    from_capture.add_argument("--ssrc", help="pick the stream with this SSRC (default: longest)")
    from_capture.add_argument("--clock-rate", type=int, metavar="HZ",
                              help="RTP clock rate, if it cannot be worked out")
    from_capture.add_argument("--count-gaps", action="store_true",
                              help="count packets missing across pauses of 1 s or more as loss")
    from_capture.add_argument("--save", action="store_true",
                              help="append it to your profiles.toml (never overwrites)")

    apply_cmd = sub.add_parser("apply", help="apply a profile to a container")
    apply_cmd.add_argument("container", nargs="+",
                           help="one or more containers (space- or comma-separated)")
    _add_profile_args(apply_cmd)
    apply_cmd.add_argument("--runtime", choices=("podman", "docker"))
    apply_cmd.add_argument("--iface", help="override the resolved interface")
    apply_cmd.add_argument("--persist", action="store_true",
                           help="remember these settings and re-apply them when the "
                           "container restarts (see `wanshape follow`)")
    apply_cmd.add_argument("--backend", choices=("auto", "nsenter", "sidecar"), default="auto")
    apply_cmd.add_argument("--force", action="store_true", help="replace foreign qdisc/filters")
    apply_cmd.add_argument("--allow-partial", action="store_true",
                           help="if one direction fails, keep the other instead of rolling back")

    run_p = sub.add_parser(
        "run",
        help="apply a profile, run a command, then clear",
        description="Apply a profile to one container, run CMD as the calling user, then "
        "clear the shaping, even if CMD fails. Write the command after `--`, e.g. "
        "wanshape run NAME --profile 3g -- pytest tests/",
    )
    run_p.add_argument("container", nargs="+", help="one container")
    _add_profile_args(run_p)
    run_p.add_argument("--runtime", choices=("podman", "docker"))
    run_p.add_argument("--iface", help="override the resolved interface")
    run_p.add_argument("--persist", action="store_true",
                       help="not allowed with run; refused with a message")
    run_p.add_argument("--backend", choices=("auto", "nsenter", "sidecar"), default="auto")
    run_p.add_argument("--force", action="store_true", help="replace foreign qdisc/filters")
    run_p.add_argument("--allow-partial", action="store_true",
                       help="if one direction fails, keep the other instead of rolling back")
    run_p.set_defaults(run_cmd=[])   # no `--` given: the handler says what is missing

    host = sub.add_parser(
        "apply-host",
        help="shape a host-network container (or any ports) on a host interface; needs root",
        description="Shape traffic by local port on a host interface. With a container "
        "name, the ports come from its wanshape.ports label or its *SIP_PORT and "
        "*PORT_LOW/HIGH environment variables; --ports overrides that, and then NAME is "
        "only a label and needs no container.",
    )
    host.add_argument("name", nargs="+",
                      help="host-network container(s), or a label when --ports is given")
    _add_profile_args(host)
    host.add_argument("--ports", help="local ports to shape, e.g. 5060,10000-20000 (UDP and TCP)")
    host.add_argument("--remote-ports", metavar="PORTS",
                      help="also shape traffic to/from these remote ports, e.g. 8088 for "
                      "clients on random local ports (SIP over WebSocket)")
    host.add_argument("--peer", metavar="ADDRESS",
                      help="only traffic with this address; alone, all traffic with it")
    host.add_argument("--runtime", choices=("podman", "docker"))
    where = host.add_mutually_exclusive_group()
    where.add_argument("--iface", help="host interface (default: the default route's)")
    where.add_argument("--via", metavar="ADDRESS",
                       help="use the interface that routes to ADDRESS, e.g. the PBX")

    vm = sub.add_parser(
        "apply-vm",
        help="shape a libvirt VM's network device (tap: network/bridge); needs root",
        description="Shape all of a libvirt VM's traffic on its host-side tap device "
        "(vnetN). Delay and loss apply to traffic to and from the VM, including other "
        "VMs on the same bridge. The shaping is lost when the VM restarts; apply again.",
    )
    vm.add_argument("domain", nargs="+", help="libvirt domain name(s)")
    _add_profile_args(vm)
    vm.add_argument("--connect", "-c", default="qemu:///system", metavar="URI",
                    help="libvirt URI (default qemu:///system)")
    vm.add_argument("--mac", help="which interface, when the VM has several")
    vm.add_argument("--persist", action="store_true",
                    help="re-apply whenever libvirt starts the VM (needs install-vm-hook once)")

    hook = sub.add_parser("vm-hook", help=argparse.SUPPRESS)
    hook.add_argument("hook_args", nargs="*")
    install_hook = sub.add_parser(
        "install-vm-hook",
        help="install the libvirt hook that re-applies --persist VM shaping; root")
    install_hook.add_argument(
        "--allow-user-writable", action="store_true",
        help="install it even though this wanshape can be changed without root (unsafe: "
        "whoever can change it gets root at the next VM start)")
    sub.add_parser("uninstall-vm-hook", help="remove that libvirt hook; root")

    clear_host = sub.add_parser("clear-host", aliases=["clear-vm"],
                                help="remove host-mode or VM shaping")
    clear_host.add_argument("name", nargs="*", help="target name(s)")
    clear_host.add_argument("--all", action="store_true", help="clear every host-mode target")
    clear_host.add_argument("--connect", "-c", default="qemu:///system", metavar="URI",
                            help="libvirt URI, to accept a VM's UUID or ID (clear-vm)")
    clear_host.add_argument("--dry-run", action="store_true")

    status = sub.add_parser("status", help="show live shaping state")
    status.add_argument("container", nargs="*", help="limit to these targets")
    status.add_argument("--all", action="store_true",
                        help="also scan every running container for wanshape shaping, "
                        "including any the state file doesn't know about")
    status.add_argument("--prune", action="store_true",
                        help="drop state entries for containers that are gone or recreated")
    status.add_argument("--json", action="store_true",
                        help="print a stable JSON document instead of human-readable text")
    status.add_argument("--watch", action="store_true",
                        help="refresh the view (with live counters) until Ctrl-C")
    status.add_argument("--interval", metavar="TIME", default="2s",
                        help="--watch refresh interval, e.g. 500ms, 1s, 5s (default 2s)")
    status.add_argument("--count", metavar="N", type=int,
                        help="--watch: stop after N refreshes")

    forget = sub.add_parser(
        "forget", help="stop re-applying a container's --persist shaping (keeps it for now)")
    forget.add_argument("container", nargs="+")

    follow = sub.add_parser(
        "follow", help="re-apply --persist container shaping whenever the container starts",
        description="Listen for container start events and re-apply the shaping recorded "
        "with `apply --persist`. Runs until Ctrl-C; run it as a systemd user service "
        "to make it automatic. Containers already restarted are handled first.")
    follow.add_argument("--once", action="store_true",
                        help="re-apply whatever is pending now, then exit")
    follow.add_argument("--runtime", choices=("podman", "docker"),
                        help="which runtime's events to follow (default: every one installed)")

    again = sub.add_parser(
        "reapply", help="re-apply the saved settings to stale targets (restarted or recreated)",
        description="Bring back the shaping of a target `wanshape status` reports as stale: "
        "a container that was restarted or recreated, or a VM that was restarted. Uses the "
        "settings wanshape saved; when it can't be sure (no saved settings, a different "
        "image, a timed apply) it refuses and prints the apply command to run instead. "
        "Other targets are not touched.")
    again.add_argument("name", nargs="*", help="target name(s)")
    again.add_argument("--all", action="store_true", help="every stale target")
    again.add_argument("--connect", "-c", default="qemu:///system", metavar="URI",
                       help="libvirt URI, for VMs (default qemu:///system)")
    again.add_argument("--dry-run", action="store_true", help="print commands only")

    play = sub.add_parser(
        "play", help="run a scenario file: profiles one after another on a container",
        description="Apply each step's profile at its start time for its duration, then clear. "
        "Clears at the end, on a failed step and on Ctrl+C. Runs in the foreground.",
    )
    play.add_argument("scenario", help="scenario TOML file (see docs)")
    play.add_argument("container", help="one container")
    play.add_argument("--runtime", choices=("podman", "docker"))
    play.add_argument("--iface", help="override the resolved interface")
    play.add_argument("--backend", choices=("auto", "nsenter", "sidecar"), default="auto")
    play.add_argument("--dry-run", action="store_true",
                      help="check the file and print the timeline; change nothing")

    view = sub.add_parser("view", help="write an HTML page of a scenario file (read-only, or --edit)",
                          description="Writes one self-contained HTML file: the timeline, "
                          "the steps and the checks. Without --edit the page is read-only. "
                          "With --edit the page can change the steps and save a TOML file that "
                          "`wanshape play` accepts; the scenario file is optional then (a blank "
                          "page is written). Nothing is served and no network is used.")
    view.add_argument("scenario", nargs="?", help="scenario TOML file (optional with --edit)")
    view.add_argument("--edit", action="store_true",
                      help="write an editable page instead of a read-only one")
    view.add_argument("-o", "--out", required=True, metavar="FILE", help="HTML file to write")

    clear = sub.add_parser("clear", help="remove wanshape's qdiscs")
    clear.add_argument("container", nargs="+")
    clear.add_argument("--direction", choices=("egress", "ingress", "both"), default="both")
    clear.add_argument("--runtime", choices=("podman", "docker"))
    clear.add_argument("--iface")
    clear.add_argument("--dry-run", action="store_true")
    clear.add_argument("--only-netns", type=int, help=argparse.SUPPRESS)   # used by timers
    clear.add_argument("--only-pid", type=int, help=argparse.SUPPRESS)     # used by timers
    # Accept --sudo on either side of the subcommand. SUPPRESS keeps an earlier
    # `--sudo` from being overwritten by the subparser's default.
    for command_parser in dict.fromkeys(sub.choices.values()):
        command_parser.add_argument(
            "--sudo", action="store_true", default=argparse.SUPPRESS,
            help="run only ip/tc through sudo (also accepted before the command)",
        )
    return parser


def _add_profile_args(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--profile", help="named profile")
    mode.add_argument("--delay", help="inline profile: one-way delay, e.g. 150ms "
                      "(needed for any inline setting; 0ms for no added delay)")
    parser.add_argument("--jitter", help="inline profile: delay variation, e.g. 30ms")
    parser.add_argument("--distribution", choices=("uniform", "normal", "pareto", "paretonormal"),
                        help="jitter distribution (inline profile)")
    parser.add_argument("--loss", help="inline profile: random loss percentage, e.g. 1%%")
    parser.add_argument("--loss-model",
                        help="inline profile: bursty loss, e.g. gemodel:1%%,25%%,100%%,0%%")
    parser.add_argument("--rate", help="inline profile: bandwidth cap, e.g. 768kbit")
    extra = parser.add_argument_group("more netem options (inline profile)")
    extra.add_argument("--delay-correlation", metavar="PCT",
                       help="how much each delay depends on the last, e.g. 25%%")
    extra.add_argument("--reorder", metavar="PCT[,CORR]",
                       help="send this share at once, ahead of others, e.g. 25%%,50%%")
    extra.add_argument("--duplicate", metavar="PCT", help="duplicate packets, e.g. 1%%")
    extra.add_argument("--corrupt", metavar="PCT", help="flip a bit in packets, e.g. 0.1%%")
    extra.add_argument("--slot", metavar="MIN[,MAX]",
                       help="release packets in bursts, e.g. 10ms,30ms (Wi-Fi, LTE)")
    extra.add_argument("--seed", help="fixed random seed, for repeatable runs")
    extra.add_argument("--raw-netem", metavar="ARGS",
                       help="further netem arguments, appended as given, e.g. \"ecn\"")
    parser.add_argument("--direction", choices=("egress", "ingress", "both"), default="both",
                        help="egress = upload from the target, ingress = download")
    parser.add_argument("--no-reorder", action="store_true",
                        help="attach pfifo under netem to prevent jitter reordering "
                        "(also overrides a profile's reorder_on_jitter)")
    parser.add_argument("--rate-mode", choices=("netem", "accurate"),
                        help="accurate: HTB enforces --rate, netem adds the rest "
                        "(steadier than netem's own rate); also overrides a profile's")
    parser.add_argument("--dry-run", action="store_true", help="print commands only")
    parser.add_argument("--keep-going", action="store_true",
                        help="with several targets: if one fails, keep the others "
                        "(default: undo them all)")
    parser.add_argument("--duration", metavar="TIME",
                        help="clear automatically after this long, e.g. 90s, 5m, 1h "
                        "(a one-shot systemd timer)")


def _profile_from_ping(args: argparse.Namespace) -> int:
    from .from_ping import parse, to_profile

    _check_profile_name(args.name)
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
    try:
        stats = parse(text)
    except ValueError as exc:
        raise WanshapeError(str(exc)) from exc
    return _emit_profile(args, *to_profile(stats, args.name))


def _profile_from_capture(args: argparse.Namespace) -> int:
    from .from_capture import CaptureError, clock_rate, measure, rtp_streams, to_profile
    from .profiles import _TIME, _to_ms

    _check_profile_name(args.name)
    if not _TIME.match(args.delay):
        raise WanshapeError(f"invalid --delay {args.delay!r}: use e.g. 40ms or 0ms")
    if args.clock_rate is not None and args.clock_rate <= 0:
        raise WanshapeError("--clock-rate must be a positive number")
    try:
        with open(args.file, "rb") as fh:
            streams = rtp_streams(fh)
        if args.ssrc:
            wanted = int(args.ssrc, 0)
            streams = [s for s in streams if s.key[4] == wanted]
        if not streams:
            raise WanshapeError("no RTP stream found (encrypted payloads are fine, "
                                "but the capture must include the UDP packets)")
        stream = streams[0]
        stats = measure(stream, args.clock_rate or clock_rate(stream), args.count_gaps)
    except OSError as exc:
        raise WanshapeError(f"cannot read {args.file}: {exc.strerror}") from exc
    except ValueError as exc:  # CaptureError, or a bad --ssrc
        message = str(exc) if isinstance(exc, CaptureError) else f"invalid --ssrc {args.ssrc!r}"
        raise WanshapeError(message) from exc
    toml, warnings = to_profile(stats, args.name, args.direction, _to_ms(args.delay))
    print(f"# stream: {stream.describe()}", file=sys.stderr)
    for other in streams[1:4]:
        print(f"# also in the capture: {other.describe()}", file=sys.stderr)
    return _emit_profile(args, toml, warnings)


def _check_profile_name(name: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise WanshapeError(f"invalid profile name {name!r}: letters, digits, '_', '-'")


def _emit_profile(args: argparse.Namespace, toml: str, warnings: list[str]) -> int:
    import tomllib

    from .profiles import _config_home, _profile_from

    name = args.name
    # Check the block the same way a saved profile is checked, before printing or saving.
    data = tomllib.loads(toml)
    profile = _profile_from(name, data["profiles"][name])
    profile.validate()
    print(toml)
    for note in warnings:
        print(f"# note: {note}", file=sys.stderr)
    if args.save:
        if name in load_profiles():
            raise WanshapeError(f"profile {name!r} already exists; choose another --name")
        path = _config_home() / "wanshape" / "profiles.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write("\n" + toml + "\n")
        print(f"# saved to {path} (nothing was shaped)", file=sys.stderr)
    return 0


def _split_run(argv: list[str]) -> tuple[list[str], list[str]] | None:
    """For `run ... -- CMD`: the options to parse as `apply`, and CMD. None if not a run."""
    if "--" not in argv:
        return None
    i = argv.index("--")
    head = list(argv[:i])
    # The subcommand is the first word that isn't an option (the global --sudo takes no value).
    words = [j for j, token in enumerate(head) if not token.startswith("-")]
    if not words or head[words[0]] != "run":
        return None
    return head, list(argv[i + 1:])


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    split = _split_run(raw)
    if split:
        head, command = split
        args = _parser().parse_args(head)
        args.command = "run"
        args.run_cmd = command
    else:
        args = _parser().parse_args(raw)
    if args.sudo:
        privilege.check_available()
    privilege.enable(args.sudo)
    try:
        handler = {"apply-host": _apply_host, "clear-host": _clear_host,
                   "clear-vm": _clear_host, "apply-vm": _apply_vm, "vm-hook": _vm_hook,
                   "install-vm-hook": _install_vm_hook, "reapply": _reapply,
                   "uninstall-vm-hook": _uninstall_vm_hook}.get(
            args.command) or getattr(_Commands, args.command)
        return handler(args)
    except ProfileError as exc:
        print(f"wanshape: invalid profile: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except WanshapeError as exc:
        print(f"wanshape: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("wanshape: interrupted", file=sys.stderr)
        return 130
    finally:
        privilege.enable(False)


class _Commands:
    @staticmethod
    def doctor(_args: argparse.Namespace) -> int:
        missing = [tool for tool in ("tc", "ip", "nsenter") if not shutil.which(tool)]
        if missing:
            print(f"MISSING tools: {', '.join(missing)}")
            return EXIT_PREREQ
        print("tools: tc, ip, nsenter found")
        runtimes = [r for r in ("podman", "docker") if shutil.which(r)]
        print("containers: " + (", ".join(runtimes) if runtimes else
                                "no podman or docker (container modes unavailable)"))
        print("VMs: " + ("virsh found" if shutil.which("virsh") else
                         "no virsh (apply-vm unavailable)"))
        modules = ("sch_netem", "ifb", "act_mirred", "cls_matchall", "cls_flower")
        for module in modules:
            if Path(f"/sys/module/{module}").exists():
                status = "loaded"
            else:
                result = subprocess.run(["modinfo", module], text=True, capture_output=True)
                status = "available (autoload on use)" if result.returncode == 0 else "NOT FOUND"
            print(f"{module}: {status}")
        print("root: " + ("yes" if os.geteuid() == 0 else
                          "no (fine for rootless containers; apply-host and apply-vm "
                          "need sudo or --sudo)"))
        return 0

    @staticmethod
    def measure(args: argparse.Namespace) -> int:
        from . import measure as meas
        host, _, port = args.target.rpartition(":")
        if not host or not port.isdigit():
            raise WanshapeError("the target is HOST:PORT, for example 10.0.0.2:9999")
        if not 1 <= int(port) <= 65535:
            raise WanshapeError(f"the port must be 1 to 65535, not {port}")
        if args.count < 1:
            raise WanshapeError("--count must be at least 1")
        if not args.interval_ms > 0:
            raise WanshapeError("--interval-ms must be more than 0")
        try:
            socket.getaddrinfo(host, int(port), socket.AF_INET, socket.SOCK_DGRAM)
        except socket.gaierror as exc:
            raise WanshapeError(f"cannot resolve {host!r}: {exc.strerror or exc}") from exc
        profiles = load_profiles()
        for name in args.profile:
            if name not in profiles:
                raise WanshapeError(f"unknown profile {name!r}; try `wanshape list`")
        result = meas.probe(host, int(port), count=args.count, interval_s=args.interval_ms / 1000)
        rows = [meas.report(profiles[name], result) for name in args.profile]
        print(meas.table(rows))
        return 0

    @staticmethod
    def echo(args: argparse.Namespace) -> int:
        from . import measure as meas
        try:
            meas.echo(args.bind, args.port)
        except KeyboardInterrupt:
            pass
        return 0

    @staticmethod
    def view(args: argparse.Namespace) -> int:
        from . import scenario_view, scenario_editor

        profiles = load_profiles()
        if args.edit:
            sc = scenario.load(args.scenario) if args.scenario else None
            page = scenario_editor.render(sc, profiles)
        else:
            if not args.scenario:
                print("wanshape view: give a scenario file, or use --edit for a blank page",
                      file=sys.stderr)
                return EXIT_ERROR
            sc = scenario.load(args.scenario)
            errors, notes = scenario.problems(sc, profiles)
            page = scenario_view.render(sc, profiles, errors, notes)
        Path(args.out).write_text(page, encoding="utf-8")
        print(f"wrote {args.out}")
        return 0

    def play(args: argparse.Namespace) -> int:
        sc = scenario.load(args.scenario)
        errors, notes = scenario.problems(sc, load_profiles())
        for line in scenario.plan_lines(sc):
            print(line)
        for note in notes:
            print(f"# {note}")
        if errors:
            for error in errors:
                print(f"wanshape: {error}", file=sys.stderr)
            return EXIT_ERROR
        if args.dry_run:
            return 0
        # `clear` takes no --backend, so only the options both commands share go to it.
        common = []
        if args.runtime:
            common += ["--runtime", args.runtime]
        if args.iface:
            common += ["--iface", args.iface]
        shared = ["--backend", args.backend, *common]

        def apply_step(profile_name: str, seconds: int) -> None:
            # --duration gives the step a systemd safety timer, so a hard kill still clears it.
            ns = _parser().parse_args(["apply", args.container, "--profile", profile_name,
                                       "--duration", f"{seconds}s", *shared])
            if _Commands.apply(ns) != 0:
                raise WanshapeError(f"could not apply {profile_name}")

        def clear_all() -> None:
            ns = _parser().parse_args(["clear", args.container, *common])
            _Commands.clear(ns)

        status = scenario.run(sc, apply_step, clear_all)
        return EXIT_ERROR if status == 1 else status

    @staticmethod
    def run(args: argparse.Namespace) -> int:
        """Apply a profile, run CMD as the calling user, then clear, whatever happens."""
        cmd = args.run_cmd
        names = _names(args.container)
        if not cmd:
            raise WanshapeError("give the command after `--`, e.g. "
                                "wanshape run NAME --profile 3g -- pytest tests/")
        if len(names) != 1:
            raise WanshapeError("run takes one container")
        if getattr(args, "persist", False):
            raise WanshapeError("--persist doesn't apply to run: the shaping is cleared "
                                "when the command ends")
        if not shutil.which(cmd[0]):
            raise WanshapeError(f"command not found: {cmd[0]}")
        if args.dry_run:
            _Commands.apply(args)   # prints the plan; changes nothing
            print(f"# would run: {shlex.join(cmd)}")
            return 0
        if _Commands.apply(args) != 0:
            return EXIT_ERROR
        clear_args = ["clear", names[0]]
        if args.runtime:
            clear_args += ["--runtime", args.runtime]
        if args.iface:
            clear_args += ["--iface", args.iface]
        clear_ns = _parser().parse_args(clear_args)
        cleared = False
        try:
            code = _exec_command(cmd)
        finally:
            try:
                _Commands.clear(clear_ns)
                cleared = True
            except WanshapeError as exc:
                print(f"wanshape: could not clear {names[0]}: {exc}; "
                      f"run `wanshape clear {names[0]}`", file=sys.stderr)
        return code if cleared else EXIT_ERROR

    @staticmethod
    def list(_args: argparse.Namespace) -> int:
        for name, profile in sorted(load_profiles().items()):
            print(f"{name:14} {profile.description}")
        return 0

    @staticmethod
    def show(args: argparse.Namespace) -> int:
        profiles = load_profiles()
        if args.profile not in profiles:
            raise WanshapeError(f"unknown profile {args.profile!r}; try `wanshape list`")
        p = profiles[args.profile]
        print(f"{p.name}: {p.description}")
        print(f"  reorder_on_jitter = {p.reorder_on_jitter}")
        for direction in ("up", "down"):
            d = getattr(p, direction)
            parts = [f"{key}={value}" for key, value in d.__dict__.items() if value is not None]
            print(f"  {direction}: {' '.join(parts)}")
        return 0

    @staticmethod
    def profile(args: argparse.Namespace) -> int:
        if args.profile_command == "from-capture":
            return _profile_from_capture(args)
        return _profile_from_ping(args)

    @staticmethod
    def apply(args: argparse.Namespace) -> int:
        if getattr(args, "persist", False) and getattr(args, "duration", None):
            raise WanshapeError("--persist and --duration don't mix: --duration clears "
                                "the shaping, --persist brings it back after a restart")
        seconds = _duration(args)
        profile = _profile_from_args(args)
        names = _names(args.container)
        # Resolve and plan every target before changing anything.
        preps = []
        seen: dict[int, str] = {}
        for name in names:
            target = resolve(name, args.runtime, args.iface)
            backend = get_backend(target, args.backend)
            target.verify()
            if target.netns_inode in seen:
                print(f"# {target.name} shares a network namespace with {seen[target.netns_inode]}"
                      ": shaped once", file=sys.stderr)
                continue
            seen[target.netns_inode] = target.name
            live = inspect_live(backend, target.iface)
            plan = build_apply_plan(profile, target.iface, args.direction, live, args.force)
            _print_plan(plan, backend, target)
            members = [m for m in netns_members(target) if m not in names]
            if members:
                print(f"# {target.name} shares its network namespace with {', '.join(members)}: "
                      "they are shaped too", file=sys.stderr)
            preps.append((target, backend, live, plan))
        if args.dry_run:
            return 0
        done, failed = [], []
        for prep in preps:
            if _apply_container(prep, args, profile, seconds):
                done.append(prep)
                continue
            failed.append(prep[0].name)
            if not args.keep_going:
                for target, backend, _, plan in reversed(done):
                    _rollback(target, backend, plan)
                    timer.cancel(_container_unit(target))
                return EXIT_ERROR
        _record_persist([p[0] for p in done], args, profile)
        return _summary([p[0].name for p in done], failed)

    @staticmethod
    def status(args: argparse.Namespace) -> int:
        if getattr(args, "watch", False):
            return _status_watch(args)
        if getattr(args, "count", None) is not None:
            raise WanshapeError("--count only works with --watch")
        return _status_once(args)

    @staticmethod
    def forget(args: argparse.Namespace) -> int:
        missing = 0
        for name in _names(args.container):
            if persist.forget(name):
                print(f"{name}: forgot the saved settings; current shaping is unchanged "
                      "and won't come back after a restart")
            else:
                print(f"wanshape: {name}: no saved (--persist) settings", file=sys.stderr)
                missing += 1
        return EXIT_ERROR if missing else 0

    @staticmethod
    def follow(args: argparse.Namespace) -> int:
        return _follow(args)

    @staticmethod
    def clear(args: argparse.Namespace) -> int:
        names = _names(args.container)
        if getattr(args, "only_netns", None) is None and not args.dry_run:
            # Clearing stops future re-applies too, even for a container that's down.
            records = persist.load()
            down = []
            for name in names:
                if name not in records:
                    continue
                try:
                    resolve(name, args.runtime, args.iface)
                except WanshapeError:
                    down.append(name)
            for name in down:
                persist.forget(name)
                names.remove(name)
                print(f"{name}: not running; forgot its saved (--persist) settings")
            if not names:
                return 0
        targets = [resolve(name, args.runtime, args.iface) for name in names]
        for target in targets:
            only = getattr(args, "only_netns", None)
            only_pid = getattr(args, "only_pid", None)
            # The kernel can hand a restarted container the same namespace inode;
            # its main PID changes, so both have to match.
            if (only is not None and only != target.netns_inode) or (
                    only_pid is not None and only_pid != target.pid):
                # A --duration timer from before the container was restarted: its
                # shaping went with the old namespace; leave the new one alone.
                print(f"{target.name}: restarted since this timer was set; nothing to clear")
                continue
            _clear_container(target, args)
            if only is None and not args.dry_run and persist.forget(target.name):
                print(f"{target.name}: forgot its saved (--persist) settings")
        return 0


def _exec_command(cmd: list[str], popen=subprocess.Popen) -> int:
    """Run CMD (no shell) and return its exit status; a killed command gives 128 + signal.

    Ctrl-C reaches the command from the terminal; it is also sent here when wanshape
    gets it alone. SIGTERM to wanshape is passed on. The command runs with no lock held.
    """
    proc = popen(cmd)
    previous = signal.getsignal(signal.SIGTERM)

    def pass_on(signum, _frame):
        proc.send_signal(signum)

    signal.signal(signal.SIGTERM, pass_on)
    sent_int = False
    try:
        while True:
            try:
                rc = proc.wait()
                break
            except KeyboardInterrupt:
                if not sent_int:
                    proc.send_signal(signal.SIGINT)
                    sent_int = True
    finally:
        signal.signal(signal.SIGTERM, previous)
    return 128 - rc if rc < 0 else rc


def _record_persist(targets: list[Target], args: argparse.Namespace, profile: Profile) -> None:
    """After a successful apply: record --persist targets, or warn about a stale record."""
    if args.dry_run:
        return
    records = persist.load()
    for target in targets:
        if getattr(args, "persist", False):
            persist.remember(target, profile, args.direction, args.iface)
            print(f"{target.name}: saved in {persist.path()}; `wanshape follow` re-applies "
                  "it when the container restarts")
        elif target.name in records:
            print(f"wanshape: {target.name} still has saved --persist settings from before "
                  f"({records[target.name]['profile'].get('name')}); add --persist to replace "
                  f"them or `wanshape forget {target.name}`", file=sys.stderr)


def _reapply_persisted(record: dict, dry_run: bool = False) -> tuple[str, str]:
    """Re-apply one --persist record if its container is back and unshaped.

    Returns (outcome, message), outcome one of: "shaped" (nothing to do),
    "applied", "planned" (dry run), "waiting" (container not running),
    "refused" (not safe, or a conflict), "failed".
    """
    name = record["name"]
    try:
        target = resolve(name, record.get("runtime"), record.get("iface"))
    except UnsupportedTarget as exc:
        return "refused", f"{name}: {exc}; not re-applying"
    except WanshapeError as exc:
        if "ambiguous" in str(exc):
            return "refused", f"{name}: {exc}; not re-applying"
        return "waiting", f"{name}: not running; re-applied when it starts"
    problem = persist.identity_problem(record, target)
    if problem:
        return "refused", (f"{problem}; not re-applying. Apply it again with --persist, "
                           f"or `wanshape forget {name}`")
    try:
        backend = get_backend(target)
        live = inspect_live(backend, target.iface)
    except WanshapeError as exc:   # e.g. a saved --iface the container no longer has (#40)
        return "failed", f"{name}: cannot inspect {target.iface}: {exc}; not re-applying"
    if live.egress or live.ingress:
        entry = _entry_for(load_state(), target)
        if entry is not None and entry.get("netns_inode") == target.netns_inode:
            persist.update_id(name, target.id)
            return "shaped", f"{name}: already shaped"
    try:
        profile = persist.profile_from(record)
        plan = build_apply_plan(profile, target.iface, record["direction"], live, False)
    except (WanshapeError, ProfileError, KeyError, TypeError) as exc:
        return "refused", f"{name}: {exc}; not re-applying"
    if live.egress or live.ingress:
        # wanshape's qdiscs, but no state entry for this namespace: someone else's.
        return "refused", (f"{name}: already shaped by another wanshape run (no state "
                           "entry for this namespace); not re-applying")
    if record.get("id") and record["id"] != target.id:
        print(f"# {name} was recreated (new container ID, same name and image)",
              file=sys.stderr)
    if dry_run:
        _print_plan(plan, backend, target)
        return "planned", f"{name}: would re-apply {profile.name} to {record['direction']}"
    args = argparse.Namespace(direction=record["direction"], allow_partial=False,
                              iface=record.get("iface"))
    if not _apply_container((target, backend, live, plan), args, profile, None):
        return "failed", f"{name}: re-apply failed; see above"
    persist.update_id(name, target.id)
    return "applied", f"{name}: re-applied {profile.name} to {record['direction']}"


def _guarded(name: str, step) -> tuple[str, str]:
    """Run one record's re-apply step; an error in it fails that record only (#40)."""
    try:
        return step()
    except (WanshapeError, KeyError, TypeError, ValueError) as exc:
        return "failed", f"{name}: {exc}; skipped"


def _reapply_pending(names: list[str] | None = None) -> int:
    """One pass over the --persist records; EXIT_ERROR if any was refused or failed."""
    code = 0
    for name, record in sorted(persist.load().items()):
        if names is not None and name not in names:
            continue
        outcome, message = _guarded(name, lambda r=record: _reapply_persisted(r))
        if outcome in ("refused", "failed"):
            print(f"wanshape: {message}", file=sys.stderr)
            code = EXIT_ERROR
        elif outcome != "applied":
            print(message)
    return code


def _reapply(args: argparse.Namespace) -> int:
    """`wanshape reapply`: one explicit recovery pass over stale targets (#32)."""
    names = _names(args.name)
    if args.all == bool(names):
        raise WanshapeError("give target name(s) or --all (every stale target)")
    entries = load_state()
    records = persist.load()
    by_name: dict[str, list[dict]] = {}
    for key, entry in entries.items():
        by_name.setdefault(entry.get("name") or key, []).append(entry)
    host_live = inspect_host(HostBackend())
    slots = {s.name: s for s in host_live.slots.values()}
    wanted = names or sorted(set(by_name) | set(records) | set(slots))
    outcomes: list[str] = []
    for name in wanted:
        if name in slots:
            outcome, message = _guarded(name, lambda n=name: _reapply_slot(slots[n], host_live,
                                                                           args))
        elif name in records:
            outcome, message = _guarded(
                name, lambda n=name: _reapply_persisted(records[n], args.dry_run))
            if outcome == "waiting":
                outcome, message = "refused", (
                    f"{name}: not running; start it first (`wanshape follow` re-applies "
                    "its saved settings when it starts)")
        elif name in by_name:
            outcome, message = _guarded(
                name, lambda n=name: _reapply_container(n, by_name[n], args.dry_run))
        else:
            outcome, message = "refused", f"{name}: no wanshape target by that name"
        outcomes.append(outcome)
        if outcome in ("refused", "failed"):
            print(f"wanshape: {message}", file=sys.stderr)
        elif outcome in ("shaped", "active"):
            if names:
                print(f"{name}: active; nothing to reapply")
        elif outcome == "planned":
            print(f"# {message}")
    if not any(o not in ("shaped", "active") for o in outcomes):
        if not names:
            print("no stale targets")
        return 0
    return EXIT_ERROR if any(o in ("refused", "failed") for o in outcomes) else 0


def _reapply_container(name: str, group: list[dict], dry_run: bool) -> tuple[str, str]:
    """Re-apply a container's state entry to its new network namespace."""
    entry = max(group, key=lambda e: e.get("applied_at") or "")
    command = reapply.container_command(name, entry.get("profile"), entry.get("settings"),
                                        entry.get("direction", "both"), entry.get("runtime"),
                                        entry.get("iface"))
    try:
        target = resolve(name, entry.get("runtime"), entry.get("iface"))
    except UnsupportedTarget as exc:
        return "refused", f"{name}: {exc}; not reapplying"
    except WanshapeError as exc:
        if "ambiguous" in str(exc):
            return "refused", f"{name}: {exc}; not reapplying"
        return "refused", (f"{name}: not running; start it, then `wanshape reapply {name}` "
                           f"(or forget it: `wanshape status --prune`)")
    try:
        backend = get_backend(target)
        live = inspect_live(backend, target.iface)
    except WanshapeError as exc:   # one bad entry must not stop `reapply --all` (#40)
        return "failed", f"{name}: cannot inspect {target.iface}: {exc}; not reapplying"
    shaped = live.egress or live.ingress
    # The kernel can reuse a namespace's inode number: only live shaping is proof.
    if shaped and any(e.get("netns_inode") == target.netns_inode for e in group):
        return "active", f"{name}: active"
    problem = reapply.entry_identity_problem(entry, target)
    if problem:
        return "refused", (f"{problem}; not reapplying. If it is the right container: "
                           f"`{command}`")
    if entry.get("until"):
        return "refused", (f"{name}: was applied with --duration (until "
                           f"{time.strftime('%H:%M', time.localtime(entry['until']))}); "
                           f"wanshape doesn't restart a timed run. Run `{command} --duration TIME`")
    profile, note = reapply.profile_for(entry.get("profile"), entry.get("settings"))
    if profile is None:
        return "refused", f"{name}: {note}; not guessing. Run `{command}`"
    if note:
        print(f"# {name}: {note}", file=sys.stderr)
    if shaped:
        return "refused", (f"{name}: already has wanshape shaping with no state entry for "
                           "this namespace; check `wanshape status`")
    try:
        plan = build_apply_plan(profile, target.iface, entry["direction"], live, False)
    except WanshapeError as exc:
        return "refused", f"{name}: {exc}; not reapplying"
    if dry_run:
        _print_plan(plan, backend, target)
        return "planned", f"{name}: would re-apply {profile.name} to {entry['direction']}"
    args = argparse.Namespace(direction=entry["direction"], allow_partial=False,
                              iface=entry.get("iface"))
    if not _apply_container((target, backend, live, plan), args, profile, None):
        return "failed", f"{name}: reapply failed; see above"
    return "applied", f"{name}: re-applied {profile.name} to {entry['direction']}"


def _reapply_slot(slot, live, args: argparse.Namespace) -> tuple[str, str]:
    """Re-apply a VM target to the VM's new tap; host-mode targets only get advice."""
    name = slot.name
    if live.iface(slot.iface).exists:
        return "active", f"{name}: active"
    saved = vmhook.load().get(name) if slot.kind == "vm" else None
    settings = saved.get("profile") if saved else reapply.host_settings(slot)
    command = reapply.host_command(slot, settings)
    if slot.kind != "vm":
        return "refused", (f"{name}: interface {slot.iface} is gone. When it is back, run "
                           f"`{command}`; or `wanshape clear-host {name}`")
    if slot.until:
        return "refused", (f"{name}: was applied with --duration (until "
                           f"{time.strftime('%H:%M', time.localtime(slot.until))}); "
                           f"wanshape doesn't restart a timed run. Run `{command} --duration TIME`")
    profile, note = reapply.profile_for(slot.profile, settings)
    if profile is None:
        return "refused", f"{name}: {note}; not guessing. Run `{command}`"
    if note:
        print(f"# {name}: {note}", file=sys.stderr)
    try:
        iface = resolve_vm(name, args.connect, slot.mac)
    except WanshapeError as exc:
        return "refused", f"{name}: {exc}; start the VM, then `wanshape reapply {name}`"
    vm_args = argparse.Namespace(direction=slot.direction, dry_run=args.dry_run,
                                 keep_going=False, persist=False)
    with host_lock() if not args.dry_run else contextlib.nullcontext():
        code = _plan_and_run_vms(vm_args, profile, None, HostBackend(), [(name, iface)])
    if code:
        return "failed", f"{name}: reapply failed; see above"
    if args.dry_run:
        return "planned", f"{name}: would re-apply {profile.name} to {iface.device}"
    return "applied", f"{name}: re-applied {profile.name} to {iface.device}"


def _event_command(runtime: str) -> list[str]:
    if runtime == "podman":
        return ["podman", "events", "--format", "json", "--filter", "type=container",
                "--filter", "event=start", "--filter", "event=restart"]
    return ["docker", "events", "--format", "{{json .}}", "--filter", "type=container",
            "--filter", "event=start", "--filter", "event=restart"]


def _handle_event(line: str, sleep=time.sleep) -> str | None:
    """Re-apply the --persist record for the container in one event line, if any."""
    event = persist.parse_event(line)
    if event is None:
        return None
    name, container_id = event
    records = persist.load()
    record = records.get(name) or next(
        (r for r in records.values() if container_id and r.get("id") == container_id), None)
    if record is None:
        return None
    for attempt in range(3):   # a start event can come just before the PID is ready
        outcome, message = _reapply_persisted(record)
        if outcome != "waiting":
            break
        sleep(1 + attempt)
    if outcome in ("refused", "failed"):
        print(f"wanshape: {message}", file=sys.stderr)
    else:
        print(message)
    sys.stdout.flush()
    return outcome


def _follow(args: argparse.Namespace, popen=subprocess.Popen) -> int:
    code = _reapply_pending()
    if args.once:
        return code
    runtimes = [args.runtime] if args.runtime else [
        r for r in ("podman", "docker") if shutil.which(r)]
    if not runtimes:
        raise WanshapeError("no container runtime found (podman or docker)")
    import queue
    import signal
    import threading

    def stop_on_term(_signum, _frame):
        raise KeyboardInterrupt   # systemd stops a service with SIGTERM: exit cleanly

    with contextlib.suppress(ValueError):   # only possible in the main thread
        signal.signal(signal.SIGTERM, stop_on_term)
    lines: queue.Queue = queue.Queue()
    procs: list = []
    stop = threading.Event()

    def reader(runtime: str) -> None:
        delay = 1
        while not stop.is_set():
            try:
                proc = popen(_event_command(runtime), stdout=subprocess.PIPE, text=True)
            except OSError as exc:
                lines.put((runtime, None, f"cannot follow {runtime} events: {exc}", True))
                return
            procs.append(proc)
            for line in proc.stdout:
                lines.put((runtime, line, None, False))
                delay = 1
            proc.wait()
            if stop.is_set():
                return
            lines.put((runtime, None, f"{runtime} events exited ({proc.returncode}); "
                                      f"restarting in {delay}s", False))
            stop.wait(delay)
            delay = min(delay * 2, 60)

    print(f"following {', '.join(runtimes)} container starts; "
          f"{len(persist.load())} container(s) saved with --persist (Ctrl-C to stop)")
    sys.stdout.flush()
    for runtime in runtimes:
        threading.Thread(target=reader, args=(runtime,), daemon=True).start()
    dead: set[str] = set()
    try:
        while True:
            runtime, line, note, fatal = lines.get()
            if note:
                print(f"wanshape: {note}", file=sys.stderr)
                if fatal:
                    dead.add(runtime)
                    if dead == set(runtimes):   # nothing left to listen to: don't hang
                        print("wanshape: no container event reader could start",
                              file=sys.stderr)
                        return EXIT_ERROR
                continue
            try:
                _handle_event(line)
            except WanshapeError as exc:   # keep following: one bad event isn't fatal
                print(f"wanshape: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        return 0
    finally:
        stop.set()
        for proc in procs:
            with contextlib.suppress(OSError):
                proc.terminate()


def _parse_interval(text: str) -> float:
    """--interval: plain seconds, or a number with ms, s or m."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m)?", text.strip())
    if not match:
        raise WanshapeError(f"invalid interval {text!r} (e.g. 500ms, 1s, 5s)")
    value = float(match.group(1)) * {"ms": 0.001, "s": 1, "m": 60, None: 1}[match.group(2)]
    if value < 0.2:
        raise WanshapeError("interval must be at least 200ms")
    return value


def _status_watch(args: argparse.Namespace, sleep=time.sleep, clock=time.strftime) -> int:
    """Re-run the status snapshot every --interval until Ctrl-C (or --count refreshes).

    Read-only: nothing is applied or cleared, and Ctrl-C between or during refreshes
    exits 0. On a terminal the screen is redrawn; otherwise each refresh is appended
    with a header line, and with --json each refresh is one JSON document per line.
    """
    interval = _parse_interval(args.interval)
    if args.count is not None and args.count < 1:
        raise WanshapeError("--count must be at least 1")
    as_json = getattr(args, "json", False)
    redraw = sys.stdout.isatty() and not as_json
    shown = 0
    try:
        while True:
            if redraw:
                sys.stdout.write("\033[H\033[2J")
            if not as_json:
                print(f"wanshape status --watch, every {args.interval} "
                      f"({clock('%H:%M:%S')}, Ctrl-C to stop)")
            code = _status_once(args, compact=True)
            sys.stdout.flush()
            if code and not shown:
                return code  # a named target doesn't exist: nothing to watch
            args.prune = False  # prune once, not on every refresh
            shown += 1
            if args.count is not None and shown >= args.count:
                return 0
            if not as_json:
                print()
            sleep(interval)
    except KeyboardInterrupt:
        if not as_json:
            print()
        return 0


def _status_once(args: argparse.Namespace, compact: bool = False) -> int:
    """Collect one live snapshot, then render it as text or versioned JSON."""
    as_json = getattr(args, "json", False)
    entries = load_state()
    if args.prune:
        _prune(entries, stream=sys.stderr if as_json else None)
        entries = load_state()
    targets: list[tuple[Target, dict | None]] = []
    names = _names(args.container)
    missing_messages: list[str] = []
    records = persist.load()
    if names:
        host_names = {s.name for s in inspect_host(HostBackend()).slots.values()}
        for name in names:
            try:
                target = resolve(name)
                targets.append((target, _entry_for(entries, target)
                                or _entry_by_name(entries, target)))
            except NamespaceAccessError as exc:
                missing_messages.append(f"{name}: can't check it: {exc}")
            except WanshapeError:
                # Host-network containers, labels and VMs live in host/VM mode only.
                if name not in host_names and name not in records:
                    missing_messages.append(
                        f"{name}: no wanshape shaping (not a running container, "
                        "and no host or VM target by that name)"
                    )
    else:
        for entry in entries.values():
            target = None
            no_access = None
            for key in (entry.get("id"), entry.get("name")):
                if not key:
                    continue
                try:
                    target = resolve(key, entry.get("runtime"))
                    break
                except NamespaceAccessError as exc:
                    no_access = exc
                    break
                except WanshapeError:
                    pass
            if no_access is not None:
                print(f"wanshape: {entry.get('name')}: can't check it: {no_access}",
                      file=sys.stderr)
                continue
            if target is None:
                print(f"wanshape: {entry.get('name')}: container is gone "
                      "(`wanshape status --prune` forgets it)", file=sys.stderr)
                continue
            if any(t.netns_inode == target.netns_inode for t, _ in targets):
                continue  # another name for a namespace already listed
            targets.append((target, entry))
        if args.all:
            known = {t.netns_inode for t, _ in targets}
            for target in _scan_running():
                if target.netns_inode not in known:
                    known.add(target.netns_inode)
                    targets.append((target, None))

    # --persist records: a restarted container shows as pending until re-applied.
    pending: list[dict] = []
    listed = {t.name for t, _ in targets}
    for name, record in sorted(records.items()):
        if name in listed or (names and name not in names):
            continue
        try:
            target = resolve(name, record.get("runtime"), record.get("iface"))
        except WanshapeError:
            pending.append(record)
            continue
        if not any(t.netns_inode == target.netns_inode for t, _ in targets):
            targets.append((target, _entry_for(entries, target)))

    host_backend = HostBackend()
    host_live = inspect_host(host_backend)
    host_slots = [
        slot for slot in sorted(host_live.slots.values(), key=lambda x: x.slot)
        if not names or slot.name in names
    ]
    host_rows = []
    for slot in host_slots:
        gone = not host_live.iface(slot.iface).exists
        raw_stats = None
        if not as_json:
            raw_stats = [
                host_backend.run(["tc", "-s", "qdisc", "show", "dev", dev]).strip()
                for dev in (slot.up, slot.down)
            ]
        host_rows.append((slot, gone, raw_stats))

    container_rows = []
    for target, entry in targets:
        backend = get_backend(target)
        live = inspect_live(backend, target.iface)
        if (entry is None and args.all and not names and not (live.egress or live.ingress)
                and target.name not in records):
            continue  # scanned and not shaped: not worth a line
        if (entry and entry.get("name") == target.name
                and entry.get("netns_inode") == target.netns_inode
                and not (live.egress or live.ingress)):
            # Restarted or recreated, and the kernel reused the namespace's inode
            # number: the entry is for a namespace that no longer exists.
            entry = {**entry, "netns_inode": None}
        raw_stats = stats(backend, target.iface) if not as_json and (
            live.egress or live.ingress) else None
        container_rows.append((target, entry, live, raw_stats))

    if as_json:
        for message in missing_messages:
            print(message, file=sys.stderr)
        vm_records = vmhook.load()
        rows = [status_view.host_record(slot, gone, slot.kind == "vm" and slot.name in vm_records)
                for slot, gone, _ in host_rows]
        rows += [status_view.container_record(target, entry, live, target.name in records,
                                                 records.get(target.name))
                 for target, entry, live, _ in container_rows]
        rows += [status_view.pending_record(record) for record in pending]
        print(json.dumps({"schema_version": status_view.SCHEMA_VERSION, "targets": rows},
                         indent=None if compact else 2, sort_keys=True))
        return EXIT_ERROR if missing_messages else 0

    for message in missing_messages:
        print(message)
    for slot, gone, raw_stats in host_rows:
        what = (f"vm mode, device={slot.iface}" if slot.kind == "vm"
                else f"host mode, iface={slot.iface} {slot.describe()}")
        left = timer.remaining(slot.until)
        print(f"{slot.name}: {what} profile={slot.profile} direction={slot.direction}"
              + (f" ({left})" if left else "")
              + (f" STALE ({slot.iface} is gone; `wanshape reapply {slot.name}` or clear-host)"
                 if gone else ""))
        for text in raw_stats or []:
            print(text)
    for target, entry, live, raw_stats in container_rows:
        profile = entry.get("profile", "unknown") if entry else "unknown"
        stale = bool(entry and entry.get("netns_inode") != target.netns_inode)
        left = timer.remaining(entry.get("until")) if entry else None
        active = live.egress or live.ingress
        record = records.get(target.name)
        if record and not entry:
            profile = record["profile"].get("name", profile)
        if record and (stale or not active):
            note = (" PENDING REAPPLY (saved with --persist; `wanshape follow` "
                    "re-applies it)")
        elif stale:
            note = f" STALE (container recreated; `wanshape reapply {target.name}`)"
        else:
            note = " persist" if record else ""
        print(f"{target.name}: profile={profile}"
              f" egress={'on' if live.egress else 'off'}"
              f" ingress={'on' if live.ingress else 'off'}"
              + (f" ({left})" if left and active else "")
              + note)
        if raw_stats is not None:
            print(raw_stats)
    for record in pending:
        print(f"{record['name']}: profile={record['profile'].get('name')} "
              f"direction={record['direction']} PENDING REAPPLY (container not running; "
              "saved with --persist)")
    shown = len(host_rows) + len(container_rows) + len(pending)
    if not shown and not missing_messages:
        print("no wanshape shaping found" if args.all else "no wanshape state found")
    return EXIT_ERROR if missing_messages else 0


def _clear_container(target: Target, args: argparse.Namespace) -> None:
    """Clear one container target (any member of a shared namespace)."""
    backend = get_backend(target, "auto")
    entry = _entry_for(load_state(), target)
    target.verify()
    live = inspect_live(backend, target.iface)
    # With no state record (pruned, another user, a pre-0.4 file), a clsact that
    # holds wanshape's own filter is taken to be wanshape's.
    added_clsact = (bool(entry.get("added_clsact")) if entry and "added_clsact" in entry
                    else live.our_filter)
    entry = entry or {}
    plan = build_clear_plan(
        target.iface, args.direction, live, added_clsact, entry.get("prior_root_qdisc"),
    )
    if plan.empty:
        print(f"{target.name}: nothing to clear")
        return
    _print_plan(plan, backend, target)
    if args.dry_run:
        return
    for command in plan.commands:
        target.verify()
        backend.run(command)
    left = inspect_live(backend, target.iface)
    entries = load_state()
    if left.egress or left.ingress:
        # Only one direction was cleared: keep the entry (and any timer) for the other.
        entry = _entry_for(entries, target)
        if entry is not None:
            entry["direction"] = "egress" if left.egress else "ingress"
            save_state(entries)
        print(f"{target.name}: cleared {args.direction}; "
              f"{'egress' if left.egress else 'ingress'} still shaped")
        return
    timer.cancel(_container_unit(target))
    timer.cancel_legacy("container", target.name)
    for key in [k for k, e in entries.items()
                if k == target.id or e.get("netns_inode") == target.netns_inode]:
        entries.pop(key)
    save_state(entries)
    print(f"{target.name}: cleared; state removed")


def _apply_container(prep, args: argparse.Namespace, profile: Profile,
                     seconds: int | None) -> bool:
    """Apply one planned container target; False if it failed (and was handled)."""
    target, backend, live, plan = prep
    applied: list[str] = []
    failure: tuple[str, WanshapeError] | None = None
    for group in ("egress", "ingress"):
        if not getattr(plan, group):
            continue
        try:
            for command in getattr(plan, group):
                target.verify()
                backend.run(command)
        except WanshapeError as exc:   # a failed command, or the target went away
            failure = (group, exc)
            break
        applied.append(group)
    if failure:
        failed_group, error = failure
        print(f"wanshape: {target.name}: {failed_group} shaping failed: {error}", file=sys.stderr)
        if applied and args.allow_partial:
            _save_and_report(target, profile.name, "+".join(applied), live, plan, partial=True,
                             profile=profile, iface=getattr(args, "iface", None))
            print(f"wanshape: {'+'.join(applied)} remains active; run `wanshape clear "
                  f"{target.name}`", file=sys.stderr)
        else:
            _rollback(target, backend, plan)
        return False
    # One timer per network namespace: shared by every member of a pod.
    unit = _container_unit(target)
    try:
        for member in [target.name, *netns_members(target)]:   # pre-0.4 timers, any member
            timer.cancel_legacy("container", member)
        if seconds:
            guard = ["--only-netns", str(target.netns_inode)]
            if target.owns_netns:
                # A pod member can restart (new PID) while the pod keeps its
                # namespace and the shaping; only an owner's PID tells restarts apart.
                guard += ["--only-pid", str(target.pid)]
            timer.schedule(unit, seconds, ["clear", target.id, "--runtime", target.runtime,
                                           "--iface", target.iface, *guard,
                                           *(["--sudo"] if privilege.enabled() else [])])
        else:
            timer.cancel(unit)
    except WanshapeError as exc:
        print(f"wanshape: {target.name}: {exc}", file=sys.stderr)
        _rollback(target, backend, plan)
        return False
    _save_and_report(target, profile.name, args.direction, live, plan,
                     until=timer.until(seconds) if seconds else None,
                     profile=profile, iface=getattr(args, "iface", None))
    return True


def _container_unit(target: Target) -> str:
    return timer.unit_name("container", f"netns{target.netns_inode}")


def _names(values) -> list[str]:
    """Targets from positional arguments: space- and/or comma-separated, deduplicated."""
    if isinstance(values, str):
        values = [values]
    names: list[str] = []
    for value in values or []:
        for name in str(value).split(","):
            name = name.strip()
            if name and name not in names:
                names.append(name)
    return names


def _summary(done: list[str], failed: list[str]) -> int:
    if failed:
        print(f"wanshape: failed: {', '.join(failed)}"
              + (f"; applied: {', '.join(done)}" if done else ""), file=sys.stderr)
        return EXIT_ERROR
    return 0


def _simulate(live, plan) -> None:
    """Record a planned host/VM target in `live`, so later targets plan around it."""
    slot = plan.slot
    live.slots = {k: v for k, v in live.slots.items() if v.name != slot.name}
    live.slots[slot.slot] = slot
    live.ifbs |= {slot.up, slot.down}
    state = live.iface(slot.iface)
    state.clsact = True
    for command in plan.commands:
        if command[:3] == ["tc", "filter", "add"]:
            state.prefs(command[5]).add(int(command[7]))


def _run_host_plans(backend, plans, args: argparse.Namespace, profile: Profile,
                    seconds: int | None) -> int:
    """Apply planned host/VM targets in order; all or nothing unless --keep-going."""
    require_root()
    done, failed = [], []
    for name, plan in plans:
        error: WanshapeError | None = None
        cleaned = True
        try:
            # On failure run_plan itself undoes exactly what it created, and nothing
            # that was there before.
            run_plan(backend, plan.commands)
        except WanshapeError as exc:
            error = exc
        else:
            try:
                _host_timer(plan.slot.kind, name, seconds)
            except WanshapeError as exc:
                # The shaping this run applied is complete but has no timer: take it
                # off again (only this run's target exists under this name now).
                error = exc
                try:
                    _undo_host_target(backend, name)
                except WanshapeError as cleanup:
                    cleaned = False
                    print(f"wanshape: {name}: clean-up: {cleanup}", file=sys.stderr)
        if error is not None:
            if plan.slot.added_clsact:   # only a clsact wanshape added or co-owned
                try:
                    _tidy_clsact(backend, plan.slot.iface)
                except WanshapeError as cleanup:
                    cleaned = False
                    print(f"wanshape: {name}: clean-up: {cleanup}", file=sys.stderr)
            what = ("rolled back" if cleaned else
                    "only partly rolled back; check `wanshape status`")
            if plan.replaces:
                what += "; its earlier shaping had already been removed, so it is now unshaped"
            print(f"wanshape: {name}: failed and was {what}: {error}", file=sys.stderr)
            failed.append(name)
            if not args.keep_going:
                for done_name, done_plan in reversed(done):
                    try:
                        _undo_host_target(backend, done_name)
                    except WanshapeError as cleanup:
                        # Still shaped: keep its timer so it is cleared in the end.
                        print(f"wanshape: {done_name}: could not undo, still shaped: "
                              f"{cleanup}", file=sys.stderr)
                        continue
                    timer.cancel(timer.unit_name(done_plan.slot.kind, done_name))
                    print(f"wanshape: {done_name}: undone (use --keep-going to keep "
                          "the targets that worked)", file=sys.stderr)
                return EXIT_ERROR
            continue
        try:
            reapply.remember_host(name, profile)
        except OSError as exc:   # only `wanshape reapply` needs it
            print(f"wanshape: {name}: could not save the settings for reapply: {exc}",
                  file=sys.stderr)
        print(f"{name}: applied {profile.name} to {args.direction} on {plan.slot.iface}"
              + (f" {plan.slot.describe()}" if plan.slot.describe() else ""))
        done.append((name, plan))
    return _summary([n for n, _ in done], failed)


def _undo_host_target(backend, name: str) -> None:
    live = inspect_host(backend)
    slot = live.by_name(name)
    if slot:
        for command in build_host_clear(slot, live):
            backend.run_result(command)


def _tidy_clsact(backend, iface: str) -> None:
    """Remove a clsact left with no filters and no wanshape target after a failure."""
    live = inspect_host(backend, [iface])
    state = live.iface(iface)
    used = any(s.iface == iface for s in live.slots.values())
    if state.exists and state.clsact and not used and not (
            state.egress_prefs or state.ingress_prefs):
        backend.run_result(["tc", "qdisc", "del", "dev", iface, "clsact"])


def _apply_host(args: argparse.Namespace) -> int:
    seconds = _duration(args)
    profile = _profile_from_args(args)
    names = _names(args.name)
    if len(names) > 1 and (args.ports or args.remote_ports or args.peer):
        raise WanshapeError(
            "--ports, --remote-ports and --peer describe one target: give one name, or "
            "label each container (wanshape.ports, wanshape.remote_ports)")
    backend = HostBackend()
    iface = resolve_host_iface(backend, args.iface, args.via or args.peer)
    looked_up = []
    for name in names:   # container lookups first, outside the lock
        remote = (parse_ports(args.remote_ports) if args.remote_ports
                  else remote_ports_from_container(name, args.runtime))
        ports, source = host_ports_for(name, args.runtime, args.ports,
                                       optional=bool(remote or args.peer))
        looked_up.append((name, remote, ports, source))
    with host_lock() if not args.dry_run else contextlib.nullcontext():
        return _plan_and_run_host(args, profile, seconds, backend, iface, looked_up)


def _plan_and_run_host(args, profile, seconds, backend, iface, looked_up) -> int:
    live = inspect_host(backend, [iface])
    plans = []
    for name, remote, ports, source in looked_up:
        plan = build_host_apply(name, profile, ports, iface, args.direction, live,
                                remote_ports=remote, peer=args.peer,
                                until=timer.until(seconds) if seconds else None)
        print(f"# host target: {name}, {plan.slot.describe()} (local ports from {source})")
        print(f"# iface {iface}, slot {plan.slot.slot}, {args.direction}")
        for command in plan.commands:
            print("+ " + shlex.join(command))
        _simulate(live, plan)
        plans.append((name, plan))
    if args.dry_run:
        return 0
    return _run_host_plans(backend, plans, args, profile, seconds)


def _apply_vm(args: argparse.Namespace) -> int:
    if args.persist:
        privilege.require_direct_root("--persist records the VM", vmhook.CONFIG)
    seconds = _duration(args)
    profile = _profile_from_args(args)
    names = _names(args.domain)
    if len(names) > 1 and args.mac:
        raise WanshapeError("--mac picks one VM's interface: give one VM with it")
    vms = [(canonical_name(name, args.connect), resolve_vm(name, args.connect, args.mac))
           for name in names]
    backend = HostBackend()
    # virsh lookups are done above, outside the lock: the libvirt hook waits on
    # this lock while libvirt holds the VM, and virsh would wait for libvirt.
    with host_lock() if not args.dry_run else contextlib.nullcontext():
        return _plan_and_run_vms(args, profile, seconds, backend, vms)


def _plan_and_run_vms(args, profile, seconds, backend, vms) -> int:
    live = inspect_host(backend, [iface.device for _, iface in vms])
    plans = []
    for name, iface in vms:
        plan = build_host_apply(name, profile, [], iface.device, args.direction, live,
                                kind="vm", until=timer.until(seconds) if seconds else None,
                                device=device_kind(iface.type), mac=iface.mac)
        print(f"# VM: {name}, {iface.type} {iface.source}, MAC {iface.mac}")
        print(f"# host device {iface.device}, slot {plan.slot.slot}, {args.direction} "
              "(egress = from the VM)")
        for command in plan.commands:
            print("+ " + shlex.join(command))
        _simulate(live, plan)
        plans.append((name, plan))
    if args.dry_run:
        return 0
    code = _run_host_plans(backend, plans, args, profile, seconds)
    if code == 0 and args.persist:
        for name, iface in vms:
            vmhook.remember(name, profile, args.direction, iface.mac, device_kind(iface.type))
        print(f"recorded in {vmhook.CONFIG}: re-applied whenever libvirt starts "
              + ", ".join(n for n, _ in vms))
        if not vmhook.HOOK.exists():
            print("wanshape: the libvirt hook isn't installed yet: run "
                  "`wanshape install-vm-hook` once", file=sys.stderr)
    return code


def _vm_hook(args: argparse.Namespace) -> int:
    """Called by libvirt (see vmhook.py). Never fails, so it never blocks a VM start."""
    hook_args = list(args.hook_args) + ["", "", ""]
    domain, operation, sub_operation = hook_args[:3]
    try:
        xml_text = sys.stdin.read() if not sys.stdin.isatty() else ""
        backend = HostBackend()

        def apply_fn(name, profile, direction, device, device_type="tap", mac=None):
            live = inspect_host(backend, [device])
            plan = build_host_apply(name, profile, [], device, direction, live, kind="vm",
                                    device=device_type, mac=mac)
            try:
                run_plan(backend, plan.commands)
            except WanshapeError:
                if plan.slot.added_clsact:   # e.g. one taken over from a stale slot
                    _tidy_clsact(backend, device)
                raise

        def release_fn(name):
            live = inspect_host(backend)
            slot = live.by_name(name)
            if slot and not live.iface(slot.iface).exists:
                for command in build_host_clear(slot, live):
                    backend.run_result(command)

        acts = (operation, sub_operation) in (("started", "begin"), ("release", "end"))
        if not acts:
            return 0   # nothing to do: don't wait for the lock at all
        if domain not in vmhook.load():
            vmhook.log(f"{domain} {operation} {sub_operation}: not a wanshape VM")
            return 0
        unsafe = vmhook.writable_without_root()
        if unsafe:
            vmhook.log(f"WARNING: running as root from code that can be changed without root "
                       f"({unsafe[0]}); reinstall wanshape root-owned and run "
                       "install-vm-hook again (#43)", vmhook.LOG_WARNING)
        # Wait at most 30 s for a running wanshape command: never block a VM start.
        with host_lock(timeout=30):
            done = vmhook.run_hook(domain, operation, sub_operation, xml_text, apply_fn,
                                   release_fn)
        vmhook.log(f"{domain} {operation} {sub_operation}: {done}")
    except Exception as exc:  # noqa: BLE001 - a hook must never fail the VM start
        vmhook.log(f"{domain} {operation} {sub_operation}: {exc}", vmhook.LOG_ERR)
    return 0


_HOOK_UNSAFE = ("the libvirt hook runs this wanshape as root on every VM start, but these "
                "can be changed without root:")


def _install_vm_hook(args: argparse.Namespace) -> int:
    privilege.require_direct_root("installing the libvirt hook", vmhook.HOOK)
    require_root()
    unsafe = vmhook.writable_without_root()
    if unsafe:
        listed = "".join(f"\n  {item}" for item in unsafe[:5])
        if len(unsafe) > 5:
            listed += f"\n  ...and {len(unsafe) - 5} more"
        if not args.allow_user_writable:
            raise PrerequisiteError(
                f"{_HOOK_UNSAFE}{listed}\nanyone who can write them would get root. Install "
                "wanshape where only root can write, e.g.\n"
                "  sudo python3 -m venv /opt/wanshape\n"
                "  sudo /opt/wanshape/bin/pip install wanshape\n"
                "  sudo /opt/wanshape/bin/wanshape install-vm-hook\n"
                "or pass --allow-user-writable to install it anyway (see docs/VM-MODE.md)")
        print(f"WARNING: {_HOOK_UNSAFE}{listed}\nanyone who can write them gets root at the "
              "next VM start (installed anyway: --allow-user-writable)", file=sys.stderr)
    path = vmhook.install()
    print(f"installed {path}")
    print("libvirt reads its hooks when it starts: restart it once, e.g. "
          "`sudo systemctl restart virtqemud` (or libvirtd)")
    return 0


def _uninstall_vm_hook(_args: argparse.Namespace) -> int:
    privilege.require_direct_root("removing the libvirt hook", vmhook.HOOK)
    require_root()
    print(f"removed {vmhook.HOOK}" if vmhook.uninstall() else "the hook wasn't installed")
    return 0


def _duration(args: argparse.Namespace) -> int | None:
    """Parse --duration and check a timer can be set, before anything changes."""
    if not getattr(args, "duration", None):
        return None
    seconds = timer.parse_duration(args.duration)
    if not args.dry_run:
        timer.check_available()
        privilege.check_noninteractive()
    return seconds


def _host_timer(kind: str, name: str, seconds: int | None) -> None:
    unit = timer.unit_name(kind, name)
    timer.cancel_legacy(kind, name)
    if seconds:
        timer.schedule(unit, seconds, ["clear-host", name,
                                       *(["--sudo"] if privilege.enabled() else [])])
        print(f"{name}: {timer.remaining(timer.until(seconds))}")
    else:
        timer.cancel(unit)


def _clear_host(args: argparse.Namespace) -> int:
    names = _names(args.name)
    if args.all == bool(names):
        raise WanshapeError("give target name(s) or --all")
    if args.command == "clear-vm":
        # VMs are recorded under their name: accept the UUID or ID apply-vm took.
        # (virsh is asked here, before the lock; see _apply_vm.)
        known = {s.name for s in inspect_host(HostBackend()).slots.values()} | set(vmhook.load())
        names = [n if n in known else canonical_name(n, args.connect) for n in names]
    if os.geteuid() != 0:
        persisted = set(vmhook.load())
        affected = set(names) if names else persisted
        if persisted & affected:
            privilege.require_direct_root("forgetting a persisted VM", vmhook.CONFIG)
    with host_lock() if not args.dry_run else contextlib.nullcontext():
        return _clear_host_locked(args, names)


def _clear_host_locked(args: argparse.Namespace, names: list[str]) -> int:
    backend = HostBackend()
    live = inspect_host(backend)
    if args.all:
        slots = sorted(live.slots.values(), key=lambda x: x.slot)
    else:
        slots = []
        for name in names:
            slot = live.by_name(name)
            if slot:
                slots.append(slot)
            else:
                print(f"{name}: no host-mode shaping found")
        if not args.dry_run:
            for name in names:
                if name in vmhook.load():
                    require_root()
                    vmhook.forget(name)
                    print(f"{name}: no longer re-applied when the VM starts")
        if not slots:
            return 0
    if not slots:
        print("no host-mode shaping found")
        return 0
    for slot in slots:
        slot = live.by_name(slot.name) or slot
        commands = build_host_clear(slot, live)
        for command in commands:
            print("+ " + shlex.join(command))
        if args.dry_run:
            continue
        require_root()
        run_plan(backend, commands)
        timer.cancel(timer.unit_name(slot.kind, slot.name))
        timer.cancel_legacy(slot.kind, slot.name)
        with contextlib.suppress(OSError):
            reapply.forget_host(slot.name)
        label = "VM" if slot.kind == "vm" else "host-mode"
        print(f"{slot.name}: cleared {label} shaping on {slot.iface}")
        # Later slots must see this one gone (e.g. to decide on removing clsact).
        live = inspect_host(backend)
    return 0


def _profile_from_args(args: argparse.Namespace) -> Profile:
    profile = _base_profile(args)
    if getattr(args, "rate_mode", None):
        profile.rate_mode = args.rate_mode
        profile.validate()
    return profile


# Inline netem settings: they build a profile, so they can't be mixed with --profile (#41).
_INLINE_ONLY = ("jitter", "distribution", "loss", "loss_model", "rate", "delay_correlation",
                "reorder", "duplicate", "corrupt", "slot", "seed", "raw_netem")


def _base_profile(args: argparse.Namespace) -> Profile:
    if args.profile:
        mixed = [f"--{name.replace('_', '-')}" for name in _INLINE_ONLY
                 if getattr(args, name, None) is not None]
        if mixed:
            raise WanshapeError(
                f"{', '.join(mixed)} can't be combined with --profile {args.profile}: "
                "use --delay and inline options, or a profile in profiles.toml "
                "(`wanshape list` shows the built-in ones)")
        profiles = load_profiles()
        if args.profile not in profiles:
            _unknown(args.profile)
        profile = profiles[args.profile]
        if getattr(args, "no_reorder", False):   # a switch, applied on top like --rate-mode
            profile.reorder_on_jitter = False
        return profile
    # CLI form is gemodel:P,R,1-H,1-K; the profile form is "gemodel P R 1-H 1-K".
    loss_model = (
        " ".join(args.loss_model.replace(":", ",").split(",")).strip()
        if args.loss_model else None
    )
    direction = Direction(
        delay=args.delay,
        jitter=args.jitter,
        distribution=getattr(args, "distribution", None),
        loss=args.loss,
        loss_model=loss_model,
        rate=args.rate,
        delay_correlation=getattr(args, "delay_correlation", None),
        reorder=_spaced(getattr(args, "reorder", None)),
        duplicate=getattr(args, "duplicate", None),
        corrupt=getattr(args, "corrupt", None),
        slot=_spaced(getattr(args, "slot", None)),
        seed=getattr(args, "seed", None),
        raw=getattr(args, "raw_netem", None),
    )
    profile = Profile(
        name="inline",
        description="inline CLI settings",
        reorder_on_jitter=not args.no_reorder,
        up=direction,
        down=direction,
    )
    profile.validate()
    return profile


def _spaced(value: str | None) -> str | None:
    """CLI lists use commas ("25%,50%"); profiles use spaces like tc."""
    return " ".join(value.replace(",", " ").split()) if value else None


def _unknown(name: str) -> Profile:
    raise WanshapeError(f"unknown profile {name!r}; try `wanshape list`")


def _print_plan(plan, backend, target: Target) -> None:
    print(f"# target: {target.name} ({target.runtime}, {target.network_mode}, pid {target.pid})")
    print(f"# netns {target.netns_inode}, iface {target.iface}")
    for command in plan.commands:
        print("+ " + shlex.join(backend.command(command)))


def _entry_for(entries: dict, target: Target) -> dict | None:
    """The state entry for this container, or for another member of its netns."""
    if target.id in entries:
        return entries[target.id]
    return next((e for e in entries.values()
                 if e.get("netns_inode") == target.netns_inode), None)


def _entry_by_name(entries: dict, target: Target) -> dict | None:
    """A stale entry from before this container was recreated (same name, new ID)."""
    found = [e for e in entries.values()
             if e.get("name") == target.name and e.get("runtime") == target.runtime]
    return max(found, key=lambda e: e.get("applied_at") or "", default=None)


def _rollback(target: Target, backend, plan) -> None:
    """Undo a failed container apply: remove everything wanshape set on the target.

    For a re-apply this also removes the shaping that was there before; the
    message says so. The state entry keeps what the first apply recorded about
    the interface, so the clear restores the original root qdisc and clsact.
    """
    entries = load_state()
    previous = _entry_for(entries, target) or {}
    same_netns = previous.get("netns_inode") == target.netns_inode
    prior = previous.get("prior_root_qdisc") if same_netns else plan.prior_root_qdisc
    added_clsact = plan.added_clsact or (same_netns and bool(previous.get("added_clsact")))
    try:
        live = inspect_live(backend, target.iface)
        undo = build_clear_plan(target.iface, "both", live, added_clsact, prior)
    except WanshapeError as exc:
        print(f"wanshape: could not roll back: {exc}", file=sys.stderr)
        return
    for command in undo.commands:
        backend.run_result(command)
    for key in [k for k, e in entries.items()
                if k == target.id or e.get("netns_inode") == target.netns_inode]:
        entries.pop(key)
    save_state(entries)
    print(f"wanshape: rolled back; {target.name} is not shaped "
          "(use --allow-partial to keep the direction that worked)", file=sys.stderr)


def _prune(entries: dict, stream=None) -> None:
    kept = {}
    for key, entry in entries.items():
        try:
            target = resolve(entry.get("id") or key, entry.get("runtime"))
        except NamespaceAccessError as exc:   # running, just root-owned: keep it (#42)
            print(f"kept {entry.get('name', key)}: can't check it: {exc}",
                  file=stream or sys.stdout)
            kept[key] = entry
            continue
        except WanshapeError:
            print(f"pruned {entry.get('name', key)}: container is gone", file=stream or sys.stdout)
            continue
        if entry.get("netns_inode") != target.netns_inode:
            print(f"pruned {entry.get('name', key)}: container was recreated",
                  file=stream or sys.stdout)
            continue
        kept[key] = entry
    save_state(kept)


def _scan_running() -> list[Target]:
    """Every running container this user can shape (host-network ones are skipped)."""
    found: list[Target] = []
    for runtime in ("podman", "docker"):
        try:
            result = subprocess.run([runtime, "ps", "-q", "--no-trunc"],
                                    text=True, capture_output=True)
        except FileNotFoundError:
            continue
        for cid in result.stdout.split():
            try:
                target = resolve(cid, runtime)
                get_backend(target)
            except WanshapeError:
                continue  # host networking, rootful without root, gone meanwhile
            found.append(target)
    return found


def _save_and_report(target, profile_name, direction, live, plan, partial=False,
                     until=None, profile: Profile | None = None, iface: str | None = None) -> int:
    entries = load_state()
    prior_root_qdisc = plan.prior_root_qdisc or "unknown"
    added_clsact = plan.added_clsact
    # Re-applying over our own shaping: what we see now is wanshape's state, not the
    # original. Keep what the first apply recorded so `clear` can still restore it.
    previous = _entry_for(entries, target)
    # One network namespace is one shaping domain, whichever member it was applied to.
    for key in [k for k, e in entries.items()
                if k != target.id and e.get("netns_inode") == target.netns_inode]:
        entries.pop(key)
    # A stale entry for this container from before it was recreated is replaced too.
    for key in [k for k, e in entries.items()
                if k != target.id and e.get("name") == target.name
                and e.get("runtime") == target.runtime
                and e.get("netns_inode") != target.netns_inode]:
        entries.pop(key)
    if previous and previous.get("netns_inode") == target.netns_inode:
        if live.root_handle == HANDLE:
            prior_root_qdisc = previous.get("prior_root_qdisc", prior_root_qdisc)
        if live.clsact and live.our_filter:
            added_clsact = bool(previous.get("added_clsact")) or added_clsact
    entries[target.id] = make_entry(
        target, profile_name, direction, prior_root_qdisc, added_clsact, until,
        settings=asdict(profile) if profile is not None else None, iface=iface,
    )
    save_state(entries)
    suffix = " (partial)" if partial else ""
    if until:
        suffix += f", {timer.remaining(until)}"
    print(f"{target.name}: applied {profile_name} to {direction}{suffix}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
