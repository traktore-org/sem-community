"""(#1381) 2.3.0 release review — the real defects in the four charge modes.

* a naive or garbled plan timestamp never stops "Now" from starting;
* an automatic "Now" is never longer than eight hours; a time the user
  chooses is honoured as set;
* "Now" has ONE start (``start_user_now``): the select, ``set_option`` with
  ``charge_mode: now`` and the voice intents end it the same way;
* the Repair names what it cannot see.
"""
from __future__ import annotations

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator
from custom_components.solar_energy_management.const import DOMAIN

from .test_services_real import _seed_sem_input_sensors, _setup_sem


def _coord(blocks, cid="ev_charger"):
    c = SEMCoordinator.__new__(SEMCoordinator)
    c._energy_plan_shadow = {"blocks": blocks}
    return c


def _block(cid, start, hours=1):
    return {"id": f"ev:{cid}", "start": start.isoformat(),
            "end": (start + timedelta(hours=hours)).isoformat()}


def test_a_naive_plan_timestamp_does_not_stop_now():
    now = dt_util.utcnow().replace(microsecond=0)
    local = dt_util.as_local(now + timedelta(hours=3)).replace(tzinfo=None)
    c = _coord([_block("ev_charger", local)])
    assert c.now_minutes_for("ev_charger", now) == 180


@pytest.mark.parametrize("garbage", [None, "", "soon", 12, {"a": 1}])
def test_an_unreadable_plan_gives_two_hours_and_never_raises(garbage):
    c = _coord([{"id": "ev:ev_charger", "start": garbage, "end": garbage}])
    assert c.now_minutes_for("ev_charger") == 120
    c._energy_plan_shadow = {"blocks": 5}                  # not even a list
    assert c.now_minutes_for("ev_charger") == 120


def test_an_unreadable_plan_is_logged_once(caplog):
    c = _coord([])
    with patch.object(SEMCoordinator, "_now_minutes_from_plan",
                      side_effect=TypeError("boom")):
        with caplog.at_level("WARNING"):
            assert c.now_minutes_for("x") == 120
            assert c.now_minutes_for("x") == 120
    assert sum("Now: the plan could not be read" in r.message
               for r in caplog.records) == 1


def test_an_automatic_now_is_at_most_eight_hours():
    now = dt_util.utcnow().replace(microsecond=0)
    c = _coord([_block("ev_charger", now + timedelta(hours=20))])
    assert c.now_minutes_for("ev_charger", now) == 8 * 60
    c = _coord([_block("ev_charger", now + timedelta(hours=3))])
    assert c.now_minutes_for("ev_charger", now) == 180      # under the cap: as is


def test_a_time_the_user_chooses_is_honoured_beyond_eight_hours():
    c = _coord([])
    c.set_plan_override = MagicMock()
    assert c.start_user_now("ev_charger", 14 * 60, fixed_end=True) == 14 * 60
    c.set_plan_override.assert_called_once_with(
        "ev_charger", "force", 14 * 60, user_now=True, fixed_end=True)


def test_start_user_now_without_minutes_uses_the_automatic_end():
    now = dt_util.utcnow()
    c = _coord([_block("ev_charger", now + timedelta(hours=2, minutes=5))])
    c.set_plan_override = MagicMock()
    used = c.start_user_now("ev_charger")
    assert 120 <= used <= 125
    c.set_plan_override.assert_called_once_with(
        "ev_charger", "force", used, user_now=True, fixed_end=False)


# ─── every route starts the same timed Now ──────────────────────────────

