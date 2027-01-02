"""#1530 — the TOTAL wait before a charger command leaves, pinned.

Three layers can hold a charger command back:

1. ``charge_stability`` — the DECISION in the sun modes: a median over
   five cycles, steps of 2 A at most every 30 s, a start after 60 s of
   surplus, a stop after 180 s of deficit (45 s when the sun is gone);
2. ``charger_reconciler`` — the COMMAND: four idle cycles before a stop,
   a stop said again at most once a minute, and for a charger with a relay
   120 s closed / 300 s open;
3. ``CurrentControlDevice._set_current`` — the WRITE: a same value is not
   written twice inside the keep-alive time. It never holds a NEW value.

Each came from its own incident and guards its own thing, so they stay
three. These tests drive all three, as they are wired, on one clock and
pin the seconds from "the decision changes" to "the write leaves" for a
start, a stop, a step up, a step down and a phase switch. A fourth delay
stacked on top fails here. ``docs/ARCHITECTURE.md`` ("How long a charger
command waits") carries the same table.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from custom_components.solar_energy_management.coordinator import (
    ev_phase_sequencer as seq_mod,
)
from custom_components.solar_energy_management.coordinator.charge_stability import (
    ChargeStability,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    ActionKind,
    ChargerReconciler,
    ObservedState,
    desired_from_decision,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerEnergy,
    ChargerIntent,
    ChargerPower,
    ChargerView,
    FleetContext,
)
from custom_components.solar_energy_management.devices.base import (
    CurrentControlDevice,
    DeviceState,
)

CYCLE_S = 10.0
CID = "wb"
BASE = "custom_components.solar_energy_management.devices.base.time.monotonic"


class _StabilityAdapter:
    last_intent = None
    min_current_a = 6

    def actual_charging(self, power):
        return power.power_w > 500.0


class Chain:
    """Decision → stability → reconciler → the device's write, one clock.

    The box is simulated: it draws what the last write said while its relay
    is closed. ``wire`` lists what really left: ``(seconds, text)``."""

    def __init__(self, monkeypatch, *, surface: bool = False,
                 mode: str = "solar_only") -> None:
        self.t = 1000.0
        monkeypatch.setattr(BASE, lambda: self.t)
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.services.has_service = MagicMock(return_value=True)
        self.dev = CurrentControlDevice(
            hass=hass, device_id=CID, name="Box", priority=5,
            min_current=6.0, max_current=16.0, phases=3, voltage=230.0,
            current_entity_id=None, charger_service="box.set_current",
            charger_service_entity_id=None)
        self.st = ChargeStability()
        self.rec = ChargerReconciler(
            charger_id=CID,
            heartbeat_s=float(self.dev.watchdog_refresh_interval_s),
            idle_disable_threshold=4)
        self.adapter = _StabilityAdapter()
        self.surface = surface
        self.mode = mode
        self.relay = False
        self.solar_w = 3000.0
        self.is_night = False
        self.wire: list = []

    @property
    def amps(self) -> int:
        return int(self.dev._current_setpoint or 0)

    @property
    def power_w(self) -> float:
        return self.amps * 690.0 if self.relay and self.amps >= 6 else 0.0

    def _view(self) -> ChargerView:
        return ChargerView(
            power=ChargerPower(charger_id=CID, power_w=self.power_w,
                               connected=True, charging=self.power_w > 500),
            energy=ChargerEnergy(charger_id=CID), mode=self.mode,
            config={"ev_min_current": 6, "ev_phases": 3, "ev_voltage": 230,
                    "ev_max_current": 16},
            fleet=FleetContext(is_night=self.is_night, solar_w=self.solar_w,
                               min_solar_w=200.0, battery_soc=90.0,
                               buffer_soc=70.0))

    async def cycle(self, decision: ChargerDecision) -> None:
        d = self.st.filter(decision, self._view(), self.adapter, now_ts=self.t)
        desired, amps = desired_from_decision(d)
        observed = ObservedState(
            charging=self.power_w > 500, setpoint_a=self.amps,
            self_charging=False, power_w=self.power_w,
            enabled=self.relay if self.surface else None,
            enable_controllable=True, contactor_surface=self.surface,
            connected=True)
        actions = self.rec.reconcile(
            desired, amps, observed, self.t,
            safety_stop=bool(getattr(d, "safety_stop", False)))
        for a in actions:
            if a.kind in (ActionKind.START_AND_WRITE, ActionKind.WRITE_CURRENT):
                sent = self.dev.hass.services.async_call.await_count
                await self.dev._set_current(a.amps)
                if a.kind is ActionKind.START_AND_WRITE:
                    self.relay = True
                if self.dev.hass.services.async_call.await_count > sent:
                    self.wire.append((self.t, f"{a.amps} A"))
            elif a.kind is ActionKind.ENABLE:
                if not self.relay:
                    self.wire.append((self.t, "close"))
                self.relay = True
            elif a.kind in (ActionKind.DISABLE, ActionKind.PARK_OFF):
                if self.relay:
                    self.wire.append((self.t, "stop"))
                self.relay = False
                self.dev._current_setpoint = 0
                self.dev._last_write_at = 0.0
                self.dev.state = DeviceState.IDLE
        self.adapter.last_intent = d.intent
        self.t += CYCLE_S

    async def run(self, decision, seconds: float) -> None:
        for _ in range(int(seconds / CYCLE_S)):
            await self.cycle(decision)

    def since(self, t0: float) -> list:
        return [(round(t - t0), what) for t, what in self.wire if t >= t0]


def _charge(amps=10, *, mode="solar_only", **kw):
    return ChargerDecision(charger_id=CID, mode=mode,
                           intent=ChargerIntent.CHARGE_AT_AMPS,
                           commanded_amps=amps, budget_w=amps * 690.0,
                           reason="surplus", **kw)


def _idle(*, mode="solar_only", bridgeable=True, **kw):
    return ChargerDecision(charger_id=CID, mode=mode,
                           intent=ChargerIntent.IDLE, bridgeable=bridgeable,
                           reason="no surplus", **kw)


async def _charging(monkeypatch, amps=10, **kw) -> Chain:
    """A chain whose car has charged at ``amps`` for ten minutes."""
    c = Chain(monkeypatch, **kw)
    await c.run(_charge(amps, mode=c.mode), 600)
    assert c.relay and c.amps == amps, c.wire
    return c


def _disable(**kw):
    return ChargerDecision(charger_id=CID, mode="solar_only",
                           intent=ChargerIntent.DISABLE, reason="demand", **kw)


def _first(wire: list, what: str) -> int:
    return next(t for t, w in wire if w == what)


def _steps(wire: list) -> list:
    """The writes that CHANGED the current (keep-alive repeats left out)."""
    out: list = []
    for t, what in wire:
        if what.endswith(" A") and (not out or out[-1][1] != what):
            out.append((t, what))
    return out


# ── 1. start ─────────────────────────────────────────────────────────


class TestStart:
    async def test_sun_mode_from_cold_waits_the_start_delay(self, monkeypatch):
        """60 s of surplus (stability), then at once: 0 s in the reconciler,
        0 s in the device. The first offer is the minimum current."""
        c = Chain(monkeypatch)
        t0 = c.t
        await c.run(_charge(10), 200)
        assert c.since(t0)[0] == (60, "6 A")

    async def test_full_power_mode_starts_at_once(self, monkeypatch):
        c = Chain(monkeypatch, mode="always_max")
        t0 = c.t
        await c.run(_charge(16, mode="always_max"), 30)
        assert c.since(t0)[0] == (0, "16 A")

    async def test_a_relay_stays_open_300_s(self, monkeypatch):
        """A charger with a relay: SEM does not close it sooner than 300 s
        after SEM opened it. The clock runs from the stop, so it overlaps
        the start delay; it is not added to it."""
        c = await _charging(monkeypatch, mode="always_max", surface=True)
        await c.run(_idle(mode="always_max"), 200)
        stop_at = _first(c.wire, "stop")
        t1 = c.t
        await c.run(_charge(16, mode="always_max"), 400)
        closed = [t for t, w in c.wire if w == "close" and t >= t1]
        assert closed and closed[0] - stop_at == 300

    async def test_after_an_idle_the_start_waits_the_delay_too(self, monkeypatch):
        """(#1596) After two or more idle cycles the median still reads
        "idle" for two cycles. Until then a returning charge decision is a
        wait, not a start; then the start delay runs. 80 s in all: 20 s
        median, 60 s delay. The first offer is the minimum current."""
        c = await _charging(monkeypatch)
        await c.run(_idle(bridgeable=False), 150)
        assert not c.relay
        t1 = c.t
        await c.run(_charge(10), 200)
        assert c.since(t1)[0] == (80, "6 A")

    async def test_a_charge_back_before_the_stop_leaves_keeps_the_car(self, monkeypatch):
        """(#1596) A passing cloud's stop leaves after 230 s, on the fourth
        idle cycle. A charge decision that returns before that keeps the
        car: a car that draws is not started, so nothing waits."""
        for idle_s in (210, 220, 230):
            c = await _charging(monkeypatch)
            t0 = c.t
            await c.run(_idle(), idle_s)
            await c.run(_charge(10), 120)
            assert "stop" not in [w for _, w in c.since(t0)], idle_s
            assert c.relay and c.power_w > 500

    async def test_a_charge_back_after_the_stop_left_waits_the_delay(self, monkeypatch):
        """(#1596) One cycle later the stop is on the wire and the car is
        off. The returning charge is then a start: 80 s, the minimum."""
        c = await _charging(monkeypatch)
        t0 = c.t
        await c.run(_idle(), 240)
        assert _first(c.since(t0), "stop") == 230
        t1 = c.t
        await c.run(_charge(10), 200)
        assert c.since(t1)[0] == (80, "6 A")


# ── 2. stop ──────────────────────────────────────────────────────────


class TestStop:
    async def test_sun_mode_passing_cloud(self, monkeypatch):
        """230 s: 20 s until the median reads the deficit, 180 s stop
        delay, 30 s of idle cycles in the reconciler. Meanwhile the car is
        eased to the minimum current."""
        c = await _charging(monkeypatch)
        t0 = c.t
        await c.run(_idle(), 300)
        wire = c.since(t0)
        assert _first(wire, "stop") == 230
        assert _steps(wire)[-1][1] == "6 A"

    async def test_sun_mode_sun_gone(self, monkeypatch):
        """100 s: 20 s median, 45 s grace (50 s at a 10 s cycle), 30 s of
        idle cycles."""
        c = await _charging(monkeypatch)
        c.solar_w = 0.0
        t0 = c.t
        await c.run(_idle(bridgeable=False), 200)
        assert _first(c.since(t0), "stop") == 100

    async def test_other_modes_wait_only_the_idle_cycles(self, monkeypatch):
        c = await _charging(monkeypatch, mode="always_max")
        t0 = c.t
        await c.run(_idle(mode="always_max"), 100)
        assert _first(c.since(t0), "stop") == 30

    async def test_a_demand_stops_at_once(self, monkeypatch):
        """DISABLE (a phase switch, the phase guard, a skipped plan block)
        waits in no layer."""
        c = await _charging(monkeypatch, surface=True)
        t0 = c.t
        await c.run(_disable(), 20)
        assert _first(c.since(t0), "stop") == 0

    async def test_a_relay_stays_closed_120_s(self, monkeypatch):
        """A stop SEM would rather make (not a demand) waits until the
        relay has been closed for 120 s. It overlaps the other waits."""
        c = Chain(monkeypatch, mode="always_max", surface=True)
        await c.run(_charge(16, mode="always_max"), 20)
        closed_at = _first(c.wire, "close")
        await c.run(_idle(mode="always_max"), 200)
        assert _first(c.wire, "stop") - closed_at == 120


# ── 3. and 4. a step up, a step down ─────────────────────────────────


class TestSteps:
    async def test_sun_mode_step_up(self, monkeypatch):
        """First 2 A after 20 s (the median), then 2 A every 30 s."""
        c = await _charging(monkeypatch)
        t0 = c.t
        await c.run(_charge(16), 200)
        assert _steps(c.since(t0))[-3:] == [(20, "12 A"), (50, "14 A"), (80, "16 A")]

    async def test_sun_mode_step_down(self, monkeypatch):
        c = await _charging(monkeypatch, amps=16)
        t0 = c.t
        await c.run(_charge(10), 200)
        assert _steps(c.since(t0))[-3:] == [(20, "14 A"), (50, "12 A"), (80, "10 A")]

    async def test_a_limit_lowers_at_once(self, monkeypatch):
        """A peak limit is not a preference: no median, no ramp, no gap."""
        c = await _charging(monkeypatch, amps=16)
        t0 = c.t
        await c.run(_charge(10, capped_by_limit=True), 20)
        assert c.since(t0)[0] == (0, "10 A")

    async def test_other_modes_step_at_once(self, monkeypatch):
        c = await _charging(monkeypatch, mode="always_max")
        t0 = c.t
        await c.run(_charge(16, mode="always_max"), 20)
        assert c.since(t0)[0] == (0, "16 A")

    async def test_the_device_never_holds_a_new_value(self, monkeypatch):
        """Layer 3 only skips the SAME value inside the keep-alive time."""
        c = await _charging(monkeypatch, mode="always_max")
        sent = c.dev.hass.services.async_call.await_count
        await c.dev._set_current(11)
        await c.dev._set_current(12)
        await c.dev._set_current(12)
        assert c.dev.hass.services.async_call.await_count == sent + 2


# ── 5. a phase switch ────────────────────────────────────────────────


class TestPhaseSwitch:
    def _run(self, stops_after_s: float, seconds: float = 400.0):
        seq = seq_mod.PhaseSwitchSequencer()
        t0, t, events = 5000.0, 5000.0, []
        believed = 3
        while t - t0 <= seconds:
            charging = (t - t0) < stops_after_s and believed == 3
            r = seq.tick(t, 1, believed, charging, True)
            if r.issue_switch:
                events.append((round(t - t0), "switch"))
            if r.gave_up:
                events.append((round(t - t0), "gave up"))
                break
            if events and events[-1][1] == "switch" and not r.hold_charging:
                events.append((round(t - t0), "charge again"))
                believed = r.believed_phases or believed
                break
            t += CYCLE_S
        return events

    def test_stop_switch_settle(self):
        """The stop is asked at once (a demand, 0 s — see TestStop). The
        switch goes out on the first cycle with no draw; charge commands
        are held until 60 s after it (70 s at a 10 s cycle). The start
        that follows is a start (row 1)."""
        assert self._run(stops_after_s=10) == [(10, "switch"), (80, "charge again")]

    def test_a_box_that_keeps_drawing_is_given_up_after_180_s(self):
        assert self._run(stops_after_s=1e9) == [(180, "gave up")]

    def test_the_gaps_between_two_switches(self):
        assert seq_mod.SETTLE_S == 60.0
        assert seq_mod.STOP_WAIT_S == 180.0
        assert seq_mod.MIN_SWITCH_GAP_S == 120.0
        assert seq_mod.AUTO_MIN_INTERVAL_S == 1800.0
        assert (seq_mod.AUTO_UP_DELAY_S, seq_mod.AUTO_DOWN_DELAY_S) == (300.0, 600.0)


# ── the numbers the totals are made of ───────────────────────────────


def test_the_parts_of_the_totals():
    """One place that fails when a part changes: the totals above and the
    docs table then need a look."""
    from custom_components.solar_energy_management.coordinator import (
        charge_stability as st,
        charger_reconciler as rec,
    )
    assert (st.DEFAULT_ENABLE_DELAY_S, st.DEFAULT_DISABLE_DELAY_S) == (60, 180)
    assert st.DEFAULT_DEEP_DEFICIT_GRACE_S == 45
    assert (st.DEFAULT_SMOOTH_WINDOW, st.DEFAULT_MIN_CHANGE_AMPS,
            st.DEFAULT_MIN_CHANGE_INTERVAL_S, st.DEFAULT_RAMP_AMPS) == (5, 2, 30, 2)
    assert rec.DEFAULT_IDLE_DISABLE_THRESHOLD == 4
    assert rec.STOP_REASSERT_DWELL_S == 60.0
    assert (rec.CONTACTOR_MIN_ON_S, rec.CONTACTOR_MIN_OFF_S) == (120.0, 300.0)


def test_the_docs_carry_the_same_table():
    from pathlib import Path
    doc = (Path(__file__).parent.parent / "docs" / "ARCHITECTURE.md").read_text()
    assert "### How long a charger command waits (#1530)" in doc
    for cell in ("| Start |", "| Stop |", "| Step up |", "| Step down |",
                 "| Phase switch |", "230 s", "100 s", "60 s", "30 s",
                 "120 s", "300 s"):
        assert cell in doc, cell
