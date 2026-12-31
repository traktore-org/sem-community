"""A field production reads must exist somewhere in production (#1459).

The forecast incident (02.12.2026): ``getattr(reader, "available", False)``
read a field the real ``ForecastReader`` never had. Only the test fakes set
it, so 40 tests passed while every real install saw "no forecast". A ruflo
review (03.12.2026) found five more of the same shape.

This guard: every name production reads with ``getattr(x, "<name>", ...)``
or ``hasattr(x, "<name>")`` must be WRITTEN or DEFINED somewhere in
production (an attribute assignment, a method or function, a class or
dataclass field, a constructor keyword, a ``setattr`` with that name) or be
a field of a Home Assistant / stdlib object SEM reads. What is left is the
baseline below: it may only shrink (``ratchet_guard``).
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = Path(__file__).with_name("fake_only_attributes_baseline.json")
SKIP_DIRS = {"tests", "scripts", "tools", "dashboard", "node_modules",
             "graphify-out", ".github", ".git", "docs", "__pycache__"}


def _production_files(root: Path = ROOT):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            continue
        yield p


def _call_name(call: ast.Call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")


def _is_setattr(n) -> bool:
    return isinstance(n, ast.Call) and _call_name(n) in ("setattr", "__setattr__")


def _setter_params(tree) -> dict:
    """Helpers that set an attribute NAMED by one of their parameters
    (``def _set(obj, name, v): setattr(obj, name, v)``): name → arg index."""
    out = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = [a.arg for a in fn.args.args]
        for n in ast.walk(fn):
            if _is_setattr(n):
                args = n.args[1:] if _call_name(n) == "__setattr__" and len(n.args) >= 3 else n.args
                if len(args) >= 2 and isinstance(args[1], ast.Name) and args[1].id in params:
                    out[fn.name] = params.index(args[1].id)
    return out


def scan(sources) -> tuple[set, set]:
    """(names read softly, names written or defined) over the sources."""
    trees = []
    for src in sources:
        try:
            trees.append(ast.parse(src))
        except SyntaxError:
            continue
    setters = {}
    for t in trees:
        setters.update(_setter_params(t))
    read, defined = set(), set()
    for tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                name = _call_name(n)
                if isinstance(n.func, ast.Name) and name in ("getattr", "hasattr") \
                        and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant) \
                        and isinstance(n.args[1].value, str):
                    read.add(n.args[1].value)
                args = list(n.args)
                if _is_setattr(n) and name == "__setattr__" and len(args) >= 3:
                    args = args[1:]
                if _is_setattr(n) and len(args) >= 2 and isinstance(args[1], ast.Constant):
                    defined.add(args[1].value)
                idx = setters.get(name)
                if idx is not None and len(n.args) > idx \
                        and isinstance(n.args[idx], ast.Constant) \
                        and isinstance(n.args[idx].value, str):
                    defined.add(n.args[idx].value)
                defined.update(k.arg for k in n.keywords if k.arg)
            if isinstance(n, ast.For) and isinstance(n.target, ast.Name) \
                    and isinstance(n.iter, (ast.Tuple, ast.List)) \
                    and any(_is_setattr(c) for c in ast.walk(n)):
                defined.update(e.value for e in n.iter.elts
                               if isinstance(e, ast.Constant) and isinstance(e.value, str))
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store):
                defined.add(n.attr)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.add(n.name)
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                defined.add(n.target.id)
            if isinstance(n, ast.Assign):
                defined.update(t.id for t in n.targets if isinstance(t, ast.Name))
    return read, defined


def _external_names() -> set:
    """Fields of the Home Assistant and stdlib objects SEM reads softly."""
    names: set = set()
    mods = []
    try:
        from homeassistant.core import State, HomeAssistant, ServiceCall, Context, Event
        from homeassistant.config_entries import ConfigEntry
        from homeassistant.helpers import entity_registry as er, device_registry as dr
        from homeassistant.helpers.entity import Entity
        mods += [State, HomeAssistant, ServiceCall, Context, Event, ConfigEntry,
                 er.RegistryEntry, dr.DeviceEntry, Entity]
    except ImportError:  # pragma: no cover - the HA test venv always has it
        pass
    import datetime
    import enum
    import logging
    mods += [datetime.datetime, datetime.date, datetime.timedelta, enum.Enum,
             logging.Logger, dict, list, str, float, Path, BaseException]
    for cls in mods:
        names.update(dir(cls))
        for attr in ("__attrs_attrs__", "__dataclass_fields__"):
            fields = getattr(cls, attr, None)
            if fields:
                names.update(getattr(f, "name", f) for f in fields)
    return names


def _leftovers() -> list:
    read, defined = scan(p.read_text(encoding="utf-8") for p in _production_files())
    return sorted(read - defined - _external_names())


def test_no_new_field_that_only_a_fake_could_answer():
    base = set(json.loads(BASELINE.read_text())["names"])
    new = sorted(set(_leftovers()) - base)
    assert not new, (
        "production reads a field that nothing in production writes or "
        "defines, so only a test fake can answer it (the forecast "
        f"incident, 02.12.2026): {new}. Read the real field, or write it.")


def test_the_baseline_describes_today():
    base = sorted(json.loads(BASELINE.read_text())["names"])
    gone = sorted(set(base) - set(_leftovers()))
    assert not gone, (
        f"these names are no longer fake-only — shrink the baseline: {gone}")


def test_the_baseline_only_shrinks():
    from .ratchet_guard import assert_not_loosened
    assert_not_loosened(BASELINE, lambda d: len(d["names"]), "fake-only attributes")


def test_a_name_set_through_a_setter_helper_counts():
    read, defined = scan([
        "def _set(obj, name, value):\n    setattr(obj, name, value)\n",
        "def go(a):\n    _set(a, '_floor_held', True)\n    return getattr(a, '_floor_held', False)\n",
    ])
    assert "_floor_held" in defined


def test_a_seeded_fake_only_read_is_caught():
    read, defined = scan([
        "class Reader:\n    def __init__(self):\n        self.forecast_data = None\n",
        "def use(r):\n    return getattr(r, 'available', False)\n",
    ])
    assert "available" in read - defined
    read, defined = scan([
        "class Reader:\n    def __init__(self):\n        self.available = True\n",
        "def use(r):\n    return getattr(r, 'available', False)\n",
    ])
    assert "available" not in read - defined
