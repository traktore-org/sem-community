"""#1495 — the export limit put back after a cut, refused without SEM seeing it.

Found while fixing #1362. When the price is negative, SEM cuts the grid
export to 0 W. When the price comes back, it writes the old export limit
back. Two holes kept that write from ever being sent again:

* generic and Huawei sent it without ``blocking=True``. Home Assistant then
  runs the call as its own task, and a refusal only reaches its log. SEM
  dropped the old value as if it went back.
* a release that DID raise (Deye's checked write) made the guard "refused".
  That state is for a refused cut: it never releases, and after the release
  hold it went idle. The export limit stayed at SEM's cut.

The fake ``hass`` keeps Home Assistant's rule: a refusal reaches the caller
only when the call waits for its answer.
"""
from __future__ import annotations

import ast
import inspect
import logging
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    DeyeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import ExportIntent
from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator
from custom_components.solar_energy_management.coordinator.export_guard import (
    LIMIT_EXPORT,
    RELEASE_EXPORT,
    RELEASE_RETRY_MAX_S,
    RELEASE_RETRY_S,
    ExportGuard,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import (
    CLOSED,
    OPEN,
    SinkVerdict,
)
from custom_components.solar_energy_management.tests import ha_plugin
from custom_components.solar_energy_management.utils import answered_call

LIMIT = "number.inv_export_limit"
ENGAGE, RELEASE = 120.0, 300.0


class CloudError(Exception):
    """What a cloud or a busy Modbus link raises on a write."""


class _Hass:
    """Home Assistant's service rule: a refusal reaches the caller only with
    ``blocking=True``; without it the call returns and the error is only
    logged (``lost``)."""

    def __init__(self, limit="11000"):
        self._states = {LIMIT: SimpleNamespace(state=limit, attributes={})}
        self.calls: list[tuple] = []
        self.lost: list[str] = []
        self.refuse = 0                   # calls still to refuse
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    async def _call(self, domain, service, data, blocking=False, **kw):
        self.calls.append((domain, service, dict(data), blocking))
        if self.refuse > 0:
            self.refuse -= 1
            err = CloudError("rate limit")
            if not blocking:
                self.lost.append(f"Error executing service: {err}")
                return None
            raise err
        if domain == "number" and service == "set_value":
            self._states[data["entity_id"]] = SimpleNamespace(
                state=str(data["value"]), attributes={})

    def read(self):
        return self._states[LIMIT].state

    def values(self):
        return [c[2].get("value") for c in self.calls if c[1] == "set_value"]


class _Store:
    def __init__(self, rec=None):
        self.rec = rec
        self.saved: list = []

    async def async_load(self):
        return self.rec

    async def async_save(self, data):
        self.saved.append(data)
        self.rec = data


def _live(hass, store=None, built=True):
    """The real export chain of the coordinator: tick → decide → write →
    persist, with a generic battery that has an export-limit number.
    ``built=False``: no adapter yet, as on a real first tick."""
    gen = GenericBatteryAdapter(hass, {"export_limit_entity": LIMIT})
    fake = SimpleNamespace(
        hass=hass, config={"export_guard_enabled": True}, _observer_mode=False,
        _export_guard=None, _export_guard_adopted=False, _export_command=None,
        _sink_verdicts={}, _battery_adapters={"b1": gen} if built else {},
        _surplus_controller=MagicMock(),
        _export_guard_store=lambda: store,
    )
    for name in ("export_release_recipes", "_export_guard_persist", "_export_guard_adopt",
                 "_ensure_export_guard", "_compute_export_command", "_apply_export_decision",
                 "_export_control_adapter", "_publish_export_guard_state",
                 "_primary_battery_adapter", "async_release_export_guard",
                 "_adopt_pending_export_prior"):
        setattr(fake, name, partial(getattr(SEMCoordinator, name), fake))
    return fake, gen


async def _cycle(fake, verdict, export_w, now):
    fake._sink_verdicts = {"grid_export": SinkVerdict("grid_export", verdict, "t")}
    await fake._ensure_export_guard()
    fake._compute_export_command(
        SimpleNamespace(grid_export_power=export_w, grid_power_unavailable=False), now=now)
    await fake._apply_export_decision(SimpleNamespace(
        export_command=fake._export_command,
        export_guard_enabled=bool(fake.config.get("export_guard_enabled"))))


async def _cut(fake):
    """A negative hour: the cut goes out and holds."""
    for t in (0.0, 60.0, ENGAGE + 10):
        await _cycle(fake, CLOSED, 3000.0, t)
    assert fake._export_guard.state == "engaged"


async def _release_due(fake, t0=1000.0):
    """The price came back and the release hold is over: the release goes
    out at ``t0 + RELEASE + 1``. Returns that time."""
    await _cycle(fake, OPEN, 0.0, t0)
    await _cycle(fake, OPEN, 0.0, t0 + RELEASE + 1)
    return t0 + RELEASE + 1


# ── the issue ───────────────────────────────────────────────────────────
@pytest.mark.asyncio
class TestTheRefusedPutBack:
    async def test_a_refused_put_back_goes_out_again(self):
        hass = _Hass()
        fake, gen = _live(hass)
        await _cut(fake)
        assert hass.read() == "0.0"
        hass.refuse = 1
        t = await _release_due(fake)
        assert hass.read() == "0.0", "the cloud said no"
        assert hass.lost == [], "the no reached only Home Assistant's log"
        g = fake._export_guard
        assert g.state == "releasing" and "refused" in g.reason
        assert gen.holds_export_cut(), "SEM forgot the old value"
        await _cycle(fake, OPEN, 0.0, t + RELEASE_RETRY_S - 1)
        assert hass.values().count(11000.0) == 1, "no wait before the next try"
        await _cycle(fake, OPEN, 0.0, t + RELEASE_RETRY_S + 1)
        assert hass.read() == "11000.0"
        assert g.state == "idle" and not gen.holds_export_cut()

    async def test_every_export_put_back_waits_for_its_answer(self):
        hass = _Hass()
        fake, _ = _live(hass)
        await _cut(fake)
        await _release_due(fake)
        assert [c[3] for c in hass.calls if c[2].get("value") == 11000.0] == [True]

    async def test_refused_again_and_again_waits_longer_each_time(self):
        hass = _Hass()
        fake, _ = _live(hass)
        await _cut(fake)
        hass.refuse = 99
        t = await _release_due(fake)
        waits = []
        for _ in range(7):
            sent = len(hass.values())
            step = 0.0
            while len(hass.values()) == sent:
                step += 30.0
                assert step <= 2 * RELEASE_RETRY_MAX_S, "never sent again"
                await _cycle(fake, OPEN, 0.0, t + step)
            waits.append(step)
            t += step
        assert waits[0] >= RELEASE_RETRY_S and waits[1] >= 2 * RELEASE_RETRY_S
        assert waits == sorted(waits)
        assert waits[-1] <= RELEASE_RETRY_MAX_S + 30.0, "it never gives up"
        assert fake._export_guard.repair_wanted is True

    async def test_a_put_back_that_lands_sends_nothing_more(self):
        hass = _Hass()
        fake, _ = _live(hass)
        await _cut(fake)
        t = await _release_due(fake)
        for k in range(1, 20):
            await _cycle(fake, OPEN, 0.0, t + k * 120.0)
        assert hass.values() == [0.0, 11000.0]

    async def test_the_negative_price_back_before_the_put_back(self):
        """Closed again while the put-back waits: SEM's cut still stands, so
        nothing is written. The put-back waits for the next open."""
        hass = _Hass()
        fake, gen = _live(hass)
        await _cut(fake)
        hass.refuse = 1
        t = await _release_due(fake)
        await _cycle(fake, CLOSED, 0.0, t + 10)            # the cut holds: 0 W export
        await _cycle(fake, CLOSED, 0.0, t + RELEASE_RETRY_S + 10)
        assert hass.values() == [0.0, 11000.0], "no put-back while closed"
        assert gen.holds_export_cut()
        await _release_due(fake, t + 2000.0)
        assert hass.read() == "11000.0" and not gen.holds_export_cut()
        assert hass.values() == [0.0, 11000.0, 11000.0]

    async def test_the_store_keeps_the_cut_until_the_put_back_lands(self):
        """A restart while the put-back waits adopts the cut and its old
        value: the store is only cleared by a put-back that landed."""
        hass, store = _Hass(), _Store()
        fake, _ = _live(hass, store)
        await _cut(fake)
        hass.refuse = 1
        await _release_due(fake)
        assert store.rec["engaged"] is True
        assert store.rec["recipes"]["b1"]["data"]["value"] == 11000.0
        again, gen2 = _live(hass, store)                    # a restart
        await _cycle(again, OPEN, 0.0, 0.0)
        assert gen2.holds_export_cut()
        await _cycle(again, OPEN, 0.0, RELEASE + 1)
        assert hass.read() == "11000.0" and store.rec == {"engaged": False}


    async def test_a_restart_with_the_meter_open_keeps_the_old_value(self):
        """Review: on a real first tick the guard ticks before any adapter
        exists. With the meter open it is "releasing" by the time the
        adapter asks for its old value, and that cleared it: the release
        then wrote nothing and the store said released."""
        hass, store = _Hass(), _Store()
        fake, _ = _live(hass, store)
        await _cut(fake)
        hass.refuse = 1
        await _release_due(fake)
        again, gen2 = _live(hass, store, built=False)        # a restart
        await _cycle(again, OPEN, 0.0, 0.0)                  # tick, no adapter yet
        assert again._export_guard.state == "releasing"
        again._battery_adapters["b1"] = gen2                 # the pipeline builds it
        again._adopt_pending_export_prior("b1", gen2)
        assert gen2.holds_export_cut()
        await _cycle(again, OPEN, 0.0, RELEASE + 1)
        assert hass.read() == "11000.0" and store.rec == {"engaged": False}

    async def test_the_guard_switched_off_still_puts_the_limit_back(self):
        """Review: off forces the meter open and the guard releases, but the
        decision dropped every command while off, the release too."""
        hass, store = _Hass(), _Store()
        fake, gen = _live(hass, store)
        await _cut(fake)
        fake.config["export_guard_enabled"] = False
        await _cycle(fake, CLOSED, 3000.0, 1000.0)           # off: read as open
        await _cycle(fake, CLOSED, 3000.0, 1000.0 + RELEASE + 1)
        assert hass.read() == "11000.0" and not gen.holds_export_cut()
        assert store.rec == {"engaged": False}

    async def test_the_wait_counts_from_the_answer(self):
        """Review: a Huawei write can take 60 s. The wait starts after it."""
        import asyncio
        hass = _Hass()
        fake, gen = _live(hass)
        await _cut(fake)

        async def _slow():
            await asyncio.sleep(0.05)                        # the write takes time
            raise CloudError("timeout")
        gen.command_release_export = _slow
        t = await _release_due(fake)
        g = fake._export_guard
        assert t + RELEASE_RETRY_S + 0.05 <= g._release_retry_at < t + RELEASE_RETRY_S + 5
        g2 = ExportGuard()
        t2 = _released(g2)
        g2.report_refused("x", elapsed_s=55.0)
        assert g2._release_retry_at == t2 + 55.0 + RELEASE_RETRY_S


# ── the guard alone ─────────────────────────────────────────────────────
def _released(g, t0=0.0):
    """A cut, then its release: returns the time the release went out."""
    g.update(t0, CLOSED, 3000.0)
    assert g.update(t0 + ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
    g.update(t0 + 1000.0, OPEN, 0.0)
    assert g.update(t0 + 1000.0 + RELEASE + 1, OPEN, 0.0).intent == RELEASE_EXPORT
    return t0 + 1000.0 + RELEASE + 1


class TestTheGuard:
    def test_a_refused_release_is_owed_not_refused(self):
        g = ExportGuard()
        t = _released(g)
        g.report_refused("export control failed: rate limit")
        assert g.state == "releasing" and g._applied is True
        assert "rate limit" in g.reason and "60s" in g.reason
        assert g.update(t + RELEASE_RETRY_S - 1, OPEN, 0.0).intent is None
        assert g.update(t + RELEASE_RETRY_S, OPEN, 0.0).intent == RELEASE_EXPORT

    def test_a_refused_cut_is_still_refused(self):
        """Unchanged: a refused cut holds nothing, so nothing is released."""
        g = ExportGuard()
        g.update(0.0, CLOSED, 3000.0)
        assert g.update(ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
        g.report_refused("no export control")
        assert g.state == "refused"
        g.update(1000.0, OPEN, 0.0)
        assert g.update(1000.0 + RELEASE + 1, OPEN, 0.0).intent is None

    def test_a_release_taken_starts_the_wait_again(self):
        g = ExportGuard()
        t = _released(g)
        g.report_refused("x")
        assert g.update(t + 60, OPEN, 0.0).intent == RELEASE_EXPORT
        g.report_refused("x")
        assert "120s" in g.reason
        assert g.update(t + 180, OPEN, 0.0).intent == RELEASE_EXPORT   # taken
        g.update(t + 190, OPEN, 0.0)
        assert g._release_refusals == 0 and g.state == "idle"
        _released(g, t + 1000.0)
        g.report_refused("x")
        assert "60s" in g.reason

    def test_the_wait_stops_at_fifteen_minutes(self):
        g = ExportGuard()
        _released(g)
        for _ in range(2000):                 # weeks of refusals, no overflow
            g.report_refused("x")
            assert g._release_retry_at - g._now <= RELEASE_RETRY_MAX_S
            assert g.update(g._release_retry_at, OPEN, 0.0).intent == RELEASE_EXPORT
        g.report_refused("x")
        assert g._release_retry_at - g._now == RELEASE_RETRY_MAX_S
        assert g.repair_wanted is True

    def test_a_refused_re_cut_keeps_the_release_owed(self):
        """Review: closed again while a release waits, then a re-cut that is
        refused: the first cut still stands, so the release still goes."""
        g = ExportGuard()
        t = _released(g)
        g.report_refused("x")                                # release owed
        g.update(t + 10, CLOSED, 3000.0)
        assert g.update(t + 10 + ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
        g.report_refused("work mode write did not verify")   # the re-cut
        assert g.state == "refused"
        g.update(t + 1000, OPEN, 0.0)
        assert g.update(t + 1000 + RELEASE + 1, OPEN, 0.0).intent == RELEASE_EXPORT

    def test_a_refused_re_cut_over_a_held_cut_still_releases(self):
        """Review 2: the cut taken, the meter opens and closes again before
        the release, and the re-cut is refused. The first cut still stands."""
        g = ExportGuard()
        g.update(0.0, CLOSED, 3000.0)
        assert g.update(ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
        g.update(500.0, OPEN, 0.0)                           # releasing, no write yet
        g.update(600.0, CLOSED, 3000.0)
        assert g.update(600.0 + ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
        g.report_refused("work mode write did not verify")
        g.update(2000.0, OPEN, 0.0)
        assert g.update(2000.0 + RELEASE + 1, OPEN, 0.0).intent == RELEASE_EXPORT

    def test_a_refused_first_cut_releases_nothing(self):
        g = ExportGuard()
        g.update(0.0, CLOSED, 3000.0)
        assert g.update(ENGAGE + 1, CLOSED, 3000.0).intent == LIMIT_EXPORT
        g.report_refused("no export control")
        assert g._release_owed is False

    def test_a_withheld_retry_is_sent_once_sem_steers(self):
        """(#1479) a yield holds the retry back: it is still owed after."""
        g = ExportGuard()
        t = _released(g)
        g.report_refused("x")
        assert g.update(t + RELEASE_RETRY_S, OPEN, 0.0).intent == RELEASE_EXPORT
        g.command_withheld()
        assert g.state == "releasing" and g._release_refusals == 1
        assert g.update(t + RELEASE_RETRY_S + 10, OPEN, 0.0).intent == RELEASE_EXPORT


# ── the adapters ────────────────────────────────────────────────────────
@pytest.mark.asyncio
class TestTheAdapters:
    async def test_generic_keeps_the_old_value_on_a_no(self):
        hass = _Hass()
        a = GenericBatteryAdapter(hass, {"export_limit_entity": LIMIT})
        await a.command_limit_export(0.0)
        hass.refuse = 1
        with pytest.raises(CloudError):
            await a.command_release_export()
        assert a.holds_export_cut()
        assert a.export_release_recipe()["data"]["value"] == 11000.0
        await a.command_release_export()
        assert hass.read() == "11000.0"
        assert a._last_export_intent is ExportIntent.RELEASE

    async def test_huawei_keeps_its_recipe_and_waits_long_enough(self, monkeypatch):
        seen = []

        async def _answered(hass, domain, service, data, timeout_s=10.0):
            seen.append(timeout_s)
            await hass.services.async_call(domain, service, data, blocking=True)

        from custom_components.solar_energy_management.coordinator.battery_adapters import (
            huawei,
        )
        monkeypatch.setattr(huawei, "async_call_answered", _answered)
        hass = MagicMock()
        hass.services.async_call = AsyncMock(side_effect=[None, CloudError("busy"), None])
        hass.states.get = MagicMock(side_effect=lambda e: {
            "sensor.inverter_active_power_control":
                SimpleNamespace(state="DI Active Scheduling", attributes={})}.get(e))
        a = HuaweiBatteryAdapter(hass, {
            "inverter_device_id": "dev-b", "export_device_id": "dev-inv",
            "export_guard_override_external": True,
            "export_control_readback_entity": "sensor.inverter_active_power_control"})
        await a.command_limit_export(0.0)
        with pytest.raises(CloudError):
            await a.command_release_export()
        assert a.holds_export_cut()
        await a.command_release_export()
        last = hass.services.async_call.await_args_list[-1]
        assert last.args[:2] == ("huawei_solar", "set_di_active_power_scheduling")
        assert last.kwargs.get("blocking") is True
        # (#1496) the cut waits too: cut, refused release, release
        assert seen == [answered_call.SLOW_ANSWER_TIMEOUT_S] * 3
        assert answered_call.SLOW_ANSWER_TIMEOUT_S > 40.0, "the write measured 17-40 s"
        assert not a.holds_export_cut()

    async def test_deye_a_restore_that_does_not_read_back_goes_out_again(self, monkeypatch):
        """Deye always checked its write; the guard dropped the release."""
        a = DeyeBatteryAdapter.__new__(DeyeBatteryAdapter)
        a._system_work_mode_entity = "select.deye_mode"
        a._export_mode_prior = "Self Consumption"
        a._last_export_limit_w = 0.0
        a._last_export_intent = ExportIntent.LIMIT
        tries = []

        async def _wv(ent, option, kind, answer_s=None):
            tries.append(option)
            return len(tries) > 1
        a._write_and_verify = _wv
        a._select_option = lambda ent: "Zero Export To Load"
        g = ExportGuard()
        g.update(0.0, CLOSED, 3000.0)
        g.update(ENGAGE + 1, CLOSED, 3000.0)
        from custom_components.solar_energy_management.coordinator.actuate_export import (
            actuate_export,
        )
        from custom_components.solar_energy_management.coordinator.decide_export import (
            decide_export,
        )
        t = 1000.0
        g.update(t, OPEN, 0.0)
        for now in (t + RELEASE + 1, t + RELEASE + 1 + RELEASE_RETRY_S):
            cmd = g.update(now, OPEN, 0.0)
            refused = await actuate_export(
                decide_export(SimpleNamespace(export_command=cmd,
                                              export_guard_enabled=True)), a)
            if refused:
                g.report_refused(refused)
        assert tries == ["Self Consumption", "Self Consumption"]
        assert g.state == "idle" and not a.holds_export_cut()


@pytest.mark.asyncio
async def test_a_timeout_says_what_it_was():
    from custom_components.solar_energy_management.coordinator.actuate_export import (
        actuate_export,
    )
    from custom_components.solar_energy_management.coordinator.charger_types import (
        ExportDecision,
    )
    a = SimpleNamespace(command_release_export=AsyncMock(side_effect=TimeoutError()))
    why = await actuate_export(ExportDecision(intent=ExportIntent.RELEASE), a)
    assert why == "export control failed: TimeoutError"


def test_off_lets_only_a_release_through():
    from custom_components.solar_energy_management.coordinator.decide_export import (
        decide_export,
    )
    from custom_components.solar_energy_management.coordinator.export_guard import (
        ExportCommand,
    )

    def off(intent):
        return decide_export(SimpleNamespace(
            export_command=ExportCommand(intent, 0.0, "x"), export_guard_enabled=False))
    assert off(RELEASE_EXPORT).intent is ExportIntent.RELEASE
    assert off(LIMIT_EXPORT).intent is ExportIntent.NONE
    assert off(None).intent is ExportIntent.NONE


def test_deye_adopted_cut_is_held():
    """Review 2: a Deye cut adopted after a restart did not count as SEM's,
    so the disable hand-back skipped it and saved "released"."""
    a = DeyeBatteryAdapter.__new__(DeyeBatteryAdapter)
    a.adopt_export_prior({"domain": "select", "service": "select_option",
                          "data": {"entity_id": "select.deye_mode",
                                   "option": "Self Consumption"}})
    assert a.holds_export_cut()


@pytest.mark.asyncio
async def test_a_refused_put_back_is_said_but_not_every_time(caplog):
    hass = _Hass()
    fake, _ = _live(hass)
    await _cut(fake)
    hass.refuse = 99
    t = await _release_due(fake)
    for _ in range(4):                                       # tries 2 to 5
        t = fake._export_guard._release_retry_at + 1
        await _cycle(fake, OPEN, 0.0, t)
    said = [r.getMessage() for r in caplog.records
            if "was not put back" in r.getMessage()]
    assert [m.split("(try ")[1].split(")")[0] for m in said] == ["1", "2", "4"]
    assert all(r.levelname == "WARNING" for r in caplog.records
               if "was not put back" in r.getMessage())


# ── the hand-backs ──────────────────────────────────────────────────────
@pytest.mark.asyncio
class TestTheHandBacks:
    async def test_a_disable_whose_put_back_fails_keeps_the_record(self):
        hass, store = _Hass(), _Store()
        fake, gen = _live(hass, store)
        await _cut(fake)
        hass.refuse = 1
        said = await fake.async_release_export_guard(reason="disabled")
        assert "could not release" in said and "b1" in said
        assert store.rec["engaged"] is True, "saved as released over a cut"
        assert store.rec["recipes"]["b1"]["data"]["value"] == 11000.0
        assert gen.holds_export_cut()

    async def test_a_disable_whose_put_back_lands_clears_the_record(self):
        hass, store = _Hass(), _Store()
        fake, _ = _live(hass, store)
        await _cut(fake)
        said = await fake.async_release_export_guard(reason="disabled")
        assert "released on disabled" in said
        assert store.rec == {"engaged": False}
        assert fake._export_guard.state == "idle"

    async def test_the_removal_waits_and_says_a_no(self, caplog, monkeypatch):
        import custom_components.solar_energy_management as sem
        hass = _Hass()
        hass.refuse = 1
        entry = SimpleNamespace(entry_id="e1")
        sem._PENDING_EXPORT_RELEASE["e1"] = {"b1": {
            "domain": "number", "service": "set_value",
            "data": {"entity_id": LIMIT, "value": 11000.0}}}

        async def _nothing(hass, entry):
            return None
        monkeypatch.setattr(sem, "_async_take_sems_own_files", _nothing)
        with caplog.at_level(logging.INFO):
            await sem.async_remove_entry(hass, entry)
        assert hass.calls[0][3] is True, "the removal must wait for the answer"
        assert "NOT put back" in caplog.text
        assert "export cut released" not in caplog.text


def test_the_removal_replay_waits_for_its_answer():
    """AST: the removal's export put-back goes through the answered call."""
    import custom_components.solar_energy_management as sem
    tree = ast.parse(inspect.getsource(sem.async_remove_entry))
    names = {getattr(n.func, "id", None) or getattr(n.func, "attr", None)
             for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert "async_call_answered" in names
    assert "async_call" not in names


# ── a real Home Assistant ──────────────────────────────────────────────
_real = pytest.mark.skipif(ha_plugin.SPEC is None,
                           reason="no Home Assistant test plugin installed; CI runs these")


@_real
async def test_a_refused_put_back_in_a_real_home_assistant(sem_real_hass):
    """A template number whose write goes through a cloud service that says
    no once: the refusal reaches SEM, and the next try puts it back."""
    from homeassistant.setup import async_setup_component

    hass, refusals = sem_real_hass, {"n": 0}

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
    await a.command_limit_export(0.0)
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 0.0
    refusals["n"] = 1
    with pytest.raises(CloudError):
        await a.command_release_export()
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 0.0
    assert a.holds_export_cut(), "the refusal was lost"
    await a.command_release_export()
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 11000.0
