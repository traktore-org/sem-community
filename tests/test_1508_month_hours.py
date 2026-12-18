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
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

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
    return ec.EnergyCalculator({"update_interval": 10}, MagicMock())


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
    saved = calc.get_state()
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

@pytest.mark.unit
def test_no_reader_divides_a_total_by_the_day_of_the_month():
    """A period's kWh cover the hours SEM booked them in. ``x / now.day``
    (or ``/ day``) assumes SEM saw every day since the 1st."""
    found = []
    for path in PKG.rglob("*.py"):
        if {"tests", "tools", "__pycache__"} & set(path.relative_to(PKG).parts):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.BinOp)
                    and isinstance(node.op, (ast.Div, ast.FloorDiv))):
                continue
            right = node.right
            if ((isinstance(right, ast.Attribute) and right.attr == "day")
                    or (isinstance(right, ast.Name) and right.id == "day")):
                found.append(f"{path.relative_to(PKG)}:{node.lineno} {ast.unparse(node)}")
    assert not found, found


@pytest.mark.unit
def test_the_guard_sees_the_old_division():
    # the lint must catch the exact shape #1508 removed
    old = ast.parse("w = energy.monthly_home / day / 24.0 * 1000.0\n"
                    "a = y / today.day\n")
    hits = [n for n in ast.walk(old) if isinstance(n, ast.BinOp)
            and isinstance(n.op, ast.Div)
            and ((isinstance(n.right, ast.Attribute) and n.right.attr == "day")
                 or (isinstance(n.right, ast.Name) and n.right.id == "day"))]
    assert len(hits) == 2
