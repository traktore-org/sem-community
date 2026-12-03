"""(arch audit, batch 2) The house energy balance is written once.

``home = max(0, solar + import + discharge − ev − export − charge)``: the
residual before the clamp lived in three places (the derive step, the #690
sign heal, the health check). It is now ``PowerReadings.balance_residual_w()``.
"""
from __future__ import annotations

import ast
from pathlib import Path

from custom_components.solar_energy_management.coordinator.types import PowerReadings

PKG = Path(__file__).resolve().parents[1]
IN_TERMS = {"solar_power", "grid_import_power", "battery_discharge_power"}


def _sums_supply(node) -> bool:
    names = set()
    def walk(n):
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            walk(n.left); walk(n.right)
        elif isinstance(n, ast.Attribute):
            names.add(n.attr)
    walk(node)
    return IN_TERMS <= names


def test_the_supply_sum_lives_in_one_place():
    hits = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("tests/"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) \
                    and _sums_supply(node):
                hits.append(f"{rel}:{node.lineno}")
    # one top-level sum (nested BinOps of the same sum count once per site)
    sites = {h.rsplit(":", 1)[0] + ":" + h.rsplit(":", 1)[1] for h in hits}
    files = {h.split(":")[0] for h in sites}
    assert files == {"coordinator/types.py"}, sorted(sites)


def test_the_residual_and_the_clamp():
    p = PowerReadings()
    p.solar_power, p.grid_power, p.battery_power, p.ev_power = 3000.0, -500.0, -200.0, 1000.0
    p.calculate_derived()
    assert p.balance_residual_w() == 3000 + 500 + 200 - 1000
    assert p.home_consumption_power == 2700
    p2 = PowerReadings()
    p2.solar_power, p2.grid_power, p2.ev_power = 0.0, 4000.0, 0.0   # export with no source
    p2.calculate_derived()
    assert p2.balance_residual_w() == -4000
    assert p2.home_consumption_power == 0          # clamp stays, never unknown
    assert p2.home_residual_clamped_w == 4000
