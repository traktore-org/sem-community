"""(#1463, #1462) The architecture doc lists every production module.

The audit of 03.12.2026 found "Coordinator Module Structure" naming about 35
of 115 coordinator files, without the planner. A list that is never checked
drifts the day it is written. This test reads the section and the file tree:
every module under ``coordinator/``, ``features/`` and ``devices/`` must be
listed, and every listed file must exist. Filesystem and markdown only.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "ARCHITECTURE.md"
PACKAGES = ("coordinator", "features", "devices")
SECTION = "## Coordinator Module Structure"
PATH = re.compile(r"`((?:coordinator|features|devices)/[\w/]+\.py)`")


def _section() -> str:
    text = DOC.read_text(encoding="utf-8")
    start = text.index(SECTION)
    rest = text[start + len(SECTION):]
    end = re.search(r"^## ", rest, flags=re.M)
    return rest[: end.start()] if end else rest


def _listed() -> set[str]:
    return set(PATH.findall(_section()))


def _real() -> set[str]:
    found = set()
    for pkg in PACKAGES:
        for path in (ROOT / pkg).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if rel == f"{pkg}/__init__.py":  # a package's own init owns nothing
                continue
            found.add(rel)
    return found


def test_the_section_exists_and_lists_modules():
    assert len(_listed()) > 100


def test_every_module_is_in_the_doc():
    missing = sorted(_real() - _listed())
    assert not missing, (
        "add these modules to docs/ARCHITECTURE.md "
        f"'{SECTION}', in the layer they belong to: {missing}")


def test_every_listed_module_exists():
    gone = sorted(p for p in _listed() if not (ROOT / p).is_file())
    assert not gone, f"docs/ARCHITECTURE.md lists files that do not exist: {gone}"


def test_a_missing_module_is_caught():
    """The check is not empty: a module the doc does not name fails it."""
    real = _real() | {"coordinator/not_in_the_doc.py"}
    assert sorted(real - _listed()) == ["coordinator/not_in_the_doc.py"]
