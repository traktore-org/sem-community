"""(#1362) A battery grid charge started at 21:30, in a peak hour.

@matekogon, G12w through a Schedule helper: peak Mon-Fri 06:00-13:00 and
15:00-22:00 at 1.25 PLN, off-peak 0.64 PLN. On Monday 30.11 the plan put
"battery charges" from 21:30 on and SEM charged from the grid at the peak
price. The card said "doesn't fit: 10.3 of 13.4 kWh".

Cause: the scheduler's break-even passed on the cheap hours (the average of
the cheapest 4 h against tomorrow's daytime rate). The plan then packed the
whole deficit by price, and when the cheap hours could not hold it, it took
the next priced hours: the peak ones. A kWh bought at the peak price and used
at the peak price loses the round-trip and the wear. Nothing told the packer
where a charge stops paying.

Now the scheduler's SCHEDULED verdict carries ``max_charge_price``: the same
break-even, per hour, ``(daytime rate - wear) x efficiency``. The battery
demand takes it as ``Demand.max_price``; the packer closes every priced
hour at or above it (sun hours stay open: the surplus is not bought). The
verdict keeps it across a restart. The simulator's night plan reads it too.
"""
from __future__ import annotations

import ast
import random
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.analytics.simulation.battery_sim import (
    SimHour,
    SimParams,
    plan_night,
)
from custom_components.solar_energy_management.analytics.simulation.hourly_day import (
    HourlyDay,
)
from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator import ev_night_targets
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerDecision,
    SchedulerState,
    restore_battery_verdict,
    serialize_battery_verdict,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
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

from .test_638_shadow_mode import (  # noqa: F401 — fixtures come along
    _DayCapableTime,
    _fake_self,
    _power,
)

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK = 1.25
OFF = 0.6387
ETA = 0.92
CAP = 15.0
CHARGE_W = 1300.0
REPO = Path(__file__).resolve().parents[1]


def _at(day, hour, minute=0):
    """2026-11-30 is a Monday (the reporter's night)."""
    base = datetime(2026, 11, 30, tzinfo=TZ)
    return base + timedelta(days=day, hours=hour, minutes=minute)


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


def _scheduler(cycle_cost=0.0, eta=ETA, power_w=CHARGE_W):
    return BatteryChargeScheduler(None, SchedulerConfig(
        enabled=True, battery_capacity_kwh=CAP,
        battery_usable_capacity_kwh=CAP, battery_max_charge_power_w=power_w,
        roundtrip_efficiency=eta, battery_cycle_cost=cycle_cost,
        max_target_soc=95.0, min_deficit_kwh=0.5))


def _evaluate(sched, *, off, peak, soc=2.0, need=13.4, price_now=0.5):
    return sched.evaluate(
        current_soc=soc, forecast_tomorrow_kwh=0.0,
        expected_consumption_kwh=need, off_peak_rate=off, peak_rate=peak,
        forecast_available=True, current_price=price_now)


# ---------------------------------------------------------------------------
# The scheduler: one break-even, asked per hour
# ---------------------------------------------------------------------------

