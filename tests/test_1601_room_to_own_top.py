"""#1601 — the room for the sun counted up to 100 % on a pack that stops lower.

A pack whose inverter stops charging at 80 % still had room to 100 % in the
plan's walk (``sun_fits_pack(_sun, _cap - soc, _cap)``), in the live hold for
the dear hour (``room = cap * (100 - soc)``) and in the refill budget
(``dawn_headroom_kwh``). On a two-rate tariff the hold kept the pack through
cheap hours because the sun "fit"; the pack was full at 80 %, so that sun
was exported. The same room to 100 % sat in the peak hold's "does the sun
refill the pack", the morning window's refill check, the card's "full at"
time and the car's share of the pack's charge.

Now all of them read one value, the level up to which the packs take sun
(``coordinator._sun_top_of``). The level is the pack's own end-of-charge
setting (#1166), but only once the pack has shown it stops there: the role
may hold a level where only a grid charge stops, and the sun fills the pack
past it. So the night tracker keeps, per pack, a level the pack sat at for
15 minutes while power went out (the #1600 proof), across nights and
restarts, and a pack that goes past it loses it. Until then: 100 %, as
before.
"""
from __future__ import annotations

import ast
import asyncio
import json
import pathlib
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
)
from custom_components.solar_energy_management.coordinator.battery_night import (
    FULL_DWELL_S, FULL_SOC, BatteryNightTracker, Sample, full_soc_of,
)
from custom_components.solar_energy_management.coordinator.charge_end import (
    END_MARGIN, fleet_top_pct, room_to_top_kwh, top_pct_or_full,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator, _kwh_until_full, _sun_top_of,
)
from custom_components.solar_energy_management.coordinator.dear_hold import (
    sun_fits_pack,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    LedgerSlot, build_night_ledger,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    battery_redirect_w,
)
from custom_components.solar_energy_management.coordinator.refill_estimate import (
    dawn_headroom_kwh,
)

from .test_1599_refill_after_day import _coordinator as _night_coordinator

FULL = 78.0                    # an end of charge of 80 %
DWELL_MIN = int(FULL_DWELL_S / 60)
NOT_A_TOP = [None, True, False, "abc", "", float("nan"), float("inf"),
             49.0, 0.0, -5.0, 100.5, 150.0]
ROOT = pathlib.Path(__file__).resolve().parents[1]


# ── 1. The room up to a top ────────────────────────────────────────────────

class TestTheRoom:

    def test_room_to_the_packs_own_top(self):
        """The bug's number: 10 kWh at 75 % had 2.5 kWh of room; at a top
        of 80 % it has 0.5."""
        assert room_to_top_kwh(10.0, 75.0) == pytest.approx(2.5)
        assert room_to_top_kwh(10.0, 75.0, 80.0) == pytest.approx(0.5)

    def test_a_pack_above_its_top_has_no_room(self):
        assert room_to_top_kwh(10.0, 82.0, 80.0) == 0.0

    @pytest.mark.parametrize("bad", NOT_A_TOP)
    def test_a_top_that_is_no_level_is_100(self, bad):
        assert top_pct_or_full(bad) == 100.0
        assert room_to_top_kwh(10.0, 75.0, bad) == pytest.approx(2.5)

    @pytest.mark.parametrize("cap,soc", [
        (None, 50.0), (0.0, 50.0), (-1.0, 50.0), (10.0, None),
        (10.0, "x"), (float("nan"), 50.0), (10.0, float("nan"))])
    def test_no_size_or_no_level_is_no_room_to_read(self, cap, soc):
        assert room_to_top_kwh(cap, soc, 80.0) is None

    def test_a_level_outside_0_100_is_held_there(self):
        assert room_to_top_kwh(10.0, -5.0, 80.0) == pytest.approx(8.0)
        assert room_to_top_kwh(10.0, 120.0) == 0.0


