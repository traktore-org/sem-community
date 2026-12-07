"""#804 Phase B+C — the phase-switch sequencer and the auto planner.

evcc's field history says mid-charge switching is where the quirks live
(Easee cloud pauses, Zaptec ignoring switches, cars hanging), so SEM's
default sequence is stop → switch → settle → start — ~90 s per switch,
buying away the whole quirk class. The sequencer is pure (clock passed
in); the auto planner adds hysteresis + hard caps evcc doesn't have.
"""

from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
    MIN_SWITCH_GAP_S, SETTLE_S, AUTO_UP_DELAY_S, AUTO_DOWN_DELAY_S,
    AUTO_MIN_INTERVAL_S, AUTO_MAX_PER_SESSION,
    PhaseAutoPlanner, PhaseSwitchSequencer,
)


def _run(seq, now, desired, believed, charging, ready=True):
    return seq.tick(now=now, desired_phases=desired, believed_phases=believed,
                    charging=charging, capability_ready=ready)


class TestSequence:

    def test_idle_when_nothing_desired(self):
        seq = PhaseSwitchSequencer()
        r = _run(seq, 0.0, None, 3, charging=True)
        assert r.state == "idle"
        assert not r.hold_charging
        assert r.issue_switch is None

    def test_full_sequence_stop_switch_settle(self):
        seq = PhaseSwitchSequencer()
        # trigger: user wants 1p, charger believed on 3p, car charging
        r = _run(seq, 0.0, 1, 3, charging=True)
        assert r.state == "stopping"
        assert r.hold_charging is True
        assert r.issue_switch is None
        # still drawing — keep holding, never switch under load
        r = _run(seq, 30.0, 1, 3, charging=True)
        assert r.state == "stopping"
        # draw stopped — the switch fires exactly once
        r = _run(seq, 60.0, 1, 3, charging=False)
        assert r.state == "settling"
        assert r.issue_switch == 1
        # settling: hold, no second switch
        r = _run(seq, 90.0, 1, 3, charging=False)
        assert r.state == "settling"
        assert r.issue_switch is None
        assert r.hold_charging is True
        # settle window over — release; believed follows the command
        r = _run(seq, 60.0 + SETTLE_S + 1, 1, None, charging=False)
        assert r.state == "idle"
        assert not r.hold_charging
        assert r.believed_phases == 1

    def test_not_charging_skips_straight_to_switch(self):
        seq = PhaseSwitchSequencer()
        r = _run(seq, 0.0, 3, 1, charging=False)
        assert r.state == "settling"
        assert r.issue_switch == 3

    def test_desired_equals_believed_is_a_noop(self):
        seq = PhaseSwitchSequencer()
        r = _run(seq, 0.0, 3, 3, charging=True)
        assert r.state == "idle"
        assert r.issue_switch is None

    def test_capability_lost_aborts_safely(self):
        seq = PhaseSwitchSequencer()
        _run(seq, 0.0, 1, 3, charging=True)          # stopping
        r = _run(seq, 30.0, 1, 3, charging=True, ready=False)
        assert r.state == "idle"
        assert not r.hold_charging
        assert r.issue_switch is None

    def test_min_gap_between_switches(self):
        seq = PhaseSwitchSequencer()
        _run(seq, 0.0, 1, 3, charging=False)          # switch #1 at t=0
        _run(seq, SETTLE_S + 1, 1, None, charging=False)  # settled
        # immediately ask back to 3 — refused inside the gap
        r = _run(seq, SETTLE_S + 2, 3, 1, charging=False)
        assert r.state == "idle"
        assert r.issue_switch is None
        # after the gap it goes through
        r = _run(seq, MIN_SWITCH_GAP_S + 1, 3, 1, charging=False)
        assert r.issue_switch == 3


    def test_post_switch_belief_is_one_shot_and_measurement_wins(self):
        # PROD: after a mock switch the sequencer kept asserting "1" every
        # tick and overwrote the measured 3. It must say it ONCE.
        seq = PhaseSwitchSequencer()
        _run(seq, 0.0, 1, 3, charging=False)                # fire → settling
        r = _run(seq, SETTLE_S + 1, 1, 3, charging=False)   # settle-end
        assert r.believed_phases == 1
        r = _run(seq, SETTLE_S + 31, 1, 3, charging=True)   # caller measured 3
        assert r.believed_phases is None, "no standing belief after settle-end"
        # and with the caller's belief 3 vs desired 1 the trigger is live
        # again once the gap passes (desired != measured truth)
        r = _run(seq, MIN_SWITCH_GAP_S + 5, 1, 3, charging=True)
        assert r.state == "stopping"