class TestTheVerdictCarriesTheBreakEven:

    def test_a_scheduled_night_names_the_dearest_hour_that_pays(self):
        d = _evaluate(_scheduler(), off=OFF, peak=1.156)
        assert d.state is SchedulerState.SCHEDULED
        assert d.max_charge_price == pytest.approx(1.156 * ETA)
        assert OFF < d.max_charge_price < PEAK

    def test_the_wear_lowers_it(self):
        d = _evaluate(_scheduler(cycle_cost=0.05), off=OFF, peak=1.156)
        assert d.max_charge_price == pytest.approx((1.156 - 0.10) * ETA)

    def test_the_limit_says_yes_exactly_where_the_break_even_does(self):
        """Oracle: for any price p, an hour at p is open exactly when the
        scheduler's own break-even, asked with p as the charge price,
        says SCHEDULED."""
        rng = random.Random(1362)
        checked = 0
        for _ in range(300):
            peak = rng.uniform(0.05, 2.0)
            eta = rng.uniform(0.6, 1.0)
            wear = rng.uniform(0.0, 0.08)
            sched = _scheduler(cycle_cost=wear, eta=eta)
            limit = _evaluate(sched, off=0.0, peak=peak).max_charge_price
            if limit is None:
                continue        # the wear alone eats the peak price
            for p in (rng.uniform(0.0, 2.5) for _ in range(5)):
                if abs(p - limit) < 1e-9:
                    continue
                pays = _evaluate(_scheduler(cycle_cost=wear, eta=eta),
                                 off=p, peak=peak).state
                assert (p < limit) == (pays is SchedulerState.SCHEDULED), (
                    p, limit, peak, eta, wear)
                checked += 1
        assert checked > 500

    def test_a_negative_price_charge_books_only_hours_that_pay_to_take(self):
        d = _evaluate(_scheduler(), off=OFF, peak=1.156, price_now=-0.1)
        assert d.price_forced is True
        assert d.max_charge_price == 0.0

    def test_a_negative_price_charge_restored_keeps_its_limit(self):
        """``price_forced`` is not saved, so the restored verdict is plan
        gated: its limit keeps the plan off the positive hours."""
        d = _evaluate(_scheduler(), off=OFF, peak=1.156, price_now=-0.1)
        sched = _scheduler()
        restore_battery_verdict(sched, serialize_battery_verdict(d))
        assert sched.decision.price_forced is False
        assert sched.decision.max_charge_price == 0.0
        night = _night([-0.05, OFF, OFF])
        plan = pack_night([_battery(sched.decision.max_charge_price, kwh=3.0)],
                          _ledger(night))
        assert [a.start for a in plan.allocations] == [night[0].start]

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), "1.2", True])
    def test_a_rate_that_is_no_number_is_no_rate(self, bad):
        for off, peak in ((OFF, bad), (bad, 1.156)):
            d = _evaluate(_scheduler(), off=off, peak=peak)
            assert d.state is SchedulerState.NOT_PROFITABLE
            assert d.max_charge_price is None

    def test_a_verdict_that_does_not_charge_has_no_limit(self):
        d = _evaluate(_scheduler(), off=1.2, peak=1.156)
        assert d.state is SchedulerState.NOT_PROFITABLE
        assert d.max_charge_price is None


class TestTheLimitSurvivesARestart:

    def test_round_trip(self):
        d = _evaluate(_scheduler(), off=OFF, peak=1.156)
        sched = _scheduler()
        restore_battery_verdict(sched, serialize_battery_verdict(d))
        assert sched.decision.state is SchedulerState.SCHEDULED
        assert sched.decision.max_charge_price == pytest.approx(
            d.max_charge_price)

    def test_a_record_from_before_restores_with_no_limit(self):
        sched = _scheduler()
        restore_battery_verdict(sched, {
            "state": "scheduled", "target_soc": 90.0, "deficit_kwh": 13.0,
            "charge_power_w": 1300.0, "duration_min": 60,
            "evaluated_at": None})
        assert sched.decision.state is SchedulerState.SCHEDULED
        assert sched.decision.max_charge_price is None

    @pytest.mark.parametrize("junk", ["abc", [1], {"a": 1}, True, float("nan")])
    def test_a_junk_limit_is_no_limit_and_keeps_the_verdict(self, junk):
        sched = _scheduler()
        restore_battery_verdict(sched, {
            "state": "scheduled", "target_soc": 90.0, "deficit_kwh": 13.0,
            "charge_power_w": 1300.0, "max_charge_price": junk})
        assert sched.decision.state is SchedulerState.SCHEDULED
        assert sched.decision.max_charge_price is None

    def test_the_stored_value_is_a_plain_number(self):
        d = _evaluate(_scheduler(), off=OFF, peak=1.156)
        stored = serialize_battery_verdict(d)
        assert type(stored["max_charge_price"]) is float


# ---------------------------------------------------------------------------
# The packer: no grid hour at or above the limit
# ---------------------------------------------------------------------------

def _night(prices, start_hour=21):
    t0 = _at(0, start_hour)
    return [LedgerSlot(start=t0 + timedelta(hours=k),
                       end=t0 + timedelta(hours=k + 1), price=p,
                       home_w=400.0)
            for k, p in enumerate(prices)]


