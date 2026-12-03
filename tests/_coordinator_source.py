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
# ``_cycle_step_*`` stages in order, and the charger stage calls the
# ``_charger_step_*`` steps for each charger. A structure test that asks "does
# the cycle do X before Y" reads the cycle as ONE body: each stage or step call
# is replaced by that method's own body (its docstring and its closing
# ``return`` dropped), at the call's indentation, recursively. The night gate
# step is called as ``if await self._charger_step_night_gate(...): continue``;
# its ``return True`` reads back as ``continue``. The result reads as the
# method did before the split.
CYCLE_STAGE_PREFIX = "_cycle_step_"
CHARGER_STEP_PREFIX = "_charger_step_"
_INLINED_PREFIXES = (CYCLE_STAGE_PREFIX, CHARGER_STEP_PREFIX)


def _call_name(expr):
    if isinstance(expr, ast.Await):
        expr = expr.value
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id == "self"
            and expr.func.attr.startswith(_INLINED_PREFIXES)):
        return expr.func.attr
    return None


def _stage_call(stmt: ast.stmt):
    """The stage or step name a statement calls, or None. A gate
    ``if <step call>: continue`` counts as a call of that step."""
    if (isinstance(stmt, ast.If) and not stmt.orelse and len(stmt.body) == 1
            and isinstance(stmt.body[0], ast.Continue)):
        return _call_name(stmt.test)
    return _call_name(getattr(stmt, "value", None))


def _statement_blocks(node):
    for field in ("body", "orelse", "finalbody"):
        block = getattr(node, field, None)
        if isinstance(block, list):
            yield block
    for h in getattr(node, "handlers", None) or ():
        yield h.body


def cycle_source(source: str | None = None) -> str:
    """The cycle with every stage and step inlined, dedented like ``getsource``.

    ``source`` is a module text holding ``_async_update_data`` and its
    stages (default: coordinator.py with its mixins)."""
    import textwrap
    src = coordinator_source() if source is None else source
    lines = src.splitlines()
    tree = ast.parse(src)
    methods = {n.name: n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def calls_in(fn, first, last):
        found = {}
        for node in ast.walk(fn):
            if node is not fn and isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            for block in _statement_blocks(node):
                for stmt in block:
                    name = _stage_call(stmt)
                    if name and name in methods and first <= stmt.lineno <= last:
                        found[stmt.lineno] = (stmt, name)
        return found

    def render(fn, first, last, gate=False):
        """Lines first..last of ``fn`` with nested stage calls inlined."""
        calls = calls_in(fn, first, last)
        trues = set()
        if gate:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Return)
                        and isinstance(node.value, ast.Constant)
                        and node.value.value is True):
                    trues.add(node.lineno)
        out = []
        ln = first
        while ln <= last:
            if ln in calls:
                stmt, name = calls[ln]
                out.extend(body_lines(methods[name], stmt.col_offset,
                                      gate=isinstance(stmt, ast.If)))
                ln = stmt.end_lineno + 1
                continue
            text = lines[ln - 1]
            if ln in trues:
                text = text.replace("return True", "continue", 1)
            out.append(text)
            ln += 1
        return out

    def body_lines(fn, indent, gate=False):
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
        chunk = textwrap.dedent("\n".join(render(fn, start, end, gate=gate)))
        return [(" " * indent + ln) if ln.strip() else "" for ln in chunk.splitlines()]

    driver = methods["_async_update_data"]
    out = render(driver, driver.lineno, driver.end_lineno)
    return textwrap.dedent("\n".join(out)) + "\n"


def cycle_tree() -> ast.AsyncFunctionDef:
    """The inlined cycle parsed: one ``async def _async_update_data``."""
    return ast.parse(cycle_source()).body[0]
