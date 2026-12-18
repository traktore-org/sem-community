"""(#1503, round 2) The energy plan for the car and the loads was made before
the solar forecast had loaded.

The battery plan already waits for the forecast after a start
(``forecast_ready_for_plan``). The energy plan tick did not. On the first
cycles after a restart the forecast reads nothing, so the tick's solar term
read 0 kWh:

* a plan restored from before the restart compared unequal ("ask changed")
  and was made again with no sun — car and load blocks on the grid for sun
  that was on its way;
* the forecast then loaded, the solar term moved by more than 3 kWh, and
  the plan was made a third time. A block that started in between stopped.

Now the tick neither compares nor makes a plan while the forecast loads,
by the battery plan's rule: at most ``FORECAST_PLAN_WAIT_S`` of uptime, no
wait on a house with no forecast integration. A path that owed the plan a
rebuild during the wait (the day charge found switched off) leaves it to
the tick, which makes it once the forecast reads.

These tests drive the REAL tick, the REAL demand signature and the REAL
restore; only the plan builder is a spy that records whether it had sun.
"""
from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    FORECAST_PLAN_WAIT_S,
    SEMCoordinator,
    available_forecast,
)
from custom_components.solar_energy_management.coordinator.forecast_reader import (
    ForecastData,
)

#: 02:00 on a night: the plan's energy day ends at 07:00 today
NIGHT = datetime(2026, 12, 17, 2, 0,
                 tzinfo=coord_mod.dt_util.DEFAULT_TIME_ZONE)


class _Reader:
    """The forecast reader: what it last read, and whether the house has a
    forecast integration (True / False / None = could not ask)."""

    def __init__(self, installed=True):
        self.installed = installed
        self.forecast_data = ForecastData()
        self._entity_groups = {}
        self.reading = set()
        self.honoured = True

    def _entity_state_ok(self, entity_id):
        return entity_id in self.reading

    def installed_answer(self):
        return self.installed

    def load(self, now, remaining=20.0, tomorrow=30.0):
        self.forecast_data = ForecastData(
            source="solcast", available=True, last_update=now,
            forecast_today_kwh=remaining, forecast_remaining_today_kwh=remaining,
            forecast_tomorrow_kwh=tomorrow)


class _Store:
    def __init__(self):
        self.state = None

    def set_energy_plan_state(self, state):
        self.state = state


def _coord(*, installed=True, uptime_s=5.0):
    """A coordinator ``uptime_s`` after its start, the forecast not loaded,
    no battery and no charger: the plan waits for nothing but the sun."""
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        coord = SEMCoordinator.__new__(SEMCoordinator)
    coord.config = {"battery_capacity_kwh": 0}
    coord._battery_charge_scheduler = None
    coord.time_manager = SimpleNamespace(get_night_end_time=lambda: "07:00")
    coord._forecast_reader = _Reader(installed=installed)
    coord._forecast_tracker = None
    coord._surplus_controller = None
    coord._battery_adapters = None
    coord._tariff_provider = SimpleNamespace(
        get_tariff_data=lambda: SimpleNamespace(upcoming_prices=[]))
    coord._storage = _Store()
    coord._boot_monotonic = time.monotonic() - uptime_s
    coord._energy_plan_shadow = None
    coord._shadow_plan_date = None
    coord._plan_ev_conn_sig = None
    coord._runtimes_restored = True
    coord._manual_replan_requested = False
    coord._replan_after_forecast = False
    #: one row per plan made: (cause, the tomorrow kWh it saw or None)
    coord.built = []

    def _build(scheduler, energy, power=None, replan_cause="initial"):
        fd = available_forecast(coord)
        coord.built.append((replan_cause, None if fd is None
                            else fd.forecast_tomorrow_kwh))
        coord._energy_plan_shadow = {
            "computed_at": coord_mod.dt_util.now().isoformat(),
            "demands": [], "blocks": [],
            "sun_tomorrow": None if fd is None else fd.forecast_tomorrow_kwh}
        return True

    coord._shadow_energy_plan = _build
    return coord


@pytest.fixture
def at_night(monkeypatch):
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: NIGHT)
    return NIGHT


def _tick(coord):
    power = SimpleNamespace(ev_connected=False, ev_connected_per_charger={},
                            battery_soc_unavailable=False)
    SEMCoordinator._energy_plan_tick(coord, power, None)


def _stamped_before(now):
    """The plan made with the forecast before the restart, and stored."""
    before = _coord(uptime_s=FORECAST_PLAN_WAIT_S + 3600)
    before._forecast_reader.load(now)
    _tick(before)
    assert before.built == [("initial", 30.0)]
    return before


def _restarted_from(before):
    """The same house after a restart: the stored plan restored, the
    forecast not loaded yet, five seconds of uptime."""
    after = _coord()
    SEMCoordinator._restore_energy_plan(after, before._storage.state)
    assert after._shadow_plan_date is not None, "the plan was restored"
    return after


