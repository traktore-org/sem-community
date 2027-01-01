"""#1602 — Home Assistant 2027.1 stores its Energy settings in a new layout.

Since 2027.1.0b0 the settings are in storage version 2: ``energy_sources`` is
``sources`` (each source with a ``resource`` and a new ``type``, and
``rate_config`` for ``power_config``), and the ``device_consumption*`` lists
are one ``devices`` list. SEM read only the old layout: it logged
"unrecognised Energy Dashboard layout" and fell back to its own sensor
picks. On the reporter's home a charge-only battery sensor then read 0 W
while two batteries gave 880 W. SEM's Energy setup read no source at all
(so it offered to add a second solar, grid and battery), and its write used
the old keys, which 2027.1's manager drops without a word.

The new layout is made here by Home Assistant 2027.1.0b0's own migration
step, copied below, so the test does not lean on SEM's converter.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import sys
import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management import energy_layout
from custom_components.solar_energy_management.ha_energy_reader import (
    _parse_prefs,
    battery_units,
    read_energy_dashboard_config_outcome,
)

# ── Home Assistant 2027.1.0b0, copied ────────────────────────────────────
# homeassistant/components/energy/const.py
_HA_LEGACY_SOURCE_TYPES = {
    "grid": ("electricity", "meter"),
    "solar": ("electricity", "production"),
    "battery": ("electricity", "storage"),
    "home": ("electricity", "home"),
    "gas": ("gas", "meter"),
    "water": ("water", "meter"),
    "heat": ("heat", "meter"),
}
_HA_LEGACY_DEVICE_CONSUMPTION_KEYS = {
    "device_consumption": "electricity",
    "device_consumption_gas": "gas",
    "device_consumption_water": "water",
    "device_consumption_heat": "heat",
}
_HA_LEGACY_FIXED_COST_TYPES = {"grid": "electricity"}


# homeassistant/components/energy/data.py: source_from_legacy
def _ha_source_from_legacy(source: dict[str, Any]) -> dict[str, Any]:
    resource, source_type = _HA_LEGACY_SOURCE_TYPES[source["type"]]
    migrated = {**source, "resource": resource, "type": source_type}
    if "power_config" in migrated:
        migrated["rate_config"] = migrated.pop("power_config")
    return migrated


# homeassistant/components/energy/data.py: source_to_legacy
def _ha_source_to_legacy(source: dict[str, Any]) -> dict[str, Any] | None:
    to_legacy = {pair: t for t, pair in _HA_LEGACY_SOURCE_TYPES.items()}
    legacy_type = to_legacy.get((source["resource"], source["type"]))
    if legacy_type is None:
        return None
    legacy = {key: value for key, value in source.items() if key != "resource"}
    legacy["type"] = legacy_type
    if "rate_config" in legacy:
        legacy["power_config"] = legacy.pop("rate_config")
    return legacy


# homeassistant/components/energy/data.py: _EnergyPreferencesStore.
# _async_migrate_func, the ``old_major_version < 2`` step
def _ha_migrate_to_v2(old_data: dict[str, Any]) -> dict[str, Any]:
    data = copy.deepcopy(old_data)
    data["sources"] = [
        _ha_source_from_legacy(source) for source in data.pop("energy_sources", [])
    ]
    data["devices"] = [
        {"resource": resource, **device}
        for key, resource in _HA_LEGACY_DEVICE_CONSUMPTION_KEYS.items()
        for device in data.pop(key, [])
    ]
    for fixed_cost in data.setdefault("fixed_costs", []):
        fixed_cost_type = fixed_cost.pop("type")
        fixed_cost["resource"] = _HA_LEGACY_FIXED_COST_TYPES.get(
            fixed_cost_type, fixed_cost_type
        )
    return data


# ── a home like the reporter's ───────────────────────────────────────────

def _v1_home() -> dict[str, Any]:
    """Two grid sensors, solar, two batteries each with its own power
    sensor, a whole-home meter, a car charger and a water and gas device."""
    return {
        "energy_sources": [
            {"type": "grid", "stat_energy_from": "sensor.p1_import",
             "stat_energy_to": "sensor.p1_export", "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 0.30,
             "stat_compensation": None, "entity_energy_price_export": None,
             "number_energy_price_export": 0.07,
             "stat_rate": "sensor.energy_grid_power",
             "power_config": {"stat_rate_from": "sensor.p1_import_w",
                              "stat_rate_to": "sensor.p1_export_w"}},
            {"type": "solar", "stat_energy_from": "sensor.pv_kwh",
             "stat_rate": "sensor.pv_w", "config_entry_solar_forecast": None},
            {"type": "battery", "name": "Sessy 1",
             "stat_energy_from": "sensor.sessy1_out",
             "stat_energy_to": "sensor.sessy1_in",
             "stat_rate": "sensor.sessy1_power",
             "power_config": {"stat_rate": "sensor.sessy1_power"},
             "stat_soc": "sensor.sessy1_soc", "capacity": 5.0},
            {"type": "battery", "name": "Sessy 2",
             "stat_energy_from": "sensor.sessy2_out",
             "stat_energy_to": "sensor.sessy2_in",
             "stat_rate": "sensor.sessy2_power_inverted",
             "power_config": {"stat_rate_inverted": "sensor.sessy2_power"},
             "stat_soc": "sensor.sessy2_soc", "capacity": 5.0},
            {"type": "home", "stat_energy_to": "sensor.panel_kwh",
             "stat_rate": "sensor.panel_w"},
            {"type": "gas", "stat_energy_from": "sensor.gas", "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 1.2},
        ],
        "device_consumption": [
            {"stat_consumption": "sensor.wallbox_energy", "name": "Wallbox",
             "stat_rate": "sensor.wallbox_power"},
            {"stat_consumption": "sensor.fridge_energy", "name": "Fridge"}],
        "device_consumption_water": [{"stat_consumption": "sensor.tap_water"}],
        "device_consumption_gas": [],
        "device_consumption_heat": [],
        "fixed_costs": [{"id": "standing", "type": "grid", "name": "Standing",
                         "number_amount": 0.5, "entity_amount": None,
                         "period": "day"}],
    }


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.states.get.return_value = None
    hass.states.async_all = MagicMock(return_value=[])
    return hass


def _read(prefs: dict[str, Any]) -> dict[str, Any]:
    return dataclasses.asdict(_parse_prefs(_hass(), copy.deepcopy(prefs), quiet=True))


# ── the tables are Home Assistant's ──────────────────────────────────────

def test_the_tables_are_home_assistants():
    assert energy_layout.LEGACY_SOURCE_TYPES == _HA_LEGACY_SOURCE_TYPES
    assert energy_layout.LEGACY_DEVICE_KEYS == _HA_LEGACY_DEVICE_CONSUMPTION_KEYS


def test_the_home_is_migrated_for_real():
    """The test input really is the new layout, not the old one renamed."""
    v2 = _ha_migrate_to_v2(_v1_home())
    assert set(v2) == {"sources", "devices", "fixed_costs"}
    assert [s["type"] for s in v2["sources"]] == [
        "meter", "production", "storage", "storage", "home", "meter"]
    assert all("power_config" not in s for s in v2["sources"])
    assert v2["sources"][2]["rate_config"] == {"stat_rate": "sensor.sessy1_power"}
    assert [d["resource"] for d in v2["devices"]] == [
        "electricity", "electricity", "water"]


# ── the reader ───────────────────────────────────────────────────────────

def test_the_new_layout_reads_as_the_old_one():
    old = _read(_v1_home())
    new = _read(_ha_migrate_to_v2(_v1_home()))
    assert new == old
    # and it is a real reading, not two empty ones
    assert old["has_solar"] and old["has_grid"] and old["has_battery"]


def test_two_batteries_each_keep_their_power_sensor():
    """The reporter's home: each battery's own sensor, no fallback."""
    config = _parse_prefs(_hass(), _ha_migrate_to_v2(_v1_home()), quiet=True)
    assert battery_units(config) == ["sensor.sessy1_power", "sensor.sessy2_power"]
    assert config.grid_power_from == "sensor.p1_import_w"
    assert config.grid_power_to == "sensor.p1_export_w"
    assert config.solar_power == "sensor.pv_w"
    assert config.home_meter_power == "sensor.panel_w"
    assert [d["stat_consumption"] for d in config.device_consumption] == [
        "sensor.wallbox_energy", "sensor.fridge_energy"]


def test_each_source_reads_back_as_home_assistant_gives_it():
    v2 = _ha_migrate_to_v2(_v1_home())
    legacy = energy_layout.legacy_prefs(v2)
    assert legacy["energy_sources"] == [_ha_source_to_legacy(s) for s in v2["sources"]]
    assert legacy["energy_sources"] == _v1_home()["energy_sources"]
    for key in _HA_LEGACY_DEVICE_CONSUMPTION_KEYS:
        assert legacy[key] == _v1_home()[key], key


def test_a_source_of_a_resource_sem_does_not_know_is_left_out():
    v2 = _ha_migrate_to_v2(_v1_home())
    v2["sources"].insert(0, {"resource": "hydrogen", "type": "meter",
                             "stat_energy_from": "sensor.h2"})
    v2["devices"].insert(0, {"resource": "hydrogen",
                             "stat_consumption": "sensor.h2_oven"})
    assert _read(v2) == _read(_v1_home())


def test_both_layouts_in_one_answer_read_by_the_old_keys():
    both = {**_ha_migrate_to_v2(_v1_home()), **_v1_home()}
    assert energy_layout.is_v2(both) is False
    assert _read(both) == _read(_v1_home())


@pytest.mark.parametrize("broken", [
    {"sources": {}, "devices": []},
    {"sources": [], "devices": {}},
    {"sources": None},
    # a damaged battery is "could not read", never "no battery" (#923)
    {"sources": [{"type": "storage", "stat_energy_from": "sensor.out",
                  "stat_energy_to": "sensor.in"}], "devices": []},
    {"sources": [{"resource": "electricity", "stat_energy_from": "sensor.out"}],
     "devices": []},
    {"sources": ["sensor.pv"], "devices": []},
    {"sources": [], "devices": [{"stat_consumption": "sensor.box"}]},
    {"sources": [], "devices": ["sensor.box"]},
])
def test_new_layout_without_lists_is_unrecognised(broken):
    with pytest.raises(ValueError, match="unrecognised Energy Dashboard layout"):
        _parse_prefs(_hass(), broken, quiet=True)


# -- through the real read path: HA's manager, then the file --

def _file_hass(tmp_path, components=()):
    hass = _hass()
    hass.config.config_dir = str(tmp_path)
    hass.config.components = set(components)

    async def _executor(func, *args):
        return func(*args)

    hass.async_add_executor_job = _executor
    return hass


def _write(tmp_path, version, data):
    (tmp_path / ".storage").mkdir(exist_ok=True)
    (tmp_path / ".storage" / "energy").write_text(json.dumps(
        {"version": version, "minor_version": 1, "key": "energy", "data": data}),
        encoding="utf-8")


@pytest.mark.asyncio
async def test_the_energy_manager_in_the_new_layout_answers(tmp_path, monkeypatch, caplog):
    from homeassistant.components.energy import data as energy_data

    async def _manager(hass):
        return SimpleNamespace(data=_ha_migrate_to_v2(_v1_home()))

    monkeypatch.setattr(energy_data, "async_get_manager", _manager)
    config, answered = await read_energy_dashboard_config_outcome(
        _file_hass(tmp_path, {"energy"}))
    assert answered is True and config is not None
    assert dataclasses.asdict(config) == _read(_v1_home())
    assert "unrecognised" not in caplog.text


@pytest.mark.asyncio
async def test_a_version_2_file_is_read(tmp_path):
    _write(tmp_path, 2, _ha_migrate_to_v2(_v1_home()))
    config, answered = await read_energy_dashboard_config_outcome(_file_hass(tmp_path))
    assert answered is True and config is not None
    assert dataclasses.asdict(config) == _read(_v1_home())


@pytest.mark.asyncio
async def test_a_version_1_file_still_reads(tmp_path):
    _write(tmp_path, 1, _v1_home())
    config, answered = await read_energy_dashboard_config_outcome(_file_hass(tmp_path))
    assert answered is True and config is not None
    assert dataclasses.asdict(config) == _read(_v1_home())


@pytest.mark.asyncio
@pytest.mark.parametrize("version,layout", [(2, "old"), (1, "new"), (3, "new")])
async def test_a_file_whose_version_and_layout_disagree_is_unanswered(
        tmp_path, version, layout):
    _write(tmp_path, version,
           _v1_home() if layout == "old" else _ha_migrate_to_v2(_v1_home()))
    assert await read_energy_dashboard_config_outcome(
        _file_hass(tmp_path)) == (None, False)


# ── Energy setup: what SEM adds to the Energy settings ───────────────────
# It runs in a real Home Assistant (2026.12 on CI, old layout). Home
# Assistant 2027.1's manager is stood in for by the class below, its update
# copied; its rules are 2026.12's own, fed through Home Assistant's copied
# conversion, so each entry SEM writes is checked by real rules.

from custom_components.solar_energy_management import energy_setup as es  # noqa: E402

PV_KWH = "sensor.pv_total_energy"
PV_W = "sensor.pv_power"
IMPORT_KWH = "sensor.meter_import_energy"
EXPORT_KWH = "sensor.meter_export_energy"
CHARGE_KWH = "sensor.store_charged_energy"
DISCHARGE_KWH = "sensor.store_discharged_energy"
SOC = "sensor.store_charge_level"
BOX_KWH = "sensor.box_total_energy"
BOX_W = "sensor.box_power"


class _Manager2027:
    """Home Assistant 2027.1.0b0's ``EnergyManager`` as SEM meets it:
    ``async_update`` copied, with its ``_process_source_rate``."""

    def __init__(self, data: dict[str, Any] | None) -> None:
        self.data = data
        self.updates: list[dict[str, Any]] = []

    @staticmethod
    def _rate(source: dict[str, Any]) -> dict[str, Any]:
        if (config := source.get("rate_config")) is None:
            return source
        stat_rate = (config["stat_rate"] if "stat_rate" in config
                     else "sensor.energy_made_power")
        return {**source, "stat_rate": stat_rate}

    async def async_update(self, update: dict[str, Any]) -> None:
        self.updates.append(update)
        if self.data is None:
            data: dict[str, Any] = {"sources": [], "devices": [], "fixed_costs": []}
        else:
            data = self.data.copy()
        if "sources" in update:
            data["sources"] = [self._rate(s) for s in update["sources"]]
        if "devices" in update:
            data["devices"] = update["devices"]
        if "fixed_costs" in update:
            data["fixed_costs"] = update["fixed_costs"]
        self.data = data


def _resources_2027() -> types.ModuleType:
    """``homeassistant.components.energy.resources`` of 2027.1: the rules of
    the new layout. Here: 2026.12's rules, through HA's copied conversion."""
    import voluptuous as vol
    from homeassistant.components.energy import data as old

    def sources(value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        legacy = []
        for source in value:
            converted = _ha_source_to_legacy(source)
            if converted is None:
                raise vol.Invalid("unknown resource")
            legacy.append(converted)
        return [_ha_source_from_legacy(s) for s in old.ENERGY_SOURCE_SCHEMA(legacy)]

    def device(value: dict[str, Any]) -> dict[str, Any]:
        if value.get("resource") not in ("electricity", "gas", "water", "heat"):
            raise vol.Invalid("a device needs its resource")
        rest = {k: v for k, v in value.items() if k != "resource"}
        return {"resource": value["resource"], **old.DEVICE_CONSUMPTION_SCHEMA(rest)}

    module = types.ModuleType("homeassistant.components.energy.resources")
    module.ENERGY_SOURCE_SCHEMA = sources  # type: ignore[attr-defined]
    module.DEVICE_CONSUMPTION_SCHEMA = device  # type: ignore[attr-defined]
    return module


def _issues(mark: str) -> SimpleNamespace:
    return SimpleNamespace(issues={mark: SimpleNamespace(
        type=mark, affected_entities=set(), translation_placeholders=None)})


@pytest.fixture
async def energy_2027(recorder_mock, hass, monkeypatch):
    """A real Home Assistant with the Energy component; its manager and its
    rules are 2027.1's."""
    from homeassistant.components.energy import validate
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "energy", {})
    await hass.async_block_till_done()
    manager = _Manager2027(None)

    async def _manager(_hass):
        return manager

    async def _validate(_hass):
        # one mark per entry, by its place in the new lists
        data = manager.data or {}
        return SimpleNamespace(
            sources=[_issues(f"source-{i}") for i in range(len(data.get("sources", [])))],
            devices=[_issues(f"device-{i}") for i in range(len(data.get("devices", [])))])

    from homeassistant.components.energy import data as energy_data

    monkeypatch.setattr(es, "_async_manager", _manager)
    monkeypatch.setattr(validate, "async_validate", _validate)
    monkeypatch.setattr(energy_data, "STORAGE_VERSION", 2)   # 2027.1's
    monkeypatch.setitem(sys.modules, "homeassistant.components.energy.resources",
                        _resources_2027())
    return manager


