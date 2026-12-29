"""(#1509 round 3) The car's need grows after the plan — the plan is made again.

Reported 29.12.2026 (@bekovan, 2.4.0-beta.22, Tesla, 79 kWh pack, 90 % by
06:00, Sun with battery help, a calendar tariff: 0.32 until 21:00, 0.25
after). By day SEM read the car as needing nothing (``target_kwh`` 0.0 in
every decision from 11:02 to 14:41), so the day's plan had no car in it.
At 17:16 the night opened and the car needed 3.2 kWh (86 %). The plan was
not made again, so the night found the car not in the plan, and the car
charged at the dear rate ("deadline floor 7A, remaining 3.2 kWh") until the
reporter set it to Off at 17:20.

The plan is made again only when its ask signature moves. Rounds 1 and 2
put into it what the need is made of (the target, the pack size, whether a
level is read) and left the level out: "it rises while the car charges,
and that is the plan working". A level that reads LOWER than the plan was
made for is not the plan working. A calendar tariff publishes no price
list, so nothing else moved the signature all evening.

Now the signature holds the need itself, read by the collector's own
reader (``build_night_target_map``), and a need that GROWS is news, as a
load's growing deficit already was. A shrinking need (the car charging) and
a need that grows only because the level went dark stay silent.

The stand-in keeps the car apart from its sensor: what the pack holds moves
only when the charger feeds it, and the sensor shows the last level the car
sent. Judged by what the car draws, hour by hour — not by a plan count.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import textwrap
from datetime import datetime, timedelta

import freezegun
import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.coordinator import (
    demand_signature_changed,
)
from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
    EnergyPlanAssemblyMixin,
)
from custom_components.solar_energy_management.tariff.tariff_provider import (
    PriceLevel,
    TariffData,
    TariffProvider,
)

from .cycle_rig import CycleRig

CID = "ev_charger"
SOC = "sensor.car_soc"
PACK = 79.0
SUN_HELP, SUN_TARIFF = "solar_plus_battery", "solar_plus_cheap"


class _Calendar(TariffProvider):
    """The reporter's calendar tariff: dear until 21:00, cheap to 06:00.
    Like ``CalendarTariffProvider`` it publishes no price list, so the
    signature's price term never moves."""

    is_flat_import = False

    def get_price_at(self, when):
        h = dt_util.as_local(when).hour
        return 0.25 if (h >= 21 or h < 6) else 0.32

    def get_price_level_at(self, when):
        return (PriceLevel.CHEAP if self.get_price_at(when) < 0.3
                else PriceLevel.NORMAL)

    get_rate_level_at = get_price_level_at

    def get_price_level(self):
        return self.get_price_level_at(dt_util.now())

    def get_current_import_rate(self):
        return self.get_price_at(dt_util.now())

    def get_current_export_rate(self):
        return 0.02

    def get_tariff_data(self):
        return TariffData(current_import_rate=self.get_current_import_rate(),
                          current_export_rate=0.02,
                          price_level=self.get_price_level(),
                          upcoming_prices=[])


class _Car:
    """The car: what its pack holds, and apart from it what its level
    sensor shows. The pack moves only when the charger feeds it or the car
    loses charge; the sensor shows the last level the car SENT, or
    "unavailable" while it sleeps. A cloud car sends late, so the two can
    disagree for hours."""

    def __init__(self, level, shows=None):
        self.kwh = level / 100.0 * PACK
        self.shows = level if shows is None else shows

    @property
    def level(self):
        return round(100.0 * self.kwh / PACK, 1)

    def send(self):
        self.shows = self.level

    def sleep(self):
        self.shows = "unavailable"

    def lose(self, pct):
        self.kwh -= pct / 100.0 * PACK


