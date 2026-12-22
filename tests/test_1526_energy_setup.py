"""#1526 — SEM adds what the user set in it to Home Assistant's Energy settings.

``energy_setup.py`` compares the sensors the user picked in SEM (solar, grid,
battery, chargers, loads) with Home Assistant's Energy settings and adds what
is missing, only after the user named it. These tests run in a real Home
Assistant with the ``energy`` component and a recorder, so the settings are
written through Home Assistant's own manager and judged by its own check.
"""
from __future__ import annotations

import copy
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management import energy_setup as es
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
    async_wait_recording_done,
)

PV_KWH = "sensor.pv_total_energy"
PV_W = "sensor.pv_power"
IMPORT_KWH = "sensor.meter_import_energy"
EXPORT_KWH = "sensor.meter_export_energy"
CHARGE_KWH = "sensor.store_charged_energy"
DISCHARGE_KWH = "sensor.store_discharged_energy"
SOC = "sensor.store_charge_level"
BOX_KWH = "sensor.box_total_energy"
BOX_W = "sensor.box_power"


@pytest.fixture
async def energy(recorder_mock, hass, hass_storage):
    """A Home Assistant with the Energy component, empty settings."""
    assert await async_setup_component(hass, "energy", {})
    await hass.async_block_till_done()
    return await async_get_manager(hass)


def _counter(hass, entity_id, value="120.5"):
    hass.states.async_set(entity_id, value, {
        "unit_of_measurement": "kWh", "device_class": "energy",
        "state_class": "total_increasing"})


def _power(hass, entity_id, value="1500", unit="W"):
    hass.states.async_set(entity_id, value, {
        "unit_of_measurement": unit, "device_class": "power",
        "state_class": "measurement"})


def _level(hass, entity_id=SOC):
    hass.states.async_set(entity_id, "55", {
        "unit_of_measurement": "%", "device_class": "battery",
        "state_class": "measurement"})


async def _statistics(hass, counters=(), powers=()):
    """Statistics for the sensors, as a recorder that ran a while has them."""
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=3)
    for entity_id in counters:
        async_import_statistics(hass, {
            "has_mean": False, "has_sum": True, "mean_type": 0, "name": None,
            "source": "recorder", "statistic_id": entity_id,
            "unit_of_measurement": "kWh", "unit_class": "energy"},
            [{"start": start, "state": 120.0, "sum": 1.0}])
    for entity_id in powers:
        async_import_statistics(hass, {
            "has_mean": True, "has_sum": False, "mean_type": 1, "name": None,
            "source": "recorder", "statistic_id": entity_id,
            "unit_of_measurement": "W", "unit_class": "power"},
            [{"start": start, "mean": 1.0, "min": 1.0, "max": 1.0}])
    await async_wait_recording_done(hass)


def _entry(data, **coordinator):
    """SEM's config entry with a stand-in for its running coordinator."""
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.runtime_data = SimpleNamespace(
        config=dict(data), _energy_dashboard_config=None, _sensor_reader=None,
        _device_registry=None, **coordinator)
    return entry


def _text(value):
    """As stored, key order included."""
    return json.dumps(value)


def _by_kind(gaps):
    return {gap.kind: gap for gap in gaps}


def _whole_home(hass):
    for counter in (PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH, DISCHARGE_KWH):
        _counter(hass, counter)
    _power(hass, PV_W)
    _level(hass)
    return {
        "solar_production_sensor": PV_W,
        "solar_energy_sensor": PV_KWH,
        "grid_import_energy_sensor": IMPORT_KWH,
        "grid_export_energy_sensor": EXPORT_KWH,
        "battery_charge_energy_sensor": CHARGE_KWH,
        "battery_discharge_energy_sensor": DISCHARGE_KWH,
        "battery_soc_sensor": SOC,
    }


def _box(**picks):
    """A charger whose sensors the user set by hand."""
    return {"id": "box_1", "device_id": None, "settings": {"name": "Garage box"},
            "overrides": {"ev_charging_power_sensor": BOX_W,
                          "ev_total_energy_sensor": BOX_KWH, **picks}}


def _helpers(hass):
    return hass.config_entries.async_entries("integration")


# ── empty Energy settings ────────────────────────────────────────────────

async def test_empty_settings_give_three_ready_gaps_and_a_clean_apply(energy, hass):
    entry = _entry(_whole_home(hass))
    await _statistics(hass, counters=(PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH,
                                      DISCHARGE_KWH), powers=(PV_W,))

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [g.kind for g in gaps] == ["solar", "grid", "battery"]
    assert {g.status for g in gaps} == {es.READY}
    assert all(not g.counters for g in gaps)
    # each says where its sensor comes from
    assert all("SEM saved at its setup" in g.reason for g in gaps)
    assert energy.data is None, "a check wrote the Energy settings"

    result = await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])

    assert result["applied"] == [g.id for g in gaps]
    assert result["helpers_created"] == [] and result["helpers_reused"] == []
    solar, grid, battery = energy.data["energy_sources"]
    assert solar == {"type": "solar", "stat_energy_from": PV_KWH,
                     "stat_rate": PV_W, "config_entry_solar_forecast": None}
    assert grid == {
        "type": "grid", "stat_energy_from": IMPORT_KWH,
        "stat_energy_to": EXPORT_KWH, "stat_cost": None,
        "entity_energy_price": None, "number_energy_price": None,
        "stat_compensation": None, "entity_energy_price_export": None,
        "number_energy_price_export": None}
    assert battery == {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
                       "stat_energy_to": CHARGE_KWH, "stat_soc": SOC}
    assert energy.data["device_consumption"] == []
    assert result["written"] == {gaps[0].id: solar, gaps[1].id: grid,
                                 gaps[2].id: battery}
    # Home Assistant's own check finds nothing wrong with what was added
    assert result["validation_error"] is None
    assert result["validation"] == {g.id: [] for g in gaps}
    # and nothing is left to add
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_what_sem_does_not_know_is_no_gap(energy, hass):
    entry = _entry({"solar_energy_sensor": "sensor.gone",
                    "battery_capacity_kwh": 10.0})
    assert await es.async_energy_setup_gaps(hass, entry) == []


# ── a full Energy setup stays as it is ───────────────────────────────────

