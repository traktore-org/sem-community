"""#1506 — save the battery for the dearest hours.

The report: a dynamic tariff, "House as a battery sink" on, a 2 kWh battery.
SEM kept the battery only in the hours the tariff called cheap and spent it
in every other hour, in time order. It was empty at 08:00 (3 SEK), long
before the dearest hour at 17:00 (5 SEK).

Now ONE fact per cycle (``save_for_dear.SaveForDear``) says from which price
the battery is spent when it cannot cover every hour until the sun refills
it. The live house verdict and the plan's battery walk ask the same method
(``saves``), so they keep the battery in the same hours.
"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import freezegun
import pytest

from custom_components.solar_energy_management.coordinator import (
    coordinator as coord_mod,
    reason_codes as RC,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    LedgerSlot,
    build_night_ledger,
)
from custom_components.solar_energy_management.coordinator.save_for_dear import (
    NEED_TRUST,
    NOTHING,
    RETRY_AFTER,
    SAVE_PRICE_BAND,
    PriceSlot,
    SaveForDear,
    SaveForDearTracker,
    decide,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    HELD,
    OPEN,
    sink_verdicts,
)

from .cycle_rig import CycleRig

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
T0 = datetime(2026, 12, 23, 8, 0, tzinfo=TZ)

#: the report's day, hour → price: 3 at 08:00, 5 at 17:00, the night at 2.5
PRICES = {8: 3.0, 9: 3.0, 10: 2.8, 11: 2.8, 12: 2.8, 13: 2.8, 14: 3.0,
          15: 3.5, 16: 4.0, 17: 5.0, 18: 4.5, 19: 3.5, 20: 3.0, 21: 2.5,
          22: 2.5, 23: 2.5}


def _at(hour, minute=0):
    return T0.replace(hour=hour, minute=minute)


def _slots(prices=PRICES, house=1.0, sun=None, cheap=(), minutes=60):
    """Hourly slots from a price table. ``sun``: hour → kWh (else 0). The
    house is expected to draw 1 kWh an hour; half of it is counted
    (``NEED_TRUST``), so a slot asks 0.5 kWh of the battery."""
    out = []
    for h, p in sorted(prices.items()):
        start = _at(int(h), int(round((h % 1) * 60)))
        out.append(PriceSlot(
            start=start, end=start + timedelta(minutes=minutes), price=p,
            house_kwh=house, sun_kwh=(sun or {}).get(h, 0.0),
            kept_anyway=h in cheap))
    return out


def _fact(spendable=2.0, now=T0, **kw):
    return decide(now=now, slots=_slots(**kw), spendable_kwh=spendable)


# ── the report ────────────────────────────────────────────────────────────

def test_the_report_saved_at_eight_spent_at_five():
    """2 kWh above the reserve, 16 hours that each ask 0.5 kWh: the four
    dearest hours (17, 18, 16, and 15) get it. 08:00 at 3 waits."""
    assert NEED_TRUST == 0.5
    f = _fact()
    assert f.cut_price == 3.5 and f.top_price == 5.0
    assert f.saves(3.0, _at(8)), "08:00 at 3: the house buys"
    assert not f.saves(5.0, _at(17)), "17:00 at 5: the battery feeds the house"
    assert not f.saves(4.0, _at(16)) and not f.saves(4.5, _at(18))
    assert f.dearer_from == _at(15), "the first hour at the cut price"
    assert f.window_end == _at(23) + timedelta(hours=1)


def test_an_ample_battery_saves_nothing():
    """16 hours × 0.5 kWh = 8 kWh: a battery with 8 kWh covers them all."""
    assert _fact(spendable=7.9) is not NOTHING
    assert _fact(spendable=8.0) is NOTHING
    assert _fact(spendable=20.0) is NOTHING
    assert not NOTHING.saves(0.01, _at(8))


def test_an_empty_battery_saves_nothing():
    assert _fact(spendable=0.0) is NOTHING


def test_the_sun_ends_the_window():
    """From 11:00 the sun covers the house and refills the battery: only
    08:00–11:00 count, and 2 kWh covers those 1.5 kWh."""
    sun = {11: 1.5, 12: 2.0}
    assert _fact(sun=sun) is NOTHING
    # a smaller battery: the window still ends at 11:00, the evening's 5 is
    # behind the refill and does not count
    f = _fact(spendable=1.0, sun=sun)
    assert f.window_end == _at(11)
    assert f.cut_price == 3.0, "08:00 and 09:00 at 3 take the 1 kWh"
    assert f.saves(2.8, _at(10))
    assert not f.saves(2.8, _at(12)), "after the refill nothing is saved"


def test_weak_sun_lowers_the_need_but_does_not_end_the_window():
    """0.6 kWh of sun under a 1 kWh house: half of the 0.4 kWh that is
    left is counted, so the hour asks 0.2 kWh."""
    six = {h: 3.0 + h / 10.0 for h in range(8, 14)}        # dearest last
    full = decide(now=T0, slots=_slots(six), spendable_kwh=1.0)
    weak = decide(now=T0, slots=_slots(six, sun={13: 0.6, 12: 0.6}),
                  spendable_kwh=1.0)
    assert full.cut_price == pytest.approx(4.2), "13:00 and 12:00"
    assert weak.cut_price == pytest.approx(4.0), "0.2 + 0.2 + 0.5 + part of 10:00"
    assert weak.window_end == _at(13) + timedelta(hours=1)


def test_a_cheap_hour_is_the_old_rules_and_not_a_need():
    """The tariff calls 21:00–24:00 cheap: the house sink keeps the battery
    there already. Those hours ask nothing, so 2 kWh reaches one hour more."""
    cheap = (21, 22, 23)
    with_cheap, without = _fact(cheap=cheap), _fact()
    assert without.cut_price == 3.5
    assert with_cheap.cut_price == 3.5
    # 13 hours need 6.5 kWh; with 6.5 kWh nothing is saved, though the
    # whole window (16 hours) would need 8
    assert _fact(spendable=6.5, cheap=cheap) is NOTHING
    assert _fact(spendable=6.5) is not NOTHING


def test_ties_go_to_the_earlier_hour():
    """Three hours at one price, energy for two: the cut is that price, and
    an hour AT the cut is never saved (the band)."""
    f = decide(now=T0, slots=_slots({8: 2.0, 9: 4.0, 10: 4.0, 11: 4.0}),
               spendable_kwh=1.0)
    assert f.cut_price == 4.0
    assert f.saves(2.0, _at(8))
    assert not f.saves(4.0, _at(11))
    assert f.dearer_from == _at(9)


def test_the_slot_at_the_cut_is_spent_and_the_band_asks_the_top():
    """Below the cut, and at least 5 % below the dearest hour the battery
    reaches: the gain is measured against the hour it is saved FOR."""
    f = SaveForDear(cut_price=3.0, top_price=4.0, window_end=_at(20))
    assert f.saves(2.99, _at(9)), "under the cut, far under the top"
    assert not f.saves(3.0, _at(9)), "the slot at the cut is the last one reached"
    assert not f.saves(2.0, _at(20)), "the window has ended"
    assert not f.saves(None, _at(9)) and not f.saves(1.0, None)
    near = SaveForDear(cut_price=3.95, top_price=4.0, window_end=_at(20))
    assert not near.saves(4.0 * (1 - SAVE_PRICE_BAND) + 0.001, _at(9))
    assert near.saves(4.0 * (1 - SAVE_PRICE_BAND) - 0.001, _at(9))
    # negative prices: the band still lies below the top
    neg = SaveForDear(cut_price=-1.0, top_price=-1.0, window_end=_at(20))
    assert not neg.saves(-1.02, _at(9)) and neg.saves(-1.2, _at(9))


def test_a_cut_close_to_the_next_price_still_saves_for_the_top():
    """Prices 29, 30 and 40, each hour asks 1 kWh, 1.5 kWh to spend. The
    cut is 30. 29 is within 5 % of 30, yet 11 below the 40 it is saved
    for: held. Before, nothing was held and 40 got only half its need."""
    f = decide(now=T0, slots=_slots({8: 29.0, 9: 30.0, 10: 40.0}, house=2.0),
               spendable_kwh=1.5)
    assert (f.cut_price, f.top_price) == (30.0, 40.0)
    assert [f.saves(p, _at(h)) for h, p in ((8, 29.0), (9, 30.0), (10, 40.0))] == [
        True, False, False]


def test_quarter_hour_prices():
    """15-minute slots: 0.125 kWh each. 1 kWh reaches the eight dearest."""
    prices = {8 + i / 4: 3.0 for i in range(8)}             # 08:00–10:00 at 3
    prices.update({10 + i / 4: 5.0 for i in range(4)})      # 10:00–11:00 at 5
    prices.update({11 + i / 4: 4.0 for i in range(8)})      # 11:00–13:00 at 4
    slots = _slots(prices, house=0.25, minutes=15)
    f = decide(now=T0, slots=slots, spendable_kwh=1.0)
    assert f.cut_price == 4.0, "four quarters at 5, four of the eight at 4"
    assert f.saves(3.0, _at(8, 15))
    assert not f.saves(5.0, _at(10, 30)) and not f.saves(4.0, _at(12, 45))
    assert f.dearer_from == _at(10)
    assert f.window_end == _at(13)


def test_the_slot_in_progress_counts_from_its_start():
    """Asked at 08:40, the 08:00 slot is the current one."""
    f = decide(now=_at(8, 40), slots=_slots(), spendable_kwh=2.0)
    assert f.cut_price == 3.5 and f.saves(3.0, _at(8, 40))


# ── could not ask is never "no need" ──────────────────────────────────────

def _but(hour, **change):
    out = []
    for s in _slots():
        if s.start == _at(hour):
            s = PriceSlot(**{**s.__dict__, **change})
        out.append(s)
    return out


@pytest.mark.parametrize("slots,spendable,why", [
    (_slots(), None, "the battery level was not read"),
    ([], 2.0, "no prices at all"),
    (_slots({8: 3.0}), 2.0, "no price beyond the current slot"),
    (_slots({9: 3.0, 10: 5.0}), 2.0, "no price for this hour"),
    (_but(12, price=None), 2.0, "a price missing on the way"),
    ([s for s in _slots() if s.start != _at(12)], 2.0, "a slot missing on the way"),
    (_but(10, sun_kwh=None), 2.0, "no sun forecast for a daylight hour"),
    (_but(10, house_kwh=None), 2.0, "the house's draw is not known"),
    (_but(12, price=float("nan")), 2.0, "a price that is not a number"),
    (_but(12, house_kwh=float("inf")), 2.0, "a draw that is not a number"),
    (_slots(), float("nan"), "a battery level that is not a number"),
])
def test_an_unknown_input_saves_nothing(slots, spendable, why):
    assert decide(now=T0, slots=slots, spendable_kwh=spendable) is NOTHING, why
    t = SaveForDearTracker()
    assert t.update(now=T0, enabled=True, slots=slots,
                    spendable_kwh=spendable) is NOTHING, why
    if spendable is None:
        assert t.standing(T0) is None, "nothing was gathered: the next cycle asks"
    else:
        assert t.standing(T0 + timedelta(minutes=4)) is NOTHING, "not gathered again yet"
        assert t.standing(T0 + RETRY_AFTER) is None, "after five minutes it asks again"


def test_an_unknown_behind_the_refill_does_not_matter():
    """The sun covers the house at 11:00; a price missing at 20:00 is behind
    the window."""
    slots = [s if s.start != _at(11) else PriceSlot(**{**s.__dict__, "sun_kwh": 3.0})
             for s in _but(20, price=None)]
    assert decide(now=T0, slots=slots, spendable_kwh=1.0).window_end == _at(11)


def test_slots_that_cannot_be_compared_never_raise():
    bad = [PriceSlot(start=_at(8), end=_at(9), price="x", house_kwh=0.5, sun_kwh=0.0),  # type: ignore[arg-type]
           PriceSlot(start=_at(9), end=_at(10), price=3.0, house_kwh=0.5, sun_kwh=0.0)]
    assert decide(now=T0, slots=bad, spendable_kwh=0.2) is NOTHING
    assert SaveForDearTracker().update(
        now=T0, enabled=True, slots=bad, spendable_kwh=0.2) is NOTHING


# ── the answer stands for the slot ────────────────────────────────────────

def test_the_answer_stands_inside_the_slot_and_is_fresh_in_the_next():
    t = SaveForDearTracker()
    first = t.update(now=T0, enabled=True, slots=_slots(), spendable_kwh=2.0)
    assert first.cut_price == 3.5
    # 20 minutes on the battery reads full of energy: the slot's answer stands
    again = t.update(now=_at(8, 20), enabled=True, slots=_slots(),
                     spendable_kwh=20.0)
    assert again is first
    assert t.standing(_at(8, 59)) is first
    # …also when the level is not read for a cycle
    assert t.update(now=_at(8, 30), enabled=True, slots=(),
                    spendable_kwh=None) is first
    # the next slot is decided on what is read then
    assert t.standing(_at(9)) is None
    assert t.update(now=_at(9), enabled=True, slots=_slots(),
                    spendable_kwh=20.0) is NOTHING
    assert t.standing(_at(9, 30)) is NOTHING, "a decided no stands too"


def test_switching_off_forgets_the_answer_at_once():
    t = SaveForDearTracker()
    t.update(now=T0, enabled=True, slots=_slots(), spendable_kwh=2.0)
    assert t.update(now=_at(8, 5), enabled=False, slots=_slots(),
                    spendable_kwh=2.0) is NOTHING
    assert t.standing(_at(8, 6)) is None


# ── the live verdict ──────────────────────────────────────────────────────

def _verdict(level="normal", *, sink=True, keep_full=False, fact=None,
             price=3.0, now=T0, **kw):
    fact = _fact() if fact is None else fact
    return sink_verdicts(
        now=now, tariff_level=level, upcoming=[], export_rate=0.05,
        export_rate_known=True, export_guard_enabled=False,
        house_sink_enabled=sink, morning_window_enabled=False, departure=None,
        morning_hours=2.0, forecast_refills_pack=False, keep_full=keep_full,
        **fact.verdict_inputs(price, now), **kw)["house"]


def test_the_live_verdict_holds_with_its_own_code_and_hour():
    v = _verdict()
    assert v.state == HELD
    assert v.reason_code == RC.BATTERY_SAVED_FOR_DEARER
    assert v.until == _at(15)
    assert v.to_dict()["code"] == "battery_saved_for_dearer"
    assert "15:00" in v.reason


def test_the_dearest_hour_spends():
    v = _verdict("expensive", price=5.0, now=_at(17))
    assert v.state == OPEN and v.reason_code == ""


def test_switch_off_never_saves():
    v = _verdict(sink=False)
    assert v.state == OPEN
    assert v == sink_verdicts(
        now=T0, tariff_level="normal", upcoming=[], export_rate=0.05,
        export_rate_known=True, export_guard_enabled=False,
        house_sink_enabled=False, morning_window_enabled=False, departure=None,
        morning_hours=2.0, forecast_refills_pack=False)["house"]


def test_keep_full_alone_never_saves():
    """"Keep the battery full until the cheap hours end" keeps cheap hours
    only: it does not start saving for dearer ones."""
    assert _verdict(sink=False, keep_full=True).state == OPEN
    cheap = _verdict("cheap", sink=False, keep_full=True)
    assert cheap.state == HELD and cheap.reason_code == RC.BATTERY_KEEP_FULL


def test_a_cheap_hour_keeps_its_old_sentence():
    v = _verdict("cheap", price=2.5)
    assert v.state == HELD and v.reason_code == "" and v.until is None


def test_nothing_to_save_is_the_old_verdict():
    old = _verdict(fact=NOTHING)
    assert old.state == OPEN and "may cover the house" in old.reason
    assert NOTHING.verdict_inputs(3.0, T0) == {}


def test_the_code_has_a_sentence_and_no_numbers():
    assert RC.BATTERY_SAVED_FOR_DEARER in RC.ALL_CODES
    assert RC.PARAMS.get(RC.BATTERY_SAVED_FOR_DEARER, ()) == ()


# ── the plan keeps the pack where live does ───────────────────────────────

#: hour → the tariff's level word, for the report's day
LEVELS = {21: "cheap", 22: "cheap", 23: "cheap", 17: "expensive", 18: "expensive"}


def _ledger_slots(sun_hours=()):
    out = []
    for h, p in sorted(PRICES.items()):
        cheap = LEVELS.get(h) == "cheap"
        s = LedgerSlot(start=_at(h), end=_at(h) + timedelta(hours=1), price=p,
                       level_cheap=cheap, tariff_cheap=cheap, home_w=500.0)
        if h in sun_hours:
            # a sun slot: ``price`` is the export rate, the grid price is beside it
            s.price, s.import_price, s.cap_override_w = 0.2, p, 300.0
            s.import_cheap = cheap
        out.append(s)
    return out


@pytest.mark.parametrize("sink", [True, False])
@pytest.mark.parametrize("spendable", [2.0, 4.0, 20.0])
def test_the_plan_keeps_the_pack_exactly_where_live_does(sink, spendable):
    """For the same fact, every hour of the day: ``pack_kept`` in the plan
    is the live verdict's HELD."""
    fact = _fact(spendable=spendable, cheap=(21, 22, 23)) if sink else NOTHING
    ledger = build_night_ledger(
        _ledger_slots(), soc_kwh=spendable, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=0.0, capacity_kwh=10.0, house_sink_enabled=sink,
        save_for_dear=fact if sink else None)
    for s in ledger:
        live = _verdict(LEVELS.get(s.start.hour, "normal"), sink=sink, fact=fact,
                        price=s.price, now=s.start)
        assert s.pack_kept == (live.state == HELD), s.start
    if sink and spendable == 2.0:
        kept = {s.start.hour for s in ledger if s.pack_kept}
        assert 8 in kept and 17 not in kept and 21 in kept
        by_hour = {s.start.hour: s for s in ledger}
        assert by_hour[8].home_batt_kwh == 0.0 and by_hour[8].home_grid_w == 500.0
        assert by_hour[17].home_batt_kwh == pytest.approx(0.5), "spent in the dearest"
    if not sink:
        assert not any(s.pack_kept for s in ledger)


