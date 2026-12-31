"""(#1572) A setting that holds one option of a select shows the entity's own list.

Run through Home Assistant's flow manager, like the other option pages:

* the charger edit page lists the options of the charger's mode select and
  phase select; a saved value the select does not list stays in the list,
  marked, and a save keeps it;
* a select that lists nothing yet (not loaded) leaves the value free text;
* the Deye page lists the options of its work-mode select once it is saved.
"""
from __future__ import annotations

import pytest

from custom_components.solar_energy_management.config_flow import (
    _listed_options,
    _option_field,
)

from .test_1523_options_pages_real import (  # noqa: F401 — fixtures
    PLATFORM,
    _edit_page,
    _fields,
    _platform_page,
    _save,
    _send,
    dialog,
    quiet_discovery,
)

NOTE = "not an option of this entity"
MODE = "select.garage_mode"
PHASE = "select.garage_phase"


def _choices(result: dict, name: str) -> list[dict] | None:
    """The list a page shows in a field; None when it is free text."""
    selector = _fields(result)[name]["selector"]
    return selector["select"]["options"] if "select" in selector else None


def _values(result: dict, name: str) -> list[str] | None:
    got = _choices(result, name)
    return None if got is None else [o["value"] for o in got]


def _wired(hass, mode_options=("Eco", "Instant"), phase_options=("1", "3")) -> None:
    hass.states.async_set(MODE, "Eco", {"options": list(mode_options)})
    hass.states.async_set(PHASE, "3", {"options": list(phase_options)})


WIRING = {"ev_charge_mode_entity": MODE, "ev_charge_mode_start": "Instant",
          "ev_charge_mode_stop": "Eco", "ev_phase_switch_entity": PHASE,
          "ev_phase_switch_value_1p": "1", "ev_phase_switch_value_3p": "3"}


@pytest.mark.asyncio
async def test_the_charger_page_lists_the_options_of_its_selects(dialog):
    hass, add = dialog
    entry = await add(first=WIRING)
    _wired(hass)
    result = await _edit_page(hass, entry)
    assert _values(result, "ev_charge_mode_start") == ["Eco", "Instant"]
    assert _values(result, "ev_charge_mode_stop") == ["Eco", "Instant"]
    assert _values(result, "ev_phase_switch_value_1p") == ["1", "3"]
    assert _values(result, "ev_phase_switch_value_3p") == ["1", "3"]
    assert _fields(result)["ev_charge_mode_start"]["selector"]["select"]["custom_value"]


@pytest.mark.asyncio
async def test_a_saved_value_the_select_lost_is_marked_and_kept(dialog):
    hass, add = dialog
    entry = await add(first={**WIRING, "ev_charge_mode_start": "Fast"})
    _wired(hass)
    result = await _edit_page(hass, entry)
    assert _values(result, "ev_charge_mode_start") == ["Eco", "Instant", "Fast"]
    marked = _choices(result, "ev_charge_mode_start")[-1]
    assert marked["label"] == f"Fast ({NOTE})"

    result = await _send(hass, result, {"ev_charge_mode_start": "Fast"})
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert card["ev_charge_mode_start"] == "Fast"
    assert card["ev_charge_mode_stop"] == "Eco"


@pytest.mark.asyncio
async def test_a_select_with_no_list_yet_leaves_the_value_free_text(dialog):
    hass, add = dialog
    entry = await add(first={**WIRING, "ev_charge_mode_start": "Fast"})
    hass.states.async_set(MODE, "unavailable")      # no options attribute
    result = await _edit_page(hass, entry)
    assert _choices(result, "ev_charge_mode_start") is None
    result = await _send(hass, result, {"ev_charge_mode_start": "Fast"})
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert card["ev_charge_mode_start"] == "Fast"


@pytest.mark.asyncio
async def test_the_deye_page_lists_its_select_once_the_select_is_saved(dialog):
    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.inverter_work_mode", "Load First",
                          {"options": ["Load First", "Battery First"]})
    hass.states.async_set("select.inverter_system_mode", "Selling First",
                          {"options": ["Selling First", "Zero Export To CT"]})
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "deye_work_mode_entity": "select.inverter_work_mode",
        "deye_system_work_mode_entity": "select.inverter_system_mode"})

    result = await _platform_page(hass, entry)
    assert _values(result, f"{PLATFORM}_work_mode_load_first_option") == ["Load First", "Battery First"]
    # the saved value Zero Export To Load is not in the system list: kept, marked
    got = _choices(result, f"{PLATFORM}_system_work_mode_zero_load_option")
    assert [o["value"] for o in got] == ["Selling First", "Zero Export To CT", "Zero Export To Load"]
    assert got[-1]["label"] == f"Zero Export To Load ({NOTE})"


@pytest.mark.asyncio
async def test_the_deye_page_stays_text_until_a_select_is_saved(dialog):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)
    assert _choices(result, f"{PLATFORM}_work_mode_load_first_option") is None


def test_option_field_without_hass_or_entity_is_free_text():
    assert _listed_options(None, "select.x") == []
    sel = _option_field(None, "select.x", "v", NOTE)
    assert sel.__class__.__name__ == "TextSelector"


@pytest.mark.asyncio
async def test_the_heat_pump_page_lists_the_options_of_a_select_contact(dialog):
    from .test_1523_options_pages_real import _open, _to

    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.hp_contact_1", "0", {"options": ["0", "1", "2"]})
    hass.states.async_set("text.hp_contact_2", "0")
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "heat_pump_relay1_entity": "select.hp_contact_1",
        "heat_pump_relay2_entity": "text.hp_contact_2",
        "heat_pump_relay1_on_value": "7", "heat_pump_relay2_on_value": "1000"})
    result = await _to(hass, await _open(hass, entry), "heat_pump")
    assert _values(result, "heat_pump_relay1_off_value") == ["0", "1", "2"]
    got = _choices(result, "heat_pump_relay1_on_value")
    assert [o["value"] for o in got] == ["0", "1", "2", "7"]
    assert got[-1]["label"] == f"7 ({NOTE})"
    assert _choices(result, "heat_pump_relay2_on_value") is None
