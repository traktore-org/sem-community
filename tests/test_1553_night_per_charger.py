"""(#1553) With several chargers the night charge follows each charger.

The night gate (``NightLane``) took its need from the first charger. When
the first one had its "At least", wanted 0, was in Off or had no car, the
gate closed for all: the others lost their night plan and charged at
once, at the lowest current, in the dear hours.

Whole nights through the real cycle (``CycleRig``): real devices, the
real loop, the real plan. Cheap hours are 01:00 to 05:00.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from unittest.mock import MagicMock

import freezegun
import pytest
from homeassistant.util import dt as dt_util

from custom_components.solar_energy_management.coordinator.charging_control import (
    ChargingContext,
)
from custom_components.solar_energy_management.coordinator.ev_night_targets import (
    NightModeVote,
    night_needs,
    read_night_lane,
)

from .test_1539_at_least_every_charger import SUN, _box, _Prices, _rig

CHEAP = {1, 2, 3, 4}
OFF = "off"


def _start(boxes, away, peak):
    rig = _rig(*boxes, away=away, night=None, target_peak_limit=peak,
               update_interval=60,
               battery_power_sensor=None, battery_soc_sensor=None,
               battery_capacity_kwh=None, battery_reserve_soc=None)
    coord = rig.coord
    coord._tariff_provider = _Prices()
    coord._energy_plan_actuation = True
    coord._boot_monotonic = -1e6      # no wait for a forecast (#1503)
    coord._runtimes_restored = True   # no saved runtimes to wait for
    return rig


def _restarted(old, boxes, away, peak):
    """Home Assistant restarts: a new coordinator on the same entities,
    with what the store keeps of the day's kWh."""
    new = _start(boxes, away, peak)
    new.hass.states._m.update(old.hass.states._m)
    new.coord._energy_calculator.restore_state(
        json.loads(json.dumps(old.coord._energy_calculator.get_state(), default=str)))
    new.coord._restore_per_charger_daily(
        json.loads(json.dumps(old.coord._per_charger_daily_blob(), default=str)))
    return new


class Night:
    """One run: ``got[cid][hour]`` kWh, the state names each charger and
    the fleet showed, every command sent."""

    def __init__(self):
        self.got, self.shown, self.fleet, self.sent = {}, {}, [], []

    def kwh(self, cid):
        return round(sum(self.got[cid].values()), 2)

    def hours(self, cid):
        return set(self.got[cid])

    def names(self, cid, since="00:00", until="99:99"):
        return {n for t, n in self.shown[cid] if since <= t < until}


def _night(*boxes, start=23, hours=7, away=(), events=None, car_a=16,
           peak=11.0, states=None):
    """Minute by minute, as ``_run_hours`` (#1539): each car draws what its
    charger allows and the meter counts it. ``events`` maps ``"HH:MM"`` to
    ``("unplug", cid)``, ``("plug", cid)`` or ``("restart",)``."""
    events = dict(events or {})
    out = Night()
    out.got = {c["id"]: {} for c in boxes}
    out.shown = {c["id"]: [] for c in boxes}
    tz = dt_util.DEFAULT_TIME_ZONE
    with freezegun.freeze_time(datetime(2026, 6, 15, start, tzinfo=tz)) as clock:
        rig = _start(boxes, away, peak)
        for entity, value in (states or {}).items():
            rig.hass.states.set(entity, value)

        async def _go():
            nonlocal rig
            seen = 0
            for _ in range(int(hours * 60)):
                now = dt_util.now()
                clockface = now.strftime("%H:%M")
                event = events.pop(clockface, None)
                if event and event[0] == "restart":
                    rig, seen = _restarted(rig, boxes, away, peak), 0
                elif event:
                    rig.hass.states.set(
                        f"binary_sensor.{event[1]}_connected",
                        "on" if event[0] == "plug" else "off")
                st = rig.hass.states
                total = 0
                for c in boxes:
                    cid = c["id"]
                    plugged = st.get(f"binary_sensor.{cid}_connected").state == "on"
                    amps = min(float(st.get(f"number.{cid}_current").state), car_a)
                    w = amps * 690 if plugged and amps >= 6 else 0
                    st.set(f"sensor.{cid}_power", w)
                    total += w
                    if w:
                        out.got[cid][now.hour] = round(
                            out.got[cid].get(now.hour, 0) + w / 60000, 4)
                st.set("sensor.grid", -500 - total)
                res = await rig.tick()
                out.fleet.append((clockface, str(res.get("charging_state"))))
                for c in boxes:
                    out.shown[c["id"]].append((clockface, str(
                        res.get(f"charger_{c['id']}_charging_state"))))
                for _d, service, data in rig.calls[seen:]:
                    out.sent.append((clockface, service, dict(data)))
                    if service == "set_value":
                        st.set(data["entity_id"], data["value"])
                seen = len(rig.calls)
                clock.tick(60)

        asyncio.run(_go())
    assert not events, f"never reached: {events}"
    out.rig = rig
    return out