def test_the_plan_asks_a_sun_slot_with_its_grid_price():
    """A sun slot's ``price`` is the export rate (0.2 here). Asked with it,
    17:00 would read as saved; its grid price is 5."""
    ledger = build_night_ledger(
        _ledger_slots(sun_hours=(17,)), soc_kwh=2.0, floor_kwh=0.0,
        max_discharge_w=5000.0, peak_limit_w=0.0, capacity_kwh=10.0,
        house_sink_enabled=True, save_for_dear=_fact())
    assert not {s.start.hour: s for s in ledger}[17].pack_kept


def test_without_the_fact_the_ledger_is_as_before():
    a = build_night_ledger(_ledger_slots(), soc_kwh=2.0, floor_kwh=0.0,
                           max_discharge_w=5000.0, peak_limit_w=0.0,
                           capacity_kwh=10.0, house_sink_enabled=True)
    b = build_night_ledger(_ledger_slots(), soc_kwh=2.0, floor_kwh=0.0,
                           max_discharge_w=5000.0, peak_limit_w=0.0,
                           capacity_kwh=10.0, house_sink_enabled=True,
                           save_for_dear=NOTHING)
    assert [(s.pack_kept, s.home_batt_kwh) for s in a] == [
        (s.pack_kept, s.home_batt_kwh) for s in b]
    assert [s.start.hour for s in a if s.pack_kept] == [21, 22, 23]


