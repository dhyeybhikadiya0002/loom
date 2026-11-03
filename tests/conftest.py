import copy
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from loom import intent
from loom.engine import Engine
from loom.sim.model import SimNetwork
from loom.sim.server import cabling_for, router
from loom.srl import Client, Target

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def fabric():
    return intent.load(EXAMPLES / "fabric.yaml")


@pytest.fixture
def scale_out():
    return intent.load(EXAMPLES / "fabric-scale-out.yaml")


class Lab:
    """Simulated routers cabled for the scale-out fabric, reached over HTTP JSON-RPC."""

    def __init__(self, cabled_for):
        self.net = SimNetwork(cabling_for(cabled_for))
        app = FastAPI()
        app.include_router(router(self.net))
        self.http = TestClient(app)

    def engine(self, fabric, logs=None):
        clients = {n: Client(Target(n, f"http://testserver/sim/{n}"), http=self.http) for n in fabric.devices}
        return Engine(fabric, clients, log=(lambda l, m: logs.append((l, m))) if logs is not None else None)

    def configs(self):
        return {n: copy.deepcopy(d.running) for n, d in self.net.devices.items()}


@pytest.fixture
def lab(scale_out):
    return Lab(scale_out)
