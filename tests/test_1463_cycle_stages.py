"""(#1463) The cycle is a short driver over named stages.

``_async_update_data`` used to be the whole 10-second cycle in one method
(2,888 lines). It now calls the ``_cycle_step_*`` stages in cycle order and keeps
only the core/enrichment boundary and the error handler. The stage bodies
are the old method's code, cut where it was and not reordered; structure
tests read the cycle with its stages inlined (``cycle_source``).
"""
from __future__ import annotations

import ast
import inspect
import textwrap

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.tests._coordinator_source import (
    CYCLE_STAGE_PREFIX,
    _stage_call,
    cycle_source,
    cycle_tree,
)

#: The stages, in the order the cycle runs them.
STAGES = (
    "_cycle_step_start",
    "_cycle_step_read",
    "_cycle_step_derive",
    "_cycle_step_track",
    "_cycle_step_charging_context",
    "_cycle_step_chargers",
    "_cycle_step_battery_and_loads",
    "_cycle_step_snapshot",
    "_cycle_step_after_snapshot",
    "_cycle_step_core_result",
    "_cycle_step_enrich_chargers",
    "_cycle_step_enrich_vehicle",
    "_cycle_step_enrich_battery",
    "_cycle_step_enrich_plan",
    "_cycle_step_enrich_daily",
)
#: The stages before this one build the core result; a failure after it
#: publishes the core data (the ``core_result`` alias in the driver).
FIRST_ENRICHMENT = "_cycle_step_enrich_chargers"


def _driver() -> ast.AsyncFunctionDef:
    return ast.parse(textwrap.dedent(
        inspect.getsource(SEMCoordinator._async_update_data))).body[0]


def _stmts(fn):
    for node in ast.walk(fn):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            if isinstance(block, list):
                yield from block


def _called_stages(fn) -> list:
    return [name for stmt in _stmts(fn) if (name := _stage_call(stmt))]


def test_the_driver_is_short():
    fn = _driver()
    assert fn.end_lineno - fn.lineno + 1 <= 120


def test_the_driver_calls_every_stage_once_in_order():
    fn = _driver()
    calls = sorted((stmt.lineno, name) for stmt in _stmts(fn)
                   if (name := _stage_call(stmt)))
    assert [name for _, name in calls] == list(STAGES)


def test_every_stage_method_is_called_by_the_driver_only():
    defined = {name for name in dir(SEMCoordinator)
               if name.startswith(CYCLE_STAGE_PREFIX)
               and callable(getattr(SEMCoordinator, name))}
    assert defined == set(STAGES)
    for name in STAGES:
        stage = ast.parse(textwrap.dedent(
            inspect.getsource(getattr(SEMCoordinator, name)))).body[0]
        assert not _called_stages(stage), f"{name} calls another stage"


def test_the_core_result_is_aliased_before_the_enrichment():
    """A throw in an enrichment stage publishes the core data: the driver
    sets ``core_result`` after the core stages and before the first
    enrichment stage, inside the try the handler guards."""
    fn = _driver()
    tries = [n for n in fn.body if isinstance(n, ast.Try)]
    assert len(tries) == 1
    body = tries[0].body
    alias = next(i for i, s in enumerate(body)
                 if isinstance(s, ast.Assign)
                 and any(getattr(t, "id", None) == "core_result" for t in s.targets))
    first = next(i for i, s in enumerate(body) if _stage_call(s) == FIRST_ENRICHMENT)
    core = next(i for i, s in enumerate(body) if _stage_call(s) == "_cycle_step_core_result")
    assert core < alias < first


def test_the_start_stage_runs_outside_the_guarded_try():
    """It did before the split: storage load and the first-cycle checks
    raise as themselves, not as UpdateFailed."""
    fn = _driver()
    assert _stage_call(fn.body[1]) == "_cycle_step_start"


def test_the_inlined_cycle_is_one_function_with_no_stage_calls():
    tree = cycle_tree()
    assert isinstance(tree, ast.AsyncFunctionDef)
    assert tree.name == "_async_update_data"
    assert not _called_stages(tree)
    src = cycle_source()
    # reading order survives the inlining
    assert (src.index("read_power()") < src.index("calculate_power_flows(")
            < src.index("_track_charger_sessions(") < src.index("SEMData(")
            < src.index("sem_data.to_dict()")
            < src.index('result["plan_overrides"]'))