class TestTheFleetTop:

    def test_one_pack(self):
        assert fleet_top_pct([(80.0, 1.0)]) == 80.0

    def test_two_packs_weighted_by_size_as_the_total_level_is(self):
        """10 kWh stopping at 80 % beside 5 kWh at 100 %: 15 kWh, of which
        13 can be filled — 86.7 % of the whole."""
        assert fleet_top_pct([(80.0, 10.0), (100.0, 5.0)]) == pytest.approx(
            (800.0 + 500.0) / 15.0)

    def test_sizes_not_all_known_take_the_highest_top(self):
        """A doubt never counts less room than before."""
        assert fleet_top_pct([(80.0, 10.0), (90.0, 0.0)]) == 90.0
        assert fleet_top_pct([(80.0, None), (70.0, "x")]) == 80.0

    @pytest.mark.parametrize("packs", [
        [], None, [(None, 10.0)], [("x", 10.0)], [(40.0, 10.0)],
        [(80.0, 10.0), (120.0, 5.0)], [("bad",)]])
    def test_nothing_to_read_is_100(self, packs):
        assert fleet_top_pct(packs) == 100.0


# ── 2. The tracker keeps the level a pack has shown ────────────────────────

def _tracker():
    tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
    tr.start("2026-12-31", outdoor_temp_c=2.0)
    t = 0.0
    for _ in range(30):
        t += 60.0
        tr.tick(t, True, Sample(battery_to_home_w=1000.0, soc=40.0,
                                pack_moves_w=1000.0,
                                pack_levels=((40.0, FULL),)))
    t += 60.0
    tr.tick(t, False, Sample(soc=40.0, pack_levels=((40.0, FULL),)))
    return tr, t


def _stop(tr, t, levels=((80.0, FULL),), minutes=DWELL_MIN + 1, moves=0.0):
    """The packs sit at ``levels`` while 2.5 kW goes to the grid."""
    for _ in range(minutes):
        t += 60.0
        tr.tick(t, False, Sample(soc=levels[0][0], export_w=2500.0,
                                 pack_moves_w=moves, pack_levels=levels))
    return t


