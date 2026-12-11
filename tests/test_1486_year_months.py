"""#1486 — the year missed the months before SEM's year rows began.

On PROD the year sensors started on 11.04 at 0 kWh: the one-time seed of the
year from the Energy dashboard never read anything, and three failed tries
saved it as done. The money floor (#794) later added SEM's own January to
March cost records, so the year's money held twelve months and its kWh nine:
0.55 CHF/kWh on a 0.36 tariff.

The year is now checked against its months at every start: a month of SEM's
year counts what SEM recorded, a month before it counts what the Energy
dashboard measured — kWh and money from the same months. A seed that never
read is no longer saved as done.
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import (
    energy_calculator as ec_module,
)
from custom_components.solar_energy_management.coordinator.energy_calculator import (
    EnergyCalculator,
    _ed_ev_counter,
    _month_changes,
    _year_from_months,
)
from custom_components.solar_energy_management.ha_energy_reader import (
    _parse_prefs,
)

NOW = datetime(2026, 8, 17, 12, 0, 0)
YEAR = "2026"
MONTH_KEY = "2026_8"
IMPORT = "sensor.grid_import_total"
IMPORT_COST = "sensor.grid_import_total_cost"


class _Registry:
    def __init__(self, mapping):
        self.mapping = mapping

    def async_get_entity_id(self, domain, platform, unique_id):
        return self.mapping.get(unique_id)


@pytest.fixture
def env(monkeypatch):
    """Frozen clock, a registry and a recorder double (rows by entity id)."""
    from homeassistant.components import recorder as recorder_mod
    from homeassistant.components.recorder import statistics as rec_stats
    from homeassistant.helpers import entity_registry as er

    state = {"registry": {}, "stats": {}, "fail": False, "queries": []}
    monkeypatch.setattr(ec_module.dt_util, "now", lambda: NOW)
    monkeypatch.setattr(er, "async_get", lambda hass: _Registry(state["registry"]))

    def _no_instance(hass):
        raise RuntimeError("no recorder instance in unit tests")

    monkeypatch.setattr(recorder_mod, "get_instance", _no_instance)

    def _stats(hass, start, end, ids, period, units, types):
        state["queries"].append({"ids": set(ids), "period": period,
                                 "types": set(types)})
        if state["fail"]:
            raise RuntimeError("recorder not ready")
        return {e: rows for e, rows in state["stats"].items() if e in set(ids)}

    monkeypatch.setattr(rec_stats, "statistics_during_period", _stats)
    return state


def _calc():
    return EnergyCalculator(
        {"electricity_import_rate": 0.30, "electricity_export_rate": 0.08},
        MagicMock())


def _ed(money=True):
    cfg = MagicMock()
    cfg.solar_energy = "sensor.solar_total"
    cfg.grid_import_energy = IMPORT
    cfg.grid_export_energy = "sensor.grid_export_total"
    cfg.battery_charge_energy = "sensor.batt_charge_total"
    cfg.battery_discharge_energy = "sensor.batt_discharge_total"
    cfg.ev_energy = None
    cfg.device_consumption = []
    cfg.grid_money = {IMPORT: IMPORT_COST} if money else {}
    return cfg


def _state_rows(months):
    """Month rows of a SEM sensor ({"state"}): the month's last value."""
    return [{"start": datetime(2026, m, 1).timestamp(), "state": v}
            for m, v in sorted(months.items())]


def _sum_rows(per_month, dec_sum):
    """Month rows of a counter ({"sum"}), the December bucket first."""
    rows = [{"start": datetime(2025, 12, 1).timestamp(), "sum": dec_sum}]
    total = dec_sum
    for m, used in sorted(per_month.items()):
        total += used
        rows.append({"start": datetime(2026, m, 1).timestamp(), "sum": total})
    return rows


# PROD, 2026, in round numbers: the meter's import per month and HA's money
ED_KWH = {1: 794.0, 2: 652.0, 3: 352.0, 4: 125.0, 5: 31.0, 6: 74.0,
          7: 47.0, 8: 28.0}
ED_MONEY = {1: 286.0, 2: 174.0, 3: 123.0, 4: 43.0, 5: 10.0, 6: 26.0,
            7: 17.0, 8: 10.0}
# SEM's own month records: Jan-Mar from an older SEM (about half the meter),
# from April the months its year rows hold
SEM_KWH = {1: 410.0, 2: 399.0, 3: 157.0, 4: 140.0, 5: 30.0, 6: 80.0,
           7: 60.0, 8: 50.0}
