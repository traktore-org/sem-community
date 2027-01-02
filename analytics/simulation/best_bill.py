"""(#1614) The best possible bill for recorded hours.

The pack's hours are chosen with the whole stretch known in advance. The
sun, the house, the car and the prices stay as given; only the pack and
the grid change. One hour moves energy as ``battery_sim`` moves it, so a
bill from here and a simulated bill compare like with like.

The best plan keeps what SEM keeps: the reserve, the pack's power, the
share of a deficit the real pack left to the grid (``uncovered``), the
car's floor, the limit on a charge from the grid, and no sale from the
pack to the grid.

How. Backwards over the hours, on a grid of pack levels: what the rest of
the stretch costs from each level. Between two grid levels the cost is
read on the straight line. Then one walk forwards from the start level,
with the pack's level exact: it gives a plan that can be run and that
plan's own cost. So the number is a bill a plan with foresight reaches;
a finer grid may find a slightly lower one.

Pure: no Home Assistant, no clock.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence

from .balance import one_way

#: a level change below this (kWh) is none
_EPS = 1e-9

#: the grid of pack levels, kWh between two of them
DEFAULT_STEP_KWH = 0.1


@dataclass(frozen=True)
class BestHour:
    """One hour's inputs, kWh and money per kWh. ``uncovered``: the share
    of a deficit the real pack left to the grid. ``two_way``: kWh the meter
    bought and sold inside the hour (kept as recorded).
    ``grid_charge_limit_kwh``: the most a charge may take from the grid
    (``None``: no limit). ``car_floor_kwh``: the car may take the pack only
    down to here (``None``: the reserve)."""

    solar: float
    home: float
    ev: float
    import_rate: float
    export_rate: float
    uncovered: float = 0.0
    two_way: float = 0.0
    grid_charge_limit_kwh: Optional[float] = None
    car_floor_kwh: Optional[float] = None


@dataclass(frozen=True)
class BestRow:
    """What the best plan did in one hour (AC kWh, money)."""

    soc_start_kwh: float
    soc_end_kwh: float
    grid_import: float
    grid_export: float
    battery_charge: float
    battery_discharge: float
    grid_charge: float
    net_cost: float


@dataclass(frozen=True)
class BestBill:
    """The best plan for a stretch. ``cost``: the net cost of all hours.
    ``end_kwh``: the pack at the end."""

    cost: float
    end_kwh: float
    grid_charge_kwh: float
    rows: List[BestRow]


class _Hour:
    """An hour, made ready once."""

    __slots__ = ("surplus", "deficit", "house_need", "car_need", "keep",
                 "rin", "rout", "two_way", "const", "gmax", "car_floor")

    def __init__(self, h: BestHour, floor_kwh: float) -> None:
        net = float(h.solar) - float(h.home) - float(h.ev)
        self.surplus = max(0.0, net)
        self.deficit = max(0.0, -net)
        self.house_need = min(self.deficit,
                              max(0.0, float(h.home) - float(h.solar)))
        self.car_need = self.deficit - self.house_need
        self.keep = 1.0 - min(1.0, max(0.0, float(h.uncovered)))
        self.rin = float(h.import_rate)
        self.rout = float(h.export_rate)
        self.two_way = max(0.0, float(h.two_way))
        self.const = self.two_way * (self.rin - self.rout)
        self.gmax = (None if h.grid_charge_limit_kwh is None
                     else max(0.0, float(h.grid_charge_limit_kwh)))
        self.car_floor = (floor_kwh if h.car_floor_kwh is None
                          else max(floor_kwh, float(h.car_floor_kwh)))


class _Pack:
    __slots__ = ("cap", "floor", "max_c", "max_d", "eff", "step", "n")

    def __init__(self, cap: float, floor: float, max_c: float, max_d: float,
                 eff: float, step: float) -> None:
        self.cap = cap
        self.floor = floor
        self.max_c = max_c
        self.max_d = max_d
        self.eff = eff
        self.n = max(1, int(math.ceil(cap / step - 1e-9)))
        self.step = cap / self.n


def _drawn_max(h: _Hour, s: float, p: _Pack) -> float:
    """The most (kWh in the cells) the pack may give up this hour from
    level ``s``: the house first to the reserve, then the car to its
    floor, as ``battery_sim._self_consume``."""
    if h.deficit <= 0.0:
        return 0.0
    dh = min(h.house_need * h.keep, p.max_d, max(0.0, s - p.floor) * p.eff)
    dc = min(h.car_need * h.keep, max(0.0, p.max_d - dh),
             max(0.0, s - dh / p.eff - h.car_floor) * p.eff)
    return (dh + dc) / p.eff


def _stored_max(h: _Hour, s: float, p: _Pack) -> tuple[float, float]:
    """``(from the sun, in all)``: the most (kWh in the cells) the pack
    may take this hour from level ``s``."""
    room_ac = max(0.0, p.cap - s) / p.eff
    sun = min(h.surplus, p.max_c, room_ac)
    total = min(p.max_c, room_ac)
    if h.gmax is not None:
        total = min(total, h.surplus + h.gmax)
    return sun * p.eff, max(sun, total) * p.eff


def _value(v: Sequence[float], x: float, p: _Pack) -> float:
    """``v`` at level ``x``, on the straight line between two grid levels."""
    q = x / p.step
    j = int(q)
    if j >= p.n:
        return v[p.n]
    if j < 0:
        return v[0]
    f = q - j
    return v[j] + f * (v[j + 1] - v[j])


def _best_move(h: _Hour, s: float, v: Sequence[float],
               p: _Pack) -> tuple[float, float]:
    """``(cost of this hour and the rest, the level to end the hour at)``
    from level ``s``, with ``v`` the cost of the rest per grid level."""
    eff, step = p.eff, p.step
    rin, rout = h.rin, h.rout
    surplus, deficit = h.surplus, h.deficit
    # stand still
    best = deficit * rin - surplus * rout + _value(v, s, p)
    best_x = s
    lo = s - _drawn_max(h, s, p)
    sun_top, top = _stored_max(h, s, p)
    sun_top += s
    top += s
    # down: the pack covers part of the deficit
    if lo < s - _EPS:
        j = int(math.ceil(lo / step - 1e-9))
        x = j * step
        while x < s - _EPS:
            c = (deficit - (s - x) * eff) * rin + v[j]
            if c < best:
                best, best_x = c, x
            j += 1
            x = j * step
        c = (deficit - (s - lo) * eff) * rin + _value(v, lo, p)
        if c < best:
            best, best_x = c, lo
    # up: the sun first, then the grid
    if top > s + _EPS:
        j = int(math.floor(s / step + 1e-9)) + 1
        x = j * step
        while x <= top + _EPS and j <= p.n:
            if x > s + _EPS:
                ac = (x - s) / eff
                sun = ac if ac < surplus else surplus
                c = ((deficit + ac - sun) * rin - (surplus - sun) * rout
                     + v[j])
                if c < best:
                    best, best_x = c, x
            j += 1
            x = j * step
        for x in (sun_top, top):
            if x > s + _EPS:
                ac = (x - s) / eff
                sun = ac if ac < surplus else surplus
                c = ((deficit + ac - sun) * rin - (surplus - sun) * rout
                     + _value(v, x, p))
                if c < best:
                    best, best_x = c, x
    return best + h.const, best_x


def _row(h: _Hour, s: float, x: float, p: _Pack) -> BestRow:
    """The hour's flows for the move ``s`` → ``x``."""
    charge = discharge = grid_charge = 0.0
    imp, exp = h.deficit, h.surplus
    if x > s + _EPS:
        charge = (x - s) / p.eff
        sun = min(charge, h.surplus)
        grid_charge = charge - sun
        imp = h.deficit + grid_charge
        exp = h.surplus - sun
    elif x < s - _EPS:
        discharge = (s - x) * p.eff
        imp = max(0.0, h.deficit - discharge)
    return BestRow(
        soc_start_kwh=s, soc_end_kwh=x,
        grid_import=imp + h.two_way, grid_export=exp + h.two_way,
        battery_charge=charge, battery_discharge=discharge,
        grid_charge=grid_charge,
        net_cost=imp * h.rin - exp * h.rout + h.const)


