"""(#1463) The cycle stays cut: size caps on the driver, its stages and the
charger stage's steps.

``_async_update_data`` was one 2,888-line method and ``coordinator.py`` grew
to 20,734 lines before anyone measured. The cycle is now a short driver over
``_cycle_step_*`` stages, and the charger stage a loop over
``_charger_step_*`` steps. These caps stop a quiet regrowth: a method past
its cap fails here. The caps sit just above today's largest (driver 77,
stage ``_cycle_step_enrich_plan`` 424, step ``_charger_step_decide`` 206)
and may only shrink — raising one needs a ``RATCHET-LOOSENED`` line in
``tests/cycle_size_baseline.json.loosen`` and its issue in the commit.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from .ratchet_guard import assert_not_loosened

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).resolve().parent / "cycle_size_baseline.json"
COORDINATOR = ROOT / "coordinator" / "coordinator.py"


def _caps() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def over_cap(source: str, caps: dict) -> dict:
    """``{method: (lines, cap)}`` for every cycle method past its cap."""
    out = {}
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == "_async_update_data":
            cap = caps["driver"]
        elif node.name.startswith("_cycle_step_"):
            cap = caps["cycle_step"]
        elif node.name.startswith("_charger_step_"):
            cap = caps["charger_step"]
        else:
            continue
        size = node.end_lineno - node.lineno + 1
        if size > cap:
            out[node.name] = (size, cap)
    return out


def test_the_driver_stages_and_steps_stay_under_their_caps():
    source = COORDINATOR.read_text(encoding="utf-8")
    names = {n.name for n in ast.walk(ast.parse(source))
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert {"_async_update_data", "_charger_step_decide"} <= names, (
        "premise: the driver and the steps are in coordinator.py")
    over = over_cap(source, _caps())
    assert not over, (
        f"over the size cap (lines, cap): {over}. Cut the method into named "
        "steps the way the cycle was cut (docs/ARCHITECTURE.md, The cycle).")


def test_the_driver_cap_is_the_one_promised():
    assert _caps()["driver"] <= 120


@pytest.mark.parametrize("name,kind", [
    ("_async_update_data", "driver"),
    ("_cycle_step_grown", "cycle_step"),
    ("_charger_step_grown", "charger_step"),
])
def test_a_grown_method_fails(name, kind):
    """Seeded: a method one line past its cap is reported."""
    caps = _caps()
    body = "\n".join("        x = 1" for _ in range(caps[kind]))
    source = f"class C:\n    async def {name}(self):\n{body}\n"
    assert over_cap(source, caps) == {name: (caps[kind] + 1, caps[kind])}


def test_the_caps_only_shrink():
    assert_not_loosened(BASELINE, lambda d: sum(d.values()), "cycle size caps")
