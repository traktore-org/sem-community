"""#1600 — a pack its inverter stops below 99 % never counted as full.

The battery night (#800) counted a pack full at 99 %. A pack whose inverter
stops charging at 80 % never got there, so a day that filled it to its own
limit still ended "the promised refill never came" on the plan card, and
its clipping hours stayed at 0.

Since #1166 the user can pick the entity that holds the pack's own end of
charge (``battery_charge_end_soc_entity``, per battery); SEM only reads it.
Now the night counts the packs full there, but only once they show they
stopped: every pack at its own level, no pack moving more than 100 W either
way, power going to the grid, for 15 minutes. No level: 99 % as before.

Three reviews shaped it. The role may hold a level where only a GRID charge
stops (Huawei's grid charge cutoff): the sun fills the pack past it. So the
promise still asks for room to 99 %, and a pack that later goes past its
level takes back what the level gave that day. A discharging pack reads 0 W
of charge, so each pack's own watts count both ways. One sample is no
proof. Two packs are judged each on its own level, not by their total.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.battery_night import (
    CLIP_EXPORT_W, FULL_DWELL_S, FULL_IDLE_W, FULL_SOC, BatteryNightTracker,
    Sample, at_own_full, at_own_level, full_soc_of, past_own_level,
)
from custom_components.solar_energy_management.coordinator.charge_end import (
    END_MARGIN, END_MIN_SOC, charge_end_level,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator, _pack_moves_w,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    MANUAL_CHARGE_END_MARGIN, MANUAL_CHARGE_STALL_S, MANUAL_CHARGE_STALL_SOC,
    MANUAL_CHARGE_STALL_W, charge_stall_soc,
)
from custom_components.solar_energy_management.coordinator.demand_review import (
    CODE_BATT_CLIPPED, CODE_BATT_REFILLED, CODE_BATT_SHORT, review_battery_night,
)

from .test_1599_refill_after_day import _coordinator as _night_coordinator

_KEY = "battery_charge_end_soc_entity"
_LIST_KEY = "battery_charge_end_soc_entities"
NOT_A_LEVEL = [None, True, False, "abc", "", float("nan"), float("inf"),
               END_MIN_SOC - 1, 0.0, -5.0, 100.5, 150.0]


# ── 1. One pack's full level ───────────────────────────────────────────────

class TestOnePacksFullLevel:

    def test_no_level_is_the_old_99(self):
        assert full_soc_of(None) == FULL_SOC == 99.0

    @pytest.mark.parametrize("bad", NOT_A_LEVEL)
    def test_a_reading_that_is_no_level_is_99(self, bad):
        assert full_soc_of(bad) == FULL_SOC

    @pytest.mark.parametrize("end,full", [
        (80.0, 78.0), ("80", 78.0), (50.0, 48.0), (90.0, 88.0),
        (99.0, 97.0), (100.0, 98.0)])
    def test_two_points_under_the_packs_own_end(self, end, full):
        """The margin Force charge's stall counts from, never above 99."""
        assert full_soc_of(end) == pytest.approx(full)

    @pytest.mark.parametrize("value", NOT_A_LEVEL + [50.0, 80.0, 95.0, 100.0])
    def test_force_charge_and_the_night_agree_on_what_a_level_is(self, value):
        """One check and one margin for both readers (#1166 and #1600)."""
        level = charge_end_level(value)
        if level is None:
            assert full_soc_of(value) == FULL_SOC
            assert charge_stall_soc(value) == MANUAL_CHARGE_STALL_SOC
        else:
            assert full_soc_of(value) == min(FULL_SOC, level - END_MARGIN)
            assert charge_stall_soc(value) == min(
                MANUAL_CHARGE_STALL_SOC, level - END_MARGIN)
        assert MANUAL_CHARGE_END_MARGIN == END_MARGIN
        assert MANUAL_CHARGE_STALL_W == FULL_IDLE_W
        assert MANUAL_CHARGE_STALL_S == FULL_DWELL_S


