"""#1362 — a weekend under a two-rate tariff keeps the pack for Monday.

@matekogon, 12.12.2026 (a Saturday), G12w, "keep the battery in cheap hours"
on: "during the weekend, when the cheaper tariff applies, SEM drains the
battery to below 10 %. It should stop discharging and wait until the more
expensive tariff kicks in. It works fine during the week."

A Saturday holds one price, so its level is "flat" (#994) and the house
verdict read "flat tariff — no better hour to save it for". The better hour
is Monday 06:00. The tariff knows it (the rate word, #1310); the hold never
asked.

The rule (``sink_verdicts.keeps_for_dear_hour``): an hour at the tariff's
cheap RATE that its own day does not call cheap keeps the pack when the
coming sun still fits into it (``sun_fits_pack``). A full pack before a
sunny day still feeds the house, a tariff with one rate never waits, and an
unread forecast keeps nothing.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
    _dear_hold_now,
    _plan_keeps_for_dear,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    LedgerSlot,
    build_night_ledger,
)
from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    decide_battery,
)
from custom_components.solar_energy_management.coordinator.price_view import PriceView
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    DEAR_HOLD_BAND,
    HELD,
    OPEN,
    keeps_for_dear_hour,
    sink_verdicts,
    sun_fits_pack,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    StaticTariffProvider,
)

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK, OFF = 1.25, 0.6387
WORKDAYS = [0, 1, 2, 3, 4]


def _at(day, hour, minute=0):
    """December 2026: the 11th is a Friday, the 12th his Saturday."""
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


FRI, SAT, SUN, MON = 11, 12, 13, 14


def _g12w():
    return CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[
            {"days": WORKDAYS, "start": "06:00", "end": "13:00", "tariff": "ht"},
            {"days": WORKDAYS, "start": "15:00", "end": "22:00", "tariff": "ht"},
        ])


def _verdicts(level, *, now=None, house_sink=True, keep_full=False, **kw):
    return sink_verdicts(
        now=now or _at(SAT, 2), tariff_level=level, upcoming=None,
        export_rate=None, export_rate_known=False, export_guard_enabled=False,
        house_sink_enabled=house_sink, morning_window_enabled=False,
        departure=None, morning_hours=2.0, forecast_refills_pack=False,
        pacing_horizon_end=None, keep_full=keep_full, **kw)["house"]


# ── the rule ──────────────────────────────────────────────────────────────

class TestTheRule:
    def test_only_a_cheap_rate_on_a_one_price_day_with_fitting_sun(self):
        assert keeps_for_dear_hour(True, False, True) is True
        # no cheap rate: one price, or a dear hour
        assert keeps_for_dear_hour(False, False, True) is False
        # the day itself calls the hour cheap: the older hold, not this one
        assert keeps_for_dear_hour(True, True, True) is False

    def test_an_unread_forecast_keeps_nothing(self):
        assert keeps_for_dear_hour(True, False, None) is False

    def test_sun_that_does_not_fit_keeps_nothing(self):
        assert keeps_for_dear_hour(True, False, False) is False

    def test_the_sun_fits_while_the_pack_has_room_for_it(self):
        assert sun_fits_pack(0.2, 27.0, 30.0) is True      # his winter day
        assert sun_fits_pack(-4.0, 0.0, 30.0) is True      # full, no sun left
        assert sun_fits_pack(12.0, 3.0, 30.0) is False     # full, sunny day
        assert sun_fits_pack(12.0, 12.0, 30.0) is True

    def test_no_forecast_or_no_room_reading_is_no_answer(self):
        assert sun_fits_pack(None, 10.0, 30.0) is None
        assert sun_fits_pack(2.0, None, 30.0) is None

    def test_a_standing_hold_does_not_let_go_over_a_small_change(self):
        band = DEAR_HOLD_BAND * 30.0
        assert sun_fits_pack(3.0 + band, 3.0, 30.0, held=True) is True
        assert sun_fits_pack(3.0 + band, 3.0, 30.0, held=False) is False
        assert sun_fits_pack(3.1 + band, 3.0, 30.0, held=True) is False


# ── the live verdict ──────────────────────────────────────────────────────

class TestTheVerdict:
    def test_his_saturday_keeps_the_pack_for_monday(self):
        v = _verdicts("flat", rate_cheap=True, sun_fits=True,
                      dear_from=_at(MON, 6))
        assert v.state == HELD
        assert "Mon 06:00" in v.reason
        assert v.until == _at(MON, 6)

    def test_before_this_fix_the_same_hour_was_open(self):
        v = _verdicts("flat")
        assert v.state == OPEN
        assert "flat tariff" in v.reason

    def test_a_sunny_weekend_feeds_the_house_as_before(self):
        v = _verdicts("flat", rate_cheap=True, sun_fits=False,
                      dear_from=_at(MON, 6))
        assert v.state == OPEN

    def test_no_forecast_feeds_the_house_as_before(self):
        v = _verdicts("flat", rate_cheap=True, sun_fits=None,
                      dear_from=_at(MON, 6))
        assert v.state == OPEN

    def test_the_switch_off_keeps_nothing(self):
        v = _verdicts("flat", house_sink=False, rate_cheap=True, sun_fits=True)
        assert v.state == OPEN

    def test_one_price_never_waits(self):
        """#994: a flat tariff has no cheap rate, so nothing is asked."""
        v = _verdicts("flat", rate_cheap=False, sun_fits=True)
        assert v.state == OPEN

    def test_a_weekday_cheap_hour_keeps_its_own_sentence(self):
        v = _verdicts("cheap", rate_cheap=True, sun_fits=False)
        assert v.state == HELD
        assert v.reason == "cheap hour — let the house import, keep the pack"
        assert v.until is None

    def test_keep_full_alone_is_kept_the_same_way(self):
        v = _verdicts("flat", house_sink=False, keep_full=True,
                      rate_cheap=True, sun_fits=True, dear_from=_at(MON, 6))
        assert v.state == HELD
        assert "keep the battery full" in v.reason

    def test_without_the_hour_the_sentence_still_stands(self):
        v = _verdicts("flat", rate_cheap=True, sun_fits=True)
        assert v.state == HELD
        assert "a dearer hour ahead" in v.reason


