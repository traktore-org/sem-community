#!/usr/bin/env python3
"""(#1606) Compare two wire-sweep result files. It reports; it does not judge.

    python3 scripts/wire_sweep_compare.py base.json branch.json

Each file comes from ``tests/test_1606_wire_sweep.py`` (SEM_WIRE_SWEEP_OUT):
``{key: [stops, worst slot over max(limit, house) in kW, shortest gap, starts]}``
where the key is ``on/off/swing/limit/phases/offset/mode/night/surface``.
Exit code is always 0. Plain standard library.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict

HOURS = 4.0
NO_GAP = 9999
BUSY_PER_HOUR = 4.0
EPS_KW = 0.05
OVER_KW = (0.25, 0.5, 1.0)
EXTRA_STOPS = 4

Row = list[float]


def load(path: str) -> dict[str, Row]:
    with open(path, encoding="utf-8") as fh:
        data: dict[str, Row] = json.load(fh)
    return data


def variant(key: str) -> str:
    """The mode variant of a key: mode / night / surface."""
    return "/".join(key.split("/")[6:9])


def percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def describe(rows: list[Row]) -> list[str]:
    """Lines for one group of rows."""
    if not rows:
        return ["  no patterns"]
    per_hour = [r[0] / HOURS for r in rows]
    over = [max(0.0, r[1]) for r in rows]
    gaps = [r[2] for r in rows if r[2] != NO_GAP]
    lines = [
        f"  patterns {len(rows)}",
        f"  stops/h max {max(per_hour):.2f}  p95 {percentile(per_hour, 0.95):.2f}"
        f"  mean {sum(per_hour) / len(rows):.3f}",
        f"  patterns above {BUSY_PER_HOUR:g} stops/h: "
        f"{sum(1 for p in per_hour if p > BUSY_PER_HOUR)}",
        f"  worst-slot overshoot kW: mean of positive part "
        f"{sum(over) / len(rows):.3f}  max {max(over):.3f}  "
        + "  ".join(f">{t:g}: {sum(1 for o in over if o > t)}" for t in OVER_KW),
        f"  shortest gap between stops: {min(gaps) if gaps else 'none'} s",
    ]
    return lines


def against(base: dict[str, Row], branch: dict[str, Row], keys: list[str]) -> list[str]:
    """Lines comparing the branch with the base on the same patterns."""
    worse = sum(1 for k in keys if branch[k][1] - base[k][1] > EPS_KW)
    better = sum(1 for k in keys if base[k][1] - branch[k][1] > EPS_KW)
    more = sum(1 for k in keys if branch[k][0] > base[k][0])
    fewer = sum(1 for k in keys if branch[k][0] < base[k][0])
    many = sum(1 for k in keys if branch[k][0] - base[k][0] >= EXTRA_STOPS)
    return [
        f"  worst slot worse by >{EPS_KW:g} kW: {worse}   better: {better}",
        f"  more stops: {more}   fewer stops: {fewer}",
        f"  patterns with {EXTRA_STOPS} or more extra stops: {many}",
    ]


def report(base: dict[str, Row], branch: dict[str, Row]) -> list[str]:
    keys = sorted(set(base) & set(branch))
    out = [f"patterns in both: {len(keys)} (base {len(base)}, branch {len(branch)})"]
    groups: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        groups[variant(k)].append(k)
    for name, ks in [("all patterns", keys)] + sorted(groups.items()):
        out.append("")
        out.append(f"== {name} ==")
        out.append(" base")
        out += describe([base[k] for k in ks])
        out.append(" branch")
        out += describe([branch[k] for k in ks])
        out.append(" branch against base")
        out += against(base, branch, ks)
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 0
    print("\n".join(report(load(argv[1]), load(argv[2]))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
