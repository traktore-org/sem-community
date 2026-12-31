"""#1569 — Discharge said "Selling to grid" but SEM sent nothing.

A Solplanet battery with no Forcible-discharge power entity. The user picked
Discharge; the battery card said "sells to the grid" and "Selling to grid"
while 0.3 kW went to the house. SEM dropped the sale with one log line.

Root shape: the status word was built from the DECISION (``FORCE_DISCHARGE``
set ``_battery_arbitrage_active``), never from what went out. The actuator
dropped the sale for the adapter (``unsent_why``), wrote no row, and every
reader of the decision took it as sent (class 192).

Pinned here:

* the reporter's battery through the real battery pipeline: no "selling",
  the row says ``no_sale`` with its own reason, it stays the battery's
  current reason, and the live answer keeps it after the row ages out;
* the user's charge still keeps its sun (``_battery_commanded``, review);
* "selling" is a sale that went out and stands (``sale_stands``): not for
  a refused start; in watch-only or a yield, only a sale sent before;
* the twins: a battery with a sale control sells and says so;
* the forced charge the adapter cannot take says ``no_charge``;
* the plan's sale window reads "selling" only while a battery sells;
* the log line comes once, not every cycle;
* the words in 16 languages.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import reason_codes as RC
from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery, sale_stands, unsent_verb,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision, BatteryIntent, BatteryPower,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.decision_log import (
    KIND_BATTERY, NO_CHARGE_VERB, NO_SALE_VERB, current,
)
from custom_components.solar_energy_management.coordinator.forecast_sell import (
    shown_sell_state,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence,
)
from custom_components.solar_energy_management.coordinator.surplus_controller import (
    SurplusController,
)
from custom_components.solar_energy_management.coordinator.types import PowerReadings
from custom_components.solar_energy_management.utils.log_gate import reset_log_gate

ROOT = Path(__file__).resolve().parents[1]
LIMIT = "number.battery_max_discharge"
SALE = "number.battery_forcible_discharge_power"
MAX_W = 5000.0


@pytest.fixture(autouse=True)
def _gate():
    reset_log_gate()
    yield
    reset_log_gate()


class _Hass:
    """Numbers that take what is written; every call kept. ``refuse``: the
    sale entity raises on a write, as a device that does not take it."""

    def __init__(self, refuse: bool = False):
        self.calls: list = []
        self.refuse = refuse
        self._states = {LIMIT: self._num(MAX_W), SALE: self._num(0.0)}
        self.states = SimpleNamespace(get=self._states.get,
                                      async_all=lambda *a, **k: [])
        self.services = SimpleNamespace(async_call=self._call)
        self.data = {}

    @staticmethod
    def _num(w):
        return SimpleNamespace(state=str(w), attributes={
            "unit_of_measurement": "W", "min": 0.0, "max": MAX_W})

    async def _call(self, domain, service, data=None, **kw):
        data = dict(data or {})
        self.calls.append((domain, service, data))
        ent = data.get("entity_id")
        if self.refuse and ent == SALE:
            raise RuntimeError("Not supported by device")
        if service == "set_value" and ent in self._states:
            self._states[ent] = self._num(float(data["value"]))

    def writes(self, ent=None):
        return [c for c in self.calls if c[1] == "set_value"
                and (ent is None or c[2].get("entity_id") == ent)]


def _battery(hass, *, sale: bool):
    """The reporter's setup: a discharge limit, and a sale control or not."""
    cfg = {"battery_discharge_control_entity": LIMIT,
           "battery_max_discharge_power": MAX_W,
           "battery_max_charge_power": MAX_W}
    if sale:
        cfg["battery_force_discharge_control_entity"] = SALE
    return GenericBatteryAdapter(hass, cfg)


