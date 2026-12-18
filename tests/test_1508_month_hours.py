"""#1508 — a month's home kWh were divided by the day of the month.

Until the consumption predictor has learned the house (cold start), the plan
reads the house as this month's home kWh averaged over the month. The
average divided by the days since the 1st. On a month SEM began late, the
kWh cover far fewer: the reporter's 25 hours (51.73 kWh, a ~2.07 kW house)
read 51.73 / 18 / 24 = 119.7 W on the 18th, and every grid slot of the plan
said 119.7 W. The same 48 kWh in 24 hours read 286 W on the 7th and 71 W on
the 28th.

The calculator now counts the hours it books, beside the kWh, in the same
store; the month's kWh over those hours is the average. The PV annual
yield projection made the same division (class 156, round 2).
"""
from __future__ import annotations

import ast
import inspect
import pathlib
from datetime import date, datetime, timedelta, timezone
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.analytics.consumption_predictor import (
    ConsumptionPredictor,
)
from custom_components.solar_energy_management.analytics.pv_performance import (
    PVPerformanceAnalyzer,
)
from custom_components.solar_energy_management.coordinator import (
    analytics_cycle,
    energy_calculator as ec,
)
from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.types import (
    MIN_MONTH_HOURS,
    EnergyTotals,
    PowerReadings,
)
from custom_components.solar_energy_management.utils.time_manager import TimeManager

PKG = pathlib.Path(ec.__file__).resolve().parents[1]
DEFAULT_W = 18.0 / 24.0 * 1000.0   # the config estimate: 18 kWh a day


def _host():
    """The mixin's reader with a cold predictor and the default config."""
    host = SimpleNamespace(_predictor=ConsumptionPredictor(), config={})
    assert host._predictor.training_status == "cold_start"
    return host


def _night_w(host, energy):
    return EVControlMixin._expected_night_home_w(host, energy)


def _calculator():
    """A calculator on a real time manager (its state must save as JSON)."""
    return _MeteredHome(metered=False).calc


def _run(calc, freezer, start, hours, step_s=110, home_w=2000.0):
    """Book ``hours`` of a steady house, one cycle every ``step_s``."""
    t = start
    freezer.move_to(t)
    energy = calc.calculate_energy(PowerReadings(home_consumption_power=home_w))
    end = start + timedelta(hours=hours)
    while t < end:
        t = min(end, t + timedelta(seconds=step_s))
        freezer.move_to(t)
        energy = calc.calculate_energy(PowerReadings(home_consumption_power=home_w))
    return energy


# --------------------------------------------------------------------------
# The reader: the month's kWh over the hours they cover
# --------------------------------------------------------------------------

@pytest.mark.unit
def test_the_reporters_month_reads_the_house_not_120_w(freezer):
    freezer.move_to(datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc))
    energy = EnergyTotals(monthly_home=51.73, monthly_hours=25.0)
    w = _night_w(_host(), energy)
    assert w == pytest.approx(2069.2, abs=0.5)
    assert w > 10 * 119.7


@pytest.mark.unit
@pytest.mark.parametrize("day", [7, 14, 21, 28])
def test_the_same_history_reads_the_same_on_any_day(freezer, day):
    freezer.move_to(datetime(2026, 12, day, 8, 0, tzinfo=timezone.utc))
    energy = EnergyTotals(monthly_home=48.0, monthly_hours=24.0)
    assert _night_w(_host(), energy) == pytest.approx(2000.0)


@pytest.mark.unit
def test_a_whole_month_reads_as_before(freezer):
    # SEM ran all month: the hours are the days since the 1st, so the
    # average is what the old division gave on a month SEM saw whole
    freezer.move_to(datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc))
    energy = EnergyTotals(monthly_home=17 * 24.0, monthly_hours=17 * 24.0)
    assert _night_w(_host(), energy) == pytest.approx(1000.0)


