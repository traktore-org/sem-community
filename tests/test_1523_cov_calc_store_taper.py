"""The store and the car's level estimate keep working on bad data (#1523).

Proves, for ``coordinator.storage``:
* a file that fails the check is replaced by defaults, with a warning;
* small writers store what they are given and refuse a record without its
  key;
* a disk that refuses a write is logged, never raised;
* after ``async_close`` nothing is written any more.

And for ``coordinator.ev_taper_detector``:
* a broken session record does not hide a good one;
* the charger's own counter is noted when the car is full, and moved when
  the car takes more afterwards;
* a car with no battery size gets no estimate and no health figure;
* a restart with an unreadable save time does not bring "full" back;
* the history seed says nothing when the recorder cannot answer or holds
  no numbers, and a Repair that cannot be raised or cleared costs nothing.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.solar_energy_management.coordinator import (
    ev_taper_detector as taper_mod,
)
from custom_components.solar_energy_management.coordinator import (
    recorder_history,
    repair_issues,
)
from custom_components.solar_energy_management.coordinator import (
    storage as storage_mod,
)
from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
    EVTaperDetector,
)
from custom_components.solar_energy_management.coordinator.level_memory import (
    SavedLevel,
)
from custom_components.solar_energy_management.coordinator.storage import (
    ENERGY_SAVE_DELAY,
    SEMStorage,
)

STORE_LOG = storage_mod.__name__


# ── storage ───────────────────────────────────────────────────────────────

@pytest.fixture
def stores():
    energy = MagicMock()
    energy.async_load = AsyncMock(return_value=None)
    energy.async_save = AsyncMock()
    energy.async_delay_save = MagicMock()
    daily = MagicMock()
    daily.async_load = AsyncMock(return_value=None)
    daily.async_save = AsyncMock()
    return energy, daily


@pytest.fixture
def storage(stores):
    energy, daily = stores
    hass = MagicMock()
    hass.data = {}
    with patch.object(storage_mod, "Store", side_effect=[energy, daily]):
        st = SEMStorage(hass, "entry")
    return st


class TestLoad:
    async def test_energy_data_that_fails_the_check_starts_fresh(
        self, storage, stores, caplog,
    ):
        stores[0].async_load.return_value = {
            "daily_solar": 12.5, "last_update": 20261231}

        with caplog.at_level(logging.WARNING, logger=STORE_LOG):
            await storage._load_energy_data()

        assert storage._energy_data == storage._get_default_energy_data()
        assert "Invalid last_update type" in caplog.text
        assert "Energy data failed validation, starting fresh" in caplog.text

    async def test_daily_data_that_fails_the_check_starts_fresh(
        self, storage, stores, caplog,
    ):
        stores[1].async_load.return_value = ["not", "a", "table"]

        with caplog.at_level(logging.WARNING, logger=STORE_LOG):
            await storage._load_daily_data()

        assert storage._daily_data == storage._get_default_daily_data()
        assert "Daily data failed validation, starting fresh" in caplog.text


class TestSmallWriters:
    def test_a_finished_car_session_adds_to_the_lifetime_figures(
        self, storage,
    ):
        storage.update_lifetime_ev_stats(10.0, 6.0, 3.0, 1.0, 0.9)
        storage.update_lifetime_ev_stats(5.5, 5.5, 0.0, 0.0, 0.0)

        assert storage.get_lifetime_ev_stats() == {
            "total_energy_kwh": 15.5,
            "total_solar_kwh": 11.5,
            "total_grid_kwh": 3.0,
            "total_battery_kwh": 1.0,
            "total_cost": 0.9,
            "total_sessions": 2,
        }

    def test_the_pv_history_and_the_cop_learner_are_kept(self, storage):
        storage.set_pv_performance_state({"months": [{"month": "2026-11"}]})
        storage.set_cop_learn_state({"heat_pump": {"cop": 3.2}})

        assert storage.get_pv_performance_state() == {
            "months": [{"month": "2026-11"}]}
        assert storage.get_cop_learn_state() == {"heat_pump": {"cop": 3.2}}
        storage.set_cop_learn_state(None)
        assert storage.get_cop_learn_state() == {}

    def test_a_day_tag_without_a_date_is_not_stored(self, storage):
        storage.put_day_tag({"sky": "sunny"})
        assert storage.get_day_tags() == []

    def test_a_simulation_run_without_an_id_is_not_stored(self, storage):
        storage.put_simulation_run({"result": {"days": []}})
        assert storage.get_simulation_runs() == []


class TestSaves:
    async def test_the_delayed_save_writes_the_data_with_its_time(
        self, storage, stores,
    ):
        storage._energy_data = {"daily_solar": 7.5}

        await storage.async_save_energy_delayed()

        (data_func, delay), _kw = stores[0].async_delay_save.call_args
        assert delay == ENERGY_SAVE_DELAY
        written = data_func()
        assert written["daily_solar"] == 7.5
        assert datetime.fromisoformat(written["last_update"])

    async def test_a_delayed_save_that_cannot_be_planned_is_logged(
        self, storage, stores, caplog,
    ):
        stores[0].async_delay_save.side_effect = OSError("read-only disk")
        with caplog.at_level(logging.WARNING, logger=STORE_LOG):
            await storage.async_save_energy_delayed()
        assert "Failed to schedule energy data save: read-only disk" \
            in caplog.text

    async def test_a_daily_save_the_disk_refuses_is_logged(
        self, storage, stores, caplog,
    ):
        stores[1].async_save.side_effect = OSError("disk full")
        with caplog.at_level(logging.WARNING, logger=STORE_LOG):
            await storage.async_save_daily()
        assert "Failed to save daily data: disk full" in caplog.text

    async def test_a_full_save_the_disk_refuses_is_logged_as_an_error(
        self, storage, stores, caplog,
    ):
        stores[0].async_save.side_effect = TypeError("not JSON")
        with caplog.at_level(logging.ERROR, logger=STORE_LOG):
            await storage.async_save_all()
        assert "Failed to save SEM data: not JSON" in caplog.text
        stores[1].async_save.assert_not_awaited()

    async def test_home_assistant_stopping_saves_both_stores(
        self, storage, stores,
    ):
        storage._shutdown_listener = MagicMock()

        await storage._handle_shutdown(SimpleNamespace())

        assert storage._shutdown_listener is None
        stores[0].async_save.assert_awaited_once()
        stores[1].async_save.assert_awaited_once()

    async def test_after_close_nothing_is_written(self, storage, stores):
        unsub = MagicMock()
        storage._shutdown_listener = unsub
        storage._loaded = True

        await storage.async_close()
        assert stores[0].async_save.await_count == 1
        unsub.assert_called_once()

        await storage.async_close()        # a second unload
        await storage.async_save_all()     # a late shutdown listener
        assert stores[0].async_save.await_count == 1
        assert stores[1].async_save.await_count == 1


# ── ev_taper_detector ─────────────────────────────────────────────────────

CONFIG = {"ev_battery_capacity_kwh": 40, "ev_target_soc": 80}
NO_PACK = {"ev_battery_capacity_kwh": 0}
T0 = datetime(2026, 4, 24, 13, 0, 0)


def _feed_taper(det):
    """A real charge end: 6.3 kW stepping down to 0, ten seconds a sample."""
    i = 0
    for power in (6290, 5580, 4970, 4340, 3740, 3120, 2550, 1960, 0):
        for _ in range(12):
            det.update(power, 16.0, True, T0 + timedelta(seconds=10 * i))
            i += 1


class TestSessionRecords:
    START = datetime(2026, 4, 24, 13)
    END = datetime(2026, 4, 24, 15)
    GOOD = {"taper_detected": False, "timestamp": "2026-04-24T12:30:00",
            "end": "2026-04-24T14:00:00"}

    def test_broken_records_do_not_hide_a_good_one(self):
        records = [
            {"taper_detected": False},                      # no times
            {"taper_detected": False, "timestamp": "soon", "end": "later"},
            self.GOOD,
        ]
        assert taper_mod._sem_said_no_taper(
            records, self.START, self.END) is True

    def test_only_broken_records_say_nothing(self):
        records = [{"taper_detected": False},
                   {"taper_detected": False, "timestamp": None, "end": None}]
        assert taper_mod._sem_said_no_taper(
            records, self.START, self.END) is False


def test_the_clock_falls_back_to_the_system_time(monkeypatch):
    from homeassistant.util import dt as dt_util

    def _no_clock():
        raise RuntimeError("no Home Assistant here")
    monkeypatch.setattr(dt_util, "now", _no_clock)

    stamp = datetime.fromisoformat(taper_mod._now_iso())

    assert stamp.tzinfo is not None
    assert abs((datetime.now().astimezone() - stamp).total_seconds()) < 60


class TestChargerCounter:
    def test_the_counter_is_noted_when_the_car_is_full(self):
        det = EVTaperDetector(CONFIG)
        det.update_energy(0.0, 1234.5)

        _feed_taper(det)

        assert det._full_detected is True
        assert det._hw_total_at_full == 1234.5

    def test_more_charge_after_full_moves_the_note(self, caplog):
        det = EVTaperDetector(CONFIG)
        det.update_energy(0.0, 1234.5)
        _feed_taper(det)

        det.update_energy(0.0, 1234.8)             # 0.3 kWh: noise
        assert det._hw_total_at_full == 1234.5
        with caplog.at_level(logging.INFO, logger=taper_mod.__name__):
            det.update_energy(0.0, 1235.6)         # 1.1 kWh: a real charge
        assert det._hw_total_at_full == 1235.6
        assert "Post-taper charging detected" in caplog.text


class TestNoBatterySize:
    def test_energy_is_not_booked(self):
        det = EVTaperDetector(NO_PACK)
        det._energy_since_full = 5.0
        det._soc_anchored = True
        det.update_energy(2.0)
        assert det._energy_since_full == 5.0

    def test_the_level_without_a_sensor_is_zero(self):
        assert EVTaperDetector(NO_PACK).get_virtual_soc(None) == 0.0

    def test_a_session_end_teaches_nothing(self):
        det = EVTaperDetector(NO_PACK)
        det._session_peak_w = 7000.0
        det._session_start_soc = 40.0
        det.on_session_end(12.0, end_soc=70.0)
        assert det._session_start_soc is None
        assert det._battery_health_samples == []

    def test_no_health_figure_is_worked_out(self):
        det = EVTaperDetector(NO_PACK)
        det._battery_health_samples = [{"capacity_estimate_kwh": 38.0}] * 3
        det._calculate_battery_health()
        assert det._battery_health_pct == 0.0


def test_a_tiny_session_teaches_nothing():
    det = EVTaperDetector(CONFIG)
    det._session_peak_w = 7000.0
    det._session_start_soc = 40.0
    det.on_session_end(0.4, end_soc=41.0)
    assert det._session_start_soc is None
    assert det._battery_health_samples == []


def test_health_samples_without_an_estimate_give_no_figure():
    det = EVTaperDetector(CONFIG)
    det._battery_health_samples = [{"date": "2026-04-01"}] * 3
    det._calculate_battery_health()
    assert det._battery_health_pct == 0.0


def test_a_new_sensor_level_ends_the_level_kept_over_the_restart():
    det = EVTaperDetector(CONFIG)
    det._saved_level = SavedLevel(
        level=55.0, kwh_since=1.0, saved_at=T0, session_kwh=3.0,
        lifetime_kwh=None, sources=())

    assert det.get_virtual_soc(62.0) == 62.0

    assert det._saved_level is None


def test_charger_settings_that_are_no_numbers_give_the_largest_box():
    det = EVTaperDetector({**CONFIG, "ev_max_current": "fast"})
    assert det._max_kw() == 22.0


def test_no_samples_give_no_trend_data():
    assert EVTaperDetector(CONFIG)._get_bms_samples() == []


def test_a_save_time_that_cannot_be_read_does_not_bring_full_back():
    det = EVTaperDetector(CONFIG)
    det.restore_state({
        "plugin_saved_at": "last night",
        "plugin_full_detected": True,
        "energy_since_full": 4.0,
    })
    assert det._full_detected is False
    assert det._energy_since_full == 4.0


# ── ev_taper_detector: the history seed ───────────────────────────────────

ENTITY = "sensor.box_power"


def _hass(unit="kW"):
    state = SimpleNamespace(state="0", attributes={"unit_of_measurement": unit})
    return SimpleNamespace(states=SimpleNamespace(get=lambda _eid: state))


def _row(value, at):
    return SimpleNamespace(state=str(value), last_changed=at,
                           last_updated=at, entity_id=ENTITY)


def _session(start, peak_kw=9.5, minutes=30):
    rows = [_row(round(peak_kw * (i + 1) / 4, 1),
                 start + timedelta(seconds=30 * i)) for i in range(4)]
    rows += [_row(peak_kw, start + timedelta(minutes=2, seconds=30 * i))
             for i in range((minutes - 4) * 2)]
    rows.append(_row(0.0, start + timedelta(minutes=minutes)))
    rows += [_row(0.0, start + timedelta(minutes=minutes + 5 + 30 * i))
             for i in range(3)]
    return rows


@pytest.fixture
def history(monkeypatch):
    """What the recorder answers for the charger's power sensor."""
    box = SimpleNamespace(states=None)

    async def _read_states(hass, entity_id, days, **_kw):
        return box.states
    monkeypatch.setattr(recorder_history, "read_states", _read_states)
    return box


