"""#1528 — fewer settings, and one name for each.

What this pins:

* A setting that nothing reads is gone from the pages (``initial_current``),
  and a saved config that still holds it loads and keeps it.
* Three settings were read under two names. The 18.3 entry migration moves a
  saved old name to the one name SEM reads, with the value the reader used.
* The stop delay has one default (180 s), also on its number entity.
* The night a rebuilt battery record covers is a constant, not a config read.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management import (
    _move_renamed_options, async_migrate_entry,
)
from custom_components.solar_energy_management.config_flow import (
    OPTIONS_FLOW_OWNED_KEYS, OptionsFlowHandler, SolarEnergyManagementConfigFlow,
)
from custom_components.solar_energy_management.consts.core import (
    DEFAULT_EV_DISABLE_DELAY_SEC, DEFAULT_EV_ENABLE_DELAY_SEC,
)
from custom_components.solar_energy_management.coordinator import (
    charge_stability, night_backfill,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerConfig,
)

ROOT = Path(sem.__file__).parent
OLD_NAMES = ("battery_cycle_cost_per_kwh", "enable_keba_notifications",
             "min_solar_power")


# ── the old readers, kept here as the reference the move must match ──────
def _old_wear(cfg):
    raw = cfg.get("battery_cycle_cost")
    if raw is None or raw == "":
        legacy = cfg.get("battery_cycle_cost_per_kwh")
        if legacy is None or legacy == "":
            return 0.0
        try:
            return max(0.0, float(legacy)) / 2
        except (TypeError, ValueError):
            return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def _old_notify(cfg):
    return cfg.get("enable_charger_notifications",
                   cfg.get("enable_keba_notifications", True))


def _old_min_solar(cfg):
    return cfg.get("minimum_solar_power", cfg.get("min_solar_power", 1000))


def _new_wear(cfg):
    return SchedulerConfig.from_config(cfg).battery_cycle_cost


def _new_notify(cfg):
    return cfg.get("enable_charger_notifications", True)


def _new_min_solar(cfg):
    return cfg.get("minimum_solar_power", 1000)


READERS = ((_old_wear, _new_wear), (_old_notify, _new_notify),
           (_old_min_solar, _new_min_solar))

SAVED = [
    # (data, options)
    ({"battery_cycle_cost_per_kwh": 0.06}, {}),
    ({}, {"battery_cycle_cost_per_kwh": 0.06}),
    ({"battery_cycle_cost": 0.01, "battery_cycle_cost_per_kwh": 0.06}, {}),
    ({"battery_cycle_cost": None}, {"battery_cycle_cost_per_kwh": "0.08"}),
    ({"battery_cycle_cost_per_kwh": 0.06}, {"battery_cycle_cost": ""}),
    ({"battery_cycle_cost_per_kwh": "junk"}, {}),
    ({"battery_cycle_cost_per_kwh": None}, {}),
    ({"battery_cycle_cost": 0.0, "battery_cycle_cost_per_kwh": 0.06}, {}),
    ({"enable_keba_notifications": False}, {}),
    ({}, {"enable_keba_notifications": False}),
    ({"enable_keba_notifications": False},
     {"enable_charger_notifications": True}),
    ({"enable_charger_notifications": False},
     {"enable_keba_notifications": True}),
    ({"min_solar_power": 800.0}, {}),
    ({}, {"min_solar_power": 0}),
    ({"min_solar_power": 800.0}, {"minimum_solar_power": 1500.0}),
    ({"minimum_solar_power": 1500.0}, {"min_solar_power": 800.0}),
    # a real saved set: both names side by side
    ({}, {"enable_charger_notifications": True,
          "enable_keba_notifications": True, "min_solar_power": 1000.0,
          "minimum_solar_power": 1000.0, "battery_cycle_cost": 0.0}),
    ({}, {}),
]


@pytest.mark.parametrize("data,options", SAVED)
def test_a_saved_value_runs_the_same_after_the_move(data, options):
    before = {**data, **options}
    new_data, new_options, _moved = _move_renamed_options(data, options)
    after = {**new_data, **new_options}
    for old_reader, new_reader in READERS:
        assert new_reader(after) == old_reader(before)
        # going back: an older SEM (the old reader) finds the same value
        # in the moved entry, because it took the new name first
        assert old_reader(after) == old_reader(before)
    assert not set(OLD_NAMES) & set(after)
    # a second run changes nothing
    assert _move_renamed_options(new_data, new_options) == (new_data, new_options, [])
    # the input is not changed in place
    assert before == {**data, **options}


def test_the_move_touches_nothing_else():
    data = {"ev_chargers": [{"id": "c1", "initial_current": 12}],
            "initial_current": 10, "min_solar_power": 800}
    new_data, new_options, moved = _move_renamed_options(data, {"x": 1})
    assert moved == ["min_solar_power"]
    assert new_options == {"x": 1}
    assert new_data == {"ev_chargers": [{"id": "c1", "initial_current": 12}],
                        "initial_current": 10, "minimum_solar_power": 800}


def test_the_readers_know_one_name_each():
    for _old_reader, new_reader in READERS:
        for old in OLD_NAMES:
            assert new_reader({old: 0.5}) == new_reader({})
    hits = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if rel == "__init__.py" or rel.startswith((
                "tests/", "scripts/", "tools/", "dashboard/", "docs/",
                "graphify-out/", ".")):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and node.value in OLD_NAMES:
                hits.append((rel, node.lineno, node.value))
    assert hits == []


# ── the entry migration ──────────────────────────────────────────────────
def _entry(data, options, version, minor):
    e = MagicMock()
    e.version, e.minor_version = version, minor
    e.data, e.options = dict(data), dict(options)
    return e


def _hass():
    hass = MagicMock()

    def _update(entry, **kw):
        for name in ("data", "options", "version", "minor_version"):
            if name in kw:
                setattr(entry, name, kw[name])
        return True

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update)
    return hass


OLD_FORMAT = {"enable_keba_notifications": False, "min_solar_power": 800.0,
              "battery_cycle_cost_per_kwh": 0.06, "initial_current": 10,
              "ev_chargers": [{"id": "c1", "initial_current": 14}]}


def _effective(entry):
    cfg = {**entry.data, **entry.options}
    return [old_reader(cfg) for old_reader, _new in READERS]


def _patched_reader(reader):
    return patch("custom_components.solar_energy_management.ha_energy_reader."
                 "read_energy_dashboard_config", reader)


def test_the_move_is_a_minor_step():
    # Home Assistant refuses an entry with a newer MAJOR version and loads
    # one with a newer minor (config_entries.ConfigEntry.async_migrate), so
    # a home that goes back to an older SEM keeps a working entry.
    assert (SolarEnergyManagementConfigFlow.VERSION,
            SolarEnergyManagementConfigFlow.MINOR_VERSION) == (18, 3)


@pytest.mark.asyncio
async def test_an_entry_at_18_2_with_old_names_moves_to_18_3():
    entry = _entry({}, OLD_FORMAT, 18, 2)
    before = _effective(entry)
    reader = AsyncMock()
    with _patched_reader(reader):
        assert await async_migrate_entry(_hass(), entry) is True
    reader.assert_not_called()          # its counters were filled at 18.2
    assert (entry.version, entry.minor_version) == (18, 3)
    assert entry.options["enable_charger_notifications"] is False
    assert entry.options["minimum_solar_power"] == 800.0
    assert entry.options["battery_cycle_cost"] == 0.03
    assert not set(OLD_NAMES) & set(entry.options)
    # the same values run, for this SEM and for an older one
    assert [new(entry.options) for _old, new in READERS] == before
    assert _effective(entry) == before
    # a retired value that nothing reads stays where it was saved
    assert entry.options["initial_current"] == 10
    assert entry.options["ev_chargers"] == [{"id": "c1", "initial_current": 14}]


@pytest.mark.asyncio
async def test_the_migration_changes_nothing_the_second_time():
    entry = _entry({"min_solar_power": 800.0}, OLD_FORMAT, 18, 2)
    hass = _hass()
    with _patched_reader(AsyncMock()):
        assert await async_migrate_entry(hass, entry) is True
        first = (dict(entry.data), dict(entry.options),
                 entry.version, entry.minor_version)
        calls = hass.config_entries.async_update_entry.call_count
        assert await async_migrate_entry(hass, entry) is True
    assert (dict(entry.data), dict(entry.options),
            entry.version, entry.minor_version) == first
    assert hass.config_entries.async_update_entry.call_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("minor", [3, 4])
async def test_an_entry_at_18_3_or_newer_loads_untouched(minor):
    saved = {"minimum_solar_power": 800.0, "enable_charger_notifications": False}
    entry = _entry(saved, {}, 18, minor)
    hass = _hass()
    reader = AsyncMock()
    with _patched_reader(reader):
        assert await async_migrate_entry(hass, entry) is True
    reader.assert_not_called()
    hass.config_entries.async_update_entry.assert_not_called()
    assert (entry.version, entry.minor_version, entry.data) == (18, minor, saved)


@pytest.mark.asyncio
async def test_an_entry_without_its_counters_gets_them_and_moves_on():
    entry = _entry({"min_solar_power": 800.0}, {}, 18, 1)
    reader = AsyncMock(return_value=None)
    with _patched_reader(reader):
        assert await async_migrate_entry(_hass(), entry) is True
    reader.assert_called_once()
    assert (entry.version, entry.minor_version) == (18, 3)
    assert entry.data == {"minimum_solar_power": 800.0}


@pytest.mark.asyncio
async def test_a_failed_counter_read_is_asked_again_next_start():
    entry = _entry({"min_solar_power": 800.0}, {}, 18, 1)
    hass = _hass()
    with _patched_reader(AsyncMock(side_effect=RuntimeError("not ready"))):
        assert await async_migrate_entry(hass, entry) is True
    # the names are moved, the number is not: 18.1 is below what the flow
    # declares, so Home Assistant calls again and the counters get a retry
    assert (entry.version, entry.minor_version) == (18, 1)
    assert entry.data == {"minimum_solar_power": 800.0}
    reader = AsyncMock(return_value=None)
    with _patched_reader(reader):
        assert await async_migrate_entry(hass, entry) is True
    reader.assert_called_once()
    assert (entry.version, entry.minor_version) == (18, 3)
    assert entry.data == {"minimum_solar_power": 800.0}


@pytest.mark.asyncio
async def test_a_failed_counter_read_with_nothing_to_move_writes_nothing():
    entry = _entry({"minimum_solar_power": 800.0}, {}, 18, 1)
    hass = _hass()
    with _patched_reader(AsyncMock(side_effect=RuntimeError("not ready"))):
        assert await async_migrate_entry(hass, entry) is True
    hass.config_entries.async_update_entry.assert_not_called()
    assert (entry.version, entry.minor_version) == (18, 1)


# ── a setting nothing reads ──────────────────────────────────────────────
def test_start_current_is_on_no_page_and_in_no_text():
    assert "initial_current" not in OPTIONS_FLOW_OWNED_KEYS
    flow_src = (ROOT / "config_flow.py").read_text(encoding="utf-8")
    names = [n.value for n in ast.walk(ast.parse(flow_src))
             if isinstance(n, ast.Constant) and n.value == "initial_current"]
    assert names == []
    for path in [ROOT / "strings.json", *sorted((ROOT / "translations").glob("*.json"))]:
        assert '"initial_current"' not in path.read_text(encoding="utf-8"), path.name
        json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_a_charger_saved_with_a_start_current_still_opens_and_saves():
    chargers = [{"id": "c1", "name": "Box", "initial_current": 14,
                 "ev_connected_sensor": "binary_sensor.x"}]
    entry = MagicMock()
    entry.data, entry.options = {}, {}
    flow = OptionsFlowHandler(entry)
    flow.hass = MagicMock()
    flow.hass.data = {}
    flow._data = {"ev_chargers": chargers, "initial_current": 10}
    flow._edit_charger_id = "c1"
    with patch.object(type(flow), "config_entry",
                      new_callable=lambda: property(lambda s: entry)):
        shown = await flow.async_step_ev_charger_edit()
        fields = {str(k) for k in shown["data_schema"].schema}
        assert "ev_min_current" in fields and "initial_current" not in fields
        await flow.async_step_ev_charger_edit(
            {"charger_name": "Box", "ev_min_current": 8})
    after = flow._data["ev_chargers"][0]
    assert after["ev_min_current"] == 8
    assert after["initial_current"] == 14       # kept, never read


# ── one default for the stop delay ───────────────────────────────────────
def test_the_stop_delay_has_one_default():
    from custom_components.solar_energy_management import number

    # whichever class holds the defaults table: found by the method, not by
    # a class name that may change
    owner = next(c for c in vars(number).values()
                 if isinstance(c, type) and "_get_default_value" in vars(c))
    shown = owner._get_default_value(None, "ev_disable_delay_seconds")
    assert shown == DEFAULT_EV_DISABLE_DELAY_SEC == charge_stability.DEFAULT_DISABLE_DELAY_S == 180
    shown = owner._get_default_value(None, "ev_enable_delay_seconds")
    assert shown == DEFAULT_EV_ENABLE_DELAY_SEC == charge_stability.DEFAULT_ENABLE_DELAY_S == 60


# ── the backfill night is a constant ─────────────────────────────────────
def test_the_backfill_night_is_not_a_setting():
    assert (night_backfill.NIGHT_START_HOUR, night_backfill.NIGHT_END_HOUR) == (21, 6)
    src = Path(night_backfill.__file__).read_text(encoding="utf-8")
    names = [n.value for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Constant)
             and n.value in ("night_start_hour", "night_end_hour")]
    assert names == []
