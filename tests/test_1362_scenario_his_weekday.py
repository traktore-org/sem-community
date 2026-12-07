"""(#1362) @matekogon's weekday, end to end, on his own settings.

His report of 07.12 21:11: the 13:00-15:00 charge ran, yet at 21:11 — still
the dear hour (1.25 PLN until 22:00) — the plan said "the battery is empty or
held, so the house buys from the grid". The battery did not carry the dear
evening.

His settings (diagnostics in the thread): two packs of 15 kWh on one
inverter, each with its OWN reserve of 35 % (``battery_reserve_socs``), no
install-wide reserve (``battery_reserve_soc`` unset), the output-mode select
held on "Utility", the charge source "Solar and mains" for a grid charge,
"House as a battery sink" on, the day charge on. G12w: cheap 13:00-15:00 and
22:00-06:00 (0.6387 PLN), dear 06:00-13:00 and 15:00-22:00 (1.25 PLN). The
house draws about 1.2 kW in the evening (his ``home_w`` 1037 W at 20:40).

One dark weekday, hour by hour:

  12:30  sun only, the day verdict is made
  13:00  day charge — Utility + "Solar and mains"
  15:00  window end — both selects back to SBU + his own source
  15-22  dear hours — the pack covers the house down to ITS reserve (35 %)
  21:11  the plan shows the pack covering the house, not the grid
  22:00  night charge
  06:00  both selects back

The pack stops where each pack's own reserve says (35 %); the day charge must
be sized from that same floor, or it falls short of the dear evening.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.consts.battery_modes import (
    reserve_soc_of,
)
from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    LedgerSlot,
    build_night_ledger,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tests._forecast_real import (
    real_reader,
)
from custom_components.solar_energy_management.tests.test_1362_hold_takes_no_grid import (  # noqa: F401
    MODE, SBU, SOURCE, SRC_SOLAR_FIRST, UTILITY, MAINS, _Hass, _no_dwell)
from custom_components.solar_energy_management.tests.test_1362_night_charge_putback import (  # noqa: F401
    CHARGE, NORMAL, STOP, _no_cloud_wait, _packs, _run)

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK, OFF, ETA = 1.25, 0.6387, 0.9
PACK_KWH, PACKS = 15.0, 2
CAP = PACK_KWH * PACKS
CHARGE_W = 1300.0
HOUSE_W = 1200.0
PACK_RESERVE = 35.0           # each pack's own reserve (battery_reserve_socs)

#: His install-wide settings: the per-pack lists, no global reserve.
HIS_CONFIG = {
    "battery_day_cheap_charge": True,
    "battery_house_sink_enabled": True,
    "battery_reserve_socs": [PACK_RESERVE, PACK_RESERVE],
    "battery_capacity_kwhs": [PACK_KWH, PACK_KWH],
    "battery_modes": ["self_consumption", "self_consumption"],
}
#: What each pack's own adapter config holds (the per-pack slot of the list).
PACK_CONFIG = {"battery_reserve_soc": PACK_RESERVE}


def _at(hour, minute=0):
    """Tuesday 01.12.2026, a weekday."""
    return datetime(2026, 12, 1, tzinfo=TZ) + timedelta(hours=hour, minutes=minute)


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


def _scheduler():
    return BatteryChargeScheduler(None, SchedulerConfig(
        enabled=True, battery_capacity_kwh=CAP,
        battery_usable_capacity_kwh=CAP, battery_max_charge_power_w=CHARGE_W,
        roundtrip_efficiency=ETA, max_target_soc=100.0, min_deficit_kwh=1.0,
        trigger_hour=21, planning_window_hours=9, day_charge_enabled=True))


class _Predictor:
    def predict_consumption_24h(self, start):
        return [HOUSE_W] * 24

    def predict_solar_24h(self, start):
        return [0.0] * 24


def _owner(prov):
    """The coordinator as the day window and the plan see it: his config."""
    return SimpleNamespace(
        _tariff_provider=prov, _predictor=_Predictor(),
        _forecast_reader=real_reader(remaining=0.0, tomorrow=2.5),
        _forecast_tracker=None, config=dict(HIS_CONFIG), hass=None,
        time_manager=SimpleNamespace(
            get_sunrise_time=lambda: "07:30",
            get_sunset_plus_10_time=lambda: "16:00"),
        _shadow_energy_plan=lambda *a, **k: None)


@pytest.fixture
def _his_box(monkeypatch):
    monkeypatch.setattr(coord_mod, "_fleet_capacity_of", lambda *a: CAP)
    monkeypatch.setattr(coord_mod, "intraday_forecast_on", lambda *a: False)


def _live_floor() -> float:
    """Where each pack really stops: its own reserve (``decide_battery``
    reads ``reserve_soc_of`` on the pack's own config)."""
    return reserve_soc_of(PACK_CONFIG)


def _day_verdict(owner, soc):
    s = _scheduler()
    coord_mod.SEMCoordinator._evaluate_day_window(
        owner, s, SimpleNamespace(battery_soc=soc), None, _at(12, 30))
    return s.decision


def _evening(target_soc):
    """The pack from 15:00 to 22:00: it covers the house down to the live
    floor. Returns ``{hour: (soc_at_start, kwh_from_grid)}``."""
    soc_kwh = target_soc / 100 * CAP
    floor_kwh = _live_floor() / 100 * CAP
    out = {}
    for h in range(15, 22):
        need = HOUSE_W / 1000.0
        from_pack = max(0.0, min(need, soc_kwh - floor_kwh))
        out[h] = (round(soc_kwh / CAP * 100, 1), round(need - from_pack, 2))
        soc_kwh -= from_pack
    return out


class TestHisWeekday:
    def test_1_the_day_charge_is_sized_from_where_the_pack_really_stops(self, _his_box):
        """12:30, packs at their reserve (35 %): the charge must lift them by
        the dear evening's need ON TOP of the 35 % they never give away."""
        d = _day_verdict(_owner(_g12w()), soc=PACK_RESERVE)
        assert d.state == SchedulerState.SCHEDULED
        evening_kwh = HOUSE_W / 1000.0 * 7          # 15:00-22:00
        expected = _live_floor() + evening_kwh / CAP * 100
        # at least the evening on top of 35 %; the scheduler adds its own loss
        # margin (64.5 % here), so a little more is right, much more is not
        assert expected - 1.0 <= d.target_soc <= expected * 1.1, (
            f"day target {d.target_soc:.1f} % — the pack stops at "
            f"{_live_floor():.0f} %, the evening needs {evening_kwh:.1f} kWh "
            f"→ {expected:.1f} %")

    def test_2_the_pack_carries_every_dear_hour(self, _his_box):
        d = _day_verdict(_owner(_g12w()), soc=PACK_RESERVE)
        evening = _evening(d.target_soc)
        bought = {h: g for h, (_s, g) in evening.items() if g > 0.01}
        assert not bought, (
            "house buys at 1.25 PLN in " + ", ".join(
                f"{h}:00 ({evening[h][0]} % → {g} kWh)" for h, g in bought.items()))

    def test_3_the_plan_floor_is_the_floor_the_packs_stop_at(self):
        floor, _src = coord_mod._battery_floor_for(_owner(_g12w()))
        assert floor == pytest.approx(_live_floor()), (
            f"plan floor {floor:.0f} %, packs stop at {_live_floor():.0f} %")

    def test_4_at_21_11_the_plan_shows_the_pack_covering_the_house(self, _his_box):
        """The plan at 21:11 from the pack the day charge left: 21:11-22:00
        is a dear hour, so the pack covers the house (``home_batt_kwh``), the
        meter draws nothing — unless the pack really is at its floor."""
        d = _day_verdict(_owner(_g12w()), soc=PACK_RESERVE)
        soc_2111 = _evening(d.target_soc)[21][0]
        prov = _g12w()
        t0 = _at(21, 11)
        slots = [LedgerSlot(start=t0, end=_at(22), price=prov.get_price_at(t0),
                            home_w=HOUSE_W)]
        floor, _ = coord_mod._battery_floor_for(_owner(prov))
        led = build_night_ledger(slots, soc_kwh=soc_2111 / 100 * CAP,
                                 floor_kwh=floor / 100 * CAP,
                                 max_discharge_w=5000.0, peak_limit_w=0.0,
                                 capacity_kwh=CAP)
        s = led[0]
        assert s.home_grid_w == pytest.approx(0.0, abs=1.0), (
            f"pack at {soc_2111} %, plan floor {floor:.0f} %: the plan sends "
            f"{s.home_grid_w:.0f} W to the grid at 1.25 PLN")


class TestHisSelects:
    async def test_5_selects_hour_by_hour(self):
        """13:00 charge → 15:00 back → 22:00 charge → 06:00 back."""
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE])                       # 13:00
        assert (hass.read(MODE), hass.read(SOURCE)) == (UTILITY, MAINS)
        await _run(hass, packs, [STOP, NORMAL])                 # 15:00
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)
        await _run(hass, packs, [NORMAL] * 4)                   # 15-22
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)
        await _run(hass, packs, [CHARGE])                       # 22:00
        assert (hass.read(MODE), hass.read(SOURCE)) == (UTILITY, MAINS)
        await _run(hass, packs, [STOP, NORMAL])                 # 06:00
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)
