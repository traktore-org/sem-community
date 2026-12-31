"""#1580 — the car's own current step is not another load.

The report (#1578's diagnostics, 2.4.0-beta.23, ABB Terra on one phase,
peak limit 3.4 kW, load management on, 30.12 22:55–23:35): the slot guard
raised the car ("1898W headroom → 8A"), ten seconds later the stability
layer took it back ("limit clamp → 6A"), and after the 30 s debounce the
guard raised it again — about 40 writes in 40 minutes, one Modbus write
timed out.

Why: the guard credits the car back from the grid meter with the
charger's own reading. SEM puts a median of three on that reading (against
0 W blips), and the charger's integration polls on its own clock; the
grid meter is neither. So on the cycle after a raise the meter carries the
new 8 A and the reading the old 6 A: the car's own +460 W looked like the
house, the headroom fell by exactly that, and a limit lowers at once
(#905).

The simulation below runs SEM's real median (``_smooth_ev_power``), the
real watch, the real slot guard and the real stability layer, with a car
that follows its setpoint at once and a meter that reads at once.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.build_view import (
    build_charger_view,
)
from custom_components.solar_energy_management.coordinator.charge_stability import (
    ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerEnergy,
    ChargerIntent,
    ChargerPower,
    ChargerView,
    FleetContext,
    FleetCycleState,
)
from custom_components.solar_energy_management.coordinator.decide import (
    clamp_to_peak_slot,
)
from custom_components.solar_energy_management.coordinator.own_step import (
    OWN_STEP_MAX_S,
    OwnStepWatch,
    house_shift_w,
    house_without_own_step_w,
    own_step_by_charger,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)

from .ast_contracts import _tree_of, call_kwargs, calls, reads_flag

CID = "ev_charger"
VOLT = 230.0
HOUSE_W = 1300.0
ALLOWED_W = 3200.0     # 3.4 kW less the 0.2 kW hysteresis: the shed line
CYCLE_S = 10.0
CFG = {"ev_min_current": 6, "ev_max_current": 13, "ev_phases": 1,
       "ev_voltage": int(VOLT), "peak_hysteresis": 0.2}


class _Adapter:
    last_intent = ChargerIntent.CHARGE_AT_AMPS
    min_current_a = 6
    max_current_a = 13

    def actual_charging(self, power):
        return power.power_w > 500.0


def _median():
    sr = SensorReader.__new__(SensorReader)
    sr._ev_power_hist = {}
    sr._ev_power_last = {}
    sr._ev_power_hold = {}
    return lambda raw: sr._smooth_ev_power(raw, key=CID, live=True)


def _view(reading_w, own_w, grid_w):
    return ChargerView(
        power=ChargerPower(charger_id=CID, power_w=reading_w, connected=True,
                           charging=True, own_step_w=own_w),
        energy=ChargerEnergy(charger_id=CID),
        mode="solar_plus_battery",
        config=dict(CFG),
        fleet=FleetContext(is_night=True, solar_w=0.0, grid_import_w=grid_w,
                           peak_slot_allowed_w=ALLOWED_W, home_w=HOUSE_W,
                           battery_soc=24.0, buffer_soc=70.0),
    )


def _offer():
    # the night floor of the report, before the guard: "deadline floor 12A"
    return ChargerDecision(
        charger_id=CID, mode="solar_plus_battery",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=12,
        budget_w=12 * VOLT, reason="solar_plus_battery night: deadline floor 12A")


T0 = 1000.0
#: the report's start: the car ran 6 A from 22:37, and room for 8 A opened
#: only at 22:55 — here the house falls 300 W five minutes in
WARM_S = 5 * 60


def _house(t):
    return HOUSE_W + (300.0 if t < T0 + WARM_S else 0.0)


def _night(*, watch_on, poll_late=0, minutes=40, house=_house,
           follows=lambda amps: amps):
    """One cycle: the meter and the charger are read, the watch runs, the
    guard caps the offer, the stability layer writes. The car takes the new
    current before the next read. ``poll_late``: cycles the charger's own
    sensor reports behind the car (on top of SEM's median)."""
    median = _median()
    watch = OwnStepWatch()
    st = ChargeStability()
    st.adopt(CID, 6, T0 - CYCLE_S)          # a session running at 6 A
    written = 6
    car_w_hist = [6 * VOLT] * (poll_late + 1)
    writes, own_seen, grid_seen = [], [], []
    for i in range(int(minutes * 60 / CYCLE_S)):
        t = T0 + i * CYCLE_S
        car_w = follows(written) * VOLT
        car_w_hist.append(car_w)
        grid_w = house(t) + car_w
        grid_seen.append(grid_w)
        reading = median(car_w_hist[-1 - poll_late])
        own = 0.0
        if watch_on:
            own = watch.update(
                CID, now=t, setpoint_a=written, expected_w=written * VOLT,
                reading_w=reading, house_w=max(0.0, grid_w - reading),
                tolerance_w=0.5 * VOLT)
        own_seen.append(own)
        view = _view(reading, own, grid_w)
        out = st.filter(clamp_to_peak_slot(_offer(), view), view, _Adapter(),
                        now_ts=t)
        amps = (int(out.commanded_amps)
                if out.intent is ChargerIntent.CHARGE_AT_AMPS else 0)
        if amps != written:
            writes.append((i, written, amps, out.reason))
        written = amps
    return writes, own_seen, grid_seen


@pytest.mark.unit
class TestTheReportedNight:

    def test_before_the_fix_the_car_goes_6_8_all_night(self):
        # The stand-in reproduces the report: the guard's raise is taken back
        # by a limit clamp ten seconds later, every time.
        writes, _, _ = _night(watch_on=False)
        clamps = [w for w in writes if "limit clamp" in w[3]]
        assert len(writes) >= 40 and len(clamps) >= 20, writes[:6]
        assert {(w[1], w[2]) for w in writes} == {(6, 8), (8, 6)}

    @pytest.mark.parametrize("poll_late", [0, 1, 2])
    def test_with_the_watch_the_car_keeps_one_current(self, poll_late):
        writes, _, grid = _night(watch_on=True, poll_late=poll_late)
        assert [(w[1], w[2]) for w in writes] == [(6, 8)], writes[:6]
        # …and the meter stays under the line the guard defends
        assert max(grid) <= ALLOWED_W

    def test_a_real_house_load_still_lands_at_once(self):
        # 20 minutes in, the house takes 300 W more: the guard must still
        # cut the car in the next cycle — the watch only takes out the car's
        # own step, never the house.
        start = T0 + 20 * 60
        writes, _, _ = _night(
            watch_on=True,
            house=lambda t: _house(t) + (300.0 if t >= start else 0.0))
        i_cut = int(20 * 60 / CYCLE_S)
        cut = [w for w in writes if w[0] >= i_cut]
        assert cut and cut[0][0] == i_cut and (cut[0][1], cut[0][2]) == (8, 6), writes
        assert "limit clamp" in cut[0][3]

    def test_a_house_load_inside_the_window_is_still_cut(self):
        # A car that does not follow its raise, and 700 W of house 20 s
        # after the raise: the meter moved more than the step, so nothing is
        # credited and the guard pauses the car at once (review).
        raise_i = int(WARM_S / CYCLE_S)
        start = T0 + WARM_S + 20.0
        writes, own, grid = _night(
            watch_on=True, follows=lambda amps: min(amps, 6),
            house=lambda t: _house(t) + (700.0 if t >= start else 0.0))
        i_load = raise_i + 2
        assert all(o == 0.0 for o in own[i_load:i_load + 6])
        after = [w for w in writes if w[0] >= i_load]
        # the guard pauses in that very cycle; the stability layer holds the
        # minimum for the stop delay, as for any peak pause (#1069)
        assert after and after[0][0] == i_load, writes[:6]
        assert after[0][2] == 6 and "pausing" in after[0][3], after[0]

    def test_a_car_that_does_not_follow_gets_no_credit(self):
        # The car stays at 6 A whatever it is told: the meter never shows
        # a step, so nothing is credited.
        _, own, _ = _night(watch_on=True, follows=lambda amps: min(amps, 6))
        assert all(o == 0.0 for o in own)


@pytest.mark.unit
class TestTheWatch:

    def _steady(self, w, sp=8, reading=8 * VOLT, others=HOUSE_W, t=0.0):
        for i in range(3):
            assert w.update(CID, now=t + i * 10, setpoint_a=sp,
                            expected_w=sp * VOLT, reading_w=reading,
                            house_w=others, tolerance_w=115.0) == 0.0
        return t + 30

    def test_a_cut_the_reading_trails_is_given_back(self):
        # 8 → 6 A: the meter shows 6 A, the median still 8 A. Read as is the
        # house looks 460 W smaller and the guard sees room that is not there.
        w = OwnStepWatch()
        t = self._steady(w)
        grid = HOUSE_W + 6 * VOLT
        share = w.update(CID, now=t, setpoint_a=6, expected_w=6 * VOLT,
                         reading_w=8 * VOLT, house_w=grid - 8 * VOLT,
                         tolerance_w=115.0)
        assert share == pytest.approx(-2 * VOLT)
        assert grid - (8 * VOLT + share) == pytest.approx(HOUSE_W)

    def test_the_credit_is_never_more_than_the_step(self):
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        # the house also moved 100 W: only the car's own 460 W is the car's
        share = w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                         reading_w=6 * VOLT,
                         house_w=HOUSE_W + 2 * VOLT + 100.0, tolerance_w=115.0)
        assert share == pytest.approx(2 * VOLT)

    def test_a_house_move_past_the_step_credits_nothing(self):
        # the meter moved 1360 W on a 460 W step: the house moved too, and
        # whether the car followed cannot be told — the reading stands
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        assert w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                        reading_w=6 * VOLT,
                        house_w=HOUSE_W + 2 * VOLT + 900.0, tolerance_w=115.0) == 0.0

    def test_the_step_is_measured_from_the_last_steady_setpoint(self):
        # a reading far below a setpoint it never followed is no step of
        # SEM's: only the change since the last steady cycle is
        w = OwnStepWatch()
        t = self._steady(w, sp=8, reading=4 * VOLT)    # car takes 4 A of 8
        share = w.update(CID, now=t, setpoint_a=9, expected_w=9 * VOLT,
                         reading_w=4 * VOLT, house_w=HOUSE_W + 1 * VOLT,
                         tolerance_w=115.0)
        assert share == pytest.approx(1 * VOLT)

    def test_it_ends_when_the_reading_shows_the_step(self):
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        assert w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                        reading_w=6 * VOLT, house_w=HOUSE_W + 2 * VOLT,
                        tolerance_w=115.0) > 0
        assert w.update(CID, now=t + 10, setpoint_a=8, expected_w=8 * VOLT,
                        reading_w=8 * VOLT, house_w=HOUSE_W + 200.0,
                        tolerance_w=115.0) == 0.0
        # the next pair is the new reference: a later house rise is the house
        assert w.update(CID, now=t + 20, setpoint_a=8, expected_w=8 * VOLT,
                        reading_w=7 * VOLT, house_w=HOUSE_W + 600.0,
                        tolerance_w=115.0) == 0.0

    def test_it_ends_after_the_longest_lag(self):
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                 reading_w=6 * VOLT, house_w=HOUSE_W + 2 * VOLT, tolerance_w=115.0)
        assert w.update(CID, now=t + OWN_STEP_MAX_S + 1, setpoint_a=8,
                        expected_w=8 * VOLT, reading_w=6 * VOLT,
                        house_w=HOUSE_W + 2 * VOLT, tolerance_w=115.0) == 0.0

    def test_a_blind_meter_credits_nothing(self):
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        assert w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                        reading_w=6 * VOLT, house_w=None, tolerance_w=115.0) == 0.0

    def test_a_step_opened_blind_still_ends_on_time(self):
        w = OwnStepWatch()
        t = self._steady(w, sp=6, reading=6 * VOLT)
        w.update(CID, now=t, setpoint_a=8, expected_w=8 * VOLT,
                 reading_w=6 * VOLT, house_w=None, tolerance_w=115.0)
        assert w.in_flight(CID)
        w.update(CID, now=t + OWN_STEP_MAX_S + 1, setpoint_a=8,
                 expected_w=8 * VOLT, reading_w=6 * VOLT, house_w=None,
                 tolerance_w=115.0)
        assert not w.in_flight(CID)

    def test_no_setpoint_no_step(self):
        w = OwnStepWatch()
        t = self._steady(w)
        assert w.update(CID, now=t, setpoint_a=0, expected_w=0.0,
                        reading_w=8 * VOLT, house_w=HOUSE_W - 8 * VOLT,
                        tolerance_w=115.0) == 0.0


