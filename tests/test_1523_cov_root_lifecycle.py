"""(#1523) Migration steps, removal and the small helpers of the setup.

Proves:

* a migration step that cannot be saved keeps the entry as it was and
  says which step failed;
* the odd shapes old saves hold (a value under both names, a row that is
  not a charger, a priority that is not a number) migrate cleanly;
* a removal hands back what the unload parked: the charger, the export
  cut, the charge limit, and it finishes when one of them fails;
* the card files are copied only when newer, the Lovelace resources are
  registered when the static path already exists, and a failure there is
  said, not hidden;
* the Energy Dashboard listener re-reads only for a running entry.
"""
from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management import cleanup, going_away
from custom_components.solar_energy_management.config_flow import (
    SolarEnergyManagementConfigFlow,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    repair_issues, retired_charge_cap,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.storage import SEMStorage
from custom_components.solar_energy_management.devices.base import (
    CurrentControlDevice,
)
from custom_components.solar_energy_management.devices.heat_pump_controller import (
    HeatPumpController,
)
from custom_components.solar_energy_management.devices.hot_water_controller import (
    HotWaterController,
)
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry
from custom_components.solar_energy_management.utils import answered_call

SEM_LOG = "custom_components.solar_energy_management"
CURRENT = SolarEnergyManagementConfigFlow.VERSION
CARD_SRC = os.path.join(os.path.dirname(sem.__file__), "dashboard", "card")


# ── migration ───────────────────────────────────────────────────────────


OLD_SAVE = {
    "battery_priority_soc": 80,
    "tariff_mode": "dynamic",
    "ev_chargers": [{"id": "ev_charger", "name": "Box", "ev_target_type": "soc"}],
}


@pytest.mark.parametrize(
    "version, minor", [(v, 1) for v in range(1, 18)] + [(18, 2)])
async def test_a_step_that_cannot_be_saved_keeps_the_entry(
        hass, monkeypatch, caplog, version, minor):
    entry = MockConfigEntry(domain=DOMAIN, version=version, minor_version=minor,
                            data=dict(OLD_SAVE), options={})
    entry.add_to_hass(hass)

    def _disk_full(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(hass.config_entries, "async_update_entry", _disk_full)

    with caplog.at_level(logging.ERROR, logger=SEM_LOG):
        assert await sem.async_migrate_entry(hass, entry) is False

    assert (entry.version, entry.minor_version) == (version, minor)
    assert entry.data["battery_priority_soc"] == 80
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(said) == 1
    assert f"Migration from v{version}" in said[0]
    assert "keeping original config: disk full" in said[0]


async def _migrated(hass, version, data, options=None) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=version, minor_version=1,
                            data=data, options=options or {})
    entry.add_to_hass(hass)
    assert await sem.async_migrate_entry(hass, entry) is True
    assert entry.version == CURRENT
    return entry


async def test_a_static_classifier_saved_in_data_moves_to_percentile(hass):
    entry = await _migrated(hass, 7, {
        "tariff_mode": "dynamic", "tariff_classification_mode": "static"})
    assert entry.data["tariff_classification_mode"] == "percentile"


async def test_a_start_current_saved_under_both_names_keeps_the_new_one(hass):
    entry = await _migrated(hass, 9, {
        "ev_night_initial_current": 6, "initial_current": 10,
        "ev_chargers": [
            "not a charger",
            {"id": "a", "ev_night_initial_current": 6, "initial_current": 12},
            {"id": "b", "ev_night_initial_current": 8},
        ]})
    assert entry.data["initial_current"] == 10
    assert "ev_night_initial_current" not in entry.data
    by_id = {c["id"]: c for c in entry.data["ev_chargers"] if isinstance(c, dict)}
    assert by_id["a"]["initial_current"] == 12
    assert by_id["b"]["initial_current"] == 8
    assert all("ev_night_initial_current" not in c for c in by_id.values())


async def test_a_soc_target_without_a_soc_sensor_becomes_kwh(hass):
    entry = await _migrated(hass, 10, {"ev_chargers": [
        "not a charger",
        {"id": "a", "ev_target_type": "soc"},
        {"id": "b", "ev_target_type": "soc", "vehicle_soc_entity": "sensor.car"},
    ]})
    by_id = {c["id"]: c for c in entry.data["ev_chargers"] if isinstance(c, dict)}
    assert by_id["a"]["ev_target_type"] == "kwh"
    assert by_id["b"]["ev_target_type"] == "soc"


async def test_a_priority_that_is_not_a_number_is_dropped_not_mapped(hass):
    entry = await _migrated(hass, 15, {
        "ev_load_priority": "high",
        "ev_chargers": [{"id": "a", "ev_load_priority": "first"},
                        {"id": "b", "ev_load_priority": "4"}]})
    assert "ev_load_priority" not in entry.data
    assert "ev_surplus_priority" not in entry.data
    by_id = {c["id"]: c for c in entry.data["ev_chargers"]}
    assert "ev_surplus_priority" not in by_id["a"]
    assert by_id["b"]["ev_surplus_priority"] == 4
    assert all("ev_load_priority" not in c for c in by_id.values())


# ── small helpers ───────────────────────────────────────────────────────


def test_a_duplicate_charger_in_one_save_is_folded_into_one():
    merged = sem._merge_ev_chargers_by_id(
        [{"id": "a", "name": "Box", "max_current": 16}],
        [{"id": "a", "max_current": 20}, {"id": "a", "phases": 1}])
    assert merged == [{"id": "a", "name": "Box", "max_current": 20, "phases": 1}]


def test_phase_values_are_not_judged_without_states():
    rows = ["not a charger", {"id": "a", "phases": 3}]
    assert sem._phase_values_refusal(SimpleNamespace(), [], rows) is None
    states = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: None))
    assert sem._phase_values_refusal(states, [{"id": "a"}], rows) is None


