"""(#1523) The cycle with its real store: what is saved when a part fails.

The real cycle on the cycle rig with a real ``SEMStorage`` over a disk
kept in memory. Proves: a memo that cannot be read is left out and the
rest of the state is still saved; drift rows, COP samples and the last
Legionella run reach the store; an expired plan override is taken off
the disk too; a stored flow snapshot or forecast ledger that cannot be
read costs a debug line or an empty ledger, never the first cycle.
"""
from __future__ import annotations

import dataclasses
import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator import (
    plan_override,
    storage as storage_mod,
)
from custom_components.solar_energy_management.coordinator.forecast_ledger import (
    ForecastLedger,
)
from custom_components.solar_energy_management.devices.hot_water_controller import (
    HotWaterController,
)

from .test_1523_cov_coord_cycle_faults import (
    LOGGER_NAME,
    assert_cycle_ran,
    fail,
    lines,
    make_rig,
)


@pytest.fixture
def rig(monkeypatch):
    """A rig whose coordinator loads and saves through a real SEMStorage."""
    disk: dict[str, str] = {}

    class _Store:
        def __init__(self, hass: Any, version: int, key: str, *args: Any,
                     **kwargs: Any) -> None:
            self.key = key

        async def async_load(self) -> Any:
            raw = disk.get(self.key)
            return json.loads(raw) if raw else None

        async def async_save(self, data: Any) -> None:
            disk[self.key] = json.dumps(data, default=str)

        def async_delay_save(self, *args: Any, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(storage_mod, "Store", _Store)
    rig = make_rig()
    rig.coord.config_entry = SimpleNamespace(
        entry_id="e1", options={}, data={}, title="SEM")
    return rig


def _raise_value_error(*args: Any, **kwargs: Any) -> Any:
    raise ValueError("no memo")


async def test_memos_that_cannot_be_read_are_left_out_and_the_rest_is_saved(
        rig, monkeypatch):
    await rig.tick()
    storage = rig.coord._storage
    assert storage is not None
    for name in ("_step_down_memos", "_setpoint_memos", "_season_memos",
                 "_drift_memos"):
        monkeypatch.setattr(rig.coord, name, _raise_value_error)
    rig.coord._cop_learn_states = {"heat_pump": {"samples": [1]}}
    monkeypatch.setattr(storage, "set_cop_learn_state", _raise_value_error)
    saves: list[int] = []
    save = storage.async_save_daily_throttled

    async def _save() -> None:
        saves.append(1)
        await save()

    monkeypatch.setattr(storage, "async_save_daily_throttled", _save)
    storage._daily_data.pop("flow_accumulator", None)

    result = await rig.tick()

    assert_cycle_ran(result)
    assert saves == [1]
    # what comes before the failing memos is in the store
    assert "flow_accumulator" in storage._daily_data
    assert storage.get_cop_learn_state() == {}


async def test_drift_rows_and_cop_samples_are_merged_into_the_store(
        rig, monkeypatch):
    await rig.tick()
    storage = rig.coord._storage
    storage.set_drift_state({"old_unit": {"rows": [1]}})
    storage.set_cop_learn_state({"old_unit": {"samples": [2]}})
    monkeypatch.setattr(rig.coord, "_drift_memos",
                        lambda: {"heat_pump": {"rows": [3]}})
    rig.coord._cop_learn_states = {"heat_pump": {"samples": [4]}}

    await rig.tick()

    # a unit not built this run keeps what was stored for it
    assert storage.get_drift_state() == {
        "old_unit": {"rows": [1]}, "heat_pump": {"rows": [3]}}
    assert storage.get_cop_learn_state() == {
        "old_unit": {"samples": [2]}, "heat_pump": {"samples": [4]}}


async def test_the_last_legionella_run_and_its_length_are_saved(rig):
    rig.hass.states.set("switch.boiler", "off")
    rig.hass.states.set("sensor.boiler_temp", "48.0")
    tank = HotWaterController(
        hass=rig.hass, entity_id="switch.boiler",
        temperature_entity_id="sensor.boiler_temp",
        solar_target_temp=55.0, rated_power=3000.0)
    rig.coord._surplus_controller.register_device(tank)
    ran_at = dt_util.now() - timedelta(hours=3)
    tank._last_legionella_time = ran_at
    tank._legionella_last_run_h = 2.5

    await rig.tick()

    storage = rig.coord._storage
    assert storage.get_legionella_time() == ran_at.isoformat()
    assert storage.get_legionella_run_hours() == 2.5


async def test_a_legionella_time_that_cannot_be_saved_costs_nothing(
        rig, monkeypatch):
    rig.hass.states.set("switch.boiler", "off")
    rig.hass.states.set("sensor.boiler_temp", "48.0")
    tank = HotWaterController(
        hass=rig.hass, entity_id="switch.boiler",
        temperature_entity_id="sensor.boiler_temp",
        solar_target_temp=55.0, rated_power=3000.0)
    rig.coord._surplus_controller.register_device(tank)
    await rig.tick()
    tank._last_legionella_time = dt_util.now() - timedelta(hours=3)
    calls = fail(monkeypatch, rig.coord._storage, "set_legionella_time",
                 ValueError("bad time"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert rig.coord._storage.get_legionella_time() is None


async def test_an_expired_plan_override_is_taken_off_the_disk_too(rig):
    await rig.tick()
    storage = rig.coord._storage
    now = dt_util.now()
    live = plan_override.set_override(
        {}, "boiler", plan_override.ACTIONS[0], now + timedelta(hours=1), now)
    storage.set_plan_overrides(plan_override.serialize(live))
    assert "boiler" in storage.get_plan_overrides()
    rig.coord._plan_overrides = {
        "boiler": dataclasses.replace(
            live["boiler"], expires_at=now - timedelta(minutes=1))}

    await rig.tick()

    assert rig.coord._plan_overrides == {}
    assert storage.get_plan_overrides() == {}


async def test_a_flow_snapshot_that_cannot_be_restored_is_a_debug_line(
        rig, monkeypatch, caplog):
    calls = fail(monkeypatch, rig.coord._flow_calculator,
                 "restore_flow_accumulator_state", ValueError("old shape"))
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "Flow accumulator restore skipped: old shape" in lines(caplog, logging.DEBUG)


async def test_a_stored_forecast_ledger_that_cannot_be_read_starts_empty(
        rig, monkeypatch):
    calls = fail(monkeypatch, storage_mod.SEMStorage, "get_forecast_ledger_state",
                 RuntimeError("bad store"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    ledger = rig.coord._forecast_ledger
    assert isinstance(ledger, ForecastLedger)
    assert ledger.settled_samples(1) == 0
    assert ledger.settled_samples(2) == 0
