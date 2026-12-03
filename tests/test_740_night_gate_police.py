"""The night gate skips participation, not supervision (#740's night sibling).

The #193 gate `continue`s chargers whose mode opts out of night charging
(`off`, `solar_only`) in NIGHT_CHARGING_ACTIVE / TARIFF_WAITING_FOR_CHEAP
— before the adapter, the reconciler, decide() or actuate() ever run for
that charger. "Skip" silently meant "no supervision": a KEBA that
auto-starts masterless at night (the exact #740 war, live on PROD
08.08.2026) draws unpoliced until a day state returns, because the one
component whose job is stopping rogue sessions — the reconciler — is
gated out with the budget.

This is the recurring class (gate-blocks-activation-but-doesn't-stop-
the-running-device, 5th sighting — see docs/BUG_CLASSES.md): the gate
must withhold the night BUDGET, not the policing. An opted-out charger
now gets a minimal reconcile pass (OFF for `off`, IDLE for `solar_only`)
before the `continue` — drawing converges to DISABLE, idle emits nothing.
"""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)


class _RecordingAdapter:
    """The hardware boundary: real reconciler above, recorder below."""

    def __init__(self, device):
        self._device = device
        self.disables = 0
        self.currents: list[int] = []

    def actual_charging(self, power) -> bool:
        return float(getattr(power, "power_w", 0.0) or 0.0) > 500

    def is_self_charging(self, power) -> bool:
        return False

    async def command_disable(self):
        self.disables += 1

    async def command_current(self, amps):
        self.currents.append(amps)


def _make_coord(cid: str, draw_w: float, *, observer: bool = False):
    coord = EVControlMixin.__new__(EVControlMixin)
    coord.hass = MagicMock()
    coord._charger_adapters = {}
    coord._charger_reconcilers = {}
    # (#764) The police pass writes through the same actuator seam as the
    # main loop, so it carries the same observer flag. A real coordinator
    # always has both; the fixture mirrors it.
    coord._observer_mode = observer
    coord._surplus_controller = None
    ev_dev = SimpleNamespace(_current_setpoint=0)
    adapter = _RecordingAdapter(ev_dev)
    coord._charger_adapters[cid] = adapter
    power = SimpleNamespace(
        ev_power=draw_w,
        ev_power_per_charger={cid: draw_w},
        ev_connected_per_charger={cid: True},
        ev_charging_per_charger={cid: draw_w > 500},
        ev_connected=True,
        ev_charging=draw_w > 500,
    )
    return coord, ev_dev, adapter, power


class TestTheGateStillPolices:
    def test_a_drawing_off_charger_is_left_alone(self):
        """(#898) Mode `off`, box drawing 3 kW during another charger's
        night window: Off is hands-off — the draw is not SEM's to stop.
        (Pre-#898 the police pass opened the contactor here, which is how a
        session the user started elsewhere got killed within a cycle.)"""
        coord, ev_dev, adapter, power = _make_coord("b", 3000.0)

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))

        assert adapter.disables == 0

    def test_a_rogue_start_on_solar_only_is_stopped(self):
        """`solar_only` at night has no surplus to wait for — a fresh
        draw is a rogue self-start and gets the #552 immediate DISABLE."""
        coord, ev_dev, adapter, power = _make_coord("b", 4100.0)

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "solar_only"}, power,
        ))

        assert adapter.disables == 1

    def test_an_idle_charger_is_left_alone(self):
        """Converged means silent — the reconciler's spam-fix contract
        holds on the police path too (no churn against the quota-hold,
        which leaves the box enabled but suspended at 0 W)."""
        coord, ev_dev, adapter, power = _make_coord("b", 0.0)

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))

        assert adapter.disables == 0
        assert adapter.currents == []

    def test_the_reconciler_is_cached_like_the_loop_does(self):
        """One reconciler per charger for its lifetime — it holds
        transition state (idle grace, enable backoff)."""
        coord, ev_dev, adapter, power = _make_coord("b", 3000.0)

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))
        first = coord._charger_reconcilers["b"]
        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))

        assert coord._charger_reconcilers["b"] is first

    def test_a_charger_without_its_own_reading_uses_the_fleet_fallback(self):
        """Single-charger setups have no per-charger dict — the fleet
        sum IS this charger's draw (build_view's own resolution). Proven on
        the solar_only row, whose rogue-start DISABLE still fires; an off
        charger is hands-off since #898 and would show nothing."""
        coord, ev_dev, adapter, power = _make_coord("b", 0.0)
        power.ev_power_per_charger = {}
        power.ev_power = 4100.0

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "solar_only"}, power,
        ))

        assert adapter.disables == 1


