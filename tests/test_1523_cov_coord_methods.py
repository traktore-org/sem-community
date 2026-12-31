"""(#1523) Coordinator methods called on a real coordinator, outside a cycle.

Proves: Today's Plan rows read both peak-time forms and skip a peak they
cannot read; a re-plan request sets its flag; a broken plan stash restores
nothing; only the tariff mode defers to cheap hours; an old per-charger
day store is read; a junk charger entry is skipped; runtime facts survive
a failing store; load management that cannot start leaves no manager; the
version falls back when the manifest cannot be read.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management import load_management as lm_shim
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.devices.base import (
    DeviceControlMode,
)
from custom_components.solar_energy_management.devices.hot_water_controller import (
    HotWaterController,
)
from custom_components.solar_energy_management.features import shed_ledger

from .test_1523_cov_coord_cycle_faults import CHARGER, LOGGER_NAME, make_rig


@pytest.fixture
def coord() -> SEMCoordinator:
    return make_rig().coord


def _raises(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("boom")


# ── Today's Plan rows ────────────────────────────────────────────────


def _with_tank(coord: SEMCoordinator) -> HotWaterController:
    tank = HotWaterController(
        hass=coord.hass, entity_id="switch.boiler", rated_power=3000.0)
    tank.control_mode = DeviceControlMode.SURPLUS
    coord._surplus_controller.register_device(tank)
    return tank


def test_plan_rows_place_a_waiting_load_at_a_clock_time_peak(coord):
    tank = _with_tank(coord)
    now = dt_util.now().replace(hour=8, minute=0, second=0, microsecond=0)

    rows = coord._device_run_rows(now, "13:30")

    assert rows == [{"name": tank.name, "done": False,
                     "when": now.replace(hour=13, minute=30)}]


def test_plan_rows_read_an_iso_peak_in_the_local_zone(coord):
    _with_tank(coord)
    now = dt_util.now().replace(hour=8, minute=0, second=0, microsecond=0)
    peak_utc = now.replace(hour=13, minute=30).astimezone(dt_util.UTC)

    rows = coord._device_run_rows(now, peak_utc.isoformat())

    assert len(rows) == 1
    when = rows[0]["when"]
    assert when == now.replace(hour=13, minute=30)
    assert when.utcoffset() == now.utcoffset()


def test_plan_rows_leave_out_a_load_whose_peak_cannot_be_read(coord):
    _with_tank(coord)
    now = dt_util.now().replace(hour=8, minute=0, second=0, microsecond=0)
    assert coord._device_run_rows(now, "ab:cd") == []


def test_plan_rows_are_empty_without_a_surplus_controller(coord, monkeypatch):
    monkeypatch.setattr(coord, "_surplus_controller", None)
    assert coord._device_run_rows(dt_util.now(), "13:30") == []


# ── plan state ───────────────────────────────────────────────────────


def test_a_replan_request_sets_the_flag_the_next_tick_reads(coord):
    assert not getattr(coord, "_manual_replan_requested", False)
    coord.request_replan()
    assert coord._manual_replan_requested is True


def test_a_broken_plan_stash_restores_nothing(coord, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    before = getattr(coord, "_energy_plan", None)

    coord._restore_energy_plan({
        "plan": {"computed_at": "2026-12-30T22:00:00+01:00"},
        "period": "the night before",
    })

    assert "energy plan restore skipped" in caplog.text
    assert getattr(coord, "_energy_plan", None) is before


# ── charger settings ─────────────────────────────────────────────────


def test_only_the_tariff_mode_defers_to_cheap_hours(coord):
    assert coord._mode_uses_tariff({**CHARGER, "charge_mode": "solar_plus_cheap"}) is True
    assert coord._mode_uses_tariff({**CHARGER, "charge_mode": "solar_only"}) is False


def test_an_old_per_charger_day_store_gives_every_charger_its_date(coord):
    coord._restore_per_charger_daily(
        {"values": {"a": 1.5, "b": 2.0}, "date": "2026-12-30"})
    assert coord._daily_ev_per_charger == {"a": 1.5, "b": 2.0}
    assert coord._daily_ev_per_charger_date == {"a": "2026-12-30", "b": "2026-12-30"}


def test_a_per_charger_day_store_without_a_date_restores_none(coord):
    coord._restore_per_charger_daily({"values": {"a": 1.5}, "date": None})
    assert coord._daily_ev_per_charger == {"a": 1.5}
    assert coord._daily_ev_per_charger_date == {}


def test_calendar_slots_are_made_when_they_are_missing(coord):
    coord._daily_ev_per_charger_cal = None
    slots = coord._charger_calendar_slots()
    assert slots == {}
    assert coord._daily_ev_per_charger_cal is slots


def test_a_day_carry_for_a_charger_without_a_slot_changes_nothing(coord):
    coord._daily_ev_per_charger_cal = {}
    coord._charger_calendar_day_carry("nobody")
    assert coord._daily_ev_per_charger_cal == {}


def test_a_junk_charger_entry_is_skipped_by_the_own_counter_lookup(coord):
    coord.config["ev_chargers"] = [
        "junk",
        {"id": "wb", "ev_total_energy_sensor": "sensor.wb_total"},
    ]
    coord.config.pop("ev_total_energy_sensor", None)

    assert coord._own_ev_counters() == {"wb": "sensor.wb_total"}


# ── the grid sign ────────────────────────────────────────────────────


def test_a_declared_grid_direction_is_never_turned_by_the_balance_check(
        coord, monkeypatch):
    coord.hass.states.set("sensor.solar", 0)
    coord.hass.states.set("sensor.grid", 3000)        # 3 kW out, nothing in
    power = coord._sensor_reader.read_power()
    reader = coord._sensor_reader
    assert reader.grid_sign_user_override is False
    monkeypatch.setattr(reader, "grid_read_is_pair", lambda: False)
    monkeypatch.setattr(reader, "grid_sign_fixed", lambda: None)
    monkeypatch.setattr(reader, "grid_sign_declared", lambda: True)
    coord._negative_balance_count = 17              # one more would act

    assert coord._check_sign_flip(power) is False
    assert coord._negative_balance_count == 17


# ── runtime facts ────────────────────────────────────────────────────


class _BrokenStore:
    """The store's capability methods, all failing."""

    def get_capability_verdicts(self) -> dict[str, bool]:
        raise RuntimeError("no store")

    def set_capability_verdict(self, name: str, value: bool) -> bool:
        raise RuntimeError("no store")


