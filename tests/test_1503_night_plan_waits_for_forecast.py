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

A house with no forecast integration plans as soon as Home Assistant runs
(until then nobody can say there is none).

The same two rules hold for a forecast that is only partly there: a stand-in
read in place of the chosen source, and a source with two roofs of which one
reads.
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
        #: role → the planes' entities; and the entities that read
        self._entity_groups = {}
        self.reading = set()
        #: False while a stand-in reads in place of the chosen source
        self.honoured = True

    def _entity_state_ok(self, entity_id):
        return entity_id in self.reading

    def installed_answer(self):
        if self.raises:
            raise RuntimeError("no registry")
        return self.installed

    def load(self, now, today=20.0, tomorrow=30.0, source="solcast"):
        """The forecast integration has loaded: a read succeeds."""
        self.forecast_data = ForecastData(
            source=source, available=True, last_update=now,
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
    coord._plan_forecast_basis = coord_mod._NO_PLAN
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

    @pytest.mark.parametrize("start", [float("nan"), float("inf"),
                                       float("-inf"), True, None])
    def test_a_start_time_that_cannot_be_counted_does_not_wait(self, start):
        coord = _coord()
        coord._boot_monotonic = start
        # a machine up for two minutes: True would count as "1 s"
        with patch.object(coord_mod.time, "monotonic", return_value=120.0):
            assert forecast_ready_for_plan(coord) is True

    def test_the_wait_ends_on_the_second(self):
        coord = _coord()
        with patch.object(coord_mod.time, "monotonic", return_value=1000.0):
            coord._boot_monotonic = 1000.0 - FORECAST_PLAN_WAIT_S
            assert forecast_ready_for_plan(coord) is True
            coord._boot_monotonic = 1000.0 - FORECAST_PLAN_WAIT_S + 0.5
            assert forecast_ready_for_plan(coord) is False

    def test_a_stale_forecast_is_no_forecast(self):
        """Read seven hours ago (limit six): it does not count as loaded."""
        coord = _coord()
        now = dt_util.now()
        coord._forecast_reader.load(now - timedelta(hours=7))
        assert forecast_ready_for_plan(coord) is False

    def test_a_stand_in_coordinator_never_waits(self):
        """A MagicMock has a start time that is no number: on a machine up
        for less than the wait it must not hold a plan."""
        with patch.object(coord_mod.time, "monotonic", return_value=120.0):
            assert forecast_ready_for_plan(MagicMock()) is True

    def test_a_real_reader_on_a_house_without_a_forecast(self):
        """The real ``installed_answer``: an empty registry is "none" only
        once Home Assistant runs; while it starts, nobody can say."""
        from homeassistant.core import CoreState
        from custom_components.solar_energy_management.coordinator.forecast_reader import (
            ForecastReader,
        )
        hass = MagicMock()
        hass.states.async_all.return_value = []
        hass.states.get.return_value = None
        coord = _coord()
        coord._forecast_reader = ForecastReader(
            hass, custom_entities=None, preferred_source=None)
        registry = MagicMock()
        registry.entities.values.return_value = []
        with patch("homeassistant.helpers.entity_registry.async_get",
                   return_value=registry):
            hass.state = CoreState.starting
            assert forecast_ready_for_plan(coord) is False
            hass.state = CoreState.running
            assert forecast_ready_for_plan(coord) is True


class TestEveryPlaneMustRead:
    """Two roofs, one forecast entry each: the source is available as soon
    as ONE plane reads (#838), and its sum is then half the sun."""

    def _two_planes(self, reading, uptime_s=5.0):
        coord = _coord(uptime_s=uptime_s)
        r = coord._forecast_reader
        r.load(dt_util.now(), today=6.0)
        r._entity_groups = {
            "forecast_today": ["sensor.west_today", "sensor.east_today"],
            "forecast_tomorrow": ["sensor.west_tomorrow", "sensor.east_tomorrow"],
        }
        r.reading = set(reading)
        return coord

    ALL = ("sensor.west_today", "sensor.east_today",
           "sensor.west_tomorrow", "sensor.east_tomorrow")

    def test_one_plane_still_loading_is_not_ready(self):
        coord = self._two_planes(self.ALL[:1] + self.ALL[2:])
        assert forecast_ready_for_plan(coord) is False

    def test_tomorrow_counts_too(self):
        """The evening plans tomorrow."""
        assert forecast_ready_for_plan(self._two_planes(self.ALL[:3])) is False

    def test_all_planes_read(self):
        assert forecast_ready_for_plan(self._two_planes(self.ALL)) is True

    def test_a_plane_that_stays_dark_does_not_hold_the_plan(self):
        coord = self._two_planes(self.ALL[:1],
                                 uptime_s=FORECAST_PLAN_WAIT_S + 1)
        assert forecast_ready_for_plan(coord) is True

    def test_a_source_without_planes_is_ready(self):
        coord = self._two_planes(())
        coord._forecast_reader._entity_groups = {}
        assert forecast_ready_for_plan(coord) is True

    def test_a_reader_that_keeps_no_planes_is_ready(self):
        """A stand-in reader, or one that names its planes differently."""
        coord = self._two_planes(())
        coord._forecast_reader._entity_groups = None
        assert forecast_ready_for_plan(coord) is True

    def test_a_failed_look_does_not_hold_the_plan(self):
        coord = self._two_planes(self.ALL)
        coord._forecast_reader._entity_state_ok = MagicMock(
            side_effect=RuntimeError("no state machine"))
        assert forecast_ready_for_plan(coord) is True

    def test_the_real_reader_answers_the_plane_question(self):
        """Tied to ``ForecastReader``: a rename there must fail here, not
        switch the rule off."""
        from types import SimpleNamespace
        from custom_components.solar_energy_management.coordinator.forecast_reader import (
            ForecastReader,
        )
        states = {"sensor.west_today": "4.0"}
        hass = MagicMock()
        hass.states.async_all.return_value = []
        hass.states.get = lambda eid: (
            SimpleNamespace(state=states[eid], attributes={})
            if eid in states else None)
        reader = ForecastReader(hass, custom_entities=None,
                                preferred_source=None)
        assert isinstance(reader._entity_groups, dict)
        reader._entity_groups = {
            "forecast_today": ["sensor.west_today", "sensor.east_today"]}
        assert coord_mod._forecast_planes(reader) == (1, 2)
        states["sensor.east_today"] = "unavailable"
        assert coord_mod._forecast_planes(reader) == (1, 2)
        states["sensor.east_today"] = "2.5"
        assert coord_mod._forecast_planes(reader) == (2, 2)
        assert reader.honoured is True, "nothing chosen, nothing denied"

    async def test_no_plan_on_half_a_forecast(self):
        coord = self._two_planes(self.ALL[:1])
        coord._forecast_reader.load(NIGHT, today=6.0)
        await _cycle(coord, NIGHT)
        coord._battery_charge_scheduler.evaluate.assert_not_called()
        coord._forecast_reader.reading = set(self.ALL)
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        coord._battery_charge_scheduler.evaluate.assert_called_once()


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
        assert coord._plan_forecast_basis is not None

    async def test_after_the_wait_the_plan_is_made_without_it(self):
        coord = _coord(uptime_s=FORECAST_PLAN_WAIT_S + 1)
        await _cycle(coord, NIGHT)
        kw = coord._battery_charge_scheduler.evaluate.call_args.kwargs
        assert kw["forecast_available"] is False
        assert kw["forecast_tomorrow_kwh"] == 0.0
        assert coord._plan_forecast_basis is None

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
        assert coord._plan_forecast_basis is None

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
        with caplog.at_level(logging.DEBUG, logger=coord_mod._LOGGER.name):
            for i in range(4):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert caplog.text.count("waiting for the solar forecast to load") == 1
        assert not [r for r in caplog.records if r.levelno >= logging.INFO], (
            "a start is no news: the wait is a debug line")

    async def test_a_restored_charge_keeps_running_through_the_wait(self):
        """A charge planned before the restart is not dropped by the wait."""
        from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
            restore_battery_verdict,
        )
        sched = _real_scheduler()
        restore_battery_verdict(sched, {
            "state": "scheduled", "target_soc": 80.0, "deficit_kwh": 5.0,
            "charge_power_w": 3000.0, "duration_min": 120,
            "evaluated_at": (NIGHT - timedelta(hours=1)).isoformat()})
        coord = _coord(sched)
        await _cycle(coord, NIGHT)
        assert sched.decision.state == SchedulerState.SCHEDULED
        assert sched.decision.target_soc == 80.0
        assert sched._last_evaluation_date is None, "no new plan yet"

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
        assert coord._plan_forecast_basis is None

        coord._forecast_reader.load(NIGHT + timedelta(seconds=10), today=40.0)
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date is None, "the re-plan is armed"
        assert "planning again (#1503)" in caplog.text
        assert sched.decision.state == SchedulerState.SCHEDULED, "not yet"

        await _cycle(coord, NIGHT + timedelta(seconds=20))
        assert sched.decision.state != SchedulerState.SCHEDULED, sched.decision.reason
        assert coord._plan_forecast_basis is not None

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
        assert coord._plan_forecast_basis is not None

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

    async def test_outside_a_window_no_second_plan_is_asked_for(self, caplog):
        """After 06:00 nothing can plan until the evening, and the evening's
        first plan reads the forecast anyway: nothing is armed, nothing is
        said (#485's log flood was a re-plan armed on every cycle)."""
        sched = _real_scheduler()
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        await _cycle(coord, NIGHT.replace(hour=5, minute=55))
        stamp = sched._last_evaluation_date
        day = NIGHT.replace(hour=6, minute=10)      # window closed at 06:00
        coord._forecast_reader.load(day, today=40.0)
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(5):
                await _cycle(coord, day + timedelta(seconds=10 * i))
        assert "planning again (#1503)" not in caplog.text
        assert sched._last_evaluation_date == stamp

    async def test_the_second_plan_is_asked_for_once(self, caplog):
        """Inside the window: armed on one cycle, planned on the next, and
        then quiet."""
        sched = _real_scheduler()
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        await _cycle(coord, NIGHT)
        coord._forecast_reader.load(NIGHT, today=40.0)
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(1, 30):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert caplog.text.count("planning again (#1503)") == 1

    async def test_a_stand_in_coordinator_without_the_mark_plans_as_before(self):
        """A coordinator built without ``__init__`` has no mark: no re-plan
        is armed, nothing raises."""
        sched = _real_scheduler()
        coord = _coord(sched)
        coord._forecast_reader.load(NIGHT, today=40.0)
        del coord._plan_forecast_basis
        await _cycle(coord, NIGHT)
        stamp = sched._last_evaluation_date
        del coord._plan_forecast_basis
        await _cycle(coord, NIGHT + timedelta(seconds=10))
        assert sched._last_evaluation_date == stamp