SEM_COST = {1: 147.0, 2: 144.0, 3: 57.0, 4: 52.0, 5: 6.0, 6: 27.0,
            7: 20.0, 8: 18.0}


def _prod(env, *, money=True, year_from=4):
    env["registry"].update({
        "sem_yearly_grid_import_energy": "sensor.sem_yearly_grid_import_energy",
        "sem_monthly_grid_import_energy": "sensor.sem_monthly_grid_import_energy",
        "sem_monthly_costs": "sensor.sem_monthly_costs",
    })
    env["stats"]["sensor.sem_yearly_grid_import_energy"] = _state_rows(
        {m: 1.0 for m in range(year_from, 9)})
    env["stats"]["sensor.sem_monthly_grid_import_energy"] = _state_rows(SEM_KWH)
    env["stats"]["sensor.sem_monthly_costs"] = _state_rows(SEM_COST)
    env["stats"][IMPORT] = _sum_rows(ED_KWH, 2617.0)
    if money:
        env["stats"][IMPORT_COST] = _sum_rows(ED_MONEY, 450.0)


def _prod_calc():
    """The saved state on PROD: both seeds done, the year live from 11.04,
    the money floor having added SEM's own January to March."""
    calc = _calc()
    calc._yearly_seeded = True
    calc._yearly_cost_seeded = True
    calc._yearly_accumulators[f"grid_import_{YEAR}"] = 120.0 + 30 + 80 + 60 + 50
    calc._monthly_accumulators[f"grid_import_{MONTH_KEY}"] = 50.0
    calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] = (
        147.0 + 144 + 57 + 45 + 6 + 27 + 20 + 18)
    calc._monthly_cost_accumulators[f"cost_import_{MONTH_KEY}"] = 18.0
    return calc