@pytest.mark.unit
class TestTheGuardReadsIt:

    def test_the_guard_keeps_its_raise_with_the_step_credited(self):
        grid = HOUSE_W + 8 * VOLT            # the meter shows the raise
        bare = clamp_to_peak_slot(_offer(), _view(6 * VOLT, 0.0, grid))
        fixed = clamp_to_peak_slot(_offer(), _view(6 * VOLT, 2 * VOLT, grid))
        assert bare.commanded_amps == 6      # the report's "limit clamp → 6A"
        assert fixed.commanded_amps == 8

    def test_build_view_threads_it_per_charger(self):
        fs = FleetCycleState(power=SimpleNamespace(), config={},
                             own_step_w={CID: 460.0})
        mine = build_charger_view(fs, charger_id=CID, charger_cfg={},
                                  mode="solar_plus_battery", daily_ev_kwh=0.0)
        other = build_charger_view(fs, charger_id="ev_charger_1", charger_cfg={},
                                   mode="solar_plus_battery", daily_ev_kwh=0.0)
        assert mine.power.own_step_w == 460.0
        assert other.power.own_step_w == 0.0

    def test_the_fleet_state_carries_it(self):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        fn = SEMCoordinator._build_fleet_cycle_state
        assert calls(fn, "_own_step_by_charger") and calls(fn, "_house_shift_w")
        assert all({"held", "clamped_w"} <= set(kw)
                   for kw in call_kwargs(fn, "_house_shift_w"))
        assert reads_flag(fn, "self", "_home_hold_active")
        assert any({"own_step_w", "house_own_step_w"} <= set(kw)
                   for kw in call_kwargs(fn, "FleetCycleState"))


