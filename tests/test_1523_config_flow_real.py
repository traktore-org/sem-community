"""(#1523) The real flows, run by Home Assistant's flow manager.

Home Assistant's rule ``config-flow-test-coverage``. The other flow tests
build a flow object by hand and call ``async_step_*`` on it. These start the
flow the way the UI does (``hass.config_entries.flow.async_init``), so the
schema check, the unique id, the abort and the created entry are Home
Assistant's own.

* the setup flow to a created entry, for a home with a complete Energy
  dashboard and for one without (the page that names the sensors),
* every error and abort of those pages, and the way out of each error,
* the reconfigure flow, saved unchanged,
* the options dialog, opened and saved unchanged.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.components.energy.data import async_get_manager
from homeassistant.config_entries import (
    SOURCE_INTEGRATION_DISCOVERY, SOURCE_USER, ConfigEntryState,
)
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.setup import async_setup_component

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.tests.ha_plugin import (
    MockConfigEntry,
)

from .test_990_no_charger_dialog import _browser_submit, _walk

PKG = "custom_components.solar_energy_management"
ROOF_W = "sensor.roof_power"
ROOF_KWH = "sensor.roof_energy"
METER_W = "sensor.meter_power"
IMPORT_W = "sensor.meter_import_power"
EXPORT_W = "sensor.meter_export_power"
IMPORT_KWH = "sensor.meter_import_energy"
EXPORT_KWH = "sensor.meter_export_energy"
STORE_W = "sensor.store_power"
STORE_LEVEL = "sensor.store_level"
NOT_POWER = "sensor.roof_temperature"


def _seed(hass) -> None:
    """A home's sensors, as an inverter integration publishes them."""
    for entity_id, value in ((ROOF_W, "2400"), (METER_W, "-900"),
                             (IMPORT_W, "0"), (EXPORT_W, "900"),
                             (STORE_W, "600")):
        hass.states.async_set(entity_id, value, {
            "unit_of_measurement": "W", "device_class": "power",
            "state_class": "measurement"})
    for entity_id in (ROOF_KWH, IMPORT_KWH, EXPORT_KWH):
        hass.states.async_set(entity_id, "120.5", {
            "unit_of_measurement": "kWh", "device_class": "energy",
            "state_class": "total_increasing"})
    hass.states.async_set(STORE_LEVEL, "55", {
        "unit_of_measurement": "%", "device_class": "battery",
        "state_class": "measurement"})
    hass.states.async_set(NOT_POWER, "41", {
        "unit_of_measurement": "°C", "device_class": "temperature"})


@pytest.fixture
async def home(recorder_mock, hass, hass_storage, enable_custom_integrations):
    """Home Assistant with the Energy component and a home's sensors."""
    assert await async_setup_component(hass, "energy", {})
    await hass.async_block_till_done()
    _seed(hass)
    return hass


@pytest.fixture
def no_setup():
    """The created entry is not set up: these tests are about the flow."""
    with patch(f"{PKG}.async_setup_entry", return_value=True) as mock, \
            patch(f"{PKG}.async_unload_entry", return_value=True):
        yield mock


def _own_current_entity(entry) -> MockConfigEntry:
    """The fixture's home with a charger as most are: its current is set
    through its own number entity, with no service of another integration."""
    card = dict(entry.data["ev_chargers"][0])
    for key in ("ev_charger_service", "ev_charger_service_entity_id"):
        card.pop(key)
    return MockConfigEntry(
        domain=DOMAIN, version=entry.version, minor_version=entry.minor_version,
        unique_id=DOMAIN, title="SEM",
        data={**entry.data, "ev_chargers": [card]}, options=dict(entry.options))


def _seed_charger(hass) -> None:
    for entity_id in ("binary_sensor.test_ev_connected",
                      "binary_sensor.test_ev_charging"):
        hass.states.async_set(entity_id, "off")
    hass.states.async_set("sensor.test_ev_charging_power", "0", {
        "unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set("number.test_charger_current", "6")
    hass.states.async_set("sensor.test_ev_total_energy", "10", {
        "unit_of_measurement": "kWh", "device_class": "energy"})


async def _complete_dashboard(hass) -> None:
    manager = await async_get_manager(hass)
    await manager.async_update({"energy_sources": [
        {"type": "grid", "stat_energy_from": IMPORT_KWH,
         "stat_energy_to": EXPORT_KWH, "stat_cost": None,
         "entity_energy_price": None, "number_energy_price": 0.31,
         "stat_compensation": None, "entity_energy_price_export": None,
         "number_energy_price_export": 0.08,
         "power_config": {"stat_rate": METER_W}},
        {"type": "solar", "stat_energy_from": ROOF_KWH, "stat_rate": ROOF_W,
         "config_entry_solar_forecast": None},
    ]})


async def _start(hass, source=SOURCE_USER, data=None) -> dict:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source}, data=data)


