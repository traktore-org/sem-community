"""#1086 Part A — Assist explain/write intents.

Exercises the real ``homeassistant.helpers.intent`` dispatch
(``intent.async_handle``), not a hand-built ``Intent`` object — the
same path Assist itself uses once a sentence resolves to one of these
intent types.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ._now_helpers import forward_start_user_now
from homeassistant.helpers import intent
from custom_components.solar_energy_management.tests.ha_plugin import MockConfigEntry

from custom_components.solar_energy_management.assist_intents import (
    INTENT_CLEAR_OVERRIDE,
    INTENT_FORCE_CHARGE_NOW,
    INTENT_GOOD_TO_CHARGE,
    INTENT_SET_TARGET_SOC,
    INTENT_SKIP_TONIGHT,
    INTENT_TONIGHT_COST,
    INTENT_WHY_BATTERY,
    INTENT_WHY_CHARGER,
    async_register_intents,
)
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.coordinator.decision_log import (
    DecisionLog,
    KIND_BATTERY,
)


def _fake_coordinator(hass, **config):
    coord = SimpleNamespace()
    coord.hass = hass
    coord.config = config
    coord.decision_log = DecisionLog()
    coord._battery_adapters = {}
    coord._energy_plan_shadow = None
    coord.set_plan_override = MagicMock()
    forward_start_user_now(coord)
    coord.clear_plan_override = MagicMock()
    coord._calendar_departure_for = MagicMock(return_value=None)
    return coord


def _add_entry(hass, coordinator):
    entry = MockConfigEntry(domain=DOMAIN, title="SEM")
    entry.add_to_hass(hass)
    entry.runtime_data = coordinator
    return entry


@pytest.fixture(autouse=True)
def _register(hass):
    async_register_intents(hass)


async def test_why_battery_with_no_decision_logged_says_no_answer(hass):
    _add_entry(hass, _fake_coordinator(hass))
    response = await intent.async_handle(hass, "test", INTENT_WHY_BATTERY, {})
    assert "don't have an answer" in response.speech["plain"]["speech"]


async def test_why_battery_reads_the_last_decision(hass):
    coordinator = _fake_coordinator(hass)
    coordinator.decision_log.record(
        device_id="primary", kind=KIND_BATTERY, verb="normal",
        reason_code="battery_normal", text="holding steady",
        quiet_first_rest=False)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_BATTERY, {})
    speech = response.speech["plain"]["speech"]
    assert speech and "don't have an answer" not in speech


async def test_why_charger_with_no_chargers_configured(hass):
    _add_entry(hass, _fake_coordinator(hass))
    response = await intent.async_handle(hass, "test", INTENT_WHY_CHARGER, {})
    assert "don't have an answer" in response.speech["plain"]["speech"]


async def test_why_charger_unknown_name_answers_for_every_charger(hass):
    """(#1379) a question, not a command: "my car" fits no charger, so each
    charger's answer is given, named — never a guess about one of them."""
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}, {"id": "c2", "name": "Garage"}])
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_WHY_CHARGER, {"name": {"value": "my car"}})
    speech = response.speech["plain"]["speech"]
    assert "Carport:" in speech and "Garage:" in speech


async def test_tonight_cost_reads_the_stamped_plan(hass):
    coordinator = _fake_coordinator(hass)
    coordinator._energy_plan_shadow = {"total_cost": 1.23, "slots": []}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_TONIGHT_COST, {})
    assert "1.23" in response.speech["plain"]["speech"]


async def test_tonight_cost_with_no_plan_says_so(hass):
    _add_entry(hass, _fake_coordinator(hass))
    response = await intent.async_handle(hass, "test", INTENT_TONIGHT_COST, {})
    assert "don't have tonight's plan" in response.speech["plain"]["speech"]


async def test_good_to_charge_now_reads_the_current_slot(hass):
    from homeassistant.util import dt as dt_util
    now = dt_util.now()
    coordinator = _fake_coordinator(hass)
    coordinator._energy_plan_shadow = {"slots": [{
        "start": (now - timedelta(minutes=5)).isoformat(),
        "end": (now + timedelta(minutes=25)).isoformat(),
        "cheap": True,
    }]}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_GOOD_TO_CHARGE, {})
    assert "cheap hour" in response.speech["plain"]["speech"]
    assert "not" not in response.speech["plain"]["speech"]


