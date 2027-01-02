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
        assert terms == [("ev_departure", "ev_charger",
                          _at(2, 7, 14).isoformat())]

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
        EnergyPlanAssemblyMixin as M, plan_ev_departure,
    )
    assert calls(M._shadow_energy_plan, "plan_ev_departure")
    assert calls(M._energy_plan_demand_signature, "plan_ev_departure")
    assert calls(plan_ev_departure, "departure_for")
    assert not calls(M._shadow_energy_plan, "departure_for"), (
        "the collector reads the departure through the shared reader only")
