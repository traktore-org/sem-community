"""#1494 — a go-e set to "Force 1-phase" showed "2 phase(s) (believed)".

@lostcontrol's go-e reads one phase on its phase switch
(``select.goe_333972_psm`` = ``1``), phase mode Auto, configured for three.
SEM guesses the phases from the car's draw over the amps. Three holes let
that guess say 2 on a box that can only carry one, and keep it:

1. The 20 % one-phase tolerance (#1412) counted only SEM's own belief, not
   the charger's setting. After a restart, or once a 2 was held, a one-phase
   draw on a grid above 230 V (6 A × 245 V = 1470 W, 6.5 % over 230 V) read
   2 on every cycle.
2. The draw was divided by THIS cycle's new amps while the power (a median
   of three reads) still showed the old ones: 10 A → 6 A read 2, and
   16 A → 6 A read 3, on a box set to one phase.
3. A 2 is no count a charger is set to, but once a draw said it the switch
   was no longer read: the 2 stayed after the car stopped. SEM then priced
   the configured three, and the night return (it needs one phase) never
   came.

The charger is the #1475 go-e model: a select whose state follows writes.
"""
from __future__ import annotations

import asyncio

import pytest

from custom_components.solar_energy_management.coordinator import ev_control
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision, ChargerIntent, ChargerPower,
)
from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
    SETTLE_S,
)
from custom_components.solar_energy_management.coordinator.ev_phases import (
    ONE_PHASE_DRAW_TOLERANCE, active_phases, estimate_active_phases,
)

from .test_1475_phase_set_on_the_charger import _host, _idle, _owed

V230 = 230.0
HIGH_GRID_V = 245.0        # a French grid on a sunny afternoon


def _sun(amps):
    """A sun charge at ``amps`` (not a grid charge: the day planner runs)."""
    return ChargerDecision(
        charger_id="c1", mode="min_plus_solar",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=amps,
        budget_w=amps * V230, reason="surplus")


def _cp(power_w=0.0, charging=False, connected=True):
    return ChargerPower(charger_id="c1", power_w=power_w,
                        connected=connected, charging=charging)


def _tick(h, decision, cp, t, setpoint_a=0, night=False):
    return asyncio.run(h._phase_switch_tick(
        "c1", h.cfg, decision, cp, t, setpoint_a=setpoint_a,
        is_night=night, source_code=decision.reason_code))


def _active(h):
    return active_phases(h.cfg, h._phase_believed.get("c1"),
                         h._phase_capable.get("c1", False))


def _one_phase_w(amps, volts=HIGH_GRID_V):
    return float(amps) * volts


# ── the estimate itself ──────────────────────────────────────────────────

class TestTheEstimate:

    def test_a_high_grid_reads_two_without_the_hint(self):
        """The bare estimate cannot tell: 6.5 % over one phase reads 2."""
        assert estimate_active_phases(_one_phase_w(6), 6, V230) == 2

    def test_a_charger_known_on_one_phase_reads_one(self):
        assert estimate_active_phases(
            _one_phase_w(6), 6, V230, one_phase=True) == 1

    def test_past_the_tolerance_it_still_reads_more(self):
        """A draw one phase cannot carry is not hidden: two phases' worth
        reads 2, three phases' worth reads 3."""
        over = 6 * V230 * (ONE_PHASE_DRAW_TOLERANCE + 0.05)
        assert estimate_active_phases(over, 6, V230, one_phase=True) == 2
        assert estimate_active_phases(
            6 * 2 * V230, 6, V230, one_phase=True) == 2
        assert estimate_active_phases(
            6 * 3 * V230, 6, V230, one_phase=True) == 3

    def test_the_hint_never_raises_a_count(self):
        assert estimate_active_phases(1380.0, 6, V230, one_phase=True) == 1
        assert estimate_active_phases(300.0, 6, V230, one_phase=True) is None


# ── 1. the setting gives the tolerance ───────────────────────────────────

