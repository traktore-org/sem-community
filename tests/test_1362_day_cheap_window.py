"""(#1362) A battery grid charge in a cheap DAY window.

@matekogon, G12w through a Schedule helper: cheap Mon-Fri 13:00-15:00 and
22:00-06:00 (0.6387 PLN), dear 06:00-13:00 and 15:00-22:00 (1.25 PLN). On
Tuesday 01.12 at 13:13 both packs were at 0 % inside the 13-15 window and
SEM did not charge: the scheduler planned only the night (21:00 + 9 h), and
the plan closed every priced day hour to the battery (#1311).

Now an install switch (default OFF) lets the scheduler plan the day too: the
next cheap hour before tonight's trigger, a charge sized for the dear hours
after it (minus the sun those hours get), bought only in that cheap window.
His own numbers: two packs of 15 kWh, 1300 W, efficiency 0.9, max target
50 %, minimum deficit 1 kWh, trigger 21:00.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
    bridge_slots,
    next_cheap_window,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    Demand,
    LedgerSlot,
    build_night_ledger,
    pack_night,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK = 1.25
OFF = 0.6387
ETA = 0.9
CAP = 30.0
CHARGE_W = 1300.0
COST = OFF / ETA          # what a stored kWh costs: 0.7097


def _at(hour, minute=0, day=1):
    """2026-11-30 is a Monday; day=1 is Tuesday 01.12 (his report)."""
    return datetime(2026, 11, 30, tzinfo=TZ) + timedelta(
        days=day, hours=hour, minutes=minute)


def _g12w():
    return CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[
            {"days": [0, 1, 2, 3, 4], "start": "06:00", "end": "13:00",
             "tariff": "ht"},
            {"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "22:00",
             "tariff": "ht"},
        ],
    )


def _flat():
    return CalendarTariffProvider(None, peak_rate=PEAK, off_peak_rate=PEAK,
                                  export_rate=0.0, rules=[])


def _scheduler(day=True):
    return BatteryChargeScheduler(None, SchedulerConfig(
        enabled=True, battery_capacity_kwh=CAP,
        battery_usable_capacity_kwh=CAP, battery_max_charge_power_w=CHARGE_W,
        roundtrip_efficiency=ETA, max_target_soc=50.0, min_deficit_kwh=1.0,
        trigger_hour=21, planning_window_hours=9, day_charge_enabled=day))


HOUSE_W = [900.0] * 24
DARK = [0.0] * 24
SUNNY = [0.0] * 2 + [2500.0] * 4 + [0.0] * 18   # 15:00-19:00 sun from 13:00


def _price_at(prov):
    return prov.get_price_at


def _day_inputs(prov, now, sun):
    """What the coordinator hands the scheduler in the day window."""
    win = next_cheap_window(now, _price_at(prov), COST, open_before=_at(21))
    if win is None:
        return None, []
    start, end = win
    hours = 24
    rows = bridge_slots(end, HOUSE_W[:hours], sun[:hours], _price_at(prov),
                        through_sun=True, stop_price=COST)
    return end, rows


# ── 1. the day window opens only with the switch ───────────────────────────
class TestTheWindow:
    def test_switch_off_the_day_never_plans(self):
        s = _scheduler(day=False)
        assert not s.in_day_window(_at(12, 30))
        assert not s.should_trigger_evaluation(_at(12, 30))

    def test_switch_on_the_day_plans(self):
        s = _scheduler(day=True)
        assert s.in_day_window(_at(12, 30))
        assert s.should_trigger_evaluation(_at(12, 30))

    def test_the_night_window_is_still_the_night(self):
        s = _scheduler(day=True)
        assert not s.in_day_window(_at(22, 30))
        assert not s.in_day_window(_at(3, 0, day=2))
        assert s.should_trigger_evaluation(_at(21, 0))


# ── 2. the next cheap window, and the dear hours after it ──────────────────
class TestTheDayInputs:
    def test_his_tuesday_finds_13_to_15(self):
        win = next_cheap_window(_at(12, 30), _price_at(_g12w()), COST,
                                open_before=_at(21))
        assert win == (_at(13), _at(15))

    def test_inside_the_window_it_is_the_rest_of_it(self):
        win = next_cheap_window(_at(13, 20), _price_at(_g12w()), COST,
                                open_before=_at(21))
        assert win[1] == _at(15)

    def test_after_the_window_there_is_none_before_the_night(self):
        assert next_cheap_window(_at(16), _price_at(_g12w()), COST,
                                 open_before=_at(21)) is None

    def test_a_flat_tariff_has_none(self):
        assert next_cheap_window(_at(12, 30), _price_at(_flat()), COST,
                                 open_before=_at(21)) is None

    def test_the_dear_evening_is_counted_until_22(self):
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert end == _at(15)
        dear = [k for p, k in rows if p is not None and p > COST]
        assert sum(dear) == pytest.approx(7 * 0.9)      # 15:00-22:00 at 900 W

    def test_sun_in_the_evening_is_free_energy(self):
        _, rows = _day_inputs(_g12w(), _at(12, 30), SUNNY)
        assert any(k < 0 for _, k in rows)


# ── 3. the verdict: dark day charges, sunny day does not ───────────────────
def _evaluate(s, rows, deadline, soc=0.0):
    return s.evaluate(
        current_soc=soc, forecast_tomorrow_kwh=0.0,
        expected_consumption_kwh=0.0, off_peak_rate=OFF, peak_rate=PEAK,
        forecast_available=True, floor_soc=0.0, bridge_slots=rows,
        day_deadline=deadline)


class TestTheVerdict:
    def test_a_dark_day_charges_for_the_evening(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        d = _evaluate(s, rows, end)
        assert d.state == SchedulerState.SCHEDULED
        assert d.day_deadline == _at(15)
        assert d.deficit_kwh == pytest.approx(6.3, abs=0.01)
        assert d.target_soc == pytest.approx(21.0, abs=0.1)     # 6.3 of 30
        assert d.max_charge_price == pytest.approx(PEAK * ETA)

    def test_a_sunny_afternoon_needs_no_grid(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), SUNNY)
        d = _evaluate(s, rows, end)
        assert d.state == SchedulerState.NOT_NEEDED

    def test_a_pack_already_holding_the_evening_needs_none(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert _evaluate(s, rows, end, soc=30.0).state == SchedulerState.NOT_NEEDED

    def test_the_target_follows_the_pack_not_the_morning(self):
        """In the day there is no night anchor: a pack that drained in the
        dear morning is charged from where it is."""
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        s.evaluate(current_soc=40.0, forecast_tomorrow_kwh=0.0,
                   expected_consumption_kwh=0.0, off_peak_rate=OFF,
                   peak_rate=PEAK, forecast_available=True,
                   bridge_slots=rows, day_deadline=end)
        d = _evaluate(s, rows, end, soc=5.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(21.0, abs=0.1)

    def test_a_day_verdict_ends_when_its_window_has_passed(self):
        """.175, 02.12: after the cheap window the scheduler still read
        SCHEDULED until the night. No cheap hours left → not needed."""
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert _evaluate(s, rows, end).state == SchedulerState.SCHEDULED
        d = s.no_day_window(_at(16))
        assert d.state == SchedulerState.NOT_NEEDED
        assert d.day_deadline is None
        assert not s.should_trigger_evaluation(_at(16, 10))

    def test_a_night_verdict_has_no_day_deadline(self):
        s = _scheduler()
        d = s.evaluate(current_soc=0.0, forecast_tomorrow_kwh=0.0,
                       expected_consumption_kwh=13.4, off_peak_rate=OFF,
                       peak_rate=PEAK, forecast_available=True)
        assert d.state == SchedulerState.SCHEDULED
        assert d.day_deadline is None


# ── 4. the plan books it in the cheap day hours only ───────────────────────
def _day_ledger(start_h=12, end_h=24):
    prov = _g12w()
    t0 = _at(start_h)
    slots = [LedgerSlot(start=t0 + timedelta(hours=k),
                        end=t0 + timedelta(hours=k + 1),
                        price=prov.get_price_at(t0 + timedelta(hours=k)),
                        home_w=900.0)
             for k in range(end_h - start_h)]
    return build_night_ledger(slots, soc_kwh=0.0, floor_kwh=0.0,
                              max_discharge_w=5000.0, peak_limit_w=0.0,
                              capacity_kwh=CAP)


class TestThePlan:
    def test_the_charge_lands_13_to_15(self):
        demand = Demand(id="battery", kind="battery", energy_kwh=6.3,
                        max_power_w=CHARGE_W, source="grid",
                        deadline=_at(15), max_price=PEAK * ETA)
        plan = pack_night([demand], _day_ledger())
        blocks = [a for a in plan.allocations if a.demand_id == "battery"]
        assert blocks
        assert min(a.start for a in blocks) >= _at(13)
        assert max(a.end for a in blocks) <= _at(15)
        assert all(a.price <= OFF + 1e-9 for a in blocks)


# ── 5. the coordinator wires it through the one plan demand ────────────────
def _reads_day_deadline(fn) -> bool:
    """An AST read of ``day_deadline`` (attribute or getattr name) in ``fn``."""
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "day_deadline":
            return True
        if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr"
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "day_deadline"):
            return True
    return False


def test_the_battery_demand_takes_the_day_deadline():
    assert _reads_day_deadline(coord_mod.SEMCoordinator._shadow_energy_plan)


def test_the_night_end_reset_keeps_a_day_verdict():
    assert _reads_day_deadline(coord_mod.SEMCoordinator._run_battery_pipeline)
