"""#1575 round 2 — three night charges again on 2.4.x, the pack full before a
sunny day.

@bjasiewicz (Solplanet, 15 kWh, trigger 22:00, Max target 95 %, Min deficit
2 kWh), night of 31.12: 55 % → 82 % at 22:00, 77 % → 99 % at 23:47, and
93 % → 100 % at 01:32, with 17.5 kWh of sun forecast for the next day.

With these settings no plan can start a charge at 93 %: 95 % − 93 % of
14.25 kWh is 0.3 kWh, under Min deficit, unless the charge job is open (or the
price is below 0; that charge is off in their settings, on a fixed two-rate
tariff). Only a restart (or a reload) in the night opens the job: the
scheduler kept the night's first level, its charge job and its verdict in
memory only. The log was not seen, so the restart is inferred.

- The first plan after a restart took the level the first charge had reached
  as the night's start and counted the whole need again (77 % → 95 %, then
  past it while the stop landed), so a charge that had stopped at its target
  (about 83 %) ran a second time and filled the room the sun needed.
- The plan's stash is written only when the plan is stamped, so the verdict
  it brings back can be one whose charge had ended since. Restored, it
  opened the job, and the job is not held to Min deficit (93 % → 100 %).

Now ``night_state`` is saved whenever it changes, and ``restore_night_state``
puts it back at boot, after the stash, when it was saved in the window in
force (class 222).
"""
from __future__ import annotations

import ast
import inspect
import json
import textwrap
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator import (
    battery_cycle,
)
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
from custom_components.solar_energy_management.coordinator.storage import (
    SEMStorage,
)

from .test_battery_scheduler_rolling_horizon import (
    COORD_DT_PATH,
    _build_rate_coordinator,
)

SCHED_DT = ("custom_components.solar_energy_management.coordinator."
            "battery_charge_scheduler.dt_util")

USABLE = 15.0 * 0.95        # the reporter's 15 kWh pack
SMALL_NEED = 4.0            # 55 % + 4 kWh = 83 %: room left for the sun
BIG_NEED = 13.6             # a dark day: the night charge goes to 95 %


