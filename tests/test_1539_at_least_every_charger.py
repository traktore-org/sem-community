"""(#1539) What the screen shows as "At least" is what SEM does, per charger.

A charger in Sun whose "At least" was never set shows the house's default
(10 kWh). With one charger SEM bought those 10 at night. With a second one
that charges at night, the night gate left the unset charger out: the
screen said 10 and the car got nothing.

The real cycle runs here (``CycleRig``): real devices, the real loop, the
real ``decide()``, the real plan demand and its signature.
"""
from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import freezegun
import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.consts.ev_charge_modes import (
    at_least_kwh,
    mode_allows_night_charging,
)
from custom_components.solar_energy_management.coordinator import actuate as actuate_mod
from custom_components.solar_energy_management.coordinator.ev_night_targets import (
    build_night_target_map,
    night_need_term,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    PriceLevel,
    PricePoint,
    TariffData,
    TariffProvider,
)

from .cycle_rig import CycleRig

SUN, SUN_HELP, SUN_TARIFF = "solar_only", "solar_plus_battery", "min_plus_solar"
UNSET = object()
ROOT = Path(__file__).resolve().parents[1]


def _box(n, at_least=UNSET, mode=SUN, **more):
    cid = f"c{n}"
    c = {"id": cid, "name": cid, "ev_min_current": 6, "ev_max_current": 16,
         "ev_phases": 3, "ev_voltage": 230,
         "ev_current_control_entity": f"number.{cid}_current",
         "ev_connected_sensor": f"binary_sensor.{cid}_connected",
         "ev_power_sensor": f"sensor.{cid}_power",
         "ev_charging_power_sensor": f"sensor.{cid}_power",
         "charge_mode": mode}
    if at_least is not UNSET:
        c["daily_ev_target"] = at_least
    c.update(more)
    return c


def _rig(*boxes, away=(), house=10, night=True, **more):
    states = {"sensor.solar": 0, "sensor.batt": 0, "sensor.soc": 50,
              "sensor.grid": -500}
    for c in boxes:
        cid = c["id"]
        states[f"binary_sensor.{cid}_connected"] = "off" if cid in away else "on"
        states[f"number.{cid}_current"] = 0
        states[f"sensor.{cid}_power"] = 0
    config = {"solar_production_sensor": "sensor.solar",
              "grid_power_sensor": "sensor.grid",
              "battery_power_sensor": "sensor.batt",
              "battery_soc_sensor": "sensor.soc",
              "battery_capacity_kwh": 15.0, "battery_reserve_soc": 20}
    if house is not None:
        config["daily_ev_target"] = house
    config.update(more)
    config = {k: v for k, v in config.items() if v is not None}
    rig = CycleRig(config=config, chargers=boxes, states=states)
    if night is not None:      # None: the real night clock
        rig.coord.time_manager.is_night_mode = lambda: night
    rig.coord._sensor_reader._last_valid_soc = 50.0
    return rig


def _night(rig, monkeypatch, cycles=3):
    """Run night cycles: ``{charger: last intent that reached it}``."""
    sent = {}
    real = actuate_mod.actuate

    async def _spy(decision, *args, **kwargs):
        sent[decision.charger_id] = decision.intent.value
        return await real(decision, *args, **kwargs)

    monkeypatch.setattr(actuate_mod, "actuate", _spy)

    async def _go():
        for _ in range(cycles):
            await rig.tick()

    asyncio.run(_go())
    return sent


def _shown(rig, cid):
    """The number on the screen, from the real number platform."""
    from custom_components.solar_energy_management import number
    chargers = [dict(c) for c in rig.coord.config["ev_chargers"]]
    entry = SimpleNamespace(
        entry_id="e", runtime_data=rig.coord,
        data={k: v for k, v in rig.saved.items() if k != "ev_chargers"},
        options={"ev_chargers": chargers})
    built = []
    asyncio.run(number.async_setup_entry(MagicMock(), entry, built.extend))
    return next(e._attr_native_value for e in built
                if e.entity_description.key == f"charger_{cid}_daily_ev_target")


