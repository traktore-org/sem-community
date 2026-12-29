"""#1571 — a sale sent as 0 W because the sign setting did not fit.

A Solplanet battery. The Forcible-discharge power entity is Schedule Output
Power, which takes 0 to 10000 W. "How SEM sends the power value" was "Plus
charges, minus discharges". On Discharge SEM turned the sale into a minus
number, the entity's range cut it to 0 W, and the card said "Discharging to
the grid now". The only trace was a log line.

Root shape (class 192, round 6): "can this battery sell?" was asked of the
CONFIG (an entity is set) and never of the wire value. The one clamp turned
the sale into 0 W, the same-value check took the 0 W as already sent, and the
write said it landed. Every reader then took the 0 W as a sale.

Pinned here:

* ``power_control.setpoint_sign_cut``: what a range lacks for a sign;
* the reporter's battery through the real pipeline: no write, Work mode left
  alone, no "selling", a ``no_sale`` row whose reason names the setting, the
  live answer keeps it, the plan asks the same rule;
* the twins: "Plus discharges, minus charges", a signed range, a direction
  select, an entity not loaded yet;
* the one write refuses a setpoint the range cuts (the same-value check
  cannot hide it), with its own text and no strike;
* the charge through the same setpoint (bidirectional): the same rule;
* Huawei's number path; watch-only; the words in 16 languages.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery, sign_cut, unsent_code, unsent_verb, unsent_why,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision, BatteryIntent, BatteryPower,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.decide_battery import (
    sale_surface_count,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    KIND_BATTERY, NO_CHARGE_VERB, NO_SALE_VERB, current,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence,
)
from custom_components.solar_energy_management.coordinator.power_control import (
    SIGN_NO_MINUS, SIGN_NO_PLUS, setpoint_sign_cut,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.coordinator.types import PowerReadings
from custom_components.solar_energy_management.utils.log_gate import reset_log_gate

ROOT = Path(__file__).resolve().parents[1]
SALE = "number.solplanet_schedule_output_power"
MODE = "select.solplanet_work_mode"
MODES = ["Self-consumption mode", "Reserve power mode", "Custom mode",
         "Off-grid mode"]
MAX_W = 10000.0
INVERTED = "inverted"
SIGNED = "signed"


@pytest.fixture(autouse=True)
def _gate():
    reset_log_gate()
    yield
    reset_log_gate()


class _Hass:
    """The reporter's two entities. A number takes what is written, and its
    range is ``lo``..``MAX_W``; the select reads what was picked. Every call
    is kept."""

    def __init__(self, lo: float = 0.0, *, loaded: bool = True):
        self.calls: list = []
        self.lo = lo
        self.hi = MAX_W
        self._states = {MODE: self._select("Self-consumption mode")}
        if loaded:
            self._states[SALE] = self._num(0.0)
        self.states = SimpleNamespace(get=self._states.get,
                                      async_all=lambda *a, **k: [])
        self.services = SimpleNamespace(async_call=self._call)
        self.data = {}

    def _num(self, w):
        return SimpleNamespace(state=str(w), attributes={
            "unit_of_measurement": "W", "min": self.lo, "max": self.hi,
            "step": 1.0})

    @staticmethod
    def _select(option):
        return SimpleNamespace(state=option, attributes={"options": list(MODES)})

    async def _call(self, domain, service, data=None, **kw):
        data = dict(data or {})
        self.calls.append((domain, service, data))
        ent = data.get("entity_id")
        if service == "set_value" and ent in self._states:
            self._states[ent] = self._num(float(data["value"]))
        if service == "select_option" and ent in self._states:
            self._states[ent] = self._select(data["option"])

    def writes(self, ent=None):
        return [c for c in self.calls if c[1] in ("set_value", "select_option")
                and (ent is None or c[2].get("entity_id") == ent)]


def _battery(hass, model=INVERTED, **extra) -> GenericBatteryAdapter:
    """The reporter's setup (discussion #1565): Schedule Output Power as the
    sale power, Work mode as the power strategy."""
    cfg = {"battery_force_discharge_control_entity": SALE,
           "battery_strategy_control_entity": MODE,
           "battery_strategy_active_value": "Custom mode",
           "battery_strategy_idle_value": "Self-consumption mode",
           "battery_strategy_self_consume_value": "Self-consumption mode",
           "battery_strategy_off_value": "Self-consumption mode",
           "battery_setpoint_model": model,
           "battery_max_discharge_power": 5000.0,
           "battery_max_charge_power": 5000.0,
           "battery_id": "b1"}
    cfg.update(extra)
    return GenericBatteryAdapter(hass, cfg)


def _manual_sell(bid="b1"):
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.FORCE_DISCHARGE,
        discharge_power_w=5000.0, floor_soc=20.0,
        reason="mode=force_discharge (manual sell to grid)",
        reason_code=RC.BATTERY_MANUAL_SELL)


def _manual_charge(bid="b1"):
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.FORCE_CHARGE, target_soc=100.0,
        charge_power_w=3000.0, duration_min=60,
        reason="mode=force_charge (manual charge from grid)",
        reason_code=RC.BATTERY_MANUAL_CHARGE)


def _sc():
    sc = SurplusController(MagicMock())
    sc.hass.bus.async_fire = MagicMock()
    return sc


def _stub(hass, adapter, *, observer=False):
    """The coordinator around the pipeline. Only the battery loop is real."""
    stub = MagicMock()
    stub.hass = hass
    stub.setup_presence = {m: Presence.PRESENT for m in Module}
    stub._observer_mode = observer
    stub._battery_charge_scheduler.enabled = False
    stub.config = {}
    stub._per_battery_config = lambda *a, **k: {}
    stub._battery_adapters = {"b1": adapter}
    stub._last_battery_decisions = {}
    stub._finish_manual_battery_modes = lambda *a, **k: None
    stub._arbitrage_enabled = lambda n: False
    stub._energy_plan_actuation = False
    stub._cycle_fleet_state = None
    stub.external_yielding = lambda key: False
    stub._surplus_controller = _sc()
    stub.decision_log = stub._surplus_controller.decision_log
    return stub


def _power():
    return SimpleNamespace(
        inputs_degraded=False,
        batteries={"b1": BatteryPower(battery_id="b1", power_w=-300.0,
                                      soc_pct=70.0, power_read=True)},
        battery_soc=70.0, battery_power=-300.0, battery_soc_known=True,
        battery_soc_unavailable=False, battery_power_unavailable=False,
        battery_power_read=True)


async def _cycle(monkeypatch, stub, decision):
    from custom_components.solar_energy_management.coordinator import (
        decide_battery as db,
    )
    monkeypatch.setattr(db, "decide_battery", lambda view: decision)
    await SEMCoordinator._run_battery_pipeline(
        stub, _power(), SimpleNamespace(), "idle")


def _status(stub):
    power = PowerReadings(battery_power=-300.0, battery_charge_power=0.0,
                          battery_discharge_power=300.0, battery_soc=70.0)
    return SEMCoordinator._build_system_status(stub, power, "idle").battery_status


def _rows(stub):
    return [(r["new"].split(" ")[0], r["reason_code"])
            for r in stub.decision_log.records()]


# ─────────────────────────────────────────────────────────────────
# 1. What a range lacks for a sign
# ─────────────────────────────────────────────────────────────────

class TestTheSignCut:

    @pytest.mark.parametrize("lo,hi,wire,cut", [
        (0, 10000, -5000, SIGN_NO_MINUS),     # the reporter
        (0, 10000, 5000, ""),
        (-2200, 2200, -5000, ""),             # Sessy: both signs
        (-2200, 2200, 5000, ""),
        (100, 10000, -5000, SIGN_NO_MINUS),   # the clamp would turn it round
        (-10000, 0, 5000, SIGN_NO_PLUS),
        (-10000, -100, 5000, SIGN_NO_PLUS),
        (0, 10000, 0, ""),                    # a zero keeps its sign
        (0, 10, -1, SIGN_NO_MINUS),           # kW: the scale does not matter
    ])
    def test_a_range(self, lo, hi, wire, cut):
        assert setpoint_sign_cut({"min": lo, "max": hi}, wire) == cut

    @pytest.mark.parametrize("attrs", [None, {}, {"min": "0", "max": "10"},
                                       {"max": 10000}, MagicMock()])
    def test_a_range_not_known_is_no_cut(self, attrs):
        assert setpoint_sign_cut(attrs, -5000) == ""

    @pytest.mark.parametrize("wire", [float("nan"), float("inf"), None, "x"])
    def test_a_wire_that_is_no_number_is_no_cut(self, wire):
        assert setpoint_sign_cut({"min": 0, "max": 10}, wire) == ""

    def test_the_adapter_asks_the_wire_value(self):
        hass = _Hass()
        assert _battery(hass, INVERTED).forced_sign_cut(
            BatteryIntent.FORCE_DISCHARGE) == SIGN_NO_MINUS
        assert _battery(hass, SIGNED).forced_sign_cut(
            BatteryIntent.FORCE_DISCHARGE) == ""
        # a direction select sends the size only
        assert _battery(hass, "direction_select",
                        battery_power_direction_entity="select.dir"
                        ).forced_sign_cut(BatteryIntent.FORCE_DISCHARGE) == ""
        # other intents write no setpoint of their own
        for intent in (BatteryIntent.NORMAL, BatteryIntent.LIMIT_DISCHARGE,
                       BatteryIntent.FORCE_CHARGE):
            assert _battery(hass, INVERTED).forced_sign_cut(intent) == ""


# ─────────────────────────────────────────────────────────────────
# 2. The reporter's battery, through the real pipeline
# ─────────────────────────────────────────────────────────────────

class TestTheReportersBattery:

    async def test_discharge_sends_nothing_and_is_not_selling(self, monkeypatch):
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        assert ad.supports_forced_discharge is False
        stub = _stub(hass, ad)
        for _ in range(3):
            await _cycle(monkeypatch, stub, _manual_sell())
            assert stub._battery_arbitrage_active is False
            assert _status(stub) == "discharging", "a 0 W sale read selling"
        assert hass.writes(SALE) == [], "no write the range cuts to 0 W"
        assert hass.writes(MODE) == [], "Work mode left alone: no sale goes out"
        assert ad.last_intent is None

    async def test_the_row_names_the_setting(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, INVERTED))
        for _ in range(3):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert _rows(stub) == [(NO_SALE_VERB, RC.BATTERY_SALE_NO_MINUS)], "one row, on the change"
        rec = stub.decision_log.records()[0]
        assert rec["params"] == {}
        assert "Plus discharges, minus charges" in rec["text"]
        live = stub._last_battery_decisions["b1"]
        assert (live["unsent"], live["unsent_code"]) == (NO_SALE_VERB, RC.BATTERY_SALE_NO_MINUS)
        now = current(KIND_BATTERY, "b1", stub)
        assert now["reason_code"] == RC.BATTERY_SALE_NO_MINUS

    async def test_an_old_row_keeps_its_reason(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, INVERTED))
        await _cycle(monkeypatch, stub, _manual_sell())
        stub.decision_log = None     # the live answer alone
        now = current(KIND_BATTERY, "b1", stub)
        assert now["live"] is True
        assert (now["new"], now["reason_code"]) == (NO_SALE_VERB, RC.BATTERY_SALE_NO_MINUS)

    async def test_twin_plus_discharges_sells(self, monkeypatch):
        """The fix the reply gave: "Plus discharges, minus charges". Work
        mode goes to Custom mode, then the sale goes out as a plus number."""
        hass = _Hass()
        ad = _battery(hass, SIGNED)
        assert ad.supports_forced_discharge is True
        stub = _stub(hass, ad)
        for _ in range(2):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert hass._states[MODE].state == "Custom mode"
        assert [c[2]["value"] for c in hass.writes(SALE)] == [5000.0]
        assert stub._battery_arbitrage_active is True
        assert _status(stub) == "selling"
        assert "unsent" not in stub._last_battery_decisions["b1"]

    async def test_twin_a_signed_range_sells_inverted(self, monkeypatch):
        """Victron's grid setpoint takes both signs: inverted sends −5000."""
        hass = _Hass(lo=-MAX_W)
        stub = _stub(hass, _battery(hass, INVERTED))
        for _ in range(2):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert [c[2]["value"] for c in hass.writes(SALE)] == [-5000.0]
        assert stub._battery_arbitrage_active is True

    def test_an_entity_not_loaded_yet_is_not_refused(self):
        """No state, no range: SEM cannot tell, so the sale is as before
        (the write path holds it until the entity reads, #1479)."""
        ad = _battery(_Hass(loaded=False), INVERTED)
        assert ad.forced_sign_cut(BatteryIntent.FORCE_DISCHARGE) == ""
        assert ad.supports_forced_discharge is True

    async def test_watch_only_says_the_same(self):
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        sc = _sc()
        await actuate_battery(_manual_sell(), ad, observer=True, controller=sc)
        row = sc.observer_decisions["battery:b1"]
        assert (row["action"], row["reason_code"], row["power_w"]) == (
            NO_SALE_VERB, RC.BATTERY_SALE_NO_MINUS, 0.0)
        assert hass.writes() == []

    def test_the_plan_and_the_split_ask_the_same_rule(self):
        """#1570's plan reads ``supports_forced_discharge``, and so does the
        sale split: a battery that cannot sell gets no share."""
        hass = _Hass()
        bare, able = _battery(hass, INVERTED), _battery(hass, SIGNED)
        cfg = {"battery_mode": "auto"}
        assert sale_surface_count([(cfg, bare), (cfg, able)]) == 1
        stub = MagicMock()
        stub._live_battery_adapters = lambda: [("b1", bare)]
        assert SEMCoordinator._sale_command_set(stub, None) is False
        stub._live_battery_adapters = lambda: [("b1", able)]
        assert SEMCoordinator._sale_command_set(stub, None) is True

    async def test_the_log_line_comes_once(self, caplog):
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        sc = _sc()
        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                await actuate_battery(_manual_sell(), ad, controller=sc)
        lines = [r.getMessage() for r in caplog.records if "sale dropped" in r.getMessage()]
        assert len(lines) == 1
        assert "takes no minus numbers" in lines[0] and "Plus discharges, minus charges" in lines[0]