def _at(hour, minute=0, day_offset=0):
    return (dt_util.now() + timedelta(days=day_offset)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


def _scheduler():
    return BatteryChargeScheduler(MagicMock(), SchedulerConfig(
        enabled=True, battery_capacity_kwh=15.0,
        battery_usable_capacity_kwh=USABLE, usable_capacity_explicit=True,
        battery_max_charge_power_w=8000.0, roundtrip_efficiency=0.92,
        min_deficit_kwh=2.0, max_target_soc=95.0,
        trigger_hour=22, planning_window_hours=9, replan_interval_min=30))


def _night(s, now, soc, need):
    with patch(SCHED_DT) as mock_dt:
        mock_dt.now.return_value = now
        return s.evaluate(
            current_soc=soc, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=need, off_peak_rate=0.10,
            peak_rate=0.40, forecast_available=False)


def _seen(s, soc, now, reads=3):
    for _ in range(reads):
        s.note_level(soc, now)


def _stored(state):
    """What the store hands back: a JSON round trip."""
    return json.loads(json.dumps(state))


def _first_charge_done():
    """22:00 at 55 %: the plan leaves room for the sun (about 83 %). The
    pack reaches it at 22:40. Returns the scheduler and the stash's
    verdict, stamped while the charge ran."""
    s = _scheduler()
    first = _night(s, _at(22), 55.0, SMALL_NEED)
    assert first.state == SchedulerState.SCHEDULED
    assert first.target_soc == pytest.approx(83.07, abs=0.01)
    stash = serialize_battery_verdict(first)
    _seen(s, 82.5, _at(22, 40))
    assert _night(s, _at(22, 41), 82.5, SMALL_NEED).state \
        == SchedulerState.NOT_NEEDED
    return s, stash


def _restarted(stash, saved, now):
    """A new scheduler at boot: the stash first, then the saved state."""
    s = _scheduler()
    restore_battery_verdict(s, stash)
    applied = s.restore_night_state(saved, now) if saved is not None else None
    return s, applied


# ── 1. the reporter's night ────────────────────────────────────────────────
class TestTheReportersNight:

    def test_a_restart_does_not_count_the_night_again(self):
        """23:35, after the first charge stopped at its target: the plan
        stays counted from 55 %, and 77.5 % → 83 % is no new charge."""
        s1, stash = _first_charge_done()
        saved = _stored(s1.night_state(_at(23, 30)))
        s2, applied = _restarted(stash, saved, _at(23, 35))
        assert applied is True
        d = _night(s2, _at(23, 40), 77.5, SMALL_NEED)
        assert d.state == SchedulerState.NOT_NEEDED
        assert d.target_soc == pytest.approx(83.07, abs=0.01)
        assert "below threshold 2.0 kWh" in d.reason

    def test_an_old_store_counts_from_the_restart_as_before(self):
        """No saved state (a store from before this fix): the first plan
        takes the live level as the night's start. This is the charge the
        reporter saw, 77 % → 95 %."""
        _s1, stash = _first_charge_done()
        s2, _ = _restarted(stash, None, _at(23, 35))
        d = _night(s2, _at(23, 40), 77.5, SMALL_NEED)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)

    def _full_at_00_21(self):
        s = _scheduler()
        first = _night(s, _at(22), 55.0, BIG_NEED)
        assert first.target_soc == pytest.approx(95.0)
        stash = serialize_battery_verdict(first)
        _seen(s, 95.0, _at(0, 21, 1))
        assert _night(s, _at(0, 22, 1), 99.0, BIG_NEED).state \
            == SchedulerState.NOT_NEEDED
        return s, stash

    def test_a_charge_that_ended_is_not_opened_again(self):
        """01:25: the stash still holds the verdict of its last stamp. The
        saved state says the charge ended: no 93 % → 95 % top-up."""
        s1, stash = self._full_at_00_21()
        saved = _stored(s1.night_state(_at(1, 20, 1)))
        s2, applied = _restarted(stash, saved, _at(1, 25, 1))
        assert applied is True
        assert s2._job_window is None
        assert not s2.decision.should_charge
        d = _night(s2, _at(1, 30, 1), 93.0, BIG_NEED)
        assert d.state == SchedulerState.NOT_NEEDED
        assert "below threshold" in d.reason

    def test_the_stash_alone_opened_it(self):
        """The same restart with an old store: the stash's verdict opens the
        job, and the job is not held to Min deficit (the 01:32 charge)."""
        _s1, stash = self._full_at_00_21()
        s2, _ = _restarted(stash, None, _at(1, 25, 1))
        assert _night(s2, _at(1, 30, 1), 93.0, BIG_NEED).state \
            == SchedulerState.SCHEDULED

    def test_a_running_charge_goes_on_to_its_target(self):
        """A restart while the charge runs: it goes on, the last 0.2 kWh
        too, and the target stays the night's."""
        s1 = _scheduler()
        _night(s1, _at(22), 55.0, BIG_NEED)
        _night(s1, _at(23), 75.0, BIG_NEED)
        saved = _stored(s1.night_state(_at(23, 5)))
        # no stash: the job and the verdict come from the saved state alone
        s2, applied = _restarted(None, saved, _at(23, 10))
        assert applied is True
        assert s2._job_window == s2._window_start(_at(23, 10))
        assert s2._job_target == pytest.approx(95.0)
        assert s2.decision.state == SchedulerState.SCHEDULED
        assert s2.decision.target_soc == pytest.approx(95.0)
        d = _night(s2, _at(23, 15), 76.0, BIG_NEED)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(95.0)
        d = _night(s2, _at(23, 50), 93.5, BIG_NEED)
        assert d.state == SchedulerState.SCHEDULED

    def test_the_level_the_night_is_counted_from_comes_back(self):
        s1, stash = _first_charge_done()
        saved = _stored(s1.night_state(_at(23, 30)))
        s2, _ = _restarted(stash, saved, _at(23, 35))
        assert s2._window_anchor_soc == pytest.approx(55.0)
        assert s2._window_anchor_at == s2._window_start(_at(23, 35))


