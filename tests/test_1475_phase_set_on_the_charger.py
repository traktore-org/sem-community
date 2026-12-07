"""#1475 — in phase mode Auto, SEM ignored the phase the charger is set to.

@lostcontrol's go-e read "Force 1-phase" on its phase switch
(``select.goe_333972_psm``: ``0`` its own auto, ``1`` one phase, ``2``
three), while SEM believed three. Two holes:

1. Nothing known — after a restart, an unplug, an hour unseen — the belief
   was the configured count (3), not what the switch reads. A one phase SEM
   wrote before a restart stayed on the box, and the charge was sized for
   three.
2. At night SEM switched back up only a one phase it had set itself this
   plug-in. A one phase the switch reads was left alone, so a night charge
   ran at a third of the power the plan counted on. By day the planner
   already switched such a charger up.

Now the switch's own reading (or the per-phase limit a box reports, #1015)
is the belief when nothing is known and it differs from the configured
count, and in Auto a charger that reads one phase is SEM's to move back to
three when the night needs it. A one-phase CAR (the switch reads three) and
a manual phase mode stay as they were.

The charger is a go-e model at the tick: a select whose state follows SEM's
writes.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    ev_control,
    reason_codes as RC,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision, ChargerIntent, ChargerPower,
)
from custom_components.solar_energy_management.coordinator.ev_phase_sequencer import (
    SETTLE_S, STOP_WAIT_S,
)
from custom_components.solar_energy_management.coordinator.ev_phases import (
    ONE_PHASE_CAR_CYCLES, PHASE_BELIEF_ABSENCE_S, active_phases,
)

PSM = "select.goe_333972_psm"
OPTIONS = ["0", "1", "2"]          # go-e: its own auto, one phase, three


def _host(psm="1", options=None, **cfg_over):
    from ._phase_seam import bind_tick  # (#1462) the device's one seam
    h = SimpleNamespace()
    bind_tick(h)
    h._observer_mode = False
    h._surplus_controller = None
    h.config = {}
    h.psm = psm
    h.options = list(options or OPTIONS)
    h.writes = []

    def _get(eid):
        if eid == PSM:
            return SimpleNamespace(state=h.psm,
                                   attributes={"options": h.options})
        return None

    async def _call(domain, service, data, blocking=False):
        if data.get("entity_id") == PSM and service == "select_option":
            h.writes.append(data["option"])
            h.psm = data["option"]          # the box takes it

    h.hass = SimpleNamespace(
        states=SimpleNamespace(get=_get),
        services=SimpleNamespace(async_call=AsyncMock(side_effect=_call)),
    )
    h.cfg = {
        "id": "c1",
        "ev_phase_switch_entity": PSM,
        "ev_phase_switching_enabled": True,
        "phase_mode": "auto",
        "ev_phase_switch_value_1p": "1",
        "ev_phase_switch_value_3p": "2",
        "ev_voltage": 230, "ev_min_current": 6, "ev_max_current": 16,
        "ev_phases": 3,
    }
    h.cfg.update(cfg_over)
    return h


def _idle(budget=0.0):
    return ChargerDecision(
        charger_id="c1", mode="min_plus_solar", intent=ChargerIntent.IDLE,
        budget_w=budget, reason="idle")


def _amps(amps):
    return ChargerDecision(
        charger_id="c1", mode="min_plus_solar",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=amps,
        budget_w=0.0, reason="night top-up", reason_code=RC.CHARGER_TOP_UP)


def _cp(power_w=0.0, charging=False, connected=True):
    return ChargerPower(charger_id="c1", power_w=power_w,
                        connected=connected, charging=charging)


def _owed(h, kwh=8.0, hours=9.0):
    h._night_plan_per_charger = {
        "c1": SimpleNamespace(remaining_kwh=kwh, hours_to_deadline=hours)}


def _tick(h, decision, cp, t, night=False, legs=None, device=None):
    kw = {"device": device} if device is not None else {}
    return asyncio.run(h._phase_switch_tick(
        "c1", h.cfg, decision, cp, t, is_night=night,
        source_code=decision.reason_code, leg_phases=legs, **kw))


def _cycles(h, decision, cp, start, seconds, night=False, legs=None):
    t, out = start, []
    while t <= start + seconds:
        out.append(_tick(h, decision, cp, t, night=night, legs=legs))
        t += 10.0
    return out, t


def _active(h):
    return active_phases(h.cfg, h._phase_believed.get("c1"),
                         h._phase_capable.get("c1", False))


# ── 1. nothing known: the switch says what the charger is set to ─────────

class TestTheSwitchIsReadWhenNothingIsKnown:

    def test_the_reporters_box_set_to_one_phase_is_believed_on_one(self):
        """After a restart nothing is known. Before: the configured 3, and
        the next charge was sized for three on a box set to one."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") == 1
        assert _active(h) == 1
        assert h.writes == [], "a reading is no reason to write"

    def test_a_box_set_to_the_configured_count_stays_unknown(self):
        """Nothing changes where the reading agrees: the configured count
        is the answer, and the planner keeps its idle start (#1412)."""
        h = _host(psm="2")
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") is None
        assert _active(h) is None

    @pytest.mark.parametrize("state", ["0", "unavailable", "unknown", ""])
    def test_no_clear_reading_keeps_the_configured_count(self, state):
        """go-e's own auto (``0``) is neither value; a dark switch says
        nothing."""
        h = _host(psm=state)
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") is None

    def test_a_box_configured_for_one_set_to_three_is_believed_on_three(self):
        """The other way round is the costly one: amps sized for one phase
        draw three times the power on three."""
        h = _host(psm="2", ev_phases=1)
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") == 3

    def test_after_an_unplug_the_switch_is_read_again(self):
        """The belief ends with the plug-in (#1412); the switch is read
        again, not the configured count."""
        h = _host(psm="2")
        _tick(h, _amps(8), _cp(8 * 3 * 230.0, True), 0.0, night=True)
        assert h._phase_believed["c1"] == 3
        h.psm = "1"                       # changed in the go-e app
        gone = _cp(connected=False)
        _cycles(h, _idle(), gone, 10.0, 60.0)
        assert h._phase_believed.get("c1") == 1

    def test_set_back_to_three_in_the_app_it_is_unknown_again(self):
        """A belief read from the switch follows the switch: set to three
        in the go-e app, the charger is priced on three again, not on the
        one phase read before — one-phase amps on three draw three times
        the plan (review)."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed["c1"] == 1
        h.psm = "2"
        _tick(h, _idle(), _cp(), 10.0)
        assert h._phase_believed.get("c1") is None
        assert _active(h) is None
        h.psm = "1"                           # back to one phase
        _tick(h, _idle(), _cp(), 20.0)
        assert h._phase_believed["c1"] == 1
        h.psm = "unavailable"                 # an unclear reading keeps it
        _tick(h, _idle(), _cp(), 30.0)
        assert h._phase_believed["c1"] == 1

    def test_a_draw_that_agrees_keeps_following_the_switch(self):
        """Read one phase, a charge draws on one: then three is set in the
        app. Still followed, not priced on one phase (second review)."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        sun = ChargerDecision(
            charger_id="c1", mode="solar_only",
            intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=16,
            budget_w=3680.0, reason="surplus")
        _tick(h, sun, _cp(16 * 230.0, True), 10.0)
        assert h._phase_believed["c1"] == 1
        assert h._phase_switch_states["c1"] == "idle"
        h.psm = "2"
        _tick(h, _idle(), _cp(), 20.0)
        assert h._phase_believed.get("c1") is None

    def test_a_draw_that_disagrees_ends_the_reading(self):
        """Read one phase, the draw says three (the select lags): the draw
        wins, and the old reading does not put one phase back."""
        h = _host(psm="1")
        _tick(h, _idle(), _cp(), 0.0)
        _tick(h, _amps(8), _cp(8 * 3 * 230.0, True), 10.0)
        assert h._phase_believed["c1"] == 3
        _cycles(h, _idle(), _cp(), 20.0, 60.0)
        assert h._phase_believed["c1"] == 3

    def test_a_switch_off_settles_and_a_late_reading_does_not_undo_it(self):
        """SEM's return goes out, then the charger is set to Off during the
        settle (#1407: it settles and keeps its belief). The select still
        shows one phase: that late reading does not undo SEM's switch."""
        h = _host(psm="1")
        _owed(h)

        async def _lagging(domain, service, data, blocking=False):
            h.writes.append(data["option"])      # the select shows it late

        h.hass.services.async_call = AsyncMock(side_effect=_lagging)
        _out, t = _cycles(h, _idle(), _cp(), 0.0, 20.0, night=True)
        assert h.writes == ["2"]
        off = ChargerDecision(charger_id="c1", mode="off",
                              intent=ChargerIntent.RELEASE, reason="off")
        _out, t = _cycles(h, off, _cp(), t, SETTLE_S + 20, night=True)
        assert h._phase_believed["c1"] == 3
        _cycles(h, _idle(), _cp(), t, 30.0)
        assert h._phase_believed["c1"] == 3

    def test_a_measured_belief_is_not_replaced_by_the_reading(self):
        """The draw said one phase on a box set to three (the car's one
        phase): the reading does not put three back while the car rests."""
        h = _host(psm="2")
        _tick(h, _amps(16), _cp(16 * 230.0, True), 0.0)
        assert h._phase_believed["c1"] == 1
        _cycles(h, _idle(), _cp(), 10.0, 60.0)
        assert h._phase_believed["c1"] == 1

    @pytest.mark.parametrize("state", ["1", "2"])
    def test_one_value_for_both_reads_as_nothing(self, state):
        """Both values saved as "2": the switch cannot tell one from three
        (review)."""
        h = _host(psm=state, ev_phase_switch_value_1p="2")
        assert ev_control._switch_setting(h, PSM, "2", "2") is None
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") is None

    def test_a_reading_is_no_failed_switch(self):
        """SEM set three earlier; the belief was dropped; the box now reads
        one (a restart of the box, its app). That is no switch the charger
        refused: it must not count toward "not taking", or the night return
        to three would be given up."""
        h = _host(psm="1")
        _owed(h)
        _out, t = _cycles(h, _idle(), _cp(), 0.0, SETTLE_S + 60, night=True)
        assert h.writes == ["2"] and h._phase_believed["c1"] == 3
        assert h._phase_contradictions["c1"]["last_asserted"] == 3
        # the box restarts on one phase; the tick does not look for an
        # hour (another system drove it): the belief is dropped
        h.psm = "1"
        t += PHASE_BELIEF_ABSENCE_S + 10
        _cycles(h, _idle(), _cp(), t, 30.0)            # by day: no return
        assert h._phase_believed["c1"] == 1
        assert h._phase_contradictions["c1"]["count"] == 0

    def test_a_label_saved_for_the_value_reads_as_its_option(self):
        """(#1039) A select value saved as its label reads as the option it
        lists, the same option a switch writes."""
        h = _host(psm="force_1", options=["auto", "force_1", "force_3"],
                  ev_phase_switch_value_1p="Force 1",
                  ev_phase_switch_value_3p="Force 3")
        _tick(h, _idle(), _cp(), 0.0)
        assert h._phase_believed.get("c1") == 1
        assert ev_control._switch_setting(
            h, PSM, "Force 1", "Force 3") == 1
        h.psm = "force_3"
        assert ev_control._switch_setting(
            h, PSM, "Force 1", "Force 3") == 3


