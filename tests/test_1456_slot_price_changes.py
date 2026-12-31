"""#1456 — a plan slot takes the price at its start, so no slot may hold two.

A calendar or Schedule-helper tariff has no price curve, so the plan's slot
grid is the hour (``market_step_s``). Each slot read ``get_price_at`` at its
start: an off-peak that ends at 06:30 gave the 06:00 slot the cheap price
for the whole hour, and a battery or car block ran 06:30–07:00 at the peak
price. The same hourly read sat in the tomorrow preview, the morning bridge
(#1377) and the EV hold-through-dear-hours rule (#967).

The fix: each provider names where its price changes (``price_changes``),
``day_ledger.tariff_edges`` collects them, and ``day_ledger.next_slot_end``
is the one rule for where a slot ends — the market grid, the window end, or
a price change, whichever comes first.
"""
from __future__ import annotations

import ast
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator import ev_night_targets
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
    bridge_slots,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.day_ledger import (
    build_day_slots,
    next_slot_end,
    tariff_edges,
    tariff_price_at,
)
from custom_components.solar_energy_management.coordinator.ev_tariff_planner import (
    affordable_start,
)
from custom_components.solar_energy_management.coordinator.price_view import (
    PriceView,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    PriceLevel,
    PricePoint,
    StaticTariffProvider,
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
    """2026-11-30 is a Monday."""
    base = datetime(2026, 11, 30, tzinfo=TZ)
    return base + timedelta(days=day, hours=hour, minutes=minute)


def _half_past():
    """Off-peak 22:00–06:30 on weekdays: the peak starts at 06:30."""
    return CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[{"days": [0, 1, 2, 3, 4], "start": "06:30", "end": "22:00",
                "tariff": "ht"}],
    )


def _is_peak(t):
    return t.weekday() < 5 and (
        (t.hour, t.minute) >= (6, 30) and t.hour < 22)


def _one_price(prov, start, end, step=timedelta(minutes=1)):
    """Every minute of ``[start, end)`` has the price ``start`` has."""
    p0 = tariff_price_at(prov, start)
    t = start
    while t < end:
        if tariff_price_at(prov, t) != p0:
            return False
        t += step
    return True


def _tile(prov, start, end, step_s=3600):
    edges = tariff_edges(prov, start, end)
    out, t = [], start
    while t < end:
        e = next_slot_end(t, end, step_s, edges)
        out.append((t, e))
        t = e
    return out


# ---------------------------------------------------------------------------
# The providers name their changes
# ---------------------------------------------------------------------------

