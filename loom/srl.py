"""
Client for the SR Linux JSON-RPC interface.

Real device: POST http://<mgmt-address>/jsonrpc with basic auth (containerlab default: admin / NokiaSrl1!).
Simulator:   POST http://127.0.0.1:<port>/sim/<name>/jsonrpc
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

import httpx

from . import tree


class DeviceError(Exception):
    def __init__(self, device: str, message: str):
        super().__init__(f"{device}: {message}")
        self.device = device
        self.message = message


@dataclass
class Target:
    name: str
    url: str  # base URL; /jsonrpc is appended
    username: str = "admin"
    password: str = "NokiaSrl1!"


_ids = itertools.count(1)


class Client:
    def __init__(self, target: Target, http: httpx.Client | None = None, timeout: float = 10.0):
        self.t = target
        self.http = http or httpx.Client(timeout=timeout, verify=False)

    def call(self, method: str, params: dict):
        body = {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params}
        try:
            r = self.http.post(self.t.url.rstrip("/") + "/jsonrpc", json=body, auth=(self.t.username, self.t.password))
        except httpx.HTTPError as e:
            raise DeviceError(self.t.name, f"cannot reach device: {e}") from None
        if r.status_code != 200:
            raise DeviceError(self.t.name, f"HTTP {r.status_code}")
        data = r.json()
        if "error" in data:
            raise DeviceError(self.t.name, data["error"].get("message", str(data["error"])))
        return data.get("result")

    def get(self, path: str, datastore: str = "running", raw: bool = False):
        """
        Returns the node at path, or None. A list path comes back unwrapped: [...].
        Normalised by default (no module prefixes, scalars as strings), which is right for comparing.
        raw=True keeps the device's own values, which is right for restoring a snapshot exactly.
        """
        res = self.call("get", {"commands": [{"path": path, "datastore": datastore}]})
        node = res[0] if res else {}
        name, keys = tree.parse_path(path)[-1]
        if not keys and isinstance(node, dict) and len(node) == 1 and next(iter(node)).split(":")[-1] == name:
            node = next(iter(node.values()))  # {"srl_nokia-interfaces:interface": [...]} -> [...]
        if not raw:
            node = tree.normalise(node)
        return node if node != {} else None

    def set(self, commands: list[dict]):
        return self.call("set", {"commands": commands})

    def validate(self, commands: list[dict]):
        return self.call("validate", {"commands": commands, "datastore": "candidate"})
