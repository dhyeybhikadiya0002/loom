import time

from fastapi.testclient import TestClient

from loom import cli
from loom.web.app import create_app

from .conftest import EXAMPLES


def wait_idle(c):
    for _ in range(100):
        s = c.get("/api/state").json()
        if not s["busy"]:
            return s
        time.sleep(0.05)
    raise AssertionError("still busy")


def test_dashboard_flow():
    app = create_app({"fabric.yaml": EXAMPLES / "fabric.yaml", "fabric-scale-out.yaml": EXAMPLES / "fabric-scale-out.yaml"}, "sim", poll=60)
    c = TestClient(app)
    assert "Loom" in c.get("/").text
    s = c.get("/api/state").json()
    assert s["target"] == "sim" and len(s["devices"]) == 6
    assert len(c.post("/api/plan").json()["changed"]) == 6

    c.post("/api/apply", json={"canary": True})
    s = wait_idle(c)
    assert s["last_result"]["status"] == "applied"
    assert s["verify"]["ok"] and all(l["state"] == "up" for l in s["links"])

    c.post("/api/fault", json={"kind": "hand-edit-asn"})
    s = c.get("/api/state").json()
    assert s["drift"]["changed"] == ["spine1"]
    assert any(l["state"] != "up" for l in s["links"])

    c.post("/api/fault", json={"kind": "reject-commit"})
    c.post("/api/apply", json={"canary": True})
    s = wait_idle(c)
    assert s["last_result"]["status"] == "applied"  # spine2 has no change, so its rejection never triggers
    assert s["drift"]["changed"] == []

    w = c.get("/api/whatif", params={"fail": "spine1,spine2"}).json()
    assert not w["safe"]

    c.post("/api/intent", json={"name": "fabric-scale-out.yaml"})
    assert sorted(c.post("/api/plan").json()["changed"]) == ["leaf5", "spine1", "spine2"]
    c.post("/api/apply", json={"canary": True})
    s = wait_idle(c)
    assert s["last_result"]["status"] == "rolled-back"  # spine2 still rejects its next commit
    assert "spine2" in s["last_result"]["message"]


def test_cli_offline_commands(capsys):
    assert cli.main(["config", str(EXAMPLES / "fabric.yaml"), "--device", "spine1", "--cli"]) == 0
    assert "autonomous-system 65100" in capsys.readouterr().out
    assert cli.main(["clab", str(EXAMPLES / "fabric.yaml")]) == 0
    out = capsys.readouterr().out
    assert "nokia_srlinux" in out and "spine1:e1-1" in out and "leaf1:e1-49" in out
    assert cli.main(["whatif", str(EXAMPLES / "fabric.yaml"), "--fail", "spine1"]) == 0
    assert cli.main(["whatif", str(EXAMPLES / "fabric.yaml"), "--fail", "spine1,spine2"]) == 1