CHARGE, IDLE = "charge_at_amps", "idle"


@pytest.mark.parametrize("mode", [SUN, SUN_HELP])
@pytest.mark.parametrize("first", [SUN, SUN_TARIFF])
def test_the_reported_case(first, mode, monkeypatch):
    """The first charger charges at night; the second was never set. Its
    screen says 10 kWh, so it gets 10 kWh, not the first one's 20."""
    rig = _rig(_box(1, 20, first), _box(2, mode=mode))
    assert _night(rig, monkeypatch) == {"c1": CHARGE, "c2": CHARGE}
    assert build_night_target_map(rig.coord, MagicMock(daily_ev=0.0)) == {
        "c1": 20.0, "c2": 10.0}


@pytest.mark.parametrize("boxes, want", [
    ((UNSET,), (CHARGE,)),
    ((0,), (IDLE,)),
    ((5,), (CHARGE,)),
    ((UNSET, UNSET), (CHARGE, CHARGE)),
    ((UNSET, 0), (CHARGE, IDLE)),
    ((UNSET, 5), (CHARGE, CHARGE)),
    ((5, UNSET), (CHARGE, CHARGE)),
    ((0, UNSET), (IDLE, CHARGE)),
    ((5, 0), (CHARGE, IDLE)),
    ((5, UNSET, UNSET), (CHARGE, CHARGE, CHARGE)),
    ((UNSET, 0, 5), (CHARGE, IDLE, CHARGE)),
])
def test_every_charger_does_what_its_number_says(boxes, want, monkeypatch):
    rig = _rig(*(_box(i + 1, v) for i, v in enumerate(boxes)))
    # a wide connection limit, so no charger waits for another's amps
    sent = _night(rig, monkeypatch)
    assert tuple(sent[f"c{i + 1}"] for i in range(len(boxes))) == want


def test_a_charger_in_off_stays_off(monkeypatch):
    sent = _night(_rig(_box(1, 20), _box(2, mode="off")), monkeypatch)
    assert sent["c1"] == CHARGE
    assert sent.get("c2") != CHARGE


def test_a_charger_with_no_car_gets_nothing(monkeypatch):
    sent = _night(_rig(_box(1, 20), _box(2), away=("c2",)), monkeypatch)
    assert sent["c1"] == CHARGE
    assert sent.get("c2") != CHARGE


def test_a_percent_charger_with_no_value_of_its_own_stays_out(monkeypatch):
    """As before (#679): the default of 80 % is not a wish."""
    sent = _night(_rig(_box(1, 20), _box(2, ev_target_type="soc")), monkeypatch)
    assert sent == {"c1": CHARGE, "c2": IDLE}


def test_a_percent_charger_with_its_own_value_charges(monkeypatch):
    sent = _night(_rig(_box(1, 20), _box(2, ev_target_type="soc",
                                         ev_target_soc=60)), monkeypatch)
    assert sent == {"c1": CHARGE, "c2": CHARGE}


# ── the number on the screen is the number SEM uses ───────────────────


@pytest.mark.parametrize("first", [_box(1, 40), _box(1, 0), _box(1, 5),
                                   _box(1, 40, ev_target_type="soc",
                                        ev_target_soc=60)])
@pytest.mark.parametrize("house", [10, 7, None])
def test_the_first_charger_does_not_set_the_second_ones_default(first, house):
    """The first charger's own value was copied over the house's default,
    so a second charger that showed 10 was charged to 40; a first charger
    on % turned the second one into a % charger that showed kWh."""
    rig = _rig(first, _box(2), house=house)
    rig.saved = {} if house is None else {"daily_ev_target": house}
    want = float(house or 10)
    coord, cfg = rig.coord, rig.coord.config["ev_chargers"][1]
    assert _shown(rig, "c2") == want
    energy = MagicMock(daily_ev=0.0)
    assert build_night_target_map(coord, energy)["c2"] == want
    assert coord._calculate_remaining_need(energy, None, cfg, bound="min") == want
    assert night_need_term(coord, "c2", cfg) == ("ev_need", "c2", "kwh", want)


