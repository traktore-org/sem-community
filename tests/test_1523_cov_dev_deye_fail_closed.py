"""#1523 — the Deye adapter refuses to act on anything it cannot be sure of.

Proves, case by case, that a missing, unreadable or ill-shaped entity makes
forced charging unavailable with the reason that names the defect, that a
snapshot from another scope, time or shape is rejected, and that a snapshot
store that fails is reported and never raises into the cycle.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.solar_energy_management.coordinator import repair_issues
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    DeyeBatteryAdapter,
    deye as deye_mod,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    DeyeControlSnapshot,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ExportIntent,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.deye_schedule import (
    DeyeScheduleError,
)

SWITCH = "switch.grid_charge"
CURRENT = "number.grid_charge_current"
VOLTAGE = "sensor.battery_voltage"
WORK = "select.work_mode"
SYSTEM = "select.system_work_mode"
TIMES = ("01:00:00", "05:00:00", "09:00:00", "13:00:00", "17:00:00", "21:00:00")


class _Store:
    def __init__(self):
        self.data = None
        self.unsafe = False

    async def async_save(self, data):
        self.data = data

    async def async_load(self):
        return self.data

    async def async_clear(self):
        self.data = None

    async def async_set_unsafe(self, value):
        self.unsafe = bool(value)


class _Hass:
    def __init__(self, values):
        self.values = values
        self.states = SimpleNamespace(get=values.get)
        self.data = {}
        self.config_entries = SimpleNamespace(async_entries=lambda _domain: [])
        self.services = SimpleNamespace(async_call=AsyncMock())


def _state(value, *, age_s=1, **attributes):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age_s)
    return SimpleNamespace(state=str(value), attributes=attributes,
                           last_updated=stamp, last_changed=stamp)


def _setup():
    config = {
        "battery_charge_platform": "deye",
        "deye_grid_charge_switch": SWITCH,
        "deye_charge_current_entity": CURRENT,
        "deye_battery_voltage_entity": VOLTAGE,
        "deye_battery_voltage_max_age_s": 60,
        "deye_max_charge_current_a": 25,
        "deye_bms_max_charge_current_a": 20,
        "deye_max_discharge_power": 5000,
        "deye_program_control": True,
        "deye_program_groups": [],
    }
    states = {
        SWITCH: _state("off"),
        CURRENT: _state(0, unit_of_measurement="A", min=0, max=32),
        VOLTAGE: _state(53.35),
    }
    for index in range(1, 7):
        group = {"time": f"time.program_{index}",
                 "soc": f"number.program_{index}_soc",
                 "charge": f"select.program_{index}_charging"}
        config["deye_program_groups"].append(group)
        states[group["time"]] = _state(TIMES[index - 1])
        states[group["soc"]] = _state(21, unit_of_measurement="%", min=0, max=100)
        states[group["charge"]] = _state(
            "Disabled", options=["Disabled", "Grid", "Generator", "Both"])
    return config, states


def _work_mode(config, states):
    config.update(deye_work_mode_control=True, deye_work_mode_entity=WORK,
                  deye_work_mode_load_first_option="Load First",
                  deye_work_mode_battery_first_option="Battery First",
                  deye_force_charge_work_mode="battery_first")
    states[WORK] = _state("Load First", options=["Load First", "Battery First"])


def _system_mode(config, states):
    config.update(deye_system_work_mode_control=True,
                  deye_system_work_mode_entity=SYSTEM,
                  deye_system_work_mode_selling_option="Selling First",
                  deye_system_work_mode_zero_load_option="Zero Export To Load",
                  deye_system_work_mode_zero_ct_option="Zero Export To CT")
    states[SYSTEM] = _state("Zero Export To Load", options=[
        "Selling First", "Zero Export To Load", "Zero Export To CT"])


def _reason(mutate, *, work_mode=False, system_mode=False):
    config, states = _setup()
    if work_mode:
        _work_mode(config, states)
    if system_mode:
        _system_mode(config, states)
    mutate(config, states)
    capability = DeyeBatteryAdapter(_Hass(states), config).capability()
    assert capability.available is False
    assert capability.max_charge_current_a == 0.0
    return capability.reason


def _set(entity, **change):
    """A mutation: replace fields of one entity's state."""
    def mutate(_config, states):
        old = states[entity]
        attrs = dict(old.attributes)
        attrs.update(change.pop("attrs", {}))
        for gone in change.pop("drop", ()):
            attrs.pop(gone, None)
        states[entity] = SimpleNamespace(
            state=change.get("state", old.state), attributes=attrs,
            last_updated=change.get("stamp", old.last_updated),
            last_changed=change.get("stamp", old.last_changed))
    return mutate


