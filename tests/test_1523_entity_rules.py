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


# ── icon-translations ──────────────────────────────────────────────────────

#: Entities whose icon the code picks while running, and why it must.
#: Empty: every SEM icon is fixed, so every one is in icons.json.
ICON_SET_IN_CODE: dict[str, str] = {}

#: Entities that show Home Assistant's icon for their kind (the number,
#: select or sensor symbol): they never had an icon of their own, and giving
#: them one now would change what a home sees. May only shrink.
HOME_ASSISTANT_ICON = {
    "binary_sensor": 1, "number": 25, "select": 3, "sensor": 42,
}


def _icons() -> dict:
    import json
    return json.loads((ROOT / "icons.json").read_text(encoding="utf-8"))["entity"]


def _contract() -> dict:
    import json
    return json.loads(CONTRACT.read_text(encoding="utf-8"))


@pytest.mark.parametrize("platform", (*PLATFORMS, "entity"))
def test_no_icon_is_set_in_code(platform):
    tree = ast.parse((ROOT / f"{platform}.py").read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "icon":
            found.append(f"icon= at line {node.value.lineno}")
        elif isinstance(node, ast.Attribute) and node.attr == "_attr_icon":
            found.append(f"_attr_icon at line {node.lineno}")
        elif isinstance(node, ast.Name) and node.id == "_attr_icon":
            found.append(f"_attr_icon at line {node.lineno}")
        elif isinstance(node, ast.FunctionDef) and node.name == "icon":
            found.append(f"def icon at line {node.lineno}")
    assert not found or platform in ICON_SET_IN_CODE, (
        f"{platform}.py: move it to icons.json: {found}")


def test_every_icon_belongs_to_an_entity_sem_builds():
    built: dict[str, set] = {}
    for install in _contract().values():
        for eid, fields in install.items():
            built.setdefault(eid.split(".")[0], set()).add(fields["translation_key"])
    dead = sorted(f"{domain}.{key}" for domain, keys in _icons().items()
                  for key in keys if key not in built.get(domain, set()))
    assert not dead, dead


def test_every_entity_has_an_icon_or_a_stated_reason():
    """From icons.json, or Home Assistant draws the one of its device class,
    or it is counted in HOME_ASSISTANT_ICON."""
    icons = _icons()
    plain: dict[str, set] = {}
    for install in _contract().values():
        for eid, fields in install.items():
            domain, key = eid.split(".")[0], fields["translation_key"]
            in_file = (icons.get(domain) or {}).get(key or "", {}).get("default")
            assert fields["icon"] == in_file, (eid, fields["icon"], in_file)
            if not in_file and not fields["device_class"]:
                plain.setdefault(domain, set()).add(key)
    counts = {domain: len(keys) for domain, keys in plain.items()}
    more = {d: (n, HOME_ASSISTANT_ICON.get(d, 0)) for d, n in counts.items()
            if n > HOME_ASSISTANT_ICON.get(d, 0)}
    assert not more, f"add an icon to icons.json: {more} {plain}"
    fewer = {d: (counts.get(d, 0), n) for d, n in HOME_ASSISTANT_ICON.items()
             if counts.get(d, 0) < n}
    assert not fewer, f"lower HOME_ASSISTANT_ICON: {fewer}"


# ── entity-disabled-by-default ─────────────────────────────────────────────

#: Sensors SEM switches off on a new install (#1523). Each is diagnostic and
#: nothing SEM ships reads it.
OFF_ON_A_NEW_INSTALL = {
    "diag_observer_mode", "energy_tip_category", "ev_taper_trend",
    "export_guard_state", "grid_active_power",
    "predicted_surplus_window",
    "predictor_model_accuracy", "predictor_training_status",
}

#: Diagnostic sensors nothing in SEM reads that stay on all the same: SEM
#: labels them "primary" for a home's own label dashboard (consts/labels.py).
ON_FOR_THE_LABEL_DASHBOARD = {
    "battery_priority_status", "charging_recommendation",
    "night_charging_status", "solar_charging_status",
    # (review) what SEM alone knows; a home's own automation may act on them
    "grid_status", "loads_currently_shed", "tariff_next_cheap_start",
}

_USER_DOCS = ("README.md", "USER_GUIDE.md", "TROUBLESHOOTING.md",
              "KNOWN_LIMITATIONS.md")
_READER_CODE = ("assist_intents.py", "llm.py", "logbook.py", "diagnostics.py",
                "dashboard_generator.py", "features/dashboard_generator.py",
                "coordinator/simulation_job.py", "coordinator/day_tag_store.py",
                "coordinator/energy_calculator.py", "coordinator/wpa_replay.py")


def _word(key: str):
    import re
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(key)}(?![A-Za-z0-9_])")


