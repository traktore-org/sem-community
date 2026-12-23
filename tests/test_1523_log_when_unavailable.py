"""(#1523) A failure is logged when it starts and when it ends, not between.

Home Assistant's rule ``log-when-unavailable``. SEM wrote an error with a
traceback on every failed update cycle, every ten seconds, and on every
retry of a failed setup. Home Assistant's coordinator already writes one
line when the failing starts and one when it works again.

Now SEM adds no line of its own per cycle. The one error names the place
the failure was raised, since it has no traceback.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.coordinator import (
    coordinator as coordinator_module,
)

LOGGER = "custom_components.solar_energy_management"


def _sem(caplog, level):
    return [r for r in caplog.records
            if r.name.startswith(LOGGER) and r.levelno == level]


def test_the_place_of_a_failure_is_named():
    def _breaks():
        raise KeyError("grid")
    try:
        _breaks()
    except KeyError as err:
        site = coordinator_module.failure_site(err)
    assert site.endswith(" in _breaks")
    assert "test_1523_log_when_unavailable.py:" in site
    assert coordinator_module.failure_site(ValueError("never raised")) == "no traceback"


def _logger_calls(statements, levels) -> list:
    """``_LOGGER.<level>(…)`` statements directly in ``statements``."""
    return [s.value.func.attr for s in statements
            if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
            and isinstance(s.value.func, ast.Attribute)
            and isinstance(s.value.func.value, ast.Name)
            and s.value.func.value.id == "_LOGGER"
            and s.value.func.attr in levels]


def test_the_update_cycle_has_no_error_line_of_its_own():
    """The handler that raises ``UpdateFailed`` writes no error, warning or
    exception line on its way: Home Assistant writes the one line."""
    tree = ast.parse(Path(coordinator_module.__file__).read_text(encoding="utf-8"))
    update = next(n for n in ast.walk(tree)
                  if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "_async_update_data")
    handlers = [h for n in ast.walk(update) if isinstance(n, ast.Try)
                for h in n.handlers
                if any(isinstance(s, ast.Raise) and isinstance(s.exc, ast.Call)
                       and getattr(s.exc.func, "id", "") == "UpdateFailed"
                       for s in h.body)]
    assert len(handlers) == 1
    assert not _logger_calls(handlers[0].body, ("error", "warning", "exception"))


@pytest.mark.asyncio
async def test_a_failing_update_is_one_error_and_one_recovery(
        sem_real_hass, sem_config_entry, caplog):
    from .test_services_real import _seed_sem_input_sensors
    hass, entry = sem_real_hass, sem_config_entry
    _seed_sem_input_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    reader = coordinator._sensor_reader
    works = reader.read_power

    for episode in (1, 2):
        caplog.clear()
        reader.read_power = MagicMock(side_effect=KeyError("grid"))
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            for _ in range(4):                       # four failed cycles
                await coordinator.async_refresh()
            assert coordinator.last_update_success is False
            errors = _sem(caplog, logging.ERROR)
            assert len(errors) == 1, [r.getMessage() for r in errors]
            said = errors[0].getMessage()
            assert said.startswith("Error fetching")
            assert "KeyError: 'grid'" in said
            assert " in " in said and ".py:" in said      # the place
            assert not _sem(caplog, logging.WARNING)

            reader.read_power = works
            await coordinator.async_refresh()
            await coordinator.async_refresh()
            assert coordinator.last_update_success is True
            back = [r for r in _sem(caplog, logging.INFO)
                    if "recovered" in r.getMessage()]
            assert len(back) == 1, episode
            assert len(_sem(caplog, logging.ERROR)) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def test_a_failed_setup_is_loud_once_and_quiet_on_a_retry(caplog):
    sem._SETUP_FAILURES.pop("e1", None)
    try:
        raise RuntimeError("no sensors")
    except RuntimeError as err:
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            sem._note_setup_failure("e1", "Failed to fetch initial data", err)
            sem._note_setup_failure("e1", "Failed to fetch initial data", err)
            sem._note_setup_failure("e1", "Failed to fetch initial data", err)
            errors = _sem(caplog, logging.ERROR)
            assert len(errors) == 1 and errors[0].exc_info
            assert len(_sem(caplog, logging.DEBUG)) == 2
            sem._note_setup_ok("e1")
            sem._note_setup_ok("e1")                    # a normal start says nothing
            back = _sem(caplog, logging.INFO)
            assert [r.getMessage() for r in back] == [
                "SEM started after 3 failed setup(s)"]
    assert "e1" not in sem._SETUP_FAILURES


def test_the_three_setup_failures_use_that_log():
    tree = ast.parse(Path(sem.__file__).read_text(encoding="utf-8"))
    setup = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                 and n.name == "async_setup_entry")

    def _named(node, name):
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == name)

    not_ready = [h for n in ast.walk(setup) if isinstance(n, ast.Try)
                 for h in n.handlers
                 if any(isinstance(s, ast.Raise) and _named(s.exc, "ConfigEntryNotReady")
                        for s in h.body)]
    assert len(not_ready) == 3
    for handler in not_ready:
        said = [s for s in handler.body if isinstance(s, ast.Expr)
                and _named(s.value, "_note_setup_failure")]
        assert len(said) == 1, handler.lineno
        assert not _logger_calls(handler.body, ("error", "exception"))
    assert sum(_named(n, "_note_setup_ok") for n in ast.walk(setup)) == 1
