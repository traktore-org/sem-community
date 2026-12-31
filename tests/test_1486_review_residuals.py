"""#1486, after the review — two ways the year could still be wrong.

1. A counter that has counted less than the day cap (a car's, or any counter
   in its first year) could blink to 0 and back, and its whole total counted
   once more. The reading itself tells: it ends where it was plus the real use.
2. A month record of SEM's own money that was cut short (PROD: May 2026 ended
   at 0, April at two thirds) counted as the month, while the days of that
   month were recorded whole. The year's "saved" read 1323 where its days
   add up to 1733.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.energy_calculator import (
    _blink_rows,
    _month_changes,
)

from .test_1486_year_months import (  # noqa: F401 — env is a fixture
    MONTH_KEY,
    YEAR,
    _calc,
    _ed,
    _state_rows,
    env,
)


def _days(first: datetime, uses, *, start_reading, start_sum, blink_on=None):
    """Day rows of a counter: reading (``state``), HA's ``sum`` and
    ``change``. On ``blink_on`` (a day index) the reading went to 0 and came
    back, so HA's sum counted the whole meter again."""
    rows, reading, total = [], start_reading, start_sum
    for i, used in enumerate(uses):
        reading += used
        change = used + (reading - used if i == blink_on else 0.0)
        total += change
        rows.append({"start": (first + timedelta(days=i)).timestamp(),
                     "sum": total, "change": change, "state": reading})
    return rows


JAN1 = datetime(2026, 1, 1)


class TestABlinkedReading:
    def test_a_small_counter_counts_what_its_reading_moved(self):
        """A car's counter at 800 kWh: the blink day read 812, HA's change
        said 812. The day counts its 12."""
        rows = _days(JAN1, [10, 12, 9], start_reading=790.0, start_sum=790.0,
                     blink_on=1)
        assert rows[1]["change"] == pytest.approx(812.0)
        got = _month_changes(rows, 2026, row_cap=1000.0, blinks=True)
        assert got == {1: pytest.approx(31.0)}
        # without the reading it stays hidden under the day cap
        assert _month_changes(rows, 2026, row_cap=1000.0)[1] == pytest.approx(831.0)

    def test_a_big_counter_keeps_the_real_day_too(self):
        """Above the cap the day counted 0 before; now it counts its use."""
        rows = _days(JAN1, [10, 12, 9], start_reading=4890.0, start_sum=100.0,
                     blink_on=1)
        got = _month_changes(rows, 2026, row_cap=1000.0, blinks=True)
        assert got == {1: pytest.approx(31.0)}

    def test_a_counter_that_starts_again_every_day_is_left_alone(self):
        """Its reading drops to 0 every night: every row looks like a blink,
        and HA's change is right."""
        rows, total = [], 0.0
        for i, used in enumerate([10.0, 12.0, 14.0, 16.0, 18.0, 20.0]):
            total += used
            rows.append({"start": (JAN1 + timedelta(days=i)).timestamp(),
                         "state": used, "sum": total, "change": used})
        assert _blink_rows(rows) == {}
        assert _month_changes(rows, 2026, row_cap=1000.0, blinks=True) == {
            1: pytest.approx(90.0)}

    def test_a_normal_day_is_not_a_blink(self):
        rows = _days(JAN1, [10, 300, 9], start_reading=50.0, start_sum=50.0)
        assert _blink_rows(rows) == {}

    def test_a_new_meter_with_a_lower_reading_is_not_a_blink(self):
        """The reading fell: a replaced meter. HA's change stands."""
        rows = _days(JAN1, [10, 12], start_reading=5000.0, start_sum=5000.0)
        rows.append({"start": (JAN1 + timedelta(days=2)).timestamp(),
                     "state": 7.0, "sum": rows[-1]["sum"] + 7.0, "change": 7.0})
        assert _blink_rows(rows) == {}
        assert _month_changes(rows, 2026, row_cap=1000.0, blinks=True) == {
            1: pytest.approx(29.0)}

    def test_rows_without_a_reading_work_as_before(self):
        rows = [{"start": JAN1.timestamp(), "sum": 100.0, "change": 10.0},
                {"start": (JAN1 + timedelta(days=1)).timestamp(), "sum": 5000.0,
                 "change": 4900.0}]
        assert _month_changes(rows, 2026, row_cap=1000.0, blinks=True) == {1: 10.0}


