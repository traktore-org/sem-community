"""#1570 — the plan planned a sale for a battery that cannot sell.

With arbitrage or the forecast spend on but no Forcible-discharge power
entity, the plan still added a sale block. The Plan card showed it with its
money, the sale window said "scheduled", and SEM sent nothing in it (#1569
drops the sale and says "cannot sell").

Root shape: the planner never asked the batteries. The grid charge asks
(``charge_command_configured``, #1367); the sale did not. Now the plan asks
``_sale_command_set`` (the rule the actuator drops a sale by,
``supports_forced_discharge``) and plans no sale when no battery takes one.

Pinned here:

* the one question: each way a fleet can or cannot be asked, and the real
  adapters (the reporter's battery, its twin with a sale control, a sale
  control withdrawn after refusals, Huawei by device);
* the whole plan: no arbitrage cycle, blocks or money, no shadow buy, no
  forecast-spend block, and the reason the card shows; the twin with a sale
  control keeps all of it; could not ask plans as before;
* the live gates stay closed on that plan, and the sale window says nothing;
* the ask signature and the decision core move with it, so the plan made
  before the adapters were built is made again;
* the card's words.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


from custom_components.solar_energy_management.coordinator import arbitrage as arb_mod
from custom_components.solar_energy_management.coordinator import coordinator as coord_mod
from custom_components.solar_energy_management.coordinator import ev_night_targets
from custom_components.solar_energy_management.coordinator.arbitrage import (
    NO_SALE_CONTROL, ArbitrageAdvice,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import stand_in
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.goodwe import (
    GoodWeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator, demand_signature_changed, plan_decision_core,
)
from custom_components.solar_energy_management.coordinator.energy_plan_actuation import (
    arbitrage_sell_gate, forecast_sell_gate,
)
from custom_components.solar_energy_management.coordinator.energy_plan_assembly import (
    plan_no_sale,
)

from .test_638_shadow_mode import (  # noqa: F401 — fixtures come along
    _DayCapableTime, _fake_self, _idle_load, _power,
)
from .test_1311_battery_grid_charge_night_only import (
    _MiddayAndNightCheap, _scheduler,
)

ROOT = Path(__file__).resolve().parents[1]
TZ = coord_mod.dt_util.DEFAULT_TIME_ZONE
NOW = datetime(2026, 7, 29, 17, 0, tzinfo=TZ)
LIMIT = "number.battery_max_discharge"
SALE = "number.battery_forcible_discharge_power"


def _ad(ok):
    return SimpleNamespace(supports_forced_discharge=ok)


def _ask(adapters, power=None):
    fake = SimpleNamespace(_live_battery_adapters=lambda: list(adapters.items()))
    return SEMCoordinator._sale_command_set(fake, power)


# ── the one question ─────────────────────────────────────────────────────

class TestTheQuestion:
    def test_no_battery_takes_a_sale(self):
        assert _ask({"b1": _ad(False)}) is False
        assert _ask({"b1": _ad(False), "b2": _ad(False)}) is False

    def test_one_battery_that_sells_is_enough(self):
        # the live split shares the sale out over the ones that sell (#1182)
        assert _ask({"b1": _ad(True)}) is True
        assert _ask({"b1": _ad(False), "b2": _ad(True)}) is True

    def test_could_not_ask_is_not_a_no(self):
        assert _ask({}) is None                                # none built yet
        assert _ask({"b1": _ad(None)}) is None                 # no bool
        assert _ask({"b1": _ad(False)},
                    SimpleNamespace(batteries={"b1": 1, "b2": 2})) is None

        class _Boom:
            @property
            def supports_forced_discharge(self):
                raise RuntimeError("entity gone")
        assert _ask({"b1": _Boom()}) is None
        assert plan_no_sale(SimpleNamespace(
            _sale_command_set=lambda power=None: 1 / 0)) is False

    def test_a_host_that_cannot_ask_plans_as_before(self):
        assert plan_no_sale(SimpleNamespace()) is False
        assert plan_no_sale(SimpleNamespace(_sale_command_set=lambda power=None: None)) is False
        assert plan_no_sale(SimpleNamespace(_sale_command_set=lambda power=None: False)) is True


class TestTheRealAdapters:
    """The answer is the adapter's own, the one the actuator drops a sale by."""

    def _generic(self, sale):
        cfg = {"battery_discharge_control_entity": LIMIT,
               "battery_max_discharge_power": 5000.0,
               "battery_max_charge_power": 5000.0}
        if sale:
            cfg["battery_force_discharge_control_entity"] = SALE
        return GenericBatteryAdapter(MagicMock(), cfg)

    def test_the_reporters_battery_cannot_sell(self):
        assert _ask({"b1": self._generic(sale=False)}) is False

    def test_its_twin_with_a_sale_control_can(self):
        assert _ask({"b1": self._generic(sale=True)}) is True

    def test_a_sale_control_withdrawn_after_refusals_cannot(self):
        ad = self._generic(sale=True)
        ad._force_discharge_failures = ad.FORCE_DISCHARGE_FAILURE_LIMIT   # (#840)
        assert _ask({"b1": ad}) is False

    def test_huawei_sells_by_its_device(self):
        ad = HuaweiBatteryAdapter(MagicMock(), {"inverter_device_id": "dev1"})
        assert _ask({"b1": ad}) is True

    def test_goodwe_answers_by_its_sale_control(self):
        assert _ask({"b1": GoodWeBatteryAdapter(MagicMock(), {})}) is False
        assert _ask({"b1": GoodWeBatteryAdapter(
            MagicMock(), {"battery_force_discharge_control_entity": SALE})}) is True