class TestTheTrackerKeepsTheShownLevel:

    def test_a_level_is_not_shown_until_the_pack_stopped_there(self):
        tr, t = _tracker()
        assert tr.shown_top(0, FULL) is False
        t = _stop(tr, t, minutes=DWELL_MIN)          # 14 minutes: no proof
        assert tr.shown_top(0, FULL) is False
        _stop(tr, t, minutes=1)
        assert tr.own_full_now is True
        assert tr.shown_top(0, FULL) is True

    def test_a_pack_still_taking_sun_shows_nothing(self):
        tr, t = _tracker()
        _stop(tr, t, minutes=60, moves=1500.0)
        assert tr.shown_top(0, FULL) is False

    def test_no_own_level_shows_nothing(self):
        tr, t = _tracker()
        _stop(tr, t, levels=((FULL_SOC, FULL_SOC),), minutes=60)
        assert tr.shown_top(0, FULL_SOC) is False

    def test_a_changed_level_is_not_the_shown_one(self):
        tr, t = _tracker()
        _stop(tr, t)
        assert tr.shown_top(0, full_soc_of(80.0)) is True
        assert tr.shown_top(0, full_soc_of(90.0)) is False
        assert tr.shown_top(1, FULL) is False
        assert tr.shown_top("x", FULL) is False
        assert tr.shown_top(0, None) is False

    def test_a_pack_past_its_level_loses_it(self):
        """Up to 2 points over its end is still stopping; past that, the
        level is not where the pack stops (a grid-only cutoff)."""
        tr, t = _tracker()
        t = _stop(tr, t)
        t += 60.0
        tr.tick(t, False, Sample(soc=FULL + 2 * END_MARGIN, export_w=2500.0,
                                 pack_levels=((FULL + 2 * END_MARGIN, FULL),)))
        assert tr.shown_top(0, FULL) is True
        t += 60.0
        tr.tick(t, False, Sample(soc=83.0, pack_levels=((83.0, FULL),)))
        assert tr.shown_top(0, FULL) is False

    def test_also_past_it_at_night(self):
        tr, t = _tracker()
        t = _stop(tr, t)
        t += 60.0
        tr.tick(t, True, Sample(soc=80.0, pack_levels=((80.0, FULL),)))
        tr.start("2027-01-01", outdoor_temp_c=2.0)      # the next night
        t += 60.0
        tr.tick(t, True, Sample(soc=80.0, pack_levels=((80.0, FULL),)))
        assert tr.phase == "night"
        assert tr.shown_top(0, FULL) is True
        t += 60.0
        tr.tick(t, True, Sample(soc=95.0, pack_levels=((95.0, FULL),)))
        assert tr.shown_top(0, FULL) is False

    def test_a_level_that_drops_out_for_a_cycle_is_no_news(self):
        tr, t = _tracker()
        t = _stop(tr, t)
        t += 60.0
        tr.tick(t, False, Sample(soc=80.0, pack_levels=((80.0, FULL_SOC),)))
        t += 60.0
        tr.tick(t, False, Sample(soc=None, pack_levels=((None, FULL),)))
        assert tr.shown_top(0, FULL) is True

    def test_a_command_in_a_held_sample_counts_too(self):
        """A blip holds the last measured watts, never the last command."""
        tr, t = _tracker()
        t = _stop(tr, t, minutes=5)
        for _ in range(3):
            t += 60.0
            tr.tick(t, False, Sample(soc=80.0, export_w=2500.0,
                                     pack_moves_w=0.0, measured=False,
                                     pack_levels=((80.0, FULL),),
                                     commanded=True))
        t = _stop(tr, t, minutes=DWELL_MIN)
        assert tr.own_full_now is True
        assert tr.shown_top(0, FULL) is False

    def test_past_the_shown_level_while_the_level_reads_nothing(self):
        """The level's entity is away at noon while the sun fills the pack
        to 95 %: the level it showed is still not where it stops."""
        tr, t = _tracker()
        t = _stop(tr, t)
        t += 60.0
        tr.tick(t, False, Sample(soc=95.0, pack_levels=((95.0, FULL_SOC),)))
        assert tr.shown_top(0, FULL) is False

    def test_a_stop_while_sem_forces_the_pack_shows_nothing(self):
        """Force charge ends at the same level: a pack that stops there
        under SEM's own command says nothing about where the sun stops it."""
        tr, t = _tracker()
        for minute in range(DWELL_MIN + 3):
            t += 60.0
            tr.tick(t, False, Sample(soc=80.0, export_w=2500.0,
                                     pack_moves_w=0.0,
                                     pack_levels=((80.0, FULL),),
                                     commanded=minute < 2))
        assert tr.own_full_now is True          # the night's row still counts
        assert tr.shown_top(0, FULL) is False
        # the command ends, the pack stops there on its own: now it shows
        t += 60.0
        tr.tick(t, False, Sample(soc=70.0, pack_levels=((70.0, FULL),)))
        t = _stop(tr, t)
        assert tr.shown_top(0, FULL) is True

    def test_it_is_kept_across_the_next_nights(self):
        tr, t = _tracker()
        t = _stop(tr, t)
        for day in ("2027-01-01", "2027-01-02"):
            t += 60.0
            tr.tick(t, True, Sample(soc=50.0, pack_levels=((50.0, FULL),)))
            tr.start(day, outdoor_temp_c=2.0)
            for night in (True, False):
                t += 60.0
                tr.tick(t, night, Sample(soc=50.0,
                                         pack_levels=((50.0, FULL),)))
        assert len(tr.sealed()) == 2
        assert tr.shown_top(0, FULL) is True

    def test_two_packs_each_keep_their_own(self):
        tr, t = _tracker()
        levels = ((80.0, FULL), (90.0, 88.0))
        t = _stop(tr, t, levels=levels)
        assert tr.shown_top(0, FULL) and tr.shown_top(1, 88.0)
        t += 60.0
        tr.tick(t, False, Sample(soc=90.0,
                                 pack_levels=((80.0, FULL), (95.0, 88.0))))
        assert tr.shown_top(0, FULL) is True
        assert tr.shown_top(1, 88.0) is False

    def test_a_pack_with_no_level_beside_one_with_keeps_nothing(self):
        tr, t = _tracker()
        _stop(tr, t, levels=((80.0, FULL), (99.0, FULL_SOC)))
        assert tr.shown_top(0, FULL) is True
        assert tr.shown_top(1, FULL_SOC) is False
        assert tr.to_dict()["shown_full"] == {"0": FULL}

    def test_one_pack_under_its_level_shows_neither(self):
        tr, t = _tracker()
        _stop(tr, t, levels=((80.0, FULL), (70.0, 88.0)), minutes=60)
        assert not tr.shown_top(0, FULL) and not tr.shown_top(1, 88.0)

    def test_a_restart_keeps_it(self):
        tr, t = _tracker()
        _stop(tr, t)
        saved = json.loads(json.dumps(tr.to_dict()))
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(saved)
        assert back.shown_top(0, FULL) is True

    @pytest.mark.parametrize("stored", [
        None, "x", [78.0], {"0": "x"}, {"0": True}, {"-1": 78.0},
        {"a": 78.0}, {"0": float("nan")}, {"0": 99.0}, {"0": 30.0}])
    def test_a_store_from_before_or_damaged_shows_nothing(self, stored):
        tr, t = _tracker()
        _stop(tr, t)
        saved = tr.to_dict()
        saved["shown_full"] = stored
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(saved)
        assert back.shown_top(0, FULL) is False
        saved.pop("shown_full")
        back.from_dict(saved)
        assert back.shown_top(0, FULL) is False