@pytest.mark.asyncio
class TestTheYearGetsItsMonths:
    async def test_prod_the_months_before_take_the_meter_and_its_money(self, env):
        _prod(env)
        calc = _prod_calc()

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        kwh = calc._yearly_accumulators[f"grid_import_{YEAR}"]
        money = calc._yearly_cost_accumulators[f"cost_import_{YEAR}"]
        # Jan-Mar from the meter (1798), Apr-Jul SEM's months, August live
        assert kwh == pytest.approx(1798.0 + 140 + 30 + 80 + 60 + 50)
        # Jan-Mar HA's money (583), not SEM's own old records (348)
        assert money == pytest.approx(583.0 + 52 + 6 + 27 + 20 + 18)
        # the price per kWh of the year is the tariff's again
        assert 0.30 < money / kwh < 0.36

    async def test_no_money_in_the_dashboard_estimates_the_same_months(self, env):
        _prod(env, money=False)
        calc = _prod_calc()

        await calc.seed_yearly_from_statistics(MagicMock(), _ed(money=False))

        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == pytest.approx(
            1798.0 + 140 + 30 + 80 + 60 + 50)
        # the lifted months at the 0.30 rate, beside SEM's own months
        assert calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] == pytest.approx(
            1798.0 * 0.30 + 52 + 6 + 27 + 20 + 18)

    async def test_a_second_start_changes_nothing(self, env):
        _prod(env)
        calc = _prod_calc()
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        after = (dict(calc._yearly_accumulators),
                 dict(calc._yearly_cost_accumulators))

        again = _calc()
        again.restore_state(calc.get_state())
        assert again.yearly_seed_pending is True    # the floor runs each start
        await again.seed_yearly_from_statistics(MagicMock(), _ed())

        assert (dict(again._yearly_accumulators),
                dict(again._yearly_cost_accumulators)) == after

    async def test_a_year_live_since_january_is_left_alone(self, env):
        """Its kWh and money already equal its months: nothing moves."""
        _prod(env, year_from=1)
        calc = _calc()
        calc._yearly_seeded = calc._yearly_cost_seeded = True
        calc._yearly_accumulators[f"grid_import_{YEAR}"] = sum(SEM_KWH.values())
        calc._monthly_accumulators[f"grid_import_{MONTH_KEY}"] = 50.0
        calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] = sum(SEM_COST.values())
        calc._monthly_cost_accumulators[f"cost_import_{MONTH_KEY}"] = 18.0

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == sum(SEM_KWH.values())
        assert calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] == sum(
            SEM_COST.values())

    async def test_a_year_seeded_mid_month_is_not_counted_twice(self, env):
        """Installed 15.06: the seed set the meter's Jan 1 → Jun 15, SEM's
        June record holds the rest of June. The months the seed filled are
        in the year already."""
        _prod(env, year_from=6)
        env["stats"]["sensor.sem_monthly_grid_import_energy"] = _state_rows(
            {6: 40.0, 7: 47.0, 8: 28.0})
        calc = _calc()
        calc._yearly_seeded = calc._yearly_cost_seeded = True
        seeded = 794.0 + 652 + 352 + 125 + 31 + 34     # Jan 1 → Jun 15
        year = seeded + 40 + 47 + 28
        calc._yearly_accumulators[f"grid_import_{YEAR}"] = year
        calc._monthly_accumulators[f"grid_import_{MONTH_KEY}"] = 28.0

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == year

    async def test_a_row_whose_month_sensor_began_later_takes_the_meter(self, env):
        """The EV month sensor came in July: April to June of SEM's year have
        no record of it, so the charger's meter stands in for them too."""
        _prod(env)
        env["registry"]["sem_monthly_ev_consumption_energy"] = "sensor.sem_monthly_ev"
        env["stats"]["sensor.sem_monthly_ev"] = _state_rows({7: 200.0, 8: 90.0})
        env["stats"]["sensor.keba_total"] = _sum_rows({m: 150.0 for m in range(1, 9)}, 0.0)
        ed = _ed()
        ed.ev_energy = "sensor.keba_total"
        calc = _prod_calc()
        calc._yearly_accumulators[f"ev_{YEAR}"] = 740.0
        calc._monthly_accumulators[f"ev_{MONTH_KEY}"] = 90.0

        await calc.seed_yearly_from_statistics(MagicMock(), ed)

        # Jan-Jun the meter (6 × 150), then SEM's July and the live August
        assert calc._yearly_accumulators[f"ev_{YEAR}"] == pytest.approx(900.0 + 200 + 90)

    async def test_home_waits_for_every_part_of_its_balance(self, env):
        """Sun with no export counter would book what went out as the home's
        use: home is left alone; with the export counter it gets its months."""
        _prod(env)
        env["registry"]["sem_monthly_home_consumption_energy"] = "sensor.sem_monthly_home"
        env["stats"]["sensor.sem_monthly_home"] = _state_rows(
            {m: 300.0 for m in range(4, 9)})
        env["stats"]["sensor.solar_total"] = _sum_rows(
            {m: 500.0 for m in range(1, 9)}, 0.0)
        calc = _prod_calc()
        calc._yearly_accumulators[f"home_{YEAR}"] = 1400.0
        calc._monthly_accumulators[f"home_{MONTH_KEY}"] = 300.0
        ed = _ed()
        ed.grid_export_energy = None
        ed.battery_charge_energy = ed.battery_discharge_energy = None

        await calc.seed_yearly_from_statistics(MagicMock(), ed)
        assert calc._yearly_accumulators[f"home_{YEAR}"] == 1400.0

        # the export counter is set up but has no rows: still left alone
        ed.grid_export_energy = "sensor.grid_export_total"
        await _prod_calc().seed_yearly_from_statistics(MagicMock(), ed)
        assert calc._yearly_accumulators[f"home_{YEAR}"] == 1400.0

        env["stats"]["sensor.grid_export_total"] = _sum_rows(
            {m: 400.0 for m in range(1, 9)}, 0.0)
        again = _prod_calc()
        again._yearly_accumulators[f"home_{YEAR}"] = 1400.0
        again._monthly_accumulators[f"home_{MONTH_KEY}"] = 300.0
        await again.seed_yearly_from_statistics(MagicMock(), ed)
        # Jan-Mar: 500 sun + the meter's import − 400 out, then SEM's months
        assert again._yearly_accumulators[f"home_{YEAR}"] == pytest.approx(
            3 * 100.0 + 1798.0 + 5 * 300.0)

    async def test_the_home_months_leave_the_car_out(self, env):
        """SEM's home row is the house without the car (#825)."""
        _prod(env)
        env["registry"]["sem_monthly_home_consumption_energy"] = "sensor.sem_monthly_home"
        env["stats"]["sensor.sem_monthly_home"] = _state_rows(
            {m: 300.0 for m in range(4, 9)})
        env["stats"]["sensor.keba_total"] = _sum_rows({m: 150.0 for m in range(1, 9)}, 0.0)
        ed = _ed()
        ed.ev_energy = "sensor.keba_total"
        ed.solar_energy = ed.grid_export_energy = None
        ed.battery_charge_energy = ed.battery_discharge_energy = None
        calc = _prod_calc()
        calc._yearly_accumulators[f"home_{YEAR}"] = 1400.0
        calc._monthly_accumulators[f"home_{MONTH_KEY}"] = 300.0

        await calc.seed_yearly_from_statistics(MagicMock(), ed)

        # Jan-Mar: the meter's import, less the car's 150 a month
        assert calc._yearly_accumulators[f"home_{YEAR}"] == pytest.approx(
            1798.0 - 3 * 150.0 + 5 * 300.0)

    async def test_the_cost_seed_takes_the_dashboards_money_too(self, env):
        """A year whose money was never seeded: the months before SEM's year
        take HA's money, as its kWh take the meter."""
        _prod(env)
        calc = _prod_calc()
        calc._yearly_cost_seeded = False

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_cost_seeded is True
        assert calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] == pytest.approx(
            583.0 + 52 + 6 + 27 + 20 + 18)