def _full_settings():
    """What a home that uses every part of the Energy settings stores."""
    return {
        "energy_sources": [
            {"type": "grid", "stat_energy_from": IMPORT_KWH,
             "stat_energy_to": EXPORT_KWH, "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 0.31,
             "stat_compensation": None, "entity_energy_price_export": None,
             "number_energy_price_export": 0.08, "name": "House meter",
             "power_config": {"stat_rate_inverted": "sensor.meter_w"}},
            {"type": "solar", "stat_energy_from": PV_KWH,
             "config_entry_solar_forecast": ["abc123"], "name": "Roof"},
            # written by hand in another key order
            {"name": "Cellar", "type": "battery", "stat_energy_to": CHARGE_KWH,
             "stat_energy_from": DISCHARGE_KWH},
            {"type": "battery", "name": "Garage",
             "stat_energy_from_grid": "sensor.b2_from_grid",
             "stat_energy_from_solar": "sensor.b2_from_solar",
             "stat_energy_to_home": "sensor.b2_to_home"},
            {"type": "gas", "stat_energy_from": "sensor.gas", "stat_cost": None,
             "entity_energy_price": None, "number_energy_price": 1.2},
            {"type": "water", "stat_energy_from": "sensor.water",
             "stat_cost": None, "entity_energy_price": None,
             "number_energy_price": None},
            {"type": "home", "stat_energy_to": "sensor.panel"},
        ],
        "device_consumption": [
            {"stat_consumption": "sensor.fridge_energy", "name": "Fridge",
             "included_in_stat": "sensor.panel"}],
        "device_consumption_water": [{"stat_consumption": "sensor.tap_water"}],
        "device_consumption_gas": [],
    }


async def test_a_full_setup_is_unchanged_but_for_the_entries_named(energy, hass):
    data = {**_whole_home(hass), "battery_capacity_kwh": 9.0,
            "battery_power_sensor": "sensor.store_power",
            "ev_charger_refs": [_box()]}
    _power(hass, "sensor.store_power")
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    await energy.async_update(_full_settings())
    before = copy.deepcopy(energy.data)
    stored = _text(energy.data)
    entry = _entry(data)

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert _text(energy.data) == stored, "a check changed the Energy settings"
    # two batteries: SEM's one level and one size are nobody's
    assert [(g.kind, g.id) for g in gaps] == [
        ("power_sensor", f"power_sensor:{PV_KWH}={PV_W}"),
        ("device", f"device:{BOX_KWH}")]

    # an apply of the device alone leaves every source as it is stored
    await es.async_apply_energy_setup(hass, entry, [gaps[1].id])
    assert _text(energy.data["energy_sources"]) == _text(before["energy_sources"])
    assert _text(energy.data["device_consumption"][:1]) == _text(
        before["device_consumption"])
    assert energy.data["device_consumption"][1] == {
        "stat_consumption": BOX_KWH, "stat_rate": BOX_W, "name": "Garage box"}
    for name in ("device_consumption_water", "device_consumption_gas"):
        assert _text(energy.data[name]) == _text(before[name])

    # the solar entry gets its power sensor; the six others keep every key
    # and their key order
    await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    after = energy.data["energy_sources"]
    assert _text(after[1]) == _text({**before["energy_sources"][1], "stat_rate": PV_W})
    for index in (0, 2, 3, 4, 5, 6):
        assert _text(after[index]) == _text(before["energy_sources"][index]), index
    assert _text(energy.data["device_consumption"][:1]) == _text(
        before["device_consumption"])
    assert await es.async_energy_setup_gaps(hass, entry) == []
    with pytest.raises(ServiceValidationError):       # a second apply
        await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])


async def test_untouched_entries_are_the_very_objects_that_were_stored(energy, hass):
    data = {**_whole_home(hass), "ev_charger_refs": [_box()]}
    _counter(hass, BOX_KWH)
    await energy.async_update(_full_settings())
    sources = list(energy.data["energy_sources"])
    fridge = energy.data["device_consumption"][0]
    entry = _entry(data)

    await es.async_apply_energy_setup(hass, entry, [f"device:{BOX_KWH}"])

    assert all(new is old for new, old in zip(
        energy.data["energy_sources"], sources, strict=True))
    assert energy.data["device_consumption"][0] is fridge


async def test_an_existing_solar_entry_gets_no_second_one_and_stays_unchanged(
        energy, hass):
    user_solar = {"type": "solar", "stat_energy_from": "sensor.my_own_pv",
                  "config_entry_solar_forecast": None, "name": "Roof"}
    await energy.async_update({"energy_sources": [user_solar]})
    before = _text(energy.data["energy_sources"][0])
    entry = _entry(_whole_home(hass))

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert "solar" not in _by_kind(gaps)
    assert not [g for g in gaps if g.kind == "power_sensor"], (
        "SEM's solar is another counter: it names no entry here")
    await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])
    sources = energy.data["energy_sources"]
    assert [s["type"] for s in sources] == ["solar", "grid", "battery"]
    assert _text(sources[0]) == before
    assert sources[0] is user_solar


async def test_a_solar_entry_without_power_sensor_gets_only_that(energy, hass):
    data = _whole_home(hass)
    user = [{"type": "solar", "stat_energy_from": PV_KWH,
             "config_entry_solar_forecast": ["abc"]},
            es._empty_grid() | {"stat_energy_from": IMPORT_KWH},
            {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
             "stat_energy_to": CHARGE_KWH, "stat_soc": SOC, "capacity": 7.5}]
    await energy.async_update({"energy_sources": user})
    entry = _entry(data)

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.writes) for g in gaps] == [
        ("power_sensor", {"stat_rate": PV_W})]
    assert gaps[0].target == {"list": "energy_sources", "type": "solar",
                              "field": "stat_energy_from", "value": PV_KWH}
    assert "you picked in SEM" in gaps[0].reason and PV_W in gaps[0].reason
    await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert energy.data["energy_sources"][0] == {**user[0], "stat_rate": PV_W}
    assert energy.data["energy_sources"][1:] == user[1:]


async def test_a_sensor_some_entry_uses_is_not_offered_again(energy, hass):
    """Not for solar, not for the grid, not for a device."""
    data = {**_whole_home(hass), "ev_charger_refs": [_box()],
            "grid_import_power_entity": "sensor.meter_in",
            "grid_export_power_entity": "sensor.meter_out"}
    _power(hass, "sensor.meter_in")
    _power(hass, "sensor.meter_out")
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    await energy.async_update({
        "energy_sources": [
            {"type": "solar", "stat_energy_from": PV_KWH,
             "config_entry_solar_forecast": None},
            es._empty_grid() | {"stat_energy_from": IMPORT_KWH},
            {"type": "home", "stat_energy_to": "sensor.panel",
             "stat_rate": "sensor.meter_in"}],
        "device_consumption": [
            {"stat_consumption": "sensor.roof_energy", "stat_rate": PV_W},
            {"stat_consumption": BOX_KWH}],
        "device_consumption_water": [{"stat_consumption": "sensor.tap",
                                      "stat_rate": BOX_W}]})

    gaps = await es.async_energy_setup_gaps(hass, _entry(data))

    assert [g.kind for g in gaps] == ["battery"]


# ── a field added to the one battery ─────────────────────────────────────

