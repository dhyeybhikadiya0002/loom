"""
Loom command line.

  loom demo                          simulated fabric + dashboard on http://127.0.0.1:8100
  loom config  examples/fabric.yaml --device leaf1 [--cli]
  loom clab    examples/fabric.yaml > dc1.clab.yml
  loom whatif  examples/fabric.yaml --fail spine1
  loom plan    examples/fabric.yaml [--url http://clab-dc1-{name}]
  loom apply   examples/fabric.yaml [--url ...] [--no-canary]
  loom verify  examples/fabric.yaml [--url ...]
  loom drift   examples/fabric.yaml [--url ...]
  loom serve   examples/fabric.yaml [--url ...]   dashboard for a real lab
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

from . import analysis, clab
from . import compile as comp
from . import intent as intent_mod
from .engine import Engine
from .srl import Client, Target

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _engine(fabric, url: str | None, user: str, password: str) -> Engine:
    tpl = url or clab.url_template(fabric)
    http = httpx.Client(timeout=10, verify=False)
    clients = {n: Client(Target(n, tpl.format(name=n), user, password), http=http) for n in fabric.devices}
    return Engine(fabric, clients, log=lambda lvl, msg: print(f"[{lvl:5}] {msg}"))


def _print_plan(plan) -> None:
    for d, e in plan.errors.items():
        print(f"{d}: cannot read: {e}")
    if not plan.changes:
        print("No changes: every device matches the intent.")
    for name, p in plan.changes.items():
        print(f"\n{name}: {len(p.commands)} command(s)")
        for d in p.diffs:
            print(f"  {d['op']:10} {d['path']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="loom", description="Intent-based automation for SR Linux leaf-spine fabrics.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="simulated routers and the dashboard")
    d.add_argument("--port", type=int, default=8100)
    d.add_argument("--host", default="127.0.0.1")

    for name in ("config", "clab", "whatif", "plan", "apply", "verify", "drift", "serve"):
        p = sub.add_parser(name)
        p.add_argument("intent")
        if name in ("plan", "apply", "verify", "drift", "serve"):
            p.add_argument("--url", help="device URL template, e.g. http://clab-dc1-{name} (default)")
            p.add_argument("--user", default="admin")
            p.add_argument("--password", default="NokiaSrl1!")
        if name == "config":
            p.add_argument("--device", required=True)
            p.add_argument("--cli", action="store_true", help="print SR Linux CLI instead of JSON")
        if name == "whatif":
            p.add_argument("--fail", default="", help="comma-separated devices or link keys")
        if name == "apply":
            p.add_argument("--no-canary", action="store_true")
            p.add_argument("--keep-on-failure", action="store_true", help="do not roll back if verification fails")
        if name == "serve":
            p.add_argument("--port", type=int, default=8100)
            p.add_argument("--host", default="127.0.0.1")

    a = ap.parse_args(argv)

    if a.cmd == "demo":
        import uvicorn

        from .web.app import create_app

        intents = {p.name: p for p in sorted(EXAMPLES.glob("*.yaml"))}
        intents = dict(sorted(intents.items(), key=lambda kv: kv[0] != "fabric.yaml"))
        print(f"Loom demo: http://{a.host}:{a.port}/  (simulated SR Linux routers)")
        uvicorn.run(create_app(intents, "sim"), host=a.host, port=a.port, log_level="warning")
        return 0

    try:
        fabric = intent_mod.load(a.intent)
    except (intent_mod.IntentError, OSError) as e:
        print(f"intent error: {e}", file=sys.stderr)
        return 2

    if a.cmd == "config":
        cfg = comp.compile_fabric(fabric).get(a.device)
        if not cfg:
            print(f"no device {a.device}", file=sys.stderr)
            return 2
        print(comp.to_cli(cfg) if a.cli else json.dumps(cfg.subtrees, indent=2))
        return 0
    if a.cmd == "clab":
        print(clab.topology(fabric), end="")
        return 0
    if a.cmd == "whatif":
        failed = [x for x in a.fail.split(",") if x]
        imp = analysis.impact(fabric, failed)
        print(imp.summary())
        spof = analysis.single_points_of_failure(fabric)
        print("Single points of failure: " + (", ".join(spof) if spof else "none"))
        return 0 if imp.safe else 1
    if a.cmd == "serve":
        import uvicorn

        from .web.app import create_app

        uvicorn.run(create_app({Path(a.intent).name: Path(a.intent)}, "lab", a.url), host=a.host, port=a.port, log_level="warning")
        return 0

    eng = _engine(fabric, a.url, a.user, a.password)
    if a.cmd in ("plan", "drift"):
        plan = eng.plan()
        _print_plan(plan)
        return 1 if plan.changes or plan.errors else 0
    if a.cmd == "verify":
        rep = eng.verify()
        print(f"{rep.sessions_up}/{rep.sessions_expected} sessions up")
        for p in rep.problems:
            print("  " + p)
        return 0 if rep.ok else 1
    if a.cmd == "apply":
        res = eng.apply(canary=not a.no_canary, rollback_on_verify_fail=not a.keep_on_failure)
        print(f"\n{res.status}: {res.message}")
        return 0 if res.status in ("applied", "no-change") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
