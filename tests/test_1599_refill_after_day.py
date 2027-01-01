"""#1599 — "the promised refill never came" was said in the morning.

Reported from a Solplanet home (discussion #1565) at 08:52 on 1 January:
**Past nights** on the plan card said "drained 10.0 kWh overnight — the
promised refill never came". The battery had charged from the grid that
night, and the day had only just begun.

Two faults, one row:

1. The row is read from the OPEN record once the night ends. A refill is
   the day's answer, so before the day ends "never came" cannot be known.
   Now the open day says what it knows (drained, full by, clipped) and
   "never came" waits for the sealed record.
2. Any forecast counted as a promise, even one too small to fill the
   battery. Now a refill is promised only when the morning's forecast,
   after the house's expected share until sunset, covers the room the pack
   had at dawn.

And the row now follows the pack during the day: it was worked out only at
a phase flip, so "full again by" never showed until the evening.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.battery_night import (
    BatteryNightTracker, Sample,
)
from custom_components.solar_energy_management.coordinator.demand_review import (
    CODE_BATT_CLIPPED, CODE_BATT_NIGHT, CODE_BATT_REFILLED, CODE_BATT_SHORT,
    review_battery_night,
)


def _s(soc, home=0.0, export=0.0):
    return Sample(battery_to_home_w=home, soc=soc, export_w=export)


def _reporter_night(cap=10.0):
    """A night that drains 10 kWh from a grid-charged pack, then dawn.

    The pack ends the night at 40 %: 5.9 kWh of room to 99 % on 10 kWh.
    """
    tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=cap)
    tr.start("2026-12-31", outdoor_temp_c=2.0)
    t = 0.0
    for _ in range(600):                       # 10 h of 60 s ticks
        tr.tick(t, True, _s(soc=40.0, home=1000.0))
        t += 60.0
    tr.tick(t, False, _s(soc=40.0))           # dawn: the day opens
    return tr, t


class TestTheMorningIsNotTheEndOfTheDay:

    def test_the_reporters_morning_says_no_broken_promise(self):
        """08:52, pack not full yet, a forecast that could fill it: the row
        says what the night drained, not that the refill never came."""
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        rec = tr.current_record()
        assert rec["refill_promised"] is True
        row = review_battery_night(rec)
        assert row is not None
        assert row["code"] == CODE_BATT_NIGHT, row
        assert row["drained"] == pytest.approx(10.0, abs=0.1)

    def test_once_the_day_ends_the_broken_promise_is_said(self):
        """Vacuity twin: the same day, sealed without the pack filling,
        does say it."""
        tr, t = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        for _ in range(60):
            t += 60.0
            tr.tick(t, False, _s(soc=70.0))
        tr.tick(t + 60.0, True, _s(soc=70.0))   # next night: seals
        rec = tr.sealed()[-1]
        assert "day_open" not in rec
        assert review_battery_night(rec)["code"] == CODE_BATT_SHORT

    def test_a_pack_full_by_day_says_so_on_the_open_day(self):
        tr, t = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        tr.tick(t + 60.0, False, _s(soc=99.0))
        row = review_battery_night(tr.current_record())
        assert row["code"] == CODE_BATT_REFILLED
        assert row["full_at_ts"] == pytest.approx(t + 60.0)

    def test_a_small_night_on_an_open_day_stays_silent(self):
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        tr.start("2026-12-31", outdoor_temp_c=None)
        tr.tick(0.0, True, _s(soc=95.0, home=100.0))
        tr.tick(60.0, True, _s(soc=95.0, home=100.0))
        tr.tick(120.0, False, _s(soc=95.0))
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        assert review_battery_night(tr.current_record()) is None


class TestNoOpenDayIsEverAMiss:
    """The class guard: whatever an open day's record holds, the review
    never says the refill missed. Only a day that has ended can."""

    @pytest.mark.parametrize("promised", [True, False, None])
    @pytest.mark.parametrize("full_at", [None, 1_767_250_000.0])
    @pytest.mark.parametrize("clipped", [0.0, 2.0])
    @pytest.mark.parametrize("drained", [0.2, 10.0])
    def test_open_day(self, promised, full_at, clipped, drained):
        rec = {"trainable": True, "drain_kwh": drained,
               "clipped_hours": clipped, "refill_full_at": full_at,
               "forecast_kwh": 20.0, "refill_promised": promised,
               "day_open": True}
        row = review_battery_night(rec)
        assert row is None or row["code"] != CODE_BATT_SHORT
        sealed = dict(rec)
        sealed.pop("day_open")
        if promised is True and full_at is None and clipped < 0.5:
            assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT


class TestAPromiseMustBeAbleToFillThePack:

    def _sealed(self, refill_sun_kwh, cap=10.0, **kw):
        tr, t = _reporter_night(cap=cap)
        tr.set_forecast_kwh(kw.get("forecast", 20.0),
                            refill_sun_kwh=refill_sun_kwh)
        tr.tick(t + 60.0, False, _s(soc=60.0))
        tr.tick(t + 120.0, True, _s(soc=60.0))
        return tr.sealed()[-1]

    def test_a_forecast_too_small_to_fill_the_pack_is_no_promise(self):
        """5.9 kWh of room at dawn, 3 kWh of sun left after the house: the
        forecast never said the pack would fill."""
        rec = self._sealed(refill_sun_kwh=3.0)
        assert rec["refill_promised"] is False
        assert review_battery_night(rec)["code"] == CODE_BATT_NIGHT

    def test_sun_that_covers_the_room_is_a_promise(self):
        rec = self._sealed(refill_sun_kwh=6.0)
        assert rec["refill_promised"] is True
        assert review_battery_night(rec)["code"] == CODE_BATT_SHORT

    def test_the_room_is_read_from_the_dawn_level(self):
        """The same 3 kWh does fill a pack that ends the night at 80 %."""
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        tr.start("2026-12-31", outdoor_temp_c=None)
        for i in range(120):
            tr.tick(i * 60.0, True, _s(soc=80.0, home=2000.0))
        tr.tick(120 * 60.0, False, _s(soc=80.0))
        tr.set_forecast_kwh(20.0, refill_sun_kwh=3.0)
        assert tr.current_record()["refill_promised"] is True

    def test_no_sun_figure_makes_no_promise(self):
        rec = self._sealed(refill_sun_kwh=None)
        assert rec["refill_promised"] is None
        assert review_battery_night(rec)["code"] == CODE_BATT_NIGHT

    def test_no_pack_size_makes_no_promise(self):
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=None)
        tr.start("2026-12-31", outdoor_temp_c=None)
        for i in range(120):
            tr.tick(i * 60.0, True, _s(soc=40.0, home=2000.0))
        tr.tick(120 * 60.0, False, _s(soc=40.0))
        tr.set_forecast_kwh(20.0, refill_sun_kwh=50.0)
        assert tr.current_record()["refill_promised"] is None

    def test_the_first_promise_wins(self):
        """A later restatement is another claim than the morning's."""
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=3.0)
        tr.set_forecast_kwh(30.0, refill_sun_kwh=30.0)
        rec = tr.current_record()
        assert rec["forecast_kwh"] == 20.0
        assert rec["refill_promised"] is False

    def test_a_record_from_before_the_fix_makes_no_promise(self):
        """Sealed records saved before #1599 carry a forecast and no
        promise: any forecast was taken as one, so none is trusted."""
        rec = {"trainable": True, "drain_kwh": 4.2, "clipped_hours": 0.0,
               "refill_full_at": None, "forecast_kwh": 30.0}
        assert review_battery_night(rec)["code"] == CODE_BATT_NIGHT


