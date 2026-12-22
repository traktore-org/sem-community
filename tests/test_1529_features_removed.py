"""(#1529) What SEM removed is gone everywhere, and an older home is fine.

SEM removed features that were off by default and that no decision needs,
and actions nothing called. For each of them this file checks:

* no option key, no entity, no action and no text of it is left: not in the
  code, the cards, ``services.yaml``, ``strings.json`` or a translation;
* a home that still holds its saved settings starts cleanly, loses the
  feature's entities from the entity registry, and gets "not found" when
  an automation still calls a removed action.

Each table below grows by one block per removed feature.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceNotFound
from homeassistant.helpers import entity_registry as er

from custom_components.solar_energy_management import going_away
from custom_components.solar_energy_management.const import DOMAIN

from .test_services_real import _seed_sem_input_sensors

_ROOT = Path(__file__).resolve().parents[1]

#: settings a home may still hold, with a value that had the feature on
OLD_OPTIONS = {
    # grid events from an aggregator (VPP dispatch)
    "vpp_enabled": True, "vpp_observer_mode": False, "vpp_reserve_soc": 30,
    "vpp_event_active_entity": "binary_sensor.grid_event",
    "vpp_direction_entity": "sensor.grid_event_direction",
    "vpp_event_end_entity": "sensor.grid_event_end",
    "vpp_pre_event_entity": "binary_sensor.grid_pre_event",
    # the curtailment probe
    "curtailment_probe_enabled": True,
    # the hints select
    "hints": "all",
}
#: (platform, key) of each entity a removed feature had
OLD_ENTITIES = (
    ("sensor", "vpp_event"),
    ("select", "hints"),
)
#: removed actions
OLD_ACTIONS = (
    "schedule_appliance", "cancel_appliance_schedule",
    "sync_priorities_from_dashboard", "backfill_forecast_ledger",
)
#: files that are gone
OLD_FILES = (
    "coordinator/vpp_dispatch.py", "docs/GRID_VPP.md",
    "tests/test_580_vpp_dispatch.py",
    "tests/test_743_curtailment_probe.py",
    "coordinator/hints.py", "tests/test_1019_hint_engine.py",
    "devices/appliance_scheduler.py", "tests/test_653_appliance_lifecycle.py",
)
#: no text key of the dashboard, and no name in the code, may match
OLD_NAMES = re.compile(
    r"vpp|charger_grid_event"
    r"|curtailment_probe|CurtailmentProbe|ProbeInputs|_curtailment_(last|day)"
    r"|parse_export_limited"
    r"|hint_msg_|sem_hints|HintEngine|HintFacts|notify_hint|_hints_state"
    r"|next_(misc|row)_hints|config_help_hints"
    r"|appliance_schedul|ApplianceSchedul|unknown_appliance_schedule"
    r"|ScheduleDevice|is_deadline_approaching|must_start_by|LOAD_DEADLINE"
    r"|estimated_energy_kwh|why_(reason|short)_deadline", re.IGNORECASE)
#: comments that tell an old story may keep a name; code may not
_STORY = re.compile(r"^\s*(#|//|\*|/\*)")

_SKIP = {"tests", "graphify-out", "node_modules", "docs", "scripts", "tools",
         "dist", ".git"}


def _read(path: str) -> str:
    return (_ROOT / path).read_text(encoding="utf-8")


def _sources() -> dict:
    """Every Python file SEM runs and every card source."""
    out = {}
    for pattern in ("*.py", "*.js", "*.yaml"):
        for path in sorted(_ROOT.rglob(pattern)):
            parts = path.relative_to(_ROOT).parts
            if _SKIP.intersection(parts) or parts[-1].startswith("sem-localize"):
                continue
            out["/".join(parts)] = path.read_text(encoding="utf-8", errors="replace")
    return out


def _tables() -> dict:
    """``strings.json`` and the 16 translations."""
    files = [_ROOT / "strings.json", *sorted((_ROOT / "translations").glob("*.json"))]
    assert len(files) == 17
    return {p.name: json.loads(p.read_text(encoding="utf-8")) for p in files}


def _keys(node) -> set:
    out = set()
    if isinstance(node, dict):
        for key, value in node.items():
            out.add(key)
            out |= _keys(value)
    return out


# ── nothing is left ──────────────────────────────────────────────────────

def test_the_files_are_gone():
    for path in OLD_FILES:
        assert not (_ROOT / path).exists(), path


def test_no_code_and_no_card_names_an_old_setting_entity_or_action():
    sources = _sources()
    assert len(sources) > 150 and "coordinator/coordinator.py" in sources
    assert "dashboard/card/src/util/next-settings.js" in sources
    names = [*OLD_OPTIONS, *(key for _platform, key in OLD_ENTITIES), *OLD_ACTIONS]
    for name in names:
        quoted = re.compile("[\"'`]" + re.escape(name) + "[\"'`]")
        found = [path for path, text in sources.items() if quoted.search(text)]
        assert not found, f"{name} is still named in {found}"


def test_no_line_of_code_carries_an_old_name():
    """A comment may tell the story; a line that runs may not."""
    found = []
    for path, text in _sources().items():
        for number, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0] if path.endswith(".py") else line
            if OLD_NAMES.search(code) and not _STORY.match(line):
                found.append(f"{path}:{number}")
    assert not found, found


def test_the_built_cards_hold_no_old_setting():
    bundle = _read("dashboard/card/dist/sem-cards.js")
    assert "load_management_enabled" in bundle          # a setting that stays
    for name in OLD_OPTIONS:
        assert name not in bundle, name


def test_no_entity_text_icon_or_option_text_is_left():
    icons = _read("icons.json")
    for name, table in _tables().items():
        for platform, key in OLD_ENTITIES:
            assert key not in table.get("entity", {}).get(platform, {}), (name, key)
        keys = _keys(table.get("options", {})) | _keys(table.get("config", {}))
        for option in OLD_OPTIONS:
            assert option not in keys, (name, option)
        for action in OLD_ACTIONS:
            assert action not in table.get("services", {}), (name, action)
    for _platform, key in OLD_ENTITIES:
        assert f'"{key}"' not in icons, key
    for action in OLD_ACTIONS:
        assert f'"{action}"' not in icons, action


def test_no_action_is_described_or_registered():
    described = yaml.safe_load(_read("services.yaml"))
    setup = _read("__init__.py")
    assert "set_option" in described and '"set_option"' in setup
    for action in OLD_ACTIONS:
        assert action not in described, action
        assert f'"{action}"' not in setup, action


def test_no_dashboard_text_is_left_in_any_language():
    tables = json.loads(_read("dashboard/translations.json"))
    assert len(tables) == 16
    for language, table in tables.items():
        left = [key for key in table if OLD_NAMES.search(key)]
        assert not left, (language, left)
        for name in (*OLD_OPTIONS, *OLD_ACTIONS):
            assert name not in table, (language, name)


def test_the_going_away_table_lists_none_of_them():
    """They are gone, not going."""
    listed = {item.key for item in going_away.GOING_AWAY}
    gone = {*OLD_OPTIONS, *OLD_ACTIONS, *(key for _p, key in OLD_ENTITIES)}
    assert not listed & gone, listed & gone


def test_the_shared_grant_helpers_of_the_probe_stay():
    """The closed-meter grant (#1080) uses them; only the probe went."""
    from custom_components.solar_energy_management.coordinator import curtailment
    assert callable(curtailment.absorb_grant_w)
    assert callable(curtailment.solar_mode_floor)
    assert not hasattr(curtailment, "CurtailmentProbe")
    coordinator = _read("coordinator/coordinator.py")
    assert "curtailment_grant_w=self._absorb_grant_w(power)," in coordinator


def test_what_the_removed_actions_shared_with_others_stays():
    """The battery-night backfill reads statistics through the same module,
    and the actions are registered once (#1523)."""
    from custom_components.solar_energy_management.coordinator import (
        ledger_backfill, night_backfill,
    )
    assert callable(ledger_backfill.read_statistics)
    assert callable(ledger_backfill.clamp_lookback_days)
    assert not hasattr(ledger_backfill, "run_backfill")
    assert callable(night_backfill.run_backfill)
    setup = _read("__init__.py")
    # (#1523) once, in async_setup: no "already registered" check is left
    # (tests/test_1523_action_setup.py holds the rest)
    import ast
    once = next(n for n in ast.parse(setup).body
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_setup")
    assert [n.func.id for n in ast.walk(once)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)] == [
        "_async_register_services", "_async_register_phase_services"]
    described = yaml.safe_load(_read("services.yaml"))
    assert "backfill_battery_nights" in described


def test_the_arbitrage_advice_stays_because_the_sale_reads_it():
    """(#1529) ``coordinator/arbitrage.py`` was NOT removed: the plan stamps
    its blocks, and the battery's sale opens only inside one of them."""
    assembly = _read("coordinator/energy_plan_assembly.py")
    assert "from .arbitrage import arbitrage_advice" in assembly
    assert '"discharge_blocks": _iso(_adv.discharge_blocks),' in assembly
    gate = _read("coordinator/energy_plan_actuation.py")
    assert 'arb.get("discharge_blocks")' in gate.split("def arbitrage_sell_gate(")[1]
    assert "arbitrage_sell_gate(" in _read("coordinator/battery_cycle.py")
    scheduler = _read("coordinator/battery_charge_scheduler.py")
    for key in ("battery_arbitrage_min_export_price", "battery_arbitrage_reserve_soc",
                "battery_arbitrage_max_export_w", "battery_grid_arbitrage_enabled"):
        assert f'"{key}"' in scheduler, key


# ── the device kind only the appliance scheduler made ────────────────────

def test_the_schedule_device_is_gone_and_no_kind_names_it():
    from custom_components.solar_energy_management import devices
    from custom_components.solar_energy_management.coordinator import reason_codes
    from custom_components.solar_energy_management.devices import base
    assert not hasattr(base, "ScheduleDevice") and not hasattr(devices, "ScheduleDevice")
    assert "ScheduleDevice" not in devices.__all__
    assert {kind.value for kind in base.DeviceType} == {
        "switch", "current_control", "setpoint", "climate"}
    assert "scheduled" not in {state.value for state in base.DeviceState}
    assert not hasattr(reason_codes, "LOAD_DEADLINE")
    assert "deadline" not in {
        value for name, value in vars(reason_codes).items()
        if name.startswith("LOAD_") and isinstance(value, str)}


def test_nothing_can_create_a_schedule_device():
    """The action takes two kinds; every other path builds from a spec or
    from the control entity, and neither knows a third kind."""
    setup = _read("__init__.py")
    assert re.search(
        r'vol\.Optional\("device_type", default="switch"\): vol\.In\(\s*'
        r'\["switch", "climate"\]\s*\)', setup)
    kinds = yaml.safe_load(_read("services.yaml"))["register_surplus_device"][
        "fields"]["device_type"]["selector"]["select"]["options"]
    assert kinds == ["switch", "climate"]
    registry = _read("features/device_registry.py")
    assert registry.count("surplus_device_from_spec(self.hass, device_id, ") == 2
    assert "device_class_for_control(entity)(" in registry
    assert "data.device_type = 'climate'" in _read(
        "dashboard/card/src/util/next-devices.js")
    for path, text in _sources().items():
        assert "device_type = 'schedule'" not in text, path
        assert '"device_type": "schedule"' not in text, path


@pytest.mark.parametrize("entity, kind", [
    ("switch.dishwasher", "SwitchDevice"),
    ("input_boolean.washer", "SwitchDevice"),
    ("number.heater_power", "PowerSetpointDevice"),
])
def test_an_old_stored_spec_of_that_kind_loads_as_a_plain_device(entity, kind):
    """As any kind the factory does not know always has: by its control
    entity. No error, and no deadline."""
    from unittest.mock import MagicMock

    from custom_components.solar_energy_management.devices.base import (
        surplus_device_from_spec,
    )
    spec = {"device_id": "dw", "name": "Dishwasher", "entity_id": entity,
            "rated_power": 1800, "priority": 7, "control_mode": "surplus",
            "device_type": "schedule", "deadline": "2026-03-19T18:00:00",
            "estimated_runtime_minutes": 120, "estimated_energy_kwh": 1.5}
    device = surplus_device_from_spec(MagicMock(), "dw", spec)
    assert type(device).__name__ == kind
    assert device.device_id == "dw" and device.entity_id == entity
    assert device.priority == 7
    assert not hasattr(device, "deadline")
    assert not hasattr(device, "is_deadline_approaching")
    plain = surplus_device_from_spec(MagicMock(), "dw", {**spec, "device_type": "switch"})
    assert type(plain) is type(device)


# ── an older home ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_home_that_had_them_on_starts_cleanly(sem_real_hass, sem_config_entry):
    """Its saved settings are ignored, its entities leave the registry and a
    removed action is "not found"."""
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, **OLD_OPTIONS})
    registry = er.async_get(hass)
    ghosts = []
    for number, (platform, key) in enumerate(OLD_ENTITIES):
        # both forms SEM has used for a unique id (entity_sweep.key_of)
        head = "sem_" if number % 2 else f"{entry.entry_id}_"
        ghosts.append(registry.async_get_or_create(
            platform, DOMAIN, f"{head}{key}", config_entry=entry,
            suggested_object_id=f"sem_{key}").entity_id)
    assert len(ghosts) == len(OLD_ENTITIES)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    for name, value in OLD_OPTIONS.items():
        assert entry.options[name] == value          # kept as saved, read by nobody
    for entity_id in ghosts:
        assert registry.async_get(entity_id) is None, entity_id
        assert hass.states.get(entity_id) is None, entity_id
    # an entity that stays is still there
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_charging_state") \
        or registry.async_get_entity_id("sensor", DOMAIN, "sem_charging_state")

    assert hass.services.has_service(DOMAIN, "set_option")
    for action in OLD_ACTIONS:
        assert not hass.services.has_service(DOMAIN, action), action
        with pytest.raises(ServiceNotFound):
            await hass.services.async_call(DOMAIN, action, {}, blocking=True)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
