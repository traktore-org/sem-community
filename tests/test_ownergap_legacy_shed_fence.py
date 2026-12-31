"""(2.3.0 review) The legacy shed path must obey the charger fence.

A load row with no ``control`` dict (an old discovered plug) used to be shed
and restored by ``load_device_discovery.turn_off_device`` / ``turn_on_device``,
a raw service call. Since #1460 it goes out through the load manager's
``_send``, the one seam. That skipped the charger-entity fence in ``_send``: a plug
row whose switch was the wallbox's own enable switch (#748) got turned off
by a peak shed. Now the fence runs before ANY load write.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)
from custom_components.solar_energy_management.features.shed_ledger import ShedLedger

WALLBOX_SWITCH = "switch.wallbox_enable"
WALLBOX_POWER = "sensor.wallbox_power"
PLUG_SWITCH = "switch.garage_plug"
PLUG = "load_device_plug"
WB = "load_device_ev_charger"


def _lm():
    lm = LoadManagementCoordinator.__new__(LoadManagementCoordinator)
    lm.hass = MagicMock()
    lm.hass.states.get = MagicMock(
        return_value=SimpleNamespace(state="on", attributes={}))
    lm.hass.services.async_call = AsyncMock()
    lm._observer_mode = False
    lm._devices_shed = []
    lm._ledger = ShedLedger(MagicMock(async_save=AsyncMock()))
    lm._shedding_now = set()
    lm._recover_noted = set()
    lm._last_shedding_time = None
    lm._last_restore_time = None
    lm.withheld_commands = []
    lm._can_shed_device = MagicMock(return_value=True)
    lm._can_restore_device = MagicMock(return_value=True)
    lm._save_device_configuration = AsyncMock()
    lm._trigger_callbacks = MagicMock()
    lm._log_shed = MagicMock()
    lm._peak_managed_elsewhere = MagicMock(return_value=False)
    disc = MagicMock()
    disc.turn_off_device = AsyncMock(return_value=True)
    disc.turn_on_device = AsyncMock(return_value=True)
    disc.get_device_current_state = MagicMock(return_value={"is_on": False, "current_power": 0.0})
    lm._device_discovery = disc
    lm._devices = {
        WB: {"device_type": "ev_charger", "start_stop_entity": WALLBOX_SWITCH,
             "power_entity": WALLBOX_POWER},
        PLUG: {"switch_entity": PLUG_SWITCH, "friendly_name": "Plug",
                "control_mode": "peak_only"},   # the user turned SEM control on (#1419)
    }
    return lm


@pytest.mark.asyncio
async def test_legacy_row_on_a_wallbox_switch_is_not_shed():
    lm = _lm()
    lm._devices[PLUG]["switch_entity"] = WALLBOX_SWITCH   # the #748 case
    assert await lm._shed_device(PLUG, "EMERGENCY") is False
    lm._device_discovery.turn_off_device.assert_not_awaited()
    lm.hass.services.async_call.assert_not_awaited()
    assert PLUG not in lm._devices_shed


@pytest.mark.asyncio
async def test_legacy_row_on_a_wallbox_switch_is_not_restored():
    lm = _lm()
    lm._devices[PLUG]["switch_entity"] = WALLBOX_SWITCH
    lm._devices[PLUG]["_pre_shed_was_on"] = True
    lm._devices_shed.append(PLUG)
    await lm._restore_device(PLUG)
    lm._device_discovery.turn_on_device.assert_not_awaited()
    lm.hass.services.async_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_ordinary_legacy_plug_is_still_shed_and_restored():
    lm = _lm()
    assert await lm._shed_device(PLUG, "EMERGENCY") is True
    lm._devices[PLUG]["_pre_shed_was_on"] = True
    await lm._restore_device(PLUG)
    sent = [c.args[:3] for c in lm.hass.services.async_call.await_args_list]
    assert sent == [("switch", "turn_off", {"entity_id": PLUG_SWITCH}),
                    ("switch", "turn_on", {"entity_id": PLUG_SWITCH})]


@pytest.mark.asyncio
async def test_observer_mode_still_withholds_the_legacy_write():
    lm = _lm()
    lm._observer_mode = True
    assert await lm._shed_device(PLUG, "EMERGENCY") is False
    lm.hass.services.async_call.assert_not_awaited()
    assert lm.withheld_commands
