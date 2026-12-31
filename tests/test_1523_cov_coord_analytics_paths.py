"""(#1523) The analytics phases of the cycle: branches no test took.

The real cycle on the cycle rig. Proves: the weather entity SEM reads is
never a ``weather.forecast_*`` one; a KEBA whose failsafe SEM does not arm
gets its Repair while the failsafe reads on and loses it when it reads
off; a half-wired SG-Ready heat pump, a contact with no value and a dark
relay each file their Repair; the same for a dark hot-water switch and
thermometer; a real tank's Legionella and heating checks file and clear
theirs, and a failing check costs a debug line, never the cycle.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    heat_cost,
    repair_issues as ri,
    spendable_budget as spendable_budget_mod,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
)
from custom_components.solar_energy_management.devices.hot_water_controller import (
    HotWaterController,
)

from .test_1523_cov_coord_cycle_faults import (
    CHARGER,
    LOGGER_NAME,
    assert_cycle_ran,
    fail,
    lines,
    make_rig,
)

LONG_AGO_S = 10_000.0


def _debug(caplog) -> None:
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)


def _record(monkeypatch, name: str) -> MagicMock:
    """Stand in for one Repair helper and keep its calls."""
    recorder = MagicMock(name=name)
    monkeypatch.setattr(ri, name, recorder)
    return recorder


def _all_states(monkeypatch, rig, by_domain: dict[str, list[Any]]) -> None:
    monkeypatch.setattr(
        rig.hass.states, "async_all",
        lambda domain=None: list(by_domain.get(domain, [])))


# ── weather ──────────────────────────────────────────────────────────


async def test_the_forecast_tracker_never_reads_a_weather_forecast_entity(
        monkeypatch):
    rig = make_rig()
    _all_states(monkeypatch, rig, {"weather": [
        SimpleNamespace(entity_id="weather.forecast_home", state="sunny"),
        SimpleNamespace(entity_id="weather.home", state="cloudy"),
        SimpleNamespace(entity_id="weather.other", state="rainy"),
    ]})
    seen: list[Any] = []
    update = rig.coord._forecast_tracker.update

    def _update(forecast_kwh: Any, solar_kwh: Any, weather: Any, **kwargs: Any) -> Any:
        seen.append(weather)
        return update(forecast_kwh, solar_kwh, weather, **kwargs)

    monkeypatch.setattr(rig.coord._forecast_tracker, "update", _update)

    await rig.tick()

    assert seen == ["cloudy"]


# ── KEBA failsafe SEM does not arm ───────────────────────────────────


def _failsafe(state: str) -> dict[str, list[Any]]:
    return {"binary_sensor": [SimpleNamespace(
        entity_id="binary_sensor.keba_p30_failsafe_mode", state=state)]}


async def test_an_unarmed_keba_with_its_failsafe_on_gets_the_repair(monkeypatch):
    rig = make_rig(config={"keba_arm_failsafe": False})
    raised = _record(monkeypatch, "raise_keba_failsafe_active")
    cleared = _record(monkeypatch, "clear_keba_failsafe_active")

    _all_states(monkeypatch, rig, _failsafe("on"))
    await rig.tick()
    raised.assert_called_once_with(rig.hass, charger_name=CHARGER["name"])
    cleared.assert_not_called()

    _all_states(monkeypatch, rig, _failsafe("off"))
    await rig.tick()
    cleared.assert_called_once_with(rig.hass)
    assert raised.call_count == 1


async def test_an_unreadable_failsafe_holds_the_repair_as_it_is(monkeypatch):
    rig = make_rig(config={"keba_arm_failsafe": False})
    raised = _record(monkeypatch, "raise_keba_failsafe_active")
    cleared = _record(monkeypatch, "clear_keba_failsafe_active")
    _all_states(monkeypatch, rig, _failsafe("unavailable"))

    await rig.tick()

    raised.assert_not_called()
    cleared.assert_not_called()


async def test_no_keba_charger_clears_a_stale_failsafe_repair(monkeypatch):
    rig = make_rig(config={"keba_arm_failsafe": False},
                   charger={"charger_service": "easee.set_charger_dynamic_limit"})
    raised = _record(monkeypatch, "raise_keba_failsafe_active")
    cleared = _record(monkeypatch, "clear_keba_failsafe_active")
    _all_states(monkeypatch, rig, _failsafe("on"))

    await rig.tick()

    raised.assert_not_called()
    cleared.assert_called_once_with(rig.hass)


async def test_a_failing_failsafe_check_is_a_debug_line(monkeypatch, caplog):
    rig = make_rig(config={"keba_arm_failsafe": False})
    calls = fail(monkeypatch, ri, "detect_keba_failsafe_state", RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "KEBA failsafe repair check failed: boom" in lines(caplog, logging.DEBUG)


# ── heat pump wiring ─────────────────────────────────────────────────


def _heat_pump(rig: Any) -> HeatPumpController:
    return HeatPumpController(
        rig.hass, relay1_entity_id="switch.sg1", relay2_entity_id="switch.sg2")


@pytest.mark.parametrize(
    ("config", "status"),
    [
        ({"heat_pump_relay1_entity": "switch.sg1"}, "partial_sg_ready_only_relay1"),
        ({"heat_pump_relay2_entity": "switch.sg2"}, "partial_sg_ready_only_relay2"),
    ],
)
async def test_one_sg_ready_relay_alone_is_partial_and_gets_a_repair(
        monkeypatch, config, status):
    rig = make_rig(config=config, states={"switch.sg1": "off", "switch.sg2": "off"})
    partial = _record(monkeypatch, "raise_heat_pump_partial_sg_ready")
    cleared = _record(monkeypatch, "clear_heat_pump_partial_sg_ready")

    result = await rig.tick()

    assert result["heat_pump_registration_status"] == status
    partial.assert_called_once_with(rig.hass)
    cleared.assert_not_called()


@pytest.mark.parametrize(
    ("config", "status"),
    [
        ({"heat_pump_relay1_entity": "switch.sg1",
          "heat_pump_relay2_entity": "switch.sg2",
          "heat_pump_climate_entity": "climate.hp"},
         "registered_sg_ready_and_climate"),
        ({"heat_pump_climate_entity": "climate.hp"}, "registered_climate_only"),
        ({}, "registered_unknown_mode"),
    ],
)
async def test_a_registered_heat_pump_names_how_it_is_wired(
        monkeypatch, config, status):
    rig = make_rig(config=config, states={
        "switch.sg1": "off", "switch.sg2": "off", "climate.hp": "heat"})
    rig.coord._surplus_controller.register_device(_heat_pump(rig))

    result = await rig.tick()

    assert result["heat_pump_registration_status"] == status


async def test_a_heat_pump_price_that_cannot_be_read_gives_no_cost_of_heat(
        monkeypatch):
    rig = make_rig(states={"switch.sg1": "off", "switch.sg2": "off"})
    rig.coord._surplus_controller.register_device(_heat_pump(rig))
    await rig.tick()
    calls = fail(monkeypatch, heat_cost, "heat_pump_price", RuntimeError("boom"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert result["heat_pump_cost_of_heat"] is None


async def test_a_dark_relay_is_timed_and_then_gets_its_repair(monkeypatch):
    rig = make_rig(config={"heat_pump_relay1_entity": "switch.sg1",
                           "heat_pump_relay2_entity": "switch.sg2"},
                   states={"switch.sg2": "off"})      # sg1 does not exist
    raised = _record(monkeypatch, "raise_heat_pump_relay_unavailable")

    await rig.tick()
    tracked = rig.coord._heat_pump_relay_unavailable_since
    assert list(tracked) == ["relay1:switch.sg1"]
    raised.assert_not_called()                 # one dark cycle is no outage

    tracked["relay1:switch.sg1"] -= LONG_AGO_S
    await rig.tick()

    raised.assert_called_once()
    args, kwargs = raised.call_args
    assert args == (rig.hass, "relay1", "switch.sg1")
    assert kwargs["minutes_unavailable"] >= int(LONG_AGO_S // 60)


async def test_a_contact_that_takes_values_and_has_none_gets_a_repair(monkeypatch):
    rig = make_rig(
        config={"heat_pump_relay1_entity": "select.sg1",
                "heat_pump_relay2_entity": "select.sg2",
                "heat_pump_relay2_on_value": "boost",
                "heat_pump_relay2_off_value": "normal"},
        states={"select.sg1": "a", "select.sg2": "normal"})
    missing = _record(monkeypatch, "raise_heat_pump_contact_values_missing")
    cleared = _record(monkeypatch, "clear_heat_pump_contact_values_missing")

    await rig.tick()

    missing.assert_called_once_with(
        rig.hass, contact="relay1", entity_id="select.sg1", missing="ON and OFF")
    cleared.assert_called_once_with(rig.hass, contact="relay2")


async def test_a_failing_heat_pump_repair_sweep_is_a_debug_line(monkeypatch, caplog):
    rig = make_rig()
    calls = fail(monkeypatch, ri, "clear_orphan_heat_pump_relay_repairs",
                 RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "Heat-pump repair tracking failed: boom" in lines(caplog, logging.DEBUG)


# ── hot water wiring ─────────────────────────────────────────────────


async def test_a_dark_hot_water_switch_and_thermometer_get_their_repairs(
        monkeypatch):
    rig = make_rig(config={"hot_water_entity": "switch.boiler",
                           "hot_water_temperature_sensor": "sensor.tank"},
                   states={"switch.boiler": "unavailable"})   # no sensor.tank
    entity = _record(monkeypatch, "raise_hot_water_entity_unavailable")
    sensor = _record(monkeypatch, "raise_hot_water_temperature_sensor_unavailable")
    sensor_back = _record(
        monkeypatch, "clear_hot_water_temperature_sensor_unavailable")

    await rig.tick()
    tracked = rig.coord._hot_water_unavailable_since
    assert sorted(tracked) == ["entity:switch.boiler", "temp_sensor:sensor.tank"]
    entity.assert_not_called()
    sensor.assert_not_called()

    for key in tracked:
        tracked[key] -= LONG_AGO_S
    await rig.tick()
    entity.assert_called_once()
    assert entity.call_args.args == (rig.hass, "switch.boiler")
    assert entity.call_args.kwargs["minutes_unavailable"] >= int(LONG_AGO_S // 60)
    sensor.assert_called_once()
    assert sensor.call_args.args == (rig.hass, "sensor.tank")

    # the thermometer answers again: its Repair goes, its timer too
    rig.hass.states.set("sensor.tank", "48.5")
    await rig.tick()
    sensor_back.assert_called_with(rig.hass, "sensor.tank")
    assert "temp_sensor:sensor.tank" not in tracked


async def test_a_failing_hot_water_repair_sweep_is_a_debug_line(monkeypatch, caplog):
    rig = make_rig()
    calls = fail(monkeypatch, ri, "clear_orphan_hot_water_repairs",
                 RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "Hot-water repair tracking failed: boom" in lines(caplog, logging.DEBUG)


# ── a real tank in the cycle ─────────────────────────────────────────


def _tank_rig(*, stop_at: float | None = None) -> tuple[Any, HotWaterController]:
    rig = make_rig(states={"switch.boiler": "off", "sensor.boiler_temp": "45.0"})
    tank = HotWaterController(
        hass=rig.hass, entity_id="switch.boiler",
        temperature_entity_id="sensor.boiler_temp",
        solar_target_temp=55.0, rated_power=3000.0)
    if stop_at is not None:
        tank.stop_entity, tank.stop_at = "sensor.boiler_temp", stop_at
    rig.coord._surplus_controller.register_device(tank)
    return rig, tank


async def test_a_stop_below_the_legionella_target_is_said_once(monkeypatch):
    rig, tank = _tank_rig(stop_at=53.0)
    raised = _record(monkeypatch, "raise_legionella_below_stop")

    await rig.tick()
    await rig.tick()

    raised.assert_called_once_with(
        rig.hass, "hot_water", name=tank.name, stop_c=53.0,
        target_c=float(tank.legionella_target_temp))
    assert rig.coord._legionella_stop_repair_up is True


async def test_a_tank_maximum_below_the_legionella_target_is_said_once(
        monkeypatch):
    rig, tank = _tank_rig()
    monkeypatch.setattr(tank, "sp_unit_range", lambda entity_id: (30.0, 55.0))
    raised = _record(monkeypatch, "raise_legionella_above_unit_max")

    await rig.tick()
    await rig.tick()

    raised.assert_called_once_with(
        rig.hass, "hot_water", name=tank.name, max_c=55.0,
        target_c=float(tank.legionella_target_temp))
    assert rig.coord._legionella_max_repair_up is True


async def test_heating_that_does_not_warm_files_a_repair_and_warming_clears_it(
        monkeypatch, caplog):
    rig, tank = _tank_rig()
    raised = _record(monkeypatch, "raise_heater_no_rise")
    cleared = _record(monkeypatch, "clear_heater_no_rise")
    tank.heating_fault_temp = 41.5
    _debug(caplog)

    monkeypatch.setattr(tank, "check_heating_works", lambda: True)
    await rig.tick()
    raised.assert_called_once_with(
        rig.hass, "hot_water", name=tank.name,
        minutes=tank.HEAT_CHECK_MINUTES_USED, temp_c=41.5)
    assert (f"{tank.name} drew power for two hours and did not warm"
            in lines(caplog, logging.WARNING))

    monkeypatch.setattr(tank, "check_heating_works", lambda: False)
    await rig.tick()
    cleared.assert_called_once_with(rig.hass, "hot_water")

    # no change: nothing is filed or cleared again
    monkeypatch.setattr(tank, "check_heating_works", lambda: None)
    await rig.tick()
    assert raised.call_count == 1 and cleared.call_count == 1


@pytest.mark.parametrize(
    ("owner", "name", "line"),
    [
        ("tank", "check_legionella_cycle", "Legionella cycle check failed: boom"),
        ("tank", "check_heating_works", "Heating check failed: boom"),
        ("ri", "clear_legionella_below_stop", "Legionella stop repair failed: boom"),
        ("ri", "clear_legionella_above_unit_max", "Legionella max repair failed: boom"),
    ],
)
async def test_a_failing_tank_check_is_a_debug_line(
        monkeypatch, caplog, owner, name, line):
    rig, tank = _tank_rig()
    calls = fail(monkeypatch, tank if owner == "tank" else ri, name,
                 RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert line in lines(caplog, logging.DEBUG)


async def test_a_device_that_cannot_say_its_draw_is_left_out_of_the_baseload(
        monkeypatch, caplog):
    rig, tank = _tank_rig()
    calls = fail(monkeypatch, tank, "observed_power_w", TypeError("no reading"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert not any("Device runtime update failed" in t
                   for t in lines(caplog, logging.DEBUG))
    assert result["true_baseload_power"] >= 0


# ── battery nights ───────────────────────────────────────────────────


async def test_unreadable_sealed_nights_count_as_none():
    def _sealed() -> Any:
        raise TypeError("not ready")

    rig = make_rig()
    rig.coord._battery_night = SimpleNamespace(sealed=_sealed)

    result = await rig.tick()

    assert_cycle_ran(result)
    assert rig.coord._planning_evidence["nights_recorded_raw"] == 0
    assert rig.coord._planning_evidence["battery_last_night_surplus_kwh"] is None


async def test_a_night_that_hit_the_reserve_shows_no_surplus():
    rig = make_rig()
    rig.coord._battery_night = SimpleNamespace(sealed=lambda: [
        {"date": "2026-12-29", "trainable": True, "reserve_hit": True},
        {"date": "2026-12-30", "trainable": False},
    ])

    result = await rig.tick()

    assert_cycle_ran(result)
    evidence = rig.coord._planning_evidence
    assert evidence["nights_recorded_raw"] == 2
    assert evidence["battery_last_night_surplus_kwh"] is None
    assert evidence["battery_last_night_date"] is None


async def test_a_failing_hindsight_sum_shows_no_surplus(monkeypatch):
    """The "last night's surplus" figure is a demonstration: when its sum
    fails, the figure is left out and the budget itself is still made."""
    rig = make_rig()
    rig.coord._battery_night = SimpleNamespace(sealed=lambda: [
        {"date": "2026-12-30", "trainable": True, "soc_start": 80.0,
         "soc_end": 40.0},
    ])
    real = spendable_budget_mod.spendable_budget
    hindsight: list[int] = []

    def _budget(**kwargs: Any) -> Any:
        if kwargs.get("expected_refill_kwh") == 1e9:     # the hindsight call
            hindsight.append(1)
            raise RuntimeError("boom")
        return real(**kwargs)

    monkeypatch.setattr(spendable_budget_mod, "spendable_budget", _budget)

    result = await rig.tick()

    assert hindsight
    assert_cycle_ran(result)
    evidence = rig.coord._planning_evidence
    assert evidence["battery_last_night_surplus_kwh"] is None
    assert evidence["battery_last_night_date"] is None
    assert evidence["nights_recorded_raw"] == 1