# ── 3. The coordinator's one value ─────────────────────────────────────────

_KEY = "battery_charge_end_soc_entity"
_LIST_KEY = "battery_charge_end_soc_entities"


def _coord(states, config=None, shown=None):
    h = SimpleNamespace(config={"battery_reserve_soc": 10, **(config or {})})
    for name in ("_per_battery_config", "_charge_end_soc", "_pack_share_kwh"):
        setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
    h.battery_capacity_kwh = 15.0
    h.hass = SimpleNamespace(states=SimpleNamespace(
        get=lambda eid: (SimpleNamespace(state=states[eid])
                         if eid in states else None)))
    tracker = SimpleNamespace(
        shown_top=lambda i, full: (i, full) in (shown or set()))
    return h, tracker


def _packs(*sizes):
    return SimpleNamespace(batteries={
        f"b{i + 1}": SimpleNamespace(capacity_kwh=s, soc_pct=50.0)
        for i, s in enumerate(sizes)})


class TestTheCoordinatorsTop:

    def test_a_shown_level_is_the_top(self):
        h, tr = _coord({"number.end": "80"}, {_KEY: "number.end"},
                       shown={(0, FULL)})
        assert SEMCoordinator._sun_top_pct(h, SimpleNamespace(), tr) == 80.0

    def test_a_level_not_shown_yet_is_100(self):
        """Vacuity twin: the same level, not shown — develop's room."""
        h, tr = _coord({"number.end": "80"}, {_KEY: "number.end"})
        assert SEMCoordinator._sun_top_pct(h, SimpleNamespace(), tr) == 100.0

    @pytest.mark.parametrize("state", [None, "unavailable", "30", "abc"])
    def test_no_level_read_is_100(self, state):
        states = {} if state is None else {"number.end": state}
        h, tr = _coord(states, {_KEY: "number.end"},
                       shown={(0, full_soc_of(30.0)), (0, FULL_SOC)})
        assert SEMCoordinator._sun_top_pct(h, SimpleNamespace(), tr) == 100.0

    def test_no_level_picked_is_100(self):
        h, tr = _coord({}, shown={(0, FULL)})
        assert SEMCoordinator._sun_top_pct(h, SimpleNamespace(), tr) == 100.0

    def test_two_packs_each_by_its_own_level_and_size(self):
        h, tr = _coord({"number.a": "80", "number.b": "90"},
                       {_LIST_KEY: ["number.a", "number.b"]},
                       shown={(0, FULL), (1, 88.0)})
        top = SEMCoordinator._sun_top_pct(h, _packs(10.0, 5.0), tr)
        assert top == pytest.approx((800.0 + 450.0) / 15.0)

    def test_two_packs_one_not_shown_counts_100_for_it(self):
        h, tr = _coord({"number.a": "80", "number.b": "90"},
                       {_LIST_KEY: ["number.a", "number.b"]},
                       shown={(1, 88.0)})
        top = SEMCoordinator._sun_top_pct(h, _packs(10.0, 5.0), tr)
        assert top == pytest.approx((1000.0 + 450.0) / 15.0)

    def test_sizes_the_packs_do_not_give_take_the_highest_top(self):
        """A size SEM only guesses is no weight: the total level is then a
        plain average, and a doubt never counts less room than before."""
        h, tr = _coord({"number.a": "80", "number.b": "90"},
                       {_LIST_KEY: ["number.a", "number.b"]},
                       shown={(0, FULL), (1, 88.0)})
        assert SEMCoordinator._sun_top_pct(h, _packs(10.0, 0.0), tr) == 90.0
        assert SEMCoordinator._sun_top_pct(h, _packs(None, None), tr) == 90.0

    def test_a_tracker_without_the_memory_is_100(self):
        h, _ = _coord({"number.end": "80"}, {_KEY: "number.end"})
        assert SEMCoordinator._sun_top_pct(h, SimpleNamespace(), None) == 100.0
        assert SEMCoordinator._sun_top_pct(
            h, SimpleNamespace(), SimpleNamespace(shown_top=1 / 1)) == 100.0

    def test_a_failure_is_100(self):
        _, tr = _coord({})
        assert SEMCoordinator._sun_top_pct(
            SimpleNamespace(), SimpleNamespace(), tr) == 100.0

    @pytest.mark.parametrize("value,top", [
        (80.0, 80.0), (None, 100.0), ("junk", 100.0), (30.0, 100.0)])
    def test_every_reader_reads_the_cycles_value(self, value, top):
        assert _sun_top_of(SimpleNamespace(_sun_top=value)) == top
        assert _sun_top_of(SimpleNamespace()) == 100.0


