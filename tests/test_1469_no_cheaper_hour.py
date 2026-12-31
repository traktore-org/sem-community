"""#1469 — Sun + tariff: charge now when waiting gains nothing.

On one price with little sun the car waited for the night window, though
no later hour was cheaper. The packer already booked the car's grid share
NOW (cheapest hours first, a tie to the earlier hour) and the charger
refused it — plan and charger disagreed. The live step now acts in that
block, at the minimum, only while no hour before the deadline is cheaper.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.decide import (
    ChargerIntent, decide,
)
from custom_components.solar_energy_management.coordinator.energy_planner import (
    Demand, LedgerSlot, build_night_ledger, pack_night,
)
from custom_components.solar_energy_management.coordinator.thin_sun import (
    ThinSun, no_cheaper_hour_verdict, refs_from_ledger, waiting_gains_nothing,
)

TZ = ZoneInfo("Europe/Zurich")
MIN_W = 4140.0
SUN_KINDS = {"solar", "sun_plus_grid", "from_battery"}


def _t(h, m=0):
    return datetime(2026, 12, 5, h, m, tzinfo=TZ)


def _ledger(*, day=0.30, night=None, sun=(), export=0.06, unpriced=()):
    """12:00–17:00 day hours (``sun``: {hour: spare W}), 20:00–24:00 night."""
    sun = dict(sun)
    out = []
    for h in range(12, 17):
        t = _t(h)
        if sun.get(h, 0) > 0:
            out.append(LedgerSlot(start=t, end=t + timedelta(hours=1),
                                  price=export, level_cheap=True,
                                  cap_override_w=float(sun[h]),
                                  import_price=day, export_known=True,
                                  day=True))
        else:
            out.append(LedgerSlot(start=t, end=t + timedelta(hours=1),
                                  price=day, day=True))
    for h in range(20, 24):
        p = None if h in unpriced else (day if night is None else night)
        out.append(LedgerSlot(start=_t(h), end=_t(h) + timedelta(hours=1),
                              price=p))
    return build_night_ledger(out, soc_kwh=0.0, floor_kwh=0.0,
                              max_discharge_w=0.0, peak_limit_w=0.0)


def _plan(ledger, *, need=4.14, deadline=None):
    car = Demand(id="ev:keba", kind="ev", energy_kwh=need, max_power_w=11000.0,
                 min_power_w=MIN_W, deadline=deadline or _t(23, 59),
                 grid_in_sun=True)
    return pack_night([car], ledger), car


def _grid_block_at(plan, now):
    return any(a.start <= now < a.end and a.code not in SUN_KINDS
               for a in plan.allocations if a.demand_id == "ev:keba")


def _live(ledger, car, plan, now, *, import_now):
    refs = refs_from_ledger(ledger, deadline=car.deadline,
                            min_w=car.min_power_w, max_w=car.max_power_w)
    return ThinSun(export_price=0.06, import_now=import_now,
                   cheapest_later=refs.cheapest_after(now),
                   strong_sun_kwh=refs.strong_kwh_after(now),
                   grid_block_now=_grid_block_at(plan, now),
                   later_prices_known=refs.prices_known_after(now))


# ── the rule ───────────────────────────────────────────────────────────

@pytest.mark.unit
class TestTheRule:
    def test_one_price_waiting_gains_nothing(self):
        assert waiting_gains_nothing(import_now=0.30, cheapest_later=0.30,
                                     need_kwh=5.0)

    def test_a_cheaper_later_hour_wins(self):
        assert not waiting_gains_nothing(import_now=0.30, cheapest_later=0.20,
                                         need_kwh=5.0)

    def test_nothing_to_buy_or_an_unknown_is_a_no(self):
        assert not waiting_gains_nothing(import_now=0.30, cheapest_later=0.30,
                                         need_kwh=0.05)
        for k in ("import_now", "cheapest_later", "need_kwh"):
            kw = dict(import_now=0.30, cheapest_later=0.30, need_kwh=5.0)
            kw[k] = None
            assert not waiting_gains_nothing(**kw)

    def test_the_verdict_needs_a_plan_block(self):
        t = ThinSun(import_now=0.30, cheapest_later=0.30, later_prices_known=True)
        assert no_cheaper_hour_verdict(t, need_kwh=5.0) == (False, "no_plan_block")
        assert no_cheaper_hour_verdict(replace(t, grid_block_now=True),
                                       need_kwh=5.0) == (True, "ok")
        # a running charge rides a block that moved one slot on
        near = replace(t, grid_block_near=True, session_s=2000.0)
        assert no_cheaper_hour_verdict(near, need_kwh=5.0)[0] is False
        assert no_cheaper_hour_verdict(near, need_kwh=5.0, running=True)[0]

    def test_hard_limits_and_the_pack_win(self):
        t = ThinSun(import_now=0.30, cheapest_later=0.30, grid_block_now=True,
                    later_prices_known=True)
        assert no_cheaper_hour_verdict(t, need_kwh=5.0, hard="peak_limit") == (
            False, "peak_limit")
        assert no_cheaper_hour_verdict(t, need_kwh=5.0, pack_could_pay=True) == (
            False, "battery_would_pay")

    def test_the_default_inputs_change_nothing(self):
        assert no_cheaper_hour_verdict(ThinSun(), need_kwh=5.0)[0] is False
        assert no_cheaper_hour_verdict(None, need_kwh=5.0)[0] is False


# ── the plan, and the charger asking the same plan ─────────────────────

@pytest.mark.unit
class TestPlanAndCharger:
    def test_winter_one_price_the_plan_books_now_and_the_charger_agrees(self):
        led = _ledger()
        plan, car = _plan(led)
        assert _grid_block_at(plan, _t(12, 5))
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh) == (True, "ok")

    def test_spring_the_sun_keeps_its_share_the_grid_takes_the_rest(self):
        # 14:00 has 6 kW of spare sun: it covers 6 kWh; 9 kWh needed
        led = _ledger(sun={14: 6000})
        plan, car = _plan(led, need=9.0)
        sun_kwh = sum(a.energy_kwh for a in plan.allocations if a.code == "solar")
        grid_kwh = sum(a.energy_kwh for a in plan.allocations if a.code not in SUN_KINDS)
        assert sun_kwh == pytest.approx(6.0, abs=0.1)
        assert grid_kwh == pytest.approx(3.0, abs=0.1)
        assert _grid_block_at(plan, _t(12, 5))

    def test_summer_sun_later_covers_the_need_nothing_by_day_from_the_grid(self):
        led = _ledger(sun={14: 9000})
        plan, car = _plan(led, need=8.0)
        assert not _grid_block_at(plan, _t(12, 5))
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh)[0] is False

    def test_time_of_use_a_cheaper_night_wins(self):
        led = _ledger(day=0.30, night=0.20)
        plan, car = _plan(led)
        assert not _grid_block_at(plan, _t(12, 5))
        assert all(a.start >= _t(20) for a in plan.allocations)
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh)[0] is False

    def test_dynamic_a_cheaper_later_hour_wins_even_in_a_booked_block(self):
        """The packer may put a block in a dearer hour when the cheap ones
        are full; the charger acts only where now is the cheapest."""
        t = ThinSun(import_now=0.31, cheapest_later=0.18, grid_block_now=True,
                    later_prices_known=True)
        assert no_cheaper_hour_verdict(t, need_kwh=5.0) == (False, "not_cheaper")

    def test_a_departure_is_the_deadline(self):
        """Departure 15:00: the cheaper night is past it, so now wins."""
        led = _ledger(day=0.30, night=0.20)
        plan, car = _plan(led, deadline=_t(15))
        assert _grid_block_at(plan, _t(12, 5))
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh) == (True, "ok")

    @pytest.mark.parametrize("night,sun,expect", [
        (None, {}, True), (0.20, {}, False), (None, {14: 9000}, False),
        (0.30, {}, True), (0.29, {}, False)])
    def test_plan_and_charger_never_disagree(self, night, sun, expect):
        led = _ledger(night=night, sun=sun)
        plan, car = _plan(led, need=4.14)
        now = _t(12, 5)
        t = _live(led, car, plan, now, import_now=0.30)
        fires, _ = no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh)
        assert fires is _grid_block_at(plan, now) is expect


# ── the live gate, through decide ─────────────────────────────────────

BLOCK = ThinSun(export_price=0.06, import_now=0.30, cheapest_later=0.30,
                strong_sun_kwh=0.0, grid_block_now=True,
                later_prices_known=True)


def _view(**kw):
    from .test_decide import _view as base
    args = dict(mode="solar_plus_cheap", is_night=False, tariff_level="flat",
                target_kwh=9.0, solar_w=600.0, home_w=500.0, battery_soc=0)
    thin = kw.pop("thin_sun", BLOCK)
    args.update(kw)
    v = base(**args)
    return replace(v, thin_sun=thin) if thin is not None else v


@pytest.mark.unit
class TestTheLiveGate:
    def test_winter_plug_in_charges_now_at_the_minimum(self):
        d = decide(_view(solar_w=0.0))
        assert d.intent is ChargerIntent.CHARGE_AT_AMPS
        assert d.commanded_amps == 6
        assert d.reason_code == RC.CHARGER_NO_CHEAPER_HOUR
        assert "no cheaper hour" in d.reason

    def test_without_a_block_nothing_changes(self):
        before = decide(_view(thin_sun=None))
        after = decide(_view(thin_sun=replace(BLOCK, grid_block_now=False)))
        assert before.intent is after.intent is ChargerIntent.IDLE
        assert before.reason_code == after.reason_code

    def test_a_cheaper_later_hour_keeps_the_car_waiting(self):
        d = decide(_view(thin_sun=replace(BLOCK, cheapest_later=0.20)))
        assert d.intent is ChargerIntent.IDLE

    def test_battery_help_on_low_sun_charges_now_at_the_minimum(self):
        """Help on, flat price, low sun, no cheaper hour: the step runs —
        the coordinator brakes the pack (see TestBatteryBrake)."""
        d = decide(_view(mode="min_plus_solar", battery_soc=80, solar_w=600.0))
        assert d.intent is ChargerIntent.CHARGE_AT_AMPS
        assert d.commanded_amps == 6
        assert d.reason_code == RC.CHARGER_NO_CHEAPER_HOUR

    def test_battery_help_on_with_sun_past_its_threshold_help_wins(self):
        """Help's own case — spare sun at or above its threshold, pack above
        its buffer: help's path is unchanged, this step does not run."""
        kw = dict(mode="min_plus_solar", battery_soc=80, solar_w=3000.0,
                  home_w=500.0)
        with_step = decide(_view(**kw))
        without = decide(_view(thin_sun=None, **kw))
        assert with_step.reason_code != RC.CHARGER_NO_CHEAPER_HOUR
        assert (with_step.intent, with_step.commanded_amps,
                with_step.reason_code) == (without.intent,
                                           without.commanded_amps,
                                           without.reason_code)

    def test_sun_mode_never_takes_the_grid(self):
        d = decide(_view(mode="solar_only"))
        assert d.intent is ChargerIntent.IDLE
        assert d.reason_code != RC.CHARGER_NO_CHEAPER_HOUR

    def test_spare_sun_that_charges_by_itself_is_never_traded(self):
        d = decide(_view(solar_w=6500.0))
        assert d.reason_code != RC.CHARGER_NO_CHEAPER_HOUR

    def test_a_peak_hour_pauses_it(self):
        d = decide(_view(tariff_level="expensive"))
        assert d.intent is ChargerIntent.IDLE

    def test_the_at_least_met_buys_nothing(self):
        assert decide(_view(target_kwh=0.0)).intent is ChargerIntent.IDLE

    def test_night_is_unchanged(self):
        a = decide(_view(is_night=True, solar_w=0.0))
        b = decide(_view(is_night=True, solar_w=0.0, thin_sun=None))
        assert (a.intent, a.commanded_amps, a.reason_code) == (
            b.intent, b.commanded_amps, b.reason_code)

    def test_two_chargers_each_decide_on_their_own_prices(self):
        """One on the house's flat price, one on its own tariff with a
        cheaper later hour (#1417): only the first charges now."""
        flat = decide(_view(solar_w=0.0))
        own = decide(_view(solar_w=0.0,
                           thin_sun=replace(BLOCK, cheapest_later=0.15)))
        assert flat.intent is ChargerIntent.CHARGE_AT_AMPS
        assert own.intent is ChargerIntent.IDLE


