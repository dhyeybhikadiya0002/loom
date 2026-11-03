"""
Small tools for SR Linux style config trees: paths, get/set, normalise and diff.

A path looks like /interface[name=ethernet-1/1]/subinterface[index=0].
Lists hold dicts and are keyed by one field (name, index, peer-address ...).
"""
from __future__ import annotations

import copy
import re
from typing import Any

# The key field of each list in the parts of the model Loom uses.
LIST_KEYS = {
    "interface": "name",
    "subinterface": "index",
    "address": "ip-prefix",
    "network-instance": "name",
    "afi-safi": "afi-safi-name",
    "group": "group-name",
    "neighbor": "peer-address",
    "policy": "name",
    "statement": "name",
    "prefix-set": "name",
}


class PathError(ValueError):
    pass


def parse_path(path: str) -> list[tuple[str, dict[str, str]]]:
    """'/a[k=v]/b' -> [('a', {'k': 'v'}), ('b', {})]. Key values may contain '/'."""
    if not path.startswith("/"):
        raise PathError(f"path must start with '/': {path}")
    out: list[tuple[str, dict[str, str]]] = []
    i, n = 1, len(path)
    while i < n:
        m = re.match(r"([A-Za-z0-9_\-:]+)", path[i:])
        if not m:
            raise PathError(f"bad path element at {path[i:]!r}")
        name = m.group(1).split(":")[-1]
        i += len(m.group(1))
        keys: dict[str, str] = {}
        while i < n and path[i] == "[":
            end = path.index("]", i)
            k, _, v = path[i + 1 : end].partition("=")
            keys[k] = v
            i = end + 1
        out.append((name, keys))
        if i < n:
            if path[i] != "/":
                raise PathError(f"expected '/' at {path[i:]!r}")
            i += 1
    return out


def normalise(value: Any) -> Any:
    """Removes YANG module prefixes from keys and turns numbers into strings, so trees compare cleanly."""
    if isinstance(value, dict):
        return {k.split(":")[-1]: normalise(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalise(v) for v in value]
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return None
    return str(value)


def _find(items: list, key: str, val: str):
    for it in items:
        if isinstance(it, dict) and str(it.get(key)) == str(val):
            return it
    return None


def get(tree: dict, path: str) -> Any:
    """Returns the node at path, or None. A keyed element returns the list item itself."""
    node: Any = tree
    for name, keys in parse_path(path):
        if not isinstance(node, dict) or name not in node:
            return None
        node = node[name]
        if keys:
            if not isinstance(node, list):
                return None
            k, v = next(iter(keys.items()))
            node = _find(node, k, v)
            if node is None:
                return None
    return node


def _walk_create(tree: dict, path: str):
    """Returns (parent container, final name, keys), creating parents as needed."""
    parts = parse_path(path)
    node = tree
    for name, keys in parts[:-1]:
        if keys:
            lst = node.setdefault(name, [])
            k, v = next(iter(keys.items()))
            item = _find(lst, k, v)
            if item is None:
                item = {k: v}
                lst.append(item)
            node = item
        else:
            node = node.setdefault(name, {})
    return node, parts[-1][0], parts[-1][1]


def merge(dst: dict, src: dict) -> None:
    """Merges src into dst. Keyed lists merge item by item."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge(dst[k], v)
        elif isinstance(v, list) and k in LIST_KEYS and isinstance(dst.get(k), list):
            key = LIST_KEYS[k]
            for item in v:
                cur = _find(dst[k], key, item.get(key)) if isinstance(item, dict) else None
                if cur is None:
                    dst[k].append(copy.deepcopy(item))
                else:
                    merge(cur, item)
        else:
            dst[k] = copy.deepcopy(v)


def set_path(tree: dict, path: str, value: Any, action: str) -> None:
    """Applies one JSON-RPC set command (update, replace or delete) to tree."""
    parent, name, keys = _walk_create(tree, path)
    if keys:
        k, v = next(iter(keys.items()))
        lst = parent.setdefault(name, [])
        cur = _find(lst, k, v)
        if action == "delete":
            if cur is not None:
                lst.remove(cur)
            if not lst:
                parent.pop(name, None)
            return
        new = copy.deepcopy(value) if isinstance(value, dict) else {}
        new[k] = new.get(k, v)
        if cur is None:
            lst.append(new)
        elif action == "replace":
            lst[lst.index(cur)] = new
        else:
            merge(cur, new)
    else:
        if action == "delete":
            parent.pop(name, None)
        elif action == "replace" or not isinstance(value, dict) or not isinstance(parent.get(name), dict):
            parent[name] = copy.deepcopy(value)
        else:
            merge(parent[name], value)


def diff(intended: Any, actual: Any, path: str = "") -> list[dict]:
    """
    Differences that matter, as a list of {path, op, intended, actual}.

    Dicts: only keys in the intent are compared. Devices add defaults, and those are not drift.
    Keyed lists: compared item by item, both ways. An extra BGP neighbor IS drift.
    """
    out: list[dict] = []
    if isinstance(intended, dict):
        if not isinstance(actual, dict):
            return [{"path": path or "/", "op": "missing", "intended": intended, "actual": actual}]
        for k, v in intended.items():
            out += diff(v, actual.get(k), f"{path}/{k}")
        return out
    if isinstance(intended, list):
        key = LIST_KEYS.get(path.rsplit("/", 1)[-1])
        if key and all(isinstance(x, dict) for x in intended):
            act = actual if isinstance(actual, list) else []
            want = {str(x.get(key)): x for x in intended}
            have = {str(x.get(key)): x for x in act if isinstance(x, dict)}
            for kv, item in want.items():
                p = f"{path}[{key}={kv}]"
                if kv not in have:
                    out.append({"path": p, "op": "missing", "intended": item, "actual": None})
                else:
                    out += diff(item, have[kv], p)
            for kv, item in have.items():
                if kv not in want:
                    out.append({"path": f"{path}[{key}={kv}]", "op": "unexpected", "intended": None, "actual": item})
            return out
        if sorted(map(str, intended)) != sorted(map(str, actual or [])):
            out.append({"path": path, "op": "changed", "intended": intended, "actual": actual})
        return out
    if normalise(intended) != normalise(actual):
        out.append({"path": path, "op": "missing" if actual is None else "changed", "intended": intended, "actual": actual})
    return out