async def test_good_to_charge_now_with_no_matching_slot(hass):
    coordinator = _fake_coordinator(hass)
    coordinator._energy_plan_shadow = {"slots": []}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_GOOD_TO_CHARGE, {})
    assert "don't have a plan" in response.speech["plain"]["speech"]


async def test_set_target_soc_refused_while_write_intents_are_off(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=False)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_SET_TARGET_SOC, {"percent": {"value": 80}})
    assert "read-only" in response.speech["plain"]["speech"]


async def test_set_target_soc_writes_when_enabled(hass, monkeypatch):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    calls = []
    monkeypatch.setattr(
        "custom_components.solar_energy_management.persist_per_charger_option",
        lambda hass_, entry_, coord_, cid, key, value: calls.append(
            (cid, key, value)))
    response = await intent.async_handle(
        hass, "test", INTENT_SET_TARGET_SOC,
        {"name": {"value": "Carport"}, "percent": {"value": 80}})
    assert calls == [("c1", "ev_target_soc", 80.0)]
    assert response.response_type == intent.IntentResponseType.ACTION_DONE
    assert "80" in response.speech["plain"]["speech"]


async def test_set_target_soc_unknown_charger_declines(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_SET_TARGET_SOC,
        {"name": {"value": "Garage"}, "percent": {"value": 80}})
    assert "don't know which charger" in response.speech["plain"]["speech"]


# ── #1086 Part B — one-off override intents ─────────────────────────────

async def test_skip_tonight_refused_while_write_intents_are_off(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=False)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_SKIP_TONIGHT, {})
    assert "read-only" in response.speech["plain"]["speech"]
    coordinator.set_plan_override.assert_not_called()


async def test_skip_tonight_calls_plan_override_skip(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport", "ev_target_time": "07:00"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_SKIP_TONIGHT, {"name": {"value": "Carport"}})
    assert coordinator.set_plan_override.call_count == 1
    device_id, action, minutes = coordinator.set_plan_override.call_args[0]
    assert device_id == "c1"
    assert action == "skip"
    assert minutes > 0
    assert response.response_type == intent.IntentResponseType.ACTION_DONE
    assert "Stopped" in response.speech["plain"]["speech"]


async def test_skip_tonight_unknown_charger_declines(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_SKIP_TONIGHT, {"name": {"value": "Garage"}})
    assert "don't know which charger" in response.speech["plain"]["speech"]
    coordinator.set_plan_override.assert_not_called()


async def test_force_charge_now_refused_while_write_intents_are_off(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=False)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_FORCE_CHARGE_NOW, {})
    assert "read-only" in response.speech["plain"]["speech"]
    coordinator.set_plan_override.assert_not_called()


async def test_force_charge_now_defaults_to_an_hour(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_FORCE_CHARGE_NOW, {})
    coordinator.set_plan_override.assert_called_once_with("c1", "force", 60, user_now=True)
    assert response.response_type == intent.IntentResponseType.ACTION_DONE
    assert "60 minutes" in response.speech["plain"]["speech"]


async def test_force_charge_now_takes_an_explicit_duration(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_FORCE_CHARGE_NOW,
        {"name": {"value": "Carport"}, "minutes": {"value": 30}})
    coordinator.set_plan_override.assert_called_once_with("c1", "force", 30, user_now=True)
    assert "30 minutes" in response.speech["plain"]["speech"]


async def test_clear_override_calls_coordinator(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(
        hass, "test", INTENT_CLEAR_OVERRIDE, {"name": {"value": "Carport"}})
    coordinator.clear_plan_override.assert_called_once_with("c1")
    assert response.response_type == intent.IntentResponseType.ACTION_DONE
    assert "normal" in response.speech["plain"]["speech"]


async def test_clear_override_refused_while_write_intents_are_off(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=False)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_CLEAR_OVERRIDE, {})
    assert "read-only" in response.speech["plain"]["speech"]
    coordinator.clear_plan_override.assert_not_called()


# ── review of the 2.3 branch: no guessed charger, bounded skip ──────────

