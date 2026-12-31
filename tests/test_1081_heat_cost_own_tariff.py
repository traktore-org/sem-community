"""(#1081, found live on .175 01.12.2026) The heat cost table must price a
slot the way the plan priced it.

A heat pump on its own tariff (#812/#1417: a fixed rate, a price entity or
its own meter) is packed on THAT price — ``energy_planner._price(d, i)``.
The Diagnose table read the house price of the slot instead, so it showed
cheaper heat in hours the plan had rightly passed over (on .175: own rate
0.22, chosen 19:00 at COP 3.0, table claiming 0.056 at 23:45 from the house
price 0.166). Same rows, same shape; only the price is the device's.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.solar_energy_management.coordinator.energy_planner import (
    Demand,
)

from .test_1081_preheat_diagnose import _Coord, _Ctl, _pump, _run, _slots  # noqa: F401
from custom_components.solar_energy_management.coordinator.coordinator import (
    _plan_cop_fn,
)


class _OwnRate:
    """A device tariff the planner reads: a fixed rate, never cheap."""
    def __init__(self, rate):
        self.rate = rate

    def price_at(self, when):
        return self.rate

    def cheap_at(self, when):
        return False


def _own_demand(pump, rate):
    def make(t0):
        return [Demand(id="comfort:hp", kind="comfort", energy_kwh=1.0,
                       max_power_w=2000.0, min_power_w=2000.0,
                       deadline=t0 + timedelta(hours=24), unpriced_ok=True,
                       tariff=_OwnRate(rate),
                       cop_at=_plan_cop_fn(_Coord(t0), pump, []))]
    return make


def test_rows_carry_the_devices_own_price_not_the_house_price():
    pump = _pump()
    # house: cheap in the cold first hour, dear after; own rate flat 0.22
    _t0, _l, plan, out = _run([pump], [0.05] * 4 + [0.40] * 8,
                              _own_demand(pump, 0.22))
    rows = out["hp"]
    assert rows and all(r[1] == 0.22 for r in rows), rows
    for r in rows:
        assert r[3] == pytest.approx(0.22 / r[2], abs=1e-3)
    assert all(r[4] == 0 for r in rows)          # a fixed rate is never cheap


def test_the_chosen_rows_are_the_cheapest_heat_the_table_shows():
    pump = _pump()
    _t0, _l, plan, out = _run([pump], [0.05] * 4 + [0.40] * 8,
                              _own_demand(pump, 0.22))
    rows = out["hp"]
    chosen = [r for r in rows if r[5]]
    rest = [r for r in rows if not r[5]]
    assert chosen
    # flat own price: the warm hours (COP 4.2) win, not the cheap house hour
    assert all(r[2] == 4.2 for r in chosen)
    assert max(r[3] for r in chosen) <= min(r[3] for r in rest) + 1e-9


def test_a_device_without_its_own_tariff_still_reads_the_house_price():
    pump = _pump()

    def make(t0):
        return [Demand(id="comfort:hp", kind="comfort", energy_kwh=1.0,
                       max_power_w=2000.0, min_power_w=2000.0,
                       deadline=t0 + timedelta(hours=24), unpriced_ok=True,
                       cop_at=_plan_cop_fn(_Coord(t0), pump, []))]
    _t0, _l, _p, out = _run([pump], [0.30] * 4 + [0.10] * 8, make)
    assert {r[1] for r in out["hp"]} <= {0.3, 0.1}
