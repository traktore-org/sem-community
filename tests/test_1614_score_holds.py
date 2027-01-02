"""#1614 — the score judges SEM with its price holds.

The hour model takes an optional maker of sink verdicts. Unset, every
result is as before. The score's maker (``score_holds.HoldMaker``) runs the
real tariff provider, the coordinator's own helpers and the real
``sink_verdicts`` on the recorded hours. These tests check the hook, the
holds on bills worked out by hand, the clock, the best bill, and that the
maker fills every input the coordinator passes.
"""
import ast
import inspect
import logging
import random
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.analytics.simulation import (
    battery_sim as bs,
)
from custom_components.solar_energy_management.analytics.simulation.hourly_day import (
    HourlyDay,
)
from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
    dear_hold,
    save_for_dear,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    sink_verdicts,
)
from custom_components.solar_energy_management.tariff.calendar_provider import (
    CalendarTariffProvider,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    DynamicTariffProvider,
    StaticTariffProvider,
)
from custom_components.solar_energy_management.tools.replay import (
    score as sc,
    score_holds as sh,
)

# a 10 kWh pack with no losses, 1 kWh of it the reserve
CFG = {"battery_capacity_kwh": 10.0, "battery_reserve_soc": 10.0,
       "battery_roundtrip_efficiency": 1.0,
       "electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
       "battery_buffer_soc": 50, "battery_house_sink_enabled": True}
MONDAY = "2026-11-02"
NOON_SUN = [0.0] * 9 + [2.5] * 6 + [0.0] * 9


def _day(date, *, home=0.5, sun=None, soc=60.0):
    """A day the real pack covered in full (nothing bought), so the model
    learns no share to leave to the grid."""
    solar = list(sun) if sun else [0.0] * 24
    house = list(home) if isinstance(home, list) else [home] * 24
    return HourlyDay(
        date=date, solar=solar, home=house, grid_import=[0.0] * 24,
        grid_export=[max(0.0, solar[h] - house[h]) for h in range(24)],
        soc_pct=[soc] * 24, import_rate=[0.30] * 24, export_rate=[None] * 24)


def _params(cfg):
    return bs.SimParams.from_config(cfg, battery_to_ev=False, export_rate=0.08)


def _stretch(days, cfg, shape):
    shape = sc.SHAPES[shape] if isinstance(shape, str) else shape
    run = [sc.reprice(d, shape) for d in days]
    return sc.score_stretch(run, _params(cfg), cfg,
                            prices_after=sc.prices_after(shape))


def _maker(days, cfg, shape):
    shape = sc.SHAPES[shape] if isinstance(shape, str) else shape
    run = [sc.reprice(d, shape) for d in days]
    params = _params(cfg)
    plain = bs.simulate_period(run, params, cfg, bs.MODEL_BALANCE).days
    return run, params, sh.HoldMaker(
        run, plain, params, cfg, prices_after=sc.prices_after(shape))


def _held_run(days, cfg, shape):
    run, params, maker = _maker(days, cfg, shape)
    res = bs.simulate_period(run, params, cfg, bs.MODEL_DECISIONS,
                             verdicts_at=maker)
    return res.days, maker


# ── the hook changes nothing while it is unset ────────────────────────

SIM_CFG = {"battery_capacity_kwh": 10.0, "battery_reserve_soc": 10.0,
           "electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
           "battery_buffer_soc": 50, "battery_charge_scheduler_enabled": True,
           "target_peak_limit": 6.0, "load_management_enabled": True}


def _random_days(seed, n=4):
    rnd = random.Random(seed)
    days = []
    for d in range(1, n + 1):
        solar = [0.0] * 24
        for h in range(8, 17):
            solar[h] = max(0.0, rnd.uniform(0.0, 3.0))
        home = [max(0.1, rnd.gauss(0.8, 0.4)) for _ in range(24)]
        ev = [0.0] * 24
        if rnd.random() < 0.4:
            for h in rnd.sample(range(24), 3):
                ev[h] = 3.0
        net = [solar[h] - home[h] - ev[h] for h in range(24)]
        days.append(HourlyDay(
            date=f"2026-11-{d:02d}", solar=solar, home=home, ev=ev,
            grid_import=[max(0.0, -x) for x in net],
            grid_export=[max(0.0, x) for x in net],
            soc_pct=[50.0] * 24,
            import_rate=[rnd.choice([0.22, 0.30, 0.38]) for _ in range(24)],
            export_rate=[None] * 24))
    return days


