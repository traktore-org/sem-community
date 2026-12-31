"""(arch audit, batch 2) The grid sign lives in the sensor reader.

CLAUDE.md: sign handling is the reader's per-platform autodetect, never
negated elsewhere. The coordinator's balance heal (#690) used to flip the
reader's private ``_grid_sign_inverted`` / ``_grid_sign_detected`` itself;
now it asks the reader to flip and to put the flip back.
"""
from __future__ import annotations

import ast
from pathlib import Path

from custom_components.solar_energy_management.coordinator.sensor_reader import SensorReader

PKG = Path(__file__).resolve().parents[1]
SIGN_FIELDS = {"_grid_sign_inverted", "_grid_sign_detected"}


def _outside_writes():
    hits = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("tests/") or rel == "coordinator/sensor_reader.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            for t in targets:
                if isinstance(t, ast.Attribute) and t.attr in SIGN_FIELDS:
                    hits.append(f"{rel}:{node.lineno}")
    return hits


def test_nothing_outside_the_reader_writes_its_sign_fields():
    assert _outside_writes() == []


def _reader():
    r = SensorReader.__new__(SensorReader)
    r._grid_sign_inverted = False
    r._grid_sign_detected = False
    return r


def test_flip_and_revert_put_the_lock_back():
    r = _reader()
    before = r.flip_learned_grid_sign()
    assert before is False
    assert r._grid_sign_inverted is True and r._grid_sign_detected is True
    r.revert_learned_grid_sign(before)
    assert r._grid_sign_inverted is False and r._grid_sign_detected is False
    assert r.grid_sign_negated is False
