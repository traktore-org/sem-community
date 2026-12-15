"""(#1381, charger owner S0) Every call site that can command a charger, counted.

The charger-owner map (``docs/ARCHITECTURE.md``, "Charger command owner")
found 16 code paths that can change what a charger does. Three of them
bypassed the decision chain and the reconciler, and each time one more path
was added, a fix on one side opened a gap on the other (#1381, #1402,
#1403, #1407, #1412).

This test lists every reference to a charger-commanding verb anywhere in
the integration package (calls, bound methods kept in a name, ``getattr``
by string), by ``file::function::verb``. The list is a shrink-only
baseline: a NEW site fails here until it is either moved behind the owner or
declared on purpose (``tests/charger_writer_inventory_baseline.json.loosen``,
the repo's ratchet rule, #1304). Moving a site behind the owner removes it
from the list, and the baseline shrinks with it.
"""
from __future__ import annotations

import ast
import json
import pathlib
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "charger_writer_inventory_baseline.json"
EXT_BASELINE = ROOT / "tests" / "charger_writer_inventory_ext_baseline.json"

#: Verbs that reach a charger: the one seam, the adapter verbs below it, the
#: device's own writes, and a raw service call.
VERBS = frozenset({
    "send", "switch_phases", "_send_phase_shape",
    "_set_current", "start_session", "stop_session", "park_off",
    "arm_failsafe", "arm_failsafe_off", "release_to_user", "async_call",
    # (#1362) a service call that waits for its answer: the call sites
    # moved behind it are still counted, under its name
    "async_call_answered",
})
#: (#1362) verbs called as a bare function, counted in every scan
BARE_VERBS = frozenset({"async_call_answered"})

#: (#1460) The adapter verbs below the reconciler, and ``actuate`` itself.
#: The first list named verbs that do not exist (``command_start``,
#: ``command_stop``, ``command_set_current``, ``press_resume``) and missed
#: the real ones, so a second caller of ``actuate`` — the night-gate police
#: pass that dropped the yield — was invisible here. Counted in their own
#: baseline, so the first one is not loosened.
ADAPTER_VERBS = frozenset({
    "command_current", "command_idle", "command_max", "command_disable",
    "command_park_off", "ensure_enabled", "actuate",
})
ADAPTER_BASELINE = ROOT / "tests" / "charger_writer_inventory_adapter_baseline.json"


#: (2.3.0 review) Writers the first list could not see: the entity-object
#: verbs (``entity.async_turn_off()``, ``async_set_native_value``,
#: ``async_select_option``, ``async_press``) and the service helper that
#: takes a config dict. Counted in their own baseline, so the first one is
#: not loosened — a NEW site fails here the same way.
EXT_VERBS = frozenset({
    "async_call_from_config", "async_turn_on", "async_turn_off",
    "async_set_native_value", "async_select_option", "async_press",
    "async_set_value",
})
#: ``getattr(hass.services, <not a plain string>)`` — a service call whose
#: name is built at run time. Counted under this one verb.
DYNAMIC = "getattr(services,<dynamic>)"


#: Folders that are not the integration: tests, tooling, generated cards.
EXCLUDE_DIRS = frozenset({"tests", "tools", "scripts", "dashboard", "docs",
                          "node_modules", "graphify-out", "__pycache__",
                          ".git", ".github", "tmp"})


def charger_path_files() -> list[pathlib.Path]:
    """Every Python file of the integration package. The exclusions are the
    folders above, named — not a list of the files that happened to write
    to a charger when this test was written (review: switch.py, button.py,
    shed_ledger.py and load_device_discovery.py were missed that way)."""
    out = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts and rel.parts[0] in EXCLUDE_DIRS:
            continue
        if any(part in EXCLUDE_DIRS for part in rel.parts[:-1]):
            continue
        out.append(path)
    return out