class TestTheCalendarNamesItsChanges:

    def test_the_half_hour_peak_start_is_a_change(self):
        prov = _half_past()
        changes = prov.price_changes(_at(0, 21), _at(1, 7))
        assert changes == [_at(0, 22), _at(1, 6, 30)]

    def test_a_week_of_changes_matches_the_price_minute_by_minute(self):
        prov = _half_past()
        start, end = _at(0, 0), _at(7, 0)
        changes = set(prov.price_changes(start, end))
        t = start + timedelta(minutes=1)
        while t < end:
            moved = (tariff_price_at(prov, t)
                     != tariff_price_at(prov, t - timedelta(minutes=1)))
            assert (t in changes) == moved, t
            t += timedelta(minutes=1)

    def test_equal_rates_have_no_change(self):
        prov = CalendarTariffProvider(
            None, peak_rate=0.3, off_peak_rate=0.3, export_rate=0.0,
            rules=[{"days": [0, 1, 2, 3, 4], "start": "06:30",
                    "end": "22:00", "tariff": "ht"}])
        assert prov.price_changes(_at(0, 0), _at(2, 0)) == []

    def test_a_holiday_has_no_change(self):
        prov = CalendarTariffProvider(
            SimpleNamespace(states=SimpleNamespace(
                get=lambda eid: SimpleNamespace(state="on", attributes={}))),
            peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            rules=[{"days": [0, 1, 2, 3, 4], "start": "06:30",
                    "end": "22:00", "tariff": "ht"}],
            holiday_entity="binary_sensor.holiday")
        assert prov.price_changes(_at(0, 0), _at(2, 0)) == []

    def test_an_overnight_rule_ends_inside_the_range(self):
        prov = CalendarTariffProvider(
            None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            default_tariff="ht",
            rules=[{"days": [0, 1, 2, 3, 4, 5, 6], "start": "22:15",
                    "end": "05:45", "tariff": "nt"}])
        assert prov.price_changes(_at(0, 20), _at(1, 8)) == [
            _at(0, 22, 15), _at(1, 5, 45)]

    def test_the_schedule_helpers_week_names_its_blocks(self):
        from datetime import time
        state = SimpleNamespace(state="off", attributes={
            "next_event": _at(1, 6, 30).isoformat()})
        hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: state))
        prov = CalendarTariffProvider(
            hass, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            schedule_entity="schedule.peak")
        prov._timetable = [(d, time(6, 30), time(22, 0)) for d in range(5)]
        fixed = _at(1, 0, 5)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
            changes = prov.price_changes(fixed, _at(1, 23))
        assert changes == [_at(1, 6, 30), _at(1, 22)]

    def test_an_unread_helper_ends_its_price_at_next_event(self):
        state = SimpleNamespace(state="off", attributes={
            "next_event": _at(1, 6, 30).isoformat()})
        hass = SimpleNamespace(states=SimpleNamespace(get=lambda eid: state))
        prov = CalendarTariffProvider(
            hass, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            schedule_entity="schedule.peak")
        fixed = _at(1, 0, 5)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
            assert prov.price_changes(fixed, _at(1, 9)) == [_at(1, 6, 30)]
            assert tariff_price_at(prov, _at(1, 6, 30)) is None

    def test_a_bad_range_is_no_change(self):
        prov = _half_past()
        assert prov.price_changes(_at(1, 0), _at(0, 0)) == []
        assert prov.price_changes(None, _at(0, 0)) == []
        assert prov.price_changes(_at(0, 0), _at(1, 0).replace(tzinfo=None)) == []


def test_the_schedule_strip_draws_a_quarter_hour_rule():
    prov = CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[{"days": [0, 1, 2, 3, 4], "start": "06:15", "end": "21:45",
                "tariff": "ht"}])
    blocks = prov.get_schedule_for_day(_at(0, 12))
    assert [(b["start"], b["end"], b["tariff"]) for b in blocks] == [
        ("00:00", "06:15", "nt"), ("06:15", "21:45", "ht"),
        ("21:45", "24:00", "nt")]


def test_the_schedule_strip_is_unchanged_on_whole_hours():
    prov = CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[{"days": [0, 1, 2, 3, 4], "start": "06:00", "end": "13:00",
                "tariff": "ht"},
               {"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "22:00",
                "tariff": "ht"}])
    blocks = prov.get_schedule_for_day(_at(0, 12))
    assert [(b["start"], b["end"]) for b in blocks] == [
        ("00:00", "06:00"), ("06:00", "13:00"), ("13:00", "15:00"),
        ("15:00", "22:00"), ("22:00", "24:00")]


def _level(p):
    if p < 0.2:
        return PriceLevel.CHEAP
    return PriceLevel.EXPENSIVE if p > 0.4 else PriceLevel.NORMAL


def _dynamic(points):
    """A curve provider over ``points``; the interval is read from them."""
    prov = object.__new__(DynamicTariffProvider)
    pts = [PricePoint(timestamp=t, price=p, level=_level(p))
           for t, p in points]
    prov._read_prices_list = lambda: pts
    return prov


