#!/bin/sh
# End-to-end test of per-container shaping (apply / status / clear) with real
# rootless Podman containers: a netavark bridge pair, a default pasta container
# and a --userns=keep-id container. Run as the normal user, from the repo root:
#
#   sh tests/integration/netns_mode.sh
#
# Uses the local python:3.12-slim image (set WANSHAPE_IT_IMAGE to change it).
# Creates containers ws-it-* and network ws-it, and removes them on exit.
set -eu

REPO=$(cd "$(dirname "$0")/../.." && pwd)
IMAGE=${WANSHAPE_IT_IMAGE:-docker.io/library/python:3.12-slim}
STATE=$(mktemp -d)
export PYTHONPATH="$REPO/src" XDG_STATE_HOME="$STATE"
ws() { python3 -m wanshape.cli "$@"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

cleanup() {
    # Dependents first: ws-it-s shares ws-it-a's network namespace.
    podman rm -f -t 0 ws-it-s ws-it-q1 ws-it-q2 > /dev/null 2>&1 || true
    podman pod rm -f ws-it-pod > /dev/null 2>&1 || true
    podman rm -f -t 0 ws-it-a ws-it-b ws-it-p ws-it-k ws-it-r > /dev/null 2>&1 || true
    podman rmi -f ws-it-img2 > /dev/null 2>&1 || true
    [ -n "${FOLLOW:-}" ] && kill "$FOLLOW" 2> /dev/null || true
    podman network rm ws-it > /dev/null 2>&1 || true
    [ -n "${ECHO:-}" ] && kill "$ECHO" 2> /dev/null || true
    rm -rf "$STATE"
}
trap cleanup EXIT
cleanup

ECHO_PY='
import socket, sys
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.bind(("0.0.0.0", int(sys.argv[1])))
while True:
    d, a = u.recvfrom(2000); u.sendto(d, a)
'
# Median UDP RTT in ms, measured from inside container $1 to $2:$3.
RTT_PY='
import socket, sys, time
host, port = sys.argv[1], int(sys.argv[2])
samples, tries = [], 0
while len(samples) < 7 and tries < 20:
    tries += 1
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(1)
    t = time.monotonic(); s.sendto(b"x", (host, port))
    try:
        s.recv(10); samples.append((time.monotonic() - t) * 1000)
    except TimeoutError:
        pass
    s.close()
print(round(sorted(samples)[len(samples) // 2]) if samples else 9999)
'
expect() {  # expect LABEL CONTAINER HOST PORT MIN MAX
    got=$(podman exec "$2" python3 -c "$RTT_PY" "$3" "$4")
    if [ "$got" -lt "$5" ] || [ "$got" -gt "$6" ]; then
        fail "$1: ${got} ms, expected $5..$6"
    fi
    echo "ok   $1: ${got} ms"
}
run() { podman run -d --init --name "$@" "$IMAGE" python3 -c "$ECHO_PY" 9999 > /dev/null; }

podman network create ws-it > /dev/null
run ws-it-a --network ws-it
run ws-it-b --network ws-it
A_IP=$(podman inspect ws-it-a --format '{{(index .NetworkSettings.Networks "ws-it").IPAddress}}')

echo "# bridge (netavark)"
expect "baseline" ws-it-b "$A_IP" 9999 0 10
ws apply ws-it-a --delay 50ms > /dev/null
expect "50 ms each way" ws-it-b "$A_IP" 9999 95 130
ws status ws-it-a | grep -q "egress=on ingress=on" || fail "status does not show both directions"
echo "ok   status shows both directions"
ws status --json ws-it-a | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert r["mode"] == "container" and r["name"] == "ws-it-a" and r["state"] == "active", r
assert r["shaping"] == {"egress": True, "ingress": True} and r["direction"] == "both", r
' || fail "status --json does not match the container"
echo "ok   status --json matches the container"
# status --watch (#33): counters grow while traffic flows; Ctrl-C leaves shaping alone.
( for _ in 1 2 3 4 5 6; do podman exec ws-it-b python3 -c "$RTT_PY" "$A_IP" 9999 > /dev/null || true; done ) &
TRAFFIC=$!
got=$(ws status --watch --count 3 --interval 1s ws-it-a | python3 "$REPO/tests/integration/watch_check.py") \
    || fail "status --watch: $got"
echo "ok   status --watch counters grow: $got bytes"
set +e; timeout --preserve-status -s INT 2 python3 -m wanshape.cli status --watch --interval 500ms ws-it-a > /dev/null; code=$?; set -e
[ "$code" -eq 0 ] || fail "Ctrl-C on status --watch exited $code, expected 0"
wait "$TRAFFIC" || true
ws status ws-it-a | grep -q "egress=on ingress=on" || fail "shaping gone after Ctrl-C on --watch"
echo "ok   Ctrl-C exits 0 and keeps the shaping"
ws apply ws-it-a --delay 20ms --no-reorder > /dev/null
expect "re-applied 20 ms" ws-it-b "$A_IP" 9999 35 70
ws apply ws-it-a --delay 20ms --direction ingress > /dev/null
ws status ws-it-a | grep -q "ingress=on" || fail "ingress lost on re-apply"
ws clear ws-it-a > /dev/null
expect "cleared" ws-it-b "$A_IP" 9999 0 10
ws status ws-it-a | grep -q "egress=off ingress=off" || fail "shaping left after clear"
ws status --json ws-it-a | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert r["state"] == "unshaped" and not r["active"], r
' || fail "status --json after clear"
echo "ok   nothing left after clear"

echo "# status --all / --prune"
ws apply ws-it-a --delay 30ms > /dev/null
rm -f "$STATE/wanshape/state.json"            # state lost: plain status can't see it
ws status | grep -q "ws-it-a" && fail "plain status found ws-it-a without state"
ws status --all | grep -q "ws-it-a: profile=unknown egress=on ingress=on" \
    || fail "status --all did not find the unrecorded shaping"
echo "ok   status --all finds shaping the state file doesn't know about"
ws clear ws-it-a > /dev/null
expect "cleared without state" ws-it-b "$A_IP" 9999 0 10
ws apply ws-it-b --delay 5ms --direction egress > /dev/null
podman rm -f -t 0 ws-it-b > /dev/null
ws status --prune 2>&1 | grep -q "pruned ws-it-b: container is gone" || fail "prune"
ws status 2>&1 | grep -q "ws-it-b" && fail "pruned entry still listed"
echo "ok   status --prune forgets a removed container"
run ws-it-b --network ws-it                     # the probe client again

echo "# shared network namespaces"
podman run -d --init --name ws-it-s --network container:ws-it-a "$IMAGE" sleep 600 > /dev/null
ws apply ws-it-s --delay 30ms 2>&1 >/dev/null | grep -q "shares its network namespace with ws-it-a" \
    || fail "no warning for --network container:"
expect "shaping ws-it-s shapes ws-it-a" ws-it-b "$A_IP" 9999 55 90
ws status ws-it-a | grep -q "egress=on ingress=on" || fail "status via the other member"
[ "$(ws status | grep -c 'profile=')" -eq 1 ] || fail "shared namespace listed twice"
ws clear ws-it-a > /dev/null
expect "cleared through the other member" ws-it-b "$A_IP" 9999 0 10
[ "$(ws status)" = "no wanshape state found" ] || fail "state left after clearing a member"
podman rm -f -t 0 ws-it-s > /dev/null
podman pod create --name ws-it-pod --network ws-it > /dev/null
# Pod members share one namespace, so only one of them can bind the echo port.
run ws-it-q1 --pod ws-it-pod
podman run -d --init --name ws-it-q2 --pod ws-it-pod "$IMAGE" sleep 600 > /dev/null
ws apply ws-it-q1 --delay 10ms 2>&1 >/dev/null | grep -q "shares its network namespace with.*ws-it-q2" \
    || fail "no warning for a pod"
ws clear ws-it-q2 > /dev/null
echo "ok   --network container: and pods: warned, one state entry, clear via any member"

echo "# --rate-mode accurate (#17)"
ws apply ws-it-a --delay 20ms --rate 2mbit --rate-mode accurate --no-reorder > /dev/null
expect "HTB rate tree, 20 ms each way" ws-it-b "$A_IP" 9999 35 70
ws status ws-it-a | grep -q "egress=on ingress=on" || fail "status doesn't recognise the HTB root"
ws clear ws-it-a > /dev/null
expect "HTB tree cleared" ws-it-b "$A_IP" 9999 0 10
echo "ok   accurate rate mode applies, shows and clears"

echo "# --duration"
ws apply ws-it-a --delay 30ms --duration 5s | grep -q "clears in" || fail "no time limit reported"
ws status ws-it-a | grep -q "(clears in " || fail "status doesn't show the time limit"
expect "shaped until the timer fires" ws-it-b "$A_IP" 9999 55 90
for i in $(seq 1 30); do
    ws status ws-it-a | grep -q "egress=off ingress=off" && break; sleep 1
done
ws status ws-it-a | grep -q "egress=off ingress=off" || fail "the timer did not clear the shaping"
expect "cleared by the timer" ws-it-b "$A_IP" 9999 0 10
systemctl --user list-timers --all | grep -q wanshape-clear-container-ws-it-a && fail "timer left behind"
ws apply ws-it-a --delay 30ms --duration 1h > /dev/null
ws clear ws-it-a > /dev/null
systemctl --user list-timers --all | grep -q wanshape-clear-container-ws-it-a && fail "clear left the timer"
echo "ok   --duration clears by itself, and clear cancels the timer"

echo "# several targets (#6)"
ws apply ws-it-a,ws-it-b --delay 15ms > /dev/null
expect "both ends shaped: 15 ms x 2 ends x 2 ways" ws-it-b "$A_IP" 9999 55 85
set +e; ws apply ws-it-a no-such-container --delay 40ms > /dev/null 2>&1; code=$?; set -e
[ "$code" -ne 0 ] || fail "unknown name in a list was accepted"
expect "unknown name: nothing changed" ws-it-b "$A_IP" 9999 55 85
ws clear ws-it-a ws-it-b > /dev/null
expect "both cleared" ws-it-b "$A_IP" 9999 0 10
echo "ok   several containers in one command, checked before any change"

echo "# pasta (rootless default)"
python3 -c "$ECHO_PY" 39999 &
ECHO=$!
run ws-it-p
sleep 0.5
expect "baseline" ws-it-p host.containers.internal 39999 0 15
ws apply ws-it-p --delay 50ms --direction egress > /dev/null
expect "50 ms egress" ws-it-p host.containers.internal 39999 45 80
ws clear ws-it-p > /dev/null
expect "cleared" ws-it-p host.containers.internal 39999 0 15

echo "# --userns=keep-id"
run ws-it-k --network ws-it --userns keep-id
expect "baseline" ws-it-k "$A_IP" 9999 0 10
ws apply ws-it-k --delay 40ms --direction egress > /dev/null
expect "40 ms egress" ws-it-k "$A_IP" 9999 35 70
ws clear ws-it-k > /dev/null

echo "# --persist: re-apply after a restart (#27)"
run ws-it-r --network ws-it
r_ip() { podman inspect ws-it-r --format '{{(index .NetworkSettings.Networks "ws-it").IPAddress}}'; }
R_IP=$(r_ip)
ws apply ws-it-r --delay 40ms --persist > /dev/null
expect "persisted 40 ms each way" ws-it-b "$R_IP" 9999 75 115
podman restart -t 0 ws-it-r > /dev/null
R_IP=$(r_ip)
expect "a restart loses the shaping" ws-it-b "$R_IP" 9999 0 10
ws status ws-it-r | grep -q "PENDING REAPPLY" || fail "status does not show the restart as pending"
ws status --json ws-it-r | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert r["state"] == "pending" and r["persist"] and not r["active"], r
' || fail "status --json does not show pending"
echo "ok   status shows the restarted container as pending"
ws follow --once > /dev/null || fail "follow --once failed"
expect "follow --once re-applied" ws-it-b "$R_IP" 9999 75 115
ws status ws-it-r | grep -q "egress=on ingress=on persist" || fail "status after re-apply"
ws status ws-it-b | grep -q "egress=off ingress=off" || fail "re-apply touched another container"
ws follow --once > /dev/null || fail "a second follow --once failed"
[ "$(podman exec ws-it-r true; ws status --json ws-it-r | python3 -c '
import json, sys; print(json.load(sys.stdin)["targets"][0]["state"])')" = active ] \
    || fail "a second follow --once changed something"
echo "ok   follow --once re-applies only the persisted container, once"

python3 -m wanshape.cli follow --runtime podman > "$STATE/follow.log" 2>&1 &
FOLLOW=$!
sleep 2   # let `podman events` subscribe
podman restart -t 0 ws-it-r > /dev/null
R_IP=$(r_ip)
for _ in $(seq 20); do
    ws status ws-it-r | grep -q "egress=on ingress=on persist" && break; sleep 0.5
done
ws status ws-it-r | grep -q "egress=on ingress=on persist" \
    || { cat "$STATE/follow.log"; fail "follow did not re-apply after a restart"; }
expect "follow re-applied on the start event" ws-it-b "$R_IP" 9999 75 115
kill -TERM "$FOLLOW"; set +e; wait "$FOLLOW"; code=$?; set -e; FOLLOW=
[ "$code" -eq 0 ] || { cat "$STATE/follow.log"; fail "follow exited $code on SIGTERM"; }
grep -q "ws-it-r: re-applied" "$STATE/follow.log" || fail "follow did not log the re-apply"
echo "ok   follow re-applies when the container starts, and stops cleanly"

# Same name, different image: refuse rather than shape something else.
podman commit -q ws-it-b ws-it-img2 > /dev/null
podman rm -f -t 0 ws-it-r > /dev/null
podman run -d --init --name ws-it-r --network ws-it ws-it-img2 python3 -c "$ECHO_PY" 9999 > /dev/null
R_IP=$(r_ip)
set +e; ws follow --once > /dev/null 2> "$STATE/refused.log"; code=$?; set -e
[ "$code" -eq 1 ] || fail "follow --once with a different image exited $code, expected 1"
grep -q "now runs image" "$STATE/refused.log" || fail "no clear reason for the refusal"
expect "different image left unshaped" ws-it-b "$R_IP" 9999 0 10
echo "ok   a container with a different image is refused"
ws forget ws-it-r > /dev/null
ws status --json ws-it-r | python3 -c '
import json, sys
r, = json.load(sys.stdin)["targets"]
assert not r["persist"] and not r["active"], r   # stale: its old entry
' || fail "forget left the record"
ws apply ws-it-r --delay 10ms --persist > /dev/null
ws clear ws-it-r > /dev/null
grep -q ws-it-r "$STATE/wanshape/persist.json" && fail "clear left the record"
echo "ok   forget and clear remove the saved settings"

echo "# reapply: explicit recovery of a stale container (#32)"
state_of() {  # state_of NAME: its status --json state
    ws status --json "$1" | python3 -c 'import json, sys; print(json.load(sys.stdin)["targets"][0]["state"])'
}
entry_of() {  # entry_of NAME: its state.json entry, to show it was not touched
    python3 -c 'import json, sys
print(sorted((e["applied_at"], e["netns_inode"]) for e in json.load(open(sys.argv[1])).values()
             if e["name"] == sys.argv[2]))' "$STATE/wanshape/state.json" "$1"
}
ws apply ws-it-a --delay 25ms > /dev/null        # another active target, left alone
A_BEFORE=$(entry_of ws-it-a)
ws apply ws-it-r --delay 40ms > /dev/null
expect "40 ms before the restart" ws-it-b "$R_IP" 9999 75 115
podman restart -t 0 ws-it-r > /dev/null
R_IP=$(r_ip)
expect "a restart leaves it stale" ws-it-b "$R_IP" 9999 0 10
ws status ws-it-r | grep -q "STALE (container recreated; .wanshape reapply ws-it-r.)" \
    || fail "status does not point at reapply"
[ "$(state_of ws-it-r)" = stale ] || fail "status --json does not show stale"
ws reapply ws-it-r > /dev/null || fail "reapply failed"
expect "reapply brings back 40 ms" ws-it-b "$R_IP" 9999 75 115
[ "$(state_of ws-it-r)" = active ] || fail "status after reapply is not active"
ws reapply ws-it-r | grep -q "active; nothing to reapply" || fail "a second reapply did something"
expect "the other target still 25 ms" ws-it-b "$A_IP" 9999 45 80
[ "$(entry_of ws-it-a)" = "$A_BEFORE" ] || fail "reapply touched the other target"
echo "ok   reapply after a restart, once, and only that container"

podman rm -f -t 0 ws-it-r > /dev/null            # recreated: new ID, same image
podman run -d --init --name ws-it-r --network ws-it ws-it-img2 python3 -c "$ECHO_PY" 9999 > /dev/null
R_IP=$(r_ip)
[ "$(state_of ws-it-r)" = stale ] || fail "the recreated container is not stale"
ws reapply --all > /dev/null || fail "reapply --all failed"
expect "reapply --all after a recreate" ws-it-b "$R_IP" 9999 75 115
[ "$(entry_of ws-it-a)" = "$A_BEFORE" ] || fail "reapply --all touched an active target"
[ "$(python3 -c 'import json, sys
print(sum(e["name"] == "ws-it-r" for e in json.load(open(sys.argv[1])).values()))' \
    "$STATE/wanshape/state.json")" = 1 ] || fail "the stale entry was kept next to the new one"
ws clear ws-it-r > /dev/null
grep -q '"ws-it-r"' "$STATE/wanshape/state.json" && fail "clear left the state entry"
expect "cleared" ws-it-b "$R_IP" 9999 0 10
echo "ok   reapply --all after a recreate; clear removes the state"

ws apply ws-it-r --delay 40ms > /dev/null        # recreated from another image: refused
podman rm -f -t 0 ws-it-r > /dev/null
run ws-it-r --network ws-it
R_IP=$(r_ip)
set +e; ws reapply ws-it-r > /dev/null 2> "$STATE/reapply.log"; code=$?; set -e
[ "$code" -eq 1 ] || fail "reapply with a different image exited $code, expected 1"
grep -q "now runs image" "$STATE/reapply.log" || fail "no reason for the image refusal"
grep -q "wanshape apply ws-it-r --delay 40ms" "$STATE/reapply.log" || fail "no apply command given"
expect "different image left unshaped" ws-it-b "$R_IP" 9999 0 10
ws apply ws-it-r --delay 40ms > /dev/null        # saved by an older version: no settings
python3 -c 'import json, sys
path = sys.argv[1]; data = json.load(open(path))
for e in data.values():
    e.pop("settings", None)
json.dump(data, open(path, "w"))' "$STATE/wanshape/state.json"
podman restart -t 0 ws-it-r > /dev/null
R_IP=$(r_ip)
set +e; ws reapply ws-it-r > /dev/null 2> "$STATE/reapply.log"; code=$?; set -e
[ "$code" -eq 1 ] || fail "reapply without saved settings exited $code, expected 1"
grep -q "not guessing" "$STATE/reapply.log" || fail "no reason for the settings refusal"
expect "no settings, left unshaped" ws-it-b "$R_IP" 9999 0 10
ws status --prune > /dev/null
ws clear ws-it-a > /dev/null
echo "ok   reapply refuses a different image and missing settings, with the command to run"

echo "# refusals"
set +e
ws apply ws-it-a --profile no-such-profile > /dev/null 2>&1; [ $? -eq 1 ] || fail "unknown profile"
podman run -d --init --name ws-it-h --network host "$IMAGE" sleep 600 > /dev/null
ws apply ws-it-h --delay 10ms > /dev/null 2>&1; code=$?
podman rm -f -t 0 ws-it-h > /dev/null
set -e
[ "$code" -eq 2 ] || fail "host-network container gave exit $code, expected 2"
echo "ok   unknown profile and host networking refused"
echo "PASS"
