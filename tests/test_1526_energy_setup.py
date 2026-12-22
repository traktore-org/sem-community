"""#1526 — SEM adds what it found to Home Assistant's Energy settings.

``energy_setup.py`` compares what SEM reads (solar, grid, battery, chargers,
loads) with Home Assistant's Energy settings and adds what is missing, only
after the user named it. These tests run in a real Home Assistant with the
``energy`` component and a recorder, so the settings are written through
Home Assistant's own manager and judged by its own check.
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
from homeassistant.exceptions import ServiceValidationError, Unauthorized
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


def _power(hass, entity_id, value="1500"):
    hass.states.async_set(entity_id, value, {
        "unit_of_measurement": "W", "device_class": "power",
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


def _frozen(prefs):
    return json.dumps(prefs, sort_keys=True)


def _by_kind(gaps):
    return {gap.kind: gap for gap in gaps}


def _whole_home(hass):
    for counter in (PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH, DISCHARGE_KWH):
        _counter(hass, counter)
    _power(hass, PV_W)
    _level(hass)
    return {
        "solar_power_sensor": PV_W,
        "solar_energy_sensor": PV_KWH,
        "grid_import_energy_sensor": IMPORT_KWH,
        "grid_export_energy_sensor": EXPORT_KWH,
        "battery_charge_energy_sensor": CHARGE_KWH,
        "battery_discharge_energy_sensor": DISCHARGE_KWH,
        "battery_soc_sensor": SOC,
    }


# ── empty Energy settings ────────────────────────────────────────────────

async def test_empty_settings_give_three_ready_gaps_and_a_clean_apply(energy, hass):
    entry = _entry(_whole_home(hass))
    await _statistics(hass, counters=(PV_KWH, IMPORT_KWH, EXPORT_KWH, CHARGE_KWH,
                                      DISCHARGE_KWH), powers=(PV_W,))

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [g.kind for g in gaps] == ["solar", "grid", "battery"]
    assert {g.status for g in gaps} == {es.READY}
    assert all(g.reason and not g.counters for g in gaps)
    assert energy.data is None, "a check wrote the Energy settings"

    result = await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])

    assert result["ok"] and result["error"] is None
    assert result["applied"] == [g.id for g in gaps]
    assert result["helpers_created"] == []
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


# ── an entry the user made stays as it is ────────────────────────────────

async def test_an_existing_solar_entry_gets_no_second_one_and_stays_unchanged(
        energy, hass):
    user_solar = {"type": "solar", "stat_energy_from": "sensor.my_own_pv",
                  "config_entry_solar_forecast": None, "name": "Roof"}
    await energy.async_update({"energy_sources": [user_solar]})
    before = _frozen(energy.data["energy_sources"][0])
    entry = _entry(_whole_home(hass))

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert "solar" not in _by_kind(gaps)
    assert not [g for g in gaps if g.kind == "power_sensor"], (
        "SEM's solar is another counter: it names no entry here")
    result = await es.async_apply_energy_setup(hass, entry, [g.id for g in gaps])
    assert result["ok"]
    sources = energy.data["energy_sources"]
    assert [s["type"] for s in sources] == ["solar", "grid", "battery"]
    assert _frozen(sources[0]) == before
    assert sources[0] is user_solar


async def test_a_solar_entry_without_power_sensor_gets_only_that(energy, hass):
    data = _whole_home(hass)
    user = [{"type": "solar", "stat_energy_from": PV_KWH,
             "config_entry_solar_forecast": ["abc"]},
            copy.deepcopy(es._empty_grid()) | {"stat_energy_from": IMPORT_KWH},
            {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
             "stat_energy_to": CHARGE_KWH, "stat_soc": SOC, "capacity": 7.5}]
    await energy.async_update({"energy_sources": user})
    entry = _entry(data)

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.writes) for g in gaps] == [
        ("power_sensor", {"stat_rate": PV_W})]
    assert gaps[0].target == {"list": "energy_sources", "type": "solar",
                              "field": "stat_energy_from", "value": PV_KWH}
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert result["ok"]
    assert energy.data["energy_sources"][0] == {**user[0], "stat_rate": PV_W}
    assert energy.data["energy_sources"][1:] == user[1:]


# ── a field added to an entry that exists ────────────────────────────────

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
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert result["ok"]
    assert energy.data["energy_sources"][2] == {**user_battery, "stat_soc": SOC}
    assert energy.data["energy_sources"][:2] == others
    assert result["written"][gaps[0].id] == {**user_battery, "stat_soc": SOC}


async def test_a_battery_size_is_offered_alone_and_only_when_none_is_set(
        energy, hass):
    data = {**_whole_home(hass), "battery_capacity_kwh": 10.0}
    battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
               "stat_energy_to": CHARGE_KWH, "stat_soc": SOC}
    await energy.async_update({"energy_sources": [battery]})
    entry = _entry(data)

    gaps = [g for g in await es.async_energy_setup_gaps(hass, entry)
            if g.kind.startswith("battery")]
    assert [(g.kind, g.writes) for g in gaps] == [
        ("battery_capacity", {"capacity": 10.0})]

    # a size sensor the user picked counts as a size
    await energy.async_update({"energy_sources": [
        {**battery, "entity_capacity": "sensor.store_size"}]})
    assert not [g for g in await es.async_energy_setup_gaps(hass, entry)
                if g.kind.startswith("battery")]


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
        es.build_update(energy.data, [forged], {})


async def test_a_value_set_between_check_and_apply_wins(energy, hass):
    data = _whole_home(hass)
    battery = {"type": "battery", "stat_energy_from": DISCHARGE_KWH,
               "stat_energy_to": CHARGE_KWH}
    await energy.async_update({"energy_sources": [battery]})
    entry = _entry(data)
    stale = _by_kind(await es.async_energy_setup_gaps(hass, entry))["battery_soc"]

    await energy.async_update({"energy_sources": [
        {**battery, "stat_soc": "sensor.my_own_level"}]})
    before = _frozen(energy.data)

    with pytest.raises(ServiceValidationError) as refused:
        await es.async_apply_energy_setup(hass, entry, [stale.id])
    assert refused.value.translation_key == "energy_setup_not_open"
    assert stale.id in refused.value.translation_placeholders["ids"]
    assert _frozen(energy.data) == before


# ── only a watt sensor: Home Assistant's Integral helper counts it ───────

async def test_a_watt_only_solar_gets_a_counter_from_the_integral_helper(
        energy, hass):
    _power(hass, PV_W)
    entry = _entry({"solar_production_sensor": PV_W, "solar_power_sensor": PV_W})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.status) for g in gaps] == [("solar", es.NEEDS_COUNTER)]
    gap = gaps[0]
    assert [(c.field, c.sensor, c.name) for c in gap.counters] == [
        ("stat_energy_from", PV_W, "Solar energy (SEM)")]
    assert PV_W in gap.reason
    assert gap.as_dict()["needs_counter"] == [
        {"field": "stat_energy_from", "sensor": PV_W,
         "name": "Solar energy (SEM)"}]
    assert not hass.config_entries.async_entries("integration"), (
        "a check made a helper")

    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    await hass.async_block_till_done()

    assert result["ok"], result["error"]
    helpers = hass.config_entries.async_entries("integration")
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


async def test_a_failed_write_names_the_counter_it_made_and_keeps_it(
        energy, hass, monkeypatch):
    _power(hass, PV_W)
    entry = _entry({"solar_production_sensor": PV_W})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]

    async def _refuse(update):
        raise RuntimeError("disk full")

    monkeypatch.setattr(energy, "async_update", _refuse)
    result = await es.async_apply_energy_setup(hass, entry, [gap.id])
    await hass.async_block_till_done()

    assert result["ok"] is False and result["applied"] == []
    assert "disk full" in result["error"]
    assert energy.data is None
    made = result["helpers_created"]
    assert len(made) == 1 and made[0]["entity_id"]
    assert len(hass.config_entries.async_entries("integration")) == 1

    # the next check uses that counter: no second helper
    monkeypatch.undo()
    again = await es.async_energy_setup_gaps(hass, entry)
    assert [(g.status, g.writes["stat_energy_from"]) for g in again] == [
        (es.READY, made[0]["entity_id"])]
    result = await es.async_apply_energy_setup(hass, entry, [again[0].id])
    assert result["ok"] and result["helpers_created"] == []
    assert len(hass.config_entries.async_entries("integration")) == 1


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

    result = await es.async_apply_energy_setup(hass, entry, [gap.id])

    assert result["ok"] is False and "nope" in result["error"]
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
    with pytest.raises(ServiceValidationError) as refused:
        await es.async_apply_energy_setup(hass, entry, [gaps["grid"].id])
    assert refused.value.translation_key == "energy_setup_not_possible"
    assert energy.data is None
    assert not hass.config_entries.async_entries("integration")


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


# ── chargers and loads ───────────────────────────────────────────────────

def _charger(**more):
    return {"id": "box_1", "name": "Garage box",
            "ev_charging_power_sensor": BOX_W,
            "ev_total_energy_sensor": BOX_KWH, **more}


async def test_a_charger_with_a_counter_is_a_device_gap(energy, hass):
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    await _statistics(hass, counters=(BOX_KWH,), powers=(BOX_W,))
    user_device = {"stat_consumption": "sensor.fridge_energy", "name": "Fridge"}
    await energy.async_update({"device_consumption": [user_device]})
    entry = _entry({"ev_chargers": [_charger()]})

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.status, g.id) for g in gaps] == [
        ("device", es.READY, f"device:{BOX_KWH}")]
    assert "Garage box" in gaps[0].reason
    result = await es.async_apply_energy_setup(hass, entry, [gaps[0].id])
    assert result["ok"]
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
    entry = _entry({"ev_chargers": [_charger()]})

    assert await es.async_energy_setup_gaps(hass, entry) == []


async def test_a_load_sem_drives_is_a_device_gap_and_a_watched_one_is_not(
        energy, hass):
    _counter(hass, "sensor.boiler_energy")
    _power(hass, "sensor.boiler_power")
    _counter(hass, "sensor.tv_energy")
    rows = {
        "boiler": {"name": "Boiler", "has_control_handle": True,
                   "user_hands_off": False, "power_entity": "sensor.boiler_power",
                   "energy_sensor": "sensor.boiler_energy"},
        "tv": {"name": "TV", "has_control_handle": False,
               "user_hands_off": False, "energy_sensor": "sensor.tv_energy"},
        "ev": {"name": "Box", "has_control_handle": True, "is_ev": True,
               "power_entity": BOX_W},
    }
    entry = _entry({}, )
    entry.runtime_data._device_registry = SimpleNamespace(
        get_devices_for_sensor=lambda: rows)

    gaps = await es.async_energy_setup_gaps(hass, entry)

    assert [(g.kind, g.writes) for g in gaps] == [("device", {
        "stat_consumption": "sensor.boiler_energy",
        "stat_rate": "sensor.boiler_power", "name": "Boiler"})]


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


async def test_settings_home_assistant_refuses_are_not_written(energy, hass):
    """Its manager takes anything; SEM asks its rules first."""
    _counter(hass, BOX_KWH)
    entry = _entry({"ev_chargers": [_charger(name=17)]})
    gap = (await es.async_energy_setup_gaps(hass, entry))[0]
    broken = es.Gap(id=gap.id, kind=gap.kind, status=gap.status,
                    reason=gap.reason,
                    writes={**gap.writes, "name": 17})
    update, _where = es.build_update(energy.data, [broken], {})
    with pytest.raises(Exception, match="name"):
        es._check_shape(update)


# ── the action ───────────────────────────────────────────────────────────

def _call(hass, data, context=None):
    return ServiceCall(hass, DOMAIN, "energy_setup", data, context or Context())


async def test_the_action_answers_like_the_functions(energy, hass):
    _counter(hass, BOX_KWH)
    _power(hass, BOX_W)
    entry = _entry({"ev_chargers": [_charger()]})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(config=dict(entry.data))

    checked = await es.async_handle_energy_setup(hass, _call(hass, {"action": "check"}))

    gaps = await es.async_energy_setup_gaps(hass, entry)
    assert checked == {"gaps": [g.as_dict() for g in gaps]}
    assert [g["id"] for g in checked["gaps"]] == [f"device:{BOX_KWH}"]
    assert energy.data is None, "check wrote the Energy settings"
    json.dumps(checked)          # an action's answer must be plain data

    applied = await es.async_handle_energy_setup(hass, _call(hass, {
        "action": "apply", "gaps": [gaps[0].id]}))

    assert applied["ok"] and applied["applied"] == [gaps[0].id]
    assert applied["written"][gaps[0].id] == energy.data["device_consumption"][0]
    json.dumps(applied)
    # HA's check speaks here: this counter has no statistics yet
    assert [i["type"] for i in applied["validation"][gaps[0].id]] == [
        "statistics_not_defined"]


async def test_apply_is_for_admins(energy, hass, hass_read_only_user):
    _counter(hass, BOX_KWH)
    entry = _entry({"ev_chargers": [_charger()]})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(config=dict(entry.data))
    reader = Context(user_id=hass_read_only_user.id)

    checked = await es.async_handle_energy_setup(
        hass, _call(hass, {"action": "check"}, reader))
    assert len(checked["gaps"]) == 1
    with pytest.raises(Unauthorized):
        await es.async_handle_energy_setup(hass, _call(hass, {
            "action": "apply", "gaps": [checked["gaps"][0]["id"]]}, reader))
    assert energy.data is None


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
    before = _frozen(manager.data)

    checked = await hass.services.async_call(
        DOMAIN, "energy_setup", {"action": "check"},
        blocking=True, return_response=True)

    expected = await es.async_energy_setup_gaps(hass, sem_config_entry)
    assert checked == {"gaps": [g.as_dict() for g in expected]}
    assert checked["gaps"], "this install has sensors Home Assistant lacks"
    assert _frozen(manager.data) == before, "check wrote the Energy settings"

    assert [(g["kind"], g["status"]) for g in checked["gaps"]] == [
        ("solar", "needs_counter"), ("grid", "not_possible"),
        ("battery", "not_possible"), ("device", "ready")]
    solar, _grid, _battery, device = (g["id"] for g in checked["gaps"])
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "energy_setup", {"action": "apply", "gaps": ["nope:x"]},
            blocking=True, return_response=True)
    assert _frozen(manager.data) == before

    applied = await hass.services.async_call(
        DOMAIN, "energy_setup", {"action": "apply", "gaps": [device, solar]},
        blocking=True, return_response=True)
    await hass.async_block_till_done()

    assert applied["ok"], applied["error"]
    assert applied["applied"] == [device, solar]
    counter = applied["helpers_created"][0]["entity_id"]
    assert manager.data["device_consumption"] == [{
        "stat_consumption": "sensor.test_ev_total_energy",
        "stat_rate": "sensor.test_ev_charging_power", "name": "Test Wallbox"}]
    assert manager.data["energy_sources"] == [{
        "type": "solar", "stat_energy_from": counter,
        "stat_rate": "sensor.test_solar_power",
        "config_entry_solar_forecast": None}]
    assert set(applied["validation"]) == {device, solar}