@pytest.mark.parametrize("model", bs.MODELS)
@pytest.mark.parametrize("seed", range(5))
def test_with_the_hook_unset_every_result_is_as_before(seed, model):
    """The path the shipped callers take (no hook) against the same run
    with a hook that gives what the model gave before: no verdict."""
    days = _random_days(seed)
    params = bs.SimParams.from_config(SIM_CFG)
    plain = bs.simulate_period(days, params, SIM_CFG, model)
    hooked = bs.simulate_period(days, params, SIM_CFG, model,
                                verdicts_at=lambda hour, state: {})
    assert (plain.stored_energy_value, plain.stored_energy_kwh,
            plain.stretches) == (hooked.stored_energy_value,
                                 hooked.stored_energy_kwh, hooked.stretches)
    for a, b in zip(plain.days, hooked.days, strict=True):
        rows_a, rows_b = a.as_dict(), b.as_dict()
        # a run that is given verdicts does not say "every sink open"
        assert set(rows_a.pop("indicative_reasons")) - set(
            rows_b.pop("indicative_reasons")) == {bs.SINKS_OPEN}
        assert rows_a == rows_b
        assert len(rows_a["hours"]) == 24


def test_with_the_hook_unset_sem_sees_no_verdict_in_both_places(monkeypatch):
    seen = []
    real = bs.decide_battery

    def spy(view):
        seen.append((view.sink_verdicts, view.fleet.sink_verdicts))
        return real(view)

    monkeypatch.setattr(bs, "decide_battery", spy)
    days = _random_days(1, n=1)
    bs.simulate_day(days[0], bs.SimParams.from_config(SIM_CFG), SIM_CFG)
    assert len(seen) == 24
    assert all(pair == ({}, {}) for pair in seen)
    assert bs.SINKS_OPEN in bs.DEFAULTS_TAKEN


def test_the_hook_reaches_sem_in_both_places(monkeypatch):
    seen = []
    real = bs.decide_battery

    def spy(view):
        seen.append((view.sink_verdicts, view.fleet.sink_verdicts))
        return real(view)

    monkeypatch.setattr(bs, "decide_battery", spy)
    asked = []

    def verdicts(hour, state):
        asked.append((hour.index, state.soc_kwh))
        return {"house": SimpleNamespace(state="open", reason="test")}

    res = bs.simulate_period(_random_days(2, n=1),
                             bs.SimParams.from_config(SIM_CFG), SIM_CFG,
                             verdicts_at=verdicts)
    assert [h for h, _ in asked] == list(range(24))
    assert all(a["house"].reason == "test" and b["house"].reason == "test"
               for a, b in seen)
    assert bs.SINKS_OPEN not in res.days[0].indicative_reasons


def test_nothing_shipped_gives_the_hour_model_verdicts():
    """The Replay screen and its job run the model as before."""
    root = Path(inspect.getfile(bs)).resolve().parents[2]
    users = [p.relative_to(root).as_posix()
             for p in root.rglob("*.py")
             if "tests" not in p.relative_to(root).parts
             and "verdicts_at" in p.read_text(encoding="utf-8")]
    assert sorted(users) == ["analytics/simulation/battery_sim.py",
                             "tools/replay/score.py"]


# ── bills worked out by hand ──────────────────────────────────────────

