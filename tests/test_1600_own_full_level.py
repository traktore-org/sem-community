"""#1600 — a pack its inverter stops below 99 % never counted as full.

The battery night (#800) counted a pack full at 99 %. A pack whose inverter
stops charging at 80 % never got there, so a day that filled it to its own
limit still ended "the promised refill never came" on the plan card, and
its clipping hours stayed at 0. The promise itself asked for room to 99 %.

Since #1166 the user can pick the entity that holds the pack's own end of
charge (``battery_charge_end_soc_entity``, per battery); SEM only reads it.
Now the night counts the packs full there, weighted as the total level is,
and the "Battery full" notice fires there too. No level: 99 % as before.

The review found that the role may hold a level where only a GRID charge
stops (Huawei's grid charge cutoff): the sun still fills the pack past it.
So the pack is full at its own level only when it shows it stopped there:
it takes no charge while power goes to the grid. And the promise still asks
for room to 99 %, so a level like that never makes "never came" easier.
"""
from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.battery_night import (
    CLIP_EXPORT_W, FULL_IDLE_W, FULL_SOC, BatteryNightTracker, Sample,
    at_own_full, fleet_full_soc, full_soc_of,
)
from custom_components.solar_energy_management.coordinator.charge_end import (
    END_MARGIN, END_MIN_SOC, charge_end_level,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    MANUAL_CHARGE_END_MARGIN, MANUAL_CHARGE_STALL_SOC, MANUAL_CHARGE_STALL_W,
    charge_stall_soc,
)
from custom_components.solar_energy_management.coordinator.demand_review import (
    CODE_BATT_CLIPPED, CODE_BATT_REFILLED, CODE_BATT_SHORT, review_battery_night,
)

from .test_1599_refill_after_day import _coordinator as _night_coordinator

_KEY = "battery_charge_end_soc_entity"
_LIST_KEY = "battery_charge_end_soc_entities"
NOT_A_LEVEL = [None, True, False, "abc", "", float("nan"), float("inf"),
               END_MIN_SOC - 1, 0.0, -5.0, 100.5, 150.0]


# ── 1. One pack's full level ───────────────────────────────────────────────

class TestOnePacksFullLevel:

    def test_no_level_is_the_old_99(self):
        assert full_soc_of(None) == FULL_SOC == 99.0

    @pytest.mark.parametrize("bad", NOT_A_LEVEL)
    def test_a_reading_that_is_no_level_is_99(self, bad):
        assert full_soc_of(bad) == FULL_SOC

    @pytest.mark.parametrize("end,full", [
        (80.0, 78.0), ("80", 78.0), (50.0, 48.0), (90.0, 88.0),
        (99.0, 97.0), (100.0, 98.0)])
    def test_two_points_under_the_packs_own_end(self, end, full):
        """The margin Force charge's stall counts from, never above 99."""
        assert full_soc_of(end) == pytest.approx(full)

    @pytest.mark.parametrize("value", NOT_A_LEVEL + [50.0, 80.0, 95.0, 100.0])
    def test_force_charge_and_the_night_agree_on_what_a_level_is(self, value):
        """One check and one margin for both readers (#1166 and #1600)."""
        level = charge_end_level(value)
        if level is None:
            assert full_soc_of(value) == FULL_SOC
            assert charge_stall_soc(value) == MANUAL_CHARGE_STALL_SOC
        else:
            assert full_soc_of(value) == min(FULL_SOC, level - END_MARGIN)
            assert charge_stall_soc(value) == min(
                MANUAL_CHARGE_STALL_SOC, level - END_MARGIN)
        assert MANUAL_CHARGE_END_MARGIN == END_MARGIN
        assert MANUAL_CHARGE_STALL_W == FULL_IDLE_W


