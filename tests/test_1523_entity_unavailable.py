"""(#1523) What "unavailable" means in SEM, and what it does not.

Home Assistant's rule ``entity-unavailable``: an entity is marked
unavailable when its data cannot be fetched. SEM meets it in part, on
purpose (``quality_scale.yaml`` keeps the rule open):

* SEM's OWN failure is shown. When SEM's update fails, every SEM entity
  goes unavailable, and comes back with the next good update.
* A LOST SOURCE is not shown that way. A source sensor that goes away
  reads as 0, so the house number stays a number and never reads
  "unknown" or "unavailable". That is a project rule, pinned where the
  sources are read (``test_boundary_values.py``,
  ``test_1047_home_holds_a_dark_input.py``).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er

from .test_services_real import _seed_sem_input_sensors

PLATFORMS = {"sensor", "number", "binary_sensor", "switch", "select",
             "button", "time"}


def _sem_states(hass, entry) -> dict:
    """{entity_id: state} of every SEM entity that has a state."""
    registry = er.async_get(hass)
    out = {}
    for row in er.async_entries_for_config_entry(registry, entry.entry_id):
        state = hass.states.get(row.entity_id)
        if state is not None:
            out[row.entity_id] = state.state
    return out


@pytest.fixture
async def running(sem_real_hass, sem_config_entry):
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield hass, entry, entry.runtime_data
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_sems_own_entities_go_unavailable_when_sems_update_fails(running):
    hass, entry, coordinator = running
    before = _sem_states(hass, entry)
    # every platform has entities, and they are up
    assert {e.split(".", 1)[0] for e in before} == PLATFORMS
    up = {e for e, s in before.items() if s != STATE_UNAVAILABLE}
    assert {e.split(".", 1)[0] for e in up} == PLATFORMS

    reader = coordinator._sensor_reader
    works = reader.read_power
    reader.read_power = MagicMock(side_effect=KeyError("grid"))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success is False

    failed = _sem_states(hass, entry)
    still_up = sorted(e for e, s in failed.items() if s != STATE_UNAVAILABLE)
    assert not still_up, f"SEM's update failed, yet these read as fine: {still_up}"

    reader.read_power = works
    for _ in range(2):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.last_update_success is True
    back = {e for e, s in _sem_states(hass, entry).items()
            if s != STATE_UNAVAILABLE}
    assert back >= up       # every one that was up is up again


def test_the_checklist_keeps_the_rule_open_and_says_why():
    from pathlib import Path

    import yaml

    rules = yaml.safe_load((Path(__file__).resolve().parents[1]
                            / "quality_scale.yaml").read_text(encoding="utf-8"))["rules"]
    rule = rules["entity-unavailable"]
    assert rule["status"] == "todo"
    assert "reads as 0" in rule["comment"]
    assert "unknown" in rule["comment"]
