"""#1523 — the dashboard generator: translation, the beta strip and its failures.

Proves that a dashboard is translated by the table it is given (exact strings
and plain text beside a template, never inside one), that a stable release
drops the beta section, that the storage registry is updated in place, and
that every failure ends in a clear return value and a log line.
"""
from __future__ import annotations

import builtins
import io
import json
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.features import (
    dashboard_generator as DG,
)
from custom_components.solar_energy_management.features.dashboard_generator import (
    DashboardGenerator,
    sem_dashboard_path,
    sem_dashboard_url,
)

EN_NOW, DE_NOW = "Now", "Jetzt"
EN_SOLAR, DE_SOLAR = "Solar", "Sonne"
EN_SAME = "EV"
TABLE = {
    "en": {"now": EN_NOW, "solar": EN_SOLAR, "ev": EN_SAME},
    "de": {"now": DE_NOW, "solar": DE_SOLAR, "ev": EN_SAME},
    "fr": {"now": EN_NOW, "solar": EN_SOLAR, "ev": EN_SAME},   # nothing differs
}

TEMPLATE = """\
title: T
views:
  - title: Now
    path: now
  # SEM_BETA_START
  - title: Beta
    path: beta
  # SEM_BETA_END
"""


@pytest.fixture
def hass(tmp_path):
    h = MagicMock()
    h.config.config_dir = str(tmp_path)
    h.config.language = "de"
    h.data = {}
    h.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    return h


@pytest.fixture
def gen(hass):
    g = DashboardGenerator(hass)
    g._cached_translations = TABLE
    return g


def _manifest(monkeypatch, text):
    """Serve ``text`` as manifest.json to the generator; other files are real."""
    def fake_open(path, *args, **kwargs):
        if str(path).endswith("manifest.json"):
            if text is None:
                raise OSError("no manifest")
            return io.StringIO(text)
        return builtins.open(path, *args, **kwargs)
    monkeypatch.setattr(DG, "open", fake_open, raising=False)


# ── where the live dashboard is ────────────────────────────────────────────


def test_a_plain_dict_of_dashboards_is_read_too():
    hass = SimpleNamespace(
        data={"lovelace": {"dashboards": {DG.NEXT_DASHBOARD_PATH: object()}}})
    assert sem_dashboard_path(hass) == DG.NEXT_DASHBOARD_PATH
    assert sem_dashboard_url(hass, "plan") == f"/{DG.NEXT_DASHBOARD_PATH}/plan"


def test_no_readable_lovelace_data_links_to_the_root():
    hass = SimpleNamespace(data=None)          # reading it raises
    assert sem_dashboard_path(hass) is None
    assert sem_dashboard_url(hass) == "/"


# ── translation ────────────────────────────────────────────────────────────


def test_exact_strings_are_replaced_in_every_nested_card(gen):
    config = {"title": EN_NOW, "views": [
        {"title": EN_SOLAR, "cards": [{"name": EN_NOW, "entity": "sensor.now"},
                                      {"label": EN_SAME}, "Now"]}]}
    out = gen._translate_dashboard(config)
    assert out["title"] == DE_NOW
    assert out["views"][0]["title"] == DE_SOLAR
    assert out["views"][0]["cards"][0] == {"name": DE_NOW, "entity": "sensor.now"}
    assert out["views"][0]["cards"][1] == {"label": EN_SAME}   # same in both
    assert out["views"][0]["cards"][2] == "Now"                # a bare string stays


def test_text_beside_a_template_is_translated_the_template_is_not(gen):
    config = {"primary": "Solar {{ states('sensor.Solar') }} Now",
              "secondary": "{% if is_state('x.Now', 'on') %}Solar{% endif %}",
              "content": "Solar_power {{ 1 }}"}
    out = gen._translate_dashboard(config)
    assert out["primary"] == f"{DE_SOLAR} {{{{ states('sensor.Solar') }}}} {DE_NOW}"
    assert out["secondary"] == (
        f"{{% if is_state('x.Now', 'on') %}}{DE_SOLAR}{{% endif %}}")
    assert out["content"] == "Solar_power {{ 1 }}"            # part of a longer word


def test_a_regional_language_uses_its_base_language(gen, hass, caplog):
    hass.config.language = "de-CH"
    with caplog.at_level(logging.INFO, logger=DG.__name__):
        assert gen._translate_dashboard({"title": EN_NOW}) == {"title": DE_NOW}
    assert "Dashboard translated to 'de-CH' (2 strings available)" in caplog.text


def test_a_language_with_nothing_to_change_leaves_the_dashboard(gen, hass):
    hass.config.language = "fr"
    config = {"title": EN_NOW}
    assert gen._translate_dashboard(config) is config
    assert config == {"title": EN_NOW}


def test_unreadable_translations_give_an_empty_table(gen, monkeypatch, caplog):
    def no_file(*_a, **_k):
        raise OSError("gone")
    monkeypatch.setattr(DG, "open", no_file, raising=False)
    with caplog.at_level(logging.WARNING, logger=DG.__name__):
        assert gen._load_dashboard_translations_sync() == {}
    assert "Could not load dashboard translations: gone" in caplog.text


# ── the template ───────────────────────────────────────────────────────────