class TestHistorySeed:
    async def test_a_recorder_that_cannot_answer_seeds_nothing(
        self, history, monkeypatch,
    ):
        asked = []

        def _raise_repair(hass):
            asked.append(hass)
            raise RuntimeError("issue registry not loaded")
        monkeypatch.setattr(repair_issues, "raise_no_recorder", _raise_repair)
        det = EVTaperDetector(CONFIG)
        hass = _hass()

        assert await det.async_seed_from_history(hass, ENTITY) is None
        assert asked == [hass], "the Repair is still asked for"
        assert det._last_full_timestamp is None

    async def test_history_without_one_number_seeds_nothing(self, history):
        history.states = [_row("unavailable", T0 + timedelta(minutes=i))
                          for i in range(20)]
        det = EVTaperDetector(CONFIG)
        assert await det.async_seed_from_history(_hass(), ENTITY) is None

    async def test_a_repair_that_cannot_be_cleared_does_not_cost_the_seed(
        self, history, monkeypatch,
    ):
        def _clear(hass):
            raise RuntimeError("issue registry not loaded")
        monkeypatch.setattr(repair_issues, "clear_no_recorder", _clear)
        # one unreadable row among the real ones is skipped
        history.states = [_row("unknown", T0)] + _session(
            T0 + timedelta(minutes=1))
        det = EVTaperDetector(CONFIG)

        result = await det.async_seed_from_history(_hass(), ENTITY, days=7)

        assert result is not None
        assert result["session_count"] == 1
