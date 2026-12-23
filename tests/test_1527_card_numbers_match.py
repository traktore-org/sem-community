"""(#1527) The screens work their energy numbers out of Home Assistant's
data. They must match what SEM's own books gave.

One day runs through both:

* the OLD way: every cycle's power goes through ``PowerReadings
  .calculate_derived`` and ``FlowCalculator.calculate_power_flows`` and is
  added up, as ``EnergyCalculator`` does; the shares come from
  ``calculate_performance``, CO2 from ``solar_export`` and the fixed factor;
* the NEW way: the same day as Home Assistant holds it (each counter's kWh
  per hour, the price's mean per hour) goes through the card's own
  functions, ``dashboard/card/src/util/ha-energy.js``, run in node.

kWh per source, the house, the cost and CO2 are sums: they match to the
rounding. Flows, shares and savings are split per hour by the card and per
cycle by SEM, so they differ by what changes inside an hour; the bounds
below are what that is allowed to be on this day.

The day here is made up (a sunny winter day's shape). A recorded day is
personal data and is never in the repo: set ``SEM_1527_REAL_DAY`` to a
corpus file to print the same comparison for it.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.energy_calculator import (
    GRID_CO2_KG_PER_KWH,
    EnergyCalculator,
)
from custom_components.solar_energy_management.coordinator.flow_calculator import (
    FlowCalculator,
)
from custom_components.solar_energy_management.coordinator.types import (
    EnergyFlows,
    EnergyTotals,
    PowerReadings,
)
from custom_components.solar_energy_management.utils.helpers import solar_export

ROOT = Path(__file__).resolve().parents[1]
LAYER = ROOT / "dashboard" / "card" / "src" / "util" / "ha-energy.js"
HOUR = 3600
DAY0 = 1766358000  # 22.12.2026 00:00 in Zurich, a whole UTC hour

FLOWS = ("solar_to_home", "solar_to_ev", "solar_to_battery", "solar_to_grid",
         "battery_to_home", "battery_to_ev", "battery_to_grid",
         "grid_to_home", "grid_to_ev", "grid_to_battery")

_NODE = r"""
import { sourcesOf, hourTable, periodView } from '@LAYER@';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const d = JSON.parse(raw);
const prefs = { energy_sources: [
    { type: 'grid', stat_energy_from: 'gin', stat_energy_to: 'gout' },
    { type: 'solar', stat_energy_from: 'solar' },
    { type: 'battery', stat_energy_from: 'bout', stat_energy_to: 'bin' }] };
