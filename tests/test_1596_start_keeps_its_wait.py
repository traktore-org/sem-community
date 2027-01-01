"""#1596 — a start keeps its wait and its lowest current.

The filter's start and stop rules read the smoothed offer (a median over
five cycles). That value lags a new offer by two cycles. In those cycles
the filter took the "charge not wanted" path, and three of its exits
handed the decision on as it came: a charge at the offered current, at
once, with no start delay.

Every test here looks at EACH cycle's answer, not at the last one of a
run: the two early cycles are where the charge slipped through.

A car that already draws is not started. Its charge decision passes as
before: a wait there would be a stop and a start a minute later.
"""
import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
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
)

_ENABLE_S = 60.0
_DISABLE_S = 180.0
_STEP_S = 10.0
_MIN_W = 4140.0          # 6 A on three phases
_CHARGE = (ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX)


class _Adapter:
    """Stands in for the charger's adapter. ``follow`` makes its last
    command follow the filter's answer, as the real one does when SEM's
    command lands."""

    def __init__(self, last_intent=None, follow=True):
        self.last_intent = last_intent
        self.follow = follow
        self.min_current_a = 6
        self.max_current_a = 16

    def actual_charging(self, power):
        return power.power_w > 500.0


def _view(*, power_w=0.0, mode="solar_only", night=False, min_a=6):
    return ChargerView(
        power=ChargerPower(charger_id="wb", power_w=power_w, connected=True,
                           charging=power_w > 500),
        energy=ChargerEnergy(charger_id="wb"),
        mode=mode,
        config={"ev_min_current": min_a, "ev_phases": 3, "ev_voltage": 230,
                "ev_max_current": 16},
        fleet=FleetContext(is_night=night, solar_w=0.0 if night else 6000.0,
                           min_solar_w=200.0, battery_soc=90.0,
                           buffer_soc=70.0),
    )


def _offer(amps=10, mode="solar_only"):
    return ChargerDecision(
        charger_id="wb", mode=mode, intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=amps, budget_w=amps * 690.0,
        reason=f"{mode}: surplus ok")


def _idle(mode="solar_only", bridgeable=True):
    return ChargerDecision(
        charger_id="wb", mode=mode, intent=ChargerIntent.IDLE,
        commanded_amps=0, budget_w=0.0, bridgeable=bridgeable,
        reason=f"{mode}: surplus below the minimum")


def _paused(mode="solar_only"):
    return ChargerDecision(
        charger_id="wb", mode=mode, intent=ChargerIntent.IDLE,
        commanded_amps=0, bridgeable=True, peak_paused=True,
        capped_by_limit=True,
        reason=f"{mode} [peak slot guard: no room for 6A — pausing]")


def _step(st, adapter, decision, now, *, power_w=0.0, **view):
    out = st.filter(decision, _view(power_w=power_w, **view), adapter,
                    enable_delay_s=_ENABLE_S, disable_delay_s=_DISABLE_S,
                    min_change_interval_s=0.0, now_ts=now)
    if adapter.follow:
        adapter.last_intent = out.intent
    return out


def _car(out):
    """The car draws the cycle after SEM asks for a charge."""
    return _MIN_W if out is not None and out.intent in _CHARGE else 0.0


def _waiting_car(st, adapter, cycles=8, **view):
    """A plugged-in car that waits: idle decisions, nothing drawn."""
    for i in range(cycles):
        _step(st, adapter, _idle(view.get("mode", "solar_only")),
              i * _STEP_S, **view)
    return cycles * _STEP_S


