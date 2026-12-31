"""#638 night 3 (2026-08-07→08) — the three findings the live night handed us.

1. **A car that is known absent is not a demand.** Both machines packed EV
   kWh for unplugged cars (PROD 4.94 kWh, the clone 10 kWh at the 21:00
   stamp) — ledger spent on a demand that can never draw, and real demands
   starve behind it. Only a configured plug sensor may answer "no car";
   an install with no sensor to ask keeps the demand (fail-visible, the
   mode-gate precedent). The plug-in re-plans within a cycle because the
   connection is term 1 of the demand signature — proven live on the
   clone: connect 00:07:32, stamp the same second.

2. **The stamp precedes the decisions.** The EV chain ran before the plan
   trigger in the update cycle, so the cycle in which a car connected was
   decided against the stale plan — a 10 s ``active`` blip in observer
   mode; against real hardware, an enable command taken straight back.

3. **A re-plan says why.** Shrinking the ASK to 0.5 kWh at 00:11
   silently became "the" night — the payload now carries ``replan_cause``
   so a re-stamped night is distinguishable from the first answer.
"""
from datetime import datetime
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.ev_availability import (
    plan_connectivity,
)


class TestPlanConnectivity:
    """The pure three-state answer: True/False from a configured sensor,
    None when there is nothing to ask (→ the caller plans, fail-visible)."""

    def test_the_per_charger_map_answers_no(self):
        power = SimpleNamespace(ev_connected_per_charger={"keba": False})
        assert plan_connectivity("keba", {}, {}, power) is False

    def test_the_per_charger_map_answers_yes(self):
        power = SimpleNamespace(ev_connected_per_charger={"keba": True})
        assert plan_connectivity("keba", {}, {}, power) is True

    def test_a_configured_flat_sensor_answers_through_the_fleet_flag(self):
        power = SimpleNamespace(ev_connected=False)
        cfg = {"ev_plug_sensor": "binary_sensor.plug"}
        assert plan_connectivity("keba", {}, cfg, power) is False

    def test_the_flat_ev_connected_sensor_key_counts_too(self):
        power = SimpleNamespace(ev_connected=True)
        cfg = {"ev_connected_sensor": "binary_sensor.plug"}
        assert plan_connectivity("keba", {}, cfg, power) is True

    def test_a_per_charger_sensor_without_a_map_falls_to_the_fleet(self):
        """A power object built without the map (older read paths, tests)
        must still honour a charger whose OWN sensor is configured."""
        power = SimpleNamespace(ev_connected=False)
        charger_cfg = {"ev_connected_sensor": "binary_sensor.plug"}
        assert plan_connectivity("keba", charger_cfg, {}, power) is False

    def test_no_sensor_anywhere_is_unknown_not_disconnected(self):
        """The empty-sensor read publishes ``ev_connected=False`` on installs
        with NO plug sensor at all — treating that as 'no car' would starve
        every sensor-less install's night plan."""
        power = SimpleNamespace(ev_connected=False)
        assert plan_connectivity("keba", {}, {}, power) is None

    def test_no_power_readings_is_unknown(self):
        assert plan_connectivity("keba", {}, {}, None) is None

    def test_the_plug_test_is_the_one_the_control_loop_uses(self):
        """(#1153) "Is there a sensor to ask?" lives in ONE helper, shared
        with ``build_charger_view``'s ``plug_known`` — the plan and the
        control loop must not disagree about which chargers can say."""
        from custom_components.solar_energy_management.coordinator import (
            build_view,
            ev_availability,
        )

        from .ast_contracts import calls
        assert calls(ev_availability.plan_connectivity, "has_plug_sensor")
        assert calls(build_view.build_charger_view, "has_plug_sensor")
        for cfg, full in (({}, {}), ({"ev_connected_sensor": "b.p"}, {}),
                          ({}, {"ev_plug_sensor": "b.p"}),
                          ({}, {"ev_connected_sensor": "b.p"})):
            power = SimpleNamespace(ev_connected=False)
            assert (plan_connectivity("keba", cfg, full, power) is None) is (
                not ev_availability.has_plug_sensor(cfg, full))


