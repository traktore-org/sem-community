"""(#1523) CI says the coverage figure where a person reads it.

Home Assistant's rule ``test-coverage`` asks for a figure and a minimum.
The coverage job measured and published neither: the figure was only in a
file to download. It now writes the total into the job summary.

There is no minimum yet. The figure was never published, so a floor here
would be a guess; it is set once the first summary has been read.
"""
from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"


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
    """The job is for information: a suite that failed early has no data."""
    (step,) = [s for s in _coverage_steps() if s.get("name") == "Coverage summary"]
    assert "exit 0" in step["run"].split("coverage combine")[0]
