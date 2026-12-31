"""(#1523) The options dialog's side pages, run by Home Assistant's flow manager.

Home Assistant's rule ``config-flow-test-coverage``.
``test_1523_config_flow_real.py`` walks the setup flow, the reconfigure
flow and the options dialog's main path. This file takes the pages that
path does not show:

* a charger edited, and a charger removed,
* the page per battery (its own discharge limit and end-of-charge level),
* the phase guard's sensor page,
* the page of the battery platform that is driven by six programs,
* the page that names the PV strings.

Each is opened, filled and saved through
``hass.config_entries.options``; the test reads what the entry stores
after the save, and sends each page what it refuses. A page that needs a
running SEM gets one: the real integration, set up on a real Home
Assistant.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
)
from custom_components.solar_energy_management.tests.schema_fields import (
    field_list,
)

from .test_990_no_charger_dialog import _browser_submit
from .test_1523_config_flow_real import _own_current_entity, _seed_charger
from .test_services_real import _seed_sem_input_sensors

PKG = "custom_components.solar_energy_management"
SECOND = "ev_charger_2"


# ── helpers ──────────────────────────────────────────────────────────────

def _fields(result: dict) -> dict:
    """{field name: field} of the page shown."""
    return {f["name"]: f for f in field_list(result["data_schema"])}


def _shown(result: dict, name: str):
    """What the page shows in a field: its suggested value, else its default."""
    field = _fields(result)[name]
    suggested = (field.get("description") or {}).get("suggested_value")
    return suggested if suggested is not None else field.get("default")


async def _open(hass, entry) -> dict:
    return await hass.config_entries.options.async_init(entry.entry_id)


async def _send(hass, result, typed: dict | None = None) -> dict:
    """Submit the page as the browser does, with what the user typed."""
    return await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=_browser_submit(result, typed))


async def _to(hass, result, step: str, answers: dict | None = None) -> dict:
    """Take each page as shown until ``step`` shows. ``answers`` maps a
    page on the way to what the user types there."""
    answers = dict(answers or {})
    for _ in range(40):
        assert result["type"] is FlowResultType.FORM, result
        assert not result.get("errors"), (result["step_id"], result["errors"])
        if result["step_id"] == step:
            return result
        result = await _send(hass, result, answers.pop(result["step_id"], None))
    raise AssertionError(f"the dialog never showed {step!r}")


async def _save(hass, result, answers: dict | None = None) -> dict:
    """Take each page as shown to the end of the dialog; the saved options."""
    answers = dict(answers or {})
    for _ in range(40):
        if result["type"] is not FlowResultType.FORM:
            break
        assert not result.get("errors"), (result["step_id"], result["errors"])
        result = await _send(hass, result, answers.pop(result["step_id"], None))
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    return result["data"]


def _second_charger() -> dict:
    return {
        "id": SECOND, "name": "Guest Wallbox",
        "ev_connected_sensor": "binary_sensor.guest_ev_connected",
        "ev_charging_sensor": "binary_sensor.guest_ev_charging",
        "ev_charging_power_sensor": "sensor.guest_ev_charging_power",
        "ev_current_control_entity": "number.guest_charger_current",
        "min_current": 6, "max_current": 16, "vehicle_min_current": 6,
        "phases": 3, "voltage": 230, "charge_mode": "min_plus_solar",
        "daily_ev_target": 10, "daily_ev_target_max": 50,
        "ev_target_soc": 80, "ev_target_soc_max": 100,
        "ev_target_type": "kwh", "ev_target_time": "07:00",
        "ev_surplus_priority": 4,
    }


def _home(entry, *, chargers: int = 1, first: dict | None = None) -> MockConfigEntry:
    """The fixture's home, its charger set through its own number entity
    (what the pickers offer). ``chargers=2`` adds a guest wallbox;
    ``first`` is more wiring for the first charger."""
    base = _own_current_entity(entry)
    cards = [{**base.data["ev_chargers"][0], **(first or {})}]
    if chargers == 2:
        cards.append(_second_charger())
    return MockConfigEntry(
        domain=DOMAIN, version=base.version, minor_version=base.minor_version,
        unique_id=DOMAIN, title="SEM",
        data={**base.data, "ev_chargers": cards}, options=dict(base.options))


def _seed(hass) -> None:
    _seed_sem_input_sensors(hass)
    _seed_charger(hass)
    for entity_id in ("binary_sensor.guest_ev_connected",
                      "binary_sensor.guest_ev_charging"):
        hass.states.async_set(entity_id, "off")
    hass.states.async_set("sensor.guest_ev_charging_power", "0", {
        "unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set("number.guest_charger_current", "6")
    hass.states.async_set("switch.garage_enable", "on")


async def _start(hass, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def _stop(hass, entry) -> None:
    await hass.async_block_till_done()
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
def quiet_discovery():
    """No charger of a known integration on this box."""
    with patch(f"{PKG}.hardware_detection."
               "discover_all_ev_chargers_from_registry", return_value=[]):
        yield


@pytest.fixture
def dialog(sem_real_hass, sem_config_entry, quiet_discovery):
    """A home whose SEM has run and is stopped now: the entry holds what a
    start leaves in it, and no coordinator. Enough for the pages that ask
    the entry only, and what the pages that ask a running SEM must cope
    with."""
    hass = sem_real_hass
    _seed(hass)

    async def _add(**kwargs) -> MockConfigEntry:
        entry = _home(sem_config_entry, **kwargs)
        await _start(hass, entry)
        await _stop(hass, entry)
        assert entry.state is ConfigEntryState.NOT_LOADED
        assert not hasattr(entry, "runtime_data")
        return entry

    return hass, _add


@pytest.fixture
async def running(sem_real_hass, sem_config_entry, quiet_discovery):
    """A running SEM: the real integration, set up. Yields the entry and
    its coordinator, and unloads at the end."""
    hass = sem_real_hass
    _seed(hass)
    entry = _home(sem_config_entry)
    await _start(hass, entry)
    yield hass, entry, entry.runtime_data
    await _stop(hass, entry)


# ── the charger menu ─────────────────────────────────────────────────────

def _menu_actions(result: dict) -> list[str]:
    options = _fields(result)["action"]["selector"]["select"]["options"]
    return [o["value"] for o in options]


@pytest.mark.asyncio
async def test_the_menu_offers_what_this_home_has(dialog):
    hass, add = dialog
    result = await _to(hass, await _open(hass, await add()), "ev_charger_menu")
    # one charger: nothing to remove; SEM is not running: no PV strings
    assert _menu_actions(result) == [
        "continue", "edit_charger:ev_charger", "add_charger"]
    for not_offered in ("remove_charger", "rename_pv", "edit_charger:gone"):
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"], user_input={"action": not_offered})


# ── a charger edited ─────────────────────────────────────────────────────

async def _edit_page(hass, entry, charger_id: str = "ev_charger") -> dict:
    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    result = await _send(hass, result, {"action": f"edit_charger:{charger_id}"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ev_charger_edit"
    return result


@pytest.mark.asyncio
async def test_a_charger_is_edited_and_the_edit_is_stored(dialog):
    hass, add = dialog
    entry = await add()
    (before,) = (dict(c) for c in entry.options["ev_chargers"])

    result = await _edit_page(hass, entry)
    # the page opens on what is saved
    assert _shown(result, "charger_name") == "Test Wallbox"
    assert _shown(result, "ev_charging_power_sensor") == before["ev_charging_power_sensor"]
    assert _shown(result, "ev_current_control_entity") == before["ev_current_control_entity"]

    typed = {"charger_name": "Garage",
             "ev_charging_power_sensor": "sensor.garage_power",
             "ev_start_stop_entity": "switch.garage_enable",
             "ev_surplus_priority": 2}
    result = await _send(hass, result, typed)
    assert result["step_id"] == "ev_charger_menu"      # saved to the draft
    assert not result.get("errors")
    # nothing is stored before the dialog's last page
    assert entry.options["ev_chargers"] == [before]

    saved = await _save(hass, result)
    assert entry.options == saved
    (card,) = entry.options["ev_chargers"]
    assert card["id"] == "ev_charger"
    assert card["name"] == "Garage"
    assert card["ev_charging_power_sensor"] == "sensor.garage_power"
    assert card["ev_start_stop_entity"] == "switch.garage_enable"
    assert card["ev_surplus_priority"] == 2
    # every other saved value of the charger is as it was
    kept = {k: v for k, v in before.items()
            if k not in ("name", "ev_charging_power_sensor", "ev_surplus_priority")}
    assert {k: card.get(k) for k in kept} == kept


@pytest.mark.asyncio
async def test_a_field_emptied_on_the_edit_page_is_stored_empty(dialog):
    hass, add = dialog
    entry = await add(first={"ev_start_stop_entity": "switch.garage_enable"})
    (card,) = entry.options["ev_chargers"]

    result = await _edit_page(hass, entry)
    assert _shown(result, "ev_start_stop_entity") == "switch.garage_enable"
    result = await _send(hass, result, {"ev_start_stop_entity": ""})
    await _save(hass, result)

    (stored,) = entry.options["ev_chargers"]
    assert not stored.get("ev_start_stop_entity")
    assert stored["ev_current_control_entity"] == card["ev_current_control_entity"]


@pytest.mark.asyncio
async def test_the_edit_page_refuses_a_phase_value_its_number_cannot_take(dialog):
    """The one error the page raises itself. Nothing is saved, and the
    page comes back with what was typed, to be put right."""
    hass, add = dialog
    entry = await add()
    hass.states.async_set("number.test_phase_switch", "3", {"min": 0, "max": 32})

    result = await _edit_page(hass, entry)
    typed = {"charger_name": "Garage",
             "ev_phase_switch_entity": "number.test_phase_switch",
             "ev_phase_switch_value_1p": "1000",
             "ev_phase_switch_value_3p": "3"}
    result = await _send(hass, result, typed)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ev_charger_edit"
    assert result["errors"] == {"base": "phase_switch_value_out_of_range"}
    assert _shown(result, "charger_name") == "Garage"
    assert _shown(result, "ev_phase_switch_value_1p") == "1000"

    # put right on the same page
    result = await _send(hass, result, {"ev_phase_switch_value_1p": "1"})
    assert result["step_id"] == "ev_charger_menu"
    assert not result.get("errors")
    await _save(hass, result)
    (card,) = entry.options["ev_chargers"]
    assert card["name"] == "Garage"
    assert card["ev_phase_switch_entity"] == "number.test_phase_switch"
    assert card["ev_phase_switch_value_1p"] == "1"
    assert card["ev_phase_switch_value_3p"] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [
    {"ev_connected_sensor": "switch.not_a_sensor"},     # a picker's domain
    {"ev_current_control_entity": "sensor.not_a_number"},
    {"ev_surplus_priority": 11},                        # a slider's range
    {"charger_name": 5},                                # a text field
])
async def test_home_assistant_refuses_what_the_edit_page_cannot_take(dialog, typed):
    hass, add = dialog
    entry = await add()
    result = await _edit_page(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={**_browser_submit(result), **typed})
    # the page is still open, and takes a good answer
    result = await _send(hass, result, {"charger_name": "Garage"})
    assert result["step_id"] == "ev_charger_menu"


@pytest.mark.asyncio
async def test_the_second_charger_is_edited_and_the_first_is_untouched(dialog):
    hass, add = dialog
    entry = await add(chargers=2)
    first = dict(entry.options["ev_chargers"][0])

    result = await _edit_page(hass, entry, SECOND)
    assert _shown(result, "charger_name") == "Guest Wallbox"
    result = await _send(hass, result, {"charger_name": "Carport",
                                        "daily_ev_target": 20})
    await _save(hass, result)

    one, two = entry.options["ev_chargers"]
    assert (one["id"], two["id"]) == ("ev_charger", SECOND)
    assert two["name"] == "Carport"
    assert two["daily_ev_target"] == 20
    assert {k: one.get(k) for k in first} == first


# ── a charger removed ────────────────────────────────────────────────────

async def _remove_page(hass, entry) -> dict:
    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    assert "remove_charger" in _menu_actions(result)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"action": "remove_charger"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "ev_charger_remove"
    return result


@pytest.mark.asyncio
async def test_a_charger_is_removed_and_stays_removed(dialog):
    hass, add = dialog
    entry = await add(chargers=2)

    result = await _remove_page(hass, entry)
    # a working first charger is not offered: the second one is
    picker = _fields(result)["charger_to_remove"]
    assert picker["required"] is True
    assert [o["value"] for o in picker["selector"]["select"]["options"]] == [SECOND]

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"charger_to_remove": SECOND})
    assert result["step_id"] == "ev_charger_menu"
    # one charger left: the menu offers no removal any more
    assert _menu_actions(result) == [
        "continue", "edit_charger:ev_charger", "add_charger"]
    # nothing is stored before the dialog's last page
    assert len(entry.options["ev_chargers"]) == 2

    await _save(hass, result)
    assert [c["id"] for c in entry.options["ev_chargers"]] == ["ev_charger"]
    assert SECOND not in [c.get("id") for c in entry.data.get("ev_chargers") or []]
    # the next start does not bring it back
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [c["id"] for c in entry.options["ev_chargers"]] == ["ev_charger"]
    assert list(entry.runtime_data._ev_devices) == ["ev_charger"]
    await _stop(hass, entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    {},                                     # nothing picked
    {"charger_to_remove": "ev_charger"},    # the working first charger
    {"charger_to_remove": "no_such_charger"},
])
async def test_home_assistant_refuses_what_the_remove_page_cannot_take(
        dialog, answer):
    hass, add = dialog
    entry = await add(chargers=2)
    result = await _remove_page(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=answer)
    assert len(entry.options["ev_chargers"]) == 2
    # the page is still open, and takes a good answer
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"charger_to_remove": SECOND})
    assert result["step_id"] == "ev_charger_menu"


# ── the page per battery ─────────────────────────────────────────────────

LIMITS = "battery_discharge_control_entities"
ENDS = "battery_charge_end_soc_entities"


def _two_batteries(coordinator) -> None:
    """The running SEM found two batteries with their own controls."""
    coordinator.battery_control_slugs = ("b1", "b2")


@pytest.mark.asyncio
async def test_each_battery_gets_its_own_page_and_its_answer_is_stored(running):
    hass, entry, coordinator = running
    _two_batteries(coordinator)

    result = await _to(hass, await _open(hass, entry), "settings_battery_limit")
    assert result["description_placeholders"]["battery"] == "B1"
    assert result["description_placeholders"]["sensor"] == "sensor.sem_battery_b1_power"
    assert sorted(_fields(result)) == [
        "battery_charge_end_soc_entity", "battery_discharge_control_entity"]
    assert _shown(result, "battery_discharge_control_entity") is None

    result = await _send(hass, result, {
        "battery_discharge_control_entity": "number.pack_a_max_discharge",
        "battery_charge_end_soc_entity": "number.pack_a_end_of_charge"})
    assert result["step_id"] == "settings_battery_limit"
    assert result["description_placeholders"]["battery"] == "B2"
    result = await _send(hass, result, {
        "battery_discharge_control_entity": "number.pack_b_max_discharge"})
    assert result["step_id"] == "settings_ev"

    await _save(hass, result)
    assert entry.options[LIMITS] == [
        "number.pack_a_max_discharge", "number.pack_b_max_discharge"]
    assert entry.options[ENDS] == ["number.pack_a_end_of_charge", None]


@pytest.mark.asyncio
async def test_a_battery_page_opens_on_what_is_saved_and_can_be_emptied(running):
    hass, entry, coordinator = running
    hass.config_entries.async_update_entry(entry, options={
        **entry.options,
        LIMITS: ["number.pack_a_max_discharge", "number.pack_b_max_discharge"],
        ENDS: ["number.pack_a_end_of_charge", None]})
    await hass.async_block_till_done()
    _two_batteries(entry.runtime_data)      # the save above reloaded SEM

    result = await _to(hass, await _open(hass, entry), "settings_battery_limit")
    assert _shown(result, "battery_discharge_control_entity") == "number.pack_a_max_discharge"
    assert _shown(result, "battery_charge_end_soc_entity") == "number.pack_a_end_of_charge"
    result = await _send(hass, result, {"battery_charge_end_soc_entity": ""})
    assert _shown(result, "battery_discharge_control_entity") == "number.pack_b_max_discharge"
    result = await _send(hass, result, {"battery_discharge_control_entity": ""})
    assert result["step_id"] == "settings_ev"

    await _save(hass, result)
    assert entry.options[LIMITS] == ["number.pack_a_max_discharge", None]
    assert entry.options[ENDS] == [None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [
    {"battery_discharge_control_entity": "sensor.not_a_number"},
    {"battery_charge_end_soc_entity": "switch.not_a_level"},
])
async def test_home_assistant_refuses_what_a_battery_page_cannot_take(
        running, typed):
    """The page raises no error of its own; its pickers do."""
    hass, entry, coordinator = running
    _two_batteries(coordinator)
    result = await _to(hass, await _open(hass, entry), "settings_battery_limit")
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=typed)
    result = await _send(hass, result)
    assert result["step_id"] == "settings_battery_limit"
    assert result["description_placeholders"]["battery"] == "B2"


@pytest.mark.asyncio
async def test_without_a_running_sem_the_battery_pages_are_skipped(dialog):
    """SEM is not running, so nothing says how many batteries there are:
    no page, and the saved lists reach the save as they are."""
    hass, add = dialog
    entry = await add()
    saved = {LIMITS: ["number.pack_a_max_discharge", None],
             ENDS: [None, "number.pack_b_end_of_charge"]}
    hass.config_entries.async_update_entry(entry, options={**entry.options, **saved})
    assert entry.state is ConfigEntryState.NOT_LOADED

    result = await _to(hass, await _open(hass, entry), "settings")
    result = await _send(hass, result)
    assert result["step_id"] == "settings_ev"

    await _save(hass, result)
    assert {k: entry.options[k] for k in saved} == saved


# ── the phase guard's sensor page ────────────────────────────────────────

GRID_CURRENTS = {
    f"phase_guard_grid_l{n}_current_entity": f"sensor.meter_l{n}_current"
    for n in (1, 2, 3)}


async def _phase_guard_page(hass, entry, topology="grid_only", phases="3") -> dict:
    result = await _to(hass, await _open(hass, entry),
                       "settings_phase_guard_topology")
    result = await _send(hass, result, {"phase_guard_topology": topology,
                                        "phase_guard_phase_count": phases})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings_phase_guard"
    return result


@pytest.mark.asyncio
async def test_the_phase_guard_sensors_are_named_and_stored(dialog):
    hass, add = dialog
    entry = await add()

    result = await _phase_guard_page(hass, entry)
    names = set(_fields(result))
    assert set(GRID_CURRENTS) <= names
    assert not [n for n in names if "inverter" in n]    # no second lane
    assert _shown(result, "phase_guard_enforcement_enabled") is False
    assert _shown(result, "phase_guard_grid_limit_a") == 16.0

    result = await _send(hass, result, {
        **GRID_CURRENTS,
        "phase_guard_grid_l1_voltage_entity": "sensor.meter_l1_voltage",
        "phase_guard_grid_limit_a": 25,
        "phase_guard_enforcement_enabled": True})
    assert result["step_id"] == "settings_tariff"

    await _save(hass, result)
    stored = entry.options
    assert stored["phase_guard_enabled"] is True
    assert stored["phase_guard_topology"] == "grid_only"
    assert stored["phase_guard_phase_count"] == 3
    assert {k: stored[k] for k in GRID_CURRENTS} == GRID_CURRENTS
    assert stored["phase_guard_grid_l1_voltage_entity"] == "sensor.meter_l1_voltage"
    assert stored["phase_guard_grid_limit_a"] == 25
    assert stored["phase_guard_enforcement_enabled"] is True
    assert stored["phase_guard_notifications_enabled"] is True

    # opened again: the page shows what was stored, and an emptied sensor
    # is stored empty
    result = await _to(hass, await _open(hass, entry), "settings_phase_guard")
    assert _shown(result, "phase_guard_grid_l2_current_entity") == "sensor.meter_l2_current"
    assert _shown(result, "phase_guard_grid_limit_a") == 25
    result = await _send(hass, result, {"phase_guard_grid_l1_voltage_entity": ""})
    await _save(hass, result)
    assert not entry.options.get("phase_guard_grid_l1_voltage_entity")
    assert {k: entry.options[k] for k in GRID_CURRENTS} == GRID_CURRENTS


@pytest.mark.asyncio
async def test_a_one_phase_home_is_asked_for_one_phase_only(dialog):
    hass, add = dialog
    entry = await add()
    result = await _phase_guard_page(hass, entry, phases="1")
    names = set(_fields(result))
    assert "phase_guard_grid_l1_current_entity" in names
    assert not [n for n in names if "_l2_" in n or "_l3_" in n]

    result = await _send(hass, result, {
        "phase_guard_grid_l1_current_entity": "sensor.meter_l1_current"})
    await _save(hass, result)
    assert entry.options["phase_guard_phase_count"] == 1
    assert entry.options["phase_guard_grid_l1_current_entity"] == "sensor.meter_l1_current"
    assert "phase_guard_grid_l2_current_entity" not in entry.options


@pytest.mark.asyncio
async def test_an_inverter_with_a_load_port_gets_its_own_lane(dialog):
    hass, add = dialog
    entry = await add()
    result = await _phase_guard_page(hass, entry, topology="hybrid_load_port")
    inverter = {f"phase_guard_inverter_l{n}_current_entity":
                f"sensor.inverter_l{n}_current" for n in (1, 2, 3)}
    assert set(inverter) <= set(_fields(result))
    assert _shown(result, "phase_guard_inverter_limit_a") == 16.0

    result = await _send(hass, result, {**GRID_CURRENTS, **inverter,
                                        "phase_guard_inverter_limit_a": 20})
    await _save(hass, result)
    assert entry.options["phase_guard_topology"] == "hybrid_load_port"
    assert {k: entry.options[k] for k in inverter} == inverter
    assert entry.options["phase_guard_inverter_limit_a"] == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [
    {"phase_guard_grid_l1_current_entity": "switch.not_a_sensor"},
    {"phase_guard_grid_limit_a": 0},            # below the field's minimum
    {"phase_guard_recovery_margin_a": 99},      # above the field's maximum
])
async def test_home_assistant_refuses_what_the_phase_guard_page_cannot_take(
        dialog, typed):
    """The page raises no error of its own; its fields do."""
    hass, add = dialog
    entry = await add()
    result = await _phase_guard_page(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={**_browser_submit(result), **typed})
    result = await _send(hass, result, GRID_CURRENTS)
    assert result["step_id"] == "settings_tariff"


@pytest.mark.asyncio
async def test_the_phase_guard_switched_off_skips_the_sensor_page(dialog):
    hass, add = dialog
    entry = await add()
    result = await _phase_guard_page(hass, entry)
    await _save(hass, await _send(hass, result, GRID_CURRENTS))
    assert entry.options["phase_guard_enabled"] is True

    result = await _to(hass, await _open(hass, entry),
                       "settings_phase_guard_topology")
    assert _shown(result, "phase_guard_topology") == "grid_only"
    result = await _send(hass, result, {"phase_guard_topology": "disabled"})
    assert result["step_id"] == "settings_tariff"
    await _save(hass, result)
    assert entry.options["phase_guard_enabled"] is False
    assert entry.options["phase_guard_topology"] == "disabled"


# ── the six-program battery platform's page ──────────────────────────────

PLATFORM = "deye"          # the platform name SEM stores; a test fixture here
PROGRAMS = {
    f"{PLATFORM}_program_{n}_{kind}": f"{domain}.inverter_program_{n}_{kind}"
    for n in range(1, 7)
    for kind, domain in (("time", "time"), ("soc", "number"), ("charge", "select"))}
WIRING = {
    f"{PLATFORM}_grid_charge_switch": "switch.inverter_grid_charge",
    f"{PLATFORM}_charge_current_entity": "number.inverter_grid_charge_current",
    f"{PLATFORM}_battery_voltage_entity": "sensor.inverter_battery_voltage",
}


async def _platform_page(hass, entry) -> dict:
    result = await _to(hass, await _open(hass, entry), "battery_scheduler")
    result = await _send(hass, result, {"battery_charge_platform": PLATFORM})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == PLATFORM
    return result


@pytest.mark.asyncio
async def test_the_platform_page_is_filled_and_stored(dialog):
    hass, add = dialog
    entry = await add()

    result = await _platform_page(hass, entry)
    assert not result.get("errors")
    assert set(PROGRAMS) | set(WIRING) <= set(_fields(result))
    # the safe way round: watching is on, writing is off
    assert _shown(result, f"{PLATFORM}_observer_mode") is True
    assert _shown(result, f"{PLATFORM}_actuation_enabled") is False

    result = await _send(hass, result, {
        **WIRING, **PROGRAMS, f"{PLATFORM}_max_charge_current_a": 40})
    assert result["step_id"] == "notifications"     # no PV strings to name

    await _save(hass, result)
    stored = entry.options
    assert stored["battery_charge_platform"] == PLATFORM
    assert {k: stored[k] for k in WIRING} == WIRING
    assert stored[f"{PLATFORM}_max_charge_current_a"] == 40
    assert stored[f"{PLATFORM}_observer_mode"] is True
    assert stored[f"{PLATFORM}_actuation_enabled"] is False
    assert stored[f"{PLATFORM}_program_control"] is True
    # the eighteen numbered fields are stored as six groups, and only so
    assert stored[f"{PLATFORM}_program_groups"] == [
        {kind: PROGRAMS[f"{PLATFORM}_program_{n}_{kind}"]
         for kind in ("time", "soc", "charge")} for n in range(1, 7)]
    assert not [k for k in stored if k.startswith(f"{PLATFORM}_program_")
                and k != f"{PLATFORM}_program_groups"
                and k != f"{PLATFORM}_program_control"]

    # opened again: each slot shows its stored entity
    result = await _to(hass, await _open(hass, entry), PLATFORM)
    for name, entity_id in {**PROGRAMS, **WIRING}.items():
        assert _shown(result, name) == entity_id, name
    assert _shown(result, f"{PLATFORM}_max_charge_current_a") == 40


@pytest.mark.asyncio
async def test_the_platform_page_needs_all_six_programs(dialog):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)

    five = {k: v for k, v in PROGRAMS.items() if "_program_6_" not in k}
    result = await _send(hass, result, {**WIRING, **five})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == PLATFORM
    assert result["errors"] == {"base": f"{PLATFORM}_program_groups_incomplete"}

    # put right on the same page
    result = await _send(hass, result, {**WIRING, **PROGRAMS})
    assert result["step_id"] == "notifications"
    await _save(hass, result)
    assert len(entry.options[f"{PLATFORM}_program_groups"]) == 6


@pytest.mark.asyncio
async def test_the_platform_page_needs_two_different_work_modes(dialog):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)
    filled = {**WIRING, **PROGRAMS,
              f"{PLATFORM}_work_mode_control": True,
              f"{PLATFORM}_work_mode_entity": "select.inverter_work_mode"}

    result = await _send(hass, result, {
        **filled,
        f"{PLATFORM}_work_mode_load_first_option": "Same",
        f"{PLATFORM}_work_mode_battery_first_option": "Same"})
    assert result["step_id"] == PLATFORM
    assert result["errors"] == {
        f"{PLATFORM}_work_mode_battery_first_option":
            f"{PLATFORM}_work_mode_mapping_not_distinct"}

    result = await _send(hass, result, {
        **filled,
        f"{PLATFORM}_work_mode_load_first_option": "Load First",
        f"{PLATFORM}_work_mode_battery_first_option": "Battery First"})
    assert result["step_id"] == "notifications"
    await _save(hass, result)
    stored = entry.options
    assert stored[f"{PLATFORM}_work_mode_control"] is True
    assert stored[f"{PLATFORM}_work_mode_entity"] == "select.inverter_work_mode"
    assert stored[f"{PLATFORM}_work_mode_battery_first_option"] == "Battery First"
    assert stored[f"{PLATFORM}_force_charge_work_mode"] == "battery_first"


@pytest.mark.asyncio
async def test_the_platform_page_needs_three_different_system_modes(dialog):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)
    filled = {**WIRING, **PROGRAMS,
              f"{PLATFORM}_system_work_mode_control": True,
              f"{PLATFORM}_system_work_mode_entity": "select.inverter_system_mode"}

    result = await _send(hass, result, {
        **filled,
        f"{PLATFORM}_system_work_mode_zero_load_option": "Selling First"})
    assert result["step_id"] == PLATFORM
    assert result["errors"] == {
        f"{PLATFORM}_system_work_mode_selling_option":
            f"{PLATFORM}_system_work_mode_mapping_not_distinct"}

    result = await _send(hass, result, filled)      # the three names as shown
    assert result["step_id"] == "notifications"
    await _save(hass, result)
    assert entry.options[f"{PLATFORM}_system_work_mode_control"] is True
    assert entry.options[f"{PLATFORM}_system_work_mode_zero_load_option"] == (
        "Zero Export To Load")


@pytest.mark.asyncio
async def test_two_faults_on_the_platform_page_are_both_named(dialog):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)
    result = await _send(hass, result, {
        f"{PLATFORM}_work_mode_control": True,
        f"{PLATFORM}_work_mode_load_first_option": "Same",
        f"{PLATFORM}_work_mode_battery_first_option": "Same"})
    assert result["errors"] == {
        "base": f"{PLATFORM}_program_groups_incomplete",
        f"{PLATFORM}_work_mode_battery_first_option":
            f"{PLATFORM}_work_mode_mapping_not_distinct"}


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [
    # the page's own check of this field cannot be reached: the picker
    # offers the two modes only, and Home Assistant refuses any other
    {f"{PLATFORM}_force_charge_work_mode": "selling_first"},
    {f"{PLATFORM}_grid_charge_switch": "sensor.not_a_switch"},
    {f"{PLATFORM}_program_1_time": "number.not_a_time"},
    {f"{PLATFORM}_battery_voltage_max_age_s": 0},
])
async def test_home_assistant_refuses_what_the_platform_page_cannot_take(
        dialog, typed):
    hass, add = dialog
    entry = await add()
    result = await _platform_page(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={**_browser_submit(result, {**WIRING, **PROGRAMS}), **typed})
    result = await _send(hass, result, {**WIRING, **PROGRAMS})
    assert result["step_id"] == "notifications"


# ── the page that names the PV strings ───────────────────────────────────

EAST, WEST = "sensor.roof_east_power", "sensor.roof_west_power"


def _two_strings(hass, coordinator) -> None:
    """The running SEM found two PV strings."""
    hass.states.async_set(EAST, "1200", {"unit_of_measurement": "W"})
    hass.states.async_set(WEST, "800", {"unit_of_measurement": "W"})
    coordinator._sensor_reader.set_pv_strings(
        {"pv1_power": EAST, "pv2_power": WEST})


@pytest.mark.asyncio
async def test_the_pv_strings_are_named_at_the_end_of_the_dialog(running):
    hass, entry, coordinator = running
    _two_strings(hass, coordinator)

    result = await _to(hass, await _open(hass, entry), "pv_naming")
    assert sorted(_fields(result)) == ["pv_name_pv1", "pv_name_pv2"]
    assert _shown(result, "pv_name_pv1") is None
    # which string is which: its sensor and what it makes right now
    mapping = result["description_placeholders"]["mapping"]
    assert f"PV1  ←  {EAST} · 1200 W" in mapping
    assert f"PV2  ←  {WEST} · 800 W" in mapping

    result = await _send(hass, result, {"pv_name_pv1": "East",
                                        "pv_name_pv2": " West "})
    assert result["step_id"] == "notifications"
    await _save(hass, result)
    assert entry.options["pv_string_names"] == {"pv1": "East", "pv2": "West"}
    assert entry.state is ConfigEntryState.LOADED       # reloaded with the names


@pytest.mark.asyncio
async def test_the_menu_shortcut_saves_the_names_and_keeps_every_option(running):
    hass, entry, coordinator = running
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "battery_priority_soc": 77,
        "pv_string_names": {"pv1": "East", "pv2": "West"}})
    await hass.async_block_till_done()
    _two_strings(hass, entry.runtime_data)      # the save above reloaded SEM
    before = dict(entry.options)

    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    assert "rename_pv" in _menu_actions(result)
    result = await _send(hass, result, {"action": "rename_pv"})
    assert result["step_id"] == "pv_naming"
    assert _shown(result, "pv_name_pv1") == "East"
    assert _shown(result, "pv_name_pv2") == "West"

    # one renamed, one emptied: an empty name goes back to the default
    result = await _send(hass, result, {"pv_name_pv1": "Sunrise side",
                                        "pv_name_pv2": ""})
    assert result["type"] is FlowResultType.CREATE_ENTRY     # saved at once
    await hass.async_block_till_done()
    assert entry.options == {**before,
                             "pv_string_names": {"pv1": "Sunrise side"}}


@pytest.mark.asyncio
async def test_home_assistant_refuses_a_name_that_is_not_text(running):
    """The page raises no error of its own; its text fields do."""
    hass, entry, coordinator = running
    _two_strings(hass, coordinator)
    result = await _to(hass, await _open(hass, entry), "pv_naming")
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"pv_name_pv1": 5})
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], user_input={"pv_name_pv3": "No such string"})
    result = await _send(hass, result, {"pv_name_pv1": "East"})
    assert result["step_id"] == "notifications"


@pytest.mark.asyncio
async def test_without_a_running_sem_the_names_are_kept_not_asked(dialog):
    """SEM is not running, so no string is known: no page, no menu
    shortcut, and the saved names reach the save as they are."""
    hass, add = dialog
    entry = await add()
    names = {"pv1": "East", "pv2": "West"}
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "pv_string_names": names})

    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    assert "rename_pv" not in _menu_actions(result)
    result = await _to(hass, result, "battery_scheduler")
    result = await _send(hass, result)
    assert result["step_id"] == "notifications"

    await _save(hass, result)
    assert entry.options["pv_string_names"] == names


@pytest.mark.asyncio
async def test_one_pv_string_is_not_asked_for_a_name(running):
    hass, entry, coordinator = running
    coordinator._sensor_reader.set_pv_strings({"pv1_power": EAST})
    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    assert "rename_pv" not in _menu_actions(result)
    result = await _to(hass, result, "battery_scheduler")
    result = await _send(hass, result)
    assert result["step_id"] == "notifications"


# ── what the main path's pages refuse ────────────────────────────────────
#
# ``test_1523_config_flow_real.py`` walks these pages as shown. Here each
# is sent what it refuses, and then put right on the same page.

async def _refused_then_right(hass, result, wrong: dict, errors: dict,
                              right: dict | None, next_step: str) -> dict:
    step = result["step_id"]
    result = await _send(hass, result, wrong)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == errors
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={k: v for k, v in {**_browser_submit(result), **(right or {})}.items()
                    if v not in (None, "")})
    assert result["step_id"] == next_step, result.get("errors")
    assert not result.get("errors")
    return result


@pytest.mark.asyncio
async def test_a_new_charger_with_a_phase_value_its_number_cannot_take(dialog):
    hass, add = dialog
    entry = await add()
    hass.states.async_set("number.test_phase_switch", "3", {"min": 0, "max": 32})
    result = await _to(hass, await _open(hass, entry), "ev_charger_menu")
    result = await _send(hass, result, {"action": "add_charger"})
    assert result["step_id"] == "ev_charger_add"
    card = _second_charger()
    typed = {"charger_name": card["name"],
             **{k: card[k] for k in ("ev_connected_sensor", "ev_charging_sensor",
                                     "ev_charging_power_sensor",
                                     "ev_current_control_entity")},
             "ev_phase_switch_entity": "number.test_phase_switch",
             "ev_phase_switch_value_1p": "1", "ev_phase_switch_value_3p": "4000"}

    result = await _refused_then_right(
        hass, result, typed, {"base": "phase_switch_value_out_of_range"},
        {**typed, "ev_phase_switch_value_3p": "3"}, "ev_charger_menu")
    await _save(hass, result)
    first, new = entry.options["ev_chargers"]
    assert first["id"] == "ev_charger"
    assert new["name"] == "Guest Wallbox"
    assert new["ev_phase_switch_value_3p"] == "3"


@pytest.mark.asyncio
async def test_calendar_prices_need_a_schedule(dialog):
    hass, add = dialog
    entry = await add()
    result = await _to(hass, await _open(hass, entry), "settings_tariff")
    result = await _refused_then_right(
        hass, result, {"tariff_mode": "calendar"},
        {"tariff_schedule_entity": "calendar_needs_schedule"},
        {"tariff_mode": "calendar",
         "tariff_schedule_entity": "schedule.cheap_hours"}, "load_management")
    await _save(hass, result)
    assert entry.options["tariff_mode"] == "calendar"
    assert entry.options["tariff_schedule_entity"] == "schedule.cheap_hours"


@pytest.mark.asyncio
async def test_an_all_in_price_takes_no_markup(dialog):
    hass, add = dialog
    entry = await add()
    result = await _to(hass, await _open(hass, entry), "settings_tariff")
    assert _shown(result, "import_price_basis") == "all_in"
    result = await _refused_then_right(
        hass, result, {"import_markup": 0.02},
        {"import_price_basis": "value_needs_spot_basis"},
        {"import_markup": 0.02, "import_price_basis": "spot"}, "load_management")
    await _save(hass, result)
    assert entry.options["import_price_basis"] == "spot"
    assert entry.options["import_markup"] == 0.02


@pytest.mark.asyncio
async def test_the_peak_levels_must_be_in_order(dialog):
    hass, add = dialog
    entry = await add()
    result = await _to(hass, await _open(hass, entry), "load_management")
    result = await _refused_then_right(
        hass, result,
        {"target_peak_limit": 5, "warning_peak_level": 6, "emergency_peak_level": 4},
        {"warning_peak_level": "peak_warning_not_below_target",
         "emergency_peak_level": "peak_emergency_not_above_target"},
        {"target_peak_limit": 5, "warning_peak_level": 4, "emergency_peak_level": 7},
        "heat_pump")
    await _save(hass, result)
    assert (entry.options["warning_peak_level"], entry.options["target_peak_limit"],
            entry.options["emergency_peak_level"]) == (4, 5, 7)


HEAT_PUMP_FAULTS = [
    ({"heat_pump_relay1_entity": "switch.hp_contact_1"}, "heat_pump_partial_relays"),
    ({"heat_pump_relay1_entity": "select.hp_contact_1",
      "heat_pump_relay2_entity": "select.hp_contact_2",
      "heat_pump_relay1_on_value": "on"}, "heat_pump_contact_values_missing"),
    ({"heat_pump_sg_ready_service": "no_dot"}, "heat_pump_service_invalid"),
    ({"heat_pump_sg_ready_service": "script.sg_ready",
      "heat_pump_sg_ready_service_data": "{not json"},
     "heat_pump_service_data_invalid"),
    ({"heat_pump_sg_ready_service": "lock.unlock"}, "heat_pump_security_device"),
]
RELAYS = {"heat_pump_relay1_entity": "switch.hp_contact_1",
          "heat_pump_relay2_entity": "switch.hp_contact_2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong, error", HEAT_PUMP_FAULTS)
async def test_the_heat_pump_page_refuses_a_half_set_pump(dialog, wrong, error):
    hass, add = dialog
    entry = await add()
    result = await _to(hass, await _open(hass, entry), "heat_pump")
    result = await _refused_then_right(
        hass, result, wrong, {"base": error}, RELAYS, "heat_pump_menu")
    await _save(hass, result)
    assert {k: entry.options[k] for k in RELAYS} == RELAYS


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong, error", [
    ({}, "heat_pump_no_control"),
    # one contact alone is "no control" on this page: its own "partial
    # relays" error comes second in the code and is never reached
    (HEAT_PUMP_FAULTS[0][0], "heat_pump_no_control"),
    *HEAT_PUMP_FAULTS[1:]])
async def test_the_second_heat_pump_page_refuses_a_half_set_pump(
        dialog, wrong, error):
    hass, add = dialog
    entry = await add()
    result = await _to(hass, await _open(hass, entry), "heat_pump_menu")
    result = await _send(hass, result, {"action": "add_heat_pump"})
    assert result["step_id"] == "heat_pump_unit"
    result = await _refused_then_right(
        hass, result, wrong, {"base": error}, RELAYS, "heat_pump_menu")
    await _save(hass, result)
    (pump,) = entry.options["heat_pumps"]
    assert {k: pump[k] for k in RELAYS} == RELAYS


@pytest.mark.asyncio
async def test_a_notify_service_that_went_away_is_refused(dialog):
    """The picker lists the services there are, so the page's own check
    is for one that went between the page and the save."""
    hass, add = dialog
    entry = await add()
    hass.services.async_register("notify", "phone", lambda call: None)
    result = await _to(hass, await _open(hass, entry), "notifications")
    hass.services.async_remove("notify", "phone")
    typed = {"enable_mobile_notifications": True,
             "mobile_notification_service": "phone"}
    result = await _send(hass, result, typed)
    assert result["step_id"] == "notifications"
    assert result["errors"] == {"mobile_notification_service": "service_not_found"}

    # the page shown again offers what is there now: no service
    assert [o["value"] for o in _fields(result)[
        "mobile_notification_service"]["selector"]["select"]["options"]] == [""]
    result = await _send(hass, result, {"mobile_notification_service": ""})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not entry.options.get("mobile_notification_service")
