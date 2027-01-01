"""#1596 — a start keeps its wait and its lowest current.

The filter's start and stop rules read the smoothed offer (a median over
five cycles). That value lags a new offer by two cycles. In those cycles
the filter took the "charge not wanted" path, and three of its exits
handed the decision on as it came: a charge at the offered current, at
once, with no start delay.

Every test here looks at EACH cycle's answer, not at the last one of a
run: the two early cycles are where the charge slipped through.

A car that already draws is not started: a wait there would be a stop
and a start a minute later. It is kept at the minimum current, as the
filter's own session, and ramped from there once the offer is steady.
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
    def test_a_car_that_still_draws_after_the_stop_is_kept_at_the_minimum(self, stop_with):
        """The box has not opened yet: the car runs. It is kept, at the
        minimum and not at the offered current, and the stop never leaves."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(2):
            _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
        out = _step(st, ad, _offer(10), t, power_w=_MIN_W)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
        assert out.commanded_amps == 6
        assert out.reason_code == RC.CHARGER_HOLD_STEADY
        assert out.reason.startswith("stability:")
        assert "wb" not in st._sem_session      # kept, not taken
        # once the offer is steady it is the filter's session: the way up
        # is the ramp from the kept current, 2 A a step
        ups = []
        for _ in range(12):
            t += _STEP_S
            ups.append(_step(st, ad, _offer(10), t, power_w=_MIN_W).commanded_amps)
        assert all(b - a in (0, 2) for a, b in zip([6, *ups[:-1]], ups, strict=True)), ups
        assert ups[-1] == 10

    @pytest.mark.parametrize("stop_with", [_idle, _paused])
    def test_a_car_that_went_off_as_the_offer_came_waits(self, stop_with):
        """The stop's own exit: the car drew for two cycles after the stop
        and is off in the cycle the offer returns."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(2):
            _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
        out = _step(st, ad, _offer(10), t, power_w=0.0)
        assert out.intent is ChargerIntent.IDLE, out.reason
        assert out.reason_code == RC.CHARGER_WAIT_STEADY

    @pytest.mark.parametrize("idle_cycles", [0, 1])
    @pytest.mark.parametrize("stop_with", [_idle, _paused])
    def test_a_charge_right_after_the_stop_takes_the_car_back_at_the_minimum(
            self, stop_with, idle_cycles):
        """The stop cleared the smoothed offer, so a charge decision in the
        next cycle or two reads as steady at once. The car still draws. It
        is taken back at the minimum and ramped, not set to the offered
        current in one step."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(idle_cycles):
            _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
        amps = []
        for _ in range(14):
            out = _step(st, ad, _offer(12), t, power_w=_MIN_W)
            assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
            amps.append(out.commanded_amps)
            t += _STEP_S
        # from the minimum, one 2 A step a cycle (this helper runs without
        # the 30 s wait between steps); develop set 12 A in the first cycle
        assert amps[0] == 8, amps
        assert all(b - a in (0, 2) for a, b in zip(amps, amps[1:], strict=False)), amps
        assert amps[-1] == 12, amps

    @pytest.mark.parametrize("stop_with", [_idle, _paused])
    def test_one_charge_decision_does_not_reopen_the_stop(self, stop_with):
        """The filter stopped, the car still draws. One charge decision
        keeps it for that cycle; the next idle one is the stop again, not a
        new wait of the stop delay."""
        st, ad = ChargeStability(), _Adapter()
        t = self._stopped_session(st, ad, stop_with)
        for _ in range(2):
            _step(st, ad, stop_with(), t, power_w=_MIN_W)
            t += _STEP_S
        assert _step(st, ad, _offer(10), t, power_w=_MIN_W).intent in _CHARGE
        for _ in range(6):
            t += _STEP_S
            out = _step(st, ad, stop_with(), t, power_w=_MIN_W)
            assert out.intent is ChargerIntent.IDLE, out.reason
            assert "holding" not in out.reason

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

    def test_an_offer_keeps_the_running_car_at_the_minimum(self):
        """Not a start: the car runs. A wait here would open the box and
        close it again a minute later. The offered 10 A is not handed on."""
        st, ad = self._self_started()
        out = _step(st, ad, _offer(10), 60.0, power_w=_MIN_W)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
        assert out.commanded_amps == 6
        assert out.reason_code == RC.CHARGER_HOLD_STEADY

    def test_a_car_that_showed_its_own_floor_is_kept_there(self):
        """A car that stopped drawing below 8 A before is not kept at 6 A."""
        st, ad = self._self_started()
        st._car_floor_a["wb"] = 8
        out = _step(st, ad, _offer(10), 60.0, power_w=_MIN_W)
        assert out.commanded_amps == 8, out.reason

    def test_a_limits_cap_is_kept_not_the_floor(self):
        """(#905) A limit lands now: a cap at 6 A is not answered with the
        10 A this car once needed."""
        from dataclasses import replace
        st, ad = self._self_started()
        st._car_floor_a["wb"] = 10
        capped = replace(_offer(6), capped_by_limit=True)
        out = _step(st, ad, capped, 60.0, power_w=_MIN_W)
        assert out.commanded_amps == 6, out.reason

    def test_one_good_reading_does_not_make_the_draw_sems(self):
        """(#552) SEM said idle to a car that draws by itself. One charge
        decision keeps it for that cycle. The next idle decision passes as
        idle, at once: no hold for the stop delay, nothing remembered."""
        st, ad = self._self_started()
        kept = _step(st, ad, _offer(10), 60.0, power_w=_MIN_W)
        assert kept.intent is ChargerIntent.CHARGE_AT_AMPS
        for i in range(1, 8):
            d = _idle(bridgeable=(i % 2 == 0))
            assert _step(st, ad, d, 60.0 + i * _STEP_S, power_w=_MIN_W) is d, i
        assert "wb" not in st._sem_session
        assert "wb" not in st._last_amps and "wb" not in st._kept

    def test_a_keep_at_dusk_is_no_ramp_for_the_nights_plan(self):
        """By night the plan's current goes out as decided. A keep from the
        day's last minutes must not make it a ramp from 6 A."""
        st, ad = self._self_started()
        _step(st, ad, _offer(10), 60.0, power_w=_MIN_W)
        out = _step(st, ad, _offer(16, "min_plus_solar"), 70.0,
                    power_w=_MIN_W, mode="min_plus_solar", night=True)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS
        assert out.commanded_amps == 16, out.reason
        assert "wb" not in st._kept

    def test_a_kept_car_is_not_held_through_a_blind_cycle(self):
        """The blind-cycle hold keeps a command SEM committed. A car kept
        for one cycle has none."""
        st, ad = self._self_started()
        _step(st, ad, _offer(10), 60.0, power_w=_MIN_W)
        view = _view(power_w=_MIN_W)
        blind = ChargerView(
            power=view.power, energy=view.energy, mode=view.mode,
            config=view.config,
            fleet=FleetContext(is_night=False, solar_w=0.0, min_solar_w=200.0,
                               battery_soc=90.0, buffer_soc=70.0,
                               inputs_degraded=True))
        d = _idle(bridgeable=False)
        out = st.filter(d, blind, ad, enable_delay_s=_ENABLE_S,
                        disable_delay_s=_DISABLE_S, now_ts=70.0)
        assert out is d, out.reason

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