class TestAtOwnFull:
    """A pack is full at its own level only once it shows it stopped."""

    _OK = {"charge_w": 0.0, "export_w": 800.0}

    def test_stopped_at_its_level_with_power_to_the_grid(self):
        assert at_own_full(78.0, 78.0, **self._OK) is True

    @pytest.mark.parametrize("kw", [
        {"charge_w": FULL_IDLE_W + 1, "export_w": 800.0},   # still charging
        {"charge_w": 0.0, "export_w": CLIP_EXPORT_W},       # no spare power
        {"charge_w": 0.0, "export_w": 0.0},
    ])
    def test_not_while_it_charges_or_nothing_goes_out(self, kw):
        assert at_own_full(80.0, 78.0, **kw) is False

    def test_not_under_its_level(self):
        assert at_own_full(77.0, 78.0, **self._OK) is False

    def test_not_on_watts_that_are_no_reading(self):
        assert at_own_full(80.0, 78.0, flows_read=False, **self._OK) is False

    @pytest.mark.parametrize("full", [FULL_SOC, 99.5])
    def test_never_at_the_old_level(self, full):
        """At 99 % the old rule speaks, not this one."""
        assert at_own_full(99.6, full, **self._OK) is False

    @pytest.mark.parametrize("soc", [None, "x"])
    def test_no_level_read_is_not_full(self, soc):
        assert at_own_full(soc, 78.0, **self._OK) is False


class TestTheFleetsFullLevel:

    def test_no_pack_is_99(self):
        assert fleet_full_soc([]) == FULL_SOC

    def test_one_pack_is_its_own(self):
        assert fleet_full_soc([(80.0, 10.0)]) == pytest.approx(78.0)
        assert fleet_full_soc([(80.0, 0.0)]) == pytest.approx(78.0)

    def test_each_pack_counts_by_its_size(self):
        """10 kWh stopping at 80 %, 5 kWh with no level: (78·10 + 99·5)/15."""
        assert fleet_full_soc([(80.0, 10.0), (None, 5.0)]) == pytest.approx(
            (78.0 * 10 + 99.0 * 5) / 15)

    @pytest.mark.parametrize("size", [0.0, None, "x", float("nan"), True])
    def test_one_size_unknown_is_the_plain_average(self, size):
        assert fleet_full_soc([(80.0, 10.0), (None, size)]) == pytest.approx(
            (78.0 + 99.0) / 2)


# ── 2. The tracker: full, the promise, clipping ────────────────────────────

def _day(full_soc, day, *, cap=10.0, sun=8.0, dawn=40.0):
    """A drained night, dawn at ``dawn`` %, then the day's samples
    ``(soc, charge_w, export_w)``, then the next night seals it. Returns
    (open record at the end of the day, sealed record)."""
    tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=cap)
    tr.full_soc = full_soc
    tr.start("2026-12-31", outdoor_temp_c=2.0)
    t = 0.0
    for _ in range(600):
        tr.tick(t, True, Sample(battery_to_home_w=1000.0, soc=dawn))
        t += 60.0
    tr.tick(t, False, Sample(soc=dawn))
    tr.set_forecast_kwh(sun * 2, refill_sun_kwh=sun)
    for soc, charge_w, export_w in day:
        t += 60.0
        tr.tick(t, False, Sample(soc=soc, battery_charge_w=charge_w,
                                 export_w=export_w))
    noon = tr.current_record()
    t += 60.0
    tr.tick(t, True, Sample(soc=day[-1][0]))
    return noon, tr.sealed()[-1]


FILLING = [(60.0, 3000.0, 0.0), (78.0, 2000.0, 0.0)]
STOPPED_AT_80 = FILLING + [(80.0, 0.0, 2500.0)] * 30


