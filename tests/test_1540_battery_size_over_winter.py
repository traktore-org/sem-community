"""(#1540) SEM keeps the battery size it measured over the winter.

The size is measured from nights that use at least 15 % of the battery. In
winter there are hardly any, and a night older than 60 nights is dropped:
on 23.12.2026 a house with five such nights lost the fifth, and SEM counted
with the 15 kWh typed at setup instead of the 11.66 kWh it had measured.
"""
from __future__ import annotations

from datetime import date, timedelta

from custom_components.solar_energy_management.coordinator.battery_night import (
    DEFAULT_MAX_NIGHTS, MAX_CAPACITY_NIGHT_AGE_DAYS, BatteryNightTracker,
)
from custom_components.solar_energy_management.coordinator.measured_capacity import (
    MIN_SAMPLES, capacity_progress, measured_capacity,
)

START = date(2026, 10, 20)


def _night(n: int, *, deep: bool, per_pct: float = 0.117) -> dict:
    span = 40.0 if deep else 1.0
    return {"date": (START + timedelta(days=n)).isoformat(), "trainable": True,
            "soc_start": 60.0, "soc_morning": 60.0 - span,
            "drain_kwh": span * per_pct, "assist_kwh": 0.0, "export_kwh": 0.0,
            "charge_kwh": 0.0}


def _tracker(records) -> BatteryNightTracker:
    """Night by night, over a restart after each, as the store keeps it."""
    t = BatteryNightTracker(reserve_soc=10.0)
    for r in records:
        t._sealed.append(r)
        t._prune()
        back = BatteryNightTracker(reserve_soc=10.0)
        back.from_dict(t.to_dict())
        t = back
    return t


def _winter(shallow: int, deep: int = 5) -> list[dict]:
    return ([_night(i, deep=True) for i in range(deep)]
            + [_night(deep + i, deep=False) for i in range(shallow)])


def test_the_size_stays_when_the_last_good_nights_are_old():
    t = _tracker(_winter(DEFAULT_MAX_NIGHTS + 20))
    assert capacity_progress(t.sealed()) == 0
    assert measured_capacity(t.sealed()) is None, "what SEM did before"
    size = measured_capacity(t.capacity_records())
    assert size is not None and size.usable_kwh == 11.7
    assert size.samples == MIN_SAMPLES


def test_the_other_readers_do_not_get_the_old_nights():
    t = _tracker(_winter(DEFAULT_MAX_NIGHTS + 20))
    assert len(t.sealed()) == DEFAULT_MAX_NIGHTS
    assert t.sealed()[0]["date"] == _night(25, deep=False)["date"]


def test_new_nights_replace_the_old_ones():
    old = _winter(DEFAULT_MAX_NIGHTS)
    new = [_night(65 + i, deep=True, per_pct=0.09) for i in range(MIN_SAMPLES)]
    three = _tracker(old + new[:3]).capacity_records()
    assert capacity_progress(three) == MIN_SAMPLES, "three new, two old"
    five = _tracker(old + new).capacity_records()
    assert capacity_progress(five) == MIN_SAMPLES
    assert measured_capacity(five).usable_kwh == 9.0


def test_a_night_from_last_year_says_nothing_about_the_battery_today():
    t = _tracker(_winter(MAX_CAPACITY_NIGHT_AGE_DAYS + 10))
    assert measured_capacity(t.capacity_records()) is None


def test_too_few_good_nights_stay_too_few():
    t = _tracker(_winter(DEFAULT_MAX_NIGHTS + 5, deep=4))
    assert capacity_progress(t.capacity_records()) == 4
    assert measured_capacity(t.capacity_records()) is None


def test_a_store_of_the_version_before_reads_as_it_did():
    saved = _tracker(_winter(10)).to_dict()
    del saved["capacity_nights"]
    t = BatteryNightTracker(reserve_soc=10.0)
    t.from_dict(saved)
    assert t.capacity_records() == t.sealed()