class TestOnTheRealCycle:
    """``_record_battery_night`` works the value out after the tracker saw
    the pack stop at its level; a restart keeps it."""

    def _run(self, monkeypatch, end_state, store=None, soc_stop=80.0):
        import time as _time
        clock = {"t": 1_000_000.0}
        monkeypatch.setattr(_time, "time", lambda: clock["t"])
        night = {"on": True}
        h, _ = _night_coordinator(night, config={_KEY: "number.end"},
                                  store=store)
        for name in ("_per_battery_config", "_charge_end_soc",
                     "_night_pack_levels"):
            setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
        states = {} if end_state is None else {"number.end": end_state}
        h.hass = SimpleNamespace(states=SimpleNamespace(
            get=lambda eid: (SimpleNamespace(state=states[eid])
                             if eid in states else None)))

        def cycle(soc, export=0.0):
            clock["t"] += 60.0
            power = SimpleNamespace(
                battery_soc=soc, battery_soc_unavailable=False,
                battery_soc_known=True, battery_power=0.0,
                battery_power_read=True, battery_power_unavailable=False,
                grid_export_power=export, home_consumption_power=500.0,
                battery_charge_power=0.0)
            flows = SimpleNamespace(battery_to_home=0.0, battery_to_ev=0.0,
                                    battery_to_grid=0.0, grid_to_home=0.0)
            asyncio.run(h._record_battery_night(power, flows))

        return h, night, cycle

    def test_the_pack_that_stopped_at_80_gives_a_top_of_80(self, monkeypatch):
        h, night, cycle = self._run(monkeypatch, "80")
        cycle(40.0)
        cycle(40.0)
        assert _sun_top_of(h) == 100.0
        night["on"] = False
        cycle(40.0)
        for _ in range(DWELL_MIN + 2):
            cycle(80.0, export=2500.0)
        assert _sun_top_of(h) == 80.0
        # …across the next night and a restart
        night["on"] = True
        cycle(50.0)
        assert _sun_top_of(h) == 80.0
        store = h._battery_night.to_dict()
        h2, _night2, cycle2 = self._run(monkeypatch, "80", store=store)
        cycle2(50.0)
        assert _sun_top_of(h2) == 80.0

    def test_a_stop_under_sems_force_charge_gives_no_top(self, monkeypatch):
        h, night, cycle = self._run(monkeypatch, "80")
        cycle(40.0)
        night["on"] = False
        cycle(40.0)
        h._last_battery_decisions = {"b1": {"intent": "force_charge"}}
        for _ in range(DWELL_MIN + 2):
            cycle(80.0, export=2500.0)
        assert _sun_top_of(h) == 100.0
        h._last_battery_decisions = {"b1": {"intent": "auto"}}
        cycle(70.0)
        for _ in range(DWELL_MIN + 2):
            cycle(80.0, export=2500.0)
        assert _sun_top_of(h) == 80.0

    def test_the_sun_filling_past_a_shown_level_takes_it_back(self, monkeypatch):
        h, night, cycle = self._run(monkeypatch, "80")
        cycle(40.0)
        night["on"] = False
        cycle(40.0)
        for _ in range(DWELL_MIN + 2):
            cycle(80.0, export=2500.0)
        assert _sun_top_of(h) == 80.0
        cycle(85.0)
        assert _sun_top_of(h) == 100.0

    def test_a_cycle_that_records_nothing_reads_no_old_level(self, monkeypatch):
        from custom_components.solar_energy_management.coordinator.install_modules import (
            Module, Presence,
        )
        h, night, cycle = self._run(monkeypatch, "80")
        cycle(40.0)
        h._sun_top = 80.0
        h.setup_presence = {Module.BATTERY: Presence.ABSENT}
        cycle(40.0)
        assert _sun_top_of(h) == 100.0

    def test_no_level_picked_stays_100(self, monkeypatch):
        h, night, cycle = self._run(monkeypatch, None)
        cycle(40.0)
        night["on"] = False
        cycle(40.0)
        for _ in range(DWELL_MIN + 2):
            cycle(80.0, export=2500.0)
        assert _sun_top_of(h) == 100.0

    def test_a_pack_the_sun_fills_past_its_level_stays_100(self, monkeypatch):
        """A grid-only cutoff at 80 %: the sun takes the pack to 100 %."""
        h, night, cycle = self._run(monkeypatch, "80")
        cycle(40.0)
        night["on"] = False
        cycle(40.0)
        for soc in (60.0, 80.0, 85.0, 95.0, 100.0):
            cycle(soc, export=0.0)
        for _ in range(DWELL_MIN + 2):
            cycle(100.0, export=2500.0)
        assert _sun_top_of(h) == 100.0


