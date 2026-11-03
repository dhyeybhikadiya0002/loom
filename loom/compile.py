"""
Intent to SR Linux configuration.

Each device gets a few "managed subtrees". Loom owns them completely and replaces them as a whole.
Anything outside them (management, users, logging) is never touched.

Config follows the SR Linux 24.10 YANG model, as JSON for the JSON-RPC interface.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import tree
from .intent import Device, Fabric

POLICY = "loom-fabric"
GROUP = "fabric"
TAG = "loom:"  # description prefix that marks interfaces Loom manages


@dataclass
class DeviceConfig:
    name: str
    subtrees: dict[str, dict]  # JSON-RPC path -> value


@dataclass(frozen=True)
class ExpectedSession:
    device: str
    peer_address: str
    peer_as: int
    peer_device: str
    link_key: str


def _subif(ip_prefix: str) -> list[dict]:
    return [
        {
            "index": 0,
            "admin-state": "enable",
            "ipv4": {"admin-state": "enable", "address": [{"ip-prefix": ip_prefix}]},
        }
    ]


def _interface(name: str, desc: str, ip_prefix: str) -> dict:
    return {
        "name": name,
        "admin-state": "enable",
        "description": TAG + desc,
        "subinterface": _subif(ip_prefix),
    }


def _policy() -> dict:
    """Export the local loopback and anything learned from BGP. Reject the rest."""
    return {
        "name": POLICY,
        "default-action": {"policy-result": "reject"},
        "statement": [
            {"name": "10", "match": {"protocol": "local"}, "action": {"policy-result": "accept"}},
            {"name": "20", "match": {"protocol": "bgp"}, "action": {"policy-result": "accept"}},
        ],
    }


def compile_device(fabric: Fabric, dev: Device) -> DeviceConfig:
    subtrees: dict[str, dict] = {}
    ni_interfaces = [{"name": "system0.0"}]
    neighbors = []

    subtrees["/interface[name=system0]"] = _interface("system0", "router id and loopback", f"{dev.loopback}/32")

    for link in sorted(fabric.links_of(dev.name), key=lambda l: l.key):
        if dev.role == "spine":
            port, ip, peer, peer_ip = link.spine_port, link.spine_ip, link.leaf, link.leaf_ip
        else:
            port, ip, peer, peer_ip = link.leaf_port, link.leaf_ip, link.spine, link.spine_ip
        peer_dev = fabric.devices[peer]
        subtrees[f"/interface[name={port}]"] = _interface(port, f"to {peer}", f"{ip}/31")
        ni_interfaces.append({"name": f"{port}.0"})
        neighbors.append(
            {
                "peer-address": peer_ip,
                "peer-as": peer_dev.asn,
                "peer-group": GROUP,
                "description": f"{peer} {peer_dev.role}",
            }
        )

    subtrees["/network-instance[name=default]"] = {
        "name": "default",
        "type": "default",
        "admin-state": "enable",
        "interface": ni_interfaces,
        "protocols": {
            "bgp": {
                "admin-state": "enable",
                "autonomous-system": dev.asn,
                "router-id": dev.loopback,
                "afi-safi": [
                    {
                        "afi-safi-name": "ipv4-unicast",
                        "admin-state": "enable",
                        "multipath": {"maximum-paths": 64},
                    }
                ],
                "group": [{"group-name": GROUP, "export-policy": [POLICY], "import-policy": [POLICY]}],
                "neighbor": neighbors,
            }
        },
    }
    subtrees[f"/routing-policy/policy[name={POLICY}]"] = _policy()
    return DeviceConfig(dev.name, subtrees)


def compile_fabric(fabric: Fabric) -> dict[str, DeviceConfig]:
    return {name: compile_device(fabric, d) for name, d in sorted(fabric.devices.items())}


def expected_sessions(fabric: Fabric) -> list[ExpectedSession]:
    out = []
    for l in fabric.links:
        s, f = fabric.devices[l.spine], fabric.devices[l.leaf]
        out.append(ExpectedSession(l.spine, l.leaf_ip, f.asn, l.leaf, l.key))
        out.append(ExpectedSession(l.leaf, l.spine_ip, s.asn, l.spine, l.key))
    return out


def cli_path(path: str) -> str:
    """'/interface[name=ethernet-1/1]' -> 'interface ethernet-1/1'"""
    return " ".join(" ".join([name, *keys.values()]) for name, keys in tree.parse_path(path))


def to_cli(cfg: DeviceConfig) -> str:
    """Flat SR Linux CLI 'set' commands, for people who want to read or paste the config."""
    lines: list[str] = []

    def walk(prefix: str, value):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix} {k}", v)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    keys = [k for k in ("name", "index", "ip-prefix", "peer-address", "afi-safi-name", "group-name") if k in item]
                    head = f"{prefix} " + " ".join(str(item[k]) for k in keys[:1])
                    rest = {k: v for k, v in item.items() if k not in keys[:1]}
                    if rest:
                        walk(head, rest)
                    else:
                        lines.append(f"set / {head.strip()}")
                else:
                    lines.append(f"set / {prefix.strip()} [ {item} ]")
        else:
            text = f'"{value}"' if " " in str(value) else str(value)
            lines.append(f"set / {prefix.strip()} {text}")

    for path, value in cfg.subtrees.items():
        # "/interface[name=ethernet-1/1]" -> "interface ethernet-1/1"
        p = cli_path(path)
        body = {k: v for k, v in value.items() if k != "name"}
        walk(p, body)
    return "\n".join(lines) + "\n"