def _drop(entity):
    return lambda _config, states: states.pop(entity)


def _move(key, new_entity, source):
    """A mutation: point a config key (or a slot) at another entity id."""
    def mutate(config, states):
        states[new_entity] = states[source]
        config[key] = new_entity
    return mutate


def _slot(index, field, new_entity):
    def mutate(config, states):
        group = config["deye_program_groups"][index - 1]
        states[new_entity] = states[group[field]]
        group[field] = new_entity
    return mutate


SOC3, CHARGE3, TIME3 = "number.program_3_soc", "select.program_3_charging", "time.program_3"

CASES = [
    (_drop(SWITCH), "grid-charge switch entity missing/not configured"),
    (_set(SWITCH, state="maybe"), "grid-charge switch state must be on or off"),
    (_drop(CURRENT), "charge-current entity missing/not configured"),
    (_move("deye_charge_current_entity", "sensor.amps", CURRENT),
     "charge-current entity must be number/input_number domain, got 'sensor.amps'"),
    (_set(CURRENT, drop=("min",)), "charge-current entity missing numeric min/max"),
    (_set(CURRENT, attrs={"max": float("inf")}),
     "charge-current entity min/max must be finite"),
    (_set(CURRENT, state="99"), "charge-current state must be finite and within range"),
    (_set(CURRENT, attrs={"max": 0}), "effective max charge current must be finite and > 0"),
    (_drop(VOLTAGE), "battery-voltage entity missing/not configured"),
    (_set(VOLTAGE, stamp=None), "battery-voltage state has no usable timestamp (stale)"),
    (_set(VOLTAGE, stamp="yesterday"),
     "battery-voltage state has no usable timestamp (stale)"),
    (_drop(SOC3), f"program slot 3 SOC entity missing ({SOC3!r})"),
    (_set(SOC3, state="unavailable"), "program slot 3 SOC state unavailable"),
    (_slot(3, "soc", "sensor.program_3_soc"),
     "program slot 3 SOC must be number/input_number"),
    (_set(SOC3, attrs={"unit_of_measurement": "V"}), "program slot 3 SOC must have unit %"),
    (_set(SOC3, drop=("max",)), "program slot 3 SOC missing numeric min/max"),
    (_set(SOC3, state="140"), "program slot 3 SOC state must be finite and within 0-100"),
    (_drop(CHARGE3), f"program slot 3 charging select missing ({CHARGE3!r})"),
    (_slot(3, "charge", "switch.program_3_charging"),
     "program slot 3 charging select must be select/input_select"),
    (_set(CHARGE3, state="Solar"),
     "program slot 3 charging select state is not an offered option"),
    (_set(TIME3, state="unknown"), "program slot 3 time state unavailable"),
    (_set(TIME3, state="noon"), "program slot 3 time state is invalid"),
]


@pytest.mark.parametrize("mutate, reason", CASES, ids=[c[1][:48] for c in CASES])
def test_a_defect_makes_forced_charging_unavailable_and_names_itself(mutate, reason):
    assert _reason(mutate) == reason


def test_a_slot_that_is_incomplete_or_no_mapping_is_named_by_its_number():
    def half(config, _states):
        config["deye_program_groups"][1]["soc"] = ""
    assert _reason(half) == "program slot 2 incomplete (time/soc/charge)"

    def junk(config, _states):
        config["deye_program_groups"][4] = "time.program_5"
    assert _reason(junk) == "program slot 5 incomplete (time/soc/charge)"


