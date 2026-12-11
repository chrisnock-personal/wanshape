#!/bin/sh
# End-to-end test of host mode (apply-host / status / clear-host) against the real
# kernel, without root: it runs in a private user + network namespace, where a
# veth pair stands in for the host interface and its peer for the rest of the LAN.
#
#   sh tests/integration/host_mode.sh        (from the repo root)
#
# Needs unprivileged user namespaces, python3, ip and tc. Nothing outside the
# namespaces is touched, and they vanish when the script exits.
set -eu

if [ "${WANSHAPE_IN_NS:-}" != 1 ]; then
    exec env WANSHAPE_IN_NS=1 unshare -Urnm sh "$0" "$@"
fi

REPO=$(cd "$(dirname "$0")/../.." && pwd)
export PYTHONPATH="$REPO/src"
ws() { python3 -m wanshape.cli "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

mount -t tmpfs tmpfs /run
export XDG_STATE_HOME=/run/state   # private: this mount namespace's /run
ip link set lo up
ip netns add peer
ip link add h0 type veth peer name p0
ip link set p0 netns peer
ip addr add 10.9.0.1/24 dev h0
ip link set h0 up
ip netns exec peer sh -c 'ip link set lo up; ip addr add 10.9.0.2/24 dev p0; ip addr add 10.9.0.3/24 dev p0; ip link set p0 up'

# UDP echo and a TCP listener on the peer.
ip netns exec peer python3 -c '
import socket, threading, select
# One socket per address, so a reply comes from the address that was asked.
us = []
for addr in ("10.9.0.2", "10.9.0.3"):
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind((addr, 9999)); us.append(u)
t = socket.socket(); t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
t.bind(("10.9.0.2", 9998)); t.listen(64)
def tcp():
    while True:
        c, _ = t.accept(); c.close()
threading.Thread(target=tcp, daemon=True).start()
while True:
    for u in select.select(us, [], [])[0]:
        d, a = u.recvfrom(2000); u.sendto(d, a)
' &
PEER=$!
trap 'kill $PEER 2>/dev/null || true' EXIT
sleep 0.3

# Median RTT in ms from a given local port: udp echo or tcp connect.
rtt() {
    python3 - "$1" "$2" <<'EOF'
import socket, struct, sys, time
import os
proto, port = sys.argv[1], int(sys.argv[2])
dest = os.environ.get("DEST", "10.9.0.2")
samples = []
tries = 0
while len(samples) < 7:
    tries += 1
    if tries > 20:
        sys.exit("too many lost probes")
    if proto == "udp":
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("10.9.0.1", port)); s.settimeout(1)
        t = time.monotonic(); s.sendto(b"x", (dest, 9999))
        try:
            s.recv(10)
        except TimeoutError:  # profiles with loss may drop a probe
            s.close()
            continue
    else:
        s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("10.9.0.1", port)); s.settimeout(3)
        # Close with RST so the fixed local port isn't held in TIME_WAIT.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        t = time.monotonic(); s.connect(("10.9.0.2", 9998))
    samples.append((time.monotonic() - t) * 1000)
    s.close()
