"""#1609 — after the car's day rolls, its need is for the NEXT departure.

PROD, Saturday 02.01.2027: one price all day (0.36), "at least 20 kWh",
Charge by 07:00 with a time per weekday (Saturday 07:14, Sunday 08:00),
Min + Solar, no sun. The car's day rolls at the default time, 07:00, and its
need starts again at 20 kWh. The plan made at 07:00:05 paired that need with
Saturday's 07:14 departure — still ahead, so ``departure_for`` took it. No
hour ends by 07:14, so the plan placed 0 of 20 kWh (``YIELDS 20.0 kWh —
0.0/20.0``). The clock passing 07:14 does not make a new plan, so the empty
plan stood until a restart at 08:15 made one for Sunday and the car charged.

Saturday's 07:14 belongs to the day that closed at 07:00: that night charged
for it. ``departure_for`` now skips today's time once today's car day has
rolled. Nothing changes for a charger without a weekday table, nor for a
weekday time earlier than the default.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.solar_energy_management.coordinator.departure import (
    departure_for,
    departure_hhmm,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    Demand, LedgerSlot, build_night_ledger, pack_night,
)
from custom_components.solar_energy_management.coordinator.ev_tariff_planner import (
    night_charge_end, resolve_deadline,
)

from .ast_contracts import calls

ZRH = ZoneInfo("Europe/Zurich")

#: PROD's charger on 02.01.2027 (the plan's "ask" log line)
PROD = {
    "id": "ev_charger", "ev_target_time": "07:00",
    "ev_departure_by_weekday": {
        "mon": "06:00", "tue": "06:13", "wed": "06:14", "thu": "06:00",
        "fri": "06:14", "sat": "07:14", "sun": "08:00",
    },
}
NIGHT = ("17:16", "07:00")


def _at(day, h, m=0, s=0):
    # 2 January 2027 is a Saturday
    return datetime(2027, 1, day, h, m, s, tzinfo=ZRH)


# ── The answer ───────────────────────────────────────────────────────────

def test_the_reported_moment_plans_for_sunday():
    """07:00:05: the car's day rolled at 07:00, so the need is Sunday's."""
    assert departure_for(PROD, _at(2, 7, 0, 5), {}) == _at(3, 8, 0)


def test_the_roll_itself_is_the_new_day():
    """The car's day rolls AT 07:00 (``get_current_meter_day_offset_based``:
    not before the offset is the new day)."""
    assert departure_for(PROD, _at(2, 7, 0, 0), {}) == _at(3, 8, 0)


def test_before_the_roll_saturday_still_leaves_at_07_14():
    """06:59: the night's need is still for Saturday's 07:14."""
    assert departure_for(PROD, _at(2, 6, 59), {}) == _at(2, 7, 14)


def test_after_saturdays_time_nothing_changes():
    assert departure_for(PROD, _at(2, 7, 15), {}) == _at(3, 8, 0)


def test_a_weekday_time_before_the_roll_is_unchanged():
    """Monday 06:00 with the day rolling at 07:00: at 06:30 the car has left,
    the next departure is Tuesday's, as before."""
    assert departure_for(PROD, _at(4, 5, 0), {}) == _at(4, 6, 0)
    assert departure_for(PROD, _at(4, 6, 30), {}) == _at(5, 6, 13)
    assert departure_for(PROD, _at(4, 7, 30), {}) == _at(5, 6, 13)


@pytest.mark.parametrize("now", [
    _at(2, 6, 59), _at(2, 7, 0), _at(2, 7, 5), _at(2, 22, 0), _at(3, 0, 30),
])
def test_without_a_weekday_table_the_default_is_unchanged(now):
    plain = {"id": "zoe", "ev_target_time": "07:00"}
    want = resolve_deadline(now, "07:00")
    assert departure_for(plain, now, {}) == want


def test_the_roll_is_the_chargers_own_time():
    """A charger rolling at 06:30 with Saturday at 07:14: 06:45 is its new
    day already."""
    cfg = {**PROD, "ev_target_time": "06:30"}
    assert departure_hhmm(cfg, {}) == "06:30"
    assert departure_for(cfg, _at(2, 6, 45), {}) == _at(3, 8, 0)
    assert departure_for(cfg, _at(2, 6, 29), {}) == _at(2, 7, 14)