# ── 4. Every reader counts the room up to it ───────────────────────────────

def _slot(h=0):
    from datetime import datetime, timedelta
    start = datetime(2027, 1, 2, 1) + timedelta(hours=h)
    return LedgerSlot(start=start, end=start + timedelta(hours=1),
                      price=0.10, home_w=500.0, tariff_cheap=True,
                      level_cheap=False)


class TestThePlanAndTheHoldAgree:
    """10 kWh at 70 %, 2 kWh of sun before the dear hour: room to 100 % is
    3 kWh (the sun fits, the pack is kept); room to its 80 % top is 1 kWh
    (it does not, the pack feeds the house until it has the room)."""

    def _ledger(self, top):
        return build_night_ledger(
            [_slot(0)], soc_kwh=7.0, floor_kwh=1.0, max_discharge_w=5000.0,
            peak_limit_w=0.0, capacity_kwh=10.0, house_sink_enabled=True,
            keep_for_dear=2.0, sun_top_pct=top)

    def test_the_plan_walk_counts_room_to_the_top(self):
        assert self._ledger(80.0)[0].pack_kept is False
        assert self._ledger(80.0)[0].home_batt_kwh == pytest.approx(0.5)

    def test_with_no_top_it_is_develops_walk(self):
        assert self._ledger(100.0)[0].pack_kept is True
        assert self._ledger(None)[0].pack_kept is True

    @pytest.mark.parametrize("top", [80.0, 100.0, 90.0, 70.0])
    def test_the_live_hold_gives_the_same_answer(self, top, monkeypatch):
        from .test_1362_kept_for_the_dear_hour import SAT, _at, _days, _g12w
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(SAT, 2))
        monkeypatch.setattr(SEMCoordinator, "_coming_daylights",
                            lambda self: _days(SAT, (2.0, 2.0, None)))
        fake = SimpleNamespace(
            config={"battery_house_sink_enabled": True,
                    "battery_reserve_soc": 10.0},
            _tariff_provider=_g12w(), battery_capacity_kwh=10.0,
            _sun_top=top)
        fake._peak_hold_pack_soc = lambda power: 70.0
        hold = SEMCoordinator._track_dear_hold(fake, SimpleNamespace())
        plan = self._ledger(top)[0].pack_kept
        assert hold.sun_fits is plan
        assert plan is sun_fits_pack(2.0, room_to_top_kwh(10.0, 70.0, top),
                                     10.0)


class TestTheRefillBudget:

    def test_dawn_room_up_to_the_top(self):
        """A full 80 % pack on the eve of a sunny day, 3 kWh used tonight:
        tomorrow's sun puts back those 3, not the 5 to 100 %."""
        assert dawn_headroom_kwh(10.0, 80.0, 3.0, top_pct=80.0) == pytest.approx(3.0)
        assert dawn_headroom_kwh(10.0, 80.0, 3.0) == pytest.approx(5.0)

    def test_no_level_read_is_the_room_up_to_the_top(self):
        assert dawn_headroom_kwh(10.0, None, 3.0, top_pct=80.0) == pytest.approx(8.0)
        assert dawn_headroom_kwh(10.0, None, 3.0) == pytest.approx(10.0)

    def test_never_below_0(self):
        assert dawn_headroom_kwh(10.0, 85.0, 0.0, top_pct=80.0) == 0.0

    @pytest.mark.parametrize("bad", NOT_A_TOP)
    def test_a_top_that_is_no_level_is_the_old_room(self, bad):
        assert dawn_headroom_kwh(10.0, 80.0, 3.0, top_pct=bad) == pytest.approx(5.0)