# ── review fixes: unpublished prices, the start/stop loop ─────────────

@pytest.mark.unit
class TestUnpublishedPrices:
    def test_dynamic_tomorrow_unpublished_no_top_up(self):
        """12:05 on a dynamic tariff, tonight's hours not out yet: a cheaper
        hour may still come, so nothing is bought now — plan and charger."""
        led = _ledger(night=None, unpriced=(20, 21, 22, 23))
        plan, car = _plan(led)
        assert not _grid_block_at(plan, _t(12, 5))
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert t.later_prices_known is False
        assert no_cheaper_hour_verdict(replace(t, grid_block_now=True),
                                       need_kwh=car.energy_kwh) == (
            False, "price_unread")

    def test_dynamic_published_with_a_cheaper_night_no_top_up(self):
        led = _ledger(night=0.18)
        plan, car = _plan(led)
        assert not _grid_block_at(plan, _t(12, 5))
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh)[0] is False

    def test_flat_top_up(self):
        led = _ledger()
        plan, car = _plan(led)
        t = _live(led, car, plan, _t(12, 5), import_now=0.30)
        assert no_cheaper_hour_verdict(t, need_kwh=car.energy_kwh) == (True, "ok")

    def test_the_planner_asks_the_same_rule_not_a_tie_break(self):
        """A dearer day hour is never booked for the car, even when the
        cheaper night is full — the packer asks waiting_gains_nothing."""
        led = _ledger(day=0.30, night=0.20)
        plan, car = _plan(led, need=60.0)        # far more than the night holds
        assert not any(a.start < _t(17) and a.code not in SUN_KINDS
                       for a in plan.allocations)


