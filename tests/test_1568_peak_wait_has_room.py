"""#1568 — a pause for the peak limit is waited out only while the slot has room.

When the house plus the car go over the peak limit, the car is asked to
pause and the stability layer holds it at its minimum for the user's disable
delay (180 s) first. A house load that switches on and off ended each wait
before the stop and started the next one from zero, so the car kept charging
while the 15-minute average climbed (one home, 28.12.2026: twelve waits in
two hours, one stop, the limit held by 55 W).

The pause already comes from the slot's own budget. So does the wait now: it
is kept only while that budget still has room for the car's minimum. With no
room left the pause is a lasting one, and the car stops after the short
grace (45 s).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.charge_stability import (
    DEFAULT_DEEP_DEFICIT_GRACE_S, ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision, ChargerEnergy, ChargerIntent, ChargerPower, ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decide import (
    clamp_to_peak_slot,
)
from custom_components.solar_energy_management.coordinator.peak_guard import (
    PEAK_ROOM_MIN_S, PEAK_ROOM_SLOT_END_S, SLOT_S, PeakSlotTracker,
    pause_cannot_wait, room_for_minimum_s,
    slot_allowed_import_w,
)

# 6 A on 3 × 230 V, nameplate (no learned table): 4140 W.
MIN_W = 6 * 3 * 230.0
ENABLE_S, DISABLE_S = 60.0, 180.0
MODES = [("solar_only", False), ("always_max", False), ("min_plus_solar", True)]


class _Adapter:
    def __init__(self, last_intent=ChargerIntent.CHARGE_AT_AMPS):
        self.last_intent = last_intent
        self.min_current_a = 6
        self.max_current_a = 16

    def actual_charging(self, power):
        return power.power_w > 500.0


def _cfg():
    return {"ev_min_current": 6, "ev_phases": 3, "ev_voltage": 230,
            "ev_max_current": 16}


def _view(mode="always_max", *, car_w=MIN_W, night=False, allowed_w=None,
          remaining_s=None, grid_import_w=0.0, aim_w="above"):
    # "above": the slot so far runs above its target (the allowance is below it)
    if aim_w == "above":
        aim_w = None if allowed_w is None else allowed_w + 1000.0
    return ChargerView(
        power=ChargerPower(charger_id="wb", power_w=car_w, connected=True,
                           charging=car_w > 500),
        energy=ChargerEnergy(charger_id="wb"),
        mode=mode,
        config=_cfg(),
        fleet=FleetContext(
            is_night=night, solar_w=0.0 if night else 3000.0, min_solar_w=200.0,
            battery_soc=90.0, buffer_soc=70.0, grid_import_w=grid_import_w,
            peak_slot_allowed_w=allowed_w, peak_slot_remaining_s=remaining_s,
            peak_slot_aim_w=aim_w),
    )


def _ask(amps=16, mode="always_max"):
    return ChargerDecision(
        charger_id="wb", mode=mode, intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=amps, budget_w=amps * 690.0, reason=f"{mode} {amps}A")


def _clamped(*, house_w, allowed_w, remaining_s, car_w=MIN_W, mode="always_max",
             aim_w="above"):
    view = _view(mode, car_w=car_w, allowed_w=allowed_w, remaining_s=remaining_s,
                 grid_import_w=house_w + car_w, aim_w=aim_w)
    return clamp_to_peak_slot(_ask(16, mode), view)


# ── the room ─────────────────────────────────────────────────────────────

@pytest.mark.unit
class TestTheRoom:
    def test_it_is_the_cars_energy_left_over_its_minimum(self):
        # 2070 W average for 600 s is 1242 kWs; 4140 W uses that in 300 s
        assert room_for_minimum_s(2070.0, MIN_W, 600.0) == pytest.approx(300.0)

    def test_no_room_is_zero_not_less(self):
        assert room_for_minimum_s(0.0, MIN_W, 600.0) == 0.0
        assert room_for_minimum_s(-500.0, MIN_W, 600.0) == 0.0
        assert room_for_minimum_s(2000.0, MIN_W, 0.0) == 0.0

    @pytest.mark.parametrize("remaining", [None, float("nan"), float("inf")])
    def test_a_slot_whose_end_is_not_known_says_nothing(self, remaining):
        assert room_for_minimum_s(2000.0, MIN_W, remaining) is None

    def test_a_car_without_a_minimum_says_nothing(self):
        assert room_for_minimum_s(2000.0, 0.0, 600.0) is None


# ── the pause says whether it can be waited out ──────────────────────────

@pytest.mark.unit
class TestThePauseSaysWhetherItCanBeWaitedOut:
    def test_with_room_the_pause_is_a_dip(self):
        # house 1500 W, 5000 W allowed: 3500 W for the car, its minimum is
        # 4140 W. Ten minutes left: room for 507 s at the minimum.
        out = _clamped(house_w=1500.0, allowed_w=5000.0, remaining_s=600.0)
        assert out.intent is ChargerIntent.IDLE and out.peak_paused is True
        assert out.bridgeable is True
        assert "no wait" not in out.reason

    def test_a_house_that_is_over_the_limit_by_itself_leaves_no_room(self):
        out = _clamped(house_w=5200.0, allowed_w=5000.0, remaining_s=600.0)
        assert out.intent is ChargerIntent.IDLE and out.peak_paused is True
        assert out.bridgeable is False
        assert "room for 0s — no wait" in out.reason
        assert out.reason_code == RC.CHARGER_PEAK_PAUSE

    def test_the_edge_is_the_time_a_stop_needs_to_land(self):
        # the short grace, the reconciler's four idle cycles, half a cycle
        assert PEAK_ROOM_MIN_S == DEFAULT_DEEP_DEFICIT_GRACE_S + 40.0 + 5.0
        # 600 s left: room in seconds = car watts × 600 / 4140
        just_room = PEAK_ROOM_MIN_S * MIN_W / 600.0 + 1.0
        assert _clamped(house_w=5000.0 - just_room, allowed_w=5000.0,
                        remaining_s=600.0).bridgeable is True
        assert _clamped(house_w=5000.0 - just_room + 2.0, allowed_w=5000.0,
                        remaining_s=600.0).bridgeable is False

    def test_a_slot_whose_end_is_not_known_is_waited_out_as_before(self):
        out = _clamped(house_w=5200.0, allowed_w=5000.0, remaining_s=None)
        assert out.peak_paused is True and out.bridgeable is True

    def test_a_slot_that_runs_under_its_target_is_waited_out(self):
        """The house's power of this moment is no verdict on 15 minutes: a
        load that is on for a minute reads as no room while the slot as a
        whole has plenty."""
        for aim_w in (5000.0, 4000.0, None):      # at, under, not known
            out = _clamped(house_w=5200.0, allowed_w=5000.0, remaining_s=600.0,
                           aim_w=aim_w)
            assert out.peak_paused is True and out.bridgeable is True, aim_w
            assert "no wait" not in out.reason

    def test_in_a_slots_last_two_minutes_the_pause_is_waited_out(self):
        """A stop needs about 85 s to land; the next slot has its own room."""
        assert PEAK_ROOM_SLOT_END_S == 120.0
        late = _clamped(house_w=5200.0, allowed_w=5000.0, remaining_s=120.0)
        assert late.peak_paused is True and late.bridgeable is True
        before = _clamped(house_w=5200.0, allowed_w=5000.0, remaining_s=121.0)
        assert before.bridgeable is False

    def test_the_room_counts_the_minimum_not_the_restart_margin(self):
        """A car that does not draw needs its minimum plus the hysteresis to
        START; the room is still what its minimum would use."""
        # 700 W for the car, 600 s left: 101 s of room at 4140 W (with the
        # 200 W hysteresis in it, it would read 97 s — both above the line;
        # at 640 W: 92.8 s against 88.5 s, on two sides of it)
        out = _clamped(house_w=5000.0 - 640.0, allowed_w=5000.0,
                       remaining_s=600.0, car_w=0.0)
        assert out.peak_paused is True and out.bridgeable is True

    def test_a_car_with_room_for_its_minimum_is_not_paused_at_all(self):
        out = _clamped(house_w=500.0, allowed_w=5000.0, remaining_s=30.0)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS
        assert out.peak_paused is False and out.bridgeable is True


# ── the stability layer ──────────────────────────────────────────────────

def _run(st, decision_fn, view_fn, adapter, t0, t1, step=10.0):
    out, t = None, t0
    while t <= t1:
        out = st.filter(decision_fn(), view_fn(), adapter,
                        enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                        min_change_interval_s=0.0, now_ts=t)
        t += step
    return out


def _paused(mode, *, room):
    return ChargerDecision(
        charger_id="wb", mode=mode, intent=ChargerIntent.IDLE,
        commanded_amps=0, bridgeable=room, peak_paused=True,
        capped_by_limit=True, reason_code=RC.CHARGER_PEAK_PAUSE,
        reason=f"{mode} [peak slot guard: pausing]")


def _session(st, mode, night):
    """A session SEM is running at 6 A."""
    adapter = _Adapter()
    _run(st, lambda: _ask(6, mode), lambda: _view(mode, night=night),
         adapter, 0.0, 30.0)
    return adapter


@pytest.mark.unit
@pytest.mark.parametrize("mode,night", MODES)
class TestTheStop:
    def test_without_room_the_car_stops_after_the_short_grace(self, mode, night):
        st = ChargeStability()
        adapter = _session(st, mode, night)
        held = _run(st, lambda: _paused(mode, room=False),
                    lambda: _view(mode, night=night), adapter,
                    40.0, 40.0 + DEFAULT_DEEP_DEFICIT_GRACE_S - 10.0)
        assert held.intent is ChargerIntent.CHARGE_AT_AMPS, held.reason
        assert held.commanded_amps == 6
        stop = _run(st, lambda: _paused(mode, room=False),
                    lambda: _view(mode, night=night), adapter,
                    40.0 + DEFAULT_DEEP_DEFICIT_GRACE_S,
                    40.0 + DEFAULT_DEEP_DEFICIT_GRACE_S + 30.0)
        assert stop.intent is ChargerIntent.IDLE, stop.reason
        # the limit's own words, not "the power will not come back soon"
        assert stop.reason_code == RC.CHARGER_PEAK_PAUSE
        assert stop.peak_paused is True

    def test_with_room_the_car_still_waits_the_users_delay(self, mode, night):
        st = ChargeStability()
        adapter = _session(st, mode, night)
        held = _run(st, lambda: _paused(mode, room=True),
                    lambda: _view(mode, night=night), adapter,
                    40.0, 40.0 + DISABLE_S - 20.0)
        assert held.intent is ChargerIntent.CHARGE_AT_AMPS, held.reason

    def test_the_wait_is_told_as_the_limit_not_as_the_sun(self, mode, night):
        st = ChargeStability()
        adapter = _session(st, mode, night)
        held = _run(st, lambda: _paused(mode, room=True),
                    lambda: _view(mode, night=night), adapter, 40.0, 80.0)
        assert held.intent is ChargerIntent.CHARGE_AT_AMPS
        assert held.reason_code == RC.CHARGER_PEAK_SLOW

    def test_room_that_comes_back_ends_the_short_grace(self, mode, night):
        """Two cycles without room, then room again: the car is not stopped
        30 s later for the two cycles before."""
        st = ChargeStability()
        adapter = _session(st, mode, night)
        _run(st, lambda: _paused(mode, room=False),
             lambda: _view(mode, night=night), adapter, 40.0, 60.0)
        held = _run(st, lambda: _paused(mode, room=True),
                    lambda: _view(mode, night=night), adapter, 70.0, 130.0)
        assert held.intent is ChargerIntent.CHARGE_AT_AMPS, held.reason


@pytest.mark.unit
def test_a_dip_of_the_sun_is_still_told_as_the_sun():
    st = ChargeStability()
    adapter = _session(st, "solar_only", False)
    dip = ChargerDecision(
        charger_id="wb", mode="solar_only", intent=ChargerIntent.IDLE,
        commanded_amps=0, bridgeable=True, reason="solar_only: no surplus")
    held = _run(st, lambda: dip, lambda: _view("solar_only"), adapter, 40.0, 80.0)
    assert held.intent is ChargerIntent.CHARGE_AT_AMPS
    assert held.reason_code == RC.CHARGER_DIP_HOLD


# ── the reported pattern, on the real slot tracker ───────────────────────

LIMIT_KW = 6.0
START = datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc)


def _house_w(t: float) -> float:
    """A load that switches on for 150 s and off for 60 s, on a 1 kW house:
    each "on" asks for a pause, each "off" ends the wait before 180 s."""
    return 1000.0 + (2800.0 if (t % 210.0) < 150.0 else 0.0)


def _two_hours(*, tell_the_room: bool):
    """The house, one car on always_max, the slot tracker, the clamp and the
    stability layer, 10 s a step. Returns each slot's average import (kW) and
    how often the car was stopped."""
    st, adapter = ChargeStability(), _Adapter(last_intent=ChargerIntent.IDLE)
    tracker = PeakSlotTracker()
    amps, slots, stops = 0, {}, 0
    for step in range(0, 7200, 10):
        now = START + timedelta(seconds=step)
        car_w = amps * 3 * 230.0
        import_w = _house_w(step) + car_w
        tracker.update(now, import_w)
        slots.setdefault(step // int(SLOT_S), []).append(import_w)
        view = _view(
            "always_max", car_w=car_w, grid_import_w=import_w,
            allowed_w=slot_allowed_import_w(
                LIMIT_KW, tracker.imported_kwh, tracker.elapsed_s),
            remaining_s=(SLOT_S - tracker.elapsed_s) if tell_the_room else None,
            aim_w=LIMIT_KW * 1000.0 if tell_the_room else None)
        out = st.filter(clamp_to_peak_slot(_ask(16), view), view, adapter,
                        enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                        now_ts=float(step))
        charge = out.intent in (ChargerIntent.CHARGE_AT_AMPS,
                                ChargerIntent.CHARGE_MAX)
        if amps and not charge:
            stops += 1
        amps = int(out.commanded_amps) if charge else 0
        adapter.last_intent = out.intent
    return [sum(v) / len(v) / 1000.0 for v in slots.values()], stops


@pytest.mark.unit
class TestALoadThatSwitchesOnAndOff:
    def test_before_the_wait_started_again_and_the_slot_went_over(self):
        averages, _stops = _two_hours(tell_the_room=False)
        assert max(averages) > LIMIT_KW * 1.02, averages

    def test_now_the_car_pauses_when_the_room_is_used_up(self):
        averages, stops = _two_hours(tell_the_room=True)
        # every slot lands on the limit: a sudden jump may cost the short
        # grace at the car's minimum, 45 s × 4.14 kW = 0.2 kW on the average
        assert max(averages) <= LIMIT_KW + 0.21, averages
        before, _ = _two_hours(tell_the_room=False)
        assert max(averages) < max(before)
        # and the car is not switched for every swing of the load
        assert 1 <= stops <= 16, stops
        assert sum(averages) / len(averages) > 4.0     # it still charges


# ── the coordinator says how long the slot still runs ────────────────────

from types import SimpleNamespace  # noqa: E402

from custom_components.solar_energy_management.coordinator import (  # noqa: E402
    coordinator as coordinator_module,
)
from custom_components.solar_energy_management.features import (  # noqa: E402
    load_management as lm_module,
)

from .test_1559_steady_peak_charge import START as SLOT_START, _coord, _lm  # noqa: E402


def _allowance(coord, monkeypatch, at, import_w=0.0, blind=False):
    monkeypatch.setattr(lm_module.dt_util, "now", lambda *a, **k: at)
    coordinator_module.SEMCoordinator._compute_peak_slot_allowance(
        coord, SimpleNamespace(grid_import_power=import_w,
                               grid_power_unavailable=blind))


@pytest.mark.unit
class TestTheCoordinatorSaysHowLongTheSlotRuns:
    def test_it_counts_down_and_starts_again_with_the_slot(self, monkeypatch):
        coord = _coord(_lm(enabled=True))
        _allowance(coord, monkeypatch, SLOT_START)
        assert coord._peak_slot_remaining_s == pytest.approx(SLOT_S)
        _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=300))
        assert coord._peak_slot_remaining_s == pytest.approx(600.0)
        _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=890))
        assert coord._peak_slot_remaining_s == pytest.approx(10.0)
        _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=910))
        assert coord._peak_slot_remaining_s == pytest.approx(890.0)

    def test_the_two_numbers_are_the_slots_energy_left(self, monkeypatch):
        """allowance × remaining is what the slot may still import."""
        coord = _coord(_lm(enabled=False))            # no shed line in the way
        for second in range(0, 460, 10):              # 4 kW for half the slot
            _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=second),
                       import_w=4000.0)
        assert coord._peak_slot_remaining_s == pytest.approx(450.0)
        left_kws = coord._peak_slot_allowed_w * coord._peak_slot_remaining_s / 1000.0
        assert left_kws == pytest.approx(
            coord._load_manager._target_peak_limit * 900.0 - 4.0 * 450.0, rel=0.01)

    def test_the_target_is_what_the_slot_is_to_land_on(self, monkeypatch):
        """With no shed line it is the limit; while the load manager sheds
        it is the shed line. An allowance below it says: above the target."""
        coord = _coord(_lm(enabled=False))
        _allowance(coord, monkeypatch, SLOT_START, import_w=1000.0)
        limit_w = coord._load_manager._target_peak_limit * 1000.0
        assert coord._peak_slot_aim_w == pytest.approx(limit_w)

        shedding = _coord(_lm(enabled=True))
        _allowance(shedding, monkeypatch, SLOT_START, import_w=1000.0)
        shed_w = coordinator_module.SEMCoordinator._shed_ceiling_w(
            shedding, shedding._load_manager._target_peak_limit)
        assert shed_w is not None and shed_w < limit_w
        assert shedding._peak_slot_aim_w == pytest.approx(shed_w)

    def test_a_slot_on_its_target_reads_as_on_target(self, monkeypatch):
        """Imports at exactly the limit: the allowance equals the target,
        not less, so no pause reads as "cannot wait"."""
        coord = _coord(_lm(enabled=False))
        limit_w = coord._load_manager._target_peak_limit * 1000.0
        for second in range(0, 460, 10):
            _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=second),
                       import_w=limit_w)
        assert coord._peak_slot_allowed_w == pytest.approx(coord._peak_slot_aim_w, rel=0.01)
        for second in range(460, 600, 10):               # now above it
            _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=second),
                       import_w=limit_w + 3000.0)
        assert coord._peak_slot_allowed_w < coord._peak_slot_aim_w

    def test_no_limit_says_nothing(self, monkeypatch):
        coord = _coord(_lm(enabled=True))
        coord._load_manager._peak_unlimited = True
        _allowance(coord, monkeypatch, SLOT_START)
        assert coord._peak_slot_allowed_w is None
        assert coord._peak_slot_remaining_s is None

    def test_a_guard_that_failed_says_nothing(self, monkeypatch):
        coord = _coord(_lm(enabled=True))
        _allowance(coord, monkeypatch, SLOT_START)
        assert coord._peak_slot_remaining_s is not None
        coord._peak_slot_tracker = SimpleNamespace()     # a broken tracker
        _allowance(coord, monkeypatch, SLOT_START + timedelta(seconds=10))
        assert coord._peak_slot_allowed_w is None
        assert coord._peak_slot_remaining_s is None


# ── review round 1: the hand-off, and the stop cycle itself ──────────────

from dataclasses import replace  # noqa: E402

from custom_components.solar_energy_management.coordinator.build_view import (  # noqa: E402
    build_charger_view,
)

from .test_1523_cov_coord_cycle_faults import assert_cycle_ran, make_rig  # noqa: E402


@pytest.mark.unit
@pytest.mark.parametrize("mode,night", MODES)
def test_the_stop_cycle_itself_speaks_of_the_limit(mode, night):
    """The cycle that stops the car, not a later one."""
    st = ChargeStability()
    adapter = _session(st, mode, night)
    seen, t = [], 40.0
    while t <= 40.0 + DEFAULT_DEEP_DEFICIT_GRACE_S + 30.0:
        out = st.filter(_paused(mode, room=False), _view(mode, night=night),
                        adapter, enable_delay_s=ENABLE_S,
                        disable_delay_s=DISABLE_S, min_change_interval_s=0.0,
                        now_ts=t)
        seen.append(out)
        t += 10.0
    first_stop = next(o for o in seen if o.intent is ChargerIntent.IDLE)
    assert first_stop.reason_code == RC.CHARGER_PEAK_PAUSE, first_stop.reason
    assert "structural idle" not in first_stop.reason
    before = seen[seen.index(first_stop) - 1]
    assert before.intent is ChargerIntent.CHARGE_AT_AMPS


@pytest.mark.unit
def test_exactly_the_edge_still_counts_as_room():
    # room of exactly 90 s: ev_allow × 600 / 4140 == 90  →  ev_allow = 621 W
    out = _clamped(house_w=5000.0 - 621.0, allowed_w=5000.0, remaining_s=600.0)
    assert room_for_minimum_s(621.0, MIN_W, 600.0) == pytest.approx(PEAK_ROOM_MIN_S)
    assert out.peak_paused is True and out.bridgeable is True


@pytest.mark.asyncio
async def test_the_cycle_hands_the_pair_to_every_charger(monkeypatch):
    """Coordinator → fleet state → each charger's view."""
    rig = make_rig()
    pair = {"allowed": 5000.0, "remaining": 321.0, "aim": 6000.0}

    def _allowance(power):
        rig.coord._peak_slot_allowed_w = pair["allowed"]
        rig.coord._peak_slot_remaining_s = pair["remaining"]
        rig.coord._peak_slot_aim_w = pair["aim"]

    monkeypatch.setattr(rig.coord, "_compute_peak_slot_allowance", _allowance)
    assert_cycle_ran(await rig.tick())
    fleet_state = rig.coord._cycle_fleet_state
    assert fleet_state.peak_slot_allowed_w == 5000.0
    assert fleet_state.peak_slot_remaining_s == 321.0
    assert fleet_state.peak_slot_aim_w == 6000.0

    view = build_charger_view(
        fleet_state, charger_id="wb", charger_cfg=_cfg(), mode="always_max",
        daily_ev_kwh=0.0)
    assert view.fleet.peak_slot_allowed_w == 5000.0
    assert view.fleet.peak_slot_remaining_s == 321.0
    assert view.fleet.peak_slot_aim_w == 6000.0
    # and a view without the pair says nothing
    bare = build_charger_view(
        replace(fleet_state, peak_slot_remaining_s=None), charger_id="wb",
        charger_cfg=_cfg(), mode="always_max", daily_ev_kwh=0.0)
    assert bare.fleet.peak_slot_remaining_s is None
    # a view built without the numbers says nothing: every pause is waited out
    assert FleetContext().peak_slot_remaining_s is None
    assert FleetContext().peak_slot_aim_w is None

    # no allowance, no remaining time: a stale number must not ride along
    pair["allowed"] = None
    assert_cycle_ran(await rig.tick())
    assert rig.coord._cycle_fleet_state.peak_slot_allowed_w is None
    assert rig.coord._cycle_fleet_state.peak_slot_remaining_s is None
    assert rig.coord._cycle_fleet_state.peak_slot_aim_w is None