@pytest.mark.asyncio
class TestReviewTwins:
    async def test_no_estimate_for_a_row_whose_kwh_held_its_months(self, env):
        """The year's kWh already holds January to March: the money row is
        not given an estimate for them (it counts measured money only)."""
        _prod(env, money=False)
        calc = _prod_calc()
        calc._yearly_accumulators[f"grid_import_{YEAR}"] = 1798.0 + 360
        calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] = 123.0

        await calc.seed_yearly_from_statistics(MagicMock(), _ed(money=False))

        assert calc._yearly_cost_accumulators[f"cost_import_{YEAR}"] == 123.0

    async def test_the_dashboard_is_read_by_day(self, env):
        """A blinked day hides inside a month row: the counters are asked
        by day, with HA's own change."""
        _prod(env)
        await _prod_calc().seed_yearly_from_statistics(MagicMock(), _ed())
        asked = [q for q in env["queries"] if IMPORT in q["ids"]]
        assert asked and all(q["period"] == "day" for q in asked)
        assert all({"sum", "change"} <= q["types"] for q in asked)

    async def test_month_sensors_with_no_record_leave_the_row(self, env):
        """SEM's month sensors exist but the recorder keeps none of them:
        SEM's months cannot be told, so the row is not moved."""
        _prod(env)
        env["stats"].pop("sensor.sem_monthly_grid_import_energy")
        calc = _prod_calc()

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == 340.0

    async def test_a_lift_just_under_the_slack_is_not_made(self, env):
        _prod(env)
        calc = _prod_calc()
        target = 1798.0 + 360
        calc._yearly_accumulators[f"grid_import_{YEAR}"] = target - 0.4
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == target - 0.4
        calc = _prod_calc()
        calc._yearly_accumulators[f"grid_import_{YEAR}"] = target - 2.0
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == pytest.approx(target)

    async def test_a_raise_leaves_home_car_and_sale_alone(self, env):
        """A year with kWh already: the seed raises only the five counter
        rows. Home, the car and the sale row are the floor's."""
        env["stats"][IMPORT] = [
            {"start": datetime(2026, 1, 1).timestamp(), "sum": 0.0},
            {"start": datetime(2026, 8, 17).timestamp(), "sum": 2000.0}]
        env["stats"]["sensor.grid_export_total"] = [
            {"start": datetime(2026, 1, 1).timestamp(), "sum": 0.0},
            {"start": datetime(2026, 8, 17).timestamp(), "sum": 200.0}]
        calc = _calc()
        ya = calc._yearly_accumulators
        ya.update({f"grid_import_{YEAR}": 50.0, f"home_{YEAR}": 3000.0,
                   f"ev_{YEAR}": 2000.0, f"grid_export_{YEAR}": 500.0,
                   f"grid_export_battery_{YEAR}": 300.0})
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        assert calc._yearly_seeded is True
        assert ya[f"grid_import_{YEAR}"] == pytest.approx(2000.0)
        assert ya[f"home_{YEAR}"] == 3000.0
        assert ya[f"ev_{YEAR}"] == 2000.0
        assert ya[f"grid_export_{YEAR}"] == 500.0
        assert ya[f"grid_export_battery_{YEAR}"] == 300.0

    async def test_the_seed_leaves_a_blinked_hour_out(self, env):
        """The seed of an empty year: an hour whose sum jumped by a whole
        meter is left out of the year."""
        env["stats"][IMPORT] = [
            {"start": datetime(2026, 1, 1, 0).timestamp(), "sum": 100.0},
            {"start": datetime(2026, 3, 1, 0).timestamp(), "sum": 1100.0},
            {"start": datetime(2026, 3, 1, 1).timestamp(), "sum": 6100.0},
            {"start": datetime(2026, 8, 17, 0).timestamp(), "sum": 7100.0}]
        calc = _calc()
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        assert calc._yearly_seeded is True
        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == pytest.approx(2000.0)


