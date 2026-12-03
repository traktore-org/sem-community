"""#589 Surface-A structural guard — a reintroduced per-charger leak is
UNREPRESENTABLE, not just caught by the isolation tests.

The multi-charger "charger[0]'s state bleeds into charger[1]" class
(#284/#289/#315/#318) came from per-charger scalars swapped through the
coordinator's primary attributes in ``PerChargerContext.__enter__/__exit__``:
forget the write-back for a field and it leaks. Surface-A migrated all 7
leak-prone scalars onto the durable ``PerChargerState``/``_pcc_store`` (held by
reference — no write-back to forget). These AST guards lock that in:

1. ``__enter__``/``__exit__`` may assign NO ``coord._ev_*`` attribute at
   all — the swap surface is GONE (#589 swap retirement complete; even
   ``_ev_device`` is a pcc-dispatching property now). Any new
   ``coord._ev_<x> = …`` swap fails CI — add a ``PerChargerState`` field
   or a pcc-backed property instead (which cannot leak).
2. The retired parallel ``_ev_*_per_charger`` dicts must not reappear.
3. The 7 migrated fields must live on ``PerChargerState`` (their safe home).
"""
from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_PCC = _ROOT / "coordinator" / "per_charger_context.py"
_COORD = _ROOT / "coordinator" / "coordinator.py"

# NO ``coord._ev_*`` assignment is allowed in the context manager any more:
# the swap surface is fully retired (#589). ``_ev_device`` became a
# pcc-dispatching coordinator property; ``_ev_budget_history`` was DEAD state
# (consumer removed in #536) and was deleted, not migrated.
_ALLOWED_SWAP: set[str] = set()

_MIGRATED_FIELDS = {
    "stalled_since", "enable_surplus_since", "charge_started_at",
    "last_change_time", "reenable_attempts", "charge_refused", "last_set_amps_ts",
}
_RETIRED_DICTS = {f"_ev_{n}_per_charger" for n in (
    "stalled_since", "enable_surplus", "charge_started", "last_change",
    "reenable_attempts", "charge_refused", "last_set_amps_ts",
)}


def _method(tree: ast.AST, cls_name: str, fn_name: str) -> ast.FunctionDef:
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef) and cls.name == cls_name:
            for fn in cls.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == fn_name:
                    return fn
    raise AssertionError(f"{cls_name}.{fn_name} not found")


def _coord_ev_assign_targets(fn: ast.FunctionDef) -> set[str]:
    """``coord._ev_<x>`` attributes assigned (the swap surface)."""
    out: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        for t in node.targets:
            if (
                isinstance(t, ast.Attribute)
                and isinstance(t.value, ast.Name)
                and t.value.id == "coord"
                and t.attr.startswith("_ev_")
            ):
                out.add(t.attr)
    return out


class TestSwapSurfaceLocked:
    def test_enter_exit_only_swap_allowed_ev_attrs(self):
        tree = ast.parse(_PCC.read_text())
        assigned = set()
        assigned |= _coord_ev_assign_targets(_method(tree, "PerChargerContext", "__enter__"))
        assigned |= _coord_ev_assign_targets(_method(tree, "PerChargerContext", "__exit__"))
        illegal = assigned - _ALLOWED_SWAP
        assert not illegal, (
            "PerChargerContext.__enter__/__exit__ swaps a per-charger "
            f"coord._ev_* scalar that is NOT allowed: {sorted(illegal)}.\n"
            "The swap surface leaks charger[0] into charger[1] when a "
            "write-back is forgotten (#284/#315/#318). Add a field to "
            "PerChargerState instead (it's held by reference — cannot leak), "
            "and expose it via a coordinator property. See #589 Surface-A."
        )

    def test_retired_per_charger_dicts_do_not_reappear(self):
        # AST attribute references only — a doc COMMENT that names an old dict
        # (e.g. "migrated off _ev_stalled_since_per_charger") is fine; a real
        # code reference is the regression we forbid.
        refs: set[str] = set()
        for f in (_PCC, _COORD):
            for node in ast.walk(ast.parse(f.read_text())):
                if isinstance(node, ast.Attribute) and node.attr in _RETIRED_DICTS:
                    refs.add(node.attr)
        assert not refs, (
            f"retired per-charger swap dict(s) referenced in code: {sorted(refs)} "
            "— these were migrated to PerChargerState/_pcc_store (#589)."
        )

    def test_migrated_fields_live_on_per_charger_state(self):
        tree = ast.parse(_PCC.read_text())
        state = next(
            c for c in ast.walk(tree)
            if isinstance(c, ast.ClassDef) and c.name == "PerChargerState"
        )
        fields = {
            n.target.id for n in state.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        }
        missing = _MIGRATED_FIELDS - fields
        assert not missing, f"PerChargerState is missing migrated field(s): {sorted(missing)}"