class TestTheOtherReaders:

    def test_the_peak_hold_asks_the_sun_to_fill_up_to_the_top(self, monkeypatch):
        """10 kWh from a 20 % floor: 8 kWh to 100 %, 6 kWh to 80 %."""
        monkeypatch.setattr(SEMCoordinator, "_coming_sun_net_kwh",
                            lambda self, next_day_only=False: [6.5])
        monkeypatch.setattr(coord_mod, "_battery_floor_for",
                            lambda coord: (20.0, "reserve"))
        fake = SimpleNamespace(battery_capacity_kwh=10.0)
        assert SEMCoordinator._sun_refills_whole_pack(fake) is False
        fake._sun_top = 80.0
        assert SEMCoordinator._sun_refills_whole_pack(fake) is True

    def test_a_top_under_the_floor_is_the_old_need(self, monkeypatch):
        """Floor 85 %, top 80 %: no room to read, so 1.5 kWh to 100 %."""
        monkeypatch.setattr(SEMCoordinator, "_coming_sun_net_kwh",
                            lambda self, next_day_only=False: [1.2])
        monkeypatch.setattr(coord_mod, "_battery_floor_for",
                            lambda coord: (85.0, "reserve"))
        fake = SimpleNamespace(battery_capacity_kwh=10.0, _sun_top=80.0)
        assert SEMCoordinator._sun_refills_whole_pack(fake) is False
        fake._sun_top = None
        assert SEMCoordinator._sun_refills_whole_pack(fake) is False
        monkeypatch.setattr(SEMCoordinator, "_coming_sun_net_kwh",
                            lambda self, next_day_only=False: [1.6])
        fake._sun_top = 80.0
        assert SEMCoordinator._sun_refills_whole_pack(fake) is True

    def test_the_morning_window_asks_back_up_to_the_top(self, monkeypatch):
        monkeypatch.setattr(coord_mod, "available_forecast",
                            lambda coord: SimpleNamespace(
                                forecast_remaining_today_kwh=3.5))
        fake = SimpleNamespace(battery_capacity_kwh=10.0, config={
            "battery_morning_drain_floor_soc": 50.0})
        assert SEMCoordinator._forecast_refills_pack(fake) is False
        fake._sun_top = 80.0
        assert SEMCoordinator._forecast_refills_pack(fake) is True
        fake._sun_top = 50.0            # at the floor: as before
        assert SEMCoordinator._forecast_refills_pack(fake) is False

    def test_the_cards_full_time_counts_up_to_the_top(self):
        assert _kwh_until_full(70.0, 10.0, 80.0) == pytest.approx(1.0)
        assert _kwh_until_full(70.0, 10.0, 100.0) == pytest.approx(3.0)
        assert _kwh_until_full(80.0, 10.0, 80.0) is None
        assert _kwh_until_full(99.0, 10.0, 100.0) is None
        assert _kwh_until_full(98.0, 10.0, None) == pytest.approx(0.2)
        assert _kwh_until_full(None, 10.0, 80.0) is None
        assert _kwh_until_full("x", 10.0, 80.0) is None
        assert _kwh_until_full(70.0, 0.0, 80.0) is None

    def test_the_cars_share_of_the_packs_charge(self):
        """10 kWh at 75 %, 5 kWh of sun left, 2 kW into the pack: it needs
        2.5 kWh to 100 % (half the charge may go to the car), 0.5 to 80 %
        (nine tenths)."""
        assert battery_redirect_w(2000.0, 75.0, 10.0, 5.0) == pytest.approx(1000.0)
        assert battery_redirect_w(2000.0, 75.0, 10.0, 5.0,
                                  top_pct=80.0) == pytest.approx(1800.0)

    def test_a_pack_still_charging_at_its_top_keeps_its_charge(self):
        """At 81 % and still taking 2 kW, the 80 % top is in doubt: the
        need counts to 100 % again (1.9 kWh), so the car does not take the
        charge that would show the pack going past its level."""
        assert battery_redirect_w(2000.0, 81.0, 10.0, 5.0,
                                  top_pct=80.0) == pytest.approx(
            battery_redirect_w(2000.0, 81.0, 10.0, 5.0))
        assert battery_redirect_w(2000.0, 81.0, 10.0, 5.0,
                                  top_pct=80.0) == pytest.approx(1240.0)
        # no forecast: the 80 % rule as before
        assert battery_redirect_w(2000.0, 75.0, 10.0, 0.0, top_pct=70.0) == 0
        assert battery_redirect_w(2000.0, 85.0, 10.0, 0.0,
                                  top_pct=70.0) == 2000.0

    def test_the_budget_paths_carry_the_top(self):
        from custom_components.solar_energy_management.coordinator.build_view import (
            build_charger_view,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            FleetCycleState,
        )
        from custom_components.solar_energy_management.coordinator.flow_calculator import (
            EVBudgetStrategy, FlowCalculator,
        )
        calc = FlowCalculator.__new__(FlowCalculator)
        low = calc.calculate_canonical_ev_budget(
            _budget_power(), strategy=EVBudgetStrategy.SOLAR_ONLY,
            battery_soc=75.0, battery_capacity_kwh=10.0,
            forecast_remaining_kwh=5.0, battery_top_pct=80.0)
        old = calc.calculate_canonical_ev_budget(
            _budget_power(), strategy=EVBudgetStrategy.SOLAR_ONLY,
            battery_soc=75.0, battery_capacity_kwh=10.0,
            forecast_remaining_kwh=5.0)
        assert low.battery_redirect == pytest.approx(1800.0)
        assert old.battery_redirect == pytest.approx(1000.0)
        state = FleetCycleState(power=_budget_power(), config={},
                                battery_sun_top_pct=80.0)
        assert _fleet_of(build_charger_view, state).battery_sun_top_pct == 80.0
        state = FleetCycleState(power=_budget_power(), config={})
        assert _fleet_of(build_charger_view, state).battery_sun_top_pct == 100.0