@pytest.mark.unit
class TestAWaitingCarStartsByTheRules:
    def test_the_first_offer_is_a_wait_not_a_charge(self):
        st, ad = ChargeStability(), _Adapter()
        t0 = _waiting_car(st, ad)
        out = _step(st, ad, _offer(10), t0)
        assert out.intent is ChargerIntent.IDLE, out.reason
        assert out.commanded_amps == 0
        assert out.reason_code == RC.CHARGER_WAIT_STEADY
        assert out.reason.startswith("stability:")
        assert "solar_only: surplus ok" in out.reason      # the offer's own why

    def test_no_charge_before_the_start_delay_and_then_the_lowest_current(self):
        st, ad = ChargeStability(), _Adapter()
        t0 = _waiting_car(st, ad)
        outs, prev = [], None
        for i in range(14):
            prev = _step(st, ad, _offer(10), t0 + i * _STEP_S,
                         power_w=_car(prev))
            outs.append(prev)
        first = next(i for i, o in enumerate(outs) if o.intent in _CHARGE)
        assert first * _STEP_S >= _ENABLE_S, [o.reason for o in outs[:first + 1]]
        assert outs[first].commanded_amps == 6, outs[first].reason
        for o in outs[:first]:
            assert o.intent is ChargerIntent.IDLE
            assert o.reason.startswith("stability:"), o.reason

    @pytest.mark.parametrize("idle_cycles,wait_s", [
        (0, 60), (1, 60), (2, 70), (3, 80), (5, 80), (8, 80)])
    def test_the_wait_is_the_smoothing_plus_the_start_delay(self, idle_cycles, wait_s):
        st, ad = ChargeStability(), _Adapter()
        t0 = _waiting_car(st, ad, cycles=idle_cycles)
        outs, prev = [], None
        for i in range(14):
            prev = _step(st, ad, _offer(10), t0 + i * _STEP_S,
                         power_w=_car(prev))
            outs.append(prev)
        first = next(i for i, o in enumerate(outs) if o.intent in _CHARGE)
        assert first * _STEP_S == wait_s
        assert outs[first].commanded_amps == 6

    def test_one_offer_alone_never_reaches_the_charger(self):
        """A single good reading between idle ones: the smoothing drops it."""
        st, ad = ChargeStability(), _Adapter()
        t0 = _waiting_car(st, ad)
        spike = _step(st, ad, _offer(12), t0)
        after = _step(st, ad, _idle(), t0 + _STEP_S)
        assert spike.intent is ChargerIntent.IDLE, spike.reason
        assert after.intent is ChargerIntent.IDLE

    def test_an_offer_that_comes_and_goes_never_starts(self):
        """The 26.07.2026 pattern: the offer flickers, never steady."""
        st, ad = ChargeStability(), _Adapter()
        t = _waiting_car(st, ad)
        for i in range(30):
            d = _offer(11) if i % 3 == 0 else _idle()
            out = _step(st, ad, d, t + i * _STEP_S)
            assert out.intent is ChargerIntent.IDLE, (i, out.reason)


@pytest.mark.unit
class TestAfterAStop:
    def _stopped_session(self, st, ad, stop_with):
        """A session SEM runs at 6 A, then stopped by the filter itself."""
        t = 0.0
        for _ in range(4):
            _step(st, ad, _offer(6), t, power_w=_MIN_W)
            t += _STEP_S
        out = None
        while t < 400.0:
            out = _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
            if out.intent is ChargerIntent.IDLE:
                return t
        raise AssertionError(f"the filter never stopped: {out.reason}")

    @pytest.mark.parametrize("stop_with", [_idle, _paused])
    def test_an_offer_soon_after_the_stop_waits(self, stop_with):
        """The car is off. Two more idle cycles, then an offer."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(2):
            _step(st, ad, stop_with(), t)
            t += _STEP_S
        out = _step(st, ad, _offer(10), t)
        assert out.intent is ChargerIntent.IDLE, out.reason
        assert out.reason_code == RC.CHARGER_WAIT_STEADY

    @pytest.mark.parametrize("stop_with", [_idle, _paused])
    def test_a_car_that_still_draws_after_the_stop_is_not_started(self, stop_with):
        """The box has not opened yet: the car runs. The offer passes as it
        came, as before, and the stop never has to leave."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(2):
            _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
        d = _offer(10)
        assert _step(st, ad, d, t, power_w=_MIN_W) is d

    @pytest.mark.parametrize("mode", ["solar_only", "always_max"])
    def test_after_a_peak_pause_the_restart_waits_in_every_cycle(self, mode):
        st, ad = ChargeStability(), _Adapter()
        t = 0.0
        for _ in range(4):
            _step(st, ad, _offer(6, mode), t, power_w=_MIN_W, mode=mode)
            t += _STEP_S
        out = None
        while t < 400.0 and (out is None or out.intent in _CHARGE):
            out = _step(st, ad, _paused(mode), t, power_w=_MIN_W, mode=mode)
            t += _STEP_S
        assert out.intent is ChargerIntent.IDLE
        for _ in range(3):                       # stopped, still no room
            _step(st, ad, _paused(mode), t, mode=mode)
            t += _STEP_S
        t_room, outs, prev = t, [], None
        for _ in range(12):
            prev = _step(st, ad, _offer(10, mode), t, power_w=_car(prev),
                         mode=mode)
            outs.append((t - t_room, prev))
            t += _STEP_S
        waited, first = next((w, o) for w, o in outs if o.intent in _CHARGE)
        assert waited >= _ENABLE_S, [(w, o.reason) for w, o in outs]
        assert first.commanded_amps == 6, first.reason


