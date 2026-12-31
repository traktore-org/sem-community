"""#1575 — the battery topped up at night below the Min deficit.

@bjasiewicz (Solplanet, Min deficit 2 kWh): the 22:00 charge filled the
pack from 42 % to 95 %. The house then used the battery, and at 01:00 and
04:11 SEM charged it again, about 0.3 kWh each time; the inverter switched
mode twice for a few minutes each time.

Cause: each re-plan compared Min deficit with the night's whole need
(13.6 kWh, counted from the window's first level), never with the charge it
would start (the target less the live level). The night's charge was kept
as a standing state: once done, the next drift started it again (class 159).

Now the window's charge is a job. It is open from its first SCHEDULED
verdict until the pack is seen at its target (``note_level``, every cycle,
three reads in a row); while open it goes on to its target, between blocks
too. A charge that would start outside an open job puts in at least Min
deficit, or it does not start.

Sibling (same function): the day window counts its need from the live
level, so the need shrank as the charge ran and the old threshold stopped
every day charge short of its target by up to Min deficit.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
    restore_battery_verdict,
    serialize_battery_verdict,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)

from .test_battery_scheduler_rolling_horizon import (
    COORD_DT_PATH,
    _build_rate_coordinator,
)

SCHED_DT = ("custom_components.solar_energy_management.coordinator."
            "battery_charge_scheduler.dt_util")

USABLE = 25.0       # 42 % → 95 % is 13.25 kWh, the reporter's ~13.6
NEED = 13.6         # the night's need, as the reporter's plan read it


def _at(hour, minute=0, day_offset=0):
    return (dt_util.now() + timedelta(days=day_offset)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


def _scheduler(min_deficit=2.0, max_target=95.0):
    return BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        enabled=True, battery_capacity_kwh=USABLE / 0.95,
        battery_usable_capacity_kwh=USABLE,
        usable_capacity_explicit=True,
        battery_max_charge_power_w=5000.0, roundtrip_efficiency=0.92,
        min_deficit_kwh=min_deficit, max_target_soc=max_target,
        trigger_hour=21, planning_window_hours=9, replan_interval_min=30))


def _night(s, now, soc, need=NEED):
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = now
        return s.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=need, off_peak_rate=0.10,
            peak_rate=0.40, forecast_available=False)


def _seen(s, soc, now, reads=3):
    for _ in range(reads):
        s.note_level(soc, now)


def _charged_and_full():
    """The reporter's night up to 00:45: planned at 22:00, full at 00:45."""
    s = _scheduler()
    first = _night(s, _at(22), 42.0)
    assert first.state == SchedulerState.SCHEDULED
    assert first.target_soc == pytest.approx(95.0)
    _seen(s, 95.0, _at(0, 45, 1))
    return s


# ── 1. the reporter's night ────────────────────────────────────────────────
class TestTheReportersNight:

    @pytest.mark.parametrize("now, soc", [
        (_at(1, 0, 1), 93.8),     # 01:00, 0.3 kWh
        (_at(4, 11, 1), 93.5),    # 04:11, 0.4 kWh
    ])
    def test_no_top_up_after_the_charge_ended(self, now, soc):
        s = _charged_and_full()
        d = _night(s, now, soc)
        assert d.state == SchedulerState.NOT_NEEDED
        assert not d.should_charge
        # the target stays what the night planned
        assert d.target_soc == pytest.approx(95.0)
        assert "below threshold 2.0 kWh" in d.reason

    def test_both_re_plans_stay_quiet(self):
        s = _charged_and_full()
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.NOT_NEEDED
        assert _night(s, _at(4, 11, 1), 93.5).state == SchedulerState.NOT_NEEDED

    def test_the_charge_runs_to_its_target(self):
        """Not yet at the target: 1 kWh left, under 2 kWh, goes on."""
        s = _scheduler()
        _night(s, _at(22), 42.0)
        _seen(s, 91.0, _at(0, 30, 1))
        d = _night(s, _at(0, 30, 1), 91.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)

    def test_a_top_up_of_min_deficit_or_more_starts(self):
        """The house took 2.25 kWh by 04:00: at least Min deficit is short,
        so SEM charges, as the setting says; that charge is a new job."""
        s = _charged_and_full()
        d = _night(s, _at(4, 0, 1), 86.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)
        assert _night(s, _at(4, 30, 1), 93.0).state == SchedulerState.SCHEDULED

    def test_a_smaller_min_deficit_allows_the_top_up(self):
        s = _scheduler(min_deficit=0.25)
        _night(s, _at(22), 42.0)
        _seen(s, 95.0, _at(0, 45, 1))
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.SCHEDULED


