"""#1420 — the phase guard lowers a yielded charger before it stops it.

The reporter (2× Wallbox, both yielded to another app that runs the charge
through the car) watched L1 fall 9 → 2 → 0 → −1 A over five minutes while
the charger kept full current, until the guard stopped it hard.

With the per-charger setting ``phase_guard_lower_first`` ON, the guard first
writes a LOWER current to the charger's current number (one write, through
the one send seam, recorded as owed), and the hand-back gives the amps back
when every phase has room. It stops the charger only when even the minimum
is too much. OFF (the default) is today's behaviour.

The real coordinator cycle (``CycleRig``), devices, adapters and send seam.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from .cycle_rig import CycleRig
from .test_1420_guard_stops_a_drawing_charger import WIRED, _charger, _fresh

T0 = datetime(2026, 11, 26, 0, 5, tzinfo=timezone.utc).timestamp()
LIMIT_A = 23


def _rig(*, lower_first=True, yield_mode=True, cids=("links",)):
    chargers = []
    for i, cid in enumerate(cids):
        c = _charger(cid, i + 1)
        c["phase_guard_lower_first"] = bool(lower_first)
        if not yield_mode:
            c["external_control_mode"] = "none"
        chargers.append(c)
    rig = CycleRig(config=dict(WIRED), chargers=chargers)
    for cid in cids:
        rig.coord._ev_devices[cid].start_stop_entity = f"switch.{cid}_enable"
    _fresh(rig)
    return rig


def _values(*, headroom_a, set_a=14.0, draw_a=None, enable="on"):
    """One charger, Links, draws ``draw_a`` (default: what its number says)
    on all three phases; the house takes the rest so the smallest margin is
    ``headroom_a``."""
    draw = set_a if draw_a is None else draw_a
    on = enable == "on"
    draw = draw if on else 0.0
    total = LIMIT_A - headroom_a
    return {
        "sensor.solar": 0.0, "sensor.batt": 0.0, "sensor.soc": 40.0,
        "sensor.grid": -(3 * total * 230),
        "sensor.ev": draw * 3 * 230,
        "sensor.links_power": draw * 3 * 230,
        "binary_sensor.links_connected": "on",
        "switch.links_enable": enable,
        "number.links_current": set_a,
        "sensor.l1": (round(total, 1), {"unit_of_measurement": "A"}),
        "sensor.l2": (round(max(0.0, total - 3), 1), {"unit_of_measurement": "A"}),
        "sensor.l3": (round(max(0.0, total - 3), 1), {"unit_of_measurement": "A"}),
    }


async def _cycle(rig, freezer, t, values):
    freezer.move_to(datetime.fromtimestamp(t, tz=timezone.utc))
    for eid, val in values.items():
        rig.hass.states.set(eid, val)
    await rig.coord._async_update_data()


def _sets(rig):
    """Current writes other than the stop's own 0 A (today's stop writes
    0 A and turns the switch off; that is the stop, not a lowering)."""
    return [c for c in rig.calls
            if c[0] == "number" and c[1] == "set_value"
            and (c[2] or {}).get("entity_id") == "number.links_current"
            and float((c[2] or {}).get("value") or 0) != 0]


def _stops(rig):
    return [c for c in rig.calls
            if c[:2] == ("switch", "turn_off")
            and (c[2] or {}).get("entity_id") == "switch.links_enable"]


async def _run(rig, freezer, steps, t=T0):
    for values in steps:
        await _cycle(rig, freezer, t, values)
        t += 10
    return t


@pytest.mark.asyncio
async def test_the_reporters_ramp_is_lowered_before_any_stop(freezer):
    """Headroom 9 → 2 → 0 → −1 A with Links at 14 A: nothing at 9 and 2;
    at 0 A the current is lowered (14 − 2 = 12 A); at −1 A with Links at
    12 A it is lowered again (12 − 3 = 9 A). No stop."""
    rig = _rig()
    await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
               + [_values(headroom_a=2.0)] * 2)
    assert _sets(rig) == [] and _stops(rig) == []
    t = await _run(rig, freezer, [_values(headroom_a=0.0)],
                   t=T0 + 1000)
    assert [c[2]["value"] for c in _sets(rig)] == [12]
    # the meter shows the 12 A for two minutes (the pause between steps)
    t = await _run(rig, freezer, [_values(headroom_a=2.0, set_a=12.0)] * 12, t=t)
    await _run(rig, freezer, [_values(headroom_a=-1.0, set_a=12.0)], t=t)
    assert [c[2]["value"] for c in _sets(rig)] == [12, 9]
    assert _stops(rig) == [], "lowering was enough: no stop"
    rec = rig.coord._guard_stops["links"]
    assert rec.get("lowered") is True
    # the undo sets back what the OTHER app had, not SEM's first step
    assert [r["data"]["value"] for r in rec["restores"]] == [14.0]


@pytest.mark.asyncio
async def test_the_amps_come_back_when_the_phases_have_room(freezer):
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=0.0)])
    assert [c[2]["value"] for c in _sets(rig)] == [12]
    # the house load drops: 12 A drawn, 10 A free on every phase
    for _ in range(12):
        await _cycle(rig, freezer, t, _values(headroom_a=10.0, set_a=12.0))
        t += 10
    assert [c[2]["value"] for c in _sets(rig)] == [12, 14.0]
    assert _stops(rig) == []


@pytest.mark.asyncio
async def test_still_too_much_at_the_minimum_stops_and_hands_back_both(freezer):
    """Lowered to 6 A and the phase is still over: stop as today. The
    hand-back switches it on AND gives the other app's 14 A back."""
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=-6.0)])
    assert [c[2]["value"] for c in _sets(rig)] == [6]
    t = await _run(rig, freezer, [_values(headroom_a=-3.0, set_a=6.0)] * 2, t=t)
    assert _stops(rig), "even the minimum is too much: the guard stops it"
    rec = rig.coord._guard_stops["links"]
    kinds = sorted((r["domain"], r["service"]) for r in rec["restores"])
    assert kinds == [("number", "set_value"), ("switch", "turn_on")]
    assert not rec.get("lowered")
    # room for the whole 14 A again
    for _ in range(20):
        await _cycle(rig, freezer, t,
                     _values(headroom_a=21.0, set_a=0.0, enable="off"))
        t += 10
    assert ("switch", "turn_on", {"entity_id": "switch.links_enable"}) in rig.calls
    assert 14.0 in [c[2]["value"] for c in _sets(rig)]


