"""#1523 — the shed ledger's own decisions and its failure paths.

Proves what the ledger does with a setpoint record, a broken service record,
a disk that fails, a write with no answer, and the stand-alone recovery's
start-up loop, stop handler and shutdown. Every write goes to a recorded
stand-in and is checked call by call.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.features import shed_ledger as SL

ENT = "switch.fridge"
NUM = "number.boiler_power"


class FakeStore:
    """A disk: save keeps a copy, load returns it."""

    def __init__(self, data=None):
        self.data = data

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = copy.deepcopy(data)


def _state(value):
    s = MagicMock()
    s.state = value
    s.attributes = {}
    return s


def _switch_record():
    return SL.make_record(SL.KIND_SWITCH, "switch", ENT, found_on=True)


@pytest.fixture
def helper(mock_hass):
    """The stand-alone recovery over a fake disk with one shed switch."""
    disk = FakeStore({"records": {"fridge": _switch_record()}})
    with patch("homeassistant.helpers.storage.Store", return_value=disk):
        h = SL.OrphanRecovery(mock_hass, observer=False)
    h.disk = disk
    h.states = {ENT: _state("off")}
    h.calls = []
    mock_hass.states.get = MagicMock(side_effect=lambda e: h.states.get(e))

    async def call(domain, service, data, blocking=False):
        h.calls.append((domain, service, dict(data)))
    mock_hass.services.async_call = AsyncMock(side_effect=call)
    return h


# ── resolve(): one record against the state now ────────────────────────────


def test_setpoint_still_at_the_shed_value_is_put_back():
    rec = SL.make_record(SL.KIND_SETPOINT, "number", NUM, found=2000.0,
                         shed_value=0.0)
    assert SL.resolve(rec, _state("0.2")) == (
        SL.RESTORE, ("number", "set_value", {"entity_id": NUM, "value": 2000.0}))


def test_setpoint_changed_by_hand_is_dropped():
    rec = SL.make_record(SL.KIND_SETPOINT, "number", NUM, found=2000.0,
                         shed_value=0.0)
    assert SL.resolve(rec, _state("1500")) == (SL.DROP, None)


def test_setpoint_without_a_found_value_is_dropped():
    rec = SL.make_record(SL.KIND_SETPOINT, "number", NUM, shed_value=0.0)
    assert SL.resolve(rec, _state("0")) == (SL.DROP, None)


def test_setpoint_that_reads_no_number_waits():
    rec = SL.make_record(SL.KIND_SETPOINT, "number", NUM, found=2000.0,
                         shed_value=0.0)
    assert SL.resolve(rec, _state("heating")) == (SL.WAIT, None)


@pytest.mark.parametrize("broken", [
    {"domain": "", "service": "set_current", "data": {"current": 16}},
    {"domain": "charger", "service": "", "data": {"current": 16}},
    {"domain": "charger", "service": "set_current", "data": "16"},
])
def test_service_record_with_a_missing_part_is_dropped(broken):
    rec = {"kind": SL.KIND_SERVICE, "at": dt_util.now().isoformat(), **broken}
    assert SL.resolve(rec, None) == (SL.DROP, None)


def test_fresh_service_record_is_the_call_that_puts_it_back():
    rec = SL.make_service_record("charger", "set_current", {"current": 16})
    assert SL.resolve(rec, None) == (
        SL.RESTORE, ("charger", "set_current", {"current": 16}))


# ── ShedLedger: the disk may fail, the shed may not ────────────────────────


async def test_unreadable_disk_leaves_an_empty_ledger_and_says_so(caplog):
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=OSError("disk"))
    ledger = SL.ShedLedger(store)
    with caplog.at_level(logging.WARNING, logger=SL.__name__):
        await ledger.async_load()
    assert ledger.records == {}
    assert "Shed ledger could not be read" in caplog.text


async def test_remember_reports_a_failed_save(caplog):
    store = MagicMock()
    store.async_save = AsyncMock(side_effect=OSError("full"))
    ledger = SL.ShedLedger(store)
    with caplog.at_level(logging.WARNING, logger=SL.__name__):
        assert await ledger.async_remember("fridge", _switch_record()) is False
    assert "fridge" in ledger.records          # kept in memory all the same
    assert "could not be saved" in caplog.text


def test_drop_soon_without_a_loop_still_forgets_in_memory():
    store = MagicMock()
    store.async_save = MagicMock()
    ledger = SL.ShedLedger(store)
    ledger.records["fridge"] = _switch_record()
    ledger.drop_soon("fridge")
    assert ledger.records == {}
    store.async_save.assert_not_called()       # no loop: nothing scheduled


async def test_drop_soon_saves_once_the_loop_runs():
    disk = FakeStore({"records": {"fridge": _switch_record()}})
    ledger = SL.ShedLedger(disk)
    await ledger.async_load()
    ledger.drop_soon("fridge")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert disk.data == {"records": {}}


# ── OrphanRecovery ─────────────────────────────────────────────────────────


async def test_nothing_on_disk_starts_nothing(mock_hass):
    with patch("homeassistant.helpers.storage.Store", return_value=FakeStore()):
        h = SL.OrphanRecovery(mock_hass)
    mock_hass.async_create_task = MagicMock()
    assert await h.async_start() is False
    mock_hass.async_create_task.assert_not_called()
    mock_hass.bus.async_listen_once.assert_not_called()


async def test_unreadable_entity_keeps_the_record_and_writes_nothing(helper):
    helper.states[ENT] = _state("unavailable")
    await helper.ledger.async_load()
    assert await helper.async_pass() == 1
    assert helper.calls == []
    assert "fridge" in helper.ledger.records


async def test_one_failing_record_does_not_stop_the_next(helper, caplog):
    await helper.ledger.async_load()
    helper.ledger.records["bad"] = _switch_record()
    helper.ledger.records["bad"]["entity"] = "switch.bad"
    helper.states["switch.bad"] = _state("off")

    async def call(domain, service, data, blocking=False):
        if data["entity_id"] == ENT:
            raise RuntimeError("device said no")
        helper.calls.append((domain, service, dict(data)))
    helper.hass.services.async_call = AsyncMock(side_effect=call)
    with caplog.at_level(logging.WARNING, logger=SL.__name__):
        assert await helper.async_pass() == 1
    assert "Shed recovery failed for fridge" in caplog.text
    assert helper.calls == [("switch", "turn_on", {"entity_id": "switch.bad"})]
    assert list(helper.ledger.records) == ["fridge"]


async def test_old_record_is_still_restored_and_the_age_is_logged(helper, caplog):
    await helper.ledger.async_load()
    old = (dt_util.now() - SL.STALE_AFTER - timedelta(hours=1)).isoformat()
    helper.ledger.records["fridge"]["at"] = old
    with caplog.at_level(logging.WARNING, logger=SL.__name__):
        assert await helper.async_pass() == 0
    assert "from a shed record" in caplog.text
    assert helper.calls == [("switch", "turn_on", {"entity_id": ENT})]


async def test_write_without_an_answer_keeps_the_record(helper, caplog):
    await helper.ledger.async_load()
    with patch("custom_components.solar_energy_management.utils.answered_call"
               ".async_call_answered",
               AsyncMock(side_effect=TimeoutError("no answer after 10 s"))), \
            caplog.at_level(logging.WARNING, logger=SL.__name__):
        assert await helper.async_pass() == 1
    assert "timed out (no answer after 10 s)" in caplog.text
    assert "fridge" in helper.disk.data["records"]


async def test_start_up_loop_stops_when_the_ledger_is_empty(helper, monkeypatch):
    slept = []

    async def nap(seconds):
        slept.append(seconds)
    monkeypatch.setattr(asyncio, "sleep", nap)
    await helper.ledger.async_load()
    await helper._loop()
    assert helper.calls == [("switch", "turn_on", {"entity_id": ENT})]
    assert slept == []                         # done in the first pass


async def test_start_up_loop_gives_up_after_its_passes(helper, monkeypatch):
    slept = []

    async def nap(seconds):
        slept.append(seconds)
    monkeypatch.setattr(asyncio, "sleep", nap)
    helper.states[ENT] = _state("unknown")     # never readable
    await helper.ledger.async_load()
    await helper._loop()
    assert slept == [SL.OrphanRecovery.PAUSE_S] * SL.OrphanRecovery.PASSES
    assert helper.calls == [] and "fridge" in helper.ledger.records


async def test_ha_stop_runs_one_pass(helper):
    await helper.ledger.async_load()
    helper._unsub = MagicMock()
    await helper._on_stop(None)
    assert helper._unsub is None
    assert helper.calls == [("switch", "turn_on", {"entity_id": ENT})]
    assert helper.disk.data == {"records": {}}


async def test_shutdown_drops_the_listener_cancels_the_loop_and_restores(helper):
    await helper.ledger.async_load()
    unsub, task = MagicMock(), MagicMock()
    helper._unsub, helper._task = unsub, task
    await helper.async_shutdown()
    unsub.assert_called_once_with()
    task.cancel.assert_called_once_with()
    assert helper._unsub is None and helper._task is None
    assert helper.calls == [("switch", "turn_on", {"entity_id": ENT})]
