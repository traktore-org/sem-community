"""(#1523) SEM's one device is a service, made by the project.

Home Assistant's rule ``devices``. The device said its maker was "Home
Assistant", which is not true, and it was not marked as a service: SEM is
software, not a box on the wall.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    coordinator as coordinator_module,
)

ROOT = Path(sem.__file__).parent


def test_the_maker_is_the_owner_of_the_repository():
    maker = coordinator_module.SEM_MAKER
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    assert f"@{maker}" in manifest["codeowners"]
    assert f"github.com/{maker}/" in manifest["issue_tracker"]


def test_nothing_reads_the_old_maker():
    """No code finds SEM's device by the maker it used to name."""
    hits = [str(p.relative_to(ROOT)) for p in sorted(ROOT.rglob("*.py"))
            if not set(p.relative_to(ROOT).parts) & {
                "tests", "node_modules", ".git", ".venv",
            }
            and 'manufacturer="Home Assistant"' in p.read_text(encoding="utf-8")]
    assert not hits


@pytest.mark.asyncio
async def test_the_device_in_the_registry_is_a_service(
        sem_real_hass, sem_config_entry):
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    info = entry.runtime_data.device_info
    assert info.entry_type is dr.DeviceEntryType.SERVICE
    assert info.manufacturer == coordinator_module.SEM_MAKER
    assert info.configuration_url.startswith(
        f"https://github.com/{coordinator_module.SEM_MAKER}/")

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    # (#1547) Multi-device grouping adds separate devices for chargers, batteries, and inverter.
    assert len(devices) >= 1
    sem_device = next(d for d in devices if d.identifiers == {(DOMAIN, "sem")})
    assert sem_device.entry_type is dr.DeviceEntryType.SERVICE
    assert sem_device.manufacturer == coordinator_module.SEM_MAKER
    assert sem_device.name == "SEM"

    # (#1547) Every grouped device is a service made by SEM too, not only
    # the main one: the registry must not carry a hand-made "Home Assistant"
    # device or a non-service charger/battery/inverter.
    for device in devices:
        assert device.entry_type is dr.DeviceEntryType.SERVICE, device.id
        assert device.manufacturer == coordinator_module.SEM_MAKER, device.id

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_charger_ids_with_a_common_prefix_get_their_own_device(
        sem_real_hass, sem_multi_wallbox_config_entry):
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    _seed_sem_input_sensors(hass)

    first = dict(entry.data["ev_chargers"][0])
    first["id"] = "a"
    first["name"] = "A"
    second = dict(entry.data["ev_chargers"][1])
    second["id"] = "a_taper"
    second["name"] = "A Taper"
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**dict(entry.data), "ev_chargers": [first, second]}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    first_entity = entity_registry.async_get("sensor.sem_charger_a_power")
    taper_entity = entity_registry.async_get("sensor.sem_charger_a_taper_power")
    assert first_entity is not None
    assert taper_entity is not None
    assert first_entity.device_id != taper_entity.device_id

    device_registry = dr.async_get(hass)
    first_device = device_registry.async_get(first_entity.device_id)
    taper_device = device_registry.async_get(taper_entity.device_id)
    assert first_device.identifiers == {(DOMAIN, "charger_a")}
    assert taper_device.identifiers == {(DOMAIN, "charger_a_taper")}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
