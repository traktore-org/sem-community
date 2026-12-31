"""(#1459) Fields production reads must exist on the REAL classes.

A ruflo review (03.12.2026) found reads that only test fakes could answer:
the per-charger priority on ``PowerReadings``, the per-unit SOC flag on
``BatteryPower``, the Wallbox current entity, the V+I string pairs in the
diagnostics, and a charger's minutes-to-full. Every test here builds the
real class, never a SimpleNamespace that invents the field.
"""
from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from custom_components.solar_energy_management.coordinator.types import PowerReadings
from custom_components.solar_energy_management.coordinator.charger_types import BatteryPower
from custom_components.solar_energy_management.coordinator.flow_calculator import FlowCalculator
from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator
from ._coordinator_source import coordinator_source


def _fields(cls):
    return {f.name for f in dataclasses.fields(cls)}


# -- 1. per-charger priority ---------------------------------------------------

def test_power_readings_carries_the_charger_priority():
    assert "ev_priority_per_charger" in _fields(PowerReadings)


def test_the_coordinator_fills_the_priority_from_each_charger():
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._ev_devices = {"a": SimpleNamespace(priority=2), "b": SimpleNamespace(priority=1)}
    coord._device_registry = None
    p = PowerReadings(solar_power=6000, grid_power=0, battery_power=0,
                      home_consumption_power=500, ev_power=6000)
    p.ev_power_per_charger = {"a": 3000.0, "b": 3000.0}
    coord._attach_charger_priorities(p)
    assert p.ev_priority_per_charger == {"a": 2, "b": 1}


def test_the_higher_priority_charger_gets_the_sun_first():
    coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._ev_devices = {"a": SimpleNamespace(priority=2), "b": SimpleNamespace(priority=1)}
    coord._device_registry = None
    p = PowerReadings(solar_power=4000, grid_power=-2500, battery_power=0,
                      home_consumption_power=500, ev_power=6000)
    p.grid_import_power = 2500.0
    p.ev_power_per_charger = {"a": 3000.0, "b": 3000.0}
    coord._attach_charger_priorities(p)
    flows = FlowCalculator.calculate_power_flows(p)
    # "a" sorts first by id; "b" must win on its priority
    assert flows.per_charger["b"].solar_to_ev > flows.per_charger["a"].solar_to_ev


# -- 2. per-unit SOC on the real BatteryPower ----------------------------------

def test_battery_power_carries_its_own_soc_read():
    assert "soc_read" in _fields(BatteryPower)


def test_a_dark_unit_is_dark_and_its_neighbour_is_not():
    from custom_components.solar_energy_management.coordinator.charger_types import (
        unit_soc_dark,
    )
    dark = BatteryPower(battery_id="b1", soc_pct=None, soc_read=False)
    lit = BatteryPower(battery_id="b2", soc_pct=55.0, soc_read=True)
    # the fleet flag is set because b1 is dark; b2 still has its own level
    assert unit_soc_dark(dark, fleet_dark=True) is True
    assert unit_soc_dark(lit, fleet_dark=True) is False


def test_a_unit_without_its_own_soc_sensor_follows_the_fleet():
    from custom_components.solar_energy_management.coordinator.charger_types import (
        unit_soc_dark,
    )
    blind = BatteryPower(battery_id="b1", soc_pct=None)   # no SOC sensor of its own
    assert blind.soc_read is None
    assert unit_soc_dark(blind, fleet_dark=False) is False
    assert unit_soc_dark(blind, fleet_dark=True) is True


# -- 3. Wallbox current entity ---------------------------------------------------

def test_the_wallbox_adapter_reads_the_real_current_entity_name():
    import ast
    import inspect
    from custom_components.solar_energy_management.coordinator.charger_adapters import wallbox
    from custom_components.solar_energy_management.devices.base import CurrentControlDevice
    names = {n.value for n in ast.walk(ast.parse(inspect.getsource(wallbox)))
             if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert "charger_current_entity" not in names
    assert "current_entity_id" in names
    assert "current_entity_id" in inspect.signature(CurrentControlDevice.__init__).parameters


# -- 4. V+I string pairs in the diagnostics ------------------------------------

def test_the_diagnostics_list_the_v_i_pairs_from_the_reader():
    from custom_components.solar_energy_management.diagnostics import pv_strings_diagnostics
    reader = SimpleNamespace(_pv_strings={
        "pv1_power": "sensor.inv_pv1_power",
        "pv2": ("sensor.inv_pv2_voltage", "sensor.inv_pv2_current"),
    })
    out = pv_strings_diagnostics(reader)
    assert out["discovered_direct"] == {"pv1_power": "sensor.inv_pv1_power"}
    assert out["discovered_vi_pairs"] == {
        "pv2": ["sensor.inv_pv2_voltage", "sensor.inv_pv2_current"]}


# -- 5. minutes to full per charger ---------------------------------------------

def test_minutes_to_full_reads_each_chargers_own_taper_result():
    import ast
    from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
        EVTaperDetector,
    )
    # the method the old read asked for does not exist on the real detector
    assert not hasattr(EVTaperDetector, "get_taper_data")
    tree = ast.parse(coordinator_source())
    names = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "get_taper_data" not in names
    stores = [n for n in ast.walk(tree) if isinstance(n, ast.Constant)
              and n.value == "_last_taper_per_charger"]
    assert stores, "each charger's taper result is kept for its block"
