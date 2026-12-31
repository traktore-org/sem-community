"""The phase guard and its hand-back fail closed on bad readings (#1523).

Proves, for ``active_phase_guard``:
* a setting that is no number falls back to the defaults and still arms;
* a reading the guard cannot trust (wrong phase count, a lane without all
  phases, a margin that is missing, text or negative) never arms it and,
  once armed, stops a charge instead of raising it;
* a current that is no number stops the charger;
* a yielded charger gets no lower current when the guard cannot work one
  out, and is then left as it was;
* "draws nothing" needs every reading to agree.

And for ``guard_hand_back``:
* which commands can be undone, and which changed nothing;
* a new stop long after a hand-back starts a new record;
* the plan waits, gives up or drops for the reason it names;
* a damaged stored record leaves the chargers off, and never raises;
* the Repair is raised once and cleared when the record ends.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    active_phase_guard as apg,
)
from custom_components.solar_energy_management.coordinator import (
    guard_hand_back as ghb,
)
from custom_components.solar_energy_management.coordinator import (
    reason_codes as RC,
)
from custom_components.solar_energy_management.coordinator.active_phase_guard import (
    ActivePhaseGuard,
    charger_draws_nothing,
    filter_charger_decision,
    yield_override_reason,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerIntent,
)
from custom_components.solar_energy_management.devices.base import (
    ControllableDevice,
)

STOP = ChargerIntent.DISABLE


# ── active_phase_guard: helpers ───────────────────────────────────────────

def _decision(intent=ChargerIntent.CHARGE_AT_AMPS, amps=16, **kw):
    return ChargerDecision(
        charger_id="box", mode="always_max", intent=intent,
        commanded_amps=amps, budget_w=0.0, reason="test", **kw)


def _yielded():
    """SEM leaves this charger to another app this cycle."""
    return _decision(ChargerIntent.IDLE, 0, reason_code=RC.CHARGER_YIELDED)


def _guard(margin=4.0, phase_count=3, **over):
    row = {"current_a": 16.0 - float(margin or 0), "margin_a": margin,
           "limit_a": 16.0, "safe": True, "data_fresh": True}
    keys = [f"l{n}" for n in range(1, 4)]
    guard = {
        "mode": "observer", "topology": "hybrid_load_port",
        "phase_count": phase_count, "read_only": True,
        "safe": True, "data_fresh": True, "stop_reason": "",
        "grid": {k: dict(row) for k in keys},
        "inverter": {k: dict(row) for k in keys},
    }
    guard.update(over)
    return guard


def _config(**over):
    config = {
        "phase_guard_enabled": True,
        "phase_guard_enforcement_enabled": True,
        "phase_guard_recovery_margin_a": 2.0,
        "phase_guard_recovery_cycles": 3,
    }
    config.update(over)
    return config


def _adapter(phases=3, voltage=230, minimum=6, maximum=32):
    return SimpleNamespace(phases=phases, voltage=voltage,
                           min_current_a=minimum, max_current_a=maximum)


def _power(amps, phases=3, voltage=230):
    return SimpleNamespace(power_w=amps * phases * voltage)


def _armed(then=None):
    """An enforcing guard that has seen three good cycles; ``then`` is the
    reading of the cycle under test (a good reading keeps it armed)."""
    enforcer = ActivePhaseGuard()
    for _ in range(3):
        snap = enforcer.update(_guard(), _config())
    assert snap["mode"] == "enforcing_armed"
    if then is not None:
        enforcer.update(then, _config())
        assert enforcer.control_authorized is True
    return enforcer


def _broken_lane(**row_over):
    guard = _guard()
    guard["grid"]["l2"].update(row_over)
    return guard


BAD_READINGS = {
    "phase count is a flag": _guard(phase_count=True),
    "phase count is text": _guard(phase_count="three"),
    "two phases": _guard(phase_count=2),
    "half a phase": _guard(phase_count=2.5),
    "a lane lacks a phase": _guard(grid={"l1": {"margin_a": 4.0}}),
    "a margin is missing": _broken_lane(margin_a=None),
    "a margin is text": _broken_lane(margin_a="lots"),
}


# ── active_phase_guard: arming ────────────────────────────────────────────

def test_settings_that_are_no_numbers_use_the_defaults():
    enforcer = ActivePhaseGuard()
    config = _config(phase_guard_recovery_margin_a="wide",
                     phase_guard_recovery_cycles="a few")
    modes = [enforcer.update(_guard(margin=apg.DEFAULT_RECOVERY_MARGIN_A),
                             config)["mode"]
             for _ in range(apg.DEFAULT_RECOVERY_CYCLES)]
    assert modes[:-1] == ["enforcing_recovery"] * (len(modes) - 1)
    assert modes[-1] == "enforcing_armed"


@pytest.mark.parametrize("name", sorted(BAD_READINGS))
def test_a_reading_the_guard_cannot_trust_never_arms_it(name):
    enforcer = ActivePhaseGuard()
    guard = BAD_READINGS[name]
    for _ in range(5):
        snap = enforcer.update(guard, _config())

    assert snap["mode"] == "enforcing_recovery"
    assert enforcer.control_authorized is False
    stopped = enforcer.filter_decision(
        _decision(), adapter=_adapter(), power=_power(8))
    assert stopped.intent is STOP
    assert "recovery_margin_below" in stopped.reason


@pytest.mark.parametrize("name", sorted(BAD_READINGS) + ["negative margin"])
def test_an_armed_guard_stops_on_a_reading_it_cannot_trust(name):
    guard = (BAD_READINGS[name] if name in BAD_READINGS
             else _broken_lane(margin_a=-1.0))
    enforcer = _armed(then=guard)

    stopped = enforcer.filter_decision(
        _decision(), adapter=_adapter(), power=_power(8))

    assert stopped.intent is STOP
    assert stopped.commanded_amps == 0
    assert "context_missing" in stopped.reason
    assert stopped.reason_code == RC.CHARGER_PHASE_STOP


# ── active_phase_guard: the charger's own numbers ─────────────────────────

@pytest.mark.parametrize("amps", ["fast", None, float("nan"), -3])
def test_a_current_that_is_no_number_stops_the_charger(amps):
    enforcer = _armed()
    stopped = enforcer.filter_decision(
        _decision(amps=amps), adapter=_adapter(), power=_power(8))
    assert stopped.intent is STOP
    assert "context_invalid" in stopped.reason


def test_an_intent_the_guard_does_not_know_stops_the_charger():
    enforcer = _armed()
    stopped = enforcer.filter_decision(
        _decision(intent="boost"), adapter=_adapter(), power=_power(8))
    assert stopped.intent is STOP
    assert "unsupported_charge_intent" in stopped.reason


@pytest.mark.parametrize("adapter", [
    _adapter(phases=2), _adapter(voltage=0), _adapter(minimum=20, maximum=10),
])
def test_a_charger_with_impossible_numbers_is_stopped(adapter):
    enforcer = _armed()
    stopped = enforcer.filter_decision(
        _decision(), adapter=adapter, power=_power(8))
    assert stopped.intent is STOP
    assert "context_missing" in stopped.reason


# ── active_phase_guard: the lower current for a yielded charger ───────────

def test_a_yielded_charger_near_the_limit_gets_a_lower_current():
    """The control case: with every number there, the guard lowers."""
    enforcer = _armed(then=_guard(margin=1.0))
    got = enforcer.filter_decision(
        _yielded(), adapter=_adapter(), power=_power(10),
        lower_first=True, live_setpoint_a=10)
    assert got.intent is ChargerIntent.CHARGE_AT_AMPS
    assert got.commanded_amps == 9


@pytest.mark.parametrize("case, kwargs, reading", [
    ("no full reading", dict(adapter=_adapter(), power=_power(10),
                             live_setpoint_a=10), _guard(grid={})),
    ("no adapter", dict(adapter=None, power=_power(10),
                        live_setpoint_a=10), None),
    ("setting is text", dict(adapter=_adapter(), power=_power(10),
                             live_setpoint_a="auto"), None),
    ("setting is zero", dict(adapter=_adapter(), power=_power(10),
                             live_setpoint_a=0), None),
    ("impossible charger", dict(adapter=_adapter(phases=2), power=_power(10),
                                live_setpoint_a=10), None),
    ("already at the minimum", dict(adapter=_adapter(), power=_power(6),
                                    live_setpoint_a=6), None),
])
def test_without_a_lower_current_the_yielded_charger_is_left_alone(
    case, kwargs, reading,
):
    enforcer = _armed(then=reading or _guard(margin=1.0))
    decision = _yielded()
    got = enforcer.filter_decision(decision, lower_first=True, **kwargs)
    assert got is decision, case


# ── active_phase_guard: does this charger draw nothing? ───────────────────

def _idle_charger(states, *, handshake=50.0, actual=lambda power: False):
    dev = SimpleNamespace(power_entity_id="sensor.box_power",
                          hass=SimpleNamespace(states=states))
    adapter = SimpleNamespace(handshake_power_w=handshake, _device=dev)
    if actual is not None:
        adapter.actual_charging = actual
    return adapter


class _PowerStates:
    def __init__(self, watts=0.0, error=None):
        self.watts, self.error = watts, error

    def get(self, entity_id):
        if self.error is not None:
            raise self.error
        return SimpleNamespace(state=str(self.watts),
                               attributes={"unit_of_measurement": "W"})


IDLE_POWER = SimpleNamespace(power_w=0.0, charging=False)


class TestDrawsNothing:
    def test_every_reading_agrees(self):
        assert charger_draws_nothing(
            _idle_charger(_PowerStates(0.0)), IDLE_POWER) is True

    def test_a_threshold_that_is_no_real_number_is_not_idle(self):
        adapter = _idle_charger(_PowerStates(0.0), handshake=float("nan"))
        assert charger_draws_nothing(adapter, IDLE_POWER) is False

    def test_an_adapter_that_cannot_say_is_not_idle(self):
        adapter = _idle_charger(_PowerStates(0.0), actual=None)
        assert charger_draws_nothing(adapter, IDLE_POWER) is False

    def test_an_adapter_whose_answer_raises_is_not_idle(self):
        def _boom(power):
            raise RuntimeError("cloud down")
        adapter = _idle_charger(_PowerStates(0.0), actual=_boom)
        assert charger_draws_nothing(adapter, IDLE_POWER) is False

    def test_a_power_sensor_that_cannot_be_read_is_not_idle(self):
        adapter = _idle_charger(_PowerStates(error=RuntimeError("gone")))
        assert charger_draws_nothing(adapter, IDLE_POWER) is False


def test_without_a_guard_a_yielded_charger_has_no_override():
    coord = SimpleNamespace()
    assert yield_override_reason(
        coord, _decision(STOP, 0), adapter=None, power=None,
        yielded=True) == ""


def test_a_current_setting_that_cannot_be_read_gives_no_lower_current():
    class _Raising:
        def get(self, entity_id):
            raise RuntimeError("state machine gone")

    coord = SimpleNamespace(config=_config(), hass=SimpleNamespace(
        states=_Raising()), _observer_mode=False)
    coord._active_phase_guard = _armed(then=_guard(margin=1.0))
    coord._phase_guard_snapshot = {}
    adapter = _adapter()
    adapter._device = SimpleNamespace(current_entity_id="number.box_current")
    decision = _yielded()

    got = filter_charger_decision(
        coord, decision, adapter=adapter, power=_power(10),
        charger_cfg={apg.LOWER_FIRST_KEY: True})

    assert got is decision


# ── guard_hand_back: what undoes a stop ───────────────────────────────────

def _sent(domain, service, prior, **data):
    return {"domain": domain, "service": service, "prior": prior,
            "data": {"entity_id": f"{domain}.box", **data}, "owed": True}


class TestInverse:
    def test_a_number_whose_value_cannot_be_read_is_not_guessed(self):
        assert ghb.inverse_of(
            _sent("number", "set_value", "high", value=6)) is None
        assert ghb.inverse_of(
            _sent("number", "set_value", "16", value="low")) is None

    def test_a_number_set_to_what_it_was_changed_nothing(self):
        assert ghb.inverse_of(
            _sent("number", "set_value", "6.0", value=6)) == {"noop": True}

    def test_a_select_without_an_option_is_not_guessed(self):
        assert ghb.inverse_of(
            _sent("select", "select_option", "fast", option=None)) is None

    def test_a_select_set_to_what_it_was_changed_nothing(self):
        assert ghb.inverse_of(
            _sent("select", "select_option", "eco", option="eco")) == {
                "noop": True}


NOW = 1_795_000_000.0


def _restore(entity="switch.box", left="off", target="on", **flags):
    domain = entity.split(".")[0]
    service = "turn_on" if domain == "switch" else "set_value"
    return {"domain": domain, "service": service, "entity_id": entity,
            "data": {"entity_id": entity}, "left": left, "target": target,
            **flags}


def _record(**over):
    rec = {"restores": [_restore()], "undoable": True,
           "stopped_at": NOW - 600, "reason": "phase L1", "draw_a": 10.0,
           "phases": 3, "failures": 0, "next_try_at": 0.0,
           "handed_back_at": 0.0, "left_off": False, "done": [],
           "confirmed": False}
    rec.update(over)
    return rec


class TestMergeStop:
    def test_a_stop_long_after_a_hand_back_starts_a_new_record(self):
        old = _record(handed_back_at=NOW - ghb.RETRIP_WINDOW_S - 60,
                      failures=2, restores=[], done=[_restore()])
        new = _record(stopped_at=NOW, reason="phase L3")

        out = ghb.merge_stop(old, new, now=NOW)

        assert out["failures"] == 0, "an old hand-back that held is no re-trip"
        assert out["reason"] == "phase L3"
        assert out["stopped_at"] == NOW

    def test_a_re_trip_with_nothing_left_to_undo_takes_the_new_restores(self):
        old = _record(handed_back_at=NOW - 60, restores=[], done=[])
        new = _record(stopped_at=NOW, undoable=True)

        out = ghb.merge_stop(old, new, now=NOW)

        assert out["failures"] == 1, "within the window: a failed hand-back"
        assert out["restores"] == new["restores"]
        assert out["undoable"] is True


def _snapshot(mode, margins, topology="grid_only", inverter=None):
    return {"mode": mode, "topology": topology, "phase_count": 3,
            "grid": {p: {"margin_a": m} for p, m in margins.items()},
            "inverter": inverter if inverter is not None else {}}


ROOMY = _snapshot("enforcing_armed", {"l1": 17.0, "l2": 18.0, "l3": 18.0})


class TestGuardAllows:
    def test_a_snapshot_that_is_no_table_has_no_margins(self):
        assert ghb._phase_margins("broken") is None

    def test_a_grid_reading_answers_when_the_inverter_lane_is_empty(self):
        snap = _snapshot("enforcing_armed",
                         {"l1": 17.0, "l2": 18.0, "l3": 18.0},
                         topology="hybrid_load_port", inverter={})
        assert ghb.guard_allows(snap, 10.0) == (True, "room")

    def test_a_phase_without_a_margin_blocks_an_enforcing_guard(self):
        snap = _snapshot("enforcing_armed",
                         {"l1": 17.0, "l2": None, "l3": 18.0})
        assert ghb.guard_allows(snap, 10.0) == (
            False, "guard_reading_incomplete")


class TestTargetsMet:
    def test_nothing_restored_cannot_be_judged(self):
        assert ghb._targets_met({"done": []}, {}) is None

    def test_every_restored_entity_reads_what_was_written(self):
        rec = {"done": [_restore(), _restore("number.box", 6.0, 16.0)]}
        states = {"switch.box": "on", "number.box": "16.0"}
        assert ghb._targets_met(rec, states) is True

    def test_one_entity_that_reads_otherwise_is_a_no(self):
        rec = {"done": [_restore(), _restore("number.box", 6.0, 16.0)]}
        states = {"switch.box": "unavailable", "number.box": "8"}
        assert ghb._targets_met(rec, states) is False

    def test_an_entity_that_cannot_be_read_is_not_a_yes(self):
        rec = {"done": [_restore()]}
        assert ghb._targets_met(rec, {"switch.box": "unavailable"}) is None


def _plan(records, states, *, facts=None, snapshot=ROOMY):
    facts = facts if facts is not None else {
        cid: {"yielded": True, "priority": 1} for cid in records}
    return ghb.plan(records, now=NOW, snapshot=snapshot, facts=facts,
                    states=states)


class TestPlan:
    def test_a_stop_sem_saw_land_that_cannot_be_read_now_waits(self):
        rec = _record(restores=[_restore(seen_left=True)])
        verdict = _plan({"box": rec}, {"switch.box": "unavailable"})
        assert verdict["why"] == {"box": "state_unknown"}
        assert verdict["hand_back"] is None and verdict["drop"] == {}

    def test_a_restored_entity_somebody_changed_ends_the_record(self):
        done = _restore("number.box", 6.0, 16.0, seen_target=True)
        rec = _record(restores=[_restore()], done=[done])
        verdict = _plan({"box": rec},
                        {"switch.box": "off", "number.box": "10"})
        assert verdict["drop"] == {"box": "changed_by_other"}

    def test_a_charger_left_off_stays_off_and_says_so(self):
        rec = _record(left_off=True)
        verdict = _plan({"box": rec}, {"switch.box": "off"})
        assert verdict["why"] == {"box": "left_off"}
        assert verdict["hand_back"] is None
        assert verdict["give_up"] == []

    def test_a_stop_that_cannot_be_undone_is_given_up(self):
        rec = _record(undoable=False)
        verdict = _plan({"box": rec}, {"switch.box": "off"})
        assert verdict["give_up"] == ["box"]
        assert verdict["why"] == {"box": "cannot_undo"}

    def test_the_second_charger_waits_for_the_first_to_show(self):
        first = _record(handed_back_at=NOW - 30, restores=[],
                        done=[_restore("switch.first")])
        second = _record(restores=[_restore("switch.second")])
        verdict = _plan(
            {"first": first, "second": second},
            {"switch.first": "on", "switch.second": "off"},
            facts={"first": {"yielded": True, "drawing": True},
                   "second": {"yielded": True, "priority": 2}})
        assert verdict["hand_back"] is None
        assert verdict["why"]["second"] == "waiting_for_previous"
        assert verdict["confirm"] == ["first"]


# ── guard_hand_back: the coordinator's side ───────────────────────────────

class _States:
    def __init__(self, init=None, error=None):
        self.values = dict(init or {})
        self.error = error

    def get(self, entity_id):
        if self.error is not None:
            raise self.error
        if entity_id not in self.values:
            return None
        return SimpleNamespace(state=self.values[entity_id])


class _Dev(ControllableDevice):
    async def activate(self, w):
        return 0.0

    async def deactivate(self):
        return None

    async def adjust_power(self, w):
        return 0.0


def _device(hass, cid="box", ledger=()):
    dev = _Dev.__new__(_Dev)
    dev.hass = hass
    dev.device_id, dev.name = cid, "Garage box"
    dev.observer_mode = False
    dev.external_yield = False
    dev.command_ledger = [dict(e) for e in ledger]
    return dev


def _coord(states=None, *, devices=None, **over):
    hass = MagicMock()
    hass.states = states or _States()
    hass.services.async_call = AsyncMock()
    coord = SimpleNamespace(
        hass=hass, _ev_devices={}, _ev_device=None, _observer_mode=False,
        _phase_guard_snapshot=ROOMY)
    for cid in devices or ():
        coord._ev_devices[cid] = _device(hass, cid)
    for key, value in over.items():
        setattr(coord, key, value)
    return coord


def _hand_adapter(dev, phases=3):
    return SimpleNamespace(_device=dev, phases=phases, voltage=230,
                           min_current_a=6)


def test_a_charger_without_a_priority_is_judged_last():
    coord = SimpleNamespace()        # no priority lookup at all
    ghb.note_facts(coord, "box", SimpleNamespace(power_w=1200.0), yielded=True)
    assert coord._hand_back_facts["box"] == {
        "car_absent": False, "yielded": True, "priority": 999,
        "drawing": True}


class TestNoteGuardStop:
    def test_a_stop_that_changed_nothing_makes_no_record(self):
        coord = _coord(_States({"switch.box": "off"}))
        dev = _device(coord.hass, ledger=[
            _sent("switch", "turn_off", "off")])

        changed = ghb.note_guard_stop(
            coord, "box", _hand_adapter(dev),
            SimpleNamespace(power_w=6900.0), "phase L1", now=NOW)

        assert changed is False
        assert not getattr(coord, "_guard_stops", {})

    def test_a_state_that_cannot_be_read_still_records_the_stop(self):
        coord = _coord(_States(error=RuntimeError("gone")))
        dev = _device(coord.hass, ledger=[
            _sent("switch", "turn_off", "on")])

        changed = ghb.note_guard_stop(
            coord, "box", _hand_adapter(dev),
            SimpleNamespace(power_w=6900.0), "phase L1", now=NOW)

        assert changed is True
        rec = coord._guard_stops["box"]
        assert rec["restores"][0]["target"] == "on"
        assert "seen_left" not in rec["restores"][0]
        assert rec["draw_a"] == 10.0          # 6900 W over 3 x 230 V

    def test_a_phase_reader_that_raises_falls_back_to_the_chargers_phases(
        self,
    ):
        def _legs(cid, dev, draw_w):
            raise RuntimeError("no per-phase reading")
        coord = _coord(_States({"switch.box": "on"}),
                       _charger_leg_phases=_legs)
        dev = _device(coord.hass, ledger=[_sent("switch", "turn_off", "on")])

        ghb.note_guard_stop(
            coord, "box", _hand_adapter(dev, phases=1),
            SimpleNamespace(power_w=2300.0), "phase L1", now=NOW)

        rec = coord._guard_stops["box"]
        assert rec["phases"] == 1
        assert rec["draw_a"] == 10.0          # 2300 W on one phase

    def test_phases_that_are_no_number_count_as_three(self):
        coord = _coord(_States({"switch.box": "on"}))
        dev = _device(coord.hass, ledger=[_sent("switch", "turn_off", "on")])

        ghb.note_guard_stop(
            coord, "box", _hand_adapter(dev, phases="all"),
            SimpleNamespace(power_w=6900.0), "phase L1", now=NOW)

        assert coord._guard_stops["box"]["phases"] == 3


def test_a_lowering_with_a_switch_in_it_is_judged_on_its_current_only(
    freezer,
):
    from homeassistant.util import dt as dt_util

    now = dt_util.utcnow().timestamp()
    coord = _coord()
    coord._guard_stops = {"box": _record(
        lowered=True, stopped_at=now - 3600,
        restores=[_restore(left="off"),
                  _restore("number.box", 9.0, 14.0, seen_left=True)])}

    # the box still reads SEM's 9 A: nothing holds the next lowering
    assert ghb.lower_held(coord, "box", "9") is False
    # it reads 14 A again: the other app set it, SEM holds off
    assert ghb.lower_held(coord, "box", "14") is True
    assert coord._guard_lower_fought["box"] == pytest.approx(now)


class TestRunStep:
    async def test_an_entry_that_is_no_record_is_thrown_out(self):
        coord = _coord(devices=["box"])
        coord._guard_stops = {"junk": "not a record"}

        await ghb.run_step(coord, now=NOW)

        assert coord._guard_stops == {}

    async def test_states_that_cannot_be_read_make_it_wait(self):
        coord = _coord(_States(error=RuntimeError("gone")), devices=["box"])
        coord._guard_stops = {"box": _record(
            restores=[_restore(seen_left=True)])}
        coord._hand_back_facts = {"box": {"yielded": True, "priority": 1}}

        await ghb.run_step(coord, now=NOW)

        assert coord._guard_hand_back_why == {"box": "state_unknown"}
        coord.hass.services.async_call.assert_not_awaited()

    async def test_a_damaged_record_leaves_every_charger_off(self, caplog):
        coord = _coord(_States({"switch.box": "off"}), devices=["box", "two"])
        coord._guard_stops = {
            "box": _record(restores=["not a restore"]),
            "two": _record(restores=[_restore("switch.two")]),
        }

        with caplog.at_level(logging.WARNING, logger=ghb.__name__):
            changed = await ghb.run_step(coord, now=NOW)

        assert changed is True
        assert all(r["left_off"] for r in coord._guard_stops.values())
        assert "a stored record is damaged" in caplog.text
        coord.hass.services.async_call.assert_not_awaited()

    async def test_a_lowered_current_the_other_app_set_again_holds_sem_off(
        self, caplog,
    ):
        done = _restore("number.box", 9.0, 14.0, seen_target=True)
        coord = _coord(_States({"number.box": "11"}), devices=["box"])
        coord._guard_stops = {"box": _record(
            lowered=True, restores=[], done=[done])}
        coord._hand_back_facts = {"box": {"yielded": True, "priority": 1}}

        with caplog.at_level(logging.WARNING, logger=ghb.__name__):
            changed = await ghb.run_step(coord, now=NOW)

        assert changed is True
        assert coord._guard_stops == {}
        assert coord._guard_lower_fought == {"box": NOW}
        assert "set its current again" in caplog.text

    async def test_the_only_charger_of_an_old_install_is_found(self):
        hass = MagicMock()
        hass.states = _States({"switch.box": "off"})
        hass.services.async_call = AsyncMock()
        single = _device(hass)
        coord = SimpleNamespace(
            hass=hass, _ev_devices={}, _ev_device=single,
            _observer_mode=False, _phase_guard_snapshot=ROOMY,
            _guard_stops={"box": _record(left_off=True, failures=4)},
            _hand_back_facts={"box": {"yielded": True, "priority": 1}})

        await ghb.run_step(coord, now=NOW)

        # the record stays (the charger exists) and its Repair names it
        assert "box" in coord._guard_stops
        assert ghb._charger_name(coord, "box") == "Garage box"


class TestRepair:
    async def test_the_repair_is_raised_once_and_cleared_with_the_record(
        self, hass,
    ):
        from homeassistant.helpers import issue_registry as ir
        from custom_components.solar_energy_management.const import DOMAIN

        states = _States({"switch.box": "off"})
        coord = SimpleNamespace(
            hass=hass, _ev_devices={"box": _device(hass)}, _ev_device=None,
            _observer_mode=False, _phase_guard_snapshot=ROOMY,
            _guard_stops={"box": _record(left_off=True, failures=4)},
            _hand_back_facts={"box": {"yielded": True, "priority": 1}})
        # the step reads states through the coordinator's hass
        for entity, value in states.values.items():
            hass.states.async_set(entity, value)
        registry = ir.async_get(hass)

        await ghb.run_step(coord, now=NOW)
        issue = registry.async_get_issue(DOMAIN, "guard_left_off_box")
        assert issue is not None
        assert issue.translation_placeholders == {
            "charger": "Garage box", "tries": "4"}

        # raised once: a second cycle does not create it again
        registry.async_delete(DOMAIN, "guard_left_off_box")
        await ghb.run_step(coord, now=NOW + 30)
        assert registry.async_get_issue(DOMAIN, "guard_left_off_box") is None
        assert coord._guard_hand_back_repairs == {"box"}

        # the car is unplugged: the record ends and the Repair may come again
        coord._hand_back_facts["box"]["car_absent"] = True
        await ghb.run_step(coord, now=NOW + 60)
        assert coord._guard_stops == {}
        assert coord._guard_hand_back_repairs == set()

    def test_without_home_assistant_no_repair_is_raised_or_cleared(self):
        coord = SimpleNamespace(hass=None, _guard_hand_back_repairs={"box"})
        ghb._raise_repair(coord, "two", {"failures": 4})
        assert coord._guard_hand_back_repairs == {"box"}
        ghb._clear_repair(coord, "box")
        assert coord._guard_hand_back_repairs == {"box"}

    def test_a_repair_that_cannot_be_created_is_tried_again(
        self, monkeypatch, caplog,
    ):
        from homeassistant.helpers import issue_registry as ir

        def _refuse(*args, **kwargs):
            raise RuntimeError("registry not loaded")
        monkeypatch.setattr(ir, "async_create_issue", _refuse)
        coord = SimpleNamespace(hass=MagicMock(), _ev_devices={})

        with caplog.at_level(logging.DEBUG, logger=ghb.__name__):
            ghb._raise_repair(coord, "box", {"failures": 4})

        assert coord._guard_hand_back_repairs == set()
        assert "guard_left_off" in caplog.text


class _Frozen:
    """A coordinator stand-in that takes no new attribute."""

    __slots__ = ()


class TestStore:
    def test_the_failure_count_survives_a_restart(self):
        coord = SimpleNamespace(
            _guard_stops={"box": _record(failures=2)},
            _guard_failures={"box": 2, "two": 0},
            _guard_lower_fought={"box": NOW})

        blob = ghb.to_store(coord)
        assert blob["_failures"] == {"box": 2}

        fresh = SimpleNamespace()
        ghb.from_store(fresh, blob)
        assert fresh._guard_failures == {"box": 2}
        assert fresh._guard_stops["box"]["failures"] == 2
        assert fresh._guard_lower_fought == {"box": NOW}

    def test_a_stored_failure_count_that_is_no_table_is_ignored(self):
        fresh = SimpleNamespace()
        ghb.from_store(fresh, {"_failures": "many"})
        assert getattr(fresh, "_guard_failures", {}) == {}
        assert fresh._guard_stops == {}

    def test_a_coordinator_that_takes_no_attribute_still_gets_an_answer(self):
        assert ghb._failures(_Frozen()) == {}
        assert ghb._last_drop(_Frozen()) == {}