def _manual_sell(bid="b1"):
    """What ``decide_battery`` returns for Discharge above the reserve."""
    return BatteryDecision(
        battery_id=bid, intent=BatteryIntent.FORCE_DISCHARGE,
        discharge_power_w=MAX_W, floor_soc=20.0,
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


def _stub(hass, adapter, *, observer=False, yielded=False):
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
    stub._apply_export_decision = AsyncMock()
    stub._finish_manual_battery_modes = lambda *a, **k: None
    stub._arbitrage_enabled = lambda n: False
    stub._energy_plan_actuation = False
    stub._cycle_fleet_state = None
    stub.external_yielding = lambda key: yielded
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
    """The battery status word, from the reporter's 0.3 kW to the house."""
    power = PowerReadings(battery_power=-300.0, battery_charge_power=0.0,
                          battery_discharge_power=300.0, battery_soc=70.0)
    return SEMCoordinator._build_system_status(stub, power, "idle").battery_status


def _rows(stub):
    return [(r["new"].split(" ")[0], r["reason_code"])
            for r in stub.decision_log.records()]


# ─────────────────────────────────────────────────────────────────
# 1. The reporter's battery, through the real pipeline
# ─────────────────────────────────────────────────────────────────

class TestTheReportersBattery:

    async def test_discharge_with_no_sale_control_is_not_selling(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=False))
        for _ in range(3):
            await _cycle(monkeypatch, stub, _manual_sell())
            assert stub._battery_arbitrage_active is False
            assert _status(stub) == "discharging", "a sale nobody sent read selling"
        assert hass.writes(SALE) == []

    async def test_the_row_says_sem_cannot_sell(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=False))
        for _ in range(3):
            await _cycle(monkeypatch, stub, _manual_sell())
        assert _rows(stub) == [(NO_SALE_VERB, RC.BATTERY_NO_SALE)], "one row, on the change"
        rec = stub.decision_log.records()[0]
        assert rec["params"] == {}, "the sale's numbers do not ride along"
        assert stub._last_battery_decisions["b1"]["unsent"] == NO_SALE_VERB
        now = current(KIND_BATTERY, "b1", stub)
        assert now.get("live") is not True, "the row is the battery's current reason"
        assert now["reason_code"] == RC.BATTERY_NO_SALE

    async def test_the_users_charge_still_keeps_its_sun(self, monkeypatch):
        """(review) ``_battery_commanded`` keeps the pack's own solar charge
        from loads and the car (U6). The user asked for the charge; that SEM
        cannot take it from the grid does not hand its sun away."""
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=False))
        await _cycle(monkeypatch, stub, _manual_charge())
        assert stub._last_battery_decisions["b1"]["unsent"] == NO_CHARGE_VERB
        assert SEMCoordinator._battery_commanded(stub) is True

    async def test_an_old_cannot_row_keeps_its_reason(self, monkeypatch):
        """After six hours the row is no longer current; the live answer
        still says why, so the Why? card keeps the sentence."""
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=False))
        await _cycle(monkeypatch, stub, _manual_sell())
        stub.decision_log = None     # no row at all: the live answer alone
        now = current(KIND_BATTERY, "b1", stub)
        assert now["live"] is True
        assert (now["new"], now["reason_code"]) == (NO_SALE_VERB, RC.BATTERY_NO_SALE)

    async def test_twin_a_battery_with_a_sale_control_sells(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=True))
        await _cycle(monkeypatch, stub, _manual_sell())
        assert [c[2]["value"] for c in hass.writes(SALE)] == [MAX_W]
        assert stub._battery_arbitrage_active is True
        assert _status(stub) == "selling"
        assert "unsent" not in stub._last_battery_decisions["b1"]
        assert _rows(stub) == [("force_discharge", RC.BATTERY_MANUAL_SELL)]

    async def test_watch_only_is_not_selling(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=True), observer=True)
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes() == []
        assert stub._battery_arbitrage_active is False
        assert _status(stub) == "discharging"

    async def test_a_yielded_battery_is_not_selling(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=True), yielded=True)
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes(SALE) == []
        assert stub._battery_arbitrage_active is False

    @pytest.mark.parametrize("mode", ["observer", "yielded"])
    async def test_a_sale_sent_before_still_stands(self, monkeypatch, mode):
        """(review) Watch-only or a yield turned on mid-sale sends no stop:
        the sale SEM sent stays on the inverter, and it is still selling."""
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=True))
        await _cycle(monkeypatch, stub, _manual_sell())
        if mode == "observer":
            stub._observer_mode = True
        else:
            stub.external_yielding = lambda key: True
        await _cycle(monkeypatch, stub, _manual_sell())
        assert len(hass.writes(SALE)) == 1, "nothing more went out"
        assert stub._battery_arbitrage_active is True

    async def test_a_refused_start_is_not_selling(self, monkeypatch):
        hass = _Hass(refuse=True)
        stub = _stub(hass, _battery(hass, sale=True))
        await _cycle(monkeypatch, stub, _manual_sell())
        assert hass.writes(SALE), "the sale was sent"
        assert stub._battery_arbitrage_active is False, "a refused sale read selling"

    async def test_a_sale_that_stops_ends_selling(self, monkeypatch):
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=True))
        await _cycle(monkeypatch, stub, _manual_sell())
        assert stub._battery_arbitrage_active is True
        await _cycle(monkeypatch, stub, BatteryDecision(
            battery_id="b1", intent=BatteryIntent.NORMAL, reason="auto",
            reason_code=RC.BATTERY_NORMAL))
        assert stub._battery_arbitrage_active is False