@pytest.mark.unit
@pytest.mark.parametrize("room_s,remaining_s,allowed_w,aim_w,cannot", [
    (0.0, 600.0, 4000.0, 5000.0, True),       # no room, above target, time left
    (89.9, 600.0, 4000.0, 5000.0, True),
    (90.0, 600.0, 4000.0, 5000.0, False),     # the line itself is room
    (0.0, 120.0, 4000.0, 5000.0, False),      # the slot ends first
    (0.0, 600.0, 5000.0, 5000.0, False),      # on target
    (0.0, 600.0, 15000.0, 5000.0, False),     # a cold slot
    (None, 600.0, 4000.0, 5000.0, False),
    (0.0, None, 4000.0, 5000.0, False),
    (0.0, 600.0, None, 5000.0, False),
    (0.0, 600.0, 4000.0, None, False),
])
def test_when_a_pause_cannot_be_waited_out(room_s, remaining_s, allowed_w, aim_w, cannot):
    assert pause_cannot_wait(room_s, remaining_s, allowed_w, aim_w) is cannot


@pytest.mark.unit
def test_a_limits_pause_holds_the_minimum_from_its_first_cycle():
    """A cloud is eased into, 2 A a cycle. A limit is not: every amp above
    the minimum is billed against a slot with no room for six."""
    st, adapter = ChargeStability(), _Adapter()
    t = 0.0
    for _ in range(8):                       # a sun session at 16 A
        st.filter(_ask(16, "solar_only"), _view("solar_only", car_w=16 * 690.0),
                  adapter, enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                  min_change_interval_s=0.0, now_ts=t)
        t += 10.0
    holds = []
    for _ in range(4):
        out = st.filter(_paused("solar_only", room=True),
                        _view("solar_only", car_w=16 * 690.0), adapter,
                        enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                        min_change_interval_s=0.0, now_ts=t)
        t += 10.0
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
        holds.append(out.commanded_amps)
    # the first two cycles the smoothed offer still reads 16 A
    assert holds == [6, 6, 6, 6], holds


