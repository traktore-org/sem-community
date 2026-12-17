"""(#1503) The night plan was made before the solar forecast had loaded.

After a restart inside the night window the scheduler evaluates on the first
cycle that has a battery level. The forecast integration loads after SEM, so
that first plan counted no sun at all ("no forecast available, using
conservative fallback") and could book a grid charge. The forecast arrived a
minute later and nobody looked: the next evaluation is half an hour on.

Two rules now:

* the plan WAITS for a forecast that is still loading — on a house that has
  a forecast integration, for at most ten minutes of uptime;
* a plan that had to be made without a forecast is made AGAIN on the cycle
  after one arrives.

A house with no forecast integration plans at once, as it always did.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    FORECAST_PLAN_WAIT_S,
    SEMCoordinator,
    forecast_ready_for_plan,
)
from custom_components.solar_energy_management.coordinator.forecast_reader import (
    ForecastData,
)
from custom_components.solar_energy_management.utils import log_gate

COORD_DT = "custom_components.solar_energy_management.coordinator.coordinator.dt_util"
SCHED_DT = ("custom_components.solar_energy_management.coordinator."
            "battery_charge_scheduler.dt_util")
CHEAP, DEAR = 0.10, 0.30
TZ = dt_util.get_default_time_zone()
#: 02:00, inside the night window (21:00-06:00): a restart here plans at once
NIGHT = datetime(2026, 12, 17, 2, 0, tzinfo=TZ)


class _Reader:
    """The forecast reader: what it last read, and whether the house has a
    forecast integration at all (True / False / None = could not ask)."""

    def __init__(self, installed=True, data=None, raises=False):
        self.installed, self.raises = installed, raises
        self.forecast_data = data or ForecastData()

    def installed_answer(self):
        if self.raises:
            raise RuntimeError("no registry")
        return self.installed

    def load(self, now, today=20.0, tomorrow=30.0):
        """The forecast integration has loaded: a read succeeds."""
        self.forecast_data = ForecastData(
            source="solcast", available=True, last_update=now,
            forecast_today_kwh=today, forecast_tomorrow_kwh=tomorrow)


class _Predictor:
    def predict_consumption_today_kwh(self, now):
        return 12.0

    def predict_consumption_for_day_kwh(self, day):
        return 12.0

    def predict_consumption_24h(self, start):
        return [500.0] * 24

    def predict_solar_24h(self, start):
        # the learned day: sun covers the house from the eighth hour on
        return [0.0] * 8 + [3000.0] * 8 + [0.0] * 8


def _coord(scheduler=None, *, installed=True, uptime_s=5.0):
    """A coordinator ``uptime_s`` after its start, forecast not loaded."""
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        coord = SEMCoordinator.__new__(SEMCoordinator)
    if scheduler is None:
        scheduler = MagicMock()
        scheduler.should_trigger_evaluation.return_value = True
        scheduler.in_day_window.return_value = False
    coord._battery_charge_scheduler = scheduler
    coord._forecast_reader = _Reader(installed=installed)
    coord._forecast_tracker = MagicMock(correction_factor=1.0)
    coord._predictor = _Predictor()
    prov = MagicMock()
    prov.get_charge_window_rate.return_value = CHEAP
    prov.get_next_daytime_rate.return_value = DEAR
    prov.get_current_import_rate.return_value = CHEAP
    prov.get_price_at.side_effect = (
        lambda when: DEAR if 6 <= when.hour < 21 else CHEAP)
    prov.price_series_fingerprint.return_value = 1
    coord._tariff_provider = prov
    coord._ev_devices = {}
    coord.config = {"battery_reserve_soc": 10}
    coord._boot_monotonic = time.monotonic() - uptime_s
    coord._plan_made_without_forecast = False
    return coord


async def _cycle(coord, now, soc=40.0):
    power = MagicMock(battery_soc=soc, battery_soc_unavailable=False,
                      ev_connected=False)
    with patch(COORD_DT) as m, patch(SCHED_DT) as s, \
            patch.object(coord, "_shadow_energy_plan"):
        m.now.return_value = now
        m.as_local.side_effect = dt_util.as_local
        s.now.return_value = now
        await coord._maybe_run_scheduler_evaluation(power)


@pytest.fixture(autouse=True)
def _fresh_log_gate():
    """The log gate remembers the last line per key across tests."""
    log_gate.reset_log_gate()
    yield
    log_gate.reset_log_gate()


# ── the rule ────────────────────────────────────────────────────────────────

class TestTheRule:
    def test_a_forecast_that_reads_is_ready(self):
        coord = _coord()
        coord._forecast_reader.load(dt_util.now())
        assert forecast_ready_for_plan(coord) is True

    def test_a_house_without_a_forecast_integration_does_not_wait(self):
        """No integration is a fact, not a loading state: plan without sun
        at once, as before."""
        assert forecast_ready_for_plan(_coord(installed=False)) is True

    def test_a_forecast_still_loading_is_not_ready(self):
        assert forecast_ready_for_plan(_coord(installed=True)) is False

    def test_could_not_ask_waits_too(self):
        """Home Assistant still starting: the registry cannot say "none"."""
        assert forecast_ready_for_plan(_coord(installed=None)) is False

    def test_a_failed_look_waits_too(self):
        coord = _coord()
        coord._forecast_reader.raises = True
        assert forecast_ready_for_plan(coord) is False

    def test_the_wait_ends(self):
        """A forecast that never comes must not stop the night plan."""
        just_under = _coord(uptime_s=FORECAST_PLAN_WAIT_S - 30)
        over = _coord(uptime_s=FORECAST_PLAN_WAIT_S + 1)
        assert forecast_ready_for_plan(just_under) is False
        assert forecast_ready_for_plan(over) is True

    def test_the_wait_is_ten_minutes(self):
        assert FORECAST_PLAN_WAIT_S == 600.0

    def test_no_reader_does_not_wait(self):
        coord = _coord()
        coord._forecast_reader = None
        assert forecast_ready_for_plan(coord) is True

    def test_a_coordinator_with_no_start_time_does_not_wait(self):
        """A stand-in built without ``__init__``: never a silent hang."""
        coord = _coord()
        del coord._boot_monotonic
        assert forecast_ready_for_plan(coord) is True

    def test_a_start_time_that_is_no_number_does_not_wait(self):
        coord = _coord()
        coord._boot_monotonic = "soon"
        assert forecast_ready_for_plan(coord) is True

    def test_a_stale_forecast_is_no_forecast(self):
        """Read seven hours ago (limit six): it does not count as loaded."""
        coord = _coord()
        now = dt_util.now()
        coord._forecast_reader.load(now - timedelta(hours=7))
        if dt_util.as_local(now - timedelta(hours=7)).date() != dt_util.as_local(now).date():
            pytest.skip("crosses midnight: the other-day rule answers first")
        assert forecast_ready_for_plan(coord) is False


# ── the night plan waits ────────────────────────────────────────────────────

class TestTheNightPlanWaits:
    async def test_no_plan_while_the_forecast_loads(self):
        coord = _coord()
        await _cycle(coord, NIGHT)
        coord._battery_charge_scheduler.evaluate.assert_not_called()

    async def test_the_plan_is_made_when_the_forecast_arrives(self):
        coord = _coord()
        sched = coord._battery_charge_scheduler
        await _cycle(coord, NIGHT)
        coord._forecast_reader.load(NIGHT, today=20.0)
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        sched.evaluate.assert_called_once()
        kw = sched.evaluate.call_args.kwargs
        assert kw["forecast_available"] is True
        assert kw["forecast_tomorrow_kwh"] == 20.0     # 02:00 plans today
        assert coord._plan_made_without_forecast is False

    async def test_after_the_wait_the_plan_is_made_without_it(self):
        coord = _coord(uptime_s=FORECAST_PLAN_WAIT_S + 1)
        await _cycle(coord, NIGHT)
        kw = coord._battery_charge_scheduler.evaluate.call_args.kwargs
        assert kw["forecast_available"] is False
        assert kw["forecast_tomorrow_kwh"] == 0.0
        assert coord._plan_made_without_forecast is True

    async def test_a_house_without_a_forecast_plans_at_once(self):
        coord = _coord(installed=False)
        await _cycle(coord, NIGHT)
        coord._battery_charge_scheduler.evaluate.assert_called_once()

    async def test_the_day_window_waits_as_well(self):
        """The cheap day hours count the sun too (#1362)."""
        coord = _coord()
        coord._battery_charge_scheduler.in_day_window.return_value = True
        with patch.object(coord, "_evaluate_day_window") as day:
            await _cycle(coord, NIGHT.replace(hour=12))
        day.assert_not_called()
        coord._battery_charge_scheduler.evaluate.assert_not_called()

    async def test_the_day_window_runs_with_a_forecast(self):
        coord = _coord()
        noon = NIGHT.replace(hour=12)
        coord._forecast_reader.load(noon)
        coord._battery_charge_scheduler.in_day_window.return_value = True
        with patch.object(coord, "_evaluate_day_window") as day:
            await _cycle(coord, noon)
        day.assert_called_once()

    async def test_a_day_plan_made_without_a_forecast_is_marked(self):
        """The real day-window plan, cheap 13:00-15:00, past the wait and
        still no forecast: it is marked, so it is made again later."""
        sched = _real_scheduler()
        sched._config.day_charge_enabled = True
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        coord._tariff_provider.get_price_at.side_effect = (
            lambda when: CHEAP if (13 <= when.hour < 15 or when.hour >= 21
                                   or when.hour < 6) else DEAR)
        coord.config["battery_day_cheap_charge"] = True
        noon = NIGHT.replace(hour=12)
        await _cycle(coord, noon)
        assert sched._last_evaluation_date is not None, "the day plan ran"
        assert coord._plan_made_without_forecast is True

    async def test_outside_the_window_nothing_waits_or_logs(self, caplog):
        """No evaluation is due: the wait says nothing."""
        coord = _coord()
        sched = coord._battery_charge_scheduler
        sched.should_trigger_evaluation.return_value = False
        sched.should_replan.return_value = False
        with caplog.at_level(logging.DEBUG, logger=coord_mod._LOGGER.name):
            await _cycle(coord, NIGHT.replace(hour=15))
        assert "waiting for the solar forecast" not in caplog.text
        sched.should_replan.assert_called_once()

    async def test_the_wait_is_said_once(self, caplog):
        coord = _coord()
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(4):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert caplog.text.count("waiting for the solar forecast to load") == 1

    async def test_the_battery_level_is_still_asked_first(self):
        """No level and no forecast: the level's wait answers, as before."""
        coord = _coord()
        with patch.object(coord_mod, "battery_soc_ready_for_plan",
                          return_value=False), \
                patch.object(coord_mod, "forecast_ready_for_plan") as fr:
            await _cycle(coord, NIGHT)
        fr.assert_not_called()
        coord._battery_charge_scheduler.evaluate.assert_not_called()


# ── the plan is made again when the forecast arrives ────────────────────────

def _real_scheduler():
    return BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        enabled=True, battery_capacity_kwh=13.5,
        battery_usable_capacity_kwh=13.5, battery_min_soc=5.0,
        roundtrip_efficiency=0.92, min_deficit_kwh=2.0,
        forecast_confidence=0.8, max_target_soc=95.0))


