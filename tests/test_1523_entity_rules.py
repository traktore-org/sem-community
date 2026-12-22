"""#1523 — Home Assistant's quality rules about entities, kept true.

One small check per rule SEM meets, so a later change cannot quietly undo
it. The entity list itself is in ``test_1523_entity_contract.py``.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = ("sensor", "binary_sensor", "number", "switch", "select",
             "button", "time")


def _tree(platform: str) -> ast.Module:
    return ast.parse((ROOT / f"{platform}.py").read_text(encoding="utf-8"))


# ── parallel-updates ───────────────────────────────────────────────────────

@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_platform_sets_parallel_updates(platform):
    """The coordinator does all the reading, so no platform limits itself."""
    values = [
        node.value.value for node in _tree(platform).body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "PARALLEL_UPDATES"
                for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    assert values == [0], f"{platform}.py: PARALLEL_UPDATES = {values}"


def test_the_platform_list_is_the_one_sem_loads():
    from custom_components.solar_energy_management import PLATFORMS as loaded
    assert sorted(str(getattr(p, "value", p)) for p in loaded) == sorted(PLATFORMS)


# ── common-modules ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_entity_class_uses_the_shared_base(platform):
    """A class that extends CoordinatorEntity on its own would repeat the
    device, the name rule and the entity id."""
    classes = [node for node in _tree(platform).body
               if isinstance(node, ast.ClassDef)
               and any("Entity" in ast.unparse(b) or "Sensor" in ast.unparse(b)
                       for b in node.bases)]
    assert classes, platform
    for node in classes:
        bases = [ast.unparse(b) for b in node.bases]
        assert bases[0] == "SEMEntity", f"{platform}.{node.name}: {bases}"
        own = {t.id for stmt in node.body if isinstance(stmt, ast.Assign)
               for t in stmt.targets if isinstance(t, ast.Name)}
        assert "_platform_domain" in own, f"{platform}.{node.name}"
        value = next(stmt.value.value for stmt in node.body
                     if isinstance(stmt, ast.Assign)
                     and any(isinstance(t, ast.Name) and t.id == "_platform_domain"
                             for t in stmt.targets))
        assert value == platform, f"{platform}.{node.name} says {value!r}"
