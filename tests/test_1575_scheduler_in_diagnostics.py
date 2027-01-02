"""#1575 — the diagnostics download carries the night charge plan.

Two fixes for one night's extra grid charges were built on guesses: the
download held only the scheduler's ``enabled`` and ``state``. Now it also
holds the verdict in force, the night it belongs to, the numbers the last
plan counted from, the plan's gate for the battery and the last battery
command. Read only: nothing here changes what SEM decides or sends.
"""
import json
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    DecisionLog,
    note_command,
)
from custom_components.solar_energy_management.coordinator.energy_plan_actuation import (
    PlanGate,
)
from custom_components.solar_energy_management.diagnostics import (
    async_get_config_entry_diagnostics,
)

SCHED_DT = ("custom_components.solar_energy_management.coordinator."
            "battery_charge_scheduler.dt_util")
KEYS = ("verdict", "night", "inputs", "last_evaluation", "plan_gate",
        "last_command")


@pytest.fixture
def mock_hass(tmp_path):
    hass = MagicMock()
    hass.config = MagicMock()
    hass.config.config_dir = str(tmp_path)

    async def _executor(func, *args, **kwargs):
        return func(*args, **kwargs)
    hass.async_add_executor_job = _executor
    return hass


@pytest.fixture
def entry():
    entry = MagicMock()
    entry.entry_id = "test_entry_1575"
    entry.version = 1
    entry.title = "Solar Energy Management"
    entry.domain = "solar_energy_management"
    entry.data = {}
    entry.options = {}
    return entry


def _at(hour, minute=0):
    return dt_util.now().replace(hour=hour, minute=minute, second=0,
                                 microsecond=0)


def _scheduler():
    return BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        enabled=True, battery_capacity_kwh=15.0,
        battery_usable_capacity_kwh=14.25, usable_capacity_explicit=True,
        battery_max_charge_power_w=8000.0, min_deficit_kwh=2.0,
        max_target_soc=95.0, trigger_hour=22, planning_window_hours=9))


def _evaluate(s, now, soc=55.0, need=13.6):
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = now
        return s.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=need, off_peak_rate=0.10,
            peak_rate=0.40, forecast_available=False)


def _coordinator(sched, log=None, gate=None):
    coord = MagicMock()
    coord.last_update_success = True
    coord.update_interval = timedelta(seconds=10)
    coord._observer_mode = False
    coord._load_manager = None
    coord._energy_dashboard_config = None
    coord.config = {}
    coord.data = {}
    coord._battery_charge_scheduler = sched
    coord._battery_adapters = {}
    coord._last_battery_decisions = {}
    coord.decision_log = log
    coord._plan_gate_now = MagicMock(return_value=gate or PlanGate())
    return coord


async def _scheduler_section(mock_hass, entry, coord):
    entry.runtime_data = coord
    mock_hass.data = {"solar_energy_management": {entry.entry_id: coord}}
    out = await async_get_config_entry_diagnostics(mock_hass, entry)
    sec = out["battery_control"]["scheduler"]
    json.dumps(sec)  # this section is JSON as it stands
    return sec


async def test_the_section_carries_the_plan_after_an_evaluation(
        mock_hass, entry):
    s = _scheduler()
    _evaluate(s, _at(22))
    log = DecisionLog()
    note_command(None, kind="battery", device_id="b1", verb="force_charge",
                 value=8000.0, reason_code="night_charge",
                 text="charging", log=log)
    gate = PlanGate(covered=True, in_block=True, block_power_w=8000.0,
                    next_block_start=_at(23))
    sec = await _scheduler_section(
        mock_hass, entry, _coordinator(s, log, gate))
    assert sec["enabled"] is True and sec["state"] == "scheduled"
    v = sec["verdict"]
    assert v["state"] == "scheduled" and v["target_soc"] == pytest.approx(95.0)
    assert v["planned_charge_kwh"] > 0 and v["reason"] is not None
    assert v["made_at"] is not None
    n = sec["night"]
    assert n["anchor_soc"] == 55.0 and n["window"] and n["anchor_at"]
    assert sec["inputs"]["usable_capacity_kwh"] == 14.25
    assert sec["inputs"]["min_deficit_kwh"] == 2.0
    assert sec["inputs"]["max_target_soc"] == 95.0
    assert sec["inputs"]["level_at_last_plan"] == 55.0
    assert sec["plan_gate"]["in_block"] is True
    assert sec["plan_gate"]["block_power_w"] == 8000.0
    assert sec["plan_gate"]["next_block_start"] == _at(23).isoformat()
    cmd = sec["last_command"]
    assert cmd["reason_code"] == "night_charge" and cmd["time"]
    assert "device_id" not in cmd and "name" not in cmd


async def test_an_open_job_shows_in_the_night_part(mock_hass, entry):
    s = _scheduler()
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = _at(22)
        s.evaluate(current_soc=55.0, forecast_tomorrow_kwh=0.0,
                   expected_consumption_kwh=13.6, off_peak_rate=0.10,
                   peak_rate=0.40, forecast_available=False)
        snap = s.diagnostics_snapshot()
    assert snap["night"]["job_open"] is True
    assert snap["night"]["job_target"] == pytest.approx(95.0)


async def test_a_scheduler_that_never_evaluated_gives_nulls(mock_hass, entry):
    sec = await _scheduler_section(
        mock_hass, entry, _coordinator(_scheduler(), DecisionLog()))
    assert set(KEYS) <= set(sec)
    assert sec["verdict"]["made_at"] is None
    assert sec["verdict"]["reason"] is None
    assert sec["night"]["anchor_soc"] is None
    assert sec["night"]["job_open"] is False
    assert sec["inputs"]["level_at_last_plan"] is None
    assert sec["last_evaluation"] is None
    assert sec["last_command"] is None
    assert sec["plan_gate"]["covered"] is False


async def test_no_scheduler_gives_nulls_not_an_error(mock_hass, entry):
    sec = await _scheduler_section(mock_hass, entry, _coordinator(None))
    assert sec["enabled"] is None
    assert all(sec[k] is None for k in
               ("verdict", "night", "inputs", "last_evaluation"))


async def test_a_getter_that_raises_does_not_break_the_download(
        mock_hass, entry):
    s = _scheduler()
    s.diagnostics_snapshot = MagicMock(side_effect=RuntimeError("boom"))
    coord = _coordinator(s, DecisionLog())
    coord._plan_gate_now = MagicMock(side_effect=RuntimeError("boom"))
    coord.decision_log = MagicMock()
    coord.decision_log.records.side_effect = RuntimeError("boom")
    sec = await _scheduler_section(mock_hass, entry, coord)
    assert sec["enabled"] is True
    assert all(sec[k] is None for k in KEYS)


async def test_nothing_private_is_added(mock_hass, entry):
    s = _scheduler()
    _evaluate(s, _at(22))
    log = DecisionLog()
    note_command(None, kind="battery", device_id="sensor.secret_pack",
                 verb="force_charge", value=1.0, reason_code="night_charge",
                 text="x", name="My Pack", log=log)
    sec = await _scheduler_section(mock_hass, entry, _coordinator(s, log))
    blob = json.dumps(sec)
    assert "secret_pack" not in blob and "My Pack" not in blob
    assert "latitude" not in blob and "entity" not in blob
