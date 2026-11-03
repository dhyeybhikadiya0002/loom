"""
What-if analysis on the intent, before touching any device.

In this leaf-spine design, traffic between two leaves goes leaf -> spine -> leaf.
So the number of equal-cost paths between two leaves is the number of spines that still reach both.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .intent import Fabric


@dataclass
class Impact:
    failed: list[str]
    pairs: int
    isolated_leaves: list[str]
    min_paths: int
    pairs_degraded: int  # fewer paths than with nothing failed
    pairs_lost: int  # no path at all
    per_leaf: dict[str, int] = field(default_factory=dict)  # leaf -> working uplinks

    @property
    def safe(self) -> bool:
        return self.pairs_lost == 0 and not self.isolated_leaves

    def summary(self) -> str:
        if not self.failed:
            return f"Healthy: every leaf pair has {self.min_paths} equal-cost paths."
        what = ", ".join(self.failed)
        if not self.safe:
            lost = f"{self.pairs_lost} of {self.pairs} leaf pairs lose all paths"
            iso = f"; isolated: {', '.join(self.isolated_leaves)}" if self.isolated_leaves else ""
            return f"UNSAFE to take down {what}: {lost}{iso}."
        if self.pairs_degraded:
            return (f"Safe to take down {what}. {self.pairs_degraded} of {self.pairs} leaf pairs drop to "
                    f"{self.min_paths} path(s). No leaf loses connectivity.")
        return f"Safe to take down {what}. No leaf pair loses a path."


def impact(fabric: Fabric, failed: list[str]) -> Impact:
    """failed: device names and/or link keys ("spine1:ethernet-1/1--leaf1:ethernet-1/49")."""
    down = set(failed)
    leaves = sorted(d.name for d in fabric.leaves)
    up_spines: dict[str, set[str]] = {l: set() for l in leaves}
    for link in fabric.links:
        if link.key in down or link.spine in down or link.leaf in down:
            continue
        up_spines[link.leaf].add(link.spine)

    base: dict[str, set[str]] = {l: set() for l in leaves}
    for link in fabric.links:
        base[link.leaf].add(link.spine)

    live = [l for l in leaves if l not in down]
    pairs = degraded = lost = 0
    min_paths = None
    for i, a in enumerate(live):
        for b in live[i + 1 :]:
            pairs += 1
            n = len(up_spines[a] & up_spines[b])
            full = len(base[a] & base[b])
            min_paths = n if min_paths is None else min(min_paths, n)
            if n == 0:
                lost += 1
            elif n < full:
                degraded += 1
    isolated = [l for l in live if not up_spines[l]]
    return Impact(
        failed=sorted(down),
        pairs=pairs,
        isolated_leaves=isolated,
        min_paths=min_paths or 0,
        pairs_degraded=degraded,
        pairs_lost=lost,
        per_leaf={l: len(up_spines[l]) for l in leaves},
    )


def single_points_of_failure(fabric: Fabric) -> list[str]:
    """Devices or links whose loss alone cuts some leaf off."""
    out = []
    for name in sorted(fabric.devices):
        if not impact(fabric, [name]).safe:
            out.append(name)
    for link in fabric.links:
        if not impact(fabric, [link.key]).safe:
            out.append(link.key)
    return out
