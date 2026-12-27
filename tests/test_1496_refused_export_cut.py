"""#1496 — a refused export cut still read as engaged.

When the price is negative, SEM cuts the grid export to 0 W. The cut went
out without waiting for the answer (generic and Huawei), so a cloud's or an
inverter's "no" reached only Home Assistant's log, and SEM showed "export
cut engaged — holding the meter shut" while the house exported.

Making it wait needed a choice: a write that timed out (or was refused
after it left) may still land, and the guard never released a refused cut,
so the limit could stay at 0 W for good. The choice: a cut that left SEM is
SEM's until it is put back. The guard reads "refused" (not held), and the
put-back goes out when the price comes back. A cut that never left (no
entity, no control) owes nothing.

Same issue, three more of the same kind:

* the export write held the whole cycle up to 60 s (a Huawei Modbus write
  takes 17-40 s): now it waits a few seconds and goes on alone;
* a select put-back after a restart that the cloud refused went out every
  cycle (10 s): it now waits 60 s, doubling to 15 min;
* a Huawei cut while the mode read "unavailable" kept that unread mode as
  what SEM found for the whole lifetime, so later releases took the cap off
  even once the mode read "DI Active Scheduling".
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import actuate_export as ae
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    charge_select, force_charge, hold_select,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    DeyeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ExportDecision, ExportIntent, ExportNotNow,
)
from custom_components.solar_energy_management.coordinator.export_guard import (
    LIMIT_EXPORT, RELEASE_EXPORT, ExportGuard,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import CLOSED, OPEN
from custom_components.solar_energy_management.tests.test_1495_export_put_back_refused import (
    ENGAGE, LIMIT, CloudError, _cycle, _Hass, _live, _release_due, _Store,
)
from custom_components.solar_energy_management.tests import ha_plugin
from custom_components.solar_energy_management.utils import answered_call

INV = "inv-dev"
APC = "sensor.inverter_active_power_control"


async def _closed_until_cut(fake):
    for t in (0.0, 60.0, ENGAGE + 10):
        await _cycle(fake, CLOSED, 3000.0, t)


# ── the issue: the cut waits, a "no" reads refused, its put-back is owed ──
@pytest.mark.asyncio
class TestTheRefusedCut:
    async def test_a_refused_cut_reads_refused_not_engaged(self):
        hass = _Hass()
        fake, gen = _live(hass)
        hass.refuse = 1
        await _closed_until_cut(fake)
        assert hass.lost == [], "the no reached only Home Assistant's log"
        assert hass.calls[-1][3] is True, "the cut did not wait for its answer"
        g = fake._export_guard
        assert g.state == "refused", g.state
        assert "rate limit" in g.reason
        fake._publish_export_guard_state()
        assert fake._export_guard_state["state"] == "refused"

    async def test_its_put_back_goes_out_when_the_price_comes_back(self):
        """The cloud said no, then the write landed after all (late)."""
        hass = _Hass()
        store = _Store()
        fake, gen = _live(hass, store)
        hass.refuse = 1
        await _closed_until_cut(fake)
        hass._states[LIMIT] = SimpleNamespace(state="0.0", attributes={})  # landed late
        assert gen.holds_export_cut(), "SEM let go of a cut that may land"
        t = await _release_due(fake)
        assert hass.read() == "11000.0", "the late cut stayed on: 0 W for good"
        assert fake._export_guard.state == "idle"
        assert store.rec == {"engaged": False}
        await _cycle(fake, OPEN, 0.0, t + 600)
        assert hass.values() == [0.0, 11000.0]

    async def test_the_store_keeps_a_sent_cut_and_a_restart_puts_it_back(self):
        hass = _Hass()
        store = _Store()
        fake, _ = _live(hass, store)
        hass.refuse = 1
        await _closed_until_cut(fake)
        assert store.rec["engaged"] is True and store.rec["unconfirmed"] is True
        assert store.rec["recipes"]["b1"]["data"]["value"] == 11000.0
        hass._states[LIMIT] = SimpleNamespace(state="0.0", attributes={})
        # a restart: a new coordinator lifetime on the same store
        fake2, gen2 = _live(hass, store)
        await _cycle(fake2, CLOSED, 3000.0, 2000.0)
        g = fake2._export_guard
        assert g.state == "refused", "an unconfirmed cut adopted as held"
        assert hass.values() == [0.0], "a re-cut over an adopted cut"
        await _release_due(fake2, t0=3000.0)
        assert hass.read() == "11000.0"

    async def test_a_cut_with_no_answer_is_owed_too(self, monkeypatch):
        hass = _Hass()
        fake, gen = _live(hass)

        async def _late(h, domain, service, data, timeout_s=10.0):
            await h.services.async_call(domain, service, data, blocking=True)
            raise TimeoutError()               # sent, the answer never came
        from custom_components.solar_energy_management.coordinator.battery_adapters import (
            generic,
        )
        monkeypatch.setattr(generic, "async_call_answered", _late)
        await _closed_until_cut(fake)
        g = fake._export_guard
        assert g.state == "refused" and "TimeoutError" in g.reason
        monkeypatch.undo()
        await _release_due(fake)
        assert hass.read() == "11000.0"

    async def test_a_cut_that_never_left_owes_nothing(self):
        """No export control: nothing was sent, so nothing is put back."""
        hass = _Hass()
        fake, gen = _live(hass)
        gen._config["export_limit_entity"] = "sensor.read_only_limit"
        await _closed_until_cut(fake)
        assert fake._export_guard.state == "refused"
        await _release_due(fake)
        assert hass.calls == []
        assert not gen.holds_export_cut()


class TestTheGuard:
    def _refused(self, sent):
        g = ExportGuard(engage_hold_s=0, release_hold_s=10)
        assert g.update(0, CLOSED, 900.0).intent == LIMIT_EXPORT
        g.report_refused("no", sent=sent)
        assert g.state == "refused"
        assert g.update(5, CLOSED, 900.0).intent is None, "a refused cut is not re-sent"
        g.update(10, OPEN, 0.0)
        return g.update(21, OPEN, 0.0).intent

    def test_a_sent_cut_is_released(self):
        assert self._refused(sent=True) == RELEASE_EXPORT

    def test_a_cut_that_never_left_is_not(self):
        assert self._refused(sent=False) is None

    def test_the_seam_says_which(self):
        async def run(exc):
            a = MagicMock()
            a.command_limit_export = AsyncMock(side_effect=exc)
            return await ae.actuate_export(
                ExportDecision(intent=ExportIntent.LIMIT, watts=0.0, reason="t"), a)
        sent = asyncio.run(run(CloudError("busy")))
        assert sent.sent is True and "busy" in sent
        never = asyncio.run(run(NotImplementedError("no number")))
        assert never.sent is False and "no number" in never


# ── each brand: the cut waits and stays SEM's once it left ──────────────
@pytest.mark.asyncio
class TestTheAdapters:
    async def test_generic(self):
        hass = _Hass()
        hass.refuse = 1
        a = GenericBatteryAdapter(hass, {"export_limit_entity": LIMIT})
        with pytest.raises(CloudError):
            await a.command_limit_export(0.0)
        assert a.holds_export_cut()
        assert a.export_release_recipe()["data"]["value"] == 11000.0

    def _huawei(self, mode="DI Active Scheduling"):
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.states.get = MagicMock(side_effect=lambda e: {
            APC: SimpleNamespace(state=mode, attributes={})}.get(e))
        return HuaweiBatteryAdapter(hass, {
            "inverter_device_id": "dev-b", "export_device_id": INV,
            "export_guard_override_external": True,
            "export_control_readback_entity": APC})

    async def test_huawei_waits_long_enough_and_is_not_locked_out(self, monkeypatch):
        seen = []

        async def _answered(hass, domain, service, data, timeout_s=10.0):
            seen.append((service, timeout_s))
            await hass.services.async_call(domain, service, data, blocking=True)
        from custom_components.solar_energy_management.coordinator.battery_adapters import (
            huawei,
        )
        monkeypatch.setattr(huawei, "async_call_answered", _answered)
        a = self._huawei()
        a._hass.services.async_call.side_effect = [CloudError("busy"), None]
        with pytest.raises(CloudError):
            await a.command_limit_export(0.0)
        assert a.holds_export_cut()
        await a.command_limit_export(0.0)       # not taken for a repeat
        assert seen == [("set_zero_power_grid_connection",
                         answered_call.SLOW_ANSWER_TIMEOUT_S)] * 2
        assert a.export_release_recipe()["service"] == "set_di_active_power_scheduling"

    async def test_deye_a_cut_that_does_not_read_back_is_put_back(self):
        a = DeyeBatteryAdapter.__new__(DeyeBatteryAdapter)
        a._system_work_mode_control = True
        a._system_work_mode_entity = "select.deye_mode"
        a._system_work_mode_options = {"zero_export_to_load": "Zero Export To Load",
                                       "selling_first": "Selling First",
                                       "load_first": "Self Consumption"}
        a._last_export_limit_w = None
        a._last_export_intent = None
        mode = {"now": "Self Consumption"}
        a._select_option = lambda ent: mode["now"]
        writes = []

        async def _wv(ent, value, kind, answer_s=None):
            writes.append(value)
            return False if value == "Zero Export To Load" else True
        a._write_and_verify = _wv
        with pytest.raises(RuntimeError):
            await a.command_limit_export(0.0)
        assert a.holds_export_cut(), "a cut that may land was let go"
        mode["now"] = "Zero Export To Load"       # it landed after all
        await a.command_release_export()
        assert writes == ["Zero Export To Load", "Self Consumption"]


# ── a slow write no longer holds the cycle ───────────────────────────────
@pytest.mark.asyncio
class TestASlowWrite:
    async def test_the_cycle_goes_on_and_the_guard_waits_for_the_answer(self, monkeypatch):
        monkeypatch.setattr(ae, "EXPORT_INLINE_WAIT_S", 0.05)
        hass = _Hass()
        gate = asyncio.Event()
        plain = hass._call

        async def _slow(domain, service, data, blocking=False, **kw):
            await gate.wait()
            return await plain(domain, service, data, blocking=blocking, **kw)
        hass.services.async_call = _slow
        fake, gen = _live(hass)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await _closed_until_cut(fake)
        assert loop.time() - t0 < 1.0, "the cycle waited for the slow write"
        assert ae.export_write_running(fake)
        # cycles go on; the guard does not move and nothing new goes out
        for t in (ENGAGE + 20, ENGAGE + 30):
            await _cycle(fake, OPEN, 0.0, t)
        assert fake._export_command.intent is None
        assert fake._export_guard._emitted == LIMIT_EXPORT
        hass.refuse = 1
        gate.set()
        await asyncio.sleep(0.05)
        assert not ae.export_write_running(fake)
        assert fake._export_guard.state == "refused", "the late no was lost"
        await _release_due(fake, t0=1000.0)
        assert hass.read() == "11000.0"

    async def test_a_disable_waits_for_a_cut_still_out(self, monkeypatch):
        monkeypatch.setattr(ae, "EXPORT_INLINE_WAIT_S", 0.05)
        hass = _Hass()
        gate = asyncio.Event()
        plain = hass._call

        async def _slow(domain, service, data, blocking=False, **kw):
            if data.get("value") == 0.0:
                await gate.wait()
            return await plain(domain, service, data, blocking=blocking, **kw)
        hass.services.async_call = _slow
        fake, gen = _live(hass)
        await _closed_until_cut(fake)
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, gate.set)
        said = await fake.async_release_export_guard(reason="disabled")
        assert hass.values() == [0.0, 11000.0], "the release crossed the late cut"
        assert hass.read() == "11000.0" and "released" in said


# ── the restart put-back of a select: a "no" waits ───────────────────────
class _Clock:
    def __init__(self, monkeypatch):
        self.t = 1000.0
        for mod in (hold_select, force_charge):
            monkeypatch.setattr(mod.time, "monotonic", lambda: self.t)


class _SelHass:
    def __init__(self, entity, state, options):
        self._states = {entity: SimpleNamespace(state=state,
                                                attributes={"options": options})}
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)
        self.sent: list = []
        self.refuse = 0

    async def _call(self, domain, service, data, blocking=False, **kw):
        self.sent.append(data.get("option"))
        if self.refuse:
            self.refuse -= 1
            raise CloudError("rate limit")
        self._states[data["entity_id"]] = SimpleNamespace(
            state=data["option"], attributes=self._states[data["entity_id"]].attributes)


class _JStore:
    def __init__(self):
        self.raw = None

    async def async_load(self):
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data):
        self.raw = json.dumps(data)


async def _tries(clock, step_s, total_s, run, hass):
    out, t_end = [], clock.t + total_s
    while clock.t < t_end:
        n = len(hass.sent)
        await run()
        if len(hass.sent) > n:
            out.append(clock.t)
        clock.t += step_s
    return out


@pytest.mark.asyncio
class TestTheRestartPutBack:
    async def _check(self, clock, hass, run):
        hass.refuse = 99
        sent = await _tries(clock, 10.0, 3600.0, run, hass)
        gaps = [b - a for a, b in zip(sent, sent[1:], strict=False)]
        assert len(sent) < 12, f"sent every cycle: {len(sent)} tries in an hour"
        assert gaps[0] >= charge_select.SHOW_WITHIN_S
        assert gaps == sorted(gaps)
        assert max(gaps) <= charge_select.PUT_BACK_MAX_WAIT_S + 10.0, "it gave up"
        hass.refuse = 0
        await _tries(clock, 10.0, charge_select.PUT_BACK_MAX_WAIT_S + 20, run, hass)
        return sent

    async def test_the_hold_select(self, monkeypatch):
        clock = _Clock(monkeypatch)
        mode = "select.inverter_mode"
        hass = _SelHass(mode, "Utility", ["SBU", "Solar", "Utility"])
        rec = ForcedChargeRecord(_JStore())
        assert await rec.started(mode, "b1", prior="SBU", option="Utility")
        # the restart: the hold select setting is cleared
        a = GenericBatteryAdapter(hass, {"battery_hold_record": rec, "battery_id": "b1"})
        await self._check(clock, hass, lambda: a._hold.restore_orphan(False))
        assert hass._states[mode].state == "SBU"
        assert await rec.select_records("b1") == []

    async def test_the_charge_select(self, monkeypatch):
        clock = _Clock(monkeypatch)
        src = "select.charge_source"
        hass = _SelHass(src, "Solar and mains", ["Solar only", "Solar and mains"])
        rec = ForcedChargeRecord(_JStore())
        assert await rec.started(src, "b1", prior="Solar only", option="Solar and mains")
        ca = force_charge.GenericChargeAdapter(hass, {
            "forced_charge_record": rec, "battery_id": "b1"})
        await self._check(clock, hass, lambda: ca.restore_orphan_select(False))
        assert hass._states[src].state == "Solar only"


# ── Huawei: only a mode READ is kept as what SEM found ───────────────────
@pytest.mark.asyncio
class TestTheHuaweiOldMode:
    def _a(self):
        hass = MagicMock()
        calls = []

        async def _call(domain, service, data, *args, **kw):
            calls.append(service)
        hass.services.async_call = MagicMock(side_effect=_call)
        mode = {"now": "unavailable"}
        hass.states.get = MagicMock(side_effect=lambda e: {
            APC: SimpleNamespace(state=mode["now"], attributes={})}.get(e))
        a = HuaweiBatteryAdapter(hass, {
            "inverter_device_id": "dev-b", "export_device_id": INV,
            "export_guard_override_external": True,
            "export_control_readback_entity": APC})
        return a, mode, calls

    async def test_an_unread_mode_gets_no_cut_and_is_not_kept(self):
        """Second fix of this issue: the cut waits for a mode it can put
        back (test_1496_huawei_mode_to_put_back.py has the whole story)."""
        a, mode, calls = self._a()
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)      # the mode reads unavailable
        assert calls == []
        mode["now"] = "DI Active Scheduling"
        await a.command_limit_export(0.0)
        await a.command_release_export()
        assert calls[-1] == "set_di_active_power_scheduling"
        assert a.export_release_recipe()["service"] == "set_di_active_power_scheduling"

    async def test_sems_own_cut_read_back_is_not_the_old_mode(self):
        """A cut from before a restart, with a saved put-back that cannot be
        read: the read shows SEM's own cut for minutes."""
        a, mode, calls = self._a()
        a.adopt_export_prior({})
        await a.command_release_export()
        mode["now"] = "Zero Power"                 # the read lags SEM's own cut
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        assert "set_zero_power_grid_connection" not in calls, (
            "SEM's own cut was taken for the inverter's mode")

    async def test_a_first_read_of_zero_power_is_still_the_old_mode(self):
        """Zero Power read before SEM ever cut is the owner's own setting."""
        a, mode, calls = self._a()
        mode["now"] = "Zero Power"
        await a.command_limit_export(0.0)
        await a.command_release_export()
        assert calls[-1] == "set_zero_power_grid_connection"


