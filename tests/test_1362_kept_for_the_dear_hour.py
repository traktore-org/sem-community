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
    _dear_hold_of,
)
from custom_components.solar_energy_management.coordinator.dear_hold import (
    DEAR_HOLD_BAND,
    NOTHING,
    Daylight,
    DearHoldTracker,
    sun_fits_pack,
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
    HELD,
    OPEN,
    keeps_for_dear_hour,
    sink_verdicts,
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
        assert "Mon 14.12 06:00" in v.reason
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
        assert "Mon 14.12 06:00" in d.reason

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


def _ledger(slots, *, keep_for_dear, sink=True, soc=6.0):
    return build_night_ledger(
        slots, soc_kwh=soc, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=0.0, capacity_kwh=30.0, house_sink_enabled=sink,
        keep_for_dear=keep_for_dear)


class TestThePlan:
    def test_his_saturday_night_the_house_buys_and_the_pack_stays(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=-3.0)
        assert all(s.pack_kept for s in ledger)
        assert sum(s.home_batt_kwh for s in ledger) == 0.0
        assert all(s.home_grid_w == pytest.approx(1000.0) for s in ledger)

    def test_before_this_fix_the_pack_fed_the_house(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=None)
        assert not any(s.pack_kept for s in ledger)
        assert sum(s.home_batt_kwh for s in ledger) == pytest.approx(6.0)

    def test_a_full_pack_makes_room_for_the_sun_then_waits(self):
        """28 of 30 kWh and 5 kWh of sun coming: the house takes 3 kWh,
        then the sun fits and the pack waits. Live does the same."""
        ledger = _ledger(_weekend_slots(), keep_for_dear=5.0, soc=28.0)
        assert [s.pack_kept for s in ledger] == [False] * 3 + [True] * 3
        assert sum(s.home_batt_kwh for s in ledger) == pytest.approx(3.0)

    def test_a_second_walk_gives_the_same_answer(self):
        from custom_components.solar_energy_management.coordinator.energy_planner import _walk
        ledger = _ledger(_weekend_slots(), keep_for_dear=5.0, soc=28.0)
        _walk(ledger, 28.0, 0.0, 5000.0, 0.0)
        assert [s.pack_kept for s in ledger] == [False] * 3 + [True] * 3

    def test_an_unknown_capacity_keeps_nothing(self):
        ledger = build_night_ledger(
            _weekend_slots(), soc_kwh=6.0, floor_kwh=0.0, max_discharge_w=5000.0,
            peak_limit_w=0.0, capacity_kwh=0.0, house_sink_enabled=True,
            keep_for_dear=-3.0)
        assert not any(s.pack_kept for s in ledger)

    def test_one_price_is_never_kept(self):
        ledger = _ledger(_weekend_slots(rate_cheap=False), keep_for_dear=-3.0)
        assert not any(s.pack_kept for s in ledger)

    def test_the_switch_off_keeps_nothing(self):
        ledger = _ledger(_weekend_slots(), keep_for_dear=-3.0, sink=False)
        assert not any(s.pack_kept for s in ledger)

    def test_a_weekday_cheap_hour_is_kept_with_or_without_it(self):
        for keep in (None, -3.0, 99.0):
            slots = [LedgerSlot(start=_at(MON, 23), end=_at(15, 0), price=OFF,
                                level_cheap=True, tariff_cheap=True,
                                home_w=1000.0)]
            assert _ledger(slots, keep_for_dear=keep)[0].pack_kept


# ── the tracker: this cycle's facts ────────────────────────────────────────

def _days(first, nets):
    """Daylights 08:00 – 15:30 from day ``first`` on, one per figure."""
    return [Daylight(_at(first + i, 8), _at(first + i, 15, 30), net)
            for i, net in enumerate(nets)]


def _track(tracker, *, now, provider=None, enabled=True, days=None, room=24.0,
           cap=30.0):
    return tracker.update(
        now=now, view=PriceView(provider if provider is not None else _g12w()),
        enabled=enabled,
        daylights=_days(now.day, (-3.0, -3.0, None)) if days is None else days,
        room_kwh=room, capacity_kwh=cap)


class TestTheTracker:
    def test_his_saturday(self):
        hold = _track(DearHoldTracker(), now=_at(SAT, 2))
        assert (hold.rate_cheap, hold.sun_fits, hold.dear_from) == (
            True, True, _at(MON, 6))
        assert hold.verdict_inputs() == {
            "rate_cheap": True, "sun_fits": True, "dear_from": _at(MON, 6)}

    def test_a_full_pack_before_a_sunny_day(self):
        hold = _track(DearHoldTracker(), now=_at(SAT, 2),
                      days=_days(SAT, (14.0, 14.0, None)), room=1.5)
        assert hold.sun_fits is False

    def test_no_forecast_is_no_answer(self):
        hold = _track(DearHoldTracker(), now=_at(SAT, 2),
                      days=_days(SAT, (None, None, None)))
        assert hold.sun_fits is None and hold.night_sun_kwh is None

    def test_no_sun_frame_is_no_answer(self):
        """A failed estimate is not "no sun": it kept a full pack once."""
        hold = _track(DearHoldTracker(), now=_at(SAT, 2), days=[], room=1.0)
        assert hold.sun_fits is None and hold.night_fits is None

    def test_sun_after_the_dear_hour_starts_does_not_count(self):
        """Sunday 20:00, a full pack, a sunny Monday: Monday's sun arrives
        after 06:00, when the pack is free anyway. The pack is kept."""
        hold = _track(DearHoldTracker(), now=_at(SUN, 20),
                      days=_days(MON, (20.0, None)), room=0.5)
        assert hold.sun_fits is True
        assert hold.night_sun_kwh == 0.0 and hold.night_fits is True

    def test_saturday_evening_makes_room_for_a_sunny_sunday(self):
        hold = _track(DearHoldTracker(), now=_at(SAT, 20),
                      days=_days(SUN, (9.75, None)), room=3.0)
        assert hold.sun_fits is False and hold.night_sun_kwh == 9.75
        # the night after it ends on Monday: its sun does not count
        assert hold.later_sun_kwh == 0.0

    def test_by_day_the_plan_gets_the_night_its_own_sun(self):
        """Saturday 12:00: live counts what is left of today; the night
        ahead waits on Sunday's sun."""
        hold = _track(DearHoldTracker(), now=_at(SAT, 12),
                      days=_days(SAT, (2.25, 9.75, None)), room=3.0)
        assert hold.sun_fits is True
        assert hold.night_sun_kwh == 9.75 and hold.night_fits is False
        assert hold.later_sun_kwh == 0.0

    def test_a_day_no_forecast_reaches_is_not_guessed(self):
        """Friday 23:00: the night after the coming one waits on Sunday,
        a cheap-rate day no forecast reaches."""
        hold = _track(DearHoldTracker(), now=_at(FRI, 23),
                      days=_days(SAT, (-3.0, None)))
        assert hold.night_sun_kwh == -3.0 and hold.later_sun_kwh is None

    def test_an_unread_level_keeps_the_last_answer(self):
        """A level read every other cycle switched the inverter each time."""
        t = DearHoldTracker()
        days = _days(SAT, (6.0, 6.0, None))
        seen = [_track(t, now=_at(SAT, 2, m), days=days, room=room).sun_fits
                for m, room in enumerate((3.0, None, 3.0, None))]
        assert seen == [False] * 4
        t = DearHoldTracker()
        assert _track(t, now=_at(SAT, 2), days=days, room=None).sun_fits is None
        assert _track(t, now=_at(SAT, 2, 1), days=days, room=9.0).sun_fits is True
        assert _track(t, now=_at(SAT, 2, 2), days=days, room=None).sun_fits is True

    def test_the_switch_off_is_nothing(self):
        assert _track(DearHoldTracker(), now=_at(SAT, 2), enabled=False) is NOTHING

    def test_one_price_is_nothing(self):
        flat = StaticTariffProvider(peak_rate=0.36, off_peak_rate=0.36)
        assert _track(DearHoldTracker(), now=_at(SAT, 2), provider=flat) is NOTHING

    def test_a_dynamic_tariff_is_nothing(self):
        dyn = DynamicTariffProvider.__new__(DynamicTariffProvider)
        assert _track(DearHoldTracker(), now=_at(SAT, 2), provider=dyn) is NOTHING

    def test_a_dear_hour_gives_the_verdict_nothing_and_the_plan_its_fact(self):
        """Friday 20:00: the hour is dear, so the verdict is built as
        before; the plan for the night ahead already has its sun."""
        hold = _track(DearHoldTracker(), now=_at(FRI, 20),
                      days=_days(SAT, (-3.0, None)))
        assert hold.verdict_inputs() == {}
        assert hold.rate_cheap is False and hold.dear_from is None
        assert hold.night_sun_kwh == -3.0 and hold.night_fits is True

    def test_a_standing_hold_has_the_band_and_a_dear_hour_ends_it(self):
        t = DearHoldTracker()
        band = DEAR_HOLD_BAND * 30.0

        def fits(now, net):
            return _track(t, now=now, days=_days(now.day, (net, net, None)),
                          room=3.0).sun_fits
        assert fits(_at(SAT, 2), 3.0) is True
        # the forecast grows a little: the standing hold stays
        assert fits(_at(SAT, 3), 3.0 + band) is True
        # past the band it lets go, and a new hold has no band
        assert fits(_at(SAT, 4), 3.2 + band) is False
        assert fits(_at(SAT, 5), 3.0 + band) is False
        # a dear hour ends a standing hold
        assert fits(_at(SAT, 6), 3.0) is True
        _track(t, now=_at(MON, 10), room=3.0)
        assert fits(_at(19, 2), 3.0 + band) is False

    def test_the_end_of_the_cheap_rate_is_asked_once_a_quarter(self, monkeypatch):
        asked = []
        real = PriceView.dear_rate_from
        monkeypatch.setattr(PriceView, "dear_rate_from",
                            lambda self, t, *a, **k: (asked.append(t),
                                                      real(self, t, *a, **k))[1])
        t, prov = DearHoldTracker(), _g12w()
        for minute in (0, 1, 5, 14):
            _track(t, now=_at(SAT, 2, minute), provider=prov)
        assert len(asked) == 1
        _track(t, now=_at(SAT, 2, 16), provider=prov)
        assert len(asked) == 2

    def test_a_daylights_rate_is_asked_once_a_quarter(self, monkeypatch):
        asked = []
        real = PriceView.rate_cheap_at
        monkeypatch.setattr(PriceView, "rate_cheap_at",
                            lambda self, t: (asked.append(t), real(self, t))[1])
        t, prov = DearHoldTracker(), _g12w()
        _track(t, now=_at(SAT, 2), provider=prov)
        first = len(asked)
        _track(t, now=_at(SAT, 2, 5), provider=prov)
        assert len(asked) == first + 1     # only "is this hour cheap"

    def test_only_the_house_verdict_publishes_its_code(self):
        from custom_components.solar_energy_management.coordinator.sink_verdicts import SinkVerdict
        assert SinkVerdict("house", HELD, "x", reason_code=RC.BATTERY_KEPT_FOR_DEAR
                           ).to_dict()["code"] == RC.BATTERY_KEPT_FOR_DEAR
        assert "code" not in SinkVerdict("house", HELD, "x").to_dict()
        assert "code" not in SinkVerdict(
            "grid_export", OPEN, "x", reason_code=RC.EXPORT_RELEASED).to_dict()

    def test_a_new_tariff_is_asked_again(self):
        t = DearHoldTracker()
        assert _track(t, now=_at(SAT, 2)).dear_from == _at(MON, 6)
        other = StaticTariffProvider(peak_rate=0.40, off_peak_rate=0.25)
        assert _track(t, now=_at(SAT, 2, 1), provider=other).dear_from == _at(MON, 7)

    def test_a_tariff_that_cannot_name_the_hour_still_keeps(self):
        class NoEnd(PriceView):
            def dear_rate_from(self, t, *a, **k):
                raise RuntimeError("no answer")
        hold = DearHoldTracker().update(
            now=_at(SAT, 2), view=NoEnd(_g12w()), enabled=True,
            daylights=_days(SAT, (-3.0, -3.0)), room_kwh=24.0, capacity_kwh=30.0)
        assert hold.sun_fits is True and hold.dear_from is None


# ── the coordinator only gathers the inputs ───────────────────────────────

def _coord(provider, *, soc=20.0, sink=True, cap=30.0):
    """A stand-in with the real method bound; the daylights are given."""
    fake = SimpleNamespace(
        config={"battery_house_sink_enabled": sink,
                "battery_reserve_soc": 10.0},
        _tariff_provider=provider, battery_capacity_kwh=cap)
    fake._peak_hold_pack_soc = lambda power: soc
    fake._track_dear_hold = SEMCoordinator._track_dear_hold.__get__(fake)
    return fake


@pytest.fixture
def saturday(monkeypatch):
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(SAT, 2))


