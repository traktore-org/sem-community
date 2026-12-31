"""History readers and small helpers answer safely (#1523).

Proves:
* ``utils.helpers``: a bad value gives the default, a kW reading becomes
  watts, an unknown unit is guessed per sensor kind and logged.
* ``ledger_backfill.read_statistics``: hourly rows come back as local
  datetimes, ``state`` first, ``mean`` second, empty rows dropped.
* ``recorder_history``: a recorder that cannot answer gives ``None``, an
  empty window gives ``[]``, a bad day count gives one day.
* ``night_backfill.run_backfill``: it names the counter that is missing,
  fills only the nights the tracker does not hold, and reports the result.
"""
from __future__ import annotations

import datetime
import logging

import pytest

from custom_components.solar_energy_management.coordinator import (
    ledger_backfill,
    night_backfill,
    recorder_history,
)
from custom_components.solar_energy_management.coordinator.battery_night import (
    BatteryNightTracker,
)
from custom_components.solar_energy_management.utils import helpers

HELPERS_LOG = helpers.__name__


# ── utils/helpers.py ──────────────────────────────────────────────────────

class TestSafeFloat:
    @pytest.mark.parametrize("raw", [None, "unknown", "unavailable", "None"])
    def test_a_missing_reading_gives_the_default(self, raw):
        assert helpers.safe_float(raw, 7.5) == 7.5

    def test_a_number_as_text_is_read(self):
        assert helpers.safe_float("12.5") == 12.5

    def test_text_that_is_no_number_gives_the_default(self):
        assert helpers.safe_float("abc", -1.0) == -1.0
        assert helpers.safe_float([1], 3.0) == 3.0


class TestSafeFormat:
    def test_none_gives_the_fallback(self):
        assert helpers.safe_format(None, ".1f") == "--"

    def test_a_number_is_formatted(self):
        assert helpers.safe_format(3.14159, ".2f") == "3.14"

    def test_a_value_the_format_refuses_gives_the_fallback(self):
        assert helpers.safe_format("text", ".1f", "N/A") == "N/A"


class TestConvertPowerToWatts:
    def test_kilowatts_become_watts(self):
        assert helpers.convert_power_to_watts(1.5, "kW", "solar") == 1500.0

    def test_watts_stay_watts(self):
        assert helpers.convert_power_to_watts(1500.0, "W", "solar") == 1500.0

    def test_a_car_sensor_without_a_unit_is_taken_as_kilowatts(self, caplog):
        with caplog.at_level(logging.WARNING, logger=HELPERS_LOG):
            got = helpers.convert_power_to_watts(11.0, "", "ev_charging_power")
        assert got == 11000.0
        assert not caplog.records, "no unit at all is not worth a warning"

    def test_a_car_sensor_with_a_strange_unit_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger=HELPERS_LOG):
            got = helpers.convert_power_to_watts(11.0, "hp", "keba_power")
        assert got == 11000.0
        assert "assuming kW" in caplog.text

    def test_another_sensor_with_a_strange_unit_stays_watts_and_warns(
        self, caplog,
    ):
        with caplog.at_level(logging.WARNING, logger=HELPERS_LOG):
            got = helpers.convert_power_to_watts(900.0, "hp", "solar_power")
        assert got == 900.0
        assert "assuming W" in caplog.text

    def test_another_sensor_without_a_unit_stays_watts_silently(self, caplog):
        with caplog.at_level(logging.WARNING, logger=HELPERS_LOG):
            got = helpers.convert_power_to_watts(900.0, None, "solar_power")
        assert got == 900.0
        assert not caplog.records


# ── a recorder stand-in ───────────────────────────────────────────────────

class _Recorder:
    """Has what the real recorder instance has for these readers."""

    def __init__(self, answer=None, *, error=None, keep_days=10,
                 auto_purge=True):
        self.answer = answer
        self.error = error
        self.keep_days = keep_days
        self.auto_purge = auto_purge
        self.calls = []

    async def async_add_executor_job(self, func, *args):
        self.calls.append((func, args))
        if self.error is not None:
            raise self.error
        return self.answer


