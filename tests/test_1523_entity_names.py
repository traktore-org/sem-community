"""#1523 — every entity name comes from the translations.

Two classes set a fixed English name ("Mode", "Reserve SOC", "Capacity")
and the per-battery sensors carried an English name of their own. The names
are in ``strings.json`` now. Two things must not move with that:

* the English name stays, word for word (``test_1523_entity_contract.py``),
* the ``entity_id`` stays: the one an install already has, and the one a
  new install gets, in any language.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from custom_components.solar_energy_management.tests import ha_plugin
from custom_components.solar_energy_management.tests.test_1523_entity_contract import (
    FIXTURE, two_battery_entry,
)

ROOT = Path(__file__).resolve().parents[1]
real_ha = pytest.mark.skipif(
    ha_plugin.SPEC is None,
    reason="no Home Assistant test plugin installed; CI runs these",
)

#: entity id → the name a German home sees
GERMAN = {
    "select.sem_battery_b1_mode": "Modus",
    "select.sem_battery_b2_mode": "Modus",
    "number.sem_battery_b1_reserve_soc": "Reserve-SOC",
    "number.sem_battery_b2_capacity_kwh": "Kapazität",
    "sensor.sem_battery_b1_power": "Leistung",
    "sensor.sem_battery_b2_soc": "SOC",
    "sensor.sem_battery_b1_status": "Status",
    "sensor.sem_battery_b2_capacity_kwh": "Kapazität",
}


def _strings() -> dict:
    return json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))["entity"]


def test_no_entity_class_sets_a_fixed_name():
    """``_attr_name`` wins over the translation, in every language."""
    fixed = []
    for platform in ("sensor", "binary_sensor", "number", "switch", "select",
                     "button", "time", "entity"):
        tree = ast.parse((ROOT / f"{platform}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    name = getattr(target, "attr", getattr(target, "id", ""))
                    if name == "_attr_name":
                        fixed.append(f"{platform}.py:{node.lineno}")
    assert not fixed, fixed


def test_every_built_entity_has_its_name_in_strings_json():
    """All but the chargers' plug sensors, which show the name of their
    device class ("Plug"); Home Assistant translates that one itself."""
    strings = _strings()
    saved = json.loads(FIXTURE.read_text(encoding="utf-8"))
    without = set()
    for install in saved.values():
        for eid, fields in install.items():
            domain = eid.split(".")[0]
            entry = (strings.get(domain) or {}).get(fields["translation_key"] or "")
            if not (entry or {}).get("name"):
                without.add((eid, fields["name"], fields["device_class"]))
    assert all(eid.startswith("binary_sensor.sem_charger_")
               and eid.endswith("_connected") and device_class == "plug"
               for eid, _name, device_class in without), sorted(without)


def test_each_language_names_the_battery_entities():
    keys = (("select", "battery_mode"), ("number", "battery_reserve_soc"),
            ("number", "battery_unit_capacity"), ("sensor", "per_battery_power"),
            ("sensor", "per_battery_soc"), ("sensor", "per_battery_status"),
            ("sensor", "per_battery_capacity"))
    files = sorted((ROOT / "translations").glob("*.json"))
    assert len(files) == 16
    for path in files:
        entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
        for domain, key in keys:
            name = entity[domain][key]["name"]
            assert name.strip(), (path.name, key)
            assert "{battery}" not in name, (path.name, key, name)


def test_german_battery_map_matches_the_german_translations():
    """The HA test's German map is not allowed to drift from the strings."""
    sensor = json.loads(
        (ROOT / "translations/de.json").read_text(encoding="utf-8")
    )["entity"]["sensor"]
    assert sensor["per_battery_power"]["name"] == GERMAN["sensor.sem_battery_b1_power"]
    assert sensor["per_battery_soc"]["name"] == GERMAN["sensor.sem_battery_b2_soc"]
    assert sensor["per_battery_status"]["name"] == GERMAN["sensor.sem_battery_b1_status"]
    assert sensor["per_battery_capacity"]["name"] == GERMAN[
        "sensor.sem_battery_b2_capacity_kwh"
    ]


