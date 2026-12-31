"""Recorder rows and Energy-dashboard devices are read by shape (#1523).

Proves, for the module helpers of ``coordinator.energy_calculator``:
* a statistics row whose start is a flag, an impossible timestamp or text
  that is no time belongs to no month and has no time;
* a flag is never a number;
* the car's counters are found among the Energy dashboard's devices by
  name, entries that are no dict are passed over, and a level sensor is no
  car;
* SEM's own sensor cannot be looked up without Home Assistant or its
  registry;
* a held gap's hours mark keeps its "short" note.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import (
    energy_calculator as ec,
)


class TestStatisticsRows:
    @pytest.mark.parametrize("start", [True, 1e300, "last month", None])
    def test_a_start_that_is_no_time_has_no_month(self, start):
        assert ec._stat_bucket_year_month({"start": start}) is None

    def test_a_local_datetime_keeps_its_month(self):
        assert ec._stat_bucket_year_month(
            {"start": datetime(2026, 12, 1)}) == (2026, 12)

    @pytest.mark.parametrize("start", [True, None, ["2026-12-01"]])
    def test_a_start_that_is_no_time_has_no_seconds(self, start):
        assert ec._row_seconds({"start": start}) is None

    def test_a_timestamp_is_its_own_seconds(self):
        assert ec._row_seconds({"start": 1798761600}) == 1798761600.0

    def test_a_flag_is_no_number(self):
        assert ec._number(True) is None
        assert ec._number("12.5") == 12.5


class TestCarCounters:
    DEVICES = [
        "not a device",
        {"stat_consumption": "sensor.level_kwh"},
        {"stat_consumption": "sensor.keba_total_energy"},
        {"stat_consumption": "sensor.wallbox_garage_energy"},
    ]

    def test_the_first_charger_by_name_is_the_car(self):
        ed = SimpleNamespace(ev_energy=None, device_consumption=self.DEVICES)
        assert ec._ed_ev_counter(ed) == "sensor.keba_total_energy"

    def test_every_charger_is_listed_once(self):
        ed = SimpleNamespace(ev_energy="sensor.keba_total_energy",
                             device_consumption=self.DEVICES)
        assert ec._ed_ev_counters(None, ed) == [
            "sensor.keba_total_energy", "sensor.wallbox_garage_energy"]

    def test_devices_without_a_charger_have_no_car(self):
        ed = SimpleNamespace(ev_energy=None, device_consumption=[
            None, {"stat_consumption": "sensor.level_kwh"}])
        assert ec._ed_ev_counter(ed) is None
        assert ec._ed_ev_counters(None, ed) == []


class TestOwnSensorLookup:
    def test_without_home_assistant_there_is_no_entity(self):
        assert ec._sem_stat_entity_id(None, "daily_solar_energy") is None

    def test_without_a_registry_there_is_no_entity(self):
        hass = SimpleNamespace(data={})
        assert ec._sem_stat_entity_id(hass, "daily_solar_energy") is None


def test_a_held_gap_keeps_its_short_note():
    record = {"day": "2026-12-31", "run": "r1", "full": False, "rise": None,
              "base": {"solar": {"sensor.pv": 1200.5}}, "hours": 1.5,
              "wait": {"since": "2026-12-31T10:00:00"}, "short": "restart"}

    kept = ec._hours_record(record, held=True)

    assert kept["short"] == "restart"
    assert kept["hours"] == 1.5
    assert kept["wait"] == {"since": "2026-12-31T10:00:00"}
    # more than a day's hours is no held gap
    assert ec._hours_record({**record, "hours": 30.0}, held=True) is None
