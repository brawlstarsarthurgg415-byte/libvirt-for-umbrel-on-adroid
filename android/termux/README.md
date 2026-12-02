# Termux / Android QEMU compatibility layer

This experimental project provides a small `virsh`-compatible command-line
adapter for QEMU on unrooted Termux. It is **not** a port of the libvirt
daemon and does not provide full upstream libvirt compatibility.

## Current implementation

### Domain commands

- `define DOMAIN.xml`: stores a restricted domain XML definition.
- `list --all`, `domstate`, `dominfo`, `domuuid`, `dumpxml`
- `dom-qemu-argv NAME`: emits the generated QEMU argument vector as JSON.
- `start NAME`: starts the matching `qemu-system-*` executable as a background process.
- `shutdown NAME`: sends QMP `system_powerdown` to request guest shutdown.
- `destroy NAME`: terminates the QEMU process.
- `undefine NAME`: removes a stopped domain definition.

The supported domain XML subset is intentionally small: file-backed disk
images (qcow2/raw/vmdk/vdi), a small set of disk buses, 1-16 vCPUs, bounded
memory, supported guest architectures, and network interfaces backed by
QEMU user-mode networking. Host device passthrough, USB passthrough, PCI
passthrough, snapshots, migration, live block operations, graphics consoles,
and libvirt hooks are not implemented.

### Network commands

- `net-create XML`, `net-define XML`
- `net-list --all`, `net-info NAME`, `net-dumpxml NAME`
- `net-start NAME`, `net-destroy NAME`, `net-undefine NAME`
- `net-autostart NAME`, `net-disable-autostart NAME`
- `net-qemu-args NAME`

NAT profiles are mapped to QEMU `-netdev user`. This is not a Linux bridge:
it does not create `virbr*`, TAP devices, host routing rules, or dnsmasq.
Inbound guest access requires explicit QEMU hostfwd configuration, which is
not yet exposed by this prototype.

## Process safety

QEMU is launched using an argv array with `subprocess.Popen`; no shell is
used. Runtime state is stored under
`$VIRSH_ANDROID_STATE_DIR` or `~/.local/state/virsh-android`. Before a
stored PID is considered active or signalled, its `/proc/<pid>/cmdline`
executable is checked against the recorded QEMU binary to reduce PID-reuse
risk. Logs are stored in the same state directory.

Set `VIRSH_ANDROID_QEMU` to explicitly select a QEMU executable for testing
or non-standard installations. Otherwise the adapter searches for the
architecture-specific `qemu-system-*` binary in PATH.

## Install in Termux

```sh
pkg install python
bash android/termux/install.sh
virsh-android --help
```

To opt into the experimental `virsh` command name:

```sh
bash android/termux/install.sh --install-virsh-shim
```

The opt-in installs a `virsh` symlink in Termux's bin directory. Do not use
it with production workloads until the Umbrel command sequence and the
target QEMU build have been validated.

## Umbrel integration note

The current `umbrel-on-android` Termux Machines backend already starts QEMU
directly and attaches QEMU user-mode networking per guest. In that backend,
the correct fix for the Linux-only `virsh net-create` call is to skip
libvirt network reconciliation on Termux. Installing this adapter is not
required for that path. This standalone adapter is for experiments or other
callers that specifically need a small virsh-like command interface.

## Important Android limitations

- Android/Termux does not provide the normal system libvirt daemon or
  `qemu:///system` service. The URI is accepted only as a compatibility label.
- QEMU user networking is not equivalent to bridged LAN networking.
- KVM acceleration is not assumed. QEMU may fall back to TCG and run slowly.
- Android background execution limits may stop long-running guest processes.
- The adapter does not make unsupported QEMU machine types or guest
  architectures available on the phone.

## Tests

```sh
python -m unittest discover -s android/termux/tests -v
```

The GitHub Actions workflow runs syntax checks and unit tests on Linux. That
does not replace an on-device Termux/QEMU test.
