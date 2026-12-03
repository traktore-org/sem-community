"""(arch audit, batch 2) One reader per fact: the forecast.

The plan, the ledgers and the battery scheduler read the sun from ONE place,
``available_forecast(owner)``: the reader's last good forecast, and only while
it is available. Before, seven reads took ``forecast_data`` raw (numbers even
when the data said "not available") and the scheduler did a second
``read_forecast()`` of its own, which answered "offline" on a blip while the
plan read the last good forecast — the two disagreed on the sun.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod

from ._forecast_real import assert_real_shape, real_reader


def _owner(reader):
    return SimpleNamespace(_forecast_reader=reader, config={})


def test_the_helpers_read_the_real_shape():
    assert_real_shape()


def test_an_unavailable_forecast_gives_the_plan_no_sun():
    # Data that says "not available" must not leak its numbers into the plan.
    owner = _owner(real_reader(available=False, remaining=9.0, tomorrow=12.0))
    assert coord_mod.available_forecast(owner) is None
    assert coord_mod.plan_day_remaining_kwh(owner) == 0.0


def test_an_available_forecast_reaches_the_plan():
    owner = _owner(real_reader(available=True, remaining=9.0, tomorrow=12.0))
    assert coord_mod.plan_day_remaining_kwh(owner) == 9.0


def _forecast_reads(tree):
    """Attribute reads of ``forecast_data`` and calls of ``read_forecast``."""
    raw, reads = [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "forecast_data":
            raw.append(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_forecast"):
            reads.append(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "getattr" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "forecast_data"):
            raw.append(node.lineno)
    return raw, reads


def test_the_coordinator_reads_the_forecast_in_one_place():
    tree = ast.parse(inspect.getsource(coord_mod))
    raw, reads = _forecast_reads(tree)
    helper = inspect.getsource(coord_mod.available_forecast)
    # the one raw read is inside available_forecast itself
    assert len(raw) == 1, f"raw forecast_data reads at lines {raw}"
    assert "forecast_data" in helper
    # one read per cycle (the cycle's own ``_cycle_forecast``), no second one
    assert len(reads) == 1, f"read_forecast() called at lines {reads}"


PKG = Path(__file__).resolve().parents[1]


def _production_files():
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith(("tests/", "analytics/")):
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"))


def test_no_production_file_reads_the_forecast_around_the_helper():
    """Every sun read goes through ``available_forecast()``: no raw
    ``forecast_data`` read and no read of the cycle's ``_cycle_forecast``
    anywhere but the helper itself (the reader's own file defines them)."""
    helper_lines = set()
    src = inspect.getsource(coord_mod.available_forecast)
    start = inspect.getsourcelines(coord_mod.available_forecast)[1]
    helper_lines = set(range(start, start + src.count("\n") + 1))
    bad = []
    for rel, tree in _production_files():
        if rel == "coordinator/forecast_reader.py":
            continue
        for node in ast.walk(tree):
            is_read = (
                (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                 and node.attr in ("forecast_data", "_cycle_forecast"))
                or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "getattr" and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in ("forecast_data", "_cycle_forecast")))
            if not is_read:
                continue
            if rel == "coordinator/coordinator.py" and node.lineno in helper_lines:
                continue
            bad.append(f"{rel}:{node.lineno}")
    assert bad == [], bad
