"""#1496 — a Deye export cut still waiting for its answer, and its put-back.

Deye's cut is a write to the work-mode select. It went out as a plain
blocking call, so nothing but the cycle's own task knew it was still out.
A put-back asked for in that time (the entry disabled or reloaded after the
teardown's 70 s wait, the guard switched off) read the select, found the
old mode still there, wrote nothing and dropped the old mode as put back.
The cut then landed, and the inverter stayed at zero export with nothing
left in SEM that knew.

Now the cut and its put-back go through the record of writes still out
(``utils.answered_call``), as on the generic and Huawei adapters: while the
cut is out the put-back is refused and stays owed, and it goes out once the
cut has landed.

The stand-in Home Assistant holds the cut's service call until its gate
opens; the adapter, ``actuate_export`` and the coordinator's export chain
are the real ones.
"""
from __future__ import annotations

import asyncio
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import actuate_export as ae
from custom_components.solar_energy_management.coordinator.battery_adapters import deye
from custom_components.solar_energy_management.coordinator.battery_adapters.deye import (
    DeyeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ExportDecision, ExportIntent,
)
from custom_components.solar_energy_management.coordinator.coordinator import SEMCoordinator
from custom_components.solar_energy_management.coordinator.export_guard import RELEASE_RETRY_S
from custom_components.solar_energy_management.coordinator.sink_verdicts import CLOSED, OPEN
from custom_components.solar_energy_management.tests.test_1495_export_put_back_refused import (
    ENGAGE, _cycle, _release_due, _Store,
)

MODE = "select.deye_system_work_mode"
FOUND, ZERO, SELL = "Zero Export To CT", "Zero Export To Load", "Selling First"
CONFIG = {
    "battery_id": "b1",
    "deye_system_work_mode_control": True,
    "deye_system_work_mode_entity": MODE,
    "deye_system_work_mode_selling_option": SELL,
    "deye_system_work_mode_zero_load_option": ZERO,
    "deye_system_work_mode_zero_ct_option": FOUND,
}


class _Hass:
    """One Home Assistant: its states, its ``data`` (kept over a reload) and
    a select service whose cut lands only when ``gate`` opens."""

    def __init__(self):
        self.data: dict = {}
        self._states = {MODE: SimpleNamespace(
            state=FOUND, attributes={"options": [SELL, ZERO, FOUND]})}
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)
        self.gate = asyncio.Event()
        self.sent: list[str] = []          # in the order they left SEM
        self.landed: list[str] = []        # in the order the inverter took them
        self.slow = {ZERO}                 # the options that wait for the gate
        self.refuse = 0                    # calls still to refuse

    async def _call(self, domain, service, data, blocking=False, **kw):
        assert (domain, service, blocking) == ("select", "select_option", True)
        option = data["option"]
        self.sent.append(option)
        if self.refuse > 0:
            self.refuse -= 1
            raise RuntimeError("busy")
        if option in self.slow:
            await self.gate.wait()         # the inverter answers late
        self._states[data["entity_id"]] = SimpleNamespace(
            state=option, attributes={"options": [SELL, ZERO, FOUND]})
        self.landed.append(option)

    def read(self):
        return self._states[MODE].state

    async def land(self):
        self.gate.set()
        await asyncio.sleep(0.05)


def _adapter(hass):
    ad = DeyeBatteryAdapter(hass, dict(CONFIG))
    ad._readback_delay_s = 0
    return ad


def _house(hass, store=None, enabled=True):
    """The coordinator's real export chain over a real Deye adapter."""
    ad = _adapter(hass)
    fake = SimpleNamespace(
        hass=hass, config={"export_guard_enabled": enabled}, _observer_mode=False,
        _export_guard=None, _export_guard_adopted=False, _export_command=None,
        _sink_verdicts={}, _battery_adapters={"b1": ad},
        _surplus_controller=MagicMock(),
        _export_guard_store=lambda: store,
    )
    for name in ("export_release_recipes", "_export_guard_persist", "_export_guard_adopt",
                 "_ensure_export_guard", "_compute_export_command", "_apply_export_decision",
                 "_export_control_adapter", "_publish_export_guard_state",
                 "_primary_battery_adapter", "async_release_export_guard",
                 "_adopt_pending_export_prior"):
        setattr(fake, name, partial(getattr(SEMCoordinator, name), fake))
    return fake, ad