@pytest.mark.unit
class TestNoStartStopLoop:
    def test_twenty_cycles_of_flicker_and_a_discharging_pack_are_bounded(self):
        """Sun flickering 0/600 W and the pack discharging past the house:
        a charge this step started holds for its minimum block, so the
        charger is not told to stop and start every cycle."""
        intents = []
        for n in range(20):
            session = None if n == 0 else 10.0 * n          # 10 s cycles
            t = replace(BLOCK, session_s=session, min_block_s=900.0)
            d = decide(_view(
                thin_sun=t, solar_w=600.0 if n % 2 else 0.0,
                charging=n > 0, power_w=4140.0 if n > 0 else 0.0,
                battery_discharge_w=2500.0 if n % 3 else 0.0))
            intents.append(d.intent)
        changes = sum(1 for a, b in zip(intents, intents[1:], strict=False) if a is not b)
        assert intents[0] is ChargerIntent.CHARGE_AT_AMPS
        assert changes == 0, intents

    def test_after_the_block_a_feeding_pack_stops_it(self):
        t = replace(BLOCK, session_s=1000.0, min_block_s=900.0)
        d = decide(_view(thin_sun=t, solar_w=0.0, charging=True,
                         power_w=4140.0, battery_discharge_w=3000.0))
        assert d.reason_code != RC.CHARGER_NO_CHEAPER_HOUR

    def test_the_peak_limit_stops_it_inside_the_block_too(self):
        from custom_components.solar_energy_management.coordinator.thin_sun import (
            no_cheaper_hour_verdict as v)
        t = replace(BLOCK, session_s=10.0, min_block_s=900.0)
        assert v(t, need_kwh=5.0, running=True, hard="peak_limit") == (
            False, "peak_limit")

    def test_help_off_holds_the_pack_from_the_car(self):
        """The existing battery rule (#1066): with battery help off, a
        plugged-in, drawing car keeps the pack at the house load — so this
        step's charge is funded by the grid, not the pack."""
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryIntent, BatteryRuntime, BatteryView, FleetContext)
        from custom_components.solar_energy_management.coordinator.decide_battery import (
            decide_battery)
        v = BatteryView(
            runtime=BatteryRuntime(battery_id="b1", last_known_soc=80.0),
            config={"battery_max_discharge_power": 5000,
                    "battery_max_charge_power_w": 5000,
                    "battery_mode": "auto",
                    "battery_discharge_protection_enabled": True},
            fleet=FleetContext(solar_w=0.0, home_w=700.0, battery_soc=80.0,
                               battery_soc_known=True, buffer_soc=20.0,
                               battery_assist_min_surplus_w=1200.0),
            charging_state="charging", ev_charging=True, ev_connected=True,
            ev_drew_recently=True, home_consumption_w=700.0,
            ev_help_allowed=False)
        d = decide_battery(v)
        assert d.intent is BatteryIntent.LIMIT_DISCHARGE, d.reason