@pytest.mark.unit
class TestADrawSemDidNotStart:
    def _self_started(self):
        """The car draws by itself while SEM says idle."""
        st, ad = ChargeStability(), _Adapter(ChargerIntent.DISABLE, follow=False)
        for i in range(6):
            _step(st, ad, _idle(bridgeable=False), i * _STEP_S, power_w=_MIN_W)
        return st, ad

    def test_an_offer_takes_the_running_car_over_as_before(self):
        """Not a start: the car runs. A wait here would open the box and
        close it again a minute later."""
        st, ad = self._self_started()
        d = _offer(10)
        assert _step(st, ad, d, 60.0, power_w=_MIN_W) is d

    def test_the_same_offer_to_a_car_that_does_not_draw_waits(self):
        st, ad = self._self_started()
        out = _step(st, ad, _offer(10), 60.0, power_w=0.0)
        assert out.intent is ChargerIntent.IDLE, out.reason
        assert out.reason_code == RC.CHARGER_WAIT_STEADY

    def test_a_steady_offer_makes_the_session_sems(self):
        st, ad = self._self_started()
        outs = [_step(st, ad, _offer(10), 60.0 + i * _STEP_S, power_w=_MIN_W)
                for i in range(3)]
        assert all(o.intent is ChargerIntent.CHARGE_AT_AMPS for o in outs)
        # SEM's session now: a dip is held, not stopped in one cycle.
        dip = [_step(st, ad, _idle(), 90.0 + i * _STEP_S, power_w=_MIN_W)
               for i in range(3)]
        assert dip[-1].intent is ChargerIntent.CHARGE_AT_AMPS
        assert "holding" in dip[-1].reason, dip[-1].reason


@pytest.mark.unit
class TestASessionTheFilterStartedAndLost:
    """The third exit: the filter started a session, the car is not
    drawing and the adapter holds no charge command."""

    def _lost(self):
        st, ad = ChargeStability(), _Adapter(follow=False)
        start = st.filter(_offer(8), _view(), ad, enable_delay_s=0,
                          disable_delay_s=_DISABLE_S, now_ts=0.0)
        assert start.intent is ChargerIntent.CHARGE_AT_AMPS
        return st, ad

    def _after(self, st, ad, decision, power_w=0.0):
        # The charger's minimum is now 10 A; the offers were 8 A.
        return st.filter(decision, _view(min_a=10, power_w=power_w), ad,
                         enable_delay_s=0, disable_delay_s=_DISABLE_S,
                         now_ts=10.0)

    def test_a_charge_the_smoothing_does_not_want_is_a_wait(self):
        st, ad = self._lost()
        out = self._after(st, ad, _offer(8))
        assert out.intent is ChargerIntent.IDLE, out.reason
        assert out.reason_code == RC.CHARGER_WAIT_STEADY
        assert out.commanded_amps == 0

    def test_an_idle_decision_leaves_as_the_same_object(self):
        st, ad = self._lost()
        d = _idle()
        assert self._after(st, ad, d) is d

    def test_the_session_is_over_either_way(self):
        """The exit still ends the session: the next idle is not held."""
        st, ad = self._lost()
        self._after(st, ad, _offer(8))
        d = _idle()
        out = st.filter(d, _view(min_a=10), ad, enable_delay_s=0,
                        disable_delay_s=_DISABLE_S, now_ts=20.0)
        assert out is d


@pytest.mark.unit
class TestWhatDidNotChange:
    def test_an_idle_decision_passes_as_the_same_object(self):
        st, ad = ChargeStability(), _Adapter()
        d = _idle()
        assert _step(st, ad, d, 0.0) is d

    def test_a_first_offer_with_no_history_still_waits_the_delay_only(self):
        """No idle cycles before: the smoothed value is the offer itself,
        so the wait is the start delay and nothing more."""
        st, ad = ChargeStability(), _Adapter()
        outs = [_step(st, ad, _offer(10), i * _STEP_S) for i in range(8)]
        first = next(i for i, o in enumerate(outs) if o.intent in _CHARGE)
        assert first * _STEP_S == _ENABLE_S
        assert outs[first].commanded_amps == 6

    def test_by_night_the_plan_starts_at_once(self):
        st, ad = ChargeStability(), _Adapter()
        for i in range(8):
            _step(st, ad, _idle("min_plus_solar"), i * _STEP_S,
                  mode="min_plus_solar", night=True)
        out = _step(st, ad, _offer(6, "min_plus_solar"), 80.0,
                    mode="min_plus_solar", night=True)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason

    def test_a_running_session_keeps_its_hold_through_a_dip(self):
        """The hold before a stop is not a start: it stays a charge."""
        st, ad = ChargeStability(), _Adapter()
        t = 0.0
        for _ in range(6):
            _step(st, ad, _offer(8), t, power_w=_MIN_W)
            t += _STEP_S
        outs = []
        for _ in range(5):
            outs.append(_step(st, ad, _idle(), t, power_w=_MIN_W))
            t += _STEP_S
        assert all(o.intent is ChargerIntent.CHARGE_AT_AMPS for o in outs)
        back = _step(st, ad, _offer(8), t, power_w=_MIN_W)
        assert back.intent is ChargerIntent.CHARGE_AT_AMPS, back.reason