def _ledger(slots, soc_kwh=0.3):
    return build_night_ledger(slots, soc_kwh=soc_kwh, floor_kwh=0.0,
                              max_discharge_w=5000.0, peak_limit_w=0.0,
                              capacity_kwh=CAP)


def _battery(max_price, kwh=13.4):
    return Demand(id="battery", kind="battery", energy_kwh=kwh,
                  max_power_w=CHARGE_W, source="grid", max_price=max_price)


G12W_NIGHT = [PEAK] + [OFF] * 8 + [PEAK]        # 21:00 .. 07:00


class TestThePackerStopsAtTheLimit:

    def test_the_reporters_night(self):
        plan = pack_night([_battery(1.06)], _ledger(_night(G12W_NIGHT)))
        blocks = [a for a in plan.allocations if a.demand_id == "battery"]
        assert blocks
        assert all(a.price < 1.06 for a in blocks)
        assert min(a.start for a in blocks) == _at(0, 22)
        assert max(a.end for a in blocks) <= _at(1, 6)
        r = next(r for r in plan.results if r.demand_id == "battery")
        assert r.status == "partial"
        assert r.planned_kwh == pytest.approx(8 * CHARGE_W / 1000.0, abs=0.01)

    def test_the_plan_says_why_the_rest_is_left_out(self):
        plan = pack_night([_battery(1.06)], _ledger(_night(G12W_NIGHT)))
        r = plan.results[0]
        assert r.note_codes == (("costs_more_than_saves", {}),)
        assert r.note == "the rest costs more than it saves"

    def test_the_blocks_still_say_cheapest_hours(self):
        """A peak hour closed by the limit was passed over on price, so the
        cheap blocks are the cheapest hours, not "no cheaper hour left"."""
        plan = pack_night([_battery(1.06)], _ledger(_night(G12W_NIGHT)))
        assert {a.code for a in plan.allocations} == {"cheapest_hours"}

    def test_a_short_night_without_dear_hours_gives_no_price_note(self):
        plan = pack_night([_battery(1.06)], _ledger(_night([OFF] * 3)))
        r = plan.results[0]
        assert r.status == "partial"
        assert ("costs_more_than_saves", {}) not in r.note_codes

    def test_a_night_that_fits_gives_no_price_note(self):
        plan = pack_night([_battery(1.06, kwh=5.0)],
                          _ledger(_night(G12W_NIGHT)))
        r = plan.results[0]
        assert r.status == "fits"
        assert r.note_codes == ()

    def test_without_a_limit_the_peak_hours_are_still_used(self):
        """The old shape, so the test above cannot pass by accident."""
        plan = pack_night([_battery(None)], _ledger(_night(G12W_NIGHT)))
        assert any(a.price == PEAK for a in plan.allocations)

    def test_an_hour_at_the_limit_is_closed(self):
        plan = pack_night([_battery(OFF)], _ledger(_night(G12W_NIGHT)))
        assert plan.allocations == ()
        r = plan.results[0]
        assert r.status == "yields"

    def test_a_sun_hour_stays_open(self):
        """The surplus is not bought: a sun slot (its price is the export
        rate) takes the charge whatever that rate is."""
        t0 = _at(1, 10)
        sun = LedgerSlot(start=t0, end=t0 + timedelta(hours=1), price=2.0,
                         cap_override_w=3000.0)
        plan = pack_night([_battery(1.0, kwh=1.0)], _ledger([sun]))
        assert [a.start for a in plan.allocations] == [t0]

    def test_other_demands_are_untouched(self):
        ev = Demand(id="ev:c1", kind="ev", energy_kwh=40.0, max_power_w=4000.0,
                    source="grid")
        plan = pack_night([ev], _ledger(_night(G12W_NIGHT)))
        assert any(a.price == PEAK for a in plan.allocations)

    def test_the_one_block_path_is_closed_too(self):
        d = Demand(id="battery", kind="battery", energy_kwh=13.4,
                   max_power_w=CHARGE_W, source="grid", max_price=1.06,
                   contiguous=True)
        plan = pack_night([d], _ledger(_night(G12W_NIGHT)))
        assert plan.allocations
        assert all(a.price < 1.06 for a in plan.allocations)


