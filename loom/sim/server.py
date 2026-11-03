"""
HTTP front end for the simulator.

Each device answers JSON-RPC at /sim/<name>/jsonrpc, the same body format as SR Linux's /jsonrpc.
Fault injection lives under /sim/_faults. Real devices have no such thing.
"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

from ..intent import Fabric
from .model import SimError, SimNetwork


def cabling_for(fabric: Fabric) -> list[tuple[str, str, str, str]]:
    """The physical cables. In a real lab this is the containerlab topology file."""
    return [(l.spine, l.spine_port, l.leaf, l.leaf_port) for l in fabric.links]


def router(net: SimNetwork) -> APIRouter:
    r = APIRouter()

    @r.post("/sim/{name}/jsonrpc")
    async def jsonrpc(name: str, request: Request):
        body = await request.json()
        rid = body.get("id", 0)
        try:
            result = net.rpc(name, body.get("method", ""), body.get("params") or {})
            return {"jsonrpc": "2.0", "id": rid, "result": result}
        except SimError as e:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -1, "message": str(e)}}

    @r.get("/sim/_faults")
    def faults():
        with net.lock:
            return {
                "devices": [d.info() for d in net.devices.values()],
                "links_down": [{"a": a, "a_port": pa, "b": b, "b_port": pb} for a, pa, b, pb in sorted(net.down)],
            }

    @r.post("/sim/_faults/link")
    def link(device: str = Body(...), port: str = Body(...), up: bool = Body(...)):
        if not net.link(device, port, up):
            raise HTTPException(404, "no such cable")
        return {"ok": True}

    @r.post("/sim/_faults/reject-next")
    def reject_next(device: str = Body(...), message: str = Body("Commit failed: simulated device error")):
        if device not in net.devices:
            raise HTTPException(404, "no such device")
        with net.lock:
            net.devices[device].reject_next = message
        return {"ok": True}

    @r.post("/sim/_faults/out-of-band")
    def oob(device: str = Body(...), commands: list = Body(...)):
        try:
            net.out_of_band(device, commands)
        except SimError as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True}

    @r.post("/sim/_faults/clear")
    def clear():
        with net.lock:
            net.down.clear()
            for d in net.devices.values():
                d.reject_next = None
            net._version += 1
        return {"ok": True}

    return r
