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
    _option_text,
)

from .test_1523_options_pages_real import (  # noqa: F401 — fixtures
    PLATFORM,
    _edit_page,
    _fields,
    _platform_page,
    _save,
    _send,
    _shown,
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


# ── review round 1 ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_value_with_spaces_is_marked_as_the_card_marks_it(dialog):
    hass, add = dialog
    entry = await add(first={**WIRING, "ev_charge_mode_start": " Instant "})
    _wired(hass)
    result = await _edit_page(hass, entry)
    got = _choices(result, "ev_charge_mode_start")
    assert [o["value"] for o in got] == ["Eco", "Instant", " Instant "]
    assert got[-1]["label"] == f" Instant  ({NOTE})"


@pytest.mark.asyncio
async def test_a_number_stored_for_a_phase_value_can_be_saved(dialog):
    """A stored 1 (not "1") made the page refuse every save."""
    hass, add = dialog
    entry = await add(first={**WIRING, "ev_phase_switch_value_1p": 1})
    _wired(hass)
    result = await _edit_page(hass, entry)
    assert _values(result, "ev_phase_switch_value_1p") == ["1", "3"]
    result = await _send(hass, result)
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert card["ev_phase_switch_value_1p"] == "1"


@pytest.mark.asyncio
async def test_the_deye_page_reads_each_name_from_its_own_select(dialog):
    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.inverter_work_mode", "Load First",
                          {"options": ["Load First", "Battery First"]})
    hass.states.async_set("select.inverter_system_mode", "Selling First",
                          {"options": ["Selling First", "Zero Export To Load",
                                       "Zero Export To CT"]})
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "deye_work_mode_entity": "select.inverter_work_mode",
        "deye_system_work_mode_entity": "select.inverter_system_mode"})
    result = await _platform_page(hass, entry)
    work = ["Load First", "Battery First"]
    system = ["Selling First", "Zero Export To Load", "Zero Export To CT"]
    for name in ("work_mode_load_first_option", "work_mode_battery_first_option"):
        assert _values(result, f"{PLATFORM}_{name}") == work, name
    for name in ("system_work_mode_selling_option",
                 "system_work_mode_zero_load_option",
                 "system_work_mode_zero_ct_option"):
        assert _values(result, f"{PLATFORM}_{name}") == system, name


@pytest.mark.asyncio
async def test_the_deye_page_lists_a_select_it_found_itself(dialog):
    """No system select saved: SEM suggests the one that lists the three
    names, and the three fields list its options."""
    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.found_system_mode", "Selling First",
                          {"options": ["Selling First", "Zero Export To Load",
                                       "Zero Export To CT"]})
    result = await _platform_page(hass, entry)
    assert _shown(result, f"{PLATFORM}_system_work_mode_entity") == "select.found_system_mode"
    assert _values(result, f"{PLATFORM}_system_work_mode_selling_option") == [
        "Selling First", "Zero Export To Load", "Zero Export To CT"]


@pytest.mark.asyncio
async def test_a_second_heat_pump_lists_each_contacts_own_options(dialog):
    from .test_1523_options_pages_real import _open, _to

    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.hp2_contact_1", "a", {"options": ["a", "b"]})
    hass.states.async_set("select.hp2_contact_2", "x", {"options": ["x", "y", "z"]})
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "heat_pumps": [{
            "id": "hp2", "name": "Second pump",
            "heat_pump_relay1_entity": "select.hp2_contact_1",
            "heat_pump_relay2_entity": "select.hp2_contact_2",
            "heat_pump_relay1_on_value": "b", "heat_pump_relay1_off_value": "a",
            "heat_pump_relay2_on_value": "gone", "heat_pump_relay2_off_value": "x"}]})
    result = await _to(hass, await _open(hass, entry), "heat_pump_menu")
    result = await _send(hass, result, {"action": "edit_heat_pump:0"})
    assert result["step_id"] == "heat_pump_unit"
    assert _values(result, "heat_pump_relay1_on_value") == ["a", "b"]
    assert _values(result, "heat_pump_relay1_off_value") == ["a", "b"]
    assert _values(result, "heat_pump_relay2_off_value") == ["x", "y", "z"]
    got = _choices(result, "heat_pump_relay2_on_value")
    assert [o["value"] for o in got] == ["x", "y", "z", "gone"]
    assert got[-1]["label"] == f"gone ({NOTE})"