# ── 2. the night: a charger set to one phase goes back to three ──────────

class TestTheNightMovesAOnePhaseItDidNotWrite:

    def test_at_rest_it_goes_back_to_three_before_the_block(self):
        """The reporter's night: the box reads one phase, energy is owed.
        Before: no write, and the night charge ran at a third."""
        h = _host(psm="1")
        _owed(h)
        _cycles(h, _idle(), _cp(), 0.0, 60.0, night=True)
        assert h.writes == ["2"]
        _cycles(h, _idle(), _cp(), 70.0, SETTLE_S + 30, night=True)
        assert h._phase_believed["c1"] == 3

    def test_the_night_is_sized_on_three(self):
        """The plan's arithmetic (``_phases_now``) counts on the phases the
        night will have, not the one phase the box reads now."""
        h = _host(psm="1")
        _owed(h)
        _tick(h, _idle(), _cp(), 0.0, night=True)
        assert ev_control._phases_now(h, h.cfg, 3) == 3

    def test_a_running_charge_on_one_phase_goes_up(self):
        """A grid charge that runs on the box's one phase and cannot reach
        its need there: stop, switch to three, settle."""
        h = _host(psm="1")
        _owed(h, kwh=30.0, hours=5.0)     # one phase gives ~18 kWh
        d = _tick(h, _amps(16), _cp(16 * 230.0, True), 0.0, night=True)
        assert d.intent is ChargerIntent.DISABLE, "stop before the switch"
        _tick(h, _amps(16), _cp(), 20.0, night=True)
        assert h.writes == ["2"]

    def test_nothing_owed_nothing_written(self):
        """(#1412) The night return waits for a grid block."""
        h = _host(psm="1")
        h._night_plan_per_charger = {}
        _cycles(h, _idle(), _cp(), 0.0, 600.0, night=True)
        assert h.writes == []
        assert ev_control._phases_now(h, h.cfg, 3) == 1

    def test_manual_one_phase_is_the_owners(self):
        h = _host(psm="1", phase_mode="1")
        _owed(h)
        _cycles(h, _idle(), _cp(), 0.0, 600.0, night=True)
        assert h.writes == []

    def test_a_one_phase_car_on_a_box_set_to_three_is_left_alone(self):
        """The switch reads three, one leg carries the charge: the car's
        own one phase. No switch is asked for, by night or by day."""
        h = _host(psm="2")
        _owed(h, kwh=30.0, hours=5.0)
        t = 0.0
        for _ in range(ONE_PHASE_CAR_CYCLES + 4):
            _tick(h, _amps(16), _cp(16 * 230.0, True), t, night=True,
                  legs=1)
            t += 10.0
        assert h.writes == []
        assert h._phase_switch_states["c1"] == "one_phase_car"
        assert ev_control._phases_now(h, h.cfg, 3) == 1
        # the box is then set to one phase (its app) and the car pauses:
        # still the car's one phase — nothing will switch, so the night is
        # not sized on three
        h.psm = "1"
        _cycles(h, _idle(), _cp(), t, 60.0, night=True)
        assert h.writes == []
        assert ev_control._phases_now(h, h.cfg, 3) == 1

    def test_a_box_that_does_not_take_three_gets_one_try(self):
        """The reading says one after the switch to three, and the draw
        shows one phase. One try, as for a one phase SEM set (the draw drops
        it); then the night is sized on the one phase it has (review)."""
        h = _host(psm="1")
        _owed(h)

        async def _deaf(domain, service, data, blocking=False):
            h.writes.append(data["option"])      # the box keeps one phase

        h.hass.services.async_call = AsyncMock(side_effect=_deaf)
        t = 0.0
        for _ in range(4):
            _out, t = _cycles(h, _idle(), _cp(), t, SETTLE_S + 30,
                              night=True)
            # the charge then shows one phase: a drawing cycle measures it
            _tick(h, _amps(16), _cp(16 * 230.0, True), t, night=True)
            t += STOP_WAIT_S
        assert h.writes == ["2"], h.writes
        _cycles(h, _idle(), _cp(), t, 30.0, night=True)
        assert ev_control._phases_now(h, h.cfg, 3) == 1

    def test_refused_writes_size_the_night_on_one_phase(self):
        """Every write to three is refused until SEM gives up: nothing will
        switch, so the plan is not sized on three (review)."""
        h = _host(psm="1")
        _owed(h)
        h.hass.services.async_call = AsyncMock(
            side_effect=RuntimeError("refused"))
        _cycles(h, _idle(), _cp(), 0.0, 4500.0, night=True)
        assert h._phase_switch_tries["c1"].get("gave_up")
        assert h.hass.services.async_call.await_count == 4
        assert ev_control._phases_now(h, h.cfg, 3) == 1

    def test_a_return_that_never_got_its_stop_sizes_the_night_on_one(self):
        """SEM set one phase by day; at night the switch up for a short
        charge never gets its stop and is given up ("not taking"). Nothing
        will switch, so between blocks the night is not sized on three
        (second review)."""
        h = _host(psm="1")
        _owed(h, kwh=30.0, hours=5.0)
        _tick(h, _idle(), _cp(), 0.0)
        h._phase_set_by_sem["c1"] = 1            # SEM's own, by day
        _cycles(h, _amps(16), _cp(16 * 230.0, True), 10.0,
                STOP_WAIT_S + 30, night=True)
        assert h._phase_switch_states["c1"] == "not_taking"
        assert h.writes == []
        _tick(h, _idle(), _cp(), STOP_WAIT_S + 60, night=True)
        assert ev_control._phases_now(h, h.cfg, 3) == 1

    def test_the_night_stays_three_through_the_settle(self):
        """The box reads three at once; the settle sets the belief a minute
        later. The plan's count must not drop to one in between (review)."""
        h = _host(psm="1")
        _owed(h)
        seen, t = [], 0.0
        while t <= SETTLE_S + 40:
            _tick(h, _idle(), _cp(), t, night=True)
            seen.append(ev_control._phases_now(h, h.cfg, 3))
            t += 10.0
        assert h.writes == ["2"]
        assert seen == [3] * len(seen), seen