class TestOneSample:
    """One sample of "stopped at their own level"."""

    _OK = {"moves_w": 0.0, "export_w": 800.0}

    def test_stopped_at_its_level_with_power_to_the_grid(self):
        assert at_own_full(80.0, ((80.0, 78.0),), **self._OK) is True
        assert at_own_full(78.0, ((78.0, 78.0),), moves_w=-FULL_IDLE_W,
                           export_w=800.0) is True

    @pytest.mark.parametrize("kw", [
        {"moves_w": FULL_IDLE_W + 1, "export_w": 800.0},    # still charging
        {"moves_w": 5000.0, "export_w": 4000.0},            # selling
        {"moves_w": -5000.0, "export_w": 4000.0},
        {"moves_w": None, "export_w": 800.0},               # no reading
        {"moves_w": True, "export_w": 800.0},
        {"moves_w": 0.0, "export_w": CLIP_EXPORT_W},        # no spare power
        {"moves_w": 0.0, "export_w": 0.0},
    ])
    def test_not_while_a_pack_moves_or_nothing_goes_out(self, kw):
        assert at_own_full(80.0, ((80.0, 78.0),), **kw) is False

    def test_not_at_99_where_the_old_rule_speaks(self):
        assert at_own_full(FULL_SOC, ((FULL_SOC, 78.0),), **self._OK) is False

    @pytest.mark.parametrize("levels", [
        ((77.0, 78.0),),                  # under its level
        ((None, 78.0),),                  # no level read
        ((80.0, FULL_SOC),),              # no own level: the old rule
        (),                               # no pack known
        (("x", 78.0),),
        ((100.0, 58.0), (60.0, FULL_SOC)),  # one pack hides the other
        ((100.0, 58.0), (60.0, 78.0)),
    ])
    def test_every_pack_must_be_at_its_own_level(self, levels):
        assert at_own_level(levels) is False
        assert at_own_full(79.0, levels, **self._OK) is False

    def test_two_packs_each_at_their_own_level(self):
        levels = ((80.0, 78.0), (95.0, 88.0))
        assert at_own_level(levels) is True
        assert at_own_full(87.0, levels, **self._OK) is True

    @pytest.mark.parametrize("levels,past", [
        (((82.0, 78.0),), False),         # end 80: up to 82 is stopping
        (((82.5, 78.0),), True),          # past it: it did not stop there
        (((100.0, FULL_SOC),), False),    # no own level
        (((None, 78.0),), False),
        (((80.0, 78.0), (95.0, 58.0)), True),
    ])
    def test_a_pack_past_its_level(self, levels, past):
        assert past_own_level(levels) is past


# ── 2. The tracker ─────────────────────────────────────────────────────────

FULL = 78.0      # an end of charge of 80 %


def _tracker(*, cap=10.0, sun=8.0, dawn=40.0):
    """A drained night, then dawn at ``dawn`` % with the day's promise."""
    tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=cap)
    tr.start("2026-12-31", outdoor_temp_c=2.0)
    t = 0.0
    for _ in range(600):
        tr.tick(t, True, Sample(battery_to_home_w=1000.0, soc=dawn,
                                pack_moves_w=1000.0))
        t += 60.0
    tr.tick(t, False, Sample(soc=dawn))
    tr.set_forecast_kwh(sun * 2, refill_sun_kwh=sun)
    return tr, t


def _s(soc, moves_w=0.0, export_w=2500.0, full=FULL, measured=True):
    return Sample(soc=soc, battery_charge_w=max(0.0, moves_w or 0.0),
                  export_w=export_w, pack_moves_w=moves_w,
                  pack_levels=((soc, full),), measured=measured)


def _day(day, full=FULL, **kw):
    """Day samples ``(soc, moves_w, export_w)`` one minute apart, then the
    next night seals it. Returns (record at day's end, sealed record, time
    of the first sample)."""
    tr, t = _tracker(**kw)
    first = t + 60.0
    for soc, moves_w, export_w in day:
        t += 60.0
        tr.tick(t, False, _s(soc, moves_w, export_w, full))
    noon = tr.current_record()
    t += 60.0
    tr.tick(t, True, _s(day[-1][0], full=full))
    return noon, tr.sealed()[-1], first


DWELL_MIN = int(FULL_DWELL_S / 60)
FILLING = [(60.0, 3000.0, 0.0), (78.0, 2000.0, 0.0)]
STOPPED = [(80.0, 0.0, 2500.0)]


