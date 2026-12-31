"""#1523 — every way the load manager sheds a load and puts it back.

Proves the exact service call for each control type (current number,
service, input_boolean, a legacy current row), that a load found off is not
turned on by the restore, that a refused write keeps the ledger record, and
that one failing record never stops the recovery of the next.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.features import (
    load_management as LMOD,
    shed_ledger as SL,
)
from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)

LM = "custom_components.solar_energy_management.features.load_management"
BRAND = "wbx"


class FakeStore:
    """A disk: save keeps a copy, load returns it."""

    def __init__(self):
        self.data = None

    async def async_load(self):
        return copy.deepcopy(self.data)

    async def async_save(self, data):
        self.data = copy.deepcopy(data)


def _state(value, **attrs):
    s = MagicMock()
    s.state = value
    s.attributes = attrs
    return s


@pytest.fixture
def lm(mock_hass):
    entry = MagicMock()
    entry.options = {"load_management_enabled": True}
    entry.entry_id = "e"
    with patch(f"{LM}.LoadDeviceDiscovery") as MD, patch(f"{LM}.Store"):
        disc = MagicMock()
        MD.return_value = disc
        c = LoadManagementCoordinator(mock_hass, entry)
    c._device_discovery = disc
    c.disk = FakeStore()
    c._ledger = SL.ShedLedger(c.disk)
    c.states = {}
    c.calls = []
    c.refuse = False
    c.running = {}                 # device id -> is it on now
    mock_hass.states.get = MagicMock(side_effect=lambda e: c.states.get(e))

    async def call(domain, service, data, blocking=False):
        if c.refuse:
            raise RuntimeError("device said no")
        c.calls.append((domain, service, dict(data)))
    mock_hass.services.async_call = AsyncMock(side_effect=call)
    disc.get_device_current_state = MagicMock(
        side_effect=lambda info: {"is_on": c.running.get(info["id"], True),
                                  "current_power": 100})
    return c


def _add(lm, device_id="load", **row):
    base = {
        "id": device_id, "friendly_name": device_id.title(), "power_rating": 100,
        "is_available": True, "priority": 5, "is_critical": False,
        "is_controllable": True, "has_control_handle": True,
        "control_mode": "peak_only",
        "last_turned_on": dt_util.now() - timedelta(hours=2),
    }
    base.update(row)
    lm._devices[device_id] = base
    lm.running[device_id] = True
    return base


async def _shed(lm, device_id="load"):
    assert await lm._shed_device(device_id, "EMERGENCY") is True
    lm.running[device_id] = False
    lm._devices[device_id]["last_turned_off"] = dt_util.now() - timedelta(hours=1)
    lm.calls.clear()


# ── shed, by control type ──────────────────────────────────────────────────


async def test_a_current_number_is_set_to_zero_and_handed_back_unwritten(lm):
    entity = "number.box_current"
    row = _add(lm, control={"type": "current", "entity": entity, "original_value": 10})
    lm.states[entity] = _state("eco")                 # reads no number
    assert await lm._shed_device("load", "EMERGENCY") is True
    assert lm.calls == [("number", "set_value", {"entity_id": entity, "value": 0})]
    assert row["_pre_shed_current"] == 10             # the row's own default
    assert lm._ledger.records == {}                   # the charger's to restore

    await _shed_done(lm)
    await lm._restore_device("load")
    assert lm.calls == []                             # its own loop sets the amps
    assert lm._devices_shed == []


async def _shed_done(lm, device_id="load"):
    lm.running[device_id] = False
    lm._devices[device_id]["last_turned_off"] = dt_util.now() - timedelta(hours=1)
    lm.calls.clear()


async def test_a_service_load_is_shed_and_restored_by_its_two_values(lm):
    _add(lm, control={"type": "service", "service": f"{BRAND}.set_limit",
                      "param": "limit", "shed_value": 6, "restore_value": 16})
    assert await lm._shed_device("load", "EMERGENCY") is True
    assert lm.calls == [(BRAND, "set_limit", {"limit": 6})]
    record = lm.disk.data["records"]["load"]
    assert (record["kind"], record["data"]) == (SL.KIND_SERVICE, {"limit": 16})

    await _shed_done(lm)
    await lm._restore_device("load")
    assert lm.calls == [(BRAND, "set_limit", {"limit": 16})]
    assert lm._devices_shed == [] and lm.disk.data["records"] == {}


async def test_an_input_boolean_found_on_is_turned_off_and_on_again(lm):
    entity = "input_boolean.heater"
    row = _add(lm, control={"type": "input_boolean", "entity": entity})
    lm.states[entity] = _state("on")
    await _shed(lm)
    assert row["_pre_shed_was_on"] is True
    await lm._restore_device("load")
    assert lm.calls == [("input_boolean", "turn_on", {"entity_id": entity})]


async def test_an_input_boolean_found_off_is_not_turned_on(lm, caplog):
    entity = "input_boolean.heater"
    row = _add(lm, control={"type": "input_boolean", "entity": entity})
    lm.states[entity] = _state("off")
    assert await lm._shed_device("load", "EMERGENCY") is True
    assert lm.calls == [("input_boolean", "turn_off", {"entity_id": entity})]
    await _shed_done(lm)
    row.pop("_pre_shed_was_on")                       # a restart forgot it
    with caplog.at_level(logging.INFO, logger=LMOD.__name__):
        await lm._restore_device("load")
    assert lm.calls == []
    assert f"Skipping restore of {entity}" in caplog.text
    assert lm._devices_shed == []


async def test_a_switch_whose_state_before_is_unknown_is_read_at_restore(lm, caplog):
    entity = "switch.pump"
    row = _add(lm, control={"type": "switch", "entity": entity})
    lm.states[entity] = _state("on")
    await _shed(lm)
    row.pop("_pre_shed_was_on")
    lm.states[entity] = _state("off")
    with caplog.at_level(logging.INFO, logger=LMOD.__name__):
        await lm._restore_device("load")
    assert lm.calls == []
    assert f"Skipping restore of {entity}" in caplog.text


async def test_a_setpoint_that_reads_no_number_is_floored_without_a_record(lm):
    entity = "number.rod_power"
    row = _add(lm, control={"type": "setpoint", "entity": entity})
    lm.states[entity] = _state("heating", min=0)
    assert await lm._shed_device("load", "EMERGENCY") is True
    assert lm.calls == [("number", "set_value", {"entity_id": entity, "value": 0.0})]
    assert row["_pre_shed_setpoint"] is None
    assert lm._ledger.records == {}


# ── legacy rows (no control mapping) ───────────────────────────────────────


async def test_a_legacy_current_row_writes_zero_to_its_number(lm):
    entity = "number.old_box_current"
    _add(lm, control_type="current", switch_entity=entity)
    lm.states[entity] = _state("16")
    await lm._shed_device("load", "EMERGENCY")
    assert lm.calls == [("number", "set_value", {"entity_id": entity, "value": 0})]

    await _shed_done(lm)
    await lm._restore_device("load")
    assert lm.calls == [] and lm._devices_shed == []  # marked restored, no write


async def test_a_legacy_current_row_without_a_number_uses_its_service(lm):
    _add(lm, control_type="current", charger_service=f"{BRAND}.set_current")
    await lm._shed_device("load", "EMERGENCY")
    assert lm.calls == [(BRAND, "set_current", {"current": 0})]


async def test_a_legacy_row_without_a_switch_cannot_be_shed(lm, caplog):
    _add(lm)
    with caplog.at_level(logging.WARNING, logger=LMOD.__name__):
        assert await lm._shed_device("load", "EMERGENCY") is False
    assert "Cannot turn off load: no switch entity configured" in caplog.text
    assert lm.calls == [] and lm._devices_shed == []


async def test_a_legacy_switch_with_an_unknown_past_reads_its_entity(lm):
    row = _add(lm, switch_entity="switch.old", entity_id="switch.old")
    lm.states["switch.old"] = _state("on")
    await _shed(lm)
    row.pop("_pre_shed_was_on")
    await lm._restore_device("load")
    assert lm.calls == [("switch", "turn_on", {"entity_id": "switch.old"})]


# ── gates and failures ─────────────────────────────────────────────────────


async def test_an_unknown_load_or_one_that_is_off_is_not_shed(lm):
    assert await lm._shed_device("nobody", "EMERGENCY") is False
    await lm._restore_device("nobody")                # never shed: nothing to do
    _add(lm, control={"type": "switch", "entity": "switch.pump"})
    lm.running["load"] = False
    assert await lm._shed_device("load", "EMERGENCY") is False
    assert lm.calls == []


async def test_a_progressive_shed_waits_for_the_meter_to_answer(lm):
    _add(lm, "first", control={"type": "switch", "entity": "switch.first"})
    _add(lm, "second", control={"type": "switch", "entity": "switch.second"})
    lm.states["switch.first"] = _state("on")
    lm.states["switch.second"] = _state("on")
    assert await lm._shed_device("first", "PROGRESSIVE") is True
    assert await lm._shed_device("second", "PROGRESSIVE") is False
    assert lm.calls == [("switch", "turn_off", {"entity_id": "switch.first"})]


async def test_a_refused_shed_is_an_error_and_keeps_its_record(lm, caplog):
    entity = "switch.pump"
    _add(lm, control={"type": "switch", "entity": entity})
    lm.states[entity] = _state("on")
    lm.refuse = True
    with caplog.at_level(logging.ERROR, logger=LMOD.__name__):
        assert await lm._shed_device("load", "EMERGENCY") is False
    assert "Failed to shed device load: device said no" in caplog.text
    assert "load" in lm._ledger.records               # the write may have landed
    assert lm._devices_shed == []


async def test_a_load_just_shed_is_not_restored_inside_its_minimum_off_time(lm):
    entity = "switch.pump"
    _add(lm, control={"type": "switch", "entity": entity})
    lm.states[entity] = _state("on")
    await _shed(lm)
    lm._devices["load"]["last_turned_off"] = dt_util.now()
    await lm._restore_device("load")
    assert lm.calls == [] and lm._devices_shed == ["load"]


async def test_a_shed_charger_row_is_released_without_a_write(lm):
    entity = "switch.pump"
    row = _add(lm, control={"type": "switch", "entity": entity})
    lm.states[entity] = _state("on")
    await _shed(lm)
    row["device_type"] = "ev_charger"                 # the charger owner's now
    await lm._restore_device("load")
    assert lm.calls == []
    assert lm._devices_shed == [] and lm._ledger.records == {}


def test_a_failing_decision_log_never_costs_a_shed(lm, caplog):
    _add(lm)
    lm.decision_log = object()                        # cannot take a record
    with patch("custom_components.solar_energy_management.coordinator."
               "decision_log.record_shed", side_effect=RuntimeError("log full")), \
            caplog.at_level(logging.DEBUG, logger=LMOD.__name__):
        lm._log_shed("load", "EMERGENCY", shed=True)
    assert "decision log: shed record failed" in caplog.text


# ── the ledger probe ───────────────────────────────────────────────────────


def test_a_probe_leaves_no_record_for_what_it_cannot_put_back(lm):
    assert lm._probe_service({"service": "set_limit"}) is None      # no domain
    assert lm._probe_service({"service": ""}) is None
    assert lm._probe_entity("switch", "switch.gone") is None        # no state
    lm.states["number.rod"] = _state("heating")
    assert lm._probe_entity("setpoint", "number.rod") is None       # no number


def test_what_shed_loads_drew_ignores_unreadable_numbers_and_phase_sheds(lm):
    _add(lm, "a", shed_draw_w="n/a", power_rating=400)
    _add(lm, "b", shed_draw_w=250, power_rating=0)
    _add(lm, "c", shed_draw_w=900)
    lm._devices_shed = ["a", "b", "c"]
    lm._phase_shed_ids["c"] = "L1"                    # the phase guard's own
    assert lm._shed_draw_w() == 650.0


# ── recovery never stops at one failing record ─────────────────────────────


def _two_records(lm):
    for name in ("bad", "good"):
        entity = f"switch.{name}"
        lm.states[entity] = _state("off")
        lm._ledger.records[name] = SL.make_record(
            SL.KIND_SWITCH, "switch", entity, found_on=True)
    real = lm._recover_one

    async def one(device_id, *, needs_device):
        if device_id == "bad":
            raise RuntimeError("registry gone")
        return await real(device_id, needs_device=needs_device)
    lm._recover_one = one


async def test_start_up_pass_goes_on_after_a_failing_record(lm, caplog):
    _two_records(lm)
    with caplog.at_level(logging.WARNING, logger=LMOD.__name__):
        assert await lm.async_recover_pass() == 1
    assert "Shed recovery failed for bad" in caplog.text
    assert lm.calls == [("switch", "turn_on", {"entity_id": "switch.good"})]


async def test_shutdown_restore_goes_on_after_a_failing_record(lm, caplog):
    _two_records(lm)
    with caplog.at_level(logging.WARNING, logger=LMOD.__name__):
        assert await lm.async_restore_all_shed() == 1
    assert "Could not restore bad on shutdown" in caplog.text
    assert lm.calls == [("switch", "turn_on", {"entity_id": "switch.good"})]


async def test_a_failing_queued_record_leaves_the_queue(lm, caplog):
    _two_records(lm)
    lm._recover_due.update({"bad", "good"})
    with caplog.at_level(logging.WARNING, logger=LMOD.__name__):
        await lm._recover_left_rows()
    assert "Shed recovery failed for bad" in caplog.text
    assert lm._recover_due == set()                   # neither is tried again
    assert lm.calls == [("switch", "turn_on", {"entity_id": "switch.good"})]


async def test_a_record_that_is_gone_counts_as_dropped(lm):
    assert await lm._recover_one("gone", needs_device=False) == "dropped"
    assert lm.calls == []


async def test_the_recovery_loop_gives_up_and_names_what_stayed_dark(lm, monkeypatch, caplog):
    slept = []

    async def nap(seconds):
        slept.append(seconds)
    monkeypatch.setattr(asyncio, "sleep", nap)
    lm.states["switch.dark"] = _state("unavailable")
    lm._ledger.records["dark"] = SL.make_record(
        SL.KIND_SWITCH, "switch", "switch.dark", found_on=True)
    with caplog.at_level(logging.DEBUG, logger=LMOD.__name__):
        await lm._recovery_loop()
    assert slept == [lm._RECOVERY_PAUSE_S] * lm._RECOVERY_PASSES
    assert "Shed recovery: no devices known yet" in caplog.text
    assert "1 load(s) never became readable: ['dark']" in caplog.text
    assert lm.calls == []
