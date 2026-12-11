# Host mode: `apply-host`

A host-network container has no network namespace of its own, so wanshape picks out its traffic on a host interface by **local port**: packets leaving from those ports and packets arriving to them, UDP and TCP, IPv4 and IPv6. Other traffic on the interface is not delayed or queued differently, and the interface's root qdisc is not touched.

```sh
# Ports from the container: a wanshape.ports label, or its *SIP_PORT and
# *PORT_LOW/*PORT_HIGH environment variables (e.g. SIP_PORT, RTP_PORT_LOW/HIGH).
sudo ./bin/wanshape apply-host callraven --profile lossy-sip --dry-run
sudo ./bin/wanshape apply-host callraven --profile lossy-sip

# Choose the interface: the default route's unless given.
sudo ./bin/wanshape apply-host callraven --profile 3g --via 192.168.122.167   # route to the PBX
sudo ./bin/wanshape apply-host callraven --profile 3g --iface eth0

# Explicit ports; then the name is only a label and no container is needed.
sudo ./bin/wanshape apply-host softphone --ports 5060,10000-20000 --delay 80ms --loss 2%
sudo ./bin/wanshape apply-host callraven --remote-ports 8088 --peer 192.168.1.167 --profile 3g   # plus its WebSocket SIP
sudo ./bin/wanshape apply-host pbx-leg --peer 192.168.1.167 --profile voip-bad                     # everything with one host

wanshape status                            # no root needed
sudo ./bin/wanshape clear-host callraven
sudo ./bin/wanshape clear-host --all
```

The dry run prints the ports and where they came from. Check them: a port the container uses but doesn't declare is not shaped. Run it as `sudo`: wanshape then inspects your rootless containers as you.

## Things to know

- **Local ports by default.** A connection from a random local port isn't matched by `--ports`. For those, add `--remote-ports`: SIP over WebSocket to a PBX's port 8088, for example, with `--remote-ports 8088` (or a `wanshape.remote_ports` label on the container).
- **`--peer ADDRESS` limits everything to one remote host**, such as the PBX. On its own (no ports) it shapes all traffic with that host, which is the simplest way to put one leg of a call on a bad network.
- **Loopback isn't shaped.** Traffic between processes on the same host never reaches the interface.
- **One interface per target.** Pick the one that carries the traffic you care about, for example with `--via <peer address>`.
- Up to 10 host and VM targets at once. Two targets on one interface with overlapping local ports, or overlapping remote ports, are refused (unless they're limited to different peers). A packet from one target's local port is that target's, even if it also matches another target's remote port: local-port filters always run first. Host and VM changes take a lock, so two runs at once (or two VMs starting together) don't collide.
- wanshape adds a `clsact` qdisc to the interface if there isn't one and removes it when the last host target is cleared, unless another tool has filters there.
- Host mode keeps no state file. Each target's settings are stored in the alias of its `wsh<N>up` IFB device, so `status` and `clear-host` read them from the kernel.
- **Several targets in one command.** `--ports`, `--remote-ports` and `--peer` describe a single target; with several names, each container's ports come from its own label or environment.