print(round(sorted(samples)[len(samples) // 2]))
EOF
}
expect() {  # expect LABEL PROTO PORT MIN MAX
    got=$(rtt "$2" "$3")
    if [ "$got" -lt "$4" ] || [ "$got" -gt "$5" ]; then
        fail "$1: $2 from port $3 took ${got} ms, expected $4..$5"
    fi
    echo "ok   $1: $2 from port $3 = ${got} ms"
}

expect "baseline" udp 40001 0 5

ws apply-host sip-a --ports 40000-40010,41000 --iface h0 --delay 60ms > /dev/null
expect "shaped range" udp 40001 115 140          # 60 ms each way
expect "shaped single port" tcp 41000 115 140    # TCP handshake, both directions
expect "unshaped port" udp 50001 0 5

ws apply-host sip-a --ports 40000-40010 --iface h0 --delay 20ms --direction egress > /dev/null
expect "re-applied egress only" udp 40001 15 35
expect "port dropped on re-apply" tcp 41000 0 5

if ws apply-host sip-b --ports 40005-40020 --iface h0 --delay 5ms > /dev/null 2>&1; then
    fail "overlapping ports were accepted"
fi
echo "ok   overlapping ports refused"

ws apply-host sip-b --ports 42000 --iface h0 --profile 4g > /dev/null
expect "second target" udp 42000 30 80           # 25 ms each way, 10 ms jitter
ws status | grep -q "sip-b: host mode, .*profile=4g" || fail "status does not show sip-b"
echo "ok   status lists both targets"
IFBS=$(ip -o link show type ifb | awk -F': ' '{print $2}' | cut -d@ -f1)
export IFBS
ws status --json | python3 -c '
import json, os, re, sys
d = json.load(sys.stdin)
assert d["schema_version"] == 1, d
t = {r["name"]: r for r in d["targets"]}
a, b = t["sip-a"], t["sip-b"]
assert a["mode"] == "host" and a["interface"] == "h0" and a["state"] == "active", a
assert a["ports"] == ["40000-40010"] and a["direction"] == "egress", a
assert a["shaping"] == {"egress": True, "ingress": False}, a
assert b["profile"] == "4g" and b["ports"] == ["42000"], b
assert b["shaping"] == {"egress": True, "ingress": True}, b
live = set(os.environ["IFBS"].split())
for r in (a, b):
    up, dn = r["ifbs"]["egress"], r["ifbs"]["ingress"]
    assert re.fullmatch(r"wsh\d+up", up) and re.fullmatch(r"wsh\d+dn", dn), r
    assert {up, dn} <= live, (r["ifbs"], live)
assert a["ifbs"] != b["ifbs"], (a, b)
assert a["peer"] is None and a["remote_ports"] == [], a
' || fail "status --json does not match the host targets"
echo "ok   status --json matches the host targets"

# status --watch (#33): counters grow while traffic flows; Ctrl-C leaves shaping alone.
( end=$(($(date +%s) + 5)); while [ "$(date +%s)" -lt "$end" ]; do rtt udp 42000 > /dev/null || true; done ) &
TRAFFIC=$!
got=$(ws status --watch --count 3 --interval 1s sip-b | python3 "$REPO/tests/integration/watch_check.py") \
    || fail "status --watch: $got"
echo "ok   status --watch counters grow: $got bytes"
set +e; timeout --preserve-status -s INT 2 python3 -m wanshape.cli status --watch --interval 500ms sip-b > /dev/null; code=$?; set -e
[ "$code" -eq 0 ] || fail "Ctrl-C on status --watch exited $code, expected 0"
wait "$TRAFFIC" || true
ws status sip-b | grep -q "sip-b: host mode" || fail "shaping gone after Ctrl-C on --watch"
echo "ok   Ctrl-C exits 0 and keeps the shaping"

ws clear-host sip-a > /dev/null
expect "first target cleared" udp 40001 0 5
tc qdisc show dev h0 | grep -q clsact || fail "clsact removed while sip-b still uses it"
echo "ok   clsact kept for the remaining target"

ws clear-host --all > /dev/null
expect "all cleared" udp 42000 0 5
ws status --json | python3 -c '
import json, sys
assert json.load(sys.stdin)["targets"] == []' || fail "status --json lists cleared targets"
set +e; out=$(ws status --json sip-b 2> /dev/null); code=$?; set -e
[ "$code" -eq 1 ] || fail "status --json for a cleared host target exited $code, expected 1"
printf '%s' "$out" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["schema_version"] == 1 and d["targets"] == [], d' \
    || fail "status --json stdout does not parse for a cleared target"
echo "ok   status --json empty after clear-host"
tc qdisc show dev h0 | grep -q clsact && fail "clsact left behind"
ip link show type ifb | grep -q wsh && fail "IFB left behind"
echo "ok   nothing left behind"
# Clients on random local ports (#11): match the remote port, optionally one peer.
ws apply-host ws-client --remote-ports 9999 --iface h0 --delay 40ms > /dev/null
expect "remote port 9999 from a random local port" udp 0 75 100
DEST=10.9.0.3 expect "...to another host too" udp 0 75 100
ws apply-host ws-client --remote-ports 9999 --peer 10.9.0.2 --iface h0 --delay 40ms > /dev/null
ws status --json ws-client | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert r["peer"] == "10.9.0.2" and r["remote_ports"] == ["9999"] and r["ports"] == [], r
' || fail "status --json for remote ports and a peer"
expect "peer 10.9.0.2 shaped" udp 0 75 100
DEST=10.9.0.3 expect "other host not shaped" udp 0 0 5
ws apply-host ws-client --peer 10.9.0.3 --iface h0 --delay 25ms > /dev/null
DEST=10.9.0.3 expect "peer only: all traffic with 10.9.0.3" udp 0 45 65
expect "peer only: 10.9.0.2 not shaped" udp 0 0 5
ws status | grep -q "ws-client: host mode, iface=h0 peer=10.9.0.3" || fail "status for a peer target"
ws status --json ws-client | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert r["mode"] == "host" and r["state"] == "active" and r["peer"] == "10.9.0.3", r
assert r["ports"] == [] and r["remote_ports"] == [], r
' || fail "status --json for a peer target"
ws clear-host ws-client > /dev/null
echo "ok   remote ports and peer"

# More netem options (#10): every packet duplicated means two echoes per probe.
ws apply-host dup --ports 43000 --iface h0 --delay 1ms --duplicate 100% --direction egress \
    > /dev/null
got=$(python3 -c '
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("10.9.0.1", 43000)); s.settimeout(0.5)
s.sendto(b"x", ("10.9.0.2", 9999)); n = 0
try:
    while True:
        s.recv(10); n += 1
except TimeoutError:
    pass
print(n)')
[ "$got" -eq 2 ] || fail "duplicate 100%: got $got echoes, expected 2"
ws clear-host dup > /dev/null
echo "ok   --duplicate 100% doubles the packets"

# reapply (#32): a host-mode target whose interface went away is not guessed at.
ip link add wsdummy0 type dummy
ip link set wsdummy0 up
ws apply-host gone --ports 5060 --iface wsdummy0 --delay 20ms > /dev/null
ip link del wsdummy0
ws status | grep -q "gone: .*STALE (wsdummy0 is gone; .wanshape reapply gone." \
    || fail "status does not point at reapply"
set +e; ws reapply gone > /dev/null 2> "$XDG_STATE_HOME/reapply.log"; code=$?; set -e
[ "$code" -eq 1 ] || fail "reapply of a host target on a missing interface exited $code"
grep -q "apply-host gone --ports 5060 --iface wsdummy0 --delay 20ms" \
    "$XDG_STATE_HOME/reapply.log" || { cat "$XDG_STATE_HOME/reapply.log"; fail "no command given"; }
ws clear-host gone > /dev/null
grep -q '"gone"' "$XDG_STATE_HOME/wanshape/host-settings.json" && fail "clear-host kept the settings"
echo "ok   reapply refuses a host target whose interface is gone, with the command"
echo "PASS"