def test_the_global_time_is_the_roll_of_a_charger_without_one():
    cfg = {"id": "zoe", "ev_departure_by_weekday": {"sat": "09:00"}}
    config = {"ev_target_time": "08:00"}
    assert departure_for(cfg, _at(2, 8, 30), config) == _at(3, 8, 0)
    assert departure_for(cfg, _at(2, 7, 30), config) == _at(2, 9, 0)


def test_a_percent_target_keeps_todays_departure():
    """A % target's need is the car's level, not a day's kWh: nothing rolls
    at 07:00, so Saturday's 07:14 is still the car's departure (a
    *Finish by departure* charge keeps serving it until then)."""
    soc = {**PROD, "ev_target_type": "soc"}
    assert departure_for(soc, _at(2, 7, 5), {}) == _at(2, 7, 14)
    assert departure_for(soc, _at(2, 7, 15), {}) == _at(3, 8, 0)
    # the main settings' type, for a charger without its own
    assert departure_for(PROD, _at(2, 7, 5),
                         {"ev_target_type": "soc"}) == _at(2, 7, 14)


def test_a_calendar_event_ahead_still_wins():
    """(#1087) An event is the user's own word: unchanged by this rule."""
    event = _at(2, 7, 30)
    assert departure_for(PROD, _at(2, 7, 5), {}, calendar_next=event) == event


def test_the_dst_morning_keeps_its_wall_clock():
    """28 March 2027: clocks go forward at 02:00 in Zurich (a Sunday). The
    Saturday 07:05 answer is Sunday 08:00 on Sunday's own offset."""
    cfg = {**PROD}
    sat = datetime(2027, 3, 27, 7, 5, tzinfo=ZRH)
    dep = departure_for(cfg, sat, {})
    assert dep == datetime(2027, 3, 28, 8, 0, tzinfo=ZRH)
    assert dep.utcoffset() == timedelta(hours=2)


# ── The plan made at 07:00:05 ────────────────────────────────────────────

def _prod_ledger(now):
    """07:00:05 to Sunday's night end at one price, no sun: day hours to
    17:16, night hours after, as the planner's day + night slots."""
    slots = []
    t = now
    end = _at(3, 7, 0)
    while t < end:
        nxt = min(end, (t + timedelta(hours=1)).replace(minute=0, second=0))
        day = _at(2, 7, 0) <= t < _at(2, 17, 16)
        slots.append(LedgerSlot(start=t, end=nxt, price=0.36, day=day,
                                headroom_w=4800.0))
        t = nxt
    return build_night_ledger(slots, soc_kwh=0.0, floor_kwh=0.0,
                              max_discharge_w=0.0, peak_limit_w=0.0)


def _plan_at(now):
    """The plan's car demand the way ``_shadow_energy_plan`` builds it:
    ``departure_for`` → ``night_charge_end`` against the night end."""
    night_end = resolve_deadline(now, NIGHT[1])
    deadline = night_charge_end(departure_for(PROD, now, {}), night_end, None)
    car = Demand(id="ev:ev_charger", kind="ev", energy_kwh=20.0,
                 max_power_w=4800.0, min_power_w=3260.0, deadline=deadline,
                 priority=1, source="grid", no_cheaper_day=True)
    return pack_night([car], _prod_ledger(now)), deadline


def test_the_07_00_plan_places_the_car():
    """The reported plan: 0 of 20 kWh with the 07:14 deadline. With
    Sunday's departure it ends at Sunday's night end and places all 20 kWh;
    one price, so the earliest hours first (the #1469 rule)."""
    plan, deadline = _plan_at(_at(2, 7, 0, 5))
    assert deadline == _at(3, 7, 0)
    (res,) = plan.results
    assert res.status == "fits", res
    assert res.planned_kwh == pytest.approx(20.0, abs=0.01)
    first = min(a.start for a in plan.allocations)
    assert first == _at(2, 7, 0, 5)


def test_the_old_deadline_placed_nothing():
    """What the plan had at 07:00:05: no hour ends by 07:14."""
    now = _at(2, 7, 0, 5)
    car = Demand(id="ev:ev_charger", kind="ev", energy_kwh=20.0,
                 max_power_w=4800.0, min_power_w=3260.0,
                 deadline=_at(2, 7, 14), priority=1, source="grid",
                 no_cheaper_day=True)
    plan = pack_night([car], _prod_ledger(now))
    (res,) = plan.results
    assert res.status == "yields" and res.planned_kwh == 0.0