def _const_str(node):
    """The string a constant or a ``"a" + "b"`` folds to, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _const_str(node.left), _const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _is_services(node) -> bool:
    """``hass.services`` / ``self.hass.services`` / a name ``services``."""
    return (isinstance(node, ast.Attribute) and node.attr == "services") or (
        isinstance(node, ast.Name) and node.id == "services")


def sites(verbs=None, dynamic: bool = False, names: bool = False) -> Counter:
    """``{"file::function::verb": count}`` for every REFERENCE to a verb —
    a call, a bound method kept in a name (``fn = dev.send``), or a
    ``getattr(x, "send")`` (also ``"sen" + "d"``) — not only a direct call.
    ``dynamic`` also counts ``getattr(hass.services, <built at run time>)``."""
    verbs = VERBS if verbs is None else verbs
    out: Counter = Counter()
    for path in charger_path_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owner: dict[int, str] = {}
        for scope in ast.walk(tree):
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(scope):
                    owner.setdefault(id(node), scope.name)
        rel = path.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            verb = None
            if isinstance(node, ast.Attribute) and node.attr in verbs \
                    and isinstance(node.ctx, ast.Load):
                verb = node.attr
            elif (isinstance(node, ast.Name) and node.id in verbs
                  and (names or node.id in BARE_VERBS)
                  and isinstance(node.ctx, ast.Load)):
                # (#1460) a bare function such as ``actuate(...)``
                verb = node.id
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == "getattr" and len(node.args) >= 2):
                name = _const_str(node.args[1])
                if name in verbs:
                    verb = name
                elif dynamic and name is None and _is_services(node.args[0]):
                    verb = DYNAMIC
            if verb:
                fn = owner.get(id(node), "<module>")
                out[f"{rel}::{fn}::{verb}"] += 1
    return out


def ext_sites() -> Counter:
    return sites(EXT_VERBS, dynamic=True)


def adapter_sites() -> Counter:
    return sites(ADAPTER_VERBS, names=True)


def _baseline() -> dict:
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_no_new_charger_writer_site():
    """A call site not in the baseline, or one more call at a known site,
    is a new way to command a charger. Put it behind the owner, or declare
    it in the baseline with an issue."""
    known = _baseline()["sites"]
    grown = {k: v for k, v in sites().items() if v > known.get(k, 0)}
    assert not grown, (
        "new charger-commanding call sites (file::function::verb → count): "
        f"{grown}. Route them through the charger owner, or add them to "
        "tests/charger_writer_inventory_baseline.json with a "
        "RATCHET-LOOSENED declaration.")


def test_baseline_total_matches_its_sites():
    data = _baseline()
    assert data["total"] == sum(data["sites"].values())


def test_baseline_is_not_stale():
    """A site that is gone must leave the baseline too, so the count only
    ever shrinks to the truth."""
    live = sites()
    stale = {k: v for k, v in _baseline()["sites"].items() if live.get(k, 0) < v}
    assert not stale, (
        f"baseline lists sites the code no longer has: {stale}. "
        "Shrink tests/charger_writer_inventory_baseline.json.")


def test_baseline_only_shrinks():
    from .ratchet_guard import assert_not_loosened
    assert_not_loosened(BASELINE, lambda d: d["total"], "charger writer inventory")


if __name__ == "__main__":  # regenerate: python tests/test_charger_writer_inventory.py
    s = sites()
    BASELINE.write_text(json.dumps(
        {"total": sum(s.values()), "sites": dict(sorted(s.items()))},
        indent=1) + "\n", encoding="utf-8")
    print(f"{sum(s.values())} sites written")
    e = ext_sites()
    EXT_BASELINE.write_text(json.dumps(
        {"total": sum(e.values()), "sites": dict(sorted(e.items()))},
        indent=1) + "\n", encoding="utf-8")
    print(f"{sum(e.values())} extended sites written")
    a = adapter_sites()
    ADAPTER_BASELINE.write_text(json.dumps(
        {"total": sum(a.values()), "sites": dict(sorted(a.items()))},
        indent=1) + "\n", encoding="utf-8")
    print(f"{sum(a.values())} adapter sites written")


def test_the_scan_covers_the_files_the_first_list_missed():
    scanned = {p.relative_to(ROOT).as_posix() for p in charger_path_files()}
    for rel in ("switch.py", "button.py", "features/shed_ledger.py",
                "features/load_device_discovery.py", "devices/base.py",
                "coordinator/guard_hand_back.py"):
        assert rel in scanned, rel
    assert not any(p.startswith("tests/") for p in scanned)


def test_an_aliased_or_named_write_is_seen(tmp_path, monkeypatch):
    src = tmp_path / "mod.py"
    src.write_text(
        "async def f(dev):\n"
        "    fn = dev.send\n"
        "    await fn('switch', 'turn_on', {})\n"
        "    g = getattr(dev, 'send')\n"
        "    await g('switch', 'turn_off', {})\n")
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setitem(globals(), "charger_path_files", lambda: [src])
    assert sites() == {"mod.py::f::send": 2}


# ── (2.3.0 review) the writers the first list could not see ──

def _ext_baseline() -> dict:
    return json.loads(EXT_BASELINE.read_text(encoding="utf-8"))


def test_no_new_extended_writer_site():
    """An entity-object write, a ``*_from_config`` call or a run-time built
    service name that is not in the extended baseline is a new way to
    command a charger. Put it behind the owner."""
    known = _ext_baseline()["sites"]
    grown = {k: v for k, v in ext_sites().items() if v > known.get(k, 0)}
    assert not grown, (
        f"new extended charger-commanding call sites: {grown}. Route them "
        "through the charger owner, or add them to the extended baseline "
        "with a RATCHET-LOOSENED declaration.")


def test_extended_baseline_is_not_stale():
    live = ext_sites()
    stale = {k: v for k, v in _ext_baseline()["sites"].items()
             if live.get(k, 0) < v}
    assert not stale, f"the extended baseline lists sites that are gone: {stale}"


def test_extended_baseline_total_matches_its_sites():
    data = _ext_baseline()
    assert data["total"] == sum(data["sites"].values())


def test_extended_baseline_only_shrinks():
    from .ratchet_guard import assert_not_loosened
    assert_not_loosened(EXT_BASELINE, lambda d: d["total"],
                        "extended charger writer inventory")


def _seed(tmp_path, monkeypatch, body: str):
    src = tmp_path / "mod.py"
    src.write_text(body)
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setitem(globals(), "charger_path_files", lambda: [src])


def test_the_helper_that_takes_a_config_dict_is_seen(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch,
          "from homeassistant.helpers import service\n"
          "async def f(hass, cfg):\n"
          "    await service.async_call_from_config(hass, cfg)\n")
    assert ext_sites() == {"mod.py::f::async_call_from_config": 1}


def test_an_entity_object_write_is_seen(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch,
          "async def f(entity, number, select):\n"
          "    await entity.async_turn_off()\n"
          "    await number.async_set_native_value(0)\n"
          "    await select.async_select_option('off')\n")
    assert ext_sites() == {
        "mod.py::f::async_turn_off": 1,
        "mod.py::f::async_set_native_value": 1,
        "mod.py::f::async_select_option": 1}


def test_a_service_call_named_at_run_time_is_seen(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch,
          "async def f(hass, name):\n"
          "    call = getattr(hass.services, name)\n"
          "    await call('switch', 'turn_off', {})\n"
          "    call2 = getattr(hass.services, 'async' + '_call')\n"
          "    await call2('switch', 'turn_off', {})\n")
    assert ext_sites() == {f"mod.py::f::{DYNAMIC}": 1}
    # the folded name is a plain async_call, which the main inventory counts
    assert sites() == {"mod.py::f::async_call": 1}


# ── (#1460) the adapter verbs and the yield on every actuate() call ──

def _adapter_baseline() -> dict:
    return json.loads(ADAPTER_BASELINE.read_text(encoding="utf-8"))


def test_no_new_adapter_verb_site():
    """A new caller of an adapter verb or of ``actuate`` is a new way to
    command a charger past the decision chain. Put it behind the owner."""
    known = _adapter_baseline()["sites"]
    grown = {k: v for k, v in adapter_sites().items() if v > known.get(k, 0)}
    assert not grown, (
        f"new adapter-verb call sites: {grown}. Route them through the "
        "charger owner, or add them to the adapter baseline with a "
        "RATCHET-LOOSENED declaration.")


def test_adapter_baseline_is_not_stale():
    live = adapter_sites()
    stale = {k: v for k, v in _adapter_baseline()["sites"].items()
             if live.get(k, 0) < v}
    assert not stale, f"the adapter baseline lists sites that are gone: {stale}"


def test_adapter_baseline_total_matches_its_sites():
    data = _adapter_baseline()
    assert data["total"] == sum(data["sites"].values())


def test_adapter_baseline_only_shrinks():
    from .ratchet_guard import assert_not_loosened
    assert_not_loosened(ADAPTER_BASELINE, lambda d: d["total"],
                        "adapter charger writer inventory")


def test_the_first_list_names_no_verb_the_code_lacks():
    """The verbs a list guards must exist: a guard on a name nobody calls
    guards nothing (the four dead verbs of the first list)."""
    names = set()
    for path in charger_path_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
    missing = sorted((VERBS | ADAPTER_VERBS) - names - {"async_call"})
    assert not missing, f"verbs no production function defines: {missing}"


def _actuate_calls_without_yield(files) -> list[str]:
    out = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            name = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) else None)
            if name == "actuate" and not any(
                    k.arg == "yielded" for k in node.keywords):
                out.append(f"{path.name}:{node.lineno}")
    return out


def test_every_actuate_call_carries_the_yield():
    """``actuate`` stamps the yield on the device on EVERY call. A call
    without ``yielded=`` erases it, and the next write goes to a charger
    another party steers (#1460: the night-gate police pass)."""
    assert _actuate_calls_without_yield(charger_path_files()) == []


def test_a_seeded_actuate_without_the_yield_is_caught(tmp_path):
    src = tmp_path / "mod.py"
    src.write_text(
        "async def police(decision, adapter, cp, rec):\n"
        "    await actuate(decision, adapter, cp, rec, observer=False)\n")
    assert _actuate_calls_without_yield([src]) == ["mod.py:2"]


def test_a_seeded_second_actuate_caller_is_counted(tmp_path, monkeypatch):
    src = tmp_path / "mod.py"
    src.write_text(
        "async def police(d, a, p, r):\n"
        "    await actuate(d, a, p, r, yielded=False)\n")
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    monkeypatch.setitem(globals(), "charger_path_files", lambda: [src])
    assert adapter_sites() == {"mod.py::police::actuate": 1}