async def _next(hass, result, user_input) -> dict:
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], user_input=user_input)


def _sem_entries(hass) -> list:
    return hass.config_entries.async_entries(DOMAIN)


# ── (a) a home with a complete Energy dashboard ──────────────────────────

@pytest.mark.asyncio
async def test_a_complete_energy_dashboard_is_one_look_and_two_clicks(
        home, no_setup):
    hass = home
    await _complete_dashboard(hass)

    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result["errors"]
    # the page shows what SEM reads, as watts
    shown = result["description_placeholders"]
    assert "2400" in shown["solar"].replace(" ", "").replace(" ", "") \
        or "2.4" in shown["solar"]

    result = await _next(hass, result, _browser_submit(result))
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hardware"

    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Solar Energy Management"
    data = result["data"]
    assert data["has_solar"] is True and data["has_grid"] is True
    assert data["observer_mode"] is True              # a new install only watches
    assert data["generate_dashboard_on_install"] is False
    assert data["ev_chargers"] == []                  # no charger was named
    assert "sources_from" not in data                 # read from the dashboard

    await hass.async_block_till_done()
    (entry,) = _sem_entries(hass)
    assert entry.unique_id == DOMAIN
    assert entry.state is ConfigEntryState.LOADED
    assert len(no_setup.mock_calls) == 1