class TestTheDayWindowDoesNotLoop:
    """Review: with the day switch on, a day window that ended early
    (``no_day_window``) kept the old mark, the re-plan was armed, the
    evaluation ended early again — a plan and a log line every other cycle,
    all day."""

    def _day(self, price=None):
        sched = _real_scheduler()
        sched._config.day_charge_enabled = True
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        coord.config["battery_day_cheap_charge"] = True
        if price is not None:
            coord._tariff_provider.get_price_at.side_effect = price
        runs = []
        real_none, real_eval = sched.no_day_window, sched.evaluate
        sched.no_day_window = lambda *a, **k: (runs.append("none"),
                                               real_none(*a, **k))[1]
        sched.evaluate = lambda *a, **k: (runs.append("plan"),
                                          real_eval(*a, **k))[1]
        return coord, sched, runs

    async def test_a_night_plan_without_a_forecast_then_a_day_without_a_window(
            self, caplog):
        coord, sched, runs = self._day()        # dear 06-21: no cheap day hours
        await _cycle(coord, NIGHT.replace(hour=5, minute=55))
        assert coord._plan_forecast_basis is None
        day = NIGHT.replace(hour=6, minute=10)
        coord._forecast_reader.load(day, today=40.0)
        del runs[:]
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(60):                 # ten minutes of cycles
                await _cycle(coord, day + timedelta(seconds=10 * i))
        assert runs == ["none"], runs
        assert "planning again (#1503)" not in caplog.text
        assert coord._plan_forecast_basis is not None

    async def test_a_day_plan_without_a_forecast_then_no_window_left(
            self, caplog):
        cheap_13_15 = (lambda when: CHEAP if (13 <= when.hour < 15
                                              or when.hour >= 21
                                              or when.hour < 6) else DEAR)
        coord, sched, runs = self._day(cheap_13_15)
        await _cycle(coord, NIGHT.replace(hour=12))
        assert coord._plan_forecast_basis is None
        late = NIGHT.replace(hour=15, minute=30)
        coord._forecast_reader.load(late, today=40.0)
        del runs[:]
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(60):
                await _cycle(coord, late + timedelta(seconds=10 * i))
        assert len(runs) <= 2, runs
        assert caplog.text.count("planning again (#1503)") <= 1
        assert coord._plan_forecast_basis is not None

    async def test_a_day_plan_is_made_again_when_the_forecast_arrives(self):
        """Inside the day window, before the cheap hours: the second plan
        counts the sun."""
        cheap_13_15 = (lambda when: CHEAP if (13 <= when.hour < 15
                                              or when.hour >= 21
                                              or when.hour < 6) else DEAR)
        coord, sched, runs = self._day(cheap_13_15)
        noon = NIGHT.replace(hour=12)
        await _cycle(coord, noon)
        coord._forecast_reader.load(noon, today=40.0)
        del runs[:]
        with patch.object(coord, "_evaluate_day_window") as day:
            await _cycle(coord, noon + timedelta(seconds=10))    # armed
            day.assert_not_called()
            await _cycle(coord, noon + timedelta(seconds=20))    # planned
            day.assert_called_once()
        assert coord._plan_forecast_basis is not None