def _freeze(monkeypatch, hour, minute=0, day=8):
    fixed = datetime(2026, 8, day, hour, minute,
                     tzinfo=coord_mod.dt_util.DEFAULT_TIME_ZONE)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
    return fixed


@pytest.fixture
def _freeze_2200(monkeypatch):
    return _freeze(monkeypatch, 22)


def _tick_self(sig=("ask",), compute_ok=True):
    calls = []

    def _compute(scheduler, energy, power=None, replan_cause="initial"):
        calls.append(replan_cause)
        return compute_ok

    fake = SimpleNamespace(
        _battery_charge_scheduler=SimpleNamespace(),
        time_manager=SimpleNamespace(get_night_end_time=lambda: "07:00"),
        config={"battery_capacity_kwh": 0},
        _energy_plan_demand_signature=lambda power, energy=None: fake._sig,
        _shadow_energy_plan=_compute,
        _shadow_plan_date=None,
        _plan_ev_conn_sig=None,
        _sig=sig,
        _compute_calls=calls,
    )
    return fake


class TestEnergyPlanTick:
    """The extracted trigger, called BEFORE the charging decisions
    (finding 2) — and since the horizon-spanning change, ONCE PER ENERGY
    DAY (night-end to night-end) rather than once per night: the plan
    always covers now → the coming night's end, so a daytime tick stamps
    the day+night plan and the sunrise boundary opens the next period."""

    def test_the_first_tick_stamps_the_period(self, _freeze_2200):
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._shadow_plan_date is not None
        assert fake._plan_ev_conn_sig == ("ask",)
        assert fake._compute_calls == ["initial"]

    def test_an_unchanged_ask_does_not_restamp(self, _freeze_2200):
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial"]

    def test_a_changed_ask_replans_with_the_cause(self, _freeze_2200):
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        fake._sig = ("ask", "changed")
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "ask changed"]
        assert fake._plan_ev_conn_sig == ("ask", "changed")

    def test_a_cold_world_neither_compares_nor_stamps(self, _freeze_2200):
        """(P3 provocation, 13.08) The reboot restamped a restored plan
        with cause 'ask changed': the first tick ran at 11:13:26, the
        device runtimes restored at 11:13:37 — the restored (warm)
        signature was compared against one computed from un-restored
        state. A cold world is not a changed night: until the runtime
        restore has run, the tick keeps the seated plan and retries."""
        fake = _tick_self()
        fake._runtimes_restored = False
        fake._plan_ev_conn_sig = ("warm",)   # the restored stamp's sig
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == [], "a cold tick must not stamp"
        assert fake._plan_ev_conn_sig == ("warm",), (
            "a cold tick must not touch the restored signature"
        )
        # Restore completes → the tick resumes normally next cycle.
        fake._runtimes_restored = True
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial"]

    def test_a_daytime_tick_plans_toward_the_coming_night(self, monkeypatch):
        """The spanning change: 14:00 is not 'outside the window' any
        more — the day IS part of the horizon (comfort banking, load
        scheduling into surplus windows need a daytime answer)."""
        _freeze(monkeypatch, 14)
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial"]
        assert fake._shadow_plan_date is not None

    def test_one_period_spans_day_and_night(self, monkeypatch):
        """A 14:00 stamp, the same evening, and 03:00 past midnight all
        belong to ONE energy day — no re-stamp without an ask change."""
        _freeze(monkeypatch, 14)
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        _freeze(monkeypatch, 22)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        _freeze(monkeypatch, 3, day=9)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial"]

    def test_the_night_end_boundary_opens_the_next_period(self, monkeypatch):
        _freeze(monkeypatch, 22)
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        # 07:30 next day — past night_end 07:00: a fresh energy day.
        _freeze(monkeypatch, 7, minute=30, day=9)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "initial"]

    def test_a_not_ready_world_retries_without_a_stamp(self, _freeze_2200):
        fake = _tick_self(compute_ok=False)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._shadow_plan_date is None
        # and the retry is still an "initial" answer, not a re-plan
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "initial"]

    def test_the_tick_never_breaks_the_cycle(self, _freeze_2200):
        hostile = SimpleNamespace()  # every attribute missing
        SEMCoordinator._energy_plan_tick(hostile, power=None, energy=None)

    def test_the_tick_feeds_the_drift_learners(self, _freeze_2200):
        """(#638 Phase 3) Comfort sampling rides the tick — every cycle,
        not only at stamp time; the model needs continuous history."""
        sampled = []
        dev = SimpleNamespace(
            record_comfort_sample=lambda now: sampled.append(now))
        fake = _tick_self()
        fake._surplus_controller = SimpleNamespace(
            get_devices_sorted=lambda: [dev])
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert len(sampled) == 2


