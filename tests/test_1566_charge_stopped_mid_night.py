"""#1566 round 2 — the night grid charge stopped at 57 %, mid-way.

@ViperRNMC (Marstek Venus E 5.12 kWh, hourly all-in price), night of
28 → 29.12: the plan charged the battery from 03:00. At 04:00 it went on at
2458 W, and at 04:06 it stopped: "The battery needs no grid power now".
The pack stood at 57 %. The 04:00 hour was the night's cheapest (0.17).

Cause: the scheduler's break-even priced the charge as the mean of the
cheapest 4 hours of the next 12. Each re-plan reads that again from "now".
At 03:36 the 4 hours were 03-07 (mean 0.174): 0.174 / 0.85 + 0.04 wear =
0.244, under the daytime mean 0.249, so the charge paid. From 04:00 the
03:00 hour was gone and 07:00 (0.205) came in: mean 0.182 → 0.254, "not
profitable". The plan asks the same break-even per hour
(``max_charge_price`` = (0.249 − 0.04) × 0.85 = 0.178, class 209): the
04:00 hour at 0.17 paid. Two answers to one question, and the one that
stopped the pack asked about hours the charge would not use.

A two-rate (static or calendar) tariff did the same every night: in the
last 2.5 off-peak hours the 4-hour mean took peak quarters in, and a
charge still running stopped.

Now the verdict asks the cheapest price step ahead (``BREAK_EVEN_STEP_H``):
it says "not profitable" only when no hour ahead pays, which is when the
plan would book none.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.analytics.simulation.battery_sim import (
    SimHour,
    scheduler_rates,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BREAK_EVEN_STEP_H,
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    PriceLevel,
    PricePoint,
    StaticTariffProvider,
)

from .test_battery_scheduler_rolling_horizon import (
    COORD_DT_PATH,
    _build_rate_coordinator,
)


def _at(day, hour, minute=0):
    """A local, tz-aware moment in December 2026."""
    return datetime(2026, 12, day, hour, minute,
                    tzinfo=dt_util.get_default_time_zone())


def _now(moment):
    return patch.object(dt_util, "now", return_value=moment)


#: @ViperRNMC's hourly all-in prices from the diagnostics of 28.12 (no fees
#: on top): 28.12 21:00 to 29.12 23:00.
REPORTER_PRICES = [
    (28, 21, 0.282), (28, 22, 0.255), (28, 23, 0.221),
    (29, 0, 0.203), (29, 1, 0.201), (29, 2, 0.195), (29, 3, 0.172),
    (29, 4, 0.170), (29, 5, 0.174), (29, 6, 0.179), (29, 7, 0.205),
    (29, 8, 0.235), (29, 9, 0.246), (29, 10, 0.250), (29, 11, 0.236),
    (29, 12, 0.234), (29, 13, 0.226), (29, 14, 0.234), (29, 15, 0.260),
    (29, 16, 0.275), (29, 17, 0.287), (29, 18, 0.279), (29, 19, 0.275),
    (29, 20, 0.263), (29, 21, 0.233), (29, 22, 0.221), (29, 23, 0.181),
]


def _dynamic(points):
    prices = [PricePoint(timestamp=ts, price=p, level=PriceLevel.NORMAL)
              for ts, p in points]
    prov = DynamicTariffProvider.__new__(DynamicTariffProvider)
    prov._read_prices_list = lambda: prices
    prov._grid_import_surcharge = lambda: 0.0
    # only asked for a negative price; every price here is above zero
    prov.get_current_import_rate = lambda: 0.2
    return prov


def _reporters_tariff():
    return _dynamic([(_at(d, h), p) for d, h, p in REPORTER_PRICES])


def _reporters_scheduler():
    """The reporter's settings: 5.12 kWh, 2.5 kW, 0.85 round trip, 0.02 per
    half cycle (0.04 a stored kWh), up to 100 %, at least 2 kWh."""
    return BatteryChargeScheduler(MagicMock(), SchedulerConfig.from_config({
        "battery_charge_scheduler_enabled": True,
        "battery_capacity_kwh": 5.12,
        "battery_max_charge_power_w": 2500,
        "battery_roundtrip_efficiency": 0.85,
        "battery_cycle_cost": 0.02,
        "battery_max_target_soc": 100,
        "battery_min_deficit_kwh": 2,
    }))


async def _rates_at(provider, now):
    """The rates the coordinator's own evaluation hands the scheduler."""
    coord, scheduler = _build_rate_coordinator(
        provider, now, forecast_today=1.8, forecast_tomorrow=1.8)
    coord.config = {"electricity_off_peak_rate": 0.22,
                    "electricity_import_rate": 0.30}
    coord._shadow_energy_plan = MagicMock()
    with patch(COORD_DT_PATH) as mock_dt, _now(now):
        mock_dt.now.return_value = now
        await coord._maybe_run_scheduler_evaluation(
            MagicMock(battery_soc=40.0))
    return scheduler.evaluate.call_args.kwargs


