"""#1523 — the coordinator lives in ``entry.runtime_data`` and nowhere else.

SEM used to keep a second copy in ``hass.data[DOMAIN][entry_id]``. Its last
readers (the options dialog and the unload) now read the entry, and the
copy is gone. This file pins both: no reader, and no writer.

Other things SEM keeps under ``hass.data[DOMAIN]`` (the entity sweep's
report, the version) have their own keys and are not counted.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState

ROOT = Path(__file__).resolve().parents[1]

#: A read of the coordinator by entry id, or a walk over every value.
_READ = re.compile(
    r"data\[DOMAIN\]\[[^\]]*entry_id\](?!\s*=[^=])"
    r"|data\.get\(DOMAIN(?:,\s*\{\})?\)\s*\.get\(\s*[\w.]*entry_id"
    r"|data\.get\(DOMAIN\)\s*or\s*\{\}\)\.values\(\)"
)

#: The copy by entry id being written.
_WRITE = re.compile(
    r"data\[DOMAIN\]\[[^\]]*entry_id\]\s*=[^=]"
    r"|data\.setdefault\(DOMAIN,\s*\{\}\)\[[^\]]*entry_id\]\s*=[^=]"
)

_SKIP = ("tests", "tools", "scripts", "graphify-out", "dashboard", "docs")


def _found(pattern: re.Pattern) -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in _SKIP:
            continue
        text = path.read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            found.setdefault(rel.as_posix(), []).append(line)
    return found


def test_the_pattern_finds_each_way_of_reading():
    assert _READ.search("c = hass.data[DOMAIN][entry.entry_id]")
    assert _READ.search("c = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)")
    assert _READ.search("c = hass.data.get(DOMAIN, {}).get(\n    self.config_entry.entry_id)")
    assert _READ.search("for obj in (hass.data.get(DOMAIN) or {}).values():")
    # writing the copy and clearing it are not reads
    assert not _READ.search("hass.data[DOMAIN][entry.entry_id] = coordinator")
    assert not _READ.search("hass.data[DOMAIN].pop(entry.entry_id, None)")
    assert not _READ.search('hass.data.get(DOMAIN, {}).get("_manifest_version")')


def test_the_pattern_finds_each_way_of_writing():
    assert _WRITE.search("hass.data[DOMAIN][entry.entry_id] = coordinator")
    assert _WRITE.search(
        "hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator")
    assert not _WRITE.search("if hass.data[DOMAIN][entry.entry_id] == x:")
    assert not _WRITE.search(
        "hass.data.setdefault(DOMAIN, {}).setdefault(_KEY, {})")


def test_nothing_reads_a_second_copy():
    found = _found(_READ)
    assert not found, (
        f"read entry.runtime_data instead of hass.data[DOMAIN]: {found}")


def test_nothing_writes_a_second_copy():
    found = _found(_WRITE)
    assert not found, (
        f"the coordinator is kept in entry.runtime_data only: {found}")


def test_setup_puts_the_coordinator_on_the_entry():
    source = (ROOT / "__init__.py").read_text(encoding="utf-8")
    setup = source[source.index("async def async_setup_entry("):]
    assert "entry.runtime_data = coordinator" in setup


def test_the_checklist_says_done():
    text = (ROOT / "quality_scale.yaml").read_text(encoding="utf-8")
    assert re.search(r"^  runtime-data: done$", text, re.M)


def test_every_platform_takes_the_coordinator_from_the_entry():
    for platform in ("sensor", "binary_sensor", "number", "switch", "select",
                     "button", "time"):
        source = (ROOT / f"{platform}.py").read_text(encoding="utf-8")
        setup = source[source.index("async def async_setup_entry("):]
        assert "entry.runtime_data" in setup[:1500], platform


@pytest.mark.parametrize("state, holds, expected", [
    (ConfigEntryState.LOADED, True, True),
    (ConfigEntryState.NOT_LOADED, False, False),
    # a setup that failed after the coordinator was made still holds it
    (ConfigEntryState.SETUP_RETRY, True, False),
    (ConfigEntryState.SETUP_ERROR, True, False),
    (ConfigEntryState.LOADED, False, False),
])
def test_the_options_dialog_reads_a_running_entry_only(state, holds, expected):
    """The dialog's pages that ask the coordinator (battery pages, PV
    names) read "SEM is not running" for any entry that is not loaded."""
    from custom_components.solar_energy_management.config_flow import (
        _running_coordinator,
    )
    coordinator = object()
    entry = SimpleNamespace(state=state)
    if holds:
        entry.runtime_data = coordinator
    assert _running_coordinator(entry) is (coordinator if expected else None)
