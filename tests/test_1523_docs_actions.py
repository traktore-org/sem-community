"""(#1523) Every action is described for users, with its fields.

Home Assistant's rule ``docs-actions``. ``services.yaml`` is the list of
actions; the "Actions" section of the user guide has one table row for each:
its name, what it does, its fields. A new action without a row fails here,
and so does a row for an action or a field that is gone.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "docs" / "USER_GUIDE.md").read_text(encoding="utf-8")
SERVICES = yaml.safe_load((ROOT / "services.yaml").read_text(encoding="utf-8"))

_ROW = re.compile(r"^\| `([a-z_]+)` \| (.+?) \| (.+?) \|$", re.M)
_NAME = re.compile(r"`([a-z_]+)`")


def _section() -> str:
    start = GUIDE.index("\n## Actions\n")
    return GUIDE[start:GUIDE.index("\n## ", start + 1)]


def _rows() -> dict:
    rows: dict = {}
    for name, what, fields in _ROW.findall(_section()):
        assert name not in rows, f"{name} has two rows"
        rows[name] = (what, set(_NAME.findall(fields)))
    return rows


def test_the_guide_has_the_section_and_links_to_it():
    assert "(#actions)" in GUIDE
    assert len(SERVICES) >= 20


def test_every_action_has_one_row_and_no_row_is_left_over():
    assert sorted(_rows()) == sorted(SERVICES)


@pytest.mark.parametrize("action", sorted(SERVICES))
def test_the_row_names_the_fields_of_the_action(action):
    what, fields = _rows()[action]
    assert fields == set(SERVICES[action].get("fields") or {}), action
    # one plain sentence or two, not a copy of the developer text
    assert 3 <= len(what.split()) <= 35, what


def test_the_section_says_what_a_failed_action_answers():
    assert "answers with an error" in _section()