def test_two_rates_the_pack_is_kept_in_the_cheap_hours_for_the_dear_ones():
    """No sun, 0.5 kWh an hour, 5 kWh above the reserve. Without the hold
    the pack is empty at 10:00. With it the house buys 00:00–07:00 at 0.26
    and the pack covers 07:00–17:00 at 0.36."""
    s = _stretch([_day(MONDAY)], CFG, "two_rates")
    row = s.days[0]
    assert s.tariff == "calendar, two rates"
    assert row["sem"] == pytest.approx(5.5 * 0.36 + 1.5 * 0.26)
    assert row["sem_holds"] == pytest.approx(3.5 * 0.26 + 2.0 * 0.36
                                             + 1.5 * 0.26)
    # 3.5 kWh moved from a 0.26 hour to a 0.36 hour
    assert row["sem"] - row["sem_holds"] == pytest.approx(3.5 * 0.10)
    assert row["held_hours"] == {"cheap_hour": 10}
    assert row["discharge_kwh"] == [5.0, 5.0]


def test_the_kept_pack_is_spent_in_the_dear_hours():
    days, _maker_ = _held_run([_day(MONDAY)], CFG, "two_rates")
    gave = [round(r["battery_discharge"], 3) for r in days[0].hours]
    assert gave == [0.0] * 7 + [0.5] * 10 + [0.0] * 7
    assert [r["intent"] for r in days[0].hours[:7]] == ["limit_discharge"] * 7


def test_a_hold_costs_money_when_the_sun_fills_the_pack_anyway():
    """A full pack and 12 kWh of sun to spare at noon. Without the hold the
    night comes from the pack and the sun refills it. With it the night is
    bought at 0.26 and the sun the full pack cannot take is sold at 0.08."""
    s = _stretch([_day(MONDAY, sun=NOON_SUN, soc=100.0)], CFG, "two_rates")
    row = s.days[0]
    assert row["sem"] == pytest.approx(-7.5 * 0.08)
    assert row["sem_holds"] == pytest.approx(5.0 * 0.26 - 11.0 * 0.08)
    assert row["discharge_kwh"] == [9.0, 4.0]
    # the 1.5 kWh more left in the pack do not make up for it
    assert row["end_kwh_holds"] - row["end_kwh"][1] == pytest.approx(1.5)
    assert s.sem_holds > s.sem + 0.5


def test_the_hold_is_off_when_its_setting_is_off():
    cfg = {**CFG, "battery_house_sink_enabled": False}
    s = _stretch([_day(MONDAY)], cfg, "two_rates")
    assert s.days[0]["held_hours"] == {}
    assert s.days[0]["sem_holds"] == s.days[0]["sem"]
    assert s.sem_holds == pytest.approx(s.sem)


def test_one_price_keeps_nothing():
    s = _stretch([_day(MONDAY)], CFG, "recorded")
    assert s.tariff == "static, one price"
    assert s.days[0]["held_hours"] == {}
    assert s.sem_holds == pytest.approx(s.sem)


def test_a_weekend_at_the_low_rate_keeps_the_pack_for_monday():
    """Saturday and Sunday hold one price. Without the hold the pack feeds
    the house on Saturday at 0.26. With it the pack waits and covers
    Monday 07:00–20:00 at 0.36: 13 hours of 0.25 kWh."""
    days = [_day(f"2026-11-{d:02d}", home=0.25) for d in (7, 8, 9)]
    s = _stretch(days, CFG, "weekend")
    assert s.tariff == "static, two rates"
    assert [r["held_hours"] for r in s.days] == [
        {"dear_hour": 24}, {"dear_hour": 24}, {"cheap_hour": 11}]
    assert [r["discharge_kwh"] for r in s.days] == [
        [5.0, 0.0], [0.0, 0.0], [0.0, 3.25]]
    assert s.sem - s.sem_holds == pytest.approx(3.25 * 0.10)
    # with the hold SEM reaches the best bill there is
    assert s.sem_holds == pytest.approx(s.best, abs=0.01)


def test_a_weekend_pack_too_full_for_the_coming_sun_feeds_the_house_first():
    """The forecast is the recorded sun: Sunday's 30 kWh do not fit into a
    full pack, so from Saturday's sunset the house may use it."""
    sunny = [0.0] * 9 + [5.0] * 6 + [0.0] * 9
    days = [_day("2026-11-07", home=0.25, soc=100.0),
            _day("2026-11-08", home=0.25, sun=sunny),
            _day("2026-11-09", home=0.25)]
    s = _stretch(days, CFG, "weekend")
    # a day with no sun reads 06:00–18:00 as its daylight
    assert s.days[0]["held_hours"] == {"dear_hour": 18}
    assert s.days[0]["discharge_kwh"][1] == pytest.approx(6 * 0.25)


