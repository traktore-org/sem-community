"""#1362 (18.12.2026) — the 15:00 put-back SEM cut short itself.

@matekogon, two batteries behind one inverter, steered through the DESS
Monitor cloud. In the cheap hours SEM holds the packs (mode select to
"Utility"); at 15:00 the dear hours begin and SEM sends "SBU" back. On
18.12 the log said ``put back failed: TimeoutError`` at 15:00:59, ten seconds
after the send, and at 15:06 the house still took 711 W from the grid.

A bare ``TimeoutError`` is SEM's own 10 s wait, not the cloud: the DESS
integration gives one request up to 45 s (35 s to connect, because its
server is far away and lost connects are tried again). Home Assistant runs a
blocking call inside the caller's task, so the ``asyncio.timeout`` around it
CANCELLED the write. Each later try was cut the same way while the cloud was
slow, so the put-back could not land.

Now the wait ends and the write goes on; while it is out no other write goes
to that entity, and the hold select decides nothing from a read until it has
answered. The fake ``hass`` keeps Home Assistant's rule (a blocking call runs
in the caller's task, so a cancel reaches the integration) and a cloud that
answers only when the test lets it.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import pathlib
import time
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    hold_select,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_target import (
    ChargeTargetHold,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.hold_select import (
    SelectHold,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.utils import answered_call
from custom_components.solar_energy_management.utils.answered_call import (
    AnotherWriteOut,
    AnswerLate,
    async_await_answered,
    async_call_answered,
    write_out,
)

MODE = "select.q00_set_output_source_priority"
SOURCE = "select.q00_set_charger_source_priority"
TARGET = "number.q00_charge_target"
SBU, SOLAR, UTILITY = "SBU", "Solar", "Utility"
MAINS, SOLAR_ONLY = "Solar and mains", "Solar only"
#: the wait in these tests; the cloud answers when the test opens the gate
WAIT_S = 0.02


class _SlowCloud:
    """A cloud select. A write to a ``slow`` key waits for ``open()`` and
    is applied only when it ends — a cancel before that drops it, as a
    cancelled HTTP request does. Every other write lands at once."""

    def __init__(self, mode=SBU, source=SOLAR_ONLY, target="100"):
        self._states = {
            MODE: SimpleNamespace(state=mode, attributes={
                "options": [SBU, SOLAR, UTILITY]}),
            SOURCE: SimpleNamespace(state=source, attributes={
                "options": [SOLAR_ONLY, MAINS]}),
            TARGET: SimpleNamespace(state=target, attributes={}),
        }
        self.data: dict = {}               # Home Assistant's own dict
        self.calls: list[tuple] = []
        self.slow: set = set()             # (entity, value) that wait
        self.cancelled: list[tuple] = []
        self.gate = asyncio.Event()
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def read(self, entity=MODE):
        return self._states[entity].state

    def sent(self, entity=MODE):
        return [k[1] for k in self.calls if k[0] == entity]

    async def open(self):
        self.gate.set()
        for _ in range(10):
            await asyncio.sleep(0)

    async def _call(self, domain, service, data, blocking=False, **kw):
        value = data.get("option", data.get("value"))
        key = (data["entity_id"], value)
        self.calls.append(key)
        if key in self.slow:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled.append(key)
                raise
        old = self._states[data["entity_id"]]
        self._states[data["entity_id"]] = SimpleNamespace(
            state=str(value), attributes=old.attributes)


class _Store:
    def __init__(self):
        self.raw = None

    async def async_load(self):
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data):
        self.raw = json.dumps(data)


class _Clock:
    """The hold's clock only: patching ``time.monotonic`` itself would stop
    the event loop's clock too, and no wait would ever end."""

    def __init__(self, monkeypatch):
        self.t = 1000.0
        monkeypatch.setattr(hold_select, "time", SimpleNamespace(
            monotonic=lambda: self.t, time=time.time))

    def __iadd__(self, s):
        self.t += s
        return self


@pytest.fixture
def clock(monkeypatch):
    for name in ("MIN_HOLD_S", "SHOW_WITHIN_S", "AWAY_FOR_S"):
        monkeypatch.setattr(SelectHold, name, getattr(hold_select, name))
    monkeypatch.setattr(answered_call, "ANSWER_TIMEOUT_S", WAIT_S)
    return _Clock(monkeypatch)


def _adapter(hass, rec, bid="b1", guard=False):
    cfg = {"battery_hold_select_entity": MODE,
           "battery_hold_select_option": UTILITY,
           "battery_hold_record": rec,
           "battery_id": bid}
    if guard:
        cfg.update({"battery_charge_select_entity": SOURCE,
                    "battery_charge_select_option": MAINS,
                    "forced_charge_record": ForcedChargeRecord(_Store())})
    return GenericBatteryAdapter(hass, cfg)


def _hold(bid="b1"):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.LIMIT_DISCHARGE,
                           discharge_limit_w=0.0)


def _normal(bid="b1"):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.NORMAL)


async def _both(a, b, decide):
    await actuate_battery(decide("b1"), a)
    await actuate_battery(decide("b2"), b)