def test_a_new_cut_is_a_new_plan():
    assert _fact().signature() != _fact(spendable=4.0).signature()
    assert _fact().signature() == _fact().signature()
    assert NOTHING.signature() == (None, None, None)
    a = SaveForDear(cut_price=3.0, top_price=4.0, window_end=_at(20))
    b = SaveForDear(cut_price=3.0, top_price=5.0, window_end=_at(20))
    assert a.signature() != b.signature(), "the top price moves the band"


class _Ctl:
    def __init__(self, gap=None):
        self._gap = gap

    def discharge_limit_gap(self, _w):
        return self._gap


def test_the_plan_saves_only_where_every_battery_can_be_held():
    """A battery SEM cannot cap is not held live, so the plan does not save
    it either (``plan_house_sink``, as for the cheap hours)."""
    fact = _fact()
    on = {"battery_house_sink_enabled": True}
    ok = SimpleNamespace(config=on, _save_for_dear=fact,
                         _battery_adapters={"b": _Ctl()})
    assert coord_mod._plan_save_for_dear(ok) is fact
    no_cap = SimpleNamespace(config=on, _save_for_dear=fact,
                             _battery_adapters={"b": _Ctl("no limit entity")})
    assert coord_mod._plan_save_for_dear(no_cap) is NOTHING
    by_hand = SimpleNamespace(config={**on, "battery_mode": "off"},
                              _save_for_dear=fact, _battery_adapters={})
    assert coord_mod._plan_save_for_dear(by_hand) is NOTHING
    assert coord_mod._plan_save_for_dear(SimpleNamespace()) is NOTHING


