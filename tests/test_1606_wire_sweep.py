"""(#1606) The wire sweep: house load -> peak slot -> clamp -> filter -> reconciler -> box.

Unit tests and the replay missed two timing faults in charger control: a restart
right after a peak pause, and a pause that stopped a car too late or too
often. ``tests/wire_sim.py`` drives the real chain on a 10 s clock. The fast
cases below pin the two faults. ``test_full_sweep`` is the tool: it runs only
when ``SEM_WIRE_SWEEP_OUT`` names a file (about 10 min, one process) and
writes one result per pattern. ``scripts/wire_sweep_compare.py`` reads two
such files. See docs/SIMULATION.md.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from itertools import product
from pathlib import Path

import pytest

from .wire_sim import HouseLoad, WireResult, wire_run

BASE_W = 1000.0
MIN_GAP_S = 120  # two stops closer than this are a flutter
RESTART_WAIT_S = 60  # the first start after room returns waits at least this
MIN_AMPS = 6

ON_TIMES = (10, 30, 60, 90, 150, 240, 400)
OFF_TIMES = (10, 30, 60, 120, 210, 400)
SWINGS_W = (2000, 3500, 5000)
LIMITS = ((4.2, 1), (4.2, 3), (6.0, 3), (6.0, 1), (9.0, 3))
START_OFFSETS = (0, 400)
MODES = (("always_max", False, False), ("always_max", False, True),
         ("solar_only", False, False), ("min_plus_solar", True, False))


def square(on: int, off: int, swing_w: float) -> HouseLoad:
    """Base load, plus ``swing_w`` for ``on`` s out of every ``on + off`` s."""
    return lambda t: BASE_W + (swing_w if (t % (on + off)) < on else 0.0)


def step_up(at_s: int, swing_w: float) -> HouseLoad:
    """Base load, plus ``swing_w`` from ``at_s`` on."""
    return lambda t: BASE_W + (swing_w if t >= at_s else 0.0)


def _room_returns(house: HouseLoad, after_s: int, high_w: float) -> int:
    """First second after ``after_s`` at which the house load is below ``high_w``."""
    t = after_s
    while house(t) >= high_w:
        t += 10
    return t


# (a) after a peak pause the restart is not at once, and it is at the minimum
def test_restart_after_pause_waits_and_starts_at_minimum():
    house = square(400, 400, 5000)
    run = wire_run(house, limit_kw=6.0)
    assert len(run.stops) >= 5, "the pattern must pause the car several times"
    checked = 0
    for stop in run.stops:
        later = [s for s in run.starts if s > stop]
        if not later:
            continue
        back = _room_returns(house, stop, BASE_W + 5000)
        first = later[0]
        assert first - back >= RESTART_WAIT_S, (stop, back, first)
        assert run.amps_at_start[first] == MIN_AMPS, (first, run.amps_at_start)
        checked += 1
    assert checked >= 5


# (b) a pause in a slot that runs above its target stops the car fast
@pytest.mark.parametrize("at_s,swing_w,limit_kw,phases", [
    (2300, 5000, 4.2, 1), (2300, 4000, 6.0, 3)])
def test_pause_in_a_slot_above_target_stops_quickly(at_s, swing_w, limit_kw, phases):
    run = wire_run(step_up(at_s, swing_w), limit_kw=limit_kw, phases=phases, secs=5400)
    stops = [s for s in run.stops if s >= at_s]
    assert stops, "the car must stop"
    assert stops[0] - at_s < 180, (at_s, stops)


# (c) a short load in a slot under its target does not stop the car
@pytest.mark.parametrize("limit_kw,phases,swing_w", [
    (6.0, 3, 3500), (4.2, 1, 2000), (9.0, 3, 5000)])
def test_one_minute_load_under_target_does_not_stop_the_car(limit_kw, phases, swing_w):
    run = wire_run(square(60, 1140, swing_w), limit_kw=limit_kw, phases=phases)
    assert run.starts, "the car must charge"
    assert run.stops == [], run.stops


# (d) no flutter: two stops are never closer than 120 s
@pytest.mark.parametrize("on,off,swing_w,limit_kw,phases", [
    (400, 400, 5000, 6.0, 3), (400, 300, 3500, 4.2, 3), (240, 210, 3500, 4.2, 1),
    (150, 120, 5000, 6.0, 1), (90, 60, 3500, 6.0, 3), (30, 30, 5000, 4.2, 3)])
def test_stops_are_not_closer_than_two_minutes(on, off, swing_w, limit_kw, phases):
    run = wire_run(square(on, off, swing_w), limit_kw=limit_kw, phases=phases)
    gaps = [b - a for a, b in zip(run.stops, run.stops[1:], strict=False)]
    assert all(g >= MIN_GAP_S for g in gaps), run.stops


def _result_row(run: WireResult, house: HouseLoad, limit_kw: float) -> list[float]:
    """[stops, worst slot over max(limit, house) in kW, shortest gap, starts].

    The first and the last slot are left out: each is seen only in part.
    """
    slots = sorted(run.slot_avg_kw)
    worst = max(
        run.slot_avg_kw[k] - max(limit_kw, _house_avg_kw(house, k)) for k in slots[1:-1])
    gaps = [b - a for a, b in zip(run.stops, run.stops[1:], strict=False)]
    return [len(run.stops), round(worst, 3), min(gaps) if gaps else 9999, len(run.starts)]


def _house_avg_kw(house: HouseLoad, slot: int) -> float:
    return sum(house(t) for t in range(slot * 900, (slot + 1) * 900, 10)) / 90 / 1000


def sweep() -> dict[str, list[float]]:
    """All patterns: 7 x 6 x 3 x 5 x 2 x 4 = 5040 runs of 4 h."""
    out: dict[str, list[float]] = {}
    grid = product(ON_TIMES, OFF_TIMES, SWINGS_W, LIMITS, START_OFFSETS, MODES)
    for on, off, swing, (limit, phases), offset, (mode, night, surface) in grid:
        house: Callable[[int], float] = square(on, off, swing)
        run = wire_run(house, limit_kw=limit, phases=phases, start_off=offset,
                       mode=mode, night=night, surface=surface)
        key = f"{on}/{off}/{swing}/{limit}/{phases}/{offset}/{mode}/{night}/{surface}"
        out[key] = _result_row(run, house, limit)
    return out


@pytest.mark.skipif(not os.environ.get("SEM_WIRE_SWEEP_OUT"),
                    reason="opt-in: set SEM_WIRE_SWEEP_OUT=<file> (about 10 minutes)")
def test_full_sweep():
    path = Path(os.environ["SEM_WIRE_SWEEP_OUT"])
    result = sweep()
    path.write_text(json.dumps(result), encoding="utf-8")
    assert len(result) == 5040
