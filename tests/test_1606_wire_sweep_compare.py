"""(#1606) The sweep compare script reads two result files and reports."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "wire_sweep_compare", ROOT / "scripts" / "wire_sweep_compare.py")
assert SPEC and SPEC.loader
compare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(compare)

K1 = "60/60/3500/6.0/3/0/always_max/False/False"
K2 = "60/60/3500/6.0/3/0/solar_only/False/False"
K3 = "30/30/2000/4.2/1/0/always_max/False/False"
BASE = {K1: [4, 0.6, 200, 5], K2: [8, -0.1, 150, 9], K3: [0, 0.0, 9999, 1]}
BRANCH = {K1: [2, 0.0, 400, 3], K2: [20, 0.3, 120, 21], K3: [0, 0.0, 9999, 1]}


def test_report_counts(tmp_path, capsys):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(BASE))
    b.write_text(json.dumps(BRANCH))
    assert compare.main(["x", str(a), str(b)]) == 0
    out = capsys.readouterr().out
    assert "patterns in both: 3" in out
    assert "== always_max/False/False ==" in out
    assert "== solar_only/False/False ==" in out
    assert "more stops: 1   fewer stops: 1" in out
    assert "worst slot worse by >0.05 kW: 1   better: 1" in out
    assert "patterns with 4 or more extra stops: 1" in out
    assert "shortest gap between stops: 120 s" in out


def test_bad_arguments_still_exit_zero(capsys):
    assert compare.main(["x"]) == 0


def test_percentile_and_variant():
    assert compare.percentile([1, 2, 3, 4], 0.95) == 4
    assert compare.percentile([], 0.5) == 0.0
    assert compare.variant(K2) == "solar_only/False/False"