class TestTheCurveNamesItsChanges:

    def test_a_quarter_hour_market_changes_each_quarter_it_moves(self):
        base = _at(0, 0)
        q = timedelta(minutes=15)
        prov = _dynamic([(base + i * q, p) for i, p in
                         enumerate([0.1, 0.1, 0.3, 0.3, 0.3, 0.1, 0.1, 0.1])])
        assert prov.price_changes(base, base + 8 * q) == [
            base + 2 * q, base + 5 * q]
        # …and the end of the last point is where the price stops
        assert prov.price_changes(base, base + 9 * q) == [
            base + 2 * q, base + 5 * q, base + 8 * q]

    def test_an_hourly_curve_at_a_half_hour_offset(self):
        india = timezone(timedelta(hours=5, minutes=30))
        base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        prov = _dynamic([(base + timedelta(hours=i), p)
                         for i, p in enumerate([0.1, 0.3, 0.1, 0.1])])
        start = base.astimezone(india)                      # 05:30 local
        slots = _tile(prov, start, start + timedelta(hours=4))
        for s, e in slots:
            assert _one_price(prov, s, e), (s, e)

    def test_a_gap_ends_the_price(self):
        base = _at(0, 0)
        h = timedelta(hours=1)
        prov = _dynamic([(base, 0.1), (base + h, 0.1), (base + 3 * h, 0.1)])
        assert prov.price_changes(base - h, base + 5 * h) == [
            base, base + 2 * h, base + 3 * h, base + 4 * h]

    def test_no_curve_is_no_change(self):
        assert _dynamic([]).price_changes(_at(0, 0), _at(1, 0)) == []

    def test_an_hourly_curve_in_whole_hours_adds_no_slot(self):
        base = _at(0, 0)
        prov = _dynamic([(base + timedelta(hours=i), 0.1 + 0.01 * i)
                         for i in range(24)])
        slots = _tile(prov, base, base + timedelta(hours=24))
        assert len(slots) == 24


class TestTheCallersZone:
    """(review) A price list may give UTC moments. A slot ends at a change
    and the next slot starts there, so a UTC change made every later slot
    read the calendar's rules in UTC."""

    def test_changes_come_back_in_the_callers_zone(self):
        from zoneinfo import ZoneInfo
        warsaw = ZoneInfo("Europe/Warsaw")
        half = timedelta(minutes=30)
        base = datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc)
        own = _dynamic([(base + i * half, 0.1 + 0.05 * (i % 2))
                        for i in range(24)])
        start = base.astimezone(warsaw)                 # 21:00 Warsaw
        edges = tariff_edges(own, start, start + timedelta(hours=12))
        assert edges
        assert all(e.tzinfo is warsaw for e in edges)

    def test_a_house_calendar_beside_a_utc_curve_keeps_local_prices(self):
        from zoneinfo import ZoneInfo
        warsaw = ZoneInfo("Europe/Warsaw")
        house = CalendarTariffProvider(
            None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            rules=[{"days": [0, 1, 2, 3, 4], "start": "06:00",
                    "end": "22:00", "tariff": "ht"}])
        half = timedelta(minutes=30)
        base = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
        own = _dynamic([(base + i * half, 0.1 + 0.05 * (i % 2))
                        for i in range(30)])
        start = datetime(2026, 11, 30, 20, 0, tzinfo=warsaw)    # Monday
        end = start + timedelta(hours=12)
        edges = tariff_edges([house, own], start, end)
        slots = build_day_slots(
            start=start, end=end, day_kwh=0.0,
            sunrise=end, sunset=end, home_w_at=lambda t: 400.0,
            price_at=lambda t: tariff_price_at(house, t),
            level_cheap_at=PriceView(house).cheap_at, edges=edges)
        assert len(slots) > 12
        for s in slots:
            assert s.start.tzinfo is warsaw
            local = s.start
            peak = local.weekday() < 5 and 6 <= local.hour < 22
            assert s.price == pytest.approx(PEAK if peak else OFF), s.start


class TestTheStaticTariff:

    def test_whole_hours_need_no_change(self):
        prov = StaticTariffProvider(peak_rate=0.4, off_peak_rate=0.2)
        assert prov.price_changes(_at(0, 0), _at(2, 0)) == []
        for s, e in _tile(prov, _at(0, 0, 17), _at(2, 0)):
            assert _one_price(prov, s, e), (s, e)


# ---------------------------------------------------------------------------
# The one slot rule: no slot holds two prices (the class oracle)
# ---------------------------------------------------------------------------

