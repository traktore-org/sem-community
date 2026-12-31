"""(#1523) A helper that fails never costs the update cycle.

The real cycle runs on the cycle rig with one real charger. One helper at
a time is made to fail. Proves: the cycle still returns its data, the
failing helper was really called, and the line SEM writes about it is the
one in the code, at its level.
"""
from __future__ import annotations

import inspect
import logging
from typing import Any

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.solar_energy_management.coordinator import (
    charger_owner,
    coordinator as coordinator_mod,
    day_ledger,
)

from .cycle_rig import CycleRig

LOGGER_NAME = coordinator_mod._LOGGER.name

WIRED = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "ev_power_sensor": "sensor.ev",
    "battery_capacity_kwh": 15.0,
    "battery_reserve_soc": 20,
}

CID = "keba1"
CHARGER = {
    "id": CID,
    "name": "KEBA P30",
    "ev_min_current": 6,
    "ev_max_current": 16,
    "ev_phases": 3,
    "ev_voltage": 230,
    "charger_service": "keba.set_current",
    "ev_power_sensor": "sensor.ev",
    "charge_mode": "solar_only",
}

STATES = {"sensor.solar": 5000, "sensor.grid": 2000, "sensor.batt": 0,
          "sensor.soc": 60, "sensor.ev": 0}


def make_rig(config: dict[str, Any] | None = None,
             states: dict[str, Any] | None = None,
             charger: dict[str, Any] | None = None) -> CycleRig:
    return CycleRig(config={**WIRED, **(config or {})},
                    chargers=[{**CHARGER, **(charger or {})}],
                    states={**STATES, **(states or {})})


def fail(monkeypatch, owner: Any, name: str, exc: BaseException) -> list[int]:
    """Make ``owner.name`` raise ``exc``; the list counts its calls."""
    calls: list[int] = []
    if inspect.iscoroutinefunction(getattr(owner, name)):
        async def boom(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            raise exc
    else:
        def boom(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            raise exc
    monkeypatch.setattr(owner, name, boom)
    return calls


def lines(caplog, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.name == LOGGER_NAME and r.levelno == level]


def assert_cycle_ran(result: Any) -> None:
    assert isinstance(result, dict)
    assert result["solar_power"] == 5000
    assert "power_snapshot" in result


#: where the helper lives, its name, what it raises, the level and the line
LOGGED = [
    ("coord", "_sweep_orphan_repairs", RuntimeError("boom"),
     logging.DEBUG, "orphan repair sweep failed"),
    ("reader", "report_unsourced_power", RuntimeError("boom"),
     logging.DEBUG, "missing power sensor report failed"),
    ("coord", "_async_refresh_calendar_departures", RuntimeError("boom"),
     logging.DEBUG, "Calendar departure refresh failed: boom"),
    ("coord", "_grid_co2_reading", RuntimeError("boom"),
     logging.DEBUG, "Grid CO2 read failed: boom"),
    ("coord", "_maybe_refresh_co2_forecast", RuntimeError("boom"),
     logging.DEBUG, "Grid CO2 forecast read failed: boom"),
    ("coord", "_stage_device_tariffs", RuntimeError("boom"),
     logging.DEBUG, "device tariff staging skipped"),
    ("coord", "_check_module_growth", RuntimeError("boom"),
     logging.DEBUG, "#996 module growth check failed"),
    ("coord", "_device_tariff_books", RuntimeError("boom"),
     logging.DEBUG, "device tariff books skipped"),
    ("coord", "_feed_wpa_learner", RuntimeError("boom"),
     logging.DEBUG, "wpa learner feed skipped"),
    ("coord", "_surface_phase_verdict", RuntimeError("boom"),
     logging.DEBUG, "phase verdict skipped"),
    ("coord", "_check_battery_picks", RuntimeError("boom"),
     logging.DEBUG, "battery picks not checked"),
    ("coord", "_put_back_retired_charge_cap", RuntimeError("boom"),
     logging.DEBUG, "retired charge cap: put-back failed"),
    ("coord", "_run_battery_pipeline", HomeAssistantError("no service"),
     logging.ERROR, "Battery pipeline service failed: no service"),
    ("coord", "_run_battery_pipeline", RuntimeError("boom"),
     logging.WARNING, "Battery pipeline error: boom"),
    ("owner", "after_charger_cycle", RuntimeError("boom"),
     logging.ERROR, f"phase guard hand-back record failed for {CID}: boom"),
    ("owner", "fleet_step", RuntimeError("boom"),
     logging.ERROR, "phase guard hand-back failed: boom"),
    # the analytics phases of the same cycle
    ("mod", "available_forecast", ValueError("bad forecast"),
     logging.DEBUG, "Forecast data parsing error: bad forecast"),
    ("coord", "_record_forecast_horizons", KeyError("d2"),
     logging.WARNING, "forecast ledger update skipped (KeyError)"),
    ("tracker", "update", ValueError("boom"),
     logging.DEBUG, "Forecast tracker update failed: boom"),
    ("tariff", "get_tariff_data", ValueError("no price"),
     logging.DEBUG, "Tariff read failed: no price"),
    ("coord", "_apply_vacation_mode", RuntimeError("boom"),
     logging.DEBUG, "Vacation mode apply failed: boom"),
    ("coord", "_stamp_outdoor_outlook", RuntimeError("boom"),
     logging.DEBUG, "Outdoor outlook stamp failed: boom"),
    ("surplus", "update", ValueError("boom"),
     logging.DEBUG, "Surplus controller update failed: boom"),
    ("time", "get_current_meter_day_sunrise_based", AttributeError("boom"),
     logging.DEBUG, "Device runtime update failed: boom"),
    ("pv", "update", ValueError("boom"),
     logging.DEBUG, "PV analytics update failed: boom"),
    ("assistant", "analyze", ValueError("boom"),
     logging.DEBUG, "Energy assistant update failed: boom"),
    ("coord", "_feed_cop_learners", RuntimeError("boom"),
     logging.DEBUG, "COP learner failed"),
    ("predictor", "observe", ValueError("boom"),
     logging.DEBUG, "Predictor observation failed: boom"),
    ("coord", "_record_source_ledgers", RuntimeError("boom"),
     logging.DEBUG, "source ledgers skipped"),
    ("day_ledger", "rate_runs", RuntimeError("boom"),
     logging.DEBUG, "Tariff rate runs failed (#1390): boom"),
]


def _owner_of(rig: CycleRig, where: str) -> Any:
    return {
        "coord": rig.coord,
        "reader": rig.coord._sensor_reader,
        "owner": charger_owner,
        "mod": coordinator_mod,
        "day_ledger": day_ledger,
        "tracker": rig.coord._forecast_tracker,
        "tariff": rig.coord._tariff_provider,
        "surplus": rig.coord._surplus_controller,
        "time": rig.coord.time_manager,
        "pv": rig.coord._pv_analyzer,
        "assistant": rig.coord._energy_assistant,
        "predictor": rig.coord._predictor,
    }[where]


@pytest.mark.parametrize(
    ("where", "name", "exc", "level", "line"), LOGGED,
    ids=[f"{c[1]}-{type(c[2]).__name__}" for c in LOGGED])
async def test_a_failing_helper_is_logged_and_the_cycle_goes_on(
        monkeypatch, caplog, where, name, exc, level, line):
    rig = make_rig()
    await rig.tick()
    calls = fail(monkeypatch, _owner_of(rig, where), name, exc)
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    result = await rig.tick()

    assert calls, f"{name} was never called: nothing was proven"
    assert_cycle_ran(result)
    assert any(line in text for text in lines(caplog, level)), (
        lines(caplog, level))