def test_runtime_facts_survive_a_store_that_fails(coord, monkeypatch):
    monkeypatch.setattr(coord, "_storage", _BrokenStore())
    monkeypatch.setattr(
        SEMCoordinator, "_live_runtime_facts",
        lambda self: {"solar_forecast": True, "export_limit": None})

    assert coord._runtime_facts() == {"solar_forecast": True, "export_limit": None}


def test_a_changed_capability_is_saved_with_the_next_write_when_no_task_starts(
        coord, monkeypatch):
    saved: list[tuple[str, bool]] = []

    class _Store:
        def get_capability_verdicts(self) -> dict[str, bool]:
            return {"export_limit": False}

        def set_capability_verdict(self, name: str, value: bool) -> bool:
            saved.append((name, value))
            return True

        def async_save_energy_now(self) -> Any:
            return "save"

    monkeypatch.setattr(coord, "_storage", _Store())
    monkeypatch.setattr(
        SEMCoordinator, "_live_runtime_facts",
        lambda self: {"solar_forecast": True, "export_limit": None})
    coord.hass.async_create_task.side_effect = RuntimeError("loop closed")

    facts = coord._runtime_facts()

    assert saved == [("solar_forecast", True)]
    coord.hass.async_create_task.assert_called_once_with("save")
    # the live hit, and the stored answer where nothing was asked
    assert facts == {"solar_forecast": True, "export_limit": False}


class _Frozen:
    """A stand-in that cannot remember a miss streak."""

    __slots__ = ()


def test_a_capability_miss_on_a_host_without_memory_is_never_confirmed():
    confirm = SEMCoordinator._confirmed_capability
    assert confirm(_Frozen(), "solar_forecast", False, 0.0) is None
    assert confirm(_Frozen(), "solar_forecast", True, 0.0) is True
    assert confirm(_Frozen(), "solar_forecast", None, 0.0) is None


# ── load management start ────────────────────────────────────────────


async def test_load_management_that_cannot_start_leaves_no_manager(
        coord, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    coord.config["load_management_enabled"] = True
    monkeypatch.setattr(lm_shim, "LoadManagementCoordinator", _raises)

    await coord.async_initialize_load_management(SimpleNamespace(entry_id="e1"))

    assert coord._load_manager is None
    assert "Failed to initialize load management: boom" in caplog.text


class _Recovery:
    """Stands in for shed_ledger.OrphanRecovery."""

    found = True

    def __init__(self, hass: Any, observer: Any = False) -> None:
        self.hass = hass

    async def async_start(self) -> bool:
        if self.found is None:
            raise RuntimeError("no ledger")
        return bool(self.found)


@pytest.mark.parametrize(
    ("found", "kept"), [(True, True), (False, False), (None, False)])
async def test_with_load_management_off_shed_loads_are_still_put_back(
        coord, monkeypatch, caplog, found, kept):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    coord.config["load_management_enabled"] = False
    coord._shed_orphans = None
    monkeypatch.setattr(_Recovery, "found", found)
    monkeypatch.setattr(shed_ledger, "OrphanRecovery", _Recovery)

    await coord.async_initialize_load_management(SimpleNamespace(entry_id="e1"))

    assert isinstance(coord._shed_orphans, _Recovery) is kept
    assert ("Shed recovery could not start: no ledger" in caplog.text) is (found is None)
    assert coord._load_manager is None


# ── version ──────────────────────────────────────────────────────────


def test_the_version_falls_back_when_the_manifest_cannot_be_read(monkeypatch):
    monkeypatch.setattr(SEMCoordinator, "_version_cache", None)

    def _no_file(*args: Any, **kwargs: Any) -> Any:
        raise OSError("gone")

    with monkeypatch.context() as patched:
        patched.setattr("builtins.open", _no_file)
        assert SEMCoordinator._get_version() == "0.0.0"
    # and the answer is kept for the session
    assert SEMCoordinator._version_cache == "0.0.0"
