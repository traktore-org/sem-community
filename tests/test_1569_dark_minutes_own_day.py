"""#1569 — a day's solar dark minutes are that day's, never the day before's.

@bjasiewicz's forecast card read "learning: 0 of 7 days" and did not move.
A day counts for the forecast ledger only when its solar reading was
readable in daylight (#1022: more than 30 dark minutes and the day is
marked dark, for good). The reader added the dark minutes up, and the
coordinator reset them at its own day roll — which runs AFTER the
analytics. So the first cycle of a new day settled it with the whole of
yesterday's dark minutes: a day after a dark day was marked dark too, and
the mark never lifts.

Now the reader starts each local date's count itself, at the top of the
read, and the reading names the date its minutes belong to. A learner
takes the minutes only for its own day (``dark_minutes_on``).
"""
from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.forecast_ledger import (
    DARK_DAY_MAX_MIN, ForecastLedger, dark_minutes_on,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)
from custom_components.solar_energy_management.coordinator.types import (
    PowerReadings,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
WARSAW = timezone(timedelta(hours=1))
D1, D2 = "2026-12-27", "2026-12-28"
NOON_D1 = datetime(2026, 12, 27, 12, 0, tzinfo=WARSAW)
LAST_D1 = datetime(2026, 12, 27, 23, 59, 55, tzinfo=WARSAW)
FIRST_D2 = datetime(2026, 12, 28, 0, 0, 5, tzinfo=WARSAW)
NOON_D2 = datetime(2026, 12, 28, 12, 0, tzinfo=WARSAW)


# ── the reader ─────────────────────────────────────────────────────────────

def _bare_reader():
    r = SensorReader.__new__(SensorReader)
    r._last_cycle_mono = None
    r._last_solar_dark = False
    r._solar_dark_s_today = 0.0
    return r


class TestReaderOwnsItsDay:
    def test_a_new_date_starts_at_zero(self):
        r = _bare_reader()
        r._accrue_solar_downtime(1000.0, D1)
        r._last_solar_dark = True
        r._accrue_solar_downtime(1000.0 + 40 * 60, D1)
        assert r._solar_dark_s_today == 40 * 60
        r._accrue_solar_downtime(1000.0 + 40 * 60 + 10, D2)
        assert r._solar_dark_s_today == 0.0
        assert r._solar_dark_day == D2

    def test_the_new_day_counts_its_own_dark_time(self):
        r = _bare_reader()
        r._accrue_solar_downtime(1000.0, D1)
        r._last_solar_dark = True
        r._accrue_solar_downtime(1600.0, D2)        # crossing: dropped
        r._accrue_solar_downtime(1660.0, D2)
        assert r._solar_dark_s_today == 60.0

    def test_same_date_keeps_adding(self):
        r = _bare_reader()
        r._accrue_solar_downtime(1000.0, D1)
        r._last_solar_dark = True
        r._accrue_solar_downtime(1030.0, D1)
        r._accrue_solar_downtime(1060.0, D1)
        assert r._solar_dark_s_today == 60.0

    def test_no_date_keeps_the_old_count(self):
        r = _bare_reader()
        r._accrue_solar_downtime(1000.0)
        r._last_solar_dark = True
        r._accrue_solar_downtime(1030.0)
        assert r._solar_dark_s_today == 30.0


def _dark_reader():
    """A real reader whose solar sensor HA does not have: every read is
    dark, and with no sun entity it is never night."""
    hass = MagicMock()
    hass.states.get.return_value = None
    reader = SensorReader(hass, {
        "solar_production_sensor": "sensor.solar",
        "grid_power_sensor": "sensor.grid",
    })
    reader._sign_vote_warmup = 0
    return reader


def _read(reader, when):
    with patch("homeassistant.util.dt.now", return_value=when):
        return reader.read_power()


class TestReadPower:
    def test_reading_names_its_date_and_midnight_starts_at_zero(self):
        reader = _dark_reader()
        first = _read(reader, NOON_D1)
        assert first.solar_downtime_day == D1
        reader._last_cycle_mono -= 40 * 60           # 40 dark minutes ago
        noon = _read(reader, LAST_D1)
        assert noon.solar_downtime_min_today >= 40.0
        assert noon.solar_downtime_day == D1
        reader._last_cycle_mono -= 10
        after = _read(reader, FIRST_D2)
        assert after.solar_downtime_day == D2
        assert after.solar_downtime_min_today == 0.0

    def test_field_defaults(self):
        assert PowerReadings().solar_downtime_day is None


# ── the learners ──────────────────────────────────────────────────────────

class TestDarkMinutesOn:
    def test_own_day(self):
        p = SimpleNamespace(solar_downtime_min_today=40.0, solar_downtime_day=D2)
        assert dark_minutes_on(p, D2) == 40.0

    def test_another_day_is_none_of_this_day(self):
        p = SimpleNamespace(solar_downtime_min_today=380.0, solar_downtime_day=D1)
        assert dark_minutes_on(p, D2) == 0.0

    def test_no_date_keeps_the_minutes(self):
        p = SimpleNamespace(solar_downtime_min_today=40.0)
        assert dark_minutes_on(p, D2) == 40.0

    def test_junk_is_zero(self):
        p = SimpleNamespace(solar_downtime_min_today="x", solar_downtime_day=D2)
        assert dark_minutes_on(p, D2) == 0.0


def _coord():
    c = SEMCoordinator.__new__(SEMCoordinator)
    c._storage = None
    c._forecast_ledger = None
    c._source_ledgers = None
    c._forecast_ledger_day = None
    c._forecast_reader = SimpleNamespace(
        peek_sources=lambda: {"solcast": {"today_kwh": 3.3, "tomorrow_kwh": 2.0}})
    return c


def _cycle(c, when, power, actual):
    fd = SimpleNamespace(forecast_today_kwh=3.3, forecast_tomorrow_kwh=2.0,
                         forecast_d2_kwh=1.8)
    with patch("homeassistant.util.dt.now", return_value=when):
        try:
            c._record_forecast_horizons(
                fd, SimpleNamespace(daily_solar=actual), when, power)
        except Exception:  # noqa: BLE001 — the publish tail needs a full coordinator
            pass


class TestLedgerAcrossMidnight:
    """The reporter's shape: one dark day, then a day with a readable
    reading. The second day must count."""

    def _days(self, c, reader):
        _cycle(c, NOON_D1, _read(reader, NOON_D1), 0.0)
        reader._last_cycle_mono -= 380 * 60           # 380 dark minutes
        _cycle(c, LAST_D1, _read(reader, LAST_D1), 0.0)
        reader._last_cycle_mono -= 10
        # the first cycle of the new day, with the reading made on it
        _cycle(c, FIRST_D2, _read(reader, FIRST_D2), 0.0)

    def test_the_day_after_a_dark_day_still_counts(self):
        c, reader = _coord(), _dark_reader()
        self._days(c, reader)
        led = c._forecast_ledger
        assert led.is_dark(D1)
        assert not led.is_dark(D2)
        assert c._source_ledgers["solcast"].is_dark(D1)
        assert not c._source_ledgers["solcast"].is_dark(D2)
        # D2 reads again by day: it settles, and it is a tomorrow sample
        live = SimpleNamespace(solar_downtime_min_today=0.0, solar_downtime_day=D2)
        _cycle(c, NOON_D2, live, 1.6)
        assert led.actual_for(D2) == 1.6
        assert led.forecast_for(D2, 1) == 2.0
        assert led.settled_samples(1) == 1

    def test_a_reading_from_before_midnight_is_not_the_new_day(self):
        """A cycle that read at 23:59:59 and settles at 00:00:00."""
        c = _coord()
        _cycle(c, NOON_D1, SimpleNamespace(solar_downtime_min_today=0.0,
                                           solar_downtime_day=D1), 2.0)
        late = SimpleNamespace(solar_downtime_min_today=380.0, solar_downtime_day=D1)
        _cycle(c, FIRST_D2, late, 0.0)
        assert not c._forecast_ledger.is_dark(D2)
        assert c._forecast_ledger.actual_for(D2) == 0.0      # it did settle
        assert not c._source_ledgers["solcast"].is_dark(D2)
        assert c._source_ledgers["solcast"].actual_for(D2) == 0.0

    def test_twin_the_new_day_dark_on_its_own_is_still_dark(self):
        c = _coord()
        own = SimpleNamespace(solar_downtime_min_today=DARK_DAY_MAX_MIN + 10,
                              solar_downtime_day=D2)
        _cycle(c, NOON_D2, own, 0.0)
        assert c._forecast_ledger.is_dark(D2)
        assert c._source_ledgers["solcast"].is_dark(D2)


class TestTrackerDay:
    def _c(self):
        c = _coord()
        led = ForecastLedger()
        led.settle_day(D1, 0.0, 380.0)
        c._forecast_ledger = led
        c._tracker_date = datetime(2026, 12, 27).date()   # not rolled yet
        return c

    def test_first_cycle_of_a_new_day_judges_the_new_day(self):
        c = self._c()
        p = SimpleNamespace(solar_downtime_min_today=0.0, solar_downtime_day=D2)
        assert c._solar_day_counts(p) is True

    def test_twin_new_day_dark_minutes_still_count_against_it(self):
        c = self._c()
        p = SimpleNamespace(solar_downtime_min_today=90.0, solar_downtime_day=D2)
        assert c._solar_day_counts(p) is False

    def test_no_date_falls_back_to_sems_day(self):
        c = self._c()
        p = SimpleNamespace(solar_downtime_min_today=0.0)
        assert c._solar_day_counts(p) is False


# ── one owner, one way in ──────────────────────────────────────────────────

#: Where the raw minutes may be read: the producer, the type, the one
#: helper, and the PV health display (today's figure, never stored).
_ALLOWED = {
    ("coordinator/sensor_reader.py", None),
    ("coordinator/types.py", None),
    ("coordinator/forecast_ledger.py", "dark_minutes_on"),
    ("coordinator/coordinator.py", "_pv_health_verdict"),
}


def _uses(path: pathlib.Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = []

    def walk(node, func):
        for child in ast.iter_child_nodes(node):
            f = func
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                f = child.name
            hit = ((isinstance(child, ast.Attribute)
                    and child.attr == "solar_downtime_min_today")
                   or (isinstance(child, ast.Constant)
                       and child.value == "solar_downtime_min_today"))
            if hit:
                out.append(f)
            walk(child, f)

    walk(tree, None)
    return out


def test_every_learner_takes_the_minutes_through_dark_minutes_on():
    bad = []
    paths = set()
    for glob in ("*.py", "coordinator/**/*.py", "features/**/*.py",
                 "devices/**/*.py", "analytics/**/*.py", "utils/**/*.py"):
        paths.update(ROOT.glob(glob))
    for path in sorted(paths):
        rel = path.relative_to(ROOT).as_posix()
        for func in _uses(path):
            if (rel, None) in _ALLOWED or (rel, func) in _ALLOWED:
                continue
            bad.append(f"{rel}:{func}")
    assert not bad, (
        "read the solar dark minutes through forecast_ledger.dark_minutes_on, "
        f"so a day never takes another day's minutes (#1569): {bad}")


def test_the_reader_alone_starts_a_new_day():
    """One owner: the reset that ran after the analytics is gone, and the
    read itself names the date of its minutes."""
    from .ast_contracts import assigns_attribute, calls
    assert not hasattr(SensorReader, "reset_solar_downtime")
    assert calls(SensorReader.read_power, "_accrue_solar_downtime")
    assert assigns_attribute(SensorReader.read_power, "readings",
                             "solar_downtime_day")


def test_diagnostics_show_the_ledger_by_day():
    from custom_components.solar_energy_management.diagnostics import (
        _forecast_ledger_view,
    )
    c = _coord()
    led = ForecastLedger()
    led.record(D2, 1, 2.0)
    led.settle_day(D1, 0.0, 380.0)
    led.settle_day(D2, 1.6, 0.0)
    c._forecast_ledger = led
    led.record("2026-12-29", 1, 2.2)                 # tomorrow: not shown
    c._sensor_reader = SimpleNamespace(_solar_dark_s_today=600.0,
                                       _solar_dark_day=D2)
    with patch("homeassistant.util.dt.now", return_value=NOON_D2):
        view = _forecast_ledger_view(c)
    assert [d["date"] for d in view["days"]] == [D1, D2]
    assert view["days"][0]["dark"] is True and view["days"][0]["actual_kwh"] is None
    assert view["days"][1] == {"date": D2, "today_kwh": None, "tomorrow_kwh": 2.0,
                               "d2_kwh": None, "actual_kwh": 1.6, "dark": False}
    assert view["days_d1"] == 1
    assert view["solar_dark_min_today"] == 10.0 and view["solar_dark_day"] == D2
    broken = SimpleNamespace(_forecast_ledger=SimpleNamespace(days=None))
    assert "error" in _forecast_ledger_view(broken)