@pytest.mark.unit
def test_the_hold_before_a_limits_stop_does_not_ramp():
    """The second place: a session the filter holds through a limit's pause
    (the smoothed offer already reads the pause) stays at the minimum. A
    cloud's hold eases down 2 A a cycle; told apart by ``capped_by_limit``."""
    def held(pause, *, in_a_peak_wait=False):
        st, adapter = ChargeStability(), _Adapter()
        t = 0.0
        for _ in range(8):
            st.filter(_ask(16, "solar_only"), _view("solar_only", car_w=16 * 690.0),
                      adapter, enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                      min_change_interval_s=0.0, now_ts=t)
            t += 10.0
        # the smoothed offer reads "no charge" from here: the hold's own branch
        st._amps_history["wb"] = [0, 0, 0, 0, 0]
        if in_a_peak_wait:
            st._peak_wait.add("wb")
        out = st.filter(pause, _view("solar_only", car_w=16 * 690.0), adapter,
                        enable_delay_s=ENABLE_S, disable_delay_s=DISABLE_S,
                        min_change_interval_s=0.0, now_ts=t)
        assert "holding" in out.reason and "before stop" in out.reason, out.reason
        return out.commanded_amps

    assert held(_paused("solar_only", room=True)) == 6
    cloud = ChargerDecision(
        charger_id="wb", mode="solar_only", intent=ChargerIntent.IDLE,
        commanded_amps=0, bridgeable=True, reason="solar_only: a cloud")
    assert held(cloud) == 14
    # a charge decision the limit did not cap, while a peak wait still holds
    # (the smoothed offer has not caught up): eased, not dropped
    assert held(_ask(16, "solar_only"), in_a_peak_wait=True) == 14
