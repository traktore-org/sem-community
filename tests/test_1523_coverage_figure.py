"""(#1523) CI says the coverage figure where a person reads it, and has a floor.

Home Assistant's rule ``test-coverage`` asks for above 95 %. The coverage
job writes the total into the job summary and fails when it falls below
``FLOOR``, a little under the measured figure (docs/internal/COVERAGE.md).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"


def _summary_step() -> dict:
    (step,) = [s for s in _coverage_steps() if s.get("name") == "Coverage summary"]
    return step


def _coverage_steps() -> list:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return jobs["coverage"]["steps"]


def test_the_total_goes_into_the_job_summary():
    (step,) = [s for s in _coverage_steps() if s.get("name") == "Coverage summary"]
    run = step["run"]
    assert "coverage combine" in run
    assert "coverage report --format=total" in run
    assert '>> "$GITHUB_STEP_SUMMARY"' in run
    # the figure is read after the parts are added up
    assert run.index("coverage combine") < run.index("--format=total")


def test_a_run_with_no_data_still_ends_green():
    """A suite that failed early has no data: nothing to judge."""
    (step,) = [s for s in _coverage_steps() if s.get("name") == "Coverage summary"]
    assert "exit 0" in step["run"].split("coverage combine")[0]


def test_the_figure_has_a_floor_under_the_measured_one():
    step = _summary_step()
    floor = step["env"]["FLOOR"]
    note = (WORKFLOW.parents[2] / "docs" / "internal" / "COVERAGE.md").read_text(
        encoding="utf-8")
    measured = float(re.search(r"\*\*([\d.]+) %\*\* of the integration", note)[1])
    assert floor == int(measured)
    run = step["run"]
    assert '--fail-under="$FLOOR"' in run
    # said in the summary first, and judged on all parts only
    assert run.index("GITHUB_STEP_SUMMARY") < run.index("--fail-under")
    assert run.index('"$seen" -lt "$PARTS"') < run.index("--fail-under")


def test_every_figure_counts_the_integration_only():
    """The test files read as never run and made the total 26 %."""
    step = _summary_step()
    assert "*/tests/*" in step["env"]["OMIT"]
    calls = re.findall(r"coverage (?:report|xml)(?:[^\n]*\\\n)*[^\n]*", step["run"])
    assert len(calls) == 4
    assert all('--omit="$OMIT"' in c for c in calls), calls


def test_the_parts_judged_are_the_parts_run():
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert _summary_step()["env"]["PARTS"] == len(
        jobs["test"]["strategy"]["matrix"]["part"])
