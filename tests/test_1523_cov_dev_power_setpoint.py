"""#1523 — a watt setpoint load at its edges.

Proves what a number-driven load does without a control entity, with an
entity that is an ampere knob, with a value that is no number, inside its
minimum on/off time and when the device refuses the write. Each case checks
the exact service call, or that none went out.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock


from custom_components.solar_energy_management.devices import power_setpoint as PS
from custom_components.solar_energy_management.devices.base import DeviceState
from custom_components.solar_energy_management.devices.power_setpoint import (
    PowerSetpointDevice,
)

ENTITY = "number.rod_power"
AMPS = "number.rod_current"


def _hass(state="0", **attrs):
    hass = MagicMock()
    hass.data = {}
    hass.states.get = MagicMock(return_value=SimpleNamespace(
        state=state, attributes=attrs))
    hass.services.async_call = AsyncMock()
    return hass


def _watt_hass(state="0", **extra):
    attrs = {"min": 0.0, "max": 3000.0, "step": 1.0, "unit_of_measurement": "W"}
    attrs.update(extra)
    return _hass(state, **attrs)


def _amp_hass(state="6"):
    return _hass(state, min=0.0, max=32.0, step=1.0, unit_of_measurement="A")


def _device(hass, entity_id=ENTITY, **kw):
    kw.setdefault("rated_power", 3000.0)
    return PowerSetpointDevice(hass=hass, device_id="rod", name="Rod",
                               entity_id=entity_id, **kw)


def _running(dev, watts=1000.0):
    dev._status.state = DeviceState.ACTIVE
    dev._status.current_consumption_w = watts
    dev._status.allocated_power_w = watts


# ── no control entity: nothing is read, nothing is written ─────────────────


async def test_a_load_without_an_entity_never_writes():
    hass = _watt_hass()
    dev = _device(hass, entity_id=None)
    assert dev.scale_to_watts() is None
    assert dev.expected_draw_w(1500.0) is None
    assert dev.heater_full_w() is None
    assert dev._observed_watts() is None
    assert await dev._write(1500.0) == 0.0
    assert await dev.activate(1500.0) == 0.0
    await dev.deactivate()
    hass.services.async_call.assert_not_awaited()
    assert dev.status.state != DeviceState.ACTIVE


# ── an ampere knob is not a power setpoint ─────────────────────────────────


async def test_an_ampere_entity_is_not_written_and_the_log_says_why(caplog):
    hass = _amp_hass()
    dev = _device(hass, entity_id=AMPS)
    assert dev.scale_to_watts() is None
    assert dev.expected_draw_w(1500.0) is None
    assert dev.heater_full_w() is None
    assert dev._observed_watts() is None
    with caplog.at_level(logging.WARNING, logger=PS.__name__):
        assert await dev.activate(1500.0) == 0.0
    hass.services.async_call.assert_not_awaited()
    assert not dev.is_active                    # nothing written = not running
    assert "does not read as a power setpoint" in caplog.text


def test_a_band_run_on_an_ampere_entity_has_no_stale_target():
    dev = _device(_amp_hass(), entity_id=AMPS)
    assert dev.target_stale is False            # not running at all
    _running(dev, 500.0)
    assert dev.target_stale is False            # no band run, and no full power


# ── bounds and clamping ────────────────────────────────────────────────────


def test_bounds_ask_the_unit_themselves_when_no_scale_is_given():
    dev = _device(_watt_hass(min=100.0, max=2000.0, step=50.0))
    assert dev._bounds() == (100.0, 2000.0, 50.0)


def test_swapped_bounds_are_put_in_order():
    dev = _device(_watt_hass(min=2000.0, max=100.0))
    low, high, _step = dev._bounds(1.0)
    assert (low, high) == (100.0, 2000.0)


def test_a_value_that_is_no_number_clamps_to_the_floor():
    dev = _device(_watt_hass(min=100.0, max=2000.0))
    assert dev._clamp("much", 1.0) == 100.0
    assert dev.expected_draw_w("much") is None


def test_a_state_that_is_no_number_is_not_an_observation():
    dev = _device(_watt_hass(state="heating"))
    assert dev._observed_watts() is None


# ── belief follows the number ──────────────────────────────────────────────


def test_a_load_already_believed_running_is_not_adopted_twice():
    dev = _device(_watt_hass(state="1200"))
    _running(dev, 1200.0)
    assert dev.adopt_if_running() is False


def test_a_running_load_keeps_its_books_on_the_live_number():
    dev = _device(_watt_hass(state="1800"))
    _running(dev, 1000.0)
    assert dev.sync_belief_to_observation() is True
    assert dev.status.current_consumption_w == 1800.0
    assert dev.status.allocated_power_w == 1800.0
    assert dev.sync_belief_to_observation() is False   # same number: no change


# ── activate / adjust / deactivate at their limits ─────────────────────────


async def test_activate_waits_out_the_minimum_off_time():
    hass = _watt_hass()
    dev = _device(hass)
    dev.min_off_seconds = 180
    dev._last_deactivated = datetime.now() - timedelta(seconds=30)
    assert await dev.activate(1500.0) == 0.0
    hass.services.async_call.assert_not_awaited()

    dev._last_deactivated = datetime.now() - timedelta(seconds=600)
    assert await dev.activate(1500.0) == 1500.0
    hass.services.async_call.assert_awaited_once_with(
        "number", "set_value", {"entity_id": ENTITY, "value": 1500.0},
        blocking=True)


async def test_a_refused_start_is_an_error_not_a_running_load(caplog):
    hass = _watt_hass()
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("out of range"))
    dev = _device(hass)
    with caplog.at_level(logging.ERROR, logger=PS.__name__):
        assert await dev.activate(1500.0) == 0.0
    assert dev.status.state == DeviceState.ERROR
    assert dev.status.error_message == "out of range"
    assert "Failed to set Rod to 1500W" in caplog.text


async def test_a_write_of_zero_watts_does_not_start_the_load():
    hass = _watt_hass()
    dev = _device(hass)
    assert await dev.activate(0.0) == 0.0
    assert not dev.is_active
    assert dev.status.activation_count == 0


async def test_a_refused_adjust_keeps_the_old_draw(caplog):
    hass = _watt_hass(state="1000")
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("busy"))
    dev = _device(hass)
    _running(dev, 1000.0)
    with caplog.at_level(logging.ERROR, logger=PS.__name__):
        assert await dev.adjust_power(2000.0) == 1000.0
    assert "Failed to adjust Rod to 2000W" in caplog.text


async def test_deactivate_waits_out_the_minimum_on_time():
    hass = _watt_hass(state="1000")
    dev = _device(hass)
    _running(dev, 1000.0)
    dev.min_on_seconds = 300
    dev._last_activated = datetime.now() - timedelta(seconds=20)
    await dev.deactivate()
    hass.services.async_call.assert_not_awaited()
    assert dev.is_active


async def test_a_refused_stop_leaves_the_load_believed_on(caplog):
    hass = _watt_hass(state="1000", min=0.0)
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("offline"))
    dev = _device(hass)
    _running(dev, 1000.0)
    with caplog.at_level(logging.ERROR, logger=PS.__name__):
        await dev.deactivate()
    hass.services.async_call.assert_awaited_once_with(
        "number", "set_value", {"entity_id": ENTITY, "value": 0.0},
        blocking=True)
    assert dev.is_active
    assert "Failed to stop Rod" in caplog.text
