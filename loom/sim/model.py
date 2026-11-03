"""
A small SR Linux simulator, for tests and demos without real routers.

It is NOT SR Linux. It models only what Loom uses:
- running and candidate config, with all-or-nothing commits
- validation: leaf references (interfaces, groups, policies) must exist, addresses must be unique
- BGP sessions, worked out from the cabling and both sides' config
- route exchange (path vector, AS-path loop check, ECMP), so a bad config really breaks reachability
- faults: link down, out-of-band config changes, a device that rejects the next commit
"""
from __future__ import annotations

import copy
import ipaddress
import re
import threading
import time
from dataclasses import dataclass, field

from .. import tree


class SimError(Exception):
    """A JSON-RPC error, as the device would report it."""


FACTORY = {
    "interface": [
        {
            "name": "mgmt0",
            "admin-state": "enable",
            "subinterface": [{"index": 0, "admin-state": "enable", "ipv4": {"admin-state": "enable", "dhcp-client": {}}}],
        }
    ],
    "network-instance": [{"name": "mgmt", "type": "ip-vrf", "admin-state": "enable", "interface": [{"name": "mgmt0.0"}]}],
    "system": {"name": {"host-name": ""}},
}

PORT_RE = re.compile(r"^ethernet-1/([1-9]|[1-5][0-9]|6[0-4])$")
TOP_LEVEL = {"interface", "network-instance", "routing-policy", "system"}


@dataclass
class SimDevice:
    name: str
    running: dict
    commits: int = 0
    reject_next: str | None = None
    history: list = field(default_factory=list)

    def info(self) -> dict:
        return {"name": self.name, "commits": self.commits, "reject_next": self.reject_next}


def _subifs(cfg: dict) -> dict[str, dict]:
    """'ethernet-1/1.0' -> {'ip': '10.1.0.1', 'net': IPv4Network, 'admin': bool}"""
    out = {}
    for itf in cfg.get("interface", []):
        for sub in itf.get("subinterface", []):
            name = f"{itf['name']}.{sub.get('index', 0)}"
            up = itf.get("admin-state", "enable") == "enable" and sub.get("admin-state", "enable") == "enable"
            for a in (sub.get("ipv4") or {}).get("address", []):
                iface = ipaddress.ip_interface(a["ip-prefix"])
                out[name] = {"ip": str(iface.ip), "net": iface.network, "admin": up, "port": itf["name"]}
    return out


def validate(cfg: dict) -> None:
    """Raises SimError with an SR Linux style message if the candidate would not commit."""
    cfg = tree.normalise(cfg)
    for k in cfg:
        if k not in TOP_LEVEL:
            raise SimError(f"Path '/{k}' is not valid: unknown element")

    seen_ips: dict[str, str] = {}
    for itf in cfg.get("interface", []):
        n = itf.get("name", "")
        if n not in ("mgmt0", "system0") and not PORT_RE.match(n):
            raise SimError(f"Invalid value '{n}' for interface name")
        if itf.get("admin-state", "enable") not in ("enable", "disable"):
            raise SimError(f"Invalid value for /interface[name={n}]/admin-state")
        for sub in itf.get("subinterface", []):
            for a in (sub.get("ipv4") or {}).get("address", []):
                try:
                    iface = ipaddress.ip_interface(a["ip-prefix"])
                except ValueError:
                    raise SimError(f"Invalid IPv4 prefix '{a.get('ip-prefix')}' on {n}") from None
                ip = str(iface.ip)
                if n == "system0" and iface.network.prefixlen != 32:
                    raise SimError("system0 address must be a /32")
                if ip in seen_ips:
                    raise SimError(f"Duplicate IP address {ip} on {seen_ips[ip]} and {n}")
                seen_ips[ip] = n

    subifs = _subifs(cfg)
    policies = {p["name"] for p in (cfg.get("routing-policy") or {}).get("policy", [])}
    for p in (cfg.get("routing-policy") or {}).get("policy", []):
        results = [((p.get("default-action") or {}).get("policy-result"))]
        results += [((s.get("action") or {}).get("policy-result")) for s in p.get("statement", [])]
        for r in results:
            if r not in (None, "accept", "reject", "next-entry", "next-policy"):
                raise SimError(f"Invalid policy-result '{r}' in policy {p['name']}")

    for ni in cfg.get("network-instance", []):
        for i in ni.get("interface", []):
            if i["name"] not in subifs and not i["name"].startswith("mgmt0"):
                raise SimError(
                    f"Fatal validation error on /network-instance[name={ni['name']}]/interface[name={i['name']}]: "
                    f"subinterface {i['name']} does not exist"
                )
        bgp = (ni.get("protocols") or {}).get("bgp")
        if not bgp:
            continue
        try:
            asn = int(bgp.get("autonomous-system", 0))
        except ValueError:
            asn = 0
        if not 1 <= asn <= 4294967295:
            raise SimError("bgp autonomous-system is required and must be 1..4294967295")
        try:
            ipaddress.IPv4Address(bgp.get("router-id", ""))
        except ValueError:
            raise SimError("bgp router-id is required and must be an IPv4 address") from None
        groups = {g["group-name"]: g for g in bgp.get("group", [])}
        for g in groups.values():
            for pol in (g.get("export-policy") or []) + (g.get("import-policy") or []):
                if pol not in policies:
                    raise SimError(f"Fatal validation error: routing-policy policy '{pol}' does not exist")
        for nb in bgp.get("neighbor", []):
            if nb.get("peer-group") not in groups:
                raise SimError(
                    f"Fatal validation error on neighbor {nb.get('peer-address')}: peer-group '{nb.get('peer-group')}' does not exist"
                )
            try:
                ipaddress.IPv4Address(nb["peer-address"])
                int(nb.get("peer-as", 0))
            except (ValueError, KeyError):
                raise SimError(f"Invalid neighbor {nb.get('peer-address')}") from None


