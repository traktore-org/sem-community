"""(#1523) SEM's first block of actions, called through Home Assistant.

Proves what each handler is for:

* a registration that fails is logged and the rest still registers;
* ``purge_status_history`` keeps the days asked for, or the configured ones;
* ``backfill_battery_nights`` stores the rebuilt nights, says the result in
  a notification and keeps the Repairs card in step with what is missing;
* ``start_battery_boost`` turns each refusal into its own error;
* ``remove_leftovers`` deletes only what was asked for;
* the mapping, priority, device and peak actions write through the right
  store and refuse a wrong value before anything is written.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management import cleanup
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    night_backfill, repair_issues, retention,
)
from custom_components.solar_energy_management.coordinator import (
    coordinator as coordinator_module,
)
from custom_components.solar_energy_management.coordinator.battery_boost import (
    BoostRefused,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.features.device_registry import (
    UnifiedDeviceRegistry,
)
from custom_components.solar_energy_management.features.load_management import (
    LoadManagementCoordinator,
)
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

SEM_LOG = "custom_components.solar_energy_management"


async def running_sem(hass, *, options=None):
    """SEM's actions on a real Home Assistant, with one running entry.

    The coordinator is a stand-in with the real class's methods.
    """
    assert await sem.async_setup(hass, {}) is True
    coordinator = MagicMock(spec=SEMCoordinator)
    coordinator.config = dict(options or {})
    entry = MockConfigEntry(domain=DOMAIN, data={}, options=dict(options or {}),
                            state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    coordinator.config_entry = entry
    return SimpleNamespace(hass=hass, entry=entry, coordinator=coordinator)


async def call(hass, action, data=None):
    await hass.services.async_call(DOMAIN, action, data or {}, blocking=True)


def key_of(err) -> str:
    return err.value.translation_key


def registry_stand_in(*known: str) -> MagicMock:
    registry = MagicMock(spec=UnifiedDeviceRegistry)
    registry.knows_device.side_effect = lambda device_id: device_id in known
    registry.can_be_named.return_value = True
    return registry


# ── registration ────────────────────────────────────────────────────────


FIRST_BLOCK = (
    "backfill_battery_nights", "purge_status_history", "replan",
    "the battery boost services", "the plan override services",
    "set_charger_departure", "remove_leftovers", "generate_dashboard",
    "set_device_control_mapping", "remove_device_control_mapping",
    "update_device_priorities", "update_device_config", "update_target_peak",
)


async def test_a_failed_registration_is_logged_and_the_rest_goes_on(caplog):
    hass = MagicMock()
    hass.services.async_register.side_effect = RuntimeError("registry is full")
    with caplog.at_level(logging.ERROR, logger=SEM_LOG):
        await sem._async_register_services(hass)
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    for name in FIRST_BLOCK:
        assert any(name in line and "registry is full" in line for line in said), name
    assert len(said) == len(FIRST_BLOCK)


# ── purge_status_history ────────────────────────────────────────────────


async def test_purge_keeps_the_configured_days_unless_told(hass, monkeypatch):
    sem_ = await running_sem(hass, options={"status_retention_days": 5})
    purge = AsyncMock(return_value=["sensor.sem_status"])
    monkeypatch.setattr(retention, "run_purge", purge)

    await call(hass, "purge_status_history")
    purge.assert_awaited_once_with(hass, 5)

    await call(hass, "purge_status_history", {"keep_days": 1})
    assert purge.await_args.args == (hass, 1)
    assert sem_.coordinator.config == {"status_retention_days": 5}


async def test_purge_defaults_to_three_days(hass, monkeypatch):
    await running_sem(hass)
    purge = AsyncMock(return_value=[])
    monkeypatch.setattr(retention, "run_purge", purge)
    await call(hass, "purge_status_history")
    purge.assert_awaited_once_with(hass, 3)


# ── backfill_battery_nights ─────────────────────────────────────────────


REPORT = {
    "recovered": 9, "with_grid_term": 9, "kept_without_grid_term": 0,
    "missing_counters": [], "hours_of_history": 240, "statistic": "sensor.out",
    "trainable_recovered": 6, "nights_total": 7, "usable_total": 6,
}


async def _backfill_ready(hass, monkeypatch, report):
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    coordinator._battery_night = MagicMock()
    coordinator._battery_night.to_dict.return_value = {"nights": ["n1"]}
    coordinator._storage = MagicMock()
    coordinator._storage.async_save_energy_now = AsyncMock()
    monkeypatch.setattr(coordinator_module, "battery_unseen", lambda _c: False)
    run = AsyncMock(return_value=dict(report))
    monkeypatch.setattr(night_backfill, "run_backfill", run)
    notes: list[dict] = []
    from homeassistant.components import persistent_notification
    monkeypatch.setattr(
        persistent_notification, "async_create",
        lambda _hass, message, **kw: notes.append({"message": message, **kw}))
    return sem_, run, notes


def _backfill_issue(hass):
    return ir.async_get(hass).async_get_issue(
        DOMAIN, repair_issues._BACKFILL_ISSUE_ID)


async def test_backfill_stores_the_nights_and_says_the_result(hass, monkeypatch):
    sem_, run, notes = await _backfill_ready(hass, monkeypatch, REPORT)
    coordinator = sem_.coordinator
    # an earlier complaint is taken back by a rebuild with every leg
    repair_issues.raise_battery_night_backfill_blocked(hass, missing="x")
    assert _backfill_issue(hass) is not None

    await call(hass, "backfill_battery_nights", {"days": 30})

    assert run.await_args.kwargs == {"days": 30}
    coordinator._storage.set_battery_night_state.assert_called_once_with(
        {"nights": ["n1"]})
    coordinator._storage.async_save_energy_now.assert_awaited_once()
    assert _backfill_issue(hass) is None
    assert len(notes) == 1
    assert notes[0]["notification_id"] == "sem_backfill_battery_nights"
    assert "Recovered 9 night(s) (6 trainable) from 240 hour(s)" in notes[0]["message"]
    assert "7 night(s), 6 usable" in notes[0]["message"]
    assert "under-state" not in notes[0]["message"]
    coordinator.async_request_refresh.assert_awaited_once()


async def test_backfill_names_the_missing_counter(hass, monkeypatch, caplog):
    report = {**REPORT, "kept_without_grid_term": 3,
              "missing_counters": ["grid import energy"]}
    _sem, _run, notes = await _backfill_ready(hass, monkeypatch, report)

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await call(hass, "backfill_battery_nights")

    issue = _backfill_issue(hass)
    assert issue is not None
    assert issue.translation_key == "battery_night_backfill_incomplete"
    assert issue.translation_placeholders["missing"] == "grid import energy"
    assert "3 KEPT night(s)" in caplog.text
    assert "3 of them could only measure what the battery gave" in notes[0]["message"]


async def test_backfill_with_every_counter_raises_no_card(hass, monkeypatch, caplog):
    """Nights without a grid share but no missing sensor: nothing to add."""
    report = {**REPORT, "kept_without_grid_term": 2, "missing_counters": []}
    await _backfill_ready(hass, monkeypatch, report)
    repair_issues.raise_battery_night_backfill_blocked(hass, missing="x")

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await call(hass, "backfill_battery_nights")

    assert _backfill_issue(hass) is None
    assert "2 of the 7 kept night(s) have no grid share" in caplog.text


async def test_backfill_without_a_store_still_answers(hass, monkeypatch, caplog):
    sem_, _run, notes = await _backfill_ready(hass, monkeypatch, REPORT)
    sem_.coordinator._storage = None

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await call(hass, "backfill_battery_nights")

    assert "backfilled nights not persisted" in caplog.text
    assert len(notes) == 1
    sem_.coordinator.async_request_refresh.assert_awaited_once()


async def test_backfill_survives_a_failing_card_and_notice(hass, monkeypatch):
    """Neither the Repairs card nor the notification may fail the action."""
    sem_, _run, _notes = await _backfill_ready(hass, monkeypatch, REPORT)

    def _broken(*_a, **_k):
        raise RuntimeError("registry gone")

    monkeypatch.setattr(repair_issues, "clear_battery_night_backfill", _broken)
    from homeassistant.components import persistent_notification
    monkeypatch.setattr(persistent_notification, "async_create", _broken)

    await call(hass, "backfill_battery_nights")

    sem_.coordinator._storage.set_battery_night_state.assert_called_once()
    sem_.coordinator.async_request_refresh.assert_awaited_once()


async def test_backfill_refusal_reaches_the_caller_without_the_card(hass, monkeypatch):
    """The card could not be written: the caller still gets the answer."""
    report = {"error": "no discharge counter", "missing_counters": ["battery out"]}
    sem_, _run, notes = await _backfill_ready(hass, monkeypatch, report)

    def _broken(*_a, **_k):
        raise RuntimeError("registry gone")

    monkeypatch.setattr(
        repair_issues, "raise_battery_night_backfill_blocked", _broken)

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "backfill_battery_nights")

    assert key_of(err) == "backfill_blocked"
    assert err.value.translation_placeholders == {"missing": "battery out"}
    assert notes == []
    sem_.coordinator._storage.set_battery_night_state.assert_not_called()


# ── battery boost ───────────────────────────────────────────────────────


async def test_boost_starts_with_the_floor_given(hass):
    sem_ = await running_sem(hass)
    await call(hass, "start_battery_boost",
               {"charger_id": "ev_charger", "floor_soc": "30"})
    sem_.coordinator.start_battery_boost.assert_called_once_with("ev_charger", 30.0)
    sem_.coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.parametrize("refusal, said", [
    ("battery_boost_not_permitted", "battery_boost_not_permitted"),
    ("battery_boost_not_connected", "battery_boost_not_connected"),
    ("battery_boost_bad_floor", "battery_boost_bad_floor"),
    ("charger_not_found", "charger_not_found"),
])
async def test_a_refused_boost_says_why(hass, refusal, said):
    sem_ = await running_sem(hass)
    sem_.coordinator.start_battery_boost.side_effect = BoostRefused(
        refusal, charger="ev_charger", floor=95)

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "start_battery_boost", {"charger_id": "ev_charger"})

    assert key_of(err) == said
    assert err.value.translation_placeholders == {
        "charger": "ev_charger", "floor": "95"}
    sem_.coordinator.async_request_refresh.assert_not_awaited()


async def test_boost_stop_ends_it_and_refreshes(hass):
    sem_ = await running_sem(hass)
    await call(hass, "stop_battery_boost")
    sem_.coordinator.stop_battery_boost.assert_called_once_with("stopped")
    sem_.coordinator.async_request_refresh.assert_awaited_once()


# ── remove_leftovers ────────────────────────────────────────────────────


def _leftover_tools(monkeypatch):
    ids = MagicMock(return_value=["sensor.sem_a", "sensor.sem_b"])
    clear = AsyncMock(return_value=2)
    dashboards = AsyncMock(return_value=["sem-next"])
    monkeypatch.setattr(cleanup, "sem_statistic_ids", ids)
    monkeypatch.setattr(cleanup, "async_clear_statistics", clear)
    monkeypatch.setattr(cleanup, "async_remove_dashboards", dashboards)
    return ids, clear, dashboards


async def test_leftovers_default_takes_statistics_and_keeps_the_dashboard(
        hass, monkeypatch, caplog):
    sem_ = await running_sem(hass)
    ids, clear, dashboards = _leftover_tools(monkeypatch)
    ir.async_create_issue(
        hass, DOMAIN, repair_issues._PREVIOUS_INSTALL_ISSUE_ID,
        is_fixable=False, severity=ir.IssueSeverity.WARNING,
        translation_key="previous_install_leftovers")

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await call(hass, "remove_leftovers")

    # this entry's statistics only
    ids.assert_called_once_with(hass, sem_.entry.entry_id)
    clear.assert_awaited_once_with(hass, ["sensor.sem_a", "sensor.sem_b"])
    dashboards.assert_not_awaited()
    assert "cleared 2 statistic(s), dashboard kept" in caplog.text
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, repair_issues._PREVIOUS_INSTALL_ISSUE_ID) is None


async def test_leftovers_takes_the_dashboard_only_when_asked(
        hass, monkeypatch, caplog):
    await running_sem(hass)
    ids, clear, dashboards = _leftover_tools(monkeypatch)

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await call(hass, "remove_leftovers",
                   {"statistics": False, "dashboard": True})

    ids.assert_not_called()
    clear.assert_not_awaited()
    dashboards.assert_awaited_once_with(hass)
    assert "cleared 0 statistic(s), dashboard removed" in caplog.text


# ── control mappings ────────────────────────────────────────────────────


async def test_a_mapping_needs_the_device_registry(hass):
    await running_sem(hass)
    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "set_device_control_mapping",
                   {"energy_sensor": "sensor.boiler_energy",
                    "control_entity": "switch.boiler"})
    assert key_of(err) == "device_registry_not_initialized"

    with pytest.raises(HomeAssistantError) as err:
        await call(hass, "remove_device_control_mapping",
                   {"energy_sensor": "sensor.boiler_energy"})
    assert key_of(err) == "device_registry_not_initialized"


async def test_a_mapping_without_its_target_is_refused(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_device_control_mapping",
                   {"energy_sensor": "sensor.boiler_energy",
                    "control_type": "service"})
    assert key_of(err) == "mapping_service_required"

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_device_control_mapping",
                   {"energy_sensor": "sensor.boiler_energy"})
    assert key_of(err) == "mapping_entity_required"
    registry.async_set_manual_mapping.assert_not_awaited()


async def test_removing_a_mapping_goes_to_the_registry(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    await call(hass, "remove_device_control_mapping",
               {"energy_sensor": "sensor.boiler_energy"})
    registry.async_remove_manual_mapping.assert_awaited_once_with(
        "sensor.boiler_energy")


# ── update_device_priorities ────────────────────────────────────────────


async def test_priorities_go_to_the_registry_when_there_is_one(hass):
    sem_ = await running_sem(hass)
    registry = sem_.coordinator._device_registry = registry_stand_in()
    manager = sem_.coordinator._load_manager = MagicMock(
        spec=LoadManagementCoordinator)
    order = [{"device_id": "boiler", "priority": 1}]

    await call(hass, "update_device_priorities", {"priorities": order})

    registry.async_update_priority_overrides.assert_awaited_once_with(order)
    manager.update_device_priority.assert_not_awaited()


async def test_priorities_fall_back_to_the_load_manager(hass):
    sem_ = await running_sem(hass)
    manager = sem_.coordinator._load_manager = MagicMock(
        spec=LoadManagementCoordinator)

    await call(hass, "update_device_priorities", {"priorities": [
        {"device_id": "boiler", "priority": "2"},
        {"device_id": "", "priority": 1},          # no id: left out
        {"device_id": "pump"},                     # no priority: left out
    ]})

    manager.update_device_priority.assert_awaited_once_with("boiler", 2)


async def test_priorities_without_any_store_say_load_management_is_off(hass):
    await running_sem(hass)
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "update_device_priorities", {"priorities": []})
    assert key_of(err) == "load_management_disabled"


# ── update_device_config ────────────────────────────────────────────────


async def _device(hass, *, known=("boiler",), manager=False):
    sem_ = await running_sem(hass)
    coordinator = sem_.coordinator
    registry = coordinator._device_registry = registry_stand_in(*known)
    coordinator._surplus_controller = MagicMock(spec=SurplusController)
    coordinator._surplus_controller.get_device.return_value = None
    lm = None
    if manager:
        lm = coordinator._load_manager = MagicMock(spec=LoadManagementCoordinator)
    return sem_, registry, lm


async def _set(hass, prop, value, device_id="boiler"):
    await call(hass, "update_device_config",
               {"device_id": device_id, "property": prop, "value": value})


@pytest.mark.parametrize("word, flag", [
    ("true", True), ("on", True), ("1", True), ("yes", True),
    ("false", False), ("off", False), ("0", False), ("no", False),
])
async def test_a_flag_word_keeps_its_meaning(hass, word, flag):
    """"false" is not True: the permission can be switched off."""
    sem_, registry, lm = await _device(hass, manager=True)

    await _set(hass, "hands_off", word)

    registry.async_set_device_flag.assert_awaited_once_with("boiler", "hands_off", flag)
    lm.async_set_hands_off.assert_awaited_once_with("boiler", not flag)
    lm.update_device_critical_status.assert_not_awaited()
    sem_.coordinator.async_request_refresh.assert_awaited_once()


async def test_critical_goes_to_the_manager_and_the_registry(hass):
    _sem, registry, lm = await _device(hass, manager=True)
    await _set(hass, "critical", "true")
    lm.update_device_critical_status.assert_awaited_once_with("boiler", True)
    lm.async_set_hands_off.assert_not_awaited()
    registry.async_set_device_flag.assert_awaited_once_with("boiler", "critical", True)


async def test_a_flag_without_a_manager_is_still_stored(hass):
    _sem, registry, _lm = await _device(hass)
    await _set(hass, "controllable", "false")
    registry.async_set_device_flag.assert_awaited_once_with(
        "boiler", "controllable", False)


async def test_a_flag_for_an_unknown_device_writes_nothing(hass):
    _sem, registry, lm = await _device(hass, manager=True)

    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "critical", "true", device_id="ghost")

    assert key_of(err) == "device_not_found"
    assert err.value.translation_placeholders == {"device_id": "ghost"}
    lm.update_device_critical_status.assert_not_awaited()
    registry.async_set_device_flag.assert_not_awaited()


async def test_a_flag_with_only_a_manager_checks_its_rows(hass):
    """No registry: the manager's own rows say whether the device exists."""
    sem_ = await running_sem(hass)
    lm = sem_.coordinator._load_manager = MagicMock(spec=LoadManagementCoordinator)
    lm._devices = {"boiler": {}}

    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "critical", "true", device_id="ghost")
    assert key_of(err) == "device_not_found"
    lm.update_device_critical_status.assert_not_awaited()

    await _set(hass, "critical", "true")
    lm.update_device_critical_status.assert_awaited_once_with("boiler", True)