async def test_a_battery_without_charge_level_gets_only_that_field(energy, hass):
    data = _whole_home(hass)
    user_battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
                    "stat_energy_to": CHARGE_KWH, "name": "Cellar"}
    others = [{"type": "solar", "stat_energy_from": PV_KWH, "stat_rate": PV_W,
               "config_entry_solar_forecast": None},
              es._empty_grid() | {"stat_energy_from": IMPORT_KWH}]
    await energy.async_update({"energy_sources": [*others, user_battery]})
    entry = _entry(data)

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [g.kind for g in gaps] == ["battery_soc"]
    assert gaps[0].status == es.READY
    assert gaps[0].writes == {"stat_soc": SOC}
    assert "you picked in SEM" in gaps[0].reason and SOC in gaps[0].reason
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert energy.data["energy_sources"][2] == {**user_battery, "stat_soc": SOC}
    assert _text(energy.data["energy_sources"][2]) == _text(
        {**user_battery, "stat_soc": SOC})
    assert energy.data["energy_sources"][:2] == others
    assert result["written"][gaps[0].id] == {**user_battery, "stat_soc": SOC}


def _two_batteries(b_level=None):
    b = {"type": "battery", "stat_energy_from": "sensor.b_out",
         "stat_energy_to": "sensor.b_in", "name": "B"}
    if b_level:
        b["stat_soc"] = b_level
    return [{"type": "battery", "stat_energy_from": "sensor.a_out",
             "stat_energy_to": "sensor.a_in", "name": "A"}, b]


@pytest.mark.parametrize("b_level", ["sensor.b_level", None])
async def test_two_batteries_get_no_field_from_sems_one_pick(energy, hass, b_level):
    """SEM's saved counters are battery A's and its one charge level pick
    is battery B's: B's level must not land on A, nor on both."""
    for counter in ("sensor.a_in", "sensor.a_out", "sensor.b_in", "sensor.b_out"):
        _counter(hass, counter)
    _level(hass, "sensor.b_level")
    _power(hass, "sensor.a_power")
    await energy.async_update({"energy_sources": _two_batteries(b_level)})
    stored = _text(energy.data)
    entry = _entry({"battery_charge_energy_sensor": "sensor.a_in",
                    "battery_discharge_energy_sensor": "sensor.a_out",
                    "battery_power_sensor": "sensor.a_power",
                    "battery_soc_sensor": "sensor.b_level",
                    "battery_capacity_kwh": 9.0})

    assert await es.async_energy_setup_gaps(hass, entry) == []

    # the write refuses it too, also when handed the item by hand
    forged = es.Gap(
        id="battery_soc:x", kind="battery_soc", status=es.READY, reason="r",
        writes={"stat_soc": "sensor.other_level"},
        target={"list": "energy_sources", "type": "battery",
                "field": "stat_energy_from", "value": "sensor.a_out"})
    with pytest.raises(es._Stale):
        es.build_update(energy.data, [forged], {})
    assert _text(energy.data) == stored


async def test_one_battery_here_and_two_in_sem_gets_no_field(energy, hass):
    data = {**_whole_home(hass), "battery_capacity_kwh": 9.0}
    await energy.async_update({"energy_sources": [
        {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
         "stat_energy_to": CHARGE_KWH}]})
    entry = _entry(data)
    assert {g.kind for g in await es.async_energy_setup_gaps(hass, entry)} >= {
        "battery_soc", "battery_capacity"}

    entry.runtime_data._energy_dashboard_config = SimpleNamespace(
        battery_power_list=["sensor.a_power", "sensor.b_power"],
        battery_power_pairs=[])

    assert not [g for g in await es.async_energy_setup_gaps(hass, entry)
                if g.kind.startswith("battery")]


async def test_a_level_another_entry_holds_is_not_offered(energy, hass):
    data = _whole_home(hass)
    await energy.async_update({
        "energy_sources": [
            {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
             "stat_energy_to": CHARGE_KWH}],
        "device_consumption": [
            {"stat_consumption": "sensor.x_energy", "stat_rate": SOC}]})

    gaps = await es.async_energy_setup_gaps(hass, _entry(data))

    assert "battery_soc" not in _by_kind(gaps)


async def test_a_battery_size_is_its_own_item_and_never_the_default(energy, hass):
    data = {**_whole_home(hass), "battery_capacity_kwh": 10.0}
    battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
               "stat_energy_to": CHARGE_KWH, "stat_soc": SOC}

    # a new battery entry never carries a size
    new = _by_kind(await es.async_energy_setup_gaps(hass, _entry(data)))["battery"]
    assert "capacity" not in new.writes

    await energy.async_update({"energy_sources": [battery]})
    gaps = [g for g in await es.async_energy_setup_gaps(hass, _entry(data))
            if g.kind.startswith("battery")]
    assert [(g.kind, g.writes) for g in gaps] == [
        ("battery_capacity", {"capacity": 10.0})]
    assert "the size set in SEM" in gaps[0].reason and "10.0 kWh" in gaps[0].reason

    # the size every home starts with is not a pick: 15 and 15.0 alike
    for default in (15, 15.0):
        entry = _entry({**data, "battery_capacity_kwh": default})
        assert not [g for g in await es.async_energy_setup_gaps(hass, entry)
                    if g.kind.startswith("battery")]

    # a size sensor the user picked counts as a size
    await energy.async_update({"energy_sources": [
        {**battery, "entity_capacity": "sensor.store_size"}]})
    assert not [g for g in await es.async_energy_setup_gaps(hass, _entry(data))
                if g.kind.startswith("battery")]


async def test_a_size_is_stored_as_home_assistant_stores_it(energy, hass):
    """The schema's output is what is written: a whole number is a float."""
    data = {**_whole_home(hass), "battery_capacity_kwh": 9}
    await energy.async_update({"energy_sources": [
        {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
         "stat_energy_to": CHARGE_KWH, "stat_soc": SOC}]})
    entry = _entry(data)
    gap = _by_kind(await es.async_energy_setup_gaps(hass, entry))["battery_capacity"]

    await es.async_apply_energy_setup(hass, entry, [gap.id])

    size = energy.data["energy_sources"][0]["capacity"]
    assert size == 9.0 and isinstance(size, float)


async def test_a_set_value_is_never_written_over(energy, hass):
    data = {**_whole_home(hass), "battery_capacity_kwh": 10.0}
    user_battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
                    "stat_energy_to": CHARGE_KWH,
                    "stat_soc": "sensor.my_own_level", "capacity": 5.0}
    await energy.async_update({"energy_sources": [user_battery]})
    entry = _entry(data)

    gaps = await es.async_energy_setup_gaps(hass, entry)
    assert not [g for g in gaps if g.kind in es.FIELD_KINDS]
    await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])
    assert energy.data["energy_sources"][0] is user_battery

    # the builder itself refuses, also when handed a gap by hand
    forged = es.Gap(
        id="battery_soc:x", kind="battery_soc", status=es.READY, reason="r",
        writes={"stat_soc": SOC},
        target={"list": "energy_sources", "type": "battery",
                "field": "stat_energy_from", "value": DISCHARGE_KWH})
    with pytest.raises(es._Stale):
        es.build_update({"energy_sources": [user_battery]}, [forged], {})


