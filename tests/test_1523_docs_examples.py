"""(#1523) The automation examples in the user guide are true today.

Home Assistant's rule ``docs-examples``. The guide has two examples. An
example that names an entity or an action SEM does not have would send a
user to an error, so each one is checked here against the code: every SEM
entity it reads exists, every SEM action exists with those fields, and
every value is one the action takes.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from custom_components.solar_energy_management.binary_sensor import (
    BINARY_SENSOR_TYPES,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.plan_override import (
    ACTIONS as PLAN_OVERRIDE_ACTIONS, MAX_OVERRIDE_MINUTES,
)
from custom_components.solar_energy_management.sensor import SENSOR_TYPES

ROOT = Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")
SERVICES = yaml.safe_load((ROOT / "services.yaml").read_text(encoding="utf-8"))
KEYS = {"sensor": {d.key for d in SENSOR_TYPES},
        "binary_sensor": {d.key for d in BINARY_SENSOR_TYPES}}
_ENTITY = re.compile(r"\b(sensor|binary_sensor)\.sem_([a-z0-9_]+)")


def _section() -> str:
    start = GUIDE.index("\n## Automation examples\n")
    return GUIDE[start:GUIDE.index("\n## ", start + 1)]


def _blocks() -> list:
    return [yaml.safe_load(text)
            for text in re.findall(r"```yaml\n(.*?)```", _section(), re.S)]


def _walk(node):
    """Every dict inside a parsed example."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _sem_calls() -> list:
    return [(step["action"].split(".", 1)[1], step.get("data") or {})
            for block in _blocks() for step in _walk(block)
            if isinstance(step.get("action"), str)
            and step["action"].startswith(f"{DOMAIN}.")]


def test_the_guide_has_two_examples_that_parse():
    assert "(#automation-examples)" in GUIDE
    blocks = _blocks()
    assert len(blocks) == 2
    assert isinstance(blocks[0], list) and "triggers" in blocks[0][0]
    assert "sequence" in blocks[1]["charge_car_one_hour"]


def _entities_named() -> list:
    """Every SEM entity id in the section; a per-charger name is written
    with ``<id>`` and is read with the first charger's id."""
    section = _section().replace("sem_charger_<id>_", "sem_charger_ev_charger_")
    return sorted({f"{platform}.sem_{key}"
                   for platform, key in _ENTITY.findall(section)})


def test_every_sem_entity_an_example_reads_is_a_declared_one():
    named = _entities_named()
    assert named == [
        "binary_sensor.sem_ev_charging", "binary_sensor.sem_ev_connected",
        "sensor.sem_charger_ev_charger_session_energy",
        "sensor.sem_charging_state", "sensor.sem_session_energy"]
    for entity_id in named:
        platform, key = entity_id.split(".sem_")
        if not key.startswith("charger_"):
            assert key in KEYS[platform], entity_id


@pytest.mark.asyncio
async def test_a_running_sem_with_a_charger_has_those_entities(
        sem_real_hass, sem_config_entry):
    """The ids as Home Assistant has them, on a home with one charger."""
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in _entities_named():
        assert hass.states.get(entity_id) is not None, entity_id
    assert hass.states.get("binary_sensor.sem_ev_charging").state in ("on", "off")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def test_every_sem_action_of_an_example_exists_with_those_fields():
    calls = _sem_calls()
    assert [name for name, _data in calls] == ["plan_override"]
    for name, data in calls:
        fields = SERVICES[name]["fields"]
        assert set(data) <= set(fields), (name, set(data) - set(fields))
        required = {k for k, v in fields.items() if v.get("required")}
        assert required <= set(data), (name, required - set(data))


def test_the_values_are_ones_the_action_takes():
    (_name, data), = _sem_calls()
    assert data["action"] in PLAN_OVERRIDE_ACTIONS
    assert data["action"] == "force"            # one of the two acted on
    assert 1 <= data["minutes"] <= min(MAX_OVERRIDE_MINUTES, 24 * 60)
    assert data["user_now"] is True
    # the id of the first charger a setup makes
    assert data["device_id"] == "ev_charger"
    flow = (ROOT / "config_flow.py").read_text(encoding="utf-8")
    assert 'charger_0 = {"id": "ev_charger", "name": "EV Charger"}' in flow


@pytest.mark.parametrize("action", ["plan_override_clear"])
def test_an_action_the_text_names_exists(action):
    assert f"`{DOMAIN}.{action}`" in _section()
    assert action in SERVICES
    assert "device_id" in SERVICES[action]["fields"]


def test_the_states_the_first_example_waits_for_are_real():
    """A binary sensor is "on" or "off"; the example uses both."""
    automation = _blocks()[0][0]
    trigger = automation["triggers"][0]
    assert (trigger["from"], trigger["to"]) == ("on", "off")
    assert automation["conditions"][0]["state"] == "on"