@pytest.mark.unit
@pytest.mark.parametrize("hours", [0.0, 5.0, MIN_MONTH_HOURS - 0.01])
def test_less_than_a_day_of_hours_keeps_the_config_estimate(freezer, hours):
    freezer.move_to(datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc))
    energy = EnergyTotals(monthly_home=10.0, monthly_hours=hours)
    assert _night_w(_host(), energy) == pytest.approx(DEFAULT_W)


@pytest.mark.unit
def test_an_energy_without_hours_keeps_the_config_estimate(freezer):
    # a reader handed totals from before the hours (or a test double)
    # must not divide by the calendar again
    freezer.move_to(datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc))
    assert _night_w(_host(), SimpleNamespace(monthly_home=51.73)) == pytest.approx(DEFAULT_W)
    assert _night_w(_host(), None) == pytest.approx(DEFAULT_W)


# --------------------------------------------------------------------------
# The calculator counts the hours beside the kWh
# --------------------------------------------------------------------------

@pytest.mark.unit
def test_a_fresh_install_late_in_the_month_counts_its_own_hours(freezer):
    """End to end: installed on the 17th at 07:00, read on the 18th at
    08:00 — 25 hours of a 2 kW house."""
    calc = _calculator()
    energy = _run(calc, freezer, datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc), 25)
    assert energy.monthly_hours == pytest.approx(25.0, abs=0.05)
    assert energy.monthly_home == pytest.approx(50.0, abs=0.2)
    assert _night_w(_host(), energy) == pytest.approx(2000.0, rel=0.01)


@pytest.mark.unit
def test_a_skipped_cycle_books_neither_kwh_nor_hours(freezer):
    calc = _calculator()
    start = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    energy = _run(calc, freezer, start, 24)
    hours, kwh = energy.monthly_hours, energy.monthly_home
    # SEM was down for an hour: the next cycle skips (#integration gap)
    freezer.move_to(start + timedelta(hours=25))
    energy = calc.calculate_energy(PowerReadings(home_consumption_power=2000.0))
    assert energy.monthly_hours == pytest.approx(hours)
    assert energy.monthly_home == pytest.approx(kwh)


@pytest.mark.unit
def test_the_new_month_counts_from_zero(freezer):
    calc = _calculator()
    energy = _run(calc, freezer, datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc), 3)
    assert energy.monthly_hours == pytest.approx(1.0, abs=0.05)
    assert energy.monthly_home == pytest.approx(2.0, abs=0.1)
    assert f"{ec.SEEN_HOURS}_2026_11" not in calc._monthly_cost_accumulators


@pytest.mark.unit
def test_the_hours_survive_a_restart(freezer):
    calc = _calculator()
    start = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    _run(calc, freezer, start, 25)
    saved = _through_the_store(calc.get_state())
    again = _calculator()
    again.restore_state(saved)
    hours = again._monthly_cost_accumulators[f"{ec.SEEN_HOURS}_2026_12"]
    assert isinstance(hours, float)
    assert hours == pytest.approx(25.0, abs=0.05)
    # and the next cycle builds on them
    freezer.move_to(start + timedelta(hours=25, seconds=100))
    again._last_update = start + timedelta(hours=25)
    energy = again.calculate_energy(PowerReadings(home_consumption_power=2000.0))
    assert energy.monthly_hours == pytest.approx(25.03, abs=0.05)