async def test_a_value_set_between_check_and_apply_wins(energy, hass):
    data = _whole_home(hass)
    battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
               "stat_energy_to": CHARGE_KWH}
    await energy.async_update({"energy_sources": [battery]})
    entry = _entry(data)
    stale = _by_kind(await es.async_energy_setup_gaps(hass, entry))["battery_soc"]

    await energy.async_update({"energy_sources": [
        {**battery, "stat_soc": "sensor.my_own_level"}]})
    before = _text(energy.data)

    with pytest.raises(ServiceValidationError) as refused:
        await es.async_apply_energy_setup(hass, entry, [stale.id])
    assert refused.value.translation_key == "energy_setup_not_open"
    assert stale.id in refused.value.translation_placeholders["ids"]
    assert _text(energy.data) == before


# ── only picks, never a guess ────────────────────────────────────────────

async def test_what_sem_found_by_itself_is_not_offered(energy, hass):
    """A charge level found by name, a power sensor found for a counter, a
    power sensor the setup saved, a charger role the crawler found that is
    not known to sit on the charger's device."""
    for counter in (PV_KWH, CHARGE_KWH, DISCHARGE_KWH, BOX_KWH):
        _counter(hass, counter)
    for power in (PV_W, "sensor.store_power", BOX_W):
        _power(hass, power)
    _level(hass)
    await energy.async_update({"energy_sources": [
        {"type": "solar", "stat_energy_from": PV_KWH,
         "config_entry_solar_forecast": None},
        {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
         "stat_energy_to": CHARGE_KWH}]})
    entry = _entry({
        "solar_power_sensor": PV_W,             # saved by the setup, maybe found
        "solar_energy_sensor": PV_KWH,
        "battery_power_sensor": "sensor.store_power",
        "battery_charge_energy_sensor": CHARGE_KWH,
        "battery_discharge_energy_sensor": DISCHARGE_KWH,
        "ev_chargers": [{"id": "box_1", "name": "Garage box",
                         "ev_total_energy_sensor": BOX_KWH,
                         "ev_charging_power_sensor": BOX_W}],
        "ev_total_energy_sensor": BOX_KWH,
        "ev_charger_refs": [{
            "id": "box_1", "device_id": "dev1", "settings": {"name": "Garage box"},
            "overrides": {},
            "found": {"ev_total_energy_sensor": BOX_KWH,
                      "ev_charging_power_sensor": BOX_W}}],
    })
    entry.runtime_data._sensor_reader = SimpleNamespace(
        _soc_entity_by_power={"sensor.store_power": SOC})
    entry.runtime_data._energy_dashboard_config = SimpleNamespace(
        battery_power_list=["sensor.store_power"], battery_power_pairs=[],
        battery_unit_counters={"sensor.store_power": (CHARGE_KWH, DISCHARGE_KWH)},
        derived_units={PV_W: PV_KWH}, solar_energy_list=[PV_KWH])
    entry.runtime_data._device_registry = SimpleNamespace(
        _service_registrations={},
        get_devices_for_sensor=lambda: {"heat_pump": {
            "name": "Heat pump", "has_control_handle": True,
            "power_entity": BOX_W, "energy_sensor": BOX_KWH}})

    assert await es.async_energy_setup_gaps(hass, entry) == []


# ── only a watt sensor: Home Assistant's Integral helper counts it ───────

async def test_a_watt_only_solar_gets_a_counter_from_the_integral_helper(
        energy, hass):
    _power(hass, PV_W)
    entry = _entry({"solar_production_sensor": PV_W})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.status) for g in gaps] == [("solar", es.NEEDS_COUNTER)]
    gap = gaps[0]
    assert [(c.field, c.sensor, c.name) for c in gap.counters] == [
        ("stat_energy_from", PV_W, "Solar energy (SEM)")]
    assert PV_W in gap.reason and "You picked" in gap.reason
    assert gap.as_dict()["needs_counter"] == [
        {"field": "stat_energy_from", "sensor": PV_W,
         "name": "Solar energy (SEM)"}]
    assert not _helpers(hass), "a check made a helper"

    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    await hass.async_block_till_done()

    helpers = _helpers(hass)
    assert len(helpers) == 1 and helpers[0].title == "Solar energy (SEM)"
    made = result["helpers_created"]
    assert [(h["gap"], h["sensor"], h["entry_id"]) for h in made] == [
        (gap.id, PV_W, helpers[0].entry_id)]
    # the sensor is the helper's own, found by its entry
    counter = made[0]["entity_id"]
    assert er.async_get(hass).async_get(counter).config_entry_id == helpers[0].entry_id
    state = hass.states.get(counter)
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["state_class"] == "total"
    assert energy.data["energy_sources"] == [{
        "type": "solar", "stat_energy_from": counter, "stat_rate": PV_W,
        "config_entry_solar_forecast": None}]
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_kilowatt_sensor_still_counts_in_kwh(energy, hass):
    """kW × h is kWh already; a "k" in front would make it "kkWh"."""
    _power(hass, PV_W, "1.5", unit="kW")
    entry = _entry({"solar_production_sensor": PV_W})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]

    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    await hass.async_block_till_done()

    assert "unit_prefix" not in _helpers(hass)[0].options
    counter = result["helpers_created"][0]["entity_id"]
    assert hass.states.get(counter).attributes["unit_of_measurement"] == "kWh"


def _asleep_solar(hass):
    """A solar power sensor that sleeps: known in watts, reading nothing."""
    ent = er.async_get(hass).async_get_or_create(
        "sensor", "demo", "pv", suggested_object_id="pv_power",
        unit_of_measurement="W")
    hass.states.async_set(ent.entity_id, "unavailable")
    return ent.entity_id


async def test_three_failed_writes_make_one_counter(energy, hass, monkeypatch):
    source = _asleep_solar(hass)
    entry = _entry({"solar_production_sensor": source})

    async def _refuse(update):
        raise RuntimeError("disk full")

    monkeypatch.setattr(energy, "async_update", _refuse)
    counters = set()
    for round_ in (1, 2, 3):
        gap = (await es.async_energy_setup_gaps(hass, entry))[0]
        # made once; from then on the item is ready with that counter
        assert gap.status == (es.NEEDS_COUNTER if round_ == 1 else es.READY)
        with pytest.raises(HomeAssistantError) as failed:
            await es.async_apply_energy_setup(hass, entry, [gap.id])
        await hass.async_block_till_done()
        assert failed.value.translation_key == "energy_setup_write_failed"
        said = failed.value.translation_placeholders
        assert "disk full" in said["error"]
        if round_ == 1:
            # the message names the counter that exists now
            assert said["helpers"].startswith("sensor.solar_energy_sem")
            counters.add(said["helpers"])
        else:
            assert said["helpers"] == "–"
            assert gap.writes["stat_energy_from"] in counters
            assert "Integral helper" in gap.reason
        assert energy.data is None
        assert len(_helpers(hass)) == 1, f"round {round_} made another helper"

    monkeypatch.undo()
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]
    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    assert result["helpers_created"] == []
    assert energy.data["energy_sources"][0]["stat_energy_from"] in counters
    assert len(_helpers(hass)) == 1