# ─────────────────────────────────────────────────────────────────
# 2b. (review) A sale of SEM's own that stands when the cut appears
# ─────────────────────────────────────────────────────────────────

class TestWhatSemStartedIsStopped:
    """The cut drops the sale, so nothing else would end one SEM started
    before it: it is stopped once (a 0 W stop is never cut)."""

    async def test_a_cut_under_a_running_sale_stops_it_once(self, monkeypatch):
        hass = _Hass()
        ad = _battery(hass, SIGNED)
        stub = _stub(hass, ad)
        for _ in range(2):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert ad._sem_forced_discharge is True
        hass.lo, hass.hi = -MAX_W, 0.0        # the range changes under the sale
        hass._states[SALE] = hass._num(5000.0)
        hass.calls.clear()
        await _cycle(monkeypatch, stub, _manual_sell())
        assert [c[2]["value"] for c in hass.writes(SALE)] == [0.0], "the sale SEM sent stops"
        assert hass._states[MODE].state == "Self-consumption mode"
        assert ad._sem_forced_discharge is False
        assert stub._battery_arbitrage_active is False
        assert _rows(stub)[-1] == (NO_SALE_VERB, RC.BATTERY_SALE_NO_PLUS)
        hass.calls.clear()
        for _ in range(2):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes() == [], "once, not every cycle"

    async def test_the_entity_loads_after_work_mode_switched(self, monkeypatch):
        """Startup: Work mode loads first, so the sale switches it to Custom
        mode and holds the setpoint for the number. The number then loads
        with its range from 0: Work mode is handed back, the setpoint zeroed."""
        hass = _Hass(loaded=False)
        ad = _battery(hass, INVERTED)
        stub = _stub(hass, ad)
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass._states[MODE].state == "Custom mode"
        assert hass.writes(SALE) == []
        hass._states[SALE] = hass._num(3000.0)    # loads, with an old value
        await _cycle(monkeypatch, stub, _manual_sell())
        assert [c[2]["value"] for c in hass.writes(SALE)] == [0.0]
        assert hass._states[MODE].state == "Self-consumption mode"
        hass.calls.clear()
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes() == []

    async def test_twin_nothing_of_sems_stands_sends_no_stop(self, monkeypatch):
        """The reporter's own case: SEM never started a sale, so the cut
        sends nothing at all (the first test of the reporter's battery)."""
        hass = _Hass()
        stub = _stub(hass, _battery(hass, INVERTED))
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes() == []

    @pytest.mark.parametrize("observer", [False, True])
    async def test_a_charge_sem_started_is_stopped_live_only(self, observer):
        hass = _Hass(lo=-MAX_W)
        ad = _battery(hass, SIGNED, battery_setpoint_bidirectional=True)
        sc = _sc()
        for _ in range(2):
            await actuate_battery(_manual_charge(), ad, controller=sc)
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE
        hass.lo = 0.0                              # now a range from 0
        hass._states[SALE] = hass._num(-3000.0)
        hass.calls.clear()
        await actuate_battery(_manual_charge(), ad, observer=observer, controller=sc)
        if observer:
            assert hass.writes() == [], "watch-only sends nothing"
        else:
            assert [c[2]["value"] for c in hass.writes(SALE)] == [0.0]
            assert ad.last_intent is BatteryIntent.STOP_FORCE_CHARGE