@pytest.mark.unit
class TestBatteryBrake:
    """(#1469) While the step drives a car the pack stays at the house load,
    help on or off — the step priced grid power, not the pack's energy."""

    def _host(self, sessions, help_on=True):
        from types import SimpleNamespace
        cfg = {"id": "keba", "ev_battery_help": help_on}
        return SimpleNamespace(config={"ev_chargers": [cfg]},
                               _thin_sun_sessions=sessions)

    def _allowed(self, host, monkeypatch):
        from custom_components.solar_energy_management.coordinator import (
            build_view, coordinator as C, ev_availability)
        monkeypatch.setattr(ev_availability, "charger_state",
                            lambda *a, **k: True)
        monkeypatch.setattr(build_view, "_battery_may_assist_ev",
                            lambda config, cfg: bool(cfg.get("ev_battery_help")))
        return C.SEMCoordinator._ev_help_allowed(host, power=None)

    def test_a_no_cheaper_session_brakes_the_pack_even_with_help_on(self, monkeypatch):
        from datetime import datetime as _dt
        host = self._host({"keba": {"started": _dt.now(), "kind": "no_cheaper"}})
        assert self._allowed(host, monkeypatch) is False

    def test_a_thin_sun_session_leaves_help_alone(self, monkeypatch):
        from datetime import datetime as _dt
        host = self._host({"keba": {"started": _dt.now(), "kind": "thin"}})
        assert self._allowed(host, monkeypatch) is True

    def test_no_session_help_as_before(self, monkeypatch):
        assert self._allowed(self._host({}), monkeypatch) is True
        assert self._allowed(self._host({}, help_on=False), monkeypatch) is False

    def test_the_session_says_which_step_drives_the_car(self, monkeypatch):
        from types import SimpleNamespace
        from custom_components.solar_energy_management.coordinator import (
            coordinator as C)
        host = SimpleNamespace(_thin_sun_sessions={}, _energy_plan_shadow=None,
                               config={})
        dec = SimpleNamespace(reason_code=RC.CHARGER_NO_CHEAPER_HOUR,
                              mode="min_plus_solar",
                              intent=ChargerIntent.CHARGE_AT_AMPS)
        C._note_thin_sun(host, "keba", dec, sun_w=0.0)
        assert host._thin_sun_sessions["keba"]["kind"] == "no_cheaper"
        assert C._no_cheaper_driving(host) == {"keba"}
        idle = SimpleNamespace(reason_code=RC.CHARGER_LOW_SUN,
                               mode="min_plus_solar", intent=ChargerIntent.IDLE)
        C._note_thin_sun(host, "keba", idle, sun_w=0.0)
        assert C._no_cheaper_driving(host) == set()

    def test_twenty_cycles_no_energy_from_the_pack_into_the_car(self):
        """Braked (help reads off), the pack is held at the house load every
        cycle: discharge limit <= house, so nothing reaches the car."""
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryIntent, BatteryRuntime, BatteryView, FleetContext)
        from custom_components.solar_energy_management.coordinator.decide_battery import (
            decide_battery)
        to_car_kwh = 0.0
        for n in range(20):
            home = 600.0 + 50.0 * (n % 4)
            v = BatteryView(
                runtime=BatteryRuntime(battery_id="b1", last_known_soc=80.0),
                config={"battery_max_discharge_power": 5000,
                        "battery_max_charge_power_w": 5000,
                        "battery_mode": "auto",
                        "battery_discharge_protection_enabled": True},
                fleet=FleetContext(solar_w=600.0 if n % 2 else 0.0,
                                   home_w=home, battery_soc=80.0,
                                   battery_soc_known=True, buffer_soc=20.0,
                                   battery_assist_min_surplus_w=1200.0),
                charging_state="charging", ev_charging=True, ev_connected=True,
                ev_drew_recently=True, home_consumption_w=home,
                ev_help_allowed=False)          # the brake
            d = decide_battery(v)
            assert d.intent is BatteryIntent.LIMIT_DISCHARGE, d.reason
            limit = float(d.discharge_limit_w or 0.0)
            to_car_kwh += max(0.0, limit - home) * 10 / 3600 / 1000
        assert to_car_kwh == 0.0