def test_keep_full_keeps_the_pack_only_while_the_sun_does_not_refill_it():
    """The keep-full switch alone, two rates. Monday has no sun, Tuesday
    30 kWh: the cheap hours of Monday morning are kept. From Monday's
    sunset the coming sun refills the pack, and nothing is kept."""
    cfg = {**CFG, "battery_house_sink_enabled": False,
           "battery_keep_full_to_cheap_end": True}
    sunny = [0.0] * 9 + [5.0] * 6 + [0.0] * 9
    s = _stretch([_day(MONDAY), _day("2026-11-03", sun=sunny)], cfg,
                 "two_rates")
    assert [r["held_hours"] for r in s.days] == [{"keep_full": 7}, {}]


PEAK_CFG = {**CFG, "battery_house_sink_enabled": False,
            "battery_peak_hold_enabled": True,
            "load_management_enabled": True,
            "target_peak_limit": 2.0, "warning_peak_level": 1.5}
BUSY = [0.2] * 8 + [2.5] * 4 + [0.2] * 12


def test_the_peak_hold_lets_the_house_buy_up_to_its_level():
    """Four hours of 2.5 kWh under a 2 kW limit, warning level 1.5 kW.
    Without the hold the pack gives all and is empty after two hours, then
    the house buys 2.5 kWh an hour. With it the house buys 1.5 kWh and the
    pack gives 1 kWh in each of the four hours."""
    plain, _m = _held_run([_day(MONDAY, home=BUSY)],
                          {**PEAK_CFG, "battery_peak_hold_enabled": False},
                          "recorded")
    held, maker = _held_run([_day(MONDAY, home=BUSY)], PEAK_CFG, "recorded")
    assert maker.held == {MONDAY: {"peak_limit": 24}}
    assert [round(r["grid_import"], 3) for r in held[0].hours[8:12]] == [
        1.5] * 4
    assert [round(r["battery_discharge"], 3)
            for r in held[0].hours[8:12]] == [1.0] * 4
    assert held[0].kwh_over_limit == 0.0
    assert plain[0].kwh_over_limit == pytest.approx(1.0)
    # one price: 1 kWh more bought, 1 kWh more left in the pack
    assert held[0].simulated_cost - plain[0].simulated_cost == pytest.approx(
        0.30)
    assert held[0].end_kwh - plain[0].end_kwh == pytest.approx(1.0)


def test_the_peak_hold_is_off_when_its_setting_is_off():
    cfg = {**PEAK_CFG, "battery_peak_hold_enabled": False}
    held, maker = _held_run([_day(MONDAY, home=BUSY)], cfg, "recorded")
    assert maker.held == {}
    assert [round(r["battery_discharge"], 3)
            for r in held[0].hours[8:12]] == [2.5, 0.9, 0.0, 0.0]


def test_the_peak_hold_needs_the_load_manager_for_its_limit():
    """As live: with load management off there is no limit to hold at."""
    cfg = {**PEAK_CFG, "load_management_enabled": False}
    _held, maker = _held_run([_day(MONDAY, home=BUSY)], cfg, "recorded")
    assert maker.held == {}


def test_no_peak_hold_when_the_settings_say_no_limit():
    """As live: "no limit" switches the load manager's limit off, so the
    hold has no level to keep the house at."""
    cfg = {**PEAK_CFG, "peak_limit_unlimited": True}
    _held, maker = _held_run([_day(MONDAY, home=BUSY)], cfg, "recorded")
    assert maker.held == {}


def test_each_hour_tells_the_peak_hold_what_the_house_verdict_was(
        monkeypatch):
    """The hold remembers whether it let go (its way back is lower than
    its way out). Live, each cycle notes the house verdict; here each hour
    does."""
    run, params, maker = _maker([_day(MONDAY, home=BUSY)], PEAK_CFG,
                                "recorded")
    home = type(maker._home)
    real = home._note_peak_hold
    seen = []

    def note(self, verdict):
        seen.append(verdict)
        return real(self, verdict)

    monkeypatch.setattr(home, "_note_peak_hold", note)
    bs.simulate_period(run, params, PEAK_CFG, bs.MODEL_DECISIONS,
                       verdicts_at=maker)
    assert len(seen) == 24
    assert all(v is not None and v.sink == "house" for v in seen)


