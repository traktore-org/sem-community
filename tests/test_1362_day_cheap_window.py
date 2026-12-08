"""(#1362) A battery grid charge in a cheap DAY window.

@matekogon, G12w through a Schedule helper: cheap Mon-Fri 13:00-15:00 and
22:00-06:00 (0.6387 PLN), dear 06:00-13:00 and 15:00-22:00 (1.25 PLN). On
Tuesday 01.12 at 13:13 both packs were at 0 % inside the 13-15 window and
SEM did not charge: the scheduler planned only the night (21:00 + 9 h), and
the plan closed every priced day hour to the battery (#1311).

Now an install switch (default OFF) lets the scheduler plan the day too: the
next cheap hour before tonight's trigger, a charge sized for the dear hours
after it (minus the sun those hours get), bought only in that cheap window.
His own numbers: two packs of 15 kWh, 1300 W, efficiency 0.9, max target
50 %, minimum deficit 1 kWh, trigger 21:00.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    BatteryChargeScheduler,
    SchedulerConfig,
    SchedulerDecision,
    SchedulerState,
    bridge_slots,
    next_cheap_window,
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

TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
PEAK = 1.25
OFF = 0.6387
ETA = 0.9
CAP = 30.0
CHARGE_W = 1300.0
COST = OFF / ETA          # what a stored kWh costs: 0.7097


def _at(hour, minute=0, day=1):
    """2026-11-30 is a Monday; day=1 is Tuesday 01.12 (his report)."""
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


def _flat():
    return CalendarTariffProvider(None, peak_rate=PEAK, off_peak_rate=PEAK,
                                  export_rate=0.0, rules=[])


def _scheduler(day=True):
    return BatteryChargeScheduler(None, SchedulerConfig(
        enabled=True, battery_capacity_kwh=CAP,
        battery_usable_capacity_kwh=CAP, battery_max_charge_power_w=CHARGE_W,
        roundtrip_efficiency=ETA, max_target_soc=50.0, min_deficit_kwh=1.0,
        trigger_hour=21, planning_window_hours=9, day_charge_enabled=day))


HOUSE_W = [900.0] * 24
DARK = [0.0] * 24
SUNNY = [0.0] * 2 + [2500.0] * 4 + [0.0] * 18   # 15:00-19:00 sun from 13:00


def _price_at(prov):
    return prov.get_price_at


def _day_inputs(prov, now, sun):
    """What the coordinator hands the scheduler in the day window."""
    win = next_cheap_window(now, _price_at(prov), COST, open_before=_at(21))
    if win is None:
        return None, []
    start, end = win
    hours = 24
    rows = bridge_slots(end, HOUSE_W[:hours], sun[:hours], _price_at(prov),
                        through_sun=True, stop_price=COST)
    return end, rows


# ── 1. the day window opens only with the switch ───────────────────────────
class TestTheWindow:
    def test_switch_off_the_day_never_plans(self):
        s = _scheduler(day=False)
        assert not s.in_day_window(_at(12, 30))
        assert not s.should_trigger_evaluation(_at(12, 30))

    def test_switch_on_the_day_plans(self):
        s = _scheduler(day=True)
        assert s.in_day_window(_at(12, 30))
        assert s.should_trigger_evaluation(_at(12, 30))

    def test_the_night_window_is_still_the_night(self):
        s = _scheduler(day=True)
        assert not s.in_day_window(_at(22, 30))
        assert not s.in_day_window(_at(3, 0, day=2))
        assert s.should_trigger_evaluation(_at(21, 0))


# ── 2. the next cheap window, and the dear hours after it ──────────────────
class TestTheDayInputs:
    def test_his_tuesday_finds_13_to_15(self):
        win = next_cheap_window(_at(12, 30), _price_at(_g12w()), COST,
                                open_before=_at(21))
        assert win == (_at(13), _at(15))

    def test_inside_the_window_it_is_the_rest_of_it(self):
        win = next_cheap_window(_at(13, 20), _price_at(_g12w()), COST,
                                open_before=_at(21))
        assert win[1] == _at(15)

    def test_after_the_window_there_is_none_before_the_night(self):
        assert next_cheap_window(_at(16), _price_at(_g12w()), COST,
                                 open_before=_at(21)) is None

    def test_a_flat_tariff_has_none(self):
        assert next_cheap_window(_at(12, 30), _price_at(_flat()), COST,
                                 open_before=_at(21)) is None

    def test_the_dear_evening_is_counted_until_22(self):
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert end == _at(15)
        dear = [k for p, k in rows if p is not None and p > COST]
        assert sum(dear) == pytest.approx(7 * 0.9)      # 15:00-22:00 at 900 W

    def test_sun_in_the_evening_is_free_energy(self):
        _, rows = _day_inputs(_g12w(), _at(12, 30), SUNNY)
        assert any(k < 0 for _, k in rows)


# ── 3. the verdict: dark day charges, sunny day does not ───────────────────
def _evaluate(s, rows, deadline, soc=0.0):
    return s.evaluate(
        current_soc=soc, forecast_tomorrow_kwh=0.0,
        expected_consumption_kwh=0.0, off_peak_rate=OFF, peak_rate=PEAK,
        forecast_available=True, floor_soc=0.0, bridge_slots=rows,
        day_deadline=deadline)


class TestTheVerdict:
    def test_a_dark_day_charges_for_the_evening(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        d = _evaluate(s, rows, end)
        assert d.state == SchedulerState.SCHEDULED
        assert d.day_deadline == _at(15)
        assert d.deficit_kwh == pytest.approx(6.3, abs=0.01)
        assert d.target_soc == pytest.approx(21.0, abs=0.1)     # 6.3 of 30
        assert d.max_charge_price == pytest.approx(PEAK * ETA)

    def test_a_sunny_afternoon_needs_no_grid(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), SUNNY)
        d = _evaluate(s, rows, end)
        assert d.state == SchedulerState.NOT_NEEDED

    def test_a_pack_already_holding_the_evening_needs_none(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert _evaluate(s, rows, end, soc=30.0).state == SchedulerState.NOT_NEEDED

    def test_the_target_follows_the_pack_not_the_morning(self):
        """In the day there is no night anchor: a pack that drained in the
        dear morning is charged from where it is."""
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        s.evaluate(current_soc=40.0, forecast_tomorrow_kwh=0.0,
                   expected_consumption_kwh=0.0, off_peak_rate=OFF,
                   peak_rate=PEAK, forecast_available=True,
                   bridge_slots=rows, day_deadline=end)
        d = _evaluate(s, rows, end, soc=5.0)
        assert d.state == SchedulerState.SCHEDULED
        assert d.target_soc == pytest.approx(21.0, abs=0.1)

    def test_a_day_verdict_ends_when_its_window_has_passed(self):
        """.175, 02.12: after the cheap window the scheduler still read
        SCHEDULED until the night. No cheap hours left → not needed."""
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        assert _evaluate(s, rows, end).state == SchedulerState.SCHEDULED
        d = s.no_day_window(_at(16))
        assert d.state == SchedulerState.NOT_NEEDED
        assert d.day_deadline is None
        assert not s.should_trigger_evaluation(_at(16, 10))

    def test_a_night_verdict_has_no_day_deadline(self):
        s = _scheduler()
        d = s.evaluate(current_soc=0.0, forecast_tomorrow_kwh=0.0,
                       expected_consumption_kwh=13.4, off_peak_rate=OFF,
                       peak_rate=PEAK, forecast_available=True)
        assert d.state == SchedulerState.SCHEDULED
        assert d.day_deadline is None


# ── 3b. the day plan's sun is in its hours, not a day total ───────────────
_NO_FORECAST = "no forecast available"


class TestNoFalseForecastWarning:
    """Reporter's log, 07.12: "Battery scheduler: no forecast available"
    every 30 min by day while the forecast read 2.5 kWh. The day plan hands
    the scheduler 0 kWh as a day total on purpose (the sun is in the hours),
    and the scheduler took that 0 for a missing forecast."""

    def test_a_day_plan_with_a_forecast_logs_no_warning(self, caplog):
        end, rows = _day_inputs(_g12w(), _at(12, 30), SUNNY)
        _evaluate(_scheduler(), rows, end)
        assert _NO_FORECAST not in caplog.text

    def test_a_day_plan_without_a_forecast_still_warns(self, caplog):
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        _scheduler().evaluate(
            current_soc=0.0, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=0.0, off_peak_rate=OFF, peak_rate=PEAK,
            forecast_available=False, bridge_slots=rows, day_deadline=end)
        assert _NO_FORECAST in caplog.text

    def test_a_night_plan_with_no_sun_still_warns(self, caplog):
        _scheduler().evaluate(
            current_soc=0.0, forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=13.4, off_peak_rate=OFF,
            peak_rate=PEAK, forecast_available=True)
        assert _NO_FORECAST in caplog.text


# ── 4. the plan books it in the cheap day hours only ───────────────────────
def _day_ledger(start_h=12, end_h=24):
    prov = _g12w()
    t0 = _at(start_h)
    slots = [LedgerSlot(start=t0 + timedelta(hours=k),
                        end=t0 + timedelta(hours=k + 1),
                        price=prov.get_price_at(t0 + timedelta(hours=k)),
                        home_w=900.0)
             for k in range(end_h - start_h)]
    return build_night_ledger(slots, soc_kwh=0.0, floor_kwh=0.0,
                              max_discharge_w=5000.0, peak_limit_w=0.0,
                              capacity_kwh=CAP)


class TestThePlan:
    def test_the_charge_lands_13_to_15(self):
        demand = Demand(id="battery", kind="battery", energy_kwh=6.3,
                        max_power_w=CHARGE_W, source="grid",
                        deadline=_at(15), max_price=PEAK * ETA)
        plan = pack_night([demand], _day_ledger())
        blocks = [a for a in plan.allocations if a.demand_id == "battery"]
        assert blocks
        assert min(a.start for a in blocks) >= _at(13)
        assert max(a.end for a in blocks) <= _at(15)
        assert all(a.price <= OFF + 1e-9 for a in blocks)


# ── 5. the coordinator wires it through the one plan demand ────────────────
def _reads_day_deadline(fn) -> bool:
    """An AST read of ``day_deadline`` (attribute or getattr name) in ``fn``."""
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "day_deadline":
            return True
        if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "getattr"
                and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "day_deadline"):
            return True
    return False


def test_the_battery_demand_takes_the_day_deadline():
    assert _reads_day_deadline(coord_mod.SEMCoordinator._shadow_energy_plan)


def test_the_night_end_reset_keeps_a_day_verdict():
    assert _reads_day_deadline(coord_mod.SEMCoordinator._run_battery_pipeline)


# ═══ Independent review (02.12): weekend, forecast, switch off, more cases ═══
from types import SimpleNamespace  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

from custom_components.solar_energy_management.coordinator.actuate_battery import (  # noqa: E402
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (  # noqa: E402
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (  # noqa: E402
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (  # noqa: E402
    cheapest_price_before,
    forecast_sun_w,
    restore_battery_verdict,
    serialize_battery_verdict,
)
from custom_components.solar_energy_management.coordinator.charger_types import (  # noqa: E402
    BatteryIntent,
    BatteryRuntime,
    BatteryView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (  # noqa: E402
    decide_battery,
    forced_ops,
)
from custom_components.solar_energy_management.coordinator.energy_plan_actuation import (  # noqa: E402
    PlanGate,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (  # noqa: E402
    sink_verdicts,
)
from custom_components.solar_energy_management.tests.test_1362_hold_takes_no_grid import (  # noqa: E402,F401
    MAINS, MODE, ONLY_SOLAR, SBU, SOURCE, SRC_SOLAR_FIRST, UTILITY, _Hass,
    _Store, _no_dwell)
from custom_components.solar_energy_management.tests.test_1362_night_charge_putback import (  # noqa: E402,F401
    CHARGE, NORMAL, STOP, _no_cloud_wait, _packs, _run)
from custom_components.solar_energy_management.tests._forecast_real import (  # noqa: E402
    assert_real_shape,
    real_reader,
)


class _Predictor:
    def __init__(self, sun_w=0.0):
        self.sun_w = sun_w

    def predict_consumption_24h(self, start):
        return [900.0] * 24

    def predict_solar_24h(self, start):          # the learned profile
        return [self.sun_w] * 24


def _owner(prov, *, forecast=None, profile_sun=0.0, day_switch=True,
           sunset="16:00"):
    """A stand-in coordinator for ``_evaluate_day_window``: his tariff, his
    house, a weather forecast or none."""
    stamps = []
    reader = (real_reader(available=False) if forecast is None
              else real_reader(remaining=forecast[0], tomorrow=forecast[1]))
    owner = SimpleNamespace(
        _tariff_provider=prov, _predictor=_Predictor(profile_sun),
        _forecast_reader=reader, _forecast_tracker=None,
        config={"battery_day_cheap_charge": day_switch},
        time_manager=SimpleNamespace(
            get_sunrise_time=lambda: "07:30",
            get_sunset_plus_10_time=lambda: sunset),
        _shadow_energy_plan=lambda *a, **k: stamps.append(1))
    owner.stamps = stamps
    return owner


@pytest.fixture
def _fleet(monkeypatch):
    monkeypatch.setattr(coord_mod, "_fleet_capacity_of", lambda *a: CAP)
    monkeypatch.setattr(coord_mod, "_battery_floor_for", lambda *a: (0.0, ""))
    monkeypatch.setattr(coord_mod, "intraday_forecast_on", lambda *a: False)


def _day_eval(owner, now, soc=0.0):
    s = _scheduler()
    coord_mod.SEMCoordinator._evaluate_day_window(
        owner, s, SimpleNamespace(battery_soc=soc), None, now)
    return s.decision


class TestTheWeekend:
    """Finding 1: G12w is cheap all Saturday and Sunday; the cheap run from a
    Sunday morning lasts into Monday 06:00. That is the night plan's — a day
    charge must not buy what Sunday's sun would fill."""

    def test_a_sunday_plans_no_day_charge(self, _fleet):
        sunday = _at(10, day=6)
        d = _day_eval(_owner(_g12w(), forecast=(12.0, 12.0)), sunday)
        assert d.state == SchedulerState.NOT_NEEDED
        assert d.day_deadline is None

    def test_a_dark_sunday_plans_none_either(self, _fleet):
        d = _day_eval(_owner(_g12w(), forecast=(0.0, 0.0)), _at(10, day=6))
        assert d.state == SchedulerState.NOT_NEEDED

    def test_the_weekday_window_still_plans(self, _fleet):
        d = _day_eval(_owner(_g12w(), forecast=(0.0, 0.0)), _at(12, 30))
        assert d.state == SchedulerState.SCHEDULED
        assert d.day_deadline == _at(15)