@pytest.mark.unit
class TestBrakePerCharger:
    """(#1469 review 3) The brake holds the pack for the stepped car only."""

    def _host(self, sessions):
        from types import SimpleNamespace
        return SimpleNamespace(
            config={"ev_chargers": [{"id": "a", "ev_battery_help": True},
                                    {"id": "b", "ev_battery_help": True}]},
            _thin_sun_sessions=sessions)

    def test_the_helped_charger_keeps_its_help(self, monkeypatch):
        from datetime import datetime as _dt
        from custom_components.solar_energy_management.coordinator import (
            build_view, coordinator as C, ev_availability)
        monkeypatch.setattr(ev_availability, "charger_state", lambda *a, **k: True)
        monkeypatch.setattr(build_view, "_battery_may_assist_ev",
                            lambda config, cfg: bool(cfg.get("ev_battery_help")))
        host = self._host({"a": {"started": _dt.now(), "kind": "no_cheaper"}})
        # b may still have the pack, so the install-wide answer stays yes
        assert C.SEMCoordinator._ev_help_allowed(host, power=None) is True
        host.config["ev_chargers"][1]["ev_battery_help"] = False
        assert C.SEMCoordinator._ev_help_allowed(host, power=None) is False

    def test_the_pack_holds_house_plus_the_helped_cars_share_only(self):
        """Stepped car A beside helped car B (offered 1500 W): the pack is
        held at house + 1500 W — A's 4.1 kW comes from the grid."""
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryIntent, BatteryRuntime, BatteryView, FleetContext)
        from custom_components.solar_energy_management.coordinator.decide_battery import (
            decide_battery)
        v = BatteryView(
            runtime=BatteryRuntime(battery_id="b1", last_known_soc=80.0),
            config={"battery_max_discharge_power": 5000,
                    "battery_max_charge_power_w": 5000, "battery_mode": "auto",
                    "battery_discharge_protection_enabled": True},
            fleet=FleetContext(solar_w=2500.0, home_w=700.0, battery_soc=80.0,
                               battery_soc_known=True, buffer_soc=20.0,
                               battery_assist_min_surplus_w=1200.0),
            charging_state="charging", ev_charging=True, ev_connected=True,
            ev_drew_recently=True, home_consumption_w=700.0,
            ev_help_allowed=True, ev_wants_pack=True, ev_pack_shared_w=1500.0,
            ev_step_brake=True)
        d = decide_battery(v)
        assert d.intent is BatteryIntent.LIMIT_DISCHARGE, d.reason
        assert d.discharge_limit_w == pytest.approx(700.0 + 1500.0)

    def test_without_the_brake_nothing_changes(self):
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryRuntime, BatteryView, FleetContext)
        from custom_components.solar_energy_management.coordinator.decide_battery import (
            decide_battery)
        kw = dict(
            runtime=BatteryRuntime(battery_id="b1", last_known_soc=80.0),
            config={"battery_max_discharge_power": 5000,
                    "battery_max_charge_power_w": 5000, "battery_mode": "auto",
                    "battery_discharge_protection_enabled": True},
            fleet=FleetContext(solar_w=2500.0, home_w=700.0, battery_soc=80.0,
                               battery_soc_known=True, buffer_soc=20.0,
                               battery_assist_min_surplus_w=1200.0),
            charging_state="charging", ev_charging=True, ev_connected=True,
            ev_drew_recently=True, home_consumption_w=700.0,
            ev_help_allowed=True)
        a = decide_battery(BatteryView(**kw))
        b = decide_battery(BatteryView(ev_step_brake=False, **kw))
        assert (a.intent, a.discharge_limit_w) == (b.intent, b.discharge_limit_w)