def _sun(monkeypatch, nets):
    monkeypatch.setattr(SEMCoordinator, "_coming_daylights",
                        lambda self: _days(SAT, nets))


POWER = SimpleNamespace()


class TestTheCoordinator:
    def test_his_saturday(self, saturday, monkeypatch):
        _sun(monkeypatch, (-3.0, -3.0, None))
        c = _coord(_g12w())
        hold = _dear_hold_of(c, POWER)
        assert (hold.rate_cheap, hold.sun_fits, hold.dear_from) == (
            True, True, _at(MON, 6))
        # the plan reads the value the cycle left
        assert _dear_hold_of(c) is hold

    def test_the_room_is_what_the_pack_can_still_take(self, saturday, monkeypatch):
        _sun(monkeypatch, (10.0, 10.0, None))
        assert _dear_hold_of(_coord(_g12w(), soc=50.0),
                             POWER).sun_fits is True      # 15 kWh of room
        assert _dear_hold_of(_coord(_g12w(), soc=90.0),
                             POWER).sun_fits is False     # 3 kWh of room

    def test_an_unread_level_gives_no_room(self, saturday, monkeypatch):
        _sun(monkeypatch, (10.0, 10.0, None))
        c = _coord(_g12w(), soc=None)
        assert _dear_hold_of(c, POWER).sun_fits is None

    def test_no_forecast_is_no_answer(self, saturday, monkeypatch):
        _sun(monkeypatch, (None, None, None))
        assert _dear_hold_of(_coord(_g12w()), POWER).sun_fits is None

    def test_the_switch_off_reads_nothing(self, saturday, monkeypatch):
        monkeypatch.setattr(SEMCoordinator, "_coming_daylights",
                            lambda *a, **k: pytest.fail("asked the sun"))
        assert _dear_hold_of(_coord(_g12w(), sink=False), POWER) is NOTHING

    def test_a_failure_keeps_nothing(self, saturday, monkeypatch):
        monkeypatch.setattr(SEMCoordinator, "_coming_daylights",
                            lambda *a, **k: 1 / 0)
        c = _coord(_g12w())
        assert _dear_hold_of(c, POWER) is NOTHING
        assert _dear_hold_of(c) is NOTHING

    def test_a_stand_in_without_the_tracker_keeps_nothing(self):
        assert _dear_hold_of(SimpleNamespace(), POWER) is NOTHING
        assert _dear_hold_of(SimpleNamespace()) is NOTHING
        assert _dear_hold_of(SimpleNamespace(_dear_hold="junk")) is NOTHING