@pytest.fixture
def short_waits(monkeypatch):
    """The real waits, in tenths of a second: the cycle's 5 s, the cut's
    60 s and the teardown's 70 s."""
    monkeypatch.setattr(ae, "EXPORT_INLINE_WAIT_S", 0.05)
    monkeypatch.setattr(deye, "SLOW_ANSWER_TIMEOUT_S", 0.1, raising=False)
    settle = ae.settle_export_write

    async def _settle(coord, timeout_s=0.15):
        await settle(coord, timeout_s)
    monkeypatch.setattr(ae, "settle_export_write", _settle)


async def _cut_goes_out(fake):
    for t in (0.0, 60.0, ENGAGE + 10):
        await _cycle(fake, CLOSED, 3000.0, t)


LIMIT_NOW = ExportDecision(ExportIntent.LIMIT, 0.0, "negative price")
RELEASE_NOW = ExportDecision(ExportIntent.RELEASE, 0.0, "guard switched off")


@pytest.mark.asyncio
class TestThePutBackWhileTheCutIsOut:
    async def test_the_seam_refuses_it_and_sends_it_once_the_cut_landed(self, short_waits):
        """The adapter and ``actuate_export`` alone."""
        hass = _Hass()
        ad = _adapter(hass)
        cut = asyncio.ensure_future(ae.actuate_export(LIMIT_NOW, ad))
        await asyncio.sleep(0.2)                       # older than its wait
        assert hass.sent == [ZERO] and hass.read() == FOUND, "the cut is still out"
        refused = await ae.actuate_export(RELEASE_NOW, ad)
        assert refused, "the put-back was taken as done while the cut was still out"
        assert getattr(refused, "sent", False), "it stays owed"
        assert ad.holds_export_cut(), "SEM let go of a cut that had not landed yet"
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        assert hass.sent == [ZERO], "nothing may cross a write still out"
        await hass.land()
        assert hass.read() == ZERO
        assert (await cut), "a cut with no answer in its wait reads refused"
        assert await ae.actuate_export(RELEASE_NOW, ad) is None
        assert hass.landed == [ZERO, FOUND], "the late cut stayed on"
        assert hass.read() == FOUND and not ad.holds_export_cut()

    async def test_a_disable_keeps_it_and_the_next_start_sends_it(self, short_waits):
        """The entry is disabled while the cut has waited longer than the
        teardown does."""
        hass = _Hass()
        store = _Store()
        fake, ad = _house(hass, store)
        await _cut_goes_out(fake)
        assert hass.sent == [ZERO] and hass.read() == FOUND
        said = await fake.async_release_export_guard(reason="disabled")
        assert hass.read() == FOUND and hass.sent == [ZERO], "the cut is still out"
        assert "could not release" in said, said
        assert ad.holds_export_cut()
        assert store.rec["engaged"] is True
        assert store.rec["recipes"]["b1"]["data"] == {"entity_id": MODE, "option": FOUND}
        await hass.land()
        assert hass.read() == ZERO, "the late cut landed after the disable"
        # the next start: a new lifetime on the same store, the guard off
        fake2, ad2 = _house(hass, store, enabled=False)
        await _release_due(fake2, t0=5000.0)
        assert hass.read() == FOUND, "the inverter stayed at zero export"
        assert hass.landed == [ZERO, FOUND]
        assert fake2._export_guard.state == "idle" and not ad2.holds_export_cut()
        assert store.rec == {"engaged": False}

    async def test_a_reload_with_the_guard_off_waits_for_the_cut(self, short_waits):
        """A reload runs no release; the new lifetime takes the cut over from
        the store and, with the guard off, puts it back. Home Assistant is
        the same one, so SEM's cut is still out."""
        hass = _Hass()
        store = _Store()
        fake, _ = _house(hass, store)
        await _cut_goes_out(fake)
        await ae.settle_export_write(fake)             # the unload's wait
        assert hass.read() == FOUND, "the cut is still out"
        fake2, ad2 = _house(hass, store, enabled=False)
        t = await _release_due(fake2, t0=5000.0)
        assert hass.sent == [ZERO], "nothing may cross a write still out"
        g = fake2._export_guard
        assert g.state == "releasing" and "refused" in g.reason, (g.state, g.reason)
        assert ad2.holds_export_cut(), "the old mode was dropped as put back"
        assert store.rec["engaged"] is True
        await hass.land()
        assert hass.read() == ZERO
        await _cycle(fake2, OPEN, 0.0, t + RELEASE_RETRY_S + 1)
        assert hass.read() == FOUND, "the inverter stayed at zero export"
        assert hass.landed == [ZERO, FOUND]
        assert g.state == "idle" and store.rec == {"engaged": False}

    async def test_the_guard_switched_off_in_the_cycle_puts_it_back(self, short_waits):
        hass = _Hass()
        fake, ad = _house(hass)
        await _cut_goes_out(fake)
        fake.config["export_guard_enabled"] = False
        await asyncio.sleep(0.2)                       # the cut's wait is over
        assert not ae.export_write_running(fake)
        assert fake._export_guard.state == "refused", "no answer is not held"
        t = await _release_due(fake, t0=1000.0)
        assert hass.sent == [ZERO] and ad.holds_export_cut()
        await hass.land()
        await _cycle(fake, OPEN, 0.0, t + RELEASE_RETRY_S + 1)
        assert hass.landed == [ZERO, FOUND] and hass.read() == FOUND
        assert fake._export_guard.state == "idle"