_TEXTS: dict[str, dict[str, str]] = {}


def _texts() -> dict[str, dict[str, str]]:
    """What SEM shows, documents and runs, read once: cards and dashboard
    files, user docs, and the code (comment lines left out)."""
    if _TEXTS:
        return _TEXTS

    def rel(path: Path) -> str:
        return path.relative_to(ROOT).as_posix()

    card_src = ROOT / "dashboard" / "card" / "src"
    _TEXTS["shown"] = {
        rel(p): p.read_text(encoding="utf-8")
        for p in [*card_src.rglob("*.js"), *(ROOT / "dashboard").glob("*.yaml")]}
    docs = [ROOT / name for name in _USER_DOCS] + sorted(
        p for p in (ROOT / "docs").glob("*.md")
        if not p.name.startswith(("BUG_CLASSES", "AUDIT_")))
    _TEXTS["docs"] = {rel(p): p.read_text(encoding="utf-8")
                      for p in docs if p.exists()}
    _TEXTS["code"] = {}
    for path in ROOT.rglob("*.py"):
        name = rel(path)
        if name.split("/")[0] in ("tests", "tools", "scripts", "graphify-out",
                                  "dashboard"):
            continue
        _TEXTS["code"][name] = "\n".join(
            line for line in path.read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith(("#", '"""', "``")))
    return _TEXTS


def _readers_of(key: str) -> list[str]:
    """Where SEM reads the sensor ``key``: a card or dashboard file that
    names the key, a user doc or any code that names its entity id, or one
    of the modules that look SEM sensors up by key."""
    word, entity = _word(key), _word(f"sem_{key}")
    full = _word(f"sensor.sem_{key}")
    texts = _texts()
    found = [name for name, text in texts["shown"].items()
             if word.search(text) or entity.search(text)]
    found += [name for name, text in texts["docs"].items()
              if entity.search(text) or f"`{key}`" in text]
    for name, text in texts["code"].items():
        if name in _READER_CODE and word.search(text):
            found.append(name)
        elif name != "sensor.py" and full.search(text):
            found.append(name)
    return sorted(set(found))


def test_the_reader_search_finds_a_sensor_that_is_read():
    """The search must be able to say yes."""
    assert any(f.startswith("dashboard/card/src/") for f in _readers_of("charging_state"))
    assert any(f.startswith("dashboard/card/src/")
               for f in _readers_of("battery_capacity_drift_pct"))
    assert any(f.endswith(".md") for f in _readers_of("energy_plan"))
    assert "assist_intents.py" in _readers_of("daily_savings")


def test_the_list_is_the_one_the_sensor_class_uses():
    from custom_components.solar_energy_management.sensor import SEMSolarSensor
    assert set(SEMSolarSensor.DISABLED_BY_DEFAULT) == OFF_ON_A_NEW_INSTALL


@pytest.mark.parametrize("key", sorted(OFF_ON_A_NEW_INSTALL))
def test_a_sensor_that_starts_off_is_diagnostic_and_unread(key):
    fields = _contract()["every_part"][f"sensor.sem_{key}"]
    assert fields["category"] == "diagnostic"
    assert fields["enabled"] is False
    assert _readers_of(key) == [], "something reads it: keep it on"


def test_every_diagnostic_sensor_left_on_has_a_reader():
    """A diagnostic sensor nothing reads belongs in one of the two lists."""
    left_on = set()
    for install in _contract().values():
        for eid, fields in install.items():
            if not eid.startswith("sensor.") or fields["category"] != "diagnostic":
                continue
            if not fields["enabled"]:
                continue
            key = fields["translation_key"] or ""
            if key.startswith("per_charger_"):
                key = key[len("per_charger_"):]     # cards name the bare part
            left_on.add(key)
    unread = {key for key in left_on if not _readers_of(key)}
    assert unread == ON_FOR_THE_LABEL_DASHBOARD, sorted(unread)
