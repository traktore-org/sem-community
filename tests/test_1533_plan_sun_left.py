"""(#1533) The day plan holds the sun that is left, not a part of it.

The forecast says how much sun is LEFT today. The day builder takes the
day's TOTAL and gives the window from now on its share of the curve. The
plan passed the rest as the total, so the rest was cut down a second time:
a plan made at 12:00 held about half the sun that was left (measured on
recorded days: 5.7 of 10.6 kWh on 14.11.2026).

One conversion now, ``day_total_for_rest``, used by the plan and by the
cheap-window charge (which already did the same sum in its own lines).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator import day_ledger
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    forecast_sun_w,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.day_ledger import (
    day_total_for_rest, expected_solar_kwh_between,
)

from .test_638_shadow_mode import (  # noqa: F401 — fixtures come along
    _DayCapableTime, _fake_load, _fake_self, _power, _scheduler, freeze_targets,
)

TZ = timezone.utc
SUNRISE = datetime(2026, 7, 29, 6, 0, tzinfo=TZ)
SUNSET = datetime(2026, 7, 29, 20, 10, tzinfo=TZ)


def _at(hour, minute=0):
    return SUNRISE.replace(hour=hour, minute=minute)


def _rest_in_window(left, now):
    """The sun the builder gives the window from ``now`` to sunset."""
    total = day_total_for_rest(left, now, sunrise=SUNRISE, sunset=SUNSET)
    return expected_solar_kwh_between(now, SUNSET, day_kwh=total,
                                      sunrise=SUNRISE, sunset=SUNSET)


class TestTheConversion:

    @pytest.mark.parametrize("hour", [6, 8, 10, 12, 14, 17, 19])
    def test_the_window_holds_what_is_left(self, hour):
        assert _rest_in_window(20.0, _at(hour)) == pytest.approx(20.0, abs=1e-6)

    def test_the_old_way_cut_it_down_twice(self):
        """What the plan did: the rest passed as the total."""
        old = expected_solar_kwh_between(_at(12), SUNSET, day_kwh=10.6,
                                         sunrise=SUNRISE, sunset=SUNSET)
        assert old < 0.65 * 10.6

    def test_before_sunrise_the_rest_is_the_day(self):
        assert day_total_for_rest(20.0, _at(3), sunrise=SUNRISE,
                                  sunset=SUNSET) == pytest.approx(20.0)

    def test_after_sunset_there_is_nothing_to_scale(self):
        assert day_total_for_rest(2.0, _at(21), sunrise=SUNRISE, sunset=SUNSET) == 0.0
        assert day_total_for_rest(2.0, SUNSET, sunrise=SUNRISE, sunset=SUNSET) == 0.0

    def test_the_last_minutes_do_not_blow_up(self):
        """A forecast that still names 0.3 kWh a minute before sunset."""
        now = SUNSET - timedelta(minutes=1)
        total = day_total_for_rest(0.3, now, sunrise=SUNRISE, sunset=SUNSET)
        assert total == 0.0, "past 99.9 % of the curve the rest is not scaled"

    @pytest.mark.parametrize("left", [0, 0.0, -3.0, None, "x", float("nan")])
    def test_nothing_left_or_no_number_is_zero(self, left):
        assert day_total_for_rest(left, _at(12), sunrise=SUNRISE, sunset=SUNSET) == 0.0

    def test_no_daylight_is_zero(self):
        assert day_total_for_rest(5.0, _at(12), sunrise=SUNSET, sunset=SUNRISE) == 0.0


class TestTheCheapWindowChargeIsUnchanged:
    """``forecast_sun_w`` did this sum in its own lines; it now calls the
    one conversion. Its hours still add up to what is left."""

    @pytest.mark.parametrize("hour", [7, 12, 15])
    def test_todays_hours_add_up_to_the_rest(self, hour):
        now = _at(hour)
        watts = forecast_sun_w(now, 24 - hour, now=now, sunrise=SUNRISE,
                               sunset=SUNSET, left_today_kwh=12.0, tomorrow_kwh=0.0)
        assert sum(watts) / 1000.0 == pytest.approx(12.0, abs=1e-6)

    def test_tomorrow_keeps_its_own_total(self):
        now = _at(15)
        watts = forecast_sun_w(now, 48, now=now, sunrise=SUNRISE, sunset=SUNSET,
                               left_today_kwh=4.0, tomorrow_kwh=30.0)
        assert sum(watts) / 1000.0 == pytest.approx(34.0, abs=0.05)


class TestThePlan:
    """End to end: the stamped plan's day slots, read where they are built."""

    def _stamp(self, monkeypatch, hour, remaining):
        fake = _fake_self(devices=[_fake_load()])
        fake.time_manager = _DayCapableTime()        # sunrise 06:00, sunset 20:10
        fake._forecast_reader = SimpleNamespace(forecast_data=SimpleNamespace(
            available=True, forecast_remaining_today_kwh=remaining))
        fake.battery_capacity_kwh = 10.0
        fixed = datetime(2026, 7, 29, hour, 0,
                         tzinfo=coord_mod.dt_util.DEFAULT_TIME_ZONE)
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
        built = []
        real = day_ledger.build_day_slots

        def _spy(**kw):
            slots = real(**kw)
            built.append(slots)
            return slots
        monkeypatch.setattr(day_ledger, "build_day_slots", _spy)
        SEMCoordinator._shadow_energy_plan(
            fake, _scheduler(deficit=0.0), energy=MagicMock(),
            power=_power(soc=50.0))
        assert built, "the plan built no day slots"
        return sum(s.solar_w * (s.end - s.start).total_seconds() / 3600.0
                   for s in built[0]) / 1000.0

    @pytest.mark.parametrize("hour", [9, 12, 14, 17])
    def test_the_plan_holds_the_sun_that_is_left(
            self, freeze_targets, monkeypatch, hour):
        sun = self._stamp(monkeypatch, hour, remaining=20.0)
        assert sun == pytest.approx(20.0, abs=0.2), (
            f"a plan made at {hour}:00 with 20 kWh left holds {sun:.1f} kWh")

    def test_no_sun_left_is_no_sun_in_the_plan(self, freeze_targets, monkeypatch):
        assert self._stamp(monkeypatch, 14, remaining=0.0) == pytest.approx(0.0)
