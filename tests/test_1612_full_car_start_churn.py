"""#1612 — a full car got repeated start commands and "Solar" notices.

PROD 02.01.2027, 08:17–08:40, KEBA: the car was full. It drew 150 W with
short pulses of 1.1–1.7 kW. The plan asked for a grid charge ("no cheaper
hour", no sun). SEM sent 9 START commands in 23 minutes, four of them in two
minutes, and the decision flipped between idle and charge every 10 s.

The flip, cycle by cycle (08:23:33 → 08:24:33):

* the meter and the charger's reading run on two clocks, so after each pulse
  the 15-minute slot guard saw the house 1.5 kW higher and asked for a PAUSE
  one cycle, and for the charge the next;
* on a charge cycle the latch-floor guard (#893) said IDLE: 8 A is below the
  10 A the car was last seen drawing at;
* on a pause cycle the "charge not wanted" path held 8 A "before stop"
  (#1069) — for a session the floor guard had just ended. It took the
  session as SEM's because ``adapter.last_intent`` still said CHARGE. That
  is what the box was last TOLD; the idle for a car that draws nothing is
  never told (the reconciler has nothing to stop);
* the reconciler opens a session on every IDLE → CHARGE move: a START.

Fixed: the filter remembers its own last answer (``_said_idle``) and asks
:meth:`ChargeStability._commanded` — the box's intent AND its own last word.
The notice now says "Solar" only when decide's own reason says the sun pays.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.consts.states import ChargingState
from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator import charge_stability as cs_mod
from custom_components.solar_energy_management.coordinator.charge_stability import (
    START_KICK_GIVEUP_S, START_KICK_GRACE_S, ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    ActionKind, ChargerReconciler, ObservedState, desired_from_decision,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision, ChargerEnergy, ChargerIntent, ChargerPower, ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decide import (
    SUN_PAID_CODES, sun_pays,
)
from custom_components.solar_energy_management.coordinator.notifications import (
    NotificationManager,
)

CID = "ev_charger"
STEP = 10.0
_CHARGE = (ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX)


class _Keba:
    """The box as the live loop leaves it: ``last_intent`` moves only with a
    command that goes out (START/WRITE → charge, DISABLE → idle)."""

    def __init__(self) -> None:
        self.last_intent = None
        self.min_current_a = 6
        self.max_current_a = 16

    def actual_charging(self, power):
        return power.power_w > 500.0


def _view(power_w: float, *, night: bool = False, solar_w: float = 0.0,
          connected: bool = True):
    return ChargerView(
        power=ChargerPower(charger_id=CID, power_w=power_w, connected=connected,
                           charging=power_w > 500.0),
        energy=ChargerEnergy(charger_id=CID),
        mode="min_plus_solar",
        config={"ev_min_current": 8, "ev_phases": 3, "ev_voltage": 230,
                "ev_max_current": 16},
        fleet=FleetContext(is_night=night, solar_w=solar_w, min_solar_w=200.0,
                           tariff_level=None),
    )


def _grid_charge():
    """The PROD decision: a grid charge by day, one price all day."""
    return ChargerDecision(
        charger_id=CID, mode="min_plus_solar",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=8, budget_w=0.0,
        reason="min_plus_solar day (no cheaper hour): top-up at 8A",
        reason_code=RC.CHARGER_NO_CHEAPER_HOUR)


def _peak_pause():
    """The slot guard's answer on a cycle the meter still carried a pulse."""
    return ChargerDecision(
        charger_id=CID, mode="min_plus_solar", intent=ChargerIntent.IDLE,
        commanded_amps=0, budget_w=0.0, capped_by_limit=True,
        peak_paused=True, bridgeable=True,
        reason=("min_plus_solar day (no cheaper hour): top-up at 8A "
                "[peak slot guard: 2401W room, 8A needs 3260W — pausing]"),
        reason_code=RC.CHARGER_PEAK_PAUSE)