@pytest.mark.asyncio
async def test_the_other_app_raising_it_again_is_not_fought(freezer):
    """SEM lowered to 12 A; the other app sets 16 A. The record is dropped
    and SEM does not lower that charger again for 30 minutes — near the
    limit nothing is written; over it, the guard stops it as today."""
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=0.0)])
    t = await _run(rig, freezer, [_values(headroom_a=2.0, set_a=12.0)] * 2, t=t)
    t = await _run(rig, freezer, [_values(headroom_a=0.0, set_a=16.0)] * 3, t=t)
    assert [c[2]["value"] for c in _sets(rig)] == [12], (
        "the other app's 16 A is never lowered again inside the lock-out")
    assert "links" not in (rig.coord._guard_stops or {})
    await _run(rig, freezer, [_values(headroom_a=-1.0, set_a=16.0)] * 2, t=t)
    assert _stops(rig), "the fuse still comes first"
    assert [c[2]["value"] for c in _sets(rig)] == [12]


@pytest.mark.asyncio
async def test_a_restart_after_the_lowering_still_gives_the_amps_back(freezer):
    from custom_components.solar_energy_management.coordinator import (
        charger_owner as owner,
    )
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=0.0)])
    blob = owner.to_store(rig.coord)
    rig2 = _rig()
    owner.from_store(rig2.coord, blob)
    for _ in range(12):
        await _cycle(rig2, freezer, t, _values(headroom_a=10.0, set_a=12.0))
        t += 10
    assert [c[2]["value"] for c in _sets(rig2)] == [14.0]


@pytest.mark.asyncio
async def test_off_by_default_is_todays_stop(freezer):
    rig = _rig(lower_first=False)
    await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
               + [_values(headroom_a=-1.0)] * 2)
    assert _sets(rig) == []
    assert _stops(rig)


@pytest.mark.asyncio
async def test_a_charger_sem_steers_is_unchanged(freezer):
    """The setting is about chargers another app runs. On a charger SEM
    steers, its own clamp already lowers the current (#1048); the calls are
    the same with the setting on or off."""
    calls = {}
    for on in (False, True):
        rig = _rig(lower_first=on, yield_mode=False)
        await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=0.0)] * 2 + [_values(headroom_a=-1.0)] * 2)
        calls[on] = list(rig.calls)
    assert calls[True] == calls[False]


@pytest.mark.asyncio
async def test_observer_mode_sends_nothing(freezer):
    """The guard does not enforce in observer mode (it neither stops nor
    lowers); the setting changes nothing there."""
    rig = _rig()
    rig.coord._observer_mode = True
    await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
               + [_values(headroom_a=0.0)] + [_values(headroom_a=-1.0)] * 2)
    assert _sets(rig) == [] and _stops(rig) == []