class _Entries:
    """``hass.config_entries`` with one entry per domain, or none."""

    def __init__(self, domains, disabled=False):
        self._d, self._off = set(domains), disabled

    def async_entries(self, domain):
        return ([SimpleNamespace(disabled_by="user" if self._off else None)]
                if domain in self._d else [])


class TestAStandInIsNotTheBattery:
    """(review) Before huawei_solar or goodwe has loaded, the cycle caches a
    generic adapter and swaps it later. Its "no" is its own, not the
    battery's: the plan could not ask yet."""

    def _stand_in(self, domains=("huawei_solar",), disabled=False, **cfg):
        hass = SimpleNamespace(config_entries=_Entries(domains, disabled), data={})
        return GenericBatteryAdapter(hass, {"battery_discharge_control_entity": LIMIT, **cfg})

    def test_a_generic_adapter_while_its_brand_loads_could_not_ask(self):
        ad = self._stand_in()
        assert ad.supports_forced_discharge is False and stand_in(ad) is True
        assert _ask({"b1": ad}) is None

    def test_the_grid_charge_asks_the_same(self):
        ad = self._stand_in(domains=("goodwe",))
        assert ad.charge_command_configured is False
        fake = SimpleNamespace(_live_battery_adapters=lambda: [("b1", ad)])
        assert SEMCoordinator._charge_command_share(fake, None) is None

    def test_twins_that_are_the_battery_itself(self):
        # no brand at all (the reporter), a disabled brand, a generic pin,
        # a battery with its own control surface (#531), a real brand adapter
        for ad in (self._stand_in(domains=()),
                   self._stand_in(disabled=True),
                   self._stand_in(battery_charge_platform="generic"),
                   self._stand_in(battery_strategy_control_entity="select.mode")):
            assert stand_in(ad) is False
            assert _ask({"b1": ad}) is False
        assert stand_in(HuaweiBatteryAdapter(MagicMock(), {})) is False
        assert stand_in(GenericBatteryAdapter(MagicMock(), {})) is False, "no list of entries"