# ── the same in a real Home Assistant ────────────────────────────────────
@pytest.mark.skipif(ha_plugin.SPEC is None,
                    reason="no Home Assistant test plugin installed; CI runs these")
async def test_a_refused_cut_in_a_real_home_assistant(sem_real_hass):
    """A template number whose write goes through a cloud service that says
    no: the refusal reaches SEM, and the cut stays SEM's to put back."""
    from homeassistant.setup import async_setup_component

    hass, refusals = sem_real_hass, {"n": 1}

    async def _cloud(call):
        if refusals["n"] > 0:
            refusals["n"] -= 1
            raise CloudError("rate limit")
        await hass.services.async_call(
            "input_number", "set_value",
            {"entity_id": "input_number.inv_limit", "value": call.data["value"]},
            blocking=True)

    hass.services.async_register("inv_cloud", "set_limit", _cloud)
    assert await async_setup_component(hass, "input_number", {"input_number": {
        "inv_limit": {"min": 0, "max": 20000, "step": 1, "initial": 11000}}})
    assert await async_setup_component(hass, "template", {"template": [{
        "number": [{
            "name": "Inv export limit",
            "state": "{{ states('input_number.inv_limit') }}",
            "min": 0, "max": 20000, "step": 1,
            "set_value": {"action": "inv_cloud.set_limit",
                          "data": {"value": "{{ value }}"}},
        }]}]})
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 11000.0
    a = GenericBatteryAdapter(hass, {"export_limit_entity": LIMIT})
    refused = await ae.actuate_export(
        ExportDecision(intent=ExportIntent.LIMIT, watts=0.0, reason="t"), a)
    await hass.async_block_till_done()
    assert refused and refused.sent is True, "the cloud's no was lost"
    assert float(hass.states.get(LIMIT).state) == 11000.0
    assert a.holds_export_cut()
    await a.command_release_export()
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 11000.0
    assert not a.holds_export_cut()


