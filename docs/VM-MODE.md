# VM mode: `apply-vm`

Shapes everything a libvirt VM sends and receives on one interface, including traffic to other VMs on the same bridge. wanshape asks libvirt which host device the VM uses (`virsh domiflist`) and checks that the device's MAC belongs to that VM (libvirt gives a tap the guest's MAC with `fe` as the first byte; a macvtap device has the guest's MAC itself).

```sh
sudo ./bin/wanshape apply-vm freepbx --profile lossy-sip --dry-run
sudo ./bin/wanshape apply-vm freepbx --profile lossy-sip
sudo ./bin/wanshape apply-vm web --mac 52:54:00:aa:bb:02 --delay 80ms   # VM with several NICs
sudo ./bin/wanshape apply-vm devbox -c qemu:///session --delay 50ms     # another libvirt URI
wanshape status
sudo ./bin/wanshape clear-vm freepbx
```

`--direction egress` is the VM's upload (what it sends), `ingress` its download. It uses the same engine as host mode: the VM's device gets a `clsact` qdisc and a pair of IFBs, its root qdisc is untouched, and the state is kept in the kernel.

- **Supported:** `network` and `bridge` interfaces (and `ethernet`), which use a tap device, and `direct` interfaces, which use a macvtap device (whose hooks run the other way round; wanshape handles that). Traffic between VMs on the same bridge or macvtap parent is shaped too. **Not supported:** `user`/passt networking (the default for `qemu:///session`), which has no host device; see [user-mode VMs](#user-mode-vms-passt-and-qemusession) for the host-mode workaround. A macvtap guest can't be reached from its own host (a macvtap limitation), so test it from another VM or machine.
- **A VM restart loses the shaping**, because libvirt recreates the tap, often under a new name. `status` marks the target STALE; run `sudo wanshape reapply VM` (or `apply-vm` again), or let wanshape do it: `apply-vm --persist` records the VM's settings in `/etc/wanshape/vms.json`, and a libvirt hook installed once with `sudo wanshape install-vm-hook` (then restart `virtqemud` or `libvirtd`) re-applies them whenever libvirt starts the VM. `clear-vm` forgets them; `uninstall-vm-hook` removes the hook. Each hook call is logged to syslog (`journalctl -t wanshape-vm-hook`), since libvirt discards a successful hook's stderr. **The hook runs wanshape as root on every VM start**, so `install-vm-hook` refuses when that copy of wanshape, or the Python running it, or any directory above them, can be changed without root (a pipx install in your home, or a git checkout): whoever can edit those files would get root at the next VM start. Install a root-owned copy for the hook instead, e.g. `sudo python3 -m venv /opt/wanshape && sudo /opt/wanshape/bin/pip install git+https://github.com/chrisnock-personal/wanshape`, then `sudo /opt/wanshape/bin/wanshape install-vm-hook`. `--allow-user-writable` installs it anyway, with a warning, for a throwaway test machine. A hook installed before this check logs a warning to the journal on each VM start when it finds the same problem; install it again from a root-owned copy. Verified on real libvirt: after `virsh destroy` and `virsh start` the hook re-applied the shaping to the VM's new tap, and the measured round trip matched the profile ([#28](https://github.com/chrisnock-personal/wanshape/issues/28), [checklist](VM-HOOK-VERIFICATION.md)).
- If the VM's interface has a libvirt `<bandwidth><outbound>` limit, libvirt has put an `ingress` qdisc on the tap that can't coexist with `clsact`, and wanshape refuses (exit 4).

## User-mode VMs (passt, and `qemu:///session`)

A VM on `user` networking (libvirt's default under `qemu:///session`, and passt) has no tap or macvtap on the host. Its traffic leaves through host sockets, so `apply-vm` refuses it with exit code 2 and no change is made. The refusal reads the VM's XML and names the host ports its `<portForward>` entries open, plus the `apply-host` command for them. It never guesses ports that libvirt doesn't list.

Working example. The VM `devbox` forwards host port 2222 to its SSH port 22:

```xml
<interface type='user'>
  <portForward proto='tcp'><range start='2222' to='22'/></portForward>
</interface>
```

```sh
wanshape apply-vm devbox -c qemu:///session --delay 50ms
# wanshape: VM 'devbox' uses user-mode networking ... 
#   Shape them in host mode instead: wanshape apply-host --ports 2222 devbox
sudo ./bin/wanshape apply-host --ports 2222 devbox --delay 50ms --dry-run   # check the plan
sudo ./bin/wanshape apply-host --ports 2222 devbox --delay 50ms
wanshape status
sudo ./bin/wanshape clear-host devbox
```

Read the limits before you rely on it:

- **Only forwarded inbound flows are shaped.** `apply-host --ports` acts on the host's port 2222, so it covers connections into the VM through that forward. Traffic the VM starts to the outside uses ephemeral host ports that the XML doesn't name, so it isn't shaped.
- **To shape the VM's outbound traffic to one server**, use the server's address: `sudo ./bin/wanshape apply-host --peer 203.0.113.10 devbox --delay 50ms`. This shapes all traffic with that address on the host's default interface, including the host's own traffic and any other VM's or container's to that address, not just this VM's.
- **Connections from the host to `localhost:2222` go over `lo`**, so they aren't shaped.
- **No forwards at all?** Add a `<portForward>` (`virsh -c qemu:///session edit devbox`) or use `--peer`. wanshape won't guess.
- **Which interface?** `apply-host` uses the default route's interface. Add `--iface NAME` (or `--via ADDRESS`) if the forwards arrive on another one.
- **Verified:** the refusal text and exit code (unit tests), and the `apply-host` plan for that example (`--dry-run`). **Not verified here:** shaping a running user-mode VM, which needs a live `qemu:///session` VM and root.