def test_a_value_that_is_no_number_buys_nothing():
    assert at_least_kwh({"daily_ev_target": 10}, {"daily_ev_target": "?"}) == 0.0
    assert not mode_allows_night_charging(
        {"daily_ev_target": 10}, {"charge_mode": SUN, "daily_ev_target": "?"})


# ── the plan ──────────────────────────────────────────────────────────


def _asked(boxes, away=()):
    """The chargers the energy plan's collector books, and the signature."""
    rig = _rig(*boxes, away=away)
    asyncio.run(rig.tick())
    coord = rig.coord
    power = coord._sensor_reader.read_power()
    sig = coord._energy_plan_demand_signature(power)
    return rig, sig


def test_the_signature_sees_the_unset_charger():
    """The plan books this need, so the signature has to watch it (#1509)."""
    _rig_, sig = _asked((_box(1, 20), _box(2)))
    assert ("ev_need", "c2", "kwh", 10.0) in sig
    _rig_, sig = _asked((_box(1, 20), _box(2, 0)))
    assert not [t for t in sig if t[:2] == ("ev_need", "c2")]


def _names_the_setting(tree):
    """Every place code names ``daily_ev_target``, whatever the shape: a
    ``get``, an ``or`` chain, a subscript, ``car_setting(...)``, a key tuple.
    A docstring is one long string, so it does not count."""
    return [n.lineno for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and n.value == "daily_ev_target"]


def test_only_one_place_reads_the_setting():
    """Decision code asks ``at_least_kwh`` and never names the key. Left:
    the two readers in ``ev_charge_modes`` with its key, the range of the
    slider, and the name handed to ``_resolve_target``, which asks too."""
    left = {}
    for folder in ("coordinator", "consts", "devices", "features", "analytics",
                   "tariff", "utils"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            if found := _names_the_setting(ast.parse(path.read_text())):
                left[path.name] = len(found)
    assert left == {"coordinator.py": 2, "ev_charge_modes.py": 3, "bounds.py": 1}


@pytest.mark.parametrize("code", [
    'x = cfg.get("daily_ev_target") or conf.get("daily_ev_target_max")',
    'x = det.car_setting("daily_ev_target", 10)',
    'x = conf["daily_ev_target"]',
    'for k in ("daily_ev_target", "b"):\n    x = conf[k]'])
def test_the_check_sees_every_shape(code):
    assert _names_the_setting(ast.parse(code))


@pytest.mark.parametrize("mode, own, booked", [
    (SUN, UNSET, 10.0), (SUN_HELP, UNSET, 10.0), (SUN, 5, 5.0),
    (SUN, 0, None), ("off", UNSET, None)])
def test_the_night_plan_books_the_amount_on_the_screen(mode, own, booked):
    """The real collector with the real gate and the real need."""
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    from .test_638_shadow_mode import _fake_self, _power, _scheduler
    fake = _fake_self(devices=[])
    base = fake.config["ev_chargers"][0]
    second = {**base, "id": "c2", "charge_mode": mode}
    if own is not UNSET:
        second["daily_ev_target"] = own
    fake.config["ev_chargers"] = [
        {**base, "id": "c1", "charge_mode": SUN, "daily_ev_target": 3}, second]
    fake.config["daily_ev_target"] = 10
    fake._ev_devices = {"c1": object(), "c2": object()}
    fake._night_global_fallback_logged = set()
    fake._charger_daily_kwh = lambda cid, energy: 0.0
    fake._mode_allows_night_charging = (
        lambda cfg: SEMCoordinator._mode_allows_night_charging(fake, cfg))
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(deficit=0.0), energy=MagicMock(), power=_power())
    summary = " ".join(fake._energy_plan_shadow["summary"])
    assert "ev:c1" in summary
    assert ("ev:c2" in summary) is (booked is not None), summary
    if booked is None:
        assert "opted out of the night by mode: c2" in summary
    else:
        assert build_night_target_map(fake, MagicMock())["c2"] == booked