class _Loop:
    """The real filter and the real reconciler table, one cycle at a time."""

    def __init__(self) -> None:
        self.st = ChargeStability()
        self.box = _Keba()
        self.rec = ChargerReconciler(CID, heartbeat_s=30.0)
        self.t = 0.0
        self.setpoint = 0
        self.outs: list[ChargerDecision] = []
        self.starts: list[float] = []

    def cycle(self, decision: ChargerDecision, power_w: float, *,
              connected: bool = True, sending: bool = True, **view_kw):
        self.t += STEP
        out = self.st.filter(decision,
                             _view(power_w, connected=connected, **view_kw),
                             self.box,
                             enable_delay_s=60.0, disable_delay_s=180.0,
                             now_ts=self.t)
        desired, amps = desired_from_decision(out)
        observed = ObservedState(
            charging=power_w > 500.0, setpoint_a=self.setpoint,
            self_charging=False, power_w=power_w, connected=connected)
        for action in self.rec.reconcile(desired, amps, observed, self.t,
                                         sending=sending):
            if not sending:
                continue
            if action.kind is ActionKind.START_AND_WRITE:
                self.starts.append(self.t)
            if action.kind in (ActionKind.START_AND_WRITE,
                               ActionKind.WRITE_CURRENT):
                self.box.last_intent = ChargerIntent.CHARGE_AT_AMPS
                self.setpoint = action.amps
            elif action.kind is ActionKind.DISABLE:
                self.box.last_intent = ChargerIntent.IDLE
        self.outs.append(out)
        return out


def _full_car_with_a_floor() -> _Loop:
    """08:17–08:23 in short: the grid charge starts on a car that draws
    nothing, climbs to 10 A, the car pulses at 10 A, SEM settles to 8 A and
    the pulse ends — the floor guard learns 10 A."""
    loop = _Loop()
    loop.cycle(_grid_charge(), 150.0)                    # START 8 A
    for _ in range(3):                                   # climbs to 10 A
        loop.cycle(_grid_charge(), 150.0)
    assert loop.setpoint == 10
    out = loop.cycle(_grid_charge(), 1690.0)             # the pulse at 10 A
    for _ in range(12):                                  # 08:22:53 → 08:23:23
        if out.commanded_amps == 8:                      # eased to the plan
            break
        out = loop.cycle(_grid_charge(), 1690.0)
    assert out.commanded_amps == 8, out.reason
    out = loop.cycle(_grid_charge(), 150.0)              # …as the pulse ends
    assert out.intent is ChargerIntent.IDLE, out.reason
    assert "latch floor" in out.reason, out.reason
    return loop


@pytest.mark.unit
class TestThePeakPauseHoldsNoEndedSession:

    def test_the_prod_flip_sends_no_start(self):
        """08:23:33–08:25:43: pause and charge in turn, the car at 150 W.
        On develop every pause cycle held 8 A and every one was a START."""
        loop = _full_car_with_a_floor()
        starts_before = len(loop.starts)
        tail = []
        for n in range(18):                              # three minutes
            tail.append(loop.cycle(
                _peak_pause() if n % 2 == 0 else _grid_charge(), 150.0))
        assert len(loop.starts) == starts_before, [
            o.reason[:70] for o in tail]
        assert all(o.intent is ChargerIntent.IDLE for o in tail), [
            (o.intent.value, o.reason[:70]) for o in tail]

    def test_the_box_still_says_charge(self):
        """The fact the fix stands on: nothing told the box to stop, so its
        intent stayed CHARGE all along — only the filter's word changed."""
        loop = _full_car_with_a_floor()
        for n in range(6):
            loop.cycle(_peak_pause() if n % 2 == 0 else _grid_charge(), 150.0)
        assert loop.box.last_intent is ChargerIntent.CHARGE_AT_AMPS
        assert not loop.st._commanded(CID, loop.box, loop.t)

    def test_a_running_car_is_still_held_through_a_pause(self):
        """Twin (#1069): SEM commands the charge and the car draws. A pause
        is held at the minimum for the disable delay, not dropped."""
        loop = _Loop()
        loop.cycle(_grid_charge(), 150.0)
        for _ in range(6):
            loop.cycle(_grid_charge(), 4000.0)
        outs = [loop.cycle(_peak_pause(), 4000.0) for _ in range(8)]
        held = [o for o in outs if "before stop" in o.reason]
        assert held, [o.reason[:70] for o in outs]
        assert all(o.intent is ChargerIntent.CHARGE_AT_AMPS for o in held)
        assert all(o.commanded_amps == 8 for o in held)

    def test_a_blip_inside_a_commanded_pause_keeps_the_hold(self):
        """Twin: a car SEM runs blips 0 W on a pause cycle. Its last answer
        was a charge, so the pause still owns the session and holds it."""
        loop = _Loop()
        loop.cycle(_grid_charge(), 150.0)
        for _ in range(6):
            loop.cycle(_grid_charge(), 4000.0)
        for _ in range(5):                  # the median goes below the floor
            loop.cycle(_peak_pause(), 4000.0)
        out = loop.cycle(_peak_pause(), 120.0)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
        assert "before stop" in out.reason, out.reason