class TestAPackThatStopsAt80:

    def test_full_at_its_own_level_is_a_refill(self):
        """The bug: the day filled the pack to 80 % and the sealed row said
        the promised refill never came. Full from the first stopped minute;
        the wait's exported sun is clipped sun."""
        noon, sealed, first = _day(FILLING + STOPPED * (DWELL_MIN + 1))
        assert noon["refill_full_at"] == first + 2 * 60.0
        assert noon["clipped_hours"] == pytest.approx(DWELL_MIN / 60, abs=0.02)
        assert review_battery_night(sealed)["code"] == CODE_BATT_REFILLED

    def test_with_no_level_the_same_day_ends_never_came(self):
        """Vacuity twin: the same day with no level picked is develop's."""
        _noon, sealed, _ = _day(FILLING + STOPPED * 60, full=FULL_SOC)
        assert sealed["refill_promised"] is True
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_it_waits_the_whole_dwell(self):
        """14 stopped minutes are no proof; the 15th is."""
        noon, sealed, _ = _day(FILLING + STOPPED * DWELL_MIN)
        assert noon["refill_full_at"] is None
        assert noon["clipped_hours"] == 0.0
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_one_spike_sample_is_no_proof(self):
        """A cloud clears: export first, the battery reading one poll late."""
        day = FILLING + [(80.0, 20.0, 2500.0)] + [(80.0, 2000.0, 500.0)] * 30
        noon, _, _ = _day(day)
        assert noon["refill_full_at"] is None

    def test_a_pack_that_sells_is_not_full(self):
        day = FILLING + [(81.0, -5000.0, 4000.0)] * 60
        noon, sealed, _ = _day(day)
        assert noon["refill_full_at"] is None
        assert noon["clipped_hours"] == 0.0
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_a_pack_below_its_own_level_still_misses(self):
        _noon, sealed, _ = _day(FILLING[:1] + [(70.0, 0.0, 2500.0)] * 60)
        assert sealed["refill_full_at"] is None
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_a_pack_still_taking_sun_at_the_level_is_not_full(self):
        noon, _, _ = _day(FILLING + [(80.0, 1500.0, 500.0)] * 60)
        assert noon["refill_full_at"] is None

    def test_a_pack_at_its_level_with_nothing_spare_is_not_full_yet(self):
        noon, _, _ = _day(FILLING + [(80.0, 0.0, 0.0)] * 60)
        assert noon["refill_full_at"] is None

    def test_watts_that_are_no_reading_confirm_nothing(self):
        noon, _, _ = _day(FILLING + [(80.0, None, 2500.0)] * 60)
        assert noon["refill_full_at"] is None

    def test_held_watts_neither_prove_nor_break_the_wait(self):
        """A modbus blip holds the flows: the wait goes on through it, but
        only a measured sample confirms, even once the time is up."""
        tr, t = _tracker()
        for _ in range(DWELL_MIN - 3):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        for _ in range(4):                      # held across the 15th minute
            t += 60.0
            tr.tick(t, False, _s(80.0, measured=False))
        assert tr.own_full_now is False
        assert tr.current_record()["refill_full_at"] is None
        t += 60.0
        tr.tick(t, False, _s(80.0))
        assert tr.own_full_now is True
        assert tr.current_record()["refill_full_at"] == pytest.approx(
            t - (DWELL_MIN + 1) * 60.0)

    def test_held_watts_read_the_fresh_levels(self):
        """Held flows keep the last watts, never the last levels: a pack
        that drops under its level during a blip ends the wait."""
        tr, t = _tracker()
        for _ in range(10):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        t += 60.0
        tr.tick(t, False, _s(70.0, measured=False))
        for _ in range(6):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        assert tr.own_full_now is False

    def test_dark_watts_past_the_hold_start_the_wait_again(self):
        """40 minutes with no battery watts between two good readings is
        not 40 minutes stopped."""
        tr, t = _tracker()
        t += 60.0
        tr.tick(t, False, _s(80.0))
        for _ in range(40):
            t += 60.0
            tr.tick(t, False, _s(80.0, measured=False))
        t += 60.0
        tr.tick(t, False, _s(80.0))
        assert tr.own_full_now is False
        assert tr.current_record()["refill_full_at"] is None

    def test_a_sampling_hole_starts_the_wait_again(self):
        tr, t = _tracker()
        for _ in range(10):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        t += 3600.0                             # a restart's hole
        for _ in range(10):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        assert tr.own_full_now is False

    def test_dropping_under_the_level_ends_it_but_the_time_stays(self):
        tr, t = _tracker()
        for _ in range(DWELL_MIN + 2):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        assert tr.own_full_now is True
        t += 60.0
        tr.tick(t, False, _s(70.0, moves_w=-900.0, export_w=0.0))
        assert tr.own_full_now is False
        assert tr.current_record()["refill_full_at"] is not None

    def test_the_promise_still_asks_for_room_to_99(self):
        """Dawn 40 % on 10 kWh: 5.9 kWh of room to 99 %. Sun of 5 kWh is no
        promise, own level or not."""
        noon, _, _ = _day([(50.0, 0.0, 0.0)], sun=5.0)
        assert noon["refill_promised"] is False
        noon, _, _ = _day([(50.0, 0.0, 0.0)], sun=6.0)
        assert noon["refill_promised"] is True

    def test_clipping_counts_at_its_own_level(self):
        noon, _, _ = _day(STOPPED * 61)
        assert noon["clipped_hours"] == pytest.approx(1.0, abs=0.02)
        noon, _, _ = _day(STOPPED * 61, full=FULL_SOC)
        assert noon["clipped_hours"] == 0.0

    def test_at_99_the_clipping_is_counted_once(self):
        """A pack full at 100 % with a level of 100 (or a grid-only one):
        the old rule counts it, the wait adds nothing."""
        noon, _, _ = _day([(100.0, 0.0, 2500.0)] * 20, full=98.0)
        assert noon["clipped_hours"] == pytest.approx(20 / 60, abs=0.02)
        noon, _, _ = _day([(100.0, 0.0, 2500.0)] * 20, full=FULL)
        assert noon["clipped_hours"] == pytest.approx(20 / 60, abs=0.02)

    def test_the_seal_forgets_the_wait(self):
        tr, t = _tracker()
        for _ in range(DWELL_MIN + 2):
            t += 60.0
            tr.tick(t, False, _s(80.0))
        t += 60.0
        tr.tick(t, True, _s(80.0))
        assert tr.own_full_now is False


