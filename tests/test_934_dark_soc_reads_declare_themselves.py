"""#934 — every reader of the dark-SOC flag says what a blink does to it.

``_hold_battery_soc`` holds the last accepted SOC through a dark read and
raises ``battery_soc_unavailable`` on EVERY such cycle. Every direct read of
that flag in the coordinator carries a ``# DARK-SOC:`` declaration —
display, record, plan, or an ACTION that must not ride a held SOC (#932).
The FLEET-READ lint pattern: the next consumer cannot read the boolean
without saying so. (The one LIMIT that was held through a blink, charge
pacing's cap, was removed in #1529, and its rule ``soc_grace`` with it.)
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

# ─── the guard: every direct read of the dark flag declares itself ──────────

_COORD_PY = Path(__file__).resolve().parent.parent / "coordinator" / "coordinator.py"
ANNOTATION = "# DARK-SOC:"
KINDS = ("display", "record", "plan", "action")
FLAG = "battery_soc_unavailable"


def _enclosing(tree, line):
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            if node.lineno <= line <= end and (best is None or node.lineno > best[0]):
                best = (node.lineno, node.name)
    return best[1] if best else "<module>"


def _flag_reads(tree):
    """Line numbers of every read of the flag: ``x.battery_soc_unavailable``
    and ``getattr(x, "battery_soc_unavailable", ...)`` alike."""
    hits = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == FLAG:
            hits.add(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2
              and isinstance(node.args[1], ast.Constant)
              and node.args[1].value == FLAG):
            hits.add(node.lineno)
    return sorted(hits)


def _declaration(lines, ln):
    """The ``# DARK-SOC:`` text on the read's line or the line above, or None."""
    for text in (lines[ln - 1], lines[ln - 2] if ln >= 2 else ""):
        if ANNOTATION in text:
            return text.split(ANNOTATION, 1)[1].strip()
    return None


@pytest.mark.unit
class TestEveryDarkSocReadDeclaresItself:
    def test_every_direct_read_declares_what_a_blink_does_to_it(self):
        lines = _COORD_PY.read_text().splitlines()
        tree = ast.parse("\n".join(lines))
        reads = _flag_reads(tree)
        assert len(reads) >= 5, "the lint found nothing — is it reading the right file?"
        offenders = []
        for ln in reads:
            decl = _declaration(lines, ln)
            if decl is None or not decl.startswith(KINDS):
                offenders.append(
                    f"  line {ln} in {_enclosing(tree, ln)}: {lines[ln - 1].strip()}")
        assert not offenders, (
            "direct reads of battery_soc_unavailable without a "
            f"'{ANNOTATION} <{'|'.join(KINDS)}> — <why>' declaration on the same "
            "or the previous line. Each one says what a one-cycle blink does to "
            "it:\n" + "\n".join(offenders))
