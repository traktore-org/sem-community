"""#873 — a large coordinator method must be RUN, and RUN means executed.

The gap this holds shut: SEM guards its big orchestration methods with AST /
``inspect.getsource`` assertions. Those catch a call site that stops existing.
They cannot catch a wrong formula, and all three defects the #778 arc shipped
were wrong formulas with every name correctly in scope — a bound method passed
instead of its result, headroom measured at sunset instead of dawn, a block
anchored to ``now`` that cancelled itself.

Two wrong ways to measure this were tried first, and both are worth naming
because each is comfortable in its own way:

* **Direct calls by name.** Too strict. One run of the main cycle genuinely
  exercises the six assemblies it calls; demanding a by-name test for each
  would produce shallow name-calling tests for code already covered.
* **Static reachability on the call graph.** Too loose, and dangerously so.
  ``async_initialize_energy_dashboard`` is reachable from
  ``_retry_energy_dashboard_resolution`` and is never executed — the branch
  is false under test. That measurement reports "all covered" over code
  nothing runs.

So this file INSTRUMENTS a real cycle and asserts what actually ran.
"""
from __future__ import annotations

import asyncio
import inspect
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from audit_assembly_coverage import BIG_METHOD_LINES, scan  # noqa: E402

from custom_components.solar_energy_management.coordinator import (  # noqa: E402
    coordinator as coordinator_module,
)

from .test_873_cycle_executes import (  # noqa: E402
    WIRED,
    _sensors,
    run_cycle,
    sealed_nights,
)

#: Big methods that a real cycle does NOT execute, with their size. Shrink
#: only. Each entry is a method where a wrong formula would reach a user
#: without a test noticing.
#:
#: ``_shadow_energy_plan`` is not here: it has eight direct tests that call it
#: by name. This ledger is only for methods nothing runs AT ALL.
KNOWN_UNEXECUTED: dict[str, int] = {
    # EMPTY, and that is the point: every coordinator method over
    # BIG_METHOD_LINES is now either executed by a real cycle or called
    # directly by a test. #873 closed the last one
    # (async_initialize_energy_dashboard, 152 lines — see
    # tests/test_873_energy_dashboard_init.py).
    #
    # An entry here is a method where a wrong formula reaches a user with no
    # test noticing. Adding one is a decision to accept that, so it belongs
    # in a commit message with a reason, not in a quiet edit.
}


async def _executed_during_a_cycle() -> set[str]:
    """Method names that actually ran during one instrumented cycle.

    ASYNC, and awaited under ``pytest.mark.asyncio``, rather than driving a
    hand-rolled ``asyncio.new_event_loop()``. The manual loop ran the cycle
    outside the HA test fixtures and CI failed with ``RuntimeError: Frame
    helper not set up`` on both rungs — while the local run passed, because
    ``-p no:randomly`` happened to schedule a test that initialises the frame
    helper first. A test whose result depends on what ran before it is not a
    ratchet.
    """
    cls = coordinator_module.SEMCoordinator
    seen: set[str] = set()
    originals: dict[str, object] = {}

    # Wrap EVERY method, not only the big ones: the assertion below names
    # `_build_system_status` (35 lines), and instrumenting only the >120-line
    # set made this test assert on something it never measured — it reported
    # that method as unexecuted because nothing was watching for it.
    # Plain instance methods only. ``vars(cls)`` also holds staticmethods,
    # classmethods and properties, and wrapping those with a ``self``-taking
    # wrapper raises (``_resolve_battery_cycles() takes 2 positional
    # arguments but 3 were given``). ``inspect.isfunction`` over the class
    # __dict__ is exactly the instance-method set.
    # (#1463) plan assembly, analytics, the battery cycle and the charger work moved into mixins of
    # SEMCoordinator; their methods are part of the cycle and are watched too.
    from custom_components.solar_energy_management.coordinator.analytics_cycle import (
        AnalyticsCycleMixin,
    )
    from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
        EnergyPlanAssemblyMixin,
    )
    from custom_components.solar_energy_management.coordinator.battery_cycle import (
        BatteryCycleMixin,
    )
    from custom_components.solar_energy_management.coordinator.charger_cycle import (
        ChargerCycleMixin,
    )
    own = set(vars(cls))
    methods: dict[str, object] = {}
    for owner in (AnalyticsCycleMixin, EnergyPlanAssemblyMixin,
                  BatteryCycleMixin, ChargerCycleMixin, cls):
        methods.update({n: v for n, v in vars(owner).items()
                        if not n.startswith("__") and inspect.isfunction(v)})
    for name, original in methods.items():
        originals[name] = original

        def wrap(method_name, func):
            if asyncio.iscoroutinefunction(func):
                async def wrapper(self, *args, **kwargs):
                    seen.add(method_name)
                    return await func(self, *args, **kwargs)
            else:
                def wrapper(self, *args, **kwargs):
                    seen.add(method_name)
                    return func(self, *args, **kwargs)
            return wrapper

        setattr(cls, name, wrap(name, original))

    try:
        await run_cycle(WIRED, _sensors(6000, 2000, 1500, 100), sealed_nights())
        # (#1463) …and one cycle with a charger. WIRED configures none, so
        # ``if self._ev_devices:`` never fired here and the per-charger
        # steps (decide, the owner's chain, act) were counted as "ran" only
        # because their stage was entered. A real charger runs them.
        await _one_charger_cycle()
    finally:
        # Restore unconditionally: a wrapped class leaking out of this
        # helper would follow every later test in the session.
        for name, original in originals.items():
            if name in own:
                setattr(cls, name, original)
            else:
                delattr(cls, name)   # a mixin's method: inherit it again
    return seen


