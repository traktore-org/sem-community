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

    @pytest.mark.parametrize("hour", [6, 8, 10, 12, 14, 17, 18])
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

    def test_the_last_stretch_is_not_scaled(self):
        """Review: a reading one poll old, squeezed into the last minutes,
        became a surplus that was not there (0.3 kWh read at 16:00 gave
        2.5 kW at 16:39). Past 97 % of the curve nothing is scaled."""
        for minutes in (1, 20, 60):
            now = SUNSET - timedelta(minutes=minutes)
            assert day_total_for_rest(0.3, now, sunrise=SUNRISE,
                                      sunset=SUNSET) == 0.0, minutes

    def test_a_stale_reading_near_dusk_makes_no_spike(self):
        """Just before the cut-off: the sun the window gets, as watts."""
        winter_rise = SUNRISE.replace(hour=8, minute=10)
        winter_set = SUNRISE.replace(hour=16, minute=50)
        worst = 0.0
        for minute in range(0, 9 * 60, 5):
            now = winter_rise + timedelta(minutes=minute)
            if now >= winter_set:
                break
            total = day_total_for_rest(0.3, now, sunrise=winter_rise, sunset=winter_set)
            end = min(now + timedelta(minutes=20), winter_set)
            kwh = expected_solar_kwh_between(now, end, day_kwh=total,
                                             sunrise=winter_rise, sunset=winter_set)
            worst = max(worst, kwh * 1000.0 / ((end - now).total_seconds() / 3600.0))
        assert worst < 600.0, f"0.3 kWh left never reads as more than a few hundred W ({worst:.0f} W)"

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


class TestAForecastWithNoLeftTodayFigure:
    """Review: the reader then ESTIMATED what is left on a straight line
    from 06:00 to 20:00, all year. On a December afternoon that named a
    third of the day as left, and the fixed plan put all of it before a
    sunset at 16:50 (3.6 kWh where 1.1 was left)."""

    RISE = datetime(2026, 12, 15, 8, 10, tzinfo=TZ)
    SET = datetime(2026, 12, 15, 16, 50, tzinfo=TZ)

    def _reader(self, now, daylight):
        from custom_components.solar_energy_management.coordinator import forecast_reader as fr
        reader = fr.ForecastReader.__new__(fr.ForecastReader)
        reader.hass = MagicMock()
        reader._todays_daylight = lambda _now: daylight
        return reader, fr

    def test_the_estimate_follows_the_plans_curve(self, monkeypatch):
        now = self.RISE.replace(hour=15, minute=0)
        reader, fr = self._reader(now, (self.RISE, self.SET))
        monkeypatch.setattr(fr.dt_util, "now", lambda *a, **k: now)
        left = 10.0 * reader._remaining_day_fraction()
        assert left == pytest.approx(1.06, abs=0.1), "about a tenth of a 10 kWh day"
        # and the plan gives the window exactly that back
        total = day_total_for_rest(left, now, sunrise=self.RISE, sunset=self.SET)
        assert total == pytest.approx(10.0, abs=1e-6)

    def test_no_sun_times_keeps_the_old_straight_line(self, monkeypatch):
        now = self.RISE.replace(hour=13, minute=0)
        reader, fr = self._reader(now, None)
        monkeypatch.setattr(fr.dt_util, "now", lambda *a, **k: now)
        assert reader._remaining_day_fraction() == pytest.approx(0.5)

    def test_before_sunrise_all_of_it_after_sunset_none(self, monkeypatch):
        for hour, want in ((6, 1.0), (18, 0.0)):
            now = self.RISE.replace(hour=hour, minute=0)
            reader, fr = self._reader(now, (self.RISE, self.SET))
            monkeypatch.setattr(fr.dt_util, "now", lambda *a, _n=now, **k: _n)
            assert reader._remaining_day_fraction() == pytest.approx(want)

    def test_no_real_place_gives_no_sun_times(self):
        """A test double for Home Assistant has no latitude: sun times for
        nowhere must not reach the estimate."""
        from custom_components.solar_energy_management.coordinator import forecast_reader as fr
        reader = fr.ForecastReader.__new__(fr.ForecastReader)
        reader.hass = MagicMock()
        assert reader._todays_daylight(self.RISE) is None
        reader.hass.config.latitude, reader.hass.config.longitude = None, None
        assert reader._todays_daylight(self.RISE) is None

    def test_a_real_place_gives_todays_sun_times(self):
        from custom_components.solar_energy_management.coordinator import forecast_reader as fr
        reader = fr.ForecastReader.__new__(fr.ForecastReader)
        reader.hass = MagicMock()
        reader.hass.config.latitude, reader.hass.config.longitude = 47.4, 8.5
        reader.hass.config.elevation, reader.hass.config.time_zone = 400, "Europe/Zurich"
        span = reader._todays_daylight(datetime(2026, 12, 15, 12, 0, tzinfo=TZ))
        if span is None:
            pytest.skip("the sun maths need a real Home Assistant here")
        rise, sunset = span
        assert rise.date() == sunset.date() == datetime(2026, 12, 15).date()
        assert 7.0 < (sunset - rise).total_seconds() / 3600.0 < 9.5, "a December day"
