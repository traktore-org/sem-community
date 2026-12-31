"""#1499 — the first update after a start ran the battery steps on a home
without a battery.

``async_setup_entry`` ran the coordinator's first refresh long before it
formed the module verdict (``setup_presence``), and the rule that skips
battery control (``battery_cycle._run_battery_pipeline``, ABSENT) read "no
verdict" as UNKNOWN. So the first refresh built a battery control (a Huawei
one when ``huawei_solar`` is loaded) on a home whose answer is "no battery",
and the control stayed in the cache for the whole run.

Pinned here:

* on a real Home Assistant, a home without a battery builds no battery
  control at any point of its start, with a brand integration loaded, and
  its first refresh already reads ABSENT;
* the twin: a home with a battery still builds its control in the first
  refresh;
* a failed setup verdict still keeps every entity, and no cycle forms a
  verdict of its own after setup took one;
* ``presence_of`` reads the setup verdict, else the cycle's;
* the order: the cycle forms its verdict after its sensor read and before
  every reader; setup ends it before taking its own.
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence, all_unknown, presence_of,
)
from custom_components.solar_energy_management.tests import ha_plugin

_ROOT = Path(__file__).resolve().parents[1]
COORDINATOR_MODULE = "custom_components.solar_energy_management.coordinator.coordinator"
ADAPTERS_MODULE = "custom_components.solar_energy_management.coordinator.battery_adapters"

real_hass = pytest.mark.skipif(
    ha_plugin.SPEC is None,
    reason="no Home Assistant test plugin installed; CI runs these",
)

MINIMAL_DATA = {
    "grid_power_sensor": "sensor.test_grid_power",
    "solar_power_sensor": "sensor.test_solar_power",
    "min_solar_power": 1000,
    "peak_load": 6000,
    "update_interval": 30,
    "electricity_import_rate": 0.30,
    "electricity_export_rate": 0.08,
}


# ─────────────────────────────────────────────────────────────────
# 1. presence_of: the setup verdict, else the cycle's
# ─────────────────────────────────────────────────────────────────

ABSENT = {m: Presence.ABSENT for m in Module}
PRESENT = {m: Presence.PRESENT for m in Module}


class TestPresenceOf:
    def test_the_setup_verdict_wins(self):
        c = SimpleNamespace(setup_presence=PRESENT, boot_presence=ABSENT)
        assert presence_of(c) == PRESENT

    def test_before_setup_the_cycle_verdict_is_read(self):
        c = SimpleNamespace(setup_presence=None, boot_presence=ABSENT)
        assert presence_of(c)[Module.BATTERY] is Presence.ABSENT

    def test_neither_is_all_unknown(self):
        assert presence_of(SimpleNamespace(setup_presence=None,
                                           boot_presence=None)) == all_unknown()
        assert presence_of(MagicMock()) == all_unknown()

    def test_a_malformed_cycle_verdict_is_no_verdict(self):
        c = SimpleNamespace(setup_presence=None, boot_presence={"battery": "absent"})
        assert presence_of(c) == all_unknown()


# ─────────────────────────────────────────────────────────────────
# 2. _take_boot_presence: formed until setup took its own
# ─────────────────────────────────────────────────────────────────

def _stub(**kw):
    base = dict(config={}, _ed_raw_config=None, _ed_answered=True,
                _setup_verdict_taken=False, boot_presence=None)
    base.update(kw)
    return SimpleNamespace(**base)


class TestTakeBootPresence:
    def test_a_home_with_no_dashboard_reads_no_battery(self):
        stub = _stub()
        SEMCoordinator._take_boot_presence(stub)
        assert stub.boot_presence[Module.BATTERY] is Presence.ABSENT

    def test_a_wired_battery_reads_present(self):
        stub = _stub(config={"battery_soc_sensor": "sensor.soc"})
        SEMCoordinator._take_boot_presence(stub)
        assert stub.boot_presence[Module.BATTERY] is Presence.PRESENT

    def test_an_unread_dashboard_stays_unknown(self):
        stub = _stub(_ed_answered=False)
        SEMCoordinator._take_boot_presence(stub)
        assert stub.boot_presence[Module.BATTERY] is Presence.UNKNOWN

    def test_after_setup_took_its_verdict_nothing_is_formed(self):
        stub = _stub(_setup_verdict_taken=True)
        SEMCoordinator._take_boot_presence(stub)
        assert stub.boot_presence is None

    def test_a_failed_verdict_is_none(self):
        # a config that cannot be read: the verdict cannot be formed
        stub = _stub(config=MagicMock(get=MagicMock(side_effect=RuntimeError("x"))))
        stub.boot_presence = ABSENT     # an older one is not kept
        SEMCoordinator._take_boot_presence(stub)
        assert stub.boot_presence is None


# ─────────────────────────────────────────────────────────────────
# 3. The order, in the source
# ─────────────────────────────────────────────────────────────────

def _func(tree, name):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def _first_call_line(fn, attr):
    lines = [n.lineno for n in ast.walk(fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == attr]
    assert lines, f"no call to {attr}"
    return min(lines)


def test_the_cycle_forms_its_verdict_after_the_read_and_before_its_readers():
    tree = ast.parse((_ROOT / "coordinator" / "coordinator.py").read_text(encoding="utf-8"))
    update = _func(tree, "_async_update_data")
    take = _first_call_line(update, "_take_boot_presence")
    assert _first_call_line(update, "read_power") < take
    for reader in ("_energy_plan_tick", "_run_battery_pipeline",
                   "_build_charging_context"):
        assert take < _first_call_line(update, reader), reader


def _assign_lines(fn, attr, value_call=None):
    lines = []
    for n in ast.walk(fn):
        if not isinstance(n, ast.Assign):
            continue
        if not any(isinstance(t, ast.Attribute) and t.attr == attr for t in n.targets):
            continue
        if value_call is not None and not (
                isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute)
                and n.value.func.attr == value_call):
            continue
        lines.append(n.lineno)
    assert lines, f"no assignment to {attr}"
    return min(lines)


def test_setup_ends_the_cycle_verdict_before_taking_its_own():
    tree = ast.parse((_ROOT / "__init__.py").read_text(encoding="utf-8"))
    setup = _func(tree, "async_setup_entry")
    first_refresh = _first_call_line(setup, "async_config_entry_first_refresh")
    taken = _assign_lines(setup, "_setup_verdict_taken")
    dropped = _assign_lines(setup, "boot_presence")
    capture = _assign_lines(setup, "setup_presence", value_call="install_presence")
    assert first_refresh < taken < capture
    assert first_refresh < dropped < capture
    # no await between ending the cycle verdict and taking the setup one
    awaits = [n.lineno for n in ast.walk(setup) if isinstance(n, ast.Await)]
    assert not [ln for ln in awaits if min(taken, dropped) <= ln <= capture], awaits


# ─────────────────────────────────────────────────────────────────
# 4. Real Home Assistant: the start of a home without a battery
# ─────────────────────────────────────────────────────────────────

def _dashboard(monkeypatch, config=None, answered=True):
    monkeypatch.setattr(
        f"{COORDINATOR_MODULE}.read_energy_dashboard_config_outcome",
        AsyncMock(return_value=(config, answered)))


def _record_builds(monkeypatch):
    """Every battery control built, with what the cycle knew then."""
    from custom_components.solar_energy_management.coordinator import (
        battery_adapters,
    )
    real = battery_adapters.adapter_for
    builds = []

    def _recording(hass, config, *a, **kw):
        adapter = real(hass, config, *a, **kw)
        builds.append(type(adapter).__name__)
        return adapter

    monkeypatch.setattr(f"{ADAPTERS_MODULE}.adapter_for", _recording)
    return builds


def _record_pipeline(monkeypatch):
    """What each battery cycle read: (setup verdict taken?, battery answer)."""
    real = SEMCoordinator._run_battery_pipeline
    seen = []

    async def _recording(self, *a, **kw):
        seen.append((self.setup_presence is not None,
                     presence_of(self).get(Module.BATTERY)))
        return await real(self, *a, **kw)

    monkeypatch.setattr(SEMCoordinator, "_run_battery_pipeline", _recording)
    return seen


def _minimal_entry():
    from custom_components.solar_energy_management.const import DOMAIN
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry
    return MockConfigEntry(domain=DOMAIN, version=12, minor_version=1,
                           data=dict(MINIMAL_DATA), options={},
                           title="SEM without a battery (#1499)")


def _huawei_loaded(hass):
    from homeassistant.config_entries import ConfigEntryState
    from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry
    entry = MockConfigEntry(domain="huawei_solar", title="huawei_solar")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    return entry


async def _setup(hass, entry):
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


@real_hass
@pytest.mark.asyncio
async def test_a_home_without_a_battery_builds_no_battery_control_at_start(
        hass, enable_custom_integrations, monkeypatch):
    """The reported shape: a Huawei inverter, no battery. The first refresh
    built a HuaweiBatteryAdapter and kept it for the whole run."""
    _dashboard(monkeypatch)
    _huawei_loaded(hass)
    builds = _record_builds(monkeypatch)
    seen = _record_pipeline(monkeypatch)

    coordinator = await _setup(hass, _minimal_entry())

    assert coordinator.setup_presence[Module.BATTERY] is Presence.ABSENT
    assert builds == [], builds
    # the first refresh ran the battery cycle before setup took its verdict…
    assert seen and seen[0][0] is False, seen
    # …and it already read "no battery"
    assert seen[0][1] is Presence.ABSENT, seen
    assert not getattr(coordinator, "_battery_adapters", {}), \
        coordinator._battery_adapters

    # and later cycles stay that way
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert builds == [], builds
    assert coordinator.boot_presence is None


@real_hass
@pytest.mark.asyncio
async def test_a_home_with_a_battery_still_builds_its_control_in_the_first_refresh(
        hass, enable_custom_integrations, monkeypatch, sem_config_entry):
    _dashboard(monkeypatch)
    builds = _record_builds(monkeypatch)
    seen = _record_pipeline(monkeypatch)
    first_refresh_builds = []
    real_first = SEMCoordinator.async_config_entry_first_refresh

    async def _first(self):
        await real_first(self)
        first_refresh_builds.extend(builds)

    monkeypatch.setattr(SEMCoordinator, "async_config_entry_first_refresh", _first)

    coordinator = await _setup(hass, sem_config_entry)

    assert coordinator.setup_presence[Module.BATTERY] is Presence.PRESENT
    assert seen and seen[0] == (False, Presence.PRESENT), seen
    assert first_refresh_builds, "the first refresh must still build the battery control"
    assert coordinator._battery_adapters


@real_hass
@pytest.mark.asyncio
async def test_a_failed_setup_verdict_keeps_every_entity(
        hass, enable_custom_integrations, monkeypatch):
    """A cycle verdict must not stand in for a setup verdict that failed:
    the platforms then keep every entity, as before."""
    _dashboard(monkeypatch)
    real = SEMCoordinator.install_presence
    failed = []

    def _install_presence(self):
        # only the setup capture fails; every later call answers, so a cycle
        # that formed a verdict after setup would be seen below
        if getattr(self, "_setup_verdict_taken", False) and not failed:
            failed.append(True)
            raise RuntimeError("verdict failed")
        return real(self)

    monkeypatch.setattr(SEMCoordinator, "install_presence", _install_presence)
    entry = _minimal_entry()
    coordinator = await _setup(hass, entry)

    assert failed, "the setup capture must have run and failed"
    assert coordinator.setup_presence is None
    assert coordinator.boot_presence is None
    assert presence_of(coordinator) == all_unknown()
    from homeassistant.helpers import entity_registry as er
    from custom_components.solar_energy_management.const import DOMAIN
    assert er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, "sem_battery_soc") is not None
    # a later cycle forms no verdict of its own either
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.boot_presence is None
