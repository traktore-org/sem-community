"""The charger reconciler's side paths never cost the write (#1523).

Proves:
* an intent the reconciler does not know is treated as "idle" and logged;
* the guard's lowering on a charger another app runs is one current write
  or nothing — never a stop;
* the debug probe names a charger that reverted its current (hardware not
  what SEM believes) and a changed target, and a probe that cannot read
  still lets the command go out;
* a device hook that raises is logged and the cycle goes on;
* without a device nothing is reported; a stand-down notification that
  fails is logged; a device that takes no attribute is left alone.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    charger_reconciler as cr,
)
from custom_components.solar_energy_management.coordinator.charger_reconciler import (
    Action,
    ActionKind,
    ChargerReconciler,
    DesiredState,
    ObservedState,
    desired_from_decision,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ChargerDecision,
    ChargerIntent,
    ChargerPower,
)

LOG = cr.__name__


def _decision(intent, amps=0):
    return ChargerDecision(charger_id="box", mode="solar", intent=intent,
                           commanded_amps=amps, reason="test", budget_w=0.0)


def _rec():
    return ChargerReconciler(charger_id="box", heartbeat_s=5.0,
                             idle_disable_threshold=4)


def _obs(charging=False, setpoint=0, power=0.0):
    return ObservedState(charging=charging, setpoint_a=setpoint,
                         self_charging=False, power_w=power)


def _power(watts=0.0):
    return ChargerPower(charger_id="box", power_w=watts, connected=True)


def _adapter(device=None, *, charging=True):
    adapter = MagicMock()
    adapter.command_disable = AsyncMock()
    adapter.command_current = AsyncMock()
    adapter.command_max = AsyncMock()
    adapter.arm_failsafe = AsyncMock()
    adapter.command_park_off = AsyncMock()
    adapter.max_current_a = 32
    adapter.actual_charging = MagicMock(return_value=charging)
    adapter.is_self_charging = MagicMock(return_value=False)
    adapter._device = device
    return adapter


def _device(sensor_state, *, believed=16):
    """A charger whose own current sensor reads ``sensor_state``."""
    dev = MagicMock()
    dev._current_setpoint = believed
    dev.current_sensor_entity_id = "sensor.box_max_current"
    dev.external_yield = False
    dev.observer_mode = False
    dev.name = "Garage box"
    if isinstance(sensor_state, Exception):
        dev.hass.states.get.side_effect = sensor_state
    elif sensor_state is None:
        dev.hass.states.get.return_value = None
    else:
        dev.hass.states.get.return_value = SimpleNamespace(state=sensor_state)
    return dev


# ── the decision table ────────────────────────────────────────────────────

def test_an_unknown_intent_is_idle_and_says_so(caplog):
    with caplog.at_level(logging.ERROR, logger=LOG):
        got = desired_from_decision(_decision("boost"))
    assert got == (DesiredState.IDLE, 0)
    assert "unknown intent 'boost'" in caplog.text


class TestGuardLowering:
    def test_with_a_current_it_is_one_write(self):
        actions = _rec().reconcile(
            DesiredState.CHARGE, 9, _obs(charging=True, setpoint=14,
                                         power=9000.0),
            now=100.0, guard_lower=True)
        assert actions == [Action(ActionKind.WRITE_CURRENT, 9)]

    @pytest.mark.parametrize("desired, amps", [
        (DesiredState.CHARGE, 0), (DesiredState.IDLE, 0),
        (DesiredState.OFF, 0)])
    def test_without_one_it_does_nothing(self, desired, amps):
        actions = _rec().reconcile(
            desired, amps, _obs(charging=True, setpoint=14, power=9000.0),
            now=100.0, guard_lower=True)
        assert actions == [Action(ActionKind.NONE)]


# ── the offer probe (debug only) ──────────────────────────────────────────

class TestOfferProbe:
    async def test_it_names_a_reverted_current_and_a_changed_target(
        self, caplog,
    ):
        adapter = _adapter(_device("10.2", believed=16))
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec().reconcile_and_apply(
                _decision(ChargerIntent.CHARGE_AT_AMPS, 12), adapter,
                _power(6900.0), now=100.0)

        probe = [r.getMessage() for r in caplog.records
                 if "EV-OFFER-PROBE(box)" in r.getMessage()]
        assert len(probe) == 1
        assert "desired=12A believed=16A hardware=10A" in probe[0]
        assert "drawn=6900W" in probe[0]
        assert "BLIND_DRIFT(hw10≠belief16)" in probe[0]
        assert "MIND_CHANGE(belief16≠desired12)" in probe[0]

    async def test_a_steady_charger_carries_no_tag(self, caplog):
        adapter = _adapter(_device("16", believed=16))
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec().reconcile_and_apply(
                _decision(ChargerIntent.CHARGE_AT_AMPS, 16), adapter,
                _power(11000.0), now=100.0)

        probe = [r.getMessage() for r in caplog.records
                 if "EV-OFFER-PROBE" in r.getMessage()]
        assert "hardware=16A" in probe[0]
        assert "BLIND_DRIFT" not in probe[0]
        assert "MIND_CHANGE" not in probe[0]

    @pytest.mark.parametrize("state", ["n/a", "unavailable", None])
    async def test_a_sensor_without_a_number_reads_as_unknown(
        self, caplog, state,
    ):
        adapter = _adapter(_device(state, believed=16))
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec().reconcile_and_apply(
                _decision(ChargerIntent.CHARGE_AT_AMPS, 16), adapter,
                _power(11000.0), now=100.0)

        probe = [r.getMessage() for r in caplog.records
                 if "EV-OFFER-PROBE" in r.getMessage()]
        assert "hardware=?A" in probe[0]
        assert "BLIND_DRIFT" not in probe[0]

    async def test_a_probe_that_cannot_read_still_lets_the_write_out(
        self, caplog,
    ):
        adapter = _adapter(_device(RuntimeError("state machine gone")))
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec().reconcile_and_apply(
                _decision(ChargerIntent.CHARGE_AT_AMPS, 12), adapter,
                _power(6900.0), now=100.0)

        assert "EV-OFFER-PROBE" not in caplog.text
        adapter.command_current.assert_awaited_once_with(12)

    async def test_without_debug_logging_the_sensor_is_not_read(self, caplog):
        dev = _device("10")
        adapter = _adapter(dev)
        with caplog.at_level(logging.INFO, logger=LOG):
            await _rec().reconcile_and_apply(
                _decision(ChargerIntent.CHARGE_AT_AMPS, 12), adapter,
                _power(6900.0), now=100.0)
        dev.hass.states.get.assert_not_called()


# ── device hooks ──────────────────────────────────────────────────────────

class TestDeviceHooks:
    async def test_a_failing_unblocked_hook_is_logged(self, caplog):
        dev = _device("16")
        dev._note_enable_unblocked.side_effect = RuntimeError("no clock")
        adapter = _adapter(dev)
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec()._apply_actions(
                [Action(ActionKind.WRITE_CURRENT, 10)], adapter,
                _decision(ChargerIntent.CHARGE_AT_AMPS, 10), _power(), now=5.0)

        assert "_note_enable_unblocked() failed: no clock" in caplog.text
        adapter.command_current.assert_awaited_once_with(10)

    async def test_a_failing_unasserted_hook_is_logged(self, caplog):
        dev = _device("16")
        dev._note_enable_unasserted.side_effect = RuntimeError("no clock")
        dev.start_stop_entity = "switch.box_enable"
        adapter = _adapter(dev)
        adapter.ensure_enabled = AsyncMock(return_value=True)
        with caplog.at_level(logging.DEBUG, logger=LOG):
            await _rec()._apply_actions(
                [Action(ActionKind.ENABLE)], adapter,
                _decision(ChargerIntent.CHARGE_AT_AMPS, 10), _power(), now=5.0)

        assert "_note_enable_unasserted() failed: no clock" in caplog.text
        adapter.ensure_enabled.assert_awaited_once()
        dev._note_enable_unblocked.assert_not_called()


# ── reports ───────────────────────────────────────────────────────────────

def test_without_a_device_no_repair_is_raised(monkeypatch):
    from custom_components.solar_energy_management.coordinator import (
        repair_issues,
    )
    raised = []
    monkeypatch.setattr(
        repair_issues, "raise_charger_stop_unenforceable",
        lambda *a, **k: raised.append((a, k)))

    _rec()._report_stop_unenforceable(_adapter(None), _power(4000.0))
    assert raised == []

    # the control: with a device the Repair names it
    dev = _device("16")
    dev.current_entity_id = "number.box_current"
    _rec()._report_stop_unenforceable(_adapter(dev), _power(4000.0))
    (args, kwargs), = raised
    assert args[1] == "box"
    assert kwargs == {"name": "Garage box", "power_w": 4000.0,
                      "entity": "number.box_current"}


async def test_a_stand_down_notification_that_fails_is_logged(
    monkeypatch, caplog,
):
    from custom_components.solar_energy_management.coordinator import (
        repair_issues,
    )
    monkeypatch.setattr(
        repair_issues, "raise_charger_stop_war_stand_down",
        lambda *a, **k: None)
    dev = _device("16")
    dev._coordinator._notification_manager.notify_charger_stand_down = (
        AsyncMock(side_effect=RuntimeError("no notify service")))
    rec = _rec()

    with caplog.at_level(logging.DEBUG, logger=LOG):
        await rec._surface_stand_down(
            _adapter(dev), _power(4100.0), 100.0, notify=True)

    assert "stand-down notification failed: no notify service" in caplog.text
    assert rec._stand_down_surfaced is True
    assert rec._stand_down_power_w == 4100.0


class _Frozen:
    """A device stand-in that takes no attribute."""

    __slots__ = ()


def test_the_keep_alive_stamp_skips_a_device_that_cannot_take_it():
    cr._set_refresh(_Frozen(), True)          # must not raise
    cr._set_refresh(None, True)
    dev = SimpleNamespace()
    cr._set_refresh(dev, 1)
    assert dev.refresh_decided is True