@pytest.mark.asyncio
async def test_the_add_page_lists_the_selects_of_the_charger_it_found(dialog):
    from unittest.mock import patch

    from .test_1523_options_pages_real import PKG, _open, _second_charger, _to

    hass, add = dialog
    entry = await add()
    _wired(hass)
    found = {**_second_charger(), "ev_charge_mode_entity": MODE,
             "ev_charge_mode_start": "Instant", "ev_charge_mode_stop": "Off",
             "ev_phase_switch_entity": PHASE}
    with patch(f"{PKG}.hardware_detection.discover_all_ev_chargers_from_registry",
               return_value=[found]):
        result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
        result = await _send(hass, result, {"action": "add_charger"})
    assert result["step_id"] == "ev_charger_add"
    assert _values(result, "ev_charge_mode_start") == ["Eco", "Instant"]
    stop = _choices(result, "ev_charge_mode_stop")
    assert [o["value"] for o in stop] == ["Eco", "Instant", "Off"]
    assert stop[-1]["label"] == f"Off ({NOTE})"
    assert _values(result, "ev_phase_switch_value_1p") == ["1", "3"]
    assert _values(result, "ev_phase_switch_value_3p") == ["1", "3"]


# ── review round 2 ───────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("blank", [" ", "\t", "  "])
async def test_a_value_of_only_spaces_is_not_marked_and_stays(dialog, blank):
    """The card does the same: nothing to keep or mark, and a save without
    a change leaves it as it was."""
    hass, add = dialog
    entry = await add(first={**WIRING, "ev_charge_mode_start": blank})
    _wired(hass)
    result = await _edit_page(hass, entry)
    assert _values(result, "ev_charge_mode_start") == ["Eco", "Instant"]
    result = await _send(hass, result)
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert card["ev_charge_mode_start"] == blank


def test_option_text_keeps_a_zero_unset_only_for_a_charger():
    """A charger reads a stored 0 as "no value" and "0" as a value: the page
    must not turn one into the other. A heat pump contact reads 0 as "0"."""
    assert _option_text(None) is None
    assert _option_text(None, zero_unset=True) is None
    assert _option_text(2) == "2"
    assert _option_text(0) == "0"
    assert _option_text(0, zero_unset=True) is None
    assert _option_text(False, zero_unset=True) is None
    assert _option_text("0", zero_unset=True) == "0"
    assert _option_text(3, zero_unset=True) == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ev_charge_mode_start", "ev_phase_switch_value_3p"])
async def test_a_stored_zero_on_a_charger_is_still_no_value_after_a_save(dialog, key):
    hass, add = dialog
    entry = await add(first={**WIRING, key: 0})
    _wired(hass, mode_options=("0", "1"), phase_options=("0", "1", "3"))
    result = await _edit_page(hass, entry)
    assert not _fields(result)[key].get("description", {}).get("suggested_value")
    result = await _send(hass, result)
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert not card.get(key), f"a stored 0 became {card.get(key)!r}: SEM would now use it"


@pytest.mark.asyncio
async def test_the_first_heat_pump_reads_each_contacts_own_select(dialog):
    from .test_1523_options_pages_real import _open, _to

    hass, add = dialog
    entry = await add()
    hass.states.async_set("select.hp_contact_1", "0", {"options": ["0", "1"]})
    hass.states.async_set("select.hp_contact_2", "a", {"options": ["a", "b", "c"]})
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "heat_pump_relay1_entity": "select.hp_contact_1",
        "heat_pump_relay2_entity": "select.hp_contact_2"})
    result = await _to(hass, await _open(hass, entry), "heat_pump")
    assert _values(result, "heat_pump_relay1_on_value") == ["0", "1"]
    assert _values(result, "heat_pump_relay1_off_value") == ["0", "1"]
    assert _values(result, "heat_pump_relay2_on_value") == ["a", "b", "c"]
    assert _values(result, "heat_pump_relay2_off_value") == ["a", "b", "c"]