# ─────────────────────────────────────────────────────────────────
# 2. The plan's sale window
# ─────────────────────────────────────────────────────────────────

class TestTheSaleWindow:
    """The forecast spend's window is open: "selling" only if a battery
    sells in it."""

    async def _open_window(self, monkeypatch, sale: bool):
        from custom_components.solar_energy_management.coordinator import (
            forecast_sell,
        )
        hass = _Hass()
        stub = _stub(hass, _battery(hass, sale=sale))
        stub.config = {"forecast_spending_enabled": True,
                       "battery_max_discharge_power": MAX_W}
        stub._forecast_sell_active = True
        stub._planning_evidence = {}
        stub._tariff_provider = None
        stub._configured_export_rate = lambda: 0.1
        stub._active_export_threshold = lambda: None
        stub._energy_plan_shadow = {"forecast_sell": {"blocks": [
            {"start": "2026-12-29T15:00:00+01:00", "end": "2026-12-29T17:00:00+01:00"}]}}
        _open = SimpleNamespace(state=SimpleNamespace(value="discharging_arbitrage"),
                                reason="window open")
        monkeypatch.setattr(forecast_sell, "evaluate_forecast_sell",
                            lambda *a, **k: _open)
        await _cycle(monkeypatch, stub, _manual_sell())
        assert stub._forecast_sell_status["state"] == "selling", "the window is open"
        return shown_sell_state(stub._forecast_sell_status,
                                stub._battery_arbitrage_active)

    async def test_no_battery_sells_reads_planned(self, monkeypatch):
        assert await self._open_window(monkeypatch, sale=False) == "scheduled"

    async def test_twin_a_battery_sells_reads_selling(self, monkeypatch):
        assert await self._open_window(monkeypatch, sale=True) == "selling"

    def test_the_shown_state(self):
        open_ = {"state": "selling", "until": "2026-12-29T17:00:00+01:00"}
        assert shown_sell_state(open_, False) == "scheduled"
        assert shown_sell_state({"state": "selling", "until": None}, False) is None
        assert shown_sell_state(open_, True) == "selling"
        assert shown_sell_state({"state": "scheduled", "until": "x"}, False) == "scheduled"
        assert shown_sell_state(None, False) is None

    def test_the_card_reads_the_shown_state(self):
        """The sensor attribute is built by ``shown_sell_state``, not from
        the raw status (a source check: that builder is a long method)."""
        import ast
        src = (ROOT / "coordinator" / "coordinator.py").read_text("utf-8")
        hits = [n for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Assign) and any(
                    isinstance(t, ast.Subscript)
                    and getattr(t.slice, "value", None) == "battery_sell_state"
                    for t in n.targets)]
        assert len(hits) == 1
        call = hits[0].value
        assert isinstance(call, ast.Call) and getattr(call.func, "id", "") == "shown_sell_state"


# ─────────────────────────────────────────────────────────────────
# 3. The actuator's rows
# ─────────────────────────────────────────────────────────────────

