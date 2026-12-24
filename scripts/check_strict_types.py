#!/usr/bin/env python3
"""(#1523) Every module is strictly typed, or on the shrinking list.

Usage:
    python scripts/check_strict_types.py

Runs mypy once with the settings of ``pyproject.toml`` and WITHOUT its list
of modules that are not strict yet, then compares the two. It fails when

* a module that is not on the list has an error, or
* a module on the list has none: take it off.

mypy needs Home Assistant's own types, so run it in the test venv. The repo
root is the package and holds a ``select.py`` that hides Python's own; the
sources are copied to ``custom_components/solar_energy_management`` in a
temporary folder first.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "custom_components.solar_energy_management"
_NOT_SHIPPED = {"tests", "scripts", "tools", "node_modules", "graphify-out"}
_ERROR = re.compile(r"^(custom_components/solar_energy_management/\S+?\.pyi?):\d+: error: ")
#: The one line mypy ends with when it checked everything.
_DONE = re.compile(r"^(Found \d+ errors? in \d+ files?|Success: no issues found)")


def not_strict_yet(config: str) -> set[str]:
    """The modules ``pyproject.toml`` excuses."""
    out: set[str] = set()
    for row in tomllib.loads(config)["tool"]["mypy"]["overrides"]:
        if row.get("ignore_errors"):
            names = row["module"]
            out |= {names} if isinstance(names, str) else set(names)
    return out


def without_the_list(config: str) -> str:
    """The same settings, with nothing excused."""
    text, n = re.subn(r"^ignore_errors = true$", "ignore_errors = false",
                      config, flags=re.M)
    if n > 1:
        raise ValueError("more than one list of modules that are not strict")
    return text


def module_of(path: str) -> str:
    """``custom_components/…/x.py`` as a dotted module name."""
    name = re.sub(r"\.pyi?$", "", path).replace("/", ".")
    return name.removesuffix(".__init__")


def modules_with_errors(output: str) -> dict[str, list[str]]:
    """module -> its error lines, from mypy's output."""
    out: dict[str, list[str]] = {}
    for line in output.splitlines():
        found = _ERROR.match(line)
        if found:
            out.setdefault(module_of(found[1]), []).append(line)
    return out


def verdict(output: str, excused: set[str], exists: set[str]) -> list[str]:
    """What is wrong, one line each; empty when all is well."""
    lines = output.strip().splitlines()
    if not lines or not _DONE.match(lines[-1]):
        return ["mypy did not finish:", *lines[-20:]]
    bad = modules_with_errors(output)
    problems = [f"{m} is on the list but does not exist: take it off"
                for m in sorted(excused - exists)]
    problems += [f"{m} is strict now: take it off the list in pyproject.toml "
                 "and tests/strict_types_baseline.json"
                 for m in sorted((excused & exists) - set(bad))]
    for module in sorted(set(bad) - excused):
        problems += bad[module]
    return problems


def _sources(root: Path) -> list[Path]:
    out: list[Path] = []
    for folder, names, files in os.walk(root):
        here = Path(folder)
        names[:] = [n for n in names if not n.startswith((".", "__pycache__"))
                    and not (here == root and n in _NOT_SHIPPED)
                    and n != "node_modules"]
        out += [here / f for f in files if f.endswith((".py", ".pyi")) or f == "py.typed"]
    return out


def existing_modules(root: Path) -> set[str]:
    prefix = PACKAGE.replace(".", "/")
    return {module_of(f"{prefix}/{p.relative_to(root).as_posix()}")
            for p in _sources(root) if p.suffix == ".py"}


def run(root: Path = ROOT) -> str:
    """mypy's output over the whole package, nothing excused."""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / PACKAGE.replace(".", "/")
        for src in _sources(root):
            dst = target / src.relative_to(root)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
        config = Path(tmp) / "pyproject.toml"
        config.write_text(without_the_list((root / "pyproject.toml").read_text()))
        # another copy of the package on PYTHONPATH would be read instead
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "MYPYPATH")}
        done = subprocess.run(
            [sys.executable, "-m", "mypy", "--config-file", str(config),
             "--no-pretty", "--cache-dir", os.devnull, "-p", PACKAGE],
            cwd=tmp, env=env, capture_output=True, text=True, check=False)
        return done.stdout + done.stderr


def main() -> int:
    excused = not_strict_yet((ROOT / "pyproject.toml").read_text())
    problems = verdict(run(), excused, existing_modules(ROOT))
    for line in problems:
        print(line)
    if not problems:
        print(f"every module is strict but the {len(excused)} on the list"
              if excused else "every module is strict")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
