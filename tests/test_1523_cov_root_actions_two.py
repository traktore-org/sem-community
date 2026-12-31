"""(#1523) SEM's second block of actions, called through Home Assistant.

Proves:

* a device registered before the device registry is up still works, is
  marked not persisted, and a security device is refused;
* ``unregister_surplus_device`` says so when there is nothing to remove;
* ``set_option`` routes each key to the place that makes it take effect
  (the load manager, a number entity, a no-reload write) and picks the
  entry named when there are two;
* ``remove_charger`` and ``get_config`` act on the entry named, and the
  first charger's flat keys go with it;
* a sign flip goes through when its diagnostics cannot be read;
* ``diagnose`` reports each charger's actuation, also with a broken or
  missing adapter.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.charger_adapters.base import (
    ChargerAdapter,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    SensorReader,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.devices.base import (
    DeviceControlMode,
)
from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry, async_mock_service,
)

from .test_1523_cov_root_actions import (
    SEM_LOG, call, key_of, registry_stand_in, running_sem,
)


async def ask(hass, action, data=None):
    """Call an action that answers."""
    return await hass.services.async_call(
        DOMAIN, action, data or {}, blocking=True, return_response=True)


def _second_entry(hass, **kwargs) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.NOT_LOADED,
                            **kwargs)
    entry.add_to_hass(hass)
    return entry


# ── register / unregister a surplus device ──────────────────────────────


async def test_a_device_registered_early_works_but_is_not_persisted(hass):
    sem_ = await running_sem(hass)
    controller = sem_.coordinator._surplus_controller = MagicMock(
        spec=SurplusController)
    controller._devices = {"boiler": object()}

    answer = await ask(hass, "register_surplus_device", {
        "device_id": "boiler", "entity_id": "switch.boiler",
        "control_mode": "surplus", "priority": 3, "rated_power": 2000})

    device = controller.register_device.call_args.args[0]
    assert device.device_id == "boiler"
    assert device.control_mode is DeviceControlMode.SURPLUS
    assert answer["persisted"] is False
    assert answer["total_devices"] == 1
    assert answer["name"] == "boiler"          # no name given: the id
    assert answer["rated_power"] == 2000.0


async def test_a_security_device_is_never_registered_as_a_load(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "register_surplus_device", {
            "device_id": "alarm", "entity_id": "alarm_control_panel.house"})

    assert key_of(err) == "security_device_not_a_load"
    assert err.value.translation_placeholders == {
        "entity": "alarm_control_panel.house"}
    registry.async_register_service_device.assert_not_awaited()


async def test_unregistering_answers_with_what_is_left(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    controller = sem_.coordinator._surplus_controller = MagicMock(
        spec=SurplusController)
    controller._devices = {"pump": object(), "fan": object()}
    registry.async_unregister_service_device.return_value = True

    answer = await ask(hass, "unregister_surplus_device", {"device_id": "boiler"})

    registry.async_unregister_service_device.assert_awaited_once_with("boiler")
    assert answer == {"device_id": "boiler", "removed": True, "total_devices": 2}


async def test_unregistering_what_is_not_there_is_an_error(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    registry.async_unregister_service_device.return_value = False

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "unregister_surplus_device", {"device_id": "ghost"})

    assert key_of(err) == "device_not_found"
    assert err.value.translation_placeholders == {"device_id": "ghost"}


async def test_unregistering_without_a_registry_uses_the_controller(hass):
    sem_ = await running_sem(hass)
    controller = sem_.coordinator._surplus_controller = MagicMock(
        spec=SurplusController)
    controller._devices = {}
    controller.get_device.side_effect = lambda device_id: (
        object() if device_id == "boiler" else None)

    await call(hass, "unregister_surplus_device", {"device_id": "boiler"})
    controller.unregister_device.assert_called_once_with("boiler")

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "unregister_surplus_device", {"device_id": "ghost"})
    assert key_of(err) == "device_not_found"
    controller.unregister_device.assert_called_once_with("boiler")


# ── set_option ──────────────────────────────────────────────────────────


async def test_set_option_writes_to_the_entry_named(hass):
    first = await running_sem(hass)
    coordinator = MagicMock(spec=sem.SEMCoordinator)
    coordinator.config = {}
    second = _second_entry(hass)
    second.runtime_data = coordinator

    await call(hass, "set_option", {
        "options": {"status_retention_days": 9}, "entry_id": second.entry_id})

    assert second.options == {"status_retention_days": 9}
    assert coordinator.config["status_retention_days"] == 9
    assert dict(first.entry.options) == {}

    # a name that matches no entry leaves the choice at the first one
    await call(hass, "set_option", {
        "options": {"status_retention_days": 4}, "entry_id": "nobody"})
    assert first.entry.options == {"status_retention_days": 4}


async def test_no_limit_goes_to_the_load_manager_with_the_limit_in_force(hass):
    sem_ = await running_sem(hass)
    lm = sem_.coordinator._load_manager = MagicMock(spec=LoadManagementCoordinator)
    sem_.coordinator._target_peak_limit_kw.return_value = 8.0

    await call(hass, "set_option", {"options": {"peak_limit_unlimited": "on"}})

    lm.update_target_peak_limit.assert_awaited_once_with(8.0, unlimited=True)
    assert "peak_limit_unlimited" not in sem_.entry.options


async def test_a_number_of_a_part_this_house_lacks_is_stored_without_a_reload(
        hass, monkeypatch):
    sem_ = await running_sem(hass)
    sem_.coordinator.setup_presence = {Module.BATTERY: Presence.ABSENT}
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    number = async_mock_service(hass, "number", "set_value")

    await call(hass, "set_option", {"options": {"battery_capacity_kwh": 12.5}})

    assert sem_.entry.options == {"battery_capacity_kwh": 12.5}
    assert sem_.coordinator.config["battery_capacity_kwh"] == 12.5
    assert number == []
    reload.assert_not_awaited()


async def test_a_number_under_another_name_is_set_through_its_entity(
        hass, monkeypatch):
    """``battery_capacity_kwh`` is the number ``battery_capacity``."""
    await running_sem(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    number = async_mock_service(hass, "number", "set_value")
    hass.states.async_set("number.sem_battery_capacity", "10")

    await call(hass, "set_option", {"options": {"battery_capacity_kwh": 12.5}})

    assert [c.data for c in number] == [
        {"entity_id": "number.sem_battery_capacity", "value": 12.5}]
    reload.assert_not_awaited()


async def test_a_number_named_like_its_option_is_set_through_its_entity(
        hass, monkeypatch):
    await running_sem(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    number = async_mock_service(hass, "number", "set_value")
    hass.states.async_set("number.sem_battery_capacity_kwh", "10")

    await call(hass, "set_option", {"options": {"battery_capacity_kwh": 11}})

    assert [c.data for c in number] == [
        {"entity_id": "number.sem_battery_capacity_kwh", "value": 11}]
    reload.assert_not_awaited()


async def test_now_for_a_charger_needs_a_running_sem(hass):
    assert await sem.async_setup(hass, {}) is True
    charger = {"id": "ev_charger", "name": "Box", "charge_mode": "min_plus_solar"}
    entry = _second_entry(hass, data={"ev_chargers": [charger]})

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_option", {"options": {
            "ev_chargers": [{"id": "ev_charger", "charge_mode": "now"}]}})

    assert key_of(err) == "entry_not_loaded"
    assert dict(entry.options) == {}


async def test_a_damaged_battery_edit_is_refused(hass):
    sem_ = await running_sem(hass)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_option", {"options": {
            "battery_modes": {"slot": "first", "value": "auto"}}})
    assert key_of(err) == "set_option_invalid_payload"
    assert dict(sem_.entry.options) == {}


# ── remove_charger / get_config on the entry named ──────────────────────


BOX_A = {"id": "box_a", "name": "Box A",
         "ev_charging_power_sensor": "sensor.box_a_power"}
BOX_B = {"id": "box_b", "name": "Box B",
         "ev_charging_power_sensor": "sensor.box_b_power"}


async def test_removing_the_first_charger_takes_its_flat_keys(
        hass, monkeypatch, caplog):
    await running_sem(hass)
    second = _second_entry(hass, data={
        "ev_charging_power_sensor": "sensor.box_a_power",
        "ev_chargers": [dict(BOX_A), dict(BOX_B)]})
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await call(hass, "remove_charger", {
            "charger_id": "box_a", "entry_id": second.entry_id})

    assert [c["id"] for c in second.options["ev_chargers"]] == ["box_b"]
    assert [c["id"] for c in second.data["ev_chargers"]] == ["box_b"]
    # the next charger must not read the removed box
    assert "ev_charging_power_sensor" not in second.data
    assert "Removed charger 'box_a'" in caplog.text
    reload.assert_awaited_once_with(second.entry_id)


async def test_get_config_answers_for_the_entry_named(hass):
    first = await running_sem(hass, options={"update_interval": 30})
    second = _second_entry(
        hass, data={"update_interval": 10, "ev_chargers": [dict(BOX_B)]},
        options={"tariff_mode": "dynamic"})

    answer = await ask(hass, "get_config", {"entry_id": second.entry_id})
    assert answer["entry_id"] == second.entry_id
    assert answer["config"]["update_interval"] == 10
    assert answer["config"]["tariff_mode"] == "dynamic"
    assert "box_b" in answer["charger_ids_used"]

    answer = await ask(hass, "get_config", {"entry_id": "nobody"})
    assert answer["entry_id"] == first.entry.entry_id


# ── the sign flips ──────────────────────────────────────────────────────


async def test_the_grid_flip_goes_through_without_its_diagnostics(
        hass, monkeypatch):
    sem_ = await running_sem(hass)
    reader = sem_.coordinator._sensor_reader = MagicMock(spec=SensorReader)
    reader.grid_sign_diagnostics.side_effect = RuntimeError("no meter read yet")
    reader.user_flip_options.side_effect = lambda options, flip: {
        **options, "grid_sign_user_flip": flip}
    reader.export_sign_state.return_value = {"grid": "kept"}
    storage = sem_.coordinator._storage = MagicMock()
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)

    answer = await ask(hass, "flip_grid_sign")

    assert answer == {"ok": True, "user_flip": True,
                      "diagnostics": {"user_flip_now": True}}
    assert sem_.entry.options["grid_sign_user_flip"] is True
    storage.set_sign_state.assert_called_once_with({"grid": "kept"})
    reload.assert_awaited_once_with(sem_.entry.entry_id)


async def test_the_battery_flip_goes_through_without_its_diagnostics(
        hass, monkeypatch):
    sem_ = await running_sem(hass)
    reader = sem_.coordinator._sensor_reader = MagicMock(spec=SensorReader)
    reader.battery_sign_diagnostics.side_effect = RuntimeError("no battery read")
    reader._energy_dashboard_config = None
    reader._flips_named_for.side_effect = lambda flips: flips
    reader.export_sign_state.return_value = {"battery": "kept"}
    storage = sem_.coordinator._storage = MagicMock()
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)

    answer = await ask(hass, "flip_battery_sign")

    assert answer == {"ok": True, "user_flip": True, "battery": None,
                      "diagnostics": {"user_flip_now": True}}
    assert sem_.entry.options["battery_sign_user_flip"] is True
    reader.forget_flip.assert_called_once_with("battery")
    storage.set_sign_state.assert_called_once_with({"battery": "kept"})
    reload.assert_awaited_once_with(sem_.entry.entry_id)


# ── diagnose: each charger's actuation ──────────────────────────────────


def _charger(**over):
    """A charger device as the report reads it."""
    base = dict(
        charger_service="number.set_value",
        current_entity_id="number.box_current",
        start_stop_entity="switch.box_enable",
        charging_status_entity="sensor.box_status",
        power_entity_id="sensor.box_power",
        _current_setpoint=10, _session_active=True, _idle_guard_armed=False,
        session_start_mechanism=lambda: "stop_entity",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _adapter(**answers) -> MagicMock:
    adapter = MagicMock(spec=ChargerAdapter)
    adapter._status_class = MagicMock(return_value=answers.get("status", "charging"))
    adapter.enable_state.return_value = (True, True)
    adapter.stop_reads_held.return_value = False
    adapter.stop_in_place.return_value = False
    adapter.actual_charging.return_value = True
    adapter.is_self_charging.return_value = False
    return adapter


async def _diagnose(hass, section="ev_chargers"):
    answer = await ask(hass, "diagnose", {"section": section})
    assert answer["section"] == section
    return answer["payload"]


async def test_diagnose_reports_what_the_adapter_and_the_box_say(hass):
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    coordinator.data = {"charger_box_power": 2500, "solar_power": 1}
    coordinator._ev_devices = {"box": _charger()}
    adapter = _adapter()
    coordinator._charger_adapters = {"box": adapter}
    coordinator._charger_reconcilers = {"box": SimpleNamespace(
        _last_desired="charge", _last_actions=["set_current 10"],
        _consecutive_idle_count=0, _charging_intent_active=True,
        _enable_attempts=1, _stop_commanded_while_drawing=0,
        _held_stop_writes=[100.0, 90000.0], _last_apply_at=90500.0)}
    hass.states.async_set("number.box_current", "10")
    hass.states.async_set("switch.box_enable", "on")
    hass.states.async_set("sensor.box_power", "2.5",
                          {"unit_of_measurement": "kW"})

    payload = await _diagnose(hass)
    box = payload["ev_actuation"]["box"]

    assert box["adapter_cached"] is True
    assert box["current_entity_state"] == "10"
    assert box["start_stop_state"] == "on"
    assert box["status_raw"] == "<missing>"       # named, but no such entity
    assert box["power_w"] == "2.5"
    assert box["believed_setpoint_a"] == 10
    assert box["session_start_mechanism"] == "stop_entity"
    assert box["start_stop_on_means_paused"] is False
    assert box["status_class"] == "charging"
    assert box["enable_state"] == {"enabled": True, "controllable": True}
    assert box["stop_held"] is False
    assert box["actual_charging"] is True
    assert box["is_self_charging"] is False
    # the adapter is asked in watts: 2.5 kW is 2500 W
    asked = adapter.actual_charging.call_args.args[0]
    assert asked.power_w == 2500.0 and asked.power_known is True
    # a dark read is asked too: would the stop still count
    dark = adapter.stop_in_place.call_args_list[1].args[0]
    assert dark.power_known is False and dark.power_raw_w is None
    assert box["stop_quiet_kept"] is False
    # only the stop writes of the last 24 hours count
    assert box["reconciler"]["held_stop_writes"] == 1
    assert box["reconciler"]["last_actions"] == ["set_current 10"]
    # the state block keeps the charger's keys only
    assert payload["state"] == {"charger_box_power": 2500}


async def test_diagnose_reports_a_broken_adapter_per_question(hass):
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    coordinator.data = {}
    coordinator._ev_devices = {"box": _charger(power_entity_id=None)}
    adapter = _adapter()
    adapter._status_class.side_effect = RuntimeError("no status")
    adapter.enable_state.side_effect = RuntimeError("no switch")
    adapter.stop_reads_held.side_effect = RuntimeError("no select")
    adapter.stop_in_place.side_effect = RuntimeError("no power")
    coordinator._charger_adapters = {"box": adapter}
    coordinator._charger_reconcilers = {}

    box = (await _diagnose(hass))["ev_actuation"]["box"]

    assert box["status_class"] == "err:no status"
    assert box["enable_state"] == "err:no switch"
    assert box["stop_held"] == "err:no select"
    assert box["actual_charging"] == "err:no power"
    assert box["power_w"] is None
    assert "reconciler" not in box


async def test_diagnose_builds_an_adapter_when_none_is_kept(hass):
    """Observer mode keeps no adapter: one is made for the report."""
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    coordinator.data = {}
    coordinator._ev_devices = {"box": _charger(
        charger_service="keba.set_current", power_entity_id="sensor.box_power")}
    coordinator._charger_adapters = {}
    coordinator._charger_reconcilers = {}
    hass.states.async_set("sensor.box_power", "unavailable")

    box = (await _diagnose(hass))["ev_actuation"]["box"]

    assert box["adapter_cached"] is False
    assert box["adapter"] == "KebaAdapter"
    assert box["power_w"] == "unavailable"
    assert "reconciler" not in box


async def test_one_unreadable_charger_does_not_cost_the_report(hass):
    class _Unreadable:
        @property
        def charger_service(self):
            raise RuntimeError("device gone")

    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    coordinator.data = {}
    coordinator._ev_devices = {"box": _Unreadable()}
    coordinator._charger_adapters = {}
    coordinator._charger_reconcilers = {}

    payload = await _diagnose(hass)

    assert payload["ev_actuation"] == {"error": "device gone"}
    assert payload["entry_id"] == sem_.entry.entry_id
    assert payload["ev_chargers_storage_split"] == {
        "data": "absent", "options": "absent"}


async def test_diagnose_shows_both_sides_of_every_charger_role(hass, monkeypatch):
    from custom_components.solar_energy_management import charger_refs
    from custom_components.solar_energy_management.coordinator.external_control import (
        ExternalControlBook,
    )
    yours, cleared, held, found = sorted(charger_refs.ROLE_KEYS)[:4]
    refs = [{"id": "box", "device_id": "dev1", "settings": {"connector": 2},
             "stored_complete": True, "overrides": {yours: "sensor.mine"},
             "cleared": [cleared], "held": [held], "found": {found: "sensor.f"}},
            "not a row"]
    sem_ = await running_sem(hass, options={charger_refs.REFS_KEY: refs})
    coordinator = sem_.coordinator
    coordinator.data = {}
    coordinator._ev_devices = {}
    coordinator._energy_plan_shadow = {"night": "22:00 plan"}
    book = coordinator._external_control = MagicMock(spec=ExternalControlBook)
    book.rows.return_value = [{"device": "battery", "mode": "observe"}]
    monkeypatch.setattr(charger_refs, "live_charger_roles",
                        lambda _hass: {"dev1": {found: "sensor.now"}})

    payload = await _diagnose(hass)

    assert payload["ev_charger_refs"] == [{
        "id": "box", "device_id": "dev1", "connector": 2,
        "stored_complete": True,
        "role_source": {yours: "you", cleared: "cleared", held: "held",
                        found: "crawler"},
        "crawler_now": {found: "sensor.now"},
    }]
    assert payload["energy_plan_shadow"] == {"night": "22:00 plan"}
    assert payload["external_control"] == [{"device": "battery", "mode": "observe"}]
    assert payload["ev_actuation"] == {}


async def test_a_part_that_fails_is_an_error_block_and_the_rest_comes(
        hass, monkeypatch):
    from custom_components.solar_energy_management import charger_refs, diagnostics
    from custom_components.solar_energy_management.coordinator import battery_diag
    from custom_components.solar_energy_management.coordinator.external_control import (
        ExternalControlBook,
    )
    from custom_components.solar_energy_management.utils.log_buffer import (
        SEMLogBuffer,
    )

    def _broken(*_a, **_k):
        raise RuntimeError("broken")

    async def _no_log(_hass):
        raise RuntimeError("no log")

    sem_ = await running_sem(hass, options={charger_refs.REFS_KEY: [{"id": "box"}]})
    coordinator = sem_.coordinator
    coordinator.data = {"solar_power": 1200}
    coordinator._ev_devices = {}
    coordinator.trace_health.side_effect = _broken
    book = coordinator._external_control = MagicMock(spec=ExternalControlBook)
    book.rows.side_effect = _broken
    buffer = MagicMock(spec=SEMLogBuffer)
    buffer.get_foreign_lines.side_effect = _broken
    hass.data[f"{DOMAIN}_log_buffer"] = buffer
    monkeypatch.setattr(charger_refs, "live_charger_roles", _broken)
    monkeypatch.setattr(battery_diag, "battery_actuation_diag", _broken)
    monkeypatch.setattr(diagnostics, "_get_recent_sem_logs", _no_log)

    payload = await _diagnose(hass, "all")

    assert payload["ev_charger_refs"] == {"error": "broken"}
    assert payload["external_control"] == {"error": "broken"}
    assert payload["battery_actuation"] == {"error": "broken"}
    assert payload["foreign_log"] == ["error: broken"]
    assert payload["trace_health"] == {"error": "broken"}
    assert payload["trace"] == {"error": "broken"}
    assert payload["recent_logs"] == []
    # the rest of the report is whole
    assert payload["state"] == {"solar_power": 1200}
    assert payload["entry_id"] == sem_.entry.entry_id


async def test_an_unknown_section_gets_an_empty_report_not_the_whole_dump(hass):
    sem_ = await running_sem(hass, options={"tariff_mode": "dynamic"})
    sem_.coordinator.data = {"solar_power": 1200}

    payload = await _diagnose(hass, "no_such_section")

    assert payload["config"] == {}
    assert payload["state"] == {}
    assert "ev_actuation" not in payload


# ── set_option: a switch and a select ───────────────────────────────────


@pytest.mark.parametrize("value, service", [("off", "turn_off"), (True, "turn_on")])
async def test_an_option_with_a_switch_is_set_through_it(
        hass, monkeypatch, value, service):
    await running_sem(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    calls = async_mock_service(hass, "switch", service)
    hass.states.async_set("switch.sem_smart_night_charging", "on")

    await call(hass, "set_option", {"options": {"smart_night_charging": value}})

    assert [c.data for c in calls] == [
        {"entity_id": "switch.sem_smart_night_charging"}]
    reload.assert_not_awaited()


async def test_an_option_with_a_select_is_set_to_the_option_it_lists(
        hass, monkeypatch):
    await running_sem(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    calls = async_mock_service(hass, "select", "select_option")
    hass.states.async_set("select.sem_house_mode", "eco",
                          {"options": ["eco", "comfort"]})

    await call(hass, "set_option", {"options": {"house_mode": "comfort"}})

    assert [c.data for c in calls] == [
        {"entity_id": "select.sem_house_mode", "option": "comfort"}]
    reload.assert_not_awaited()