def _sky(*, now, left=3.0, tomorrow=14.0, forecast=True, house_kw=0.5):
    fake = SimpleNamespace(
        _pacing_day_start=lambda: now.replace(hour=8, minute=0),
        _pacing_horizon_end=lambda: now.replace(hour=15, minute=30),
        _house_kwh_between=lambda a, b: house_kw * (b - a).total_seconds() / 3600,
        _fd=SimpleNamespace(forecast_remaining_today_kwh=left,
                            forecast_tomorrow_kwh=tomorrow) if forecast else None)
    return fake


class TestTheDaylights:
    @pytest.fixture(autouse=True)
    def _forecast(self, monkeypatch):
        monkeypatch.setattr(coord_mod, "available_forecast", lambda c: c._fd)

    def _at_now(self, monkeypatch, now, **kw):
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: now)
        return SEMCoordinator._coming_daylights(_sky(now=now, **kw))

    def test_by_day_todays_rest_then_tomorrow(self, monkeypatch):
        days = self._at_now(monkeypatch, _at(SAT, 12))
        assert [(d.start, d.end) for d in days] == [
            (_at(SAT, 12), _at(SAT, 15, 30)), (_at(SUN, 8), _at(SUN, 15, 30)),
            (_at(MON, 8), _at(MON, 15, 30))]
        assert [d.net_kwh for d in days] == [pytest.approx(1.25),
                                             pytest.approx(10.25), None]

    def test_after_sunset_tomorrow_and_a_day_no_forecast_reaches(self, monkeypatch):
        days = self._at_now(monkeypatch, _at(SAT, 17))
        assert [d.start for d in days] == [_at(SUN, 8), _at(MON, 8)]
        assert days[0].net_kwh == pytest.approx(10.25) and days[1].net_kwh is None

    def test_no_forecast_and_a_failed_estimate_are_no_figure(self, monkeypatch):
        assert [d.net_kwh for d in self._at_now(
            monkeypatch, _at(SAT, 12), forecast=False)] == [None, None, None]
        sky = _sky(now=_at(SAT, 12))
        sky._house_kwh_between = lambda a, b: 1 / 0
        assert [d.net_kwh for d in SEMCoordinator._coming_daylights(sky)] == [
            None, None, None]

    def test_no_sun_frame_is_no_daylight(self, monkeypatch):
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(SAT, 12))
        sky = _sky(now=_at(SAT, 12))
        sky._pacing_day_start = lambda: None
        assert SEMCoordinator._coming_daylights(sky) == []