# ── the first charger, whatever it does, has or wants ─────────────────


@pytest.mark.parametrize("first, away", [
    (_box(1, 0), ()),                     # wants nothing from the grid
    (_box(1, 0, OFF), ()),                # Off
    (_box(1, 0), ("c1",)),                # no car
    (_box(1, 0, OFF), ("c1",)),           # Off and no car
], ids=["wants 0", "off", "no car", "off, no car"])
def test_the_second_charger_keeps_its_cheap_hours(first, away):
    """Reported: the second charger got its 10 kWh from 23:00, at the
    lowest current, because the first one needed nothing."""
    n = _night(first, _box(2), away=away)
    assert n.hours("c2") <= CHEAP, n.got
    assert 10.0 <= n.kwh("c2") < 11.5
    assert n.got["c1"] == {}
    assert "tariff_waiting_for_cheap" in n.names("c2", until="01:00")
    assert "night_charging_active" in n.names("c2", "01:00")


def test_a_first_charger_that_is_done_does_not_end_the_night():
    """First 3 kWh, second 20: the second went on at the lowest current
    for four hours, into the dear hour after 05:00."""
    n = _night(_box(1, 3), _box(2, 20))
    assert n.hours("c1") <= CHEAP and 3.0 <= n.kwh("c1") < 4.5
    assert n.hours("c2") <= CHEAP, n.got
    assert 20.0 <= n.kwh("c2") < 21.5


def test_two_cars_with_the_same_need_both_get_it():
    """20 and 20: the second had 18.4 kWh by 06:00."""
    n = _night(_box(1, 20), _box(2, 20))
    for cid in ("c1", "c2"):
        assert n.hours(cid) <= CHEAP, n.got
        assert 20.0 <= n.kwh(cid) < 21.5


def test_three_chargers_the_last_one_keeps_its_plan():
    n = _night(_box(1, 0), _box(2, 3), _box(3, 12))
    assert n.got["c1"] == {}
    assert n.hours("c2") <= CHEAP and 3.0 <= n.kwh("c2") < 4.5
    assert n.hours("c3") <= CHEAP, n.got
    assert 12.0 <= n.kwh("c3") < 13.5


def test_a_first_charger_with_a_percent_target_and_a_full_car():
    """A % target met on the first charger closed the night for the
    second one too."""
    first = _box(1, ev_target_type="soc", ev_target_soc=60,
                 vehicle_soc_entity="sensor.c1_level", ev_battery_capacity=50)
    n = _night(first, _box(2), states={"sensor.c1_level": 80})
    assert n.got["c1"] == {}
    assert n.hours("c2") <= CHEAP, n.got
    assert 10.0 <= n.kwh("c2") < 11.5


# ── where the old gate was right, nothing moves ───────────────────────


