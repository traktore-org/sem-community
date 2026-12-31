"""(#1530) A wide table of charger cycles, for an old-against-new compare.

Each row is one small house run through the REAL cycle (``CycleRig``):
real devices, the real per-charger loop, the real ``decide()``. A row
records what the cycle read, decided and sent:

* every ``decide()`` call: the inputs that come from the night gate
  (target, plan floor, plan hold) and the decision;
* every ``actuate()`` call: the decision that reached the charger;
* every Home Assistant service call;
* every night plan asked for;
* the charger states and reasons a user sees.

``build_table()`` returns ``{row key: digest}``. The digests of the code
before #1530 are in ``fixtures/1530_charger_cycle_table.txt``
(``tests/test_1530_one_deciding_path.py`` compares).

(#1539) The table was written again. 1,424 of the 5,928 rows moved; each has
a charger whose "At least" was never set, and no row with every "At least" set
moved. Every moved row is in one class (first match counts):

* 128, night, two chargers: the unset charger in Sun was left out while the
  other one opened the night. It now charges. The reported fault.
* 120, night, two chargers: the first is set to 0. The unset second one (60
  in Sun, 60 in the other modes) had that 0 copied and stood idle; it now
  charges to the 10 its card shows.
* 44, night, one unset charger in Sun: the night is open for it, so it has a
  night target, a plan and the "charging" state (it read "disabled" while it
  charged). In 38 the calls are the same, in 6 (the mode is changed to Sun in
  the night) it keeps the plan's current and does not drop to the lowest.
* 56, night, decision without a call: the unset charger in Sun has a plan, so
  "deadline floor 10 A" stands for "top-up at 6 A". The start steps are the
  same in the three cycles a row has.
* 2, day, cheap hour, first charger at 0: an unset second one in Sun + tariff
  now tops up from the grid; it had the first one's 0. No call: the start
  delay is longer than a row.
* 92, night: only a state or a reason code on the screen, as the night is
  open now.
* 982 (574 day, 408 night): the unset second charger's target reads 10, not
  the first one's 20 or 0. Same decision, only the kWh in it. 198 of them
  have the second charger in Off.

A charger in Off: no command and no change of what is asked of it in any row.
With the night open its release comes from the night pass (#740), with that
pass's reason text.

Written once more for a word on the screen: at night a charger with no car
reads "ready" (820 rows), also beside one that charges. No command, decision
or reason moved.

(#1553) Written again: the night gate is open while any charger that charges
tonight still needs its own "At least", not while the first one does. 428 of
the 5,928 rows moved, all at night with two chargers; no row with one
charger and no day row moved. The first charger's intent is the same in every
row. Every moved row is in one class:

* 24, the first charger is set to 0, the second in Sun + tariff at a dear
  hour: the second waits for its planned hours. It started at once at the
  lowest current. The reported fault, and the only rows where a call moved.
* 192, the first is set to 0: the second has a night plan, so "deadline
  floor" stands for "top-up at 6 A". The start steps are the same in the
  three cycles a row has.
* 54, the first is set to 0, the second in Now: only the night target and
  the state names, as the night is open.
* 158, the gate was open on a need nobody charges for tonight (that charger's
  car is away, or it is in Off): the gate is closed. No call and no intent
  moved. A charger in Off or set to 0 is released or idled by ``decide()``
  again, not by the night pass (#740), and has a state name of its own.

In the first three classes a first charger in Sun set to 0, or in Off, leaves
the loop while the night is open for the second one: the night pass keeps it
stopped (#740), as it did for a second charger.

Only the night clock, the price level and the night plan are set. The
clock stands still: every row starts at the same noon and each cycle is
ten seconds after the one before, so no row depends on when or how fast
it runs.
"""
from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import replace

from custom_components.solar_energy_management.coordinator.ev_tariff_planner import (
    NightChargePlan,
)

from .cycle_rig import CycleRig

MODES = ("off", "solar_only", "solar_plus_battery", "min_plus_solar",
         "always_max", "solar_plus_cheap")
#: the modes a plan can ask to wait for a cheap hour
_TARIFF_MODES = ("solar_plus_cheap",)

