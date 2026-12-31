"""#1523 — a switch load and a climate unit: the wait before a start, a refused stop.

Proves that a load with an activation delay starts only after the surplus has
lasted that long, and that a stop the device refuses leaves the load in the
error state with the device's words, after exactly one call.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from custom_components.solar_energy_management.devices import base as B
from custom_components.solar_energy_management.devices.base import (
    ClimateDevice,
    DeviceState,
    SwitchDevice,
)

PLUG = "switch.pump"
UNIT = "climate.split"


def _hass(refuse=False):
    hass = MagicMock()
    hass.data = {}
    hass.states.get = MagicMock(return_value=SimpleNamespace(
        state="on", attributes={}))
    hass.services.async_call = AsyncMock(
        side_effect=RuntimeError("device offline") if refuse else None)
    return hass


def _running(dev, watts):
    dev._status.state = DeviceState.ACTIVE
    dev._status.current_consumption_w = watts
    dev._last_activated = datetime.now() - timedelta(hours=1)


def test_a_load_starts_only_after_the_surplus_has_lasted_its_delay():
    dev = SwitchDevice(hass=_hass(), device_id="pump", name="Pump",
                       rated_power=800.0, entity_id=PLUG)
    dev.activation_delay_seconds = 120
    assert dev.can_activate() is False                 # the clock starts now
    assert dev.can_activate() is False                 # 0 s of 120 s
    dev._surplus_since = datetime.now() - timedelta(seconds=121)
    assert dev.can_activate() is True


async def test_a_switch_that_refuses_the_stop_is_in_error(caplog):
    hass = _hass(refuse=True)
    dev = SwitchDevice(hass=hass, device_id="pump", name="Pump",
                       rated_power=800.0, entity_id=PLUG)
    _running(dev, 800.0)
    with caplog.at_level(logging.ERROR, logger=B.__name__):
        await dev.deactivate()
    hass.services.async_call.assert_awaited_once_with(
        "homeassistant", "turn_off", {"entity_id": PLUG}, blocking=True)
    assert dev.status.state == DeviceState.ERROR
    assert dev.status.error_message == "device offline"
    assert "Failed to deactivate Pump: device offline" in caplog.text


async def test_a_climate_unit_that_refuses_the_stop_is_in_error(caplog):
    hass = _hass(refuse=True)
    dev = ClimateDevice(hass=hass, device_id="split", name="Split",
                        rated_power=1200.0, entity_id=UNIT)
    _running(dev, 1200.0)
    with caplog.at_level(logging.ERROR, logger=B.__name__):
        await dev.deactivate()
    assert hass.services.async_call.await_args.args[:3] == (
        "climate", "set_hvac_mode", {"entity_id": UNIT, "hvac_mode": "off"})
    assert dev.status.state == DeviceState.ERROR
    assert dev.status.error_message == "device offline"
    assert "Failed to deactivate Split: device offline" in caplog.text


async def test_a_climate_unit_is_on_or_off_never_in_between():
    dev = ClimateDevice(hass=_hass(), device_id="split", name="Split",
                        rated_power=1200.0, entity_id=UNIT)
    assert await dev.adjust_power(500.0) == 0.0        # off: takes nothing
    _running(dev, 1200.0)
    assert await dev.adjust_power(500.0) == 1200.0     # on: what it draws
    told = dev.to_dict()
    assert told["hvac_mode"] == dev.hvac_mode
    assert told["target_temperature"] == dev.target_temperature
