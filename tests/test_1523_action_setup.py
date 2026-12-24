"""(#1523) Actions are registered once, when the integration loads.

Home Assistant's rule ``action-setup``: an action is registered in
``async_setup`` and stays for as long as Home Assistant runs. It was done
in ``async_setup_entry``, and each handler held the coordinator of the
entry that registered it.

Now a handler finds its entry when it is called. With no entry, or with
one that is not running, it answers with an error the user can read. The
unload removes no action (rule ``config-entry-unloading``).
"""
from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN

ROOT = Path(sem.__file__).parent
SOURCE = Path(sem.__file__).read_text(encoding="utf-8")
ACTIONS = sorted(yaml.safe_load((ROOT / "services.yaml").read_text(encoding="utf-8")))

#: Actions that need the running coordinator. The others read or write the
#: config entry and also work on an entry that did not start.
NEED_A_RUNNING_SEM = (
    "replan", "purge_status_history", "backfill_battery_nights",
    "start_battery_boost", "stop_battery_boost", "plan_override",
    "plan_override_clear", "set_charger_departure", "remove_leftovers",
    "generate_dashboard", "set_device_control_mapping",
    "remove_device_control_mapping", "update_device_priorities",
    "update_device_config", "update_target_peak",
    "register_surplus_device", "unregister_surplus_device",
)


def _function(name: str) -> ast.AsyncFunctionDef:
    for node in ast.parse(SOURCE).body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(name)


def _service_calls(func: ast.AST, attr: str) -> list:
    """Every ``hass.services.<attr>(…)`` call inside ``func``."""
    return [n.lineno for n in ast.walk(func)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == attr
            and isinstance(n.func.value, ast.Attribute)
            and n.func.value.attr == "services"]


async def _handlers() -> tuple:
    """A mock hass and the handlers the real ``async_setup`` registers."""
    hass = MagicMock()
    assert await sem.async_setup(hass, {}) is True
    return hass, {c.args[1]: c.args[2]
                  for c in hass.services.async_register.call_args_list
                  if c.args[0] == DOMAIN}


def _key(err: ServiceValidationError) -> str:
    return err.value.translation_key


@pytest.mark.asyncio
async def test_async_setup_registers_every_action_once():
    hass, handlers = await _handlers()
    assert len(ACTIONS) >= 20
    assert sorted(handlers) == ACTIONS
    assert len(hass.services.async_register.call_args_list) == len(ACTIONS)


def test_the_entry_setup_registers_no_action():
    assert not _service_calls(_function("async_setup_entry"), "async_register")


def test_the_unload_removes_no_action():
    assert not _service_calls(_function("async_unload_entry"), "async_remove")
    assert not _service_calls(ast.parse(SOURCE), "async_remove")


def test_no_handler_holds_a_coordinator():
    """Neither block takes a coordinator, and none asks "already there?"."""
    for name in ("_async_register_services", "_async_register_phase_services"):
        func = _function(name)
        assert [a.arg for a in func.args.args] == ["hass"], name
        assert not _service_calls(func, "has_service"), name
    setup = _function("async_setup")
    called = [n.func.id for n in ast.walk(setup)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
    assert called == ["_async_register_services", "_async_register_phase_services"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", NEED_A_RUNNING_SEM)
async def test_no_entry_is_said(action):
    hass, handlers = await _handlers()
    hass.config_entries.async_entries = MagicMock(return_value=[])
    with pytest.raises(ServiceValidationError) as err:
        await handlers[action](SimpleNamespace(data={}, return_response=False))
    assert _key(err) == "set_option_no_entry"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", NEED_A_RUNNING_SEM)
@pytest.mark.parametrize("state", [
    ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY,
    ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.SETUP_ERROR,
])
async def test_an_entry_that_is_not_running_is_said(action, state):
    """Also with a coordinator left on the entry: it is one that stopped."""
    hass, handlers = await _handlers()
    old = MagicMock()
    entry = SimpleNamespace(entry_id="e1", state=state, runtime_data=old)
    hass.config_entries.async_entries = MagicMock(return_value=[entry])
    with pytest.raises(ServiceValidationError) as err:
        await handlers[action](SimpleNamespace(data={}, return_response=False))
    assert _key(err) == "entry_not_loaded"
    assert not old.mock_calls


@pytest.mark.asyncio
async def test_a_handler_takes_the_coordinator_of_the_call():
    """After a reload the same handler reaches the new coordinator."""
    hass, handlers = await _handlers()
    first, second = MagicMock(), MagicMock()
    entry = SimpleNamespace(entry_id="e1", state=ConfigEntryState.LOADED,
                            runtime_data=first)
    hass.config_entries.async_entries = MagicMock(return_value=[entry])
    call = SimpleNamespace(data={"device_id": "ev_charger"})
    first.async_request_refresh = second.async_request_refresh = _nothing
    await handlers["plan_override_clear"](call)
    entry.runtime_data = second
    await handlers["plan_override_clear"](call)
    first.clear_plan_override.assert_called_once_with("ev_charger")
    second.clear_plan_override.assert_called_once_with("ev_charger")


async def _nothing(*_a, **_k) -> None:
    return None


def test_the_entry_named_is_the_entry_taken():
    one = SimpleNamespace(entry_id="e1")
    two = SimpleNamespace(entry_id="e2")
    hass = MagicMock()
    hass.config_entries.async_entries = MagicMock(return_value=[one, two])
    assert sem._sem_entry(hass) is one
    assert sem._sem_entry(hass, "e2") is two
    with pytest.raises(ServiceValidationError) as err:
        sem._sem_entry(hass, "gone")
    assert _key(err) == "energy_setup_unknown_entry"


def test_every_error_of_the_lookup_has_a_text():
    import json
    texts = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))
    for key in ("set_option_no_entry", "entry_not_loaded",
                "energy_setup_unknown_entry"):
        assert texts["exceptions"][key]["message"], key


@pytest.mark.asyncio
async def test_real_home_assistant_keeps_the_actions_over_an_unload(
        sem_real_hass, sem_config_entry):
    """Loaded: an action runs. Unloaded: every action is still there and
    says SEM is not running. Loaded again: it reaches the new coordinator."""
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    for action in ACTIONS:
        assert hass.services.has_service(DOMAIN, action), action

    first = entry.runtime_data
    seen = []
    first.request_replan = lambda: seen.append("first")
    await hass.services.async_call(DOMAIN, "replan", {}, blocking=True)
    assert seen == ["first"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for action in ACTIONS:
        assert hass.services.has_service(DOMAIN, action), action
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "replan", {}, blocking=True)
    assert _key(err) == "entry_not_loaded"
    assert seen == ["first"]

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    second = entry.runtime_data
    assert second is not first
    second.request_replan = lambda: seen.append("second")
    await hass.services.async_call(DOMAIN, "replan", {}, blocking=True)
    assert seen == ["first", "second"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