# ---------------------------------------------------------------------------
# The real plan build: the reporter's Monday at 21:00
# ---------------------------------------------------------------------------

def _stamp(monkeypatch, sched, *, soc=2.0, when=None):
    monkeypatch.setattr(ev_night_targets, "build_night_target_map",
                        lambda coord, energy: {})
    fake = _fake_self(devices=[])
    fake.time_manager = _DayCapableTime()          # night 21:00 - 07:00
    fake.battery_capacity_kwh = CAP
    fake._tariff_provider = _g12w()
    fixed = when or _at(0, 21)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
    prov = fake._tariff_provider
    tuesday = (fixed + timedelta(hours=12)).date()
    _evaluate(sched, off=prov.get_charge_window_rate(hours=4.0,
                                                     within_hours=12),
              peak=prov.get_next_daytime_rate(day=tuesday), soc=soc)
    SEMCoordinator._shadow_energy_plan(
        fake, sched, energy=MagicMock(), power=_power(soc))
    return fake._energy_plan_shadow


def _is_peak(t):
    return t.weekday() < 5 and (6 <= t.hour < 13 or 15 <= t.hour < 22)


class TestTheReportersMonday:

    def test_no_battery_block_in_a_peak_hour(self, monkeypatch):
        sched = _scheduler()
        plan = _stamp(monkeypatch, sched)
        assert sched.decision.state is SchedulerState.SCHEDULED
        blocks = [b for b in plan["blocks"] if b["id"] == "battery"]
        assert blocks, plan["demands"]
        for b in blocks:
            start = datetime.fromisoformat(b["start"])
            end = datetime.fromisoformat(b["end"])
            t = start
            while t < end:
                assert not _is_peak(t), b
                t += timedelta(minutes=15)
            assert b["price"] == pytest.approx(OFF)
        assert min(datetime.fromisoformat(b["start"]) for b in blocks) \
            >= _at(0, 22)

    def test_the_plan_says_it_does_not_all_fit(self, monkeypatch):
        plan = _stamp(monkeypatch, _scheduler())
        row = next(d for d in plan["demands"] if d["id"] == "battery")
        assert row["status"] == "partial"
        assert row["planned_kwh"] == pytest.approx(8 * CHARGE_W / 1000.0,
                                                   abs=0.05)

    def test_the_card_gets_the_reason_and_the_cheapest_hours(self, monkeypatch):
        plan = _stamp(monkeypatch, _scheduler())
        row = next(d for d in plan["demands"] if d["id"] == "battery")
        assert [n["code"] for n in row["notes"]] == ["costs_more_than_saves"]
        reasons = {b.get("reason") for b in plan["blocks"]
                   if b["id"] == "battery"}
        assert reasons == {"cheapest_hours"}

    def test_a_night_that_fits_the_cheap_hours_is_unchanged(self, monkeypatch):
        plan = _stamp(monkeypatch, _scheduler(), soc=70.0)
        row = next(d for d in plan["demands"] if d["id"] == "battery")
        assert row["status"] == "fits"
        assert not row.get("notes")
        assert {b.get("reason") for b in plan["blocks"]
                if b["id"] == "battery"} == {"cheapest_hours"}


# ---------------------------------------------------------------------------
# The simulator plans the night the same way
# ---------------------------------------------------------------------------

def _sim_hours(prices):
    midnight = datetime(2026, 12, 1, tzinfo=TZ)
    return [SimHour(index=h, start=midnight + timedelta(hours=h), solar=0.0,
                    home=0.4, ev=0.0, import_rate=p, export_rate=0.0)
            for h, p in enumerate(prices)]


