"""(#1523) An action that fails raises; it never logs and returns.

Home Assistant's rule ``action-exceptions``: a failure that is the caller's
(a wrong id, nothing to act on) is a ``ServiceValidationError``, any other
is a ``HomeAssistantError``. Before, some handlers wrote a warning and
returned, and two answered ``{"ok": false}``: the caller saw a success.

Every error carries a translation key (rule ``exception-translations``).
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN

SOURCE = Path(sem.__file__).read_text(encoding="utf-8")
PKG = "custom_components.solar_energy_management"


async def _handlers(entries):
    hass = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=list(entries))
    hass.config_entries.async_reload = AsyncMock()
    await sem.async_setup(hass, {})
    return hass, {c.args[1]: c.args[2]
                  for c in hass.services.async_register.call_args_list
                  if c.args[0] == DOMAIN}


def _call(**data):
    return SimpleNamespace(data=data, return_response=True)


def _entry(state=ConfigEntryState.LOADED, coordinator=None, **more):
    entry = SimpleNamespace(
        entry_id="e1", state=state, version=18, minor_version=2,
        data={"ev_chargers": [{"id": "box"}]}, options={}, **more)
    if coordinator is not None:
        entry.runtime_data = coordinator
    return entry


async def _raises(handler, call, kind=ServiceValidationError):
    with pytest.raises(kind) as err:
        await handler(call)
    assert err.value.translation_domain == DOMAIN
    return err.value


# ── no entry at all ──────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("action,data", [
    ("remove_charger", {"charger_id": "box"}),
    ("get_config", {}),
    ("export_session_history", {}),
    ("reset_sign_detection", {}),
    ("flip_grid_sign", {}),
    ("flip_battery_sign", {}),
    ("diagnose", {"section": "all"}),
    ("set_option", {"options": {"update_interval": 10}}),
])
async def test_with_no_entry_the_action_says_sem_is_not_set_up(action, data):
    hass, handlers = await _handlers([])
    err = await _raises(handlers[action], _call(**data))
    assert err.translation_key == "set_option_no_entry"
    hass.config_entries.async_update_entry.assert_not_called()


# ── a wrong id ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("action", [
    "reset_sign_detection", "flip_grid_sign", "flip_battery_sign",
    "export_session_history"])
async def test_an_entry_id_nobody_has_is_an_error(action):
    hass, handlers = await _handlers([_entry(coordinator=MagicMock())])
    err = await _raises(handlers[action], _call(entry_id="gone"))
    assert err.translation_key == "energy_setup_unknown_entry"
    assert err.translation_placeholders == {"entry_id": "gone"}
    hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("charger_id", ["other", "", "  "])
async def test_removing_a_charger_sem_does_not_have_is_an_error(charger_id):
    hass, handlers = await _handlers([_entry(coordinator=MagicMock())])
    err = await _raises(handlers["remove_charger"], _call(charger_id=charger_id))
    assert err.translation_key == "charger_not_found"
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_reload.assert_not_called()


# ── an entry that is not running ─────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["reset_sign_detection", "export_session_history"])
async def test_what_needs_a_running_sem_says_so(action):
    for entry in (_entry(ConfigEntryState.SETUP_RETRY, coordinator=MagicMock()),
                  _entry(ConfigEntryState.NOT_LOADED)):
        hass, handlers = await _handlers([entry])
        err = await _raises(handlers[action], _call())
        assert err.translation_key == "entry_not_loaded"


@pytest.mark.asyncio
async def test_the_settings_are_still_read_from_an_entry_that_did_not_start():
    """``get_config`` and ``diagnose`` need the entry, not a running SEM: a
    home whose SEM does not start still reads its settings and its report."""
    entry = _entry(ConfigEntryState.SETUP_RETRY)
    hass, handlers = await _handlers([entry])
    with patch(f"{PKG}.unit_ids.used_unit_ids", return_value=set()):
        answer = await handlers["get_config"](_call())
    assert answer["config"] == {"ev_chargers": [{"id": "box"}]}
    assert answer["entry_id"] == "e1"
    with patch(f"{PKG}.diagnostics._get_recent_sem_logs",
               AsyncMock(return_value=["a line"])):
        report = await handlers["diagnose"](_call(section="all"))
    assert report["payload"]["config"] == {"ev_chargers": [{"id": "box"}]}
    assert report["payload"]["state"] == {}
    assert report["payload"]["recent_logs"] == ["a line"]


# ── the battery-night backfill ───────────────────────────────────────────

def _coordinator(**more):
    c = MagicMock()
    c.config = {}
    c.async_request_refresh = AsyncMock()
    for name, value in more.items():
        setattr(c, name, value)
    return c


@pytest.mark.asyncio
async def test_backfill_on_a_home_without_a_battery_is_an_error():
    c = _coordinator()
    hass, handlers = await _handlers([_entry(coordinator=c)])
    with patch(f"{PKG}.coordinator.coordinator.battery_unseen", return_value=True):
        err = await _raises(handlers["backfill_battery_nights"], _call())
    assert err.translation_key == "backfill_no_battery"


@pytest.mark.asyncio
async def test_backfill_before_the_first_cycle_is_an_error():
    c = _coordinator(_battery_night=None)
    hass, handlers = await _handlers([_entry(coordinator=c)])
    with patch(f"{PKG}.coordinator.coordinator.battery_unseen", return_value=False):
        err = await _raises(handlers["backfill_battery_nights"], _call(),
                            HomeAssistantError)
    assert not isinstance(err, ServiceValidationError)
    assert err.translation_key == "backfill_not_ready"


@pytest.mark.asyncio
async def test_a_backfill_that_breaks_is_an_error_with_its_cause():
    c = _coordinator()
    hass, handlers = await _handlers([_entry(coordinator=c)])
    with patch(f"{PKG}.coordinator.coordinator.battery_unseen", return_value=False), \
            patch(f"{PKG}.coordinator.night_backfill.run_backfill",
                  AsyncMock(side_effect=RuntimeError("recorder is away"))):
        err = await _raises(handlers["backfill_battery_nights"], _call(),
                            HomeAssistantError)
    assert err.translation_key == "backfill_failed"
    assert err.translation_placeholders == {"error": "recorder is away"}
    c._storage.set_battery_night_state.assert_not_called()


@pytest.mark.asyncio
async def test_a_backfill_with_no_counter_raises_the_repair_and_the_error():
    c = _coordinator()
    hass, handlers = await _handlers([_entry(coordinator=c)])
    report = {"error": "no counter", "missing_counters": ["sensor.discharged"]}
    with patch(f"{PKG}.coordinator.coordinator.battery_unseen", return_value=False), \
            patch(f"{PKG}.coordinator.night_backfill.run_backfill",
                  AsyncMock(return_value=report)), \
            patch(f"{PKG}.coordinator.repair_issues."
                  "raise_battery_night_backfill_blocked") as repair:
        err = await _raises(handlers["backfill_battery_nights"], _call(),
                            HomeAssistantError)
    assert err.translation_key == "backfill_blocked"
    assert err.translation_placeholders == {"missing": "sensor.discharged"}
    repair.assert_called_once()
    c._storage.set_battery_night_state.assert_not_called()


# ── the source: no failure is passed over ────────────────────────────────

def _action_handlers() -> list:
    """Every nested ``async def`` of the two registration functions that
    takes ``call``: the action handlers."""
    found = []
    for outer in ast.parse(SOURCE).body:
        if (isinstance(outer, ast.AsyncFunctionDef)
                and outer.name in ("_async_register_services",
                                   "_async_register_phase_services")):
            for node in outer.body:
                if (isinstance(node, ast.AsyncFunctionDef)
                        and [a.arg for a in node.args.args] == ["call"]):
                    found.append(node)
    return found


def test_the_scan_finds_the_handlers():
    assert len(_action_handlers()) == 26


@pytest.mark.parametrize("handler", _action_handlers(), ids=lambda n: n.name)
def test_no_handler_answers_ok_false(handler):
    for node in ast.walk(handler):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            assert not (isinstance(key, ast.Constant) and key.value == "ok"
                        and isinstance(value, ast.Constant)
                        and value.value is False), (
                f"{handler.name} answers ok: false at line {node.lineno}; "
                "a failure raises")


@pytest.mark.parametrize("handler", _action_handlers(), ids=lambda n: n.name)
def test_no_handler_warns_and_returns(handler):
    """A warning or an error in the log, then ``return`` with no value, is a
    failure the caller never hears about."""
    for node in ast.walk(handler):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for first, second in zip(body, body[1:], strict=False):
            logs = (isinstance(first, ast.Expr) and isinstance(first.value, ast.Call)
                    and isinstance(first.value.func, ast.Attribute)
                    and first.value.func.attr in ("warning", "error")
                    and isinstance(first.value.func.value, ast.Name)
                    and first.value.func.value.id == "_LOGGER")
            assert not (logs and isinstance(second, ast.Return)
                        and second.value is None), (
                f"{handler.name} logs and returns at line {second.lineno}")