class _Coord:
    def __init__(self, setpoint, observer=False):
        self._ev_devices = {CID: SimpleNamespace(_current_setpoint=setpoint)}
        self._observer_mode = observer

    def _ev_charger_cfg(self, cid):
        return dict(CFG)

    config = {}

    def _wpa_table_for(self, cid):
        return {}

    def _active_phases_for(self, cid, cfg=None):
        return 1


@pytest.mark.unit
class TestTheCoordinatorSide:

    def _power(self, reading, grid):
        return SimpleNamespace(ev_power_per_charger={CID: reading},
                               grid_import_power=grid,
                               grid_power_unavailable=False)

    def test_a_raise_the_reading_trails_is_credited(self):
        c = _Coord(6)
        for i in range(3):
            assert own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 6 * VOLT), i * 10.0) == {}
        c._ev_devices[CID]._current_setpoint = 8
        got = own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 8 * VOLT), 30.0)
        assert got == {CID: pytest.approx(2 * VOLT)}

    def test_observer_mode_writes_nothing_so_nothing_is_in_flight(self):
        c = _Coord(6, observer=True)
        for i in range(3):
            own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 6 * VOLT), i * 10.0)
        c._ev_devices[CID]._current_setpoint = 8
        assert own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 8 * VOLT), 30.0) == {}

    def test_a_switching_charger_is_sized_on_the_phases_it_runs(self):
        # SEM put a three-phase box on one phase: 9 A buys 2070 W, not 6210.
        # Sized on three phases, the gap never closed and the watch held a
        # house rise for the car for the full 60 s (review).
        c = _Coord(9)
        c._ev_charger_cfg = lambda cid: {**CFG, "ev_phases": 3,
                                         "ev_phase_switching_enabled": True}
        for i in range(3):
            own_step_by_charger(c, self._power(9 * VOLT, HOUSE_W + 9 * VOLT), i * 10.0)
        assert not c._own_step_watch.in_flight(CID)
        c._ev_devices[CID]._current_setpoint = 11
        got = own_step_by_charger(c, self._power(9 * VOLT, HOUSE_W + 11 * VOLT), 30.0)
        assert got == {CID: pytest.approx(2 * VOLT)}

    def test_the_house_settings_size_a_charger_without_its_own(self):
        # no ev_phases on the charger: the house's count, as build_view does
        c = _Coord(6)
        c._ev_charger_cfg = lambda cid: {"ev_min_current": 6}
        c.config = {"ev_phases": 1, "ev_voltage": 230}
        for i in range(3):
            own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 6 * VOLT), i * 10.0)
        c._ev_devices[CID]._current_setpoint = 8
        got = own_step_by_charger(c, self._power(6 * VOLT, HOUSE_W + 8 * VOLT), 30.0)
        assert got == {CID: pytest.approx(2 * VOLT)}

    def test_two_chargers_never_claim_one_move_twice(self):
        # both step +2 A, only the first car follows: the meter moved 460 W,
        # and the second charger's watch must not take it as its own too
        c = _Coord(6)
        c._ev_devices["ev_charger_1"] = SimpleNamespace(_current_setpoint=6)

        def p(r0, r1, grid):
            return SimpleNamespace(
                ev_power_per_charger={CID: r0, "ev_charger_1": r1},
                grid_import_power=grid, grid_power_unavailable=False)
        for i in range(3):
            own_step_by_charger(c, p(6 * VOLT, 6 * VOLT, HOUSE_W + 12 * VOLT), i * 10.0)
        c._ev_devices[CID]._current_setpoint = 8
        c._ev_devices["ev_charger_1"]._current_setpoint = 8
        got = own_step_by_charger(c, p(6 * VOLT, 6 * VOLT, HOUSE_W + 14 * VOLT), 30.0)
        assert sum(got.values()) == pytest.approx(2 * VOLT), got

    def test_two_chargers_that_both_follow_both_keep_their_step(self):
        # both step +2 A and both cars follow: the meter moved 920 W, which
        # is both steps — not a house load past one step (second review)
        c = _Coord(6)
        c._ev_devices["ev_charger_1"] = SimpleNamespace(_current_setpoint=6)

        def p(grid):
            return SimpleNamespace(
                ev_power_per_charger={CID: 6 * VOLT, "ev_charger_1": 6 * VOLT},
                grid_import_power=grid, grid_power_unavailable=False)
        for i in range(3):
            own_step_by_charger(c, p(HOUSE_W + 12 * VOLT), i * 10.0)
        c._ev_devices[CID]._current_setpoint = 8
        c._ev_devices["ev_charger_1"]._current_setpoint = 8
        got = own_step_by_charger(c, p(HOUSE_W + 16 * VOLT), 30.0)
        assert got == {CID: pytest.approx(2 * VOLT),
                       "ev_charger_1": pytest.approx(2 * VOLT)}

    def test_a_charger_with_no_reading_of_its_own_in_a_fleet_is_skipped(self):
        c = _Coord(6)
        c._ev_devices["ev_charger_1"] = SimpleNamespace(_current_setpoint=6)
        p = SimpleNamespace(ev_power_per_charger={}, grid_import_power=2000.0,
                            grid_power_unavailable=False)
        assert own_step_by_charger(c, p, 0.0) == {}