def test_the_simulator_night_stops_at_the_limit():
    prices = [OFF] * 6 + [PEAK] * 7 + [OFF] * 2 + [PEAK] * 7 + [OFF] * 2
    day = HourlyDay(date="2026-12-01", tags=["mixed"], solar=[0.0] * 24,
                    home=[0.6] * 24, soc_pct=[2.0] * 24,
                    import_rate=prices, export_rate=[0.0] * 24,
                    forecast_kwh=0.0)
    cfg = {"battery_charge_scheduler_enabled": True,
           "battery_capacity_kwh": CAP, "battery_max_charge_power_w": CHARGE_W,
           "battery_roundtrip_efficiency": ETA, "battery_cycle_cost": 0.0,
           "battery_min_deficit_kwh": 0.5}
    params = SimParams(capacity_kwh=CAP, reserve_pct=0.0,
                       max_charge_w=CHARGE_W, roundtrip=ETA)
    decision, plan = plan_night(day, _sim_hours(prices), 0.3, params, cfg,
                                forecast_kwh=0.0, end_hour=8)
    assert decision.max_charge_price is not None
    blocks = [b for b in plan["blocks"] if b["id"] == "battery"]
    assert blocks
    assert all(datetime.fromisoformat(b["start"]).hour < 6 for b in blocks)


# ---------------------------------------------------------------------------
# Guard: every grid battery charge the plan is given carries a limit
# ---------------------------------------------------------------------------

def _demand_calls(path):
    """Every ``Demand(...)`` / ``x.Demand(...)`` call: (node, keywords,
    the source lines it spans)."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        name = (f.id if isinstance(f, ast.Name)
                else f.attr if isinstance(f, ast.Attribute) else None)
        if name != "Demand":
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        span = "\n".join(lines[node.lineno - 2:node.end_lineno])
        yield node, kw, span


def test_every_battery_charge_demand_names_its_price_limit():
    """A grid battery charge exists only because it pays, so the plan must
    know where it stops paying. Production code that builds one passes
    ``max_price=``."""
    files = [p for p in REPO.rglob("*.py")
             if "tests" not in p.parts and "node_modules" not in p.parts]
    found = []
    for path in files:
        if "Demand(" not in path.read_text(encoding="utf-8"):
            continue
        for node, kw, span in _demand_calls(path):
            where = f"{path.relative_to(REPO)}:{node.lineno}"
            kind = kw.get("kind")
            if not isinstance(kind, ast.Constant):
                # a kind read at run time could be a battery charge
                assert "DEMAND-KIND:" in span, (
                    f"{where}: a Demand kind that is not a literal needs a "
                    "'# DEMAND-KIND: <why not a battery charge>' comment")
                continue
            if kind.value != "battery":
                continue
            src = kw.get("source")
            if isinstance(src, ast.Constant) and src.value == "battery":
                continue
            found.append(where)
            assert "max_price" in kw, (
                f"{where} builds a battery charge Demand with no max_price")
            mp = kw["max_price"]
            assert not (isinstance(mp, ast.Constant) and mp.value is None), (
                f"{where}: max_price=None is no limit")
    # the coordinator's charge, its arbitrage shadow and the simulator's
    assert len(found) >= 3, found


def test_decision_field_is_documented_on_the_dataclass():
    assert "max_charge_price" in SchedulerDecision.__dataclass_fields__
    assert SchedulerDecision(state=SchedulerState.IDLE).max_charge_price is None
    assert "max_price" in Demand.__dataclass_fields__
    assert Demand(id="x", kind="load", energy_kwh=1.0,
                  max_power_w=1.0).max_price is None


def test_simple_namespace_scheduler_still_plans(monkeypatch):
    """Older fakes (and a scheduler with no limit) keep the old shape."""
    monkeypatch.setattr(ev_night_targets, "build_night_target_map",
                        lambda coord, energy: {})
    fake = _fake_self(devices=[])
    fake.time_manager = _DayCapableTime()
    fake.battery_capacity_kwh = CAP
    fake._tariff_provider = _g12w()
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: _at(0, 21))
    sched = SimpleNamespace(
        decision=SimpleNamespace(deficit_kwh=13.0,
                                 state=SchedulerState.SCHEDULED,
                                 target_soc=90.0),
        _config=SimpleNamespace(battery_max_charge_power_w=CHARGE_W))
    SEMCoordinator._shadow_energy_plan(fake, sched, energy=MagicMock(),
                                       power=_power(2.0))
    assert any(b["id"] == "battery"
               for b in fake._energy_plan_shadow["blocks"])