def _pulsing_full_car(loop: _Loop, minutes: int = 23, *, pulse_s=10,
                      gap_s=170, **kw) -> None:
    """A full car: 150 W, a short draw now and then; the meter lags one
    cycle, so the cycle after each draw is a peak pause."""
    prev = 150.0
    for n in range(int(minutes * 60 / STEP)):
        t = n * STEP
        w = 1690.0 if t > 0 and t % (pulse_s + gap_s) < pulse_s else 150.0
        d = _peak_pause() if (prev > 500.0 and w < 500.0) else _grid_charge()
        loop.cycle(d, w, **kw)
        prev = w


@pytest.mark.unit
class TestAnIdleThatSentNothingEndsNoSession:

    @pytest.mark.parametrize("pulse_s,gap_s", [(10, 170), (10, 110), (40, 90),
                                               (10, 60), (20, 200)])
    def test_a_pulsing_full_car_gets_one_start(self, pulse_s, gap_s):
        """On develop each short draw after an idle was a new START (8 to
        31 in these 23 minutes). The box was never told to stop, so the
        session SEM opened was still open: one START, then writes."""
        loop = _Loop()
        _pulsing_full_car(loop, pulse_s=pulse_s, gap_s=gap_s)
        assert len(loop.starts) == 1, loop.starts

    def test_a_stop_that_left_starts_again(self):
        """Twin: a car that draws is stopped (the stop leaves the box); the
        next charge is a new session and STARTs, as before."""
        loop = _Loop()
        loop.cycle(_grid_charge(), 150.0)
        for _ in range(6):
            loop.cycle(_grid_charge(), 4000.0)
        assert len(loop.starts) == 1
        idle = ChargerDecision(
            charger_id=CID, mode="min_plus_solar", intent=ChargerIntent.DISABLE,
            reason="off", reason_code=RC.CHARGER_OFF)
        for _ in range(3):
            loop.cycle(idle, 4000.0)
        assert loop.box.last_intent is ChargerIntent.IDLE    # the stop left
        loop.cycle(_grid_charge(), 150.0)
        assert len(loop.starts) == 2, loop.starts

    def test_a_car_that_left_starts_again(self):
        loop = _Loop()
        loop.cycle(_grid_charge(), 150.0)
        assert len(loop.starts) == 1
        no_car = ChargerDecision(
            charger_id=CID, mode="min_plus_solar", intent=ChargerIntent.IDLE,
            reason="no car plugged in", reason_code=RC.CHARGER_NO_CAR)
        loop.cycle(no_car, 0.0, connected=False)
        loop.cycle(_grid_charge(), 150.0)
        assert len(loop.starts) == 2, loop.starts

    def test_a_start_that_never_left_opens_nothing(self):
        """Twin (#1305): under observer mode the START is withheld, so no
        session is open at the box and the would-start repeats as before."""
        loop = _Loop()
        rec = loop.rec
        desired, amps = desired_from_decision(_grid_charge())
        obs = ObservedState(charging=False, setpoint_a=0, self_charging=False,
                            power_w=150.0)
        first = rec.reconcile(desired, amps, obs, 10.0, sending=False)
        assert any(a.kind is ActionKind.START_AND_WRITE for a in first)
        assert getattr(rec, "_box_session_open", False) is False
        rec.reconcile(*desired_from_decision(_peak_pause()), obs, 20.0,
                      sending=False)
        again = rec.reconcile(desired, amps, obs, 30.0, sending=False)
        assert any(a.kind is ActionKind.START_AND_WRITE for a in again)


@pytest.mark.unit
class TestARunningCarKeepsItsCurrent:

    def _night(self, amps=16):
        return ChargerDecision(
            charger_id=CID, mode="min_plus_solar",
            intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=amps,
            reason="night plan", reason_code=RC.CHARGER_DEADLINE)

    def test_one_night_idle_and_a_dark_read_keep_16_a(self):
        """Review: a night plan's one idle cycle is not sent (the reconciler
        waits its grace), then a charge cycle reads 0 W. The car ran a
        moment ago: it keeps 16 A, not a new start at 8 A."""
        loop = _Loop()
        out = None
        for _ in range(40):
            out = loop.cycle(self._night(), 11000.0, night=True)
            if out.commanded_amps == 16:
                break
        assert out.commanded_amps == 16, out.reason
        idle = ChargerDecision(
            charger_id=CID, mode="min_plus_solar", intent=ChargerIntent.IDLE,
            reason="night plan: wait", reason_code=RC.CHARGER_PLAN_WAIT)
        loop.cycle(idle, 11000.0, night=True)
        out = loop.cycle(self._night(), 0.0, night=True)
        assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
        assert out.commanded_amps == 16, out.reason


