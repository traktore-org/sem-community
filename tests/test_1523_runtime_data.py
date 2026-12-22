"""#1523 — the coordinator is read from ``entry.runtime_data``.

SEM also keeps it in ``hass.data[DOMAIN][entry_id]``. That second copy can
go when nothing reads it. This file counts the readers that are left, per
file; the count may only go down. At zero, remove the copy
(``hass.data[DOMAIN][entry.entry_id] = coordinator`` in ``__init__.py``)
and set ``runtime-data`` to ``done`` in ``quality_scale.yaml``.

Other things SEM keeps under ``hass.data[DOMAIN]`` (the entity sweep's
report, the version) have their own keys and are not counted.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: A read of the coordinator by entry id, or a walk over every value.
_READ = re.compile(
    r"data\[DOMAIN\]\[[^\]]*entry_id\](?!\s*=[^=])"
    r"|data\.get\(DOMAIN(?:,\s*\{\})?\)\s*\.get\(\s*[\w.]*entry_id"
    r"|data\.get\(DOMAIN\)\s*or\s*\{\}\)\.values\(\)"
)

#: Readers left on 22.12.2026, in files another change owns.
ALLOWED = {
    "config_flow.py": 4,     # PV string names (2), the charger menu, reconfigure
    "__init__.py": 1,        # async_unload_entry
}

_SKIP = ("tests", "tools", "scripts", "graphify-out", "dashboard", "docs")


def _readers() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in _SKIP:
            continue
        text = path.read_text(encoding="utf-8")
        for match in _READ.finditer(text):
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


def test_no_new_reader_of_the_second_copy():
    found = _readers()
    more = {name: lines for name, lines in found.items()
            if len(lines) > ALLOWED.get(name, 0)}
    assert not more, (
        f"read entry.runtime_data instead of hass.data[DOMAIN]: {more}")


def test_the_allowed_count_follows_the_code_down():
    """A reader that went must leave this list too, so it cannot come back."""
    found = _readers()
    stale = {name: (allowed, len(found.get(name, [])))
             for name, allowed in ALLOWED.items()
             if len(found.get(name, [])) < allowed}
    assert not stale, f"lower ALLOWED to the count found: {stale}"


def test_every_platform_takes_the_coordinator_from_the_entry():
    for platform in ("sensor", "binary_sensor", "number", "switch", "select",
                     "button", "time"):
        source = (ROOT / f"{platform}.py").read_text(encoding="utf-8")
        setup = source[source.index("async def async_setup_entry("):]
        assert "entry.runtime_data" in setup[:1500], platform
