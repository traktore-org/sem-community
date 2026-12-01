"""#1439 — keep the battery full until the cheap hours end (fburgod's Powerwall).

Cheap hours 20:00–04:00. SEM charged the Powerwall to 100 % from 20:00, then
the house drained it in the cheap hours: 76 % at 04:00. On a low-sun night the
pack should still be full when the dear hours start.

What this pins:

* ONE rule: ``keep_full_tonight`` feeds ``house_keeps_pack`` — the same call
  the live verdict and the plan's night walk make. Switch off: the rule
  answers exactly what it answered before (default-off is unchanged).
* A pack SEM cannot cap (a Powerwall: no discharge limit, no hold select) is
  kept by its grid charge's own settings — reserve, permit, operating mode —
  the writes the charge already makes, put back at the first dear hour.
* Little sun → held; a sunny tomorrow → not held; a restart mid-hold keeps
  the user's reserve to put back; a flat tariff is never cheap → nothing.
"""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_target import (
    ChargeTargetHold,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    GenericChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerDecision,
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
    BatteryRuntime,
    BatteryView,
    FleetContext,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    decide_battery,
    forced_ops,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    HELD,
    OPEN,
    house_keeps_pack,
    keep_full_tonight,
    keeps_full_by_charge,
    plan_house_sink,
    sink_verdicts,
)

MODE = "select.myhome_mode_de_fonctionnement"
PERMIT = "switch.myhome_autoriser_la_recharge_depuis_le_reseau"
RESERVE = "number.myhome_reserve_de_secours"
SOC = "sensor.myhome_pourcentage_charge"
OPTIONS = ["autonomous", "backup", "self_consumption"]
NOW = datetime(2026, 12, 1, 22, 0)


@pytest.fixture(autouse=True)
def _no_cloud_wait(monkeypatch):
    monkeypatch.setattr(GenericChargeAdapter, "SHOW_WITHIN_S", 0.0)
    monkeypatch.setattr(GenericChargeAdapter, "AWAY_FOR_S", 0.0)


class _Hass:
    """A Powerwall: every write lands and changes the entity's state."""

    def __init__(self, soc="100"):
        self._states = {
            MODE: SimpleNamespace(state="self_consumption",
                                  attributes={"options": OPTIONS}),
            PERMIT: SimpleNamespace(state="off", attributes={}),
            RESERVE: SimpleNamespace(state="20", attributes={"step": 1}),
            SOC: SimpleNamespace(state=soc, attributes={}),
        }
        self.calls: list = []
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, eid, value):
        self._states[eid] = SimpleNamespace(
            state=value, attributes=self._states[eid].attributes)

    def read(self, eid):
        return self._states[eid].state

    async def _call(self, domain, service, data, **kw):
        self.calls.append((domain, service, dict(data)))
        eid = data["entity_id"]
        if service == "select_option":
            self.put(eid, data["option"])
        elif service in ("turn_on", "turn_off"):
            self.put(eid, service[5:])
        elif service == "set_value":
            self.put(eid, str(int(float(data["value"]))))

    def settings(self):
        return self.read(MODE), self.read(PERMIT), self.read(RESERVE)


class _Store:
    def __init__(self):
        self.raw = None

    async def async_load(self):
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data):
        self.raw = json.dumps(data)


CFG = {
    "battery_charge_select_entity": MODE,
    "battery_charge_select_option": "autonomous",
    "battery_force_charge_switch": PERMIT,
    "battery_target_soc_entity": RESERVE,
    "battery_soc_entity": SOC,
    "battery_mode": "auto",
    "battery_id": "b1",
}


def _adapter(hass, record_store, hold_store):
    return GenericBatteryAdapter(hass, {
        **CFG,
        "forced_charge_record": ForcedChargeRecord(record_store),
        "charge_target_hold": ChargeTargetHold(hass, hold_store,
                                               configured=(RESERVE,)),
    })


def _kept_by_charge(adapter, keep_full: bool) -> bool:
    """The coordinator's own question (``_keeps_full_by_charge``)."""
    gap = adapter.discharge_limit_gap(0.0)
    return bool(keep_full and isinstance(gap, str) and gap
                and keeps_full_by_charge(adapter, CFG))