class TestAPackThatStopsAt80:

    def test_full_at_its_own_level_is_a_refill(self):
        """The bug: the day filled the pack to 80 % and the sealed row said
        the promised refill never came."""
        noon, sealed = _day(78.0, STOPPED_AT_80)
        assert noon["refill_full_at"] is not None
        assert review_battery_night(noon)["code"] == CODE_BATT_CLIPPED
        assert review_battery_night(sealed)["code"] != CODE_BATT_SHORT
        noon, sealed = _day(78.0, STOPPED_AT_80[:3])
        assert review_battery_night(sealed)["code"] == CODE_BATT_REFILLED

    def test_with_the_old_99_the_same_day_ends_never_came(self):
        """Vacuity twin: the same day judged at 99 % is develop's row."""
        _noon, sealed = _day(FULL_SOC, STOPPED_AT_80)
        assert sealed["refill_promised"] is True
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_a_pack_below_its_own_level_still_misses(self):
        """Stopping at 80 % does not make 70 % full, even idle."""
        _noon, sealed = _day(78.0, FILLING[:1] + [(70.0, 0.0, 2500.0)] * 30)
        assert sealed["refill_full_at"] is None
        assert review_battery_night(sealed)["code"] == CODE_BATT_SHORT

    def test_a_pack_still_taking_sun_past_the_level_is_not_full(self):
        """The level stops only a grid charge: at 80 % the pack still takes
        the sun, and is full only at 99 %, as before."""
        day = FILLING + [(80.0, 1500.0, 500.0)] * 30
        noon, _ = _day(78.0, day)
        assert noon["refill_full_at"] is None
        assert noon["clipped_hours"] == 0.0
        noon, _ = _day(78.0, day + [(99.0, 0.0, 2500.0)])
        assert noon["refill_full_at"] is not None

    def test_a_pack_at_its_level_with_nothing_spare_is_not_full_yet(self):
        """No power goes out: it cannot show it stopped."""
        noon, _ = _day(78.0, FILLING + [(80.0, 0.0, 0.0)] * 30)
        assert noon["refill_full_at"] is None

    def test_watts_that_are_no_reading_say_nothing(self):
        """Flows dark past the hold: the 0 W is no reading."""
        tr = BatteryNightTracker(reserve_soc=10.0, capacity_kwh=10.0)
        tr.full_soc = 78.0
        tr.start("2026-12-31", outdoor_temp_c=None)
        tr.tick(0.0, True, Sample(soc=40.0))
        tr.tick(60.0, False, Sample(soc=40.0))
        t = 60.0
        for _ in range(10):                    # 10 min dark: past the hold
            t += 60.0
            tr.tick(t, False, Sample(soc=80.0, export_w=2500.0,
                                     measured=False))
        assert tr.current_record()["refill_full_at"] is None

    def test_the_promise_still_asks_for_room_to_99(self):
        """Dawn 40 % on 10 kWh: 5.9 kWh of room to 99 %. Sun of 5 kWh is no
        promise, own level or not: a level that stops only a grid charge
        must not make "never came" easier to say."""
        noon, _ = _day(78.0, [(50.0, 0.0, 0.0)], sun=5.0)
        assert noon["refill_promised"] is False
        noon, _ = _day(78.0, [(50.0, 0.0, 0.0)], sun=6.0)
        assert noon["refill_promised"] is True

    def test_clipping_counts_at_its_own_level(self):
        """Stopped at 80 % and exporting for an hour: that sun was
        spendable."""
        noon, _ = _day(78.0, [(80.0, 0.0, 800.0)] * 60)
        assert noon["clipped_hours"] == pytest.approx(1.0, abs=0.02)
        noon, _ = _day(FULL_SOC, [(80.0, 0.0, 800.0)] * 60)
        assert noon["clipped_hours"] == 0.0


# ── 3. The coordinator reads each pack's own level ─────────────────────────

def _host(config, states, batteries=None):
    """A stand-in coordinator with the real readers bound."""
    h = SimpleNamespace()
    for name in ("_per_battery_config", "_charge_end_soc", "_night_full_soc"):
        setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
    h.config = config
    h.hass = SimpleNamespace(states=SimpleNamespace(
        get=lambda eid: (SimpleNamespace(state=states[eid])
                         if eid in states else None)))
    power = SimpleNamespace(batteries=batteries or {})
    return h, power


def _unit(soc, size):
    return SimpleNamespace(soc_pct=soc, capacity_kwh=size)