class TestTheForecast:
    """Finding 2: the sun after the window is the weather forecast's, not
    the learned profile; no forecast counts no sun. Second review: read
    from the REAL reader's shape — availability is on its data."""

    def test_the_reader_shape_is_the_real_one(self):
        assert_real_shape()

    def test_the_real_reader_is_read_as_available(self):
        owner = SimpleNamespace(_forecast_reader=real_reader(remaining=4.0))
        assert coord_mod.available_forecast(owner) is not None
        owner = SimpleNamespace(_forecast_reader=real_reader(available=False))
        assert coord_mod.available_forecast(owner) is None
        assert coord_mod.available_forecast(SimpleNamespace()) is None

    def test_real_reader_sunny_evening_buys_less_or_nothing(self, _fleet):
        dark = _day_eval(_owner(_g12w(), forecast=(0.0, 0.0),
                                sunset="21:30"), _at(12, 30))
        sunny = _day_eval(_owner(_g12w(), forecast=(30.0, 0.0),
                                 sunset="21:30"), _at(12, 30))
        assert dark.state == SchedulerState.SCHEDULED
        assert sunny.state == SchedulerState.NOT_NEEDED or \
            sunny.deficit_kwh < dark.deficit_kwh

    def test_the_forecast_spreads_what_is_left_of_today(self):
        now = _at(12, 30)
        w = forecast_sun_w(now, 24, now=now, sunrise=_at(7, 30),
                           sunset=_at(16), left_today_kwh=4.0,
                           tomorrow_kwh=0.0)
        assert sum(w) / 1000.0 == pytest.approx(4.0, rel=1e-3)
        assert all(x == 0.0 for x in w[4:])          # nothing after sunset

    def test_tomorrows_sun_counts_from_tomorrows_sunrise(self):
        now = _at(15)
        w = forecast_sun_w(now, 26, now=now, sunrise=_at(7, 30),
                           sunset=_at(16), left_today_kwh=0.0,
                           tomorrow_kwh=6.0)
        assert sum(w) / 1000.0 == pytest.approx(6.0, rel=1e-3)
        assert w[0] == 0.0 and w[16] > 0                 # 07:00 tomorrow on

    def test_a_dark_forecast_charges_though_the_profile_is_sunny(self, _fleet):
        d = _day_eval(_owner(_g12w(), forecast=(0.0, 0.0), profile_sun=3000.0),
                      _at(12, 30))
        assert d.state == SchedulerState.SCHEDULED
        assert d.deficit_kwh == pytest.approx(6.3, abs=0.01)

    def test_a_sunny_afternoon_forecast_needs_less(self, _fleet):
        dark = _day_eval(_owner(_g12w(), forecast=(0.0, 0.0)), _at(12, 30))
        sunny = _day_eval(_owner(_g12w(), forecast=(4.0, 0.0)), _at(12, 30))
        assert sunny.deficit_kwh < dark.deficit_kwh

    def test_a_long_sunny_evening_covers_itself(self, _fleet):
        """Summer: sun until 21:30, a big forecast — no grid charge."""
        d = _day_eval(_owner(_g12w(), forecast=(30.0, 0.0), sunset="21:30"),
                      _at(12, 30))
        assert d.state == SchedulerState.NOT_NEEDED

    def test_no_forecast_counts_no_sun(self, _fleet):
        """The safe side: a kWh bought below break-even and not used tonight
        stays in the pack for the night plan."""
        d = _day_eval(_owner(_g12w(), forecast=None, profile_sun=3000.0),
                      _at(12, 30))
        assert d.state == SchedulerState.SCHEDULED
        assert d.deficit_kwh == pytest.approx(6.3, abs=0.01)

    def test_a_cheaper_night_does_not_close_the_day(self, _fleet):
        """Info 4: the day's own cheapest price, not the next 12 h's."""
        def price(ts):
            if ts.hour >= 22 or ts.hour < 6:
                return 0.40
            return OFF if 13 <= ts.hour < 15 else PEAK
        assert cheapest_price_before(_at(12, 30), price, _at(21)) == OFF
        prov = SimpleNamespace(get_price_at=price)
        d = _day_eval(_owner(prov, forecast=(0.0, 0.0)), _at(12, 30))
        assert d.state == SchedulerState.SCHEDULED and d.day_deadline == _at(15)