class TestAStandInIsNotTheForecast:
    """Review: the chosen source (two roofs) still loading, another source
    with one plane already reading — the reader uses the stand-in meanwhile.
    The plan went ahead on its 3 kWh, booked a charge, and was not made
    again when the chosen source came with 40."""

    def _stand_in(self, uptime_s=5.0, sched=None):
        coord = _coord(sched, uptime_s=uptime_s)
        r = coord._forecast_reader
        r.load(NIGHT, today=3.0, source="forecast_solar")
        r.honoured = False
        return coord

    def test_a_stand_in_is_not_ready(self):
        coord = self._stand_in()
        coord._forecast_reader.load(dt_util.now(), today=3.0,
                                    source="forecast_solar")
        assert forecast_ready_for_plan(coord) is False

    def test_the_chosen_source_is_ready(self):
        coord = self._stand_in()
        coord._forecast_reader.load(dt_util.now(), today=40.0,
                                    source="open_meteo")
        coord._forecast_reader.honoured = True
        assert forecast_ready_for_plan(coord) is True

    def test_a_choice_that_never_comes_does_not_hold_the_plan(self):
        coord = self._stand_in(uptime_s=FORECAST_PLAN_WAIT_S + 1)
        coord._forecast_reader.load(dt_util.now(), today=3.0,
                                    source="forecast_solar")
        assert forecast_ready_for_plan(coord) is True

    async def test_a_plan_on_the_stand_in_is_made_again_on_the_chosen_source(
            self, caplog):
        """Past the wait: the stand-in's plan books a charge; the chosen
        source arrives; two cycles later the charge is gone."""
        sched = _real_scheduler()
        coord = self._stand_in(uptime_s=FORECAST_PLAN_WAIT_S + 1, sched=sched)
        await _cycle(coord, NIGHT)
        assert sched.decision.state == SchedulerState.SCHEDULED
        assert coord._plan_forecast_basis == ("forecast_solar", 0)

        coord._forecast_reader.load(NIGHT, today=40.0, source="open_meteo")
        coord._forecast_reader.honoured = True
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(1, 30):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert sched.decision.state != SchedulerState.SCHEDULED
        assert caplog.text.count("planning again (#1503)") == 1
        assert coord._plan_forecast_basis == ("open_meteo", 0)