const rows = {};
for (const [id, list] of Object.entries(d.rows)) rows[id] = list.map(([t, c]) => ({ t: t * 1000, c, s: NaN }));
const prices = { 'sensor.sem_tariff_current_import_rate': d.price.map(([t, m]) => ({ t: t * 1000, m })) };
const data = { sources: sourcesOf(prefs, null), car: ['car'], rows, prices, startMs: d.start * 1000, at: d.end * 1000 };
const table = hourTable(data, {}, d.end * 1000 - 1, { solar: true, battery: true });
const v = periodView(table, { start: d.start * 1000, end: d.end * 1000 }, d.end * 1000, { co2: d.co2 });
process.stdout.write(JSON.stringify({ total: v.total, shares: v.shares, co2: v.co2 }));
"""


def made_up_day(step: int = 60):
    """(t, solar W, grid W, battery W, car W, price) per cycle. SEM's signs:
    grid − import / + export, battery − discharge / + charge."""
    out = []
    soc = 3.0  # kWh in a 10 kWh battery
    for i in range(0, 24 * HOUR, step):
        h = i / HOUR
        sun = max(0.0, math.sin(math.pi * (h - 8.5) / 7.5)) if 8.5 < h < 16 else 0.0
        # clouds: the output moves inside every hour
        solar = 7500 * sun * (0.75 + 0.25 * math.sin(i / 400.0))
        house = 350 + 250 * (1 + math.sin(i / 900.0)) + (1800 if 12 <= h < 12.4 or 18.5 <= h < 19.2 else 0)
        car = 3700 if 11.25 <= h < 13.6 else 0.0
        need = house + car - solar
        battery = 0.0
        if need < 0 and soc < 10.0:                 # surplus fills the battery
            battery = min(-need, 1500.0)
        elif need > 0 and soc > 1.0 and h >= 16:    # the evening runs on it
            battery = -min(need, 2500.0)
        soc += battery * step / 3.6e6
        grid = -(need + battery)                     # what is left is the grid's
        price = 0.34 if 7 <= h < 20 else 0.22
        out.append((DAY0 + i, solar, grid, battery, car, price))
    return out


def old_numbers(cycles, step: int):
    """The day through SEM's own formulas, cycle by cycle."""
    kwh = dict.fromkeys(("solar", "gridIn", "gridOut", "battIn", "battOut", "car", "house"), 0.0)
    flows = dict.fromkeys(FLOWS, 0.0)
    cost = saved = batt_saved = 0.0
    hours = step / HOUR
    for _t, solar, grid, battery, car, price in cycles:
        p = PowerReadings(solar_power=solar, grid_power=grid, battery_power=battery, ev_power=car)
        p.calculate_derived()
        f = FlowCalculator.calculate_power_flows(p)
        kwh["solar"] += p.solar_power * hours / 1000
        kwh["gridIn"] += p.grid_import_power * hours / 1000
        kwh["gridOut"] += p.grid_export_power * hours / 1000
        kwh["battIn"] += p.battery_charge_power * hours / 1000
        kwh["battOut"] += p.battery_discharge_power * hours / 1000
        kwh["car"] += p.ev_power * hours / 1000
        kwh["house"] += p.home_consumption_power * hours / 1000
        for name in FLOWS:
            flows[name] += getattr(f, name) * hours / 1000
        # energy_calculator.py: the import at the rate of the cycle; the sun's
        # savings on solar→home + solar→car; the battery's on what it gave
        cost += p.grid_import_power * hours / 1000 * price
        saved += (f.solar_to_home + f.solar_to_ev) * hours / 1000 * price
        batt_saved += (f.battery_to_home + f.battery_to_ev) * hours / 1000 * price
    calc = EnergyCalculator(config={}, time_manager=MagicMock())
    metrics = calc.calculate_performance(
        PowerReadings(),
        EnergyTotals(daily_solar=kwh["solar"], daily_grid_export=kwh["gridOut"],
                     daily_grid_export_battery=flows["battery_to_grid"]),
        EnergyFlows(**flows))
    used = max(0.0, kwh["solar"] - solar_export(kwh["gridOut"], flows["battery_to_grid"]))
    return {**kwh, **flows, "cost": cost, "saved": saved, "battSaved": batt_saved,
            "selfUse": metrics.self_consumption_rate, "ownSupply": metrics.autarky_rate,
            "co2": used * GRID_CO2_KG_PER_KWH}


def as_home_assistant_holds_it(cycles, step: int):
    """Each counter's kWh per hour and the price's mean per hour."""
    rows = {k: {} for k in ("solar", "gin", "gout", "bin", "bout", "car")}
    price = {}
    hours = step / HOUR
    for t, solar, grid, battery, car, p in cycles:
        h = t - t % HOUR
        for key, watts in (("solar", max(0.0, solar)), ("gin", max(0.0, -grid)), ("gout", max(0.0, grid)),
                           ("bin", max(0.0, battery)), ("bout", max(0.0, -battery)), ("car", max(0.0, car))):
            rows[key][h] = rows[key].get(h, 0.0) + watts * hours / 1000
        price.setdefault(h, []).append(p)
    return ({k: sorted(v.items()) for k, v in rows.items()},
            sorted((h, sum(v) / len(v)) for h, v in price.items()))