class TestTheStampPrecedesTheDecisions:
    """Finding 2 as a structural pin: the tick call sits BEFORE the EV
    session/decision chain in ``_async_update_data`` — the plan's authority
    begins at the stamp, so the stamp must come before the first decision
    that reads it."""

    def test_source_order(self):
        import inspect
        src = inspect.getsource(SEMCoordinator._async_update_data)
        tick = src.index("_energy_plan_tick(")
        decisions = src.index("_build_charging_context(")
        assert tick < decisions, (
            "_energy_plan_tick must run before the EV decision chain — "
            "deciding a fresh connect against the stale plan is the "
            "night-3 blip (one cycle of enable-then-revoke on hardware)"
        )
        # (#1509 round 3) …and after the steps that take in the car's new
        # level, plug and kWh, so plan and decision read the same car
        for step in ("_track_charger_sessions(", "_update_ev_intelligence("):
            assert src.index(step) < tick, step

    def test_the_inline_trigger_block_is_gone(self):
        import inspect
        src = inspect.getsource(SEMCoordinator._async_update_data)
        assert "_shadow_energy_plan(" not in src, (
            "the trigger body must live only in _energy_plan_tick — two "
            "copies is the drift invitation this extraction removes"
        )


class TestThePlanSurvivesTheReboot:
    """(00:20 on 08-09: 'why would a reboot destroy the planning
    — it has to survive') — the Aug-5 note made acute: a mid-night
    reboot discarded a stamped plan the actuation was steering by. The
    stash, the period key and the demand signature persist through the
    energy store (the W/A precedent) and restore at boot — same period
    → same plan, no silent reshuffle; a stale period discards."""

    def _restored(self, state):
        fake = SimpleNamespace(
            _energy_plan_shadow=None,
            _shadow_plan_date=None,
            _plan_ev_conn_sig=None,
        )
        SEMCoordinator._restore_energy_plan(fake, state)
        return fake

    def test_a_fresh_same_period_plan_restores(self):
        state = {
            "plan": {"computed_at": "2026-08-08T23:04:00+02:00",
                     "demands": [{"id": "ev:x", "status": "fits"}]},
            "period": "2026-08-09",
            "sig": [["conn", [["keba", True]]], ["price", [0.3, 0.2]]],
        }
        fake = self._restored(state)
        assert fake._energy_plan_shadow["demands"][0]["id"] == "ev:x"
        assert str(fake._shadow_plan_date) == "2026-08-09"
        # the signature must compare EQUAL to a live tuple-shaped sig —
        # a JSON round-trip turns tuples into lists, and an unequal sig
        # would re-plan immediately, defeating the whole persistence.
        live = (("conn", (("keba", True),)), ("price", (0.3, 0.2)))
        assert fake._plan_ev_conn_sig == live

    def test_garbage_restores_nothing(self):
        for bad in (None, "x", {}, {"plan": "not-a-dict"},
                    {"plan": {}, "period": "not-a-date", "sig": []}):
            fake = self._restored(bad)
            assert fake._energy_plan_shadow is None
            assert fake._shadow_plan_date is None

    def test_the_tick_does_not_replan_a_restored_period(self, monkeypatch):
        _freeze(monkeypatch, 23, 30)
        fake = _tick_self()
        # simulate the restore: period = tonight's energy day (night_end
        # 07:00 tomorrow → period = tomorrow's date), sig = current ask
        from datetime import date
        fake._shadow_plan_date = date(2026, 8, 9)
        fake._plan_ev_conn_sig = ("ask",)
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == [], (
            "same period + same ask after a reboot = the SAME night — "
            "no silent reshuffle")

    def test_a_manual_replan_restamps_with_its_own_cause(self, monkeypatch):
        """(00:30: 'for testing purposes... a button — or an
        action') — the explicit re-plan lever from the Aug-5 note:
        restart-as-replan was the TEST lever, and now that the plan
        survives reboots, the service is the honest replacement. Same
        period, same ask — the flag alone re-stamps, cause 'manual'."""
        _freeze(monkeypatch, 22)
        fake = _tick_self()
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial"]
        fake._manual_replan_requested = True
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "manual"]
        assert fake._manual_replan_requested is False

    def test_the_stamp_persists_through_the_store(self, monkeypatch):
        _freeze(monkeypatch, 22)
        stored = {}
        fake = _tick_self()
        fake._storage = SimpleNamespace(
            set_energy_plan_state=lambda s: stored.update(s))
        fake._energy_plan_shadow = {"computed_at": "x", "demands": []}
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert stored.get("period") == "2026-08-09"
        assert stored.get("sig") is not None
        assert isinstance(stored.get("plan"), dict)