class TestARestoredPlanSurvivesTheLoadingForecast:
    """The reboot must not reshuffle the night (#638): a forecast that has
    not loaded yet is not a day without sun."""

    def test_the_restored_plan_stands_while_the_forecast_loads(self, at_night):
        after = _restarted_from(_stamped_before(at_night))
        plan = after._energy_plan_shadow
        for _ in range(3):
            _tick(after)
        assert after.built == [], (
            "a plan made while the forecast loads counts no sun — the car "
            "and the loads were booked on the grid")
        assert after._energy_plan_shadow is plan
        assert after._shadow_plan_date is not None, \
            "the stamp stays: clearing it ends the night's record"

    def test_the_loaded_forecast_does_not_remake_the_same_night(self, at_night):
        after = _restarted_from(_stamped_before(at_night))
        plan = after._energy_plan_shadow
        _tick(after)
        after._forecast_reader.load(at_night)
        _tick(after)
        _tick(after)
        assert after.built == [], (
            "same night, same sun: the restored plan stands")
        assert after._energy_plan_shadow is plan

    def test_a_changed_sky_still_remakes_the_plan(self, at_night):
        """The wait holds the compare back; it does not swallow news."""
        after = _restarted_from(_stamped_before(at_night))
        _tick(after)
        after._forecast_reader.load(at_night, tomorrow=10.0)
        _tick(after)
        assert after.built == [("ask changed", 10.0)]


class TestAFirstPlanWaitsForTheForecast:

    def test_no_plan_until_the_forecast_reads_then_one_with_sun(self, at_night):
        coord = _coord()
        _tick(coord)
        _tick(coord)
        assert coord.built == []
        coord._forecast_reader.load(at_night)
        _tick(coord)
        _tick(coord)
        assert coord.built == [("initial", 30.0)], (
            "one plan, made with the sun — not one without it and a second "
            "when the forecast arrives")
        assert coord._storage.state["plan"]["sun_tomorrow"] == 30.0

    def test_one_roof_of_two_is_not_the_forecast_yet(self, at_night):
        """The battery plan's rule, planes and all: half the sun waits."""
        coord = _coord()
        coord._forecast_reader._entity_groups = {
            "forecast_today": ["sensor.east_today", "sensor.west_today"],
            "forecast_tomorrow": ["sensor.east_tomorrow",
                                  "sensor.west_tomorrow"]}
        coord._forecast_reader.reading = {"sensor.east_today",
                                          "sensor.east_tomorrow"}
        coord._forecast_reader.load(at_night, tomorrow=15.0)
        _tick(coord)
        assert coord.built == []
        coord._forecast_reader.reading |= {"sensor.west_today",
                                           "sensor.west_tomorrow"}
        coord._forecast_reader.load(at_night, tomorrow=30.0)
        _tick(coord)
        assert coord.built == [("initial", 30.0)]

    def test_a_house_with_no_forecast_plans_at_once(self, at_night):
        coord = _coord(installed=False)
        _tick(coord)
        assert coord.built == [("initial", None)]

    @pytest.mark.parametrize("installed", [True, None])
    def test_the_wait_ends_after_ten_minutes(self, at_night, installed):
        coord = _coord(installed=installed,
                       uptime_s=FORECAST_PLAN_WAIT_S - 30)
        _tick(coord)
        assert coord.built == []
        coord._boot_monotonic -= 31
        _tick(coord)
        assert coord.built == [("initial", None)], (
            "a forecast that never comes does not hold the plan for ever")

    def test_the_samples_keep_running_while_the_plan_waits(self, at_night):
        """The comfort model needs every cycle's sample (#638 Phase 3)."""
        coord = _coord()
        dev = MagicMock()
        coord._surplus_controller = SimpleNamespace(
            get_devices_sorted=lambda: [dev])
        coord._record_drift_rows = MagicMock()
        _tick(coord)
        assert coord.built == []
        dev.record_comfort_sample.assert_called_once_with(at_night)
        coord._record_drift_rows.assert_called_once()

    def test_a_manual_replan_in_the_wait_runs_once_the_forecast_reads(
            self, at_night):
        coord = _coord()
        coord._manual_replan_requested = True
        _tick(coord)
        assert coord.built == []
        assert coord._manual_replan_requested is True, \
            "the request is kept for the end of the wait"
        coord._forecast_reader.load(at_night)
        _tick(coord)
        assert coord.built == [("manual", 30.0)]