def _verdicts(level, *, keep_full, house_sink=False):
    return sink_verdicts(
        now=NOW, tariff_level=level, upcoming=None, export_rate=None,
        export_rate_known=False, export_guard_enabled=False,
        house_sink_enabled=house_sink, morning_window_enabled=False,
        departure=None, morning_hours=2.0, forecast_refills_pack=False,
        pacing_horizon_end=None, keep_full=keep_full)


def _sched(state=SchedulerState.TARGET_REACHED, target=100.0):
    return SchedulerDecision(state=state, target_soc=target,
                             charge_power_w=5000.0)


def _decide(adapter, hass, level, *, sun_refills, switch=True, sched=None):
    keep_full = keep_full_tonight(switch, sun_refills)
    soc = float(hass.read(SOC))
    view = BatteryView(
        runtime=BatteryRuntime(battery_id="b1", last_known_soc=soc),
        config=CFG, fleet=FleetContext(), charging_state="idle",
        ev_charging=False, ev_connected=False, home_consumption_w=900.0,
        scheduler_decision=sched if sched is not None else _sched(),
        sink_verdicts=_verdicts(level, keep_full=keep_full),
        sem_forced_charge=forced_ops(adapter)[0],
        keep_full_by_charge=_kept_by_charge(adapter, keep_full))
    return decide_battery(view)


async def _cycle(adapter, hass, level, **kw):
    d = _decide(adapter, hass, level, **kw)
    await actuate_battery(d, adapter)
    return d


# ── the one rule ─────────────────────────────────────────────────────────

class TestTheRule:
    def test_off_is_exactly_the_old_rule(self):
        for sink in (False, True):
            for cheap in (False, True):
                assert house_keeps_pack(sink, cheap) == (sink and cheap)
                assert house_keeps_pack(sink, cheap, False) == (sink and cheap)
        assert keep_full_tonight(False, False) is False
        assert keep_full_tonight(False, None) is False

    def test_little_sun_keeps_a_sunny_day_does_not(self):
        assert keep_full_tonight(True, False) is True
        assert keep_full_tonight(True, None) is True      # no forecast to ask
        assert keep_full_tonight(True, True) is False     # the sun refills it

    def test_only_a_cheap_hour_keeps(self):
        assert house_keeps_pack(False, True, keep_full=True) is True
        assert house_keeps_pack(False, False, keep_full=True) is False

    def test_the_verdict_says_why(self):
        v = _verdicts("cheap", keep_full=True)["house"]
        assert v.state == HELD and v.reason_code == RC.BATTERY_KEEP_FULL
        assert _verdicts("normal", keep_full=True)["house"].state == OPEN
        assert _verdicts("flat", keep_full=True)["house"].state == OPEN

    def test_switch_off_verdicts_are_unchanged(self):
        for level in ("cheap", "normal", "expensive", "flat", "negative", ""):
            for sink in (False, True):
                old = sink_verdicts(
                    now=NOW, tariff_level=level, upcoming=None,
                    export_rate=None, export_rate_known=False,
                    export_guard_enabled=False, house_sink_enabled=sink,
                    morning_window_enabled=False, departure=None,
                    morning_hours=2.0, forecast_refills_pack=False,
                    pacing_horizon_end=None)
                new = _verdicts(level, keep_full=False, house_sink=sink)
                assert old == new
                assert old["house"].reason_code == new["house"].reason_code

    def test_the_house_sink_keeps_its_own_sentence(self):
        v = _verdicts("cheap", keep_full=True, house_sink=True)["house"]
        assert v.state == HELD and v.reason_code == ""


class TestThePlan:
    def _pw(self):
        return SimpleNamespace(
            supports_forced_charge=True, config=CFG,
            discharge_limit_gap=lambda w: "no discharge limit entity")

    def test_a_powerwall_is_kept_by_its_charge(self):
        assert plan_house_sink({}, {"b1": self._pw()}, keep_full=True) is True

    def test_without_the_switch_nothing_changes(self):
        assert plan_house_sink({}, {"b1": self._pw()}) is False
        on = {"battery_house_sink_enabled": True}
        assert plan_house_sink(on, {"b1": self._pw()}) is False   # no cap

    def test_a_pack_with_no_target_number_is_not_kept(self):
        bare = SimpleNamespace(supports_forced_charge=True, config={},
                               discharge_limit_gap=lambda w: "no limit")
        assert plan_house_sink({}, {"b1": bare}, keep_full=True) is False

    def test_a_pack_sem_can_cap_is_kept_as_before(self):
        cap = SimpleNamespace(discharge_limit_gap=lambda w: None)
        assert plan_house_sink({}, {"b1": cap}, keep_full=True) is True