# ── 2. which saved state counts ────────────────────────────────────────────
class TestWhichStateCounts:

    def test_last_nights_state_is_not_used(self):
        s1 = _scheduler()
        _night(s1, _at(22, 0, -1), 55.0, SMALL_NEED)
        saved = _stored(s1.night_state(_at(23, 30, -1)))
        s2 = _scheduler()
        assert s2.restore_night_state(saved, _at(23, 35)) is False
        assert s2._window_anchor_soc is None

    def test_a_state_from_before_the_night_is_not_used(self):
        """Saved at 21:59, restored at 22:05: a new night, its first level
        is read at its first plan."""
        s1 = _scheduler()
        _night(s1, _at(22, 0, -1), 40.0, SMALL_NEED)
        saved = _stored(s1.night_state(_at(21, 59)))
        s2 = _scheduler()
        assert s2.restore_night_state(saved, _at(22, 5)) is False
        d = _night(s2, _at(22, 6), 60.0, SMALL_NEED)
        assert s2._window_anchor_soc == pytest.approx(60.0)
        assert d.target_soc == pytest.approx(60.0 + SMALL_NEED / USABLE * 100)

    def test_a_state_from_another_window_leaves_the_stash_as_before(self):
        s1, stash = _first_charge_done()
        saved = _stored(s1.night_state(_at(23, 30, -1)))
        s2, applied = _restarted(stash, saved, _at(23, 35))
        assert applied is False
        assert s2.decision.state == SchedulerState.SCHEDULED
        assert s2._job_window is not None

    def test_a_saved_offset_still_names_tonight(self):
        """Times saved with another offset (a clock change since) are read
        as the moments they are."""
        s1, stash = _first_charge_done()
        saved = _stored(s1.night_state(_at(23, 30)))
        other = timezone(timedelta(hours=5))
        for k in ("key", "anchor_at"):
            saved[k] = datetime.fromisoformat(saved[k]).astimezone(
                other).isoformat()
        s2, applied = _restarted(stash, saved, _at(23, 35))
        assert applied is True
        assert _night(s2, _at(23, 40), 77.5, SMALL_NEED).state \
            == SchedulerState.NOT_NEEDED

    def test_the_day_charge_comes_back_too(self):
        """A day charge open at a restart goes on to its target."""
        s1 = _scheduler()
        with patch(SCHED_DT) as mock_dt:
            mock_dt.now.return_value = _at(13, 30)
            d = s1.evaluate(
                current_soc=0.0, forecast_tomorrow_kwh=0.0,
                expected_consumption_kwh=0.0, off_peak_rate=0.10,
                peak_rate=0.50, forecast_available=True, floor_soc=0.0,
                bridge_slots=[(0.50, 6.0)], day_deadline=_at(15))
        assert d.state == SchedulerState.SCHEDULED
        saved = _stored(s1.night_state(_at(13, 40)))
        s2 = _scheduler()
        assert s2.restore_night_state(saved, _at(13, 45)) is True
        assert s2._job_day is True
        assert s2.decision.day_deadline is not None
        with patch(SCHED_DT) as mock_dt:
            mock_dt.now.return_value = _at(13, 50)
            d = s2.evaluate(
                current_soc=38.0, forecast_tomorrow_kwh=0.0,
                expected_consumption_kwh=0.0, off_peak_rate=0.10,
                peak_rate=0.50, forecast_available=True, floor_soc=0.0,
                bridge_slots=[(0.50, 6.0)], day_deadline=_at(15))
        # 0.6 kWh left, under Min deficit: the open charge goes on
        assert d.state == SchedulerState.SCHEDULED

    @pytest.mark.parametrize("bad", [
        None, [], "x", 3, {}, {"key": "not a time"}, {"key": None},
        {"key": "2026-12-31T22:00:00"},        # no offset: no moment
    ])
    def test_a_broken_record_restores_nothing(self, bad):
        s = _scheduler()
        assert s.restore_night_state(bad, _at(23, 35)) is False
        assert s._window_anchor_soc is None
        assert s.decision.state == SchedulerState.IDLE

    @pytest.mark.parametrize("field, value", [
        ("anchor_soc", 150.0), ("anchor_soc", -1.0), ("anchor_soc", "55"),
        ("anchor_soc", None), ("anchor_soc", True), ("anchor_at", "junk"),
        ("anchor_at", None),
    ])
    def test_a_broken_anchor_is_read_again(self, field, value):
        s1, stash = _first_charge_done()
        saved = _stored(s1.night_state(_at(23, 30)))
        saved[field] = value
        s2, applied = _restarted(stash, saved, _at(23, 35))
        assert applied is True
        assert s2._window_anchor_soc is None

    @pytest.mark.parametrize("field, value", [
        ("job_target", 0.0), ("job_target", 250.0), ("job_target", "x"),
        ("job_window", "junk"), ("job_day", True),
    ])
    def test_a_broken_job_is_no_job(self, field, value):
        s1 = _scheduler()
        _night(s1, _at(22), 55.0, BIG_NEED)
        saved = _stored(s1.night_state(_at(23)))
        saved[field] = value
        s2 = _scheduler()
        assert s2.restore_night_state(saved, _at(23, 5)) is True
        assert s2._job_window is None

    @pytest.mark.parametrize("target", ["x", 250.0, -5.0, None, True])
    def test_a_broken_verdict_restores_no_charge(self, target):
        s1 = _scheduler()
        _night(s1, _at(22), 55.0, BIG_NEED)
        saved = _stored(s1.night_state(_at(23)))
        saved["verdict"]["target_soc"] = target
        s2 = _scheduler()
        assert s2.restore_night_state(saved, _at(23, 5)) is True
        assert not s2.decision.should_charge

    def test_the_stash_refuses_a_target_past_full_too(self):
        s1 = _scheduler()
        payload = serialize_battery_verdict(_night(s1, _at(22), 55.0, BIG_NEED))
        payload["target_soc"] = 250.0
        s2 = _scheduler()
        restore_battery_verdict(s2, payload)
        assert not s2.decision.should_charge
        assert s2._job_window is None

    def test_the_record_is_plain_json(self):
        s1, _ = _first_charge_done()
        state = s1.night_state(_at(23, 30))
        assert _stored(state) == state