def test_a_state_machine_that_raises_reads_as_a_missing_entity():
    config, states = _setup()
    hass = _Hass(states)

    def boom(_entity_id):
        raise RuntimeError("stopping")
    hass.states = SimpleNamespace(get=boom)
    adapter = DeyeBatteryAdapter(hass, config)
    assert adapter.capability().reason == "grid-charge switch entity missing/not configured"
    assert adapter._get_state("") is None


def test_numbered_slot_keys_and_short_times_are_accepted():
    config, states = _setup()
    for index, group in enumerate(config.pop("deye_program_groups"), start=1):
        for field, entity in group.items():
            config[f"deye_program_{index}_{field}"] = entity
    states["time.program_1"] = _state("01:00")           # hours and minutes only
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    capability = adapter.capability()
    assert (capability.available, capability.reason) == (True, "ok")
    assert adapter._program_time_values() == TIMES


def test_program_times_are_not_guessed():
    config, states = _setup()
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    states["time.program_4"] = _state("unavailable")
    with pytest.raises(DeyeScheduleError, match="boundary state is unavailable"):
        adapter._program_time_values()
    config["deye_program_groups"].pop()
    with pytest.raises(DeyeScheduleError, match="requires six complete slots"):
        adapter._program_time_values()


# ── Work Mode and System Work Mode ─────────────────────────────────────────


def _cfg(**change):
    return lambda config, _states: config.update(change)


WORK_CASES = [
    (_set(WORK, state="unavailable"), "Deye Work Mode state is unavailable"),
    (_cfg(deye_work_mode_battery_first_option="Load First"),
     "Deye Work Mode mappings must be explicit and distinct"),
    (_cfg(deye_work_mode_battery_first_option="Charge First"),
     "Deye Work Mode mappings are not offered select options"),
    (_set(WORK, state="Eco"), "Deye Work Mode state is not an offered option"),
    (_cfg(deye_force_charge_work_mode="fastest"),
     "Deye force-charge Work Mode must be load_first or battery_first"),
]


@pytest.mark.parametrize("mutate, reason", WORK_CASES, ids=[c[1][:48] for c in WORK_CASES])
def test_an_ambiguous_work_mode_setup_is_refused(mutate, reason):
    assert _reason(mutate, work_mode=True) == reason


SYSTEM_CASES = [
    (_move("deye_system_work_mode_entity", "sensor.system_work_mode", SYSTEM),
     "Deye System Work Mode entity must be select.*"),
    (_set(SYSTEM, state="unknown"), "Deye System Work Mode state is unavailable"),
    (_set(SYSTEM, state="Island"), "Deye System Work Mode state is not an offered option"),
]


@pytest.mark.parametrize("mutate, reason", SYSTEM_CASES, ids=[c[1][:48] for c in SYSTEM_CASES])
def test_an_ambiguous_system_work_mode_raises_its_repair(mutate, reason, monkeypatch):
    raised = []
    monkeypatch.setattr(
        repair_issues, "raise_deye_system_work_mode_invalid",
        lambda hass, entity, *, reason: raised.append((entity, reason)))
    assert _reason(mutate, system_mode=True) == reason
    assert len(raised) == 1 and raised[0][1] == reason


def test_a_valid_system_work_mode_clears_its_repair(monkeypatch):
    cleared = []
    monkeypatch.setattr(repair_issues, "clear_deye_system_work_mode_invalid",
                        lambda hass, entity: cleared.append(entity))
    config, states = _setup()
    _system_mode(config, states)
    assert DeyeBatteryAdapter(_Hass(states), config).capability().available is True
    assert cleared == [SYSTEM]


async def test_stopping_a_sale_needs_control_and_a_live_adapter():
    config, states = _setup()
    hass = _Hass(states)
    assert await DeyeBatteryAdapter(hass, config).command_stop_force_discharge() is False

    _system_mode(config, states)
    config.update(deye_observer_mode=True, deye_actuation_enabled=True)
    assert await DeyeBatteryAdapter(hass, config).command_stop_force_discharge() is False
    hass.services.async_call.assert_not_awaited()