# ── from the verdict to the battery's command ─────────────────────────────

class TestTheDecision:
    def _decide(self, verdict):
        # the #970 file's view: one pack at 30 %, the house at 1 kW, no sun
        from .test_970_keep_for_the_peak import _view
        return decide_battery(_view(home_w=1000.0, solar_w=0.0, soc=30.0,
                                    allowed_w=None, verdict=verdict))

    def test_his_saturday_the_pack_gives_nothing(self):
        d = self._decide(_verdicts("flat", rate_cheap=True, sun_fits=True,
                                   dear_from=_at(MON, 6)))
        assert d.intent == BatteryIntent.LIMIT_DISCHARGE
        assert d.discharge_limit_w == 0.0
        assert d.reason_code == RC.BATTERY_KEPT_FOR_DEAR
        assert "Mon 06:00" in d.reason

    def test_before_this_fix_the_pack_fed_the_house(self):
        d = self._decide(_verdicts("flat"))
        assert d.intent != BatteryIntent.LIMIT_DISCHARGE

    def test_a_weekday_cheap_hour_keeps_its_own_code(self):
        d = self._decide(_verdicts("cheap", rate_cheap=True, sun_fits=True))
        assert d.intent == BatteryIntent.LIMIT_DISCHARGE
        assert d.reason_code == RC.BATTERY_HOUSE_HELD

    def test_the_code_has_its_sentence(self):
        assert RC.BATTERY_KEPT_FOR_DEAR in RC.ALL_CODES
        assert RC.PARAMS.get(RC.BATTERY_KEPT_FOR_DEAR, ()) == ()


# ── when the cheap rate ends ──────────────────────────────────────────────