# ── review: a new cut while the put-back is still out ────────────────────
@pytest.mark.asyncio
class TestTheCutWhileThePutBackIsOut:
    """The cut landed, the price came back and the put-back is slow. The
    price turns negative again before it lands: the select still shows
    SEM's cut, and that says nothing about the put-back on its way."""

    async def test_the_seam_asks_again_and_cuts_once_the_put_back_landed(self, short_waits):
        hass = _Hass()
        hass.slow = {FOUND}
        ad = _adapter(hass)
        assert await ae.actuate_export(LIMIT_NOW, ad) is None
        assert hass.read() == ZERO
        assert await ae.actuate_export(RELEASE_NOW, ad), "no answer in its wait"
        assert hass.sent == [ZERO, FOUND] and hass.read() == ZERO, "the put-back is out"
        again = await ae.actuate_export(LIMIT_NOW, ad)
        assert again, "a cut was taken as made while the put-back was still out"
        assert getattr(again, "not_now", False), "asked again next cycle, not refused"
        assert hass.sent == [ZERO, FOUND], "nothing may cross a write still out"
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        await hass.land()
        assert hass.read() == FOUND, "the put-back landed"
        assert await ae.actuate_export(LIMIT_NOW, ad) is None
        assert hass.read() == ZERO and hass.landed == [ZERO, FOUND, ZERO]
        assert ad.holds_export_cut()
        assert ad.export_release_recipe()["data"]["option"] == FOUND

    async def test_the_guard_cuts_again_once_the_put_back_landed(self, short_waits):
        """The coordinator's chain: the guard must not read engaged over an
        inverter the put-back opened."""
        hass = _Hass()
        hass.slow = set()
        store = _Store()
        fake, ad = _house(hass, store)
        await _cut_goes_out(fake)
        g = fake._export_guard
        assert g.state == "engaged" and hass.read() == ZERO
        hass.slow = {FOUND}
        t = await _release_due(fake)
        await asyncio.sleep(0.2)                       # the put-back's wait is over
        assert g.state == "releasing" and hass.sent == [ZERO, FOUND], (g.state, g.reason)
        assert hass.read() == ZERO, "the put-back is still out"
        # the price is negative again
        await _cycle(fake, CLOSED, 3000.0, t + 10)
        await _cycle(fake, CLOSED, 3000.0, t + 10 + ENGAGE + 1)
        assert g.state != "engaged", "a cut that was not sent reads as held"
        assert hass.sent == [ZERO, FOUND], "nothing may cross a write still out"
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        await hass.land()
        assert hass.read() == FOUND, "the put-back landed: the meter is open"
        await _cycle(fake, CLOSED, 3000.0, t + 10 + ENGAGE + 20)
        assert hass.read() == ZERO, "the house exports at a negative price"
        assert g.state == "engaged" and hass.landed == [ZERO, FOUND, ZERO]
        assert store.rec["recipes"]["b1"]["data"]["option"] == FOUND
        # and the price comes back: the user's mode, not SEM's cut
        hass.slow = set()
        await _release_due(fake, t0=t + 5000.0)
        assert hass.read() == FOUND and g.state == "idle"
        assert hass.landed == [ZERO, FOUND, ZERO, FOUND]

    async def test_a_cut_over_a_cut_sem_still_holds_keeps_the_old_mode(self, short_waits):
        """The mode to put back is the one SEM found before its first cut,
        not what the select shows when a later cut is asked for."""
        hass = _Hass()
        hass.gate.set()
        ad = _adapter(hass)
        hass.refuse = 1
        assert await ae.actuate_export(LIMIT_NOW, ad), "the inverter said no"
        assert ad.holds_export_cut()
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        hass._states[MODE] = SimpleNamespace(state=SELL, attributes={})
        hass.refuse = 1
        assert await ae.actuate_export(LIMIT_NOW, ad)
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        assert await ae.actuate_export(LIMIT_NOW, ad) is None
        assert ad.export_release_recipe()["data"]["option"] == FOUND
        assert await ae.actuate_export(RELEASE_NOW, ad) is None
        assert hass.read() == FOUND