THREE_PRICES = sc.Shape(
    "three", "low at night, dear from 18:00 to 21:00",
    import_rate=[0.20] * 5 + [0.30] * 13 + [0.40] * 3 + [0.30] * 3,
    export_rate=0.08)


def test_a_small_pack_is_saved_for_the_dearest_hours():
    """1 kWh above the reserve, 1 kWh an hour, no sun. Without the holds the
    kWh goes at midnight at 0.20. With them it waits through the 0.30 hours
    and goes at 18:00 at 0.40."""
    days = [_day(MONDAY, home=1.0, soc=20.0)]
    s = _stretch(days, CFG, THREE_PRICES)
    row = s.days[0]
    assert s.tariff == "dynamic (hourly prices)"
    assert row["held_hours"] == {"cheap_hour": 5, "dearest_hours": 13}
    assert row["sem"] - row["sem_holds"] == pytest.approx(0.40 - 0.20)
    held, _m = _held_run(days, CFG, THREE_PRICES)
    assert [round(r["battery_discharge"], 3)
            for r in held[0].hours] == [0.0] * 18 + [1.0] + [0.0] * 5


def test_saving_for_the_dearest_hours_follows_the_house_sink_switch():
    cfg = {**CFG, "battery_house_sink_enabled": False}
    s = _stretch([_day(MONDAY, home=1.0, soc=20.0)], cfg, THREE_PRICES)
    assert s.days[0]["held_hours"] == {}


# ── the tariff and the clock ──────────────────────────────────────────

@pytest.mark.parametrize("shape, kind, what", [
    ("recorded", StaticTariffProvider, "static, one price"),
    ("two_rates", CalendarTariffProvider, "calendar, two rates"),
    ("weekend", StaticTariffProvider, "static, two rates"),
    ("hourly", DynamicTariffProvider, "dynamic (hourly prices)"),
])
def test_the_prices_of_the_bill_come_from_a_real_tariff(shape, kind, what):
    days = [_day(f"2026-11-{d:02d}") for d in range(2, 11)]
    run, _params_, maker = _maker(days, CFG, shape)
    assert type(maker.provider) is kind
    assert maker.tariff == what
    for day in run:
        for h in (0, 6, 7, 12, 19, 20, 21, 23):
            t = sh._aware(datetime.fromisoformat(day.date)
                          + timedelta(hours=h))
            if kind is DynamicTariffProvider:
                maker._feed.set_hour(t)
                with sh.clock(t):
                    price = maker.provider.get_current_import_rate()
            else:
                price = maker.provider.get_price_at(t)
            assert price == pytest.approx(day.import_rate[h])


def test_a_tariff_that_gives_another_price_than_the_bill_stops_the_run():
    run, params, maker = _maker([_day(MONDAY)], CFG, "two_rates")
    hour = bs.SimHour(index=3, start=datetime(2026, 11, 2, 3), solar=0.0,
                      home=0.5, ev=0.0, import_rate=0.31, export_rate=0.08)
    with pytest.raises(ValueError, match="the bill counts 0.31"):
        maker(hour, bs.SimState(soc_kwh=5.0))


def test_the_clock_the_provider_sees_is_the_simulated_hour(monkeypatch):
    seen = []

    def spy(**kw):
        seen.append((kw["now"], dt_util.now(), dt_util.utcnow(),
                     kw["tariff_level"]))
        return sink_verdicts(**kw)

    monkeypatch.setattr(sh, "sink_verdicts", spy)
    real_now = dt_util.now
    days = [_day(MONDAY), _day("2026-11-03")]
    _held_run(days, CFG, "two_rates")
    hours = [sh._aware(datetime(2026, 11, 2) + timedelta(hours=i))
             for i in range(48)]
    assert [s[0] for s in seen] == hours
    assert [s[1] for s in seen] == hours
    assert all(s[2] == s[0] for s in seen)
    # the calendar's level is read from that clock: cheap outside 07–21
    assert [s[3] for s in seen[:24]] == (
        ["cheap"] * 7 + ["normal"] * 14 + ["cheap"] * 3)
    # and the real clock is back
    assert dt_util.now is real_now
    assert abs((dt_util.now() - datetime.now(dt_util.now().tzinfo))
               .total_seconds()) < 60