@pytest.mark.unit
class TestTheBatteryReadsTheSameHouse:

    def test_the_cars_own_step_leaves_the_house(self):
        # home = solar + grid − battery − car(reading): after a raise the
        # house holds the car's +460 W until the reading follows
        shift = house_shift_w({CID: 460.0}, held=False, clamped_w=0.0)
        assert house_without_own_step_w(HOUSE_W + 460.0, shift) == HOUSE_W
        shift = house_shift_w({CID: -460.0}, held=False, clamped_w=0.0)
        assert house_without_own_step_w(HOUSE_W - 460.0, shift) == HOUSE_W
        assert house_without_own_step_w(HOUSE_W, 0.0) == HOUSE_W
        assert house_without_own_step_w(100.0, 460.0) == 0.0

    def test_a_held_or_clamped_house_is_not_corrected_twice(self):
        # ``_smooth_home_consumption`` already holds a >2 kW one-cycle jump
        # (a three-phase start) at the last good value, and a balance below
        # zero is clamped: that figure IS the house, nothing to take out
        two = {CID: 4140.0, "ev_charger_1": -460.0}
        assert house_shift_w(two, held=True, clamped_w=0.0) == 0.0
        assert house_shift_w(two, held=False, clamped_w=500.0) == 0.0
        assert house_shift_w(two, held=False, clamped_w=0.0) == pytest.approx(3680.0)

    def test_the_battery_cycle_reads_it(self):
        import ast

        from custom_components.solar_energy_management.coordinator.battery_cycle import (
            BatteryCycleMixin,
        )
        fn = BatteryCycleMixin._run_battery_pipeline
        assert calls(fn, "house_without_own_step_w")
        # both houses the battery decisions read are that one figure
        fed = {k.arg for n in ast.walk(_tree_of(fn)) if isinstance(n, ast.Call)
               for k in n.keywords
               if isinstance(k.value, ast.Name) and k.value.id == "_house_w"}
        assert {"home_w", "home_consumption_w"} <= fed, fed


