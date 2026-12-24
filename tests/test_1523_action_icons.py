"""(#1523) Every action has its icon in ``icons.json``.

Home Assistant's rule ``icon-translations``: icons come from the
integration's ``icons.json``, for entities and for actions. The entity
icons are pinned in ``test_1523_entity_rules.py``; this file pins the
``services`` section: one icon per action in ``services.yaml``, none for
an action that does not exist, and Home Assistant itself reads them.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN

ROOT = Path(sem.__file__).parent
ACTIONS = sorted(yaml.safe_load((ROOT / "services.yaml").read_text(encoding="utf-8")))

#: A Material Design icon name, the only kind Home Assistant draws here.
_MDI = re.compile(r"^mdi:[a-z0-9]+(-[a-z0-9]+)*$")


def _icons() -> dict:
    return json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["services"]


def test_every_action_has_an_icon():
    missing = sorted(set(ACTIONS) - set(_icons()))
    assert not missing, f"add an icon to icons.json, section services: {missing}"


def test_no_icon_names_an_action_that_does_not_exist():
    dead = sorted(set(_icons()) - set(ACTIONS))
    assert not dead, f"icons.json names an action services.yaml does not have: {dead}"


@pytest.mark.parametrize("action", ACTIONS)
def test_the_icon_is_written_the_way_home_assistant_reads_it(action):
    """``{"service": "mdi:…"}`` and nothing else: SEM's actions have no
    collapsed sections, so no ``sections`` key."""
    entry = _icons()[action]
    assert set(entry) == {"service"}, entry
    assert _MDI.match(entry["service"]), entry["service"]


@pytest.mark.asyncio
async def test_each_registered_action_has_an_icon():
    """What ``async_setup`` registers, not only what the file lists."""
    hass = MagicMock()
    assert await sem.async_setup(hass, {}) is True
    registered = {c.args[1] for c in hass.services.async_register.call_args_list
                  if c.args[0] == DOMAIN}
    assert registered, "async_setup registered no action"
    assert registered <= set(_icons()), sorted(registered - set(_icons()))


@pytest.mark.asyncio
async def test_home_assistant_reads_the_action_icons(
    hass, enable_custom_integrations,
):
    """Through Home Assistant's own icon loader, the one the frontend asks."""
    from homeassistant.helpers.icon import async_get_icons

    icons = await async_get_icons(hass, "services", integrations=[DOMAIN])

    assert sorted(icons[DOMAIN]) == ACTIONS
    assert icons[DOMAIN]["diagnose"] == {"service": "mdi:stethoscope"}


def test_the_checklist_says_done():
    text = (ROOT / "quality_scale.yaml").read_text(encoding="utf-8")
    assert re.search(r"^  icon-translations: done$", text, re.M)