@pytest.mark.unit
class TestTheDeviceSaysItsSessionEnded:

    async def test_a_stop_outside_the_table_starts_again(self):
        """Review: a stop the table did not send (a current below the
        minimum routed to an idle) ends the session at the box; the device
        says so, and the next charge STARTs and arms its failsafe again."""
        from unittest.mock import AsyncMock
        rec = ChargerReconciler(CID, heartbeat_s=30.0)
        adapter = MagicMock()
        adapter.actual_charging = MagicMock(return_value=False)
        adapter.is_self_charging = MagicMock(return_value=False)
        adapter.enable_state = MagicMock(return_value=(None, True))
        adapter.arm_failsafe = AsyncMock()
        adapter.command_current = AsyncMock()
        adapter._device = MagicMock(_current_setpoint=8, _session_active=True)
        power = ChargerPower(charger_id=CID, power_w=150.0, connected=True)
        await rec.reconcile_and_apply(_grid_charge(), adapter, power, now=10.0)
        assert adapter.arm_failsafe.await_count == 1
        await rec.reconcile_and_apply(_peak_pause(), adapter, power, now=20.0)
        await rec.reconcile_and_apply(_grid_charge(), adapter, power, now=30.0)
        assert adapter.arm_failsafe.await_count == 1        # still open
        adapter._device._session_active = False              # ended outside
        await rec.reconcile_and_apply(_peak_pause(), adapter, power, now=40.0)
        await rec.reconcile_and_apply(_grid_charge(), adapter, power, now=50.0)
        assert adapter.arm_failsafe.await_count == 2


@pytest.mark.unit
class TestAGiveUpIsSemsWord:

    def _sun(self):
        return ChargerDecision(
            charger_id=CID, mode="min_plus_solar",
            intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=8,
            budget_w=5520.0, reason="min_plus_solar: surplus ok",
            reason_code=RC.CHARGER_SUN)

    def _to_giveup(self, loop: _Loop) -> ChargerDecision:
        view = {"solar_w": 6000.0}
        loop.cycle(self._sun(), 150.0, **view)           # arms the delay
        for _ in range(6):
            loop.cycle(self._sun(), 150.0, **view)       # 60 s → start
        assert loop.starts, [o.reason[:60] for o in loop.outs]
        t_end = loop.t + 2 * (START_KICK_GRACE_S + 1) + START_KICK_GIVEUP_S
        out = loop.outs[-1]
        while loop.t < t_end + STEP and "did not accept" not in out.reason:
            out = loop.cycle(self._sun(), 150.0, **view)
        assert "did not accept" in out.reason, out.reason
        return out

    def test_the_next_start_waits_its_delay(self):
        """On develop the stale CHARGE on the box sent the very next cycle
        back into the ladder: "starting at 8A", a START 10 s after the
        give-up. Now the give-up is SEM's idle and the start rules apply."""
        loop = _Loop()
        self._to_giveup(loop)
        assert loop.box.last_intent is ChargerIntent.CHARGE_AT_AMPS
        n = len(loop.starts)
        nxt = loop.cycle(self._sun(), 150.0, solar_w=6000.0)
        assert nxt.intent is ChargerIntent.IDLE, nxt.reason
        assert "must hold" in nxt.reason, nxt.reason
        assert len(loop.starts) == n


@pytest.mark.unit
class TestOnlyTheCommandedReadsTheBox:

    def test_no_other_read_of_last_intent(self):
        """AST pin: in the stability layer only ``_commanded`` reads what
        the box was last told. A new read elsewhere would take the box's
        stale CHARGE for SEM's word again."""
        tree = ast.parse(inspect.getsource(cs_mod))
        readers = set()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Attribute)
                        and node.attr == "last_intent"):
                    readers.add(fn.name)
                if (isinstance(node, ast.Constant)
                        and node.value == "last_intent"):
                    readers.add(fn.name)
        assert readers == {"_commanded"}, readers

    def test_the_pin_catches_the_old_read(self):
        """The pin's twin: the develop line it replaced is caught."""
        old = textwrap.dedent('''
            def _filter(self, decision, view, adapter):
                charging = (
                    getattr(adapter, "last_intent", None) in _CHARGE_INTENTS
                    or adapter.actual_charging(view.power)
                )
        ''')
        names = {n.value for n in ast.walk(ast.parse(old))
                 if isinstance(n, ast.Constant)}
        assert "last_intent" in names

    def test_stand_aside_forgets_the_word(self):
        st = ChargeStability()
        st._said_idle.add(CID)
        st.stand_aside(CID)
        assert CID not in st._said_idle