async def test_the_export_cut_needs_a_configured_select():
    config, states = _setup()
    config.update(deye_system_work_mode_control=True)       # control on, no entity
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    with pytest.raises(NotImplementedError, match="no Deye system work mode select"):
        await adapter.command_limit_export(0.0)
    with pytest.raises(NotImplementedError, match="no Deye system work mode select"):
        await adapter.command_release_export()


# ── snapshots ──────────────────────────────────────────────────────────────


def _active(store=None, *, work_mode=False):
    config, states = _setup()
    if work_mode:
        _work_mode(config, states)
    config.update(
        config_entry_id="entry-1", battery_id="battery-1",
        deye_snapshot_store=store if store is not None else _Store(),
        deye_observer_mode=False, deye_actuation_enabled=True,
        deye_readback_attempts=1,
        deye_now_provider=lambda: datetime.now(timezone.utc))
    return DeyeBatteryAdapter(_Hass(states), config), config, states


SCOPE_CASES = [
    (lambda s, a, c: replace(s, schema_version=1), "snapshot schema mismatch"),
    (lambda s, a, c: replace(s, program_times=s.program_times[:5]),
     "snapshot structure is invalid"),
    (lambda s, a, c: replace(s, charge_current_a=99.0),
     "snapshot charge current is outside entity range"),
    (lambda s, a, c: replace(s, program_socs=(21.0,) * 5 + (140.0,)),
     "snapshot program SOC is invalid"),
    (lambda s, a, c: replace(s, program_charging=("Solar",) * 6),
     "snapshot program charging source is invalid"),
    (lambda s, a, c: replace(s, work_mode="Load First"),
     "snapshot unexpectedly contains Work Mode"),
    (lambda s, a, c: replace(s, config_entry_id="entry-2"),
     "snapshot config-entry scope mismatch"),
    (lambda s, a, c: replace(s, entity_mapping=s.entity_mapping[:-1]),
     "snapshot entity mapping mismatch"),
    (lambda s, a, c: replace(s, created_at=s.created_at + 3600),
     "snapshot timestamp is in the future"),
    (lambda s, a, c: replace(s, created_at=s.created_at - 86400), "snapshot is stale"),
    (lambda s, a, c: (setattr(a, "_session_first_write_at", s.created_at - 10), s)[1],
     "snapshot was not created before first write"),
    (lambda s, a, c: (setattr(a, "_config_entry_id", ""), s)[1],
     "config entry and battery scope are required"),
    (lambda s, a, c: (setattr(a, "_snapshot_max_age_s", None), s)[1],
     "snapshot max age must be finite and > 0"),
    (lambda s, a, c: (c["deye_program_groups"].pop(), s)[1],
     "snapshot requires six complete program slots"),
]


@pytest.mark.parametrize("spoil, reason", SCOPE_CASES, ids=[c[1][:48] for c in SCOPE_CASES])
async def test_a_snapshot_from_elsewhere_is_rejected(spoil, reason):
    adapter, config, _states = _active()
    snapshot = await adapter._take_snapshot("session")
    assert snapshot is not None, adapter._last_error
    assert adapter._snapshot_scope_valid(snapshot, require_fresh=True)[0] is True
    spoiled = spoil(snapshot, adapter, config)
    assert adapter._snapshot_scope_valid(spoiled, require_fresh=True) == (False, reason)


async def test_a_snapshot_must_carry_the_work_mode_sem_controls():
    adapter, _config, _states = _active(work_mode=True)
    snapshot = await adapter._take_snapshot("session")
    assert snapshot is not None and snapshot.work_mode == "Load First"
    assert adapter._snapshot_scope_valid(
        replace(snapshot, work_mode=""), require_fresh=True) == (
            False, "snapshot Work Mode is invalid")


