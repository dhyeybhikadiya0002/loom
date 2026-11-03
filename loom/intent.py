"""
The fabric intent: what the network should be, in one small file.

Loom derives everything else from it: addresses, AS numbers, cabling, config and the expected BGP state.
Addresses come from device ids, not list positions, so adding a leaf never renumbers existing links.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class IntentError(ValueError):
    """The intent file is invalid. The message says what to fix."""


@dataclass(frozen=True)
class Device:
    name: str
    role: str  # "spine" or "leaf"
    id: int
    asn: int
    loopback: str  # "10.0.0.1"


@dataclass(frozen=True)
class Link:
    """One leaf-spine cable and its /31."""

    spine: str
    spine_port: str  # "ethernet-1/3"
    spine_ip: str
    leaf: str
    leaf_port: str
    leaf_ip: str
    prefix: str  # "10.1.0.4/31"

    @property
    def key(self) -> str:
        return f"{self.spine}:{self.spine_port}--{self.leaf}:{self.leaf_port}"


@dataclass
class Fabric:
    name: str
    devices: dict[str, Device]
    links: list[Link]
    spine_asn: int
    loopback_pool: str
    settings: dict = field(default_factory=dict)

    @property
    def spines(self) -> list[Device]:
        return [d for d in self.devices.values() if d.role == "spine"]

    @property
    def leaves(self) -> list[Device]:
        return [d for d in self.devices.values() if d.role == "leaf"]

    def links_of(self, name: str) -> list[Link]:
        return [l for l in self.links if name in (l.spine, l.leaf)]


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise IntentError(msg)


def load(path: str | Path) -> Fabric:
    with open(path) as f:
        return parse(yaml.safe_load(f))


def parse(doc: dict) -> Fabric:
    _require(isinstance(doc, dict), "The intent must be a YAML mapping.")
    fab = doc.get("fabric") or {}
    _require(bool(fab.get("name")), "fabric.name is required.")
    spines = doc.get("spines") or []
    leaves = doc.get("leaves") or []
    _require(len(spines) >= 1, "Add at least one spine.")
    _require(len(leaves) >= 1, "Add at least one leaf.")

    try:
        lo_pool = ipaddress.ip_network(fab.get("loopbacks", "10.0.0.0/24"))
        link_pool = ipaddress.ip_network(fab.get("links", "10.1.0.0/22"))
    except ValueError as e:
        raise IntentError(f"Bad address pool: {e}") from None
    _require(not lo_pool.overlaps(link_pool), "The loopback and link pools overlap.")

    spine_asn = int(fab.get("spine_asn", 65100))
    leaf_base = int(fab.get("leaf_asn_base", 65100))
    uplink = int(fab.get("leaf_uplink_port", 49))
    max_spines = int(fab.get("max_spines", 8))
    _require(len(spines) <= max_spines, f"More spines than max_spines ({max_spines}).")

    def entries(items, role):
        out = []
        for e in items:
            _require(isinstance(e, dict) and "name" in e and "id" in e, f"Each {role} needs a name and an id.")
            _require(isinstance(e["id"], int) and e["id"] >= 1, f"{role} {e.get('name')}: id must be a positive integer.")
            out.append((str(e["name"]), int(e["id"])))
        ids = [i for _, i in out]
        _require(len(set(ids)) == len(ids), f"Two {role}s share an id.")
        return out

    s_entries = entries(spines, "spine")
    l_entries = entries(leaves, "leaf")
    names = [n for n, _ in s_entries + l_entries]
    _require(len(set(names)) == len(names), "Two devices share a name.")
    _require(all(i <= max_spines for _, i in s_entries), f"Spine ids must be between 1 and max_spines ({max_spines}).")

    # Loopbacks: spines take .1 to .max_spines, leaves start after that.
    lo_hosts = lo_pool.num_addresses
    devices: dict[str, Device] = {}
    for name, i in s_entries:
        devices[name] = Device(name, "spine", i, spine_asn, str(lo_pool.network_address + i))
    for name, i in l_entries:
        offset = max_spines + i
        _require(offset < lo_hosts - 1, f"Leaf {name}: the loopback pool is too small for id {i}.")
        asn = leaf_base + i
        _require(asn != spine_asn, f"Leaf {name} would get the spine AS {asn}. Change leaf_asn_base.")
        devices[name] = Device(name, "leaf", i, asn, str(lo_pool.network_address + offset))

    # Links: slot = (leaf id - 1) * max_spines + (spine id - 1). One /31 per slot.
    links: list[Link] = []
    for lname, li in l_entries:
        for sname, si in s_entries:
            slot = (li - 1) * max_spines + (si - 1)
            _require(2 * slot + 1 < link_pool.num_addresses, f"The link pool is too small for {lname}.")
            base = link_pool.network_address + 2 * slot
            links.append(
                Link(
                    spine=sname,
                    spine_port=f"ethernet-1/{li}",
                    spine_ip=str(base),
                    leaf=lname,
                    leaf_port=f"ethernet-1/{uplink + si - 1}",
                    leaf_ip=str(base + 1),
                    prefix=f"{base}/31",
                )
            )

    return Fabric(
        name=str(fab["name"]),
        devices=devices,
        links=links,
        spine_asn=spine_asn,
        loopback_pool=str(lo_pool),
        settings={"max_spines": max_spines, "leaf_uplink_port": uplink},
    )