def _random_calendar(rng):
    rules = []
    for _ in range(rng.randint(1, 3)):
        a = rng.randrange(0, 24 * 12) * 5
        b = rng.randrange(0, 24 * 12) * 5
        rules.append({
            "days": sorted(rng.sample(range(7), rng.randint(1, 7))),
            "start": f"{a // 60:02d}:{a % 60:02d}",
            "end": f"{b // 60:02d}:{b % 60:02d}",
            "tariff": rng.choice(["ht", "nt"])})
    return CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=rules, default_tariff=rng.choice(["ht", "nt"]))


def test_no_slot_holds_two_prices_over_random_calendars():
    rng = random.Random(1456)
    for _ in range(150):
        prov = _random_calendar(rng)
        start = _at(rng.randint(0, 6), rng.randint(0, 23),
                    rng.randrange(0, 60))
        end = start + timedelta(hours=rng.randint(6, 40),
                                minutes=rng.randrange(0, 60))
        slots = _tile(prov, start, end, step_s=rng.choice([3600, 1800, 900]))
        assert slots[0][0] == start and slots[-1][1] == end
        for (_s, e), (s2, _e2) in zip(slots, slots[1:], strict=False):
            assert e == s2
        for s, e in slots:
            assert e > s
            assert _one_price(prov, s, e, step=timedelta(minutes=5)), (s, e)


def test_the_day_builder_splits_at_a_change():
    prov = _half_past()
    slots = build_day_slots(
        start=_at(1, 5, 10), end=_at(1, 9), day_kwh=0.0,
        sunrise=_at(1, 7), sunset=_at(1, 17),
        home_w_at=lambda t: 400.0,
        price_at=lambda t: tariff_price_at(prov, t),
        level_cheap_at=PriceView(prov).cheap_at,
        edges=tariff_edges(prov, _at(1, 5, 10), _at(1, 9)))
    assert [(s.start, s.end) for s in slots] == [
        (_at(1, 5, 10), _at(1, 6)), (_at(1, 6), _at(1, 6, 30)),
        (_at(1, 6, 30), _at(1, 7)), (_at(1, 7), _at(1, 8)),
        (_at(1, 8), _at(1, 9))]
    assert [s.price for s in slots] == pytest.approx(
        [OFF, OFF, PEAK, PEAK, PEAK])


def test_the_day_builder_without_edges_is_unchanged():
    prov = _half_past()
    slots = build_day_slots(
        start=_at(1, 5), end=_at(1, 8), day_kwh=0.0,
        sunrise=_at(1, 7), sunset=_at(1, 17),
        home_w_at=lambda t: 400.0,
        price_at=lambda t: tariff_price_at(prov, t),
        level_cheap_at=PriceView(prov).cheap_at)
    assert [s.start.hour for s in slots] == [5, 6, 7]


# ---------------------------------------------------------------------------
# The real plan build: Monday 21:00, peak from 06:30
# ---------------------------------------------------------------------------

def _scheduler():
    return BatteryChargeScheduler(None, SchedulerConfig(
        enabled=True, battery_capacity_kwh=CAP,
        battery_usable_capacity_kwh=CAP, battery_max_charge_power_w=CHARGE_W,
        roundtrip_efficiency=ETA, battery_cycle_cost=0.0,
        max_target_soc=95.0, min_deficit_kwh=0.5))


def _stamp(monkeypatch, sched, *, soc=2.0):
    monkeypatch.setattr(ev_night_targets, "build_night_target_map",
                        lambda coord, energy: {})
    fake = _fake_self(devices=[])
    fake.time_manager = _DayCapableTime()          # night 21:00 - 07:00
    fake.battery_capacity_kwh = CAP
    fake._tariff_provider = _half_past()
    fixed = _at(0, 21)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
    prov = fake._tariff_provider
    sched.evaluate(
        current_soc=soc, forecast_tomorrow_kwh=0.0,
        expected_consumption_kwh=13.4,
        off_peak_rate=prov.get_charge_window_rate(hours=4.0, within_hours=12),
        peak_rate=prov.get_next_daytime_rate(day=_at(1, 12).date()),
        forecast_available=True, current_price=0.5)
    SEMCoordinator._shadow_energy_plan(
        fake, sched, energy=MagicMock(), power=_power(soc))
    return fake._energy_plan_shadow