async def test_a_stable_release_drops_the_beta_section(gen, tmp_path, monkeypatch, caplog):
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE, encoding="utf-8")
    _manifest(monkeypatch, json.dumps({"version": "9.9.9"}))
    with caplog.at_level(logging.INFO, logger=DG.__name__):
        config = await gen._load_comprehensive_dashboard_template(str(path))
    assert [v["path"] for v in config["views"]] == ["now"]
    assert "Stripped beta diagnostics from dashboard (stable release 9.9.9)" in caplog.text


async def test_a_beta_release_keeps_the_beta_section(gen, tmp_path, monkeypatch):
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE, encoding="utf-8")
    _manifest(monkeypatch, json.dumps({"version": "9.9.9-beta.1"}))
    config = await gen._load_comprehensive_dashboard_template(str(path))
    assert [v["path"] for v in config["views"]] == ["now", "beta"]


async def test_an_unreadable_manifest_keeps_the_template_whole(gen, tmp_path, monkeypatch, caplog):
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE, encoding="utf-8")
    _manifest(monkeypatch, None)
    with caplog.at_level(logging.DEBUG, logger=DG.__name__):
        config = await gen._load_comprehensive_dashboard_template(str(path))
    assert [v["path"] for v in config["views"]] == ["now", "beta"]
    assert "Beta strip skipped: no manifest" in caplog.text


async def test_a_missing_template_is_a_warning_and_none(gen, tmp_path, caplog):
    missing = str(tmp_path / "none.yaml")
    with caplog.at_level(logging.WARNING, logger=DG.__name__):
        assert await gen._load_comprehensive_dashboard_template(missing) is None
    assert f"Dashboard template not found at {missing}" in caplog.text


async def test_a_broken_template_is_an_error_and_none(gen, tmp_path, caplog):
    path = tmp_path / "bad.yaml"
    path.write_text("views: [unclosed", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger=DG.__name__):
        assert await gen._load_comprehensive_dashboard_template(str(path)) is None
    assert "Failed to load dashboard template" in caplog.text


async def test_generate_without_a_template_raises(gen, tmp_path):
    gen._template_path = str(tmp_path / "none.yaml")
    with pytest.raises(FileNotFoundError, match="Dashboard template not found"):
        await gen.generate_dashboard()


# ── saving and registering ─────────────────────────────────────────────────


async def test_a_registered_dashboard_is_updated_in_place(gen, tmp_path):
    storage = tmp_path / ".storage"
    storage.mkdir()
    registry = storage / "lovelace_dashboards"
    registry.write_text(json.dumps({
        "version": 1, "minor_version": 1, "key": "lovelace_dashboards",
        "data": {"items": [
            {"id": "other", "url_path": "other", "title": "Other"},
            {"id": "sem-next", "url_path": "sem-next", "title": "Old",
             "icon": "mdi:old", "mode": "storage"}]}}), encoding="utf-8")
    config = {"title": "New", "icon": "mdi:new", "views": []}
    assert await gen.save_dashboard(config, "lovelace.sem-next") is True

    items = json.loads(registry.read_text(encoding="utf-8"))["data"]["items"]
    assert items[0] == {"id": "other", "url_path": "other", "title": "Other"}
    assert items[1] == {"id": "sem-next", "url_path": "sem-next", "title": "New",
                        "icon": "mdi:new", "mode": "storage",
                        "require_admin": False, "show_in_sidebar": True}
    saved = json.loads((storage / "lovelace.sem-next").read_text(encoding="utf-8"))
    assert saved["data"]["config"] == config and saved["key"] == "lovelace.sem-next"


async def test_a_dashboard_that_cannot_be_written_is_false(gen, hass, caplog):
    hass.async_add_executor_job = AsyncMock(side_effect=OSError("read-only"))
    with caplog.at_level(logging.ERROR, logger=DG.__name__):
        assert await gen.save_dashboard({"views": []}, "lovelace.sem-next") is False
    assert "Failed to save dashboard: read-only" in caplog.text


async def test_a_registry_that_cannot_be_read_is_false(gen, tmp_path, caplog):
    storage = tmp_path / ".storage"
    storage.mkdir()
    (storage / "lovelace_dashboards").write_text("not json", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger=DG.__name__):
        assert await gen._register_dashboard({"title": "T"}, "lovelace.sem-next") is False
    assert "Failed to register dashboard" in caplog.text


async def test_create_returns_none_when_the_save_fails(gen, hass, tmp_path, monkeypatch):
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE, encoding="utf-8")
    gen._template_path = str(path)
    monkeypatch.setattr(gen, "save_dashboard", AsyncMock(return_value=False))
    assert await gen.create_dashboard(dashboard_path="sem-next") is None
    gen.save_dashboard.assert_awaited_once()
    saved_config, key = gen.save_dashboard.await_args.args
    assert key == "lovelace.sem-next" and saved_config["path"] == "sem-next"


async def test_create_returns_none_when_there_is_no_template(gen, tmp_path, caplog):
    gen._template_path = str(tmp_path / "none.yaml")
    with caplog.at_level(logging.ERROR, logger=DG.__name__):
        assert await gen.create_dashboard() is None
    assert "Failed to create dashboard" in caplog.text
    assert not os.path.exists(tmp_path / ".storage")