def test_a_failing_refresh_does_not_break_the_option_write(hass, caplog):
    entry = MockConfigEntry(domain=DOMAIN, data={"a": 1}, options={})
    entry.add_to_hass(hass)
    coordinator = MagicMock(spec=SEMCoordinator)
    coordinator.config = {}
    coordinator.refresh_runtime_config = MagicMock(side_effect=RuntimeError("x"))
    coordinator._notification_manager = SimpleNamespace(_mobile_service_checked=True)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        sem.persist_global_option(hass, entry, coordinator, "peak", 5.0)

    assert entry.options == {"peak": 5.0}
    assert coordinator.config == {"a": 1, "peak": 5.0}
    # the notifier looks for its service again
    assert coordinator._notification_manager._mobile_service_checked is False
    assert "refresh_runtime_config failed" in caplog.text


def test_a_legionella_time_that_is_not_text_seeds_now():
    coordinator = SimpleNamespace(_storage=MagicMock(spec=SEMStorage))
    coordinator._storage.get_legionella_time.return_value = 20261231
    boiler = MagicMock(spec=HotWaterController)

    sem._seed_legionella_time(coordinator, boiler)

    boiler.record_legionella_cycle.assert_called_once()
    seeded = boiler.record_legionella_cycle.call_args.args[0]
    assert seeded.tzinfo is not None


def test_a_step_down_memo_that_cannot_be_read_restores_nothing(caplog):
    coordinator = SimpleNamespace(_storage=MagicMock(spec=SEMStorage))
    coordinator._storage.get_step_down_state.side_effect = RuntimeError("corrupt")
    pump = MagicMock(spec=HeatPumpController)
    pump.device_id = "heat_pump_1"

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        sem._seed_step_down(coordinator, pump)

    pump.restore_step_down.assert_not_called()
    assert "step-down restore skipped" in caplog.text


def test_a_battery_slot_below_zero_takes_no_write(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={"battery_modes": ["auto"]})
    entry.add_to_hass(hass)
    coordinator = MagicMock(spec=SEMCoordinator)
    coordinator.config = {}

    sem.persist_per_battery_option(
        hass, entry, coordinator, -1, "battery_modes", "manual", 1)

    assert entry.options == {"battery_modes": ["auto"]}
    assert coordinator.config == {}


