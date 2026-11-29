"""#1443 — a load shed through a service call comes back after a restart, and
the shed itself re-checks the user's opt-in.

The #896 ledger put back switches, input_booleans and setpoints. A load shed
by a SERVICE control (``keba.set_current`` with a shed value) left no record:
a restart left it at the shed value for good. Now the record holds the call
that puts it back, written before the shed like the others.
"""
from __future__ import annotations

import copy
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.features import shed_ledger as SL
from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)

LM = "custom_components.solar_energy_management.features.load_management"


class FakeStore:
    def __init__(self):
        self.data = None

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = copy.deepcopy(data)

    def async_delay_save(self, fn, _delay=0):
        self.data = copy.deepcopy(fn())


def _row(**over):
    row = {
        "friendly_name": "Pump", "power_rating": 1000, "is_available": True,
        "priority": 9, "is_critical": False, "is_controllable": True,
        "has_control_handle": True, "control_mode": "peak_only",
        "control": {"type": "service", "service": "keba.set_current",
                    "param": "current", "shed_value": 0, "restore_value": 10},
        "last_turned_on": dt_util.now() - timedelta(hours=2),
    }
    row.update(over)
    return row


@pytest.fixture
def lm(mock_hass):
    entry = MagicMock()
    entry.options = {"load_management_enabled": True}
    entry.entry_id = "e"
    with patch(f"{LM}.LoadDeviceDiscovery") as MD, patch(f"{LM}.Store"):
        MD.return_value = MagicMock()
        c = LoadManagementCoordinator(mock_hass, entry)
    c.disk = FakeStore()
    c._ledger = SL.ShedLedger(c.disk)
    c.calls = []
    c.seen_at_write = []
    mock_hass.states.get = MagicMock(return_value=None)

    async def call(domain, service, data, blocking=False):
        c.seen_at_write.append(copy.deepcopy(c.disk.data))
        c.calls.append((domain, service, dict(data)))
    mock_hass.services.async_call = AsyncMock(side_effect=call)
    c._devices["pump"] = _row()
    return c


@pytest.mark.asyncio
async def test_a_service_shed_leaves_a_record_before_the_write(lm):
    assert await lm._shed_device("pump", "EMERGENCY") is True
    assert lm.calls == [("keba", "set_current", {"current": 0})]
    rec = lm.seen_at_write[0]["records"]["pump"]
    assert (rec["kind"], rec["domain"], rec["service"], rec["data"]) == (
        "service", "keba", "set_current", {"current": 10})


@pytest.mark.asyncio
async def test_crash_then_start_puts_a_service_shed_back(lm):
    await lm._shed_device("pump", "EMERGENCY")
    lm.calls.clear()
    lm._devices_shed.clear()                       # the crash: memory gone
    lm._ledger = SL.ShedLedger(lm.disk)
    await lm._ledger.async_load()
    assert await lm.async_recover_pass() == 0
    assert lm.calls == [("keba", "set_current", {"current": 10})]
    assert lm.disk.data["records"] == {}


@pytest.mark.asyncio
async def test_a_day_old_service_record_is_dropped_not_replayed(lm):
    await lm._shed_device("pump", "EMERGENCY")
    lm.calls.clear()
    lm._devices_shed.clear()
    rec = lm.disk.data["records"]["pump"]
    rec["at"] = (dt_util.now() - timedelta(hours=30)).isoformat()
    lm._ledger = SL.ShedLedger(lm.disk)
    await lm._ledger.async_load()
    assert await lm.async_recover_pass() == 0
    assert lm.calls == [], "a stale 'set 10 A' could undo what somebody set since"
    assert lm.disk.data["records"] == {}


@pytest.mark.asyncio
async def test_a_load_the_surplus_engine_owns_now_is_not_restored_by_the_ledger(lm):
    await lm._shed_device("pump", "EMERGENCY")
    lm.calls.clear()
    lm._devices_shed.clear()
    lm._devices["pump"].update({"control_mode": "surplus", "surplus_managed": True})
    lm._ledger = SL.ShedLedger(lm.disk)
    await lm._ledger.async_load()
    await lm.async_recover_pass()
    assert lm.calls == [], "the surplus engine restarts it on its own criteria (#649)"
    assert lm.disk.data["records"] == {}


@pytest.mark.asyncio
async def test_the_shed_itself_rechecks_the_users_opt_in(lm):
    lm._devices["pump"]["control_mode"] = "off"    # changed after the picker ran
    assert await lm._shed_device("pump", "EMERGENCY") is False
    assert lm.calls == [] and (lm.disk.data or {}).get("records", {}) == {}


@pytest.mark.asyncio
async def test_no_record_in_watch_only_mode(lm):
    lm._observer_mode = True
    await lm._shed_device("pump", "EMERGENCY")
    assert (lm.disk.data or {}).get("records", {}) == {}
