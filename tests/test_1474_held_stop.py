"""#1474 — a go-e that restarts forgets "Don't charge"; SEM sets it back.

@lostcontrol, go-e (HTTP), 2.3.1, Solar + tariff: "When I plug my car in, the
car starts charging for a few seconds before SEM stops it … my go-e charger
rebooted at some point, and the 'Do not charge' state was lost."

SEM stops a go-e by writing its force-state select ``frc`` to "1" (Don't
charge). The box keeps that in its own memory, and a restart puts it back on
"0" (Neutral), where the box charges any car that is plugged in. While nothing
drew, the reconciler sent nothing (row 2, the #552 spam fix), so the lost
setting was found only by the next car's draw: 3.5 kW for about 20 s.

Every test that drives a box uses the REAL reconciler, adapter and device
against a small go-e model: Neutral charges a plugged car at the set current,
"Don't charge" never does, "Charge" always does, and the current number takes
no value under 6 A (the real entity's minimum).
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
import textwrap
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import charger_reconciler as rc
from custom_components.solar_energy_management.coordinator.charger_adapters import (
    GenericAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_adapters.base import (
    ChargerAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    ActionKind,
    ChargerReconciler,
    DesiredState,
    ObservedState,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerIntent,
    ChargerPower,
)
from custom_components.solar_energy_management.devices.base import (
    CurrentControlDevice,
)

CYCLE_S = 10.0
FRC = "select.goe_333972_frc"
AMP = "number.goe_333972_amp"
SELECT = ("select", "select_option")


class GoE:
    """A go-e charger, as far as SEM can touch it.

    ``lag_s``: how long the integration takes to show a new ``frc`` (a
    polled or cloud integration shows SEM's own write late)."""

    def __init__(self, *, frc: str = "1", amp: float = 16.0,
                 cable: bool = False, lag_s: float = 0.0,
                 reverts_after_s: float | None = None) -> None:
        self.frc = frc
        self.shown_frc = frc
        self.amp = amp
        self.cable = cable
        self.takes = True           # False: the car is full, it draws nothing
        self.lag_s = lag_s
        self.reverts_after_s = reverts_after_s
        self.clock = 0.0
        self._show_at: float | None = None
        self._revert_at: float | None = None
        self.charged_s = 0.0
        self.charged_after_plug_s = 0.0
        self._plugged_at: float | None = None

    def tick(self, now: float) -> None:
        if self.charging:
            self.charged_s += now - self.clock
            if self._plugged_at is not None:
                self.charged_after_plug_s += now - self.clock
        self.clock = now
        if self._show_at is not None and now >= self._show_at:
            self.shown_frc, self._show_at = self.frc, None
        if self._revert_at is not None and now >= self._revert_at:
            self._revert_at = None
            self.set_frc("0")

    def set_frc(self, value: str) -> None:
        self.frc = str(value)
        if self.lag_s <= 0:
            self.shown_frc = self.frc
        else:
            self._show_at = self.clock + self.lag_s
        if self.reverts_after_s is not None and self.frc == "1":
            self._revert_at = self.clock + self.reverts_after_s

    def restart(self) -> None:
        """The box restarts: ``frc`` is back on Neutral."""
        self.frc = self.shown_frc = "0"

    def plug(self) -> None:
        self.cable = True
        self._plugged_at = self.clock

    @property
    def charging(self) -> bool:
        if not self.cable or not self.takes:
            return False
        if self.frc == "1":
            return False
        return self.frc == "2" or self.amp >= 6

    @property
    def power_w(self) -> float:
        return round(self.amp * 230.0, 1) if self.charging else 0.0


def _rig(box: GoE, *, options=("0", "1", "2"), stop="1", frc_state=None):
    """A real ``CurrentControlDevice`` wired to ``box`` through a fake HA."""
    sent: list[tuple] = []
    hass = MagicMock()

    async def _call(domain, service, data=None, blocking=True):
        sent.append((domain, service, dict(data or {})))
        if (domain, service) == SELECT and (data or {}).get("entity_id") == FRC:
            box.set_frc(data["option"])
        elif (domain, service) == ("number", "set_value"):
            value = float((data or {}).get("value", 0))
            if value < 6:
                raise ValueError("value 0 is below the minimum 6")
            box.amp = value

    def _get(eid):
        if eid == FRC:
            return SimpleNamespace(
                state=box.shown_frc if frc_state is None else frc_state,
                attributes={"options": list(options)})
        if eid == AMP:
            return SimpleNamespace(state=str(box.amp),
                                   attributes={"min": 6, "max": 16, "step": 1})
        return None

    hass.services.async_call = _call
    hass.services.has_service = MagicMock(return_value=False)
    hass.states.get = MagicMock(side_effect=_get)
    dev = CurrentControlDevice(
        hass=hass, device_id="ev_charger", name="Chargeur EV", priority=3,
        min_current=6.0, max_current=16.0, phases=3, voltage=230.0,
        power_entity_id="sensor.goe_333972_nrg_11", current_entity_id=AMP)
    dev.charge_mode_entity = FRC
    dev.charge_mode_start = "2"
    dev.charge_mode_stop = stop
    return dev, sent


def _idle() -> ChargerDecision:
    return ChargerDecision(
        charger_id="ev_charger", mode="solar_plus_cheap",
        intent=ChargerIntent.IDLE,
        reason="waiting for the planned window")


def _charge(amps: int = 16) -> ChargerDecision:
    return ChargerDecision(
        charger_id="ev_charger", mode="solar_plus_cheap",
        intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=amps,
        reason="cheap hour")


def _release() -> ChargerDecision:
    return ChargerDecision(charger_id="ev_charger", mode="off",
                           intent=ChargerIntent.RELEASE, reason="off")


class Run:
    """One coordinator cycle per call, on one clock."""

    def __init__(self, box: GoE, dev, *, observer: bool = False,
                 step: float = CYCLE_S) -> None:
        self.box, self.dev, self.step = box, dev, step
        self.adapter = GenericAdapter(dev)
        if observer:
            dev.observer_mode = True
        self.rec = ChargerReconciler(charger_id="ev_charger", heartbeat_s=300.0)
        self.now = 0.0

    def cycles(self, decision, n: int) -> None:
        for _ in range(n):
            self.box.tick(self.now)
            power = ChargerPower(
                charger_id="ev_charger", power_w=self.box.power_w,
                connected=self.box.cable, charging=self.box.charging,
                plug_known=True)
            asyncio.run(self.rec.reconcile_and_apply(
                decision, self.adapter, power, now=self.now))
            self.now += self.step

    def for_s(self, decision, seconds: float) -> None:
        self.cycles(decision, int(seconds / self.step))


def _frc_writes(sent, option=None) -> list:
    return [c for c in sent if (c[0], c[1]) == SELECT
            and c[2].get("entity_id") == FRC
            and (option is None or c[2].get("option") == option)]


def _reporters_evening(run: Run) -> None:
    """A car seen, then gone (PARK_OFF), then the box restarts, SEM waits
    for the planned window for half an hour, and the car is plugged in."""
    run.box.cable = True
    run.cycles(_idle(), 3)
    run.box.cable = False
    run.for_s(_idle(), 600)                 # car left: parked
    run.box.restart()
    run.for_s(_idle(), 1800)                # the box sits on Neutral
    run.box.plug()
    run.for_s(_idle(), 300)


# ── the reporter's evening ──────────────────────────────────────────────

@pytest.mark.unit
def test_a_restarted_go_e_is_set_back_to_dont_charge_before_the_car_comes():
    box = GoE()
    dev, sent = _rig(box)
    run = Run(box, dev)
    _reporters_evening(run)
    assert box.charged_after_plug_s == 0.0, (
        f"the car charged {box.charged_after_plug_s:.0f} s — sent: {sent}")
    assert box.frc == "1"
    # the park on the car-left edge, then one write after the restart
    assert len(_frc_writes(sent, "1")) == 2, sent


@pytest.mark.unit
def test_the_old_rule_lets_the_car_charge_until_sem_sees_it(monkeypatch):
    """Vacuity twin: with the select read as "cannot say" (the old
    reconciler), the same evening charges the car the moment it is plugged
    in, and only the draw makes SEM stop it."""
    monkeypatch.setattr(ChargerAdapter, "stop_reads_held", lambda self: None)
    box = GoE()
    dev, sent = _rig(box)
    run = Run(box, dev)
    _reporters_evening(run)
    assert box.charged_after_plug_s >= CYCLE_S, sent
    assert box.frc == "1"                   # stopped by the draw, late


@pytest.mark.unit
def test_the_write_waits_for_the_settle_time():
    """The restart is set back after ``HELD_STOP_SETTLE_S``, not sooner, and
    then exactly once."""
    box = GoE()
    dev, sent = _rig(box)
    run = Run(box, dev)
    run.for_s(_idle(), 300)
    assert not _frc_writes(sent), sent      # reads "1": nothing to do
    box.restart()
    run.for_s(_idle(), rc.HELD_STOP_SETTLE_S - CYCLE_S)
    assert not _frc_writes(sent), sent
    run.for_s(_idle(), 3 * CYCLE_S)
    assert len(_frc_writes(sent, "1")) == 1, sent
    run.for_s(_idle(), 3600)
    assert len(_frc_writes(sent, "1")) == 1, sent


@pytest.mark.unit
def test_a_late_reading_of_sems_own_park_is_not_a_change():
    """The integration shows SEM's park 90 s late. The old "0" it shows
    meanwhile is SEM's own write still on its way: no second write."""
    sent = _late_park(settle_s=rc.HELD_STOP_SETTLE_S)
    assert len(_frc_writes(sent, "1")) == 1, sent   # the park only


@pytest.mark.unit
def test_without_the_settle_time_the_late_reading_writes_twice(monkeypatch):
    """Vacuity twin: the same late reading with no settle time is taken as
    a box that changed, and the stop is written a second time."""
    monkeypatch.setattr(rc, "HELD_STOP_SETTLE_S", 0.0)
    sent = _late_park(settle_s=0.0)
    assert len(_frc_writes(sent, "1")) >= 2, sent


def _late_park(*, settle_s: float) -> list:
    """A full car on a Neutral box leaves; SEM parks the box, and the
    integration shows the park 90 s late."""
    box = GoE(frc="0", lag_s=90.0)
    box.takes = False
    dev, sent = _rig(box)
    run = Run(box, dev)
    box.cable = True
    run.cycles(_idle(), 2)
    box.cable = False
    run.for_s(_idle(), 1800)
    assert box.shown_frc == "1"
    return sent


@pytest.mark.unit
def test_a_box_that_will_not_keep_the_stop_is_written_at_most_six_times_a_day(caplog):
    box = GoE(frc="0", reverts_after_s=600.0)
    dev, sent = _rig(box)
    run = Run(box, dev, step=60.0)
    with caplog.at_level(logging.WARNING):
        run.for_s(_idle(), 86400.0 - 600)
    writes = _frc_writes(sent, "1")
    assert len(writes) == rc.HELD_STOP_PER_DAY, len(writes)
    said = [r for r in caplog.records if "keeps leaving" in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in said]


# ── what must NOT be written ────────────────────────────────────────────

@pytest.mark.unit
def test_mode_off_leaves_the_box_alone():
    """Off hands the box over (#898): a Neutral select is the owner's."""
    box = GoE(frc="0")
    dev, sent = _rig(box)
    Run(box, dev).for_s(_release(), 3600)
    assert not _frc_writes(sent), sent


@pytest.mark.unit
def test_observer_mode_writes_nothing(caplog):
    """Nothing leaves in observer mode, and the row does not even decide to
    write: no daily write is spent and nothing is said."""
    box = GoE(frc="0")
    dev, sent = _rig(box)
    run = Run(box, dev, observer=True)
    with caplog.at_level(logging.INFO):
        run.for_s(_idle(), 3600)
    assert not _frc_writes(sent), sent
    assert box.frc == "0"
    assert run.rec._held_stop_writes == []
    assert not [r for r in caplog.records if "#1474" in r.getMessage()]


@pytest.mark.unit
@pytest.mark.parametrize("state", ["unavailable", "unknown", ""])
def test_no_reading_is_no_reason_to_write(state):
    box = GoE(frc="0")
    dev, sent = _rig(box, frc_state=state)
    Run(box, dev).for_s(_idle(), 3600)
    assert not _frc_writes(sent), sent


@pytest.mark.unit
def test_a_stop_option_the_select_does_not_list_is_never_written_here():
    """A stop the select refuses is no reading: writing it each day would
    be refused each day."""
    box = GoE(frc="0")
    dev, sent = _rig(box, stop="off")
    Run(box, dev).for_s(_idle(), 3600)
    assert not _frc_writes(sent), sent


@pytest.mark.unit
def test_a_charge_sem_wants_is_not_touched():
    box = GoE(frc="1", cable=True)
    dev, sent = _rig(box)
    run = Run(box, dev)
    run.for_s(_charge(), 1800)
    assert box.charging and box.frc == "2"
    assert not _frc_writes(sent, "1"), sent


@pytest.mark.unit
def test_a_full_car_left_on_charge_is_stopped_once_sem_goes_idle():
    """SEM charged, the car is full and draws nothing, SEM goes idle. Row 2
    sent nothing before, so the box stayed on "Charge" for the next draw.
    Now the select is set to "Don't charge" once, after the settle time."""
    box = GoE(frc="1", cable=True)
    dev, sent = _rig(box)
    run = Run(box, dev)
    run.for_s(_charge(), 600)
    assert box.frc == "2"
    box.takes = False                       # the car is full
    run.for_s(_idle(), 1800)
    assert box.frc == "1"
    assert len(_frc_writes(sent, "1")) == 1, sent


@pytest.mark.unit
def test_a_drawing_box_is_stopped_once_as_before():
    """The draw row is unchanged: a Neutral box that draws is stopped at
    once, and the new row adds no second write."""
    box = GoE(frc="0", cable=True)
    dev, sent = _rig(box)
    run = Run(box, dev)
    run.for_s(_idle(), 600)
    assert box.frc == "1"
    assert len(_frc_writes(sent, "1")) == 1, sent


# ── the reading ─────────────────────────────────────────────────────────

@pytest.mark.unit
def test_the_reading():
    box = GoE(frc="1")
    dev, _ = _rig(box)
    adapter = GenericAdapter(dev)
    assert adapter.stop_reads_held() is True
    box.shown_frc = "0"
    assert adapter.stop_reads_held() is False
    box.shown_frc = "2"
    assert adapter.stop_reads_held() is False
    box.shown_frc = "7"                     # not an option it lists
    assert adapter.stop_reads_held() is None


@pytest.mark.unit
def test_an_ohme_label_reads_as_its_option():
    """Class 116: a stop saved as the label ("Paused") is the option the
    select lists ("paused")."""
    box = GoE(frc="paused")
    dev, _ = _rig(box, options=("smart_charge", "max_charge", "paused"),
                  stop="Paused")
    assert GenericAdapter(dev).stop_reads_held() is True
    box.shown_frc = "smart_charge"
    assert GenericAdapter(dev).stop_reads_held() is False


@pytest.mark.unit
def test_a_stop_service_goes_first_so_the_select_is_not_read():
    """``stop_session`` stops by the stop service when there is one; the
    select is then not the stop and its option says nothing."""
    box = GoE(frc="0")
    dev, sent = _rig(box)
    dev.stop_service = "button.press"
    dev.stop_service_data = {"entity_id": "button.stop"}
    assert dev.stop_select() is None
    assert GenericAdapter(dev).stop_reads_held() is None
    asyncio.run(dev.stop_session())
    assert not _frc_writes(sent), sent


@pytest.mark.unit
def test_the_stop_and_its_check_use_one_resolver():
    """``stop_session`` writes what ``stop_select`` names, and the adapter
    reads the same pair, so the two cannot drift (AST)."""
    src = textwrap.dedent(inspect.getsource(CurrentControlDevice.stop_session))
    calls = {n.func.attr for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "stop_select" in calls
    names = {n.attr for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Attribute)}
    assert "charge_mode_stop" not in names
    src = textwrap.dedent(inspect.getsource(ChargerAdapter.stop_reads_held))
    assert "stop_select" in {
        n.value for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.Constant) and isinstance(n.value, str)}