HOUSE = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "battery_capacity_kwh": 15.0,
    "battery_reserve_soc": 20,
    # what a new install has: a house-wide "At least" of 10 kWh
    "daily_ev_target": 10,
}

#: the per-charger "At least": still open, met, or not set on the charger
TARGETS = {"open": 20, "met": 0, "none": None}


def _charger(cid, mode, *, target="open", phases=3):
    c = {
        "id": cid, "name": cid, "ev_min_current": 6, "ev_max_current": 16,
        "ev_phases": phases, "ev_voltage": 230,
        "ev_current_control_entity": f"number.{cid}_current",
        "ev_connected_sensor": f"binary_sensor.{cid}_connected",
        "ev_power_sensor": f"sensor.{cid}_power",
        "charge_mode": mode, "ev_target_type": "kwh",
    }
    if TARGETS[target] is not None:
        c["daily_ev_target"] = TARGETS[target]
    return c


def _row(night, sun, soc, level, wait, chargers, flip=None):
    """One row. ``chargers``: (mode, target, phases, plugged, draw_w) each."""
    return {"night": night, "sun": sun, "soc": soc, "level": level,
            "wait": wait, "chargers": [list(c) for c in chargers],
            "flip": flip}


def key_of(row) -> str:
    cars = "+".join(
        f"{m}/{t}/{p}ph/{'in' if plug else 'out'}/{draw}W"
        for m, t, p, plug, draw in row["chargers"])
    flip = f"|flip={row['flip']}" if row["flip"] else ""
    return (f"{'night' if row['night'] else 'day'}|sun={row['sun']}"
            f"|soc={row['soc']}|price={row['level']}|wait={int(row['wait'])}"
            f"|{cars}{flip}")


def rows():
    """The grid: modes × plugged × sun × night × battery × target × price
    × phases for one charger; mode pairs for two; a mode change at night."""
    out = []
    # one charger
    for (mode, plug, night, sun, soc, target, cheap, phases) in itertools.product(
            MODES, (True, False), (True, False), (0, 2000, 8000),
            (20, 50, 95), ("open", "met", "none"), (True, False), (1, 3)):
        if night and sun:
            continue                       # the sun is down at night
        out.append(_row(
            night, sun, soc, "cheap" if cheap else "expensive",
            wait=not cheap,
            chargers=[(mode, target, phases, plug, 0)]))
    # one charger that draws (a start by hand, or a running charge)
    for mode, night, target in itertools.product(
            MODES, (True, False), ("open", "met", "none")):
        out.append(_row(night, 0 if night else 8000, 50, None, False,
                        chargers=[(mode, target, 3, True, 4140)]))
    # two chargers: every mode pair
    for (m1, m2, plugs, night, target, wait) in itertools.product(
            MODES, MODES,
            ((True, True), (True, False), (False, True), (False, False)),
            (True, False),
            (("open", "open"), ("met", "open"), ("open", "met"),
             ("none", "none"), ("open", "none"), ("met", "none"),
             ("none", "open")),
            (True, False)):
        out.append(_row(
            night, 0 if night else 8000, 50,
            "expensive" if wait else "cheap", wait,
            chargers=[(m1, target[0], 3, plugs[0], 0),
                      (m2, target[1], 3, plugs[1], 0)]))
    # two chargers at night, the second one draws
    for m1, m2, target in itertools.product(
            MODES, MODES, (("open", "open"), ("met", "none"))):
        out.append(_row(True, 0, 50, None, False,
                        chargers=[(m1, target[0], 3, True, 0),
                                  (m2, target[1], 3, True, 4140)]))
    # a mode change at night, seen over five cycles (the two-cycle vote)
    for m1, m2, target in itertools.product(MODES, MODES, ("open", "none")):
        if m1 == m2:
            continue
        out.append(_row(True, 0, 50, None, False,
                        chargers=[(m1, target, 3, True, 0)], flip=m2))
    return out


def _decision_row(d):
    return [d.charger_id, d.mode, d.intent.value, int(d.commanded_amps or 0),
            str(d.reason_code or ""), bool(d.bridgeable),
            bool(getattr(d, "safety_stop", False)), d.reason]


CLOCK_START = "2026-06-15 12:00:00+02:00"