class TestTheCoordinatorReadsTheLevel:

    def test_one_pack_with_a_level(self):
        h, power = _host({_KEY: "number.end"}, {"number.end": "80"})
        assert h._night_full_soc(power) == pytest.approx(78.0)

    @pytest.mark.parametrize("config,states", [
        ({}, {}),                                          # nothing picked
        ({_KEY: "number.end"}, {}),                        # entity missing
        ({_KEY: "number.end"}, {"number.end": "unavailable"}),
        ({_KEY: "number.end"}, {"number.end": "unknown"}),
        ({_KEY: "number.end"}, {"number.end": "10"}),      # a floor
    ])
    def test_without_a_level_it_is_99(self, config, states):
        h, power = _host(config, states)
        assert h._night_full_soc(power) == FULL_SOC

    def test_each_pack_reads_its_own_level_weighted_by_size(self):
        h, power = _host(
            {_LIST_KEY: ["number.b1_end", "number.b2_end"]},
            {"number.b1_end": "80", "number.b2_end": "100"},
            {"b1": _unit(50.0, 10.0), "b2": _unit(50.0, 5.0)})
        assert h._night_full_soc(power) == pytest.approx(
            (78.0 * 10 + 98.0 * 5) / 15)

    def test_an_empty_slot_uses_the_shared_entity(self):
        h, power = _host(
            {_KEY: "number.shared", _LIST_KEY: [None, None]},
            {"number.shared": "80"},
            {"b1": _unit(50.0, 10.0), "b2": _unit(50.0, 5.0)})
        assert h._night_full_soc(power) == pytest.approx(78.0)

    def test_a_pack_with_no_level_read_is_left_out_as_the_total_does(self):
        """The total level counts only packs with a level this cycle."""
        h, power = _host(
            {_LIST_KEY: ["number.b1_end", "number.b2_end"]},
            {"number.b1_end": "80", "number.b2_end": "90"},
            {"b1": _unit(50.0, 10.0), "b2": _unit(None, 5.0)})
        assert h._night_full_soc(power) == pytest.approx(78.0)

    def test_no_pack_with_a_level_read_counts_them_all(self):
        h, power = _host(
            {_LIST_KEY: ["number.b1_end", "number.b2_end"]},
            {"number.b1_end": "80", "number.b2_end": "90"},
            {"b1": _unit(None, 10.0), "b2": _unit(None, 10.0)})
        assert h._night_full_soc(power) == pytest.approx((78.0 + 88.0) / 2)

    def test_a_stand_in_without_the_readers_keeps_99(self):
        assert SEMCoordinator._night_full_soc(
            SimpleNamespace(), SimpleNamespace(batteries={})) == FULL_SOC


class TestTheCardOnTheRealCycle:
    """``_record_battery_night`` hands the level to the tracker each cycle."""

    def _cycle(self, end_state):
        night = {"on": True}
        h, cycle = _night_coordinator(night, config={_KEY: "number.end"})
        for name in ("_per_battery_config", "_charge_end_soc",
                     "_night_full_soc"):
            setattr(h, name, getattr(SEMCoordinator, name).__get__(h))
        states = {} if end_state is None else {"number.end": end_state}
        h.hass = SimpleNamespace(states=SimpleNamespace(
            get=lambda eid: (SimpleNamespace(state=states[eid])
                             if eid in states else None)))
        cycle(40.0)
        cycle(40.0)
        h._battery_night._drain_j = 10.0 * 3.6e6
        night["on"] = False
        cycle(40.0)                             # dawn
        # the pack stops at 80 %: it takes nothing, the sun goes out
        row = cycle(80.0, export=2500.0)
        night["on"] = True
        return h, row, cycle(80.0)              # next night seals the day

    def test_the_pack_at_its_own_limit_reads_full(self):
        h, noon, sealed = self._cycle("80")
        assert h._battery_night.full_soc == pytest.approx(78.0)
        assert noon["code"] == CODE_BATT_REFILLED, noon
        assert sealed["code"] == CODE_BATT_REFILLED, sealed

    def test_with_no_level_picked_it_is_develops_row(self):
        h, noon, sealed = self._cycle(None)
        assert h._battery_night.full_soc == FULL_SOC
        assert sealed["code"] == CODE_BATT_SHORT, sealed


# ── 4. The "Battery full" notice ───────────────────────────────────────────

def _manager():
    from custom_components.solar_energy_management.coordinator.notifications import (
        NotificationManager,
    )
    hass = MagicMock()
    hass.config.language = "en"
    hass.bus.async_fire = MagicMock()
    nm = NotificationManager(hass, {"enable_mobile_notifications": True})
    nm._send_mobile_notification = AsyncMock()
    return nm


