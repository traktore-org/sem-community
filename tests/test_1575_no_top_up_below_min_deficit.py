"""#1575 — the battery topped up at night below the Min deficit.

@bjasiewicz (Solplanet, Min deficit 2 kWh): the 22:00 charge filled the
pack from 42 % to 95 %. The house then used the battery, and at 01:00 and
04:11 SEM charged it again, about 0.3 kWh each time; the inverter switched
mode twice for a few minutes each time.

Cause: each re-plan compared Min deficit with the night's whole need
(13.6 kWh, counted from the window's first level), never with the charge it
would start (the target less the live level). Now a charge that would start
puts in at least Min deficit, or it does not start; a charge SEM runs goes
on to its target (``charge_running``, read from what SEM's own command
did, not from the plan).

Sibling (same function): the day window counts its need from the live
level, so the need shrank as the charge ran and the old threshold stopped
every day charge short of its target by up to Min deficit.
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
    _battery_grid_charge_running,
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


def _night(s, now, soc, running=False, need=NEED):
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = now
        return s.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=need, off_peak_rate=0.10,
            peak_rate=0.40, forecast_available=False,
            charge_running=running)


# ── 1. the reporter's night ────────────────────────────────────────────────
class TestTheReportersNight:

    def test_the_charge_runs_to_its_target(self):
        s = _scheduler()
        first = _night(s, _at(22), 42.0)
        assert first.state == SchedulerState.SCHEDULED
        assert first.target_soc == pytest.approx(95.0)
        # the charge runs; 1 kWh is left, under the 2 kWh threshold
        d = _night(s, _at(0, 30, 1), 91.0, running=True)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)

    @pytest.mark.parametrize("now, soc", [
        (_at(1, 0, 1), 93.8),     # 01:00, 0.3 kWh
        (_at(4, 11, 1), 93.5),    # 04:11, 0.4 kWh
    ])
    def test_no_top_up_after_the_charge_ended(self, now, soc):
        s = _scheduler()
        assert _night(s, _at(22), 42.0).state == SchedulerState.SCHEDULED
        d = _night(s, now, soc)
        assert d.state == SchedulerState.NOT_NEEDED
        assert not d.should_charge
        # the target stays what the night planned
        assert d.target_soc == pytest.approx(95.0)
        assert "below threshold 2.0 kWh" in d.reason

    def test_a_top_up_of_min_deficit_or_more_starts(self):
        """The house took 2.25 kWh by 04:00: at least Min deficit is short,
        so SEM charges, as the setting says."""
        s = _scheduler()
        _night(s, _at(22), 42.0)
        d = _night(s, _at(4, 0, 1), 86.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)

    def test_a_smaller_min_deficit_allows_the_top_up(self):
        s = _scheduler(min_deficit=0.25)
        _night(s, _at(22), 42.0)
        assert _night(s, _at(1, 0, 1), 93.8).state == SchedulerState.SCHEDULED


# ── 2. the first plan of the night ─────────────────────────────────────────
class TestTheFirstPlan:

    def test_little_room_to_the_target_is_no_charge(self):
        """90 % with a 95 % cap: the charge is 1.25 kWh, under 2 kWh,
        though the night's need is 5 kWh."""
        s = _scheduler()
        d = _night(s, _at(21, 5), 90.0, need=5.0)
        assert d.state == SchedulerState.NOT_NEEDED
        assert "Charge 1.2 kWh (90% → 95%)" in d.reason

    def test_enough_room_charges_as_before(self):
        s = _scheduler()
        d = _night(s, _at(21, 5), 50.0, need=5.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(70.0)

    def test_a_small_need_is_still_no_charge(self):
        """The night's whole need under the threshold: no charge, as
        before — however low the pack is."""
        s = _scheduler()
        d = _night(s, _at(21, 5), 10.0, need=1.5)
        assert d.state == SchedulerState.NOT_NEEDED
        assert "Deficit 1.5 kWh below threshold" in d.reason


# ── 3. the day window: a running charge is not cut short ──────────────────
def _day(s, soc, running):
    """A day plan: 6 kWh of dear evening hours, charged before 15:00."""
    return s.evaluate(
        current_soc=soc, forecast_tomorrow_kwh=0.0,
        expected_consumption_kwh=0.0, off_peak_rate=0.10, peak_rate=0.50,
        forecast_available=True, floor_soc=0.0,
        bridge_slots=[(0.50, 6.0)], day_deadline=_at(15),
        charge_running=running)


class TestTheDayCharge:

    def test_the_target_holds_as_the_need_shrinks(self):
        s = _scheduler()
        assert _day(s, 0.0, False).target_soc == pytest.approx(24.0)
        # 1.5 kWh left, under the 2 kWh threshold: the charge goes on
        d = _day(s, 18.0, True)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(24.0)

    def test_no_new_day_charge_under_the_threshold(self):
        d = _day(_scheduler(), 18.0, False)
        assert d.state == SchedulerState.NOT_NEEDED

    def test_a_running_charge_ends_at_its_target(self):
        d = _day(_scheduler(), 24.0, True)
        assert d.state == SchedulerState.NOT_NEEDED


# ── 4. what "a charge runs" reads ──────────────────────────────────────────
def _coord(adapters, observer=False):
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        c = SEMCoordinator.__new__(SEMCoordinator)
    c._battery_adapters = adapters
    c._observer_mode = observer
    return c


def _ad(charge=None, hold=None, **kw):
    return SimpleNamespace(_sem_forced_charge=charge, _charge_is_hold=hold,
                           **kw)


class TestChargeRunning:

    @pytest.mark.parametrize("adapters, running", [
        ({"b1": _ad(True, False)}, True),          # the night block
        ({"b1": _ad(True, None)}, True),           # kind not known yet
        ({"b1": _ad(True, True)}, False),          # the keep-full hold
        ({"b1": _ad(False)}, False),               # stopped
        ({"b1": _ad(None)}, False),                # never started
        ({"b1": _ad(None, _forcible_charging=True)}, True),   # Huawei
        ({"b1": _ad(False), "b2": _ad(True, False)}, True),   # second pack
        ({}, False),
    ])
    def test_the_flag(self, adapters, running):
        assert _battery_grid_charge_running(_coord(adapters)) is running

    def test_observer_runs_none(self):
        c = _coord({"b1": _ad(True, False)}, observer=True)
        assert _battery_grid_charge_running(c) is False

    def test_a_stand_in_without_batteries_runs_none(self):
        assert _battery_grid_charge_running(SimpleNamespace()) is False

    def test_a_removed_battery_is_not_read(self):
        c = _coord({"b1": _ad(True, False), "b2": _ad(False)})
        c._live_battery_ids = {"b2"}
        assert _battery_grid_charge_running(c) is False


# ── 5. the coordinator hands it over ───────────────────────────────────────
class TestTheCoordinatorPassesIt:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("charge, expected", [(True, True), (False, False)])
    async def test_the_night_evaluation(self, charge, expected):
        now = _at(1, 0)
        provider = MagicMock()
        provider.get_charge_window_rate = MagicMock(return_value=0.10)
        provider.get_next_daytime_rate = MagicMock(return_value=0.40)
        provider.get_price_at = MagicMock(return_value=0.10)
        provider.price_series_fingerprint = MagicMock(return_value=1)
        coord, scheduler = _build_rate_coordinator(provider, now)
        coord._battery_adapters = {"b1": _ad(charge, False)}
        coord._shadow_energy_plan = MagicMock()
        with patch(COORD_DT_PATH) as mock_dt:
            mock_dt.now.return_value = now
            await coord._maybe_run_scheduler_evaluation(
                MagicMock(battery_soc=93.8))
        assert scheduler.evaluate.call_args.kwargs["charge_running"] is expected

    def test_every_evaluate_call_passes_it(self):
        """Both windows, the night and the day, call ``evaluate`` with the
        live flag: a call without it reads "no charge runs" and stops a
        running charge under the threshold."""
        calls = []
        for fn in (SEMCoordinator._maybe_run_scheduler_evaluation,
                   SEMCoordinator._evaluate_day_window):
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "evaluate"):
                    calls.append(node)
                    kws = {k.arg: k.value for k in node.keywords}
                    assert "charge_running" in kws, fn.__name__
                    v = kws["charge_running"]
                    assert (isinstance(v, ast.Call)
                            and isinstance(v.func, ast.Name)
                            and v.func.id == "_battery_grid_charge_running"
                            and isinstance(v.args[0], ast.Name)
                            and v.args[0].id == "self")
        assert len(calls) == 2