async def test_a_flag_with_no_store_at_all_is_an_error(hass):
    await running_sem(hass)
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "critical", "true")
    assert key_of(err) == "device_registry_not_initialized"


async def test_the_control_mode_is_stored_and_acted_on_now(hass):
    sem_, registry, _lm = await _device(hass)
    await _set(hass, "control_mode", "surplus")
    registry.update_device_control_mode.assert_awaited_once_with("boiler", "surplus")
    # once after the mode change, once at the end of the action
    assert sem_.coordinator.async_request_refresh.await_count == 2


async def test_a_failed_refresh_does_not_undo_the_mode(hass):
    sem_, registry, _lm = await _device(hass)
    sem_.coordinator.async_request_refresh.side_effect = [RuntimeError("busy"), None]
    await _set(hass, "control_mode", "peak_only")
    registry.update_device_control_mode.assert_awaited_once_with("boiler", "peak_only")


async def test_the_control_mode_refuses_what_it_cannot_store(hass):
    _sem, registry, _lm = await _device(hass)
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "control_mode", "surplus", device_id="ghost")
    assert key_of(err) == "device_not_found"
    registry.update_device_control_mode.assert_not_awaited()

    _sem.coordinator._device_registry = None
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "control_mode", "surplus")
    assert key_of(err) == "device_registry_not_initialized"