class TestTheLastAnswerHolds:
    """(review) A cycle that cannot ask keeps the last answer, and after a
    restart the saved plan's, so a restored plan is not made again."""

    def test_could_not_ask_keeps_the_last_answer(self):
        answers = iter([False, None, True, None])
        host = SimpleNamespace(_sale_command_set=lambda power=None: next(answers))
        assert [plan_no_sale(host) for _ in range(4)] == [True, True, False, False]

    def test_after_a_restart_the_saved_plan_answers(self):
        for saved, want in (((("price", ()), ("no_sale", True)), True),
                            ((("price", ()), ("no_sale", False)), False),
                            ((("price", ()),), False), (None, False)):
            host = SimpleNamespace(_sale_command_set=lambda power=None: None,
                                   _plan_ev_conn_sig=saved)
            assert plan_no_sale(host) is want, saved

    def test_the_answer_moves_the_ask(self):
        base = (("conn", ()), ("price", ()), ("keep_pack", False))
        assert demand_signature_changed(base + (("no_sale", False),),
                                        base + (("no_sale", True),)) is True
        assert demand_signature_changed(base + (("no_sale", True),),
                                        base + (("no_sale", True),)) is False


# ── the whole plan ───────────────────────────────────────────────────────

class _Time(_DayCapableTime):
    def get_offset_time(self, hhmm):
        h, m = (int(x) for x in str(hhmm).split(":"))
        return NOW.replace(hour=h, minute=m, second=0, microsecond=0)


def _advice(*a, **k):
    """A cycle the advisor would plan: buy tonight, deliver tomorrow."""
    buy = NOW.replace(hour=23)
    sell = NOW.replace(hour=7) + timedelta(days=1)
    return ArbitrageAdvice(
        opportunity=True, charge_kwh=4.0, est_profit=1.2,
        reason="buy 4.0 kWh @ ~0.10, deliver 3.7 kWh @ ~0.50 — est +1.20",
        charge_blocks=[{"start": buy, "end": buy + timedelta(hours=1),
                        "kwh": 4.0, "price": 0.10}],
        discharge_blocks=[{"start": sell, "end": sell + timedelta(hours=1),
                           "kwh": 3.7, "price": 0.50}],
        max_buy_price=0.3)


def _plan(monkeypatch, adapters, *, with_ask=True, deficit=0.0, arb_on=True):
    monkeypatch.setattr(ev_night_targets, "build_night_target_map",
                        lambda coord, energy: {})
    monkeypatch.setattr(arb_mod, "arbitrage_advice", _advice)
    monkeypatch.setattr(coord_mod.dt_util, "now", lambda *a, **k: NOW)
    fake = _fake_self(devices=[_idle_load()])   # a ready world
    fake.time_manager = _Time()
    fake._tariff_provider = _MiddayAndNightCheap()
    fake.config.update({"forecast_spending_enabled": True,
                        "battery_grid_arbitrage_enabled": arb_on,
                        "arbitrage_shadow_demand": True})
    fake._battery_scheduler_config = SimpleNamespace(arbitrage_enabled=arb_on)
    fake._planning_evidence = {"battery_spendable_kwh": 3.0}
    fake._live_battery_adapters = lambda: list(adapters.items())
    fake._pack_share_kwh = lambda bid, power=None: 10.0
    fake._charge_command_share = (
        lambda power=None: SEMCoordinator._charge_command_share(fake, power))
    if with_ask:
        fake._sale_command_set = (
            lambda power=None: SEMCoordinator._sale_command_set(fake, power))
    SEMCoordinator._shadow_energy_plan(
        fake, _scheduler(SchedulerState.SCHEDULED, deficit),
        energy=MagicMock(), power=_power())
    return fake._energy_plan_shadow