@pytest.mark.unit
class TestStaleBrake:
    def _host(self, rec):
        from types import SimpleNamespace
        return SimpleNamespace(_thin_sun_sessions={"keba": rec})

    def test_past_until_is_not_driving(self):
        from datetime import timedelta as _td
        from homeassistant.util import dt as dt_util
        from custom_components.solar_energy_management.coordinator import (
            coordinator as C)
        now = dt_util.now()
        host = self._host({"started": now, "kind": "no_cheaper",
                           "noted": now, "until": now - _td(seconds=1)})
        assert C._no_cheaper_driving(host) == set()
        assert host._thin_sun_sessions == {}

    @pytest.mark.parametrize("path", ["night gate", "removed charger"])
    def test_a_skipped_charger_loses_its_session(self, path):
        """The night gate's `continue` and a removed charger never reach
        ``_note_thin_sun``: the session goes stale and the one sweep drops
        it — no brake stays on."""
        from datetime import timedelta as _td
        from homeassistant.util import dt as dt_util
        from custom_components.solar_energy_management.coordinator import (
            coordinator as C)
        now = dt_util.now()
        old = now - _td(seconds=C.SESSION_NOTED_MAX_S + 1)
        host = self._host({"started": old, "kind": "no_cheaper", "noted": old,
                           "until": now + _td(minutes=30)})
        assert C._no_cheaper_driving(host) == set()
        assert host._thin_sun_sessions == {}

    def test_an_unplug_ends_it(self):
        from types import SimpleNamespace
        from custom_components.solar_energy_management.coordinator import (
            coordinator as C)
        host = SimpleNamespace(_thin_sun_sessions={}, _energy_plan_shadow=None,
                               config={})
        C._note_thin_sun(host, "keba", SimpleNamespace(
            reason_code=RC.CHARGER_NO_CHEAPER_HOUR, mode="solar_plus_cheap",
            intent=ChargerIntent.CHARGE_AT_AMPS), sun_w=0.0)
        assert C._no_cheaper_driving(host) == {"keba"}
        C._note_thin_sun(host, "keba", SimpleNamespace(
            reason_code="charger_car_absent", mode="solar_plus_cheap",
            intent=ChargerIntent.IDLE), sun_w=0.0)
        assert C._no_cheaper_driving(host) == set()