@pytest.mark.unit
class TestTheChargerViewHouse:

    def test_the_view_house_leaves_the_cars_own_step_out(self):
        # the solar surplus, the "battery pays" check and the blind guard
        # read this house: after a raise it held the car's +460 W
        fs = FleetCycleState(
            power=SimpleNamespace(home_consumption_power=HOUSE_W + 460.0),
            config={}, own_step_w={CID: 460.0}, house_own_step_w=460.0)
        view = build_charger_view(fs, charger_id=CID, charger_cfg={},
                                  mode="solar_plus_battery", daily_ev_kwh=0.0)
        assert view.fleet.home_w == pytest.approx(HOUSE_W)

    def test_nothing_in_flight_keeps_the_house(self):
        fs = FleetCycleState(power=SimpleNamespace(home_consumption_power=HOUSE_W),
                             config={})
        view = build_charger_view(fs, charger_id=CID, charger_cfg={},
                                  mode="solar_plus_battery", daily_ev_kwh=0.0)
        assert view.fleet.home_w == pytest.approx(HOUSE_W)


class _Learner:
    def __init__(self):
        self.calls = []

    def record(self, cid, **kw):
        self.calls.append(kw)
        return True


def _feed(coord, setpoint, observed_w):
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    dev = SimpleNamespace(_current_setpoint=setpoint)
    SEMCoordinator._feed_wpa_learner(coord, CID, dev, observed_w, True)


