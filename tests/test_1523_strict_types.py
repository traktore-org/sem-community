"""(#1523) Every module is strictly typed, or on a list that only shrinks.

``scripts/check_strict_types.py`` runs mypy over the package and compares it
with the list in ``pyproject.toml``. The Lint workflow runs it on every push;
here it runs when mypy is in the venv. The rest needs no mypy.
"""
from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path

import pytest

from .ratchet_guard import assert_not_loosened

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tests" / "strict_types_baseline.json"
PKG = "custom_components.solar_energy_management"


def _script():
    spec = importlib.util.spec_from_file_location(
        "check_strict_types", ROOT / "scripts" / "check_strict_types.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = _script()


def _excused() -> set[str]:
    return CHECK.not_strict_yet((ROOT / "pyproject.toml").read_text())


# ── the list ────────────────────────────────────────────────────────────

def test_the_list_is_the_recorded_one():
    assert sorted(_excused()) == json.loads(BASELINE.read_text())["not_strict_yet"]


def test_the_list_only_gets_shorter():
    assert_not_loosened(BASELINE, lambda d: len(d["not_strict_yet"]),
                        "modules without strict types")


def test_every_module_on_the_list_exists():
    assert _excused() <= CHECK.existing_modules(ROOT)


# ── what the check says ─────────────────────────────────────────────────

def _line(module: str) -> str:
    path = f"{PKG}.{module}".replace(".", "/")
    return f'{path}.py:3: error: Function is missing a return type annotation  [no-untyped-def]'


A, B = f"{PKG}.a", f"{PKG}.b"


def test_a_new_module_that_is_not_strict_is_named():
    out = _line("b") + "\nFound 1 error in 1 file (checked 2 source files)\n"
    assert CHECK.verdict(out, set(), {A, B}) == [_line("b")]


def test_a_module_on_the_list_that_passes_has_to_come_off():
    out = _line("b") + "\nFound 1 error in 1 file (checked 2 source files)\n"
    problems = CHECK.verdict(out, {A, B}, {A, B})
    assert len(problems) == 1 and problems[0].startswith(f"{A} is strict now")


def test_a_list_that_tells_the_truth_passes():
    out = _line("b") + "\nFound 1 error in 1 file (checked 2 source files)\n"
    assert CHECK.verdict(out, {B}, {A, B}) == []
    assert CHECK.verdict("Success: no issues found in 2 source files\n", set(), {A, B}) == []


@pytest.mark.parametrize("out", ["", "/venv/bin/python: No module named mypy\n",
                                 "INTERNAL ERROR -- Please try again\n"])
def test_a_check_that_did_not_run_is_not_a_pass(out):
    assert CHECK.verdict(out, set(), {A})


def test_the_check_reads_the_same_settings_without_the_list():
    config = (ROOT / "pyproject.toml").read_text()
    assert CHECK.not_strict_yet(CHECK.without_the_list(config)) == set()
    assert "disallow_untyped_defs = true" in CHECK.without_the_list(config)


def test_the_lint_workflow_runs_it_with_a_pinned_mypy():
    text = (ROOT / ".github" / "workflows" / "lint.yml").read_text()
    assert "scripts/check_strict_types.py" in text
    assert "mypy==" in text


def test_every_module_is_strict_or_on_the_list():
    pytest.importorskip("mypy", reason="the Lint workflow runs this check")
    problems = CHECK.verdict(CHECK.run(ROOT), _excused(), CHECK.existing_modules(ROOT))
    assert not problems, "\n".join(problems[:40])


# ── names only the type checker knows ───────────────────────────────────
#
# An import under ``if TYPE_CHECKING:`` does not exist when SEM runs. In an
# annotation that is fine; in ``cast(Name, x)`` it is a NameError in the
# middle of a cycle, and neither ruff nor mypy says so.

def _under_type_checking(tree: ast.AST) -> tuple[set[str], set[int]]:
    names: set[str] = set()
    nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            for stmt in node.body:
                for sub in ast.walk(stmt):
                    nodes.add(id(sub))
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        names |= {(a.asname or a.name).split(".")[0] for a in sub.names}
    return names, nodes


def _annotations(tree: ast.AST) -> set[int]:
    out: set[int] = set()
    for node in ast.walk(tree):
        parts = [getattr(node, "annotation", None), getattr(node, "returns", None)]
        if isinstance(node, ast.TypeAlias):
            parts.append(node)
        for part in parts:
            if isinstance(part, ast.AST):
                out |= {id(sub) for sub in ast.walk(part)}
    return out


def _binds(node: ast.AST, skip: set[int], *, deep: bool) -> set[str]:
    """The names a module (its own level) or a function (all of it) binds."""
    out: set[str] = set()
    todo = list(ast.iter_child_nodes(node))
    while todo:
        n = todo.pop()
        if id(n) in skip:
            continue
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out.add(n.id)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
            if not deep:
                continue
        todo += ast.iter_child_nodes(n)
    return out


def checker_only_names_used(source: str) -> list[str]:
    tree = ast.parse(source)
    names, skip = _under_type_checking(tree)
    names -= _binds(tree, skip, deep=False)
    if not names:
        return []
    skip |= _annotations(tree)
    found: list[str] = []

    def look(node: ast.AST, known: set[str]) -> None:
        if id(node) in skip:
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            known = known | _binds(node, skip, deep=True)
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                and node.id in names and node.id not in known):
            found.append(f"{node.lineno}: {node.id}")
        for child in ast.iter_child_nodes(node):
            look(child, known)

    look(tree, set())
    return found


def test_no_module_uses_a_name_only_the_checker_knows():
    bad = {}
    for path in CHECK._sources(ROOT):
        if path.suffix == ".py":
            used = checker_only_names_used(path.read_text(encoding="utf-8"))
            if used:
                bad[path.relative_to(ROOT).as_posix()] = used
    assert not bad, bad


def test_the_guard_sees_a_cast_to_such_a_name():
    head = ("from __future__ import annotations\n"
            "from typing import TYPE_CHECKING, cast\n"
            "if TYPE_CHECKING:\n    from typing import Any\n")
    assert checker_only_names_used(head + "def f(x):\n    return cast(Any, x)\n")
    assert not checker_only_names_used(head + "def f(x: Any) -> Any:\n    y: Any = x\n    return y\n")
    assert not checker_only_names_used(
        head + "def f(x):\n    from typing import Any\n    return cast(Any, x)\n")
    assert not checker_only_names_used(head + "def f(x):\n    return cast('Any', x)\n")