class TestTheBatteryFullNotice:

    def test_it_fires_at_the_packs_own_level(self):
        nm = _manager()
        asyncio.run(nm.notify_battery_full(80.0, full_soc=78.0))
        assert nm._send_mobile_notification.await_count == 1
        asyncio.run(nm.notify_battery_full(80.0, full_soc=78.0))
        assert nm._send_mobile_notification.await_count == 1, "once"
        asyncio.run(nm.notify_battery_full(73.0, full_soc=78.0))
        assert "battery_full" not in nm._notified_flags

    def test_the_default_is_develops_rule(self):
        nm = _manager()
        asyncio.run(nm.notify_battery_full(100.0))
        asyncio.run(nm.notify_battery_full(95.0))
        assert "battery_full" in nm._notified_flags
        asyncio.run(nm.notify_battery_full(94.9))
        assert "battery_full" not in nm._notified_flags

    @pytest.mark.parametrize("end_state,soc,battery_w,grid_w,at", [
        ("80", 80.0, 0.0, 2500.0, 78.0),    # stopped at its 80 %: full
        ("80", 80.0, 1500.0, 500.0, None),  # still takes sun: not full
        ("80", 80.0, 0.0, 0.0, None),       # nothing goes out: not yet
        ("80", 70.0, 0.0, 2500.0, None),    # under its level
        (None, 80.0, 0.0, 2500.0, None),    # no level picked: not at 80 %
        (None, 99.6, 0.0, 2500.0, 99.5),    # …and 99.5 % still is
        ("100", 98.0, 0.0, 2500.0, 98.0),   # level 100: 98 % stopped is
        ("100", 99.6, 500.0, 0.0, 99.5),    # …and 99.5 % as before
    ])
    def test_send_notifications_hands_over_the_level(
            self, end_state, soc, battery_w, grid_w, at):
        from custom_components.solar_energy_management.consts.states import (
            ChargingState,
        )
        from custom_components.solar_energy_management.coordinator.types import (
            PowerReadings,
        )
        nm = _manager()
        nm.notify_state_change = AsyncMock()
        nm.notify_battery_full = AsyncMock()
        nm.notify_high_grid_import = AsyncMock()
        states = {} if end_state is None else {"number.end": end_state}
        h, _ = _host({_KEY: "number.end"}, states)
        h._notification_manager = nm
        h._night_target_per_charger_map = {}
        h._effective_states_per_charger = {}
        h._build_per_charger_intelligence = lambda: {}
        power = PowerReadings(battery_soc=soc, battery_soc_known=True,
                              battery_power=battery_w, grid_power=grid_w)
        power.calculate_derived()
        ctx = SimpleNamespace(charging_strategy="x",
                              charging_strategy_reason="x",
                              canonical_strategy="x")
        asyncio.run(SEMCoordinator._send_notifications(
            h, ChargingState.SOLAR_WAITING_BATTERY_PRIORITY, power,
            SimpleNamespace(daily_ev=0.0, daily_solar=0, daily_home=0),
            SimpleNamespace(),
            SimpleNamespace(current_vs_peak_percentage=0, autarky_rate=0),
            ctx, SimpleNamespace(forecast_tomorrow_kwh=0), 0, 0, 0))
        assert nm.notify_battery_full.await_count == (0 if at is None else 1)
        if at is not None:
            _args, kwargs = nm.notify_battery_full.await_args
            assert kwargs["full_soc"] == pytest.approx(at)
            assert not math.isnan(kwargs["full_soc"])

    def test_dark_battery_watts_send_no_notice_under_99_5(self):
        from custom_components.solar_energy_management.consts.states import (
            ChargingState,
        )
        from custom_components.solar_energy_management.coordinator.types import (
            PowerReadings,
        )
        nm = _manager()
        nm.notify_state_change = AsyncMock()
        nm.notify_battery_full = AsyncMock()
        nm.notify_high_grid_import = AsyncMock()
        h, _ = _host({_KEY: "number.end"}, {"number.end": "80"})
        h._notification_manager = nm
        h._night_target_per_charger_map = {}
        h._effective_states_per_charger = {}
        h._build_per_charger_intelligence = lambda: {}
        power = PowerReadings(battery_soc=80.0, battery_soc_known=True,
                              grid_power=2500.0,
                              battery_power_unavailable=True)
        power.calculate_derived()
        asyncio.run(SEMCoordinator._send_notifications(
            h, ChargingState.SOLAR_WAITING_BATTERY_PRIORITY, power,
            SimpleNamespace(daily_ev=0.0, daily_solar=0, daily_home=0),
            SimpleNamespace(),
            SimpleNamespace(current_vs_peak_percentage=0, autarky_rate=0),
            SimpleNamespace(charging_strategy="x",
                            charging_strategy_reason="x",
                            canonical_strategy="x"),
            SimpleNamespace(forecast_tomorrow_kwh=0), 0, 0, 0))
        assert nm.notify_battery_full.await_count == 0