# ── the real cycle ────────────────────────────────────────────────────────

HOUSE = {
    "solar_production_sensor": "sensor.solar",
    "grid_power_sensor": "sensor.grid",
    "battery_power_sensor": "sensor.batt",
    "battery_soc_sensor": "sensor.soc",
    "battery_capacity_kwh": 5.0, "battery_reserve_soc": 20,
    "battery_discharge_control_entity": "number.batt_discharge",
    "battery_max_discharge_power": 5000,
    "tariff_mode": "dynamic", "dynamic_tariff_entity": "sensor.price",
    "currency": "SEK", "update_interval": 60,
}

#: a full day of hourly prices: the night low, 3 at 08:00, 5 at 17:00
DAY_PRICES = [1.0] * 6 + [2.6, 2.8, 3.0, 3.0, 2.8, 2.8, 2.8, 2.8, 3.0, 3.5,
                          4.0, 5.0, 4.5, 3.5, 3.0, 2.9, 2.8, 2.7]


def _price_state(now, minutes=60, tomorrow=False):
    """The price entity: today's curve in ``minutes`` steps (and tomorrow's,
    the same prices again)."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    step, per_hour = timedelta(minutes=minutes), 60 // minutes

    def _raw(start):
        return [{"start": (start + i * step).isoformat(),
                 "end": (start + (i + 1) * step).isoformat(),
                 "value": DAY_PRICES[i // per_hour]}
                for i in range(24 * per_hour)]
    attrs = {"raw_today": _raw(day), "unit_of_measurement": "SEK/kWh"}
    if tomorrow:
        attrs["raw_tomorrow"] = _raw(day + timedelta(days=1))
    return (DAY_PRICES[now.hour], attrs)


class _Day:
    """The real cycle on the report's day: a 5 kWh battery at 40 % over a
    20 % reserve (1 kWh to spend), no sun. The house's profile has learned
    750 W for every hour; half of it is counted, so 1 kWh reaches 17:00,
    18:00 and part of 16:00."""

    def __init__(self, clock, monkeypatch, *, sink, observer=False, soc=40,
                 cap=5.0, learned=750.0, minutes=60, tomorrow=False, **config):
        self.clock = clock
        self.price = lambda: _price_state(
            coord_mod.dt_util.now(), minutes, tomorrow)
        self.rig = CycleRig(
            config={**HOUSE, "battery_house_sink_enabled": sink,
                    "battery_capacity_kwh": cap, "observer_mode": observer,
                    **config},
            states={"sensor.solar": 0, "sensor.grid": -500, "sensor.batt": 0,
                    "sensor.soc": soc, "number.batt_discharge": 5000,
                    "sensor.price": self.price()})
        self.c = self.rig.coord
        if learned is not None:
            monkeypatch.setattr(
                self.c._predictor, "predict_consumption_24h",
                lambda from_dt: [learned] * 24)
        # how often the slots are gathered, and what the tariff is asked
        self.asked = {"gather": 0, "get_price_at": 0, "get_price_level_at": 0,
                      "get_tariff_data": 0}
        self.counting = False
        gather = SEMCoordinator._coming_price_slots

        def _gather(coord, now):
            self.asked["gather"] += 1
            self.counting = True
            try:
                return gather(coord, now)
            finally:
                self.counting = False
        monkeypatch.setattr(SEMCoordinator, "_coming_price_slots", _gather)
        prov = self.c._tariff_provider
        def _counted(name, fn):
            def _count(*a, **kw):
                if self.counting:
                    self.asked[name] += 1
                return fn(*a, **kw)
            return _count
        for name in ("get_price_at", "get_price_level_at", "get_tariff_data"):
            monkeypatch.setattr(prov, name, _counted(name, getattr(prov, name)))
        # a dark day: the forecast is read and says no sun
        self.forecast = SimpleNamespace(
            available=True, last_update=None, forecast_today_kwh=0.0,
            forecast_remaining_today_kwh=0.0, forecast_tomorrow_kwh=0.0)
        monkeypatch.setattr(coord_mod, "available_forecast",
                            lambda owner, now=None: self.forecast)

    async def at(self, hour, minute=0, ticks=3):
        self.clock.move_to(T0.replace(hour=hour, minute=minute))
        self.rig.hass.states.set("sensor.price", self.price())
        out = None
        for _ in range(ticks):
            out = await self.rig.tick()
            self.clock.tick(60)
        return out

    def decision(self):
        return next(iter((self.c._last_battery_decisions or {}).values()), {})

    def limit_writes(self):
        return [d.get("value") for dom, svc, d in self.rig.calls
                if dom == "number" and d.get("entity_id") == "number.batt_discharge"]


@pytest.fixture
def day(monkeypatch):
    with freezegun.freeze_time(T0) as clock:
        yield lambda **kw: _Day(clock, monkeypatch, **kw)


async def test_the_real_cycle_holds_at_eight_and_releases_at_five(day):
    d = day(sink=True)
    out = await d.at(8)
    house = out["sink_verdicts"]["house"]
    assert house["state"] == "held", house
    assert house["code"] == "battery_saved_for_dearer"
    assert datetime.fromisoformat(house["until"]) == _at(16)
    assert (d.c._save_for_dear.cut_price, d.c._save_for_dear.top_price) == (4.0, 5.0)
    assert d.decision()["intent"] == "limit_discharge", d.decision()
    assert d.limit_writes() == [0.0], "one write, not one per cycle"
    d.rig.hass.states.set("number.batt_discharge", 0)     # the inverter took it

    for hour in (10, 14):                                  # 2.8 and 3.0: saved
        out = await d.at(hour)
        assert out["sink_verdicts"]["house"]["code"] == "battery_saved_for_dearer"
        assert d.decision()["intent"] == "limit_discharge"
    assert d.limit_writes() == [0.0]

    out = await d.at(17)
    assert out["sink_verdicts"]["house"]["state"] == "open"
    assert d.decision()["intent"] == "normal"
    assert d.limit_writes()[-1] == 5000.0, (
        "the 0 W limit is taken back in the dearest hour")


async def test_the_real_cycle_with_the_switch_off_is_as_before(day):
    """Switch off: nothing is read, the verdict and the commands are the
    ones the cycle gave before."""
    d = day(sink=False)
    for hour in (8, 17):
        out = await d.at(hour)
        house = out["sink_verdicts"]["house"]
        assert house["state"] == "open" and "code" not in house
        assert d.c._save_for_dear is NOTHING
    assert 0 not in d.limit_writes()
    assert d.c._save_for_dear_tracker.standing(coord_mod.dt_util.now()) is None


async def test_an_ample_battery_is_not_held(day):
    """40 kWh at 100 %: 32 kWh above the reserve cover the 12 kWh day."""
    d = day(sink=True, soc=100, cap=40.0)
    out = await d.at(8)
    assert out["sink_verdicts"]["house"]["state"] == "open"
    assert d.c._save_for_dear is NOTHING
    assert d.c._save_for_dear_tracker.standing(coord_mod.dt_util.now()) is NOTHING


async def test_an_unread_level_decides_nothing(day):
    d = day(sink=True, soc="unavailable")
    out = await d.at(8)
    assert out["sink_verdicts"]["house"]["state"] == "open"
    assert d.c._save_for_dear is NOTHING


async def test_no_forecast_in_daylight_decides_nothing(day):
    d = day(sink=True)
    d.forecast = None
    out = await d.at(10)
    assert out["sink_verdicts"]["house"]["state"] == "open"


async def test_watch_only_shows_the_hold_every_cycle(day):
    """Observer mode commands nothing; the hold it would set is on the
    roster in every cycle, not only the first."""
    d = day(sink=True, observer=True)
    await d.at(8)            # the first level after a start counts once repeated
    for minute in (5, 6, 7):
        out = await d.at(8, minute, ticks=1)
        assert out["sink_verdicts"]["house"]["code"] == "battery_saved_for_dearer"
        would = d.c._surplus_controller.observer_decisions["battery:primary"]
        assert would["action"] == "limit_discharge" and would["power_w"] == 0.0
        assert would["reason_code"] == "battery_saved_for_dearer"
        # the other half of the watch-only surface: no command is listed as
        # held back for another device, and none was sent
        assert "battery:primary" not in d.c.observer_withheld_commands()
    assert not d.limit_writes(), "watch-only writes nothing"
    out = await d.at(17, ticks=1)
    would = d.c._surplus_controller.observer_decisions["battery:primary"]
    assert would["action"] != "limit_discharge", "the roster follows the release"


def test_a_two_rate_tariff_is_left_to_its_own_hold(monkeypatch):
    """A tariff with a rate word of its own (two rates, a calendar) is the
    #1362 hold's: this rule reads nothing there."""
    from custom_components.solar_energy_management.coordinator import dear_hold
    monkeypatch.setattr(dear_hold, "_has_rate_word", lambda view: True)
    seen = []
    fake = SimpleNamespace(
        config={"battery_house_sink_enabled": True}, _tariff_provider=object(),
        _peak_hold_pack_soc=lambda p: seen.append("soc") or 60.0,
        battery_capacity_kwh=5.0)
    assert SEMCoordinator._track_save_for_dear(fake, None) is NOTHING
    assert not seen, "nothing was read"
    monkeypatch.setattr(dear_hold, "_has_rate_word", lambda view: False)
    SEMCoordinator._track_save_for_dear(fake, None)
    assert seen, "a dynamic tariff is read"