def _counter(hass, entity_id):
    hass.states.async_set(entity_id, "120.5", {
        "unit_of_measurement": "kWh", "device_class": "energy",
        "state_class": "total_increasing"})


def _power(hass, entity_id):
    hass.states.async_set(entity_id, "1500", {
        "unit_of_measurement": "W", "device_class": "power",
        "state_class": "measurement"})


def _entry(data):
    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.tests.ha_plugin import (
        MockConfigEntry,
    )
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.runtime_data = SimpleNamespace(
        config=dict(data), _energy_dashboard_config=None, _sensor_reader=None,
        _device_registry=None)
    return entry


def _whole_home(hass) -> dict[str, Any]:
    for counter in (PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH, DISCHARGE_KWH,
                    BOX_KWH):
        _counter(hass, counter)
    _power(hass, PV_W)
    _power(hass, BOX_W)
    hass.states.async_set(SOC, "55", {"unit_of_measurement": "%",
                                      "device_class": "battery",
                                      "state_class": "measurement"})
    return {
        "solar_production_sensor": PV_W,
        "solar_energy_sensor": PV_KWH,
        "grid_import_energy_sensor": IMPORT_KWH,
        "grid_export_energy_sensor": EXPORT_KWH,
        "battery_charge_energy_sensor": CHARGE_KWH,
        "battery_discharge_energy_sensor": DISCHARGE_KWH,
        "battery_soc_sensor": SOC,
        "ev_charger_refs": [{
            "id": "box_1", "device_id": None, "settings": {"name": "Garage box"},
            "overrides": {"ev_charging_power_sensor": BOX_W,
                          "ev_total_energy_sensor": BOX_KWH}}],
    }


