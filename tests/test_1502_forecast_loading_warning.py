"""#1502 — no forecast warning while the forecast is still loading.

After a restart the solar forecast integration loads after SEM, and until
then every forecast value reads 0. ``_record_forecast_horizons`` tries the
day's record again each cycle, and each try that found nothing logged a
WARNING ("#778 ledger: nothing recorded for <day>"). One restart wrote it
several times; a home with no forecast source wrote it every cycle, all day.

The rule (class 86): an empty read is not a fact while the source may still
be loading. The warning waits until Home Assistant runs, then
``UNAVAILABLE_REPAIR_THRESHOLD_S`` more with nothing to record (the wait a
missing sensor gets before its Repair), and then says it once per day.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.core import CoreState

from custom_components.solar_energy_management.coordinator import (
    coordinator as _c,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.repair_issues import (
    UNAVAILABLE_REPAIR_THRESHOLD_S,
)
from custom_components.solar_energy_management.utils.log_gate import (
    reset_log_gate,
)

LOGGER = _c._LOGGER.name
WAIT = UNAVAILABLE_REPAIR_THRESHOLD_S
DAY1 = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)

EMPTY = SimpleNamespace(forecast_today_kwh=0.0, forecast_tomorrow_kwh=0.0,
                        forecast_d2_kwh=0.0)
LOADED = SimpleNamespace(forecast_today_kwh=12.0, forecast_tomorrow_kwh=10.0,
                         forecast_d2_kwh=9.0)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    clk = _Clock()
    monkeypatch.setattr(_c.time, "monotonic", clk)
    reset_log_gate()
    yield clk
    reset_log_gate()


def _coord(state=CoreState.running):
    c = SEMCoordinator.__new__(SEMCoordinator)
    c.hass = SimpleNamespace(state=state)
    c.config = {}
    c._storage = None
    c._forecast_ledger = None
    c._source_ledgers = None
    c._forecast_reader = SimpleNamespace(peek_sources=lambda: {})
    return c


def _cycle(c, fd, now):
    """One cycle of the real method. Its publish tail needs a full
    coordinator; the record and the warning run before it. The tail's
    failure is allowed only past the record: the source ledgers (#822) run
    after the record block, so a failure before it would leave
    ``_source_ledgers`` unset."""
    with patch("homeassistant.util.dt.now", return_value=now):
        try:
            c._record_forecast_horizons(
                fd, SimpleNamespace(daily_solar=1.0), now,
                SimpleNamespace(solar_downtime_min_today=0.0))
        except (AttributeError, TypeError):
            assert c._source_ledgers is not None, (
                "the method failed before the record and the warning ran")


def _ledger_warnings(caplog):
    return [r for r in caplog.records
            if r.levelno >= logging.WARNING
            and "#778 ledger" in r.getMessage()]


def _run(c, clock, fd, now, seconds, step=10):
    """Cycles every ``step`` seconds for ``seconds``; wall and mono move
    together."""
    t = 0
    while t < seconds:
        _cycle(c, fd, now + timedelta(seconds=t))
        clock.t += step
        t += step
    return now + timedelta(seconds=t)


class TestNoWarningWhileLoading:
    def test_before_home_assistant_runs_no_warning(self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord(state=CoreState.starting)
        _run(c, clock, EMPTY, DAY1, 3 * WAIT)
        assert not _ledger_warnings(caplog)

    def test_first_minutes_after_start_no_warning(self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord()
        _run(c, clock, EMPTY, DAY1, WAIT - 10)
        assert not _ledger_warnings(caplog), (
            "the forecast integration may load minutes after SEM; an empty "
            "read before then is not a missing forecast (#1502)")

    def test_the_wait_is_still_visible_at_debug(self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord()
        _run(c, clock, EMPTY, DAY1, 30)
        assert any(r.levelno == logging.DEBUG and "#778 ledger" in r.getMessage()
                   for r in caplog.records)

    def test_forecast_arrives_in_time_records_and_never_warns(self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord()
        t = _run(c, clock, EMPTY, DAY1, 120)
        _run(c, clock, LOADED, t, 3 * WAIT)
        assert not _ledger_warnings(caplog)
        assert c._forecast_ledger_day == str(DAY1.date())
        assert any("recorded 3 horizon" in r.getMessage() for r in caplog.records)

    def test_wait_restarts_when_home_assistant_restarts(self, caplog, clock):
        """HA not running clears the wait: the time spent stopping and
        starting is not time the forecast had to load."""
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord()
        t = _run(c, clock, EMPTY, DAY1, WAIT - 60)
        c.hass.state = CoreState.starting
        t = _run(c, clock, EMPTY, t, 120)
        c.hass.state = CoreState.running
        _run(c, clock, EMPTY, t, WAIT - 10)
        assert not _ledger_warnings(caplog)


class TestWarnOncePerDayWhenItStaysEmpty:
    def test_warns_once_after_the_wait(self, caplog, clock):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        c = _coord()
        _run(c, clock, EMPTY, DAY1, WAIT + 60)
        warns = _ledger_warnings(caplog)
        assert len(warns) == 1
        msg = warns[0].getMessage()
        # (#778's own point) the line says what it read
        assert str(DAY1.date()) in msg and "today=0.0" in msg
        assert f"{WAIT // 60}+ minutes" in msg

    def test_once_however_long_the_day_stays_empty(self, caplog, clock):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        c = _coord()
        _run(c, clock, EMPTY, DAY1, 6 * 3600, step=30)
        assert len(_ledger_warnings(caplog)) == 1

    def test_a_home_with_no_forecast_warns_once_each_day(self, caplog, clock):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        c = _coord()
        start = datetime(2026, 12, 17, 0, 0, 30, tzinfo=timezone.utc)
        _run(c, clock, EMPTY, start, 3 * 86400, step=60)
        days = [r.getMessage() for r in _ledger_warnings(caplog)]
        assert len(days) == 3, days
        for d in ("2026-12-17", "2026-12-18", "2026-12-19"):
            assert sum(d in m for m in days) == 1, days

    def test_after_a_record_the_next_day_waits_again(self, caplog, clock):
        """A day recorded, then the next day's read empty for a moment at
        midnight: the wait starts again, no warning at 00:00."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        c = _coord()
        t = _run(c, clock, LOADED, datetime(2026, 12, 17, 23, 50,
                                            tzinfo=timezone.utc), 600)
        assert c._forecast_ledger_day == "2026-12-17"
        t = _run(c, clock, EMPTY, t, WAIT - 30)
        assert t.date().isoformat() == "2026-12-18"
        assert not _ledger_warnings(caplog)
        _run(c, clock, LOADED, t, 60)
        assert c._forecast_ledger_day == "2026-12-18"
        assert not _ledger_warnings(caplog)


    def test_restart_then_record_then_empty_at_midnight(self, caplog, clock):
        """The real restart: empty while loading, then the record. One empty
        read at the next midnight must wait again — the restart's empty
        start is not the new day's (review)."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        c = _coord()
        t = _run(c, clock, EMPTY, datetime(2026, 12, 17, 23, 46,
                                           tzinfo=timezone.utc), 120)
        t = _run(c, clock, LOADED, t, 600)
        assert c._forecast_ledger_day == "2026-12-17"
        t = _run(c, clock, EMPTY, t, WAIT - 30)
        assert t.date().isoformat() == "2026-12-18"
        assert not _ledger_warnings(caplog)

    def test_a_source_back_after_midnight_has_not_failed_the_new_day(
            self, caplog, clock):
        """Empty all of day 1 (one warning), back a minute into day 2:
        day 2 waits on its own and records, with no second warning."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        c = _coord()
        t = _run(c, clock, EMPTY, datetime(2026, 12, 17, 22, 0,
                                           tzinfo=timezone.utc), 7200, step=30)
        assert len(_ledger_warnings(caplog)) == 1
        assert t.date().isoformat() == "2026-12-18"
        t = _run(c, clock, EMPTY, t, 60)
        _run(c, clock, LOADED, t, 60)
        assert c._forecast_ledger_day == "2026-12-18"
        assert len(_ledger_warnings(caplog)) == 1


class TestCallSite:
    def test_the_record_path_uses_the_wait(self):
        """The warning lives in one helper, and the record path calls it."""
        import ast
        import inspect
        import textwrap

        src = textwrap.dedent(inspect.getsource(
            SEMCoordinator._record_forecast_horizons))
        calls = {n.func.attr for n in ast.walk(ast.parse(src))
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)}
        assert "_warn_empty_forecast" in calls
        assert "warning" not in {
            n.func.attr for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Attribute)
            and n.func.value.attr == "_LOGGER"
            and any(isinstance(a, ast.Constant) and isinstance(a.value, str)
                    and "nothing recorded" in a.value for a in n.args)
        }