# ── review round 1 ────────────────────────────────────────────────────────
# 1. the hold must still pay when the forecast is wrong

import itertools  # noqa: E402
import random  # noqa: E402
import statistics  # noqa: E402

SIM0 = datetime(2026, 12, 26, 17, 0, tzinfo=TZ)


def _sim_day(seed, house_factor, sun_shift_h, cap=5.0, floor=0.5):
    """One day, hourly, decided again in every slot from the REAL level.
    The forecast is fixed; the house really draws ``house_factor`` times
    it and the sun really comes ``sun_shift_h`` hours later (negative:
    earlier). Returns the import cost under the old rule and the new one,
    each less the worth of what is left in the battery at the mean price."""
    r = random.Random(seed)
    n, hour = 24, timedelta(hours=1)
    prices = [round(r.uniform(5, 40), 1) for _ in range(n)]
    for i in range(n):
        if 18 <= (17 + i) % 24 < 21:
            prices[i] += 20                          # the evening's dear hours
    q = sorted(prices)[n // 4]
    cheap = [p <= q for p in prices]                 # the tariff's cheap level
    house = [0.3 + 0.5 * r.random() for _ in range(n)]
    sun = []
    for i in range(n):
        h = (17 + i) % 24
        sun.append(max(0.0, 1 - abs(h - 12) / 4) * r.uniform(0.8, 1.2) * 3
                   if 8 <= h <= 16 else 0.0)

    def real_sun(i):
        j = i - sun_shift_h
        return sun[j] if 0 <= j < n else 0.0

    mean = statistics.mean(prices)
    out = {}
    for rule in ("old", "new"):
        e = min(cap, cap * (seed % 3 + 1) / 4 + floor)
        cost = 0.0
        for i in range(n):
            held = cheap[i]
            if rule == "new" and not held:
                slots = [PriceSlot(SIM0 + j * hour, SIM0 + (j + 1) * hour,
                                   prices[j], house[j], sun[j], cheap[j])
                         for j in range(i, n)]
                held = decide(now=SIM0 + i * hour, slots=slots,
                              spendable_kwh=max(0.0, e - floor)).saves(
                    prices[i], SIM0 + i * hour)
            net = real_sun(i) - house[i] * house_factor
            if net >= 0:
                e += min(net, cap - e)
            elif held:
                cost += prices[i] * -net
            else:
                use = min(-net, max(0.0, e - floor))
                e -= use
                cost += prices[i] * (-net - use)
        out[rule] = cost - e * mean
    return out["new"] - out["old"]


#: a rounding of the float sums, in price units × kWh over one day
SIM_TOLERANCE = 0.01


@pytest.mark.parametrize("house_factor", [0.5, 1.0, 1.5])
@pytest.mark.parametrize("sun_shift_h", [0, 2])
def test_a_wrong_house_forecast_never_costs_more_than_the_old_rule(
        house_factor, sun_shift_h):
    """200 days. The house really uses half, all, or one and a half times
    what is expected; the sun is on time or two hours late. The new rule
    never pays more than the old one, and on average pays less.

    Measured (mean / worst day, new minus old): house 50 %: −2.86 / 0.00;
    100 %: −6.72 / 0.00; 150 %: −7.77 / 0.00. The same with late sun.
    Before ``NEED_TRUST`` the 50 % house lost on 137 of 200 days."""
    deltas = [_sim_day(seed, house_factor, sun_shift_h) for seed in range(200)]
    assert max(deltas) <= SIM_TOLERANCE, max(deltas)
    assert statistics.mean(deltas) < -2.0


@pytest.mark.parametrize("house_factor,worse_days,worst", [
    (0.5, 44, 17.4), (1.0, 10, 17.9), (1.5, 5, 6.7)])
def test_sun_two_hours_early_can_still_lose_and_this_is_how_much(
        house_factor, worse_days, worst):
    """NOT fixed, pinned so it cannot grow unseen: when the sun comes two
    hours before its forecast, a morning hour was held for nothing and the
    battery is full when the sun arrives. Of 200 days the new rule pays
    more than the old on 44 (house 50 %), 10 (100 %) and 5 (150 %), by at
    most 17.4 / 17.8 / 6.7; the mean over all days is still below zero."""
    deltas = [_sim_day(seed, house_factor, -2) for seed in range(200)]
    assert sum(d > 0.5 for d in deltas) <= worse_days
    assert max(deltas) <= worst
    assert statistics.mean(deltas) < 0.0


# 4. against the best possible hold (brute force), exact forecast

def _static_cost(prices, needs, cheap, energy, held):
    cost, e = 0.0, energy
    for p, n, c, h in zip(prices, needs, cheap, held, strict=True):
        if c:
            continue                   # the old rule's hour: the same for all
        if h:
            cost += p * n
            continue
        use = min(e, n)
        e -= use
        cost += p * (n - use)
    return cost


def _oracle_case(seed):
    r = random.Random(seed)
    step = r.choice([60, 15])
    n = r.randint(2, 9)
    pool = [round(r.uniform(-5, 40), 1) for _ in range(4)]
    prices = [r.choice(pool) if r.random() < .6 else round(r.uniform(-5, 40), 1)
              for _ in range(n)]
    needs = [0.0 if r.random() < .1 else round(r.uniform(.2, 3) * step / 60, 2)
             for _ in range(n)]
    cheap = [r.random() < .2 for _ in range(n)]
    energy = round(r.uniform(0, sum(needs) * 1.1), 2)
    d = timedelta(minutes=step)
    slots = [PriceSlot(SIM0 + i * d, SIM0 + (i + 1) * d, prices[i], needs[i],
                       0.0, cheap[i]) for i in range(n)]
    f = decide(now=SIM0 + timedelta(minutes=r.randint(0, step - 1)),
               slots=slots, spendable_kwh=energy)
    held = [f.saves(prices[i], slots[i].start) for i in range(n)]
    old = _static_cost(prices, needs, cheap, energy, [False] * n)
    new = _static_cost(prices, needs, cheap, energy, held)
    best = min(_static_cost(prices, needs, cheap, energy, h)
               for h in itertools.product([False, True], repeat=n))
    return old, new, best


def test_never_worse_than_the_old_rule_and_how_far_from_the_best():
    """600 random cases with an exact forecast, against every possible set
    of held hours. The rule is never worse than spending in time order.
    It is cautious (it counts half the need), so it stays short of the
    best. Measured: better than the old rule in 69 of 600 cases; it wins
    14.4 % of what the best hold wins over the old rule (713.6 of 4956.1);
    mean distance from the best 7.07 per case (old rule: 8.26). Counting
    the whole need instead of half wins 61 %, and is what lost money
    when the house used less than expected."""
    rows = [_oracle_case(seed) for seed in range(600)]
    assert all(new <= old + 1e-6 for old, new, _ in rows)
    assert all(best <= new + 1e-6 for _, new, best in rows)
    better = sum(new < old - 1e-6 for old, new, _ in rows)
    won = sum(old - new for old, new, _ in rows)
    could = sum(old - best for old, _, best in rows)
    assert better >= 60, better
    assert 0.12 <= won / could <= 1.0, won / could


# 2. the peak hold answers first

from .test_970_keep_for_the_peak import _view as _battery_view  # noqa: E402

PEAK = dict(peak_hold_enabled=True, peak_hold_target_w=4000.0,
            peak_allowance_known=True, peak_hold_release_soc=75.0)


@pytest.mark.parametrize("level", ["normal", "expensive", "cheap", "flat", ""])
@pytest.mark.parametrize("pack_soc", [30.0, 90.0, None])
@pytest.mark.parametrize("sun_refills", [True, False, None])
@pytest.mark.parametrize("allowance", [True, False])
def test_with_the_peak_hold_on_the_verdict_is_develops(level, pack_soc,
                                                       sun_refills, allowance):
    """"Keep the battery for the peak limit" on: state, code, params, reason
    and end are what they are without the new fact, in every case."""
    kw = {**PEAK, "pack_soc": pack_soc, "sun_refills_pack": sun_refills,
          "peak_allowance_known": allowance}
    with_fact, without = _verdict(level, **kw), _verdict(level, fact=NOTHING, **kw)
    assert with_fact == without
    assert (with_fact.reason_code, with_fact.reason_params, with_fact.reason,
            with_fact.until) == (without.reason_code, without.reason_params,
                                 without.reason, without.until)
    assert with_fact.reason_code != RC.BATTERY_SAVED_FOR_DEARER


def test_the_peak_hold_keeps_its_code_and_its_guards():
    v = _verdict("normal", pack_soc=30.0, sun_refills_pack=False, **PEAK)
    assert v.state == HELD and v.reason_code == RC.BATTERY_PEAK_HOLD
    assert v.reason_params == {"peak_hold": "held", "target_w": 4000.0}


def test_with_the_peak_hold_on_nothing_is_read_and_the_plan_saves_nothing():
    seen = []
    fake = SimpleNamespace(
        config={"battery_house_sink_enabled": True,
                "battery_peak_hold_enabled": True},
        _tariff_provider=object(), battery_capacity_kwh=5.0,
        _peak_hold_pack_soc=lambda p: seen.append("soc") or 60.0)
    assert SEMCoordinator._track_save_for_dear(fake, None) is NOTHING
    assert not seen
    ledger = build_night_ledger(
        _ledger_slots(), soc_kwh=2.0, floor_kwh=0.0, max_discharge_w=5000.0,
        peak_limit_w=0.0, capacity_kwh=10.0, house_sink_enabled=True,
        save_for_dear=_fact(),
        peak_hold={"target_w": None, "pack_soc": 20.0, "release_soc": 75.0,
                   "sun_refills_pack": False, "released": False})
    assert [s.start.hour for s in ledger if s.pack_kept] == [21, 22, 23]


# (b) "keep full until the cheap hours end" keeps its holds

@pytest.mark.parametrize("level", ["normal", "expensive", "cheap", "very_cheap",
                                   "negative", "flat", ""])
@pytest.mark.parametrize("sink", [True, False])
def test_keep_full_holds_are_develops(level, sink):
    with_fact = _verdict(level, sink=sink, keep_full=True)
    without = _verdict(level, sink=sink, keep_full=True, fact=NOTHING)
    if without.state == HELD or not sink:
        assert with_fact == without
        assert (with_fact.reason_code, with_fact.reason, with_fact.until) == (
            without.reason_code, without.reason, without.until)
    else:
        assert with_fact.reason_code == RC.BATTERY_SAVED_FOR_DEARER


# (c) a saved hour only limits the discharge to the house

def _saved():
    v = _verdict()
    assert v.reason_code == RC.BATTERY_SAVED_FOR_DEARER
    return v


def test_a_saved_hour_is_a_zero_watt_limit_with_its_own_code():
    from custom_components.solar_energy_management.coordinator.charger_types import (
        BatteryIntent,
    )
    from custom_components.solar_energy_management.coordinator.decide_battery import (
        decide_battery,
    )
    d = decide_battery(_battery_view(home_w=1000.0, solar_w=0.0, soc=30.0,
                                     allowed_w=None, verdict=_saved()))
    assert d.intent is BatteryIntent.LIMIT_DISCHARGE and d.discharge_limit_w == 0.0
    assert d.reason_code == RC.BATTERY_SAVED_FOR_DEARER


def test_a_planned_grid_charge_still_runs_in_a_saved_hour():
    import dataclasses

    from custom_components.solar_energy_management.coordinator.charger_types import (
        BatteryIntent,
    )
    from custom_components.solar_energy_management.coordinator.decide_battery import (
        decide_battery,
    )
    sched = SimpleNamespace(state="scheduled", charge_power_w=3000.0,
                            price_forced=False, target_soc=80.0, duration_min=60)
    view = dataclasses.replace(
        _battery_view(home_w=1000.0, solar_w=0.0, soc=30.0, allowed_w=None,
                      verdict=_saved(), sched=sched),
        plan_gate=SimpleNamespace(covered=True, in_block=True,
                                  block_power_w=3000.0))
    d = decide_battery(view)
    assert d.intent is BatteryIntent.FORCE_CHARGE
    assert d.reason_code == RC.BATTERY_PLAN_CHARGE
    same = decide_battery(dataclasses.replace(view, sink_verdicts={}))
    assert (same.intent, same.charge_power_w) == (d.intent, d.charge_power_w)


def test_the_battery_still_feeds_the_car_in_its_morning_window():
    """The window the user opened for the car comes before the hold."""
    from custom_components.solar_energy_management.coordinator.charger_types import (
        BatteryIntent,
    )
    from custom_components.solar_energy_management.coordinator.decide_battery import (
        decide_battery,
    )
    d = decide_battery(_battery_view(home_w=1000.0, solar_w=0.0, soc=80.0,
                                     allowed_w=None, verdict=_saved(),
                                     ev=True, window=True))
    assert d.intent is BatteryIntent.NORMAL
    assert d.reason_code == RC.BATTERY_FEEDS_CAR


# 3. a house profile that has not learned the hour is "unknown"

class _Profile:
    def __init__(self, hourly):
        self.hourly, self.asked = hourly, []

    def predict_consumption_24h(self, from_dt):
        self.asked.append(from_dt)
        return list(self.hourly)


def test_only_a_learned_hour_has_a_house_draw():
    now = _at(8, 40)
    learned = SEMCoordinator._learned_home_w_at(
        SimpleNamespace(_predictor=_Profile([600.0, 0.0] + [500.0] * 22)), now)
    assert learned(_at(8, 40)) == 600.0, "the hour in progress"
    assert learned(_at(9)) is None, "a 0 W hour is a gap, not a dark house"
    assert learned(_at(10)) == 500.0
    assert learned(_at(9) + timedelta(days=1)) is None, "the gap again, tomorrow"
    assert learned(_at(8) + timedelta(days=2)) is None, "past the two days asked"
    for empty in (SimpleNamespace(), SimpleNamespace(_predictor=_Profile([]))):
        assert SEMCoordinator._learned_home_w_at(empty, now)(_at(9)) is None


async def test_a_house_with_no_learned_profile_is_not_held(day):
    """The flat estimate from the settings is a guess: nothing is saved on
    it. With the profile learned, the same morning is held."""
    d = day(sink=True, learned=None)
    out = await d.at(8)
    assert out["sink_verdicts"]["house"]["state"] == "open"
    assert d.c._save_for_dear is NOTHING
    slots = d.c._coming_price_slots(coord_mod.dt_util.now())
    assert slots and all(s.house_kwh is None for s in slots)
    assert all(s.price is not None and s.sun_kwh == 0.0 for s in slots)


# 5. what a cycle costs

async def test_the_slots_are_read_in_one_pass_and_once_per_price_slot(day):
    """Two days of quarter-hour prices (160 slots ahead at 08:00). The
    tariff is not asked per slot, and inside one price slot the slots are
    gathered once."""
    d = day(sink=True, minutes=15, tomorrow=True)
    await d.at(8, ticks=10)
    assert d.c._save_for_dear.cut_price is not None
    assert d.asked["gather"] == 1, d.asked
    assert d.asked["get_price_at"] == 0 and d.asked["get_price_level_at"] == 0
    assert d.asked["get_tariff_data"] <= 2, d.asked
    await d.at(8, 15, ticks=5)                    # the next quarter hour
    assert d.asked["gather"] == 2, d.asked


async def test_one_pass_reads_what_the_two_questions_read(day):
    from custom_components.solar_energy_management.coordinator.price_view import (
        PriceView,
    )
    d = day(sink=True, minutes=15, tomorrow=True, grid_import_surcharge=0.37)
    await d.at(8)
    prov = d.c._tariff_provider
    rows = PriceView(prov).coming_slots()
    assert len(rows) == 160
    for ts, price, cheap in rows:
        assert price == pytest.approx(prov.get_price_at(ts))
        assert cheap == PriceView(prov).cheap_at(ts)
    assert any(c for _, _, c in rows) and not all(c for _, _, c in rows)
    assert PriceView(object()).coming_slots() == []


async def test_after_could_not_ask_the_slots_wait_five_minutes(day):
    """No forecast by day: nothing can be decided. The slots are gathered
    once, then not again for five minutes."""
    d = day(sink=True)
    d.forecast = None
    await d.at(10, ticks=4)                       # 10:00 – 10:03
    assert d.asked["gather"] == 1, d.asked
    assert d.c._save_for_dear is NOTHING
    await d.at(10, 4, ticks=1)
    assert d.asked["gather"] == 1
    await d.at(10, 8, ticks=1)
    assert d.asked["gather"] == 2, "five minutes on it asks again"
    d.forecast = SimpleNamespace(
        available=True, last_update=None, forecast_today_kwh=0.0,
        forecast_remaining_today_kwh=0.0, forecast_tomorrow_kwh=0.0)
    out = await d.at(10, 14, ticks=1)
    assert d.asked["gather"] == 3
    assert out["sink_verdicts"]["house"]["code"] == "battery_saved_for_dearer"


async def test_an_unread_level_gathers_nothing(day):
    d = day(sink=True, soc="unavailable")
    await d.at(8, ticks=5)
    assert d.asked["gather"] == 0


# (a) the real plan assembly, sun slots included

from unittest.mock import MagicMock  # noqa: E402

from custom_components.solar_energy_management.coordinator import (  # noqa: E402
    energy_planner as planner_mod,
)

from .test_638_shadow_mode import (  # noqa: E402, F401 — fixtures come along
    _DayCapableTime, _fake_self, _power, _scheduler, freeze_targets,
)


def _real_plan_ledger(monkeypatch, fact, hour=14):
    """Tonight's plan through ``_shadow_energy_plan`` at 14:00 on a sunny
    day (20 kWh still to come over a 400 W house): the walked ledger."""
    fake = _fake_self()
    fake.time_manager = _DayCapableTime()
    fake._forecast_reader = SimpleNamespace(forecast_data=SimpleNamespace(
        available=True, forecast_remaining_today_kwh=20.0))
    fake.config["battery_house_sink_enabled"] = True
    fake._save_for_dear = fact
    fixed = datetime(2026, 7, 29, hour, 0, tzinfo=TZ)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: fixed)
    seen = {}
    real = planner_mod.build_night_ledger

    def _capture(*a, **kw):
        seen["fact"] = kw.get("save_for_dear")
        seen["ledger"] = real(*a, **kw)
        return seen["ledger"]
    monkeypatch.setattr(planner_mod, "build_night_ledger", _capture)
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(), energy=MagicMock(), power=_power())
    return fake, seen


