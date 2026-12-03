"""(arch audit, batch 2) The battery-help minimum is read and applied once.

``battery_assist_min_surplus``: the pack may help a car or a load only above
this much spare sun ("0 = always allow"). Four places read the setting and
applied it, and they disagreed: the load side turned a saved 0 into 1200 W
(``or default``), the charger side kept 0, and a saved null crashed float().
Now ``assist_min_surplus_w(config, role=)`` reads it — a saved 0 keeps its
two old meanings: "car any time" for the EV path, the default for a load —
and ``assist_gate_open()`` applies it everywhere.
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


import pytest


@pytest.mark.parametrize("saved, ev, load", [
    ("unset", 1200.0, 1200.0),
    (None, 1200.0, 1200.0),
    (0, 0.0, 1200.0),        # 0: "car any time"; a load keeps its old default
    (500, 500.0, 500.0),
    ("800", 800.0, 800.0),
])
def test_the_setting_reads_one_way_per_role(saved, ev, load):
    cfg = {} if saved == "unset" else {"battery_assist_min_surplus": saved}
    assert assist_min_surplus_w(cfg, role="ev") == ev
    assert assist_min_surplus_w(cfg, role="load") == load


def test_a_role_must_be_named():
    with pytest.raises(TypeError):
        assist_min_surplus_w({})            # noqa — no role
    with pytest.raises(ValueError):
        assist_min_surplus_w({}, role="battery")


def test_the_gate_compares_one_way():
    assert assist_gate_open(1200.0, 1200.0) is True
    assert assist_gate_open(1199.9, 1200.0) is False
    assert assist_gate_open(0.0, 0.0) is True


def _load_budget(saved):
    cfg = {"battery_buffer_soc": 20, "battery_assist_max_power": 3000}
    if saved != "unset":
        cfg["battery_assist_min_surplus"] = saved
    return build_battery_tier_context(
        cfg, battery_soc=80.0, true_surplus_w=600.0).assist_budget_w


def test_a_load_keeps_the_old_meaning_of_a_saved_zero():
    # develop read ``or default``: 0 → 1200 W, so 600 W of sun gave no help
    assert _load_budget(0) == 0.0
    assert _load_budget("unset") == 0.0
    assert _load_budget(500) > 0.0          # a real 500 W gate opens at 600 W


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