def _day_money(per_month_days):
    """Day rows of a SEM day money sensor: ``{month: [day values]}``."""
    return [{"start": datetime(2026, m, d + 1).timestamp(), "state": v}
            for m, values in sorted(per_month_days.items())
            for d, v in enumerate(values)]


@pytest.mark.asyncio
class TestAMonthCountsItsDays:
    def _setup(self, env, months, days):
        env["registry"].update({
            "sem_monthly_savings": "sensor.sem_monthly_savings",
            "sem_daily_savings": "sensor.sem_daily_savings",
        })
        env["stats"]["sensor.sem_monthly_savings"] = _state_rows(months)
        env["stats"]["sensor.sem_daily_savings"] = _day_money(days)

    async def test_a_month_record_cut_short_takes_its_days(self, env):
        """PROD's shape: April's record at two thirds, May's at 0."""
        self._setup(env, {4: 232.0, 5: 0.0, 6: 174.0},
                    {4: [100.0, 120.0, 133.0], 5: [50.0, 65.0], 6: [90.0, 84.0]})
        got = await _calc()._query_recorded_monthly_costs(MagicMock(), YEAR)
        assert got["cost_savings"] == {4: pytest.approx(353.0),
                                       5: pytest.approx(115.0),
                                       6: pytest.approx(174.0)}

    async def test_days_that_hold_less_change_nothing(self, env):
        """Days are missing: the month record stands."""
        self._setup(env, {6: 174.0}, {6: [90.0]})
        got = await _calc()._query_recorded_monthly_costs(MagicMock(), YEAR)
        assert got["cost_savings"] == {6: pytest.approx(174.0)}

    async def test_a_month_with_days_only_counts(self, env):
        self._setup(env, {6: 174.0}, {3: [10.0, 20.0], 6: [90.0, 84.0]})
        got = await _calc()._query_recorded_monthly_costs(MagicMock(), YEAR)
        assert got["cost_savings"][3] == pytest.approx(30.0)

    async def test_an_impossible_day_is_left_out(self, env):
        """1000 kWh at 0.30 is the most a day can cost."""
        self._setup(env, {6: 174.0}, {6: [90.0, 84.0, 5000.0]})
        got = await _calc()._query_recorded_monthly_costs(MagicMock(), YEAR)
        assert got["cost_savings"] == {6: pytest.approx(174.0)}

    async def test_the_year_is_lifted_to_its_days(self, env):
        """The floor: the year's saved money holds May's days, and before
        SEM's year the days SEM recorded come before an estimate."""
        env["registry"]["sem_yearly_grid_export_energy"] = (
            "sensor.sem_yearly_grid_export_energy")
        env["stats"]["sensor.sem_yearly_grid_export_energy"] = _state_rows(
            {m: 1.0 for m in range(4, 9)})
        self._setup(env, {2: 41.0, 3: 241.0, 4: 232.0, 5: 0.0, 6: 174.0, 7: 186.0},
                    {1: [63.0], 2: [128.0], 3: [150.0, 143.0], 4: [180.0, 173.0],
                     5: [115.0], 6: [174.0], 7: [186.0]})
        calc = _calc()
        calc._yearly_seeded = True
        calc._yearly_cost_seeded = True
        calc._yearly_cost_accumulators[f"cost_savings_{YEAR}"] = 900.0
        calc._monthly_cost_accumulators[f"cost_savings_{MONTH_KEY}"] = 40.0

        await calc.seed_yearly_from_statistics(MagicMock(), _ed())

        assert calc._yearly_cost_accumulators[f"cost_savings_{YEAR}"] == pytest.approx(
            63.0 + 128 + 293 + 353 + 115 + 174 + 186 + 40)

    async def test_a_second_start_changes_nothing(self, env):
        self._setup(env, {4: 232.0, 5: 0.0}, {4: [180.0, 173.0], 5: [115.0]})
        env["registry"]["sem_yearly_grid_export_energy"] = (
            "sensor.sem_yearly_grid_export_energy")
        env["stats"]["sensor.sem_yearly_grid_export_energy"] = _state_rows(
            {m: 1.0 for m in range(4, 9)})
        calc = _calc()
        calc._yearly_seeded = True
        calc._yearly_cost_seeded = True
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        first = dict(calc._yearly_cost_accumulators)
        calc._yearly_cost_floor_checked = False
        calc._yearly_floor_done.clear()
        calc._yearly_cost_floor_attempts = 0
        await calc.seed_yearly_from_statistics(MagicMock(), _ed())
        assert calc._yearly_cost_accumulators == first