@pytest.mark.asyncio
async def test_set_option_now_is_the_same_timed_now_not_the_untimed_always_max(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    _seed_sem_input_sensors(hass)
    for n in ("left", "right"):
        hass.states.async_set(f"sensor.test_wb_{n}_charging_power", "0", {"unit_of_measurement": "W"})
        hass.states.async_set(f"number.test_wb_{n}_max_current", "0", {"unit_of_measurement": "A"})
        hass.states.async_set(f"binary_sensor.test_wb_{n}_cable_connected", "off")
        hass.states.async_set(f"sensor.test_wb_{n}_status", "idle")
    await _setup_sem(hass, entry)
    coord = entry.runtime_data
    before = {c["id"]: c["charge_mode"] for c in entry.options["ev_chargers"]}

    await hass.services.async_call(
        DOMAIN, "set_option",
        {"options": {"ev_chargers": [{"id": "ev_charger_1", "charge_mode": "now"}]}},
        blocking=True)
    await hass.async_block_till_done()

    rec = coord._plan_overrides.get("ev_charger_1")
    assert rec is not None and rec.action == "force" and rec.user_now
    stored = {c["id"]: c["charge_mode"] for c in entry.options["ev_chargers"]}
    assert stored == before, "Now is a timed claim; the stored strategy stays"
    assert stored["ev_charger_1"] == "solar_plus_cheap"


@pytest.mark.asyncio
async def test_the_select_and_set_option_end_now_the_same_way(
    sem_real_hass, sem_multi_wallbox_config_entry,
):
    hass, entry = sem_real_hass, sem_multi_wallbox_config_entry
    _seed_sem_input_sensors(hass)
    for n in ("left", "right"):
        hass.states.async_set(f"sensor.test_wb_{n}_charging_power", "0", {"unit_of_measurement": "W"})
        hass.states.async_set(f"number.test_wb_{n}_max_current", "0", {"unit_of_measurement": "A"})
        hass.states.async_set(f"binary_sensor.test_wb_{n}_cable_connected", "off")
        hass.states.async_set(f"sensor.test_wb_{n}_status", "idle")
    await _setup_sem(hass, entry)
    coord = entry.runtime_data

    await hass.services.async_call(
        DOMAIN, "set_option",
        {"options": {"ev_chargers": [{"id": "ev_charger_1", "charge_mode": "now"}]}},
        blocking=True)
    via_option = coord._plan_overrides["ev_charger_1"]
    coord.clear_plan_override("ev_charger_1")

    sel = hass.data["entity_components"]["select"].get_entity(
        "select.sem_charger_ev_charger_1_charge_mode")
    await sel.async_select_option("now")
    via_select = coord._plan_overrides["ev_charger_1"]

    assert (via_option.action, via_option.user_now) == (via_select.action, via_select.user_now)
    gap = abs((via_option.expires_at - via_select.expires_at).total_seconds())
    assert gap < 5, "the same Now ends at the same time on both routes"


def test_every_route_starts_now_through_the_one_function():
    """The select, the voice intents and ``set_option`` call ``start_user_now``;
    nothing but that function (and the explicit ``set_plan_override`` service)
    starts a user's "force" by itself."""
    from .ast_contracts import call_sites
    sites = {str(p) for p, _l, _k in call_sites("start_user_now")}
    assert {"select.py", "assist_intents.py", "__init__.py"} <= sites, sites
    # the voice intents no longer call set_plan_override with a force of their own
    forced_here = [(p, k) for p, _l, k in call_sites("set_plan_override")
                   if str(p) in ("select.py", "assist_intents.py")]
    force_calls = [k for _p, k in forced_here if "user_now" in k]
    assert force_calls == [], forced_here


# ─── the Repair sees what it did not see ────────────────────────────────

from custom_components.solar_energy_management.coordinator import old_mode_names as om  # noqa: E402

SEL = "select.sem_charger_ev_charger_charge_mode"


def test_a_renamed_select_is_found_by_its_registry_id():
    renamed = "select.my_wallbox_mode"
    cfg = {"alias": "Night", "actions": [
        {"action": "select.select_option", "target": {"entity_id": renamed},
         "data": {"option": "solar_only"}}]}
    assert om.find_old_mode_uses("automation", [cfg]) == []          # not by name
    assert om.find_old_mode_uses(
        "automation", [cfg], frozenset({renamed})) == [("Night", "solar_only", "sun")]


def test_a_renamed_select_in_a_template_is_found():
    renamed = "select.my_wallbox_mode"
    cfg = {"alias": "Tpl", "conditions": [
        {"condition": "template",
         "value_template": "{{ is_state('" + renamed + "', 'always_max') }}"}]}
    assert om.find_old_mode_uses(
        "automation", [cfg], frozenset({renamed})) == [("Tpl", "always_max", "now")]


def test_files_hold_automations_scripts_and_packages(tmp_path):
    (tmp_path / "automations.yaml").write_text(
        "- alias: Broken one\n  actions:\n  - action: select.select_option\n"
        f"    target: {{entity_id: {SEL}}}\n    data: {{option: solar_only}}\n"
        "  use_blueprint: {path: x.yaml, input: {a: !input b}}\n")
    (tmp_path / "scripts.yaml").write_text(
        "night_car:\n  sequence:\n  - action: select.select_option\n"
        f"    target: {{entity_id: {SEL}}}\n    data: {{option: min_plus_solar}}\n")
    pk = tmp_path / "packages"
    pk.mkdir()
    (pk / "car.yaml").write_text(
        "automation:\n- alias: In package\n  actions:\n  - action: select.select_option\n"
        f"    target: {{entity_id: {SEL}}}\n    data: {{option: always_max}}\n"
        "script:\n  pkg_script:\n    sequence:\n    - action: select.select_option\n"
        f"      target: {{entity_id: {SEL}}}\n      data: {{option: solar_plus_cheap}}\n")
    autos, scripts = om.file_configs(str(tmp_path))
    names = sorted(om._name_of(c, "") for c in autos + scripts)
    assert names == ["Broken one", "In package", "night_car", "pkg_script"]
    found = (om.find_old_mode_uses("automation", autos)
             + om.find_old_mode_uses("script", scripts))
    assert {f[0] for f in found} == {"Broken one", "In package", "night_car", "pkg_script"}


def test_an_unreadable_or_huge_file_is_skipped_never_raises(tmp_path, monkeypatch):
    (tmp_path / "automations.yaml").write_text("- alias: [unclosed\n")
    (tmp_path / "scripts.yaml").write_text("x: " + "a" * 100)
    monkeypatch.setattr(om, "_MAX_YAML_BYTES", 10)
    assert om.file_configs(str(tmp_path)) == ([], [])


def test_only_configs_home_assistant_did_not_load_come_from_files():
    loaded = [{"alias": "A"}, {"alias": "B"}]
    files = [{"alias": "A"}, {"alias": "C"}, {"id": "D"}, {"x": 1}]
    got = om._unloaded(files, loaded)
    assert [om._name_of(c, "") for c in got] == ["C", "D", ""]


@pytest.mark.asyncio
async def test_the_full_check_reports_a_failed_automation_once(hass, tmp_path):
    (tmp_path / "automations.yaml").write_text(
        "- alias: Failed to load\n  actions:\n  - action: select.select_option\n"
        f"    target: {{entity_id: {SEL}}}\n    data: {{option: solar_only}}\n")
    hass.config.config_dir = str(tmp_path)
    found = await om.async_check_old_mode_uses(hass)
    assert found == [("Failed to load", "solar_only", "sun")]
    from homeassistant.helpers import issue_registry as ir
    from custom_components.solar_energy_management.const import DOMAIN
    assert ir.async_get(hass).async_get_issue(DOMAIN, om.ISSUE_ID) is not None
    (tmp_path / "automations.yaml").write_text("[]\n")
    assert await om.async_check_old_mode_uses(hass) == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, om.ISSUE_ID) is None


def test_the_repair_names_its_limits_in_every_language():
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    files = [root / "strings.json", *sorted((root / "translations").glob("*.json"))]
    en = json.loads(files[0].read_text())["issues"]["old_charge_mode_names"]["description"]
    assert "pieces in a template" in en and "did not load" in en
    for f in files[1:]:
        text = json.loads(f.read_text())["issues"]["old_charge_mode_names"]["description"]
        assert "{uses}" in text, f.name
        if f.name != "en.json":
            assert text != en, f.name