class TestThePlanIsMadeAgainWhenTheForecastArrives:
    """The real scheduler, start to finish."""

    async def test_restart_with_a_late_forecast(self, caplog):
        """Forecast slower than the wait: the plan made without it books a
        grid charge; the forecast arrives; two cycles later the plan counts
        the sun and the charge is gone — not half an hour later."""
        sched = _real_scheduler()
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)

        await _cycle(coord, NIGHT)
        assert sched.decision.state == SchedulerState.SCHEDULED
        assert coord._plan_made_without_forecast is True

        coord._forecast_reader.load(NIGHT + timedelta(seconds=10), today=40.0)
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date is None, "the re-plan is armed"
        assert "the solar forecast arrived" in caplog.text
        assert sched.decision.state == SchedulerState.SCHEDULED, "not yet"

        await _cycle(coord, NIGHT + timedelta(seconds=20))
        assert sched.decision.state != SchedulerState.SCHEDULED, sched.decision.reason
        assert coord._plan_made_without_forecast is False

    async def test_restart_with_a_forecast_in_time(self):
        """The usual restart: nothing is planned until the forecast is
        there, and the one plan made counts the sun."""
        sched = _real_scheduler()
        coord = _coord(sched)                       # 5 s after the start
        await _cycle(coord, NIGHT)
        assert sched._last_evaluation_date is None, "no plan was made"
        assert sched.decision.state != SchedulerState.SCHEDULED

        coord._forecast_reader.load(NIGHT + timedelta(seconds=30), today=40.0)
        await _cycle(coord, NIGHT + timedelta(seconds=30))
        assert sched._last_evaluation_date is not None
        assert sched.decision.state != SchedulerState.SCHEDULED
        assert coord._plan_made_without_forecast is False

    async def test_without_the_fix_the_charge_was_booked(self):
        """Guard the premise: the same night with no sun counted books a
        grid charge, so the two tests above cannot pass on a night that
        never needed one."""
        sched = _real_scheduler()
        coord = _coord(sched, installed=False)      # plans at once, no sun
        await _cycle(coord, NIGHT)
        assert sched.decision.state == SchedulerState.SCHEDULED

    async def test_a_plan_made_with_a_forecast_is_not_made_again(self):
        sched = _real_scheduler()
        coord = _coord(sched)
        coord._forecast_reader.load(NIGHT, today=40.0)
        await _cycle(coord, NIGHT)
        stamp = sched._last_evaluation_date
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date == stamp

    async def test_no_forecast_no_second_plan(self):
        """Still no forecast: the plan stands until the next half hour."""
        sched = _real_scheduler()
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        await _cycle(coord, NIGHT)
        stamp = sched._last_evaluation_date
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date == stamp

    async def test_the_second_plan_is_asked_for_once(self, caplog):
        """Outside the window an armed re-plan cannot run yet. It is armed
        once, not on every cycle until the evening (#485's log flood)."""
        sched = _real_scheduler()
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        last = NIGHT.replace(hour=5, minute=55)
        await _cycle(coord, last)                   # plan without forecast
        day = NIGHT.replace(hour=6, minute=10)      # window closed at 06:00
        coord._forecast_reader.load(day, today=40.0)
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(5):
                await _cycle(coord, day + timedelta(seconds=10 * i))
        assert caplog.text.count("the solar forecast arrived") == 1

    async def test_a_stand_in_coordinator_without_the_mark_plans_as_before(self):
        """A coordinator built without ``__init__`` has no mark: no re-plan
        is armed, nothing raises."""
        sched = _real_scheduler()
        coord = _coord(sched)
        coord._forecast_reader.load(NIGHT, today=40.0)
        del coord._plan_made_without_forecast
        await _cycle(coord, NIGHT)
        stamp = sched._last_evaluation_date
        del coord._plan_made_without_forecast
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date == stamp
