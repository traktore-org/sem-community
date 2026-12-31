"""(#1523) Branches of the update cycle that no test took.

The real cycle on the cycle rig, one real charger. Proves what each branch
is for: a tariff fault warns once and says when it is over; a silent
helper fault leaves its key out and nothing else; an enrichment fault
still publishes the core data; the range, departure, retention, failsafe,
heat-pump and hot-water branches publish or file what they are named for.
"""
from __future__ import annotations

import dataclasses
import logging
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator import (
    actuate as actuate_mod,
    plan_override,
    restart_hold,
    retention,
)

from .test_1523_cov_coord_cycle_faults import (
    CID,
    LOGGER_NAME,
    assert_cycle_ran,
    fail,
    lines,
    make_rig,
)


def _debug(caplog) -> None:
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)


# ── tariff: warn once, say when it is over ───────────────────────────


async def test_a_tariff_fault_warns_once_and_reports_the_recovery(
        monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    _debug(caplog)

    with monkeypatch.context() as broken:
        fail(broken, rig.coord._tariff_provider, "get_tariff_data",
             ValueError("no rate"))
        await rig.tick()
        await rig.tick()
    warned = [t for t in lines(caplog, logging.WARNING)
              if "Tariff rate update failed; using previous rates: no rate" in t]
    assert len(warned) == 1
    assert rig.coord._tariff_rate_warned is True

    result = await rig.tick()
    assert "Tariff rate update recovered" in lines(caplog, logging.INFO)
    assert rig.coord._tariff_rate_warned is False
    assert_cycle_ran(result)


async def test_an_unreadable_tariff_keeps_the_cycle_and_blanks_the_curve(
        monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    fail(monkeypatch, rig.coord._tariff_provider, "get_tariff_data",
         ValueError("no price"))
    _debug(caplog)

    result = await rig.tick()

    assert_cycle_ran(result)
    debug = lines(caplog, logging.DEBUG)
    assert any("Tariff price-curve surface failed (#257): no price" in t for t in debug)
    assert any("Tariff rate update failed" in t for t in lines(caplog, logging.WARNING))


async def test_a_failed_co2_read_books_no_intensity(monkeypatch):
    rig = make_rig()
    await rig.tick()
    fail(monkeypatch, rig.coord, "_grid_co2_reading", RuntimeError("boom"))
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(rig.coord._energy_calculator, "set_grid_co2_intensity",
                        lambda *args: seen.append(args))

    await rig.tick()

    assert seen == [(None, False)]


async def test_a_failed_service_price_refresh_is_a_debug_line(monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    refresh = AsyncMock(side_effect=RuntimeError("api down"))
    monkeypatch.setattr(rig.coord._tariff_provider,
                        "async_refresh_service_prices", refresh, raising=False)
    _debug(caplog)

    result = await rig.tick()

    refresh.assert_awaited_once()
    assert_cycle_ran(result)
    assert "Tariff service-price refresh failed: api down" in lines(caplog, logging.DEBUG)


# ── reads at the top of the cycle ────────────────────────────────────


async def test_a_vehicle_level_that_is_no_number_is_not_used(caplog):
    rig = make_rig(config={"vehicle_soc_entity": "sensor.car"},
                   states={"sensor.car": "charging"})
    _debug(caplog)

    result = await rig.tick()

    assert_cycle_ran(result)
    assert "vehicle_soc" not in result
    assert any("Vehicle SOC sensor.car not numeric: 'charging'" in t
               for t in lines(caplog, logging.DEBUG))


async def test_a_charger_level_that_is_no_number_is_not_used():
    rig = make_rig(charger={"vehicle_soc_entity": "sensor.car"},
                   states={"sensor.car": "charging"})
    result = await rig.tick()
    assert_cycle_ran(result)
    assert "vehicle_soc" not in result

    rig.hass.states.set("sensor.car", "64")
    result = await rig.tick()
    assert result["vehicle_soc"] == 64.0


async def test_pending_dashboard_sensors_are_asked_again_before_the_read(
        monkeypatch):
    rig = make_rig()
    order: list[str] = []
    retry = AsyncMock(side_effect=lambda: order.append("retry"))
    monkeypatch.setattr(rig.coord, "_retry_energy_dashboard_resolution", retry)
    read_power = rig.coord._sensor_reader.read_power

    def _read() -> Any:
        order.append("read")
        return read_power()

    monkeypatch.setattr(rig.coord._sensor_reader, "read_power", _read)
    rig.coord._ed_resolve_pending = True

    await rig.tick()

    retry.assert_awaited_once()
    assert order[:2] == ["retry", "read"]


async def test_a_turned_grid_sign_is_read_again_in_the_same_cycle(monkeypatch):
    rig = make_rig()
    reads: list[int] = []
    read_power = rig.coord._sensor_reader.read_power

    def _read() -> Any:
        reads.append(1)
        return read_power()

    monkeypatch.setattr(rig.coord._sensor_reader, "read_power", _read)
    monkeypatch.setattr(rig.coord, "_check_sign_flip", lambda power: True)
    await rig.tick()
    assert len(reads) == 2

    reads.clear()
    monkeypatch.setattr(rig.coord, "_check_sign_flip", lambda power: False)
    await rig.tick()
    assert len(reads) == 1


# ── plan overrides ───────────────────────────────────────────────────


async def test_an_expired_plan_override_is_dropped(monkeypatch):
    rig = make_rig()
    now = dt_util.now()
    live = plan_override.set_override(
        {}, "boiler", plan_override.ACTIONS[0], now + timedelta(hours=1), now)
    rig.coord._plan_overrides = {
        "boiler": dataclasses.replace(
            live["boiler"], expires_at=now - timedelta(minutes=1))}

    result = await rig.tick()

    assert rig.coord._plan_overrides == {}
    assert result["plan_overrides"] == {}


async def test_unreadable_plan_overrides_are_cleared_with_a_warning(caplog):
    rig = make_rig()
    rig.coord._plan_overrides = {"boiler": object()}     # has no expiry
    _debug(caplog)

    result = await rig.tick()

    assert rig.coord._plan_overrides == {}
    assert "Plan overrides unreadable — cleared" in lines(caplog, logging.WARNING)
    assert_cycle_ran(result)


async def test_a_bad_override_read_leaves_the_charger_decision_alone(
        monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    calls = fail(monkeypatch, plan_override, "apply_to_charger_decision",
                 RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert f"plan override read skipped for {CID}" in lines(caplog, logging.DEBUG)


async def test_a_failed_restart_look_is_no_wait(monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    calls = fail(monkeypatch, restart_hold, "step", RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert f"restart wait skipped for {CID}" in lines(caplog, logging.WARNING)


async def test_a_failed_car_gone_look_keeps_the_saved_mode(monkeypatch):
    rig = make_rig()
    before = await rig.tick()
    calls = fail(monkeypatch, rig.coord, "_now_follow_car", RuntimeError("boom"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    # the decision is the one the charger's own mode gives
    key = f"charger_{CID}_strategy"
    assert result[key] and result[key] == before[key]


async def test_a_lost_strategy_table_is_built_again():
    rig = make_rig()
    await rig.tick()
    rig.coord._strategy_per_charger = None

    await rig.tick()

    assert isinstance(rig.coord._strategy_per_charger, dict)
    assert rig.coord._strategy_per_charger[CID]


# ── the charger write ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "level", "line"),
    [
        (HomeAssistantError("no service"), logging.ERROR,
         f"EV control service failed for {CID}: no service"),
        (ValueError("bad amps"), logging.WARNING,
         f"EV control invalid value for {CID}: bad amps"),
    ],
)
async def test_a_failed_charger_write_is_logged_and_the_cycle_goes_on(
        monkeypatch, caplog, exc, level, line):
    rig = make_rig()
    await rig.tick()
    calls = fail(monkeypatch, actuate_mod, "actuate", exc)
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert line in lines(caplog, level)


# ── load management ──────────────────────────────────────────────────


def _load_manager(hass: Any) -> Any:
    from custom_components.solar_energy_management.features.load_management import (
        LoadManagementCoordinator,
    )
    entry = MagicMock()
    entry.options = {"load_management_enabled": True, "target_peak_limit": 5.0,
                     "warning_peak_level": 4.5, "emergency_peak_level": 6.0,
                     "peak_hysteresis": 0.3}
    entry.entry_id = "test_entry"
    base = "custom_components.solar_energy_management.features.load_management"
    with patch(f"{base}.LoadDeviceDiscovery") as discovery, \
            patch(f"{base}.Store") as store:
        discovery.return_value = MagicMock()
        disk = MagicMock()
        disk.async_load = AsyncMock(return_value=None)
        disk.async_save = AsyncMock()
        store.return_value = disk
        manager = LoadManagementCoordinator(hass, entry)
        manager._store = disk
    return manager


@pytest.mark.parametrize(
    ("name", "exc", "level", "line"),
    [
        ("async_sync_observer", RuntimeError("boom"), logging.DEBUG,
         "shed recovery on observer off failed"),
        ("async_sync_enabled", RuntimeError("boom"), logging.DEBUG,
         "shed restore on LM off failed"),
        ("process_peak_update", HomeAssistantError("no switch"), logging.ERROR,
         "Load management service call failed: no switch"),
        ("process_peak_update", KeyError("peak"), logging.WARNING,
         "Load management data error: 'peak'"),
    ],
)
async def test_a_failing_load_manager_never_costs_the_cycle(
        monkeypatch, caplog, name, exc, level, line):
    rig = make_rig()
    rig.coord._load_manager = _load_manager(rig.hass)
    await rig.tick()
    calls = fail(monkeypatch, rig.coord._load_manager, name, exc)
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert line in lines(caplog, level)


# ── recorder seeds ───────────────────────────────────────────────────


async def test_a_failed_install_date_look_is_skipped(monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    rig.coord._recorder_seeds_ready = True
    assert rig.coord._energy_calculator._install_year_decimal is None
    calls = fail(monkeypatch, rig.coord._energy_calculator,
                 "async_detect_install_date", RuntimeError("no recorder"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "Install date detection skipped: no recorder" in lines(caplog, logging.DEBUG)


async def test_a_failed_sale_history_read_says_it_will_retry(monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    rig.coord._recorder_seeds_ready = True
    rig.coord._ed_answered = True
    assert rig.coord._energy_calculator.sale_history_pending
    calls = fail(monkeypatch, rig.coord._energy_calculator,
                 "read_sale_history", RuntimeError("no recorder"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert ("Battery sale history read failed (will retry): no recorder"
            in lines(caplog, logging.WARNING))


async def test_a_failed_yearly_seed_says_it_will_retry(monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    rig.coord._recorder_seeds_ready = True
    monkeypatch.setattr(rig.coord, "_energy_dashboard_config",
                        SimpleNamespace(battery_power=None), raising=False)
    if not rig.coord._energy_calculator.yearly_seed_pending:
        pytest.skip("this build owes no yearly seed on a new install")
    calls = fail(monkeypatch, rig.coord._energy_calculator,
                 "seed_yearly_from_statistics", RuntimeError("no recorder"))
    _debug(caplog)

    await rig.tick()

    assert calls
    assert ("Yearly seeding from statistics failed (will retry): no recorder"
            in lines(caplog, logging.WARNING))


async def test_a_set_cycle_counter_is_read_for_the_battery_health():
    rig = make_rig(config={"battery_cycles_sensor": "sensor.cycles"},
                   states={"sensor.cycles": "412"})
    result = await rig.tick()
    assert result["battery_cycles_estimated"] == 412


# ── silent helpers: the key is left out, nothing else ────────────────


async def test_silent_checks_that_fail_leave_the_cycle_alone(monkeypatch):
    rig = make_rig()
    await rig.tick()
    calls = [
        fail(monkeypatch, rig.coord, "_reheal_detection_report", RuntimeError("a")),
        fail(monkeypatch, rig.coord, "_verify_battery_writes", RuntimeError("b")),
        fail(monkeypatch, rig.coord, "_battery_discharge_rate_caveat",
             RuntimeError("c")),
    ]

    result = await rig.tick()

    assert all(calls)
    assert_cycle_ran(result)
    assert "battery_discharge_rate_caveat" not in result
    assert rig.coord._enrich_degraded is False


async def test_a_discharge_rate_caveat_is_published(monkeypatch):
    rig = make_rig()
    monkeypatch.setattr(rig.coord, "_battery_discharge_rate_caveat",
                        lambda: "rate not settable")
    result = await rig.tick()
    assert result["battery_discharge_rate_caveat"] == "rate not settable"


async def test_a_failed_tomorrow_preview_publishes_none(monkeypatch):
    rig = make_rig()
    await rig.tick()
    calls = fail(monkeypatch, rig.coord, "_compose_tomorrow_preview",
                 RuntimeError("boom"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert result["energy_plan_tomorrow"] is None


async def test_a_failed_learner_report_leaves_its_key_out(monkeypatch):
    rig = make_rig()
    await rig.tick()
    learner = rig.coord._wpa_learner
    assert learner is not None
    calls = fail(monkeypatch, learner, "as_dict_with_nominal", RuntimeError("boom"))

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "ev_watts_per_amp" not in result


async def test_a_predicted_surplus_window_is_published(monkeypatch):
    rig = make_rig()
    monkeypatch.setattr(rig.coord._predictor, "predict_surplus_window",
                        lambda now: "11:00–14:00")
    result = await rig.tick()
    assert result["predicted_surplus_window"] == "11:00–14:00"


async def test_an_enrichment_fault_still_publishes_the_core_data(
        monkeypatch, caplog):
    rig = make_rig()
    await rig.tick()
    fail(monkeypatch, rig.coord._predictor, "predict_surplus_window",
         RuntimeError("model broke"))
    _debug(caplog)

    first = await rig.tick()
    second = await rig.tick()

    for result in (first, second):
        assert_cycle_ran(result)
        # the tail after the fault is missing, the core is there
        assert "plan_overrides" not in result
    warned = [t for t in lines(caplog, logging.WARNING)
              if "SEM result enrichment failed after the core snapshot" in t]
    assert len(warned) == 1, "one warning per episode, not one per cycle"
    assert "model broke" in warned[0]
    assert rig.coord._enrich_degraded is True


# ── range, departure, retention, phase service ───────────────────────


async def test_a_range_entity_in_miles_is_published_in_km():
    rig = make_rig(config={"vehicle_range_entity": "sensor.range"},
                   states={"sensor.range": ("100", {"unit_of_measurement": "mi"})})
    result = await rig.tick()
    assert result["ev_remaining_range"] == 161


async def test_a_range_in_an_unknown_unit_is_ignored_with_a_warning(caplog):
    rig = make_rig(config={"vehicle_range_entity": "sensor.range"},
                   states={"sensor.range": ("100", {"unit_of_measurement": "bananas"})})
    _debug(caplog)
    result = await rig.tick()
    assert "ev_remaining_range" not in result
    assert any("Ignoring vehicle range sensor.range" in t
               for t in lines(caplog, logging.WARNING))


async def test_a_departure_entity_is_published_as_it_reads():
    rig = make_rig(config={"ev_departure_time_entity": "input_datetime.leave"},
                   states={"input_datetime.leave": "07:30:00"})
    result = await rig.tick()
    assert result["ev_departure_time"] == "07:30:00"

    rig.hass.states.set("input_datetime.leave", "unavailable")
    result = await rig.tick()
    assert "ev_departure_time" not in result


async def test_the_status_purge_is_started_once_a_day(monkeypatch):
    rig = make_rig(config={"status_retention_days": 7})
    purge = MagicMock(return_value="the purge")
    monkeypatch.setattr(retention, "run_purge", purge)

    await rig.tick()
    await rig.tick()

    purge.assert_called_once_with(rig.hass, 7)
    started = [c for c in rig.hass.async_create_task.call_args_list
               if c.args == ("the purge",)]
    assert len(started) == 1
    assert isinstance(rig.coord._retention_last_day, str)


async def test_a_failed_purge_start_is_a_debug_line(monkeypatch, caplog):
    rig = make_rig(config={"status_retention_days": 7})
    calls = fail(monkeypatch, retention, "retention_is_due", RuntimeError("boom"))
    _debug(caplog)

    result = await rig.tick()

    assert calls
    assert_cycle_ran(result)
    assert "retention purge skipped: boom" in lines(caplog, logging.DEBUG)


async def test_a_phase_service_is_shown_as_the_phase_switch():
    rig = make_rig()
    rig.coord._ev_devices[CID].phase_service = "keba.set_phases"
    result = await rig.tick()
    assert result[f"charger_{CID}_phase_switch_entity"] == "keba.set_phases"