async def test_a_helper_the_user_made_is_used_again(energy, hass):
    source = _asleep_solar(hass)
    flow = hass.config_entries.flow
    started = await flow.async_init("integration", context={"source": "user"})
    done = await flow.async_configure(started["flow_id"], {
        "name": "My roof kWh", "source": source, "method": "trapezoidal",
        "round": 2, "unit_prefix": "k", "unit_time": "h"})
    await hass.async_block_till_done()
    mine = er.async_entries_for_config_entry(
        er.async_get(hass), done["result"].entry_id)[0].entity_id
    entry = _entry({"solar_production_sensor": source})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.status, g.writes["stat_energy_from"]) for g in gaps] == [
        (es.READY, mine)]
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert result["helpers_created"] == []
    assert len(_helpers(hass)) == 1
    assert energy.data["energy_sources"][0]["stat_energy_from"] == mine


async def test_a_helper_without_its_sensor_yet_is_still_used(
        energy, hass, monkeypatch):
    """Found by its source, whatever its sensor does: never a second one."""
    _power(hass, PV_W)
    helper = MockConfigEntry(domain="integration", title="Solar energy (SEM)",
                             options={"source": PV_W, "unit_time": "h"})
    helper.add_to_hass(hass)
    entry = _entry({"solar_production_sensor": PV_W})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]
    assert gap.status == es.NEEDS_COUNTER

    monkeypatch.setattr(es, "_SENSOR_WAIT_S", 0)
    with pytest.raises(HomeAssistantError) as failed:
        await es.async_apply_energy_setup(hass, entry, [gap.id])
    assert failed.value.translation_key == "energy_setup_counter_failed"
    assert failed.value.translation_placeholders["sensor"] == PV_W
    assert _helpers(hass) == [helper]
    assert energy.data is None


async def test_stored_settings_home_assistant_refuses_stop_it_before_a_helper(
        energy, hass):
    source = _asleep_solar(hass)
    # an entry today's rules refuse (a key from another version)
    broken = {"energy_sources": [
        {"type": "gas", "stat_energy_from": "sensor.gas", "stat_cost": None,
         "entity_energy_price": None, "number_energy_price": None,
         "unit_of_measurement": "m³"}], "device_consumption": []}
    await energy.async_update(copy.deepcopy(broken))
    stored = _text(energy.data)
    entry = _entry({"solar_production_sensor": source})

    for _ in range(3):
        gap = (await es.async_energy_setup_gaps(hass, entry))[0]
        assert gap.status == es.NEEDS_COUNTER
        with pytest.raises(HomeAssistantError) as refused:
            await es.async_apply_energy_setup(hass, entry, [gap.id])
        assert refused.value.translation_key == "energy_setup_settings_invalid"
        assert "unit_of_measurement" in refused.value.translation_placeholders["error"]
    assert _helpers(hass) == []
    assert _text(energy.data) == stored


async def test_a_refused_helper_writes_nothing(energy, hass, monkeypatch):
    """The flow call itself, with a flow manager that says no."""
    _power(hass, PV_W)
    entry = _entry({"solar_production_sensor": PV_W})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]
    calls = []

    async def _init(domain, context=None, data=None):
        calls.append(("init", domain, context))
        return {"type": "form", "flow_id": "f1"}

    async def _configure(flow_id, user_input=None):
        calls.append(("configure", flow_id, user_input))
        return {"type": "form", "flow_id": "f1", "errors": {"base": "nope"}}

    flow = hass.config_entries.flow
    monkeypatch.setattr(flow, "async_init", _init)
    monkeypatch.setattr(flow, "async_configure", _configure)
    monkeypatch.setattr(flow, "async_abort", lambda flow_id: calls.append(("abort", flow_id)))

    with pytest.raises(HomeAssistantError) as failed:
        await es.async_apply_energy_setup(hass, entry, [gap.id])

    assert failed.value.translation_key == "energy_setup_counter_failed"
    assert failed.value.translation_placeholders == {
        "helpers": "–", "sensor": PV_W, "error": "{'base': 'nope'}"}
    assert energy.data is None
    assert calls == [
        ("init", "integration", {"source": "user"}),
        ("configure", "f1", {
            "name": "Solar energy (SEM)", "source": PV_W, "method": "left",
            "round": 3, "unit_prefix": "k", "unit_time": "h",
            "max_sub_interval": {"hours": 0, "minutes": 1, "seconds": 0}}),
        ("abort", "f1"),
    ]


async def test_a_sensor_for_both_directions_cannot_be_counted(energy, hass):
    _power(hass, "sensor.meter_power", "-800")
    _power(hass, "sensor.store_power", "300")
    entry = _entry({"grid_power_sensor": "sensor.meter_power",
                    "battery_power_sensor": "sensor.store_power"})

    gaps = _by_kind(await es.async_energy_setup_gaps(hass, entry))

    assert {k: g.status for k, g in gaps.items()} == {
        "grid": es.NOT_POSSIBLE, "battery": es.NOT_POSSIBLE}
    assert gaps["grid"].sensor == "sensor.meter_power"
    assert gaps["grid"].writes == {} and gaps["battery"].writes == {}
    with pytest.raises(ServiceValidationError) as refused:
        await es.async_apply_energy_setup(hass, entry, [gaps["grid"].id])
    assert refused.value.translation_key == "energy_setup_not_possible"
    assert energy.data is None
    assert not _helpers(hass)


async def test_a_grid_read_as_two_sensors_gets_two_counters(energy, hass):
    _power(hass, "sensor.meter_in")
    _power(hass, "sensor.meter_out")
    entry = _entry({"grid_import_power_entity": "sensor.meter_in",
                    "grid_export_power_entity": "sensor.meter_out"})

    gap = _by_kind(await es.async_energy_setup_gaps(hass, entry))["grid"]

    assert gap.status == es.NEEDS_COUNTER
    assert [(c.field, c.sensor) for c in gap.counters] == [
        ("stat_energy_from", "sensor.meter_in"),
        ("stat_energy_to", "sensor.meter_out")]
    assert gap.writes["power_config"] == {
        "stat_rate_from": "sensor.meter_in", "stat_rate_to": "sensor.meter_out"}

    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    await hass.async_block_till_done()

    made = [h["entity_id"] for h in result["helpers_created"]]
    assert len(made) == 2 and len(_helpers(hass)) == 2
    grid = energy.data["energy_sources"][0]
    assert (grid["stat_energy_from"], grid["stat_energy_to"]) == tuple(made)
    assert grid["power_config"] == gap.writes["power_config"]


# ── chargers and loads ───────────────────────────────────────────────────