def _box(mode):
    return {"id": CID, "name": "EV Charger", "ev_min_current": 6,
            "ev_max_current": 7, "ev_phases": 1, "ev_voltage": 230,
            "ev_current_control_entity": f"number.{CID}_current",
            "ev_connected_sensor": f"binary_sensor.{CID}_connected",
            "ev_power_sensor": f"sensor.{CID}_power",
            "ev_charging_power_sensor": f"sensor.{CID}_power",
            "charge_mode": mode, "ev_target_type": "soc",
            "ev_target_soc": 90.0, "ev_battery_capacity_kwh": PACK,
            "vehicle_soc_entity": SOC, "ev_target_time": "06:00",
            "daily_ev_target": 0.0}


def _evening(mode, car, events=None, start=(15, 30), end=(23, 30)):
    """The reporter's evening, minute by minute through the real cycle and
    the real plan: the night opens at 17:16 (sunset 16:46 + 30 min).
    ``events`` maps "HH:MM" to what the car does then. Returns the kWh the
    car drew per hour and the plans made, as (time, cause)."""
    tz = dt_util.DEFAULT_TIME_ZONE
    events = events or {}
    got, plans = {}, []
    begin = datetime(2026, 12, 29, *start, tzinfo=tz)
    stop = datetime(2026, 12, 29, *end, tzinfo=tz)
    with freezegun.freeze_time(begin) as clock:
        today = dt_util.now()
        sun = ("below_horizon", {
            "next_setting": today.replace(hour=16, minute=46).isoformat(),
            "next_rising": (today + timedelta(days=1)).replace(
                hour=8, minute=44).isoformat()})
        states = {"sensor.solar": 0, "sensor.grid": -500, "sun.sun": sun,
                  f"binary_sensor.{CID}_connected": "on",
                  f"number.{CID}_current": 0, f"sensor.{CID}_power": 0,
                  SOC: car.shows}
        rig = CycleRig(config={"solar_production_sensor": "sensor.solar",
                               "grid_power_sensor": "sensor.grid",
                               "target_peak_limit": 3.4, "update_interval": 60},
                       chargers=[_box(mode)], states=states)
        coord, st = rig.coord, rig.hass.states
        coord._tariff_provider = _Calendar()
        coord._energy_plan_actuation = True
        coord._boot_monotonic = -1e6      # no wait for a forecast (#1503)
        coord._runtimes_restored = True

        async def _go():
            seen = 0
            while dt_util.now() < stop:
                hhmm = dt_util.now().strftime("%H:%M")
                if hhmm in events:
                    events[hhmm](car)
                amps = float(st.get(f"number.{CID}_current").state)
                watts = amps * 230.0 if amps >= 6 else 0.0
                car.kwh += watts * 60 / 3.6e6
                if watts and car.shows != "unavailable" and hhmm.endswith("0"):
                    car.send()            # an awake car sends while it charges
                st.set(f"sensor.{CID}_power", watts)
                st.set(SOC, car.shows)
                st.set("sensor.grid", -500 - watts)
                hour = dt_util.now().hour
                got[hour] = got.get(hour, 0.0) + watts * 60 / 3.6e6
                await rig.tick()
                plan = coord._energy_plan_shadow or {}
                stamp = (plan.get("computed_at"), plan.get("replan_cause"))
                if stamp[0] and (not plans or plans[-1][1:] != stamp):
                    plans.append((hhmm, *stamp))
                for _d, service, data in rig.calls[seen:]:
                    if service == "set_value":
                        st.set(data["entity_id"], data["value"])
                seen = len(rig.calls)
                clock.tick(60)

        asyncio.run(_go())
    return {h: round(k, 3) for h, k in got.items() if k > 0}, plans


def _dear(got):
    """kWh drawn on the dear rate after the night opened (17:00–21:00)."""
    return round(sum(k for h, k in got.items() if 17 <= h < 21), 3)


def _cheap(got):
    return round(sum(k for h, k in got.items() if h >= 21), 3)


def _made(plans, after, before="24:00"):
    """The plans made between two times. The rig's first minutes make one
    or two plans of their own (the battery check of #1570 lands a cycle
    late), so the tests count only after them."""
    return [(t, cause) for t, _at, cause in plans if after < t < before]


# ── the reported evening and its siblings, through the real cycle ─────


