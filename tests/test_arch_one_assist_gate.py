"""(arch audit, batch 2) The battery-help minimum is read and applied once.

``battery_assist_min_surplus``: the pack may help a car or a load only above
this much spare sun ("0 = always allow"). Four places read the setting and
applied it, and they disagreed: the load side turned a saved 0 into 1200 W
(``or default``), the charger side kept 0, and a saved null crashed float().
Now ``assist_min_surplus_w(config)`` reads it and ``assist_gate_open()``
applies it everywhere.
"""
from __future__ import annotations

import ast
from pathlib import Path

from custom_components.solar_energy_management.coordinator.charger_types import (
    assist_gate_open, assist_min_surplus_w,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    build_battery_tier_context,
)

PKG = Path(__file__).resolve().parents[1]


def test_the_setting_reads_one_way():
    assert assist_min_surplus_w({}) == 1200.0
    assert assist_min_surplus_w({"battery_assist_min_surplus": None}) == 1200.0
    assert assist_min_surplus_w({"battery_assist_min_surplus": 0}) == 0.0
    assert assist_min_surplus_w({"battery_assist_min_surplus": "800"}) == 800.0


def test_the_gate_compares_one_way():
    assert assist_gate_open(1200.0, 1200.0) is True
    assert assist_gate_open(1199.9, 1200.0) is False
    assert assist_gate_open(0.0, 0.0) is True


def test_a_saved_zero_lets_a_load_use_the_pack_like_a_charger():
    # 0 means "always allow" on the charger side; the load side said 1200 W.
    ctx = build_battery_tier_context(
        {"battery_assist_min_surplus": 0, "battery_buffer_soc": 20,
         "battery_assist_max_power": 3000},
        battery_soc=80.0, true_surplus_w=100.0)
    assert ctx.assist_budget_w > 0


def test_nobody_reads_the_setting_by_hand():
    hits = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith(("tests/", "analytics/")) or rel in (
                "coordinator/charger_types.py", "config_flow.py", "number.py",
                "coordinator/install_modules.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "get" and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value == "battery_assist_min_surplus"):
                hits.append(f"{rel}:{node.lineno}")
    assert hits == [], hits