def run(row, clock):
    """Run one row; return everything the cycles read, decided and sent.
    ``clock`` is the stopped clock (``freezegun``), moved here."""
    from custom_components.solar_energy_management.coordinator import (
        actuate as actuate_mod,
        decide as decide_mod,
    )

    chargers = [_charger(f"c{i + 1}", m, target=t, phases=p)
                for i, (m, t, p, _plug, _draw) in enumerate(row["chargers"])]
    draw = sum(d for *_x, d in row["chargers"])
    states = {"sensor.solar": row["sun"], "sensor.batt": 0,
              "sensor.soc": row["soc"],
              # export is +, import is −
              "sensor.grid": row["sun"] - 500 - draw}
    clock.move_to(CLOCK_START)
    for c, (_m, _t, _p, plug, car_w) in zip(
            chargers, row["chargers"], strict=True):
        states[f"binary_sensor.{c['id']}_connected"] = "on" if plug else "off"
        states[f"number.{c['id']}_current"] = 0
        states[f"sensor.{c['id']}_power"] = car_w
    rig = CycleRig(config=dict(HOUSE), chargers=chargers, states=states)
    coord = rig.coord
    coord.time_manager.is_night_mode = lambda: row["night"]
    # the battery level counts from the first cycle (a first read is
    # otherwise taken only once it has repeated, #1284)
    coord._sensor_reader._last_valid_soc = float(row["soc"])

    plans = []

    def _plan(cfg, target, energy=None, night_over=False):
        plans.append([cfg.get("id"), round(float(target), 3), bool(night_over)])
        return NightChargePlan(
            should_wait_for_cheap=(
                row["wait"] and cfg.get("charge_mode") in _TARIFF_MODES),
            deadline_amps=10, reason="table plan")

    coord._compute_night_plan = _plan
    _fleet = coord._build_fleet_cycle_state
    coord._build_fleet_cycle_state = lambda power, energy: replace(
        _fleet(power, energy), tariff_level=row["level"])

    decided, sent = [], []
    real_decide, real_actuate = decide_mod.decide, actuate_mod.actuate

    def _decide(view):
        d = real_decide(view)
        decided.append([
            view.power.charger_id, view.mode, bool(view.fleet.is_night),
            None if view.target_kwh is None else round(view.target_kwh, 3),
            int(view.deadline_amps), int(view.top_up_amps),
            bool(view.plan.hold), bool(view.departure_floor),
            bool(view.soc_ceiling_reached), bool(view.power.car_absent),
            _decision_row(d)])
        return d

    async def _actuate(decision, adapter, power, *args, **kwargs):
        sent.append(_decision_row(decision) + [
            bool(kwargs.get("yielded", False)),
            bool(kwargs.get("observer", False)),
            kwargs.get("phase_override")])
        return await real_actuate(decision, adapter, power, *args, **kwargs)

    decide_mod.decide, actuate_mod.actuate = _decide, _actuate
    ticks = []
    try:
        import asyncio

        async def _go():
            seen = 0
            for n in range(5 if row["flip"] else 3):
                if row["flip"] and n == 2:
                    coord.config["ev_chargers"][0]["charge_mode"] = row["flip"]
                del plans[:], decided[:], sent[:]
                clock.tick(10)
                res = await rig.tick()
                calls = rig.calls
                shown = {
                    k: (v if isinstance(v, (int, float, bool, type(None)))
                        else str(getattr(v, "value", v)))
                    for k, v in sorted(res.items())
                    if k in ("charging_state", "charging_strategy",
                             "charging_strategy_reason",
                             "charging_strategy_reason_code",
                             "night_charging_status", "solar_charging_status")
                    or (k.startswith("charger_") and k.endswith(
                        ("_charging_state", "_strategy", "_commanded_current")))
                }
                ticks.append({
                    "decide": list(decided), "actuate": list(sent),
                    "plans": list(plans), "calls": calls[seen:],
                    "shown": shown,
                    "night_targets": {
                        k: round(float(v), 3) for k, v in sorted((getattr(
                            coord, "_night_target_per_charger_map", None)
                            or {}).items())},
                    "night_plans": sorted(
                        getattr(coord, "_night_plan_per_charger", None) or {}),
                })
                seen = len(calls)

        asyncio.run(_go())
    finally:
        decide_mod.decide, actuate_mod.actuate = real_decide, real_actuate
    return ticks