def best_bill(hours: Sequence[BestHour], *, capacity_kwh: float,
              floor_kwh: float, start_kwh: float,
              max_charge_kwh: float, max_discharge_kwh: float,
              roundtrip: float, end_value: float = 0.0,
              step_kwh: float = DEFAULT_STEP_KWH) -> BestBill:
    """The best plan for ``hours`` (oldest first).

    ``floor_kwh``: the reserve. ``max_charge_kwh`` / ``max_discharge_kwh``:
    the pack's AC limit for one hour. ``end_value``: what a kWh in the
    cells is worth at the end (money); 0 lets the plan end empty.
    ``step_kwh``: the grid of pack levels."""
    cap = max(0.0, float(capacity_kwh))
    if cap <= 0.0 or not hours:
        # no pack: every hour buys its deficit and sells its surplus
        none = _Pack(1.0, 0.0, 0.0, 0.0, 1.0, 1.0)
        rows = [_row(_Hour(bh, 0.0), 0.0, 0.0, none) for bh in hours]
        return BestBill(cost=sum(r.net_cost for r in rows), end_kwh=0.0,
                        grid_charge_kwh=0.0, rows=rows)
    p = _Pack(cap, min(cap, max(0.0, float(floor_kwh))),
              max(0.0, float(max_charge_kwh)),
              max(0.0, float(max_discharge_kwh)),
              one_way(roundtrip), max(1e-3, float(step_kwh)))
    ready = [_Hour(bh, p.floor) for bh in hours]
    levels = [i * p.step for i in range(p.n + 1)]
    # backwards: the cost of the rest, per hour and grid level
    after: List[List[float]] = [[]] * (len(ready) + 1)
    after[len(ready)] = [-lv * float(end_value) for lv in levels]
    for t in range(len(ready) - 1, -1, -1):
        v = after[t + 1]
        h = ready[t]
        after[t] = [_best_move(h, s, v, p)[0] for s in levels]
    # forwards: the plan itself, the level exact
    s = min(cap, max(0.0, float(start_kwh)))
    rows = []
    for t, h in enumerate(ready):
        _, x = _best_move(h, s, after[t + 1], p)
        x = min(cap, max(0.0, x))
        rows.append(_row(h, s, x, p))
        s = x
    return BestBill(cost=sum(r.net_cost for r in rows), end_kwh=s,
                    grid_charge_kwh=sum(r.grid_charge for r in rows),
                    rows=rows)