async def test_a_charger_with_a_counter_is_a_device_gap(energy, hass):
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    await _statistics(hass, counters=(BOX_KWH,), powers=(BOX_W,))
    user_device = {"stat_consumption": "sensor.fridge_energy", "name": "Fridge"}
    await energy.async_update({"device_consumption": [user_device]})
    entry = _entry({"ev_charger_refs": [_box()]})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.status, g.id) for g in gaps] == [
        ("device", es.READY, f"device:{BOX_KWH}")]
    assert "Garage box" in gaps[0].reason and "set for it in SEM" in gaps[0].reason
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert energy.data["device_consumption"] == [
        user_device,
        {"stat_consumption": BOX_KWH, "stat_rate": BOX_W, "name": "Garage box"}]
    assert energy.data["device_consumption"][0] is user_device
    assert energy.data["energy_sources"] == []
    assert result["validation"] == {gaps[0].id: []}
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_listed_charger_is_no_gap_and_keeps_its_own_power_sensor(
        energy, hass):
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    listed = {"stat_consumption": BOX_KWH, "stat_rate": "sensor.my_own_box_power"}
    await energy.async_update({"device_consumption": [listed]})
    entry = _entry({"ev_charger_refs": [_box()]})

    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_load_the_user_added_is_a_device_gap_and_a_watched_one_is_not(
        energy, hass):
    _counter(hass, "sensor.boiler_energy")
    _power(hass, "sensor.boiler_power")
    _counter(hass, "sensor.tv_energy")
    entry = _entry({})
    entry.runtime_data._device_registry = SimpleNamespace(_service_registrations={
        "boiler": {"name": "Boiler", "entity_id": "switch.boiler",
                   "control_mode": "surplus",
                   "power_entity_id": "sensor.boiler_power",
                   "energy_entity_id": "sensor.boiler_energy"},
        "tv": {"name": "TV", "entity_id": "switch.tv", "control_mode": "off",
               "energy_entity_id": "sensor.tv_energy"},
    })

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.writes) for g in gaps] == [("device", {
        "stat_consumption": "sensor.boiler_energy",
        "stat_rate": "sensor.boiler_power", "name": "Boiler"})]


# ── a kWh counter found on the device (a device entry only) ──────────────

def _on_device(hass, entity_id, name="box"):
    """Put ``entity_id`` on a Home Assistant device; its device id."""
    owner = MockConfigEntry(domain="test", title=name)
    owner.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("test", name)})
    domain, object_id = entity_id.split(".")
    made = er.async_get(hass).async_get_or_create(
        domain, "test", f"{name}_{object_id}", config_entry=owner,
        device_id=device.id, suggested_object_id=object_id)
    assert made.entity_id == entity_id
    return device.id


def _device_box(device_id, picks=None, **more):
    """A charger that is a device: the crawler found its sensors."""
    return {"id": "box_1", "device_id": device_id,
            "settings": {"name": "Garage box"},
            "overrides": dict(picks or {}),
            "found": {"ev_total_energy_sensor": BOX_KWH,
                      "ev_charging_power_sensor": "sensor.box_found_power"},
            **more}


async def test_a_counter_found_on_the_device_comes_before_a_helper(energy, hass):
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    _power(hass, "sensor.box_found_power")
    await _statistics(hass, counters=(BOX_KWH,), powers=(BOX_W,))
    entry = _entry({"ev_charger_refs": [_device_box(
        device_id, {"ev_charging_power_sensor": BOX_W})]})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.status, g.id, g.source) for g in gaps] == [
        ("device", es.READY, f"device:{BOX_KWH}", es.SOURCE_FOUND)]
    assert gaps[0].counters == ()
    # the counter is the found one; the power sensor is the user's, never
    # the one the crawler found
    assert gaps[0].writes == {"stat_consumption": BOX_KWH, "stat_rate": BOX_W,
                              "name": "Garage box"}
    assert BOX_KWH in gaps[0].reason and "found" in gaps[0].reason
    assert gaps[0].as_dict()["source"] == "found"

    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])

    assert result["helpers_created"] == [] and _helpers(hass) == []
    assert energy.data["device_consumption"] == [
        {"stat_consumption": BOX_KWH, "stat_rate": BOX_W, "name": "Garage box"}]
    assert result["validation"] == {gaps[0].id: []}
    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_charger_with_only_found_sensors_offers_its_counter_alone(
        energy, hass):
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    _power(hass, "sensor.box_found_power")
    entry = _entry({"ev_charger_refs": [_device_box(device_id)]})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.status, g.source, g.writes) for g in gaps] == [
        (es.READY, "found", {"stat_consumption": BOX_KWH, "name": "Garage box"})]


async def test_a_found_counter_must_sit_on_that_device(energy, hass):
    """Not in the registry, on another device, a charger with no device,
    not a counter: each is today's answer, a helper from the user's sensor."""
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    picks = {"ev_charging_power_sensor": BOX_W}
    helper = [("device", es.NEEDS_COUNTER, f"device:{BOX_W}", "set")]

    async def answer(ref):
        gaps = await es.async_energy_setup_gaps(
            hass, _entry({"ev_charger_refs": [ref]}))
        return [(g.kind, g.status, g.id, g.source) for g in gaps]

    assert await answer(_device_box("dev1", picks)) == helper
    hass.states.async_remove(BOX_KWH)     # the registry takes the free name
    other = _on_device(hass, BOX_KWH, name="another")
    _counter(hass, BOX_KWH)
    assert await answer(_device_box("dev1", picks)) == helper
    assert await answer(_device_box(None, picks)) == helper
    # on its device, but it reads watts: no counter
    _power(hass, BOX_KWH)
    assert await answer(_device_box(other, picks)) == helper
    _counter(hass, BOX_KWH)
    assert await answer(_device_box(other, picks)) == [
        ("device", es.READY, f"device:{BOX_KWH}", "found")]


async def test_a_found_counter_must_be_the_devices_one_total(energy, hass):
    """(#1535 review) A disabled counter, a session counter and one of two
    totals are no "found" counter: the row asks for a counter to be made."""
    picks = {"ev_charging_power_sensor": BOX_W}
    _power(hass, BOX_W)
    helper = [("device", es.NEEDS_COUNTER, f"device:{BOX_W}", "set")]
    found = [("device", es.READY, f"device:{BOX_KWH}", "found")]
    registry = er.async_get(hass)

    async def answer(device_id, **more):
        ref = _device_box(device_id, picks)
        ref["found"].update(more)
        gaps = await es.async_energy_setup_gaps(
            hass, _entry({"ev_charger_refs": [ref]}))
        return [(g.kind, g.status, g.id, g.source) for g in gaps]

    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    assert await answer(device_id) == found

    # disabled: Home Assistant gets no data from it
    registry.async_update_entity(
        BOX_KWH, disabled_by=er.RegistryEntryDisabler.USER)
    assert await answer(device_id) == helper
    registry.async_update_entity(BOX_KWH, disabled_by=None)
    assert await answer(device_id) == found

    # the same sensor is what SEM reads as one session: not the total
    assert await answer(device_id, ev_session_energy_sensor=BOX_KWH) == helper

    # a state class that is no counter
    hass.states.async_set(BOX_KWH, "120.5", {
        "unit_of_measurement": "kWh", "device_class": "energy",
        "state_class": "measurement"})
    assert await answer(device_id) == helper
    _counter(hass, BOX_KWH)

    def beside(object_id):
        made = registry.async_get_or_create(
            "sensor", "test", f"box_{object_id}", device_id=device_id,
            suggested_object_id=object_id)
        _counter(hass, made.entity_id)
        return made.entity_id

    # a session counter beside it does not count as a second total
    assert beside("box_session_energy") == "sensor.box_session_energy"
    assert await answer(device_id) == found
    # a second total on the device: SEM cannot say which, so none
    second = beside("box_meter_reading")
    assert await answer(device_id) == helper
    # ... unless that one is disabled
    registry.async_update_entity(second, disabled_by=er.RegistryEntryDisabler.USER)
    assert await answer(device_id) == found