@pytest.mark.asyncio
class TestASeedThatNeverReadIsNotSavedAsDone:
    async def test_three_failed_tries_give_up_for_this_start_only(self, env):
        env["fail"] = True
        calc = _calc()
        hass, ed = MagicMock(), _ed()
        calls = 0
        while calc.yearly_seed_pending and calls < 10:
            await calc.seed_yearly_from_statistics(hass, ed)
            calls += 1

        assert calc._yearly_seeded is False
        assert calc.get_state()["yearly_seeded"] is False
        # the gate closes this start, after the seed's and the floor's tries
        assert calc.yearly_seed_pending is False
        assert calls <= 7

        # the next start reads the recorder, and the seed runs
        env["fail"] = False
        env["stats"][IMPORT] = [{"start": "2026-01-01T00:00:00", "sum": 100.0},
                                {"start": "2026-08-17T00:00:00", "sum": 2100.0}]
        again = _calc()
        again.restore_state(calc.get_state())
        assert again.yearly_seed_pending is True
        await again.seed_yearly_from_statistics(hass, ed)
        assert again._yearly_seeded is True
        assert again._yearly_accumulators[f"grid_import_{YEAR}"] == pytest.approx(2000.0)

    async def test_a_year_marked_done_by_the_old_cap_heals(self, env):
        """The PROD store: seeded True from the cap, the year live since
        April. The next start fills it."""
        _prod(env)
        calc = _calc()
        calc.restore_state({"yearly_seeded": True, "yearly_cost_seeded": True,
                            "yearly_accumulators": {f"grid_import_{YEAR}": 340.0},
                            "monthly_accumulators": {f"grid_import_{MONTH_KEY}": 50.0}})

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_accumulators[f"grid_import_{YEAR}"] == pytest.approx(
            1798.0 + 140 + 30 + 80 + 60 + 50)


class TestMonthHelpers:
    def test_the_recorders_change_comes_first(self):
        rows = [{"start": datetime(2026, 1, 1), "sum": 5000.0, "change": 120.0},
                {"start": datetime(2026, 2, 1), "sum": 5100.0, "change": 100.0}]
        assert _month_changes(rows, 2026) == {1: 120.0, 2: 100.0}

    def test_a_first_row_with_nothing_before_it_is_not_a_month(self):
        """Its sum is the whole history before it."""
        rows = [{"start": datetime(2026, 1, 1), "sum": 5000.0},
                {"start": datetime(2026, 2, 1), "sum": 5100.0},
                {"start": datetime(2026, 3, 1), "sum": 5090.0}]
        assert _month_changes(rows, 2026) == {2: 100.0, 3: 0.0}

    def test_the_december_bucket_is_the_base(self):
        rows = [{"start": datetime(2025, 12, 1), "sum": 4000.0},
                {"start": datetime(2026, 1, 1), "sum": 4300.0}]
        assert _month_changes(rows, 2026) == {1: 300.0}

    def test_a_reading_that_blinked_to_0_is_not_a_month(self):
        """PROD's battery charge counter, February 2026: one day's sum grew
        4.9 MWh when the reading blinked to 0 and back. That day counts 0."""
        days = [{"start": datetime(2026, 1, 31), "sum": 506256.71},
                {"start": datetime(2026, 2, 1), "sum": 506262.71, "change": 6.0},
                {"start": datetime(2026, 2, 14), "sum": 511150.0, "change": 4887.29},
                {"start": datetime(2026, 2, 15), "sum": 511157.0, "change": 7.0}]
        got = _month_changes(days, 2026, row_cap=1000.0)
        assert got == {2: 13.0}    # Jan 31 has no row before it
        # without the cap, the whole meter again
        assert _month_changes(days, 2026)[2] == pytest.approx(4900.29)

    def test_a_meter_that_resets_keeps_its_month(self):
        """A daily or monthly meter: HA's change already counts the reset."""
        rows = [{"start": datetime(2026, 1, 1), "sum": 9000.0, "change": 30.0},
                {"start": datetime(2026, 1, 2), "sum": 9028.0, "change": 28.0}]
        assert _month_changes(rows, 2026, row_cap=1000.0) == {1: 58.0}

    def test_year_from_months(self):
        before = {1: 10.0, 2: 20.0, 3: 30.0}.get
        own = {1: 1.0, 3: 3.0, 4: 4.0}
        gap = {2: 200.0}.get
        # SEM's year from March: Jan and Feb from the dashboard, even where
        # an older SEM kept its own record of January
        assert _year_from_months(5, 3, own, 5.0, before, gap) == 42.0
        # a month of SEM's year with no record counts the gap rule
        assert _year_from_months(5, 2, own, 5.0, before, gap) == 222.0
        # ... and None from it: the total cannot be known
        assert _year_from_months(5, 2, own, 5.0, before, lambda m: None) is None
        # no first month known: SEM's own record where there is one
        assert _year_from_months(5, None, own, 5.0, before, gap) == 213.0
        # the month now takes the higher of its live row and its record
        assert _year_from_months(4, 3, own, 1.0, before, gap) == 37.0