class TestMorePlanesIsMoreForecast:
    def _planes(self, reading, sched=None):
        coord = _coord(sched, uptime_s=FORECAST_PLAN_WAIT_S + 1)
        r = coord._forecast_reader
        r.load(NIGHT, today=3.0)
        r._entity_groups = {
            "forecast_today": ["sensor.west_today", "sensor.east_today"]}
        r.reading = set(reading)
        return coord

    async def test_a_plan_on_one_roof_is_made_again_on_two(self, caplog):
        sched = _real_scheduler()
        coord = self._planes(["sensor.west_today"], sched)
        await _cycle(coord, NIGHT)
        assert sched.decision.state == SchedulerState.SCHEDULED
        coord._forecast_reader.load(NIGHT, today=40.0)
        coord._forecast_reader.reading.add("sensor.east_today")
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(1, 30):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert sched.decision.state != SchedulerState.SCHEDULED
        assert caplog.text.count("planning again (#1503)") == 1

    async def test_a_roof_going_dark_asks_for_no_second_plan(self, caplog):
        """A loss is the half-hourly evaluation's: a flapping plane must
        not plan on every flap."""
        sched = _real_scheduler()
        coord = self._planes(["sensor.west_today", "sensor.east_today"], sched)
        await _cycle(coord, NIGHT)
        stamp = sched._last_evaluation_date
        coord._forecast_reader.reading.discard("sensor.east_today")
        with caplog.at_level(logging.INFO, logger=coord_mod._LOGGER.name):
            for i in range(1, 30):
                await _cycle(coord, NIGHT + timedelta(seconds=10 * i))
        assert sched._last_evaluation_date == stamp
        assert "planning again (#1503)" not in caplog.text


class TestWhatCountsAsAGain:
    @pytest.mark.parametrize("made_on, now_on, gained", [
        (None, ("solcast", 0), True),                  # none → a forecast
        (None, None, False),                           # still none
        (("solcast", 0), None, False),                 # lost: not a gain
        (("solcast", 0), ("solcast", 0), False),       # the same
        (("forecast_solar", 1), ("open_meteo", 2), True),   # another source
        (("open_meteo", 1), ("open_meteo", 2), True),  # one more plane
        (("open_meteo", 2), ("open_meteo", 1), False),  # one plane fewer
    ])
    def test_the_rule(self, made_on, now_on, gained):
        assert coord_mod.forecast_basis_gained(made_on, now_on) is gained

    def test_no_plan_yet_is_never_a_gain(self):
        assert coord_mod.forecast_basis_gained(
            coord_mod._NO_PLAN, ("solcast", 0)) is False