class TestTheRows:

    @pytest.mark.parametrize("observer", [False, True])
    async def test_a_sale_the_battery_cannot_take(self, observer):
        hass = _Hass()
        ad = _battery(hass, sale=False)
        sc = _sc()
        await actuate_battery(_manual_sell(), ad, observer=observer, controller=sc)
        rec = sc.decision_log.records()[0]
        assert (rec["new"], rec["reason_code"], rec["observer"]) == (
            NO_SALE_VERB, RC.BATTERY_NO_SALE, observer)
        if observer:
            row = sc.observer_decisions["battery:b1"]
            assert row["action"] == NO_SALE_VERB and row["power_w"] == 0.0
            assert row["reason_code"] == RC.BATTERY_NO_SALE
        assert ad.last_intent is None, "nothing went out, so nothing is in force"
        assert hass.writes() == []

    @pytest.mark.parametrize("observer", [False, True])
    async def test_a_charge_the_battery_cannot_take(self, observer):
        hass = _Hass()
        ad = _battery(hass, sale=False)
        assert ad.supports_forced_charge is False
        sc = _sc()
        await actuate_battery(_manual_charge(), ad, observer=observer, controller=sc)
        rec = sc.decision_log.records()[0]
        assert (rec["new"], rec["reason_code"]) == (NO_CHARGE_VERB, RC.BATTERY_NO_CHARGE)
        assert rec["inputs"].get("target_soc") is None, "no charge target for a charge SEM cannot send"
        assert hass.writes() == []

    async def test_the_log_line_comes_once(self, caplog):
        hass = _Hass()
        ad = _battery(hass, sale=False)
        sc = _sc()
        with caplog.at_level(logging.WARNING):
            for _ in range(5):
                await actuate_battery(_manual_sell(), ad, controller=sc)
        lines = [r for r in caplog.records if "sale dropped" in r.getMessage()]
        assert len(lines) == 1, "a warning every cycle"

    def test_unsent_verb_follows_the_one_rule(self):
        hass = _Hass()
        bare, able = _battery(hass, sale=False), _battery(hass, sale=True)
        assert unsent_verb(_manual_sell(), bare) == NO_SALE_VERB
        assert unsent_verb(_manual_sell(), able) is None
        assert unsent_verb(_manual_charge(), bare) == NO_CHARGE_VERB
        # a limit is not here: its command still runs (#1427)
        limit = BatteryDecision(battery_id="b1", intent=BatteryIntent.LIMIT_DISCHARGE,
                                discharge_limit_w=0.0, reason="hold",
                                reason_code=RC.BATTERY_NO_LIMIT)
        assert unsent_verb(limit, _battery(_Hass(), sale=False)) is None

    async def test_sale_stands_reads_what_landed(self):
        hass = _Hass()
        ad = _battery(hass, sale=True)
        d = _manual_sell()
        assert sale_stands(d, ad) is False, "nothing sent yet"
        await actuate_battery(d, ad)
        assert sale_stands(d, ad) is True
        # watch-only and a yield send nothing: the sale sent before stands
        assert sale_stands(d, ad, observer=True) is True
        assert sale_stands(d, ad, yielded=True) is True
        assert sale_stands(_manual_charge(), ad) is False
        fresh = _battery(_Hass(), sale=True)
        assert sale_stands(d, fresh, observer=True) is False, "watch-only sent none"

    def test_huaweis_own_flag_is_not_a_landed_sale(self):
        """(review) Huawei's number path sets ``_forcible_discharging``
        after a write that failed; only what landed counts."""
        ad = _battery(_Hass(), sale=True)
        ad._forcible_discharging = True
        assert sale_stands(_manual_sell(), ad) is False


# ─────────────────────────────────────────────────────────────────
# 4. The words
# ─────────────────────────────────────────────────────────────────

_KEYS = ("why_verb_no_sale", "next_act_no_sale", f"why_reason_{RC.BATTERY_NO_SALE}",
         "why_verb_no_charge", "next_act_no_charge", f"why_reason_{RC.BATTERY_NO_CHARGE}")


def test_every_language_has_the_new_words():
    tr = json.loads((ROOT / "dashboard" / "translations.json").read_text("utf-8"))
    assert len(tr) == 16
    for lang, table in tr.items():
        for key in _KEYS:
            assert table.get(key), f"{lang} has no {key}"
            if lang != "en":
                assert table[key] != tr["en"][key], f"{lang} {key} is English"
        # the sale's reason names the field to check, in the language's own words
        assert table["config_force_discharge_entity"] in table[f"why_reason_{RC.BATTERY_NO_SALE}"], lang
    # the sale's own words are not reused: SEM cannot sell
    assert tr["en"]["next_act_no_sale"] != tr["en"]["next_act_force_discharge"]