def test_the_first_charger_needing_more_is_as_before():
    """First 20, second 3: both in the cheap hours, as before."""
    n = _night(_box(1, 20), _box(2, 3))
    assert n.hours("c1") <= CHEAP and 20.0 <= n.kwh("c1") < 21.5
    assert n.hours("c2") <= CHEAP and 3.0 <= n.kwh("c2") < 4.5


def test_a_charger_done_shows_target_reached_while_the_other_goes_on():
    n = _night(_box(1, 3), _box(2, 20))
    late = n.names("c1", "02:00", "03:00")
    assert late == {"night_target_reached"}, late
    assert "night_charging_active" in n.names("c2", "02:00", "03:00")
    assert {name for t, name in n.fleet if "02:00" <= t < "03:00"} == {
        "night_charging_active"}
    # every charger done: the fleet name says so
    assert n.fleet[-1][1] == "night_target_reached"


# ── a car that leaves, a car that comes late ──────────────────────────


def test_a_car_that_leaves_does_not_hold_the_night_open():
    """The second car leaves at 01:30 with its need open. The first one
    finishes; then the night is over, and nothing is sent to the empty
    charger but a stop."""
    n = _night(_box(1, 5), _box(2, 20), events={"01:30": ("unplug", "c2")})
    assert n.hours("c1") <= CHEAP and 5.0 <= n.kwh("c1") < 6.5
    assert n.hours("c2") == {1}
    assert n.fleet[-1][1] == "night_target_reached"
    after = [(t, d) for t, s, d in n.sent
             if t > "01:35" and s == "set_value" and "c2" in d["entity_id"]]
    assert all(float(d["value"]) == 0 for _t, d in after), after


def test_the_first_car_leaving_does_not_end_the_night_for_the_second():
    n = _night(_box(1, 20), _box(2, 20), events={"01:20": ("unplug", "c1")})
    assert n.hours("c2") <= CHEAP, n.got
    assert 20.0 <= n.kwh("c2") < 21.5


def test_a_car_plugged_in_late_gets_the_rest_of_the_cheap_hours():
    """The first charger is done at 01:20. The second car arrives at
    02:30: it charged at the lowest current into the dear hours."""
    n = _night(_box(1, 3), _box(2, 12), away=("c2",),
               events={"02:30": ("plug", "c2")})
    assert n.hours("c2") <= {2, 3, 4}, n.got
    assert 12.0 <= n.kwh("c2") < 13.5


def test_a_car_plugged_in_before_the_cheap_hours_waits_for_them():
    n = _night(_box(1, 0), _box(2), away=("c2",),
               events={"23:40": ("plug", "c2")})
    assert n.hours("c2") <= CHEAP, n.got
    assert 10.0 <= n.kwh("c2") < 11.5


# ── the shared connection limit ───────────────────────────────────────


def test_two_cars_that_do_not_fit_one_cheap_hour_still_get_their_amount():
    """A low limit: 7 kW for the house and both cars. Each has its amount
    before 06:00, and none starts before the cheap hours."""
    n = _night(_box(1, 0), _box(2, 12), _box(3, 12), peak=7.0)
    for cid in ("c2", "c3"):
        assert not {23, 0} & n.hours(cid), n.got
        assert 12.0 <= n.kwh(cid) < 13.5, n.got


# ── a restart in the middle of the night ──────────────────────────────


def test_a_restart_keeps_what_each_car_has_and_the_cheap_hours():
    """Restart at 01:40: the first charger is done, the second half way.
    It does not start again from zero and stays in the cheap hours."""
    n = _night(_box(1, 3), _box(2, 20), events={"01:40": ("restart",)})
    assert n.hours("c1") == {1} and 3.0 <= n.kwh("c1") < 4.5
    assert n.hours("c2") <= CHEAP, n.got
    assert 20.0 <= n.kwh("c2") < 21.5