# ── what did not change ──────────────────────────────────────────────────
@pytest.mark.asyncio
class TestNoCutOut:
    async def test_a_cut_and_its_put_back_send_what_they_sent_before(self, short_waits):
        hass = _Hass()
        hass.gate.set()                                # the inverter answers at once
        calls = []
        plain = hass._call

        async def _seen(domain, service, data, blocking=False, **kw):
            calls.append((domain, service, dict(data), blocking, kw))
            return await plain(domain, service, data, blocking=blocking, **kw)
        hass.services.async_call = _seen
        fake, ad = _house(hass)
        await _cut_goes_out(fake)
        assert fake._export_guard.state == "engaged" and hass.read() == ZERO
        await _release_due(fake)
        assert calls == [
            ("select", "select_option", {"entity_id": MODE, "option": ZERO}, True, {}),
            ("select", "select_option", {"entity_id": MODE, "option": FOUND}, True, {}),
        ]
        assert fake._export_guard.state == "idle" and not ad.holds_export_cut()

    async def test_a_put_back_over_the_old_mode_still_writes_nothing(self, short_waits):
        """The owner set the old mode back by hand: no write, as before."""
        hass = _Hass()
        hass.gate.set()
        ad = _adapter(hass)
        assert await ae.actuate_export(LIMIT_NOW, ad) is None
        hass._states[MODE] = SimpleNamespace(state=FOUND, attributes={})
        assert await ae.actuate_export(RELEASE_NOW, ad) is None
        assert hass.sent == [ZERO] and not ad.holds_export_cut()

    async def test_the_other_checked_writes_are_sent_as_before(self, short_waits):
        """Only the export cut and its put-back joined the record: a sale's
        write to the same select is the plain call it was."""
        hass = _Hass()
        ad = _adapter(hass)
        assert await ad._write_and_verify(MODE, SELL, "select") is True
        assert hass.landed == [SELL] and hass.data == {}
