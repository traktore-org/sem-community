"""#1535 — an AI assistant can walk a user through SEM's setup.

``llm.py`` gained four tools that read (the checklist, what SEM reads now,
sensor candidates, the Energy settings check) and two that change (add to the
Energy settings, set one sensor pick). The two that change need the "Voice
commands" switch AND an admin. Run the way a conversation agent asks for
tools, like ``test_1086_llm_tools.py``.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm as llm_helper
from homeassistant.helpers.llm import (
    LLM_API_ASSIST, LLMContext, ToolAnnotations, ToolInput, ToolResult,
)
from homeassistant.setup import async_setup_component

from custom_components.solar_energy_management import (
    hardware_detection as hd,
    llm as sem_llm,
    setup_assist,
)
from custom_components.solar_energy_management.assist_intents import (
    EXPLAIN_HANDLERS, WRITE_HANDLERS, async_register_intents,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.ha_energy_reader import (
    EnergyDashboardConfig,
)
from custom_components.solar_energy_management.setup_status import (
    CHECKLIST_TEXTS, build_setup_checklist, describe_checklist,
)
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

from .test_services_real import _seed_sem_input_sensors, _setup_sem

SWITCH = "assist_write_intents_enabled"
PV_W, PV_KWH = "sensor.pv_power", "sensor.pv_total_energy"
METER_W = "sensor.meter_power"
STORE_W, STORE_LEVEL = "sensor.store_power", "sensor.store_charge_level"
BOX_W = "sensor.box_power"
IMPORT_KWH, EXPORT_KWH = "sensor.meter_import_energy", "sensor.meter_export_energy"

READ_TOOLS = {
    sem_llm.TOOL_SETUP_STATUS, sem_llm.TOOL_DRAFT_ISSUE,
    sem_llm.TOOL_SETUP_CHECKLIST, sem_llm.TOOL_READINGS,
    sem_llm.TOOL_SENSOR_CANDIDATES, sem_llm.TOOL_ENERGY_SETUP_CHECK,
} | {sem_llm.TOOL_PREFIX + c.intent_type for c in EXPLAIN_HANDLERS}
CHANGE_TOOLS = {sem_llm.TOOL_ENERGY_SETUP_APPLY, sem_llm.TOOL_SET_SENSOR}
NEW_READ_CLASSES = (sem_llm.SetupChecklistTool, sem_llm.ReadingsTool,
                    sem_llm.SensorCandidatesTool, sem_llm.EnergySetupCheckTool)


def _ctx(user=None):
    return LLMContext(
        platform="test", language="en", assistant="conversation", device_id=None,
        context=Context(user_id=user.id) if user is not None else None)


def _coordinator(hass, **config):
    return SimpleNamespace(
        hass=hass, config=config, _observer_mode=True, data=None,
        _forecast_reader=SimpleNamespace(source=None),
        source_recommendation=MagicMock(return_value=None),
        _sensor_reader=SimpleNamespace(_energy_dashboard_config=None),
        _energy_dashboard_config=None, _detection_report=None,
        _device_registry=None)


def _load(hass, coordinator, **data):
    async_register_intents(hass)          # as SEM's setup does
    entry = MockConfigEntry(domain=DOMAIN, title="SEM", data=data)
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    return entry


async def _call(tool, hass, ctx=None, **args):
    result = await tool.async_call(
        hass, ToolInput(tool_name=tool.name, tool_args=args), ctx or _ctx())
    assert isinstance(result, ToolResult)
    assert result.error is ("error" in result.data)
    return result.data


def _names(tools):
    return {t.name for t in tools}


def _power(hass, entity_id, value="1500", unit="W"):
    hass.states.async_set(entity_id, value, {
        "unit_of_measurement": unit, "device_class": "power",
        "state_class": "measurement", "friendly_name": entity_id.split(".")[1]})


def _counter(hass, entity_id):
    hass.states.async_set(entity_id, "120.5", {
        "unit_of_measurement": "kWh", "device_class": "energy",
        "state_class": "total_increasing"})


def _level(hass, entity_id=STORE_LEVEL):
    hass.states.async_set(entity_id, "55", {
        "unit_of_measurement": "%", "device_class": "battery"})


@pytest.fixture
async def energy(recorder_mock, hass, hass_storage):
    """A Home Assistant with the Energy component, empty settings."""
    assert await async_setup_component(hass, "energy", {})
    await hass.async_block_till_done()
    return await async_get_manager(hass)


# ── the tool list ────────────────────────────────────────────────────────

def test_switch_off_offers_the_read_tools_only(hass, hass_admin_user):
    _load(hass, _coordinator(hass))
    tools = sem_llm.async_get_tools(hass, _ctx(hass_admin_user), LLM_API_ASSIST).tools
    assert _names(tools) == READ_TOOLS


def test_switch_on_adds_the_two_change_tools(hass, hass_admin_user):
    _load(hass, _coordinator(hass, **{SWITCH: True}))
    tools = sem_llm.async_get_tools(hass, _ctx(hass_admin_user), LLM_API_ASSIST).tools
    voice = {sem_llm.TOOL_PREFIX + c.intent_type for c in WRITE_HANDLERS}
    assert _names(tools) == READ_TOOLS | voice | CHANGE_TOOLS


def test_a_call_with_no_user_is_not_offered_the_change_tools(hass):
    _load(hass, _coordinator(hass, **{SWITCH: True}))
    tools = sem_llm.async_get_tools(hass, _ctx(), LLM_API_ASSIST).tools
    assert not CHANGE_TOOLS & _names(tools)


def test_every_tool_has_a_title_a_description_annotations_and_the_prefix(
        hass, hass_admin_user):
    _load(hass, _coordinator(hass, **{SWITCH: True}))
    tools = sem_llm.async_get_tools(hass, _ctx(hass_admin_user), LLM_API_ASSIST).tools
    assert len(tools) == len(_names(tools))
    for tool in tools:
        assert tool.name.startswith(f"{DOMAIN}__"), tool.name
        assert tool.integration == DOMAIN, tool.name
        assert tool.title and tool.title != tool.name, tool.name
        assert tool.description and len(tool.description.split()) <= 55, tool.name
        assert isinstance(tool.annotations, ToolAnnotations), tool.name
        # nothing SEM offers removes anything or reaches outside
        assert tool.annotations.destructive is False, tool.name
        assert tool.annotations.open_world is False, tool.name
        assert tool.annotations.read_only is (tool.name in READ_TOOLS), tool.name


def test_the_prompt_is_short_and_holds_the_rules():
    prompt = sem_llm.PROMPT
    assert len(prompt.split()) <= 80
    assert "wait for a yes" in prompt
    assert "SemSetupChecklist" in prompt and "item by item" in prompt
    assert "only adds" in prompt and "never changes or removes" in prompt
    assert "watch-only mode SEM changes no device" in prompt


def test_the_change_tools_say_to_ask_first():
    for cls in (sem_llm.EnergySetupApplyTool, sem_llm.SetSensorTool):
        assert "get a yes" in cls.description, cls.name


# ── the checklist ────────────────────────────────────────────────────────

async def test_checklist_names_each_item_and_the_next_step(sem_real_hass):
    _load(sem_real_hass, _coordinator(sem_real_hass))
    out = await _call(sem_llm.SetupChecklistTool(), sem_real_hass)
    assert (out["done"], out["total"]) == (1, 5)
    assert out["watch_only"] is True and "changes no device" in out["watch_only_note"]
    assert out["things_to_check"] == []
    items = {i["key"]: i for i in out["items"]}
    assert list(items) == ["hardware", "dashboard", "charger", "forecast", "price"]
    for key, item in items.items():
        assert set(item) <= {"key", "done", "what", "next_step"}
        assert item["what"] and "{" not in item["what"], key
        assert ("next_step" in item) is (not item["done"]), key
    assert items["dashboard"]["done"] is True
    assert "SemSetSensor" in items["hardware"]["next_step"]
    assert "System › How I pay" in items["price"]["next_step"]
    # switch off: one line says how to allow a change
    assert out["changes"] == {"allowed": False, "how": sem_llm.GATE_SWITCH_OFF}
    assert "Voice commands" in sem_llm.GATE_SWITCH_OFF


async def test_checklist_texts_cover_every_item_the_screen_shows(sem_real_hass):
    """One place for the words: every key the checklist builds has texts."""
    coord = _coordinator(
        sem_real_hass, ev_chargers=[{"id": "a", "name": "Garage"}],
        electricity_import_rate=0.3)
    coord._detection_report = {"chargers": [{"configured": False, "unit": "Wall unit"}]}
    built = await build_setup_checklist(sem_real_hass, coord)
    assert {i["key"] for i in built["items"]} == set(CHECKLIST_TEXTS)
    rows = {r["key"]: r for r in describe_checklist(built)}
    assert rows["charger"] == {"key": "charger", "done": True,
                               "what": "Car chargers set up: 1."}
    assert rows["price"]["done"] is True and "next_step" not in rows["price"]
    found = describe_checklist({"items": [
        {"key": "charger", "done": False, "count": 0, "detected": "Wall unit"},
        {"key": "forecast", "done": False, "recommended": "some_forecast"}]})
    assert "Wall unit" in found[0]["what"]
    assert "System › Chargers › Add charger" in found[0]["next_step"]
    assert found[1]["next_step"].endswith("SEM suggests some_forecast.")


async def test_an_admin_with_the_switch_on_reads_that_changes_are_allowed(
        sem_real_hass, hass_admin_user, hass_read_only_user):
    _load(sem_real_hass, _coordinator(sem_real_hass, **{SWITCH: True}))
    tool = sem_llm.SetupChecklistTool()
    admin = await _call(tool, sem_real_hass, _ctx(hass_admin_user))
    assert admin["changes"] == {"allowed": True}
    reader = await _call(tool, sem_real_hass, _ctx(hass_read_only_user))
    assert reader["changes"] == {"allowed": False, "how": sem_llm.GATE_NOT_ADMIN}


# ── what SEM reads now ───────────────────────────────────────────────────

def _reading_home(hass):
    _power(hass, PV_W, "3400")
    _power(hass, METER_W, "1200")
    _power(hass, STORE_W, "800")
    _power(hass, BOX_W, "4.14", unit="kW")
    ed = EnergyDashboardConfig(
        solar_power=PV_W, solar_power_list=[PV_W], grid_import_power=METER_W,
        battery_power=STORE_W, battery_power_list=[STORE_W])
    coord = _coordinator(hass, ev_chargers=[
        {"id": "a", "name": "Garage", "ev_charging_power_sensor": BOX_W},
        {"id": "b", "name": "Carport"}, "not a charger"])
    coord._sensor_reader = SimpleNamespace(
        _energy_dashboard_config=ed, _grid_source_key=f"combined:{METER_W}",
        grid_sign_decision=lambda: SimpleNamespace(source="lock", flip=False),
        _battery_sign_detected={"__fleet__": True}, _battery_read_is_pair=False,
        _last_valid_soc=55.4)
    coord.data = {"solar_power": 3400.0, "grid_power": -1200.0,
                  "battery_power": 800.0, "battery_soc": 55.4,
                  "home_consumption_power": 1400.0}
    return coord


async def test_readings_say_watts_direction_sensor_age_and_sign(hass):
    _load(hass, _reading_home(hass))
    out = await _call(sem_llm.ReadingsTool(), hass)
    assert out["ready"] is True and out["watch_only"] is True
    assert out["solar"] == {"watts": 3400, "says": "producing 3.4 kW",
                            "sensor": PV_W, "age_s": out["solar"]["age_s"]}
    assert isinstance(out["solar"]["age_s"], int) and out["solar"]["age_s"] >= 0
    grid = out["grid"]
    assert (grid["watts"], grid["says"], grid["sensor"]) == (
        -1200, "importing 1.2 kW", METER_W)
    assert grid["sign_from"] == "learned" and "kWh counters" in grid["sign_note"]
    assert "System › What SEM reads › Grid sign" in grid["wrong_direction"]
    battery = out["battery"]
    assert (battery["watts"], battery["says"], battery["level_percent"]) == (
        800, "charging 800 W", 55)
    assert battery["sensor"] == STORE_W and battery["sign_from"] == "learned"
    assert "System › What SEM reads › Battery sign" in battery["wrong_direction"]
    assert out["house"]["says"] == "using 1.4 kW" and "sensor" not in out["house"]
    assert out["chargers"] == [
        {"name": "Garage", "watts": 4140, "says": "charging 4.1 kW",
         "sensor": BOX_W, "age_s": out["chargers"][0]["age_s"]},
        {"name": "Carport", "watts": None, "says": "no power sensor set"}]


async def test_readings_name_a_direction_the_user_set_and_an_export(hass):
    coord = _reading_home(hass)
    coord.config["battery_sign_user_flip"] = True
    coord._sensor_reader.grid_sign_decision = lambda: SimpleNamespace(
        source="lock", flip=True)
    coord.data.update(grid_power=2300.0, battery_power=-650.0, solar_power=0.0)
    _load(hass, coord)
    out = await _call(sem_llm.ReadingsTool(), hass)
    assert out["grid"]["says"] == "exporting 2.3 kW"
    assert out["grid"]["sign_from"] == out["battery"]["sign_from"] == "told"
    assert out["battery"]["says"] == "discharging 650 W"
    assert out["solar"]["says"] == "no solar power right now"


async def test_readings_of_a_half_started_sem_say_not_read_yet(hass):
    _load(hass, _coordinator(hass))
    out = await _call(sem_llm.ReadingsTool(), hass)
    assert out["ready"] is False
    for part in ("solar", "grid", "battery", "house"):
        assert out[part]["watts"] is None and out[part]["says"] == "not read yet"
    assert out["grid"]["sign_from"] == "unknown"
    assert out["chargers"] == []


@pytest.mark.parametrize("tool_cls", NEW_READ_CLASSES)
async def test_no_read_tool_raises_while_sem_is_half_started(hass, tool_cls):
    """A coordinator with nothing on it yet, then none at all."""
    entry = _load(hass, SimpleNamespace(config={}))
    for half_started in (entry.runtime_data, SimpleNamespace()):   # not even a config
        entry.runtime_data = half_started
        out = await _call(tool_cls(), hass, part="battery_soc")
        assert isinstance(out, dict) and out
    entry.runtime_data = None
    assert await _call(tool_cls(), hass, part="battery_soc") == {
        "error": "SEM is not running."}


# ── sensor candidates ────────────────────────────────────────────────────

async def test_candidates_are_what_sems_detection_proposes(hass, monkeypatch):
    _level(hass)
    monkeypatch.setattr(hd, "propose_energy_sources", lambda hass: {
        "battery_soc_sensor": {"entity": STORE_LEVEL, "domain": "some_integration",
                               "why": "declared as battery_level"}})
    _load(hass, _coordinator(hass))
    out = await _call(sem_llm.SensorCandidatesTool(), hass, part="battery_soc")
    assert out["part"] == "battery_soc"
    assert out["label"] == "Battery charge level sensor"
    assert out["candidates"] == [{
        "entity_id": STORE_LEVEL, "name": STORE_LEVEL, "unit": "%",
        "device": None, "reads_now": "55",
        "why": "declared as battery_level (integration some_integration)"}]
    assert out["in_use"] is None and "nothing is set" in out["note"]
    # the switch is off: it names no tool, and says how to allow the change
    assert out["set_with"] is None
    assert out["changes"] == {"allowed": False, "how": sem_llm.GATE_SWITCH_OFF}


async def test_candidates_say_so_when_detection_proposes_none(
        hass, monkeypatch, hass_admin_user):
    monkeypatch.setattr(hd, "propose_energy_sources", lambda hass: {})
    _load(hass, _coordinator(hass, solar_production_sensor=PV_W, **{SWITCH: True}))
    out = await _call(sem_llm.SensorCandidatesTool(), hass,
                      _ctx(hass_admin_user), part="solar_power")
    assert out["candidates"] == [] and "proposes no sensor" in out["none"]
    assert out["in_use"] == {"entity_id": PV_W, "from": "picked in SEM"}
    assert out["set_with"] == "SemSetSensor" and "changes" not in out


async def test_candidates_for_a_charger_come_from_the_detection_report(hass):
    _power(hass, BOX_W)
    coord = _coordinator(hass)
    coord._detection_report = {"chargers": [
        {"configured": False, "unit": "Wall unit", "mapped": {
            "ev_charging_power_sensor": {"entity": BOX_W}}},
        {"configured": True, "name": "Garage", "mapped": {}}]}
    _load(hass, coord)
    out = await _call(sem_llm.SensorCandidatesTool(), hass, part="charger_power")
    assert [c["entity_id"] for c in out["candidates"]] == [BOX_W]
    assert "Wall unit" in out["candidates"][0]["why"]
    # no tool sets a charger's sensor: the answer names the page
    assert "set_with" not in out and "System › Chargers" in out["set_by_hand"]


async def test_candidates_refuse_an_unknown_part_and_list_the_parts(hass):
    _load(hass, _coordinator(hass))
    for part in ("heat_pump", None, 7):
        out = await _call(sem_llm.SensorCandidatesTool(), hass, part=part)
        assert "knows no part" in out["error"]
        assert out["parts"] == list(setup_assist.PARTS)


# ── the Energy settings ──────────────────────────────────────────────────

def _energy_home(hass, **more):
    for counter in (PV_KWH, IMPORT_KWH, EXPORT_KWH):
        _counter(hass, counter)
    _power(hass, PV_W)
    data = {"solar_production_sensor": PV_W, "solar_energy_sensor": PV_KWH,
            "grid_import_energy_sensor": IMPORT_KWH,
            "grid_export_energy_sensor": EXPORT_KWH, **more}
    coord = _coordinator(hass, **data)
    coord._sensor_reader = None
    return _load(hass, coord, **data), coord


async def test_energy_check_lists_each_gap_in_plain_words(energy, hass):
    _energy_home(hass)
    out = await _call(sem_llm.EnergySetupCheckTool(), hass)
    assert [g["id"] for g in out["gaps"]] == [f"solar:{PV_KWH}", f"grid:{IMPORT_KWH}"]
    for gap in out["gaps"]:
        assert set(gap) == {"id", "kind", "what", "status", "source"}
        assert gap["status"] == "ready" and gap["source"] == "set"
        assert gap["what"].endswith(".")
    assert out["changes"] == {"allowed": False, "how": sem_llm.GATE_SWITCH_OFF}
    assert "note" not in out and not energy.data


async def test_energy_check_is_an_admins(
        energy, hass, hass_read_only_user, hass_admin_user):
    _energy_home(hass, **{SWITCH: True})
    tool = sem_llm.EnergySetupCheckTool()
    refused = await _call(tool, hass, _ctx(hass_read_only_user))
    assert refused == {"error": "Only a Home Assistant admin can read the Energy settings."}
    allowed = await _call(tool, hass, _ctx(hass_admin_user))
    assert len(allowed["gaps"]) == 2 and allowed["changes"] == {"allowed": True}
    assert "SemEnergySetupApply" in allowed["note"]


async def test_energy_apply_adds_exactly_the_named_gap(
        energy, hass, hass_admin_user, enable_custom_integrations):
    _energy_home(hass, **{SWITCH: True})
    out = await _call(sem_llm.EnergySetupApplyTool(), hass, _ctx(hass_admin_user),
                      gaps=[f"solar:{PV_KWH}"])
    assert out["added"] == [f"solar:{PV_KWH}"]
    assert out["written"][f"solar:{PV_KWH}"]["stat_energy_from"] == PV_KWH
    assert out["counters_made"] == []
    assert set(out["home_assistant_check"]) == {f"solar:{PV_KWH}"}
    sources = energy.data["energy_sources"]
    assert [s["type"] for s in sources] == ["solar"]       # the grid was not named
    assert not energy.data.get("device_consumption")
    # the grid is still open, and the solar item is gone
    left = await _call(sem_llm.EnergySetupCheckTool(), hass, _ctx(hass_admin_user))
    assert [g["id"] for g in left["gaps"]] == [f"grid:{IMPORT_KWH}"]


async def test_energy_apply_refuses_an_unknown_id_in_plain_words(
        energy, hass, hass_admin_user, enable_custom_integrations):
    _energy_home(hass, **{SWITCH: True})
    tool = sem_llm.EnergySetupApplyTool()
    out = await _call(tool, hass, _ctx(hass_admin_user), gaps=["solar:sensor.nope"])
    assert out == {"error": "These items are not open any more: "
                            "solar:sensor.nope. Run the check again."}
    none = await _call(tool, hass, _ctx(hass_admin_user), gaps=[])
    assert none["error"].startswith("Name at least one item to add.")
    assert not energy.data


# ── the gate: the switch and an admin ────────────────────────────────────

async def test_a_non_admin_never_gets_a_change_through(
        energy, hass, hass_read_only_user, enable_custom_integrations):
    """The switch is on. A known user who is no admin is refused at the
    call, by both tools, with one plain line; so is a call with no user."""
    entry, _coord = _energy_home(hass, **{SWITCH: True})
    _level(hass)
    calls = []

    async def set_option(call):
        calls.append(call)
    hass.services.async_register(DOMAIN, "set_option", set_option)
    for ctx in (_ctx(hass_read_only_user), _ctx()):
        apply = await _call(sem_llm.EnergySetupApplyTool(), hass, ctx,
                            gaps=[f"solar:{PV_KWH}"])
        pick = await _call(sem_llm.SetSensorTool(), hass, ctx,
                           part="battery_soc", entity_id=STORE_LEVEL)
        assert apply == pick == {"error": sem_llm.GATE_NOT_ADMIN}
    assert not energy.data and not calls and not entry.options


async def test_a_non_admin_is_refused_through_home_assistants_own_api(
        sem_real_hass, hass_read_only_user):
    assert await async_setup_component(sem_real_hass, "llm", {})
    _load(sem_real_hass, _coordinator(sem_real_hass, **{SWITCH: True}))
    sem_real_hass.config.components.add(DOMAIN)
    _level(sem_real_hass)
    api = await llm_helper.async_get_api(
        sem_real_hass, LLM_API_ASSIST, _ctx(hass_read_only_user))
    tool = next(t for t in api.tools if t.name == sem_llm.TOOL_SET_SENSOR)
    out = await _call(tool, sem_real_hass, _ctx(hass_read_only_user),
                      part="battery_soc", entity_id=STORE_LEVEL)
    assert out == {"error": sem_llm.GATE_NOT_ADMIN}


async def test_the_switch_off_refuses_an_admin_too(hass, hass_admin_user):
    _load(hass, _coordinator(hass))
    _level(hass)
    out = await _call(sem_llm.SetSensorTool(), hass, _ctx(hass_admin_user),
                      part="battery_soc", entity_id=STORE_LEVEL)
    assert out == {"error": sem_llm.GATE_SWITCH_OFF}


# ── set one sensor ───────────────────────────────────────────────────────

@pytest.fixture
def pick_home(hass, hass_admin_user):
    """The switch on, an admin calling, and a stand-in for ``set_option``."""
    coord = _coordinator(hass, **{SWITCH: True})
    entry = _load(hass, coord)
    calls = []

    async def set_option(call):
        calls.append(call)
    hass.services.async_register(DOMAIN, "set_option", set_option)

    async def pick(part, entity_id):
        return await _call(sem_llm.SetSensorTool(), hass, _ctx(hass_admin_user),
                           part=part, entity_id=entity_id)
    return SimpleNamespace(hass=hass, coord=coord, entry=entry, calls=calls, pick=pick)


async def test_set_sensor_refuses_a_wrong_unit(pick_home):
    _counter(pick_home.hass, PV_KWH)
    _power(pick_home.hass, PV_W)
    _level(pick_home.hass)
    out = await pick_home.pick("solar_power", PV_KWH)
    assert out == {"error": f"{PV_KWH} reads kWh (device class energy). "
                            "Solar power sensor needs a power sensor in W or kW."}
    level = await pick_home.pick("battery_soc", PV_W)
    assert "needs a sensor with device class battery and unit %" in level["error"]
    power = await pick_home.pick("battery_power", STORE_LEVEL)
    assert "needs a power sensor in W or kW" in power["error"]
    assert not pick_home.calls


async def test_set_sensor_refuses_sems_own_sensor(pick_home):
    hass = pick_home.hass
    own = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "own_level", suggested_object_id="sem_battery_soc")
    _level(hass, own.entity_id)
    out = await pick_home.pick("battery_soc", own.entity_id)
    assert out["error"].startswith(f"{own.entity_id} is SEM's own sensor.")
    assert not pick_home.calls


async def test_set_sensor_refuses_an_unknown_part_and_a_part_no_tool_sets(pick_home):
    _power(pick_home.hass, PV_W)
    unknown = await pick_home.pick("heat_pump", PV_W)
    assert "knows no part 'heat_pump'" in unknown["error"]
    assert unknown["parts"] == ["solar_power", "grid_power", "battery_power", "battery_soc"]
    for part, place in (("grid_import_power", "Grid import sensor"),
                        ("charger_power", "System › Chargers")):
        out = await pick_home.pick(part, PV_W)
        assert out["error"].startswith("No tool sets") and place in out["error"]
    assert not pick_home.calls


async def test_set_sensor_refuses_an_entity_that_does_not_exist(pick_home):
    out = await pick_home.pick("grid_power", "sensor.not_there")
    assert out == {"error": "sensor.not_there does not exist in Home Assistant."}
    for bad in ("not an id", None, "switch.some_plug"):
        refused = await pick_home.pick("grid_power", bad)
        assert "error" in refused, bad
    assert not pick_home.calls


async def test_set_sensor_refuses_one_sensor_for_several_sources(pick_home):
    _power(pick_home.hass, PV_W)
    pick_home.coord._sensor_reader = SimpleNamespace(
        _energy_dashboard_config=EnergyDashboardConfig(
            solar_power_list=["sensor.roof_east_power", "sensor.roof_west_power"]))
    out = await pick_home.pick("solar_power", PV_W)
    assert "several solar sources" in out["error"]
    assert not pick_home.calls


async def test_set_sensor_sends_one_known_option_and_says_sem_reloads(pick_home):
    _level(pick_home.hass)
    out = await pick_home.pick("battery_soc", STORE_LEVEL)
    assert out["set"] is True and out["reloads"] is True
    assert (out["entity_id"], out["was"]) == (STORE_LEVEL, None)
    assert "SEM reloads" in out["note"]
    [call] = pick_home.calls
    assert call.data == {"options": {"battery_soc_sensor": STORE_LEVEL},
                         "entry_id": pick_home.entry.entry_id}
    assert call.context.user_id                       # the admin's own call
    # the same pick again changes nothing and sends nothing
    pick_home.coord.config["battery_soc_sensor"] = STORE_LEVEL
    again = await pick_home.pick("battery_soc", STORE_LEVEL)
    assert again["set"] is False and len(pick_home.calls) == 1


def test_every_option_the_tool_writes_is_one_the_dashboard_reloads_for():
    """The tool writes only keys ``set_option`` knows as sensor wiring."""
    from custom_components.solar_energy_management import _SET_OPTION_STRUCTURAL_KEYS
    written = {setup_assist.PARTS[p].option for p in setup_assist.SETTABLE_PARTS}
    assert written == {"solar_production_sensor", "grid_power_sensor",
                       "battery_power_sensor", "battery_soc_sensor"}
    assert written <= _SET_OPTION_STRUCTURAL_KEYS


async def test_set_sensor_writes_through_the_real_set_option(
        sem_real_hass, sem_config_entry, hass_admin_user):
    """The whole path in a running SEM: the tool, the ``set_option`` action,
    the saved option, the reload."""
    hass = sem_real_hass
    _seed_sem_input_sensors(hass)
    await _setup_sem(hass, sem_config_entry)
    _level(hass, "sensor.other_charge_level")
    sem_config_entry.runtime_data.config[SWITCH] = True
    before = sem_config_entry.runtime_data
    out = await _call(sem_llm.SetSensorTool(), hass, _ctx(hass_admin_user),
                      part="battery_soc", entity_id="sensor.other_charge_level")
    await hass.async_block_till_done()
    assert out["set"] is True, out
    assert sem_config_entry.options["battery_soc_sensor"] == "sensor.other_charge_level"
    after = sem_config_entry.runtime_data
    assert after is not before                        # SEM reloaded
    assert after.config["battery_soc_sensor"] == "sensor.other_charge_level"