def test_hourly_prices_of_tomorrow_are_known_from_one_o_clock():
    run, _params_, maker = _maker([_day(MONDAY), _day("2026-11-03")], CFG,
                                  "hourly")
    known = []
    for h in (12, 13):
        t = sh._aware(datetime(2026, 11, 2, h))
        maker._feed.set_hour(t)
        with sh.clock(t):
            known.append(maker.provider.known_until())
    assert known == [sh._aware(datetime(2026, 11, 3)),
                     sh._aware(datetime(2026, 11, 4))]


def test_the_helpers_read_the_recorded_hours_as_the_forecast():
    """The coordinator's own helpers, asked at Monday 10:00."""
    days = [_day(MONDAY, sun=NOON_SUN), _day("2026-11-03")]
    run, _params_, maker = _maker(days, PEAK_CFG, "recorded")
    now = sh._aware(datetime(2026, 11, 2, 10))
    hour = bs.SimHour(index=10, start=datetime(2026, 11, 2, 10), solar=2.5,
                      home=0.5, ev=0.0, import_rate=0.30, export_rate=0.08)
    maker._set_hour(now, hour)
    home = maker._home
    with sh.clock(now):
        # the sun 09:00–15:00 is the daylight; 5 hours of it are left
        assert home._pacing_day_start() == now.replace(hour=9)
        assert home._pacing_horizon_end() == now.replace(hour=15)
        fd = coord_mod.available_forecast(home)
        assert fd.forecast_remaining_today_kwh == pytest.approx(12.5)
        assert fd.forecast_tomorrow_kwh == 0.0
        # after the house: tomorrow −6 × 0.5, today 12.5 − 5 × 0.5
        assert home._coming_sun_net_kwh() == pytest.approx([-3.0, 10.0])
        assert home._sun_refills_whole_pack() is True     # 10 ≥ 9 kWh
        assert home._house_kwh_between(now, now + timedelta(hours=30)) == (
            pytest.approx(15.0))
        assert home.battery_capacity_kwh == 10.0
        assert home._peak_hold_target_w() == 1500.0
        assert home._peak_slot_allowed_w == bs._allowed_w(_params(PEAK_CFG))


def test_a_hold_whose_facts_fail_stops_the_run(monkeypatch):
    """Live, SEM logs it and goes on without the hold. The score must not
    judge SEM without a hold and call it "with holds"."""
    def broken(self):
        raise RuntimeError("no daylight")

    monkeypatch.setattr(coord_mod.SEMCoordinator, "_coming_daylights", broken)
    level = logging.getLogger(coord_mod.__name__).level
    with pytest.raises(RuntimeError, match="a hold's facts failed"):
        _held_run([_day("2026-11-07")], CFG, "weekend")
    assert logging.getLogger(coord_mod.__name__).level == level


# ── the best bill ─────────────────────────────────────────────────────

HOLDS_ON = {"battery_house_sink_enabled": True,
            "battery_keep_full_to_cheap_end": True}
PEAK_ON = {"battery_house_sink_enabled": True,
           "battery_peak_hold_enabled": True, "load_management_enabled": True,
           "target_peak_limit": 4.0}
BASE = {"battery_capacity_kwh": 10.0, "battery_reserve_soc": 10.0,
        "electricity_import_rate": 0.30, "electricity_export_rate": 0.08,
        "battery_buffer_soc": 50}