@pytest.mark.unit
class TestObserver:
    async def test_observer_shows_the_step_and_writes_nothing(self):
        """Observer mode: the would-line names the step; the device below
        is armed in observer mode, so the seam sends nothing."""
        from unittest.mock import AsyncMock, MagicMock
        from custom_components.solar_energy_management.coordinator.actuate import actuate
        from custom_components.solar_energy_management.coordinator.charger_types import (
            ChargerPower)
        from custom_components.solar_energy_management.coordinator.surplus_controller import (
            SurplusController)
        d = decide(_view(solar_w=0.0))
        assert d.reason_code == RC.CHARGER_NO_CHEAPER_HOUR
        sc = SurplusController(MagicMock())
        sc.hass.bus.async_fire = MagicMock()
        adapter = MagicMock()
        adapter.phases, adapter.voltage, adapter.max_current_a = 3, 230.0, 32.0
        rec = MagicMock()
        rec.reconcile_and_apply = AsyncMock()
        await actuate(d, adapter,
                      ChargerPower(charger_id=d.charger_id, power_w=0.0,
                                   connected=True, charging=False),
                      rec, observer=True, controller=sc)
        m = sc.observer_decisions[f"ev:{d.charger_id}"]
        assert m["action"] == "charge_at_amps" and m["amps"] == 6
        assert "no cheaper hour" in m["reason"]
        assert adapter._device.observer_mode is True


