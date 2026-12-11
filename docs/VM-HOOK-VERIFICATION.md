# VM hook verification: live libvirt restart

> **Verified on 2026-12-11** ([#28](https://github.com/chrisnock-personal/wanshape/issues/28#issuecomment-7632659666)).
> On a fresh Ubuntu 24.04 VM with the `transatlantic` profile (32 ms one way),
> `virsh destroy` + `virsh start` moved the VM from vnet1 to vnet2 and the hook
> re-applied the shaping there: round trip 65.1 ms on average before and after,
> `status` not STALE, and no errors in `journalctl -t wanshape-vm-hook`.
> `virsh reboot` keeps the same tap, so the hook doesn't run and the shaping
> stays. The checklist below is kept for re-runs.

The hook re-applies the persisted setting when libvirt starts a VM. It reads the
new tap from the domain XML passed on stdin (never `virsh`, which can deadlock
from inside a hook), and must always exit 0 so it can't fail a VM start. Every
`started begin` and `release end` call is logged with the `wanshape-vm-hook`
identifier to syslog (visible in the journal) as well as stderr: libvirt
ignores a hook's stderr when it exits 0, so the journal is where the evidence
of a successful re-apply is kept.

## Prerequisites

- Root on the libvirt host (`sudo`), with libvirt running and `virsh` available.
- A VM with a `network`, `bridge` or `direct` (macvtap) interface. For macvtap,
  measure from another VM or machine: the host can't reach a macvtap guest.
- `tc` and `ip` (iproute2), `virsh`, and Python 3.11+ for the installed
  `wanshape` command.
- A profile with a known one-way delay (`wanshape show <profile>`) and a way to
  measure RTT to the guest (e.g. `ping`).

## Checklist

- [ ] Install the hook once from a root-owned install (a pipx or home
      install is refused since #43; see [VM mode](VM-MODE.md)):
      `sudo /opt/wanshape/bin/wanshape install-vm-hook`. Confirm it is
      executable: `ls -l /etc/libvirt/hooks/qemu.d/wanshape` (`-rwxr-xr-x`).
      Restart `virtqemud` (or `libvirtd` on older hosts) if libvirt hasn't
      picked up a newly created hooks directory.
- [ ] Persist the setting:
      `sudo wanshape apply-vm <domain> --profile <profile> --persist`.
      Check the record with `cat /etc/wanshape/vms.json`: it must contain the
      domain, the resolved profile, direction, guest MAC and device type.
- [ ] Record the baseline: RTT to the guest (e.g. `ping -c 20 -q <guest-ip>`,
      median and p95) and `wanshape status` (target, device, profile).
- [ ] Restart the VM through libvirt: `virsh destroy <domain> && virsh start
      <domain>` (or `virsh reboot <domain>`). Confirm libvirt recreated the
      interface with `virsh domiflist <domain>` and `ip -br link show`; the tap
      may have a new `vnetN` name.
- [ ] Check `wanshape status` again: the target must show the **new** device,
      not STALE. Measure RTT the same way as the baseline. Expect roughly the
      profile's one-way delay added in each direction (about twice that delay
      on the round trip, within jitter and measurement noise).
- [ ] Confirm the hook neither blocked nor failed the start: `virsh start`
      returned promptly, `virsh domstate <domain>` is `running`, and the guest
      answers. Inspect the journal for the hook's own entries
      (`journalctl -t wanshape-vm-hook`, or `journalctl -u virtqemud` for
      libvirt's) and look for
      `wanshape vm-hook <domain> started begin: re-applied to <tap>` and for
      any error-level wanshape line. A non-persisted VM should log "not a
      wanshape VM" and still start.
- [ ] Clean up: `sudo wanshape clear-vm <domain>` (forgets the persisted entry
      and removes the shaping) and, if no other VM uses it,
      `sudo wanshape uninstall-vm-hook`. Confirm `wanshape status` no longer
      lists the target and no `vnetN` tap has wanshape's `clsact` qdisc.

## Evidence to capture

Attach all of it to #3 so the issue can be closed with proof:

- Date, hostname, kernel and distro (`date -Is`, `hostname`, `uname -a`,
  `/etc/os-release`), libvirt version (`virsh --version`).
- The install commands and their output: `ls -l /etc/libvirt/hooks/qemu.d/wanshape`
  and `cat /etc/wanshape/vms.json`.
- `virsh domiflist <domain>` and `ip -br link show` before and after the
  restart, naming the old and new tap.
- `wanshape status` before and after, showing shaping on the new tap.
- RTT before and after with the profile's one-way delay noted for comparison.
- `journalctl -t wanshape-vm-hook` showing the hook's re-apply line, plus the
  `virsh start` command and its exit status/elapsed time.
- Output of the cleanup commands and a final `wanshape status`.

## What is already covered

`tests/test_vmhook.py` unit-tests the XML tap lookup, the persisted profile
round trip, hook dispatch, syslog logging and that hook failures still exit 0.
`tests/integration/vm_mode.sh` exercises the installed hook against a real KVM
guest, but its `virsh` is a stand-in and its
"restart" creates a simulated tap: **there is no real libvirt hook invocation
or real libvirt restart in CI.** That is the gap this checklist closes.
