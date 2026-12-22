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


# ── entity-device-class ────────────────────────────────────────────────────

CONTRACT = Path(__file__).resolve().parent / "fixtures" / "1523_entity_contract.json"

#: Sensors with an energy unit that take no device class, and why. "energy"
#: allows a counter only, and each of these goes up and down; changing its
#: state class would change its long-term statistics.
NO_DEVICE_CLASS_FITS = {
    "sensor.sem_battery_scheduler_deficit_kwh": "energy still missing tonight; not stored",
    "sensor.sem_forecast_corrected_today": "a forecast",
    "sensor.sem_forecast_surplus_kwh": "a forecast",
}


def _built_sensors() -> dict:
    import json
    saved = json.loads(CONTRACT.read_text(encoding="utf-8"))
    return {eid: fields for install in saved.values()
            for eid, fields in install.items() if eid.startswith("sensor.")}


def test_a_sensor_with_an_energy_or_time_unit_has_a_device_class():
    from homeassistant.const import UnitOfEnergy, UnitOfTime
    units = {u.value for u in UnitOfEnergy} | {u.value for u in UnitOfTime}
    without = sorted(eid for eid, f in _built_sensors().items()
                     if f["unit"] in units and not f["device_class"])
    assert without == sorted(NO_DEVICE_CLASS_FITS), without


def test_each_device_class_fits_its_unit_and_state_class():
    """Home Assistant's own tables: a wrong pair logs a warning at every
    start, and statistics may stop."""
    from homeassistant.components.sensor.const import (
        DEVICE_CLASS_STATE_CLASSES, DEVICE_CLASS_UNITS,
    )
    wrong = []
    for eid, f in sorted(_built_sensors().items()):
        device_class = f["device_class"]
        if not device_class:
            continue
        classes = DEVICE_CLASS_STATE_CLASSES.get(device_class)
        if f["state_class"] and classes is not None and f["state_class"] not in classes:
            wrong.append((eid, device_class, "state class", f["state_class"]))
        units = DEVICE_CLASS_UNITS.get(device_class)
        if units is not None and f["unit"] not in units:
            wrong.append((eid, device_class, "unit", f["unit"]))
    assert not wrong, wrong
