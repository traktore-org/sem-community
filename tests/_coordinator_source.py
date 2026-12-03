"""(#1463) coordinator.py and the mixins split out of it, read as one source.

Plan assembly moved to ``energy_plan_assembly.py`` and analytics bookkeeping
to ``analytics_cycle.py``; both are mixins of ``SEMCoordinator``. A structure
test that asks "does the coordinator do X" reads all three files.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent
COORDINATOR_FILES = tuple(
    PKG / "coordinator" / name
    for name in ("coordinator.py", "energy_plan_assembly.py", "analytics_cycle.py",
                 "battery_cycle.py", "charger_cycle.py"))


# The mixins read every coordinator-module name as ``_c.<name>`` (so a patch
# on coordinator.py still reaches them). For a structure test that prefix is
# noise: without it the moved bodies read exactly as they did in
# coordinator.py.
_MODULE_PREFIX = re.compile(r"\b_c\.")


def coordinator_source() -> str:
    """The text of coordinator.py and its split-out mixins, in that order."""
    return "\n".join(_MODULE_PREFIX.sub("", p.read_text(encoding="utf-8"))
                     for p in COORDINATOR_FILES)


def coordinator_tree() -> ast.Module:
    return ast.parse(coordinator_source())


# (#1463) The cycle ``_async_update_data`` is a short driver that calls the
# ``_cycle_step_*`` stages in order. A structure test that asks "does the cycle do
# X before Y" reads the cycle as ONE body: each stage call is replaced by the
# stage's own body (its docstring and its closing ``return`` dropped), at the
# call's indentation. The result reads as the method did before the split.
CYCLE_STAGE_PREFIX = "_cycle_step_"


def _stage_call(stmt: ast.stmt):
    """The stage name a driver statement calls, or None."""
    value = getattr(stmt, "value", None)
    if isinstance(value, ast.Await):
        value = value.value
    if (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == "self"
            and value.func.attr.startswith(CYCLE_STAGE_PREFIX)):
        return value.func.attr
    return None


def cycle_source(source: str | None = None) -> str:
    """The cycle with every stage inlined, dedented like ``getsource``.

    ``source`` is a module text holding ``_async_update_data`` and its
    stages (default: coordinator.py with its mixins)."""
    import textwrap
    src = coordinator_source() if source is None else source
    lines = src.splitlines()
    tree = ast.parse(src)
    methods = {n.name: n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    driver = methods["_async_update_data"]

    def body_lines(fn, indent):
        stmts = fn.body
        if (stmts and isinstance(stmts[0], ast.Expr)
                and isinstance(getattr(stmts[0], "value", None), ast.Constant)):
            start = stmts[0].end_lineno + 1
            stmts = stmts[1:]
        else:
            start = fn.body[0].lineno
        end = fn.end_lineno
        if stmts and isinstance(stmts[-1], ast.Return):
            end = stmts[-1].lineno - 1
        chunk = textwrap.dedent("\n".join(lines[start - 1:end]))
        return [(" " * indent + ln) if ln.strip() else "" for ln in chunk.splitlines()]

    out = []
    calls = {}
    for node in ast.walk(driver):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            for stmt in (block if isinstance(block, list) else []):
                name = _stage_call(stmt)
                if name:
                    calls[stmt.lineno] = (stmt, name)
    ln = driver.lineno
    while ln <= driver.end_lineno:
        if ln in calls:
            stmt, name = calls[ln]
            out.extend(body_lines(methods[name], stmt.col_offset))
            ln = stmt.end_lineno + 1
            continue
        out.append(lines[ln - 1])
        ln += 1
    return textwrap.dedent("\n".join(out)) + "\n"


def cycle_tree() -> ast.AsyncFunctionDef:
    """The inlined cycle parsed: one ``async def _async_update_data``."""
    return ast.parse(cycle_source()).body[0]