@pytest.mark.parametrize("cut,top,kept", [(0.20, 0.30, False), (0.50, 1.00, True)])
def test_the_real_plan_asks_sun_slots_with_the_grid_price(
        monkeypatch, freeze_targets, cut, top, kept):
    """The plan's own slots, sun hours among them. A sun slot's ``price`` is
    what the sun earns (0.075); the grid costs 0.28 there. With a cut of
    0.20 the grid price is above it (not saved) though 0.075 is below; with
    a cut of 0.50 every hour is saved. Each slot: plan == live."""
    fact = SaveForDear(cut_price=cut, top_price=top,
                       window_end=datetime(2026, 7, 30, 7, 0, tzinfo=TZ))
    fake, seen = _real_plan_ledger(monkeypatch, fact)
    assert seen["fact"] is fact, "the plan walks with the cycle's fact"
    ledger = seen["ledger"]
    sun = [s for s in ledger if s.cap_override_w is not None]
    dark = [s for s in ledger if s.cap_override_w is None]
    assert sun and dark, "the harness made no sun slots"
    for s in ledger:
        grid = fake._tariff_provider.get_price_at(s.start)
        live = fact.saves(grid, s.start)
        assert s.pack_kept == live, (s.start, s.price, grid)
    assert all(s.pack_kept == kept for s in sun), "the sun slots follow the grid price"
    assert all(s.price == pytest.approx(0.075) and s.import_price == pytest.approx(0.28)
               for s in sun)
    assert fact.saves(0.075, sun[0].start), "asked with the wrong price it differs"