async def test_a_found_counter_that_says_session_is_not_offered(energy, hass):
    session = "sensor.box_session_energy"
    device_id = _on_device(hass, session)
    _counter(hass, session)
    _power(hass, BOX_W)
    ref = _device_box(device_id, {"ev_charging_power_sensor": BOX_W})
    ref["found"]["ev_total_energy_sensor"] = session
    gaps = await es.async_energy_setup_gaps(
        hass, _entry({"ev_charger_refs": [ref]}))
    assert [(g.status, g.id, g.source) for g in gaps] == [
        (es.NEEDS_COUNTER, f"device:{BOX_W}", "set")]


async def test_a_counter_the_user_set_wins_over_the_found_one(energy, hass):
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    _counter(hass, "sensor.my_box_meter")
    entry = _entry({"ev_charger_refs": [_device_box(
        device_id, {"ev_total_energy_sensor": "sensor.my_box_meter"})]})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.id, g.source) for g in gaps] == [
        ("device:sensor.my_box_meter", "set")]


async def test_a_found_counter_the_user_cleared_or_sem_holds_is_not_offered(
        energy, hass):
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    for off in ("cleared", "held"):
        entry = _entry({"ev_charger_refs": [_device_box(
            device_id, **{off: ["ev_total_energy_sensor"]})]})
        assert await es.async_energy_setup_gaps(hass, entry) == [], off


async def test_a_charger_listed_with_its_found_counter_gets_no_second_entry(
        energy, hass):
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    listed = {"stat_consumption": BOX_KWH}
    await energy.async_update({"device_consumption": [listed]})
    entry = _entry({"ev_charger_refs": [_device_box(
        device_id, {"ev_charging_power_sensor": BOX_W})]})

    # no helper for a charger that is listed, and no field on a guess
    assert await es.async_energy_setup_gaps(hass, entry) == []
    assert energy.data["device_consumption"] == [listed]


async def test_every_gap_says_where_its_sensors_come_from(energy, hass):
    """``source`` on each kind; only a device's counter can be found."""
    device_id = _on_device(hass, BOX_KWH)
    _counter(hass, BOX_KWH)
    for power in ("sensor.meter_in_w", "sensor.meter_out_w"):
        _power(hass, power)
    home = {**_whole_home(hass), "battery_capacity_kwh": 12.5,
            "grid_import_power_entity": "sensor.meter_in_w",
            "grid_export_power_entity": "sensor.meter_out_w",
            "ev_charger_refs": [_device_box(device_id)]}
    entry = _entry(home)

    new = await es.async_energy_setup_gaps(hass, entry)

    assert {g.kind: g.source for g in new} == {
        "solar": "set", "grid": "set", "battery": "set", "device": "found"}
    assert all(g.as_dict()["source"] == g.source for g in new)

    await energy.async_update({"energy_sources": [
        {"type": "solar", "stat_energy_from": PV_KWH,
         "config_entry_solar_forecast": None},
        {**es._empty_grid(), "stat_energy_from": IMPORT_KWH,
         "stat_energy_to": EXPORT_KWH},
        {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
         "stat_energy_to": CHARGE_KWH}]})

    fields = await es.async_energy_setup_gaps(hass, entry)

    assert {(g.kind, g.source) for g in fields} == {
        ("power_sensor", "set"), ("battery_soc", "set"),
        ("battery_capacity", "set"), ("device", "found")}
    assert len([g for g in fields if g.kind == "power_sensor"]) == 2


async def test_solar_grid_and_battery_take_no_found_sensor(energy, hass):
    """A found counter is for a device entry only: the same sensors found
    for solar, grid and battery give nothing, on a device or not."""
    for counter in (PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH, DISCHARGE_KWH):
        _on_device(hass, counter, name=counter.split(".")[1])
        _counter(hass, counter)
    entry = _entry({})
    entry.runtime_data._energy_dashboard_config = SimpleNamespace(
        battery_power_list=[], battery_power_pairs=[],
        battery_unit_counters={"sensor.store_power": (CHARGE_KWH, DISCHARGE_KWH)},
        derived_units={PV_W: PV_KWH}, solar_energy_list=[PV_KWH],
        grid_import_energy=IMPORT_KWH, grid_export_energy=EXPORT_KWH)

    assert await es.async_energy_setup_gaps(hass, entry) == []

    # and with the user's own picks they read as before: picks, "set"
    picked = await es.async_energy_setup_gaps(hass, _entry(_whole_home(hass)))
    assert [(g.kind, g.status, g.source) for g in picked] == [
        ("solar", es.READY, "set"), ("grid", es.READY, "set"),
        ("battery", es.READY, "set")]
    assert picked[0].writes == {
        "type": "solar", "stat_energy_from": PV_KWH, "stat_rate": PV_W,
        "config_entry_solar_forecast": None}
    assert picked[2].writes == {
        "type": "battery", "stat_energy_from": DISCHARGE_KWH,
        "stat_energy_to": CHARGE_KWH, "stat_soc": SOC}


# ── what is refused ──────────────────────────────────────────────────────

async def test_unknown_ids_and_an_empty_list_are_refused(energy, hass):
    entry = _entry(_whole_home(hass))
    with pytest.raises(ServiceValidationError) as unknown:
        await es.async_apply_energy_setup(
            hass, entry, [f"solar:{PV_KWH}", "solar:sensor.not_there"])
    assert unknown.value.translation_key == "energy_setup_not_open"
    assert unknown.value.translation_placeholders == {
        "ids": "solar:sensor.not_there"}
    with pytest.raises(ServiceValidationError) as empty:
        await es.async_apply_energy_setup(hass, entry, [])
    assert empty.value.translation_key == "energy_setup_nothing_named"
    assert energy.data is None, "a refused apply wrote one of its gaps"