# ── 3. the coordinator saves it and puts it back ───────────────────────────
class _Store:
    def __init__(self, state=None):
        self.state = state or {}
        self.sets = 0
        self.saves = 0

    def get_battery_scheduler_state(self):
        return self.state

    def set_battery_scheduler_state(self, state):
        self.sets += 1
        self.state = dict(state)

    async def async_save_energy_now(self):
        self.saves += 1
        return True


def _coordinator(scheduler, store):
    with patch.object(SEMCoordinator, "__init__", return_value=None):
        coord = SEMCoordinator.__new__(SEMCoordinator)
    coord._battery_charge_scheduler = scheduler
    coord._storage = store
    coord.hass = MagicMock()
    coord.hass.async_create_task = MagicMock(
        side_effect=lambda c: c.close())
    return coord


class TestTheCoordinatorKeepsIt:

    def _persist(self, coord, now):
        with patch(COORD_DT_PATH) as mock_dt:
            mock_dt.now.return_value = now
            coord._persist_scheduler_night()

    def test_a_new_fact_is_written_at_once(self):
        s = _scheduler()
        store = _Store()
        coord = _coordinator(s, store)
        _night(s, _at(22), 55.0, SMALL_NEED)
        self._persist(coord, _at(22))
        assert store.sets == 1
        assert coord.hass.async_create_task.call_count == 1
        assert store.state["anchor_soc"] == pytest.approx(55.0)
        assert store.state["verdict"]["state"] == "scheduled"

    def test_nothing_new_writes_nothing(self):
        s = _scheduler()
        store = _Store()
        coord = _coordinator(s, store)
        _night(s, _at(22), 55.0, SMALL_NEED)
        self._persist(coord, _at(22))
        self._persist(coord, _at(22, 1))
        assert store.sets == 1
        assert coord.hass.async_create_task.call_count == 1

    def test_a_re_plan_with_the_same_answer_rides_the_cycle_write(self):
        """Only the verdict's time moved: kept in the store, written with
        the cycle's five-minute write, not at once."""
        s = _scheduler()
        store = _Store()
        coord = _coordinator(s, store)
        _night(s, _at(22), 55.0, SMALL_NEED)
        self._persist(coord, _at(22))
        _night(s, _at(22, 30), 70.0, SMALL_NEED)
        self._persist(coord, _at(22, 30))
        assert store.sets == 2
        assert coord.hass.async_create_task.call_count == 1

    def test_the_end_of_the_charge_is_written_at_once(self):
        s = _scheduler()
        store = _Store()
        coord = _coordinator(s, store)
        _night(s, _at(22), 55.0, SMALL_NEED)
        self._persist(coord, _at(22))
        _seen(s, 82.5, _at(22, 40))
        self._persist(coord, _at(22, 40))
        assert store.state["job_window"] is None
        assert coord.hass.async_create_task.call_count == 2

    def test_the_restore_puts_it_back_and_writes_nothing(self):
        s1, stash = _first_charge_done()
        store = _Store(_stored(s1.night_state(_at(23, 30))))
        s2 = _scheduler()
        restore_battery_verdict(s2, stash)
        coord = _coordinator(s2, store)
        with patch(COORD_DT_PATH) as mock_dt:
            mock_dt.now.return_value = _at(23, 35)
            coord._restore_scheduler_night(store.get_battery_scheduler_state())
        assert s2._window_anchor_soc == pytest.approx(55.0)
        assert s2._job_window is None
        self._persist(coord, _at(23, 35))
        assert store.sets == 0
        assert coord.hass.async_create_task.call_count == 0

    def test_a_stand_in_scheduler_is_left_alone(self):
        store = _Store({"key": "x"})
        coord = _coordinator(MagicMock(), store)
        coord._restore_scheduler_night(store.state)
        coord._persist_scheduler_night()
        assert store.sets == 0

    def test_no_store_yet_is_no_write(self):
        coord = _coordinator(_scheduler(), None)
        coord._persist_scheduler_night()       # no raise

    @pytest.mark.asyncio
    async def test_the_real_cycle_over_a_restart(self):
        """The coordinator's own evaluation: the plan at 22:00, the charge
        done at 22:40, a restart at 23:35, the next plan at 23:40."""
        provider = MagicMock()
        provider.price_series_fingerprint = MagicMock(return_value=1)
        provider.get_charge_window_rate = MagicMock(return_value=0.10)
        provider.get_next_daytime_rate = MagicMock(return_value=0.40)
        provider.get_current_import_rate = MagicMock(return_value=0.10)
        provider.get_price_at = MagicMock(return_value=0.10)
        # 8 kWh forecast → 5.44 kWh counted; 9.44 kWh use → 4 kWh short
        use = SMALL_NEED + 8.0 * 0.8 * (0.7 + 0.15)

        def _coord(store):
            coord, _ = _build_rate_coordinator(provider, _at(22))
            coord._predictor.predict_consumption_for_day_kwh = MagicMock(
                return_value=use)
            coord._shadow_energy_plan = MagicMock()
            coord._battery_charge_scheduler = _scheduler()
            coord._storage = store
            coord.hass = MagicMock()
            coord.hass.async_create_task = MagicMock(
                side_effect=lambda c: c.close())
            return coord

        async def _cycle(coord, now, soc):
            with patch(COORD_DT_PATH) as mock_dt, patch(SCHED_DT) as sched_dt:
                mock_dt.now.return_value = now
                sched_dt.now.return_value = now
                sched_dt.as_local = dt_util.as_local
                await coord._maybe_run_scheduler_evaluation(
                    MagicMock(battery_soc=soc, ev_connected=False))
                coord._persist_scheduler_night()

        store = _Store()
        a = _coord(store)
        await _cycle(a, _at(22), 55.0)
        sa = a._battery_charge_scheduler
        assert sa.decision.state == SchedulerState.SCHEDULED
        assert sa.decision.target_soc == pytest.approx(83.07, abs=0.01)
        stash = serialize_battery_verdict(sa.decision)
        for i in range(3):
            await _cycle(a, _at(22, 40) + timedelta(seconds=10 * i), 82.5)
        assert sa.decision.state == SchedulerState.NOT_NEEDED

        b = _coord(_Store(_stored(store.state)))
        sb = b._battery_charge_scheduler
        restore_battery_verdict(sb, stash)
        with patch(COORD_DT_PATH) as mock_dt:
            mock_dt.now.return_value = _at(23, 35)
            b._restore_scheduler_night(b._storage.get_battery_scheduler_state())
        await _cycle(b, _at(23, 40), 77.5)
        assert sb.decision.state == SchedulerState.NOT_NEEDED
        assert sb.decision.target_soc == pytest.approx(83.07, abs=0.01)