class TestTheNightPlan:

    def test_a_slot_ends_at_the_half_hour(self, monkeypatch):
        plan = _stamp(monkeypatch, _scheduler())
        starts = [datetime.fromisoformat(s["start"]) for s in plan["slots"]]
        assert _at(1, 6, 30) in starts
        for s in plan["slots"]:
            a = datetime.fromisoformat(s["start"])
            b = datetime.fromisoformat(s["end"])
            assert _is_peak(a) == _is_peak(b - timedelta(minutes=1)), s

    def test_no_battery_block_in_the_peak_half_hour(self, monkeypatch):
        sched = _scheduler()
        plan = _stamp(monkeypatch, sched)
        assert sched.decision.state is SchedulerState.SCHEDULED
        blocks = [b for b in plan["blocks"] if b["id"] == "battery"]
        assert blocks, plan["demands"]
        for b in blocks:
            t = datetime.fromisoformat(b["start"])
            end = datetime.fromisoformat(b["end"])
            while t < end:
                assert not _is_peak(t), b
                t += timedelta(minutes=5)
            assert b["price"] == pytest.approx(OFF)
        # 22:00 to 06:30 is what the cheap hours hold
        row = next(d for d in plan["demands"] if d["id"] == "battery")
        assert row["planned_kwh"] == pytest.approx(8.5 * CHARGE_W / 1000.0,
                                                   abs=0.05)


# ---------------------------------------------------------------------------
# The siblings: the morning bridge and the EV hold rule
# ---------------------------------------------------------------------------

class TestTheBridge:

    def test_an_hour_with_a_change_is_priced_per_part(self):
        prov = _half_past()
        start = _at(1, 5)
        rows = bridge_slots(start, [1000.0, 1000.0, 1000.0],
                            [0.0, 0.0, 2000.0], prov.get_price_at,
                            tariff_edges(prov, start, start + timedelta(hours=3)))
        assert rows == [(pytest.approx(OFF), pytest.approx(1.0)),
                        (pytest.approx(OFF), pytest.approx(0.5)),
                        (pytest.approx(PEAK), pytest.approx(0.5))]

    def test_without_a_change_one_row_per_hour(self):
        prov = _half_past()
        rows = bridge_slots(_at(1, 7), [1000.0, 800.0], [0.0, 100.0],
                            prov.get_price_at,
                            tariff_edges(prov, _at(1, 7), _at(1, 9)))
        assert rows == [(pytest.approx(PEAK), pytest.approx(1.0)),
                        (pytest.approx(PEAK), pytest.approx(0.7))]

    def test_the_coordinator_hands_the_bridge_its_changes(self):
        prov = _half_past()
        fake = SimpleNamespace(
            _tariff_provider=prov,
            _predictor=SimpleNamespace(
                predict_consumption_24h=lambda s: [1000.0] * 24,
                predict_solar_24h=lambda s: [0.0] * 9 + [3000.0] * 15))
        rows = SEMCoordinator._plan_bridge_slots(
            fake, _at(0, 23, 40), _at(1, 0).date(), False)
        dear = sum(k for p, k in rows if p == pytest.approx(PEAK))
        # 06:30 to 09:00 is peak: 2.5 h at 1 kW
        assert dear == pytest.approx(2.5)