class TestWhenTheCheapRateEnds:
    def test_his_saturday_ends_on_monday_at_six(self):
        view = PriceView(_g12w())
        assert view.dear_rate_from(_at(SAT, 0, 5)) == _at(MON, 6)
        assert view.dear_rate_from(_at(SUN, 23, 50)) == _at(MON, 6)

    def test_friday_night_runs_through_the_weekend(self):
        assert PriceView(_g12w()).dear_rate_from(_at(FRI, 22, 30)) == _at(MON, 6)

    def test_a_weekday_night_ends_the_next_morning(self):
        assert PriceView(_g12w()).dear_rate_from(_at(MON, 23)) == _at(15, 6)

    def test_a_dear_hour_has_no_cheap_rate_to_end(self):
        assert PriceView(_g12w()).dear_rate_from(_at(MON, 10)) is None

    def test_a_change_on_the_half_hour_is_found(self):
        prov = CalendarTariffProvider(
            None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
            rules=[{"days": WORKDAYS, "start": "06:30", "end": "20:00",
                    "tariff": "ht"}])
        assert PriceView(prov).dear_rate_from(_at(SAT, 12)) == _at(MON, 6, 30)

    def test_the_fixed_two_rate_tariff_knows_it_too(self):
        prov = StaticTariffProvider(peak_rate=0.40, off_peak_rate=0.25)
        assert PriceView(prov).dear_rate_from(_at(SAT, 12)) == _at(MON, 7)

    def test_one_price_has_no_dearer_hour(self):
        flat = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36)
        assert PriceView(flat).dear_rate_from(_at(SAT, 12)) is None

    def test_a_dynamic_tariff_is_not_asked(self):
        dyn = DynamicTariffProvider.__new__(DynamicTariffProvider)
        assert PriceView(dyn).rate_cheap_fn() is None
        assert PriceView(dyn).dear_rate_from(_at(SAT, 12)) is None


# ── the plan ──────────────────────────────────────────────────────────────

def _weekend_slots(rate_cheap=True, home_w=1000.0):
    """Saturday 00:00 – 06:00: one price, so no slot's day calls it cheap."""
    return [LedgerSlot(start=_at(SAT, h), end=_at(SAT, h) + timedelta(hours=1),
                       price=OFF, level_cheap=False, tariff_cheap=rate_cheap,
                       home_w=home_w) for h in range(6)]


def _ledger(slots, *, keep_for_dear, sink=True):
    return build_night_ledger(
        slots, soc_kwh=6.0, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=0.0, capacity_kwh=30.0, house_sink_enabled=sink,
        keep_for_dear=keep_for_dear)


class TestThePlan:
    def test_his_saturday_night_the_house_buys_and_the_pack_stays(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=True)
        assert all(s.pack_kept for s in ledger)
        assert sum(s.home_batt_kwh for s in ledger) == 0.0
        assert all(s.home_grid_w == pytest.approx(1000.0) for s in ledger)

    def test_before_this_fix_the_pack_fed_the_house(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=False)
        assert not any(s.pack_kept for s in ledger)
        assert sum(s.home_batt_kwh for s in ledger) == pytest.approx(6.0)

    def test_one_price_is_never_kept(self):
        ledger = _ledger(_weekend_slots(rate_cheap=False), keep_for_dear=True)
        assert not any(s.pack_kept for s in ledger)

    def test_the_switch_off_keeps_nothing(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=True, sink=False)
        assert not any(s.pack_kept for s in ledger)

    def test_a_weekday_cheap_hour_is_kept_with_or_without_it(self):
        for keep in (False, True):
            slots = [LedgerSlot(start=_at(MON, 23), end=_at(15, 0), price=OFF,
                                level_cheap=True, tariff_cheap=True,
                                home_w=1000.0)]
            assert _ledger(slots, keep_for_dear=keep)[0].pack_kept


# ── the coordinator's answers ─────────────────────────────────────────────

def _coord(provider, *, nets, soc=20.0, sink=True, now=None, cap=30.0):
    """A stand-in with the real methods bound; the sun figure is given."""
    fake = SimpleNamespace(
        config={"battery_house_sink_enabled": sink,
                "battery_reserve_soc": 10.0},
        _tariff_provider=provider, battery_capacity_kwh=cap)
    fake._coming_sun_net_kwh = lambda next_day_only=False: nets
    fake._peak_hold_pack_soc = lambda power: soc
    for name in ("_dear_hold_inputs", "_coming_sun_fits_pack",
                 "_dear_rate_from"):
        setattr(fake, name,
                getattr(SEMCoordinator, name).__get__(fake))
    return fake


@pytest.fixture
def saturday(monkeypatch):
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(SAT, 2))