# ── the table ───────────────────────────────────────────────────────────

def _obs(**kw) -> ObservedState:
    base = dict(charging=False, setpoint_a=0, self_charging=False,
                power_w=0.0, connected=False)
    base.update(kw)
    return ObservedState(**base)


@pytest.mark.unit
@pytest.mark.parametrize("held", [True, None])
def test_the_table_sends_nothing_when_the_stop_holds_or_cannot_be_read(held):
    rec = ChargerReconciler(charger_id="c", heartbeat_s=300.0)
    for i in range(400):
        actions = rec.reconcile(DesiredState.IDLE, 0, _obs(stop_held=held),
                                now=i * CYCLE_S)
        assert [a.kind for a in actions] == [ActionKind.NONE]


@pytest.mark.unit
def test_the_streak_starts_again_after_another_row():
    """A cycle that does not reach the at-rest row (a charge) ends the
    streak: the settle time counts again from the next quiet cycle."""
    rec = ChargerReconciler(charger_id="c", heartbeat_s=300.0)
    unheld = _obs(stop_held=False, connected=True)
    t = 0.0
    kinds = []
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) - 2):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    for _ in range(3):
        rec.reconcile(DesiredState.CHARGE, 16, unheld, now=t)
        t += CYCLE_S
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) - 1):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert ActionKind.DISABLE not in kinds, kinds
    for _ in range(3):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert kinds.count(ActionKind.DISABLE) == 1, kinds