class TestSwitchedOff:
    """Finding 3: off mid-charge ends the day verdict on the next cycle."""

    async def test_the_next_cycle_ends_it(self, _fleet, monkeypatch):
        owner = _owner(_g12w(), forecast=(0.0, 0.0))
        s = _scheduler()
        coord_mod.SEMCoordinator._evaluate_day_window(
            owner, s, SimpleNamespace(battery_soc=0.0), None, _at(13, 10))
        assert s.decision.state == SchedulerState.SCHEDULED
        owner.config["battery_day_cheap_charge"] = False
        owner._battery_charge_scheduler = s
        owner.stamps.clear()
        monkeypatch.setattr(coord_mod, "battery_soc_ready_for_plan",
                            lambda *a: False)
        monkeypatch.setattr(coord_mod.dt_util, "now", lambda: _at(13, 11))
        await coord_mod.SEMCoordinator._maybe_run_scheduler_evaluation(
            owner, SimpleNamespace(battery_soc=10.0), None)
        assert s.decision.state == SchedulerState.NOT_NEEDED
        assert s.decision.reason == "Day charge switched off"
        assert owner.stamps            # the plan is stamped again

    def test_a_stop_verdict_stops_a_running_charge(self):
        d = decide_battery(_view(SchedulerState.NOT_NEEDED, forced=True))
        assert d.intent == BatteryIntent.STOP_FORCE_CHARGE

    async def test_the_stop_puts_both_selects_back(self):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE, STOP, NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)


