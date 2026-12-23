"""(#1523) The setup reads the switch's last state from Home Assistant itself.

``persisted_flags`` read ``RestoreStateData.last_states``. Home Assistant
2026.12 has no such field, so the read raised, the ``except`` said it at
debug level, and a home whose only record of observer mode was the switch's
last state started with SEM in control. The older tests replace the reading
function, so none of them saw it: this one asks the real store.
"""
from __future__ import annotations

import pytest
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er

from custom_components.solar_energy_management.persisted_flags import (
    resolve_persisted_flag,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
    mock_restore_cache,
)

DOMAIN = "solar_energy_management"
SWITCH = "switch.sem_observer_mode"


@pytest.mark.parametrize(("word", "answer"), [("on", True), ("off", False)])
@pytest.mark.parametrize("registered", [True, False])
async def test_the_last_state_of_the_switch_is_read(hass, word, answer, registered):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    if registered:
        er.async_get(hass).async_get_or_create(
            "switch", DOMAIN, "sem_observer_mode", config_entry=entry,
            suggested_object_id="sem_observer_mode")
    mock_restore_cache(hass, [State(SWITCH, word)])
    assert resolve_persisted_flag(hass, entry, "observer_mode") is answer


async def test_no_record_stays_no_answer(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    mock_restore_cache(hass, [])
    assert resolve_persisted_flag(hass, entry, "observer_mode") is None