@pytest.mark.parametrize("holds", [HOLDS_ON, PEAK_ON], ids=["sink", "peak"])
@pytest.mark.parametrize("shape", list(sc.SHAPES))
@pytest.mark.parametrize("seed", range(6))
def test_the_best_bill_is_never_above_sem_with_holds(seed, shape, holds):
    days = _random_days(seed, n=5)
    rep = sc.score_shape(days, {**BASE, **holds}, sc.SHAPES[shape])
    assert rep["best"] <= rep["sem_holds"] + 0.01
    for run in rep["per_stretch"]:
        assert run["best"] <= run["sem_holds"] + 0.01
    if shape != "recorded":
        assert rep["held_hours"], "no hold was judged"


# ── the report ────────────────────────────────────────────────────────

def test_the_report_shows_sem_without_and_with_holds():
    rep = sc.score([_day(MONDAY), _day("2026-11-03")], CFG, ["two_rates"])
    shape = rep["shapes"][0]
    assert shape["holds_on"] == ["house sink"]
    assert shape["tariff"] == ["calendar, two rates"]
    assert shape["held_hours"] == {"cheap_hour": 20}
    assert shape["holds_save"] == pytest.approx(
        shape["sem"] - shape["sem_holds"], abs=0.011)
    assert shape["got_holds"] == pytest.approx(
        shape["none"] - shape["sem_holds"], abs=0.011)
    assert set(shape["per_stretch"][0]) >= {"sem", "sem_holds", "best"}
    assert set(shape["per_day"][0]) >= {
        "sem", "sem_holds", "held_hours", "discharge_kwh", "end_kwh_holds"}
    assert any("perfect forecast" in line for line in rep["limits"])


def test_the_score_with_holds_is_a_share_of_the_same_possible_saving():
    days = [_day(f"2026-11-{d:02d}", home=1.5, soc=90.0) for d in range(2, 9)]
    shape = sc.score_shape(days, CFG, sc.SHAPES["two_rates"])
    assert shape["possible"] >= sc.MIN_POSSIBLE
    assert shape["score_pct_holds"] == pytest.approx(
        100.0 * shape["got_holds"] / shape["possible"], abs=0.5)
    assert shape["score_pct_holds"] > shape["score_pct"]


def test_the_report_prints_both_bills_and_the_days_the_holds_changed(capsys):
    rep = sc.score([_day(MONDAY), _day("2026-11-03")], CFG, ["two_rates"])
    sc.print_report(rep, worst=1)
    out = capsys.readouterr().out
    assert "without holds" in out and "with holds" in out
    assert "holds on: house sink; 20 h cheap hour" in out
    assert "the days the holds changed the bill most" in out
    assert "10 h cheap hour; the pack gave" in out


def test_the_weekend_shape_is_asked_for_by_name():
    assert "weekend" not in sc.DEFAULT_SHAPES
    saturday = sc.reprice(_day("2026-11-07"), sc.SHAPES["weekend"])
    monday = sc.reprice(_day(MONDAY), sc.SHAPES["weekend"])
    assert saturday.import_rate == [0.26] * 24
    assert monday.import_rate[6] == 0.26 and monday.import_rate[7] == 0.36
    assert monday.import_rate[19] == 0.36 and monday.import_rate[20] == 0.26


def test_a_tree_older_than_the_hook_is_not_scored(monkeypatch):
    def old(days, params, cfg, model=bs.MODEL_DECISIONS):
        raise AssertionError("not reached")

    monkeypatch.setattr(sc, "simulate_period", old)
    with pytest.raises(ValueError, match="takes no sink verdicts"):
        sc.score_shape([_day(MONDAY)], CFG, sc.SHAPES["two_rates"])


# ── the drift guard ───────────────────────────────────────────────────

#: the ``**`` parts of the coordinator's call: where each one's keys are
#: written down
STAR_SOURCES = {
    "self._peak_hold_inputs(power)": (coord_mod, "_peak_hold_inputs"),
    "_dear_hold_of(self, power).verdict_inputs()": (
        dear_hold, "verdict_inputs"),
    "_save_inputs(self, power)": (save_for_dear, "verdict_inputs"),
}


def _returned_keys(module, function):
    """The string keys of the dicts ``function`` returns."""
    tree = ast.parse(Path(inspect.getfile(module)).read_text(encoding="utf-8"))
    keys = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == function:
            for ret in ast.walk(node):
                if isinstance(ret, ast.Return) and isinstance(ret.value,
                                                              ast.Dict):
                    keys |= {k.value for k in ret.value.keys
                             if isinstance(k, ast.Constant)}
    return keys


