"""#1523 — a heat pump's step-down when it cannot be sent or taken back.

Proves that a step-down by setpoint writes the lowered target and keeps the
old one, and that a pump with no readable setpoint, one already at its
minimum, a refused write or observer mode leaves the pump unchanged and says
which case it was. The same for the release, and for a saved step-down that
no longer reads as SEM's.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from custom_components.solar_energy_management.devices import (
    heat_pump_controller as HP,
)
from custom_components.solar_energy_management.devices.base import DeviceState
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
    SGReadyState,
)
from custom_components.solar_energy_management.tests.test_1062_hot_water_fields import (
    _Hass,
)

UNIT = "climate.pump"
SG1, SG2 = "switch.sg1", "switch.sg2"


def _climate_pump(hass, target=21.0, **kw):
    hass.set(UNIT, "heat", temperature=target, min_temp=5, max_temp=30)
    kw.setdefault("step_down", "setpoint")
    return HeatPumpController(hass, climate_entity_id=UNIT, rated_power=2000.0,
                              min_power_threshold=2000.0, **kw)


def _relay_pump(hass, **kw):
    hass.set(SG1, "off")
    hass.set(SG2, "off")
    kw.setdefault("step_down", "block")
    return HeatPumpController(hass, relay1_entity_id=SG1, relay2_entity_id=SG2,
                              rated_power=2000.0, min_power_threshold=2000.0, **kw)


def _writes(hass):
    return [(c.args[0], c.args[1], c.args[2])
            for c in hass.services.async_call.await_args_list]


# ── step down by setpoint ──────────────────────────────────────────────────


async def test_step_down_lowers_the_target_by_the_boost_offset():
    hass = _Hass()
    hp = _climate_pump(hass, target=21.0)
    assert await hp.step_down() is True
    lowered = 21.0 - abs(hp.boost_offset)
    assert _writes(hass) == [
        ("climate", "set_temperature", {"entity_id": UNIT, "temperature": lowered})]
    assert hp._last_step_down_path == "setpoint"
    assert hp.step_down_memo() == {
        "action": "setpoint", "restore": 21.0, "target": lowered}
    assert hp.can_step_down() is False                 # already stepped down


async def test_a_pump_with_no_readable_setpoint_is_not_stepped_down():
    hass = _Hass()
    hp = _climate_pump(hass)
    hass.set(UNIT, "heat")                             # no target temperature
    assert hp.step_down_ready is False
    assert await hp.step_down() is False
    assert hp._last_step_down_path == "no_setpoint"
    assert _writes(hass) == []


async def test_a_pump_at_its_minimum_is_not_stepped_down():
    hass = _Hass()
    hp = _climate_pump(hass)
    hass.set(UNIT, "heat", temperature=hp.min_setpoint)
    assert await hp.step_down() is False
    assert hp._last_step_down_path == "at_minimum"
    assert _writes(hass) == []


async def test_a_refused_step_down_write_is_an_error_and_not_believed(caplog):
    hass = _Hass()
    hp = _climate_pump(hass)
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("cloud 400"))
    with caplog.at_level(logging.ERROR, logger=HP.__name__):
        assert await hp.step_down() is False
    assert "step-down setpoint write failed: cloud 400" in caplog.text
    assert hp._last_step_down_path == "setpoint_failed"
    assert hp.step_down_memo() is None


async def test_observer_mode_withholds_the_step_down():
    hass = _Hass()
    hp = _climate_pump(hass)
    hp.observer_mode = True
    assert await hp.step_down() is False
    assert hp._last_step_down_path == "withheld"
    assert _writes(hass) == []
    assert hp.withheld_commands[-1]["service"] == "climate.set_temperature"


async def test_a_pump_with_step_down_off_sends_nothing():
    hass = _Hass()
    hp = _climate_pump(hass, step_down="off")
    assert hp.step_down_ready is False
    assert await hp.step_down() is False
    assert _writes(hass) == []


# ── the release ────────────────────────────────────────────────────────────


async def test_release_puts_the_old_target_back():
    hass = _Hass()
    hp = _climate_pump(hass, target=21.0)
    await hp.step_down()
    hass.services.async_call.reset_mock()
    assert await hp.release_step_down() is True
    assert _writes(hass) == [
        ("climate", "set_temperature", {"entity_id": UNIT, "temperature": 21.0})]
    assert hp.step_down_memo() is None


async def test_releasing_a_pump_that_is_not_stepped_down_is_done_at_once():
    hass = _Hass()
    hp = _climate_pump(hass)
    assert await hp.release_step_down() is True
    assert _writes(hass) == []


async def test_a_refused_release_keeps_the_step_down(caplog):
    hass = _Hass()
    hp = _climate_pump(hass, target=21.0)
    await hp.step_down()
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("offline"))
    with caplog.at_level(logging.ERROR, logger=HP.__name__):
        assert await hp.release_step_down() is False
    assert "step-down release write failed: offline" in caplog.text
    assert hp._last_step_down_path == "release_failed"
    assert hp.step_down_memo()["restore"] == 21.0      # still owed


async def test_observer_mode_withholds_the_release():
    hass = _Hass()
    hp = _climate_pump(hass, target=21.0)
    await hp.step_down()
    hass.services.async_call.reset_mock()
    hp.observer_mode = True
    assert await hp.release_step_down() is False
    assert hp._last_step_down_path == "release_withheld"
    assert _writes(hass) == []


async def test_a_block_that_cannot_be_lifted_stays_blocked():
    hass = _Hass()
    hp = _relay_pump(hass)
    assert await hp.step_down() is True
    assert hp._hp_status.sg_ready_state == SGReadyState.BLOCKED
    hp.observer_mode = True
    assert await hp.release_step_down() is False
    assert hp._last_step_down_path == "release_withheld"
    assert hp._hp_status.sg_ready_state == SGReadyState.BLOCKED


# ── a saved step-down after a restart ──────────────────────────────────────


def test_a_saved_step_down_that_is_not_readable_is_not_re_owned():
    hass = _Hass()
    hp = _climate_pump(hass)
    assert hp.restore_step_down("setpoint") is False               # no mapping
    assert hp.restore_step_down({"action": "setpoint", "restore": "warm",
                                 "target": 19.0}) is False
    assert hp.restore_step_down({"action": "something"}) is False
    assert hp.step_down_memo() is None


async def test_a_pump_already_stepped_down_ignores_a_second_memo():
    hass = _Hass()
    hp = _climate_pump(hass, target=21.0)
    await hp.step_down()
    memo = hp.step_down_memo()
    assert hp.restore_step_down(dict(memo, restore=30.0)) is False
    assert hp.step_down_memo() == memo


# ── readiness ──────────────────────────────────────────────────────────────


def test_a_block_step_down_needs_both_contacts_or_a_service():
    hass = _Hass()
    hass.set(SG1, "off")
    one_relay = HeatPumpController(hass, relay1_entity_id=SG1, step_down="block",
                                   rated_power=2000.0)
    assert one_relay.step_down_ready is False
    assert one_relay._live_setpoint() is None          # no climate unit at all


def test_a_running_pump_is_not_stepped_down():
    hass = _Hass()
    hp = _climate_pump(hass)
    assert hp.can_step_down() is True
    hp._status.state = DeviceState.ACTIVE
    assert hp.can_step_down() is False


def test_a_service_driven_pump_always_asks_the_pump_for_something():
    hass = _Hass()
    hp = HeatPumpController(hass, sg_ready_service="script.sg_ready",
                            rated_power=2000.0)
    assert hp._contacts_asked(SGReadyState.BOOST) is True
    assert hp._contacts_asked(SGReadyState.NORMAL) is True


@pytest.mark.parametrize("configured, raw, same", [
    ("2", "2.0", True), ("2", "3", False), ("two", "2", False)])
def test_a_number_contact_compares_as_a_number(configured, raw, same):
    assert HeatPumpController._same_value("number", raw, configured) is same