def _view(state, *, forced=False, in_block=True, held=False, cfg=None):
    sched = SchedulerDecision(state=state, target_soc=21.0,
                              charge_power_w=CHARGE_W, day_deadline=_at(15))
    verdicts = sink_verdicts(
        now=_at(13, 10), tariff_level="cheap", upcoming=None,
        export_rate=None, export_rate_known=False, export_guard_enabled=False,
        house_sink_enabled=held, morning_window_enabled=False, departure=None,
        morning_hours=2.0, forecast_refills_pack=False,
        pacing_horizon_end=None)
    return BatteryView(
        runtime=BatteryRuntime(battery_id="b1", last_known_soc=5.0),
        config=cfg or {}, fleet=FleetContext(), charging_state="idle",
        ev_charging=False, ev_connected=False, home_consumption_w=900.0,
        scheduler_decision=sched, sink_verdicts=verdicts,
        sem_forced_charge=forced,
        plan_gate=PlanGate(covered=True, in_block=in_block,
                           block_power_w=CHARGE_W))


class TestOneInverterTwoPacks:
    """Finding 5: his two packs on one inverter."""

    async def test_a_day_charge_on_both_packs_and_back(self):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE])
        assert (hass.read(MODE), hass.read(SOURCE)) == (UTILITY, MAINS)
        await _run(hass, packs, [STOP, NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)

    async def test_a_restart_mid_day_charge_puts_both_back(self):
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        await _run(hass, packs, [CHARGE])
        hold_rec = ForcedChargeRecord(packs[0]._config["battery_hold_record"]._store)
        charge_rec = ForcedChargeRecord(
            packs[0]._config["forced_charge_record"]._store)
        new = [GenericBatteryAdapter(hass, {
            **packs[i]._config, "battery_hold_record": hold_rec,
            "forced_charge_record": charge_rec}) for i in range(2)]
        for a in new:
            await a.async_adopt_hold()
            await a.async_adopt_running_charge()
        await _run(hass, new, [STOP, NORMAL])
        assert (hass.read(MODE), hass.read(SOURCE)) == (SBU, SRC_SOLAR_FIRST)

    def test_a_restart_keeps_the_day_verdict(self):
        s = _scheduler()
        end, rows = _day_inputs(_g12w(), _at(12, 30), DARK)
        d = _evaluate(s, rows, end)
        payload = serialize_battery_verdict(d)
        fresh = _scheduler()
        restore_battery_verdict(fresh, payload)
        assert fresh.decision.state == SchedulerState.SCHEDULED
        assert fresh.decision.day_deadline == _at(15)
        assert fresh.decision.max_charge_price == d.max_charge_price

    def test_a_night_verdict_restores_without_a_deadline(self):
        payload = serialize_battery_verdict(SchedulerDecision(
            state=SchedulerState.SCHEDULED, target_soc=50.0))
        fresh = _scheduler()
        restore_battery_verdict(fresh, payload)
        assert fresh.decision.day_deadline is None

    async def test_the_hold_and_a_day_charge_in_one_cycle_do_not_fight(self):
        """13:00-15:00 the house sink holds AND a day charge is booked: the
        charge wins every cycle, the selects are written once, not 20x."""
        hass = _Hass(mode=SBU, source=SRC_SOLAR_FIRST)
        packs = _packs(hass)
        for _ in range(20):
            for a, bid in zip(packs, ("b1", "b2"), strict=False):
                v = _view(SchedulerState.SCHEDULED, held=True,
                          forced=forced_ops(a)[0], cfg=a._config)
                v.runtime.battery_id = bid
                d = decide_battery(v)
                assert d.intent == BatteryIntent.FORCE_CHARGE
                await actuate_battery(d, a)
        assert hass.read(SOURCE) == MAINS            # never "Only solar"
        assert ONLY_SOLAR not in [o for _, o in hass.writes(SOURCE)]
        assert len(hass.writes(MODE)) <= 1
        assert len(hass.writes(SOURCE)) <= 1


class TestDaylightSaving:
    """Finding 5: the two days the clock moves (Warsaw)."""

    @pytest.mark.parametrize("day", [datetime(2027, 3, 29), datetime(2027, 11, 1)],
                             ids=["Monday after spring forward",
                                  "Monday after fall back"])
    def test_the_window_and_the_evening(self, day):
        tz = ZoneInfo("Europe/Warsaw")

        def at(h, m=0, d=0):
            return datetime(day.year, day.month, day.day, h, m,
                            tzinfo=tz) + timedelta(days=d)

        def price(ts):
            ts = ts.astimezone(tz)
            cheap = 13 <= ts.hour < 15 or ts.hour >= 22 or ts.hour < 6
            return OFF if cheap else PEAK

        win = next_cheap_window(at(12, 30), price, COST, open_before=at(21))
        assert win == (at(13), at(15))
        rows = bridge_slots(at(15), [900.0] * 24, [0.0] * 24, price,
                            through_sun=True, stop_price=COST)
        assert sum(k for _, k in rows) == pytest.approx(7 * 0.9)

    @pytest.mark.parametrize("day", [datetime(2027, 3, 28), datetime(2027, 10, 31)],
                             ids=["spring forward", "fall back"])
    def test_the_clock_change_day_itself(self, day):
        """Sunday: G12w is cheap all day, so no day charge — and the
        window search across the changed night does not fail."""
        tz = ZoneInfo("Europe/Warsaw")
        now = datetime(day.year, day.month, day.day, 10, tzinfo=tz)

        def price(ts):
            return OFF if ts.astimezone(tz).weekday() >= 5 else PEAK

        win = next_cheap_window(now, price, COST,
                                open_before=now.replace(hour=21))
        assert win is not None and win[1] > now.replace(hour=21)