def _running(store) -> dict:
    return json.loads(store.raw)["running"] if store.raw else {}


# ── the helper ─────────────────────────────────────────────────────────
class TestTheWaitEndsNotTheWrite:
    async def test_a_slow_write_goes_on_after_the_wait(self):
        hass = _SlowCloud(mode=UTILITY)
        hass.slow.add((MODE, SBU))
        with pytest.raises(AnswerLate):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU},
                                      timeout_s=WAIT_S)
        assert isinstance(AnswerLate("x"), TimeoutError), "callers catch it as before"
        assert write_out(hass, MODE)
        assert hass.read() == UTILITY                  # not answered yet
        await hass.open()
        assert hass.cancelled == [], "SEM's wait cancelled the write itself"
        assert hass.read() == SBU
        assert not write_out(hass, MODE)

    async def test_no_second_write_while_one_is_out(self):
        hass = _SlowCloud()
        hass.slow.add((MODE, UTILITY))
        with pytest.raises(AnswerLate):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": UTILITY},
                                      timeout_s=WAIT_S)
        with pytest.raises(AnotherWriteOut):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU},
                                      timeout_s=WAIT_S)
        assert hass.sent() == [UTILITY], "a second write went out over the first"
        await async_call_answered(hass, "select", "select_option",
                                  {"entity_id": SOURCE, "option": MAINS},
                                  timeout_s=WAIT_S)
        assert hass.read(SOURCE) == MAINS, "another entity is not held up"
        await hass.open()
        assert hass.read() == UTILITY
        await async_call_answered(hass, "select", "select_option",
                                  {"entity_id": MODE, "option": SBU},
                                  timeout_s=WAIT_S)
        assert hass.read() == SBU

    async def test_an_answer_in_time_is_as_before(self):
        hass = _SlowCloud()

        async def _no(*a, **kw):
            raise RuntimeError("ERR_SYSTEM_EXCEPTION (err=3)")
        await async_call_answered(hass, "select", "select_option",
                                  {"entity_id": MODE, "option": UTILITY})
        assert hass.read() == UTILITY and not write_out(hass, MODE)
        hass.services.async_call = _no
        with pytest.raises(RuntimeError, match="err=3"):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU})
        assert not write_out(hass, MODE)

    async def test_the_record_lives_in_home_assistants_data(self):
        hass = _SlowCloud()
        hass.slow.add((MODE, SBU))
        with pytest.raises(AnswerLate):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU},
                                      timeout_s=WAIT_S)
        assert MODE in hass.data[answered_call._OUT_KEY]
        await hass.open()
        assert MODE not in hass.data[answered_call._OUT_KEY]

    async def test_a_late_no_is_said(self, caplog):
        hass = _SlowCloud()
        gate = asyncio.Event()

        async def _late_no(*a, **kw):
            await gate.wait()
            raise RuntimeError("ERR_SYSTEM_EXCEPTION (err=3)")
        hass.services.async_call = _late_no
        with pytest.raises(AnswerLate):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU},
                                      timeout_s=WAIT_S)
        with caplog.at_level(logging.WARNING):
            gate.set()
            for _ in range(10):
                await asyncio.sleep(0)
        assert "refused SEM's write" in caplog.text and "err=3" in caplog.text
        assert not write_out(hass, MODE)

    async def test_a_write_that_never_answers_is_given_up(self, monkeypatch, caplog):
        monkeypatch.setattr(answered_call, "WRITE_MAX_S", 0.05)
        hass = _SlowCloud()
        hass.slow.add((MODE, SBU))                    # the gate never opens
        with pytest.raises(AnswerLate):
            await async_call_answered(hass, "select", "select_option",
                                      {"entity_id": MODE, "option": SBU},
                                      timeout_s=WAIT_S)
        with caplog.at_level(logging.WARNING):
            await asyncio.sleep(0.1)
        assert not write_out(hass, MODE), "one hung call blocked its entity for good"
        assert "given up" in caplog.text

    async def test_the_plain_wait_does_not_cancel_either(self):
        landed = []

        async def _hand_back():
            await asyncio.sleep(0.05)
            landed.append(True)
        with pytest.raises(AnswerLate):
            await async_await_answered(_hand_back(), WAIT_S)
        await asyncio.sleep(0.1)
        assert landed == [True]


