#!/usr/bin/env python3
"""Experimental virsh-compatible controller for QEMU on unrooted Termux.

This is a compatibility layer, not upstream libvirt. It supports a deliberately
small domain XML subset and QEMU user-mode networking. It never invokes a shell.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "0.2.0"
BASE_DIR = Path(os.environ.get(
    "VIRSH_ANDROID_STATE_DIR",
    str(Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "virsh-android")
))
NETWORKS_FILE = BASE_DIR / "networks.json"
DOMAINS_DIR = BASE_DIR / "domains"
RUN_DIR = BASE_DIR / "run"
LOG_DIR = BASE_DIR / "logs"


class VirshAndroidError(Exception):
    pass


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise VirshAndroidError(f"invalid state format in {path}")
        return value
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise VirshAndroidError(f"cannot read {path}: {exc}") from exc


def load_networks() -> dict:
    return read_json(NETWORKS_FILE)


def save_networks(networks: dict) -> None:
    atomic_json(NETWORKS_FILE, networks)


def parse_network(xml_path: str) -> dict:
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise VirshAndroidError(f"cannot parse network XML '{xml_path}': {exc}") from exc
    if root.tag != "network":
        raise VirshAndroidError("XML root element must be <network>")
    name = (root.findtext("name") or "").strip()
    if not name:
        raise VirshAndroidError("network XML must contain <name>")
    forward = root.find("forward")
    mode = forward.get("mode", "nat") if forward is not None else "nat"
    if mode not in ("nat", "none"):
        raise VirshAndroidError(
            f"forward mode '{mode}' is unsupported on unrooted Termux; "
            "only NAT/user-mode profiles can be registered"
        )
    ip = root.find("ip")
    return {
        "name": name,
        "uuid": (root.findtext("uuid") or str(uuid.uuid5(uuid.NAMESPACE_DNS, name))).strip(),
        "forward_mode": mode,
        "ipv4_address": ip.get("address") if ip is not None else None,
        "ipv4_netmask": ip.get("netmask") if ip is not None else None,
        "backend": "qemu-user",
        "active": True,
        "autostart": False,
        "source_xml": str(Path(xml_path).expanduser().resolve()),
        "xml": ET.tostring(root, encoding="unicode"),
        "warning": "QEMU user networking is not a Linux bridge; inbound access needs explicit port forwarding.",
    }


def parse_domain(xml_path: str) -> dict:
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise VirshAndroidError(f"cannot parse domain XML '{xml_path}': {exc}") from exc
    if root.tag != "domain":
        raise VirshAndroidError("XML root element must be <domain>")
    name = (root.findtext("name") or "").strip()
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for ch in name):
        raise VirshAndroidError("domain name must use only letters, numbers, dot, underscore or hyphen")
    memory_node = root.find("memory")
    # libvirt's default memory unit is KiB; our absent-node default is 512 MiB.
    memory = int((memory_node.text or "524288").strip()) if memory_node is not None else 524288
    memory_unit = memory_node.get("unit", "KiB").lower() if memory_node is not None else "kib"
    multipliers = {"kib": 1, "mib": 1024, "gib": 1024 * 1024, "kb": 1, "mb": 1000, "gb": 1000000}
    if memory_unit not in multipliers:
        raise VirshAndroidError(f"unsupported memory unit: {memory_unit}")
    memory_mib = max(64, (memory * multipliers[memory_unit] + 1023) // 1024)
    if memory_mib > 32768:
        raise VirshAndroidError("memory above 32768 MiB is refused by this mobile prototype")
    vcpu = int((root.findtext("vcpu") or "1").strip())
    if not 1 <= vcpu <= 16:
        raise VirshAndroidError("vcpu must be between 1 and 16")
    os_type = root.find("os/type")
    arch = os_type.get("arch", "aarch64") if os_type is not None else "aarch64"
    if arch not in ("aarch64", "arm", "x86_64", "i386", "i686", "riscv64"):
        raise VirshAndroidError(f"unsupported guest architecture: {arch}")
    machine = os_type.get("machine") if os_type is not None else None

    disks = []
    for disk in root.findall("./devices/disk"):
        if disk.get("device", "disk") not in ("disk", "cdrom"):
            raise VirshAndroidError("only disk and cdrom devices are supported")
        driver = disk.find("driver")
        source = disk.find("source")
        target = disk.find("target")
        if source is None or not source.get("file"):
            raise VirshAndroidError("only file-backed disk images are supported")
        image = str(Path(source.get("file")).expanduser().resolve())
        fmt = driver.get("type", "qcow2") if driver is not None else "qcow2"
        if fmt not in ("qcow2", "raw", "vmdk", "vdi"):
            raise VirshAndroidError(f"unsupported disk format: {fmt}")
        bus = target.get("bus", "virtio") if target is not None else "virtio"
        if bus != "virtio":
            raise VirshAndroidError(
                f"disk bus '{bus}' is not supported yet; use virtio for this QEMU adapter"
            )
        disks.append({
            "file": image, "format": fmt,
            "device": disk.get("device", "disk"),
            "bus": bus,
        })
    if not disks:
        raise VirshAndroidError("domain must define at least one file-backed disk")

    interfaces = []
    for interface in root.findall("./devices/interface"):
        kind = interface.get("type", "network")
        if kind != "network":
            raise VirshAndroidError("only <interface type='network'> using QEMU user networking is supported")
        source = interface.find("source")
        network_name = source.get("network", "default") if source is not None else "default"
        model = interface.find("model")
        model_type = model.get("type", "virtio") if model is not None else "virtio"
        if model_type not in ("virtio", "e1000", "rtl8139"):
            raise VirshAndroidError(f"unsupported network model: {model_type}")
        interfaces.append({"network": network_name, "model": model_type})

    return {
        "name": name,
        "uuid": (root.findtext("uuid") or str(uuid.uuid5(uuid.NAMESPACE_DNS, name))).strip(),
        "memory_mib": memory_mib,
        "vcpu": vcpu,
        "arch": arch,
        "machine": machine,
        "disks": disks,
        "interfaces": interfaces,
        "xml": ET.tostring(root, encoding="unicode"),
    }


def domain_path(name: str) -> Path:
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for ch in name):
        raise VirshAndroidError("invalid domain name")
    return DOMAINS_DIR / (name + ".json")


def load_domain(name: str) -> dict:
    path = domain_path(name)
    data = read_json(path)
    if not data:
        raise VirshAndroidError(f"domain '{name}' is not defined")
    return data


def save_domain(data: dict) -> None:
    atomic_json(domain_path(data["name"]), data)


def qemu_binary(arch: str) -> str:
    override = os.environ.get("VIRSH_ANDROID_QEMU")
    candidates = [override] if override else []
    candidates += {
        "aarch64": ["qemu-system-aarch64"],
        "arm": ["qemu-system-arm"],
        "x86_64": ["qemu-system-x86_64"],
        "i386": ["qemu-system-i386"],
        "i686": ["qemu-system-i386"],
        "riscv64": ["qemu-system-riscv64"],
    }[arch]
    for candidate in candidates:
        if candidate and (Path(candidate).is_file() and os.access(candidate, os.X_OK)):
            return str(Path(candidate).resolve())
        found = shutil.which(candidate) if candidate else None
        if found:
            return found
    raise VirshAndroidError(
        f"QEMU executable for {arch} was not found. Install the matching qemu-system package "
        "or set VIRSH_ANDROID_QEMU to its executable path."
    )


def qemu_argv(domain: dict, binary: str | None = None) -> list[str]:
    binary = binary or qemu_binary(domain["arch"])
    argv = [binary, "-name", domain["name"], "-m", str(domain["memory_mib"]),
            "-smp", str(domain["vcpu"]), "-display", "none", "-no-reboot"]
    if domain.get("machine"):
        argv += ["-machine", domain["machine"]]
    for index, disk in enumerate(domain["disks"]):
        if not Path(disk["file"]).is_file():
            raise VirshAndroidError(f"disk image does not exist: {disk['file']}")
        if disk["device"] == "cdrom":
            argv += ["-drive", f"file={disk['file']},format={disk['format']},media=cdrom,readonly=on"]
        else:
            drive_id = f"drive{index}"
            argv += ["-drive", f"file={disk['file']},format={disk['format']},if=none,id={drive_id}"]
            argv += ["-device", f"virtio-blk-pci,drive={drive_id}"]
    networks = load_networks()
    for index, interface in enumerate(domain["interfaces"]):
        network_name = interface["network"]
        profile = networks.get(network_name)
        if profile is None or not profile.get("active"):
            raise VirshAndroidError(
                f"network '{network_name}' is not active; define/start it before starting this domain"
            )
        net_id = f"net{index}"
        model = {"virtio": "virtio-net-pci", "e1000": "e1000", "rtl8139": "rtl8139"}[interface["model"]]
        argv += ["-netdev", f"user,id={net_id}", "-device", f"{model},netdev={net_id}"]
    return argv


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def runtime_path(name: str) -> Path:
    return RUN_DIR / (name + ".json")


def pid_matches_qemu(pid: int, expected_binary: str) -> bool:
    """Avoid signalling an unrelated process if a stored PID has been reused."""
    cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        raw = cmdline.read_bytes()
    except OSError:
        return False
    executable = raw.split(b"\0", 1)[0].decode(errors="replace")
    return bool(executable) and os.path.realpath(executable) == os.path.realpath(expected_binary)


def runtime_for(name: str) -> dict:
    state = read_json(runtime_path(name))
    pid = state.get("pid")
    qemu = state.get("qemu")
    if (isinstance(pid, int) and pid > 1 and isinstance(qemu, str)
            and pid_alive(pid) and pid_matches_qemu(pid, qemu)):
        return state
    if state:
        try:
            runtime_path(name).unlink()
        except FileNotFoundError:
            pass
    return {}


def qmp_command(path: str, command: str) -> None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2.0)
            client.connect(path)
            stream = client.makefile("rwb", buffering=0)
            # Read QMP greeting, negotiate capabilities, then issue command.
            greeting = stream.readline()
            if not greeting:
                raise VirshAndroidError("QEMU QMP returned no greeting")
            stream.write(b'{"execute":"qmp_capabilities"}\r\n')
            deadline = time.time() + 2
            while time.time() < deadline:
                line = stream.readline()
                if not line:
                    break
                try:
                    response = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "return" in response:
                    break
                if "error" in response:
                    raise VirshAndroidError(f"QMP negotiation failed: {response['error']}")
            stream.write(json.dumps({"execute": command}).encode() + b"\r\n")
    except OSError as exc:
        raise VirshAndroidError(f"cannot contact QEMU monitor: {exc}") from exc


def start_domain(name: str) -> None:
    domain = load_domain(name)
    if runtime_for(name):
        raise VirshAndroidError(f"domain '{name}' is already running")
    binary = qemu_binary(domain["arch"])
    argv = qemu_argv(domain, binary)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    qmp = str((RUN_DIR / (name + ".qmp")).resolve())
    try:
        Path(qmp).unlink()
    except FileNotFoundError:
        pass
    argv += ["-qmp", f"unix:{qmp},server=on,wait=off"]
    log_path = LOG_DIR / (name + ".log")
    log = open(log_path, "ab", buffering=0)
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, close_fds=True,
                                start_new_session=True)
    except OSError as exc:
        log.close()
        raise VirshAndroidError(f"failed to launch QEMU: {exc}") from exc
    log.close()
    state = {
        "name": name, "pid": proc.pid, "qemu": binary, "qmp": qmp,
        "log": str(log_path), "started_at": int(time.time()),
        "argv": argv,
    }
    atomic_json(runtime_path(name), state)
    deadline = time.time() + 5.0
    while time.time() < deadline and not Path(qmp).exists():
        if not pid_alive(proc.pid):
            try:
                runtime_path(name).unlink()
            except FileNotFoundError:
                pass
            raise VirshAndroidError(f"QEMU exited during startup; inspect {log_path}")
        time.sleep(0.1)
    if not Path(qmp).exists():
        try:
            os.kill(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            runtime_path(name).unlink()
        except FileNotFoundError:
            pass
        raise VirshAndroidError(f"QEMU did not create its QMP socket within 5 seconds; inspect {log_path}")


def stop_domain(name: str, force: bool = False) -> None:
    state = runtime_for(name)
    if not state:
        raise VirshAndroidError(f"domain '{name}' is not running")
    pid = state["pid"]
    if not pid_matches_qemu(pid, state.get("qemu", "")):
        raise VirshAndroidError("stored PID no longer belongs to the recorded QEMU process; refusing to signal it")
    if force:
        os.kill(pid, signal.SIGTERM)
    else:
        qmp_command(state["qmp"], "system_powerdown")
    deadline = time.time() + (5 if force else 20)
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.2)
    if pid_alive(pid):
        if not force:
            raise VirshAndroidError("guest did not shut down; use destroy to stop the QEMU process")
        os.kill(pid, signal.SIGKILL)
    try:
        runtime_path(name).unlink()
    except FileNotFoundError:
        pass
    try:
        Path(state.get("qmp", "")).unlink()
    except (FileNotFoundError, IsADirectoryError):
        pass


def require_name(args: list[str]) -> str:
    if not args:
        raise VirshAndroidError("a name is required")
    return args[0]


def command(argv: list[str]) -> int:
    args = list(argv)
    uri = "qemu:///session"
    while args and args[0].startswith("-"):
        opt = args.pop(0)
        if opt in ("-c", "--connect"):
            if not args:
                raise VirshAndroidError(f"{opt} requires a URI")
            uri = args.pop(0)
        elif opt.startswith("--connect="):
            uri = opt.split("=", 1)[1]
        elif opt in ("-q", "--quiet"):
            continue
        elif opt in ("-h", "--help"):
            print_help()
            return 0
        elif opt in ("-v", "-V", "--version"):
            print(f"virsh-android {VERSION} (QEMU process adapter)")
            return 0
        else:
            raise VirshAndroidError(f"unsupported global option: {opt}")
    if uri not in ("qemu:///system", "qemu:///session"):
        raise VirshAndroidError(f"unsupported connection URI: {uri}")
    if not args:
        print_help()
        return 0
    cmd, rest = args[0], args[1:]

    if cmd == "version":
        print(f"virsh-android {VERSION} (QEMU process adapter)")
        return 0
    if cmd == "uri":
        print(uri)
        return 0
    if cmd in ("help", "--help"):
        print_help()
        return 0

    if cmd in ("net-create", "net-define"):
        if not rest:
            raise VirshAndroidError(f"{cmd} requires a network XML file")
        net = parse_network(rest[0])
        networks = load_networks()
        if net["name"] in networks and cmd == "net-create" and networks[net["name"]].get("active"):
            raise VirshAndroidError(f"network '{net['name']}' is already active")
        net["active"] = cmd == "net-create"
        networks[net["name"]] = net
        save_networks(networks)
        print(f"Network {net['name']} {'created' if net['active'] else 'defined'} as QEMU user-mode profile.")
        print(net["warning"])
        return 0

    if cmd == "net-list":
        all_items = "--all" in rest or "-a" in rest
        rows = [(name, item) for name, item in sorted(load_networks().items())
                if all_items or item.get("active")]
        print(" Name                 State      Autostart  Backend")
        print("-------------------- ---------- ---------- ----------")
        for name, item in rows:
            print(f" {name[:20]:20} {'active' if item.get('active') else 'inactive':10} "
                  f"{'yes' if item.get('autostart') else 'no':10} {item.get('backend', '-')}")
        return 0

    if cmd in ("net-start", "net-destroy", "net-undefine", "net-info",
               "net-dumpxml", "net-autostart", "net-disable-autostart", "net-qemu-args"):
        name = require_name(rest)
        networks = load_networks()
        if name not in networks:
            raise VirshAndroidError(f"network '{name}' not found")
        item = networks[name]
        if cmd == "net-start":
            item["active"] = True
            save_networks(networks)
            print(f"Network {name} activated as QEMU user-mode profile.")
        elif cmd == "net-destroy":
            for domain_file in DOMAINS_DIR.glob("*.json") if DOMAINS_DIR.exists() else []:
                domain = read_json(domain_file)
                if any(iface.get("network") == name for iface in domain.get("interfaces", [])):
                    if runtime_for(domain.get("name", "")):
                        raise VirshAndroidError(
                            f"network '{name}' is used by running domain '{domain.get('name')}'; stop that domain first"
                        )
            item["active"] = False
            save_networks(networks)
            print(f"Network {name} marked inactive.")
        elif cmd == "net-undefine":
            if item.get("active"):
                raise VirshAndroidError("cannot undefine an active network; run net-destroy first")
            del networks[name]
            save_networks(networks)
            print(f"Network {name} undefined.")
        elif cmd == "net-info":
            print(f"Name:           {name}")
            print(f"UUID:           {item.get('uuid')}")
            print(f"Active:         {'yes' if item.get('active') else 'no'}")
            print(f"Autostart:      {'yes' if item.get('autostart') else 'no'}")
            print("Bridge:         not created (Android user-mode networking)")
            print(f"Backend:        {item.get('backend')}")
        elif cmd == "net-dumpxml":
            print(item.get("xml") or f"<network><name>{name}</name><forward mode='nat'/></network>")
        elif cmd == "net-autostart":
            item["autostart"] = True
            save_networks(networks)
            print(f"Network {name} marked for autostart.")
        elif cmd == "net-disable-autostart":
            item["autostart"] = False
            save_networks(networks)
            print(f"Network {name} autostart disabled.")
        elif cmd == "net-qemu-args":
            if not item.get("active"):
                raise VirshAndroidError(f"network '{name}' is inactive")
            model = rest[1] if len(rest) > 1 else "virtio"
            if model not in ("virtio", "e1000", "rtl8139"):
                raise VirshAndroidError("device model must be virtio, e1000, or rtl8139")
            net_id = "umbrel_" + "".join(ch if ch.isalnum() else "_" for ch in name)
            device = {"virtio": "virtio-net-pci", "e1000": "e1000", "rtl8139": "rtl8139"}[model]
            print(json.dumps(["-netdev", f"user,id={net_id}", "-device", f"{device},netdev={net_id}"]))
        return 0

    if cmd == "define":
        if not rest:
            raise VirshAndroidError("define requires a domain XML file")
        domain = parse_domain(rest[0])
        old = runtime_for(domain["name"])
        if old:
            raise VirshAndroidError("cannot redefine a running domain in this prototype")
        save_domain(domain)
        print(f"Domain {domain['name']} defined.")
        return 0

    if cmd in ("list", "list --all"):
        all_items = "--all" in rest or "-a" in rest
        rows = []
        for path in sorted(DOMAINS_DIR.glob("*.json")) if DOMAINS_DIR.exists() else []:
            name = path.stem
            data = read_json(path)
            running = runtime_for(name)
            if all_items or running:
                rows.append((name, "running" if running else "shut off"))
        print(" Id   Name                         State")
        print("-------------------------------------------")
        for index, (name, state) in enumerate(rows, 1):
            print(f" {index if state == 'running' else '-':4} {name:28} {state}")
        return 0

    if cmd in ("start", "shutdown", "destroy", "domstate", "dominfo", "domuuid", "dumpxml", "undefine", "dom-qemu-argv"):
        name = require_name(rest)
        if cmd == "start":
            start_domain(name)
            print(f"Domain {name} started.")
        elif cmd == "shutdown":
            stop_domain(name, force=False)
            print(f"Domain {name} shutdown requested.")
        elif cmd == "destroy":
            stop_domain(name, force=True)
            print(f"Domain {name} stopped.")
        elif cmd == "domstate":
            print("running" if runtime_for(name) else "shut off")
        elif cmd == "dominfo":
            domain = load_domain(name)
            print(f"Id:             {runtime_for(name).get('pid', '-')}")
            print(f"Name:           {name}")
            print(f"UUID:           {domain['uuid']}")
            print(f"OS Type:        hvm")
            print(f"CPU(s):         {domain['vcpu']}")
            print(f"Max memory:     {domain['memory_mib']} MiB")
            print(f"State:          {'running' if runtime_for(name) else 'shut off'}")
        elif cmd == "domuuid":
            print(load_domain(name)["uuid"])
        elif cmd == "dumpxml":
            print(load_domain(name)["xml"])
        elif cmd == "undefine":
            if runtime_for(name):
                raise VirshAndroidError("cannot undefine a running domain")
            domain_path(name).unlink(missing_ok=True)
            print(f"Domain {name} undefined.")
        elif cmd == "dom-qemu-argv":
            domain = load_domain(name)
            print(json.dumps(qemu_argv(domain)))
        return 0

    raise VirshAndroidError(f"command '{cmd}' is not implemented by virsh-android")


def print_help() -> None:
    print("""virsh-android - experimental QEMU controller for Termux