class TestAutoPlanner:
    """Scale down when 3p can't hold min current on the surplus; scale up
    when surplus sustains 3p at min + margin. Asymmetric delays, hard
    min-interval, session cap — the contactor-protection philosophy."""

    def _p(self):
        return PhaseAutoPlanner(min_current_a=6, voltage=230.0)

    def test_down_after_sustained_starvation(self):
        p = self._p()
        # 3p min = 4140 W; surplus stuck at 2000 W
        t = 0.0
        assert p.desired(t, believed=3, surplus_w=2000.0) is None
        t = AUTO_DOWN_DELAY_S + 1
        assert p.desired(t, believed=3, surplus_w=2000.0) == 1

    def test_up_after_sustained_headroom(self):
        p = self._p()
        # 3p min + 10% margin = ~4554 W; surplus 5200 W sustained
        t = 0.0
        assert p.desired(t, believed=1, surplus_w=5200.0) is None
        t = AUTO_UP_DELAY_S + 1
        assert p.desired(t, believed=1, surplus_w=5200.0) == 3

    def test_a_blip_resets_the_timer(self):
        p = self._p()
        p.desired(0.0, believed=1, surplus_w=5200.0)
        p.desired(AUTO_UP_DELAY_S / 2, believed=1, surplus_w=1000.0)  # blip
        r = p.desired(AUTO_UP_DELAY_S + 1, believed=1, surplus_w=5200.0)
        assert r is None, "the sustain clock must restart after the blip"

    def test_min_interval_between_auto_switches(self):
        p = self._p()
        assert p.desired(0.0, believed=3, surplus_w=2000.0) is None
        t = AUTO_DOWN_DELAY_S + 1
        assert p.desired(t, believed=3, surplus_w=2000.0) == 1
        p.note_switched(t)
        # headroom returns quickly — but the interval gate holds
        t2 = t + AUTO_UP_DELAY_S + 2
        assert p.desired(t2, believed=1, surplus_w=6000.0) is None
        t3 = t + AUTO_MIN_INTERVAL_S + AUTO_UP_DELAY_S + 2
        assert p.desired(t3, believed=1, surplus_w=6000.0) == 3

    def test_session_cap(self):
        p = self._p()
        t = 0.0
        for _ in range(AUTO_MAX_PER_SESSION):
            p.note_switched(t)
            t += AUTO_MIN_INTERVAL_S + AUTO_DOWN_DELAY_S + 10
        # cap reached — no further auto switches this session
        t += AUTO_DOWN_DELAY_S + 1
        assert p.desired(t, believed=3, surplus_w=1000.0) is None
        # (#1008) A new session frees the cap — and restarts the sustain
        # window, because starvation the LAST car sat through says nothing
        # about this one. So the first call after a replug answers None.
        p.new_session()
        t += AUTO_DOWN_DELAY_S + 1
        assert p.desired(t, believed=3, surplus_w=1000.0) is None
        t += AUTO_DOWN_DELAY_S + 1
        assert p.desired(t, believed=3, surplus_w=1000.0) == 1

    def test_unknown_believed_stays_quiet(self):
        p = self._p()
        assert p.desired(0.0, believed=None, surplus_w=6000.0) is None


class TestInertness:

    def test_module_is_pure(self):
        import ast, inspect
        from custom_components.solar_energy_management.coordinator import (
            ev_phase_sequencer,
        )
        tree = ast.parse(inspect.getsource(ev_phase_sequencer))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mod = getattr(node, "module", "") or ""
                names = [a.name for a in node.names]
                for n in [mod] + names:
                    assert not n.startswith("homeassistant"), (
                        f"sequencer must stay pure, imports {n}")