async def test_no_snapshot_is_taken_from_an_unsafe_setup():
    adapter, _config, states = _active()
    states.pop(VOLTAGE)
    assert await adapter._take_snapshot("session") is None
    assert adapter._last_error == "battery-voltage entity missing/not configured"

    adapter, config, _states = _active()
    config_off = dict(config, deye_program_control=False)
    plain = DeyeBatteryAdapter(adapter._hass, config_off)
    assert await plain._take_snapshot("session") is None
    assert plain._last_error == "snapshot requires six complete Deye program slots"

    adapter, _config, _states = _active()
    adapter._battery_id = ""
    assert await adapter._take_snapshot("session") is None
    assert adapter._last_error == "config entry and battery scope are required"


async def test_a_snapshot_that_reads_back_different_is_not_trusted():
    class Lossy(_Store):
        async def async_load(self):
            return dict(self.data, session_id="someone-else")
    store = Lossy()
    adapter, _config, _states = _active(store)
    assert await adapter._take_snapshot("session") is None
    assert adapter._last_error == "snapshot persistence read-back mismatch"
    assert adapter._snapshot is None


def test_a_stored_snapshot_with_a_wrong_field_type_is_refused():
    good = {"grid_charge_enabled": True, "work_mode": 3}
    with pytest.raises(ValueError, match="work_mode must be a string"):
        DeyeControlSnapshot.from_dict(good)


# ── the snapshot store may be missing or broken ────────────────────────────


async def test_a_missing_or_partial_store_is_an_error_not_a_guess(caplog):
    config, states = _setup()
    adapter = DeyeBatteryAdapter(_Hass(states), config)        # no store at all
    with pytest.raises(RuntimeError, match="snapshot store is not configured"):
        await adapter._store_call("async_load")
    await adapter._store_unsafe(True)                          # nothing to write to
    assert await adapter._clear_snapshot() is False
    assert adapter._last_error == (
        "snapshot clear failed: Deye snapshot store is not configured")

    adapter._snapshot_store = SimpleNamespace()                # lacks every method
    with pytest.raises(RuntimeError, match="snapshot store lacks async_save"):
        await adapter._store_call("async_save", {})
    await adapter._store_unsafe(True)

    async def broken(_value):
        raise OSError("disk full")
    adapter._snapshot_store = SimpleNamespace(async_set_unsafe=broken)
    with caplog.at_level(logging.ERROR, logger=deye_mod.__name__):
        await adapter._store_unsafe(True)
    assert "Deye: failed to persist unsafe latch" in caplog.text


def test_a_switch_value_is_on_off_or_nothing():
    assert DeyeBatteryAdapter._normalise_switch(True) is True
    assert DeyeBatteryAdapter._normalise_switch("ON") is True
    assert DeyeBatteryAdapter._normalise_switch("off") is False
    assert DeyeBatteryAdapter._normalise_switch("maybe") is None
    assert DeyeBatteryAdapter._parse_number("n/a") is None


# ── the export cut's dry run, and a sale on an ambiguous setup ─────────────


def test_the_dry_run_says_why_nothing_would_be_written():
    config, states = _setup()
    config.update(deye_system_work_mode_control=True)       # control on, no entity
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    assert adapter.export_dry_run(ExportIntent.LIMIT, 0.0) == {
        "service": None, "data": None,
        "why": "no Deye system work mode select configured"}

    config, states = _setup()
    _system_mode(config, states)
    states.pop(SYSTEM)                                      # gone since setup
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    assert adapter.export_dry_run(ExportIntent.RELEASE, 0.0) == {
        "service": None, "data": None,
        "why": f"{SYSTEM} is unreadable — nothing to restore to"}


async def test_a_sale_is_refused_on_an_ambiguous_system_work_mode():
    config, states = _setup()
    _system_mode(config, states)
    config.update(deye_observer_mode=False, deye_actuation_enabled=True)
    states[SYSTEM] = _state("Island", options=[
        "Selling First", "Zero Export To Load", "Zero Export To CT"])
    hass = _Hass(states)
    adapter = DeyeBatteryAdapter(hass, config)
    assert await adapter.command_force_discharge(3000.0) is False
    assert adapter._last_error == "Deye System Work Mode state is not an offered option"
    hass.services.async_call.assert_not_awaited()


# ── which gate is shut ─────────────────────────────────────────────────────