# ─────────────────────────────────────────────────────────────────
# 3. The one write
# ─────────────────────────────────────────────────────────────────

class TestTheOneWrite:
    """Every setpoint goes through ``_write_force_discharge``. A value the
    range cuts to 0 W is refused there too, whoever asks."""

    async def test_the_same_value_check_cannot_hide_the_cut(self, caplog):
        """The bug's path: the 0 W the range made equals the 0 W written
        before, so the old write sent nothing and said it landed."""
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        ad._last_force_discharge_w = 0.0
        with caplog.at_level(logging.WARNING):
            assert await ad._write_force_discharge(5000.0) is False
        assert hass.writes() == []
        assert ad._last_force_discharge_w == 0.0, "nothing new is on the entity"
        assert ad._force_discharge_failures == 0, "not the device's fault: no strike"
        assert "Plus discharges, minus charges" in ad.last_error
        assert any("takes no minus numbers" in r.getMessage() and SALE in r.getMessage()
                   for r in caplog.records)

    async def test_the_sale_keeps_its_own_text(self):
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        await ad._send_sale(5000.0)
        assert ad.last_intent is None and ad._sale_sent is False
        assert "How SEM sends the power value" in ad.last_error

    async def test_a_later_failure_has_its_own_text(self):
        """(review) The cut's text is this write's: a later write refused
        for another reason (the entity unreadable) says its own."""
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        await ad._send_sale(5000.0)
        assert "How SEM sends the power value" in ad.last_error
        hass._states[SALE] = SimpleNamespace(
            state="unavailable", attributes={"min": -MAX_W, "max": MAX_W})
        await ad._send_sale(5000.0)
        assert ad.last_error == "write_force_discharge failed"

    async def test_a_zero_still_goes_out(self):
        hass = _Hass()
        ad = _battery(hass, INVERTED)
        assert await ad._write_force_discharge(0.0) is True
        assert [c[2]["value"] for c in hass.writes(SALE)] == [0.0]

    async def test_twin_a_signed_write_goes_out(self):
        hass = _Hass()
        ad = _battery(hass, SIGNED)
        assert await ad._write_force_discharge(5000.0) is True
        assert [c[2]["value"] for c in hass.writes(SALE)] == [5000.0]
        assert not ad._sign_cut_refused


