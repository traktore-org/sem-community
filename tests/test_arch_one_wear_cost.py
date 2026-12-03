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
    cfg = SchedulerConfig.from_config({"battery_cycle_cost_per_kwh": 0.06})
    assert cfg.wear_per_kwh == 0.06
    # the real setting wins when both exist
    both = SchedulerConfig.from_config(
        {"battery_cycle_cost": 0.01, "battery_cycle_cost_per_kwh": 0.06})
    assert both.wear_per_kwh == 0.02


def test_the_coordinator_reads_no_second_wear_key():
    src = inspect.getsource(coord_mod)
    tree = ast.parse(src)
    keys = [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and n.value == "battery_cycle_cost_per_kwh"]
    assert keys == []