# ── 3. a box set by one current per phase (#1015) ───────────────────────

class _Box:
    """A charger whose phases are set by one current per phase; it reports
    the per-phase limit it took."""

    def __init__(self, readback):
        self.phase_service = "box.set_phase_currents"
        self.switched = []
        self.readback = readback

    async def switch_phases(self, phases):
        self.switched.append(phases)
        self.readback = phases
        return True

    def phase_readback(self):
        return self.readback


class TestTheSameForABoxSetByCurrent:

    def _host(self):
        h = _host()
        h.cfg.pop("ev_phase_switch_entity")
        h._phase_circuit_memo = {"c1": (0.0, None)}   # its own circuit
        return h

    def test_its_reported_one_phase_is_believed_and_moved_at_night(self):
        h, box = self._host(), _Box(readback=1)
        _owed(h)
        t = 0.0
        while t <= 60.0:
            _tick(h, _idle(), _cp(), t, night=True, device=box)
            t += 10.0
        assert box.switched == [3]

    def test_a_one_phase_car_on_a_box_that_reports_three(self):
        """The box reports three; one leg carries the charge. The car's own
        one phase is known without a switch SEM made first (before, only a
        three SEM had set this plug-in counted, so a restart cost one switch
        up that changed nothing)."""
        h, box = self._host(), _Box(readback=3)
        d = ChargerDecision(
            charger_id="c1", mode="solar_only",
            intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=16,
            budget_w=11000.0, reason="surplus")
        t = 0.0
        for _ in range(ONE_PHASE_CAR_CYCLES + 1):
            _tick(h, d, _cp(16 * 230.0, True), t, legs=1, device=box)
            t += 10.0
        assert h._phase_switch_states["c1"] == "one_phase_car"
        assert box.switched == []

    def test_a_slow_report_brings_no_second_write(self):
        """The box takes three, its report says one for five more minutes.
        Before (review): the late report re-armed the return — a second
        write, then "not taking", which also blocked the day's switch up."""
        h, box = self._host(), _Box(readback=1)
        _owed(h)

        async def _slow(phases):
            box.switched.append(phases)        # taken; the report lags
            return True

        box.switch_phases = _slow
        t = 0.0
        while t <= 300.0:
            _tick(h, _idle(), _cp(), t, night=True, device=box)
            t += 10.0
        assert box.switched == [3]
        assert h._phase_switch_states["c1"] != "not_taking"
        box.readback = 3                       # the report catches up
        _tick(h, _idle(), _cp(), t, night=True, device=box)
        assert box.switched == [3]
        assert _active(h) != 1, "priced on one phase on a box on three"
        # the box said it took it: the late "not switched" is undone, and a
        # one phase set later in the app is moved back the next time
        assert h._phase_contradictions["c1"]["count"] == 0
        box.readback = 1
        t += 10.0
        end = t + 300.0
        while t <= end:
            _tick(h, _idle(), _cp(), t, night=True, device=box)
            t += 10.0
        assert box.switched == [3, 3]

    def test_no_report_keeps_the_configured_count(self):
        h, box = self._host(), _Box(readback=None)
        _tick(h, _idle(), _cp(), 0.0, device=box)
        assert h._phase_believed.get("c1") is None