# ─────────────────────────────────────────────────────────────────
# 4. The sibling: a charge through the same setpoint
# ─────────────────────────────────────────────────────────────────

class TestTheChargeOnTheSetpoint:
    """Bidirectional: a charge writes minus watts to the same entity. On a
    range from 0 it was cut to 0 W and recorded as a charge."""

    @pytest.mark.parametrize("observer", [False, True])
    async def test_a_charge_the_range_cuts_says_so(self, observer):
        hass = _Hass()
        ad = _battery(hass, SIGNED, battery_setpoint_bidirectional=True)
        assert ad.forced_sign_cut(BatteryIntent.FORCE_CHARGE) == SIGN_NO_MINUS
        assert ad.supports_forced_charge is False
        assert ad.charge_command_configured is False, "the plan asks the same rule"
        sc = _sc()
        await actuate_battery(_manual_charge(), ad, observer=observer, controller=sc)
        rec = sc.decision_log.records()[0]
        assert (rec["new"], rec["reason_code"]) == (NO_CHARGE_VERB, RC.BATTERY_CHARGE_SIGN)
        assert "Bidirectional setpoint" in rec["text"]
        assert hass.writes() == []
        assert ad.last_intent is None

    async def test_the_one_write_refuses_the_charge(self):
        hass = _Hass()
        ad = _battery(hass, SIGNED, battery_setpoint_bidirectional=True)
        await ad._enter_active_strategy()
        hass.calls.clear()
        await GenericBatteryAdapter.command_force_charge(ad, 100.0, 3000.0, 60)
        assert hass.writes(SALE) == []
        assert ad.last_intent is None
        assert "grid charge cannot go out" in ad.last_error

    async def test_twin_a_signed_range_charges(self):
        hass = _Hass(lo=-MAX_W)
        ad = _battery(hass, SIGNED, battery_setpoint_bidirectional=True)
        assert ad.supports_forced_charge is True
        await actuate_battery(_manual_charge(), ad)          # Work mode first
        await actuate_battery(_manual_charge(), ad)
        assert [c[2]["value"] for c in hass.writes(SALE)] == [-3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE

    def test_twin_inverted_charges_on_a_range_from_0(self):
        """Inverted sends a charge as a plus number: the range takes it,
        and it is the sale that cannot go out."""
        ad = _battery(_Hass(), INVERTED, battery_setpoint_bidirectional=True)
        assert ad.forced_sign_cut(BatteryIntent.FORCE_CHARGE) == ""
        assert ad.supports_forced_charge is True
        assert ad.supports_forced_discharge is False

    def test_not_bidirectional_charges_another_way(self):
        ad = _battery(_Hass(), SIGNED)
        assert ad.forced_sign_cut(BatteryIntent.FORCE_CHARGE) == ""


# ─────────────────────────────────────────────────────────────────
# 5. Huawei's number path, and the rule's reason codes
# ─────────────────────────────────────────────────────────────────

class TestOtherAdapters:

    def _huawei(self, hass, **extra):
        cfg = {"battery_force_discharge_control_entity": SALE,
               "battery_setpoint_model": INVERTED,
               "battery_max_discharge_power": 5000.0}
        cfg.update(extra)
        return HuaweiBatteryAdapter(hass, cfg)

    def test_huawei_number_path_asks_the_sign(self):
        hass = _Hass()
        assert self._huawei(hass).supports_forced_discharge is False
        assert self._huawei(hass, battery_setpoint_model=SIGNED).supports_forced_discharge is True

    def test_huawei_service_path_writes_no_number(self):
        ad = self._huawei(_Hass(), inverter_device_id="dev1")
        assert ad.forced_sign_cut(BatteryIntent.FORCE_DISCHARGE) == ""
        assert ad.supports_forced_discharge is True

    def test_codes_and_texts(self):
        bare = _battery(_Hass(), INVERTED)
        assert sign_cut(_manual_sell(), bare) == SIGN_NO_MINUS
        assert unsent_verb(_manual_sell(), bare) == NO_SALE_VERB
        assert unsent_code(_manual_sell(), bare, NO_SALE_VERB) == RC.BATTERY_SALE_NO_MINUS
        assert "Plus discharges, minus charges" in unsent_why(_manual_sell(), bare)
        # a range with no plus side: the other setting
        neg = _Hass()
        neg._states[SALE] = SimpleNamespace(state="0", attributes={
            "unit_of_measurement": "W", "min": -MAX_W, "max": 0.0})
        only_minus = _battery(neg, SIGNED)
        assert unsent_code(_manual_sell(), only_minus, NO_SALE_VERB) == RC.BATTERY_SALE_NO_PLUS
        assert "Plus charges, minus discharges" in unsent_why(_manual_sell(), only_minus)
        # no cut: the #1569 reasons stay
        none = GenericBatteryAdapter(_Hass(), {"battery_max_discharge_power": 5000.0})
        assert unsent_code(_manual_sell(), none, NO_SALE_VERB) == RC.BATTERY_NO_SALE
        assert unsent_code(_manual_charge(), none, NO_CHARGE_VERB) == RC.BATTERY_NO_CHARGE
        # a test double that does not say has no cut
        assert sign_cut(_manual_sell(), MagicMock()) == ""


# ─────────────────────────────────────────────────────────────────
# 6. The words
# ─────────────────────────────────────────────────────────────────

_CODES = (RC.BATTERY_SALE_NO_MINUS, RC.BATTERY_SALE_NO_PLUS, RC.BATTERY_CHARGE_SIGN)


def test_every_language_names_its_own_settings():
    tr = json.loads((ROOT / "dashboard" / "translations.json").read_text("utf-8"))
    assert len(tr) == 16
    for lang, t in tr.items():
        minus, plus, charge = (t[f"why_reason_{c}"] for c in _CODES)
        if lang != "en":
            assert (minus, plus, charge) != tuple(tr["en"][f"why_reason_{c}"] for c in _CODES)
        for text in (minus, plus, charge):
            assert t["config_force_discharge_entity"] in text, lang
        for text in (minus, plus):
            assert t["config_setpoint_model"] in text, lang
        assert t["config_setpoint_model_signed"] in minus, lang
        assert t["config_setpoint_model_inverted"] in plus, lang
        # (review) the other sign setting moves the cut to the sale: the
        # charge names only the switch that fixes it
        assert t["config_battery_bidirectional"] in charge, lang
        assert t["config_setpoint_model"] not in charge, lang


def test_the_shipped_card_reads_the_rows_own_reason():
    dist = (ROOT / "dashboard" / "card" / "dist" / "sem-cards.js").read_text("utf-8")
    for code in _CODES:
        assert code in dist, code


def test_diagnostics_say_what_the_range_lacks():
    from custom_components.solar_energy_management.coordinator.battery_diag import (
        battery_actuation_diag,
    )
    hass = _Hass()
    coord = SimpleNamespace(_battery_adapters={
        "b1": _battery(hass, INVERTED),
        "b2": _battery(hass, SIGNED, battery_setpoint_bidirectional=True),
        "b3": _battery(hass, SIGNED)})
    out = battery_actuation_diag(hass, coord)
    assert out["b1"]["setpoint"]["sign_cut"] == {"sale": SIGN_NO_MINUS, "charge": ""}
    assert out["b1"]["verdicts"]["supports_forced_discharge"] is False
    assert out["b2"]["setpoint"]["sign_cut"] == {"sale": "", "charge": SIGN_NO_MINUS}
    assert out["b3"]["setpoint"]["sign_cut"] == {"sale": "", "charge": ""}