def test_a_restart_before_the_cheap_hours_keeps_the_wait():
    n = _night(_box(1, 0), _box(2), events={"00:10": ("restart",)})
    assert n.hours("c2") <= CHEAP, n.got
    assert 10.0 <= n.kwh("c2") < 11.5


# ── by day nothing changes ────────────────────────────────────────────


def test_by_day_the_lane_is_closed_whatever_the_chargers_need():
    n = _night(_box(1, 0, OFF), _box(2, mode="solar_plus_cheap"),
               _box(3, mode=SUN), start=11, hours=2)
    assert n.got["c1"] == {} and n.got["c3"] == {}
    assert n.hours("c2") == {12}      # the cheap hour at noon, as before


# ── the gate itself ───────────────────────────────────────────────────


def _lane(needs, first_need=0.0, night=True, connected=True):
    ctx = MagicMock(spec=ChargingContext)
    ctx.ev_connected, ctx.night_target_kwh = connected, first_need
    ctx.night_tariff_wait = False
    config = {"ev_chargers": [_box(1, 20), _box(2, 20)]}
    return read_night_lane(night=night, context=ctx, vote=NightModeVote(),
                           config=config, hass=None, needs=needs)


@pytest.mark.parametrize("needs, is_open", [
    ({"c1": 0.0, "c2": 4.0}, True),
    ({"c1": 4.0, "c2": 0.0}, True),
    ({"c1": 0.05, "c2": 0.1}, False),
    ({}, False),
])
def test_the_lane_is_open_while_any_charger_needs(needs, is_open):
    lane = _lane(needs, first_need=7.0)
    assert lane.open is is_open
    assert lane.target_kwh == max(needs.values(), default=0.0)


def test_with_no_needs_given_the_lane_reads_the_context_as_before():
    """One charger, and a state machine used on its own."""
    assert _lane(None, first_need=7.0).target_kwh == 7.0
    assert not _lane(None, first_need=0.0).open


def test_by_day_and_with_no_car_the_needs_open_nothing():
    assert not _lane({"c2": 9.0}, night=False).open
    assert not _lane({"c2": 9.0}, connected=False).open


@pytest.mark.parametrize("boxes, away, want", [
    ((_box(1, 0), _box(2)), (), {"c2": 10.0}),
    ((_box(1, 20), _box(2, 3)), (), {"c1": 20.0, "c2": 3.0}),
    ((_box(1, 20, OFF), _box(2, 3)), (), {"c2": 3.0}),
    ((_box(1, 20), _box(2, 3)), ("c1",), {"c2": 3.0}),
    ((_box(1, 20), _box(2, ev_target_type="soc")), (), {"c1": 20.0}),
    ((_box(2, 3), _box(1, 20)), (), {"c1": 20.0, "c2": 3.0}),
])
def test_each_charger_is_asked_the_same_way(boxes, away, want):
    """In: a mode that charges at night and no plug that says "no car".
    The order of the chargers changes nothing."""
    rig = _rig(*boxes, away=away)
    power = rig.coord._sensor_reader.read_power()
    assert night_needs(rig.coord, MagicMock(daily_ev=0.0), power) == want


def test_a_charger_with_no_plug_sensor_stays_in():
    """It cannot say "no car" (#1153), so its need counts."""
    quiet = _box(2, 5)
    quiet.pop("ev_connected_sensor")
    rig = _rig(_box(1, 0), quiet)
    power = rig.coord._sensor_reader.read_power()
    assert night_needs(rig.coord, MagicMock(daily_ev=0.0), power) == {"c2": 5.0}


def test_one_charger_is_not_asked_again():
    """Its need is the one the charging context holds: the same lane,
    cycle by cycle, as before."""
    rig = _rig(_box(1, 20))
    called = []
    import custom_components.solar_energy_management.coordinator.charger_cycle as cc
    real = cc.night_needs
    cc.night_needs = lambda *a, **k: called.append(1) or real(*a, **k)
    try:
        asyncio.run(rig.tick())
    finally:
        cc.night_needs = real
    assert called == []