class TestThePromiseSurvivesARestart:

    def test_round_trip(self):
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(tr.to_dict())
        rec = back.current_record()
        assert rec["refill_promised"] is True
        # first call still wins after the restart
        back.set_forecast_kwh(1.0, refill_sun_kwh=0.0)
        assert back.current_record()["refill_promised"] is True

    def test_a_damaged_promise_reads_as_none(self):
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        d = tr.to_dict()
        d["refill_promised"] = "yes"
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(d)
        assert back.current_record()["refill_promised"] is None

    def test_a_store_from_before_the_fix_has_no_promise(self):
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        d = tr.to_dict()
        d.pop("refill_promised")
        back = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        back.from_dict(d)
        assert back.current_record()["refill_promised"] is None


# ---------------------------------------------------------------------------
# The coordinator: what the card gets, cycle by cycle.
# ---------------------------------------------------------------------------

def _coordinator(night, sun_left=20.0, house_w=500.0, config=None,
                 sunrise_h=-1.0, sunset_h=7.0, store=None):
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    from custom_components.solar_energy_management.coordinator.demand_outcome import (
        DemandOutcomeRecorder,
    )
    from custom_components.solar_energy_management.coordinator.install_modules import (
        Module, Presence,
    )

    h = SimpleNamespace()
    for name in ("_record_battery_night", "_outdoor_temp_c",
                 "_refresh_demand_review", "_refill_sun_kwh",
                 "_house_kwh_between"):
        setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
    h.config = {"battery_reserve_soc": 10, "battery_capacity_kwh": 10.0,
                **(config or {})}
    h.setup_presence = {Module.BATTERY: Presence.PRESENT}
    h.time_manager = SimpleNamespace(
        is_night_mode=lambda: night["on"],
        get_night_window=lambda: ("22:00", "06:00"))
    now = dt_util.now()
    h.frame_reads = 0

    def _sunrise():
        h.frame_reads += 1
        return now + timedelta(hours=sunrise_h)
    h._pacing_day_start = _sunrise
    h._pacing_horizon_end = lambda: now + timedelta(hours=sunset_h)
    h._day_home_w_at = lambda _start: (lambda _t: house_w)
    h._forecast_reader = SimpleNamespace(forecast_data=SimpleNamespace(
        available=True, forecast_today_kwh=sun_left + 1.0,
        forecast_remaining_today_kwh=sun_left))
    h._forecast_tracker = SimpleNamespace(apply_dampening=lambda k: k * 0.5)
    h._demand_outcomes = DemandOutcomeRecorder()
    h._storage = MagicMock()
    h._storage.get_battery_night_state.return_value = store or {}
    h._storage.async_save_energy_throttled = AsyncMock()

    def cycle(s, export=0.0):
        power = SimpleNamespace(
            battery_soc=s, battery_soc_unavailable=False, battery_power=None,
            grid_export_power=export, battery_power_unavailable=False,
            home_consumption_power=500.0, battery_charge_power=0.0)
        flows = SimpleNamespace(battery_to_home=1000.0, battery_to_ev=0.0,
                                battery_to_grid=0.0, grid_to_home=0.0)
        asyncio.run(h._record_battery_night(power, flows))
        return (getattr(h, "_demand_review", None) or {}).get("battery")

    return h, cycle


