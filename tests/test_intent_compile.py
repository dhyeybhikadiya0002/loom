import ipaddress

import pytest

from loom import compile as comp
from loom import intent, tree
from loom.sim.model import SimError, validate


def doc(**over):
    d = {
        "fabric": {"name": "t", "loopbacks": "10.0.0.0/24", "links": "10.1.0.0/22"},
        "spines": [{"name": "s1", "id": 1}, {"name": "s2", "id": 2}],
        "leaves": [{"name": "l1", "id": 1}, {"name": "l2", "id": 2}],
    }
    d.update(over)
    return d


def test_every_address_is_unique(scale_out):
    ips = [d.loopback for d in scale_out.devices.values()]
    for l in scale_out.links:
        ips += [l.spine_ip, l.leaf_ip]
        net = ipaddress.ip_network(l.prefix)
        assert ipaddress.ip_address(l.spine_ip) in net and ipaddress.ip_address(l.leaf_ip) in net
    assert len(ips) == len(set(ips))


def test_adding_a_leaf_never_renumbers_existing_links(fabric, scale_out):
    before = {l.key: (l.spine_ip, l.leaf_ip) for l in fabric.links}
    after = {l.key: (l.spine_ip, l.leaf_ip) for l in scale_out.links}
    for k, v in before.items():
        assert after[k] == v
    assert {d.name: d.loopback for d in fabric.devices.values()}.items() <= {
        d.name: d.loopback for d in scale_out.devices.values()
    }.items()


def test_asns_spines_share_leaves_unique(scale_out):
    assert {d.asn for d in scale_out.spines} == {65100}
    leaf_asns = [d.asn for d in scale_out.leaves]
    assert len(set(leaf_asns)) == len(leaf_asns)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"spines": [{"name": "s1", "id": 1}, {"name": "s2", "id": 1}]}, "share an id"),
        ({"leaves": [{"name": "s1", "id": 1}]}, "share a name"),
        ({"fabric": {"name": "t", "loopbacks": "10.0.0.0/16", "links": "10.0.5.0/24"}}, "overlap"),
        ({"spines": [{"name": "s1", "id": 9}]}, "max_spines"),
        ({"leaves": []}, "at least one leaf"),
        ({"fabric": {"name": "t", "spine_asn": 65101, "leaf_asn_base": 65100}}, "spine AS"),
    ],
)
def test_bad_intent_is_rejected_with_a_clear_message(change, message):
    with pytest.raises(intent.IntentError, match=message):
        intent.parse(doc(**change))


def test_compiled_config_passes_device_validation(scale_out):
    for cfg in comp.compile_fabric(scale_out).values():
        t = {}
        for path, value in cfg.subtrees.items():
            tree.set_path(t, path, value, "replace")
        validate(t)  # raises if SR Linux would refuse it


def test_neighbors_match_links(fabric):
    cfgs = comp.compile_fabric(fabric)
    expected = comp.expected_sessions(fabric)
    assert len(expected) == 2 * len(fabric.links)
    for e in expected:
        nbs = cfgs[e.device].subtrees["/network-instance[name=default]"]["protocols"]["bgp"]["neighbor"]
        assert any(n["peer-address"] == e.peer_address and n["peer-as"] == e.peer_as for n in nbs)


def test_compile_is_deterministic():
    from .conftest import EXAMPLES

    a = comp.compile_fabric(intent.load(EXAMPLES / "fabric.yaml"))
    b = comp.compile_fabric(intent.load(EXAMPLES / "fabric.yaml"))
    assert {n: c.subtrees for n, c in a.items()} == {n: c.subtrees for n, c in b.items()}


def test_cli_output_is_flat_srlinux_syntax(fabric):
    text = comp.to_cli(comp.compile_fabric(fabric)["leaf1"])
    assert "set / interface ethernet-1/49 subinterface 0 ipv4 address 10.1.0.1/31" in text
    assert 'description "loom:to spine1"' in text
    assert "set / network-instance default protocols bgp autonomous-system 65101" in text


def test_validation_catches_dangling_references():
    t = {}
    tree.set_path(t, "/network-instance[name=default]", {
        "interface": [{"name": "ethernet-1/1.0"}],
    }, "replace")
    with pytest.raises(SimError, match="does not exist"):
        validate(t)


def test_validation_catches_duplicate_addresses():
    t = {"interface": [
        {"name": "ethernet-1/1", "subinterface": [{"index": 0, "ipv4": {"address": [{"ip-prefix": "10.1.0.0/31"}]}}]},
        {"name": "ethernet-1/2", "subinterface": [{"index": 0, "ipv4": {"address": [{"ip-prefix": "10.1.0.0/31"}]}}]},
    ]}
    with pytest.raises(SimError, match="Duplicate IP"):
        validate(t)