def test_a_battery_that_is_gone_refuses_its_write(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={
        "battery_modes": ["auto", "auto"],
        "battery_slot_units": ["sensor.pack_a", "sensor.pack_b"]})
    entry.add_to_hass(hass)
    coordinator = MagicMock(spec=SEMCoordinator)
    coordinator.config = {}

    with pytest.raises(ServiceValidationError) as err:
        sem.persist_per_battery_option(
            hass, entry, coordinator, 0, "battery_modes", "manual", 2,
            read_units=["sensor.pack_gone", "sensor.pack_b"])

    assert err.value.translation_key == "battery_list_changed"
    assert entry.options["battery_modes"] == ["auto", "auto"]


def test_unit_ids_are_noted_and_a_failing_store_costs_nothing(caplog):
    storage = MagicMock(spec=SEMStorage)
    coordinator = SimpleNamespace(_storage=storage, _ev_devices={"box": object()})

    sem._note_unit_ids(coordinator, [{"id": "second"}, "junk"],
                       [{"id": "heat_pump_1"}, {"id": "boiler"}])

    noted = {c.args[0]: c.args[1] for c in storage.note_unit_ids.call_args_list}
    assert {"box", "second"} in noted.values()
    assert {"heat_pump_1"} in noted.values()

    storage.note_unit_ids.side_effect = RuntimeError("read only")
    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        sem._note_unit_ids(coordinator, [], [])
    assert "unit id note failed" in caplog.text


def test_no_control_check_means_no_repair_is_swept(hass):
    coordinator = SimpleNamespace(_CONTROL_CAPABILITIES=(), _ev_devices={})
    assert sem._sweep_orphan_charger_repairs(hass, coordinator, [{"id": "a"}]) == 0


async def test_ending_a_store_that_was_never_made_is_quiet():
    await sem._async_end_store(SimpleNamespace(), "unload")
    storage = MagicMock(spec=SEMStorage)
    await sem._async_end_store(SimpleNamespace(_storage=storage), "unload")
    storage.async_close.assert_awaited_once()


async def test_a_stale_device_may_be_removed(hass):
    entry = MockConfigEntry(domain=DOMAIN)
    assert await sem.async_remove_config_entry_device(hass, entry, object()) is True


# ── battery help moved to the chargers (#1381) ──────────────────────────


def test_battery_help_switched_off_goes_to_every_charger(hass, caplog):
    entry = MockConfigEntry(domain=DOMAIN, data={
        "battery_permissions": {"may_assist_ev": False},
        "ev_chargers": [{"id": "a", "charge_mode": "min_plus_solar"}]})
    entry.add_to_hass(hass)

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        sem._migrate_battery_help_to_chargers(hass, entry)

    assert "may_assist_ev" not in entry.options["battery_permissions"]
    assert [c["id"] for c in entry.options["ev_chargers"]] == ["a"]
    assert "the install-wide switch was OFF" in caplog.text
    assert "every charger's battery help is now off" in caplog.text

    # a second run finds nothing to move
    before = dict(entry.options)
    caplog.clear()
    sem._migrate_battery_help_to_chargers(hass, entry)
    assert dict(entry.options) == before
    assert "battery help" not in caplog.text


# ── removal ─────────────────────────────────────────────────────────────