@pytest.fixture
def recorder(monkeypatch):
    """Put a stand-in behind ``get_instance``; the test sets its answer."""
    from homeassistant.components import recorder as recorder_mod

    rec = _Recorder()
    monkeypatch.setattr(recorder_mod, "get_instance", lambda _hass: rec)
    return rec


# ── ledger_backfill.read_statistics ───────────────────────────────────────

async def test_read_statistics_takes_state_then_mean_and_drops_empty_rows(
    hass, recorder,
):
    from homeassistant.util import dt as dt_util

    t0 = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    t1 = t0 + datetime.timedelta(hours=1)
    t2 = t0 + datetime.timedelta(hours=2)
    recorder.answer = {
        "sensor.discharge": [
            {"start": t0.timestamp(), "state": 100.0, "mean": 1.0},
            {"start": t1, "state": None, "mean": 55.0},
            {"start": t2, "state": None, "mean": None},
            {"start": None, "state": 9.0},
        ],
    }

    got = await ledger_backfill.read_statistics(
        hass, ["sensor.discharge"], 30)

    series = got["sensor.discharge"]
    local0 = dt_util.as_local(t0).replace(tzinfo=None)
    local1 = dt_util.as_local(t1).replace(tzinfo=None)
    assert series == {local0: 100.0, local1: 55.0}
    # one hourly query for exactly the ids asked for
    (_func, args), = recorder.calls
    assert args[3] == {"sensor.discharge"}
    assert args[4] == "hour"
    assert args[2] - args[1] == datetime.timedelta(days=30)


async def test_read_statistics_with_no_answer_is_an_empty_dict(hass, recorder):
    recorder.answer = None
    assert await ledger_backfill.read_statistics(hass, ["sensor.x"], 14) == {}


# ── recorder_history ──────────────────────────────────────────────────────

class TestWindowDays:
    def test_a_day_count_that_is_no_number_asks_for_one_day(self):
        assert recorder_history._window_days(_Recorder(), "many") == 1
        assert recorder_history._window_days(_Recorder(), None) == 1

    def test_a_recorder_that_will_not_say_what_it_keeps_gets_the_ask(self):
        rec = _Recorder(keep_days="some")
        assert recorder_history._window_days(rec, 30) == 30

    def test_the_ask_is_cut_to_what_the_recorder_keeps(self):
        assert recorder_history._window_days(_Recorder(keep_days=10), 30) == 10


async def test_read_states_of_an_empty_window_is_an_empty_list(hass, recorder):
    from homeassistant.util import dt as dt_util

    later = dt_util.utcnow() + datetime.timedelta(days=1)
    got = await recorder_history.read_states(
        hass, "sensor.x", 7, start=later)
    assert got == []
    assert recorder.calls == [], "nothing to read, so no database work"


async def test_hourly_statistics_come_back_as_the_recorder_gave_them(
    hass, recorder,
):
    from homeassistant.util import dt as dt_util

    end = dt_util.utcnow()
    start = end - datetime.timedelta(days=2)
    recorder.answer = {"sensor.a": [{"start": 1.0, "change": 2.5}]}

    got = await recorder_history.read_hourly_statistics(
        hass, start, end, ["sensor.a"], ["change"])

    assert got == {"sensor.a": [{"start": 1.0, "change": 2.5}]}
    (_func, args), = recorder.calls
    assert args[1:] == (start, end, {"sensor.a"}, "hour",
                        recorder_history.RECORDER_UNITS, {"change"})


async def test_hourly_statistics_of_a_busy_recorder_are_none(hass, recorder):
    recorder.error = RuntimeError("database is locked")
    got = await recorder_history.read_hourly_statistics(
        hass, None, None, ["sensor.a"], ["change"])
    assert got is None
    assert len(recorder.calls) == 1, "the recorder was asked and refused"