async def test_a_name_that_fits_two_chargers_declines(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport left"},
                           {"id": "c2", "name": "Carport right"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    for kind in (INTENT_SKIP_TONIGHT, INTENT_FORCE_CHARGE_NOW, INTENT_CLEAR_OVERRIDE):
        response = await intent.async_handle(
            hass, "test", kind, {"name": {"value": "Carport"}})
        assert "don't know which charger" in response.speech["plain"]["speech"]
    coordinator.set_plan_override.assert_not_called()
    coordinator.clear_plan_override.assert_not_called()
    # (#1379) the question answers for both, named; the commands above refuse
    response = await intent.async_handle(
        hass, "test", INTENT_WHY_CHARGER, {"name": {"value": "Carport"}})
    speech = response.speech["plain"]["speech"]
    assert "Carport left:" in speech and "Carport right:" in speech


async def test_a_change_without_a_name_needs_one_with_two_chargers(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Left"}, {"id": "c2", "name": "Right"}],
        assist_write_intents_enabled=True)
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_SKIP_TONIGHT, {})
    assert "say its name" in response.speech["plain"]["speech"]
    coordinator.set_plan_override.assert_not_called()


async def test_a_question_without_a_name_still_uses_the_first_charger(hass):
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Left"}, {"id": "c2", "name": "Right"}])
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_CHARGER, {})
    assert "don't know which charger" not in response.speech["plain"]["speech"]


async def test_a_far_calendar_departure_is_capped_at_a_day(hass):
    from homeassistant.util import dt as dt_util
    coordinator = _fake_coordinator(
        hass, ev_chargers=[{"id": "c1", "name": "Carport"}],
        assist_write_intents_enabled=True)
    coordinator._calendar_departure_for = MagicMock(
        return_value=dt_util.now() + timedelta(days=40))
    _add_entry(hass, coordinator)
    await intent.async_handle(
        hass, "test", INTENT_SKIP_TONIGHT, {"name": {"value": "Carport"}})
    _, _, minutes = coordinator.set_plan_override.call_args[0]
    assert 0 < minutes <= 24 * 60


async def test_a_short_skip_says_minutes_not_zero_hours(hass):
    from custom_components.solar_energy_management import assist_intents as ai
    assert ai._duration_words(45) == "45 minutes"
    assert ai._duration_words(1) == "1 minute"
    assert ai._duration_words(60) == "1 hour"
    assert ai._duration_words(8 * 60) == "8 hours"


async def test_a_waiting_charger_without_a_log_entry_gives_its_live_reason(hass):
    """(#1379) .175: a car waiting for its window had no log entry, so the AI
    said it had no information; the charger's live reason answers."""
    coordinator = _fake_coordinator(hass, ev_chargers=[{"id": "c1", "name": "Carport"}])
    coordinator.data = {"charger_c1_strategy": "min_plus_solar night: remaining 10.0 kWh"}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_CHARGER, {})
    assert "remaining 10.0 kWh" in response.speech["plain"]["speech"]


async def test_why_battery_never_commanded_reads_the_live_reason(hass):
    """(#1086) no record, but the coordinator publishes a live reason."""
    coordinator = _fake_coordinator(hass)
    coordinator._last_battery_decisions = {
        "primary": {"intent": "normal", "reason": "holding for the evening"}}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_BATTERY, {})
    assert "holding for the evening" in response.speech["plain"]["speech"]


# (#1535) the engine's own text starts with the stored mode key; a person
# hears the name the screens show
@pytest.mark.parametrize("key, name", [
    ("min_plus_solar", "Sun + tariff"), ("solar_plus_cheap", "Sun + tariff"),
    ("solar_only", "Sun"), ("solar_plus_battery", "Sun"),
    ("always_max", "Now"), ("off", "Off"),
])
async def test_why_charger_says_the_screens_mode_name(hass, key, name):
    from custom_components.solar_energy_management.consts.ev_charge_modes import USER_MODES
    assert name in USER_MODES.values()
    coordinator = _fake_coordinator(hass, ev_chargers=[{"id": "c1", "name": "Garage"}])
    coordinator.data = {"charger_c1_strategy": f"{key}: no car plugged in",
                        "charger_c1_commanded_current": 0, "charger_c1_power": 0}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_CHARGER, {})
    assert response.speech["plain"]["speech"] == f"{name}: no car plugged in"


async def test_why_charger_names_a_mode_key_inside_the_text_too(hass):
    coordinator = _fake_coordinator(hass, ev_chargers=[{"id": "c1", "name": "Garage"}])
    coordinator.data = {"charger_c1_strategy": "waits, min_plus_solar holds the car off"}
    _add_entry(hass, coordinator)
    response = await intent.async_handle(hass, "test", INTENT_WHY_CHARGER, {})
    speech = response.speech["plain"]["speech"]
    assert speech == "waits, Sun + tariff holds the car off"