class TestTheEvHoldRule:

    def _level(self, prov):
        return PriceView(prov).hold_level_at_fn()

    def test_the_dear_half_hour_is_not_counted_as_cheap(self):
        prov = _half_past()
        now, deadline = _at(0, 21), _at(1, 7)
        lvl = self._level(prov)
        # 22:00-06:30 holds 8.5 h; 8.75 h does not fit, so no wait
        start = affordable_start(now, deadline, 8.75, 1.0, lvl,
                                 tariff_edges(prov, now, deadline))
        assert start is None
        # 8.5 h fits from 22:00
        start = affordable_start(now, deadline, 8.5, 1.0, lvl,
                                 tariff_edges(prov, now, deadline))
        assert start == _at(0, 22)

    def test_a_quarter_hour_market_is_read_per_quarter(self):
        q = timedelta(minutes=15)
        base = _at(0, 21)
        # 21:00 dear, 21:15-22:00 cheap, 22:00-22:45 dear, 22:45 cheap
        prov = _dynamic([(base + i * q, p) for i, p in enumerate(
            [0.5, 0.1, 0.1, 0.1, 0.5, 0.5, 0.5, 0.1])])
        now, deadline = base, base + 8 * q
        lvl = prov.get_price_level_at
        assert lvl(now) is PriceLevel.EXPENSIVE
        # read at the hour's start both hours are dear: nothing to wait for
        assert affordable_start(now, deadline, 1.0, 1.0, lvl) is None
        # read per quarter, the cheap hour is there from 21:15
        assert affordable_start(now, deadline, 1.0, 1.0, lvl,
                                tariff_edges(prov, now, deadline)) \
            == base + q

    def test_the_first_part_is_read_at_now(self):
        asked = []

        def lvl(t):
            asked.append(t)
            return PriceLevel.CHEAP
        now = _at(0, 21, 20)
        affordable_start(now, _at(1, 7), 1.0, 1.0, lvl)
        assert asked[0] == now
        assert asked[1] == _at(0, 22)

    def test_whole_hour_tariffs_answer_as_before(self):
        prov = StaticTariffProvider(peak_rate=0.4, off_peak_rate=0.2,
                                    peak_start=7, peak_end=20)
        now, deadline = _at(0, 19, 20), _at(1, 7)
        lvl = self._level(prov)
        assert affordable_start(now, deadline, 5.0, 1.0, lvl,
                                tariff_edges(prov, now, deadline)) \
            == _at(0, 20)
        assert affordable_start(now, deadline, 5.0, 1.0, lvl) == _at(0, 20)


# ---------------------------------------------------------------------------
# Lint: every slot walker that prices hands over the changes
# ---------------------------------------------------------------------------

def _production_files():
    for path in sorted(REPO.rglob("*.py")):
        rel = path.relative_to(REPO)
        if rel.parts[0] in ("tests", "tools", "scripts") or "__pycache__" in rel.parts:
            continue
        yield rel, ast.parse(path.read_text(encoding="utf-8"))


def _calls(name):
    for rel, tree in _production_files():
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            callee = (f.id if isinstance(f, ast.Name)
                      else f.attr if isinstance(f, ast.Attribute) else "")
            if callee == name:
                yield rel, n


def test_every_priced_day_builder_call_gets_the_changes():
    found = 0
    for rel, call in _calls("build_day_slots"):
        kws = {k.arg for k in call.keywords}
        if "price_at" not in kws:
            continue        # a builder call that prices nothing
        found += 1
        assert "edges" in kws, f"{rel}:{call.lineno}"
    assert found >= 3


def test_every_tomorrow_preview_call_gets_the_changes():
    calls = list(_calls("tomorrow_preview"))
    assert calls
    for rel, call in calls:
        assert "edges" in {k.arg for k in call.keywords}, \
            f"{rel}:{call.lineno}"


def test_every_ev_hold_and_bridge_call_gets_the_changes():
    for name, nargs, kw in (("affordable_start", 6, "edges"),
                            ("bridge_slots", 5, "edges"),
                            ("plan_night_charge", None, "level_edges")):
        calls = list(_calls(name))
        assert calls, name
        for rel, call in calls:
            kws = {k.arg for k in call.keywords}
            ok = kw in kws or (nargs is not None and len(call.args) >= nargs)
            assert ok, f"{name} at {rel}:{call.lineno}"


def test_only_the_slot_rule_reads_the_grid():
    """A slot loop that floors onto the grid itself skips the changes."""
    for rel, call in _calls("align_to_step"):
        assert rel.as_posix() == "coordinator/day_ledger.py", \
            f"{rel}:{call.lineno}"
