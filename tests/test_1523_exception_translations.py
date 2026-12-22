"""(#1523) Every error SEM raises towards the user has a translation.

Home Assistant's rule ``exception-translations``: an error the user can see
carries a ``translation_key``, and its text is in ``strings.json`` under
``exceptions`` and in every language file. Five were raised with an English
sentence only: one action error, three setup errors and the failed update.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
#: The errors Home Assistant shows to a user: in a dialog, on the
#: integration's card or in the log of a failed action.
USER_ERRORS = {
    "ServiceValidationError", "HomeAssistantError", "ConfigEntryNotReady",
    "ConfigEntryError", "ConfigEntryAuthFailed", "PlatformNotReady",
    "UpdateFailed",
}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def _production_files() -> list:
    return [p for p in sorted(ROOT.rglob("*.py"))
            if not set(p.relative_to(ROOT).parts)
            & {"tests", "scripts", "tools", "node_modules", ".git"}]


def _raises() -> list:
    """(file, line, class, keywords) of every user error raised."""
    found = []
    for path in _production_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Raise) or not isinstance(node.exc, ast.Call):
                continue
            func = node.exc.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name in USER_ERRORS:
                found.append((str(path.relative_to(ROOT)), node.lineno, name,
                              {kw.arg: kw.value for kw in node.exc.keywords}))
    return found


def _texts(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["exceptions"]


STRINGS = _texts(ROOT / "strings.json")
LANGUAGES = sorted((ROOT / "translations").glob("*.json"))


def test_the_scan_finds_the_raises():
    raises = _raises()
    assert len(raises) >= 60
    assert {name for _f, _l, name, _k in raises} >= {
        "ServiceValidationError", "HomeAssistantError", "ConfigEntryNotReady",
        "UpdateFailed"}


def test_every_user_error_has_a_translation_key():
    bare = [f"{file}:{line} {name}" for file, line, name, kw in _raises()
            if "translation_key" not in kw or "translation_domain" not in kw]
    assert not bare, bare


def test_every_key_raised_has_a_text():
    for file, line, _name, kw in _raises():
        key = kw["translation_key"]
        assert isinstance(key, ast.Constant), f"{file}:{line}"
        assert key.value in STRINGS, f"{file}:{line} {key.value}"


def test_a_raise_gives_the_placeholders_its_text_names():
    for file, line, _name, kw in _raises():
        wanted = set(_PLACEHOLDER.findall(
            STRINGS[kw["translation_key"].value]["message"]))
        given = kw.get("translation_placeholders")
        if isinstance(given, ast.Dict):
            names = {k.value for k in given.keys if isinstance(k, ast.Constant)}
            assert names == wanted, f"{file}:{line} {names} != {wanted}"
        elif given is None:
            assert not wanted, f"{file}:{line} gives none of {wanted}"


def test_there_are_sixteen_languages():
    assert len(LANGUAGES) == 16


@pytest.mark.parametrize("path", LANGUAGES, ids=lambda p: p.stem)
def test_every_language_has_every_text_with_the_same_placeholders(path):
    texts = _texts(path)
    assert set(texts) == set(STRINGS)
    for key, entry in STRINGS.items():
        message = texts[key]["message"]
        assert message.strip(), key
        assert set(_PLACEHOLDER.findall(message)) == set(
            _PLACEHOLDER.findall(entry["message"])), key


@pytest.mark.parametrize("key", [
    "plan_override_refused", "setup_failed", "setup_no_first_data",
    "update_failed", "entry_not_loaded"])
def test_the_new_texts_are_short_and_english_reads_the_same(key):
    assert len(STRINGS[key]["message"].split()) <= 20
    # Home Assistant shows a custom integration's translations/en.json
    assert _texts(ROOT / "translations" / "en.json")[key] == STRINGS[key]