def test_a_stop_after_a_lowering_keeps_both_undo_steps():
    from custom_components.solar_energy_management.coordinator import (
        guard_hand_back as ghb,
    )
    lowered = {"restores": [{"domain": "number", "service": "set_value",
                             "data": {"entity_id": "number.x", "value": 14.0},
                             "entity_id": "number.x", "left": 9.0, "target": 14.0}],
               "undoable": True, "stopped_at": 100.0, "reason": "lowered",
               "draw_a": 5.0, "prior_a": 14.0, "lowered": True,
               "failures": 0, "next_try_at": 0.0, "handed_back_at": 0.0,
               "left_off": False, "done": [], "confirmed": False}
    stop = {"restores": [{"domain": "switch", "service": "turn_on",
                          "data": {"entity_id": "switch.x"},
                          "entity_id": "switch.x", "left": "off", "target": "on"}],
            "undoable": True, "stopped_at": 200.0, "reason": "stop",
            "draw_a": 9.0}
    out = ghb.merge_stop(lowered, stop, now=200.0)
    ents = sorted(r["entity_id"] for r in out["restores"])
    assert ents == ["number.x", "switch.x"]
    assert out["lowered"] is False
    assert out["draw_a"] == 14.0, "the hand-back needs room for the whole 14 A"


@pytest.mark.asyncio
async def test_no_second_lowering_before_the_first_is_seen(freezer):
    """A cloud box shows SEM's write a poll later. Until then a different
    value may be the other app's: the guard waits, it does not lower on top."""
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
                   + [_values(headroom_a=0.0)])
    # the box still reads the other app's 14 A (SEM's 12 A not shown yet),
    # and the phase is now over: no second write, and the fuse still stops
    await _run(rig, freezer, [_values(headroom_a=-1.0, set_a=14.0)] * 2, t=t)
    assert [c[2]["value"] for c in _sets(rig)] == [12]


def test_the_hold_off_survives_a_restart():
    import time
    from types import SimpleNamespace
    from custom_components.solar_energy_management.coordinator import (
        guard_hand_back as ghb,
    )
    a = SimpleNamespace(_guard_stops={}, _guard_lower_fought={"links": time.time()})
    blob = ghb.to_store(a)
    b = SimpleNamespace(_guard_stops={})
    ghb.from_store(b, blob)
    assert "links" in b._guard_lower_fought
    assert ghb.lower_held(b, "links") is True
    assert "_lower_fought" not in b._guard_stops


# ── independent review (F1, F2, clock) ─────────────────────────────────

@pytest.mark.asyncio
async def test_switch_off_stop_on_a_number_only_charger_is_a_stop(freezer):
    """F1: with the switch OFF, a guard stop of a yielded charger that has
    only a current number (no start/stop switch) writes only number
    entries. It is a STOP: the record is not "lowered" and SEM holds the
    charger off until it hands it back, as before #1420."""
    from custom_components.solar_energy_management.coordinator import (
        guard_hand_back as ghb,
    )
    rig = _rig(lower_first=False)
    rig.coord._ev_devices["links"].start_stop_entity = None
    await _run(rig, freezer, [_values(headroom_a=9.0)] * 3
               + [_values(headroom_a=-1.0)] * 2)
    rec = rig.coord._guard_stops["links"]
    assert all(r["domain"] == "number" for r in rec["restores"])
    assert "lowered" not in rec, rec
    assert ghb.holds(rig.coord, "links") is True


@pytest.mark.asyncio
async def test_step_downs_are_paced(freezer):
    """F2: the margin stays under the recovery margin for ten cycles
    (100 s) and the box shows each write at once. One step down, then
    the guard waits for the meter (the hand-back's own pause between two
    writes) — not one write per cycle."""
    rig = _rig()
    t = await _run(rig, freezer, [_values(headroom_a=9.0)] * 3)
    set_a = 14.0
    for _ in range(10):
        await _cycle(rig, freezer, t, _values(headroom_a=1.0, set_a=set_a))
        t += 10
        if _sets(rig):
            set_a = float(_sets(rig)[-1][2]["value"])
    assert len(_sets(rig)) == 1, _sets(rig)


def test_the_hold_off_ignores_a_clock_jump_back(freezer):
    """The 30-min hold reads HA's clock; a hold stamped in the "future"
    (the clock jumped back) is over, never longer."""
    from datetime import timedelta
    from types import SimpleNamespace
    from homeassistant.util import dt as dt_util
    from custom_components.solar_energy_management.coordinator import (
        guard_hand_back as ghb,
    )
    freezer.move_to(datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc))
    now = dt_util.utcnow()
    held = SimpleNamespace(_guard_stops={},
                           _guard_lower_fought={"links": now.timestamp() - 60})
    assert ghb.lower_held(held, "links") is True
    ahead = SimpleNamespace(_guard_stops={}, _guard_lower_fought={
        "links": (now + timedelta(hours=2)).timestamp()})
    assert ghb.lower_held(ahead, "links") is False
