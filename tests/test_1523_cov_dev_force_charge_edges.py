"""#1523 — forced charge adapters when a read or a record fails.

Proves that a stop the inverter refuses is FAILED with its words, that the
status follows the battery's SOC (or says so when it cannot be read), and
that a lookup, a record or a target write that raises is reported in the log
or the status and never raised into the cycle.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.battery_adapters import (
    force_charge as FC,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    ChargeCommandStatus,
    GenericChargeAdapter,
    GoodWeChargeAdapter,
    HuaweiChargeAdapter,
)

SOC = "sensor.battery_soc"
MODE = "select.inverter_work_mode"
TARGET = "number.inverter_soc_target"


@pytest.fixture
def hass():
    mock = MagicMock()
    mock.config.components = {"huawei_solar", "homeassistant"}
    mock.states = MagicMock()
    mock.states.get = MagicMock(return_value=None)
    mock.services.async_call = AsyncMock()
    return mock


def _huawei(hass, **extra):
    config = {"battery_charge_platform": "huawei", "inverter_device_id": "dev-1",
              "battery_soc_entity": SOC}
    config.update(extra)
    return HuaweiChargeAdapter(hass, config)


def _goodwe(hass, **extra):
    config = {"battery_charge_platform": "goodwe",
              "inverter_work_mode_entity": MODE,
              "battery_target_soc_entity": TARGET,
              "battery_soc_entity": SOC,
              "inverter_normal_work_mode": "General"}
    config.update(extra)
    return GoodWeChargeAdapter(hass, config)


def _boom(*_a, **_k):
    raise RuntimeError("not ready")


# ── Huawei ─────────────────────────────────────────────────────────────────


async def test_a_refused_stop_is_failed_with_the_inverters_words(hass, caplog):
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("modbus busy"))
    adapter = _huawei(hass)
    adapter._active = True
    with caplog.at_level(logging.ERROR, logger=FC.__name__):
        status = await adapter.stop_forced_charge()
    hass.services.async_call.assert_awaited_once_with(
        "huawei_solar", "stop_forcible_charge", {"device_id": "dev-1"},
        blocking=True)
    assert status.status == ChargeCommandStatus.FAILED
    assert status.message == "Stop failed: modbus busy"
    assert "Failed to stop Huawei forced charge: modbus busy" in caplog.text
    assert adapter.is_active is True               # the charge may still run


async def test_a_device_lookup_that_raises_means_no_device_and_no_call(hass):
    adapter = _huawei(hass)
    adapter.device_lookup = _boom
    assert adapter.device_id() == ""
    status = await adapter.stop_forced_charge()
    assert status.status == ChargeCommandStatus.IDLE
    assert status.message == "Nothing to stop — no Huawei battery device found"
    hass.services.async_call.assert_not_awaited()


def test_status_and_record_lookups_that_raise_give_no_answer(hass):
    adapter = _huawei(hass)
    adapter.status_lookup = _boom
    adapter.device_record = _boom
    assert adapter._reads(None) is None
    assert adapter._device_rec() is None


async def test_huawei_status_without_a_soc_entity_follows_the_charge(hass):
    adapter = _huawei(hass, battery_soc_entity="")
    assert (await adapter.get_status()).status == ChargeCommandStatus.IDLE
    adapter._active, adapter._target_soc = True, 80.0
    status = await adapter.get_status()
    assert status.status == ChargeCommandStatus.CHARGING
    hass.states.get.assert_not_called()


async def test_huawei_status_with_a_soc_that_is_no_number_reads_zero(hass):
    hass.states.get = MagicMock(return_value=MagicMock(state="n/a"))
    adapter = _huawei(hass)
    adapter._active, adapter._target_soc = True, 80.0
    status = await adapter.get_status()
    assert status.status == ChargeCommandStatus.CHARGING
    assert status.current_soc == 0.0


# ── GoodWe ─────────────────────────────────────────────────────────────────


async def test_goodwe_status_follows_the_soc(hass):
    adapter = _goodwe(hass)
    hass.states.get = MagicMock(return_value=MagicMock(state="62"))
    idle = await adapter.get_status()
    assert (idle.status, idle.current_soc) == (ChargeCommandStatus.IDLE, 62.0)

    adapter._active, adapter._target_soc = True, 80.0
    running = await adapter.get_status()
    assert (running.status, running.current_soc, running.target_soc) == (
        ChargeCommandStatus.CHARGING, 62.0, 80.0)

    hass.states.get = MagicMock(return_value=MagicMock(state="81"))
    done = await adapter.get_status()
    assert (done.status, done.current_soc, done.target_soc) == (
        ChargeCommandStatus.TARGET_REACHED, 81.0, 80.0)


async def test_goodwe_status_with_an_unreadable_soc_keeps_charging(hass):
    adapter = _goodwe(hass)
    adapter._active, adapter._target_soc = True, 80.0
    hass.states.get = MagicMock(return_value=MagicMock(state="n/a"))
    status = await adapter.get_status()
    assert (status.status, status.current_soc) == (ChargeCommandStatus.CHARGING, 0.0)

    no_entity = _goodwe(hass, battery_soc_entity="")
    assert (await no_entity.get_status()).status == ChargeCommandStatus.IDLE


# ── what every adapter shares ──────────────────────────────────────────────


async def test_the_base_adapter_never_gives_up_and_can_always_try(hass):
    adapter = _huawei(hass)
    assert adapter.start_given_up is False
    assert await adapter.start_blocked() is None
    assert adapter._charging_state("on") is False  # this brand has no actuator


def test_an_actuator_that_cannot_be_read_gives_no_answer(hass):
    adapter = _goodwe(hass)
    hass.states.get = MagicMock(side_effect=RuntimeError("stopping"))
    assert adapter.actuator_charging() is None


async def test_a_record_that_cannot_be_saved_fails_the_start_before_any_write(hass):
    adapter = _goodwe(hass)
    adapter.charge_record = MagicMock()
    adapter.charge_record.started = AsyncMock(side_effect=OSError("disk full"))
    status = await adapter._note_started()
    assert status.status == ChargeCommandStatus.FAILED
    assert status.message == "SEM could not save its record of the charge (#1181)"
    hass.services.async_call.assert_not_awaited()


async def test_a_record_that_cannot_be_dropped_is_a_warning(hass, caplog):
    adapter = _goodwe(hass)
    adapter.charge_record = MagicMock()
    adapter.charge_record.stopped = AsyncMock(side_effect=OSError("disk full"))
    with caplog.at_level(logging.WARNING, logger=FC.__name__):
        await adapter._note_stopped()
    adapter.charge_record.stopped.assert_awaited_once_with(MODE)
    assert f"SEM could not drop {MODE} from its record" in caplog.text


async def test_a_target_that_cannot_be_put_back_is_a_warning(hass, caplog):
    adapter = _goodwe(hass)
    adapter.target_hold = MagicMock()
    adapter.target_hold.put_back = AsyncMock(side_effect=RuntimeError("refused"))
    adapter.target_hold.release = AsyncMock(side_effect=RuntimeError("refused"))
    with caplog.at_level(logging.WARNING, logger=FC.__name__):
        await adapter._put_target_back()
        await adapter._release_target()
    adapter.target_hold.put_back.assert_awaited_once_with(TARGET)
    adapter.target_hold.release.assert_awaited_once_with(TARGET)
    assert "putting the charge target back failed" in caplog.text
    assert "releasing the charge target failed" in caplog.text


# ── generic (select or switch) ─────────────────────────────────────────────


async def test_a_put_back_that_cannot_be_noted_is_only_logged(hass, caplog):
    adapter = GenericChargeAdapter(hass, {
        "battery_charge_platform": "generic",
        "battery_force_charge_switch": "switch.force_charge",
        "battery_soc_entity": SOC})
    adapter.charge_record = MagicMock()
    adapter.charge_record.note_put_back = AsyncMock(side_effect=OSError("disk"))
    with caplog.at_level(logging.DEBUG, logger=FC.__name__):
        await adapter._note_put_back("switch.force_charge", "on", "off")
    adapter.charge_record.note_put_back.assert_awaited_once()
    assert "put-back not noted" in caplog.text


async def test_a_generic_adapter_without_a_select_is_never_blocked(hass):
    adapter = GenericChargeAdapter(hass, {
        "battery_charge_platform": "generic",
        "battery_force_charge_switch": "switch.force_charge",
        "battery_soc_entity": SOC})
    assert await adapter.start_blocked() is None


async def test_generic_status_follows_the_soc(hass):
    adapter = GenericChargeAdapter(hass, {
        "battery_charge_platform": "generic",
        "battery_force_charge_switch": "switch.force_charge",
        "battery_soc_entity": SOC})
    hass.states.get = MagicMock(return_value=MagicMock(state="n/a"))
    unreadable = await adapter.get_status()
    assert (unreadable.status, unreadable.current_soc) == (
        ChargeCommandStatus.IDLE, 0.0)

    adapter._active, adapter._target_soc = True, 80.0
    hass.states.get = MagicMock(return_value=MagicMock(state="55"))
    running = await adapter.get_status()
    assert (running.status, running.current_soc, running.target_soc) == (
        ChargeCommandStatus.CHARGING, 55.0, 80.0)

    hass.states.get = MagicMock(return_value=MagicMock(state="80"))
    done = await adapter.get_status()
    assert (done.status, done.current_soc) == (
        ChargeCommandStatus.TARGET_REACHED, 80.0)