# ── A departure that passes makes the plan again ─────────────────────────

class TestThePassingDepartureReplans:
    """The second half of the report: the empty 07:00 plan was not made
    again when 07:14 passed. The ask signature held the SET times
    (``departure_signature``), not the departure the plan packs toward, so
    the clock passing it changed nothing (class 220). A % target has no
    car day, so Saturday's 07:14 stays its departure until it passes —
    then the plan must be made for Sunday. These drive the REAL tick and
    the REAL signature (the #1509 harness); only the builder is a spy."""

    @staticmethod
    def _coord(monkeypatch, start):
        from custom_components.solar_energy_management.coordinator import (
            coordinator as coord_mod,
        )
        from .test_1509_car_level_replans import _charger, _coord, _read
        clock = {"now": start}
        monkeypatch.setattr(coord_mod.dt_util, "now",
                            lambda *a, **k: clock["now"])
        cfg = _charger(ev_target_time="07:00", ev_departure_by_weekday={
            "sat": "07:14", "sun": "08:00"})
        c = _coord(cfg)
        c.time_manager.get_night_end_time = lambda: "07:00"
        _read(c, "58")
        return c, clock

    @staticmethod
    def _tick(c):
        from .test_1509_car_level_replans import _tick
        _tick(c)

    def test_passing_07_14_makes_the_plan_for_sunday(self, monkeypatch):
        c, clock = self._coord(monkeypatch, _at(2, 7, 0, 5))
        self._tick(c)
        assert c.built == [("initial", 1.58)]
        clock["now"] = _at(2, 7, 10)
        self._tick(c)
        assert c.built == [("initial", 1.58)], "07:14 is still ahead"
        clock["now"] = _at(2, 7, 14, 5)
        self._tick(c)
        assert c.built == [("initial", 1.58), ("ask changed", 1.58)]
        clock["now"] = _at(2, 12, 0)
        self._tick(c)
        assert len(c.built) == 2, "Sunday's departure holds all day"

    def test_the_term_holds_the_collectors_departure(self, monkeypatch):
        from .test_1509_car_level_replans import _power
        c, clock = self._coord(monkeypatch, _at(2, 7, 0, 5))
        terms = [t for t in c._energy_plan_demand_signature(_power())
                 if isinstance(t, tuple) and t and t[0] == "ev_departure"]
        # a % car: no day end
        assert terms == [("ev_departure", "ev_charger",
                          _at(2, 7, 14).isoformat() + "|")]

    def test_a_kwh_cars_term_moves_at_its_roll(self, monkeypatch):
        """Summer: night end 05:30, Monday 06:00, the day rolling at 07:00.
        The departure (Tuesday 06:13) does not move at 07:00, but the end of
        the need does (Monday 07:00 → Tuesday 07:00): the plan made at 06:00
        with its end at 07:00 would stand with no block for tonight."""
        from .test_1509_car_level_replans import _power
        c, clock = self._coord(monkeypatch, _at(4, 6, 59))
        cfg = c.config["ev_chargers"][0]
        cfg.update({"ev_target_type": "kwh", "daily_ev_target": 20.0,
                    "ev_departure_by_weekday": {"mon": "06:00",
                                                "tue": "06:13"}})

        def term():
            (t,) = [t for t in c._energy_plan_demand_signature(_power())
                    if isinstance(t, tuple) and t and t[0] == "ev_departure"]
            return t

        before = term()
        assert before[2] == _at(5, 6, 13).isoformat() + "|" + _at(4, 7, 0).isoformat()
        clock["now"] = _at(4, 7, 0, 5)
        after = term()
        assert after[2] == _at(5, 6, 13).isoformat() + "|" + _at(5, 7, 0).isoformat()
        from custom_components.solar_energy_management.coordinator.coordinator import (
            demand_signature_changed,
        )
        assert demand_signature_changed((before,), (after,)) is True

    def test_a_charger_in_off_has_no_term(self, monkeypatch):
        from .test_1509_car_level_replans import _power
        c, _ = self._coord(monkeypatch, _at(2, 7, 0, 5))
        c.config["ev_chargers"][0]["charge_mode"] = "off"
        assert not [t for t in c._energy_plan_demand_signature(_power())
                    if isinstance(t, tuple) and t and t[0] == "ev_departure"]