def _verdict(sched, now, kwargs, soc):
    with _now(now):
        return sched.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=1.8,
            expected_consumption_kwh=12.0,
            off_peak_rate=kwargs["off_peak_rate"],
            peak_rate=kwargs["peak_rate"])


@pytest.mark.unit
class TestTheReportersNight:

    @pytest.mark.asyncio
    async def test_at_0406_the_charge_price_is_the_hour_it_runs_in(self):
        kwargs = await _rates_at(_reporters_tariff(), _at(29, 4, 6))
        # the 04:00 hour, not the mean of 04, 05, 06 and 07 (0.182)
        assert kwargs["off_peak_rate"] == pytest.approx(0.170)
        assert kwargs["peak_rate"] == pytest.approx(
            sum(p for d, h, p in REPORTER_PRICES if d == 29 and 7 <= h < 20)
            / 13)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("now, soc", [
        (_at(28, 21), 35.0),       # the evening's first plan
        (_at(29, 3, 36), 50.0),    # the charge runs
        (_at(29, 4, 6), 57.0),     # where it stopped
        (_at(29, 5, 30), 80.0),    # 05:00 at 0.174 still pays
    ])
    async def test_the_charge_pays_until_its_cheap_hours_end(self, now, soc):
        kwargs = await _rates_at(_reporters_tariff(), now)
        sched = _reporters_scheduler()
        dec = _verdict(sched, now, kwargs, soc)
        assert dec.state is SchedulerState.SCHEDULED, dec.reason
        assert dec.target_soc > soc

    @pytest.mark.asyncio
    async def test_the_plan_opens_the_hour_the_verdict_runs_in(self):
        """The verdict and the plan's per-hour limit agree at 04:06."""
        now = _at(29, 4, 6)
        kwargs = await _rates_at(_reporters_tariff(), now)
        dec = _verdict(_reporters_scheduler(), now, kwargs, 57.0)
        assert dec.state is SchedulerState.SCHEDULED
        assert 0.170 < dec.max_charge_price
        assert 0.179 >= dec.max_charge_price     # 06:00 stays closed

    @pytest.mark.asyncio
    async def test_no_hour_left_that_pays_still_stops(self):
        """06:10: 06:00 at 0.179 is over the 0.178 limit, every later hour
        dearer. Now no hour pays, and the verdict says so."""
        now = _at(29, 6, 10)
        kwargs = await _rates_at(_reporters_tariff(), now)
        assert kwargs["off_peak_rate"] == pytest.approx(0.179)
        dec = _verdict(_reporters_scheduler(), now, kwargs, 80.0)
        assert dec.state is SchedulerState.NOT_PROFITABLE, dec.reason


@pytest.mark.unit
class TestATwoRateTariff:
    """The same flip under a static HT/NT tariff: 05:30 on a Tuesday has
    1.5 off-peak hours left; the 4-hour mean took 2.5 peak hours in."""

    NT, HT = 0.20, 0.34

    def _static(self):
        return StaticTariffProvider(peak_rate=self.HT, off_peak_rate=self.NT,
                                    export_rate=0.0, peak_start=7,
                                    peak_end=20)

    @pytest.mark.asyncio
    async def test_the_last_off_peak_hours_still_pay(self):
        now = _at(29, 5, 30)                      # Tuesday
        kwargs = await _rates_at(self._static(), now)
        assert kwargs["off_peak_rate"] == pytest.approx(self.NT)
        assert kwargs["peak_rate"] == pytest.approx(self.HT)
        dec = _verdict(_reporters_scheduler(), now, kwargs, 50.0)
        assert dec.state is SchedulerState.SCHEDULED, dec.reason

    @pytest.mark.asyncio
    async def test_after_the_off_peak_hours_nothing_pays(self):
        """07:05: the next 12 h (to 19:05) are all peak."""
        now = _at(29, 7, 5)
        kwargs = await _rates_at(self._static(), now)
        assert kwargs["off_peak_rate"] == pytest.approx(self.HT)
        dec = _verdict(_reporters_scheduler(), now, kwargs, 50.0)
        assert dec.state is SchedulerState.NOT_PROFITABLE, dec.reason


