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
    NOTHING,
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


def _slots(prices=PRICES, house=0.5, sun=None, cheap=(), minutes=60):
    """Hourly slots from a price table. ``sun``: hour → kWh (else 0)."""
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
    """2 kWh above the reserve, 16 hours of 0.5 kWh ahead: the four dearest
    hours (17, 18, 16, and 15 or 19) get it. 08:00 at 3 waits."""
    f = _fact()
    assert f.cut_price == 3.5
    assert f.saves(3.0, _at(8)), "08:00 at 3: the house buys"
    assert not f.saves(5.0, _at(17)), "17:00 at 5: the battery feeds the house"
    assert not f.saves(4.0, _at(16)) and not f.saves(4.5, _at(18))
    assert f.dearer_from == _at(15), "the first hour at the cut price"
    assert f.window_end == _at(23) + timedelta(hours=1)


def test_an_ample_battery_saves_nothing():
    """16 hours × 0.5 kWh = 8 kWh: a battery with 8 kWh covers them all."""
    assert _fact(spendable=8.0) is NOTHING
    assert _fact(spendable=20.0) is NOTHING
    assert not NOTHING.saves(0.01, _at(8))


def test_an_empty_battery_saves_nothing():
    assert _fact(spendable=0.0) is NOTHING


def test_the_sun_ends_the_window():
    """From 11:00 the sun covers the house and refills the battery: only
    08:00–11:00 count, and 2 kWh covers those 1.5 kWh."""
    sun = {11: 0.9, 12: 1.2}
    assert _fact(sun=sun) is NOTHING
    # a smaller battery: the window still ends at 11:00, the evening's 5 is
    # behind the refill and does not count
    f = _fact(spendable=1.0, sun=sun)
    assert f.window_end == _at(11)
    assert f.cut_price == 3.0, "08:00 and 09:00 at 3 take the 1 kWh"
    assert f.saves(2.8, _at(10))
    assert not f.saves(2.8, _at(12)), "after the refill nothing is saved"


def test_weak_sun_lowers_the_need_but_does_not_end_the_window():
    """0.3 kWh of sun under a 0.5 kWh house: the hour asks 0.2 kWh."""
    six = {h: 3.0 + h / 10.0 for h in range(8, 14)}        # dearest last
    full = decide(now=T0, slots=_slots(six), spendable_kwh=1.0)
    weak = decide(now=T0, slots=_slots(six, sun={13: 0.3, 12: 0.3}),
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


def test_a_price_just_under_the_cut_is_not_saved():
    cut = SaveForDear(cut_price=4.0, window_end=_at(20))
    assert not cut.saves(4.0 * (1 - SAVE_PRICE_BAND) + 0.001, _at(9))
    assert cut.saves(4.0 * (1 - SAVE_PRICE_BAND) - 0.001, _at(9))
    assert not cut.saves(1.0, _at(20)), "the window has ended"
    assert not cut.saves(None, _at(9)) and not cut.saves(1.0, None)
    # a negative cut: the band still lies below it
    neg = SaveForDear(cut_price=-1.0, window_end=_at(20))
    assert not neg.saves(-1.02, _at(9)) and neg.saves(-1.2, _at(9))


def test_quarter_hour_prices():
    """15-minute slots: 0.125 kWh each. 1 kWh reaches the eight dearest."""
    prices = {8 + i / 4: 3.0 for i in range(8)}             # 08:00–10:00 at 3
    prices.update({10 + i / 4: 5.0 for i in range(4)})      # 10:00–11:00 at 5
    prices.update({11 + i / 4: 4.0 for i in range(8)})      # 11:00–13:00 at 4
    slots = _slots(prices, house=0.125, minutes=15)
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
])
def test_an_unknown_input_saves_nothing(slots, spendable, why):
    assert decide(now=T0, slots=slots, spendable_kwh=spendable) is NOTHING, why
    t = SaveForDearTracker()
    assert t.update(now=T0, enabled=True, slots=slots,
                    spendable_kwh=spendable) is NOTHING, why
    assert t.standing(T0) is None, "nothing was decided: the next cycle asks again"


def test_an_unknown_behind_the_refill_does_not_matter():
    """The sun covers the house at 11:00; a price missing at 20:00 is behind
    the window."""
    slots = [s if s.start != _at(11) else PriceSlot(**{**s.__dict__, "sun_kwh": 2.0})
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
    assert NOTHING.signature() == (None, None)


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


def _price_state(now):
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    raw = [{"start": (day + timedelta(hours=h)).isoformat(),
            "end": (day + timedelta(hours=h + 1)).isoformat(), "value": p}
           for h, p in enumerate(DAY_PRICES)]
    return (DAY_PRICES[now.hour], {"raw_today": raw, "unit_of_measurement": "SEK/kWh"})


class _Day:
    """The real cycle on the report's day: a 5 kWh battery at 60 % over a
    20 % reserve (2 kWh to spend), no sun. The rig's house has no history,
    so its expected draw is the flat 750 W estimate: 2 kWh reach 17:00,
    18:00 and part of 16:00."""

    def __init__(self, clock, monkeypatch, *, sink, observer=False, soc=60,
                 cap=5.0):
        self.clock = clock
        self.rig = CycleRig(
            config={**HOUSE, "battery_house_sink_enabled": sink,
                    "battery_capacity_kwh": cap, "observer_mode": observer},
            states={"sensor.solar": 0, "sensor.grid": -500, "sensor.batt": 0,
                    "sensor.soc": soc, "number.batt_discharge": 5000,
                    "sensor.price": _price_state(coord_mod.dt_util.now())})
        self.c = self.rig.coord
        # a dark day: the forecast is read and says no sun
        self.forecast = SimpleNamespace(
            available=True, last_update=None, forecast_today_kwh=0.0,
            forecast_remaining_today_kwh=0.0, forecast_tomorrow_kwh=0.0)
        monkeypatch.setattr(coord_mod, "available_forecast",
                            lambda owner, now=None: self.forecast)

    async def at(self, hour, minute=0, ticks=3):
        self.clock.move_to(T0.replace(hour=hour, minute=minute))
        self.rig.hass.states.set(
            "sensor.price", _price_state(coord_mod.dt_util.now()))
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
    assert d.c._save_for_dear.cut_price == 4.0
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