# ── (#1462) no swap in the coordinator's per-charger loops either ─────────

#: Host fields that hold ONE charger's state and the shared plug flags on
#: the fleet ``power`` reading. A loop over the chargers must pass a
#: charger's values in, never overwrite these for the length of one step.
_SWAPPED_HOST = {"_ev_device", "_session_data", "_last_ev_connected"}
_SWAPPED_POWER = {"ev_connected", "ev_charging"}


def _loop_swaps(tree) -> list:
    """Lines inside a ``for`` over ``…_ev_devices…`` that assign one of the
    host's one-charger fields or the shared plug flags on ``power``."""
    bad = []
    for loop in ast.walk(tree):
        if not isinstance(loop, (ast.For, ast.AsyncFor)):
            continue
        if "_ev_devices" not in ast.unparse(loop.iter):
            continue
        for node in ast.walk(loop):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            for t in targets:
                for el in (t.elts if isinstance(t, ast.Tuple) else [t]):
                    if not isinstance(el, ast.Attribute):
                        continue
                    base = el.value.id if isinstance(el.value, ast.Name) else ""
                    if base == "self" and el.attr in _SWAPPED_HOST:
                        bad.append(el.lineno)
                    if base == "power" and el.attr in _SWAPPED_POWER:
                        bad.append(el.lineno)
    return sorted(set(bad))


def _swap_lines(scope) -> list:
    """Lines in ``scope`` that assign a host one-charger field or a shared
    plug flag on ``power``."""
    bad = []
    for node in ast.walk(scope):
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            targets = [node.target]
        for t in targets:
            for el in (t.elts if isinstance(t, ast.Tuple) else [t]):
                if not isinstance(el, ast.Attribute):
                    continue
                base = el.value.id if isinstance(el.value, ast.Name) else ""
                if base == "self" and el.attr in _SWAPPED_HOST:
                    bad.append(el.lineno)
                if base == "power" and el.attr in _SWAPPED_POWER:
                    bad.append(el.lineno)
    return bad


def _charger_step_swaps(tree) -> list:
    """(#1463) The charger stage's loop runs its ``_charger_step_*`` steps
    one charger at a time, inside ``PerChargerContext`` — the one owner of
    the swap. A step body is per-charger code outside the loop's own text,
    so it is checked by name: no step may set the host's one-charger fields
    or the shared plug flags itself."""
    bad = []
    for fn in ast.walk(tree):
        if (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and fn.name.startswith("_charger_step_")):
            bad += [f"{fn.name}:{ln}" for ln in _swap_lines(fn)]
    return sorted(set(bad))