@pytest.mark.unit
def test_a_store_from_before_reads_the_month_as_it_did(freezer):
    """Upgrade mid-month: the month's rows began at a time nobody kept, so
    they are read as covering the time since the 1st, as every reader did."""
    freezer.move_to(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    calc = _calculator()
    calc.restore_state({
        "monthly_accumulators": {"home_2026_12": 420.0, "solar_2026_12": 80.0},
        "monthly_cost_accumulators": {"cost_import_2026_12": 30.0},
    })
    assert calc._monthly_cost_accumulators[f"{ec.SEEN_HOURS}_2026_12"] == pytest.approx(
        17 * 24 + 12)
    assert calc._monthly_cost_accumulators["cost_import_2026_12"] == 30.0


@pytest.mark.unit
def test_a_store_with_the_hours_or_without_the_month_is_left_alone(freezer):
    freezer.move_to(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    calc = _calculator()
    calc.restore_state({
        "monthly_accumulators": {"home_2026_12": 51.73},
        "monthly_cost_accumulators": {f"{ec.SEEN_HOURS}_2026_12": 25.0},
    })
    assert calc._monthly_cost_accumulators[f"{ec.SEEN_HOURS}_2026_12"] == 25.0
    # restarted across the month end: no row of this month yet
    other = _calculator()
    other.restore_state({"monthly_accumulators": {"home_2026_11": 600.0}})
    assert f"{ec.SEEN_HOURS}_2026_12" not in other._monthly_cost_accumulators


@pytest.fixture
def zurich():
    dt_util.set_default_time_zone(ZoneInfo("Europe/Zurich"))
    yield ZoneInfo("Europe/Zurich")
    dt_util.set_default_time_zone(timezone.utc)


@pytest.mark.unit
@pytest.mark.parametrize("now, hours", [
    # March: the clocks go forward an hour on the 29th
    ((2026, 3, 31, 12, 0), 30 * 24 + 12 - 1),
    # October: back an hour on the 25th
    ((2026, 10, 31, 12, 0), 30 * 24 + 12 + 1),
    ((2026, 12, 18, 12, 0), 17 * 24 + 12),
])
def test_the_seed_counts_real_hours_in_the_homes_zone(freezer, zurich, now, hours):
    freezer.move_to(datetime(*now, tzinfo=zurich))
    mk = f"{now[0]}_{now[1]}"
    calc = _calculator()
    calc.restore_state({"monthly_accumulators": {f"home_{mk}": 100.0}})
    assert calc._monthly_cost_accumulators[f"{ec.SEEN_HOURS}_{mk}"] == pytest.approx(hours)


@pytest.mark.unit
def test_the_hours_are_never_counted_as_money(freezer):
    freezer.move_to(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    def _costs(with_hours):
        calc = ec.EnergyCalculator({"update_interval": 10, "tariff_mode": "dynamic"},
                                   MagicMock())
        today = date(2026, 12, 18)
        calc._accumulate_cost("cost_import", today, "2026_12", "2026", 4.0)
        calc._accumulate_cost("cost_export", today, "2026_12", "2026", 1.0)
        if with_hours:
            calc._accumulate_cost(ec.SEEN_HOURS, today, "2026_12", "2026", 400.0)
        return asdict(calc.calculate_costs(EnergyTotals(
            daily_grid_import=10.0, monthly_grid_import=10.0, yearly_grid_import=10.0)))
    assert _costs(True) == _costs(False)


@pytest.mark.unit
def test_every_totals_path_carries_the_hours():
    # the gap path returns stored totals: they must carry the hours too
    calc = _calculator()
    today = date(2026, 12, 18)
    calc._monthly_accumulators["home_2026_12"] = 51.73
    calc._monthly_cost_accumulators[f"{ec.SEEN_HOURS}_2026_12"] = 25.0
    energy = calc._build_current_totals(today, "2026_12", "2026")
    assert energy.monthly_home == 51.73 and energy.monthly_hours == 25.0


# --------------------------------------------------------------------------
# A home row the meters back covers the time SEM did not see (review)
# --------------------------------------------------------------------------

IMPORT = "sensor.p1_import"
HOUSE_W = 2000.0


class _MeteredHome:
    """A battery-less, sun-less house on a grid import counter: from its
    second day the home row is the counters' balance (#628)."""

    def __init__(self, metered=True):
        self.values = {IMPORT: 1000.0}
        hass = Mock()
        hass.data = {}
        hass.config = Mock()
        hass.config.config_dir = "/config"
        hass.states.get = self._get
        self.hass = hass
        self.metered = metered
        self.calc = self._calc()

    def _get(self, eid):
        if eid not in self.values:
            return None
        return SimpleNamespace(state=str(self.values[eid]),
                               attributes={"unit_of_measurement": "kWh"})

    def _calc(self):
        calc = ec.EnergyCalculator({"update_interval": 10}, TimeManager(self.hass))
        if self.metered:
            calc.configure_solar_counters(self.hass, [], True)
            calc.configure_meter_counters(self.hass, {"grid_import": [IMPORT]}, True)
        return calc

    def run(self, freezer, t, seconds, step=10):
        energy = None
        end = t + timedelta(seconds=seconds)
        while t < end:
            freezer.move_to(t)
            energy = self.calc.calculate_energy(PowerReadings(
                home_consumption_power=HOUSE_W, grid_import_power=HOUSE_W))
            t += timedelta(seconds=step)
            self.values[IMPORT] += HOUSE_W * step / 3600 / 1000
        return energy, t

    def outage(self, seconds):
        # SEM sees nothing; the house draws and the meter counts on
        self.values[IMPORT] += HOUSE_W * seconds / 3600 / 1000


def _through_the_store(state):
    """The real save and load path, and JSON between them."""
    import json
    from custom_components.solar_energy_management.coordinator import storage
    store = SimpleNamespace(_daily_data={}, _energy_data={})
    storage.SEMStorage.import_energy_calculator_state(store, state)
    store._daily_data = json.loads(json.dumps(store._daily_data))
    store._energy_data = json.loads(json.dumps(store._energy_data))
    return storage.SEMStorage.export_energy_calculator_state(store)


def _avg_w(energy):
    return energy.monthly_home / energy.monthly_hours * 1000.0


@pytest.mark.unit
def test_an_outage_the_meter_counted_is_in_the_hours_too(freezer):
    home = _MeteredHome()
    t0 = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    energy, t = home.run(freezer, t0, 30 * 3600)
    assert "home" in home.calc._counter_backed
    assert _avg_w(energy) == pytest.approx(HOUSE_W, rel=0.01)
    home.outage(6 * 3600)          # the 18th, 13:00 to 19:00
    energy, t = home.run(freezer, t + timedelta(hours=6), 600)
    # the row took the meter's 12 kWh; the hours take the 6 hours with them
    assert energy.monthly_home == pytest.approx(72.3, abs=0.2)
    assert energy.monthly_hours == pytest.approx(36.2, abs=0.1)
    assert _avg_w(energy) == pytest.approx(HOUSE_W, rel=0.01)
    assert _night_w(_host(), energy) == pytest.approx(HOUSE_W, rel=0.01)


@pytest.mark.unit
def test_a_restart_the_meter_counted_is_in_the_hours_too(freezer):
    home = _MeteredHome()
    t0 = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    _, t = home.run(freezer, t0, 30 * 3600)
    saved = _through_the_store(home.calc.get_state())
    home.outage(3 * 3600)          # HA restarts for 3 hours
    home.calc = home._calc()
    home.calc.restore_state(saved)
    assert home.calc._day_began["day"] == "2026-12-18"
    energy, _ = home.run(freezer, t + timedelta(hours=3), 600)
    assert "home" in home.calc._counter_backed
    assert energy.monthly_hours == pytest.approx(33.2, abs=0.1)
    assert _avg_w(energy) == pytest.approx(HOUSE_W, rel=0.01)


@pytest.mark.unit
def test_a_row_the_integrator_keeps_counts_only_the_booked_hours(freezer):
    # no counter: the outage's kWh are not in the row, so neither are its hours
    home = _MeteredHome(metered=False)
    t0 = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)
    _, t = home.run(freezer, t0, 30 * 3600)
    energy, _ = home.run(freezer, t + timedelta(hours=6), 600)
    assert "home" not in home.calc._counter_backed
    assert energy.monthly_hours == pytest.approx(30.17, abs=0.05)
    assert _avg_w(energy) == pytest.approx(HOUSE_W, rel=0.01)


@pytest.mark.unit
def test_the_day_start_survives_only_whole(freezer):
    freezer.move_to(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
    for bad in (None, "x", {"day": "2026-12-18"}, {"day": 1, "at": 5.0},
                {"day": "2026-12-18", "at": float("nan")}):
        calc = _calculator()
        calc.restore_state({"day_began": bad, "monthly_accumulators": {}})
        assert calc._day_began == {}
    calc = _calculator()
    calc.restore_state({"day_began": {"day": "2026-12-18", "at": 1.5e9}})
    assert calc._day_began == {"day": "2026-12-18", "at": 1.5e9}


# --------------------------------------------------------------------------
# The sibling: the PV annual yield projection
# --------------------------------------------------------------------------

def _pv():
    return PVPerformanceAnalyzer(hass=MagicMock(), system_size_kwp=10.0)


@pytest.mark.unit
@pytest.mark.parametrize("day", [3, 18, 28])
def test_the_annual_yield_reads_the_hours_not_the_day(freezer, day):
    # 40 kWh on 10 kWp in 48 hours: 2 kWh/kWp a day, 730 a year — on any day
    freezer.move_to(datetime(2026, 6, day, 12, 0, tzinfo=timezone.utc))
    data = _pv().update(daily_solar_kwh=20.0, monthly_solar_kwh=40.0,
                        current_solar_power_w=0.0, monthly_hours=48.0)
    assert data.annual_specific_yield == pytest.approx(730.0)
    assert data.yield_path == "computed_with_annual_projection"


@pytest.mark.unit
def test_no_hours_gives_no_annual_yield():
    data = _pv().update(daily_solar_kwh=2.0, monthly_solar_kwh=4.0,
                        current_solar_power_w=0.0)
    assert data.annual_specific_yield == 0.0
    assert data.yield_path == "computed_no_annual"


@pytest.mark.unit
def test_the_cycle_hands_the_hours_to_the_pv_analyzer():
    tree = ast.parse(inspect.getsource(analytics_cycle))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "update"
             and isinstance(n.func.value, ast.Attribute)
             and n.func.value.attr == "_pv_analyzer"]
    assert len(calls) == 1
    kw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert kw.get("monthly_hours") == "energy.monthly_hours"


# --------------------------------------------------------------------------
# Guard: no reader divides by the day of the month
# --------------------------------------------------------------------------

def _day_divisions(tree):
    """Divisions whose divisor reads a day of the month or year, or a count
    of calendar days: ``x / now.day``, ``x / max(1, day)``,
    ``x / (now - start).days``, ``x / t.tm_yday``."""
    def _calendar(node):
        # ``len(day)`` counts a list's items, not days of the calendar
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "len"):
            return False
        if ((isinstance(node, ast.Attribute) and node.attr in ("day", "days", "tm_yday"))
                or (isinstance(node, ast.Name) and node.id in ("day", "days"))):
            return True
        return any(_calendar(child) for child in ast.iter_child_nodes(node))
    return [n for n in ast.walk(tree)
            if isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Div, ast.FloorDiv))
            and _calendar(n.right)]