# ── 4. the store and the wiring ────────────────────────────────────────────
class TestTheWiring:

    def test_the_store_keeps_it(self):
        store = SEMStorage.__new__(SEMStorage)
        store._energy_data = {}
        assert store.get_battery_scheduler_state() == {}
        store.set_battery_scheduler_state({"key": "k", "anchor_soc": 55.0})
        assert store.get_battery_scheduler_state() == {
            "key": "k", "anchor_soc": 55.0}

    @staticmethod
    def _calls(fn):
        src = textwrap.dedent(inspect.getsource(fn))
        out = {}
        for node in ast.walk(ast.parse(src)):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)):
                out.setdefault(node.func.attr, node.lineno)
        return out

    def test_the_boot_puts_it_back_after_the_stash(self):
        calls = self._calls(SEMCoordinator._async_update_data)
        assert "_restore_scheduler_night" in calls
        assert calls["_restore_energy_plan"] < calls["_restore_scheduler_night"]
        # and hands it the scheduler's own record, not another one
        src = textwrap.dedent(inspect.getsource(SEMCoordinator._async_update_data))
        args = [ast.unparse(n.args[0]) for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "_restore_scheduler_night"]
        assert args == ["self._storage.get_battery_scheduler_state()"]

    def test_the_cycle_saves_it_after_the_plan(self):
        calls = self._calls(battery_cycle.BatteryCycleMixin._run_battery_pipeline)
        assert "_persist_scheduler_night" in calls
        assert (calls["_maybe_run_scheduler_evaluation"]
                < calls["_persist_scheduler_night"])