class TestTheCardFollowsTheDay:

    def test_the_morning_row_and_the_noon_refill(self):
        night = {"on": True}
        h, cycle = _coordinator(night)
        cycle(40.0)
        cycle(40.0)
        tr = h._battery_night
        # the cycles run on the real clock, microseconds apart: give the
        # night the reporter's 10 kWh directly
        tr._drain_j = 10.0 * 3.6e6
        night["on"] = False
        row = cycle(40.0)                       # dawn: the morning row
        assert row is not None
        assert row["code"] == CODE_BATT_NIGHT, row
        # the capture used the dampened sun left, less the house until sunset
        assert tr.current_record()["refill_promised"] is True
        row = cycle(60.0)
        assert row["code"] == CODE_BATT_NIGHT
        row = cycle(99.0)                       # full by day: the row follows
        assert row["code"] == CODE_BATT_REFILLED, row

    def test_the_sealed_day_says_never_came(self):
        night = {"on": True}
        h, cycle = _coordinator(night)
        cycle(40.0)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)
        cycle(70.0)
        night["on"] = True
        row = cycle(70.0)                       # next night seals the day
        assert row["code"] == CODE_BATT_SHORT, row

    def test_the_house_takes_its_share_of_the_sun(self):
        """20 kWh left, dampened to 10; the house draws 1.5 kW for 7 h
        (10.5 kWh): nothing is left for 5.9 kWh of room."""
        night = {"on": True}
        h, cycle = _coordinator(night, house_w=1500.0)
        cycle(40.0)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)
        assert h._battery_night.current_record()["refill_promised"] is False
        cycle(70.0)
        night["on"] = True
        assert cycle(70.0)["code"] == CODE_BATT_NIGHT

    def test_the_cars_daily_claim_comes_off_the_sun(self):
        """The same day with a car that wants 8 kWh: 10 − 3.5 − 8 leaves
        nothing for the pack, so the sun was never promised to it."""
        night = {"on": True}
        h, cycle = _coordinator(night, config={
            "ev_chargers": [{"id": "c1", "daily_ev_target": 8.0}]})
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)
        assert h._battery_night.current_record()["refill_promised"] is False

    def test_the_house_before_sunrise_draws_from_the_pack(self):
        """Dawn two hours before sunrise: the house's 1 kWh in those hours
        comes from the pack, so the sun must fill that too. 10 − 4.5 is
        short of 5.9; counted from sunrise (10 − 3.5) it was not."""
        night = {"on": True}
        h, cycle = _coordinator(night, sunrise_h=2.0, sunset_h=9.0)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)
        assert h._battery_night.current_record()["refill_promised"] is False

    def test_the_sun_figure_is_worked_out_once_a_day(self):
        night = {"on": True}
        h, cycle = _coordinator(night)
        cycle(40.0)
        night["on"] = False
        cycle(40.0)
        reads = h.frame_reads
        assert reads == 1
        for _ in range(5):
            cycle(50.0)
        assert h.frame_reads == reads

    def test_clipping_numbers_follow_by_day(self, monkeypatch):
        """Full and exporting for 2.5 h: the row's hours follow, not only
        its code (which turns "clipped" at 0.5 h)."""
        import time as _time
        clock = {"t": 1_767_200_000.0}
        monkeypatch.setattr(_time, "time", lambda: clock["t"])
        night = {"on": True}
        h, cycle = _coordinator(night)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        clock["t"] += 60.0
        cycle(40.0)
        rows = []
        for _ in range(150):
            clock["t"] += 60.0
            rows.append(cycle(99.5, export=2000.0))
        assert rows[0]["code"] == CODE_BATT_REFILLED
        assert rows[-1]["code"] == CODE_BATT_CLIPPED
        assert rows[-1]["clipped_h"] == pytest.approx(2.5, abs=0.05)

    def test_a_restart_by_day_shows_the_row_at_once(self):
        """The boot's review runs before the tracker is restored: the first
        cycle after it must bring the battery row back."""
        tr, _ = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        night = {"on": False}
        h, cycle = _coordinator(night, store=tr.to_dict())
        h._refresh_demand_review()              # the boot's refresh
        assert "battery" not in (h._demand_review or {})
        row = cycle(45.0)
        assert row is not None and row["code"] == CODE_BATT_NIGHT, row

    def test_a_restart_by_night_shows_the_sealed_row_at_once(self):
        tr, t = _reporter_night()
        tr.set_forecast_kwh(20.0, refill_sun_kwh=12.0)
        tr.tick(t + 60.0, False, _s(soc=60.0))
        tr.tick(t + 120.0, True, _s(soc=60.0))  # sealed
        tr.start("2027-01-01", outdoor_temp_c=None)
        night = {"on": True}
        h, cycle = _coordinator(night, store=tr.to_dict())
        h._refresh_demand_review()
        row = cycle(55.0)
        assert row is not None and row["code"] == CODE_BATT_SHORT, row

    def test_refill_sun_after_sunset_is_what_is_left(self):
        """A capture after sunset (a forecast that came late) has no house
        share left to take, no sun either, and never tomorrow's."""
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        now = dt_util.now()
        h = SimpleNamespace(
            _pacing_day_start=lambda: now - timedelta(hours=10),
            _pacing_horizon_end=lambda: now - timedelta(hours=1),
            _day_home_w_at=lambda _s: (lambda _t: 500.0),
            _forecast_tracker=SimpleNamespace(apply_dampening=lambda k: k),
        )
        h._house_kwh_between = SEMCoordinator._house_kwh_between.__get__(h)
        fc = SimpleNamespace(forecast_remaining_today_kwh=0.0,
                             forecast_tomorrow_kwh=30.0)
        assert SEMCoordinator._refill_sun_kwh(h, fc) == pytest.approx(0.0)

    def test_no_sun_frame_gives_no_figure(self):
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        h = SimpleNamespace(_pacing_day_start=lambda: None,
                            _pacing_horizon_end=lambda: None,
                            _forecast_tracker=SimpleNamespace(
                                apply_dampening=lambda k: k))
        fc = SimpleNamespace(forecast_remaining_today_kwh=10.0)
        assert SEMCoordinator._refill_sun_kwh(h, fc) is None