class TestTheCompare:
    @staticmethod
    def _sig(dep=None, extra=()):
        base = (("conn", (("ev_charger", True),)),) + tuple(extra)
        return base if dep is None else base + (("ev_departure", "ev_charger", dep),)

    def test_a_moved_departure_is_news(self):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            demand_signature_changed,
        )
        a, b = _at(2, 7, 14).isoformat(), _at(3, 8, 0).isoformat()
        assert demand_signature_changed(self._sig(a), self._sig(b)) is True
        assert demand_signature_changed(self._sig(a), self._sig(a)) is False

    def test_a_departure_on_one_side_only_is_not(self):
        """A signature saved before this term: the update restart keeps the
        restored plan (the #1509 round 3 rule for a new term)."""
        from custom_components.solar_energy_management.coordinator.coordinator import (
            demand_signature_changed,
        )
        a = _at(3, 8, 0).isoformat()
        assert demand_signature_changed(self._sig(None), self._sig(a)) is False
        assert demand_signature_changed(self._sig(a), self._sig(None)) is False

    def test_other_terms_still_count(self):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            demand_signature_changed,
        )
        a = _at(3, 8, 0).isoformat()
        assert demand_signature_changed(
            self._sig(a), self._sig(a, extra=(("no_sale", True),))) is True


def test_the_signature_and_the_collector_share_one_reader():
    from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
        EnergyPlanAssemblyMixin as M, plan_ev_ends,
    )
    assert calls(M._shadow_energy_plan, "plan_ev_ends")
    assert calls(M._energy_plan_demand_signature, "plan_ev_ends")
    assert calls(plan_ev_ends, "departure_for")
    assert calls(plan_ev_ends, "kwh_day_end")
    assert not calls(M._shadow_energy_plan, "kwh_day_end"), (
        "the collector reads the day end through the shared reader only")
    assert not calls(M._shadow_energy_plan, "departure_for"), (
        "the collector reads the departure through the shared reader only")


# ── The real collector, a kWh car at 07:00:05 ────────────────────────────

def test_the_real_plan_places_the_kwh_car_at_07_00_05(monkeypatch):
    """The real ``_shadow_energy_plan`` with the #638 shadow-mode host:
    Saturday 07:14 on the table, the day rolling at 07:00. The old pairing
    left nothing to place (no hour ends by 07:14)."""
    from unittest.mock import MagicMock

    from custom_components.solar_energy_management.coordinator import (
        coordinator as coord_mod, ev_night_targets,
    )
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )

    from .test_638_shadow_mode import (
        _DayCapableTime, _fake_self, _power, _scheduler,
    )
    monkeypatch.setattr(ev_night_targets, "build_night_target_map",
                        lambda coord, energy: {"ev_charger": 20.0})
    fake = _fake_self()
    fake.time_manager = _DayCapableTime()
    fake.config["ev_chargers"][0].update(
        {"ev_target_time": "07:00",
         "ev_departure_by_weekday": {"sat": "07:14", "sun": "08:00"}})
    now = _at(2, 7, 0, 5)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: now)
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(), energy=MagicMock(), power=_power())
    plan = fake._energy_plan_shadow
    assert isinstance(plan, dict), "the planner made no plan"
    (car,) = [d for d in plan["demands"] if d["id"] == "ev:ev_charger"]
    assert car["status"] == "fits" and car["planned_kwh"] == pytest.approx(20.0)


# ── A kWh need ends where its day rolls ──────────────────────────────────

def test_a_kwh_day_ends_at_the_next_roll():
    from custom_components.solar_energy_management.coordinator.departure import (
        kwh_day_end,
    )
    assert kwh_day_end(PROD, _at(2, 6, 0), {}) == _at(2, 7, 0)
    assert kwh_day_end(PROD, _at(2, 7, 0, 5), {}) == _at(3, 7, 0)
    assert kwh_day_end({**PROD, "ev_target_type": "soc"}, _at(2, 6, 0), {}) is None