async def test_a_dependency_is_kept_by_the_registry(hass):
    _sem, registry, _lm = await _device(hass)
    await _set(hass, "depends_on", "heat_pump")
    registry.async_set_dependency.assert_awaited_once_with("boiler", ["heat_pump"])


async def test_a_dependency_without_a_registry_is_set_on_the_device(hass):
    sem_ = await running_sem(hass)
    device = SimpleNamespace(depends_on=["old"])
    controller = sem_.coordinator._surplus_controller = MagicMock(
        spec=SurplusController)
    controller.get_device.return_value = device

    await _set(hass, "depends_on", "heat_pump")
    assert device.depends_on == ["heat_pump"]

    await _set(hass, "depends_on", "")
    assert device.depends_on == []


async def test_clearing_a_dependency_of_nothing_is_refused(hass):
    _sem, registry, _lm = await _device(hass)
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "depends_on", "", device_id="ghost")
    assert key_of(err) == "device_not_found"
    registry.async_set_dependency.assert_not_awaited()


@pytest.mark.parametrize("prop, value, stored", [
    ("daily_min_runtime_min", "90", "90"),
    ("top_up_policy", "cheap_hours", "cheap_hours"),
    ("schedule_mode", "", ""),
    ("schedule_entity", "schedule.night", "schedule.night"),
    ("phase", "L2", "L2"),
    ("battery_assist_enabled", "on", "True"),
    ("behind_operator_relay", "no", "False"),
    ("preheat", "1", "True"),
    ("min_on_time_min", "15", "15"),
    ("comfort_target", "21.5", "21.5"),
    ("comfort_offset", "0", "0"),
    ("cop_curve", "", ""),
    ("cop_source", " Curve ", "curve"),
    ("cop_source", "", ""),
    ("name", "Boiler upstairs", "Boiler upstairs"),
])
async def test_a_goal_is_stored_in_its_normal_form(hass, prop, value, stored):
    sem_, registry, _lm = await _device(hass)
    await _set(hass, prop, value)
    registry.async_update_device_goal.assert_awaited_once_with("boiler", prop, stored)
    sem_.coordinator.async_request_refresh.assert_awaited_once()


