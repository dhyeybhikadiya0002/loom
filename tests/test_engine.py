"""End-to-end: the engine drives the simulated routers over JSON-RPC."""
from loom import analysis


def test_greenfield_deploy_is_verified_and_idempotent(lab, fabric):
    eng = lab.engine(fabric)
    res = eng.apply()
    assert res.status == "applied", res.message
    assert res.verify.ok
    assert res.verify.sessions_up == 2 * len(fabric.links) == 16
    assert not eng.plan().changes  # a second run has nothing to do
    assert eng.apply().status == "no-change"


def test_leaf_to_leaf_uses_both_spines(lab, fabric):
    lab.engine(fabric).apply()
    routes = lab.net.state()["leaf1"]["network-instance"][0]["route-table"]["ipv4-unicast"]["route"]
    leaf4 = next(r for r in routes if r["ipv4-prefix"] == f"{fabric.devices['leaf4'].loopback}/32")
    assert leaf4["loom-sim-ecmp"] == 2
    spine1 = {r["ipv4-prefix"] for r in lab.net.state()["spine1"]["network-instance"][0]["route-table"]["ipv4-unicast"]["route"]}
    assert f"{fabric.devices['spine2'].loopback}/32" not in spine1  # AS-path loop prevention: spines share an AS


def test_drift_is_detected_and_only_that_device_is_repaired(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    peer = next(l.spine_ip for l in fabric.links if l.leaf == "leaf3" and l.spine == "spine2")
    lab.net.out_of_band("leaf3", [{"action": "delete", "path": f"/network-instance[name=default]/protocols/bgp/neighbor[peer-address={peer}]"}])

    drift = eng.drift()
    assert list(drift.changes) == ["leaf3"]
    assert drift.changes["leaf3"].diffs[0]["op"] == "missing"
    rep = eng.verify()
    assert not rep.ok and rep.sessions_up == 14

    commits = {n: d.commits for n, d in lab.net.devices.items()}
    res = eng.apply()
    assert res.status == "applied"
    changed = [n for n, d in lab.net.devices.items() if d.commits != commits[n]]
    assert changed == ["leaf3"]


def test_hand_added_neighbor_counts_as_drift(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    lab.net.out_of_band("spine1", [{"action": "update", "path": "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=192.0.2.1]",
                                    "value": {"peer-as": 64999, "peer-group": "fabric"}}])
    d = eng.drift().changes
    assert list(d) == ["spine1"]
    assert any(x["op"] == "unexpected" for x in d["spine1"].diffs)


def test_validation_failure_changes_nothing_anywhere(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    before = lab.configs()
    # A bad intent: leaf2's group points at a policy that does not exist.
    eng.intended["leaf2"].subtrees["/network-instance[name=default]"]["protocols"]["bgp"]["group"][0]["export-policy"] = ["nope"]
    eng.intended["spine1"].subtrees["/interface[name=system0]"]["description"] = "loom:new text"
    res = eng.apply()
    assert res.status == "aborted"
    assert "leaf2" in res.message
    assert lab.configs() == before


def test_commit_failure_rolls_back_devices_already_changed(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    before = lab.configs()
    for n in ("leaf1", "spine1", "spine2"):
        eng.intended[n].subtrees["/interface[name=system0]"]["description"] = "loom:changed"
    lab.net.devices["spine2"].reject_next = "Commit failed: database locked"
    res = eng.apply()
    assert res.status == "rolled-back"
    assert lab.configs() == before
    assert eng.verify().ok


def test_canary_that_breaks_sessions_is_rolled_back_before_touching_others(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    before = lab.configs()
    # Wrong peer AS on leaf1: valid config, but its sessions will drop.
    for nb in eng.intended["leaf1"].subtrees["/network-instance[name=default]"]["protocols"]["bgp"]["neighbor"]:
        nb["peer-as"] = 65999
    eng.intended["spine2"].subtrees["/interface[name=system0]"]["description"] = "loom:x"
    spine_commits = lab.net.devices["spine2"].commits
    res = eng.apply(canary=True)
    assert res.status == "rolled-back"
    assert "Canary leaf1" in res.message
    assert lab.net.devices["spine2"].commits == spine_commits  # never reached
    assert lab.configs() == before


def test_failed_verification_rolls_back(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    before = lab.configs()
    for nb in eng.intended["leaf1"].subtrees["/network-instance[name=default]"]["protocols"]["bgp"]["neighbor"]:
        nb["peer-as"] = 65999
    res = eng.apply(canary=False, verify_timeout=1)
    assert res.status == "rolled-back"
    assert lab.configs() == before


def test_scale_out_touches_only_new_leaf_and_spines(lab, fabric, scale_out):
    lab.engine(fabric).apply()
    eng = lab.engine(scale_out)
    plan = eng.plan()
    assert sorted(plan.changes) == ["leaf5", "spine1", "spine2"]
    res = eng.apply()
    assert res.status == "applied"
    assert res.verify.sessions_up == 20


def test_removed_link_interface_is_deleted(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    # An interface Loom created earlier, no longer in the intent, must be removed.
    lab.net.out_of_band("leaf1", [{"action": "replace", "path": "/interface[name=ethernet-1/55]",
                                   "value": {"admin-state": "enable", "description": "loom:old link"}}])
    plan = eng.plan().changes["leaf1"]
    assert {"action": "delete", "path": "/interface[name=ethernet-1/55]"} in plan.commands
    # An interface someone else owns is left alone.
    lab.net.out_of_band("leaf2", [{"action": "replace", "path": "/interface[name=ethernet-1/20]",
                                   "value": {"admin-state": "enable", "description": "server port"}}])
    assert "leaf2" not in eng.plan().changes


def test_cut_cable_is_seen_by_verify(lab, fabric):
    eng = lab.engine(fabric)
    eng.apply()
    l = next(l for l in fabric.links if l.spine == "spine1" and l.leaf == "leaf2")
    lab.net.link("spine1", l.spine_port, up=False)
    rep = eng.verify()
    assert rep.sessions_up == 14
    assert any("link is down" in p for p in rep.problems)
    assert not eng.plan().changes  # a cable cut is not config drift


def test_what_if(fabric):
    assert analysis.impact(fabric, []).min_paths == 2
    one = analysis.impact(fabric, ["spine1"])
    assert one.safe and one.min_paths == 1 and one.pairs_degraded == 6
    both = analysis.impact(fabric, ["spine1", "spine2"])
    assert not both.safe and len(both.isolated_leaves) == 4
    assert analysis.single_points_of_failure(fabric) == []


def test_single_spine_fabric_has_spofs():
    from loom import intent

    f = intent.parse({"fabric": {"name": "x"}, "spines": [{"name": "s1", "id": 1}], "leaves": [{"name": "l1", "id": 1}, {"name": "l2", "id": 2}]})
    spof = analysis.single_points_of_failure(f)
    assert "s1" in spof and len(spof) == 3  # the spine and both links
