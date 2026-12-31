"""#1547 — SEM's heat pump entities sit on a heat pump device.

One device per configured unit, named as the unit is. The thirteen flat
``heat_pump_*`` entities describe the primary unit (id ``heat_pump``); a
further unit has one entity of its own, the cost on its own tariff
(``daily_tariff_cost_<id>``). No heat pump, no device. Entity ids and
unique ids are the ones an install already has.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.utils.device_info import (
    device_info_for_key,
    heat_pump_id_for_key,
)
from custom_components.solar_energy_management.utils.device_sweep import (
    stale_device_ids,
)

ROOT = Path(__file__).resolve().parents[1]
SEM = {(DOMAIN, "sem")}
PRIMARY = {(DOMAIN, "heat_pump_heat_pump")}

#: Every entity that moves, with the unique id it has on develop. The
#: entity id is ``<platform>.<unique id>``.
MOVED = {
    "sensor": (
        "heat_pump_cost_of_heat", "heat_pump_mode", "heat_pump_sg_ready_state",
        "heat_pump_registration_status", "heat_pump_energy_today",
        "heat_pump_energy_month", "heat_pump_energy_year",
        "heat_pump_energy_total", "heat_pump_energy_shifted_today",
    ),
    "number": ("heat_pump_boost_offset", "heat_pump_cop"),
    "binary_sensor": ("heat_pump_solar_boost", "heat_pump_registered"),
}
#: How each platform forms its unique id; it must never change.
UNIQUE_ID = {"sensor": "sem_{key}", "binary_sensor": "sem_{key}",
             "number": "{entry}_{key}"}
MOVED_KEYS = tuple(key for keys in MOVED.values() for key in keys)

#: Entities with "heat" in the key that stay on the SEM device, each with
#: its reason. A new one must be placed on purpose: add it here or to MOVED.
LEFT_ON_SEM: dict[str, str] = {}

#: What stays where it is although it is about heat: hot water is its own
#: part, and a load's tariff cost belongs to no heat pump.
NOT_A_HEAT_PUMP = (
    "hot_water_solar_target", "legionella_target_temp",
    "legionella_interval_hours", "daily_tariff_cost_boiler",
    "daily_tariff_cost_hot_water", "daily_tariff_cost_", "heat_pump",
    "heat_pump_", "heat_pump_power", "heat_pump_modes", "xheat_pump_mode",
    "heat_pump_mode_2", "battery_power", "solar_power", "charging_state",
)

#: How each language writes the device's word inside a longer name, in
#: lower case: the part that survives its cases and compounds.
DEVICE_WORD = {
    "en": "heat pump", "cs": "čerpadl", "da": "varmepumpe", "de": "wärmepumpe",
    "es": "bomba", "fi": "lämpöpump", "fr": "pompe", "hu": "hőszivatty",
    "it": "pompa", "nb": "varmepumpe", "nl": "warmtepomp", "pl": "pomp",
    "pt": "bomba", "ro": "pomp", "sv": "värmepump", "zh-Hans": "热泵",
}

WIRING = {
    "heat_pump_relay1_entity": "switch.hp_relay",
    "heat_pump_relay2_entity": "switch.hp_relay_b",
}


class Coordinator:
    """What ``device_info_for_key`` reads, and nothing more."""

    def __init__(self, config=None, language=None):
        self.hass = (SimpleNamespace(config=SimpleNamespace(language=language))
                     if language else object())
        self.device_info = {"identifiers": SEM, "name": "SEM"}
        self.config = config if config is not None else dict(WIRING)


# ── which key goes where ───────────────────────────────────────────────────

def test_every_heat_pump_entity_is_on_the_heat_pump_device():
    coordinator = Coordinator()
    for key in MOVED_KEYS:
        info = device_info_for_key(coordinator, key)
        assert info["identifiers"] == PRIMARY, key
        assert info["model"] == "Heat Pump", key
        assert heat_pump_id_for_key(coordinator, key) == "heat_pump", key


def test_a_home_without_a_heat_pump_keeps_them_on_sem():
    """Nothing wired, or only empty settings: no unit, so no device."""
    for config in ({}, {"heat_pump_cop": 3.0, "heat_pump_boost_offset": 2.0},
                   {"heat_pumps": []}, {"heat_pump_relay1_entity": ""}):
        coordinator = Coordinator(config)
        for key in (*MOVED_KEYS, "daily_tariff_cost_heat_pump"):
            assert device_info_for_key(coordinator, key) is coordinator.device_info, (
                config, key)
            assert heat_pump_id_for_key(coordinator, key) is None, (config, key)


def test_a_test_double_without_a_configuration_stays_on_sem():
    coordinator = SimpleNamespace(device_info={"identifiers": SEM})
    assert device_info_for_key(coordinator, "heat_pump_mode") is coordinator.device_info


def test_only_listed_keys_move_never_a_prefix():
    coordinator = Coordinator()
    for key in NOT_A_HEAT_PUMP:
        assert heat_pump_id_for_key(coordinator, key) is None, key
        assert device_info_for_key(coordinator, key)["identifiers"] != PRIMARY, key


def test_every_entity_with_heat_in_its_key_is_placed_on_purpose():
    from custom_components.solar_energy_management.binary_sensor import BINARY_SENSOR_TYPES
    from custom_components.solar_energy_management.button import BUTTONS
    from custom_components.solar_energy_management.number import NUMBER_TYPES
    from custom_components.solar_energy_management.select import SELECT_TYPES
    from custom_components.solar_energy_management.sensor import SENSOR_TYPES
    from custom_components.solar_energy_management.switch import SWITCH_TYPES

    built = {
        (platform, d.key)
        for platform, descriptions in (
            ("sensor", SENSOR_TYPES), ("number", NUMBER_TYPES),
            ("switch", SWITCH_TYPES), ("binary_sensor", BINARY_SENSOR_TYPES),
            ("button", BUTTONS), ("select", SELECT_TYPES))
        for d in descriptions if "heat" in d.key or "sg_ready" in d.key
    }
    moved = {(platform, key) for platform, keys in MOVED.items() for key in keys}
    assert built - moved == {(p, k) for p, k in built if k in LEFT_ON_SEM}
    assert moved <= built, moved - built
    coordinator = Coordinator()
    for _platform, key in built:
        on_device = device_info_for_key(coordinator, key)["identifiers"] == PRIMARY
        assert on_device == (key not in LEFT_ON_SEM), key


# ── one device per unit ────────────────────────────────────────────────────

ODD_UNITS = {
    **WIRING,
    "heat_pump_name": "Cellar pump",
    "heat_pumps": [
        {"id": "a", "name": "Annex", "heat_pump_climate_entity": "climate.a"},
        {"id": "a_taper", "heat_pump_climate_entity": "climate.b"},
        {"id": "a_energy_today", "name": "Heat Pump 4",
         "heat_pump_climate_entity": "climate.c"},
    ],
}


def test_each_unit_owns_its_tariff_cost_and_nothing_of_another_unit():
    coordinator = Coordinator(ODD_UNITS)
    for unit in ("heat_pump", "a", "a_taper", "a_energy_today"):
        key = f"daily_tariff_cost_{unit}"
        assert heat_pump_id_for_key(coordinator, key) == unit
        assert device_info_for_key(coordinator, key)["identifiers"] == {
            (DOMAIN, f"heat_pump_{unit}")}
    # a load next to them, and ids that only begin or end like a unit's
    for key in ("daily_tariff_cost_boiler", "daily_tariff_cost_a_tape",
                "daily_tariff_cost_a_taper_2", "daily_tariff_cost_b_a",
                "daily_tariff_cost_energy_today", "a_taper", "a_energy_today"):
        assert heat_pump_id_for_key(coordinator, key) is None, key
        assert device_info_for_key(coordinator, key) is coordinator.device_info, key
    # the flat keys are the primary unit's, whatever the other ids look like
    assert device_info_for_key(
        coordinator, "heat_pump_energy_today")["identifiers"] == PRIMARY


def test_the_device_is_named_as_the_unit_is():
    coordinator = Coordinator(ODD_UNITS)
    names = {
        unit: device_info_for_key(coordinator, f"daily_tariff_cost_{unit}")["name"]
        for unit in ("heat_pump", "a", "a_taper", "a_energy_today")
    }
    assert names == {
        "heat_pump": "Cellar pump", "a": "Annex",
        "a_taper": "Heat pump 3", "a_energy_today": "Heat pump 4",
    }


def test_an_unnamed_unit_gets_the_word_of_the_language():
    words = json.loads(
        (ROOT / "dashboard/translations.json").read_text(encoding="utf-8"))
    for language, texts in words.items():
        coordinator = Coordinator(
            {**WIRING, "heat_pumps": [{"heat_pump_climate_entity": "climate.b"}]},
            language=language)
        word = texts["device_heat_pump"]
        assert device_info_for_key(coordinator, "heat_pump_mode")["name"] == word
        assert device_info_for_key(
            coordinator, "daily_tariff_cost_heat_pump_2")["name"] == f"{word} 2"


def test_a_passed_unit_id_is_used_only_when_that_unit_is_configured():
    coordinator = Coordinator(ODD_UNITS)
    info = device_info_for_key(coordinator, "anything", heat_pump_id="a")
    assert info["identifiers"] == {(DOMAIN, "heat_pump_a")}
    gone = device_info_for_key(coordinator, "anything", heat_pump_id="left")
    assert gone is coordinator.device_info


def test_a_new_heat_pump_device_starts_in_the_sem_devices_area(hass):
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    coordinator = Coordinator()
    coordinator.hass = hass
    coordinator.config_entry = entry
    sem = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers=SEM, name="SEM")
    assert "suggested_area" not in device_info_for_key(coordinator, "heat_pump_mode")

    area = ar.async_get(hass).async_create("Cellar")
    dr.async_get(hass).async_update_device(sem.id, area_id=area.id)
    info = device_info_for_key(coordinator, "heat_pump_mode")
    assert info["suggested_area"] == "Cellar"
    made = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **info)
    assert made.area_id == area.id


# ── the names ──────────────────────────────────────────────────────────────

def _language_files():
    return [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]


def _names(path: Path) -> dict[tuple[str, str], str]:
    entity = json.loads(path.read_text(encoding="utf-8"))["entity"]
    names = {(platform, key): entity[platform][key]["name"]
             for platform, keys in MOVED.items() for key in keys}
    names["sensor", "heat_pump_tariff_cost"] = (
        entity["sensor"]["heat_pump_tariff_cost"]["name"])
    return names


def test_no_name_repeats_the_device_in_any_language():
    """The device is called Heat pump, so the entity is Mode."""
    words = json.loads(
        (ROOT / "dashboard/translations.json").read_text(encoding="utf-8"))
    files = _language_files()
    assert {p.stem for p in files} == {"strings", *DEVICE_WORD}
    for path in files:
        language = "en" if path.stem == "strings" else path.stem
        texts = words.get(language) or words[language.split("-")[0]]
        device = texts["device_heat_pump"].lower()
        assert DEVICE_WORD[language] in device, language
        for where, name in _names(path).items():
            assert name.strip() == name and name, (path.name, where)
            assert device not in name.lower(), (path.name, where, name)
            assert DEVICE_WORD[language] not in name.lower(), (path.name, where, name)
            assert "{" not in name, (path.name, where, name)


def test_no_two_entities_of_the_device_share_a_name():
    for path in _language_files():
        names = _names(path)
        for platform in MOVED:
            shown = [n.lower() for (p, _), n in names.items() if p == platform]
            assert len(set(shown)) == len(shown), (path.name, platform, shown)


def test_strings_and_english_agree():
    assert _names(ROOT / "strings.json") == _names(ROOT / "translations" / "en.json")


# ── the sweep ──────────────────────────────────────────────────────────────

def _device(device_id, identifier, entities=None):
    return SimpleNamespace(id=device_id, identifiers={(DOMAIN, identifier)},
                           entities=entities or {})


def test_a_heat_pump_device_with_nothing_on_it_is_removed():
    devices = [
        _device("old", "heat_pump_heat_pump"),
        _device("old_unit", "heat_pump_a"),
        _device("live", "heat_pump_heat_pump_2", {"sensor.sem_x": object()}),
        _device("sem", "sem"),
    ]
    assert stale_device_ids(devices, set(), set()) == {"old", "old_unit"}


# ── a real setup ───────────────────────────────────────────────────────────

def _device_of(hass, entity_id):
    reg = er.async_get(hass).async_get(entity_id)
    assert reg is not None, entity_id
    assert reg.device_id, entity_id
    return dr.async_get(hass).async_get(reg.device_id)


def _heat_pump_devices(hass, entry):
    return {
        next(iter(d.identifiers))[1]: d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if next(iter(d.identifiers))[1].startswith("heat_pump")
    }


async def _setup(hass, entry, options):
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _unload(hass, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _seed(hass):
    from .test_services_real import _seed_sem_input_sensors
    _seed_sem_input_sensors(hass)
    for eid in ("switch.hp_relay", "switch.hp_relay_b", "switch.hp2_relay",
                "switch.hp2_relay_b", "switch.hp3_relay", "switch.hp3_relay_b",
                "switch.hp4_relay", "switch.hp4_relay_b"):
        hass.states.async_set(eid, "off")


def _unit(n, **more):
    return {"heat_pump_relay1_entity": f"switch.hp{n}_relay",
            "heat_pump_relay2_entity": f"switch.hp{n}_relay_b", **more}


@pytest.mark.asyncio
async def test_a_real_setup_puts_each_entity_on_its_units_device(
        sem_real_hass, sem_config_entry):
    hass, entry = sem_real_hass, sem_config_entry
    _seed(hass)
    entry.add_to_hass(hass)
    base = dict(entry.options)
    await _setup(hass, entry, {
        **base, **WIRING, "heat_pump_tariff_rate": 0.21,
        "heat_pumps": [
            _unit(2, id="a", name="Annex", heat_pump_tariff_rate=0.19),
            _unit(3, id="a_taper", heat_pump_tariff_rate=0.18),
            _unit(4),                       # no own tariff: no entity
        ],
    })

    registry = er.async_get(hass)
    # the ids an install already has: the list written before any grouping
    from .test_1523_entity_contract import FIXTURE
    saved = json.loads(FIXTURE.read_text(encoding="utf-8"))["every_part"]
    for platform, keys in MOVED.items():
        for key in keys:
            reg = registry.async_get(f"{platform}.sem_{key}")
            assert reg is not None, key
            assert reg.unique_id == saved[reg.entity_id]["unique_id"].replace(
                "<entry>", entry.entry_id), key
            assert reg.unique_id == UNIQUE_ID[platform].format(
                entry=entry.entry_id, key=key), key
            assert _device_of(hass, reg.entity_id).identifiers == PRIMARY, key
    for unit in ("heat_pump", "a", "a_taper"):
        reg = registry.async_get(f"sensor.sem_daily_tariff_cost_{unit}")
        assert reg is not None, unit
        assert reg.unique_id == f"sem_daily_tariff_cost_{unit}"
        assert reg.translation_key == "heat_pump_tariff_cost"
        assert _device_of(hass, reg.entity_id).identifiers == {
            (DOMAIN, f"heat_pump_{unit}")}

    devices = _heat_pump_devices(hass, entry)
    assert sorted(devices) == ["heat_pump_a", "heat_pump_a_taper",
                               "heat_pump_heat_pump"]
    assert {k: d.name for k, d in devices.items()} == {
        "heat_pump_heat_pump": "Heat pump", "heat_pump_a": "Annex",
        "heat_pump_a_taper": "Heat pump 3"}
    # each device holds its own entities and no other
    for identifier, device in devices.items():
        held = {e.entity_id for e in er.async_entries_for_device(
            registry, device.id, include_disabled_entities=True)}
        unit = identifier[len("heat_pump_"):]
        want = {f"sensor.sem_daily_tariff_cost_{unit}"}
        if unit == "heat_pump":
            want |= {f"{p}.sem_{k}" for p, keys in MOVED.items() for k in keys}
        assert held == want, identifier
        assert device.entry_type is dr.DeviceEntryType.SERVICE
    # the shown name: the device in front, its word once
    state = hass.states.get("sensor.sem_heat_pump_mode")
    assert state is not None and state.attributes["friendly_name"] == "Heat pump Mode"
    cost = hass.states.get("sensor.sem_daily_tariff_cost_a")
    assert cost is not None and cost.attributes["friendly_name"] == "Annex Tariff cost today"
    # hot water and SEM's own entities did not move
    assert _device_of(hass, "sensor.sem_charging_state").identifiers == SEM

    # one unit loses its tariff, another leaves: their devices go
    await _unload(hass, entry)
    await _setup(hass, entry, {
        **base, **WIRING, "heat_pump_tariff_rate": 0.21,
        "heat_pumps": [_unit(2, id="a", name="Annex")],
    })
    assert sorted(_heat_pump_devices(hass, entry)) == ["heat_pump_heat_pump"]
    assert registry.async_get("sensor.sem_daily_tariff_cost_a") is None

    # the heat pump leaves: nothing of it stays
    await _unload(hass, entry)
    await _setup(hass, entry, base)
    assert _heat_pump_devices(hass, entry) == {}
    assert registry.async_get("sensor.sem_heat_pump_mode") is None
    await _unload(hass, entry)


@pytest.mark.asyncio
async def test_a_home_without_a_heat_pump_gets_no_device(
        sem_real_hass, sem_config_entry, monkeypatch):
    """Even when every entity is built, nothing moves without a unit."""
    from .test_1523_entity_contract import _every_part_present

    hass, entry = sem_real_hass, sem_config_entry
    _seed(hass)
    _every_part_present(monkeypatch)
    entry.add_to_hass(hass)
    await _setup(hass, entry, dict(entry.options))

    assert _heat_pump_devices(hass, entry) == {}
    for platform, keys in MOVED.items():
        for key in keys:
            assert _device_of(hass, f"{platform}.sem_{key}").identifiers == SEM, key
    await _unload(hass, entry)


@pytest.mark.asyncio
async def test_a_heat_pump_added_later_lands_in_sems_room(
        sem_real_hass, sem_config_entry):
    hass, entry = sem_real_hass, sem_config_entry
    _seed(hass)
    entry.add_to_hass(hass)
    base = dict(entry.options)
    await _setup(hass, entry, base)
    sem = dr.async_get(hass).async_get_device(identifiers=SEM)
    area = ar.async_get(hass).async_create("Cellar")
    dr.async_get(hass).async_update_device(sem.id, area_id=area.id)

    await _unload(hass, entry)
    await _setup(hass, entry, {**base, **WIRING})
    device = _device_of(hass, "sensor.sem_heat_pump_mode")
    assert device.identifiers == PRIMARY
    assert device.area_id == area.id
    await _unload(hass, entry)