def test_a_failed_floor_refills_nothing(monkeypatch):
    """The whole-pack question must not raise into the sink verdicts."""
    monkeypatch.setattr(SEMCoordinator, "_coming_sun_net_kwh",
                        lambda self, next_day_only=False: [5.0])
    monkeypatch.setattr(coord_mod, "_battery_floor_for", lambda c: 1 / 0)
    fake = SimpleNamespace(battery_capacity_kwh=10.0)
    assert SEMCoordinator._sun_refills_whole_pack(fake) is False


# ── the layers ────────────────────────────────────────────────────────────

class TestTheLayers:
    """Track → decide → act. The tracker leaves a value; the two questions
    are the same for the plan and the live verdict; nothing else knows."""

    def test_the_tracker_decides_and_writes_nothing(self):
        import ast
        import inspect

        from custom_components.solar_energy_management.coordinator import dear_hold
        tree = ast.parse(inspect.getsource(dear_hold))
        imported = {n.module for n in ast.walk(tree)
                    if isinstance(n, ast.ImportFrom)} | {
                        a.name for n in ast.walk(tree)
                        if isinstance(n, ast.Import) for a in n.names}
        assert imported <= {"__future__", "dataclasses", "datetime", "typing"}

    def test_plan_and_live_ask_the_same_questions(self):
        from custom_components.solar_energy_management.coordinator import (
            dear_hold, energy_planner, sink_verdicts as sv)

        from .ast_contracts import calls
        assert calls(energy_planner.build_night_ledger, "keeps_for_dear_hour")
        assert calls(sv.sink_verdicts, "keeps_for_dear_hour")
        assert calls(energy_planner._walk, "sun_fits_pack")
        assert calls(dear_hold.DearHoldTracker.update, "sun_fits_pack")

    def test_the_plan_reads_the_cycles_value_not_its_own(self):
        """Each ledger gets the cycle's ``DearHold`` field for ITS night,
        and the plan's signature follows the same value."""
        import ast
        import inspect
        import textwrap

        from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
            EnergyPlanAssemblyMixin as M,
        )

        def fields(fn):
            """The ``_dear_hold_of(self).<field>`` reads inside ``fn``."""
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            return sorted(
                n.attr for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Call)
                and getattr(n.value.func, "attr", "") == "_dear_hold_of")

        assert fields(M._shadow_energy_plan) == ["night_sun_kwh"]
        assert fields(M._compose_tomorrow_preview) == ["later_sun_kwh"]
        assert fields(M._energy_plan_demand_signature) == ["night_fits"]

    def test_the_decision_and_the_adapters_do_not_know_the_tracker(self):
        from pathlib import Path
        pkg = Path(coord_mod.__file__).parent
        for name in ("decide_battery.py", "actuate_battery.py",
                     "sink_verdicts.py"):
            assert "import dear_hold" not in (pkg / name).read_text(), name
            assert "from .dear_hold" not in (pkg / name).read_text(), name
        # the plan takes the fit question only, never the tracker
        planner = (pkg / "energy_planner.py").read_text()
        assert "DearHoldTracker" not in planner and "DearHold(" not in planner


# ── the tariff's own words did not move ───────────────────────────────────

def test_a_saturday_is_still_one_price_for_every_other_reader():
    """#994 stays: the level of a one-price day is no level. Only the hold
    asks the rate word."""
    prov = _g12w()
    assert prov.get_price_level_at(_at(SAT, 2)) is None
    assert PriceView(prov).rate_cheap_at(_at(SAT, 2)) is True
    assert time(6, 0) in prov._change_times()
