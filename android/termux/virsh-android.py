#!/usr/bin/env python3
"""Termux compatibility shim for the libvirt virsh network subset.

This is NOT the upstream virsh binary and does not create Linux bridges,
TAP devices, dnsmasq instances, or a libvirt system daemon. It records NAT
network definitions as QEMU user-mode network profiles for a later QEMU
domain adapter.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

VERSION = "0.1.0"
STATE_DIR = Path(os.environ.get(
    "VIRSH_ANDROID_STATE_DIR",
    str(Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
        / "virsh-android")
))
NETWORKS_FILE = STATE_DIR / "networks.json"


class VirshAndroidError(Exception):
    pass


def load_networks() -> dict:
    try:
        data = json.loads(NETWORKS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise VirshAndroidError(f"cannot read state file: {exc}") from exc


def save_networks(networks: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="networks.", dir=STATE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(networks, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temp_name, NETWORKS_FILE)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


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
            f"forward mode '{mode}' is not supported on unrooted Termux; "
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
        "warning": (
            "QEMU user-mode networking is not a Linux bridge; guest subnet, "
            "DHCP/DNS and inbound access are managed by QEMU."
        ),
    }


def require_name(args: list[str]) -> str:
    if not args:
        raise VirshAndroidError("a network name is required")
    return args[0]


def command(argv: list[str]) -> int:
    # virsh global options used by Umbrel; accept system/session as logical
    # scopes, but do not claim to connect to a libvirt daemon.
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
            print(f"virsh-android {VERSION} (QEMU user-mode compatibility layer)")
            return 0
        else:
            raise VirshAndroidError(f"unsupported global option: {opt}")
    if uri not in ("qemu:///system", "qemu:///session"):
        raise VirshAndroidError(f"unsupported connection URI: {uri}")

    if not args:
        print_help()
        return 0
    cmd, rest = args[0], args[1:]
    networks = load_networks()

    if cmd == "version":
        print(f"virsh-android {VERSION} (QEMU user-mode compatibility layer)")
        return 0
    if cmd == "uri":
        print(uri)
        return 0
    if cmd == "help":
        print_help()
        return 0

    if cmd in ("net-create", "net-define"):
        if not rest:
            raise VirshAndroidError(f"{cmd} requires a network XML file")
        net = parse_network(rest[0])
        name = net["name"]
        if name in networks and cmd == "net-create" and networks[name].get("active"):
            raise VirshAndroidError(f"network '{name}' is already active")
        net["active"] = cmd == "net-create"
        networks[name] = net
        save_networks(networks)
        print(f"Network {name} {'created' if net['active'] else 'defined'} as QEMU user-mode profile.")
        print(net["warning"])
        return 0

    if cmd == "net-qemu-args":
        name = require_name(rest)
        if name not in networks:
            raise VirshAndroidError(f"network '{name}' not found")
        item = networks[name]
        if not item.get("active"):
            raise VirshAndroidError(f"network '{name}' is inactive")
        # JSON array is machine-readable: pass each element as one argv item.
        net_id = "umbrel_" + "".join(ch if ch.isalnum() else "_" for ch in name)
        device = "virtio-net-pci"
        if len(rest) > 1:
            model = rest[1]
            allowed = {
                "virtio": "virtio-net-pci",
                "e1000": "e1000",
                "rtl8139": "rtl8139",
            }
            if model not in allowed:
                raise VirshAndroidError("device model must be virtio, e1000, or rtl8139")
            device = allowed[model]
        print(json.dumps([
            "-netdev", f"user,id={net_id}",
            "-device", f"{device},netdev={net_id}"
        ]))
        return 0

    if cmd == "net-list":
        all_items = "--all" in rest or "-a" in rest
        rows = [(name, item) for name, item in sorted(networks.items())
                if all_items or item.get("active")]
        print(" Name                 State      Autostart  Backend")
        print("-------------------- ---------- ---------- ----------")
        for name, item in rows:
            print(f" {name[:20]:20} {'active' if item.get('active') else 'inactive':10} "
                  f"{'yes' if item.get('autostart') else 'no':10} {item.get('backend', '-')}")
        return 0

    if cmd in ("net-start", "net-destroy", "net-undefine", "net-info",
               "net-dumpxml", "net-autostart", "net-disable-autostart"):
        name = require_name(rest)
        if name not in networks:
            raise VirshAndroidError(f"network '{name}' not found")
        item = networks[name]
        if cmd == "net-start":
            item["active"] = True
            save_networks(networks)
            print(f"Network {name} marked active (QEMU profile only).")
        elif cmd == "net-destroy":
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
            print(f"Bridge:         not created (Android user-mode networking)")
            print(f"Backend:        {item.get('backend')}")
        elif cmd == "net-dumpxml":
            print(f"<network><name>{name}</name><forward mode='nat'/></network>")
        elif cmd == "net-autostart":
            item["autostart"] = True
            save_networks(networks)
            print(f"Network {name} marked for autostart.")
        elif cmd == "net-disable-autostart":
            item["autostart"] = False
            save_networks(networks)
            print(f"Network {name} autostart disabled.")
        return 0

    raise VirshAndroidError(
        f"command '{cmd}' is not implemented yet by virsh-android; "
        "domain lifecycle and QEMU process integration are still pending"
    )


def print_help() -> None:
    print("""virsh-android - Termux compatibility layer (experimental)
Usage: virsh [--connect qemu:///system] COMMAND [ARGS]

Implemented network subset:
  net-create XML       Register a NAT network as a QEMU user-mode profile
  net-define XML       Store a network profile without activating it
  net-list [--all]     List stored profiles
  net-info NAME       Show profile details
  net-dumpxml NAME    Print normalized network XML
  net-qemu-args NAME  Print JSON argv for QEMU user-mode networking
  net-start NAME      Activate profile metadata
  net-destroy NAME    Deactivate profile metadata
  net-undefine NAME   Remove an inactive profile
  net-autostart NAME  Mark profile for autostart
  uri                 Print selected logical URI
  version             Print adapter version

Limitations:
  This is not upstream libvirt. It does not create virbr bridges, TAP
  interfaces, dnsmasq, or a qemu:///system daemon. Profiles become real
  QEMU networking only when a future domain adapter consumes them.
""")


def main() -> int:
    try:
        return command(sys.argv[1:])
    except VirshAndroidError as exc:
        print(f"virsh-android: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
