"""#1502 — when the once-a-day forecast warning comes, and when not.

A check on the test system (20.12): "With the forecast off for 7 minutes,
the once-a-day warning did not come, and neither did its debug line."

That is the rule, not a fault. The warning is about the day's forecast
RECORD ("#778 ledger: nothing recorded for <day>"): it and its debug line
run only while today has no record yet. The wait is
``UNAVAILABLE_REPAIR_THRESHOLD_S`` (5 minutes), counted from Home Assistant
running. So:

* the day is recorded and the forecast goes off later: nothing is said,
  for 7 minutes or for the rest of the day — there is nothing left to
  record, and the reader keeps its last good forecast for the plan;
* a second forecast source is installed: SEM reads that one, records it,
  and says nothing;
* Home Assistant starts with the only forecast off: the debug line on the
  first cycle, the warning 5 minutes after Home Assistant runs, once.

Each case runs the real reader, the real ``available_forecast`` and the
real ``_record_forecast_horizons`` over a moved clock.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as _c,
)
from custom_components.solar_energy_management.coordinator.repair_issues import (
    UNAVAILABLE_REPAIR_THRESHOLD_S,
)
from custom_components.solar_energy_management.coordinator.types import (
    ForecastSensorData,
)
from custom_components.solar_energy_management.utils.log_gate import (
    reset_log_gate,
)

from .test_1507_forecast_source_load_order import REG, TODAY, _coord, _House

LOGGER = _c._LOGGER.name
WAIT = UNAVAILABLE_REPAIR_THRESHOLD_S
MORNING = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
DAY = str(MORNING.date())
SEVEN_MIN = 7 * 60


@pytest.fixture
def clock(monkeypatch):
    """The monotonic clock, moved by the test."""
    state = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(_c.time, "monotonic", lambda: state.t)
    reset_log_gate()
    yield state
    reset_log_gate()


def _cycle(house, coord, reader, at):
    """One cycle: the read, the forecast the cycle would use (the last good
    one on a blip), then the record."""
    with patch(REG, return_value=house.registry()), \
            patch("homeassistant.util.dt.now", return_value=at):
        reader.read_forecast()
        data = _c.available_forecast(coord) or ForecastSensorData()
        try:
            coord._record_forecast_horizons(
                data, SimpleNamespace(daily_solar=1.0), at,
                SimpleNamespace(solar_downtime_min_today=0.0))
        except (AttributeError, TypeError):
            # The publish tail needs a full coordinator; the record and the
            # warning run before it.
            assert coord._source_ledgers is not None, (
                "the method failed before the record and the warning ran")
    return data


def _run(house, coord, reader, clock, at, seconds, step=10):
    data = None
    for _ in range(0, seconds, step):
        data = _cycle(house, coord, reader, at)
        clock.t += step
        at += timedelta(seconds=step)
    return at, data


def _ledger_lines(caplog, level):
    return [r.getMessage() for r in caplog.records
            if r.levelno == level and "#778 ledger" in r.getMessage()
            and ("nothing recorded" in r.getMessage()
                 or "no forecast to record" in r.getMessage())]


def _running_house(installed, loaded, clock):
    house = _House(installed)
    house.load(*loaded)
    house.run()
    reader = house.reader()
    return house, reader, _coord(house, reader)


def _switch_off(house, name, how):
    if how == "unavailable":       # the integration is there, its sensors dark
        house.dark.add(name)
    else:                          # the integration is disabled: no states
        house.loaded.discard(name)


class TestOffAfterTheDayWasRecorded:
    """The check of 20.12: SEM runs, the day is recorded, the forecast goes
    off. Nothing is said, and that is right."""

    @pytest.mark.parametrize("how", ["unavailable", "disabled"])
    @pytest.mark.parametrize("off_s", [SEVEN_MIN, 7 * 3600])
    def test_no_warning_and_no_debug_line(self, caplog, clock, how, off_s):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        house, reader, coord = _running_house(
            ["open_meteo"], ["open_meteo"], clock)
        at, _ = _run(house, coord, reader, clock, MORNING, 60)
        assert coord._forecast_ledger_day == DAY
        assert coord._forecast_ledger.forecast_for(DAY, 0) == TODAY["open_meteo"]

        _switch_off(house, "open_meteo", how)
        caplog.clear()
        at, data = _run(house, coord, reader, clock, at, off_s, step=30)

        assert at.date() == MORNING.date()
        assert reader.source is None, "the reader did see the forecast go"
        assert not _ledger_lines(caplog, logging.WARNING)
        assert not _ledger_lines(caplog, logging.DEBUG), (
            "the wait's debug line belongs to a day with no record yet")
        assert coord._forecast_ledger.forecast_for(DAY, 0) == TODAY["open_meteo"]
        if off_s == SEVEN_MIN:
            # a short gap: the cycle still plans on the last good forecast
            assert data.forecast_today_kwh == TODAY["open_meteo"]
        else:
            # past the stale limit the cycle has no forecast — still no
            # warning: the day's record stands
            assert data.forecast_today_kwh == 0.0

    def test_the_next_day_warns_when_it_stays_off(self, caplog, clock):
        """Off through midnight: the new day has no record, waits its
        5 minutes and warns once."""
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        house, reader, coord = _running_house(
            ["open_meteo"], ["open_meteo"], clock)
        start = datetime(2026, 12, 20, 23, 50, tzinfo=timezone.utc)
        at, _ = _run(house, coord, reader, clock, start, 60)
        _switch_off(house, "open_meteo", "disabled")
        at, _ = _run(house, coord, reader, clock, at, 9 * 60 + WAIT - 30)
        assert not _ledger_lines(caplog, logging.WARNING)
        _run(house, coord, reader, clock, at, 3600)
        warns = _ledger_lines(caplog, logging.WARNING)
        assert len(warns) == 1 and "2026-12-21" in warns[0]


class TestASecondSourceIsReadInstead:
    def test_restart_with_the_first_source_off_records_the_other(
            self, caplog, clock):
        """Two sources installed, as on the test system. The higher one is
        off across a restart: SEM records the other. No empty forecast, so
        no warning and no debug line."""
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        house, reader, coord = _running_house(
            ["forecast_solar", "open_meteo"], ["open_meteo"], clock)
        _run(house, coord, reader, clock, MORNING, SEVEN_MIN)
        assert reader.source == "open_meteo"
        assert coord._forecast_ledger.forecast_for(DAY, 0) == TODAY["open_meteo"]
        assert not _ledger_lines(caplog, logging.WARNING)
        assert not _ledger_lines(caplog, logging.DEBUG)


class TestRestartWithTheOnlyForecastOff:
    """The state the warning is for."""

    def _restart(self, clock):
        house = _House(["open_meteo"])          # installed, nothing loaded
        reader = house.reader()
        return house, reader, _coord(house, reader)

    def test_debug_line_at_once_then_one_warning_after_five_minutes(
            self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        house, reader, coord = self._restart(clock)
        house.run()
        at, _ = _run(house, coord, reader, clock, MORNING, 10)
        debug = _ledger_lines(caplog, logging.DEBUG)
        assert len(debug) == 1 and DAY in debug[0], (
            "the first empty cycle says it is waiting, at DEBUG")

        at, _ = _run(house, coord, reader, clock, at, WAIT - 20)
        assert not _ledger_lines(caplog, logging.WARNING), "inside the wait"

        _run(house, coord, reader, clock, at, SEVEN_MIN - WAIT + 10)
        warns = _ledger_lines(caplog, logging.WARNING)
        assert len(warns) == 1, "7 minutes off after a restart: one warning"
        assert DAY in warns[0] and f"{WAIT // 60}+ minutes" in warns[0]
        assert len(_ledger_lines(caplog, logging.DEBUG)) == 1, (
            "the debug line is said once, not each cycle")

    def test_the_five_minutes_count_from_home_assistant_running(
            self, caplog, clock):
        """Home Assistant takes 3 minutes to start: 7 minutes after the
        restart only 4 of the 5 have passed. The warning comes a minute
        later."""
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        house, reader, coord = self._restart(clock)
        at, _ = _run(house, coord, reader, clock, MORNING, 180)
        house.run()
        at, _ = _run(house, coord, reader, clock, at, SEVEN_MIN - 180)
        assert not _ledger_lines(caplog, logging.WARNING)
        assert _ledger_lines(caplog, logging.DEBUG), "the wait is visible"
        _run(house, coord, reader, clock, at, 70)
        assert len(_ledger_lines(caplog, logging.WARNING)) == 1