@pytest.mark.parametrize("dep, finish, want", [
    (_at(2, 9, 0), True, _at(2, 7, 0)),     # Finish by departure: the roll
    (_at(2, 9, 0), False, _at(2, 7, 0)),    # the window's end (07:00)
    (_at(2, 6, 30), True, _at(2, 6, 30)),   # before the roll: unchanged
])
def test_the_night_end_stops_at_the_roll(dep, finish, want):
    from custom_components.solar_energy_management.coordinator.departure import (
        kwh_day_end,
    )
    from custom_components.solar_energy_management.coordinator.ev_tariff_planner import (
        window_charge_end,
    )
    now = _at(2, 1, 0)
    need_end = kwh_day_end(PROD, now, {})
    assert night_charge_end(dep, _at(2, 7, 0), None, finish,
                            need_end=need_end) == want
    assert window_charge_end(dep, _at(1, 17, 16), _at(2, 7, 0), finish,
                             need_end=need_end) == want
    # a % target has no day: Finish by departure runs to 09:00
    assert night_charge_end(_at(2, 9, 0), _at(2, 7, 0), None, True,
                            need_end=None) == _at(2, 9, 0)


def test_finish_by_departure_sizes_a_kwh_night_to_the_roll():
    """Saturday 09:00, Finish by departure, the day rolling at 07:00: from
    01:00 the night counts 6 hours, not 8 — at 07:00 the need starts again
    for Sunday, so the two hours after it never serve this need."""
    from custom_components.solar_energy_management.coordinator.departure import (
        kwh_day_end,
    )
    from custom_components.solar_energy_management.coordinator.ev_tariff_planner import (
        plan_night_charge,
    )
    now = _at(2, 1, 0)
    cfg = {**PROD, "ev_departure_by_weekday": {"sat": "09:00"},
           "finish_by_departure": True}
    dep = departure_for(cfg, now, {})
    assert dep == _at(2, 9, 0)
    kw = dict(now=now, remaining_to_min_kwh=20.0, min_amps=6, max_amps=16,
              watts_per_amp=690.0, night_end="07:00", night_start="17:16",
              deadline_at=dep, finish_by_departure=True)
    capped = plan_night_charge(**kw, need_end=kwh_day_end(cfg, now, {}))
    assert capped.charge_end_dt == _at(2, 7, 0)
    assert capped.hours_to_deadline == pytest.approx(6.0)
    plain = plan_night_charge(**kw)
    assert plain.charge_end_dt == _at(2, 9, 0), "the cap is what moved it"


def test_every_night_plan_and_preview_read_the_day_end():
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
        EnergyPlanAssemblyMixin,
    )
    from custom_components.solar_energy_management.coordinator.ev_control import (
        EVControlMixin,
    )

    from .ast_contracts import call_kwargs
    assert all("need_end" in kw for kw in
               call_kwargs(EVControlMixin._compute_night_plan, "plan_night_charge"))
    assert all("need_end" in kw for kw in
               call_kwargs(EnergyPlanAssemblyMixin._shadow_energy_plan,
                           "night_charge_end"))
    # the day preview's night end (the Plan strip's start time), its day end
    # counted from the window's start, not from now
    kws = call_kwargs(SEMCoordinator._async_update_data, "window_charge_end")
    assert kws and all("need_end" in kw for kw in kws)
    import ast as _ast

    from .ast_contracts import _tree_of
    ends = [n for n in _ast.walk(_tree_of(SEMCoordinator._async_update_data))
            if isinstance(n, _ast.Call) and getattr(n.func, "id", "") == "kwh_day_end"]
    assert ends and all(isinstance(n.args[1], _ast.Name)
                        and n.args[1].id == "_night_start" for n in ends)


# ── The voice keeps the car's own next departure ─────────────────────────

def test_the_voice_stop_lasts_until_the_car_leaves(monkeypatch):
    """"Stop charging" at Saturday 08:00 with Saturday 09:00: one hour, as
    before. Until Sunday would skip the coming night's charge too."""
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.solar_energy_management import assist_intents
    now = _at(2, 8, 0)
    monkeypatch.setattr(dt_util, "now", lambda *a, **k: now)
    cfg = {**PROD, "ev_departure_by_weekday": {"sat": "09:00"}}
    coord = SimpleNamespace(config={"ev_chargers": [cfg]},
                            _calendar_departure_for=lambda cid: None)
    assert assist_intents._minutes_until_departure(coord, "ev_charger") == 60