# ── review: the store, the first seconds, a write with no timeout ────────
@pytest.mark.asyncio
class TestReview:
    async def _slow_cut(self, monkeypatch, store=None, wait=0.05):
        monkeypatch.setattr(ae, "EXPORT_INLINE_WAIT_S", wait)
        hass = _Hass()
        gate = asyncio.Event()
        plain = hass._call

        async def _slow(domain, service, data, blocking=False, **kw):
            if data.get("value") == 0.0:
                await gate.wait()
            return await plain(domain, service, data, blocking=blocking, **kw)
        hass.services.async_call = _slow
        fake, gen = _live(hass, store)
        return hass, fake, gen, gate

    async def test_the_store_knows_the_cut_before_its_answer(self, monkeypatch):
        """A restart while the write waits runs no unload: the store is all
        the next lifetime has."""
        store = _Store()
        hass, fake, gen, gate = await self._slow_cut(monkeypatch, store)
        await _closed_until_cut(fake)
        assert ae.export_write_running(fake)
        assert store.rec["engaged"] is True and store.rec["unconfirmed"] is True
        assert store.rec["recipes"]["b1"]["data"]["value"] == 11000.0
        await _cycle(fake, CLOSED, 3000.0, ENGAGE + 20)    # the next tick
        fake._publish_export_guard_state()
        gate.set()
        assert "waiting" in fake._export_guard_state["reason"]
        await asyncio.sleep(0.05)
        assert store.rec["engaged"] is True and "unconfirmed" not in store.rec
        assert fake._export_guard.state == "engaged"

    async def test_a_disable_in_the_first_seconds_waits_too(self, monkeypatch):
        hass, fake, gen, gate = await self._slow_cut(monkeypatch, wait=30.0)
        cycle = asyncio.ensure_future(_closed_until_cut(fake))
        await asyncio.sleep(0.05)
        assert ae.export_write_running(fake), "a write in its first seconds is unknown"
        asyncio.get_running_loop().call_later(0.1, gate.set)
        said = await fake.async_release_export_guard(reason="disabled")
        await cycle
        assert hass.values() == [0.0, 11000.0], "the release crossed the cut"
        assert hass.read() == "11000.0" and "released" in said

    async def test_a_write_with_no_timeout_does_not_hold_the_guard(self, monkeypatch):
        monkeypatch.setattr(ae, "EXPORT_WRITE_MAX_S", 0.1)
        hass, fake, gen, gate = await self._slow_cut(monkeypatch)
        await _closed_until_cut(fake)
        await asyncio.sleep(0.2)                   # the gate never opens
        assert not ae.export_write_running(fake)
        g = fake._export_guard
        assert g.state == "refused" and "no answer" in g.reason
        assert g._release_owed is True
        # (#1362) the bound ends SEM's wait, not the write: it is still out
        # until the device answers
        gate.set()
        await asyncio.sleep(0.05)

    async def test_the_huawei_dry_run_does_not_show_sems_own_cut(self):
        a, mode, calls = TestTheHuaweiOldMode()._a()
        a.adopt_export_prior({})                   # a cut with no saved put-back
        mode["now"] = "Zero Power"
        row = a.export_dry_run(ExportIntent.RELEASE, 0.0)
        assert row["service"] == "huawei_solar.set_maximum_feed_grid_power_percent"

    async def test_the_hook_is_cleared_and_skipped_where_nothing_is_written(self):
        store = _Store()
        hass = _Hass()
        fake, gen = _live(hass, store)
        hass.refuse = 1
        await _closed_until_cut(fake)
        assert gen._export_before_send is None, "the save hook outlived its cut"
        # observer mode: nothing is written, so nothing is saved first
        hass2, store2 = _Hass(), _Store()
        fake2, gen2 = _live(hass2, store2)
        fake2._observer_mode = True
        await _closed_until_cut(fake2)
        assert hass2.calls == [] and store2.saved == []
