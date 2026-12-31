"""(#1523) The Repair helpers of coordinator/repair_issues.py no test ran.

Proves two things. One: the helpers the suite never called file (or
remove) the Repair they are named for, with the text values a person
reads. Two: a failing issue registry never leaves a helper as an error,
it is logged at debug and the cycle goes on; a sweep then counts nothing.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import homeassistant.const as ha_const
import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    repair_issues as ri,
)

LOGGER_NAME = ri._LOGGER.name
DOWN = "registry down"


def _issue(hass, issue_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


# ── helpers the suite never called: what they file ───────────────────


async def test_pinned_generic_platform_names_the_brand(hass):
    ri.raise_battery_platform_pinned_generic(hass, brand="huawei_solar")
    issue = _issue(hass, "battery_platform_pinned_generic")
    assert issue.translation_key == "battery_platform_pinned_generic"
    assert issue.translation_placeholders == {"brand": "huawei_solar"}
    assert issue.is_persistent is True
    assert issue.is_fixable is False

    ri.clear_battery_platform_pinned_generic(hass)
    assert _issue(hass, "battery_platform_pinned_generic") is None


async def test_unexpected_operating_mode_is_filed_per_entity_and_cleared(hass):
    ri.raise_battery_operating_mode_unexpected(
        hass, "select.policy", mode="fully_fed_to_grid", expected="max_self")
    issue = _issue(hass, "battery_operating_mode_unexpected_select.policy")
    assert issue.translation_key == "battery_operating_mode_unexpected"
    assert issue.translation_placeholders == {
        "entity_id": "select.policy", "mode": "fully_fed_to_grid",
        "expected": "max_self",
    }
    # the user decides: SEM offers no fix
    assert issue.is_fixable is False

    ri.clear_battery_operating_mode_unexpected(hass, "select.policy")
    assert _issue(hass, "battery_operating_mode_unexpected_select.policy") is None


async def test_invalid_system_work_mode_gives_the_reason_and_is_cleared(hass):
    ri.raise_deye_system_work_mode_invalid(
        hass, "select.work_mode", reason="no selling option")
    issue = _issue(hass, "deye_system_work_mode_invalid_select.work_mode")
    assert issue.translation_key == "deye_system_work_mode_invalid"
    assert issue.translation_placeholders == {
        "entity_id": "select.work_mode", "reason": "no selling option"}

    ri.clear_deye_system_work_mode_invalid(hass, "select.work_mode")
    assert _issue(hass, "deye_system_work_mode_invalid_select.work_mode") is None


async def test_put_back_not_done_names_both_options(hass):
    ri.raise_battery_put_back_not_done(
        hass, entity_id="select.mode", back="self_use", shown="hold")
    issue = _issue(hass, "battery_put_back_not_done")
    assert issue.translation_key == "battery_put_back_not_done"
    assert issue.translation_placeholders == {
        "entity_id": "select.mode", "back": "self_use", "shown": "hold"}
    assert issue.severity == ir.IssueSeverity.WARNING


async def test_missing_contact_value_is_an_error_per_contact(hass):
    ri.raise_heat_pump_contact_values_missing(
        hass, contact="relay1", entity_id=None, missing="on value")
    issue = _issue(hass, "heat_pump_contact_values_missing_relay1")
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.is_persistent is True
    # no entity: a dash, never "None"
    assert issue.translation_placeholders == {
        "contact": "relay1", "entity_id": "—", "missing": "on value"}


async def test_previous_install_leftovers_counts_and_clears(hass):
    ri.raise_previous_install_leftovers(hass, 4)
    issue = _issue(hass, "previous_install_leftovers")
    assert issue.translation_placeholders == {"removed": "4"}
    assert issue.is_persistent is True
    assert issue.is_fixable is False

    ri.clear_previous_install_leftovers(hass)
    assert _issue(hass, "previous_install_leftovers") is None


async def test_external_write_falls_back_to_the_device_key_as_name(hass):
    ri.raise_external_write_seen(hass, "battery", name="")
    issue = _issue(hass, "external_write_seen_battery")
    assert issue.translation_key == "external_write_seen"
    assert issue.translation_placeholders == {"name": "battery"}
    # SEM looks again after every start
    assert issue.is_persistent is False

    ri.clear_external_write_seen(hass, "battery")
    assert _issue(hass, "external_write_seen_battery") is None


async def test_heater_no_rise_shows_minutes_and_one_decimal(hass):
    ri.raise_heater_no_rise(hass, "tank1", name="Boiler", minutes=45, temp_c=41.26)
    issue = _issue(hass, "heater_no_rise_tank1")
    assert issue.translation_key == "heater_no_rise"
    assert issue.translation_placeholders == {
        "name": "Boiler", "minutes": "45", "temp": "41.3"}

    ri.clear_heater_no_rise(hass, "tank1")
    assert _issue(hass, "heater_no_rise_tank1") is None


async def test_legionella_below_stop_shows_whole_degrees(hass):
    ri.raise_legionella_below_stop(
        hass, "tank1", name="Boiler", stop_c=55.4, target_c=60.0)
    issue = _issue(hass, "legionella_below_stop_tank1")
    assert issue.translation_placeholders == {
        "name": "Boiler", "stop": "55", "target": "60"}

    ri.clear_legionella_below_stop(hass, "tank1")
    assert _issue(hass, "legionella_below_stop_tank1") is None


async def test_shared_meter_two_prices_has_a_safe_id_and_is_cleared(hass):
    ri.raise_shared_meter_two_prices(
        hass, "sensor.Meter-1", devices="Boiler, Pump", used="0.30")
    issue = _issue(hass, "shared_meter_two_prices_sensor_meter_1")
    assert issue.translation_key == "shared_meter_two_prices"
    assert issue.translation_placeholders == {
        "meter": "sensor.Meter-1", "devices": "Boiler, Pump", "used": "0.30"}

    ri.clear_shared_meter_two_prices(hass, "sensor.Meter-1")
    assert _issue(hass, "shared_meter_two_prices_sensor_meter_1") is None


@pytest.mark.parametrize(
    ("story", "key"),
    [
        (ri.SIGN_DECLARED_DISAGREES, "sign_declared_disagrees"),
        (ri.SIGN_LEARNED_UNSURE, "sign_learned_unsure"),
        ("a story nobody wrote", "sign_learned_unsure"),
    ],
)
async def test_sign_direction_picks_its_text_by_story(hass, story, key):
    ri.raise_sign_direction(hass, "grid", story, sensor="sensor.grid")
    issue = _issue(hass, "sign_direction_grid")
    assert issue.translation_key == key
    assert issue.translation_placeholders == {"sensor": "sensor.grid"}


async def test_tank_repairs_go_when_no_tank_is_left(hass):
    ri.raise_heater_no_rise(hass, "tank1", name="Boiler", minutes=45, temp_c=40.0)
    ri.raise_legionella_below_stop(
        hass, "tank1", name="Boiler", stop_c=55.0, target_c=60.0)

    # a tank is still set up: both stay
    assert ri.clear_orphan_hot_water_repairs(
        hass, currently_configured_entity="switch.boiler",
        currently_configured_temp_sensor=None) == 0
    assert _issue(hass, "heater_no_rise_tank1") is not None

    assert ri.clear_orphan_hot_water_repairs(
        hass, currently_configured_entity=None,
        currently_configured_temp_sensor=None) == 2
    assert _issue(hass, "heater_no_rise_tank1") is None
    assert _issue(hass, "legionella_below_stop_tank1") is None


async def test_orphan_sweep_with_nothing_known_leaves_everything(hass):
    ri.raise_sensor_stale(hass, "sensor.old")
    assert ri.clear_orphan_repairs(hass) == 0
    assert _issue(hass, "sensor_stale_sensor.old") is not None


def test_versions_survive_a_home_assistant_without_a_version(monkeypatch):
    monkeypatch.delattr(ha_const, "__version__")
    hass = MagicMock()
    hass.data = {DOMAIN: {"_manifest_version": "2.4.0"}}
    assert ri._versions(hass) == {"sem_version": "2.4.0", "ha_version": ""}


# ── a failing registry never breaks the caller ───────────────────────


class _DownRegistry:
    """Stands in for the issue_registry module: every write fails."""

    IssueSeverity = ir.IssueSeverity

    def __init__(self) -> None:
        self.created: list[str] = []
        self.deleted: list[str] = []

    def async_create_issue(self, hass: Any, domain: str = "", issue_id: str = "",
                           **kwargs: Any) -> None:
        self.created.append(issue_id)
        raise RuntimeError(DOWN)

    def async_delete_issue(self, hass: Any, domain: str, issue_id: str) -> None:
        self.deleted.append(issue_id)
        raise RuntimeError(DOWN)

    def async_get(self, hass: Any) -> Any:
        raise RuntimeError(DOWN)


@pytest.fixture
def down(monkeypatch) -> _DownRegistry:
    registry = _DownRegistry()
    monkeypatch.setattr(ri, "ir", registry)
    return registry


def _mock_hass() -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    return hass


#: helper, args, kwargs, the issue id asked for, a part of the debug line
CREATE_CASES = [
    ("raise_sensor_stale", ("sensor.x",), {},
     "sensor_stale_sensor.x", "(stale) failed for sensor.x"),
    ("raise_charger_actuation_failed", ("dev1",), {"name": "Box", "error": "timeout"},
     None, "create failed for dev1"),
    ("raise_split_grid_guessed", (),
     {"import_entity": "sensor.i", "export_entity": "sensor.e"},
     "split_grid_guessed", "create (split_grid_guessed) failed"),
    ("raise_split_grid_rejected", (),
     {"import_entity": "sensor.i", "export_entity": "sensor.e"},
     "split_grid_rejected", "create (split_grid_rejected) failed"),
    ("raise_half_grid_pair", (), {"import_entity": "sensor.i", "export_entity": None},
     "half_grid_pair", "create (half_grid_pair) failed"),
    ("raise_unseen_power_row", ("solar",),
     {"energy_entity": "sensor.e", "power_entity": "sensor.p"},
     None, "create (unseen_power_row_solar) failed"),
    ("raise_sign_direction", ("grid", ri.SIGN_COUNTERS_WIN), {"sensor": "sensor.g"},
     "sign_direction_grid", "create (sign_direction_grid) failed"),
    ("raise_soc_zones_out_of_order", (),
     {"priority": 30.0, "buffer": 50.0, "auto_start": 40.0},
     "soc_zones_out_of_order", "create (soc_zones_out_of_order)"),
    ("raise_battery_platform_pinned_generic", (), {"brand": "huawei_solar"},
     "battery_platform_pinned_generic", "pinned platform"),
    ("raise_battery_operating_mode_unexpected", ("select.m",),
     {"mode": "a", "expected": "b"}, None, "create failed for select.m"),
    ("raise_deye_system_work_mode_invalid", ("select.m",), {"reason": "r"},
     None, "create failed for select.m"),
    ("raise_charger_failsafe_suspected", ("dev1",), {"name": "Box", "interval_s": 30.0},
     None, "create failed for dev1"),
    ("raise_battery_put_back_not_done", (),
     {"entity_id": "select.m", "back": "a", "shown": "b"},
     "battery_put_back_not_done", "create failed for select.m"),
    ("raise_battery_night_backfill_incomplete", (),
     {"missing": "2026-12-01", "unbalanced": 1, "recovered": 2},
     None, "failed for backfill"),
    ("raise_charger_stop_unenforceable", ("dev1",),
     {"name": "Box", "power_w": 4000.0, "entity": "switch.x"},
     None, "create failed for dev1"),
    ("raise_charger_phase_count_mismatch", ("dev1",),
     {"name": "Box", "believed": 3, "measured": 1, "watts_per_amp": 230.0,
      "nominal_wpa": 690.0, "samples": 5},
     None, "create failed for dev1"),
    ("raise_security_devices_not_used", (["Alarm", "Siren"],), {},
     "security_devices_not_used", "security_devices_not_used failed"),
    ("raise_sensors_going_away", (),
     {"version": "3.0.0", "uses": [("sensor.sem_old", ["automation"])]},
     "sensors_going_away", "sensors_going_away failed"),
    ("raise_features_going_away", (), {"version": "3.0.0", "names": ["Old thing"]},
     "features_going_away", "features_going_away failed"),
    ("raise_actions_going_away", (),
     {"version": "3.0.0", "uses": [("sem.old_action", ["script"])]},
     "actions_going_away", "actions_going_away failed"),
    ("raise_battery_charge_limit_not_put_back", (),
     {"entity_id": "number.limit", "target_w": 5000.0, "current_w": 0.0},
     None, "battery_charge_limit_not_put_back failed"),
    ("raise_no_recorder", (), {}, None, "no_recorder failed"),
    ("raise_heat_pump_contact_values_missing", (),
     {"contact": "relay1", "entity_id": "select.x", "missing": "on value"},
     "heat_pump_contact_values_missing_relay1",
     "heat_pump_contact_values_missing failed"),
    ("raise_keba_failsafe_active", (), {"charger_name": "Garage"},
     None, "keba_failsafe_active failed"),
    ("raise_battery_control_write_not_taken", (),
     {"entity_id": "number.x", "wanted": "1", "seen": "2", "strikes": 3},
     None, "create failed for number.x"),
    ("raise_battery_option_not_listed", ("select.x",),
     {"wanted": "a", "options": "b, c"}, None, "create failed for select.x"),
    ("raise_battery_hold_option_wrong", (), {"entity_id": "select.x", "option": "a"},
     None, "create failed for select.x"),
    ("raise_battery_limit_not_followed", ("number.x",), {"limit": "0", "power": "800"},
     None, "create failed for number.x"),
    ("raise_charge_select_stuck", (), {"entity": "select.x", "option": "a"},
     None, "create failed for select.x"),
    ("raise_previous_install_leftovers", (3,), {},
     "previous_install_leftovers", "failed for leftovers"),
    ("raise_external_write_seen", ("battery",), {"name": "Battery"},
     "external_write_seen_battery", "create (external_write_seen_battery)"),
    ("raise_heater_no_rise", ("tank1",),
     {"name": "Boiler", "minutes": 45, "temp_c": 41.2},
     "heater_no_rise_tank1", "failed for heater tank1"),
    ("raise_legionella_below_stop", ("tank1",),
     {"name": "Boiler", "stop_c": 55.0, "target_c": 60.0},
     "legionella_below_stop_tank1", "failed for legionella stop tank1"),
    ("raise_legionella_above_unit_max", ("tank1",),
     {"name": "Boiler", "max_c": 55.0, "target_c": 60.0},
     "legionella_above_unit_max_tank1", "failed for legionella max tank1"),
    ("raise_price_not_read", ("import",), {"entity": "sensor.price"},
     "import_price_not_read", "create (import_price_not_read)"),
    ("raise_dashboard_price_differs", ("export",),
     {"dashboard": 0.08, "sem": 0.075, "currency": "CHF"},
     "energy_dashboard_export_price_differs",
     "create (energy_dashboard_export_price_differs)"),
    ("raise_shared_meter_two_prices", ("sensor.Meter-1",),
     {"devices": "A, B", "used": "0.30"},
     "shared_meter_two_prices_sensor_meter_1", "create (shared_meter_two_prices)"),
]


@pytest.mark.parametrize(
    ("helper", "args", "kwargs", "issue_id", "line"),
    CREATE_CASES, ids=[case[0] for case in CREATE_CASES])
def test_a_failed_create_is_logged_and_swallowed(
        down, caplog, helper, args, kwargs, issue_id, line):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    assert getattr(ri, helper)(_mock_hass(), *args, **kwargs) is None

    assert len(down.created) == 1
    if issue_id is not None:
        assert down.created == [issue_id]
    lines = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]
    assert any(line in text and DOWN in text for text in lines), lines
    assert all(r.levelno == logging.DEBUG for r in caplog.records
               if r.name == LOGGER_NAME)


#: helper, args, the issue ids it tries to delete, a part of the debug line
#: (None: this helper stays silent)
DELETE_CASES = [
    ("clear_half_grid_pair", (), ["half_grid_pair"], "delete (half_grid_pair) failed"),
    ("clear_unseen_power_row", ("solar",), None,
     "delete (unseen_power_row_solar) failed"),
    ("clear_sign_direction", ("grid",), ["sign_direction_grid"],
     "delete (sign_direction_grid) failed"),
    ("clear_split_grid_guessed", (), ["split_grid_guessed", "split_grid_rejected"],
     "delete (split_grid_rejected) failed"),
    ("clear_power_sensor_not_found", ("solar",), ["power_sensor_not_found_solar"],
     "delete (power_sensor_not_found_solar)"),
    ("clear_battery_operating_mode_unexpected", ("select.m",),
     ["battery_operating_mode_unexpected_select.m"], "delete failed for select.m"),
    ("clear_deye_system_work_mode_invalid", ("select.m",),
     ["deye_system_work_mode_invalid_select.m"], "delete failed for select.m"),
    ("clear_charger_failsafe_suspected", ("dev1",), None, "delete failed for dev1"),
    ("clear_load_current_control_wrong_unit", ("dev1",), None,
     "delete failed for dev1"),
    ("clear_load_shed_futile", (), None, "delete load_shed_futile failed"),
    ("clear_no_forecast_integration", (), None, "delete no_forecast failed"),
    ("clear_no_recorder", (), None, "delete no_recorder failed"),
    ("clear_battery_option_not_listed", ("select.x",), None,
     "delete failed for select.x"),
    ("clear_previous_install_leftovers", (), ["previous_install_leftovers"],
     "delete failed for leftovers"),
    ("clear_heater_no_rise", ("tank1",), ["heater_no_rise_tank1"],
     "delete failed for heater tank1"),
    ("clear_legionella_above_unit_max", ("tank1",),
     ["legionella_above_unit_max_tank1"], "delete failed for legionella max tank1"),
    ("clear_legionella_below_stop", ("tank1",), ["legionella_below_stop_tank1"],
     "delete failed for legionella stop tank1"),
    ("clear_dashboard_price_differs", ("import",),
     ["energy_dashboard_import_price_differs"], None),
    ("clear_shared_meter_two_prices", ("sensor.Meter-1",),
     ["shared_meter_two_prices_sensor_meter_1"], None),
]


@pytest.mark.parametrize(
    ("helper", "args", "issue_ids", "line"),
    DELETE_CASES, ids=[case[0] for case in DELETE_CASES])
def test_a_failed_delete_is_swallowed(down, caplog, helper, args, issue_ids, line):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

    assert getattr(ri, helper)(_mock_hass(), *args) is None

    assert down.deleted, "the helper never asked the registry"
    if issue_ids is not None:
        assert down.deleted == issue_ids
    lines = [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME]
    if line is None:
        assert lines == []
    else:
        assert any(line in text and DOWN in text for text in lines), lines


@pytest.mark.parametrize(
    ("helper", "other"),
    [("raise_split_grid_guessed", "split_grid_rejected"),
     ("raise_split_grid_rejected", "split_grid_guessed")],
)
def test_a_grid_guess_notice_still_files_when_retiring_the_other_fails(
        down, caplog, helper, other):
    """The delete of the opposite notice fails first; the create is tried."""
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    getattr(ri, helper)(_mock_hass(), import_entity="sensor.i", export_entity=None)
    assert down.deleted == [other]
    assert len(down.created) == 1
    assert f"delete ({other}) failed: {DOWN}" in caplog.text


# ── sweeps on a failing registry ─────────────────────────────────────


class _ListedRegistry(_DownRegistry):
    """Lists issues, but every delete fails."""

    def __init__(self, issue_ids: list[str], *, issues: Any = None) -> None:
        super().__init__()
        self._issues = (
            issues if issues is not None
            else {(DOMAIN, issue_id): object() for issue_id in issue_ids})

    def async_get(self, hass: Any) -> Any:
        return SimpleNamespace(issues=self._issues)


def test_hot_water_sweep_counts_only_what_it_deleted(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    registry = _ListedRegistry(["hot_water_entity_unavailable_switch.old"])
    monkeypatch.setattr(ri, "ir", registry)

    assert ri.clear_orphan_hot_water_repairs(
        _mock_hass(), currently_configured_entity="switch.new",
        currently_configured_temp_sensor=None) == 0
    assert registry.deleted == ["hot_water_entity_unavailable_switch.old"]
    assert "delete failed for orphan hot_water_entity_unavailable_switch.old" in caplog.text


def test_hot_water_sweep_survives_an_unreadable_issue_list(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    registry = _ListedRegistry([], issues=object())      # has no keys()
    monkeypatch.setattr(ri, "ir", registry)

    assert ri.clear_orphan_hot_water_repairs(
        _mock_hass(), currently_configured_entity=None,
        currently_configured_temp_sensor=None) == 0
    assert registry.deleted == []
    assert "Orphan hot-water repair sweep failed" in caplog.text


def test_heat_pump_sweep_counts_only_what_it_deleted(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    registry = _ListedRegistry([
        "heat_pump_relay1_unavailable_switch.old",
        "heat_pump_relay2_unavailable_switch.kept",
    ])
    monkeypatch.setattr(ri, "ir", registry)

    assert ri.clear_orphan_heat_pump_relay_repairs(
        _mock_hass(), currently_configured_ids={"switch.kept"}) == 0
    assert registry.deleted == ["heat_pump_relay1_unavailable_switch.old"]
    assert "delete failed for orphan heat_pump_relay1_unavailable_switch.old" in caplog.text


def test_heat_pump_sweep_survives_an_unreadable_issue_list(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    monkeypatch.setattr(ri, "ir", _ListedRegistry([], issues=object()))

    assert ri.clear_orphan_heat_pump_relay_repairs(
        _mock_hass(), currently_configured_ids=set()) == 0
    assert "Orphan heat-pump-repair sweep failed" in caplog.text


def test_charger_sweep_returns_zero_when_the_registry_is_down(down, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    assert ri.clear_orphan_charger_repairs(
        _mock_hass(), charger_ids={"c1"}, control_entities=set()) == 0
    assert down.deleted == []
    assert f"Orphan charger-repair sweep failed: {DOWN}" in caplog.text


def test_charger_sweep_counts_only_what_it_deleted(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    gone = ri._failsafe_issue_id("gone")
    kept = ri._failsafe_issue_id("c1")
    registry = _ListedRegistry([gone, kept])
    monkeypatch.setattr(ri, "ir", registry)

    assert ri.clear_orphan_charger_repairs(
        _mock_hass(), charger_ids={"c1"}, control_entities=set()) == 0
    assert registry.deleted == [gone]
    assert f"delete failed for orphan {gone}" in caplog.text


def test_orphan_sweep_returns_zero_when_the_registry_is_down(down, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    assert ri.clear_orphan_repairs(
        _mock_hass(), read_entities=frozenset({"sensor.kept"})) == 0
    assert f"Orphan repair sweep failed: {DOWN}" in caplog.text


def test_orphan_sweep_counts_only_what_it_deleted(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    gone = ri._stale_issue_id("sensor.old")
    kept = ri._stale_issue_id("sensor.kept")
    registry = _ListedRegistry([gone, kept])
    monkeypatch.setattr(ri, "ir", registry)

    assert ri.clear_orphan_repairs(
        _mock_hass(), read_entities=frozenset({"sensor.kept"})) == 0
    assert registry.deleted == [gone]
    assert f"delete failed for orphan {gone}" in caplog.text


def test_keba_failsafe_state_is_unknown_when_states_cannot_be_read(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    hass = _mock_hass()
    hass.states.async_all.side_effect = RuntimeError("states not ready")
    assert ri.detect_keba_failsafe_state(hass) is None
    assert "detect_keba_failsafe_state failed: states not ready" in caplog.text
