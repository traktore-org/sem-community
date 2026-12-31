"""(#1561) Norwegian is ``nb`` in Home Assistant.

SEM named its Norwegian files ``no``. Home Assistant asks for ``nb``, so
entity names, setup texts and the cards all fell back to English. A file
named after a language Home Assistant does not have is never loaded.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from types import SimpleNamespace

import homeassistant.components.sun as _ha_sun
import pytest

from ..utils import translate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CARD = os.path.join(ROOT, "dashboard", "card")


def _ha_languages() -> set[str]:
    """The language codes Home Assistant itself ships."""
    folder = os.path.join(os.path.dirname(_ha_sun.__file__), "translations")
    return {f[:-5] for f in os.listdir(folder) if f.endswith(".json")}


def _hass(lang: str) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(language=lang))


def test_every_translation_file_is_a_language_home_assistant_has():
    ours = {f[:-5] for f in os.listdir(os.path.join(ROOT, "translations"))
            if f.endswith(".json")}
    assert ours, "no translation files found"
    assert "nb" in ours
    assert not ours - _ha_languages(), (
        f"Home Assistant never loads these: {sorted(ours - _ha_languages())}")


def test_every_card_language_resolves_from_a_home_assistant_language():
    with open(os.path.join(ROOT, "dashboard", "translations.json"), encoding="utf-8") as f:
        tables = set(json.load(f))
    assert "nb" in tables and "no" not in tables
    reachable = {lang.split("-")[0] for lang in _ha_languages()}
    assert not tables - reachable, (
        f"no Home Assistant language reaches: {sorted(tables - reachable)}")
    for table in tables - {"en"}:
        assert os.path.isfile(os.path.join(CARD, f"sem-localize.{table}.js"))
    assert not os.path.exists(os.path.join(CARD, "sem-localize.no.js"))


@pytest.mark.parametrize("lang", ["nb", "nn", "no"])
def test_backend_texts_are_norwegian(lang):
    with open(os.path.join(ROOT, "dashboard", "translations.json"), encoding="utf-8") as f:
        data = json.load(f)
    key = next(k for k, v in data["nb"].items() if v != data["en"].get(k))
    assert translate.get_text(_hass(lang), key, "fallback") == data["nb"][key]


@pytest.mark.parametrize("lang,table", [
    ("de", "de"), ("de-CH", "de"), ("zh-Hans", "zh"), ("pt-BR", "pt"),
    ("en-GB", "en"), ("xx", "en"), ("", "en"),
])
def test_backend_texts_follow_the_base_language(lang, table):
    with open(os.path.join(ROOT, "dashboard", "translations.json"), encoding="utf-8") as f:
        data = json.load(f)
    key = "battery"
    assert translate.get_text(_hass(lang), key, "fallback") == data[table][key]


@pytest.mark.parametrize("lang", ["nb", "nn", "no", "nb-NO"])
def test_the_card_loader_fetches_the_norwegian_file(lang):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = """
const fs = require('fs'), vm = require('vm');
const added = [];
const ctx = {
  window: {}, navigator: { language: process.argv[2] }, console,
  CustomEvent: function () {}, performance: undefined,
  document: {
    currentScript: { src: 'http://ha/x/sem-localize.js?v=1' },
    createElement: () => ({}), dispatchEvent: () => {},
    head: { appendChild: (s) => added.push(s.src) },
    querySelector: () => null, querySelectorAll: () => [],
  },
};
ctx.window.localStorage = undefined;
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
console.log(JSON.stringify(added));
"""
    out = subprocess.run(
        [node, "-e", script, os.path.join(CARD, "sem-localize.js"), lang],
        capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == [
        "http://ha/x/sem-localize.nb.js?v=1"]