@pytest.mark.parametrize("mode", [SUN_HELP, SUN_TARIFF])
def test_the_reported_evening(mode):
    """By day the car's sensor still shows 91 % (sent before a drive); at
    16:00 the car sends 86 %. The day's plan had no car in it; the plan is
    made again for 3.16 kWh and the car waits for 21:00."""
    car = _Car(86.0, shows=91.0)
    got, plans = _evening(mode, car, {"16:00": _Car.send})
    assert _dear(got) == 0.0, (got, plans)
    assert _cheap(got) >= 3.1, (got, plans)
    assert _made(plans, "15:59", "16:02") == [("16:00", "ask changed")], plans


@pytest.mark.parametrize("mode", [SUN_HELP, SUN_TARIFF])
def test_a_car_that_loses_charge_while_it_waits(mode):
    """The plan holds 2.4 kWh (87 %); at 18:00 the car says 85 % (it cooled,
    or was moved). The 2.4 kWh blocks no longer hold 3.95 kWh, so the old
    wait gave up and charged at once on the dear rate."""
    car = _Car(87.0)

    def _cooled(c):
        c.lose(2.0)
        c.send()

    got, plans = _evening(mode, car, {"18:00": _cooled})
    assert _dear(got) == 0.0, (got, plans)
    assert _made(plans, "17:59", "18:02") == [("18:00", "ask changed")], plans
    assert _cheap(got) >= 3.9, (got, plans)


@pytest.mark.parametrize("mode", [SUN_HELP, SUN_TARIFF])
def test_a_level_read_right_all_day_waits_with_one_plan(mode):
    """No change: the day's plan holds the car, nothing is made again."""
    got, plans = _evening(mode, _Car(86.0))
    assert _dear(got) == 0.0, (got, plans)
    assert _cheap(got) >= 3.1, (got, plans)
    assert _made(plans, "15:35") == [], plans


def test_a_charging_car_makes_no_new_plan():
    """From 21:00 the car charges and its need shrinks every few minutes:
    the plan working, no plan is made again for it."""
    got, plans = _evening(SUN_HELP, _Car(86.0), start=(20, 30))
    assert _cheap(got) >= 3.1, got
    assert _made(plans, "20:35") == [], plans


def test_a_car_that_falls_asleep_after_its_reading_makes_no_new_plan():
    """The level goes dark at 16:00 and back at 21:30: going dark is no
    news (round 1), so no plan is made for the dark level."""
    car = _Car(86.0)
    got, plans = _evening(SUN_HELP, car, {"16:00": _Car.sleep,
                                          "21:30": _Car.send})
    assert _dear(got) == 0.0, (got, plans)
    assert _made(plans, "15:35", "21:30") == [], plans


# ── the signature and the compare rule ────────────────────────────────


def _sig(ask, level=True, extra=()):
    return (("conn", (("c1", True),)),
            ("ev_need", "c1", "soc", 90.0, 79.0, level),
            ("ev_ask", "c1", ask), *extra, ("price", ()))


@pytest.mark.parametrize("old, new, changed", [
    (0.0, 3.2, True),          # the reported case: from nothing to 3.2
    (2.4, 4.0, True),          # the car lost charge while it waited
    (3.2, 3.3, True),          # any growth past the booked kWh
    (3.2, 3.2, False),
    (3.2, 1.0, False),         # charging: the plan working
    (3.2, 0.0, False),
])
def test_a_growing_need_is_news_a_shrinking_one_is_not(old, new, changed):
    assert demand_signature_changed(_sig(old), _sig(new)) is changed


def test_a_need_that_grows_because_the_level_went_dark_is_no_news():
    assert not demand_signature_changed(_sig(3.2, level=True),
                                        _sig(79.0, level=False))
    # …and the level coming back lower is news, as before
    assert demand_signature_changed(_sig(79.0, level=False),
                                    _sig(3.2, level=True))