async def test_a_removal_hands_back_what_the_unload_parked(
        hass, monkeypatch, caplog):
    entry = MockConfigEntry(domain=DOMAIN)
    box = MagicMock(spec=CurrentControlDevice)
    box.release_to_user.return_value = "wallbox handed back"
    dead_box = MagicMock(spec=CurrentControlDevice)
    dead_box.release_to_user.side_effect = RuntimeError("box offline")
    monkeypatch.setitem(sem._SETUP_FAILURES, entry.entry_id, 3)
    monkeypatch.setitem(sem._PENDING_CHARGER_RELEASE, entry.entry_id, [box, dead_box])
    monkeypatch.setitem(sem._PENDING_EXPORT_RELEASE, entry.entry_id, {
        "inverter": {"domain": "number", "service": "set_value",
                     "data": {"entity_id": "number.export_limit", "value": 100}}})
    held = ("number.charge_limit", 5000.0, object())
    monkeypatch.setitem(sem._PENDING_CHARGE_CAP_PUT_BACK, entry.entry_id, held)
    answered = AsyncMock()
    monkeypatch.setattr(answered_call, "async_call_answered", answered)
    monkeypatch.setattr(answered_call, "async_settle_writes", AsyncMock())
    put_back = AsyncMock(return_value="charge limit back at 5000 W")
    monkeypatch.setattr(retired_charge_cap, "async_put_back_on_unload", put_back)
    own_files = AsyncMock()
    monkeypatch.setattr(sem, "_async_take_sems_own_files", own_files)

    def _no_notices(_hass):
        raise RuntimeError("no notices")

    monkeypatch.setattr(going_away, "clear_all", _no_notices)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem.async_remove_entry(hass, entry)

    box.release_to_user.assert_awaited_once_with(reason="integration removed")
    dead_box.release_to_user.assert_awaited_once()
    assert "SEM removed: wallbox handed back" in caplog.text
    assert "charger hand-back failed: box offline" in caplog.text
    assert answered.await_args.args[1:] == (
        "number", "set_value", {"entity_id": "number.export_limit", "value": 100})
    assert "export cut released on inverter via number.set_value" in caplog.text
    put_back.assert_awaited_once_with(hass, held, "integration removed")
    assert "SEM removed: charge limit back at 5000 W" in caplog.text
    assert "notices not cleared: no notices" in caplog.text
    own_files.assert_awaited_once_with(hass, entry)
    # nothing is kept for an entry that is gone
    for kept in (sem._SETUP_FAILURES, sem._PENDING_CHARGER_RELEASE,
                 sem._PENDING_EXPORT_RELEASE, sem._PENDING_CHARGE_CAP_PUT_BACK):
        assert entry.entry_id not in kept


async def test_loads_that_cannot_be_switched_off_are_named(monkeypatch, caplog):
    from custom_components.solar_energy_management.coordinator import (
        surplus_controller,
    )
    await sem._async_deactivate_surplus_loads([], "removed")    # nothing to do

    off = AsyncMock(side_effect=RuntimeError("relay offline"))
    monkeypatch.setattr(surplus_controller, "deactivate_devices", off)
    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await sem._async_deactivate_surplus_loads(["boiler"], "removed")

    off.assert_awaited_once_with(["boiler"], "removed")
    assert "Could not deactivate SEM-controlled loads on removed" in caplog.text


async def test_the_park_record_needs_an_entry_id(hass, caplog):
    nameless = SimpleNamespace(entry_id="")
    assert sem._park_store(hass, nameless) is None
    coordinator = SimpleNamespace(_observer_mode=False, _ev_devices={})
    await sem._async_adopt_parked_chargers(hass, nameless, coordinator)
    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await sem._async_say_the_park_is_unpaid(hass, nameless)
    assert "#1027" not in caplog.text


async def test_a_park_record_that_cannot_be_read_blocks_no_setup(
        hass, hass_storage, caplog):
    entry = MockConfigEntry(domain=DOMAIN)
    key = f"sem.parked.{entry.entry_id}"
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key,
                         "data": {"parked": ["box"]}}
    box = MagicMock(spec=CurrentControlDevice)
    box.adopt_park_state.side_effect = RuntimeError("no such state")
    coordinator = SimpleNamespace(_observer_mode=False, _ev_devices={"box": box})

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_adopt_parked_chargers(hass, entry, coordinator)

    box.adopt_park_state.assert_called_once_with(["box"])
    assert "#935 park adoption skipped: no such state" in caplog.text


async def test_stores_of_a_previous_install_are_swept_and_said(
        hass, monkeypatch, caplog):
    monkeypatch.setattr(cleanup, "async_existing_store_files",
                        AsyncMock(return_value=["sem.old.1", "sem.old.2"]))
    monkeypatch.setattr(cleanup, "orphan_store_keys",
                        lambda on_disk, live: list(on_disk))
    delete = AsyncMock(return_value=["sem.old.1", "sem.old.2"])
    monkeypatch.setattr(cleanup, "async_delete_stores", delete)

    with caplog.at_level(logging.INFO, logger=SEM_LOG):
        await sem._async_sweep_orphan_stores(hass)

    delete.assert_awaited_once_with(hass, ["sem.old.1", "sem.old.2"])
    assert "removed 2 store(s) left by a previous SEM install" in caplog.text
    assert ir.async_get(hass).async_get_issue(
        DOMAIN, repair_issues._PREVIOUS_INSTALL_ISSUE_ID) is not None

    delete.side_effect = RuntimeError("disk gone")
    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_sweep_orphan_stores(hass)
    assert "#935 orphan sweep skipped: disk gone" in caplog.text