def _policy_accepts(cfg: dict, names: list[str], protocol: str) -> bool:
    pols = {p["name"]: p for p in (cfg.get("routing-policy") or {}).get("policy", [])}
    for n in names:
        p = pols.get(n)
        if not p:
            continue
        for s in p.get("statement", []):
            if (s.get("match") or {}).get("protocol") == protocol:
                return (s.get("action") or {}).get("policy-result") == "accept"
        return (p.get("default-action") or {}).get("policy-result") == "accept"
    return False  # eBGP without a policy: SR Linux rejects by default


class SimNetwork:
    """A set of simulated devices joined by cables."""

    def __init__(self, cabling: list[tuple[str, str, str, str]]):
        self.lock = threading.RLock()
        self.devices: dict[str, SimDevice] = {}
        self.cables = {(a, pa, b, pb) for a, pa, b, pb in cabling}
        self.down: set[tuple] = set()
        for a, _, b, _ in cabling:
            for n in (a, b):
                if n not in self.devices:
                    cfg = copy.deepcopy(FACTORY)
                    cfg["system"]["name"]["host-name"] = n
                    self.devices[n] = SimDevice(n, cfg)
        self._state_cache: tuple[int, dict] | None = None
        self._version = 0

    # ------------------------------------------------------------------ JSON-RPC

    def rpc(self, name: str, method: str, params: dict):
        with self.lock:
            dev = self.devices.get(name)
            if dev is None:
                raise SimError(f"unknown device {name}")
            if method == "get":
                return [self._get(dev, c) for c in params.get("commands", [])]
            if method in ("set", "validate"):
                cand = copy.deepcopy(dev.running)
                for c in params.get("commands", []):
                    action = c.get("action", "update")
                    if action not in ("update", "replace", "delete"):
                        raise SimError(f"unsupported action {action}")
                    path, value = c["path"], c.get("value")
                    if value is None and action != "delete" and ":" in path.rsplit("/", 1)[-1]:
                        path, _, value = path.rpartition(":")  # "/a/b:value" short form
                    try:
                        tree.set_path(cand, path, value, action)
                    except tree.PathError as e:
                        raise SimError(str(e)) from None
                validate(cand)
                if method == "validate":
                    return {}
                if dev.reject_next:
                    msg, dev.reject_next = dev.reject_next, None
                    raise SimError(msg)
                dev.running = cand
                dev.commits += 1
                dev.history.append({"t": time.time(), "commands": len(params.get("commands", []))})
                self._version += 1
                return {}
            if method == "cli":
                return [{"note": "cli is not simulated"} for _ in params.get("commands", [])]
            raise SimError(f"unknown method {method}")

    def _get(self, dev: SimDevice, cmd: dict):
        path, ds = cmd["path"], cmd.get("datastore", "running")
        if ds in ("running", "candidate"):
            node = tree.get(dev.running, path) if path != "/" else dev.running
            return _wrap(path, copy.deepcopy(node))
        if ds == "state":
            state = self.state()[dev.name]
            merged = copy.deepcopy(dev.running)
            tree.merge(merged, state)
            node = tree.get(merged, path) if path != "/" else merged
            return _wrap(path, node)
        raise SimError(f"unknown datastore {ds}")

    # ------------------------------------------------------------------ faults

    def link(self, device: str, port: str, up: bool) -> bool:
        with self.lock:
            for c in self.cables:
                if (c[0], c[1]) == (device, port) or (c[2], c[3]) == (device, port):
                    (self.down.discard if up else self.down.add)(c)
                    self._version += 1
                    return True
            return False

    def out_of_band(self, device: str, commands: list[dict]) -> None:
        """Someone changes the box by hand, outside Loom."""
        self.rpc(device, "set", {"commands": commands})

    # ------------------------------------------------------------------ BGP

    def _peer_of(self, dev: str, port: str):
        for a, pa, b, pb in self.cables:
            if (a, pa) == (dev, port):
                return b, pb, (a, pa, b, pb) not in self.down
            if (b, pb) == (dev, port):
                return a, pa, (a, pa, b, pb) not in self.down
        return None

    def state(self) -> dict[str, dict]:
        with self.lock:
            if self._state_cache and self._state_cache[0] == self._version:
                return self._state_cache[1]
            result = self._compute_state()
            self._state_cache = (self._version, result)
            return result

    def _compute_state(self) -> dict[str, dict]:
        cfgs = {n: tree.normalise(d.running) for n, d in self.devices.items()}
        subifs = {n: _subifs(c) for n, c in cfgs.items()}

        def bgp_of(n):
            for ni in cfgs[n].get("network-instance", []):
                if ni.get("name") == "default":
                    b = (ni.get("protocols") or {}).get("bgp")
                    if b and b.get("admin-state", "enable") == "enable":
                        return ni, b
            return None, None

        def ni_has(ni, subif):
            return any(i.get("name") == subif for i in (ni or {}).get("interface", []))

        # 1. Sessions.
        sessions: dict[tuple[str, str], dict] = {}
        for n in self.devices:
            ni, b = bgp_of(n)
            if not b:
                continue
            for nb in b.get("neighbor", []):
                peer_ip = nb["peer-address"]
                st = {"state": "active", "reason": "", "peer": None, "group": None}
                local = next((s for s, v in subifs[n].items() if ipaddress.ip_address(peer_ip) in v["net"] and v["ip"] != peer_ip), None)
                group = next((g for g in b.get("group", []) if g["group-name"] == nb.get("peer-group")), {})
                st["group"] = group
                if not local:
                    st["reason"] = "no local interface in the peer's subnet"
                elif not subifs[n][local]["admin"]:
                    st["reason"] = "local interface is disabled"
                elif not ni_has(ni, local):
                    st["reason"] = "interface not in network-instance default"
                else:
                    far = self._peer_of(n, subifs[n][local]["port"])
                    if not far:
                        st["reason"] = "port is not cabled"
                    elif not far[2]:
                        st["reason"] = "link is down"
                        st["state"] = "idle"
                    else:
                        r, rport, _ = far
                        rni, rb = bgp_of(r)
                        rsub = next((v for s, v in subifs[r].items() if v["port"] == rport), None)
                        if not rsub or rsub["ip"] != peer_ip:
                            st["reason"] = f"no device answers at {peer_ip}"
                        elif not rb:
                            st["reason"] = "peer has no BGP"
                        elif int(rb["autonomous-system"]) != int(nb["peer-as"]):
                            st["reason"] = f"peer AS is {rb['autonomous-system']}, expected {nb['peer-as']}"
                        else:
                            back = next((x for x in rb.get("neighbor", []) if x["peer-address"] == subifs[n][local]["ip"]), None)
                            if not back:
                                st["reason"] = "peer has no neighbor for us"
                            elif int(back["peer-as"]) != int(b["autonomous-system"]):
                                st["reason"] = "peer expects a different AS from us"
                            else:
                                st["state"] = "established"
                                st["peer"] = r
                                st["local_ip"] = subifs[n][local]["ip"]
                sessions[(n, peer_ip)] = st

        # 2. Routes: path vector over established sessions, until nothing changes.
        asn = {n: int(bgp_of(n)[1]["autonomous-system"]) for n in self.devices if bgp_of(n)[1]}
        rib: dict[str, dict[str, list]] = {n: {} for n in self.devices}  # prefix -> [(aspath, via)]
        for n in asn:
            lo = next((v for s, v in subifs[n].items() if s.startswith("system0")), None)
            if lo:
                rib[n][f"{lo['ip']}/32"] = [((), "local")]
        received: dict[tuple[str, str], int] = {}
        for _ in range(len(self.devices) + 2):
            changed = False
            new = {n: {p: list(v) for p, v in r.items()} for n, r in rib.items()}
            for (n, peer_ip), st in sessions.items():
                if st["state"] != "established":
                    continue
                r = st["peer"]
                rb = bgp_of(r)[1]
                # The peer's neighbor entry for us decides which export policy it applies.
                r_nb = next(x for x in rb.get("neighbor", []) if x["peer-address"] == st["local_ip"])
                rgrp = next((g for g in rb.get("group", []) if g["group-name"] == r_nb.get("peer-group")), {})
                count = 0
                for prefix, paths in rib[r].items():
                    best = min(paths, key=lambda x: len(x[0]))
                    proto = "local" if best[1] == "local" else "bgp"
                    if not _policy_accepts(cfgs[r], rgrp.get("export-policy") or [], proto):
                        continue
                    aspath = (asn[r],) + best[0]
                    if asn[n] in aspath:
                        continue  # loop prevention
                    if not _policy_accepts(cfgs[n], st["group"].get("import-policy") or [], "bgp"):
                        continue
                    count += 1
                    entry = (aspath, peer_ip)
                    cur = new[n].setdefault(prefix, [])
                    if entry not in cur:
                        cur.append(entry)
                        changed = True
                received[(n, peer_ip)] = count
            rib = new
            if not changed:
                break

        # 3. Shape it like SR Linux state.
        out: dict[str, dict] = {}
        for n in self.devices:
            ni, b = bgp_of(n)
            nbs = []
            for nb in (b or {}).get("neighbor", []):
                st = sessions.get((n, nb["peer-address"]), {"state": "idle", "reason": "bgp disabled"})
                active = 0
                for paths in rib[n].values():
                    shortest = min(len(p[0]) for p in paths)
                    if any(len(p[0]) == shortest and p[1] == nb["peer-address"] for p in paths):
                        active += 1
                nbs.append(
                    {
                        "peer-address": nb["peer-address"],
                        "session-state": st["state"],
                        "last-event": "established" if st["state"] == "established" else "stop",
                        "loom-sim-reason": st.get("reason", ""),
                        "afi-safi": [
                            {
                                "afi-safi-name": "ipv4-unicast",
                                "received-routes": received.get((n, nb["peer-address"]), 0),
                                "active-routes": active if st["state"] == "established" else 0,
                            }
                        ],
                    }
                )
            routes = []
            for prefix, paths in sorted(rib[n].items()):
                shortest = min(len(p[0]) for p in paths)
                best = [p for p in paths if len(p[0]) == shortest]
                routes.append(
                    {
                        "ipv4-prefix": prefix,
                        "route-type": "local" if best[0][1] == "local" else "bgp",
                        "active": True,
                        "loom-sim-ecmp": len(best),
                    }
                )
            interfaces = []
            for itf in cfgs[n].get("interface", []):
                port = itf["name"]
                far = self._peer_of(n, port)
                up = itf.get("admin-state", "enable") == "enable" and (
                    port in ("mgmt0", "system0") or bool(far and far[2])
                )
                interfaces.append({"name": port, "oper-state": "up" if up else "down"})
            state: dict = {"interface": interfaces}
            if ni is not None:
                state["network-instance"] = [
                    {
                        "name": "default",
                        "protocols": {"bgp": {"neighbor": nbs}},
                        "route-table": {"ipv4-unicast": {"route": routes}},
                    }
                ]
            out[n] = state
        return out


def _wrap(path: str, node):
    """Shape a get result like SR Linux: list paths come back under a module-prefixed key."""
    if node is None:
        return {}
    last = tree.parse_path(path)[-1] if path != "/" else ("", {})
    name, keys = last
    if not keys and isinstance(node, list):
        module = {"interface": "srl_nokia-interfaces", "network-instance": "srl_nokia-network-instance"}.get(name, "srl_nokia")
        return {f"{module}:{name}": node}
    return node