Usage: virsh [--connect qemu:///session] COMMAND [ARGS]

Domains:
  define XML          Define a supported file-backed QEMU domain
  list [--all]        List known domains
  start NAME          Start QEMU in the background
  shutdown NAME       Request guest ACPI powerdown through QMP
  destroy NAME        Stop the QEMU process
  domstate NAME       Show running/shut off state
  dominfo NAME        Show basic domain information
  domuuid NAME        Print domain UUID
  dumpxml NAME        Print stored domain XML
  dom-qemu-argv NAME  Print generated QEMU argv as JSON
  undefine NAME       Remove a stopped domain

Networks:
  net-create XML      Register NAT as a QEMU user-mode profile
  net-define XML      Store a network profile
  net-list [--all]    List network profiles
  net-start NAME      Activate profile metadata
  net-destroy NAME    Deactivate profile metadata
  net-undefine NAME   Remove an inactive profile
  net-info NAME       Show network details
  net-dumpxml NAME    Print normalized network XML
  net-qemu-args NAME  Print QEMU user-mode network argv as JSON

Limitations:
  This is not upstream libvirt. It does not create Linux bridges, TAP
  devices, dnsmasq, or a qemu:///system daemon. Only a restricted XML subset
  and QEMU user-mode networking are supported. QEMU and guest architecture
  compatibility depend on the Termux build and Android device.
""")


def main() -> int:
    try:
        return command(sys.argv[1:])
    except (VirshAndroidError, OSError, ValueError, ET.ParseError) as exc:
        print(f"virsh-android: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