class TestCoordinatorWiring:
    """(Phase B) The per-charger tick: capability from config, belief from
    the W/A estimate, hold overrides the decision to IDLE, the switch is
    ONE service call behind the observer seam."""

    def _host(self, observer=False, cfg=None):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        h = SimpleNamespace()
        from ._phase_seam import bind_tick  # (#1462) the device's one seam
        bind_tick(h)
        h._observer_mode = observer
        h._surplus_controller = None
        sun = MagicMock()
        # (#1475) a real state is text: the phase switch reads its 3-phase
        # value (a bare MagicMock's float() is 1.0 — "set to one phase")
        sun.state = "3"
        h.hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda eid: sun),
            services=SimpleNamespace(async_call=AsyncMock()),
        )
        h.cfg = cfg if cfg is not None else {
            "ev_phase_switch_entity": "number.keba_phases",
            # (#804, 25.08) The path is dormant in 2.0 by default; these
            # tests exercise the WOKEN behaviour, so they opt in the same
            # way a tester does. The dormancy itself is pinned in
            # test_804_phase_switching_default_off.py.
            "ev_phase_switching_enabled": True,
            "phase_mode": "1",
            "ev_voltage": 230,
            "ev_min_current": 6,
        }
        return h

    def _decision(self, amps=10, budget=4600.0):
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerDecision, ChargerIntent,
        )
        return ChargerDecision(
            charger_id="c1", mode="solar_only",
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=amps, budget_w=budget, reason="test")

    def _cp(self, power_w, charging, connected=True):
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerPower,
        )
        return ChargerPower(charger_id="c1", power_w=power_w,
                            connected=connected, charging=charging)

    def test_manual_switch_walks_the_sequence(self):
        import asyncio
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerIntent,
        )
        from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
            SETTLE_S,
        )
        h = self._host()
        run = lambda d, cp, t: asyncio.run(
            h._phase_switch_tick("c1", h.cfg, d, cp, t))
        # charging 3-phase at 10A: 6900W → belief 3; user wants 1
        d = run(self._decision(amps=10), self._cp(6900.0, True), 0.0)
        assert d.intent is ChargerIntent.DISABLE, (
            "stopping must open the contactor NOW - IDLE inherits the #552 "
            "flicker grace and the real stop came 5 min late on PROD")
        assert "phase switch" in d.reason
        # draw stops → the ONE service call fires
        d = run(self._decision(amps=10), self._cp(0.0, False), 30.0)
        assert d.intent is ChargerIntent.DISABLE, "settling still holds"
        h.hass.services.async_call.assert_awaited_once()
        call = h.hass.services.async_call.await_args
        assert call.args[0] == "number" and call.args[1] == "set_value"
        assert call.args[2] == {"entity_id": "number.keba_phases", "value": 1.0}
        # settle over → decision passes through untouched
        d0 = self._decision(amps=6)
        d = run(d0, self._cp(0.0, False), 30.0 + SETTLE_S + 1)
        assert d is d0

    def test_observer_mode_never_calls_the_service(self):
        import asyncio
        h = self._host(observer=True)
        run = lambda d, cp, t: asyncio.run(
            h._phase_switch_tick("c1", h.cfg, d, cp, t))
        run(self._decision(amps=10), self._cp(6900.0, True), 0.0)
        run(self._decision(amps=10), self._cp(0.0, False), 30.0)
        h.hass.services.async_call.assert_not_awaited()

    def test_no_capability_passes_through(self):
        import asyncio
        h = self._host(cfg={"phase_mode": "1"})
        d0 = self._decision()
        d = asyncio.run(h._phase_switch_tick(
            "c1", h.cfg, d0, self._cp(6900.0, True), 0.0))
        assert d is d0
        assert not hasattr(h, "_phase_sequencers") or not getattr(
            h, "_phase_sequencers", {})


    def test_belief_learns_under_charge_max_from_the_setpoint(self):
        # Live PROD: always_max charged 9.9 kW at a 16 A setpoint — the emit
        # showed 3 but the belief never learned it (CHARGE_MAX carries no
        # commanded amps). The adapter's setpoint is the offer.
        import asyncio
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerDecision, ChargerIntent,
        )
        h = self._host(cfg={"ev_phase_switch_entity": "number.keba_phases",
                            "ev_phase_switching_enabled": True,   # woken (#804)
                            "phase_mode": "auto", "ev_voltage": 230,
                            "ev_min_current": 6})
        d = ChargerDecision(charger_id="c1", mode="always_max",
                            intent=ChargerIntent.CHARGE_MAX,
                            commanded_amps=0, budget_w=11000.0, reason="max")
        asyncio.run(h._phase_switch_tick(
            "c1", h.cfg, d, self._cp(9900.0, True), 0.0, setpoint_a=16))
        assert h._phase_believed["c1"] == 3


    def test_belief_frozen_while_a_switch_is_in_flight(self):
        # PROD: the wind-down ramp read 2 mid-stop and the belief followed.
        import asyncio
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerIntent,
        )
        h = self._host()
        run = lambda d, cp, t: asyncio.run(h._phase_switch_tick("c1", h.cfg, d, cp, t))
        run(self._decision(amps=16), self._cp(11000.0, True), 0.0)     # belief 3, then stopping
        assert h._phase_believed["c1"] == 3
        d = run(self._decision(amps=16), self._cp(5500.0, True), 20.0)  # ramp-down reading
        assert d.intent is ChargerIntent.DISABLE
        assert h._phase_believed["c1"] == 3, "no measurement while stopping"


    def test_a_target_the_box_never_takes_is_given_up_after_two_tries(self):
        # PROD: a manual "1" on a non-switching box re-ran the whole cycle
        # every 2 minutes forever. After two completed switches that the
        # measurement contradicted, the target is declared not-taking.
        import asyncio
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerIntent,
        )
        from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
            MIN_SWITCH_GAP_S, SETTLE_S,
        )
        h = self._host()   # phase_mode "1"
        run = lambda d, cp, t: asyncio.run(h._phase_switch_tick("c1", h.cfg, d, cp, t))
        t = 0.0
        switches = 0
        for _attempt in range(4):
            # charging 3p at 10A → measured 3; desired 1 → stop
            d = run(self._decision(amps=10), self._cp(6900.0, True), t)
            if d.intent is ChargerIntent.DISABLE:
                t += 10; run(self._decision(amps=10), self._cp(0.0, False), t)   # fires
                switches += 1
                t += SETTLE_S + 5; run(self._decision(amps=10), self._cp(0.0, False), t)  # settle-end → belief 1
                t += 20; run(self._decision(amps=10), self._cp(6900.0, True), t)  # measurement → 3
            t += MIN_SWITCH_GAP_S + 5
        assert switches == 2, f"expected 2 attempts then give-up, got {switches}"
        assert h._phase_switch_states["c1"] == "not_taking"
        assert h.hass.services.async_call.await_count == 2

    def test_auto_starts_an_idle_charger_on_one_phase_and_the_decision_follows(self):
        """(#1412) The whole way: thin sun, phases unknown, car idle. Auto
        sets one phase; the decision then prices the minimum current on one
        phase and charges; the measured draw confirms the belief."""
        import asyncio
        from unittest.mock import MagicMock
        from custom_components.solar_energy_management.coordinator.build_view import (
            FleetCycleState, build_charger_view,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerIntent,
        )
        from custom_components.solar_energy_management.coordinator.decide import decide
        from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
            AUTO_START_DELAY_S, SETTLE_S,
        )
        from custom_components.solar_energy_management.coordinator.ev_phases import (
            active_phases,
        )
        cfg = {
            "id": "c1", "ev_phase_switch_entity": "number.box_phases",
            "ev_phase_switching_enabled": True, "phase_mode": "auto",
            "ev_voltage": 230, "ev_min_current": 6, "ev_max_current": 16,
            "ev_phases": 3,
        }
        h = self._host(cfg=cfg)
        h.config = {}

        def view():
            power = MagicMock()
            power.solar_power, power.home_consumption_power = 2300.0, 300.0
            power.battery_soc, power.battery_power = None, 0.0
            power.ev_power = 0.0
            power.ev_power_per_charger = {}
            power.ev_connected_per_charger = {"c1": True}
            power.ev_charging_per_charger = {}
            fleet = FleetCycleState(
                power=power, config={}, is_night=False, tariff_level=None,
                forecast_remaining_kwh=0.0)
            believed = (getattr(h, "_phase_believed", None) or {}).get("c1")
            return build_charger_view(
                fleet, charger_id="c1", charger_cfg=cfg, mode="solar_only",
                daily_ev_kwh=0.0, active_phases=active_phases(cfg, believed))

        run = lambda d, cp, t: asyncio.run(
            h._phase_switch_tick("c1", cfg, d, cp, t))

        # 2 kW of sun, three phases need 4.14 kW: the decision idles
        d = decide(view())
        assert d.intent is ChargerIntent.IDLE and d.budget_w > 1380
        assert run(d, self._cp(0.0, False), 0.0) is d
        h.hass.services.async_call.assert_not_awaited()

        # the sun holds: one switch, to one phase, with the car idle
        t = 0.0
        while t <= AUTO_START_DELAY_S + 20:
            t += 10.0
            run(decide(view()), self._cp(0.0, False), t)
        h.hass.services.async_call.assert_awaited_once()
        call = h.hass.services.async_call.await_args
        assert call.args[2] == {"entity_id": "number.box_phases", "value": 1.0}

        # settled: SEM believes one phase, and the decision charges on it
        t += SETTLE_S + 1
        run(decide(view()), self._cp(0.0, False), t)
        assert h._phase_believed["c1"] == 1
        d = decide(view())
        assert d.intent is ChargerIntent.CHARGE_AT_AMPS
        assert 6 <= d.commanded_amps <= 8, "2 kW on one phase is 8 A at most"

        # the car draws on one phase: the belief stays, nothing more is sent
        t += 20
        out = run(d, self._cp(d.commanded_amps * 230.0, True), t)
        assert out is d and h._phase_believed["c1"] == 1
        h.hass.services.async_call.assert_awaited_once()