class TestALevelThePackGoesPast:
    """Huawei beside a second inverter: the pack sits at its grid charge
    cutoff while the other inverter exports, then its own strings fill it
    past that level. The level was not where it stops."""

    def _morning(self):
        tr, t = _tracker()
        for _ in range(DWELL_MIN + 30):         # 08:00-08:45 "stopped"
            t += 60.0
            tr.tick(t, False, _s(80.0))
        assert tr.current_record()["refill_full_at"] is not None
        assert tr.current_record()["clipped_hours"] > 0.5
        return tr, t

    def test_what_the_level_gave_is_taken_back(self):
        tr, t = self._morning()
        t += 60.0
        tr.tick(t, False, _s(85.0, moves_w=3000.0, export_w=0.0))
        rec = tr.current_record()
        assert rec["refill_full_at"] is None
        assert rec["clipped_hours"] == 0.0
        for _ in range(DWELL_MIN + 5):          # idle at 85 gives nothing
            t += 60.0
            tr.tick(t, False, _s(85.0))
        assert tr.current_record()["refill_full_at"] is None
        for _ in range(DWELL_MIN + 5):          # nor back at 80, that day
            t += 60.0
            tr.tick(t, False, _s(80.0))
        assert tr.current_record()["refill_full_at"] is None
        assert tr.own_full_now is False

    def test_99_still_counts_after_it(self):
        tr, t = self._morning()
        t += 60.0
        tr.tick(t, False, _s(90.0, moves_w=3000.0, export_w=0.0))
        t += 60.0
        tr.tick(t, False, _s(99.0, export_w=2500.0))
        rec = tr.current_record()
        assert rec["refill_full_at"] == t
        t += 60.0
        tr.tick(t, True, _s(99.0))
        assert review_battery_night(tr.sealed()[-1])["code"] == CODE_BATT_REFILLED

    def test_a_restart_still_takes_it_back(self):
        """The record is saved every cycle: what the level gave, too."""
        tr, t = self._morning()
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(tr.to_dict())
        assert back.current_record()["refill_full_at"] is not None
        t += 60.0
        back.tick(t, False, _s(90.0, moves_w=3000.0, export_w=0.0))
        rec = back.current_record()
        assert rec["refill_full_at"] is None
        assert rec["clipped_hours"] == 0.0
        back2 = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back2.from_dict(back.to_dict())
        for _ in range(DWELL_MIN + 5):          # still nothing from the level
            t += 60.0
            back2.tick(t, False, _s(80.0))
        assert back2.current_record()["refill_full_at"] is None

    @pytest.mark.parametrize("bad", [
        {}, {"full_by_own": "yes", "own_clipped_s": "x", "own_disproved": 1},
        {"own_clipped_s": float("nan")}, {"own_clipped_s": -5.0}])
    def test_a_store_from_before_or_damaged_took_nothing_from_a_level(self, bad):
        tr, _ = self._morning()
        d = {k: v for k, v in tr.to_dict().items()
             if k not in ("full_by_own", "own_clipped_s", "own_disproved")}
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict({**d, **bad})
        assert back._full_by_own is False
        assert back._own_disproved is False
        assert back._own_clipped_s == 0.0

    def test_the_old_rules_clipping_is_not_taken_back(self):
        tr, t = _tracker()
        for _ in range(30):
            t += 60.0
            tr.tick(t, False, _s(100.0, full=FULL_SOC))
        before = tr.current_record()["clipped_hours"]
        t += 60.0
        tr.tick(t, False, _s(100.0))            # a level appears: 100 is past
        # nothing taken back; the 99 % rule adds this minute as before
        assert tr.current_record()["clipped_hours"] == pytest.approx(
            before + 1 / 60, abs=0.01)
        assert tr.current_record()["refill_full_at"] is not None