def test_each_language_names_the_charger_entities_without_item_prefix():
    """The device owns the charger name; the entity must not repeat it."""
    files = sorted((ROOT / "translations").glob("*.json"))
    for path in files:
        entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
        for domain, keys in entity.items():
            for key, entry in keys.items():
                if not key.startswith("per_charger_"):
                    continue
                name = entry["name"]
                assert "{charger}" not in name, (path.name, domain, key, name)
                assert name.strip(), (path.name, domain, key)


async def _setup(hass, entry):
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@real_ha
@pytest.mark.asyncio
async def test_a_new_german_install_gets_the_same_entity_ids(
        hass, enable_custom_integrations, monkeypatch):
    """The id is ``<platform>.sem_<key>`` in every language; only the name
    is German."""
    from homeassistant.helpers import entity_registry as er

    hass.config.language = "de"
    entry = two_battery_entry(hass, monkeypatch)
    await _setup(hass, entry)
    registry = er.async_get(hass)
    english = json.loads(FIXTURE.read_text(encoding="utf-8"))["two_batteries"]
    ours = {e.entity_id: e for e in
            er.async_entries_for_config_entry(registry, entry.entry_id)}
    assert sorted(ours) == sorted(english)
    for entity_id, name in GERMAN.items():
        assert ours[entity_id].original_name == name, entity_id
        assert ours[entity_id].unique_id.replace(entry.entry_id, "<entry>") == (
            english[entity_id]["unique_id"])
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@real_ha
@pytest.mark.asyncio
async def test_an_install_keeps_the_entity_ids_it_has(
        hass, enable_custom_integrations, monkeypatch):
    """The registry holds the id. One the owner renamed stays renamed, one
    made before this change stays as it was."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.solar_energy_management.const import DOMAIN

    entry = two_battery_entry(hass, monkeypatch)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    had = {
        ("select", f"{entry.entry_id}_battery_b1_mode"): "select.sem_battery_b1_mode",
        ("select", f"{entry.entry_id}_battery_b2_mode"): "select.cellar_battery_mode",
        ("number", f"{entry.entry_id}_battery_b1_reserve_soc"): "number.sem_battery_b1_reserve_soc",
        ("number", f"{entry.entry_id}_battery_b2_capacity_kwh"): "number.sem_battery_b2_capacity_kwh",
        ("sensor", "sem_battery_b1_power"): "sensor.sem_battery_b1_power",
    }
    for (domain, unique_id), entity_id in had.items():
        registry.async_get_or_create(
            domain, DOMAIN, unique_id, config_entry=entry,
            suggested_object_id=entity_id.split(".", 1)[1])
        assert registry.async_get_entity_id(domain, DOMAIN, unique_id) == entity_id

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for (domain, unique_id), entity_id in had.items():
        assert registry.async_get_entity_id(domain, DOMAIN, unique_id) == entity_id
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("select.sem_battery_b2_mode") is None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@real_ha
@pytest.mark.asyncio
async def test_a_sensor_an_install_has_stays_switched_on(
        hass, sem_config_entry, enable_custom_integrations):
    """(#1523) 11 diagnostic sensors start switched off on a new install.
    One an install already has keeps its state: it stays on."""
    from homeassistant.helpers import entity_registry as er

    from custom_components.solar_energy_management.const import DOMAIN

    sem_config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, "sem_grid_status", config_entry=sem_config_entry,
        suggested_object_id="sem_grid_status")

    assert await hass.config_entries.async_setup(sem_config_entry.entry_id)
    await hass.async_block_till_done()

    had = registry.async_get("sensor.sem_grid_status")
    assert had.disabled_by is None
    assert hass.states.get("sensor.sem_grid_status") is not None
    # the same install never had this one: it is new, so it starts off
    new = registry.async_get("sensor.sem_diag_observer_mode")
    assert new.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get("sensor.sem_diag_observer_mode") is None
    await hass.config_entries.async_unload(sem_config_entry.entry_id)
    await hass.async_block_till_done()