def test_no_charger_step_swaps_host_fields_or_power_flags():
    tree = ast.parse((_ROOT / "coordinator" / "coordinator.py").read_text())
    names = {n.name for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "_charger_step_targets" in names, "premise: the steps exist"
    assert _charger_step_swaps(tree) == []


def test_the_charger_step_guard_sees_a_seeded_swap():
    seeded = (
        "class C:\n"
        "    async def _charger_step_targets(self, cid, power, ev_dev):\n"
        "        self._ev_device = ev_dev\n"
        "        power.ev_connected = True\n"
    )
    assert _charger_step_swaps(ast.parse(seeded)) == [
        "_charger_step_targets:3", "_charger_step_targets:4"]


def test_no_per_charger_loop_swaps_host_fields_or_power_flags():
    """(#1462) The session-tracking loop swapped ``_ev_device``,
    ``_session_data``, ``_last_ev_connected`` and ``power.ev_connected``
    with no ``finally``: an error mid-step left the fleet flags set to one
    charger. Every loop over the chargers passes the values in instead."""
    offenders = []
    for path in (_ROOT / "coordinator").glob("*.py"):
        for line in _loop_swaps(ast.parse(path.read_text())):
            offenders.append(f"{path.name}:{line}")
    assert offenders == [], offenders


def test_the_loop_swap_guard_sees_a_seeded_swap():
    seeded = (
        "for cid, dev in self._ev_devices.items():\n"
        "    saved = self._ev_device\n"
        "    self._ev_device = dev\n"
        "    power.ev_connected = True\n"
    )
    assert _loop_swaps(ast.parse(seeded)) == [3, 4]


# ── (#1462 review) a session is read from ITS device, never the host's ─────

def _fn(tree, name):
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return n
    raise AssertionError(f"{name} not found")


def _host_methods() -> dict:
    """Every method the coordinator has (its own and its mixins'), by name,
    as ``(FunctionDef, module path)`` — read from the source files of the
    classes in ``SEMCoordinator``'s MRO that live in this package."""
    import inspect
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    out = {}
    for cls in SEMCoordinator.__mro__:
        try:
            path = Path(inspect.getsourcefile(cls)).resolve()
        except (TypeError, OSError):
            continue
        if _ROOT not in path.parents:
            continue
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
                for f in node.body:
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        out.setdefault(f.name, (f, path))
    return out


def _module_functions(path) -> dict:
    return {n.name: n for n in ast.parse(path.read_text()).body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _pointer_reads(fn) -> list:
    """Lines that read the host's active-charger pointer: ``x._ev_device``,
    ``getattr(x, "_ev_device")`` or a call of ``_get_active_charger_config``."""
    bad = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Attribute) and n.attr == "_ev_device":
            bad.append(n.lineno)
        elif isinstance(n, ast.Call):
            f = n.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            if name == "_get_active_charger_config":
                bad.append(n.lineno)
            if (name in ("getattr", "hasattr") and len(n.args) >= 2
                    and isinstance(n.args[1], ast.Constant)
                    and n.args[1].value == "_ev_device"):
                bad.append(n.lineno)
    return bad


def _reachable_pointer_reads(start, start_path, methods) -> list:
    """Walk the call graph from ``start``: ``self.``/``host.`` method calls
    resolved against the coordinator's methods, and bare calls of module
    functions in the same file. Every pointer read on the way is returned
    as ``"<function>:<line>"``."""
    seen, bad = set(), []
    todo = [(start, start_path)]
    while todo:
        fn, path = todo.pop()
        key = (str(path), fn.name, fn.lineno)
        if key in seen:
            continue
        seen.add(key)
        bad += [f"{fn.name}:{line}" for line in _pointer_reads(fn)]
        mod = _module_functions(path)
        for n in ast.walk(fn):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            if (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                    and f.value.id in ("self", "host") and f.attr in methods):
                todo.append(methods[f.attr])
            elif isinstance(f, ast.Name) and f.id in mod:
                todo.append((mod[f.id], path))
    return bad


def test_nothing_reachable_from_the_session_body_reads_the_host_pointer():
    """(#1462) The session loop runs outside a PerChargerContext, so the
    host's ``_ev_device`` is always the first charger there. Nothing
    ``_track_session`` reaches — directly or through any helper or host
    method, transitively — may read it; every per-charger read comes from
    the ``dev`` it is given."""
    path = _ROOT / "coordinator" / "ev_control.py"
    start = _module_functions(path)["_track_session"]
    assert _reachable_pointer_reads(start, path, _host_methods()) == []


def test_the_call_graph_guard_sees_an_indirect_read(tmp_path):
    """The guard works: a read two helpers deep is found."""
    seeded = tmp_path / "seeded.py"
    seeded.write_text(
        "def _track_session(host, dev):\n"
        "    return _middle(host)\n"
        "def _middle(host):\n"
        "    return host._rate()\n"
        "class C:\n"
        "    def _rate(self):\n"
        "        return self._cfg()\n"
        "    def _cfg(self):\n"
        "        return self._get_active_charger_config()\n")
    tree = ast.parse(seeded.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef))
    methods = {f.name: (f, seeded) for f in cls.body}
    start = _module_functions(seeded)["_track_session"]
    assert _reachable_pointer_reads(start, seeded, methods) == ["_cfg:9"]


def test_the_session_loop_passes_each_charger_in():
    from ._coordinator_source import coordinator_source
    tree = ast.parse(coordinator_source())
    loop = _fn(tree, "_track_charger_sessions")
    calls = [n for n in ast.walk(loop) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)
             and n.func.attr == "_update_session_tracking"
             and any(k.arg == "dev" for k in n.keywords)]
    assert len(calls) == 1
    kw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
    assert kw["dev"] == "ev_dev"
