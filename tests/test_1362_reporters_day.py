"""(#1362) @matekogon's whole weekday, on his own settings.

His diagnostics of 01.12: two packs of 15 kWh on one inverter, 1300 W,
efficiency 0.9, max target 50 %, a G12w calendar (cheap 13:00-15:00 and
22:00-06:00 on weekdays, 0.6387 PLN; dear 1.25 PLN), the output-mode select
held on "Utility" and the charge-source select set to "Solar and mains" for a
grid charge, "House as a battery sink" on.

What shipped, proven on that shape:

1. At 21:00 the night plan books the first grid hour at 22:00, never 21:30.
2. At 22:00 SEM sets Utility + "Solar and mains"; when the charge ends both
   selects go back to his values (SBU and his own source).
3. 13:00-15:00 with the house sink: the hold keeps the source on solar only
   and puts both back after.

And the new day switch (#1362, off by default): a day charge at 13:00 sets
the charge settings, never the hold's solar-only source, and puts both back.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    Demand,
    LedgerSlot,
    build_night_ledger,
    pack_night,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tests.test_1362_hold_takes_no_grid import (  # noqa: F401
    MAINS, MODE, ONLY_SOLAR, SBU, SOURCE, SRC_SOLAR_FIRST, UTILITY, _Hass,
    _Store, _no_dwell)
from custom_components.solar_energy_management.tests.test_1362_night_charge_putback import (  # noqa: F401
    CHARGE, HOLD, NORMAL, STOP, _no_cloud_wait, _packs, _run)

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK, OFF, ETA, CAP, CHARGE_W = 1.25, 0.6387, 0.9, 30.0, 1300.0


def _at(hour, minute=0, day=0):
    """2026-11-30 is a Monday (his night)."""
    return datetime(2026, 11, 30, tzinfo=TZ) + timedelta(
        days=day, hours=hour, minutes=minute)


def _g12w():
    return CalendarTariffProvider(
        None, peak_rate=PEAK, off_peak_rate=OFF, export_rate=0.0,
        rules=[
            {"days": [0, 1, 2, 3, 4], "start": "06:00", "end": "13:00",
             "tariff": "ht"},
            {"days": [0, 1, 2, 3, 4], "start": "15:00", "end": "22:00",
             "tariff": "ht"},
        ],
    )


def _his_scheduler():
    return BatteryChargeScheduler(None, SchedulerConfig.from_config({
        "battery_charge_scheduler_enabled": True,
        "battery_capacity_kwh": CAP,
        "battery_max_charge_power_w": CHARGE_W,
        "battery_roundtrip_efficiency": ETA,
        "battery_max_target_soc": 50,
        "battery_min_deficit_kwh": 1,
        "battery_precharge_trigger_hour": 21,
        "battery_replan_interval_min": 30,
    }))


class TestHisNight:
    def test_the_day_switch_is_off_for_him_by_default(self):
        s = _his_scheduler()
        assert s._config.day_charge_enabled is False
        assert not s.in_day_window(_at(13, 10, day=1))

    def test_21_00_books_the_first_grid_hour_at_22_00(self):
        s = _his_scheduler()
        d = s.evaluate(current_soc=0.0, forecast_tomorrow_kwh=0.0,
                       expected_consumption_kwh=13.4, off_peak_rate=OFF,
                       peak_rate=PEAK, forecast_available=True)
        assert d.state == SchedulerState.SCHEDULED
        prov = _g12w()
        t0 = _at(21)
        slots = [LedgerSlot(start=t0 + timedelta(minutes=30 * k),
                            end=t0 + timedelta(minutes=30 * (k + 1)),
                            price=prov.get_price_at(t0 + timedelta(minutes=30 * k)),
                            home_w=900.0) for k in range(20)]
        ledger = build_night_ledger(slots, soc_kwh=0.0, floor_kwh=0.0,
                                    max_discharge_w=5000.0, peak_limit_w=0.0,
                                    capacity_kwh=CAP)
        plan = pack_night([Demand(id="battery", kind="battery",
                                  energy_kwh=d.deficit_kwh,
                                  max_power_w=CHARGE_W, source="grid",
                                  max_price=d.max_charge_price)], ledger)
        blocks = [a for a in plan.allocations if a.demand_id == "battery"]
        assert blocks
        assert min(a.start for a in blocks) == _at(22)
        assert all(a.price < d.max_charge_price for a in blocks)


class TestHisSelects:
    async def test_a_night_charge_sets_both_and_puts_both_back(self):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE])
        assert (hass.read(MODE), hass.read(SOURCE)) == (UTILITY, MAINS)
        await _run(hass, packs, [STOP, NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)

    async def test_the_day_hold_keeps_solar_only_then_puts_both_back(self):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [HOLD])
        assert hass.read(SOURCE) == ONLY_SOLAR
        await _run(hass, packs, [NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)

    async def test_a_day_charge_sets_the_charge_source_not_solar_only(self):
        """Gap 3: while a day charge runs the hold's solar-only source is not
        set; after it both selects are his again."""
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE])
        assert hass.read(SOURCE) == MAINS
        await _run(hass, packs, [STOP, NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)

    @pytest.mark.parametrize("day", [
        [HOLD, NORMAL, CHARGE, STOP, NORMAL],          # hold 13-15, night charge
        [CHARGE, STOP, HOLD, NORMAL, CHARGE, STOP, NORMAL],   # day + night
    ], ids=["hold then night", "day charge, hold, night charge"])
    async def test_a_whole_weekday_ends_on_his_values(self, day):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, day)
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)
