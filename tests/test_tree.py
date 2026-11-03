from loom import tree


def test_parse_path_keeps_slashes_in_keys():
    assert tree.parse_path("/interface[name=ethernet-1/1]/subinterface[index=0]") == [
        ("interface", {"name": "ethernet-1/1"}),
        ("subinterface", {"index": "0"}),
    ]
    assert tree.parse_path("/srl_nokia-interfaces:interface") == [("interface", {})]


def test_set_get_delete():
    t = {}
    tree.set_path(t, "/interface[name=ethernet-1/1]", {"admin-state": "enable", "description": "a"}, "replace")
    tree.set_path(t, "/interface[name=ethernet-1/1]", {"description": "b"}, "update")
    assert tree.get(t, "/interface[name=ethernet-1/1]") == {"admin-state": "enable", "description": "b", "name": "ethernet-1/1"}
    tree.set_path(t, "/interface[name=ethernet-1/1]", {"mtu": 9000}, "replace")
    assert "description" not in tree.get(t, "/interface[name=ethernet-1/1]")
    tree.set_path(t, "/interface[name=ethernet-1/1]", None, "delete")
    assert tree.get(t, "/interface[name=ethernet-1/1]") is None


def test_diff_ignores_device_defaults_but_not_extra_list_items():
    want = {"bgp": {"autonomous-system": 65101, "neighbor": [{"peer-address": "10.1.0.0", "peer-as": 65100}]}}
    have = {"bgp": {"autonomous-system": "65101", "admin-state": "enable",  # a default the device added
                    "neighbor": [{"peer-address": "10.1.0.0", "peer-as": "65100", "timers": {}}]}}
    assert tree.diff(want, have) == []

    have["bgp"]["neighbor"].append({"peer-address": "10.9.9.9", "peer-as": "666"})
    d = tree.diff(want, have)
    assert [x["op"] for x in d] == ["unexpected"]
    assert d[0]["path"].endswith("neighbor[peer-address=10.9.9.9]")


def test_diff_reports_changed_and_missing():
    want = {"a": "1", "interface": [{"name": "x", "v": "1"}]}
    assert {x["op"] for x in tree.diff(want, {"a": "2", "interface": []})} == {"changed", "missing"}


def test_normalise_strips_module_prefixes():
    assert tree.normalise({"srl_nokia-bgp:bgp": {"autonomous-system": 1, "x": True}}) == {"bgp": {"autonomous-system": "1", "x": "true"}}