class TestThePoliceObserveToo:
    """(#764) The police pass is a write path like any other, so it cuts at
    the same seam. Observing a rogue draw must report it, never open the
    contactor — on the shared rig a real KEBA is on the other end."""

    def test_a_rogue_draw_arms_the_seam_instead_of_opening_the_contactor(self):
        """The guarantee moved DOWN a layer (#855, 30.08.2026); it did not
        weaken.

        This used to assert ``adapter.disables == 0`` — the police pass must
        not reach the adapter at all. That measured the old cut, which sat
        above the adapter and was therefore blind to what the adapter would
        actually have sent: #854's "stop" was a current write + an energy
        target + an ENABLE, and only the word "IDLE" ever reached the
        surface.

        Since #855 the single hardware seam is ``ControllableDevice.send``,
        below the adapter. So the brand path runs — that is how
        ``withheld_commands`` can name the exact service and payload — and
        the safety property is that the device is ARMED before it is
        commanded. A real device with ``observer_mode`` set refuses the send
        and records it; nothing reaches the box.

        Measured here rather than assumed: the rigs are wired to a real
        KEBA, and this is the assertion that stands between a rogue-draw
        police pass and somebody's car.
        """
        coord, ev_dev, adapter, power = _make_coord(
            "b", 3000.0, observer=True,
        )

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))

        assert getattr(ev_dev, "observer_mode", False) is True, (
            "the police pass reached the adapter with the seam unarmed — "
            "on a rig that believes it is only watching, that is a real "
            "command to a real charger"
        )

    def test_the_would_stop_still_reaches_the_surface(self):
        coord, ev_dev, adapter, power = _make_coord(
            "b", 3000.0, observer=True,
        )
        controller = SimpleNamespace(
            observer_decisions={},
            _observer_decision_keys={},
            hass=MagicMock(),
        )
        controller.publish_observer_decision = (
            SurplusController.publish_observer_decision.__get__(controller)
        )
        coord._surplus_controller = controller

        asyncio.run(coord._police_opted_out_charger(
            "b", ev_dev, {"id": "b", "charge_mode": "off"}, power,
        ))

        would = controller.observer_decisions["ev:b"]
        assert would["kind"] == "charger"
        # (#898) an off charger is RELEASED — the surface says so, and
        # says it would send nothing (0 W), never a stop.
        assert would["action"] == "release"
        assert would["power_w"] == 0.0


class TestTheGateCallsThePolice:
    """Source pin: the #193 night gate must run the police pass before
    its `continue` — the fix is structural, not a test-side emulation."""

    def test_the_night_gate_polices_before_continue(self):
        # (#1463) the gate is the ``_charger_step_night_gate`` step now; the
        # cycle read with its steps inlined has the loop's ``continue`` back
        from ._coordinator_source import cycle_source
        src = cycle_source()
        gate = re.search(
            # (#1402) the gate asks ``_night_gate_skips``, which also sees a
            # one-off Start now
            r"if self\._night_gate_skips\(cid, per_cfg, _now_override\):"
            r"(.{0,1200}?)continue",
            src, re.DOTALL,
        )
        assert gate, "the #193 night gate block has moved — update this pin"
        assert "_police_opted_out_charger" in gate.group(1), (
            "the night gate continues without policing the opted-out "
            "charger — the #740 night sibling is back"
        )
