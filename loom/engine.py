"""
The deploy engine: plan, validate, canary, apply, verify, roll back. Plus drift detection.

A change is all or nothing across the fabric:
1. Snapshot the managed config on every device in the plan.
2. Validate the change on every device. One failure stops everything. Nothing is changed.
3. Canary: apply one leaf first. Its sessions that were up must stay up.
4. Apply the rest. If any device fails to commit, every device goes back to its snapshot.
5. Verify the whole fabric: sessions and routes. If it fails, roll back (unless told not to).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from . import compile as comp
from . import tree
from .intent import Fabric
from .srl import Client, DeviceError

NI = "/network-instance[name=default]"
NEIGHBORS = NI + "/protocols/bgp/neighbor"
ROUTES = NI + "/route-table/ipv4-unicast/route"


@dataclass
class DevicePlan:
    device: str
    commands: list[dict]
    diffs: list[dict]

    @property
    def empty(self) -> bool:
        return not self.commands


@dataclass
class Plan:
    devices: dict[str, DevicePlan]
    errors: dict[str, str] = field(default_factory=dict)  # devices we could not read

    @property
    def changes(self) -> dict[str, DevicePlan]:
        return {n: p for n, p in self.devices.items() if not p.empty}


@dataclass
class VerifyReport:
    ok: bool
    sessions_up: int
    sessions_expected: int
    problems: list[str]
    sessions: list[dict]
    routes: dict[str, int]


@dataclass
class ApplyResult:
    status: str  # "applied", "no-change", "aborted", "rolled-back", "failed"
    message: str
    log: list[dict]
    verify: VerifyReport | None = None


class Engine:
    def __init__(self, fabric: Fabric, clients: dict[str, Client], log: Callable[[str, str], None] | None = None):
        self.fabric = fabric
        self.clients = clients
        self.intended = comp.compile_fabric(fabric)
        self._log_cb = log

    # ------------------------------------------------------------------ reading

    def _managed_running(self, name: str, raw: bool = False) -> dict[str, object]:
        """
        Current value of every managed path on a device, plus interfaces Loom tagged earlier.
        raw=True keeps the device's own encoding, for snapshots that must restore exactly.
        """
        c = self.clients[name]
        out: dict[str, object] = {}
        interfaces = c.get("/interface", raw=raw) or []
        by_name = {str(i.get("name")): i for i in interfaces if isinstance(i, dict)}
        for path in self.intended[name].subtrees:
            n, keys = tree.parse_path(path)[-1]
            if n == "interface":
                out[path] = by_name.get(keys["name"])
            else:
                out[path] = c.get(path, raw=raw)
        for iname, itf in by_name.items():
            p = f"/interface[name={iname}]"
            if p not in out and str(itf.get("description", "")).startswith(comp.TAG):
                out[p] = itf  # was managed by Loom, now not in the intent: remove it
        return out

    def plan(self) -> Plan:
        devices, errors = {}, {}
        for name, cfg in self.intended.items():
            try:
                running = self._managed_running(name)
            except DeviceError as e:
                errors[name] = e.message
                continue
            commands, diffs = [], []
            for path, value in running.items():
                want = cfg.subtrees.get(path)
                if want is None:
                    commands.append({"action": "delete", "path": path})
                    diffs.append({"path": path, "op": "unexpected", "intended": None, "actual": value})
                    continue
                d = tree.diff(want, value, path)
                if d:
                    commands.append({"action": "replace", "path": path, "value": want})
                    diffs += d
            devices[name] = DevicePlan(name, commands, diffs)
        return Plan(devices, errors)

    def drift(self) -> Plan:
        """Same as a plan: any difference between the intent and the devices is drift."""
        return self.plan()

    # ------------------------------------------------------------------ verification

    def sessions(self) -> list[dict]:
        out = []
        for name in sorted(self.clients):
            try:
                nbs = self.clients[name].get(NEIGHBORS, "state") or []
            except DeviceError as e:
                out.append({"device": name, "error": e.message})
                continue
            for nb in nbs:
                afi = next(iter(nb.get("afi-safi") or []), {})
                out.append(
                    {
                        "device": name,
                        "peer": nb.get("peer-address"),
                        "state": nb.get("session-state"),
                        "received": int(afi.get("received-routes") or 0),
                        "reason": nb.get("loom-sim-reason", ""),
                    }
                )
        return out

    def verify(self) -> VerifyReport:
        expected = comp.expected_sessions(self.fabric)
        actual = {(s["device"], s.get("peer")): s for s in self.sessions()}
        problems, up = [], 0
        for e in expected:
            s = actual.get((e.device, e.peer_address))
            if s and s.get("state") == "established":
                up += 1
            else:
                why = f" ({s['reason']})" if s and s.get("reason") else ""
                state = s.get("state") if s else "not configured"
                problems.append(f"{e.device} -> {e.peer_device} ({e.peer_address}): {state}{why}")

        # Every leaf must reach every loopback. A spine must reach every leaf loopback.
        loops = {d.name: f"{d.loopback}/32" for d in self.fabric.devices.values()}
        leaf_loops = {loops[d.name] for d in self.fabric.leaves}
        routes: dict[str, int] = {}
        for d in self.fabric.devices.values():
            try:
                table = self.clients[d.name].get(ROUTES, "state") or []
            except DeviceError as e:
                problems.append(f"{d.name}: cannot read routes: {e.message}")
                continue
            have = {r.get("ipv4-prefix") for r in table if str(r.get("active", "true")) == "true"}
            need = set(loops.values()) if d.role == "leaf" else leaf_loops | {loops[d.name]}
            routes[d.name] = len(have & need)
            missing = sorted(need - have)
            if missing:
                problems.append(f"{d.name}: no route to {', '.join(missing[:4])}{' ...' if len(missing) > 4 else ''}")
        return VerifyReport(not problems, up, len(expected), problems, sorted(actual.values(), key=lambda s: (s["device"], s.get("peer") or "")), routes)

    def wait_verified(self, timeout: float, poll: float = 0.5) -> VerifyReport:
        end = time.time() + timeout
        while True:
            rep = self.verify()
            if rep.ok or time.time() >= end:
                return rep
            time.sleep(poll)

    # ------------------------------------------------------------------ applying

    def apply(self, plan: Plan | None = None, canary: bool = True, verify_timeout: float = 15.0,
              rollback_on_verify_fail: bool = True) -> ApplyResult:
        log: list[dict] = []

        def note(level: str, msg: str):
            log.append({"t": time.time(), "level": level, "msg": msg})
            if self._log_cb:
                self._log_cb(level, msg)

        plan = plan or self.plan()
        if plan.errors:
            msg = "Cannot read " + ", ".join(f"{d} ({e})" for d, e in plan.errors.items()) + ". Nothing changed."
            note("error", msg)
            return ApplyResult("aborted", msg, log)
        changes = plan.changes
        if not changes:
            note("info", "Devices already match the intent. Nothing to do.")
            return ApplyResult("no-change", "Nothing to do.", log, self.verify())
        note("info", f"Plan touches {len(changes)} device(s): {', '.join(changes)}.")

        # 1. Snapshot.
        snapshots = {n: self._managed_running(n, raw=True) for n in changes}
        for n, p in changes.items():
            for c in p.commands:
                snapshots[n].setdefault(c["path"], None)
        before = {(s["device"], s.get("peer")) for s in self.sessions() if s.get("state") == "established"}
        note("info", f"Snapshot taken. {len(before)} BGP sessions are up now.")

        # 2. Validate everywhere first.
        for n, p in changes.items():
            try:
                self.clients[n].validate(p.commands)
            except DeviceError as e:
                note("error", f"Validation failed on {n}: {e.message}")
                return ApplyResult("aborted", f"Validation failed on {n}. Nothing was changed on any device.", log)
        note("ok", f"Validated on all {len(changes)} device(s).")

        # 3. Order: one canary leaf, then spines, then the other leaves.
        role = {d.name: d.role for d in self.fabric.devices.values()}
        order = sorted(changes, key=lambda n: (role.get(n) != "leaf", n))
        first = order[0] if canary and role.get(order[0]) == "leaf" else None
        rest = sorted([n for n in order if n != first], key=lambda n: (role.get(n) != "spine", n))
        applied: list[str] = []

        def rollback(reason: str) -> ApplyResult:
            note("warn", f"Rolling back {len(applied)} device(s): {reason}")
            failed = []
            for n in reversed(applied):
                cmds = [
                    {"action": "delete", "path": p} if v is None else {"action": "replace", "path": p, "value": v}
                    for p, v in snapshots[n].items()
                ]
                try:
                    self.clients[n].set(cmds)
                    note("ok", f"{n} restored.")
                except DeviceError as e:
                    failed.append(n)
                    note("error", f"{n} could not be restored: {e.message}")
            if failed:
                return ApplyResult("failed", f"{reason} Rollback FAILED on {', '.join(failed)}. Check them by hand.", log)
            return ApplyResult("rolled-back", f"{reason} All devices are back to their earlier config.", log)

        def push(n: str) -> bool:
            try:
                self.clients[n].set(changes[n].commands)
                applied.append(n)
                note("ok", f"{n}: committed {len(changes[n].commands)} change(s).")
                return True
            except DeviceError as e:
                note("error", f"{n}: commit failed: {e.message}")
                return False

        if first:
            if not push(first):
                return ApplyResult("aborted", f"Canary {first} failed to commit. Nothing else was changed.", log)
            time.sleep(0.2)
            now_up = {(s["device"], s.get("peer")) for s in self.sessions() if s.get("state") == "established"}
            lost = sorted(before - now_up)
            if lost:
                return rollback(f"Canary {first} broke {len(lost)} session(s) that were up before.")
            note("ok", f"Canary {first} is healthy: no session that was up went down.")

        for n in rest:
            if not push(n):
                return rollback(f"{n} failed to commit.")

        # 4. Verify the fabric.
        note("info", "Verifying BGP sessions and routes ...")
        rep = self.wait_verified(verify_timeout)
        if rep.ok:
            note("ok", f"Verified: {rep.sessions_up}/{rep.sessions_expected} sessions up, all loopbacks reachable.")
            return ApplyResult("applied", f"Applied to {len(applied)} device(s) and verified.", log, rep)
        for p in rep.problems[:6]:
            note("error", p)
        if rollback_on_verify_fail:
            res = rollback(f"Verification failed ({len(rep.problems)} problem(s)).")
            res.verify = rep
            return res
        return ApplyResult("failed", "Applied, but verification failed. Left in place as asked.", log, rep)
