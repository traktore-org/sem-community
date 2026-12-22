"""(arch audit, batch 2) The battery wear cost is one setting, read once.

The scheduler read ``battery_cycle_cost`` (per half cycle, ×2 for a stored
kWh); the arbitrage advice read ``battery_cycle_cost_per_kwh`` (no UI, so it
always fell back to 0.05, and a saved 0 became 0.05). Two break-evens for one
battery. Now ``SchedulerConfig.wear_per_kwh`` is the one answer and the advice
reads it; an old ``battery_cycle_cost_per_kwh`` is carried over, not lost.
"""
from __future__ import annotations

import ast
import inspect

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerConfig,
)


def test_wear_per_stored_kwh_is_two_half_cycles():
    assert SchedulerConfig.from_config({"battery_cycle_cost": 0.02}).wear_per_kwh == 0.04
    assert SchedulerConfig.from_config({}).wear_per_kwh == 0.0


def test_an_old_per_kwh_setting_is_carried_over():
    # (#1528) by the 18.3 entry migration, not by a second read
    from custom_components.solar_energy_management import _move_renamed_options

    data, options, _ = _move_renamed_options({"battery_cycle_cost_per_kwh": 0.06}, {})
    assert SchedulerConfig.from_config({**data, **options}).wear_per_kwh == 0.06
    # the real setting wins when both exist
    data, options, _ = _move_renamed_options(
        {"battery_cycle_cost": 0.01, "battery_cycle_cost_per_kwh": 0.06}, {})
    assert SchedulerConfig.from_config({**data, **options}).wear_per_kwh == 0.02


def test_the_coordinator_reads_no_second_wear_key():
    src = inspect.getsource(coord_mod)
    tree = ast.parse(src)
    keys = [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and n.value == "battery_cycle_cost_per_kwh"]
    assert keys == []


# ── the advice's minimum margin is its own fact ──────────────────────
from datetime import datetime, timedelta, timezone

from custom_components.solar_energy_management.coordinator import arbitrage as arb_mod
from custom_components.solar_energy_management.coordinator.energy_planner import LedgerSlot

_TZ = timezone.utc


def _slot(h, price):
    start = datetime(2026, 12, 3, h, tzinfo=_TZ)
    return LedgerSlot(start=start, end=start + timedelta(hours=1), price=price,
                      home_w=800.0, home_grid_w=800.0)


def _default_advice(sell):
    # a default install: no wear saved (0.0), the advice's own margin default
    return arb_mod.arbitrage_advice(
        [_slot(2, 0.20), _slot(18, sell)], soc_kwh=2.0, capacity_kwh=10.0,
        max_charge_w=5000.0, max_discharge_w=5000.0,
        round_trip_efficiency=1.0, cycle_cost_per_kwh=0.0)


def test_the_advice_margin_default_is_the_old_threshold():
    assert arb_mod.ADVICE_MIN_MARGIN_PER_KWH == 0.05


def test_a_tiny_margin_recommends_nothing():
    assert _default_advice(0.21).opportunity is False     # 0.01 per kWh


def test_a_real_margin_recommends_a_cycle():
    assert _default_advice(0.30).opportunity is True      # 0.10 per kWh


def test_the_coordinator_passes_no_margin_of_its_own():
    # one default, in the advice module; the caller does not restate it
    tree = ast.parse(inspect.getsource(coord_mod))
    kws = [k.arg for n in ast.walk(tree) if isinstance(n, ast.Call)
           for k in n.keywords]
    assert "min_margin" not in kws


def test_the_scheduler_has_no_stale_forecast_step():
    # The age limit lives in available_forecast(); the scheduler's own
    # "stale but used" step could never be reached and is gone.
    from custom_components.solar_energy_management.coordinator import (
        battery_charge_scheduler as bcs,
    )
    for meth in (bcs.BatteryChargeScheduler.evaluate,
                 bcs.BatteryChargeScheduler._resolve_forecast):
        assert "forecast_age_hours" not in inspect.signature(meth).parameters
    assert not hasattr(bcs.SchedulerConfig(), "stale_forecast_hours")