# ── 3. The coordinator reads each pack ─────────────────────────────────────

def _host(config, states):
    h = SimpleNamespace()
    for name in ("_per_battery_config", "_charge_end_soc",
                 "_night_pack_levels"):
        setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
    h.config = config
    h.hass = SimpleNamespace(states=SimpleNamespace(
        get=lambda eid: (SimpleNamespace(state=states[eid])
                         if eid in states else None)))
    return h


def _unit(soc, read=True):
    return SimpleNamespace(soc_pct=soc, soc_read=read)


class TestTheCoordinatorReadsEachPack:

    def test_one_pack_with_a_level(self):
        h = _host({_KEY: "number.end"}, {"number.end": "80"})
        power = SimpleNamespace(batteries={}, battery_soc=80.0,
                                battery_soc_known=True)
        assert h._night_pack_levels(power) == ((80.0, 78.0),)

    @pytest.mark.parametrize("kw", [
        {"battery_soc_known": False}, {"battery_soc_unavailable": True}])
    def test_one_pack_with_no_level_read(self, kw):
        h = _host({_KEY: "number.end"}, {"number.end": "80"})
        power = SimpleNamespace(batteries={}, battery_soc=80.0, **kw)
        assert h._night_pack_levels(power) == ((None, 78.0),)

    @pytest.mark.parametrize("config,states", [
        ({}, {}),
        ({_KEY: "number.end"}, {}),
        ({_KEY: "number.end"}, {"number.end": "unavailable"}),
        ({_KEY: "number.end"}, {"number.end": "10"}),      # a floor
    ])
    def test_without_a_level_it_is_99(self, config, states):
        h = _host(config, states)
        power = SimpleNamespace(batteries={}, battery_soc=80.0)
        assert h._night_pack_levels(power) == ((80.0, FULL_SOC),)

    def test_each_pack_reads_its_own(self):
        h = _host({_LIST_KEY: ["number.b1_end", "number.b2_end"]},
                  {"number.b1_end": "80", "number.b2_end": "100"})
        power = SimpleNamespace(batteries={"b1": _unit(80.0),
                                           "b2": _unit(None),
                                           })
        assert h._night_pack_levels(power) == ((80.0, 78.0), (None, 98.0))

    def test_an_empty_slot_uses_the_shared_entity(self):
        h = _host({_KEY: "number.shared", _LIST_KEY: [None, None]},
                  {"number.shared": "80"})
        power = SimpleNamespace(batteries={"b1": _unit(80.0),
                                           "b2": _unit(70.0, read=False)})
        assert h._night_pack_levels(power) == ((80.0, 78.0), (None, 78.0))

    def test_a_stand_in_without_the_readers_gives_no_pack(self):
        assert SEMCoordinator._night_pack_levels(
            SimpleNamespace(), SimpleNamespace(batteries={})) == ()