@pytest.mark.unit
def test_no_reader_divides_a_total_by_calendar_days():
    """A period's kWh cover the hours SEM booked them in. ``x / now.day``
    assumes SEM saw every day since the 1st."""
    found = []
    for path in PKG.rglob("*.py"):
        if {"tests", "tools", "__pycache__"} & set(path.relative_to(PKG).parts):
            continue
        for node in _day_divisions(ast.parse(path.read_text(encoding="utf-8"))):
            found.append(f"{path.relative_to(PKG)}:{node.lineno} {ast.unparse(node)}")
    assert not found, found


@pytest.mark.unit
def test_the_guard_sees_the_old_division():
    # the lint catches the shape #1508 removed, and its near forms
    old = ast.parse(
        "w = energy.monthly_home / day / 24.0 * 1000.0\n"
        "a = y / today.day\n"
        "b = y / max(1, now.day)\n"
        "c = y / float(today.day * 24)\n"
        "d = y / (now - start).days\n"
        "e = y / now.timetuple().tm_yday\n")
    assert len(_day_divisions(old)) == 6
    # a division by a fixed span is not a calendar read
    fine = ast.parse("f = y / timedelta(days=1).total_seconds()\n"
                     "g = (now - start).days / 365.25\n"
                     "h = sum(day) / len(day)\n")
    assert _day_divisions(fine) == []
