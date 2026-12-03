"""(arch audit 3A) Watch-only says what live would send, cycle by cycle.

Before: watch-only returned before the write-damping steps (the capped
charge's raise dwell, the discharge limit's lower dwell and step), so its
rows showed the raw decision while live held it or sent a slowed charge.
Now watch-only runs the same steps on its own would-history and withholds
only the write. A live cycle drops the would-history.
"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import actuate_battery as AB
from custom_components.solar_energy_management.coordinator.battery_adapters.base import (
    BatteryControlAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)


class _Recording(BatteryControlAdapter):
    """A real adapter that records what it is told and keeps its history
    the way the brand writers do."""

    def __init__(self) -> None:
        hass = MagicMock()
        hass.states.get.return_value = None
        super().__init__(hass, {"battery_max_discharge_power": 5000})
        self._discharge_control_entity = "number.limit"
        self.sent: list = []

    @property
    def max_charge_power_w(self) -> float:
        return 5000.0

    @property
    def max_discharge_power_w(self) -> float:
        return 5000.0

    @property
    def supports_forced_charge(self) -> bool:
        return True

    async def command_normal(self) -> None:
        self.sent.append(("normal", None))
        self._last_intent = BatteryIntent.NORMAL

    async def command_limit_discharge(self, watts: float) -> None:
        self.sent.append(("limit_discharge", float(watts)))
        self._last_discharge_limit_w = float(watts)
        self._last_intent = BatteryIntent.LIMIT_DISCHARGE

    async def command_force_charge(self, target_soc, charge_power_w, duration_min):
        self.sent.append(("force_charge", float(charge_power_w)))
        self._last_intent = BatteryIntent.FORCE_CHARGE
        return True

    async def command_stop_force_charge(self):
        self.sent.append(("stop_force_charge", None))
        self._last_intent = BatteryIntent.STOP_FORCE_CHARGE
        return True


def _charge(w):
    return BatteryDecision(battery_id="b1", intent=BatteryIntent.FORCE_CHARGE,
                           charge_power_w=float(w), target_soc=90.0,
                           room_capped=True, reason="capped")


def _stop():
    return BatteryDecision(battery_id="b1", intent=BatteryIntent.STOP_FORCE_CHARGE,
                           room_capped=True, reason="no room")


def _limit(w):
    return BatteryDecision(battery_id="b1", intent=BatteryIntent.LIMIT_DISCHARGE,
                           discharge_limit_w=float(w), reason="car")


def _run(decisions, monkeypatch):
    """The same decisions to a live adapter and a watch-only one. Returns,
    per cycle, what live sent and what watch-only would send."""
    rows: list = []

    def _rec(log, decision, *, value_w=None, observer=False, verb=None):
        if observer:
            w = value_w
            if w is None and decision.intent is BatteryIntent.FORCE_CHARGE:
                w = decision.charge_power_w
            rows.append((verb or decision.intent.value,
                         None if w is None else float(w)))
    monkeypatch.setattr(AB, "record_battery", _rec)
    live, shadow = _Recording(), _Recording()
    out = []
    for d in decisions:
        n_live, n_rows = len(live.sent), len(rows)
        asyncio.run(AB.actuate_battery(d, live, observer=False))
        asyncio.run(AB.actuate_battery(d, shadow, observer=True))
        out.append((live.sent[n_live:], rows[n_rows:]))
    assert shadow.sent == []          # watch-only never writes
    return out


@pytest.mark.unit
class TestWatchOnlyFollowsLive:
    def test_a_capped_charge_that_is_calmed(self, monkeypatch):
        seq = ([_charge(2000)] + [_charge(2500)] * 7 + [_charge(1500)]
               + [_stop(), _stop()] + [_charge(300), _charge(1000)])
        for i, (sent, would) in enumerate(_run(seq, monkeypatch)):
            assert would == sent, f"cycle {i}: live {sent}, watch-only {would}"

    def test_the_raise_really_waits(self, monkeypatch):
        seq = [_charge(2000)] + [_charge(2500)] * 6
        watts = [w for _s, would in _run(seq, monkeypatch) for _v, w in would]
        assert watts[:6] == [2000.0] * 6        # held while the room settles
        assert watts[6] == 2500.0

    def test_a_limit_that_waits_to_fall(self, monkeypatch):
        seq = [_limit(2000)] + [_limit(1500)] * 7 + [_limit(2600)]
        out = _run(seq, monkeypatch)
        for i, (sent, would) in enumerate(out):
            assert would == sent, f"cycle {i}: live {sent}, watch-only {would}"
        watts = [w for _s, would in out for _v, w in would]
        assert watts[1] == 2000.0               # the drop waits
        assert watts[-1] == 2750.0              # a rise goes out at once


@pytest.mark.unit
class TestTheWouldHistoryStaysOutOfLive:
    def test_a_switch_to_live_starts_from_live_history(self, monkeypatch):
        monkeypatch.setattr(AB, "record_battery", lambda *a, **k: None)
        ad = _Recording()
        asyncio.run(AB.actuate_battery(_limit(2000), ad, observer=True))
        for _ in range(3):              # a lowering half through its wait
            asyncio.run(AB.actuate_battery(_limit(1500), ad, observer=True))
        assert ad.sent == []
        asyncio.run(AB.actuate_battery(_limit(1500), ad, observer=False))
        # live has sent nothing yet: no wait to finish, the limit goes out
        assert ad.sent == [("limit_discharge", 1500.0)]
        assert getattr(ad, "_would_history", None) is None

    def test_watch_only_never_moves_live_history(self, monkeypatch):
        monkeypatch.setattr(AB, "record_battery", lambda *a, **k: None)
        ad = _Recording()
        asyncio.run(AB.actuate_battery(_limit(2000), ad, observer=False))
        asyncio.run(AB.actuate_battery(_charge(3000), ad, observer=True))
        assert ad.last_intent is BatteryIntent.LIMIT_DISCHARGE
        assert ad.last_discharge_limit_w == 2000.0
