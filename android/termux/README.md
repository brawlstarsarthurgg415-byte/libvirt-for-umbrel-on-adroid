# Termux / Android compatibility layer

This directory contains an experimental compatibility layer for running the
Umbrel QEMU workflow in Termux without assuming a Linux system daemon, root,
TAP devices, or Linux bridges.

## Current status: network-profile prototype only

`virsh-android.py` implements a small subset of the `virsh` network commands:

- `net-create`, `net-define`
- `net-list`, `net-info`, `net-dumpxml`
- `net-start`, `net-destroy`, `net-undefine`
- `net-autostart`, `net-disable-autostart`
- `net-qemu-args NAME [virtio|e1000|rtl8139]` to emit a JSON argv array for
  QEMU `-netdev user` plus a virtual NIC
- `uri`, `version`, `help`

It accepts the logical URIs `qemu:///system` and `qemu:///session`, but it
does not connect to libvirt. State is stored under
`$XDG_STATE_HOME/virsh-android` or `~/.local/state/virsh-android`.
Set `VIRSH_ANDROID_STATE_DIR` to override this location.

## Important networking difference

On an unrooted Android/Termux installation, the prototype can record a NAT
network as a QEMU user-mode profile. It does **not** create a `virbr*` bridge,
TAP interface, host routing rules, or a dnsmasq service. The profile is not
used by QEMU until the domain/QEMU adapter is implemented.

QEMU user-mode networking provides guest-side DHCP/DNS and outbound networking
without host root privileges, but it is not equivalent to a libvirt bridge.
Inbound access needs explicit QEMU port forwarding. See the QEMU networking
documentation: https://www.qemu.org/docs/master/system/devices/net.html

Network XML using bridge, route, or open forwarding is rejected rather than
silently pretending those modes work.

## Install

In Termux:

```sh
pkg install python
bash android/termux/install.sh
```

This installs `virsh-android` only. It deliberately does not replace the
real `virsh` command.

For controlled experiments only, opt into the compatibility shim:

```sh
bash android/termux/install.sh --install-virsh-shim
```

The shim is incomplete. Do not point production Umbrel VM workflows at it yet:
domain creation/start/stop and consumption of network profiles are not
implemented in this first milestone.

## Next milestones

1. Implement domain XML parsing and QEMU argument generation.
2. Consume stored network profiles when launching QEMU with `-netdev user`.
3. Connect the emitted network argv to domain XML parsing and QEMU process launch.
4. Add process supervision, PID validation, graceful shutdown, and stale-state cleanup.
4. Add storage and serial/console handling.
5. Add Umbrel-specific integration tests against the exact command sequence.
6. Only then enable the shim automatically for Umbrel.

## Tests

Run locally:

```sh
python -m unittest discover -s android/termux/tests -v
```