def card_numbers(cycles, step: int):
    """The same day through the card's functions, in node."""
    rows, price = as_home_assistant_holds_it(cycles, step)
    start = cycles[0][0]
    payload = {"rows": rows, "price": price, "start": start, "end": cycles[-1][0] + step,
               "co2": GRID_CO2_KG_PER_KWH}
    script = _NODE.replace("@LAYER@", LAYER.as_uri())
    done = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    got = json.loads(done.stdout)
    t = got["total"]
    names = {f: f.replace("_to_", "_") for f in FLOWS}
    out = {k: t[k] for k in ("solar", "gridIn", "gridOut", "battIn", "battOut", "car", "house", "cost", "saved", "battSaved")}
    out.update({f: t[n] for f, n in names.items()})
    out.update({"selfUse": got["shares"]["selfUse"], "ownSupply": got["shares"]["ownSupply"], "co2": got["co2"]})
    return out


#: what must agree to the rounding: sums of the same kWh
EXACT = ("solar", "gridIn", "gridOut", "battIn", "battOut", "car", "house", "co2", "selfUse")

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node runs the card's functions")


@needs_node
def test_sums_match_to_the_rounding():
    cycles = made_up_day()
    old, new = old_numbers(cycles, 60), card_numbers(cycles, 60)
    # the day is a real one: sun, a car, a battery both ways, both grid directions
    for key in ("solar", "gridIn", "gridOut", "battIn", "battOut", "car", "house"):
        assert old[key] > 0.5, key
    for key in EXACT:
        assert new[key] == pytest.approx(old[key], abs=0.02), key


@needs_node
def test_the_cost_matches_when_the_price_holds_for_the_hour():
    cycles = made_up_day()
    old, new = old_numbers(cycles, 60), card_numbers(cycles, 60)
    assert new["cost"] == pytest.approx(old["cost"], abs=0.005)


@needs_node
def test_flows_shares_and_savings_stay_close():
    """Split per hour against per cycle: every source and sink still adds
    up, and no figure moves by more than a small part of the house's day."""
    cycles = made_up_day()
    old, new = old_numbers(cycles, 60), card_numbers(cycles, 60)
    for side in (old, new):
        assert side["solar_to_home"] + side["battery_to_home"] + side["grid_to_home"] == pytest.approx(side["house"], abs=0.02)
        assert (side["solar_to_home"] + side["solar_to_ev"] + side["solar_to_battery"]
                + side["solar_to_grid"]) == pytest.approx(side["solar"], abs=0.02)
    slack = 0.08 * old["house"]
    for name in FLOWS:
        assert abs(new[name] - old[name]) <= slack, (name, old[name], new[name])
    assert abs(new["ownSupply"] - old["ownSupply"]) <= 5.0
    total_old = old["saved"] + old["battSaved"]
    assert abs((new["saved"] + new["battSaved"]) - total_old) <= 0.08 * total_old
    # the hour split never books more own energy than there was
    assert new["solar_to_home"] + new["solar_to_ev"] <= new["solar"] + 1e-6


@needs_node
def test_a_recorded_day_prints_its_differences():
    """Local only: ``SEM_1527_REAL_DAY=<corpus file>``. Prints old, new and
    the difference per number; the file is read, never copied."""
    path = os.environ.get("SEM_1527_REAL_DAY")
    if not path:
        pytest.skip("no recorded day named")
    from custom_components.solar_energy_management.tools.replay.recorded_day import load_day

    day = load_day(Path(path))
    step = int(day.cycle_s or 10)
    last = {}
    cycles = []
    for c in day.cycles():
        vals = []
        for role in ("solar_power", "grid_power", "battery_power", "ev_power", "import_price"):
            v = c.values.get(role)
            if v is None:
                v = last.get(role, 0.0)   # a dark reading keeps the last one
            last[role] = v
            vals.append(float(v))
        cycles.append((int(c.t), *vals))
    old, new = old_numbers(cycles, step), card_numbers(cycles, step)
    print(f"\n{'number':<20}{'old':>10}{'new':>10}{'diff':>10}")
    for key in old:
        print(f"{key:<20}{old[key]:>10.3f}{new[key]:>10.3f}{new[key] - old[key]:>+10.3f}")
    for key in ("solar", "gridIn", "gridOut", "battIn", "battOut", "car"):
        assert new[key] == pytest.approx(old[key], abs=0.02), key