# ── On the wire: no stop that was not written before ─────────────────

from .test_1530_charger_timing_pin import (  # noqa: E402
    CYCLE_S,
    Chain,
    _charge as _wire_charge,
    _idle as _wire_idle,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (  # noqa: E402
    ActionKind,
    ObservedState,
    desired_from_decision,
)
from custom_components.solar_energy_management.devices.base import (  # noqa: E402
    DeviceState,
)


class _Wire(Chain):
    """The filter, the real reconciler and the device on one clock, with
    two things the timing pin's chain leaves out: the adapter's last
    command changes only when a command is really sent, and the car reads
    0 W in the cycles named in ``quiet``."""

    def __init__(self, monkeypatch):
        super().__init__(monkeypatch)
        self.quiet: set = set()
        self.n = 0
        self.answers: list = []

    @property
    def power_w(self) -> float:
        if self.n in self.quiet:
            return 0.0
        return self.amps * 690.0 if self.relay and self.amps >= 6 else 0.0

    async def cycle(self, decision) -> None:
        d = self.st.filter(decision, self._view(), self.adapter, now_ts=self.t)
        desired, amps = desired_from_decision(d)
        observed = ObservedState(
            charging=self.power_w > 500, setpoint_a=self.amps,
            self_charging=False, power_w=self.power_w, enabled=None,
            enable_controllable=True, contactor_surface=False, connected=True)
        for a in self.rec.reconcile(desired, amps, observed, self.t,
                                    safety_stop=False):
            if a.kind in (ActionKind.START_AND_WRITE, ActionKind.WRITE_CURRENT):
                await self.dev._set_current(a.amps)
                if a.kind is ActionKind.START_AND_WRITE:
                    self.relay = True
                    self.wire.append((self.t, f"start {a.amps} A"))
                self.adapter.last_intent = ChargerIntent.CHARGE_AT_AMPS
            elif a.kind in (ActionKind.DISABLE, ActionKind.PARK_OFF):
                self.wire.append((self.t, "stop"))
                self.relay = False
                self.dev._current_setpoint = 0
                self.dev._last_write_at = 0.0
                self.dev.state = DeviceState.IDLE
                self.adapter.last_intent = ChargerIntent.IDLE
        self.answers.append(d)
        self.n += 1
        self.t += CYCLE_S


async def _cloud_then_back(monkeypatch, more_idle, quiet):
    """A car charging at 10 A, a cloud until the filter answers idle,
    ``more_idle`` further idle cycles, then the charge decision returns.
    Returns the wire from the cloud's first cycle, in seconds."""
    c = _Wire(monkeypatch)
    await c.run(_wire_charge(10), 600)
    t0 = c.t
    while True:
        await c.cycle(_wire_idle())
        if c.answers[-1].intent is ChargerIntent.IDLE:
            break
    stop_n = c.n - 1
    c.quiet = {"never": set(),
               "when the charge returns": {stop_n + more_idle + 1},
               "from the stop on": set(range(stop_n, stop_n + 400)),
               }[quiet]
    for _ in range(more_idle):
        await c.cycle(_wire_idle())
    t_back = c.t
    await c.run(_wire_charge(10), 200)
    return ([(round(t - t0), w) for t, w in c.wire if t >= t0],
            round(t_back - t0))


@pytest.mark.parametrize("more_idle", range(0, 8))
@pytest.mark.parametrize("quiet", ["never", "when the charge returns",
                                   "from the stop on"])
async def test_the_wait_writes_no_stop_that_was_not_written_before(
        monkeypatch, more_idle, quiet):
    """The stops are the ones develop wrote (run side by side in review):
    one, 230 s into the cloud, when the car still draws on the fourth idle
    cycle. A car that reads 0 W gets none: the reconciler sends nothing to
    a car that does not draw."""
    wire, _back = await _cloud_then_back(monkeypatch, more_idle, quiet)
    stops = [t for t, w in wire if w == "stop"]
    stopped = quiet != "from the stop on" and more_idle >= 3
    assert stops == ([230] if stopped else []), wire


@pytest.mark.parametrize("more_idle", range(3, 8))
async def test_after_a_stop_on_the_wire_the_restart_is_a_start(
        monkeypatch, more_idle):
    wire, back = await _cloud_then_back(monkeypatch, more_idle, "never")
    assert wire == [(230, "stop"), (back + 80, "start 6 A")], wire


async def test_known_a_charge_decision_in_a_0_w_cycle_no_longer_saves_the_stop(
        monkeypatch):
    """Accepted, not wanted (review round 3). The filter has stopped, the
    stop is not on the wire yet. One cycle reads 0 W and the decision in
    exactly that cycle is a charge; then the car draws and the decisions
    are idle again; then a steady offer returns. Develop handed that one
    charge on, which began the stop's four idle cycles again: no stop,
    the car kept. Now the 0 W cycle is a wait, the reconciler takes the
    car as stopped, and the next idle cycle with a draw opens the box at
    once. One stop and a start by the rules. An IDLE decision in the 0 W
    cycle did the same on develop."""
    c = _Wire(monkeypatch)
    await c.run(_wire_charge(10), 600)
    t0 = c.t
    while True:
        await c.cycle(_wire_idle())
        if c.answers[-1].intent is ChargerIntent.IDLE:
            break
    for _ in range(2):
        await c.cycle(_wire_idle())
    c.quiet = {c.n}
    await c.cycle(_wire_charge(10))
    for _ in range(2):
        await c.cycle(_wire_idle())
    t_back = round(c.t - t0)
    await c.run(_wire_charge(10), 200)
    wire = [(round(t - t0), w) for t, w in c.wire if t >= t0]
    assert [w for _, w in wire] == ["stop", "start 6 A"], wire
    assert wire[1][0] >= t_back + 60


async def test_one_charge_decision_moves_a_pending_stop_as_it_did_before(monkeypatch):
    """A cloud, the filter's stop, two more idle cycles, ONE charge
    decision, idle again. On develop the charge cycle began the
    reconciler's four idle cycles again: the stop left at 270 s, not at
    230 s. The same here — not a new 180 s wait on top. The one charge
    cycle reaches the box at the minimum (develop: at the offered 10 A)."""
    c = _Wire(monkeypatch)
    await c.run(_wire_charge(10), 600)
    t0 = c.t
    while True:
        await c.cycle(_wire_idle())
        if c.answers[-1].intent is ChargerIntent.IDLE:
            break
    for _ in range(2):
        await c.cycle(_wire_idle())
    await c.cycle(_wire_charge(10))
    await c.run(_wire_idle(), 400)
    wire = [(round(t - t0), w) for t, w in c.wire if t >= t0]
    assert wire == [(230, "start 6 A"), (270, "stop")], wire