class TestTheCoordinator:
    def test_his_saturday(self, saturday):
        c = _coord(_g12w(), nets=[-3.0])
        assert _dear_hold_now(c, None) == {
            "rate_cheap": True, "sun_fits": True, "dear_from": _at(MON, 6)}
        assert c._dear_hold_on is True

    def test_a_full_pack_before_a_sunny_sunday(self, saturday):
        c = _coord(_g12w(), nets=[14.0], soc=95.0)
        out = _dear_hold_now(c, None)
        assert out["sun_fits"] is False
        assert c._dear_hold_on is False

    def test_no_forecast_is_no_answer(self, saturday):
        c = _coord(_g12w(), nets=None)
        assert _dear_hold_now(c, None)["sun_fits"] is None

    def test_an_unread_level_asks_the_whole_pack_above_the_reserve(self, saturday):
        # 27 kWh of room above the 10 % reserve of 30 kWh
        assert _dear_hold_now(_coord(_g12w(), nets=[26.0], soc=None),
                              None)["sun_fits"] is True
        assert _dear_hold_now(_coord(_g12w(), nets=[28.0], soc=None),
                              None)["sun_fits"] is False

    def test_the_switch_off_reads_nothing(self, saturday):
        c = _coord(_g12w(), nets=[-3.0], sink=False)
        c._coming_sun_net_kwh = lambda *a, **k: pytest.fail("asked the sun")
        assert _dear_hold_now(c, None) == {}

    def test_one_price_reads_nothing(self, saturday):
        flat = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36)
        assert _dear_hold_now(_coord(flat, nets=[-3.0]), None) == {}

    def test_a_dear_hour_reads_nothing_and_ends_the_hold(self, monkeypatch):
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(MON, 10))
        c = _coord(_g12w(), nets=[-3.0])
        c._dear_hold_on = True
        assert _dear_hold_now(c, None) == {}
        assert c._dear_hold_on is False

    def test_the_end_of_the_cheap_rate_is_asked_once_a_quarter(self, saturday):
        c = _coord(_g12w(), nets=[-3.0])
        asked = []
        real = PriceView.dear_rate_from

        def counted(self, t, *a, **k):
            asked.append(t)
            return real(self, t, *a, **k)
        PriceView.dear_rate_from, keep = counted, real
        try:
            for _ in range(5):
                _dear_hold_now(c, None)
        finally:
            PriceView.dear_rate_from = keep
        assert len(asked) == 1

    def test_a_stand_in_without_the_method_keeps_nothing(self):
        assert _dear_hold_now(SimpleNamespace(), None) == {}

    def test_a_failure_keeps_nothing(self, saturday):
        c = _coord(_g12w(), nets=[-3.0])
        c._coming_sun_fits_pack = lambda *a, **k: 1 / 0
        assert _dear_hold_now(c, None) == {}


class TestThePlanAsksTheSameQuestion:
    def test_his_saturday_plan_keeps_the_pack(self, saturday):
        assert _plan_keeps_for_dear(_coord(_g12w(), nets=[-3.0]), 6.0, 30.0)

    def test_the_plan_reads_the_level_its_walk_starts_at(self, saturday):
        c = _coord(_g12w(), nets=[10.0])
        assert _plan_keeps_for_dear(c, 15.0, 30.0) is True      # 15 kWh room
        assert _plan_keeps_for_dear(c, 27.0, 30.0) is False     # 3 kWh room

    def test_a_dear_hour_now_still_plans_the_weekend(self, monkeypatch):
        """Friday 20:00: the plan for the night ahead already keeps the pack."""
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(FRI, 20))
        assert _plan_keeps_for_dear(_coord(_g12w(), nets=[-3.0]), 6.0, 30.0)

    def test_switch_off_one_price_and_no_forecast_keep_nothing(self, saturday):
        assert not _plan_keeps_for_dear(
            _coord(_g12w(), nets=[-3.0], sink=False), 6.0, 30.0)
        flat = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36)
        assert not _plan_keeps_for_dear(_coord(flat, nets=[-3.0]), 6.0, 30.0)
        assert not _plan_keeps_for_dear(_coord(_g12w(), nets=None), 6.0, 30.0)

    def test_a_stand_in_keeps_nothing(self):
        assert _plan_keeps_for_dear(SimpleNamespace(), 6.0, 30.0) is False


# ── the tariff's own words did not move ───────────────────────────────────

def test_a_saturday_is_still_one_price_for_every_other_reader():
    """#994 stays: the level of a one-price day is no level. Only the hold
    asks the rate word."""
    prov = _g12w()
    assert prov.get_price_level_at(_at(SAT, 2)) is None
    assert PriceView(prov).rate_cheap_at(_at(SAT, 2)) is True
    assert time(6, 0) in prov._change_times()