@pytest.mark.unit
class TestOneOwnerNoDipHold:
    """(#1469 live) PROD flipped no_cheaper ↔ sun_plus_grid ↔ dip_hold every
    ~30 s: the two steps shared one session and relabelled each other, and
    the solar-deficit timer counted on a grid-funded charge."""

    def test_thin_sun_does_not_relabel_a_session_the_step_owns(self):
        t = replace(BLOCK, session_s=100.0, session_kind="no_cheaper",
                    in_block=True, export_price=0.06)
        d = decide(_view(thin_sun=t, solar_w=1200.0, home_w=500.0,
                         charging=True, power_w=4140.0))
        assert d.reason_code == RC.CHARGER_NO_CHEAPER_HOUR

    def test_the_step_does_not_take_a_thin_sun_session(self):
        t = replace(BLOCK, session_s=100.0, session_kind="thin")
        assert no_cheaper_hour_verdict(t, need_kwh=5.0, running=True) == (
            False, "not_owner")

    def test_thirty_cycles_flat_no_sun_one_code_no_dip_hold_no_changes(self):
        from unittest.mock import MagicMock
        from custom_components.solar_energy_management.coordinator.charge_stability import (
            ChargeStability)
        stab = ChargeStability()
        adapter = MagicMock()
        adapter.min_current_a, adapter.max_current_a = 6, 32
        adapter.last_intent = None
        adapter.actual_charging = lambda p: p.power_w > 100.0
        codes, amps, intents = set(), [], []
        for n in range(30):
            t = replace(BLOCK, session_s=None if n == 0 else 10.0 * n,
                        session_kind=None if n == 0 else "no_cheaper",
                        min_block_s=900.0)
            v = _view(thin_sun=t, solar_w=150.0 if n % 3 else 0.0,
                      home_w=500.0, charging=n > 0,
                      power_w=4140.0 if n > 0 else 0.0)
            d = decide(v)
            out = stab.filter(d, v, adapter, now_ts=1000.0 + 10.0 * n)
            if out.intent in (ChargerIntent.CHARGE_AT_AMPS,):
                adapter.last_intent = out.intent
            codes.add(out.reason_code)
            amps.append(out.commanded_amps)
            intents.append(out.intent)
        assert RC.CHARGER_DIP_HOLD not in codes, codes
        assert RC.CHARGER_DIP_STOP not in codes, codes
        assert codes <= {RC.CHARGER_NO_CHEAPER_HOUR, RC.CHARGER_START}, codes
        changes = sum(1 for a, b in zip(intents[1:], intents[2:], strict=False)
                      if a is not b)
        assert changes == 0, intents
        assert len(set(amps[1:])) == 1, amps