def _v1_settings() -> dict[str, Any]:
    """Old-layout settings that hold solar (no power sensor), grid and one
    battery (no level), a gas meter, a fridge and a water tap."""
    return {
        "energy_sources": [
            {"type": "gas", "stat_energy_from": "sensor.gas", "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 1.2},
            {"type": "grid", "stat_energy_from": IMPORT_KWH,
             "stat_energy_to": EXPORT_KWH, "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 0.31,
             "stat_compensation": None, "entity_energy_price_export": None,
             "number_energy_price_export": 0.08},
            {"type": "solar", "stat_energy_from": PV_KWH,
             "config_entry_solar_forecast": None, "name": "Roof"},
            {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
             "stat_energy_to": CHARGE_KWH},
        ],
        "device_consumption": [{"stat_consumption": "sensor.fridge_energy",
                                "name": "Fridge"}],
        "device_consumption_water": [{"stat_consumption": "sensor.tap_water"}],
        "device_consumption_gas": [],
    }


async def test_the_gaps_are_the_same_in_both_layouts(energy_2027, hass):
    from homeassistant.components.energy.data import async_get_manager

    entry = _entry(_whole_home(hass))
    real = await async_get_manager(hass)          # 2026.12: the old layout
    await real.async_update(_v1_settings())
    energy_2027.data = _ha_migrate_to_v2(_v1_settings())

    new = await es.async_energy_setup_gaps(hass, entry)
    es_manager = es._async_manager
    try:
        async def _real(_hass):
            return real
        es._async_manager = _real
        old = await es.async_energy_setup_gaps(hass, entry)
    finally:
        es._async_manager = es_manager

    assert [g.as_dict() for g in new] == [g.as_dict() for g in old]
    # never a second solar, grid or battery beside the ones there
    assert {g.kind for g in new} == {"battery_soc", "power_sensor", "device"}
    assert energy_2027.updates == [], "a check wrote the Energy settings"


async def test_apply_writes_the_new_layout_in_place(energy_2027, hass):
    entry = _entry(_whole_home(hass))
    stored = _ha_migrate_to_v2(_v1_settings())
    # a source and a device of a resource SEM does not know, first in line
    stored["sources"].insert(0, {"resource": "hydrogen", "type": "meter",
                                 "stat_energy_from": "sensor.h2"})
    stored["devices"].insert(1, {"resource": "hydrogen",
                                 "stat_consumption": "sensor.h2_oven"})
    energy_2027.data = stored
    sources_before = list(stored["sources"])
    devices_before = list(stored["devices"])

    gaps = {g.kind: g for g in await es.async_energy_setup_gaps(hass, entry)}
    wanted = [gaps["battery_soc"].id, gaps["power_sensor"].id, gaps["device"].id]

    # the hydrogen entries are not Home Assistant's old rules: they stand
    # in for a resource added later, so the rule check is told about them
    result = await _apply_with_unknown_resource(hass, entry, wanted)

    [update] = energy_2027.updates
    assert set(update) == {"sources", "devices"}, "old keys are dropped by 2027.1"
    sources, devices = energy_2027.data["sources"], energy_2027.data["devices"]
    # every entry keeps its place; the untouched ones are what was stored
    assert len(sources) == len(sources_before)
    for i in (0, 1, 2):                     # hydrogen, gas, grid
        assert sources[i] is sources_before[i]
    assert sources[3] == {**sources_before[3], "stat_rate": PV_W}
    assert sources[3]["resource"] == "electricity"
    assert sources[3]["type"] == "production"
    assert sources[4] == {**sources_before[4], "stat_soc": SOC}
    assert sources[4]["type"] == "storage"
    assert devices[:3] == devices_before
    assert all(a is b for a, b in zip(devices[:3], devices_before, strict=True))
    assert devices[3] == {"resource": "electricity", "stat_consumption": BOX_KWH,
                          "stat_rate": BOX_W, "name": "Garage box"}

    # what was written, in the layout SEM reads on every version
    assert result["written"] == {
        gaps["battery_soc"].id: {"stat_energy_from": DISCHARGE_KWH,
                                 "stat_energy_to": CHARGE_KWH,
                                 "type": "battery", "stat_soc": SOC},
        gaps["power_sensor"].id: {"stat_energy_from": PV_KWH,
                                  "config_entry_solar_forecast": None,
                                  "name": "Roof", "type": "solar",
                                  "stat_rate": PV_W},
        gaps["device"].id: {"stat_consumption": BOX_KWH, "stat_rate": BOX_W,
                            "name": "Garage box"},
    }
    # Home Assistant's check is read at each entry's place in the new lists
    assert {gid: [i["type"] for i in issues]
            for gid, issues in result["validation"].items()} == {
        gaps["battery_soc"].id: ["source-4"],
        gaps["power_sensor"].id: ["source-3"],
        gaps["device"].id: ["device-3"],
    }
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def _apply_with_unknown_resource(hass, entry, wanted):
    resources = sys.modules["homeassistant.components.energy.resources"]
    check_sources = resources.ENERGY_SOURCE_SCHEMA
    check_device = resources.DEVICE_CONSUMPTION_SCHEMA

    def sources(value):
        known = [s for s in value if s.get("resource") != "hydrogen"]
        checked = iter(check_sources(known))
        return [s if s.get("resource") == "hydrogen" else next(checked) for s in value]

    def device(value):
        return value if value.get("resource") == "hydrogen" else check_device(value)

    resources.ENERGY_SOURCE_SCHEMA = sources
    resources.DEVICE_CONSUMPTION_SCHEMA = device
    return await es.async_apply_energy_setup(hass, entry, wanted)


async def test_apply_on_empty_new_settings_adds_new_layout_sources(energy_2027, hass):
    entry = _entry(_whole_home(hass))
    energy_2027.data = {"sources": [], "devices": [], "fixed_costs": []}

    gaps = await es.async_energy_setup_gaps(hass, entry)
    assert [g.kind for g in gaps] == ["solar", "grid", "battery", "device"]
    await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])

    [update] = energy_2027.updates
    assert [(s["resource"], s["type"]) for s in update["sources"]] == [
        ("electricity", "production"), ("electricity", "meter"),
        ("electricity", "storage")]
    assert all("energy_sources" not in u for u in energy_2027.updates)
    assert update["devices"] == [{"resource": "electricity",
                                  "stat_consumption": BOX_KWH,
                                  "stat_rate": BOX_W, "name": "Garage box"}]
    assert energy_2027.data["fixed_costs"] == []
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_no_settings_yet_on_2027_are_written_in_its_layout(energy_2027, hass):
    """A new Home Assistant 2027.1 has no Energy settings: its manager holds
    None and starts from empty new lists. SEM writes those lists too."""
    entry = _entry(_whole_home(hass))
    assert energy_2027.data is None

    gaps = await es.async_energy_setup_gaps(hass, entry)
    assert [g.kind for g in gaps] == ["solar", "grid", "battery", "device"]
    assert energy_2027.data is None, "a check wrote the Energy settings"
    result = await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])

    [update] = energy_2027.updates
    assert set(update) == {"sources", "devices"}
    assert [(s["resource"], s["type"]) for s in energy_2027.data["sources"]] == [
        ("electricity", "production"), ("electricity", "meter"),
        ("electricity", "storage")]
    assert [d["stat_consumption"] for d in energy_2027.data["devices"]] == [BOX_KWH]
    assert [row["type"] for gid, row in result["written"].items()
            if "type" in row] == ["solar", "grid", "battery"]
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_grid_power_pair_is_written_as_rate_config(energy_2027, hass):
    data = _whole_home(hass)
    _power(hass, "sensor.meter_import_w")
    _power(hass, "sensor.meter_export_w")
    data.update(grid_import_power_entity="sensor.meter_import_w",
                grid_export_power_entity="sensor.meter_export_w")
    entry = _entry(data)
    energy_2027.data = _ha_migrate_to_v2(_v1_settings())

    gaps = [g for g in await es.async_energy_setup_gaps(hass, entry)
            if g.kind == "power_sensor" and "power_config" in g.writes]
    assert len(gaps) == 1
    await es.async_apply_energy_setup(hass, entry, [gaps[0].id])

    grid = energy_2027.data["sources"][1]
    assert grid["type"] == "meter" and "power_config" not in grid
    assert grid["rate_config"] == {"stat_rate_from": "sensor.meter_import_w",
                                   "stat_rate_to": "sensor.meter_export_w"}
    # 2027.1's manager made its own combined power sensor for it
    assert grid["stat_rate"] == "sensor.energy_made_power"