async def test_hourly_statistics_that_are_no_dict_are_none(hass, recorder):
    recorder.answer = ["not", "a", "dict"]
    got = await recorder_history.read_hourly_statistics(
        hass, None, None, ["sensor.a"], ["change"])
    assert got is None


# ── night_backfill ────────────────────────────────────────────────────────

def _counter(start_day, days, *, per_night, per_day=3.0, base=100.0):
    """A rising counter: per_night kWh from 21:00 to 06:00, per_day by day."""
    d0 = datetime.datetime.fromisoformat(start_day)
    out, total = {}, base
    for i in range(days * 24):
        t = d0 + datetime.timedelta(hours=i)
        out[t] = round(total, 3)
        night = t.hour >= 21 or t.hour < 6
        total += (per_night / 9.0) if night else (per_day / 15.0)
    return out


class TestMergeNights:
    def test_a_live_night_is_never_replaced_and_the_newest_are_kept(self):
        live = [{"date": "2026-07-02", "drain_kwh": 4.0}, "junk"]
        found = [{"date": "2026-07-01", "drain_kwh": 9.0},
                 {"date": "2026-07-02", "drain_kwh": 9.0},
                 {"date": "2026-07-03", "drain_kwh": 9.0}]

        merged = night_backfill.merge_nights(live, found, max_nights=2)

        assert [r["date"] for r in merged] == ["2026-07-02", "2026-07-03"]
        assert merged[0]["drain_kwh"] == 4.0, "the live record must win"

    def test_no_limit_keeps_every_night_in_date_order(self):
        merged = night_backfill.merge_nights(
            None, [{"date": "2026-07-03"}, {"date": "2026-07-01"}],
            max_nights=0)
        assert [r["date"] for r in merged] == ["2026-07-01", "2026-07-03"]


class TestNightRules:
    def test_no_discharge_history_gives_no_nights(self):
        got = night_backfill.nights_from_statistics(
            {}, None, night_start_hour=21, night_end_hour=6,
            reserve_soc=20.0, capacity_kwh=15.0)
        assert got == []

    def test_a_counter_without_both_ends_of_the_night_gives_no_delta(self):
        start = datetime.datetime(2026, 7, 1, 21)
        end = datetime.datetime(2026, 7, 2, 6)
        only_evening = {start: 10.0}
        assert night_backfill._window_delta(only_evening, start, end) is None

    def test_a_car_without_a_counter_leaves_the_house_need_unknown(self):
        start = datetime.datetime(2026, 7, 1, 21)
        end = datetime.datetime(2026, 7, 2, 6)
        counters = {
            "grid_import": {start: 50.0, end: 52.0},
            "battery_charge": {start: 30.0, end: 30.0},
            "ev_energy": None,
        }
        assert night_backfill._house_need_kwh(
            counters, 5.0, start, end, has_ev=True) is None
        # the same night in a house without a car can be balanced
        assert night_backfill._house_need_kwh(
            counters, 5.0, start, end, has_ev=False) == pytest.approx(7.0)


class _Statistics:
    """Stands in for ``ledger_backfill.read_statistics``."""

    def __init__(self, series):
        self.series = series
        self.asked = None

    async def __call__(self, hass, statistic_ids, days):
        self.asked = (list(statistic_ids), days)
        return {k: v for k, v in self.series.items() if k in statistic_ids}


@pytest.fixture
def statistics(monkeypatch):
    stats = _Statistics({})
    monkeypatch.setattr(ledger_backfill, "read_statistics", stats)
    return stats