async def test_a_cop_curve_is_stored_as_the_points_read(hass):
    from custom_components.solar_energy_management.coordinator.heat_cost import (
        format_cop_curve, parse_cop_curve,
    )
    _sem, registry, _lm = await _device(hass)
    typed = "-7:2.5, 2:3.2, 12:4.2"
    await _set(hass, "cop_curve", typed)
    stored = registry.async_update_device_goal.await_args.args[2]
    assert stored == format_cop_curve(parse_cop_curve(typed))
    assert parse_cop_curve(stored) == parse_cop_curve(typed)
    assert parse_cop_curve(stored) is not None


@pytest.mark.parametrize("prop, value", [
    ("schedule_mode", "always"),
    ("schedule_entity", "switch.night"),
    ("cop_curve", "warm:good"),
    ("cop_source", "guessed"),
    ("top_up_policy", "whenever"),
    ("phase", "L9"),
    ("min_on_time_min", "-5"),
    ("min_off_time_min", "soon"),
    ("comfort_target", "twenty-six"),
    ("comfort_offset", "-1"),
])
async def test_a_wrong_goal_value_is_refused_before_the_write(hass, prop, value):
    sem_, registry, _lm = await _device(hass)

    with pytest.raises(ServiceValidationError) as err:
        await _set(hass, prop, value)

    assert key_of(err) == "invalid_device_property"
    assert err.value.translation_placeholders["property"].startswith(f"{prop}=")
    registry.async_update_device_goal.assert_not_awaited()
    sem_.coordinator.async_request_refresh.assert_not_awaited()


