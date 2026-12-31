"""#1523 — how a load's control is found, and what a load's state reads.

Proves the three ways discovery pairs an Energy Dashboard consumer with its
control (its own device in the registry, a matching name, a brand pattern),
which entity wins in each, and what is skipped: a light, an unavailable
switch, a neighbour channel. Runs against Home Assistant's real entity and
device registries.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.solar_energy_management.features import (
    load_device_discovery as LDD,
)
from custom_components.solar_energy_management.features.load_device_discovery import (
    LoadDeviceDiscovery,
)
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry


class _World:
    """Registers entities (with a device when asked) and sets their state."""

    def __init__(self, hass):
        self.hass = hass
        self.entry = MockConfigEntry(domain="plugs", entry_id="plugs-1")
        self.entry.add_to_hass(hass)
        self.ents = er.async_get(hass)
        self.devs = dr.async_get(hass)

    def device(self, name):
        return self.devs.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers={("plugs", name)}, name=name).id

    def add(self, entity_id, device=None, state=None, category=None,
            translation_key=None, **attrs):
        domain, obj = entity_id.split(".", 1)
        made = self.ents.async_get_or_create(
            domain, "plugs", obj, suggested_object_id=obj,
            device_id=self.device(device) if device else None,
            entity_category=category, translation_key=translation_key)
        assert made.entity_id == entity_id
        if state is not None:
            self.hass.states.async_set(entity_id, state, attrs)
        return made

    def state(self, entity_id, state, **attrs):
        self.hass.states.async_set(entity_id, state, attrs)


@pytest.fixture
def world(hass):
    return _World(hass)


@pytest.fixture
def disc(hass, world):
    return LoadDeviceDiscovery(hass)


# ── small readers ──────────────────────────────────────────────────────────


def test_a_watt_setpoint_that_reads_no_number_gives_no_answer(hass, world):
    world.state("number.rod", "heating", unit_of_measurement="W")
    assert LDD.setpoint_is_running(hass, "number.rod") is None


def test_a_watt_setpoint_with_an_unreadable_floor_uses_zero(hass, world):
    world.state("number.rod", "1500", unit_of_measurement="W", min="low")
    assert LDD.setpoint_is_running(hass, "number.rod") is True
    world.state("number.rod", "0", unit_of_measurement="W", min="low")
    assert LDD.setpoint_is_running(hass, "number.rod") is False


def test_a_child_lock_without_a_device_is_not_a_security_device(hass, world):
    world.add("lock.washer_child_lock", category=EntityCategory.CONFIG)
    world.add("lock.front_door")
    assert LDD.security_role_of(hass, "lock.washer_child_lock") == ""
    assert LDD.security_role_of(hass, "lock.front_door") == "lock"


def test_a_control_row_that_is_no_mapping_names_no_entity():
    assert LDD._control_entities("switch.fridge") == []
    assert LDD._control_entities(None) == []


def test_an_unknown_or_unreadable_entity_is_not_a_config_surface(disc, monkeypatch):
    assert disc.is_config_surface("") is False
    assert disc.is_config_surface(None) is False

    def boom(_entity_id):
        raise RuntimeError("registry gone")
    monkeypatch.setattr(disc._entity_registry, "async_get", boom)
    assert disc.is_config_surface("switch.fridge") is False


def test_names_and_ids_without_a_domain(disc):
    assert disc._control_name_matches("", "fridge") is False
    assert disc._control_name_matches("fridge", "") is False
    assert disc._extract_base_name("fridge_power") == "fridge"
    assert disc._generate_device_id_from_energy_sensor("fridge_energy") == (
        disc._generate_device_id_from_energy_sensor("sensor.fridge_energy"))


# ── the Energy Dashboard walk ──────────────────────────────────────────────


async def test_no_energy_dashboard_finds_nothing(disc, monkeypatch, caplog):
    monkeypatch.setattr(LDD, "read_energy_dashboard_config",
                        AsyncMock(return_value=None))
    with caplog.at_level(logging.WARNING, logger=LDD.__name__):
        assert await disc.discover_from_energy_dashboard() == {}
    assert "Energy Dashboard not configured" in caplog.text


async def test_an_energy_dashboard_without_devices_finds_nothing(disc, monkeypatch, caplog):
    monkeypatch.setattr(LDD, "read_energy_dashboard_config",
                        AsyncMock(return_value={"device_consumption": []}))
    monkeypatch.setattr(LDD, "get_all_individual_devices", lambda *_a: [])
    with caplog.at_level(logging.INFO, logger=LDD.__name__):
        assert await disc.discover_from_energy_dashboard() == {}
    assert "No individual devices configured in Energy Dashboard" in caplog.text


async def test_the_walk_skips_a_light_and_pairs_a_plug(disc, world, monkeypatch, caplog):
    world.add("sensor.lamp_energy", device="lamp", state="1.0")
    world.add("light.lamp", device="lamp", state="on")
    world.add("sensor.fridge_energy", device="fridge", state="2.0")
    world.add("switch.fridge", device="fridge", state="on")
    world.state("sensor.fridge_power", "unavailable")
    monkeypatch.setattr(LDD, "read_energy_dashboard_config",
                        AsyncMock(return_value={"device_consumption": ["x"]}))
    monkeypatch.setattr(LDD, "get_all_individual_devices", lambda *_a: [
        {"energy_sensor": "sensor.lamp_energy", "name": "Lamp"},
        {"energy_sensor": "sensor.fridge_energy", "name": "Fridge",
         "power_sensor": "sensor.fridge_power"},
    ])
    with caplog.at_level(logging.DEBUG, logger=LDD.__name__):
        found = await disc.discover_from_energy_dashboard()
    assert list(found) == ["energy_dashboard_fridge"]
    fridge = found["energy_dashboard_fridge"]
    assert fridge["switch_entity"] == "switch.fridge"
    assert fridge["control"] == {"type": "switch", "entity": "switch.fridge",
                                 "discovered_via": "device_registry"}
    assert fridge["power_entity"] is None       # its power sensor is not up
    assert fridge["has_control_handle"] is True
    assert "Skipping Energy Dashboard device 'Lamp'" in caplog.text
    assert "Power sensor sensor.fridge_power not available for Fridge" in caplog.text
    assert "control=switch -> switch.fridge" in caplog.text


# ── strategy 1: the load's own device ──────────────────────────────────────


def test_own_device_a_switch_wins_even_before_its_state_is_loaded(disc, world):
    world.add("sensor.pump_energy", device="pump")
    world.add("number.pump_current", device="pump", state="10")
    world.add("switch.pump", device="pump")              # no state yet
    assert disc.discover_control_for_energy_device("sensor.pump_energy") == {
        "type": "switch", "entity": "switch.pump",
        "discovered_via": "device_registry"}


def test_own_device_a_current_number_is_read_with_its_range(disc, world):
    world.add("sensor.box_energy", device="box")
    world.add("number.box_charging_current", device="box", state="12",
              min=6, max=16)
    assert disc.discover_control_for_energy_device("sensor.box_energy") == {
        "type": "current", "entity": "number.box_charging_current",
        "original_value": 12.0, "min_value": 6, "max_value": 16,
        "discovered_via": "device_registry"}


def test_own_device_a_current_number_without_a_reading_gets_the_defaults(disc, world):
    world.add("sensor.box_energy", device="box")
    world.add("number.box_ampere_limit", device="box", state="unknown")
    control = disc._find_control_in_device(world.device("box"))
    assert control == {"type": "current", "entity": "number.box_ampere_limit",
                       "original_value": None, "min_value": 0, "max_value": 32}

    world.state("number.box_ampere_limit", "full", min=6, max=20)
    control = disc._find_control_in_device(world.device("box"))
    assert (control["original_value"], control["min_value"],
            control["max_value"]) == (None, 6, 20)


def test_own_device_an_input_boolean_is_the_last_choice(disc, world):
    world.add("sensor.heater_energy", device="heater")
    world.add("input_boolean.heater_enable", device="heater", state="off")
    assert disc.discover_control_for_energy_device("sensor.heater_energy") == {
        "type": "input_boolean", "entity": "input_boolean.heater_enable",
        "discovered_via": "device_registry"}


def test_own_device_an_unavailable_switch_is_not_a_control(disc, world):
    world.add("sensor.dryer_energy", device="dryer")
    world.add("switch.dryer_relay", device="dryer", state="unavailable")
    assert disc._find_control_in_device(world.device("dryer")) is None


# ── strategy 2: the name ───────────────────────────────────────────────────


def test_by_name_the_exact_channel_beats_an_extension(disc, world):
    world.state("sensor.kanal_1_energy", "1")
    world.state("switch.kanal_1_relay_status", "unavailable")   # not readable
    world.state("switch.kanal_1_relay", "on")                   # an extension
    world.state("switch.kanal_1_status", "on")                  # the same name
    assert disc.discover_control_for_energy_device("sensor.kanal_1_energy") == {
        "type": "switch", "entity": "switch.kanal_1_status",
        "discovered_via": "name_matching"}


def test_by_name_a_current_number(disc, world):
    world.state("sensor.garage_energy", "1")
    world.state("number.garage_charging_current", "8", min=6, max=16)
    assert disc.discover_control_for_energy_device("sensor.garage_energy") == {
        "type": "current", "entity": "number.garage_charging_current",
        "original_value": 8.0, "min_value": 6, "max_value": 16,
        "discovered_via": "name_matching"}


def test_by_name_a_current_number_that_reads_no_number(disc, world):
    world.state("number.garage_current", "eco")
    control = disc._find_control_by_name("garage")
    assert control["entity"] == "number.garage_current"
    assert control["original_value"] is None


# ── strategy 3: brand patterns ─────────────────────────────────────────────


def test_pattern_a_keba_box_is_driven_by_its_current_service(disc, world):
    world.state("sensor.keba_p30_total_energy", "1")
    world.state("sensor.keba_p30_charging_power", "0")
    control = disc.discover_control_for_energy_device("sensor.keba_p30_total_energy")
    assert control["type"] == "service"
    assert control["service"] == "keba.set_current"
    assert control["param"] == "current"
    assert control["target_entity"].startswith("sensor.keba_p30")
    assert (control["shed_value"], control["restore_value"]) == (6, 16)
    assert control["discovered_via"] == "integration_pattern"


def test_pattern_a_keba_current_number_when_it_has_no_sensor(disc, world):
    world.state("number.keba_current_limit", "10", max=16)
    assert disc._find_control_by_integration("sensor.wallbox_wh", "sensor.KEBA_w") == {
        "type": "current", "entity": "number.keba_current_limit",
        "original_value": 10.0, "min_value": 0, "max_value": 16}

    world.state("number.keba_current_limit", "auto")
    control = disc._find_control_by_integration("sensor.wallbox_wh", "sensor.KEBA_w")
    assert (control["original_value"], control["max_value"]) == (16, 32)


def test_pattern_a_go_e_current_number(disc, world):
    world.state("sensor.go_e_total_energy", "1")
    world.state("number.goe_label", "x")                       # not a current
    world.state("number.goe_amp", "10", max=16)
    assert disc.discover_control_for_energy_device("sensor.go_e_total_energy") == {
        "type": "current", "entity": "number.goe_amp", "original_value": 10.0,
        "min_value": 0, "max_value": 16, "discovered_via": "integration_pattern"}


def test_pattern_a_go_e_number_that_reads_no_number_defaults_to_16(disc, world):
    world.state("number.go_e_current", "auto")
    control = disc._find_control_by_integration("sensor.goe_wh", None)
    assert control["entity"] == "number.go_e_current"
    assert control["original_value"] == 16
    assert control["max_value"] == 32


def test_pattern_a_shelly_extension_switch_when_no_exact_one_reads(disc, world):
    world.state("sensor.shelly_bad_energy", "1")
    world.state("switch.shelly_bad", "unknown")                # exact, not readable
    world.state("switch.shelly_bad_relay_2", "on")             # an extension
    assert disc._find_control_by_integration("sensor.shelly_bad_energy", None) == {
        "type": "switch", "entity": "switch.shelly_bad_relay_2"}


def test_pattern_an_esphome_extension_switch(disc, world):
    world.state("sensor.esphome_pump_energy", "1")
    world.state("switch.esphome_pump", "unavailable")
    world.state("switch.esphome_pump_relay_2", "off")
    assert disc._find_control_by_integration("sensor.esphome_pump_energy", None) == {
        "type": "switch", "entity": "switch.esphome_pump_relay_2"}


def test_pattern_an_easee_box_is_driven_by_its_service(disc):
    control = disc._find_control_by_integration("sensor.easee_home_energy", None)
    assert control["type"] == "service"
    assert control["service"] == "easee.set_charger_max_limit"
    assert (control["shed_value"], control["restore_value"]) == (0, 16)


# ── a load's state ─────────────────────────────────────────────────────────


def test_no_power_sensor_rates_zero_and_a_service_load_follows_its_power(disc, world):
    assert disc._get_device_power_rating(None) == 0.0
    world.state("sensor.box_power", "2300")
    assert disc._is_device_available(None, "sensor.box_power") is True
    state = disc.get_device_current_state({"power_entity": "sensor.box_power"})
    assert state["is_on"] is True and state["current_power"] == 2300.0
    world.state("sensor.box_power", "0")
    assert disc.get_device_current_state(
        {"power_entity": "sensor.box_power"})["is_on"] is False


def test_a_power_reading_that_is_no_number_is_not_a_measurement(disc, world):
    world.state("switch.fridge", "on")
    world.state("sensor.fridge_power", "n/a")
    state = disc.get_device_current_state(
        {"switch_entity": "switch.fridge", "power_entity": "sensor.fridge_power"})
    assert state["power_known"] is False
    assert state["current_power"] == 0.0
    assert state["is_on"] is True


def test_a_watt_setpoint_is_on_by_its_value_and_dated_by_its_newest_state(disc, world, hass):
    world.state("number.rod", "1200", unit_of_measurement="W", min=0)
    world.state("sensor.rod_power", "1180")
    state = disc.get_device_current_state(
        {"switch_entity": "number.rod", "power_entity": "sensor.rod_power"})
    assert state["is_on"] is True
    newest = max(hass.states.get("number.rod").last_updated,
                 hass.states.get("sensor.rod_power").last_updated)
    assert state["last_updated"] == newest
    assert isinstance(newest, datetime) and newest.tzinfo == timezone.utc