async def test_broken_new_settings_are_refused_not_read_as_empty(energy_2027, hass):
    from homeassistant.exceptions import HomeAssistantError

    entry = _entry(_whole_home(hass))
    energy_2027.data = {"sources": {}, "devices": []}
    with pytest.raises(HomeAssistantError) as err:
        await es.async_energy_setup_gaps(hass, entry)
    assert err.value.translation_key == "energy_setup_settings_invalid"
    with pytest.raises(HomeAssistantError):
        await es.async_apply_energy_setup(hass, entry, ["solar"])
    assert energy_2027.updates == []


# ── the converter alone ──────────────────────────────────────────────────

def test_update_to_v2_refuses_what_it_cannot_put_back():
    current = _ha_migrate_to_v2(_v1_settings())
    legacy = energy_layout.legacy_prefs(current)
    # an entry gone from the old list is not SEM's update
    with pytest.raises(energy_layout.LayoutError):
        energy_layout.update_to_v2(
            {"energy_sources": legacy["energy_sources"][:-1]}, {}, current)
    # a list SEM never writes
    with pytest.raises(energy_layout.LayoutError):
        energy_layout.update_to_v2({"device_consumption_gas": []}, {}, current)
    # an added source of a type the old layout did not have
    with pytest.raises(energy_layout.LayoutError):
        energy_layout.update_to_v2(
            {"energy_sources": [*legacy["energy_sources"], {"type": "hydrogen"}]},
            {"x": ("energy_sources", 4)}, current)


