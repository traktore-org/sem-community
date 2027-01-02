"""(#1528) Sixteen settings no screen showed are gone.

Only the ``set_option`` action could change one. A home that had changed one
was told one release before, by a Repair with both values
(``tests/test_1528_settings_going_away.py``). Now:

* SEM runs on its own value for each, whatever a config still holds;
* the entry migration takes a stored one out and the log names it;
* the ``set_option`` action refuses one and stores nothing;
* the user doc lists each with the value SEM uses.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.solar_energy_management import (
    _drop_removed_options, async_migrate_entry,
)
from custom_components.solar_energy_management.analytics.simulation.battery_sim import (
    SimParams, _allowed_w,
)
from custom_components.solar_energy_management.config_flow import (
    SolarEnergyManagementConfigFlow,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator import (
    charge_stability, coordinator as coordinator_module,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    REMOVED_SETTINGS as ADAPTER_REMOVED,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    SNAPSHOT_MAX_AGE_S, DeyeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerConfig,
)
from custom_components.solar_energy_management.coordinator.ev_control import (
    EVControlMixin,
)
from custom_components.solar_energy_management.coordinator.types import PowerReadings
from custom_components.solar_energy_management.going_away import (
    REMOVED_SETTINGS, removed_settings,
)

from .test_1528_fewer_settings import _entry, _hass, _patched_reader
from .test_638_shadow_mode import (  # noqa: F401  (the fixture, by its name)
    _fake_self, _power, _scheduler, freeze_targets,
)
from .test_services_real import _seed_sem_input_sensors, _setup_sem
from .test_v14_integration import MockCoordinator, confirm_stall, make_stall_charger

_ROOT = Path(__file__).resolve().parents[1]
LM = "custom_components.solar_energy_management.features.load_management"

#: each removed setting with a value that is NOT SEM's own
CHANGED = {
    "battery_forecast_confidence": 0.5,
    "battery_planning_window_hours": 4,
    "battery_precharge_trigger_minute": 45,
    "battery_replan_on_ev_change": False,
    "battery_replan_soc_deviation": 20.0,
    "daily_home_consumption_estimate": 48.0,
    "deye_snapshot_max_age_s": 5,
    "ev_deep_deficit_grace_sec": 5,
    "ev_max_reenable_attempts": 1,
    "ev_min_block_minutes": 60,
    "ev_min_change_amps": 6,
    "ev_min_change_interval_sec": 600,
    "ev_ramp_rate_amps": 16,
    "ev_surplus_smooth_window": 1,
    "forecast_pessimism": 3.0,
    "peak_hysteresis": 0.9,
}


# ── the list ─────────────────────────────────────────────────────────────

def test_sixteen_settings_are_gone_and_none_is_named_twice():
    gone = removed_settings()
    assert len(gone) == 16 and len(set(gone)) == 16
    # a brand adapter's own comes from the adapters (#855)
    assert len(REMOVED_SETTINGS) == 15 and ADAPTER_REMOVED == ("deye_snapshot_max_age_s",)
    assert set(gone) == set(CHANGED)


def test_the_tools_read_none_of_them():
    """The score's stand-in for the load manager read a stored peak margin
    the live one no longer reads (#1614 met #1528)."""
    files = sorted((_ROOT / "tools").rglob("*.py"))
    assert files
    for path in files:
        text = path.read_text()
        for key in removed_settings():
            assert f'"{key}"' not in text and f"'{key}'" not in text, (
                path.name, key)


def test_the_user_doc_lists_each_one_with_the_value_sem_uses():
    page = (_ROOT / "docs" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
    section = page.split("**Removed in 2.5.**")[1].split("**Removed in 2.4.**")[0]
    assert "16 settings that no screen showed" in section
    rows = [line for line in section.splitlines() if line.startswith("| `")]
    assert sorted(line.split("`")[1] for line in rows) == sorted(removed_settings())
    assert all(line.split("|")[2].strip() for line in rows)
    assert "**Going in 2.5.**" not in page


# ── SEM runs on its own value, whatever a config still holds ─────────────

def test_the_night_plan_reads_none_of_its_five():
    assert SchedulerConfig.from_config(dict(CHANGED)) == SchedulerConfig.from_config({})
    own = SchedulerConfig.from_config(dict(CHANGED))
    assert (own.forecast_confidence, own.planning_window_hours, own.trigger_minute,
            own.replan_soc_deviation_pct, own.replan_on_ev_change) == (
        0.8, 9, 0, 5.0, True)


def test_the_wallbox_is_paced_by_sems_own_five():
    """The five that pace a charge current: smoothing, smallest step, shortest
    time between two steps, largest step, and the grace on a deep shortfall."""
    host = SimpleNamespace(config=dict(CHANGED))
    paced = coordinator_module.SEMCoordinator._charge_stability_kwargs(host)
    assert paced == coordinator_module.SEMCoordinator._charge_stability_kwargs(
        SimpleNamespace(config={}))
    assert (paced["smooth_window"], paced["min_change_amps"],
            paced["min_change_interval_s"], paced["ramp_amps"],
            paced["deep_deficit_grace_s"]) == (5, 2, 30, 2, 45)
    assert paced["smooth_window"] == charge_stability.DEFAULT_SMOOTH_WINDOW


def test_the_two_delays_a_screen_shows_are_still_read():
    host = SimpleNamespace(config={"ev_enable_delay_seconds": 90,
                                   "ev_disable_delay_seconds": 240})
    paced = coordinator_module.SEMCoordinator._charge_stability_kwargs(host)
    assert (paced["enable_delay_s"], paced["disable_delay_s"]) == (90, 240)


def test_a_car_that_takes_no_power_is_started_again_three_times():
    coord = MockCoordinator(dict(CHANGED))          # the config says once
    coord._ev_device = make_stall_charger()
    power = PowerReadings(ev_power=0.0, ev_connected=True)
    assert [confirm_stall(coord, power) for _ in range(5)] == [
        True, True, True, False, False]


def test_the_home_guess_is_eighteen_kwh_a_day():
    host = SimpleNamespace(config=dict(CHANGED), _consumption_predictor=None)
    assert EVControlMixin._expected_night_home_w(host, None) == pytest.approx(750.0)


def test_the_charge_block_is_fifteen_minutes():
    from custom_components.solar_energy_management.consts.core import EV_MIN_BLOCK_S
    from custom_components.solar_energy_management.coordinator.thin_sun import ThinSun
    assert EV_MIN_BLOCK_S == 900
    assert ThinSun.__dataclass_fields__["min_block_s"].default == 900.0


def test_the_peak_margin_is_fixed_for_the_load_manager_and_the_forecast():
    entry = MagicMock()
    entry.options = {"load_management_enabled": True, "target_peak_limit": 5.0,
                     **CHANGED}
    entry.data = {}
    entry.entry_id = "e"
    from custom_components.solar_energy_management.features.load_management import (
        LoadManagementCoordinator,
    )
    with patch(f"{LM}.LoadDeviceDiscovery"), patch(f"{LM}.Store"):
        lm = LoadManagementCoordinator(MagicMock(), entry)
    assert lm._hysteresis == 0.2

    sim = SimParams.from_config({"target_peak_limit": 5.0,
                                 "load_management_enabled": True, **CHANGED})
    assert _allowed_w(sim) == pytest.approx(4800.0)


def test_the_brand_adapter_keeps_its_saved_copy_five_minutes():
    adapter = DeyeBatteryAdapter(MagicMock(), {"battery_platform": "deye", **CHANGED})
    assert adapter._snapshot_max_age_s == SNAPSHOT_MAX_AGE_S == 300.0


# ── the entry migration ──────────────────────────────────────────────────

def test_a_stored_one_is_taken_out_with_the_value_the_home_ran_on():
    data = {"peak_hysteresis": 0.5, "ev_ramp_rate_amps": 4, "daily_ev_target": 10}
    options = {"peak_hysteresis": 0.9, "target_peak_limit": 6.0}
    new_data, new_options, dropped = _drop_removed_options(data, options)
    assert new_data == {"daily_ev_target": 10}
    assert new_options == {"target_peak_limit": 6.0}
    # the options decided over the install choice
    assert dropped == [("ev_ramp_rate_amps", 4), ("peak_hysteresis", 0.9)]
    assert data["peak_hysteresis"] == 0.5 and options["peak_hysteresis"] == 0.9


def test_the_step_is_a_minor_one():
    assert (SolarEnergyManagementConfigFlow.VERSION,
            SolarEnergyManagementConfigFlow.MINOR_VERSION) == (18, 4)


@pytest.mark.asyncio
async def test_an_entry_at_18_3_loses_every_removed_setting(caplog):
    kept = {"target_peak_limit": 6.0, "ev_enable_delay_seconds": 90}
    entry = _entry({"daily_ev_target": 10, "peak_hysteresis": 0.5},
                   {**kept, **CHANGED}, 18, 3)
    reader = AsyncMock()
    with _patched_reader(reader), caplog.at_level(logging.WARNING):
        assert await async_migrate_entry(_hass(), entry) is True
    reader.assert_not_called()
    assert (entry.version, entry.minor_version) == (18, 4)
    assert entry.data == {"daily_ev_target": 10}
    assert entry.options == kept
    said = [r.getMessage() for r in caplog.records if "#1528" in r.getMessage()]
    assert len(said) == 16
    assert ("#1528: the setting peak_hysteresis is gone. This home had 0.9; "
            "SEM now uses its own value") in said


@pytest.mark.asyncio
async def test_an_entry_with_none_of_them_only_takes_the_step(caplog):
    saved = {"target_peak_limit": 6.0}
    entry = _entry(saved, {}, 18, 3)
    with _patched_reader(AsyncMock()), caplog.at_level(logging.WARNING):
        assert await async_migrate_entry(_hass(), entry) is True
    assert (entry.version, entry.minor_version, entry.data) == (18, 4, saved)
    assert not [r for r in caplog.records if "#1528" in r.getMessage()]


@pytest.mark.asyncio
async def test_the_step_changes_nothing_the_second_time():
    entry = _entry({}, dict(CHANGED), 18, 2)
    hass = _hass()
    with _patched_reader(AsyncMock()):
        assert await async_migrate_entry(hass, entry) is True
        first = (dict(entry.data), dict(entry.options),
                 entry.version, entry.minor_version)
        calls = hass.config_entries.async_update_entry.call_count
        assert await async_migrate_entry(hass, entry) is True
    assert first == ({}, {}, 18, 4)
    assert (dict(entry.data), dict(entry.options),
            entry.version, entry.minor_version) == first
    assert hass.config_entries.async_update_entry.call_count == calls


@pytest.mark.asyncio
async def test_an_entry_whose_counters_cannot_be_read_still_loses_them():
    """It keeps its number, so Home Assistant asks again next start."""
    entry = _entry({"peak_hysteresis": 0.5}, {}, 18, 1)
    hass = _hass()
    with _patched_reader(AsyncMock(side_effect=RuntimeError("not ready"))):
        assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version, entry.data) == (18, 1, {})
    with _patched_reader(AsyncMock(return_value=None)):
        assert await async_migrate_entry(hass, entry) is True
    assert (entry.version, entry.minor_version, entry.data) == (18, 4, {})


# ── the action ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_set_option_refuses_a_removed_setting_and_stores_nothing(
        sem_real_hass, sem_config_entry):
    _seed_sem_input_sensors(sem_real_hass)
    await _setup_sem(sem_real_hass, sem_config_entry)
    before = (dict(sem_config_entry.data), dict(sem_config_entry.options))

    with pytest.raises(ServiceValidationError) as refused:
        await sem_real_hass.services.async_call(
            DOMAIN, "set_option",
            {"options": {"peak_hysteresis": 0.5, "ev_ramp_rate_amps": 4,
                         "daily_ev_target": 12}},
            blocking=True)
    await sem_real_hass.async_block_till_done()

    assert refused.value.translation_key == "set_option_setting_gone"
    assert refused.value.translation_placeholders == {
        "keys": "ev_ramp_rate_amps, peak_hysteresis"}
    # nothing of the call was stored, the setting beside them neither
    assert (dict(sem_config_entry.data), dict(sem_config_entry.options)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("key", sorted(CHANGED))
async def test_set_option_refuses_each_one(sem_real_hass, sem_config_entry, key):
    _seed_sem_input_sensors(sem_real_hass)
    await _setup_sem(sem_real_hass, sem_config_entry)
    with pytest.raises(ServiceValidationError) as refused:
        await sem_real_hass.services.async_call(
            DOMAIN, "set_option", {"options": {key: CHANGED[key]}}, blocking=True)
    assert refused.value.translation_placeholders == {"keys": key}
    assert key not in {**sem_config_entry.data, **sem_config_entry.options}


def test_every_language_says_the_setting_is_gone():
    files = {"strings": _ROOT / "strings.json"}
    files.update({p.stem: p for p in (_ROOT / "translations").glob("*.json")})
    assert len(files) == 17
    texts = {name: json.loads(path.read_text(encoding="utf-8"))["exceptions"][
        "set_option_setting_gone"]["message"] for name, path in files.items()}
    assert all("{keys}" in text for text in texts.values())
    assert texts["strings"] == texts["en"]
    others = [text for name, text in texts.items() if name not in ("strings", "en")]
    assert len(set(others)) == len(others) and texts["en"] not in others


# ── review round 1: reads no other test would see come back ──────────────

def test_a_chargers_own_row_does_not_set_the_restart_margin():
    """The peak pause read ``peak_hysteresis`` from the charger's config. A
    stopped car with room for its minimum plus 0.2 kW is offered a start,
    whatever a row still holds."""
    from types import SimpleNamespace as NS

    from custom_components.solar_energy_management.coordinator.charger_types import (
        ChargerDecision, ChargerIntent,
    )
    from custom_components.solar_energy_management.coordinator.decide import (
        clamp_to_peak_slot,
    )
    min_w = 6 * 3 * 230.0
    view = NS(
        fleet=NS(peak_slot_allowed_w=500.0 + min_w + 400.0, grid_import_w=500.0,
                 peak_committed_w=0.0),
        power=NS(power_w=0.0),
        config={"ev_min_current": 6, "ev_phases": 3, "ev_voltage": 230,
                "ev_max_current": 16, **CHANGED,
                "ev_chargers": [{"id": "wb", **CHANGED}]},
        wpa_table=None)
    ask = ChargerDecision(
        charger_id="wb", mode="always_max", intent=ChargerIntent.CHARGE_AT_AMPS,
        commanded_amps=16, budget_w=16 * 690.0, reason="always_max 16A")
    out = clamp_to_peak_slot(ask, view)
    assert out.intent is ChargerIntent.CHARGE_AT_AMPS, out.reason
    assert out.peak_paused is False


def test_the_plan_gives_the_car_fifteen_minute_blocks(freeze_targets):
    from custom_components.solar_energy_management.coordinator import (
        energy_planner as planner,
    )
    fake = _fake_self()
    fake.config.update(CHANGED)                       # the config says an hour
    fake.config["ev_chargers"] = [
        {**row, "ev_min_block_minutes": 60} for row in fake.config["ev_chargers"]]
    seen = {}
    real_pack = planner.pack_night

    def spy(demands, ledger, **kw):
        seen["demands"] = list(demands)
        return real_pack(demands, ledger, **kw)

    with patch.object(planner, "pack_night", side_effect=spy):
        coordinator_module.SEMCoordinator._shadow_energy_plan(
            fake, _scheduler(), energy=MagicMock(), power=_power())
    car = [d for d in seen.get("demands", []) if d.id.startswith("ev:")]
    assert car, "the fake world must produce a need for the car"
    assert (car[0].min_run_s, car[0].min_gap_s) == (900, 900)


@pytest.mark.asyncio
async def test_the_overnight_budget_takes_no_margin_from_the_config(monkeypatch):
    from custom_components.solar_energy_management.coordinator import (
        spendable_budget as budget_module,
    )
    from .test_1523_cov_coord_cycle_faults import assert_cycle_ran, make_rig
    rig = make_rig()
    rig.coord.config.update(CHANGED)                  # forecast_pessimism 3.0
    real = budget_module.spendable_budget
    margins = []

    def _budget(**kwargs):
        margins.append(kwargs.get("pessimism"))
        return real(**kwargs)

    monkeypatch.setattr(budget_module, "spendable_budget", _budget)
    assert_cycle_ran(await rig.tick())
    assert margins and CHANGED["forecast_pessimism"] not in margins
    assert margins[0] is None                         # SEM works it out


def test_a_chargers_own_row_is_cleaned_too():
    rows = [{"id": "keba", "ev_max_current": 16, "peak_hysteresis": 0.9},
            {"id": "sim", "ev_max_current": 32}, "not a row"]
    data = {"ev_chargers": [{"id": "keba", "peak_hysteresis": 0.4,
                             "ev_min_block_minutes": 30}]}
    new_data, new_options, dropped = _drop_removed_options(data, {"ev_chargers": rows})
    assert new_options["ev_chargers"] == [
        {"id": "keba", "ev_max_current": 16}, {"id": "sim", "ev_max_current": 32},
        "not a row"]
    assert new_data["ev_chargers"] == [{"id": "keba"}]
    # the options' row decided, as for the house's own
    assert dropped == [("keba: peak_hysteresis", 0.9),
                       ("keba: ev_min_block_minutes", 30)]
    assert rows[0]["peak_hysteresis"] == 0.9          # the caller's list is whole


def test_two_rows_without_an_id_are_each_named():
    rows = [{"peak_hysteresis": 0.4}, {"id": "", "peak_hysteresis": 0.6}]
    _data, new_options, dropped = _drop_removed_options({}, {"ev_chargers": rows})
    assert new_options["ev_chargers"] == [{}, {"id": ""}]
    assert dropped == [("charger 1: peak_hysteresis", 0.4),
                       ("charger 2: peak_hysteresis", 0.6)]


def test_charger_rows_without_one_are_left_as_they_are():
    rows = [{"id": "keba", "ev_max_current": 16}]
    new_data, new_options, dropped = _drop_removed_options(
        {"ev_chargers": rows}, {"daily_ev_target": 10})
    assert (new_data, new_options, dropped) == (
        {"ev_chargers": rows}, {"daily_ev_target": 10}, [])


@pytest.mark.asyncio
async def test_set_option_refuses_one_inside_a_chargers_row(
        sem_real_hass, sem_config_entry):
    _seed_sem_input_sensors(sem_real_hass)
    await _setup_sem(sem_real_hass, sem_config_entry)
    before = (dict(sem_config_entry.data), dict(sem_config_entry.options))
    with pytest.raises(ServiceValidationError) as refused:
        await sem_real_hass.services.async_call(
            DOMAIN, "set_option",
            {"options": {"ev_chargers": [
                {"id": "ev_charger", "ev_target_soc": 85, "peak_hysteresis": 0.9}]}},
            blocking=True)
    assert refused.value.translation_placeholders == {"keys": "peak_hysteresis"}
    assert (dict(sem_config_entry.data), dict(sem_config_entry.options)) == before