class TestRunBackfill:
    async def test_without_a_discharge_counter_it_says_which_is_missing(
        self, statistics,
    ):
        tracker = BatteryNightTracker(reserve_soc=20.0)

        report = await night_backfill.run_backfill(None, tracker, {})

        assert report["added"] == 0
        assert report["missing_counters"] == ["battery discharge energy"]
        assert "no battery discharge energy sensor" in report["error"]
        assert statistics.asked is None, "no counter, so no database read"

    async def test_a_counter_with_no_history_is_named_in_the_error(
        self, statistics,
    ):
        tracker = BatteryNightTracker(reserve_soc=20.0)
        config = {"battery_discharge_energy_sensor": "sensor.discharge"}

        report = await night_backfill.run_backfill(None, tracker, config)

        assert report["error"] == "no recorded history for sensor.discharge"
        assert report["added"] == 0
        assert tracker.sealed() == []

    async def test_it_fills_the_gaps_and_keeps_the_live_night(
        self, statistics,
    ):
        statistics.series = {
            "sensor.discharge": _counter("2026-07-01", 5, per_night=6.0),
            "sensor.grid_in": _counter("2026-07-01", 5, per_night=1.0),
            "sensor.batt_in": _counter("2026-07-01", 5, per_night=0.0,
                                       per_day=6.0),
        }
        tracker = BatteryNightTracker(
            reserve_soc=20.0, capacity_kwh=15.0, max_nights=60)
        live = {"date": "2026-07-02", "drain_kwh": 4.2, "trainable": True}
        tracker.replace_sealed([live])
        config = {
            "battery_energy_discharged_sensor": "sensor.discharge",
            "grid_import_energy_sensor": "sensor.grid_in",
            "battery_charge_energy_sensor": "sensor.batt_in",
            "battery_capacity_kwh": 15.0,
            "battery_reserve_soc": 20.0,
        }

        # a lookback far above the limit is cut, not passed on
        report = await night_backfill.run_backfill(
            None, tracker, config, days=10**6)

        assert statistics.asked == (
            ["sensor.discharge", "sensor.grid_in", "sensor.batt_in"],
            ledger_backfill.MAX_LOOKBACK_DAYS)
        sealed = {r["date"]: r for r in tracker.sealed()}
        assert sealed["2026-07-02"] == live, "a live night was overwritten"
        # nights 1, 3 and 4 have both ends; night 5 has no morning yet
        assert sorted(sealed) == [
            "2026-07-01", "2026-07-02", "2026-07-03", "2026-07-04"]
        rebuilt = sealed["2026-07-01"]
        assert rebuilt["source"] == "backfill"
        assert rebuilt["drain_kwh"] == pytest.approx(6.0, abs=0.01)
        # house = grid 1 + discharge 6 - car 0 - charge 0 = 7, so 1 from grid
        assert rebuilt["night_grid_kwh"] == pytest.approx(1.0, abs=0.01)

        assert report["statistic"] == "sensor.discharge"
        assert report["hours_of_history"] == 5 * 24
        assert report["recovered"] == 3
        assert report["trainable_recovered"] == 3
        assert report["with_grid_term"] == 3
        assert report["missing_counters"] == []
        assert report["kept_without_grid_term"] == 0
        assert report["nights_total"] == 4
        assert report["usable_total"] == 4
        assert report["added"] == 3

    async def test_a_car_without_a_counter_is_reported_and_costs_the_grid_term(
        self, statistics,
    ):
        statistics.series = {
            "sensor.discharge": _counter("2026-07-01", 3, per_night=6.0),
        }
        tracker = BatteryNightTracker(reserve_soc=20.0, capacity_kwh=15.0)
        config = {
            "battery_discharge_energy_sensor": "sensor.discharge",
            "ev_charging_power_sensor": "sensor.car_power",
        }

        report = await night_backfill.run_backfill(
            None, tracker, config, days=30)

        assert report["missing_counters"] == [
            "grid import energy", "battery charge energy",
            "EV charging energy"]
        assert report["recovered"] == 2
        assert report["with_grid_term"] == 0
        assert report["kept_without_grid_term"] == 2
        assert all("night_grid_kwh" not in r for r in tracker.sealed())