# ── guard: every reader of the stored settings goes through the layout ───

def test_every_module_that_reads_the_energy_manager_knows_both_layouts():
    """A module that reads ``manager.data`` of Home Assistant's energy
    manager must read it through ``energy_layout``: the next reader would
    otherwise see 2027.1's settings as empty. The list is read from the
    source, not typed here."""
    import ast
    from pathlib import Path

    root = Path(energy_layout.__file__).resolve().parent
    readers = []
    for path in sorted(root.rglob("*.py")):
        parts = set(path.relative_to(root).parts)
        if parts & {"tests", "scripts", "tools", "node_modules"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls_manager = any(
            isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None))
            in ("async_get_manager", "_async_manager", "_loaded_energy_manager")
            for n in ast.walk(tree))
        def _manager_value(node):
            if isinstance(node, ast.Await):
                node = node.value
            return (isinstance(node, ast.Name) and node.id == "manager") or (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", getattr(node.func, "attr", None))
                in ("async_get_manager", "_async_manager", "_loaded_energy_manager"))

        reads_data = any(
            isinstance(n, ast.Attribute) and n.attr == "data"
            and _manager_value(n.value)
            for n in ast.walk(tree))
        if calls_manager and reads_data:
            readers.append(path.name)
            imports = {a.name for n in ast.walk(tree)
                       if isinstance(n, (ast.Import, ast.ImportFrom))
                       for a in n.names} | {
                n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            assert {"energy_layout", "legacy_prefs"} & {i.rsplit(".", 1)[-1] for i in imports}, (
                f"{path.name} reads the energy manager's data without energy_layout")
    assert sorted(readers) == ["energy_setup.py", "ha_energy_reader.py"], readers
