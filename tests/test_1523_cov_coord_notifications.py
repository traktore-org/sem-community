"""(#1523) The notices of coordinator/notifications.py that no test sent.

Proves: each one-shot notice (grid import, daily summary, low forecast,
estimate resume, deadline) fires its event and its push once and re-arms
when its condition clears; a display service with no known name belongs to
no charger; the phase-guard location skips unreadable currents; the action
button reaches the companion app.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock


from custom_components.solar_energy_management.const import DOMAIN, ChargingState
from custom_components.solar_energy_management.coordinator.notifications import (
    NotificationManager,
    _display_token,
    display_owner,
)

EVENT = f"{DOMAIN}_notification"


def _hass() -> MagicMock:
    hass = MagicMock()
    hass.config.language = "en"
    hass.config.currency = "CHF"
    hass.services.async_call = AsyncMock()
    hass.services.has_service = MagicMock(return_value=True)
    hass.bus.async_fire = MagicMock()
    hass.data = {}
    return hass


def _manager(**config: Any) -> NotificationManager:
    manager = NotificationManager(
        _hass(),
        {
            "enable_mobile_notifications": True,
            "mobile_notification_service": "notify.mobile_app_phone",
            **config,
        },
    )
    manager._send_mobile_notification = AsyncMock()  # type: ignore[method-assign]
    return manager


def _events(manager: NotificationManager) -> list[dict[str, Any]]:
    return [
        call.args[1] for call in manager.hass.bus.async_fire.call_args_list
        if call.args[0] == EVENT
    ]


def _pushed(manager: NotificationManager) -> list[str]:
    return [c.args[0] for c in manager._send_mobile_notification.await_args_list]


# ── whose display ────────────────────────────────────────────────────


def test_an_unknown_service_name_is_no_charger_display():
    assert _display_token("mobile_app_phone") is None
    assert _display_token("") is None


def test_two_chargers_and_an_unnamed_display_have_no_owner():
    identities = {"a": frozenset({"keba"}), "b": frozenset({"easee"})}
    assert display_owner("kitchen_tablet", identities) is None
    # the named one still finds its charger
    assert display_owner("keba_display", identities) == "a"


def test_unreadable_charger_list_falls_back_to_the_first_display():
    manager = _manager()

    def _broken():
        raise RuntimeError("no chargers yet")

    manager.charger_identities = _broken
    assert manager._display_for(["keba_display", "easee"], "a") == "keba_display"


def test_auto_detect_returns_the_first_display_in_pattern_order():
    manager = _manager()
    manager.hass.services.async_services = MagicMock(
        return_value={"notify": {"easee_garage": object(), "keba_display": object()}})
    assert manager._auto_detect_charger_notify_service() == "keba_display"


def test_auto_detect_is_empty_when_the_service_list_cannot_be_read():
    manager = _manager()
    manager.hass.services.async_services = MagicMock(side_effect=RuntimeError("boom"))
    assert manager._detect_charger_notify_services() == []
    assert manager._auto_detect_charger_notify_service() == ""


# ── the fleet slot of the flap filter ────────────────────────────────


def test_pending_state_reads_and_clears_the_fleet_slot():
    manager = _manager()
    assert manager._pending_state is None
    manager._pending_state = ChargingState.SOLAR_IDLE
    assert manager._pending_state == ChargingState.SOLAR_IDLE
    assert manager._pending_state_per_charger == {"_fleet": ChargingState.SOLAR_IDLE}
    manager._pending_state = None
    assert manager._pending_state_per_charger == {}


def test_min_pv_state_shows_the_current_on_the_charger():
    manager = _manager()
    messages = manager._get_notification_messages(
        ChargingState.SOLAR_MIN_PV, {"calculated_current": 6})
    assert messages == {"charger": "Min+PV: 6A"}


# ── the push itself ──────────────────────────────────────────────────


async def test_action_buttons_reach_the_companion_app():
    manager = NotificationManager(
        _hass(),
        {
            "enable_mobile_notifications": True,
            "mobile_notification_service": "notify.mobile_app_phone",
        },
    )
    manager.hass.services.has_service = MagicMock(
        side_effect=lambda domain, name: domain == "notify")
    actions = [{"action": "URI", "title": "Open", "uri": "/sem"}]

    await manager._send_mobile_notification("hello", actions=actions)

    domain, service, payload = manager.hass.services.async_call.await_args.args
    assert (domain, service) == ("notify", "mobile_app_phone")
    assert payload["message"] == "hello"
    assert payload["data"]["actions"] == actions


# ── phase guard ──────────────────────────────────────────────────────


async def test_phase_guard_ignores_a_snapshot_that_is_no_dict():
    manager = _manager(phase_guard_notifications_enabled=True)
    await manager.notify_phase_guard_transition("not a snapshot")
    assert _events(manager) == []
    assert manager._last_phase_guard_alert_state is None


def test_location_of_an_unreadable_current_names_the_sensor():
    snapshot = {"grid": {"l2": {"current_a": "n/a"}}}
    assert NotificationManager._phase_guard_alert_location(
        snapshot, "grid:l2:over_limit") == "grid L2 sensor"


def test_hottest_phase_skips_what_it_cannot_read():
    snapshot = {
        "grid": "unavailable",                      # no dict of phases
        "inverter": {
            "l1": {"current_a": None},              # no reading
            "l2": {"current_a": "bad"},             # not a number
            "l3": {"current_a": float("inf")},      # not finite
        },
    }
    assert NotificationManager._hottest_phase_guard_lane(snapshot) == ("", "", None)
    assert NotificationManager._phase_guard_alert_location(
        snapshot, "unsafe phase reading") == "sensor data"

    snapshot["inverter"]["l1"] = {"current_a": "12.5"}
    assert NotificationManager._hottest_phase_guard_lane(snapshot) == (
        "inverter", "l1", 12.5)


# ── one-shot alerts ──────────────────────────────────────────────────


async def test_battery_full_fires_once_and_rearms_below_95():
    manager = _manager()
    await manager.notify_battery_full(100)
    await manager.notify_battery_full(100)
    assert [e["event"] for e in _events(manager)] == ["battery_full"]
    assert manager._send_mobile_notification.await_count == 1

    await manager.notify_battery_full(80)
    assert "battery_full" not in manager._notified_flags
    await manager.notify_battery_full(99)
    assert manager._send_mobile_notification.await_count == 2


async def test_high_grid_import_fires_once_and_rearms_below_70_percent():
    manager = _manager()
    await manager.notify_high_grid_import(5200.0, 91.0)
    await manager.notify_high_grid_import(5300.0, 93.0)

    events = _events(manager)
    assert events == [{
        "category": "alerts", "event": "high_grid_import",
        "power_w": 5200.0, "peak_pct": 91.0,
    }]
    assert manager._send_mobile_notification.await_count == 1
    kwargs = manager._send_mobile_notification.await_args.kwargs
    assert kwargs["group"] == "sem_alerts"
    assert kwargs["actions"][0]["action"] == "URI"

    await manager.notify_high_grid_import(1000.0, 40.0)
    assert "high_grid_import" not in manager._notified_flags
    await manager.notify_high_grid_import(5200.0, 91.0)
    assert manager._send_mobile_notification.await_count == 2


async def test_high_grid_import_is_silent_with_mobile_notices_off():
    manager = _manager(enable_mobile_notifications=False)
    await manager.notify_high_grid_import(5200.0, 91.0)
    assert _events(manager) == []
    manager._send_mobile_notification.assert_not_awaited()
    assert "high_grid_import" not in manager._notified_flags


async def test_daily_summary_is_sent_once_a_day_with_ev_and_tomorrow():
    manager = _manager()
    data = {
        "daily_solar": 12.34, "autarky_rate": 71.0, "daily_savings": 2.5,
        "daily_ev": 6.0, "daily_net_cost": 1.25, "forecast_tomorrow": 18.0,
    }
    await manager.notify_daily_summary(data)
    await manager.notify_daily_summary(data)

    assert manager._send_mobile_notification.await_count == 1
    text = _pushed(manager)[0]
    assert "12.3 kWh solar" in text
    assert "71% autarky" in text
    assert "2.50 CHF" in text and "1.25 CHF" in text
    assert "EV 6.0 kWh" in text
    assert "18.0 kWh forecast" in text
    assert manager._send_mobile_notification.await_args.kwargs["group"] == "sem_summary"
    assert _events(manager) == [{
        "category": "summary", "event": "daily_summary", "daily_solar": 12.34,
        "autarky_rate": 71.0, "daily_savings": 2.5, "forecast_tomorrow": 18.0,
    }]


async def test_daily_summary_leaves_out_ev_and_tomorrow_when_zero():
    manager = _manager()
    await manager.notify_daily_summary({"daily_solar": 3.0})
    text = _pushed(manager)[0]
    assert "3.0 kWh solar" in text
    assert "EV" not in text
    assert "forecast" not in text


async def test_daily_summary_is_silent_with_mobile_notices_off():
    manager = _manager(enable_mobile_notifications=False)
    await manager.notify_daily_summary({"daily_solar": 3.0})
    manager._send_mobile_notification.assert_not_awaited()
    assert manager._daily_summary_sent is None


async def test_low_forecast_alert_fires_once_and_rearms_above_10_kwh():
    manager = _manager()
    await manager.notify_forecast_alert(4.0)
    await manager.notify_forecast_alert(3.0)
    assert _events(manager) == [{
        "category": "alerts", "event": "forecast_low", "forecast_tomorrow_kwh": 4.0,
    }]
    assert manager._send_mobile_notification.await_count == 1
    assert "4.0" in _pushed(manager)[0]

    await manager.notify_forecast_alert(22.0)
    assert "forecast_low" not in manager._notified_flags
    await manager.notify_forecast_alert(4.0)
    assert manager._send_mobile_notification.await_count == 2


async def test_low_forecast_alert_is_silent_with_mobile_notices_off():
    manager = _manager(enable_mobile_notifications=False)
    await manager.notify_forecast_alert(4.0)
    assert _events(manager) == []
    assert "forecast_low" not in manager._notified_flags


# ── estimate stop / resume, deadline ─────────────────────────────────


async def test_estimate_stop_is_announced_once_per_charger():
    manager = _manager()
    await manager.notify_ev_estimate_stop(80, 62, 45, charger_name="Garage", flag_key="c1")
    await manager.notify_ev_estimate_stop(80, 62, 50, charger_name="Garage", flag_key="c1")
    assert [e["event"] for e in _events(manager)] == ["ev_estimate_stop"]
    assert manager._send_mobile_notification.await_count == 1


async def test_estimate_resume_fires_once_and_frees_the_stop_notice():
    manager = _manager()
    await manager.notify_ev_estimate_stop(80, 62, 45, charger_name="Garage", flag_key="c1")
    await manager.notify_ev_estimate_resume(70.4, 80, charger_name="Garage", flag_key="c1")
    await manager.notify_ev_estimate_resume(70.4, 80, charger_name="Garage", flag_key="c1")

    events = _events(manager)
    assert [e["event"] for e in events] == ["ev_estimate_stop", "ev_estimate_resume"]
    assert events[1] == {
        "category": "charging", "event": "ev_estimate_resume",
        "charger_name": "Garage", "target_soc": 80, "sensor_soc": 70,
    }
    assert "ev_estimate_stop_c1" not in manager._notified_flags
    assert "Garage" in _pushed(manager)[1]

    # a second stop in the same session speaks again
    await manager.notify_ev_estimate_stop(80, 70, 30, charger_name="Garage", flag_key="c1")
    assert manager._send_mobile_notification.await_count == 3


async def test_estimate_resume_without_a_charger_uses_the_shared_flag():
    manager = _manager()
    await manager.notify_ev_estimate_resume(60, 80)
    assert manager._notified_flags == {"ev_estimate_resume"}
    assert _events(manager)[0]["charger_name"] == "EV"


async def test_deadline_unreachable_fires_once_per_charger_id():
    manager = _manager()
    await manager.notify_ev_deadline_unreachable(
        12.34, 2.56, "07:00", charger_name="EV", flag_key="c1")
    await manager.notify_ev_deadline_unreachable(
        12.34, 2.56, "07:00", charger_name="EV", flag_key="c1")
    # same display name, other charger: its own notice
    await manager.notify_ev_deadline_unreachable(
        5.0, 1.0, "07:00", charger_name="EV", flag_key="c2")

    events = _events(manager)
    assert len(events) == 2
    assert events[0] == {
        "category": "charging", "event": "ev_deadline_unreachable",
        "charger_name": "EV", "remaining_kwh": 12.3, "hours_left": 2.6,
        "deadline": "07:00",
    }
    assert manager._send_mobile_notification.await_count == 2
    first = _pushed(manager)[0]
    assert "07:00" in first and "12.3 kWh" in first


async def test_deadline_unreachable_without_a_charger_uses_the_shared_flag():
    manager = _manager()
    await manager.notify_ev_deadline_unreachable(1.0, 1.0, "06:00")
    assert manager._notified_flags == {"ev_deadline_unreachable"}
    assert _events(manager)[0]["charger_name"] == "EV"