def test_by_day_the_screen_shows_tonights_charge():
    """Before the first night: the day's plan rows of the unset charger are
    those of one set to 10 by hand, and there are some."""
    import freezegun

    def _rows(own):
        with freezegun.freeze_time("2026-06-15 14:00:00+02:00"):
            rig = _rig(_box(1, 20), _box(2, own))
            rig.coord.time_manager.is_night_mode = lambda: False
            res = asyncio.run(rig.tick())
        return [r for r in res["charger_c2_today_plan"] if "ev" in str(r).lower()]

    unset = _rows(UNSET)
    assert unset and unset == _rows(10)
    assert _rows(0) != unset


# ── the plan steers: whole nights through the real cycle ──────────────


class _Prices(TariffProvider):
    """Hourly prices: cheap from 01:00 to 05:00 and at noon."""

    is_flat_import = False

    def __init__(self, cheap=(1, 2, 3, 4, 12)):
        self.cheap = cheap

    def get_price_at(self, when):
        return 0.10 if dt_util.as_local(when).hour in self.cheap else 0.30

    def get_price_level_at(self, when):
        return (PriceLevel.CHEAP if self.get_price_at(when) < 0.2
                else PriceLevel.EXPENSIVE)

    get_rate_level_at = get_price_level_at

    def get_price_level(self):
        return self.get_price_level_at(dt_util.now())

    def get_current_import_rate(self):
        return self.get_price_at(dt_util.now())

    def get_current_export_rate(self):
        return 0.05

    def get_tariff_data(self):
        start = dt_util.now().replace(minute=0, second=0, microsecond=0)
        points = [PricePoint(timestamp=t, price=self.get_price_at(t),
                             level=self.get_price_level_at(t))
                  for t in (start + timedelta(hours=h) for h in range(36))]
        return TariffData(current_import_rate=self.get_current_import_rate(),
                          current_export_rate=0.05,
                          price_level=self.get_price_level(),
                          upcoming_prices=points)


def _run_hours(*boxes, start, hours, plan_on=True, car_a=16, prices=None,
               solar=0, step_s=60):
    """Minute by minute: each car draws what its charger allows (at most
    ``car_a``) and the meter counts it. Returns ``{cid: {hour: kWh}}``."""
    tz = dt_util.DEFAULT_TIME_ZONE
    got = {c["id"]: {} for c in boxes}
    states_seen = {c["id"]: set() for c in boxes}
    with freezegun.freeze_time(datetime(2026, 6, 15, start, tzinfo=tz)) as clock:
        rig = _rig(*boxes, night=None, target_peak_limit=11.0,
                   update_interval=step_s,     # what a car's counter counts by
                   battery_power_sensor=None, battery_soc_sensor=None,
                   battery_capacity_kwh=None, battery_reserve_soc=None)
        coord, st = rig.coord, rig.hass.states
        coord._tariff_provider = prices or _Prices()
        coord._energy_plan_actuation = plan_on
        coord._boot_monotonic = -1e6      # no wait for a forecast (#1503)
        coord._runtimes_restored = True   # no saved runtimes to wait for

        async def _go():
            seen = 0
            for _ in range(int(hours * 3600 / step_s)):
                total = 0
                for c in boxes:
                    amps = min(float(st.get(f"number.{c['id']}_current").state), car_a)
                    w = amps * 690 if amps >= 6 else 0
                    st.set(f"sensor.{c['id']}_power", w)
                    total += w
                    hour = dt_util.now().hour
                    got[c["id"]][hour] = got[c["id"]].get(hour, 0) + w * step_s / 3.6e6
                st.set("sensor.solar", solar)
                st.set("sensor.grid", solar - 500 - total)
                res = await rig.tick()
                for c in boxes:
                    states_seen[c["id"]].add(str(res.get(f"charger_{c['id']}_charging_state")))
                for _d, service, data in rig.calls[seen:]:
                    if service == "set_value":
                        st.set(data["entity_id"], data["value"])
                seen = len(rig.calls)
                clock.tick(step_s)

        asyncio.run(_go())
    return ({cid: {h: round(k, 2) for h, k in by.items() if k > 0}
             for cid, by in got.items()}, states_seen, rig)


