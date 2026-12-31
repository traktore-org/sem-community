"""(#1523) The ``generate_dashboard`` action, end to end on Home Assistant.

Proves what the action leaves behind:

* the card files are copied under ``www`` and old shadow copies are gone;
* the Lovelace resources are tidied: stale and orphaned rows go, the kept
  ones carry a cache-bust that follows the file content;
* the dashboard is saved and registered under its address;
* a first install restarts Home Assistant only when allowed, a dashboard
  Lovelace already runs is updated live with no restart;
* a generator that returns nothing is an error the caller sees.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

import custom_components.solar_energy_management as sem
from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.features import dashboard_generator
from custom_components.solar_energy_management.features.dashboard_generator import (
    NEXT_DASHBOARD_ICON, NEXT_DASHBOARD_PATH, NEXT_DASHBOARD_TITLE,
    DashboardGenerator,
)
from custom_components.solar_energy_management.tests.ha_plugin import (
    async_fire_time_changed, async_mock_service,
)

from .test_1523_cov_root_actions import SEM_LOG, call, key_of, running_sem

CARD_SRC = Path(sem.__file__).parent / "dashboard" / "card"
VERSION = json.loads(
    (Path(sem.__file__).parent / "manifest.json").read_text(encoding="utf-8")
)["version"]
CARD_URL = f"/local/custom_components/{DOMAIN}/dashboard/card"
RESOURCES = "lovelace_resources"
DASHBOARDS = "lovelace_dashboards"


def _stored(key: str, data: dict) -> dict:
    return {"version": 1, "minor_version": 1, "key": key, "data": data}


async def _ready(hass, monkeypatch, tmp_path):
    """A running SEM whose config folder is ``tmp_path``."""
    await running_sem(hass)
    monkeypatch.setattr(hass.config, "config_dir", str(tmp_path))
    notes = async_mock_service(hass, "persistent_notification", "create")
    restarts = async_mock_service(hass, "homeassistant", "restart")
    card_www = tmp_path / "www" / "custom_components" / DOMAIN / "dashboard" / "card"
    return SimpleNamespace(notes=notes, restarts=restarts, card_www=card_www)


async def _five_seconds_later(hass) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()


async def test_first_install_copies_tidies_saves_and_restarts(
        hass, hass_storage, monkeypatch, tmp_path):
    env = await _ready(hass, monkeypatch, tmp_path)
    # leftovers of older installs
    env.card_www.mkdir(parents=True)
    (env.card_www / "sem-cards.js").write_text("old bundle", encoding="utf-8")
    (tmp_path / "www" / "sem-old-card.js").write_text("old", encoding="utf-8")
    (tmp_path / "www" / "other-card.js").write_text("not ours", encoding="utf-8")
    hass_storage[RESOURCES] = _stored(RESOURCES, {"items": [
        {"id": "1", "url": "/local/sem-old-card.js", "type": "module"},
        {"id": "2", "url": f"{CARD_URL}/sem-cards.js?v=1", "type": "module"},
        {"id": "3", "url": f"{CARD_URL}/sem-gone.js?v=1", "type": "module"},
        {"id": "4", "url": f"{CARD_URL}/dist/sem-cards.js?v=old", "type": "module"},
        {"id": "5", "url": "/hacsfiles/other/other.js", "type": "module"},
    ]})

    await call(hass, "generate_dashboard")
    await hass.async_block_till_done()

    # the files
    copied = env.card_www / "sem-localize.js"
    assert copied.read_bytes() == (CARD_SRC / "sem-localize.js").read_bytes()
    assert (env.card_www / "sem-localize.de.js").exists()
    assert not (env.card_www / "sem-cards.js").exists()
    assert not (tmp_path / "www" / "sem-old-card.js").exists()
    assert (tmp_path / "www" / "other-card.js").exists()

    # the resources
    urls = {i["id"]: i["url"] for i in hass_storage[RESOURCES]["data"]["items"]}
    digest = hashlib.sha1(copied.read_bytes()).hexdigest()[:8]
    added = [u for u in urls.values() if u.startswith(f"{CARD_URL}/sem-localize.js")]
    assert added == [f"{CARD_URL}/sem-localize.js?v={VERSION}-{digest}"]
    assert urls["4"] == f"{CARD_URL}/dist/sem-cards.js?v={VERSION}"
    assert urls["5"] == "/hacsfiles/other/other.js"
    assert {"1", "2", "3"}.isdisjoint(urls)
    # a language file is fetched by the loader, never registered
    assert not [u for u in urls.values() if "sem-localize.de.js" in u]

    # the dashboard, under its address
    saved = hass_storage[f"lovelace.{NEXT_DASHBOARD_PATH}"]["data"]
    assert len(saved["config"]["views"]) >= 1
    assert hass_storage[DASHBOARDS]["data"]["items"] == [{
        "id": NEXT_DASHBOARD_PATH, "mode": "storage",
        "title": NEXT_DASHBOARD_TITLE, "icon": NEXT_DASHBOARD_ICON,
        "show_in_sidebar": True, "require_admin": False,
        "url_path": NEXT_DASHBOARD_PATH,
    }]

    # said, then restarted
    assert len(env.notes) == 1
    assert env.notes[0].data["title"] == "SEM Dashboard Created"
    assert "will restart in 5 seconds" in env.notes[0].data["message"]
    assert env.restarts == []
    await _five_seconds_later(hass)
    assert len(env.restarts) == 1


async def test_a_second_run_changes_no_resource(
        hass, hass_storage, monkeypatch, tmp_path):
    """Same files, same hashes: the resource list is not written again."""
    env = await _ready(hass, monkeypatch, tmp_path)
    await call(hass, "generate_dashboard", {"restart": False})
    first = json.dumps(hass_storage[RESOURCES], sort_keys=True)
    assert f"{CARD_URL}/sem-localize.js?v=" in first
    del hass_storage[RESOURCES]["data"]["items"][0]["type"]   # a mark of ours

    await call(hass, "generate_dashboard", {"restart": False})

    assert "type" not in hass_storage[RESOURCES]["data"]["items"][0]
    assert len(env.notes) == 2


async def test_a_running_dashboard_is_updated_live_without_a_restart(
        hass, hass_storage, monkeypatch, tmp_path):
    env = await _ready(hass, monkeypatch, tmp_path)
    live = SimpleNamespace(async_save=AsyncMock())
    hass.data["lovelace"] = SimpleNamespace(dashboards={"my-energy": live})
    hass_storage[DASHBOARDS] = _stored(DASHBOARDS, {"items": [
        {"id": "other", "title": "Other", "url_path": "other"},
        {"id": "my-energy", "title": "Old name", "url_path": "my-energy",
         "show_in_sidebar": False, "require_admin": True},
    ]})

    await call(hass, "generate_dashboard",
               {"dashboard_path": "my-energy", "dashboard_title": "My energy"})
    await hass.async_block_till_done()

    payload = live.async_save.await_args.args[0]
    assert list(payload) == ["views"] and payload["views"]
    assert "lovelace.my-energy" not in hass_storage
    items = hass_storage[DASHBOARDS]["data"]["items"]
    assert items[0] == {"id": "other", "title": "Other", "url_path": "other"}
    assert items[1] == {
        "id": "my-energy", "title": "My energy", "url_path": "my-energy",
        "mode": "storage", "icon": NEXT_DASHBOARD_ICON,
        "show_in_sidebar": True, "require_admin": False,
    }
    assert env.notes[0].data["title"] == "SEM Dashboard Updated"
    assert "/my-energy" in env.notes[0].data["message"]
    await _five_seconds_later(hass)
    assert env.restarts == []


async def test_a_failed_live_update_falls_back_to_the_file(
        hass, hass_storage, monkeypatch, tmp_path, caplog):
    env = await _ready(hass, monkeypatch, tmp_path)
    live = SimpleNamespace(async_save=AsyncMock(side_effect=RuntimeError("locked")))
    hass.data["lovelace"] = {"dashboards": {NEXT_DASHBOARD_PATH: live}}

    with caplog.at_level(logging.WARNING, logger=SEM_LOG):
        await call(hass, "generate_dashboard", {"restart": False})
    await hass.async_block_till_done()

    live.async_save.assert_awaited_once()
    assert "Live Lovelace reload failed, falling back to direct write: locked" in caplog.text
    assert hass_storage[f"lovelace.{NEXT_DASHBOARD_PATH}"]["data"]["config"]["views"]
    # restart not allowed: said, and Home Assistant is left alone
    assert env.notes[0].data["title"] == "SEM Dashboard Created"
    assert "SEM does not restart it for you" in env.notes[0].data["message"]
    await _five_seconds_later(hass)
    assert env.restarts == []


@pytest.mark.parametrize("made", [{}, {"views": []}])
async def test_an_empty_dashboard_is_an_error_and_nothing_is_saved(
        hass, hass_storage, monkeypatch, tmp_path, caplog, made):
    env = await _ready(hass, monkeypatch, tmp_path)

    async def _nothing(self, **_kwargs):
        return made

    monkeypatch.setattr(DashboardGenerator, "generate_dashboard", _nothing)
    assert dashboard_generator.DashboardGenerator is DashboardGenerator

    with caplog.at_level(logging.ERROR, logger=SEM_LOG):
        with pytest.raises(HomeAssistantError) as err:
            await call(hass, "generate_dashboard")

    assert key_of(err) == "dashboard_generation_failed"
    assert "Dashboard generation failed" in caplog.text
    assert f"lovelace.{NEXT_DASHBOARD_PATH}" not in hass_storage
    assert DASHBOARDS not in hass_storage
    assert env.notes == []
    await _five_seconds_later(hass)
    assert env.restarts == []