@pytest.mark.asyncio
async def test_the_entry_from_a_complete_dashboard_really_starts(home):
    """The same flow with SEM's real setup: what the flow saves, SEM runs."""
    hass = home
    await _complete_dashboard(hass)
    result = await _start(hass)
    result = await _next(hass, result, _browser_submit(result))
    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    (entry,) = _sem_entries(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data["solar_power"] == pytest.approx(2400.0)
    assert hass.services.has_service(DOMAIN, "get_config")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_a_dashboard_without_a_grid_power_sensor_offers_a_picker(
        home, no_setup):
    """Counters only for the grid: the page asks for the power sensor, and
    an empty answer is allowed (SEM then looks for it itself)."""
    hass = home
    manager = await async_get_manager(hass)
    await manager.async_update({"energy_sources": [
        {"type": "grid", "stat_energy_from": "sensor.house_bought_kwh",
         "stat_energy_to": "sensor.house_sold_kwh", "stat_cost": None,
         "entity_energy_price": None, "number_energy_price": None,
         "stat_compensation": None, "entity_energy_price_export": None,
         "number_energy_price_export": None},
        {"type": "solar", "stat_energy_from": ROOF_KWH, "stat_rate": ROOF_W,
         "config_entry_solar_forecast": None},
    ]})
    with patch(f"{PKG}.setup_check._find_grid_pair", return_value=(None, None)):
        result = await _start(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "pick_grid"

        result = await _next(hass, result, {"grid_power_sensor": METER_W})
    assert result["step_id"] == "hardware"
    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["grid_power_sensor"] == METER_W
    assert result["data"]["has_solar"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,expected", [
    ("unknown", {}),
    ("buying", {}),                       # the meter reads −900 W: SEM's own sign
    ("sending", {"grid_sign_invert": True}),
])
async def test_a_guessed_grid_sensor_is_asked_about(
        home, no_setup, answer, expected):
    """SEM found the grid power sensor itself, so it asks one question:
    is the house buying or sending now? The answer sets the sign."""
    hass = home
    await _complete_dashboard(hass)
    from custom_components.solar_energy_management import ha_energy_reader
    read = ha_energy_reader.read_energy_dashboard_config

    async def _guessed(hass_):
        cfg = await read(hass_)
        cfg.derived_power["grid"] = METER_W       # found, not set by the user
        return cfg

    with patch(f"{PKG}.config_flow.read_energy_dashboard_config", _guessed):
        result = await _start(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "check_grid"
        offered = [f for f in result["data_schema"].schema if str(f) == "grid_answer"]
        assert offered

        result = await _next(hass, result, {"grid_answer": answer})
    assert result["step_id"] == "hardware"
    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert {k: data.get(k) for k in expected} == expected
    if not expected:
        assert not data.get("grid_sign_invert")


# ── (b) a home without an Energy dashboard ───────────────────────────────

@pytest.mark.asyncio
async def test_without_an_energy_dashboard_the_user_names_the_sensors(
        home, no_setup):
    hass = home                                  # Energy settings are empty
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sources"
    assert "summary" in result["description_placeholders"]

    result = await _next(hass, result, {
        "solar_power_sensor": ROOF_W, "grid_import_power_sensor": METER_W,
        "battery_power_sensor": STORE_W, "battery_soc_sensor": STORE_LEVEL,
        "observer_mode": True})
    assert result["type"] is FlowResultType.FORM, result.get("errors")
    assert result["step_id"] == "hardware"

    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["sources_from"] == "manual"
    assert data["solar_power_sensor"] == data["solar_production_sensor"] == ROOF_W
    assert data["grid_power_sensor"] == data["grid_import_power_sensor"] == METER_W
    assert data["battery_power_sensor"] == STORE_W
    assert data["battery_soc_sensor"] == STORE_LEVEL
    assert data["has_battery"] is True and data["has_ev"] is False
    assert data["observer_mode"] is True
    await hass.async_block_till_done()
    assert len(_sem_entries(hass)) == 1


@pytest.mark.asyncio
async def test_a_meter_with_two_sensors_is_taken_as_a_pair(home, no_setup):
    hass = home
    result = await _start(hass)
    result = await _next(hass, result, {
        "solar_power_sensor": ROOF_W, "grid_import_power_entity": IMPORT_W,
        "grid_export_power_entity": EXPORT_W})
    assert result["step_id"] == "hardware", result.get("errors")
    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["grid_import_power_entity"] == IMPORT_W
    assert data["grid_export_power_entity"] == EXPORT_W
    assert data["has_battery"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("typed,field", [
    ({"solar_power_sensor": ROOF_W}, "grid_import_power_sensor"),
    ({"solar_power_sensor": ROOF_W, "grid_import_power_entity": IMPORT_W},
     "grid_export_power_entity"),
    ({"solar_power_sensor": ROOF_W, "grid_export_power_entity": EXPORT_W},
     "grid_import_power_entity"),
])
async def test_a_missing_grid_sensor_is_an_error_the_user_can_put_right(
        home, no_setup, typed, field):
    hass = home
    result = await _start(hass)
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sources"
    assert result["errors"] == {field: "required"}
    assert not _sem_entries(hass)

    # the same page again, now complete
    result = await _next(hass, result, {
        "solar_power_sensor": ROOF_W, "grid_import_power_sensor": METER_W})
    assert result["step_id"] == "hardware"
    assert not result["errors"]


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [
    {"grid_import_power_sensor": METER_W},                       # no solar
    {"solar_power_sensor": NOT_POWER, "grid_import_power_sensor": METER_W},
    {"solar_power_sensor": "not an entity", "grid_import_power_sensor": METER_W},
])
async def test_input_the_page_cannot_take_is_refused_by_home_assistant(
        home, no_setup, typed):
    """A required sensor left out, a sensor that is no power sensor and
    text that is no entity never reach SEM: the page's own check refuses."""
    hass = home
    result = await _start(hass)
    with pytest.raises(InvalidData):
        await _next(hass, result, typed)
    assert not _sem_entries(hass)


# ── aborts ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_second_sem_is_refused(home, no_setup):
    """One SEM per home. The setup flow says so when its last page is
    sent, after the sensors were named: see the report of #1523."""
    hass = home
    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, title="SEM",
                    data={}).add_to_hass(hass)
    result = await _start(hass)
    assert result["step_id"] == "sources"
    result = await _next(hass, result, {
        "solar_power_sensor": ROOF_W, "grid_import_power_sensor": METER_W})
    assert result["step_id"] == "hardware"
    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(_sem_entries(hass)) == 1
    no_setup.assert_not_called()


@pytest.mark.asyncio
async def test_of_two_setup_dialogs_the_second_to_finish_is_refused(
        home, no_setup):
    hass = home
    first = await _start(hass)
    second = await _start(hass)
    sensors = {"solar_power_sensor": ROOF_W, "grid_import_power_sensor": METER_W}
    first = await _next(hass, first, sensors)
    second = await _next(hass, second, sensors)
    first = await _next(hass, first, {"generate_dashboard_on_install": False})
    assert first["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    second = await _next(hass, second, {"generate_dashboard_on_install": False})
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_configured"
    assert len(_sem_entries(hass)) == 1


@pytest.mark.asyncio
async def test_a_discovery_offers_the_setup_and_is_refused_once_set_up(
        home, no_setup):
    hass = home
    result = await _start(hass, SOURCE_INTEGRATION_DISCOVERY, {})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "sources"          # the user flow's first page
    hass.config_entries.flow.async_abort(result["flow_id"])

    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, title="SEM",
                    data={}).add_to_hass(hass)
    result = await _start(hass, SOURCE_INTEGRATION_DISCOVERY, {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.asyncio
async def test_an_unexpected_error_at_the_last_page_shows_the_page_again(
        home, no_setup):
    hass = home
    result = await _start(hass)
    result = await _next(hass, result, {
        "solar_power_sensor": ROOF_W, "grid_import_power_sensor": METER_W})
    with patch(f"{PKG}.config_flow._detect_hardware_specs",
               side_effect=RuntimeError("registry is away")):
        result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hardware"
    assert result["errors"] == {"base": "unknown"}
    assert not _sem_entries(hass)

    result = await _next(hass, result, {"generate_dashboard_on_install": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY


# ── reconfigure and options ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reconfigure_saved_unchanged_changes_nothing(
        home, no_setup, sem_config_entry):
    hass, entry = home, _own_current_entity(sem_config_entry)
    _seed_charger(hass)
    entry.add_to_hass(hass)
    # loaded once, so the entry is at today's version before the page opens
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    data_before, options_before = dict(entry.data), dict(entry.options)

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await _next(hass, result, _browser_submit(result))
    assert result["type"] is FlowResultType.ABORT, result.get("errors")
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert dict(entry.options) == options_before
    # no saved value changed; the one new key is a default the page showed
    assert {k: v for k, v in entry.data.items() if k in data_before} == data_before
    new = {k: v for k, v in entry.data.items()
           if k not in data_before and v not in (None, "", False)}
    assert new == {"enable_charger_notifications": True}
    assert len(_sem_entries(hass)) == 1
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.asyncio
async def test_reconfigure_refuses_an_entity_that_does_not_exist(
        home, no_setup, sem_config_entry):
    hass, entry = home, _own_current_entity(sem_config_entry)
    _seed_charger(hass)
    entry.add_to_hass(hass)
    data_before = dict(entry.data)
    result = await entry.start_reconfigure_flow(hass)
    typed = _browser_submit(result)
    typed["ev_total_energy_sensor"] = "sensor.gone_energy"
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"ev_total_energy_sensor": "entity_not_found"}
    assert dict(entry.data) == data_before

    # put right on the same page
    typed["ev_total_energy_sensor"] = "sensor.test_ev_total_energy"
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.asyncio
async def test_reconfigure_refuses_a_charger_sensor_that_is_not_there(
        home, no_setup, sem_config_entry):
    """A home that keeps its one charger in the setup data's own keys (no
    charger list): the page shows the charger's three sensors and checks
    them itself."""
    hass = home
    _seed_charger(hass)
    card = sem_config_entry.data["ev_chargers"][0]
    trio = {k: card[k] for k in ("ev_connected_sensor", "ev_charging_sensor",
                                 "ev_charging_power_sensor")}
    entry = MockConfigEntry(
        domain=DOMAIN, version=sem_config_entry.version,
        minor_version=sem_config_entry.minor_version, unique_id=DOMAIN,
        title="SEM", data={**{k: v for k, v in sem_config_entry.data.items()
                              if k != "ev_chargers"}, **trio})
    entry.add_to_hass(hass)
    data_before = dict(entry.data)

    result = await entry.start_reconfigure_flow(hass)
    typed = _browser_submit(result)
    assert typed["ev_connected_sensor"] == trio["ev_connected_sensor"]
    typed["ev_connected_sensor"] = "binary_sensor.gone_plug"
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert list(result["errors"]) == ["ev_connected_sensor"]
    assert dict(entry.data) == data_before

    typed["ev_connected_sensor"] = trio["ev_connected_sensor"]
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.ABORT, result.get("errors")
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.asyncio
async def test_reconfigure_refuses_a_notify_service_that_went_away(
        home, no_setup, sem_config_entry):
    """The picker lists the services there are, so the page's own check is
    for one that went between the page and the save."""
    hass, entry = home, _own_current_entity(sem_config_entry)
    _seed_charger(hass)
    entry.add_to_hass(hass)
    hass.services.async_register("notify", "phone", lambda call: None)
    result = await entry.start_reconfigure_flow(hass)
    hass.services.async_remove("notify", "phone")
    typed = _browser_submit(result, {"enable_mobile_notifications": True,
                                     "mobile_notification_service": "phone"})
    result = await _next(hass, result, typed)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mobile_notification_service": "service_not_found"}

    result = await _next(hass, result, _browser_submit(
        result, {"mobile_notification_service": ""}))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


@pytest.mark.asyncio
async def test_the_options_dialog_opens_and_saves_unchanged(
        sem_real_hass, sem_config_entry):
    """A running SEM: every page taken as shown, to the end. Nothing the
    user had set is changed by a walk through the dialog."""
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, _own_current_entity(sem_config_entry)
    _seed_sem_input_sensors(hass)
    _seed_charger(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    saved = {**entry.data, **entry.options}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    seen = []
    for _ in range(40):
        if result["type"] is not FlowResultType.FORM:
            break
        assert not result.get("errors"), (result["step_id"], result["errors"])
        seen.append(result["step_id"])
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=_browser_submit(result))
    # the main path, for a home with one charger, one battery, no heat pump
    assert seen == [
        "ev_charger", "ev_charger_menu", "settings", "settings_ev",
        "settings_phase_guard_topology", "settings_tariff", "load_management",
        "heat_pump", "heat_pump_menu", "battery_scheduler", "notifications"]
    assert result["type"] is FlowResultType.CREATE_ENTRY
    after = result["data"]
    changed = {k: (saved[k], after[k]) for k in saved
               if k in after and after[k] != saved[k] and k != "ev_chargers"}
    assert not changed, changed
    (card,) = after["ev_chargers"]
    for key, value in saved["ev_chargers"][0].items():
        assert card.get(key) == value, key
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# ── a fault these tests found, not fixed here ────────────────────────────
#
# SEM sets some chargers' current with an entity service (number.set_value)
# sent to a number entity, saved as ``ev_charger_service_entity_id``. The
# picker for that field takes binary_sensor, sensor and switch only (it has
# since the first release). Home Assistant sends the saved value back with
# the page and refuses it, so neither page can be saved until the field is
# emptied by hand. Which domains the picker should offer is a product
# choice (#1523 report).
#
# Looked at again (#1523): can a real install hold a number entity there?
# Not from a page (the picker never offers one) and not from discovery (it
# writes the plug's binary_sensor only). But the ``set_option`` action
# stores a charger row as it is sent, with no look at the entity's domain,
# and the charger then runs: the device writes ``number.set_value`` to that
# target. So the value is one an install can hold, the fixture stays, and
# the two tests stay expected failures. The test right below pins the path.

_NUMBER_TARGET = ("#1523: the pickers for ev_charger_service_entity_id refuse a "
                  "saved number entity, so the page cannot be saved unchanged")


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, raises=InvalidData, reason=_NUMBER_TARGET)
async def test_reconfigure_with_a_number_entity_as_service_target_saves(
        home, no_setup, sem_config_entry):
    hass, entry = home, sem_config_entry
    assert entry.data["ev_chargers"][0]["ev_charger_service_entity_id"].startswith("number.")
    _seed_charger(hass)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await _next(hass, result, _browser_submit(result))
    assert result["type"] is FlowResultType.ABORT


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, raises=InvalidData, reason=_NUMBER_TARGET)
async def test_the_options_dialog_with_a_number_entity_as_service_target_saves(
        sem_real_hass, sem_config_entry):
    with patch(f"{PKG}.hardware_detection."
               "discover_all_ev_chargers_from_registry", return_value=[]):
        seen, result = await _walk(sem_real_hass, sem_config_entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.asyncio
async def test_the_set_option_action_stores_a_number_entity_as_service_target(
        sem_real_hass, sem_config_entry):
    """How an install comes to hold the value the two tests above start
    from: the action takes the charger row as sent."""
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, _own_current_entity(sem_config_entry)
    _seed_sem_input_sensors(hass)
    _seed_charger(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (card,) = entry.options["ev_chargers"]
    assert not card.get("ev_charger_service_entity_id")

    await hass.services.async_call(DOMAIN, "set_option", {"options": {
        "ev_chargers": [{"id": card["id"],
                         "ev_charger_service": "number.set_value",
                         "ev_charger_service_entity_id": "number.test_charger_current"}],
    }}, blocking=True)
    await hass.async_block_till_done()

    (card,) = entry.options["ev_chargers"]
    assert card["ev_charger_service_entity_id"] == "number.test_charger_current"
    assert entry.state is ConfigEntryState.LOADED
    device = entry.runtime_data._ev_devices[card["id"]]
    assert device.charger_service == "number.set_value"
    assert device.charger_service_entity_id == "number.test_charger_current"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