async def test_a_goal_needs_a_registry_and_a_known_device(hass):
    sem_, registry, _lm = await _device(hass)
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "preheat", "true", device_id="ghost")
    assert key_of(err) == "device_not_found"

    registry.can_be_named.return_value = False
    with pytest.raises(ServiceValidationError) as err:
        await _set(hass, "name", "Wallbox")
    assert key_of(err) == "device_named_elsewhere"
    registry.async_update_device_goal.assert_not_awaited()

    sem_.coordinator._device_registry = None
    with pytest.raises(HomeAssistantError) as err:
        await _set(hass, "preheat", "true")
    assert key_of(err) == "device_registry_not_initialized"


# ── update_target_peak ──────────────────────────────────────────────────


async def test_the_peak_limit_goes_through_a_running_manager(hass):
    sem_ = await running_sem(hass)
    lm = sem_.coordinator._load_manager = MagicMock(spec=LoadManagementCoordinator)

    await call(hass, "update_target_peak",
               {"target_peak_limit": "7.5", "peak_limit_unlimited": True})

    lm.update_target_peak_limit.assert_awaited_once_with(7.5, unlimited=True)
    assert "target_peak_limit" not in sem_.entry.options


async def test_the_peak_limit_is_stored_without_a_manager_and_a_reload(hass):
    sem_ = await running_sem(hass)

    await call(hass, "update_target_peak",
               {"target_peak_limit": 6, "peak_limit_unlimited": True})

    assert sem_.entry.options["target_peak_limit"] == 6.0
    assert sem_.entry.options["peak_limit_unlimited"] is True
    assert sem_.coordinator.config["target_peak_limit"] == 6.0
    # the snapshot that keeps the update listener from reloading
    assert sem_.coordinator._skip_options_reload == dict(sem_.entry.options)