def _budget_power():
    from custom_components.solar_energy_management.coordinator.types import (
        PowerReadings,
    )
    p = PowerReadings()
    p.solar_power = 3000.0
    p.home_consumption_power = 500.0
    p.battery_power = 2000.0
    p.battery_charge_power = 2000.0
    p.grid_export_power = 500.0
    return p


def _fleet_of(build_charger_view, state):
    return build_charger_view(state, charger_id="c1", charger_cfg={},
                              mode="solar_only", daily_ev_kwh=0.0).fleet


# ── 5. The guard: no reader of the room for the sun is left out ────────────

def _calls(path, func):
    tree = ast.parse((ROOT / path).read_text())
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call) and (
        getattr(n.func, "id", None) == func
        or getattr(n.func, "attr", None) == func)]


def _kwargs(call):
    return {k.arg for k in call.keywords}


class TestNoReaderLeftOut:

    def test_every_plan_walk_with_the_dear_hold_reads_the_top(self):
        calls = _calls("coordinator/energy_plan_assembly.py",
                       "build_night_ledger")
        assert len(calls) == 2
        for call in calls:
            assert "keep_for_dear" in _kwargs(call)
            assert "sun_top_pct" in _kwargs(call)

    def test_the_refill_budget_reads_the_top(self):
        calls = _calls("coordinator/analytics_cycle.py", "dawn_headroom_kwh")
        assert calls and all("top_pct" in _kwargs(c) for c in calls)

    def test_the_cars_budget_reads_the_top(self):
        calls = _calls("coordinator/charger_cycle.py",
                       "calculate_canonical_ev_budget")
        assert calls and all("battery_top_pct" in _kwargs(c) for c in calls)
        calls = _calls("coordinator/decide.py", "_redirect")
        assert calls and all("top_pct" in _kwargs(c) for c in calls)
        calls = [c for c in _calls("coordinator/flow_calculator.py",
                                   "_calculate_battery_redirect")]
        assert len(calls) == 3
        assert all("top_pct" in _kwargs(c) for c in calls)

    def test_the_walk_never_counts_room_to_the_capacity_again(self):
        """The bug's own line: ``sun_fits_pack(_sun, _cap - soc, _cap)``."""
        for call in _calls("coordinator/energy_planner.py", "sun_fits_pack"):
            room = ast.unparse(call.args[1])
            assert room != "_cap - soc", room

    def test_the_cycle_state_carries_the_top(self):
        calls = _calls("coordinator/coordinator.py", "FleetCycleState")
        assert calls and all("battery_sun_top_pct" in _kwargs(c) for c in calls)