# ── the Powerwall night ──────────────────────────────────────────────────

class TestPowerwallNight:
    async def test_held_full_until_the_cheap_hours_end(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        # 22:00 — the charge reached 100 %, little sun tomorrow: kept
        d = await _cycle(a, hass, "cheap", sun_refills=False)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert d.reason_code == RC.BATTERY_KEEP_FULL
        assert d.target_soc == 100.0
        assert hass.settings() == ("autonomous", "on", "100")
        writes = len(hass.calls)
        # 23:00 … 03:59 — the same hold, nothing written again
        for _ in range(5):
            await _cycle(a, hass, "cheap", sun_refills=False)
        assert len(hass.calls) == writes
        # 04:00 — the dear hours: the user's settings go back
        d = await _cycle(a, hass, "normal", sun_refills=False)
        assert d.intent is BatteryIntent.STOP_FORCE_CHARGE
        assert hass.settings() == ("self_consumption", "off", "20")

    async def test_a_sunny_tomorrow_spends_it_as_before(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap", sun_refills=True)
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("self_consumption", "off", "20")

    async def test_switch_off_is_the_old_night(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap", sun_refills=False, switch=False)
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.calls == []

    async def test_a_flat_tariff_never_holds(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "flat", sun_refills=False)
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.calls == []

    async def test_a_restart_mid_hold_puts_the_users_reserve_back(self):
        rec, hold = _Store(), _Store()
        hass = _Hass(soc="100")
        a = _adapter(hass, rec, hold)
        await _cycle(a, hass, "cheap", sun_refills=False)
        assert hass.settings() == ("autonomous", "on", "100")
        # HA restarts: a new adapter on the same stores and the same entities
        b = _adapter(hass, rec, hold)
        await b.async_adopt_running_charge()
        await _cycle(b, hass, "cheap", sun_refills=False)
        assert hass.read(RESERVE) == "100"
        await _cycle(b, hass, "normal", sun_refills=False)
        for _ in range(3):        # a put-back pending is retried by the stop
            await _cycle(b, hass, "normal", sun_refills=False)
        assert hass.settings() == ("self_consumption", "off", "20")

    async def test_a_drained_pack_is_kept_where_it_is(self):
        """No charge tonight (not needed): the pack is kept at its level,
        rounded down to 5 %, never under the reserve."""
        hass = _Hass(soc="77")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap", sun_refills=False,
                         sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert d.target_soc == 75.0
        assert hass.read(RESERVE) == "75"

    async def test_an_unread_level_never_sets_a_reserve(self):
        view = BatteryView(
            runtime=BatteryRuntime(battery_id="b1", last_known_soc=100.0,
                                   available=False),
            config=CFG, fleet=FleetContext(), charging_state="idle",
            ev_charging=False, ev_connected=False, home_consumption_w=900.0,
            scheduler_decision=_sched(),
            sink_verdicts=_verdicts("cheap", keep_full=True),
            sem_forced_charge=None, keep_full_by_charge=True)
        assert decide_battery(view).intent is not BatteryIntent.FORCE_CHARGE


class TestCoordinatorWiring:
    def test_the_view_asks_the_coordinator_once(self):
        """AST: the battery view's flag comes from ``_keeps_full_by_charge``
        and every plan ledger passes ``keep_full=self._keep_full_tonight()``."""
        import ast
        from pathlib import Path
        src = (Path(__file__).resolve().parents[1]
               / "coordinator" / "coordinator.py").read_text()
        tree = ast.parse(src)
        views = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "BatteryView"]
        assert views
        for c in views:
            kw = {k.arg: k for k in c.keywords}
            assert "keep_full_by_charge" in kw
            assert "_keeps_full_by_charge" in ast.unparse(
                kw["keep_full_by_charge"].value)
        verdicts = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                    and getattr(c.func, "id", None) == "sink_verdicts"]
        assert verdicts and all(
            "keep_full" in {k.arg for k in c.keywords} for c in verdicts)


# ── review 01.12: the next daylight, and the peak limit ───────────────────

def _refill_coord(monkeypatch, *, now_h, now_m=0, remaining, tomorrow,
                  home_w=500.0, cap=10.0, switch=True):
    """A stand-in with what ``_keep_full_tonight`` and
    ``_sun_refills_whole_pack`` read. Sun 08:00–17:00 today."""
    import custom_components.solar_energy_management.coordinator.coordinator as mod
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    day = datetime(2026, 12, 2, 0, 0)
    c = SimpleNamespace(
        _forecast_reader=SimpleNamespace(
            available=True, forecast_data=SimpleNamespace(
                forecast_remaining_today_kwh=remaining,
                forecast_tomorrow_kwh=tomorrow)),
        battery_capacity_kwh=cap,
        config={"battery_reserve_soc": 20.0,
                "battery_keep_full_to_cheap_end": switch},
        _pacing_day_start=lambda: day.replace(hour=8),
        _pacing_horizon_end=lambda: day.replace(hour=17),
        _day_home_w_at=lambda start: (lambda t: home_w),
    )
    c._house_kwh_between = lambda a, b: SEMCoordinator._house_kwh_between(c, a, b)
    c._sun_refills_whole_pack = (
        lambda **kw: SEMCoordinator._sun_refills_whole_pack(c, **kw))
    monkeypatch.setattr(mod.dt_util, "now",
                        lambda: day.replace(hour=now_h, minute=now_m))
    return SEMCoordinator._keep_full_tonight(c)


class TestTheNextDaylight:
    """Cheap 20:00–04:00. The coming day is dark, the day after is sunny.
    Before midnight the coming day is "tomorrow"; after it, "today"."""

    def test_dark_coming_day_holds_before_midnight(self, monkeypatch):
        # 23:59 the evening before: tomorrow (dark) is the next daylight
        assert _refill_coord(monkeypatch, now_h=23, now_m=59,
                             remaining=0.0, tomorrow=0.5) is True

    def test_dark_coming_day_still_holds_after_midnight(self, monkeypatch):
        # 00:01: today (dark) is the next daylight; the sunny day after
        # (now "tomorrow") must not end the hold before 04:00
        for h, m in ((0, 1), (3, 59)):
            assert _refill_coord(monkeypatch, now_h=h, now_m=m,
                                 remaining=0.5, tomorrow=30.0) is True

    def test_sunny_coming_day_after_midnight_does_not_hold(self, monkeypatch):
        # the mirror: today sunny, the day after dark
        assert _refill_coord(monkeypatch, now_h=0, now_m=1,
                             remaining=30.0, tomorrow=0.5) is False

    def test_sunny_coming_day_before_midnight_does_not_hold(self, monkeypatch):
        assert _refill_coord(monkeypatch, now_h=23, now_m=59,
                             remaining=0.0, tomorrow=30.0) is False

    def test_the_peak_hold_reading_is_unchanged(self, monkeypatch):
        """#970 keeps "the better of today's rest and tomorrow"."""
        import custom_components.solar_energy_management.coordinator.coordinator as mod
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        day = datetime(2026, 12, 2, 0, 0)
        c = SimpleNamespace(
            _forecast_reader=SimpleNamespace(available=True, forecast_data=SimpleNamespace(
                forecast_remaining_today_kwh=0.5, forecast_tomorrow_kwh=30.0)),
            battery_capacity_kwh=10.0, config={"battery_reserve_soc": 20.0},
            _pacing_day_start=lambda: day.replace(hour=8),
            _pacing_horizon_end=lambda: day.replace(hour=17),
            _day_home_w_at=lambda start: (lambda t: 500.0))
        c._house_kwh_between = lambda a, b: SEMCoordinator._house_kwh_between(c, a, b)
        monkeypatch.setattr(mod.dt_util, "now", lambda: day.replace(hour=0, minute=1))
        assert SEMCoordinator._sun_refills_whole_pack(c) is True


def _peak_view(adapter, hass, *, by_charge, house_w=6000.0, allowed_w=4000.0,
               soc=None, level="cheap"):
    keep_full = True
    soc = float(hass.read(SOC)) if soc is None else soc
    return BatteryView(
        runtime=BatteryRuntime(battery_id="b1", last_known_soc=soc),
        config={**CFG, "battery_max_discharge_power": 5000},
        fleet=FleetContext(peak_slot_allowed_w=allowed_w, battery_count=1),
        charging_state="idle", ev_charging=False, ev_connected=False,
        home_consumption_w=house_w, scheduler_decision=_sched(),
        sink_verdicts=_verdicts(level, keep_full=keep_full),
        sem_forced_charge=forced_ops(adapter)[0] if adapter else False,
        keep_full_by_charge=by_charge)


class TestThePeakLimitWins:
    """#1003: a held pack still covers what the meter may not buy."""

    def test_the_cap_path_covers_the_peak(self):
        d = decide_battery(_peak_view(None, _Hass(soc="100"), by_charge=False))
        assert d.intent is BatteryIntent.LIMIT_DISCHARGE
        assert d.discharge_limit_w == pytest.approx(2000.0)

    def test_the_cap_path_under_the_limit_holds_at_zero(self):
        d = decide_battery(_peak_view(None, _Hass(soc="100"), by_charge=False,
                                      house_w=900.0))
        assert d.intent is BatteryIntent.LIMIT_DISCHARGE
        assert d.discharge_limit_w == 0.0
        assert d.reason_code == RC.BATTERY_KEEP_FULL

    async def test_the_charge_path_lets_go_over_the_limit(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        held = decide_battery(_peak_view(a, hass, by_charge=True, house_w=900.0))
        assert held.intent is BatteryIntent.FORCE_CHARGE
        await actuate_battery(held, a)
        assert hass.settings() == ("autonomous", "on", "100")
        over = decide_battery(_peak_view(a, hass, by_charge=True))
        assert over.intent is BatteryIntent.STOP_FORCE_CHARGE
        await actuate_battery(over, a)
        assert hass.settings() == ("self_consumption", "off", "20")

    async def test_the_reviewers_probe_writes_a_bounded_number_of_times(self):
        """A full pack, house 3000 W, the slot allowance 5000 / 1000 W in
        turn: the hold goes off once and stays off. Each flip used to be
        six writes, every cycle."""
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        for i in range(40):
            allowed = 5000.0 if i % 2 == 0 else 1000.0
            d = decide_battery(_peak_view(a, hass, by_charge=True,
                                          house_w=3000.0, allowed_w=allowed))
            await actuate_battery(d, a)
        assert len(hass.calls) <= 6
        assert hass.settings() == ("self_consumption", "off", "20")

    async def test_the_hold_comes_back_once_the_meter_is_clearly_under(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        for allowed in (5000.0, 1000.0):           # held, then over the limit
            await actuate_battery(decide_battery(_peak_view(
                a, hass, by_charge=True, house_w=3000.0, allowed_w=allowed)), a)
        assert hass.settings() == ("self_consumption", "off", "20")
        for _ in range(5):                         # under, but not yet long
            await actuate_battery(decide_battery(_peak_view(
                a, hass, by_charge=True, house_w=900.0)), a)
        assert hass.settings() == ("self_consumption", "off", "20")
        await actuate_battery(decide_battery(_peak_view(
            a, hass, by_charge=True, house_w=900.0)), a)
        assert hass.settings() == ("autonomous", "on", "100")


def _NN():
    """No night charge tonight: the level comes from the pack alone."""
    return _sched(SchedulerState.NOT_NEEDED, 0.0)


class TestTheKeptLevel:
    """The level is fixed when the hold starts: the charge path writes the
    target once per charge (``_write_charge_option``), and a restart adopts
    the running one. Pinned here: never stepped down during one hold."""

    async def test_a_settling_pack_never_steps_the_reserve_down(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sun_refills=False, sched=_NN())
        assert hass.read(RESERVE) == "100"
        n = len(hass.calls)
        for soc in ("99", "97", "94", "91"):
            hass.put(SOC, soc)
            await _cycle(a, hass, "cheap", sun_refills=False, sched=_NN())
            assert hass.read(RESERVE) == "100"
        assert len(hass.calls) == n

    async def test_a_restart_keeps_the_level(self):
        rec, hold = _Store(), _Store()
        hass = _Hass(soc="100")
        await _cycle(_adapter(hass, rec, hold), hass, "cheap", sun_refills=False,
                     sched=_NN())
        hass.put(SOC, "98")
        b = _adapter(hass, rec, hold)
        await b.async_adopt_running_charge()
        await _cycle(b, hass, "cheap", sun_refills=False, sched=_NN())
        assert hass.read(RESERVE) == "100"

    async def test_a_new_hold_starts_from_the_packs_level(self):
        hass = _Hass(soc="100")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sun_refills=False)
        await _cycle(a, hass, "normal", sun_refills=False)     # put back
        assert hass.read(RESERVE) == "20"
        hass.put(SOC, "93")
        await _cycle(a, hass, "cheap", sun_refills=False,
                     sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
        assert hass.read(RESERVE) == "90"