class TestTheSettingKeepsOnePhase:

    def test_a_restart_mid_charge_reads_one(self):
        """Nothing known after a restart, the car draws 6 A on a 245 V grid.
        Before: the draw came first and read 2, and the switch was never
        read again. Now the box's one-phase setting gives the tolerance."""
        h = _host(psm="1")
        _tick(h, _sun(6), _cp(_one_phase_w(6), True), 0.0)
        assert h._phase_believed["c1"] == 1
        assert _active(h) == 1

    def test_a_held_two_does_not_stay_on_a_steady_charge(self):
        """A 2 already held (from any cause): each steady one-phase draw on
        a 245 V grid read 2 again, because the tolerance asked only for a
        belief of 1."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        h._phase_believed["c1"] = 2
        _tick(h, _sun(6), _cp(_one_phase_w(6), True), 10.0)
        assert h._phase_believed["c1"] == 1

    def test_a_box_set_to_three_is_not_helped(self):
        """The hint is the setting's: on a box set to three, a draw a bit
        over one phase is the ambiguous 2 it always was (a three-phase car
        that draws less than offered)."""
        h = _host(psm="2")
        _tick(h, _sun(6), _cp(_one_phase_w(6), True), 0.0)
        assert h._phase_believed["c1"] == 2

    def test_a_box_that_does_not_take_its_setting_still_reads_three(self):
        """(#804) A box set to one that draws on three: the draw wins."""
        h = _host(psm="1")
        _tick(h, _sun(8), _cp(8 * 3 * V230, True), 0.0)
        assert h._phase_believed["c1"] == 3


# ── 2. the draw is read at the amps it was drawn at ──────────────────────

class TestTheDrawIsReadAtItsOwnAmps:

    def test_a_step_down_does_not_read_two(self):
        """The power median still shows 10 A for two cycles after SEM sets
        6 A. Before: 2300 W / 6 A read 2 on a box set to one."""
        h = _host(psm="1")
        _tick(h, _sun(10), _cp(10 * V230, True), 0.0, setpoint_a=10)
        _tick(h, _sun(10), _cp(10 * V230, True), 10.0, setpoint_a=10)
        assert h._phase_believed["c1"] == 1
        # the command changes this cycle; the box still runs 10 A
        _tick(h, _sun(6), _cp(10 * V230, True), 20.0, setpoint_a=10)
        assert h._phase_believed["c1"] == 1
        # 6 A was written; the median still holds the old draw
        _tick(h, _sun(6), _cp(10 * V230, True), 30.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 1
        # the median caught up
        _tick(h, _sun(6), _cp(6 * V230, True), 40.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 1

    def test_a_big_step_down_does_not_read_three(self):
        """16 A → 6 A: 3680 W / 6 A read 3 — and a three on a box set to
        one counted toward "the switch did not take"."""
        h = _host(psm="1")
        _tick(h, _sun(16), _cp(16 * V230, True), 0.0, setpoint_a=16)
        _tick(h, _sun(6), _cp(16 * V230, True), 10.0, setpoint_a=16)
        _tick(h, _sun(6), _cp(16 * V230, True), 20.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 1
        assert (h._phase_contradictions["c1"].get("count") or 0) == 0

    def test_a_steady_setpoint_is_measured(self):
        """Steady amps still measure: a real three-phase draw is seen."""
        h = _host(psm="1")
        _tick(h, _sun(8), _cp(8 * 3 * V230, True), 0.0, setpoint_a=8)
        _tick(h, _sun(8), _cp(8 * 3 * V230, True), 10.0, setpoint_a=8)
        assert h._phase_believed["c1"] == 3

    def test_after_the_stand_the_draw_is_measured_again(self):
        """The wait ends: once the new setpoint stood a cycle, a draw that
        says another count is taken (review: a wait that never reopened
        passed every other test here). No clear setting, so only the draw
        speaks."""
        h = _host(psm="0")
        _tick(h, _sun(10), _cp(10 * V230, True), 0.0, setpoint_a=10)
        assert h._phase_believed["c1"] == 1
        _tick(h, _sun(6), _cp(10 * V230, True), 10.0, setpoint_a=10)
        _tick(h, _sun(6), _cp(10 * V230, True), 20.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 1, "held while the amps move"
        _tick(h, _sun(6), _cp(6 * 3 * V230, True), 30.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 3

    def test_a_step_is_read_at_the_setpoint_that_stood(self):
        """The command changes this cycle, but the draw was taken at the
        setpoint that stood: it is divided by that."""
        h = _host(psm="0")
        _tick(h, _sun(10), _cp(10 * V230, True), 0.0, setpoint_a=10)
        _tick(h, _sun(6), _cp(10 * 3 * V230, True), 10.0, setpoint_a=10)
        assert h._phase_believed["c1"] == 3

    def test_a_clamped_setpoint_is_still_measured(self):
        """The device clamps 10 A to 8 A (an entity's range, a hardware
        maximum): the setpoint never equals the command. The box draws on
        three; it must still be seen (review: a wait on "setpoint equals
        command" never measured such a charger)."""
        h = _host(psm="0")
        _tick(h, _sun(10), _cp(8 * V230, True), 0.0, setpoint_a=8)
        assert h._phase_believed["c1"] == 1
        _tick(h, _sun(10), _cp(8 * 3 * V230, True), 10.0, setpoint_a=8)
        assert h._phase_believed["c1"] == 3

    def test_a_stop_by_sem_waits_like_a_change(self):
        """SEM's stop zeroes the setpoint; the next start is read against
        its command only once its setpoint stood (review)."""
        h = _host(psm="0")
        _tick(h, _sun(16), _cp(16 * V230, True), 0.0, setpoint_a=16)
        assert h._phase_believed["c1"] == 1
        # zeroed by a stop, the median still shows 16 A: before, 3680 W
        # against the new 6 A read 3
        _tick(h, _sun(6), _cp(16 * V230, True), 10.0, setpoint_a=0)
        assert h._phase_believed["c1"] == 1

    def test_a_charger_without_a_setpoint_is_read_as_before(self):
        """Always 0 (no current SEM wrote, observer mode): the command."""
        h = _host(psm="0")
        _tick(h, _sun(6), _cp(6 * 3 * V230, True), 0.0)
        _tick(h, _sun(6), _cp(6 * 3 * V230, True), 10.0)
        assert h._phase_believed["c1"] == 3

    def test_the_first_cycle_after_a_restart_is_measured(self):
        """No setpoint seen before (a restart): the one in effect counts."""
        h = _host(psm="2")
        _tick(h, _sun(16), _cp(16 * V230, True), 0.0, setpoint_a=16)
        assert h._phase_believed["c1"] == 1

    def test_full_power_waits_for_its_setpoint_too(self):
        """Always max is read against the setpoint in effect (#1008): one
        that just moved waits a cycle like any other."""
        h = _host(psm="1")
        full = ChargerDecision(
            charger_id="c1", mode="always_max",
            intent=ChargerIntent.CHARGE_MAX, commanded_amps=0,
            budget_w=0.0, reason="always_max")
        _tick(h, full, _cp(16 * V230, True), 0.0, setpoint_a=16)
        assert h._phase_believed["c1"] == 1
        # 16 → 6 A written; the median still holds 16 A
        _tick(h, full, _cp(16 * V230, True), 10.0, setpoint_a=6)
        assert h._phase_believed["c1"] == 1


# ── 3. at rest, a 2 gives way to a box set to one ────────────────────────

class TestATwoDoesNotOutliveTheDraw:

    def _held_two(self, psm="1"):
        """A box set to one with a 2 a draw left (the reporter's card)."""
        h = _host(psm=psm)
        _tick(h, _idle(), _cp(), 0.0)
        h._phase_believed["c1"] = 2
        ev_control._phase_state(h, "_phase_belief_read").pop("c1", None)
        return h

    def test_at_rest_the_setting_is_read_again(self):
        """The reporter's card: 0 W, "2 phase(s) (believed)" on a box set
        to one. Before: the 2 stayed, the charge was priced on three."""
        h = self._held_two()
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed["c1"] == 1
        assert _active(h) == 1

    def test_the_night_return_comes(self):
        """With the 2, ``_one_phase_is_sems`` (believed == 1) said no, and
        the night charge ran on the box's one phase."""
        h = self._held_two()
        _owed(h)
        t = 10.0
        while t <= 70.0:
            _tick(h, _idle(), _cp(), t, night=True)
            t += 10.0
        assert h.writes == ["2"], "back to three before the night block"
        while t <= 80.0 + SETTLE_S + 30:
            _tick(h, _idle(), _cp(), t, night=True)
            t += 10.0
        assert h._phase_believed["c1"] == 3

    def test_while_drawing_the_draw_decides(self):
        """A draw of two phases' worth on a box set to one is kept while it
        lasts: it is the only sign of a box that ignores its setting."""
        h = self._held_two()
        _tick(h, _sun(6), _cp(6 * 2 * V230, True), 10.0)
        assert h._phase_believed["c1"] == 2

    def test_a_box_set_to_three_keeps_its_two(self):
        """On a box set to three, a 2 is a measured car (two phases, or a
        three-phase car under its offer): left as it was."""
        h = self._held_two(psm="2")
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed["c1"] == 2

    def test_a_three_is_not_replaced(self):
        """A 3 on a box set to one is a box that did not take its setting
        (#804): the reading does not overwrite it."""
        h = self._held_two()
        h._phase_believed["c1"] = 3
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed["c1"] == 3

    @pytest.mark.parametrize("state", ["0", "unavailable"])
    def test_an_unclear_reading_keeps_the_two(self, state):
        h = self._held_two(psm=state)
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed["c1"] == 2


# ── review: a held estimate is no proof, a lagging setting no word ───────

class TestWhatTheWaitDoesNotSay:

    def test_a_late_report_is_not_called_not_switched_while_amps_move(self):
        """(#1015) A box set by current, switched to one; its cloud report
        still says three. The car draws on one phase. A cycle whose draw
        waits for steady amps measured nothing: before the review it read
        as "no proof", so the stale report won — believed three, "not
        switched", a stop and a second switch."""
        from . import test_1015_phases_by_current as T
        h, box = T._host(), T._Box()
        t = T._switch_to_one(h, box)
        t += SETTLE_S + 5
        T._tick(h, box, T._amps(), T._cp(0.0, charging=False), t)
        assert h._phase_believed["c1"] == 1
        box.readback = 3                        # the report lags
        steps = [(6, 0.0, 6)] + [(6, 1380.0, 6)] * 6 + [
            (8, 1380.0, 6), (8, 1380.0, 8), (8, 1840.0, 8)]
        for amps, power, setpoint in steps:
            t += 10.0
            d = asyncio.run(h._phase_switch_tick(
                "c1", h.cfg, T._amps(amps),
                T._cp(power, charging=power > 0), t,
                setpoint_a=setpoint, device=box))
            assert d.intent is ChargerIntent.CHARGE_AT_AMPS, t
        assert h._phase_believed["c1"] == 1
        assert h._phase_contradictions["c1"]["count"] == 0
        assert box.switched == [1], "no second switch"

    def test_a_setting_that_has_not_shown_sems_three_gives_no_one_phase(self):
        """SEM switched to three; the select still shows one. A draw a bit
        over one phase is then no one-phase draw: the old setting says
        nothing about now (review)."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        h._phase_contradictions = {"c1": {
            "target": 3, "count": 0, "last_asserted": 3, "asserted_at": 0.0}}
        h._phase_believed["c1"] = 3
        _tick(h, _sun(6), _cp(_one_phase_w(6), True), 10.0)
        assert h._phase_believed["c1"] == 2

    def test_at_rest_a_lagging_setting_does_not_undo_sems_three(self):
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        h._phase_contradictions = {"c1": {
            "target": 3, "count": 0, "last_asserted": 3, "asserted_at": 0.0}}
        h._phase_believed["c1"] = 2
        ev_control._phase_state(h, "_phase_belief_read").pop("c1", None)
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed["c1"] == 2


# ── the card's live count ────────────────────────────────────────────────

def test_the_card_reads_one_phase_like_the_tick():
    """The card's live count (``charger_<id>_active_phases``) is the same
    estimate; it reads one phase on a 245 V grid once SEM believes one.
    The estimate's own rule is pinned in ``TestTheEstimate``."""
    import ast
    import inspect

    from custom_components.solar_energy_management.coordinator import (
        coordinator as coordinator_mod,
    )
    tree = ast.parse(inspect.getsource(coordinator_mod))
    found = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "estimate_active_phases"):
            found.append({kw.arg for kw in node.keywords})
    assert found, "the card's estimate moved: find it again"
    assert all("one_phase" in kws for kws in found), (
        "every estimate in the coordinator passes the one-phase hint")
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and getattr(node.func, "id", None) == "estimate_active_phases"):
            hint = next(kw.value for kw in node.keywords
                        if kw.arg == "one_phase")
            assert not isinstance(hint, ast.Constant)
            assert "_phase_believed" in ast.unparse(hint), (
                "the card's hint is SEM's own belief of one phase")