@pytest.mark.unit
class TestTheVerdictAgreesWithThePlansLimit:
    """An oracle over random hourly tariffs and times: the verdict says
    "not profitable" exactly when no hour of the next 12 (the one in
    progress too) is under ``max_charge_price`` — the limit at which the
    plan closes an hour (class 209)."""

    @pytest.mark.asyncio
    async def test_random_nights(self):
        rng = random.Random(1566)
        start = _at(28, 18)
        checked = refused = 0
        for _ in range(250):
            # a level for the day hours and one for the rest, each hour
            # spread around it: both answers come up
            day_lvl, rest_lvl = rng.uniform(0.1, 0.4), rng.uniform(0.1, 0.4)
            series = []
            for i in range(48):
                ts = start + timedelta(hours=i)
                lvl = day_lvl if 7 <= ts.hour < 20 else rest_lvl
                series.append((ts, round(max(0.01, lvl + rng.uniform(
                    -0.04, 0.04)), 3)))
            now = start + timedelta(minutes=rng.randrange(2 * 60, 13 * 60))
            kwargs = await _rates_at(_dynamic(series), now)
            sched = BatteryChargeScheduler(
                MagicMock(), SchedulerConfig.from_config({
                    "battery_charge_scheduler_enabled": True,
                    "battery_capacity_kwh": 10.0,
                    "battery_roundtrip_efficiency": rng.choice(
                        [0.85, 0.9, 0.95]),
                    "battery_cycle_cost": rng.choice([0.0, 0.01, 0.03]),
                    "battery_max_target_soc": 100,
                    "battery_min_deficit_kwh": 0.5,
                }))
            with _now(now):
                dec = sched.evaluate(
                    current_soc=10.0, forecast_tomorrow_kwh=0.0,
                    expected_consumption_kwh=30.0,
                    off_peak_rate=kwargs["off_peak_rate"],
                    peak_rate=kwargs["peak_rate"])
            limit = sched._max_charge_price(kwargs["peak_rate"])
            ahead = [p for ts, p in series
                     if ts + timedelta(hours=1) > now
                     and ts <= now + timedelta(hours=12)]
            if any(abs(p - limit) < 1e-9 for p in ahead):
                continue
            pays = any(p < limit for p in ahead)
            assert dec.state in (SchedulerState.SCHEDULED,
                                 SchedulerState.NOT_PROFITABLE), dec.reason
            assert (dec.state is SchedulerState.SCHEDULED) == pays, (
                now, kwargs, limit, sorted(ahead)[:4], dec.reason)
            checked += 1
            refused += dec.state is SchedulerState.NOT_PROFITABLE
        # both answers were asked, so the oracle is not one-sided
        assert checked > 200
        assert 10 < refused < checked - 10


@pytest.mark.unit
class TestTheSimulatorAsksTheSame:

    def test_the_cheapest_hour_not_the_mean_of_four(self):
        rin = [0.25] * 24
        rin[3] = 0.10
        hours = [SimHour(index=h, start=datetime(2026, 12, 29, h), solar=0.0,
                         home=0.4, ev=0.0, import_rate=rin[h],
                         export_rate=0.08) for h in range(24)]
        off_peak, _peak, _current = scheduler_rates(hours, trigger_hour=21)
        assert off_peak == pytest.approx(0.10)

    def test_the_step_is_one_quarter_hour(self):
        """An hourly list answers with its hour, a 15-minute list with its
        quarter; the base class asks every quarter hour."""
        assert BREAK_EVEN_STEP_H == pytest.approx(0.25)