# ── the card files under www ────────────────────────────────────────────


async def test_card_files_are_copied_once_and_again_only_when_newer(
        hass, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    entry = MockConfigEntry(domain=DOMAIN, options={
        "_install_dashboard_generated": True})
    www = tmp_path / "www" / "custom_components" / DOMAIN / "dashboard"

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_install_card_assets(hass, entry)

    assert (www / "card" / "sem-localize.js").exists()
    assert (www / "card" / "dist" / "sem-cards.js").exists()
    assert (www / "translations.json").exists()
    assert "Auto-installed" in caplog.text and "dist/sem-cards.js" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_install_card_assets(hass, entry)
    assert "All card assets up to date" in caplog.text
    assert "Auto-installed" not in caplog.text

    # an older copy is replaced
    old = www / "card" / "dist" / "sem-cards.js"
    old.write_text("old bundle", encoding="utf-8")
    os.utime(old, (1, 1))
    await sem._async_install_card_assets(hass, entry)
    with open(os.path.join(CARD_SRC, "dist", "sem-cards.js"), "rb") as handle:
        assert old.read_bytes() == handle.read()


async def test_a_saved_dashboard_also_counts_as_generated(
        hass, monkeypatch, tmp_path):
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    entry = MockConfigEntry(domain=DOMAIN, options={})
    www = tmp_path / "www"

    await sem._async_install_card_assets(hass, entry)
    assert not www.exists()                     # no dashboard yet: nothing

    (tmp_path / ".storage").mkdir()
    (tmp_path / ".storage" / "lovelace.sem-next").write_text("{}", encoding="utf-8")
    await sem._async_install_card_assets(hass, entry)
    assert (www / "custom_components" / DOMAIN / "dashboard" / "card"
            / "sem-localize.js").exists()


# ── the Lovelace resources ──────────────────────────────────────────────


class Resources:
    """Lovelace's storage resource collection, as SEM uses it."""

    def __init__(self, items=(), *, load_error=None):
        self.loaded = load_error is None
        self._items = {i["id"]: dict(i) for i in items}
        self._load_error = load_error
        self.deleted: list[str] = []

    async def async_load(self):
        raise self._load_error

    def async_items(self):
        return list(self._items.values())

    async def async_create_item(self, data):
        item = {"id": f"new{len(self._items)}", "url": data["url"],
                "type": data["res_type"]}
        self._items[item["id"]] = item
        return item

    async def async_update_item(self, item_id, data):
        self._items[item_id]["url"] = data["url"]

    async def async_delete_item(self, item_id):
        self.deleted.append(item_id)
        del self._items[item_id]


STATIC = f"/local/custom_components/{DOMAIN}/dashboard"


def _lovelace(hass, monkeypatch, resources, *, static=None):
    http = SimpleNamespace(async_register_static_paths=static or AsyncMock())
    monkeypatch.setattr(hass, "http", http, raising=False)
    hass.data["lovelace"] = SimpleNamespace(resources=resources)
    return http


async def test_resources_are_registered_when_the_path_already_is(
        hass, monkeypatch, caplog):
    """A reload registers the static path twice; the cards must still load."""
    resources = Resources([
        {"id": "old", "url": f"{STATIC}/card/sem-flow-card.js?v=1"},
        {"id": "other", "url": "/hacsfiles/x/x.js"},
    ])
    _lovelace(hass, monkeypatch, resources,
              static=AsyncMock(side_effect=RuntimeError("already registered")))

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_register_frontend_resources(hass)

    assert "SEM static path already registered" in caplog.text
    urls = [i["url"] for i in resources.async_items()]
    assert any(u.startswith(f"{STATIC}/card/dist/sem-cards.js?v=") for u in urls)
    assert any(u.startswith(f"{STATIC}/card/sem-localize.js?v=") for u in urls)
    # the card that moved into the bundle is gone, a foreign one stays
    assert resources.deleted == ["old"]
    assert "/hacsfiles/x/x.js" in urls
    assert "Removed legacy SEM resource" in caplog.text
    # the cards compare their own version with this
    bundle = next(u for u in urls if "/dist/sem-cards.js" in u)
    assert hass.data[f"{DOMAIN}_card_version"] == bundle.split("?v=")[1]


async def test_a_static_path_that_fails_is_said_and_resources_still_go(
        hass, monkeypatch, caplog):
    resources = Resources()
    _lovelace(hass, monkeypatch, resources,
              static=AsyncMock(side_effect=OSError("no such folder")))

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await sem._async_register_frontend_resources(hass)

    assert "SEM static path registration failed: no such folder" in caplog.text
    assert len(resources.async_items()) == 2


async def test_resources_that_cannot_be_loaded_are_said(hass, monkeypatch, caplog):
    resources = Resources(load_error=RuntimeError("store locked"))
    _lovelace(hass, monkeypatch, resources)

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await sem._async_register_frontend_resources(hass)

    assert "Could not register SEM Lovelace resources: store locked" in caplog.text
    assert resources.async_items() == []


async def test_without_the_bundle_nothing_is_registered(hass, monkeypatch):
    http = _lovelace(hass, monkeypatch, Resources())
    bundle = os.path.join(CARD_SRC, "dist", "sem-cards.js")
    real_exists = os.path.exists
    monkeypatch.setattr(
        sem.os.path, "exists", lambda p: p != bundle and real_exists(p))

    await sem._async_register_frontend_resources(hass)

    http.async_register_static_paths.assert_not_awaited()
    assert f"{DOMAIN}_card_version" not in hass.data


async def test_a_broken_registration_never_raises_into_the_setup(
        hass, monkeypatch, caplog):
    _lovelace(hass, monkeypatch, Resources())

    async def _no_executor(_func, *_args):
        raise RuntimeError("executor closed")

    monkeypatch.setattr(hass, "async_add_executor_job", _no_executor)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_register_frontend_resources(hass)

    assert "Frontend resource registration skipped: executor closed" in caplog.text


# ── the Energy Dashboard listener ───────────────────────────────────────


async def _energy_listener(hass, monkeypatch):
    from homeassistant.components.energy import data as energy_data
    manager = SimpleNamespace(listeners=[])
    manager.async_listen_updates = manager.listeners.append
    monkeypatch.setattr(energy_data, "async_get_manager",
                        AsyncMock(return_value=manager))
    hass.config.components.add("energy")
    await sem._async_listen_energy_prefs(hass)
    assert len(manager.listeners) == 1
    return manager.listeners[0]


def _entry_with(hass, state, coordinator) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, state=state)
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    return entry