def _coordinator_inputs(source):
    """``(names, unknown ** parts)`` of the ``sink_verdicts(...)`` call in
    ``_build_fleet_cycle_state``."""
    tree = ast.parse(source)
    build = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                 and n.name == "_build_fleet_cycle_state")
    calls = [n for n in ast.walk(build) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == "sink_verdicts"]
    assert len(calls) == 1, "one call makes the verdicts"
    names, unknown = set(), []
    for kw in calls[0].keywords:
        if kw.arg is not None:
            names.add(kw.arg)
            continue
        text = ast.unparse(kw.value)
        if text not in STAR_SOURCES:
            unknown.append(text)
            continue
        keys = _returned_keys(*STAR_SOURCES[text])
        assert keys, f"{text}: no keys found"
        names |= keys
    return names, unknown


def _coordinator_source():
    return Path(inspect.getfile(coord_mod)).read_text(encoding="utf-8")


def test_the_maker_fills_every_input_the_coordinator_passes():
    """A new hold in SEM adds an input to this call. The score must fill
    it (``INPUTS``) or say why not (``NOT_MODELLED``)."""
    names, unknown = _coordinator_inputs(_coordinator_source())
    assert not unknown, f"a new ** part in the call: {unknown}"
    known = set(sh.INPUTS) | set(sh.NOT_MODELLED)
    assert not names - known, f"the score does not know: {names - known}"
    assert len(names) >= 24


def test_every_input_of_sink_verdicts_is_filled_or_named():
    params = set(inspect.signature(sink_verdicts).parameters)
    assert params == set(sh.INPUTS) | set(sh.NOT_MODELLED)
    assert not set(sh.INPUTS) & set(sh.NOT_MODELLED)
    assert all(why.strip() for why in sh.NOT_MODELLED.values())


def test_the_guard_sees_a_new_input_and_a_new_star_part():
    source = _coordinator_source()
    call = "                keep_full=_keep_full_now(self),\n"
    assert source.count(call) == 1
    names, unknown = _coordinator_inputs(source.replace(
        call, call + "                new_hold=True,\n"
        "                **_new_inputs(self),\n"))
    assert "new_hold" in names - set(sh.INPUTS) - set(sh.NOT_MODELLED)
    assert unknown == ["_new_inputs(self)"]


def test_the_maker_passes_what_it_says_it_fills(monkeypatch):
    """Over runs that reach each hold, every name in ``INPUTS`` is handed
    to the real ``sink_verdicts``; nothing else but the ones switched off."""
    passed = set()

    def spy(**kw):
        passed.update(kw)
        return sink_verdicts(**kw)

    monkeypatch.setattr(sh, "sink_verdicts", spy)
    _held_run([_day(MONDAY, home=BUSY)], PEAK_CFG, "recorded")
    _held_run([_day("2026-11-07"), _day("2026-11-08")], CFG, "weekend")
    _held_run([_day(MONDAY, home=1.0, soc=20.0)], CFG, THREE_PRICES)
    assert set(sh.INPUTS) <= passed
    assert passed - set(sh.INPUTS) == {
        "export_guard_enabled", "morning_window_enabled", "departure"}
    assert passed - set(sh.INPUTS) <= set(sh.NOT_MODELLED)


def test_the_price_level_is_read_as_the_coordinator_reads_it():
    """``score_holds.tariff_level`` repeats a few lines that sit inside
    ``_build_fleet_cycle_state``; they still call the same two readers."""
    tree = ast.parse(_coordinator_source())
    build = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                 and n.name == "_build_fleet_cycle_state")
    called = {ast.unparse(n.func) for n in ast.walk(build)
              if isinstance(n, ast.Call)}
    assert "PriceView(provider).compared_level" in called
    assert "absence_word" in called
    mine = inspect.getsource(sh.tariff_level)
    assert "PriceView(provider).compared_level()" in mine
    assert "absence_word(provider)" in mine
