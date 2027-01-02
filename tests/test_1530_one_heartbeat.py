"""#1530 — the keep-alive write is decided in ONE place.

A charger's own timeout ends a command that is not said again, so SEM
writes the same current again every ``watchdog_refresh_interval_s``
(#392). Two places decided when: the reconciler (its row 7, on the time
the cycle began) and ``CurrentControlDevice._set_current`` (on the time
the write reached it). Same interval, two clocks.

The open question was whether a write can be dropped. It could: the
reconciler said "60 s have passed" and stamped its clock; the device said
"59.2 s" — the last write had reached it 0.8 s into its cycle (a start
arms the failsafe first), this one at once — and skipped it. The next
keep-alive came a whole interval later: twice the time on the wire.

Now the reconciler decides and the device asks: a write the reconciler
sends as a keep-alive is never skipped. A current load with no reconciler
keeps the same rule on its own clock (``refresh_due``, one function).
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    Action,
    ActionKind,
    ChargerReconciler,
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
CID = "wb"
CLOCK = "custom_components.solar_energy_management.devices.base.time.monotonic"
FIXTURE = Path(__file__).parent / "fixtures" / "1530_heartbeat_calls.json"


class _Adapter:
    """What the reconciler needs of an adapter, over the REAL device."""

    phases, voltage, max_current_a, min_current_a = 3, 230.0, 16, 6

    def __init__(self, device, rig) -> None:
        self._device = device
        self._rig = rig

    def actual_charging(self, power) -> bool:
        return power.power_w > 500.0

    def is_self_charging(self, power) -> bool:
        return False

    def enable_state(self):
        return None, True

    async def arm_failsafe(self) -> None:
        # a start does more before the current goes out: this cycle's
        # write reaches the device later
        self._rig.latency += self._rig.start_latency

    async def command_current(self, amps, *, only_current=False) -> None:
        await self._device._set_current(amps)

    async def command_disable(self) -> None:
        await self._device._set_current(0)

    command_park_off = command_disable

    async def ensure_enabled(self) -> None:
        return None


class Rig:
    """The reconciler and the real device, each on the clock it reads."""

    def __init__(self, monkeypatch, *, start_latency: float = 0.8,
                 write_latency: float = 0.05, interval: float | None = None):
        self.t = 1000.0
        self.latency = 0.0
        self.start_latency = start_latency
        self.write_latency = write_latency
        monkeypatch.setattr(CLOCK, lambda: self.t + self.latency)
        hass = MagicMock()
        hass.services.has_service = MagicMock(return_value=True)
        self.calls: list = []

        async def _call(domain, service, data=None, **kw):
            self.calls.append([round(self.t - 1000.0), f"{domain}.{service}",
                               dict(data or {})])
        hass.services.async_call = AsyncMock(side_effect=_call)
        self.dev = CurrentControlDevice(
            hass=hass, device_id=CID, name="Box", priority=5,
            min_current=6.0, max_current=16.0, phases=3, voltage=230.0,
            current_entity_id=None, charger_service="box.set_current",
            charger_service_entity_id=None)
        self.interval = float(interval or self.dev.watchdog_refresh_interval_s)
        self.rec = ChargerReconciler(charger_id=CID, heartbeat_s=self.interval,
                                     idle_disable_threshold=4)
        self.adapter = _Adapter(self.dev, self)

    async def cycle(self, amps: int = 10, *, mode: str = "always_max") -> None:
        self.latency = self.write_latency
        decision = (ChargerDecision(
            charger_id=CID, mode=mode, intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=amps, reason="steady") if amps else ChargerDecision(
            charger_id=CID, mode=mode, intent=ChargerIntent.IDLE, reason="idle"))
        setpoint = int(self.dev._current_setpoint or 0)
        power = ChargerPower(charger_id=CID, power_w=setpoint * 690.0,
                             connected=True, charging=setpoint >= 6)
        await self.rec.reconcile_and_apply(decision, self.adapter, power, self.t)
        self.t += CYCLE_S

    async def run(self, seconds: float, amps: int = 10) -> None:
        for _ in range(int(seconds / CYCLE_S)):
            await self.cycle(amps)

    def writes(self) -> list:
        return [(t, data.get("current")) for t, svc, data in self.calls
                if svc == "box.set_current"]


def _gaps(writes: list) -> list:
    times = [t for t, _ in writes]
    return [b - a for a, b in zip(times, times[1:], strict=False)]


class TestNoKeepAliveIsDropped:
    async def test_a_quick_cycle_after_a_slow_one(self, monkeypatch):
        """The start reached the device 0.8 s into its cycle, each later
        write at once. Before: every second keep-alive was skipped."""
        rig = Rig(monkeypatch)
        await rig.run(600)
        gaps = _gaps(rig.writes())
        assert gaps and max(gaps) == rig.interval, gaps

    @pytest.mark.parametrize("start_latency,write_latency", [
        (0.0, 0.0), (0.05, 0.8), (0.8, 0.05), (3.0, 0.01), (9.0, 0.0)])
    async def test_whatever_the_two_clocks_read(self, monkeypatch,
                                                start_latency, write_latency):
        rig = Rig(monkeypatch, start_latency=start_latency,
                  write_latency=write_latency)
        await rig.run(900)
        assert max(_gaps(rig.writes())) == rig.interval

    async def test_a_short_interval_writes_every_cycle(self, monkeypatch):
        """A box whose own timeout is shorter than a cycle."""
        rig = Rig(monkeypatch, interval=5.0)
        await rig.run(200)
        assert set(_gaps(rig.writes())) == {CYCLE_S}


class TestOneRule:
    def test_both_places_use_the_one_function(self):
        import ast
        import inspect

        from custom_components.solar_energy_management.coordinator import (
            charger_reconciler as rec_mod,
        )
        assert rec_mod.refresh_due(0.0, 60.0, 60.0) is True
        assert rec_mod.refresh_due(0.0, 59.9, 60.0) is False
        users = []
        # (#1612) the table is `_reconcile`; `reconcile` wraps it
        for owner, fn in ((rec_mod.ChargerReconciler, "_reconcile"),
                          (CurrentControlDevice, "_refresh_due")):
            tree = ast.parse(inspect.getsource(getattr(owner, fn)).lstrip())
            users.append(any(isinstance(n, ast.Call)
                             and getattr(n.func, "id", "") == "refresh_due"
                             for n in ast.walk(tree)))
        assert users == [True, True]

    def test_the_keep_alive_action_says_what_it_is(self):
        rec = ChargerReconciler(charger_id=CID, heartbeat_s=60.0)
        assert Action(ActionKind.WRITE_CURRENT, 10) == Action(
            ActionKind.WRITE_CURRENT, 10, refresh=True)     # equal as before
        assert rec._heartbeat_s == 60.0

    async def test_a_load_with_no_reconciler_keeps_its_own_clock(self, monkeypatch):
        rig = Rig(monkeypatch)
        await rig.dev._set_current(10)
        rig.t += 30
        await rig.dev._set_current(10)          # inside the time: skipped
        rig.t += 31
        await rig.dev._set_current(10)          # past it: written
        assert [t for t, _ in rig.writes()] == [0, 61]

    async def test_the_ask_does_not_outlive_the_write(self, monkeypatch):
        rig = Rig(monkeypatch)
        await rig.run(100)
        assert getattr(rig.dev, "refresh_decided", False) is False


async def _sequence(monkeypatch) -> list:
    """A fixed day in small: start, steady, steps, an idle, a restart (the
    relay stays open 300 s first) — with both clocks reading the same,
    where nothing was ever dropped."""
    rig = Rig(monkeypatch, start_latency=0.0, write_latency=0.0)
    for amps, seconds in ((10, 200), (12, 100), (12, 130), (8, 70), (0, 90),
                          (10, 450), (16, 130)):
        await rig.run(seconds, amps)
    return json.loads(json.dumps(rig.calls))


async def test_the_calls_are_the_ones_the_old_code_sent(monkeypatch):
    """Service calls, order, payloads and the cycle each left in, against
    ``fixtures/1530_heartbeat_calls.json`` — written by the code as it was
    on ``feature/1521-plan`` before this change."""
    import os
    calls = await _sequence(monkeypatch)
    if os.environ.get("SEM_1530_WRITE_FIXTURE"):
        FIXTURE.write_text(json.dumps(calls, indent=1, sort_keys=True) + "\n")
    assert calls == json.loads(FIXTURE.read_text())
    assert len(calls) >= 18