@pytest.mark.unit
def test_skipped_cycles_start_the_streak_again():
    """Cycles that never reach the row (a yield sends nothing and does not
    run the table) leave a gap: the settle time counts again after it."""
    rec = ChargerReconciler(charger_id="c", heartbeat_s=300.0)
    unheld = _obs(stop_held=False, connected=True)
    t, kinds = 0.0, []
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) - 2):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    t += 3600.0                                  # yielded for an hour
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) - 1):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert ActionKind.DISABLE not in kinds, kinds
    for _ in range(3):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert kinds.count(ActionKind.DISABLE) == 1, kinds


@pytest.mark.unit
def test_no_write_inside_a_stop_war_stand_down():
    """SEM said it holds fire (#763): the row waits until the stand-down
    ends, then writes once."""
    rec = ChargerReconciler(charger_id="c", heartbeat_s=300.0)
    rec._stop_war_backoff_until = 1800.0
    unheld = _obs(stop_held=False, connected=True)
    t, kinds = 0.0, []
    while t < 1800.0:
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert ActionKind.DISABLE not in kinds, kinds
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) + 2):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert kinds.count(ActionKind.DISABLE) == 1, kinds


@pytest.mark.unit
def test_a_start_right_after_the_write_is_not_held():
    """Nothing drew, so the write opened no relay: a charge SEM wants just
    after it starts at once, with no minimum-OFF hold (#940)."""
    rec = ChargerReconciler(charger_id="c", heartbeat_s=300.0)
    # a select stop is a relay surface: the #940 floor applies to it
    unheld = _obs(stop_held=False, connected=True, contactor_surface=True)
    t, kinds = 0.0, []
    for _ in range(int(rc.HELD_STOP_SETTLE_S / CYCLE_S) + 1):
        kinds += [a.kind for a in rec.reconcile(
            DesiredState.IDLE, 0, unheld, now=t)]
        t += CYCLE_S
    assert kinds.count(ActionKind.DISABLE) == 1, kinds
    start = [a.kind for a in rec.reconcile(
        DesiredState.CHARGE, 16, _obs(stop_held=True, connected=True,
                                      contactor_surface=True), now=t)]
    assert ActionKind.START_AND_WRITE in start, start