class TestARevisionWithTheSameAnswerKeepsTheStamp:
    """(#775) Forecast.Solar re-publishes hourly, and on a volatile night
    each revision is REAL (±10-16 kWh — past any honest deadband). The
    night must re-PLAN on every revision, but a repack that reaches the
    identical answer must not re-STAMP it: PROD's 15.08 night logged
    three full re-plans (00:14, 01:14, 02:14) whose packed result never
    moved. The stamp marks a DECISION; an identical repack is free."""

    PLAN = {
        "computed_at": "2026-08-09T22:00:00",
        "replan_cause": "initial",
        "fits": True,
        "total_cost": 2.79,
        "takeover": None,
        "battery_fleet_partial": None,
        "blocks": [{"id": "ev:k", "start": "23:00", "end": "05:00",
                    "power_w": 1903.0}],
        "demands": [{"id": "ev:k", "status": "fits",
                     "planned_kwh": 12.16, "needed_kwh": 12.16}],
        "not_scheduled": [{"id": "load:x", "why": "day_only"}],
        "slots": [{"price": 0.10, "home_grid_w": 300.0}],
        "self_consumption": {"share": 0.5},
        "summary": ["the 22:00 answer"],
        "allocations": ["ev:k: 1903 W 23:00-05:00 @ 0.100 (slot #1)"],
        "arbitrage": {"opportunity": False, "charge_kwh": 0.0,
                      "est_profit": 0.0, "reason": "no spread (soc 63%)",
                      "charge_blocks": [], "discharge_blocks": []},
    }

    @staticmethod
    def _self(seq):
        calls = []
        plans = [dict(p) for p in seq]

        def _compute(scheduler, energy, power=None, replan_cause="initial"):
            calls.append(replan_cause)
            fake._energy_plan_shadow = plans.pop(0)
            return True

        fake = SimpleNamespace(
            _battery_charge_scheduler=SimpleNamespace(),
            time_manager=SimpleNamespace(get_night_end_time=lambda: "07:00"),
            config={"battery_capacity_kwh": 0},
            _energy_plan_demand_signature=lambda power, energy=None: fake._sig,
            _shadow_energy_plan=_compute,
            _shadow_plan_date=None,
            _plan_ev_conn_sig=None,
            _energy_plan_shadow=None,
            _sig=("ask",),
            _compute_calls=calls,
        )
        return fake

    def test_the_same_answer_keeps_the_stamp(self, _freeze_2200):
        revised = {**self.PLAN,
                   "computed_at": "2026-08-09T23:14:30",
                   "replan_cause": "ask changed",
                   # a solar revision re-prices the trajectory cosmetics
                   "slots": [{"price": 0.10, "home_grid_w": 900.0}],
                   "self_consumption": {"share": 0.7},
                   "arbitrage": {**self.PLAN["arbitrage"],
                                 "reason": "no spread (soc 58%)"}}
        fake = self._self([self.PLAN, revised])
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        fake._sig = ("ask", "revised")
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "ask changed"], (
            "the revision must still RE-PLAN — #775 never skips the rebuild")
        assert fake._energy_plan_shadow["computed_at"] == (
            "2026-08-09T22:00:00"), "an identical repack must keep the stamp"
        assert fake._plan_ev_conn_sig == ("ask", "revised"), (
            "the baseline must advance or the same revision re-fires forever")
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._compute_calls == ["initial", "ask changed"], (
            "a kept stamp must not re-fire on the next cycle")

    def test_a_new_answer_still_restamps(self, _freeze_2200):
        revised = {**self.PLAN,
                   "computed_at": "2026-08-09T23:14:30",
                   "replan_cause": "ask changed",
                   "blocks": [{"id": "ev:k", "start": "23:00",
                               "end": "04:00", "power_w": 2200.0}]}
        fake = self._self([self.PLAN, revised])
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        fake._sig = ("ask", "revised")
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._energy_plan_shadow["computed_at"] == (
            "2026-08-09T23:14:30"), "a moved block is a new decision"

    def test_manual_replan_restamps_even_with_the_same_answer(
            self, _freeze_2200):
        same_again = {**self.PLAN, "computed_at": "2026-08-09T23:30:00",
                      "replan_cause": "manual"}
        fake = self._self([self.PLAN, same_again])
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        fake._manual_replan_requested = True
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert fake._energy_plan_shadow["computed_at"] == (
            "2026-08-09T23:30:00"), (
            "'decide again, now' must visibly answer, even with 'same answer'")

    def test_the_persisted_sig_advances_with_a_kept_stamp(self, _freeze_2200):
        revised = {**self.PLAN, "computed_at": "2026-08-09T23:14:30",
                   "replan_cause": "ask changed"}
        fake = self._self([self.PLAN, revised])
        stored = {}
        fake._storage = SimpleNamespace(
            set_energy_plan_state=lambda s: stored.update(s))
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        fake._sig = ("ask", "revised")
        SEMCoordinator._energy_plan_tick(fake, power=None, energy=None)
        assert stored["sig"] == ("ask", "revised"), (
            "a reboot must re-seat the kept plan with the FRESH baseline")
        assert stored["plan"]["computed_at"] == "2026-08-09T22:00:00"


