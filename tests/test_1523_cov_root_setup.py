"""(#1523) The entry setup on a real Home Assistant, when parts of it fail.

Proves the rule the setup states at each optional step — "this must never
cost a setup":

* a heal, a tidy-up, a notice or a sweep that raises is logged and SEM
  still loads;
* the Energy Dashboard, load management or the device registry failing
  leaves SEM running without that part;
* a coordinator that cannot be built is a retry, counted once;
* the first run says welcome once and builds the dashboard once when the
  install asked for it;
* a retired button is removed, and a new grid-shaped sensor starts the
  split-grid search again.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import AsyncMock

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management import (
    entity_sweep, going_away,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.sensor_reader import (
    GRID_TRIGGER_HINTS,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    async_fire_time_changed, async_mock_service,
)
from custom_components.solar_energy_management.utils import device_sweep

from .test_services_real import _seed_sem_input_sensors

SEM_LOG = "custom_components.solar_energy_management"


def _broken(*_a, **_k):
    raise RuntimeError("broken on purpose")


async def _async_broken(*_a, **_k):
    raise RuntimeError("broken on purpose")


async def _set_up(hass, entry) -> bool:
    _seed_sem_input_sensors(hass)
    if entry.entry_id not in {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}:
        entry.add_to_hass(hass)
    ok = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return ok


async def _unload(hass, entry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_heals_and_tidy_steps_that_fail_do_not_cost_the_setup(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    with monkeypatch.context() as broken:
        for name in (
            "_heal_offline_current_control_in_list",
            "_drop_meters_saved_as_chargers",
            "_fill_state_sensors_of_own_save",
            "_drop_flat_wiring_of_a_removed_first",
            "_async_rename_actuation_switch",
            "unmanaged_charger_repair",
            "_sweep_orphan_charger_repairs",
        ):
            broken.setattr(sem, name, _broken)
        for name in (
            "_maybe_emit_upgrade_notification",
            "_async_register_frontend_resources",
            "_async_install_card_assets",
        ):
            broken.setattr(sem, name, _async_broken)
        broken.setattr(entity_sweep, "sweep_stale_entities", _broken)
        broken.setattr(device_sweep, "sweep_stale_devices", _async_broken)
        broken.setattr(going_away, "schedule_check", _broken)

        with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
            assert await _set_up(hass, entry) is True

    assert entry.state is ConfigEntryState.LOADED
    for line in (
        "Offline current-control heal skipped: broken on purpose",
        "Meter-as-charger heal skipped: broken on purpose",
        "State-sensor heal skipped: broken on purpose",
        "Flat charger keys check skipped: broken on purpose",
        "Actuation switch rename skipped: broken on purpose",
        "Version-change notification skipped: broken on purpose",
        "orphan charger-repair sweep failed",
        "Entity sweep skipped: broken on purpose",
        "Device sweep skipped: broken on purpose",
        "Frontend resource registration failed (non-critical): broken on purpose",
        "Card asset installation skipped: broken on purpose",
        "going-away notice not scheduled: broken on purpose",
    ):
        assert line in caplog.text, line
    # the charger is still there and SEM answers
    assert "ev_charger" in entry.runtime_data._ev_devices
    assert hass.states.get("sensor.sem_solar_power") is not None
    await _unload(hass, entry)


async def test_sem_runs_without_the_energy_dashboard_and_load_management(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    monkeypatch.setattr(
        SEMCoordinator, "async_initialize_energy_dashboard", _async_broken)
    monkeypatch.setattr(
        SEMCoordinator, "async_initialize_load_management", _async_broken)

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        assert await _set_up(hass, entry) is True

    assert entry.state is ConfigEntryState.LOADED
    assert "Failed to read Energy Dashboard, using legacy config" in caplog.text
    assert "Load management init before first refresh failed" in caplog.text
    assert "Load management initialization failed (non-critical)" in caplog.text
    coordinator = entry.runtime_data
    assert coordinator._load_manager is None
    assert hass.states.get("sensor.sem_solar_power") is not None
    await _unload(hass, entry)


async def test_a_device_registry_that_cannot_start_is_left_out(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    monkeypatch.setattr(SEMCoordinator, "_restore_device_runtimes", _broken)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        assert await _set_up(hass, entry) is True

    assert entry.state is ConfigEntryState.LOADED
    assert "Unified device registry init failed (non-critical)" in caplog.text
    assert "Late runtime restore skipped: broken on purpose" in caplog.text
    assert entry.runtime_data._device_registry is None
    await _unload(hass, entry)


async def test_a_coordinator_that_cannot_be_built_is_a_counted_retry(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    monkeypatch.setattr(sem, "_SETUP_FAILURES", {})
    monkeypatch.setattr(sem, "_SETUP_FAILURE_SAID", {})
    monkeypatch.setattr(SEMCoordinator, "__init__", _broken)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        assert await _set_up(hass, entry) is False

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert sem._SETUP_FAILURES == {entry.entry_id: 1}
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR
              and r.name.startswith(SEM_LOG)]
    assert errors == ["Failed to create coordinator: broken on purpose"]
    await _unload(hass, entry)


async def test_the_first_run_says_welcome_once(
        sem_real_hass, sem_config_entry):
    hass, entry = sem_real_hass, sem_config_entry
    notes = async_mock_service(hass, "persistent_notification", "create")

    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    welcome = [n for n in notes
               if n.data.get("notification_id") == "sem_first_install_welcome"]
    assert len(welcome) == 1
    assert welcome[0].data["title"] == "Solar Energy Management installed"
    assert entry.options["_welcome_notification_fired"] is True

    # a later start says nothing
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len([n for n in notes if n.data.get("notification_id")
                == "sem_first_install_welcome"]) == 1
    await _unload(hass, entry)


async def _install_that_asked_for_a_dashboard(hass, entry, monkeypatch, tmp_path):
    """An entry whose install flow ticked "generate the dashboard"."""
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    notes = async_mock_service(hass, "persistent_notification", "create")
    restarts = async_mock_service(hass, "homeassistant", "restart")
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "generate_dashboard_on_install": True},
        options={**entry.options, "_welcome_notification_fired": True})
    return notes, restarts


async def test_an_install_that_asked_for_the_dashboard_gets_it(
        sem_real_hass, sem_config_entry, hass_storage, monkeypatch, tmp_path,
        caplog):
    hass, entry = sem_real_hass, sem_config_entry
    notes, _restarts = await _install_that_asked_for_a_dashboard(
        hass, entry, monkeypatch, tmp_path)

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await _set_up(hass, entry)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
        await hass.async_block_till_done()

    assert "Install flow opted in to dashboard generation" in caplog.text
    assert entry.options["_install_dashboard_generated"] is True
    assert hass_storage["lovelace.sem-next"]["data"]["config"]["views"]
    assert [n.data["title"] for n in notes
            if n.data.get("notification_id") == "sem_dashboard_success"] == [
        "SEM Dashboard Created"]
    assert entry.state is ConfigEntryState.LOADED
    await _unload(hass, entry)


async def test_a_dashboard_that_cannot_be_built_is_said_and_not_marked_done(
        sem_real_hass, sem_config_entry, hass_storage, monkeypatch, tmp_path,
        caplog):
    from custom_components.solar_energy_management.features.dashboard_generator import (
        DashboardGenerator,
    )

    async def _nothing(self, **_kwargs):
        return {}

    hass, entry = sem_real_hass, sem_config_entry
    notes, restarts = await _install_that_asked_for_a_dashboard(
        hass, entry, monkeypatch, tmp_path)
    monkeypatch.setattr(DashboardGenerator, "generate_dashboard", _nothing)

    with caplog.at_level(logging.ERROR, logger=SEM_LOG):
        await _set_up(hass, entry)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
        await hass.async_block_till_done()

    assert "Post-install dashboard generation failed" in caplog.text
    # not marked done: the next start tries again
    assert "_install_dashboard_generated" not in entry.options
    assert "lovelace.sem-next" not in hass_storage
    assert not [n for n in notes
                if n.data.get("notification_id") == "sem_dashboard_success"]
    assert restarts == []
    assert entry.state is ConfigEntryState.LOADED
    await _unload(hass, entry)


async def test_the_retired_default_button_is_removed(
        sem_real_hass, sem_config_entry, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "button", DOMAIN, f"{entry.entry_id}_ev_charger_set_default_target",
        config_entry=entry, suggested_object_id="sem_set_default_target")
    kept = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_my_note",
        config_entry=None, suggested_object_id="sem_my_note")

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        assert await _set_up(hass, entry) is True

    assert registry.async_get(old.entity_id) is None
    assert f"Removing retired set-default button {old.entity_id}" in caplog.text
    assert registry.async_get(kept.entity_id) is not None
    await _unload(hass, entry)


async def test_a_new_grid_shaped_sensor_starts_the_search_again(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    assert await _set_up(hass, entry) is True
    coordinator = entry.runtime_data
    reader = coordinator._sensor_reader
    searches: list[str] = []
    monkeypatch.setattr(reader, "invalidate_split_grid_cache",
                        lambda: searches.append("again"))
    refresh = AsyncMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", refresh)
    hint = sorted(GRID_TRIGGER_HINTS)[0]

    # a combined-grid home never searches
    monkeypatch.setattr(reader, "_uses_split_grid", False, raising=False)
    hass.states.async_set(f"sensor.first_{hint}", "1")
    await hass.async_block_till_done()
    assert searches == []

    # a split-grid home with a settled pick does not either
    monkeypatch.setattr(reader, "_uses_split_grid", True, raising=False)
    monkeypatch.setattr(reader, "_split_grid_discovery",
                        {"confidence": "declared"}, raising=False)
    hass.states.async_set(f"sensor.second_{hint}", "1")
    await hass.async_block_till_done()
    assert searches == []

    # an open pick: only a grid-shaped sensor counts
    monkeypatch.setattr(reader, "_split_grid_discovery",
                        {"confidence": "any-device"}, raising=False)
    hass.states.async_set("sensor.kitchen_temperature", "21")
    await hass.async_block_till_done()
    assert searches == []

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        hass.states.async_set(f"sensor.third_{hint}", "1")
        await hass.async_block_till_done()
    assert searches == ["again"]
    refresh.assert_awaited_once()
    assert f"New grid-shaped sensor sensor.third_{hint} appeared" in caplog.text

    # no reader at all: nothing happens
    monkeypatch.setattr(coordinator, "_sensor_reader", None)
    hass.states.async_set(f"sensor.fourth_{hint}", "1")
    await hass.async_block_till_done()
    assert searches == ["again"]
    monkeypatch.undo()
    await _unload(hass, entry)


async def test_a_failing_detection_refresh_after_start_is_only_logged(
        sem_real_hass, sem_config_entry, monkeypatch, caplog):
    hass, entry = sem_real_hass, sem_config_entry
    assert await _set_up(hass, entry) is True
    coordinator = entry.runtime_data
    monkeypatch.setattr(coordinator, "refresh_detection_report", _broken)
    refresh = AsyncMock()
    monkeypatch.setattr(coordinator, "async_request_refresh", refresh)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()

    assert "post-startup detection refresh failed" in caplog.text
    assert "service description prime failed" in caplog.text
    refresh.assert_awaited()
    assert entry.state is ConfigEntryState.LOADED
    monkeypatch.undo()
    await _unload(hass, entry)
