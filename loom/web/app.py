"""
The Loom dashboard.

Simulator mode: the app also hosts the simulated routers, and Loom talks to them over JSON-RPC.
Lab mode: Loom talks to real SR Linux devices (for example a containerlab lab) instead.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from .. import analysis
from .. import compile as comp
from .. import intent as intent_mod
from ..engine import Engine
from ..sim.model import SimNetwork
from ..sim.server import cabling_for, router
from ..srl import Client, Target

HERE = Path(__file__).parent


def _change_cli(name: str, p) -> str:
    """Only what this plan changes, as SR Linux CLI."""
    if not p.commands:
        return ""
    lines = [f"delete / {comp.cli_path(c['path'])}" for c in p.commands if c["action"] == "delete"]
    replaced = {c["path"]: c["value"] for c in p.commands if c["action"] == "replace"}
    lines += [f"delete / {comp.cli_path(path)}" for path in replaced]  # replace = delete, then set
    out = "\n".join(lines) + ("\n" if lines else "")
    return out + (comp.to_cli(comp.DeviceConfig(name, replaced)) if replaced else "")


def _jsonable_plan(plan, engine: Engine) -> dict:
    return {
        "errors": plan.errors,
        "devices": {
            n: {
                "commands": len(p.commands),
                "diffs": [{"path": d["path"], "op": d["op"]} for d in p.diffs[:40]],
                "more": max(0, len(p.diffs) - 40),
                "cli": _change_cli(n, p),
            }
            for n, p in plan.devices.items()
        },
        "changed": sorted(plan.changes),
    }


class Loom:
    def __init__(self, intents: dict[str, Path], target: str, url_template: str | None):
        self.intents = intents
        self.target = target
        self.lock = threading.RLock()
        self.events: list[dict] = []
        self.busy = False
        self.last_result: dict | None = None
        self.drift: dict | None = None
        self.verify: dict | None = None
        self.sim: SimNetwork | None = None
        self.sim_http: TestClient | None = None
        self.url_template = url_template
        if target == "sim":
            # The simulated lab is cabled for the largest intent, like a rack with spare leaves.
            biggest = max((intent_mod.load(p) for p in intents.values()), key=lambda f: len(f.links))
            self.sim = SimNetwork(cabling_for(biggest))
            sim_app = FastAPI()
            sim_app.include_router(router(self.sim))
            self.sim_http = TestClient(sim_app)
        self.load(next(iter(intents)))

    def log(self, level: str, msg: str):
        with self.lock:
            self.events.append({"t": time.time(), "level": level, "msg": msg})
            del self.events[:-200]

    def load(self, name: str):
        if name not in self.intents:
            raise HTTPException(404, "unknown intent")
        fabric = intent_mod.load(self.intents[name])
        if self.target == "sim":
            clients = {n: Client(Target(n, f"http://sim/sim/{n}"), http=self.sim_http) for n in fabric.devices}
        else:
            tpl = self.url_template or f"http://clab-{fabric.name}-{{name}}"
            http = httpx.Client(timeout=10, verify=False)
            clients = {n: Client(Target(n, tpl.format(name=n)), http=http) for n in fabric.devices}
        with self.lock:
            self.intent_name = name
            self.fabric = fabric
            self.engine = Engine(fabric, clients, log=self.log)
        self.log("info", f"Loaded intent {name}: {len(fabric.spines)} spines, {len(fabric.leaves)} leaves.")
        self.refresh()

    def refresh(self, force: bool = False):
        """Re-reads drift and health. Runs in the background poller and after each action."""
        if self.busy and not force:
            return
        eng = self.engine
        try:
            plan = eng.drift()
            rep = eng.verify()
        except Exception as e:  # a device we cannot reach must not kill the poller
            self.log("error", f"Refresh failed: {e}")
            return
        with self.lock:
            if eng is not self.engine:
                return
            self.drift = _jsonable_plan(plan, eng)
            self.verify = {
                "ok": rep.ok,
                "up": rep.sessions_up,
                "expected": rep.sessions_expected,
                "problems": rep.problems,
                "sessions": rep.sessions,
                "routes": rep.routes,
            }

    def state(self) -> dict:
        with self.lock:
            f = self.fabric
            sess = {(s["device"], s.get("peer")): s for s in (self.verify or {}).get("sessions", [])}
            links = []
            down = set()
            if self.sim:
                down = {(a, pa) for a, pa, _, _ in self.sim.down}
            for l in f.links:
                a = sess.get((l.spine, l.leaf_ip), {}).get("state")
                b = sess.get((l.leaf, l.spine_ip), {}).get("state")
                links.append({
                    "key": l.key, "spine": l.spine, "leaf": l.leaf, "spine_port": l.spine_port, "leaf_port": l.leaf_port,
                    "prefix": l.prefix, "state": "up" if a == b == "established" else ("half" if "established" in (a, b) else "down"),
                    "cable_down": (l.spine, l.spine_port) in down,
                })
            drifted = set((self.drift or {}).get("changed", []))
            return {
                "target": self.target,
                "intent": self.intent_name,
                "intents": list(self.intents),
                "busy": self.busy,
                "fabric": f.name,
                "devices": [
                    {"name": d.name, "role": d.role, "asn": d.asn, "loopback": d.loopback, "drift": d.name in drifted,
                     "unreachable": d.name in (self.drift or {}).get("errors", {})}
                    for d in sorted(f.devices.values(), key=lambda d: (d.role, d.id))
                ],
                "links": links,
                "drift": self.drift,
                "verify": self.verify,
                "spof": analysis.single_points_of_failure(f),
                "last_result": self.last_result,
                "events": self.events[-60:],
                "sim": self.sim_http.get("/sim/_faults").json() if self.sim_http else None,
            }

    def apply(self, canary: bool):
        with self.lock:
            if self.busy:
                raise HTTPException(409, "a change is already running")
            self.busy = True
        def run():
            try:
                res = self.engine.apply(canary=canary)
                with self.lock:
                    self.last_result = {"status": res.status, "message": res.message, "t": time.time()}
                self.log({"applied": "ok", "no-change": "info"}.get(res.status, "error"), res.message)
            finally:
                self.refresh(force=True)  # fresh health before the dashboard sees "idle"
                self.busy = False
        threading.Thread(target=run, daemon=True).start()


# Faults the dashboard offers. Each is something that happens in real networks.
FAULTS = {
    "hand-edit-neighbor": ("leaf3", "Someone deleted a BGP neighbor on leaf3 by hand"),
    "hand-edit-asn": ("spine1", "Someone mistyped a peer AS on spine1"),
    "cut-cable": ("spine1", "Cable spine1 to leaf2 is cut"),
    "reject-commit": ("spine2", "spine2 will refuse its next commit"),
}


def create_app(intents: dict[str, Path], target: str = "sim", url_template: str | None = None, poll: float = 2.0) -> FastAPI:
    loom = Loom(intents, target, url_template)
    app = FastAPI(title="Loom")
    app.state.loom = loom
    if loom.sim:
        app.include_router(router(loom.sim))  # also reachable over HTTP, for curl and other tools

    def poller():
        while True:
            time.sleep(poll)
            loom.refresh()

    threading.Thread(target=poller, daemon=True).start()

    @app.get("/", response_class=HTMLResponse)
    def index():
        return (HERE / "index.html").read_text()

    @app.get("/api/state")
    def state():
        return loom.state()

    @app.post("/api/intent")
    def set_intent(name: str = Body(..., embed=True)):
        loom.load(name)
        return {"ok": True}

    @app.post("/api/plan")
    def plan():
        return _jsonable_plan(loom.engine.plan(), loom.engine)

    @app.post("/api/apply")
    def apply(canary: bool = Body(True, embed=True)):
        loom.apply(canary)
        return {"ok": True}

    @app.get("/api/whatif")
    def whatif(fail: str = ""):
        failed = [x for x in fail.split(",") if x]
        imp = analysis.impact(loom.fabric, failed)
        return {"summary": imp.summary(), "safe": imp.safe, "min_paths": imp.min_paths, "per_leaf": imp.per_leaf,
                "pairs_degraded": imp.pairs_degraded, "pairs_lost": imp.pairs_lost, "pairs": imp.pairs}

    @app.post("/api/fault")
    def fault(kind: str = Body(..., embed=True)):
        if not loom.sim_http:
            raise HTTPException(400, "fault injection only works with the simulator")
        f = loom.fabric
        h = loom.sim_http
        if kind == "clear":
            h.post("/sim/_faults/clear")
            loom.log("info", "Faults cleared: cables reconnected.")
        elif kind == "hand-edit-neighbor":
            l = next(l for l in f.links if l.leaf == "leaf3" and l.spine == "spine2")
            h.post("/sim/_faults/out-of-band", json={"device": "leaf3", "commands": [
                {"action": "delete", "path": f"/network-instance[name=default]/protocols/bgp/neighbor[peer-address={l.spine_ip}]"}]})
        elif kind == "hand-edit-asn":
            l = next(l for l in f.links if l.spine == "spine1" and l.leaf == "leaf4")
            h.post("/sim/_faults/out-of-band", json={"device": "spine1", "commands": [
                {"action": "update", "path": f"/network-instance[name=default]/protocols/bgp/neighbor[peer-address={l.leaf_ip}]",
                 "value": {"peer-as": f.devices["leaf4"].asn + 10}}]})
        elif kind == "cut-cable":
            l = next(l for l in f.links if l.spine == "spine1" and l.leaf == "leaf2")
            h.post("/sim/_faults/link", json={"device": "spine1", "port": l.spine_port, "up": False})
        elif kind == "reject-commit":
            h.post("/sim/_faults/reject-next", json={"device": "spine2", "message": "Commit failed: configuration database is locked (simulated)"})
        else:
            raise HTTPException(404, "unknown fault")
        if kind in FAULTS:
            loom.log("warn", "Fault injected: " + FAULTS[kind][1] + ".")
        loom.refresh()
        return {"ok": True}

    return app