DEAR = {23, 0, 5, 6}


@pytest.mark.parametrize("mode", [SUN, "solar_plus_cheap"])
def test_the_plan_holds_an_unset_charger_to_the_cheap_hours(mode):
    """One charger, never set, the plan steers: booked for the cheap hours,
    it waits for them and has its 10 kWh well before 07:00."""
    got, seen, _r = _run_hours(_box(1, mode=mode), start=23, hours=7)
    assert not DEAR & set(got["c1"]), got
    assert 10.0 <= sum(got["c1"].values()) < 11.5
    assert "tariff_waiting_for_cheap" in seen["c1"]


def test_a_car_that_draws_less_still_gets_its_amount():
    got, _s, _r = _run_hours(_box(1), start=23, hours=7, car_a=6)
    assert not DEAR & set(got["c1"]), got
    assert 10.0 <= sum(got["c1"].values()) < 11.0


def test_without_the_plan_steering_it_charges_from_the_start_of_the_night():
    got, _s, _r = _run_hours(_box(1), start=23, hours=3, plan_on=False)
    assert got["c1"].get(23, 0) > 4
    assert 10.0 <= sum(got["c1"].values()) < 11.5


def test_a_second_unset_charger_waits_too_and_gets_its_own_ten():
    got, seen, _r = _run_hours(_box(1, 20), _box(2), start=23, hours=7)
    assert not {23, 0} & (set(got["c1"]) | set(got["c2"])), got
    assert 20.0 <= sum(got["c1"].values()) < 21.5
    assert 10.0 <= sum(got["c2"].values()) < 11.5
    assert "tariff_waiting_for_cheap" in seen["c2"]


@pytest.mark.parametrize("first", [0, 20])
def test_a_cheap_hour_by_day_tops_up_sun_and_tariff_only(first):
    """Noon is cheap. In Sun + tariff the unset charger buys then, whatever
    the first charger is set to; in Sun nothing is bought by day."""
    got, _s, _r = _run_hours(
        _box(1, first, "off"), _box(2, mode="solar_plus_cheap"),
        _box(3, mode=SUN), start=11, hours=2)
    assert got["c1"] == {} and got["c3"] == {}
    assert set(got["c2"]) == {12} and got["c2"][12] > 3


@pytest.mark.parametrize("own, rows", [(0, 0), (UNSET, 1), (12, 1)])
def test_the_time_a_target_is_reached_counts_to_the_real_target(own, rows):
    """Sun charges the car, no "Up to" is set. An own 0 used to read as the
    default here, and the plan strip showed a time for 10 kWh."""
    _g, _s, rig = _run_hours(_box(1, own), start=11, hours=0.25, solar=9000)
    result = rig.results[-1]
    assert result["charger_c1_power"] > 4000
    reached = [r for r in result["charger_c1_today_plan"]
               if "target_reached" in str(r)]
    assert len(reached) == rows, reached


def test_a_car_away_drops_by_its_own_amount():
    """The day's estimate for a car that was away falls back on its "At
    least"; an entry with no id is known by its place."""
    rig = _rig(_box(1, 0), _box(2, 7), _box(3))
    coord, dropped = rig.coord, {}
    coord.config["ev_chargers"][1].pop("id")

    def _car(cid):
        return MagicMock(last_full_timestamp="x", apply_daily_decay=(
            lambda predicted, fallback, factor: dropped.update({cid: fallback})))

    ids = ("c1", "ev_charger_1", "c3")
    coord._ev_taper_detectors = {cid: _car(cid) for cid in ids}
    coord._last_ev_connected_per_charger = {}
    coord._apply_daily_taper_decay(dt_util.now(), MagicMock(ev_connected=False))
    assert dropped == {"c1": 0.0, "ev_charger_1": 7.0, "c3": 10.0}