class TestPlanDecisionCore:
    """(#775) What counts as 'the same answer'. The stamp owns the
    DECISION — blocks, verdicts, whys, cost, the arbitrage actionables.
    Trajectory cosmetics re-derive from live numbers on every build and
    must not hold a restamp hostage."""

    BASE = TestARevisionWithTheSameAnswerKeepsTheStamp.PLAN

    def test_cosmetics_are_not_the_decision(self):
        core = coord_mod.plan_decision_core
        moved = {**self.BASE,
                 "computed_at": "later", "replan_cause": "ask changed",
                 "slots": [{"price": 0.99}], "self_consumption": {"share": 0},
                 "summary": ["other words"], "allocations": ["other"],
                 "arbitrage": {**self.BASE["arbitrage"],
                               "est_profit": 1.23,
                               "reason": "no spread (soc 12%)"}}
        assert core(self.BASE) == core(moved)

    @pytest.mark.parametrize("field,value", [
        ("blocks", [{"id": "ev:k", "start": "23:00", "end": "04:00",
                     "power_w": 1903.0}]),
        ("demands", [{"id": "ev:k", "status": "partial",
                      "planned_kwh": 6.0, "needed_kwh": 12.16}]),
        ("not_scheduled", [{"id": "load:x", "why": "no_runtime_need"}]),
        ("takeover", "2026-08-10T03:00:00"),
        ("fits", False),
        ("total_cost", 3.41),
        ("battery_fleet_partial", "2 of 3 batteries"),
        ("arbitrage", {"opportunity": True, "charge_kwh": 4.0,
                       "est_profit": 0.0, "reason": "",
                       "charge_blocks": [], "discharge_blocks": []}),
    ])
    def test_the_decision_moving_is_a_new_answer(self, field, value):
        core = coord_mod.plan_decision_core
        assert core(self.BASE) != core({**self.BASE, field: value})

    def test_a_missing_or_broken_plan_never_raises(self):
        core = coord_mod.plan_decision_core
        assert core(None) == core(None)
        assert core({"blocks": "garbage"}) is not None