def test_a_shrunk_need_that_grows_back_within_the_booked_kwh_is_no_news():
    """The baseline is the need the plan was made for: a car that charged
    1 kWh by sun and then reads 0.5 kWh lower still fits the old ask."""
    assert not demand_signature_changed(_sig(3.2), _sig(2.7))


def test_an_ask_on_one_side_only_is_no_news_by_itself():
    """A car that joins or leaves moves its ``ev_need`` term. An ask on one
    side only — a signature saved before this term, a need not read in one
    cycle — must not make a plan: after a restart at night with the car
    asleep, that plan would be made for the whole pack (round 1's review)."""
    no_ask = tuple(t for t in _sig(3.2) if t[0] != "ev_ask")
    assert not demand_signature_changed(no_ask, _sig(3.2))
    assert not demand_signature_changed(_sig(3.2), no_ask)
    asleep = tuple(t for t in _sig(79.0, level=False) if t[0] != "ev_ask")
    assert not demand_signature_changed(no_ask, asleep)
    # …a car that really joins is news through its need term
    no_car = tuple(t for t in no_ask if t[0] != "ev_need")
    assert demand_signature_changed(no_car, _sig(3.2))


def test_an_unchanged_ask_lets_the_other_rules_speak():
    """The same ask next to a running load's shrinking deficit or a past
    price slot falling off: still no news (pins ``<=``, not ``<``)."""
    load = (("load", "heater", 1.0, False),)
    shrunk = (("load", "heater", 0.9, False),)
    assert not demand_signature_changed(_sig(3.2, extra=load),
                                        _sig(3.2, extra=shrunk))
    assert demand_signature_changed(_sig(3.2, extra=shrunk),
                                    _sig(3.2, extra=load))


def test_the_signature_carries_the_collectors_number():
    """The term is the collector's own kWh, behind the collector's gates:
    no term for a charger in Off or a plug that says no car."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    def _asked(mode="solar_plus_battery", plug="on", soc=86.0, sensor=True):
        box = _box(mode)
        if not sensor:
            box.pop("ev_connected_sensor")
        rig = CycleRig(
            config={"solar_production_sensor": "sensor.solar",
                    "grid_power_sensor": "sensor.grid"},
            chargers=[box],
            states={"sensor.solar": 0, "sensor.grid": -500, SOC: soc,
                    f"binary_sensor.{CID}_connected": plug,
                    f"number.{CID}_current": 0, f"sensor.{CID}_power": 0})
        asyncio.run(rig.tick())
        power = rig.coord._sensor_reader.read_power()
        sig = rig.coord._energy_plan_demand_signature(
            power, MagicMock(daily_ev=0.0))
        assert [t for t in sig if t[0] == "ev_need"] or mode == "off" or plug == "off"
        return [t for t in sig if t[0] == "ev_ask"]

    assert _asked() == [("ev_ask", CID, round((90.0 - 86.0) / 100 * PACK, 1))]
    assert _asked(soc=95.0) == [("ev_ask", CID, 0.0)]
    assert _asked(mode="off") == []
    assert _asked(plug="off") == []
    # no plug sensor: a car on the road would read lower at each percent
    # it uses, so its need moves no plan (the need term still stands)
    assert _asked(sensor=False) == []
    # no energy totals: the collector books no car, so no term either
    rig = CycleRig(config={}, chargers=[_box(SUN_HELP)],
                   states={SOC: 86.0, f"binary_sensor.{CID}_connected": "on"})
    assert not [t for t in rig.coord._energy_plan_demand_signature(
        SimpleNamespace(ev_connected=True, ev_connected_per_charger={CID: True}))
        if t[0] == "ev_ask"]


def test_the_term_and_the_collector_read_the_same_function():
    """AST pin: the signature's ask and the plan's EV demands both come from
    ``build_night_target_map``. A second reader would drift (class 220)."""
    def _calls(fn):
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        return {n.func.id for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}

    assert "build_night_target_map" in _calls(
        EnergyPlanAssemblyMixin._energy_plan_demand_signature)
    assert "build_night_target_map" in _calls(
        EnergyPlanAssemblyMixin._shadow_energy_plan)