async def test_nothing_open_means_nothing_is_touched(energy, hass, monkeypatch):
    entry = _entry({})
    assert await es.async_energy_setup_gaps(hass, entry) == []
    called = []
    monkeypatch.setattr(energy, "async_update",
                        lambda update: called.append(update))
    with pytest.raises(ServiceValidationError):
        await es.async_apply_energy_setup(hass, entry, ["solar:sensor.any"])
    assert called == [] and energy.data is None


async def test_new_entries_home_assistant_refuses_are_not_written(
        energy, hass, monkeypatch):
    """Its manager takes anything; SEM asks its rules first."""
    _power(hass, PV_W)
    entry = _entry({"solar_production_sensor": PV_W})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]
    broken = es.Gap(id=gap.id, kind=gap.kind, status=gap.status,
                    reason=gap.reason, counters=gap.counters,
                    writes={**gap.writes, "config_entry_solar_forecast": 17})
    monkeypatch.setattr(es, "compute_gaps", lambda *_: [broken])

    with pytest.raises(HomeAssistantError) as refused:
        await es.async_apply_energy_setup(hass, entry, [gap.id])

    assert refused.value.translation_key == "energy_setup_write_failed"
    assert energy.data is None
    assert _helpers(hass) == [], "the refusal came after the helper"


def test_every_error_has_its_text():
    from pathlib import Path
    strings = json.loads((Path(es.__file__).parent / "strings.json").read_text())
    for key, holes in {
        "energy_setup_nothing_named": (),
        "energy_setup_not_open": ("{ids}",),
        "energy_setup_not_possible": ("{ids}",),
        "energy_setup_unknown_entry": ("{entry_id}",),
        "energy_setup_settings_invalid": ("{error}",),
        "energy_setup_changed": ("{helpers}",),
        "energy_setup_counter_failed": ("{sensor}", "{error}", "{helpers}"),
        "energy_setup_write_failed": ("{error}", "{helpers}"),
    }.items():
        message = strings["exceptions"][key]["message"]
        assert all(hole in message for hole in holes), key


# ── the action ───────────────────────────────────────────────────────────

def _call(hass, data, context=None):
    return ServiceCall(hass, DOMAIN, "energy_setup", data, context or Context())


def _installed(hass, data):
    entry = _entry(data)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(config=dict(data))
    return entry


async def test_the_action_answers_like_the_functions(energy, hass):
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    entry = _installed(hass, {"ev_charger_refs": [_box()]})

    checked = await es.async_handle_energy_setup(hass, _call(hass, {"action": "check"}))

    gaps = await es.async_energy_setup_gaps(hass, entry)
    assert checked == {"gaps": [g.as_dict() for g in gaps]}
    assert [g["id"] for g in checked["gaps"]] == [f"device:{BOX_KWH}"]
    assert energy.data is None, "check wrote the Energy settings"
    json.dumps(checked)          # an action's answer must be plain data

    applied = await es.async_handle_energy_setup(hass, _call(hass, {
        "action": "apply", "gaps": [gaps[0].id], "entry_id": entry.entry_id}))

    assert applied["applied"] == [gaps[0].id]
    assert applied["written"][gaps[0].id] == energy.data["device_consumption"][0]
    json.dumps(applied)
    # HA's check speaks here: this counter has no statistics yet
    assert [i["type"] for i in applied["validation"][gaps[0].id]] == [
        "statistics_not_defined"]


async def test_a_wrong_entry_id_is_refused(energy, hass):
    _counter(hass, BOX_KWH)
    _installed(hass, {"ev_charger_refs": [_box()]})

    for action in ("check", "apply"):
        with pytest.raises(ServiceValidationError) as refused:
            await es.async_handle_energy_setup(hass, _call(hass, {
                "action": action, "entry_id": "no-such-entry",
                "gaps": [f"device:{BOX_KWH}"]}))
        assert refused.value.translation_key == "energy_setup_unknown_entry"
        assert refused.value.translation_placeholders == {
            "entry_id": "no-such-entry"}
    assert energy.data is None


async def test_both_actions_are_for_admins(
        energy, hass, hass_read_only_user, hass_admin_user):
    _counter(hass, BOX_KWH)
    _installed(hass, {"ev_charger_refs": [_box()]})
    reader = Context(user_id=hass_read_only_user.id)

    for data in ({"action": "check"},
                 {"action": "apply", "gaps": [f"device:{BOX_KWH}"]}):
        with pytest.raises(Unauthorized):
            await es.async_handle_energy_setup(hass, _call(hass, data, reader))
    assert energy.data is None

    admin = Context(user_id=hass_admin_user.id)
    checked = await es.async_handle_energy_setup(
        hass, _call(hass, {"action": "check"}, admin))
    assert len(checked["gaps"]) == 1


async def test_the_registered_action_checks_and_applies(
        recorder_mock, sem_real_hass, sem_config_entry, hass_storage):
    """The real registration, in a SEM that is set up."""
    hass = sem_real_hass
    assert await async_setup_component(hass, "energy", {})
    for entity_id in ("sensor.test_grid_power", "sensor.test_battery_power",
                      "sensor.test_solar_power", "sensor.test_ev_charging_power"):
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.test_battery_soc", "50",
                          {"unit_of_measurement": "%"})
    _counter(hass, "sensor.test_ev_total_energy")
    hass.states.async_set("binary_sensor.test_ev_connected", "off")
    hass.states.async_set("binary_sensor.test_ev_charging", "off")
    hass.states.async_set("number.test_charger_current", "0",
                          {"unit_of_measurement": "A"})
    sem_config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(sem_config_entry.entry_id)
    await hass.async_block_till_done()
    manager = await async_get_manager(hass)
    before = _text(manager.data)

    checked = await hass.services.async_call(
        DOMAIN, "energy_setup", {"action": "check"},
        blocking=True, return_response=True)

    expected = await es.async_energy_setup_gaps(hass, sem_config_entry)
    assert checked == {"gaps": [g.as_dict() for g in expected]}
    assert _text(manager.data) == before, "check wrote the Energy settings"
    # this charger has no device: its sensors are the user's own
    assert [(g["kind"], g["status"]) for g in checked["gaps"]] == [
        ("grid", "not_possible"), ("battery", "not_possible"),
        ("device", "needs_counter")]
    device = checked["gaps"][2]["id"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "energy_setup", {"action": "apply", "gaps": ["nope:x"]},
            blocking=True, return_response=True)
    assert _text(manager.data) == before

    applied = await hass.services.async_call(
        DOMAIN, "energy_setup", {"action": "apply", "gaps": [device]},
        blocking=True, return_response=True)
    await hass.async_block_till_done()

    assert applied["applied"] == [device]
    counter = applied["helpers_created"][0]["entity_id"]
    assert applied["helpers_created"][0]["name"] == "Test Wallbox energy (SEM)"
    assert manager.data["device_consumption"] == [{
        "stat_consumption": counter,
        "stat_rate": "sensor.test_ev_charging_power", "name": "Test Wallbox"}]
    assert manager.data["energy_sources"] == []
    assert set(applied["validation"]) == {device}