class TestEachPacksOwnWatts:

    def _bp(self, w, read=True):
        return SimpleNamespace(power_w=w, power_read=read)

    def test_the_most_any_pack_moves(self):
        """+2 kW beside −2 kW sums to 0 W on the fleet, not here."""
        assert _pack_moves_w(SimpleNamespace(batteries={
            "b1": self._bp(2000.0), "b2": self._bp(-2000.0)})) == 2000.0

    def test_a_discharging_pack_counts_as_moving(self):
        assert _pack_moves_w(SimpleNamespace(batteries={
            "b1": self._bp(0.0), "b2": self._bp(-3000.0)})) == 3000.0

    def test_one_unread_pack_is_no_reading(self):
        assert _pack_moves_w(SimpleNamespace(batteries={
            "b1": self._bp(0.0), "b2": self._bp(0.0, read=False)})) is None

    def test_one_battery_reads_the_fleet_power_both_ways(self):
        assert _pack_moves_w(SimpleNamespace(
            batteries={}, battery_power=-3000.0,
            battery_power_read=True)) == 3000.0

    @pytest.mark.parametrize("kw", [
        {"battery_power": 0.0, "battery_power_read": False},
        {"battery_power": 0.0, "battery_power_read": True,
         "battery_power_unavailable": True},
        {"battery_power": None, "battery_power_read": True},
        {},
    ])
    def test_one_battery_with_no_reading_is_none(self, kw):
        assert _pack_moves_w(SimpleNamespace(batteries={}, **kw)) is None


class TestTheCardOnTheRealCycle:
    """``_record_battery_night`` hands each pack's level and watts to the
    tracker each cycle."""

    def _cycle(self, monkeypatch, end_state, battery_w=0.0):
        import time as _time
        clock = {"t": 1_000_000.0}
        monkeypatch.setattr(_time, "time", lambda: clock["t"])
        night = {"on": True}
        h, _ = _night_coordinator(night, config={_KEY: "number.end"})
        for name in ("_per_battery_config", "_charge_end_soc",
                     "_night_pack_levels"):
            setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
        states = {} if end_state is None else {"number.end": end_state}
        h.hass = SimpleNamespace(states=SimpleNamespace(
            get=lambda eid: (SimpleNamespace(state=states[eid])
                             if eid in states else None)))

        def cycle(soc, export=0.0, bw=0.0):
            clock["t"] += 60.0
            power = SimpleNamespace(
                battery_soc=soc, battery_soc_unavailable=False,
                battery_soc_known=True, battery_power=bw,
                battery_power_read=True, battery_power_unavailable=False,
                grid_export_power=export, home_consumption_power=500.0,
                battery_charge_power=max(0.0, bw))
            flows = SimpleNamespace(battery_to_home=0.0, battery_to_ev=0.0,
                                    battery_to_grid=0.0, grid_to_home=0.0)
            asyncio.run(h._record_battery_night(power, flows))
            return (getattr(h, "_demand_review", None) or {}).get("battery")

        cycle(40.0)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)                             # dawn
        row = None
        for _ in range(DWELL_MIN + 2):          # the pack stops at 80 %
            row = cycle(80.0, export=2500.0, bw=battery_w)
        night["on"] = True
        return h, row, cycle(80.0)              # next night seals the day

    def test_the_pack_at_its_own_limit_reads_full(self, monkeypatch):
        h, noon, sealed = self._cycle(monkeypatch, "80")
        assert noon["code"] in (CODE_BATT_REFILLED, CODE_BATT_CLIPPED), noon
        assert sealed["code"] != CODE_BATT_SHORT, sealed

    def test_with_no_level_picked_it_is_develops_row(self, monkeypatch):
        _h, _noon, sealed = self._cycle(monkeypatch, None)
        assert sealed["code"] == CODE_BATT_SHORT, sealed

    def test_a_selling_pack_is_not_full(self, monkeypatch):
        _h, _noon, sealed = self._cycle(monkeypatch, "80", battery_w=-5000.0)
        assert sealed["code"] == CODE_BATT_SHORT, sealed