async def test_an_energy_edit_is_re_read_by_running_entries_only(
        hass, monkeypatch, caplog):
    on_edit = await _energy_listener(hass, monkeypatch)
    stopped = MagicMock(spec=SEMCoordinator)
    _entry_with(hass, ConfigEntryState.NOT_LOADED, stopped)
    _entry_with(hass, ConfigEntryState.LOADED, None)
    failing = MagicMock(spec=SEMCoordinator)
    failing.async_initialize_energy_dashboard.side_effect = RuntimeError("no prefs")
    _entry_with(hass, ConfigEntryState.LOADED, failing)
    running = MagicMock(spec=SEMCoordinator)
    _entry_with(hass, ConfigEntryState.LOADED, running)

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await on_edit()

    stopped.async_initialize_energy_dashboard.assert_not_awaited()
    failing.async_initialize_energy_dashboard.assert_awaited_once_with(quiet=True)
    running.async_initialize_energy_dashboard.assert_awaited_once_with(quiet=True)
    assert "Energy Dashboard re-read after an edit failed: no prefs" in caplog.text


async def test_no_energy_manager_means_no_listener(hass, monkeypatch, caplog):
    from homeassistant.components.energy import data as energy_data
    monkeypatch.setattr(energy_data, "async_get_manager",
                        AsyncMock(side_effect=RuntimeError("not set up")))
    hass.config.components.add("energy")

    with caplog.at_level(logging.DEBUG, logger=SEM_LOG):
        await sem._async_listen_energy_prefs(hass)

    assert "Energy Dashboard listener not installed: not set up" in caplog.text
    assert not hass.data.get(sem._ENERGY_PREFS_LISTENER)