@pytest.mark.unit
class TestTheLearnerWaitsForTheReading:

    def _coord(self):
        return SimpleNamespace(
            _wpa_learner=_Learner(), _observer_mode=False, config={},
            _ev_charger_cfg=lambda cid: dict(CFG),
            _wpa_phases_for=lambda cid, cfg=None: (1, True),
            _phase_sequencers={}, _ev_taper_detectors={},
            _ev_taper_detector=None, _own_step_watch=OwnStepWatch())

    def test_a_step_in_flight_is_not_steady(self):
        c = self._coord()
        w = c._own_step_watch
        for i in range(3):
            w.update(CID, now=i * 10.0, setpoint_a=6, expected_w=6 * VOLT,
                     reading_w=6 * VOLT, house_w=HOUSE_W, tolerance_w=115.0)
            _feed(c, 6, 6 * VOLT)
        # the cut cycle: SEM writes 8 → 6 at the end of it
        _feed(c, 8, 6 * VOLT)
        # next cycle: the median still says the old draw, the watch is open
        w.update(CID, now=40.0, setpoint_a=8, expected_w=8 * VOLT,
                 reading_w=6 * VOLT, house_w=HOUSE_W + 2 * VOLT, tolerance_w=115.0)
        _feed(c, 8, 6 * VOLT)
        assert c._wpa_learner.calls[-1]["setpoint_steady"] is False
        # the reading shows the step: steady again, and learned
        w.update(CID, now=50.0, setpoint_a=8, expected_w=8 * VOLT,
                 reading_w=8 * VOLT, house_w=HOUSE_W, tolerance_w=115.0)
        _feed(c, 8, 8 * VOLT)
        assert c._wpa_learner.calls[-1]["setpoint_steady"] is True
