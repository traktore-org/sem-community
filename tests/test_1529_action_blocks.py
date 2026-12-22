"""(#1529) An action block is skipped only when all of it is registered.

SEM registers its actions in two blocks, and each block starts with an
"already registered" check. The check asked for one action. After the
removals that was the FIRST action of each block, so a registration that
failed half-way was never done again: the first action was there.

Each check now asks for every action of its block.
"""
from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN

SOURCE = Path(sem.__file__).read_text(encoding="utf-8")
BLOCKS = {
    "_async_register_services": sem._SERVICE_BLOCK_ACTIONS,
    "_async_register_phase_services": sem._PHASE_BLOCK_ACTIONS,
}


def _function(name: str) -> ast.AsyncFunctionDef:
    for node in ast.parse(SOURCE).body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(name)


def _registered_after_the_check(name: str) -> list:
    """The actions a block registers, in the order of the code: every
    ``hass.services.async_register(DOMAIN, "<action>", …)`` after the
    function's ``_all_registered`` check."""
    func = _function(name)
    checks = [n.lineno for n in ast.walk(func)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
              and n.func.id == "_all_registered"]
    assert len(checks) == 1, name
    found = []
    for node in ast.walk(func):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "async_register"
                and node.lineno > checks[0] and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)):
            found.append((node.lineno, node.args[1].value))
    return [action for _line, action in sorted(found)]


@pytest.mark.parametrize("name", sorted(BLOCKS))
def test_the_list_is_the_block(name):
    """Every action the block registers is asked for, the last one too."""
    in_code = _registered_after_the_check(name)
    assert len(in_code) >= 6
    assert list(BLOCKS[name]) == in_code


def test_no_check_asks_for_one_action():
    assert "has_service(DOMAIN" not in SOURCE.replace(
        "hass.services.has_service(DOMAIN, name) for name in actions", "")


def _hass(registered: set):
    hass = MagicMock()
    done: list = []
    hass.services.has_service = MagicMock(
        side_effect=lambda domain, action: domain == DOMAIN and action in registered)
    hass.services.async_register = MagicMock(
        side_effect=lambda domain, action, handler, **kw: done.append(action))
    return hass, done


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BLOCKS))
async def test_a_block_that_stopped_half_way_is_registered_again(name):
    block = list(BLOCKS[name])
    register = getattr(sem, name)
    for there in (block[:1], block[:3], block[:-1], block[1:]):
        hass, done = _hass(set(there))
        await register(hass, MagicMock())
        assert [a for a in done if a in block] == block, there


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BLOCKS))
async def test_a_block_that_is_all_there_is_left_alone(name):
    block = list(BLOCKS[name])
    hass, done = _hass(set(block))
    await getattr(sem, name)(hass, MagicMock())
    assert not [a for a in done if a in block]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BLOCKS))
async def test_a_reload_registers_the_block_again(name):
    """The unload removes some actions of each block. What it removes is
    enough for the next setup to register the block again."""
    block = list(BLOCKS[name])
    unload = _function("async_unload_entry")
    removed = {c.value for n in ast.walk(unload) if isinstance(n, ast.For)
               and isinstance(n.iter, ast.Tuple)
               for c in n.iter.elts if isinstance(c, ast.Constant)}
    assert removed & set(block), name
    hass, done = _hass(set(block) - removed)
    await getattr(sem, name)(hass, MagicMock())
    assert [a for a in done if a in block] == block
