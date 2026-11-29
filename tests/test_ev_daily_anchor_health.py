"""The health check compares the per-charger daily kWh with the fleet row
on the SAME day. The fleet row rolls at the shared Charge-by time (07:00)
while the chargers agree, and at midnight when they do not (#279, #724). The
check was fed the calendar-day view (#1146) always, so a night charge before
07:00 made it warn all day: 2.29 kWh against 0.07 kWh on PROD, 29.11.2026.
"""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)


def _coord(offset, bucket, calendar_offset):
    c = SEMCoordinator.__new__(SEMCoordinator)
    c._energy_calculator = SimpleNamespace(_ev_day_offset=offset)
    c._daily_ev_per_charger = {"ev_charger": bucket}
    c._daily_ev_per_charger_cal = {"ev_charger": {"offset": calendar_offset}}
    return c


def test_an_agreed_deadline_fleet_is_compared_on_the_deadline_day():
    # night charge 2.22 kWh before 07:00, 0.07 kWh since: the fleet row reads 0.07
    c = _coord("07:00", 0.07, 2.22)
    assert SEMCoordinator._per_charger_daily_fleet_basis(c) == {"ev_charger": 0.07}


def test_a_disagreeing_fleet_is_compared_on_the_calendar_day():
    # the fleet rolls at midnight (#724); the members must too
    c = _coord("00:00", 0.07, 2.22)
    assert SEMCoordinator._per_charger_daily_fleet_basis(c) == {"ev_charger": 2.29}


def test_no_day_memo_yet_falls_back_to_the_calendar_day():
    c = _coord(None, 0.07, 2.22)
    assert SEMCoordinator._per_charger_daily_fleet_basis(c) == {"ev_charger": 2.29}


def test_the_health_check_is_fed_the_fleet_basis():
    from .ast_contracts import call_sites
    sites = [x for x in call_sites("_per_charger_daily_fleet_basis")
             if x[0].endswith("coordinator/coordinator.py")]
    assert sites, "the ledger-partition call must read the fleet's own day"