def digest(obj) -> str:
    return hashlib.sha1(json.dumps(
        obj, sort_keys=True, default=str).encode()).hexdigest()[:12]


def build_table(part=None, parts=1, with_rows=False):
    """``{key: digest}`` for every row (or every ``parts``-th from ``part``)."""
    import freezegun

    out = {}
    with freezegun.freeze_time(CLOCK_START) as clock:
        for i, row in enumerate(rows()):
            if part is not None and i % parts != part:
                continue
            result = run(row, clock)
            out[key_of(row)] = result if with_rows else digest(result)
    return out


# ─────────────────────────────────────────────────────────────────
# The fleet state name and the night gate, over runs of four cycles
# ─────────────────────────────────────────────────────────────────

#: a charger whose mode charges at night, and one whose mode does not
_NIGHT_MODE, _DAY_MODE = "min_plus_solar", "solar_only"


def state_runs():
    """Runs of four cycles: ``(key, [step, ...])``; a step is ``(night,
    connected, mode charges at night, target kWh, tariff wait, battery
    level, amps, strategy)``."""
    out = []
    # night: the two-cycle vote, the car, the target and the tariff wait
    for modes in itertools.product((True, False), repeat=4):
        for cars in ((1, 1, 1, 1), (1, 0, 1, 1), (0, 1, 1, 0)):
            for target in (5.0, 0.11, 0.1, 0.05):
                for wait in (True, False):
                    for nights in ((1, 1, 1, 1), (1, 0, 1, 1)):
                        steps = [(bool(nights[i]), bool(cars[i]), modes[i],
                                  target, wait, 50.0, 0.0, "idle")
                                 for i in range(4)]
                        out.append((
                            f"n{''.join(map(str, nights))}"
                            f"|car{''.join(map(str, cars))}"
                            f"|mode{''.join(str(int(m)) for m in modes)}"
                            f"|t{target}|w{int(wait)}", steps))
    # day: the names the day half gives
    for soc, amps, strategy, car, full in itertools.product(
            (20.0, 50.0, 95.0), (0.0, 8.0),
            ("idle", "charge_at_amps", "charge_max", "disable", "release"),
            (True, False), (True, False)):
        steps = [(False, car, True, 0.0 if full else 5.0, False, soc,
                  amps if i else 0.0, strategy) for i in range(4)]
        out.append((f"day|soc{soc}|a{amps}|{strategy}|car{int(car)}"
                    f"|full{int(full)}", steps))
    return out


def state_context(step):
    from custom_components.solar_energy_management.coordinator.charging_control import (
        ChargingContext,
    )
    night, car, _mode, target, wait, soc, amps, strategy = step
    return ChargingContext(
        ev_connected=car, battery_soc=soc,
        battery_too_low=soc < 30, battery_needs_priority=soc < 30,
        calculated_current=amps, charging_strategy=strategy,
        # by day the target is the ceiling; at night the floor
        soc_limit_active=(not night and target <= 0.1),
        night_target_kwh=target, night_tariff_wait=wait)


def state_config(step):
    return {"battery_priority_soc": 30, "ev_chargers": [
        # (#1539) a Sun charger set to 0: one never set charges at night too
        {"id": "c1", "charge_mode": _NIGHT_MODE if step[2] else _DAY_MODE,
         "daily_ev_target": 0}]}


def state_names():
    """``{key: [state name per cycle]}`` from the state machine alone."""
    from unittest.mock import MagicMock

    from custom_components.solar_energy_management.coordinator.charging_control import (
        ChargingStateMachine,
    )
    out = {}
    for key, steps in state_runs():
        config = state_config(steps[0])
        tm = MagicMock()
        sm = ChargingStateMachine(MagicMock(), config, tm)
        names = []
        for step in steps:
            config["ev_chargers"] = state_config(step)["ev_chargers"]
            tm.is_night_mode.return_value = step[0]
            names.append(str(sm.update_state(state_context(step))))
        out[key] = names
    return out
