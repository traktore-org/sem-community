"""#1523 — what every SEM entity is, written down.

The entity classes moved onto one shared base (``entity.py``), names and
icons moved into ``strings.json`` and ``icons.json``. None of that may
change an entity a user already has. This file builds three installs in a
real Home Assistant and compares every entity with the list in
``fixtures/1523_entity_contract.json``, which was written from the code
BEFORE the move:

* ``entity_id``, ``unique_id``, translation key and the English name
  (without the device's name in front: Home Assistant adds that),
* unit, device class, state class, category,
* the icon the user sees (set in code, or read from ``icons.json``),
* the names of its state attributes.

Write the list again (only when an entity is meant to change), on one
worker: ``SEM_1523_WRITE=<path of the fixture in the repo> semtest
tests/test_1523_entity_contract.py``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.tests import ha_plugin

pytestmark = pytest.mark.skipif(
    ha_plugin.SPEC is None,
    reason="no Home Assistant test plugin installed; CI runs these",
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "1523_entity_contract.json"
COORDINATOR_MODULE = "custom_components.solar_energy_management.coordinator.coordinator"

#: State attributes Home Assistant adds from the entity's own fields; they
#: are compared as fields, not as attribute names.
_OWN_FIELDS = ("friendly_name", "unit_of_measurement", "device_class",
               "state_class", "icon")


def _icons() -> dict:
    return json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["entity"]


def _shown_icon(icons: dict, domain: str, reg_entry) -> str | None:
    """The icon a user sees: the one set in code wins, else ``icons.json``."""
    if reg_entry.original_icon:
        return reg_entry.original_icon
    return ((icons.get(domain) or {}).get(reg_entry.translation_key or "")
            or {}).get("default")


def dump_entities(hass, entry) -> dict:
    """Every entity of ``entry`` as plain data, by ``entity_id``."""
    from homeassistant.helpers import entity_registry as er

    icons = _icons()
    out = {}
    registry = er.async_get(hass)
    for reg in er.async_entries_for_config_entry(registry, entry.entry_id):
        domain = reg.entity_id.split(".")[0]
        state = hass.states.get(reg.entity_id)
        attrs = dict(state.attributes) if state is not None else {}
        out[reg.entity_id] = {
            "unique_id": reg.unique_id.replace(entry.entry_id, "<entry>"),
            "translation_key": reg.translation_key,
            "name": reg.original_name,
            "has_entity_name": reg.has_entity_name,
            "unit": reg.unit_of_measurement,
            "device_class": reg.original_device_class,
            "state_class": (reg.capabilities or {}).get("state_class"),
            "category": reg.entity_category.value if reg.entity_category else None,
            "enabled": reg.disabled_by is None,
            "icon": _shown_icon(icons, domain, reg),
            "attributes": sorted(k for k in attrs if k not in _OWN_FIELDS),
        }
    return out


# ── The three installs ─────────────────────────────────────────────────────

def _pair(n):
    return {"type": "battery",
            "stat_energy_from": f"sensor.verto{n}_discharge_energy",
            "stat_energy_to": f"sensor.verto{n}_charge_energy",
            "power_config": {"stat_rate_from": f"sensor.verto{n}_discharge_power",
                             "stat_rate_to": f"sensor.verto{n}_charge_power"}}


_TWO_BATTERIES = {
    "energy_sources": [
        {"type": "solar", "stat_energy_from": "sensor.pv_energy",
         "stat_rate": "sensor.pv_power"},
        {"type": "grid", "flow_from": [{"stat_energy_from": "sensor.grid_import"}],
         "flow_to": [{"stat_energy_to": "sensor.grid_export"}],
         "stat_rate": "sensor.grid_power"},
        _pair(1), _pair(2),
    ],
    "device_consumption": [],
}
_TWO_BATTERY_STATES = {
    "sensor.verto1_charge_power": "800", "sensor.verto1_discharge_power": "0",
    "sensor.verto2_charge_power": "0", "sensor.verto2_discharge_power": "300",
    "sensor.pv_power": "3000", "sensor.grid_power": "0",
}
_TWO_BATTERY_DATA = {
    "grid_power_sensor": "sensor.grid_power",
    "solar_power_sensor": "sensor.pv_power",
    "min_solar_power": 1000, "peak_load": 6000, "update_interval": 30,
    "electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
}


async def _start(hass, entry, more_data=None):
    entry.add_to_hass(hass)
    if more_data:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, **more_data})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    dumped = dump_entities(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    return dumped


def _one_line_per_entity(saved: dict) -> str:
    """The list as JSON a person can read in a diff: one entity, one line."""
    installs = []
    for name in sorted(saved):
        rows = ",\n".join(
            f"  {json.dumps(eid)}: "
            f"{json.dumps(saved[name][eid], sort_keys=True, ensure_ascii=False)}"
            for eid in sorted(saved[name]))
        installs.append(f" {json.dumps(name)}: {{\n{rows}\n }}")
    return "{\n" + ",\n".join(installs) + "\n}\n"


def _check(name: str, dumped: dict) -> None:
    target = os.environ.get("SEM_1523_WRITE")
    if target:      # one worker only: three tests write one file
        target = Path(target)
        saved = (json.loads(target.read_text(encoding="utf-8"))
                 if target.exists() else {})
        saved[name] = dumped
        target.write_text(_one_line_per_entity(saved), encoding="utf-8")
        return
    want = json.loads(FIXTURE.read_text(encoding="utf-8"))[name]
    assert sorted(dumped) == sorted(want), (
        f"entities added: {sorted(set(dumped) - set(want))}, "
        f"gone: {sorted(set(want) - set(dumped))}")
    wrong = {eid: {k: (want[eid][k], v) for k, v in fields.items()
                   if want[eid].get(k) != v}
             for eid, fields in dumped.items() if fields != want[eid]}
    assert not wrong, json.dumps(wrong, indent=1, default=str)[:6000]


def _every_part_present(monkeypatch) -> None:
    """Make each platform build the entities of every part (heat pump,
    forecast, tariff …), found on this install or not."""
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module, Presence,
    )
    for platform in ("sensor", "binary_sensor", "number", "switch", "select", "button"):
        monkeypatch.setattr(
            f"custom_components.solar_energy_management.{platform}.presence_of",
            lambda _coordinator: {m: Presence.PRESENT for m in Module})


@pytest.mark.asyncio
async def test_an_install_with_every_part_keeps_every_entity(
        hass, sem_config_entry, enable_custom_integrations, monkeypatch):
    """One charger, one battery, a house meter, and every part present."""
    _every_part_present(monkeypatch)
    dumped = await _start(hass, sem_config_entry,
                          {"house_power_sensor": "sensor.test_house_power"})
    _check("every_part", dumped)


@pytest.mark.asyncio
async def test_two_chargers_keep_every_entity(
        hass, sem_multi_wallbox_config_entry, enable_custom_integrations):
    dumped = await _start(hass, sem_multi_wallbox_config_entry)
    _check("two_chargers", dumped)


def two_battery_entry(hass, monkeypatch):
    """An entry for a home whose Energy dashboard names two batteries."""
    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.ha_energy_reader import _parse_prefs
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

    for eid, state in _TWO_BATTERY_STATES.items():
        hass.states.async_set(eid, state, {"unit_of_measurement": "W"})
    monkeypatch.setattr(
        f"{COORDINATOR_MODULE}.read_energy_dashboard_config_outcome",
        AsyncMock(return_value=(
            _parse_prefs(MagicMock(), _TWO_BATTERIES, quiet=True), True)))
    return MockConfigEntry(domain=DOMAIN, version=12, minor_version=1,
                           data=dict(_TWO_BATTERY_DATA), options={},
                           title="SEM two batteries")


@pytest.mark.asyncio
async def test_two_batteries_keep_every_entity(
        hass, enable_custom_integrations, monkeypatch):
    dumped = await _start(hass, two_battery_entry(hass, monkeypatch))
    assert "select.sem_battery_b1_mode" in dumped
    assert "number.sem_battery_b2_reserve_soc" in dumped
    _check("two_batteries", dumped)


def test_the_list_covers_every_entity_sem_can_build():
    """A description that no install above builds would be compared with
    nothing."""
    from custom_components.solar_energy_management.binary_sensor import BINARY_SENSOR_TYPES
    from custom_components.solar_energy_management.button import BUTTONS
    from custom_components.solar_energy_management.number import NUMBER_TYPES
    from custom_components.solar_energy_management.select import SELECT_TYPES
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    from custom_components.solar_energy_management.switch import SWITCH_TYPES

    saved = json.loads(FIXTURE.read_text(encoding="utf-8"))
    built = set().union(*(set(v) for v in saved.values()))
    missing = [
        f"{domain}.sem_{d.key}"
        for domain, descriptions in (
            ("sensor", SENSOR_TYPES), ("number", NUMBER_TYPES),
            ("switch", SWITCH_TYPES), ("binary_sensor", BINARY_SENSOR_TYPES),
            ("button", BUTTONS), ("select", SELECT_TYPES))
        for d in descriptions if f"{domain}.sem_{d.key}" not in built
    ]
    assert not missing, missing