# ── 2. when the job is done ────────────────────────────────────────────────
class TestTheJobEnds:

    def test_two_reads_are_not_enough(self):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        _seen(s, 95.0, _at(0, 45, 1), reads=2)
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.SCHEDULED

    def test_a_read_below_starts_the_count_again(self):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        now = _at(0, 45, 1)
        for soc in (95.0, 95.0, 92.0, 95.0, 95.0):
            s.note_level(soc, now)
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.SCHEDULED

    @pytest.mark.parametrize("bad", [None, "unknown", float("nan")])
    def test_a_level_that_is_no_number_counts_nothing(self, bad):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        now = _at(0, 45, 1)
        s.note_level(95.0, now)
        s.note_level(95.0, now)
        s.note_level(bad, now)
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.SCHEDULED

    def test_a_split_charge_runs_its_second_block(self):
        """The plan packs the cheapest hours, not one run: 02-04 and 05.
        Between them the pack waits at 90 %, 1 kWh short — the job is not
        done, so the 05:00 block still charges it."""
        s = _scheduler()
        assert _night(s, _at(21, 5), 50.0, need=11.0).target_soc \
            == pytest.approx(94.0)
        _seen(s, 90.0, _at(4, 10, 1))
        d = _night(s, _at(4, 30, 1), 90.0, need=11.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(94.0)

    def test_already_at_target_ends_it(self):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        assert _night(s, _at(0, 45, 1), 94.5).state == SchedulerState.NOT_NEEDED
        assert _night(s, _at(1, 15, 1), 93.8).state == SchedulerState.NOT_NEEDED

    def test_tomorrow_night_is_a_new_window(self):
        """Last night's open job does not carry over: tonight's first plan
        with 1.25 kWh of room starts nothing."""
        s = _scheduler()
        _night(s, _at(22), 42.0)            # open, never seen full
        d = _night(s, _at(21, 5, 1), 90.0, need=5.0)
        assert d.state == SchedulerState.NOT_NEEDED

    def _paid(self, s, soc=60.0):
        with patch(SCHED_DT) as mock_dt:
            mock_dt.now.return_value = _at(1, 0, 1)
            paid = s.evaluate(current_soc=soc, forecast_tomorrow_kwh=0.0,
                              expected_consumption_kwh=1.5,
                              off_peak_rate=0.10, peak_rate=0.40,
                              forecast_available=False, current_price=-0.01)
        assert paid.price_forced
        return paid

    def test_a_paid_charge_is_not_the_nights_job(self):
        """The night needs 1.5 kWh, under Min deficit: no charge, as before.
        A negative price at 01:00 charges anyway; at 01:15 the price is
        back above 0 and the night's small need still buys nothing."""
        s = _scheduler()
        self._paid(s)
        d = _night(s, _at(1, 15, 1), 62.0, need=1.5)
        assert d.state == SchedulerState.NOT_NEEDED

    def test_after_a_paid_charge_a_small_rest_is_not_bought(self):
        s = _scheduler()
        self._paid(s, soc=90.0)
        d = _night(s, _at(1, 15, 1), 93.8, need=20.0)
        assert d.state == SchedulerState.NOT_NEEDED

    def test_reads_count_while_the_verdict_says_not_profitable(self):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        with patch(SCHED_DT) as mock_dt:
            mock_dt.now.return_value = _at(0, 30, 1)
            dear = s.evaluate(current_soc=80.0, forecast_tomorrow_kwh=0.0,
                              expected_consumption_kwh=NEED,
                              off_peak_rate=0.90, peak_rate=0.40,
                              forecast_available=False)
        assert dear.state == SchedulerState.NOT_PROFITABLE
        _seen(s, 95.0, _at(0, 45, 1))
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.NOT_NEEDED

    def test_done_asks_for_a_new_plan_at_once(self):
        """The SCHEDULED verdict, and the blocks the plan booked for it,
        must not run on to the next half hour."""
        s = _charged_and_full()
        assert s._last_evaluation_date is None
        assert s.should_trigger_evaluation(_at(0, 46, 1))

    def test_reset_ends_it(self):
        s = _scheduler()
        _night(s, _at(22), 42.0)
        s.reset()
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.NOT_NEEDED


# ── 3. the first plan of the night ─────────────────────────────────────────
class TestTheFirstPlan:

    def test_little_room_to_the_target_is_no_charge(self):
        """90 % with a 95 % cap: the charge is 1.25 kWh, under 2 kWh,
        though the night's need is 5 kWh."""
        d = _night(_scheduler(), _at(21, 5), 90.0, need=5.0)
        assert d.state == SchedulerState.NOT_NEEDED
        assert "Charge 1.2 kWh (90% → 95%)" in d.reason

    def test_enough_room_charges_as_before(self):
        d = _night(_scheduler(), _at(21, 5), 50.0, need=5.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(70.0)

    def test_a_small_need_is_still_no_charge(self):
        """The night's whole need under the threshold: no charge, as
        before — however low the pack is."""
        d = _night(_scheduler(), _at(21, 5), 10.0, need=1.5)
        assert d.state == SchedulerState.NOT_NEEDED
        assert "Deficit 1.5 kWh below threshold" in d.reason


# ── 4. after a restart ─────────────────────────────────────────────────────
class TestAfterARestart:

    def _restored(self, saved_at):
        before = _scheduler()
        _night(before, saved_at, 42.0)
        payload = serialize_battery_verdict(before.decision)
        after = _scheduler()
        restore_battery_verdict(after, payload)
        return after

    def test_a_restored_charge_goes_on(self):
        s = self._restored(_at(22))
        assert _night(s, _at(0, 30, 1), 91.0).state == SchedulerState.SCHEDULED

    def test_yesterdays_verdict_opens_nothing(self):
        s = self._restored(_at(22, 0, -1))
        assert _night(s, _at(0, 30, 1), 91.0).state == SchedulerState.NOT_NEEDED

    def test_a_saved_offset_names_tonights_window(self):
        """A verdict saved with another offset than the local one (a clock
        change since) is still tonight's: the key is taken in local time."""
        before = _scheduler()
        _night(before, _at(22), 42.0)
        payload = serialize_battery_verdict(before.decision)
        other = timezone(timedelta(hours=5))
        payload["evaluated_at"] = datetime.fromisoformat(
            payload["evaluated_at"]).astimezone(other).isoformat()
        after = _scheduler()
        restore_battery_verdict(after, payload)
        assert _night(after, _at(0, 30, 1), 91.0).state \
            == SchedulerState.SCHEDULED


# ── 5. the day window: a running charge is not cut short ──────────────────
def _day(s, soc):
    """A day plan: 6 kWh of dear evening hours, charged before 15:00."""
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = _at(12, 30)
        return s.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=0.0, off_peak_rate=0.10,
            peak_rate=0.50, forecast_available=True, floor_soc=0.0,
            bridge_slots=[(0.50, 6.0)], day_deadline=_at(15))


class TestTheDayCharge:

    def test_the_target_holds_as_the_need_shrinks(self):
        s = _scheduler()
        assert _day(s, 0.0).target_soc == pytest.approx(24.0)
        # 1.5 kWh left, under the 2 kWh threshold: the charge goes on
        d = _day(s, 18.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(24.0)

    def test_no_new_day_charge_under_the_threshold(self):
        assert _day(_scheduler(), 18.0).state == SchedulerState.NOT_NEEDED

    def test_a_day_charge_ends_at_its_target(self):
        s = _scheduler()
        _day(s, 0.0)
        assert _day(s, 24.0).state == SchedulerState.NOT_NEEDED

    def test_the_end_of_the_day_window_ends_it(self):
        s = _scheduler()
        _day(s, 0.0)
        s.no_day_window(_at(13))
        assert _day(s, 18.0).state == SchedulerState.NOT_NEEDED


# ── 6. the coordinator tells the scheduler the level every cycle ───────────
class TestTheCoordinatorPassesIt:

    @pytest.mark.asyncio
    async def test_three_cycles_at_target_end_the_job(self):
        """Between two re-plans (no evaluation due): only the per-cycle
        read can see the pack full."""
        provider = MagicMock()
        provider.price_series_fingerprint = MagicMock(return_value=1)
        provider.get_charge_window_rate = MagicMock(return_value=0.10)
        provider.get_next_daytime_rate = MagicMock(return_value=0.40)
        provider.get_current_import_rate = MagicMock(return_value=0.10)
        provider.get_price_at = MagicMock(return_value=0.10)
        coord, _ = _build_rate_coordinator(provider, _at(0, 45, 1))
        s = _scheduler()
        _night(s, _at(22), 42.0)
        s._last_evaluation_date = _at(0, 40, 1)      # no re-plan due
        s._planned_soc = 95.0                        # no SOC-drift re-plan
        coord._battery_charge_scheduler = s
        coord._shadow_energy_plan = MagicMock()
        for i in range(2):
            now = _at(0, 45, 1) + timedelta(seconds=10 * i)
            with patch(COORD_DT_PATH) as mock_dt:
                mock_dt.now.return_value = now
                await coord._maybe_run_scheduler_evaluation(
                    MagicMock(battery_soc=95.0, ev_connected=False))
        assert s.decision.state == SchedulerState.SCHEDULED   # no re-plan ran
        assert s._last_evaluation_date is not None
        with patch(COORD_DT_PATH) as mock_dt:
            mock_dt.now.return_value = _at(0, 45, 1) + timedelta(seconds=20)
            await coord._maybe_run_scheduler_evaluation(
                MagicMock(battery_soc=95.0, ev_connected=False))
        # the third read ends the job and plans again in the same cycle
        assert s.decision.state == SchedulerState.NOT_NEEDED
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.NOT_NEEDED

    def test_the_read_comes_before_the_re_plan_check(self):
        """Every cycle with a level, not only the ones that re-plan."""
        src = textwrap.dedent(inspect.getsource(
            SEMCoordinator._maybe_run_scheduler_evaluation))
        note = trigger = None
        for node in ast.walk(ast.parse(src)):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)):
                if node.func.attr == "note_level" and note is None:
                    note = node.lineno
                if (node.func.attr == "should_trigger_evaluation"
                        and trigger is None):
                    trigger = node.lineno
        assert note is not None and trigger is not None
        assert note < trigger
