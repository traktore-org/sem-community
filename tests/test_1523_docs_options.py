"""(#1523) Every field of the Configure dialog is in the reference.

Home Assistant's rule ``docs-configuration-parameters``. The list of
fields comes from the code: every ``vol.Optional`` / ``vol.Required`` of
the options flow, plus the two families it builds by name (the Deye time
slots and the PV string names). ``docs/OPTIONS_REFERENCE.md`` has one table
row for each, and no row for a field that is gone.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLOW = (ROOT / "config_flow.py").read_text(encoding="utf-8")
OPTIONS_FLOW = FLOW[FLOW.index("class OptionsFlowHandler"):]
REFERENCE = (ROOT / "docs" / "OPTIONS_REFERENCE.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")

_FIELD = re.compile(r'vol\.(?:Optional|Required)\(\s*\n?\s*"([a-z0-9_]+)"')
_BUILT = re.compile(r'vol\.(?:Optional|Required)\(\s*\n?\s*f"([^"]+)"')
_ROW = re.compile(r"^\| `([a-z0-9_]+)` \| (.+?) \| (.+?) \|$", re.M)
#: The field families the flow builds by name, as the pattern of their keys.
BUILT_FAMILIES = {
    "deye_program_{n}_{kind}": re.compile(r"deye_program_[1-6]_(time|soc|charge)"),
    "pv_name_{slot}": re.compile(r"pv_name_pv[1-6]"),
}


def _labels() -> dict:
    """Field -> its name in the dialog, from ``strings.json``."""
    steps = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))[
        "options"]["step"]
    out: dict = {}
    for step in steps.values():
        pages = [step] + list((step.get("sections") or {}).values())
        for page in pages:
            for key, label in (page.get("data") or {}).items():
                out.setdefault(key, label)
    return out


def _fields() -> set:
    fields = set(_FIELD.findall(OPTIONS_FLOW))
    for key in _labels():
        if any(p.fullmatch(key) for p in BUILT_FAMILIES.values()):
            fields.add(key)
    return fields


def _rows() -> dict:
    rows: dict = {}
    for key, label, what in _ROW.findall(REFERENCE):
        assert key not in rows, f"{key} has two rows"
        rows[key] = (label, what)
    return rows


def test_the_field_list_comes_from_the_flow():
    assert len(set(_FIELD.findall(OPTIONS_FLOW))) >= 150
    # a third family built by name must be added to BUILT_FAMILIES
    assert sorted(set(_BUILT.findall(OPTIONS_FLOW))) == sorted(BUILT_FAMILIES)
    assert len(_fields()) >= 180


def test_every_field_has_a_row():
    missing = sorted(_fields() - set(_rows()))
    assert not missing, missing


def test_no_row_is_for_a_field_the_dialog_does_not_have():
    stale = sorted(set(_rows()) - _fields())
    assert not stale, stale


def test_a_row_is_one_plain_line():
    for key, (label, what) in _rows().items():
        assert 2 <= len(what.split()) <= 30, (key, what)
        assert label.strip(), key


def test_the_row_gives_the_name_the_dialog_shows():
    """The name in the row starts the label of ``strings.json``, so a
    user finds the field by the words on the screen."""
    labels = _labels()
    for key, (label, _what) in _rows().items():
        shown = labels[key]
        assert shown.lower().startswith(label.lower().rstrip(".")[:12]), (
            key, label, shown)


def test_the_user_guide_links_to_the_reference():
    assert "(OPTIONS_REFERENCE.md)" in GUIDE