def _shut(**attrs):
    def spoil(adapter, _states):
        for name, value in attrs.items():
            setattr(adapter, name, value)
    return spoil


GATE_CASES = [
    (_shut(_unsafe_latched=True), "an unsafe latch is set — clear it first"),
    (_shut(_program_control=False),
     "program control is off (deye_program_control) — SEM may not write the charge programs"),
    (lambda adapter, states: states.pop(VOLTAGE),
     "battery-voltage entity missing/not configured"),
    (_shut(_snapshot_supported=False),
     "this battery cannot snapshot its programs, so SEM cannot restore them"),
    (_shut(_readback_supported=False),
     "this battery cannot read its programs back, so a write cannot be verified"),
    (_shut(_restore_supported=False),
     "this battery cannot restore its programs, so SEM will not change them"),
    (_shut(_config_entry_id=""), "the Deye config entry is not known to SEM"),
    (_shut(_battery_id=""), "this battery has no id"),
    (_shut(_readback_attempts=0),
     "readback attempts are set to 0 — a write could never be verified"),
    (_shut(_readback_delay_s=float("nan")),
     "the readback delay is not a usable number (nan)"),
]


@pytest.mark.parametrize("spoil, why", GATE_CASES, ids=[c[1][:40] for c in GATE_CASES])
def test_a_shut_gate_is_named_and_blocks_the_forced_charge(spoil, why):
    adapter, _config, states = _active()
    adapter._unsafe_latched = False
    assert adapter.force_charge_blocked_why() == ""
    assert adapter.supports_forced_charge is True
    spoil(adapter, states)
    assert adapter.force_charge_blocked_why() == why
    assert adapter.supports_forced_charge is False


def test_readback_settings_that_are_no_numbers_shut_the_gate():
    config, states = _setup()
    config.update(config_entry_id="entry-1", battery_id="battery-1",
                  deye_snapshot_store=_Store(), deye_observer_mode=False,
                  deye_actuation_enabled=True, deye_readback_attempts="many")
    adapter = DeyeBatteryAdapter(_Hass(states), config)
    assert adapter.force_charge_blocked_why() == (
        "readback attempts are set to 0 — a write could never be verified")
    assert adapter.supports_forced_charge is False


# ── the unsafe latch at start-up ───────────────────────────────────────────


async def test_a_store_without_a_latch_blocks_control(caplog):
    store = _Store()                                   # has no async_load_latch
    adapter, _config, _states = _active(store)
    assert await adapter.async_recover_pending() is False
    assert adapter._last_error == "Deye unsafe latch store is unavailable"
    assert store.unsafe is True
    assert adapter.supports_forced_charge is False


async def test_a_latch_that_cannot_be_read_blocks_control():
    class Broken(_Store):
        async def async_load_latch(self):
            raise OSError("disk gone")
    store = Broken()
    adapter, _config, _states = _active(store)
    assert await adapter.async_recover_pending() is False
    assert adapter._last_error == "Deye unsafe latch load failed: disk gone"
    assert store.unsafe is True


async def test_a_latch_that_is_no_boolean_blocks_control():
    class Odd(_Store):
        def async_load_latch(self):
            return "false"
    store = Odd()
    adapter, _config, _states = _active(store)
    assert await adapter.async_recover_pending() is False
    assert adapter._last_error == "Deye unsafe latch payload is invalid"
    assert store.unsafe is True
    assert adapter.force_charge_blocked_why() == "an unsafe latch is set — clear it first"


async def test_a_sibling_adoption_that_raises_does_not_stop_the_recovery(caplog):
    class Moved(_Store):
        def async_adopt_sibling_snapshot(self, _mapping):
            raise RuntimeError("no sibling")

        async def async_load_latch(self):
            return True
    adapter, _config, _states = _active(Moved())
    with caplog.at_level(logging.DEBUG, logger=deye_mod.__name__):
        assert await adapter.async_recover_pending() is False
    assert "Deye: sibling snapshot not adopted" in caplog.text
    assert adapter._last_error == "Deye unsafe latch is set"