# ── the report ─────────────────────────────────────────────────────────
class TestTheReportersAfternoon:
    async def test_the_1500_put_back_lands_on_a_slow_cloud(self, clock):
        hass, store = _SlowCloud(), _Store()
        rec = ForcedChargeRecord(store)
        a, b = _adapter(hass, rec, "b1"), _adapter(hass, rec, "b2")
        await _both(a, b, _hold)                        # 13:00, the cloud is quick
        assert hass.read() == UTILITY
        clock += 2 * 3600                               # 15:00, the cloud is slow
        hass.slow.add((MODE, SBU))
        await _both(a, b, _normal)
        assert hass.sent().count(SBU) == 1
        assert _running(store), "SEM dropped its record of a hold still standing"
        for _ in range(6):                              # 15:01 … 15:06
            clock += 55
            await _both(a, b, _normal)
        assert hass.sent().count(SBU) == 1, "a new put-back went out over the first"
        await hass.open()                               # the cloud answers
        assert hass.cancelled == [], "SEM's own wait cancelled the put-back"
        assert hass.read() == SBU
        for _ in range(3):
            clock += hold_select.AWAY_FOR_S + 1
            await _both(a, b, _normal)
        assert hass.read() == SBU
        assert _running(store) == {}
        assert a.hold_active is False and b.hold_active is False
        assert a.last_error is None and b.last_error is None

    async def test_a_late_hold_write_is_put_back_after_it_lands(self, clock):
        hass, store = _SlowCloud(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        hass.slow.add((MODE, UTILITY))
        await actuate_battery(_hold(), a)               # no answer yet
        assert _running(store)
        clock += 2 * 3600
        await actuate_battery(_normal(), a)             # the hold ends
        assert hass.sent() == [UTILITY], "a put-back crossed a hold still out"
        assert _running(store), "the record of a write that may land was dropped"
        await hass.open()                               # the late hold lands
        assert hass.read() == UTILITY
        clock += 60
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU, "a late hold stayed with no one to put it back"
        for _ in range(3):
            clock += hold_select.AWAY_FOR_S + 1
            await actuate_battery(_normal(), a)
        assert _running(store) == {} and hass.read() == SBU

    async def test_a_charge_waits_while_the_mode_write_is_out(self, clock):
        hass = _SlowCloud()
        a = _adapter(hass, ForcedChargeRecord(_Store()))
        hass.slow.add((MODE, UTILITY))
        await actuate_battery(_hold(), a)
        hold = a._hold
        assert await hold.hold(None, for_charge=True) == hold_select.SETTLING
        assert hass.sent() == [UTILITY]
        await hass.open()

    async def test_the_source_keeps_its_record_while_its_write_is_out(self, clock):
        hass, store = _SlowCloud(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        hass.slow.add((SOURCE, SOLAR_ONLY))
        await actuate_battery(_hold(), a)
        assert hass.sent(SOURCE) == [SOLAR_ONLY]
        assert SOURCE in _running(store), "a source write that may land lost its record"
        assert hass.sent() == [], "the hold went out before the source was safe"
        await hass.open()
        assert hass.read(SOURCE) == SOLAR_ONLY
        clock += 60
        await actuate_battery(_hold(), a)
        assert hass.read() == UTILITY
        clock += 2 * 3600
        for _ in range(4):
            await actuate_battery(_normal(), a)
            clock += hold_select.AWAY_FOR_S + 1
        assert hass.read() == SBU and hass.read(SOURCE) == MAINS
        assert _running(store) == {}


class TestTheChargeTargetPutBack:
    async def test_a_slow_target_put_back_is_not_cancelled(self, monkeypatch):
        hass = _SlowCloud(target="100")
        hold = ChargeTargetHold(hass)
        monkeypatch.setattr(ChargeTargetHold, "SEND_TIMEOUT_S", WAIT_S)
        assert await hold.write(TARGET, 60)
        for _ in range(5):
            await asyncio.sleep(0)
        assert hass.read(TARGET) == "60"
        hass.slow.add((TARGET, 100.0))
        hass.slow.add((TARGET, 100))
        await hold.put_back(TARGET)
        await hass.open()
        assert hass.cancelled == []
        assert float(hass.read(TARGET)) == 100.0


# ── the guard ──────────────────────────────────────────────────────────
PKG = pathlib.Path(__file__).resolve().parents[1]
#: the one place a timeout may wrap a service call: the hard limit on a
#: write that never answers
ALLOWED = {"utils/answered_call.py"}


def _calls_service(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            f = sub.func
            name = getattr(f, "attr", None) or getattr(f, "id", None)
            if name in ("async_call", "async_call_answered"):
                return True
    return False


def _cancelling_waits(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if getattr(f, "attr", None) == "wait_for" and node.args:
                if _calls_service(node.args[0]):
                    yield node.lineno
        if isinstance(node, ast.AsyncWith):
            for item in node.items:
                ctx = item.context_expr
                if (isinstance(ctx, ast.Call)
                        and getattr(ctx.func, "attr", None) == "timeout"
                        and any(_calls_service(s) for s in node.body)):
                    yield node.lineno


def test_no_wait_in_the_package_cancels_a_service_write():
    """A timeout around a service call cancels the write in Home Assistant
    (a blocking call runs in the caller's task). The wait goes through
    ``utils.answered_call``; only its own hard limit may wrap the call."""
    found = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("tests/") or rel in ALLOWED:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += [f"{rel}:{line}" for line in _cancelling_waits(tree)]
    assert found == [], (
        "a wait that cancels the write it waits for (#1362): "
        + ", ".join(found))


def test_the_guard_sees_both_shapes():
    src = ("async def f(hass):\n"
           "    await asyncio.wait_for(hass.services.async_call('a', 'b', {}), 10)\n"
           "    async with asyncio.timeout(10):\n"
           "        await hass.services.async_call('a', 'b', {}, blocking=True)\n")
    assert len(list(_cancelling_waits(ast.parse(src)))) == 2