class TestThePlan:
    def test_the_twin_with_a_sale_control_plans_both_sales(self, monkeypatch):
        plan = _plan(monkeypatch, {"b1": _ad(True)})
        arb = plan["arbitrage"]
        assert arb["opportunity"] is True and arb["est_profit"] == 1.2
        assert arb["discharge_blocks"] and arb["charge_blocks"]
        assert arb["reason_code"] is None
        assert plan["forecast_sell"]["blocks"], "the spend block is planned"
        assert any(d["id"] == "arbitrage:battery" for d in plan["demands"])

    @pytest.mark.parametrize("deficit", [0.0, 4.0], ids=["quiet", "packed"])
    def test_no_battery_can_sell_means_no_sale_and_no_money(self, monkeypatch, deficit):
        plan = _plan(monkeypatch, {"b1": _ad(False)}, deficit=deficit)
        assert bool(plan.get("demands")) is (deficit > 0), "the path named"
        arb = plan["arbitrage"]
        assert arb["enabled"] is True, "the user's switch is still on"
        assert arb["opportunity"] is False
        assert arb["est_profit"] == 0.0 and arb["charge_kwh"] == 0.0
        assert arb["discharge_blocks"] == [] and arb["charge_blocks"] == []
        assert arb["reason_code"] == NO_SALE_CONTROL
        assert plan.get("forecast_sell") is None, "no spend block"
        assert not any(d["id"] == "arbitrage:battery"
                       for d in plan.get("demands") or []), "no buy for a sale nobody sends"

    def test_with_arbitrage_off_the_closed_advice_carries_no_sale_either(self, monkeypatch):
        plan = _plan(monkeypatch, {"b1": _ad(False)}, arb_on=False)
        arb = plan["arbitrage"]
        assert arb["enabled"] is False
        assert arb["discharge_blocks"] == [] and arb["reason_code"] == NO_SALE_CONTROL
        twin = _plan(monkeypatch, {"b1": _ad(True)}, arb_on=False)
        assert twin["arbitrage"]["enabled"] is False and twin["arbitrage"]["discharge_blocks"]

    def test_the_live_gates_stay_closed_on_it(self, monkeypatch):
        plan = _plan(monkeypatch, {"b1": _ad(False)})
        for t in (NOW, NOW.replace(hour=20, minute=30),
                  NOW.replace(hour=7, minute=30) + timedelta(days=1)):
            assert arbitrage_sell_gate(plan, t) == (False, 0.0)
            assert forecast_sell_gate(plan, t) == (False, 0.0)
        # the twin opens the spend gate before the night: the test can fail
        twin = _plan(monkeypatch, {"b1": _ad(True)})
        start = datetime.fromisoformat(twin["forecast_sell"]["blocks"][0]["start"])
        assert forecast_sell_gate(twin, start + timedelta(minutes=1))[0] is True

    def test_could_not_ask_plans_as_before(self, monkeypatch):
        for adapters, ask in (({}, True), ({"b1": _ad(None)}, True),
                              ({"b1": _ad(False)}, False)):
            plan = _plan(monkeypatch, adapters, with_ask=ask)
            assert plan["arbitrage"]["opportunity"] is True
            assert plan["forecast_sell"]["blocks"]


class TestThePlanIsMadeAgain:
    def test_the_ask_signature_moves_when_the_fleet_cannot_sell(self):
        src = (ROOT / "coordinator" / "energy_plan_assembly.py").read_text()
        body = src.split("def _energy_plan_demand_signature", 1)[1].split("\n    def ", 1)[0]
        assert 'sig.append(("no_sale", plan_no_sale(self, power)))' in body

    def test_the_decision_core_reads_the_reason(self, monkeypatch):
        cannot = _plan(monkeypatch, {"b1": _ad(False)})
        other = json.loads(json.dumps(cannot))
        other["arbitrage"]["reason_code"] = None
        other["arbitrage"]["reason"] = "no room to buy into"
        assert plan_decision_core(cannot) != plan_decision_core(other)
        # an older plan (no code) reads as a plan with no code
        old = json.loads(json.dumps(other))
        del old["arbitrage"]["reason_code"]
        assert plan_decision_core(old) == plan_decision_core(other)
        # the advisor's words alone are no new decision (#775)
        reworded = json.loads(json.dumps(cannot))
        reworded["arbitrage"]["reason"] = "other words"
        assert plan_decision_core(reworded) == plan_decision_core(cannot)


# ── the card ─────────────────────────────────────────────────────────────

def test_the_card_says_why_in_every_language():
    tr = json.loads((ROOT / "dashboard" / "translations.json").read_text())
    assert len(tr) == 16
    assert all(tr[lang].get("why_reason_battery_no_sale") for lang in tr)
    card = (ROOT / "dashboard" / "card" / "src" / "cards"
            / "sem-next-plan-card.js").read_text()
    assert card.count("arbReason(arb, t)") == 2, "the battery row and the arbitrage row"
    assert "arb.reason" not in card, "the advisor's raw reason is read only through arbReason"