def _messages(data):
    hass = MagicMock()
    hass.config.language = "en"
    nm = NotificationManager(hass, {"enable_charger_notifications": True})
    return nm._get_notification_messages(
        ChargingState.SOLAR_CHARGING_ACTIVE,
        {"calculated_current": 10, "available_power": 6900.0, **data})


@pytest.mark.unit
class TestTheNoticeNamesTheSource:

    def test_a_grid_charge_is_not_called_solar(self):
        """PROD 08:18:33: "Solar charging started: 10A (6900W)" for a grid
        charge with no sun."""
        msg = _messages({"sun_pays": False})
        assert msg["mobile"] == "Charging started: 10A (6900W)"
        assert msg["charger"] == "Charging: 10A"
        assert "olar" not in msg["mobile"] + msg["charger"]

    def test_a_sun_charge_keeps_its_words(self):
        msg = _messages({"sun_pays": True})
        assert msg["mobile"] == "Solar charging started: 10A (6900W)"
        assert msg["charger"] == "Solar: 10A"

    def test_unsaid_is_not_solar(self):
        """A caller that does not say gets the words that name no source."""
        assert "olar" not in _messages({})["mobile"]

    @pytest.mark.parametrize("code,sun", [
        (RC.CHARGER_SUN, True), (RC.CHARGER_SUN_BATTERY, True),
        (RC.CHARGER_NO_CHEAPER_HOUR, False), (RC.CHARGER_SUN_PLUS_GRID, False),
        (RC.CHARGER_MIN_TODAY, False), (RC.CHARGER_DEADLINE, False),
        (RC.CHARGER_RAMP, False), ("", False),
    ])
    def test_the_sun_pays_only_by_its_own_reason(self, code, sun):
        d = ChargerDecision(charger_id=CID, mode="min_plus_solar",
                            intent=ChargerIntent.CHARGE_AT_AMPS,
                            commanded_amps=8, reason_code=code)
        assert sun_pays(d) is sun
        assert (code in SUN_PAID_CODES) is sun

    def test_every_language_has_both_texts(self):
        import json
        from pathlib import Path
        path = Path(cs_mod.__file__).parents[1] / "dashboard" / "translations.json"
        table = json.loads(path.read_text(encoding="utf-8"))
        assert len(table) == 16
        for lang, texts in table.items():
            for key in ("notif_charger_charging", "notif_charging_started"):
                assert "{current}" in texts[key], (lang, key)
                assert "olar" not in texts[key].lower(), (lang, key)
            assert "{power:.0f}" in texts["notif_charging_started"], lang


@pytest.mark.unit
class TestTheOfferCarriesTheSun:

    def test_the_context_writes_the_flag_beside_the_amps(self):
        from custom_components.solar_energy_management.coordinator.per_charger_context import (
            PerChargerContext,
        )
        from custom_components.solar_energy_management.tests.ast_contracts import (
            reads_attribute,
        )
        assert reads_attribute(PerChargerContext.__exit__, "self", "offered_sun")
        assert PerChargerContext.__dataclass_fields__["offered_sun"].default is False

    def test_the_notice_reads_the_decide_code_not_the_shaped_one(self):
        """The notice fires after 60 s of a steady state, when a solar
        session may carry the stability layer's ramp code. The sun is asked
        of decide's own reason (``_decide_code``)."""
        from custom_components.solar_energy_management.coordinator import (
            coordinator as coord_mod,
        )
        tree = ast.parse(inspect.getsource(coord_mod))
        values = [n.value for n in ast.walk(tree)
                  if isinstance(n, ast.Assign) and any(
                      isinstance(t, ast.Attribute) and t.attr == "offered_sun"
                      and isinstance(t.value, ast.Name) and t.value.id == "pcc"
                      for t in n.targets)]
        assert len(values) == 1, values
        names = {n.id for n in ast.walk(values[0]) if isinstance(n, ast.Name)}
        assert "_decide_code" in names and "decision" not in names, names