async def _one_charger_cycle() -> None:
    """One real cycle with one charger on sun, plugged in, sun to spare."""
    from .cycle_rig import CycleRig
    cid = "garage"
    rig = CycleRig(config=dict(WIRED), chargers=[{
        "id": cid, "name": cid, "ev_min_current": 6, "ev_max_current": 16,
        "ev_phases": 3, "ev_voltage": 230,
        "ev_current_control_entity": f"number.{cid}_current",
        "ev_connected_sensor": f"binary_sensor.{cid}_connected",
        "ev_power_sensor": f"sensor.{cid}_power",
        "ev_charging_power_sensor": f"sensor.{cid}_power",
        "charge_mode": "solar_only", "priority": 1,
        "ev_target_type": "kwh", "daily_ev_target": 10,
    }])
    for eid, val in {**_sensors(9000, 4000, 0, 100, ev=0),
                     f"binary_sensor.{cid}_connected": "on",
                     f"sensor.{cid}_power": 0,
                     f"number.{cid}_current": 6}.items():
        rig.hass.states.set(eid, val)
    await rig.coord._async_update_data()


def _directly_called() -> set[str]:
    """Big methods some test calls by name (the static roots)."""
    return {name for _, name, where, _ in scan(ROOT)
            if where and not str(where[0]).startswith("via ")}


async def _uncovered() -> dict[str, int]:
    ran = await _executed_during_a_cycle()
    direct = _directly_called()
    return {name: size for size, name, _, _ in scan(ROOT)
            if name not in ran and name not in direct}


@pytest.mark.asyncio
async def test_no_new_unexecuted_assembly():
    uncovered = await _uncovered()
    new = set(uncovered) - set(KNOWN_UNEXECUTED)
    assert not new, (
        f"these coordinator methods are over {BIG_METHOD_LINES} lines and "
        f"nothing RUNS them: {sorted(new)}.\n"
        "A method this size is where arguments get derived and results get "
        "combined — the place every #778 defect lived. An AST guard proves a "
        "name is in scope; it cannot see a wrong formula. Give it a scenario "
        "test that runs it and asserts what it publishes (see "
        "tests/test_873_cycle_executes.py), or add it to KNOWN_UNEXECUTED "
        "with its size and a reason in the commit."
    )


@pytest.mark.asyncio
async def test_the_ledger_only_shrinks():
    """An entry that is now covered must be REMOVED, so the ledger keeps
    describing today rather than the day it was written."""
    uncovered = await _uncovered()
    stale = set(KNOWN_UNEXECUTED) - set(uncovered)
    assert not stale, (
        f"{sorted(stale)} are executed now — delete them from "
        "KNOWN_UNEXECUTED. A stale allowance quietly re-permits the gap."
    )


@pytest.mark.asyncio
async def test_the_main_cycle_and_what_it_drives_are_executed():
    """The prize: 2236 lines publishing 325 values — every sensor SEM
    exposes, every card field, every decision input — plus the assemblies
    that cycle drives. Thirteen test files mentioned it before #873; all of
    them via ``inspect.getsource``."""
    ran = await _executed_during_a_cycle()
    for name in ("_charger_step_fleet_start", "_charger_step_targets",
                 "_charger_step_decide", "_charger_step_owner_chain",
                 "_charger_step_state", "_charger_step_act"):
        assert name in ran, f"{name} did not execute during a charger cycle"
    for name in ("_async_update_data", "_update_analytics_phases",
                 "_update_ev_intelligence", "_build_charging_context",
                 "_build_system_status", "_record_forecast_horizons"):
        assert name in ran, f"{name} did not execute during a real cycle"