class TestTheDashboardsMoneyIsFound:
    def _prefs(self, *sources):
        return {"energy_sources": list(sources), "device_consumption": []}

    def test_a_price_names_has_own_cost_sensor(self):
        cfg = _parse_prefs(None, self._prefs({
            "type": "grid",
            "flow_from": [
                {"stat_energy_from": "sensor.t1", "number_energy_price": 0.3},
                {"stat_energy_from": "sensor.t2", "stat_cost": "sensor.my_bill"},
                {"stat_energy_from": "sensor.t3"},
            ],
            "flow_to": [{"stat_energy_to": "sensor.out",
                         "entity_energy_price": "sensor.feed_in"}],
        }), quiet=True)
        assert cfg.grid_money == {
            "sensor.t1": "sensor.t1_cost", "sensor.t2": "sensor.my_bill",
            "sensor.out": "sensor.out_compensation"}

    def test_the_one_grid_source_layout(self):
        """HA's newer grid source: counters and prices on the source."""
        cfg = _parse_prefs(None, self._prefs({
            "type": "grid",
            "stat_energy_from": "sensor.power_meter_verbrauch",
            "stat_energy_to": "sensor.power_meter_exportierte_energie",
            "stat_cost": None, "stat_compensation": None,
            "number_energy_price": 0.36, "number_energy_price_export": 0.06,
        }), quiet=True)
        assert cfg.grid_money == {
            "sensor.power_meter_verbrauch": "sensor.power_meter_verbrauch_cost",
            "sensor.power_meter_exportierte_energie":
                "sensor.power_meter_exportierte_energie_compensation"}

    def test_no_price_no_money(self):
        cfg = _parse_prefs(None, self._prefs({
            "type": "grid", "stat_energy_from": "sensor.in",
            "stat_energy_to": "sensor.out"}), quiet=True)
        assert cfg.grid_money == {}


class TestTheCarsCounter:
    def test_a_word_with_ev_inside_is_not_a_car(self):
        ed = MagicMock()
        ed.ev_energy = None
        ed.device_consumption = [{"stat_consumption": "sensor.level_kwh"},
                                 {"stat_consumption": "sensor.keba_total"}]
        assert _ed_ev_counter(ed) == "sensor.keba_total"

    def test_the_readers_pick_comes_first(self):
        ed = MagicMock()
        ed.ev_energy = "sensor.zaptec_energy"
        ed.device_consumption = [{"stat_consumption": "sensor.keba_total"}]
        assert _ed_ev_counter(ed) == "sensor.zaptec_energy"

    def test_the_lifetime_seed_asks_the_same(self):
        ed = MagicMock()
        ed.ev_energy = None
        ed.device_consumption = [{"stat_consumption": "sensor.level_kwh"}]
        assert EnergyCalculator._read_ev_seed(ed, lambda e: 99.0) == 0.0