class TestTheDaySwitchOffInTheWait:
    """(sibling) The day charge found switched off on the first cycle after
    a start ends the day verdict, and made the plan at once — with no sun.
    The tick's wait alone would have left that plan standing: the solar
    term then matched the restored one. Now the tick makes it once the
    forecast reads, and keeps the restored stamp meanwhile."""

    @staticmethod
    def _day_verdict(coord):
        from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
            BatteryChargeScheduler,
            SchedulerConfig,
            SchedulerDecision,
            SchedulerState,
        )
        sched = BatteryChargeScheduler(MagicMock(), SchedulerConfig(
            enabled=True, day_charge_enabled=True))
        sched._decision = SchedulerDecision(
            state=SchedulerState.SCHEDULED, reason="day",
            evaluated_at=NIGHT, day_deadline=NIGHT)
        coord._battery_charge_scheduler = sched
        coord.config["battery_day_cheap_charge"] = False   # switched off
        return sched

    @staticmethod
    async def _evaluate(coord):
        """Only the switch-off step: the night plan's own wait for a
        battery level ends the evaluation right after it."""
        power = MagicMock(battery_soc=50.0, ev_connected=False)
        with patch.object(coord_mod, "battery_soc_ready_for_plan",
                          return_value=False):
            await coord._maybe_run_scheduler_evaluation(power, None)

    async def test_in_the_wait_the_plan_is_owed_not_made(self, at_night):
        after = _restarted_from(_stamped_before(at_night))
        stamp = after._shadow_plan_date
        sched = self._day_verdict(after)
        await self._evaluate(after)
        assert sched.decision.day_deadline is None, \
            "the day verdict ends at once: the battery stops"
        assert after.built == []
        assert after._replan_after_forecast is True
        _tick(after)
        assert after.built == []
        assert after._shadow_plan_date == stamp
        after._forecast_reader.load(at_night)
        _tick(after)
        _tick(after)
        assert after.built == [("forecast loaded", 30.0)], (
            "the owed plan is made once the forecast reads — the restored "
            "stamp and the same sun would never have made it again")
        assert after._replan_after_forecast is False
        assert after._shadow_plan_date == stamp
        assert after._storage.state["plan"]["sun_tomorrow"] == 30.0

    async def test_the_stamp_stays_while_the_owed_plan_cannot_be_made(
            self, at_night):
        """No battery level yet: the night's record stays open and the
        plan is still owed."""
        after = _restarted_from(_stamped_before(at_night))
        stamp = after._shadow_plan_date
        self._day_verdict(after)
        await self._evaluate(after)
        after._forecast_reader.load(at_night)
        with patch.object(coord_mod, "battery_soc_ready_for_plan",
                          return_value=False):
            _tick(after)
            _tick(after)
        assert after.built == []
        assert after._shadow_plan_date == stamp, \
            "a cleared stamp closes the night's record"
        assert after._replan_after_forecast is True
        _tick(after)
        assert after.built == [("forecast loaded", 30.0)]
        assert after._replan_after_forecast is False

    async def test_a_changed_sky_keeps_the_owed_cause(self, at_night):
        """The owed plan is made whatever else moved; it is not kept back
        as an identical repack of the night it replaces."""
        after = _restarted_from(_stamped_before(at_night))
        self._day_verdict(after)
        await self._evaluate(after)
        after._forecast_reader.load(at_night, tomorrow=10.0)
        _tick(after)
        assert after.built == [("forecast loaded", 10.0)]

    async def test_a_wait_that_runs_out_says_so(self, at_night):
        after = _restarted_from(_stamped_before(at_night))
        self._day_verdict(after)
        await self._evaluate(after)
        after._boot_monotonic -= FORECAST_PLAN_WAIT_S
        _tick(after)
        assert after.built == [("forecast wait over", None)]

    async def test_with_the_forecast_the_plan_is_made_at_once(self, at_night):
        coord = _coord()
        sched = self._day_verdict(coord)
        coord._forecast_reader.load(at_night)
        await self._evaluate(coord)
        assert sched.decision.day_deadline is None
        assert coord.built == [("initial", 30.0)]
        assert coord._replan_after_forecast is False


class TestARestartAfterTheNightEnd:
    """The restored stamp names a night that has ended (07:00). That night
    is over whatever the plan waits for: its record closes at once, and
    the new day's plan is made once the forecast reads."""

    def test_the_ended_night_is_closed_in_the_wait(self, monkeypatch):
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: NIGHT)
        before = _stamped_before(NIGHT)
        morning = NIGHT.replace(hour=7, minute=5)
        monkeypatch.setattr(coord_mod.dt_util, "now",
                            lambda *a, **k: morning)
        after = _restarted_from(before)
        _tick(after)
        assert after.built == []
        assert after._shadow_plan_date is None
        after._forecast_reader.load(morning)
        _tick(after)
        assert after.built == [("initial", 30.0)]
        assert after._shadow_plan_date == NIGHT.date().replace(day=18)


def test_one_rule_for_both_plans():
    """The tick asks the battery plan's question, and asks it before the
    demand signature (a cold world is neither compared nor stamped)."""
    import ast
    import inspect
    import textwrap

    from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
        EnergyPlanAssemblyMixin,
    )
    tree = ast.parse(textwrap.dedent(
        inspect.getsource(EnergyPlanAssemblyMixin._energy_plan_tick)))
    lines = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            lines.setdefault(node.func.attr, node.lineno)
    assert "forecast_ready_for_plan" in lines
    assert lines["forecast_ready_for_plan"] < lines[
        "_energy_plan_demand_signature"]
