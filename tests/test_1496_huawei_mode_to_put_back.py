"""#1496 — a Huawei export cut always knows the mode it puts back.

One register on the inverter holds its active-power mode, so SEM's cut to
0 W replaces what was there ("DI Active Scheduling" on a home under the grid
operator's control). The put-back must send that mode again. Two ways it
sent something else:

* The mode read "unavailable" at the moment of the cut, and the setting
  "cut even under external scheduling" let the cut out. Nothing was kept, so
  the put-back took the cap off ("Limited to 100 %") and the inverter left
  the operator's mode for good.
* A restart while the cut was on: the saved put-back went out, and was then
  forgotten. The read lags a write by 8-14 minutes, so the next cut in that
  time read SEM's own "Zero Power" as the inverter's mode, and every later
  put-back shut the meter again.

Now: no cut without a mode to put back. A mode that does not read is asked
again next cycle and refused only after five minutes; the saved put-back
stays what SEM found until a mode reads again.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.solar_energy_management.coordinator import actuate_export as ae
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    ExportDecision, ExportIntent, ExportNotNow,
)
from custom_components.solar_energy_management.coordinator.export_guard import (
    LIMIT_EXPORT, ExportGuard,
)
from custom_components.solar_energy_management.coordinator.sink_verdicts import CLOSED, OPEN
from custom_components.solar_energy_management.tests.test_1495_export_put_back_refused import (
    ENGAGE, _cycle, _Hass, _live, _release_due,
)

INV = "dev-inverter"
APC = "sensor.inverter_active_power_control"
DI = "set_di_active_power_scheduling"
ZERO = "set_zero_power_grid_connection"
UNCAPPED = "set_maximum_feed_grid_power_percent"
DI_RECIPE = {"domain": "huawei_solar", "service": DI, "data": {"device_id": INV}}


def _adapter(mode="unavailable", override=True, attrs=None):
    """A Huawei adapter over a mode sensor the test can change, a clock the
    test moves, and the list of services it called."""
    hass = MagicMock()
    calls: list = []

    async def _call(domain, service, data, *args, **kw):
        calls.append(service)
    hass.services.async_call = MagicMock(side_effect=_call)
    read = {"mode": mode, "attrs": dict(attrs or {})}
    hass.states.get = MagicMock(side_effect=lambda e: {
        APC: SimpleNamespace(state=read["mode"], attributes=read["attrs"])}.get(e))
    a = HuaweiBatteryAdapter(hass, {
        "inverter_device_id": "dev-battery", "export_device_id": INV,
        "export_guard_override_external": override,
        "export_control_readback_entity": APC})
    clock = {"t": 1000.0}
    a._mono = lambda: clock["t"]
    return a, read, calls, clock


# ── no cut without a mode to put back ────────────────────────────────────
@pytest.mark.asyncio
class TestTheModeDoesNotRead:
    async def test_no_cut_goes_out_while_the_mode_is_unread(self):
        a, read, calls, clock = _adapter()
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        assert calls == [], "a cut left with nothing to put back"
        assert not a.holds_export_cut()

    async def test_the_cut_goes_out_once_the_mode_reads(self):
        a, read, calls, clock = _adapter()
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] += 10
        read["mode"] = "DI Active Scheduling"
        await a.command_limit_export(0.0)
        assert calls == [ZERO]
        await a.command_release_export()
        assert calls == [ZERO, DI], "the operator's mode was not put back"

    async def test_unread_for_five_minutes_is_a_refusal(self):
        a, read, calls, clock = _adapter()
        for _ in range(29):                       # 290 s of 10 s cycles
            with pytest.raises(ExportNotNow):
                await a.command_limit_export(0.0)
            clock["t"] += 10
        clock["t"] += 10
        with pytest.raises(NotImplementedError) as exc:
            await a.command_limit_export(0.0)
        assert not isinstance(exc.value, ExportNotNow)
        assert "cannot read" in str(exc.value)
        assert calls == []

    async def test_a_later_window_waits_again(self):
        """The wait belongs to one window: an hour later it starts new."""
        a, read, calls, clock = _adapter()
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] += 3600                        # nobody asked for an hour
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)

    async def test_without_the_override_it_waits_too_and_never_cuts(self):
        a, read, calls, clock = _adapter(override=False)
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] += a.EXPORT_MODE_WAIT_S + 1
        with pytest.raises(ExportNotNow):         # asked after a gap: new wait
            await a.command_limit_export(0.0)
        assert calls == []

    async def test_an_operators_mode_without_the_override_is_refused_at_once(self):
        a, read, calls, clock = _adapter("DI Active Scheduling", override=False)
        with pytest.raises(NotImplementedError) as exc:
            await a.command_limit_export(0.0)
        assert not isinstance(exc.value, ExportNotNow) and calls == []

    async def test_a_mode_read_earlier_is_enough_while_the_read_is_out(self):
        """SEM's own write knocks the read out for a minute. The mode read at
        the first cut is still what SEM found."""
        a, read, calls, clock = _adapter("DI Active Scheduling")
        await a.command_limit_export(0.0)
        await a.command_release_export()
        read["mode"] = "unavailable"
        await a.command_limit_export(0.0)
        await a.command_release_export()
        assert calls == [ZERO, DI, ZERO, DI]

    async def test_the_cap_is_never_taken_off_for_an_unread_mode(self):
        """The fault in one line: no put-back of "Limited to 100 %"."""
        a, read, calls, clock = _adapter()
        for _ in range(40):
            try:
                await a.command_limit_export(0.0)
            except NotImplementedError:
                pass
            clock["t"] += 10
        assert UNCAPPED not in calls and calls == []

    async def test_the_dry_run_says_the_same(self):
        a, read, calls, clock = _adapter()
        row = a.export_dry_run(ExportIntent.LIMIT, 0.0)
        assert row["service"] is None and "cannot read" in row["why"]
        read["mode"] = "DI Active Scheduling"
        assert a.export_dry_run(ExportIntent.LIMIT, 0.0)["service"].endswith(ZERO)
        assert getattr(a, "_export_prior_mode", None) is None, "a dry run kept a mode"


# ── after a restart: the saved put-back is what SEM found ───────────────
@pytest.mark.asyncio
class TestAfterARestart:
    async def _restarted_and_released(self, mode="Zero Power", attrs=None):
        a, read, calls, clock = _adapter(mode, attrs=attrs)
        a.adopt_export_prior(dict(DI_RECIPE))     # the cut a restart found
        await a.command_release_export()
        assert calls == [DI]
        return a, read, calls, clock

    async def test_the_next_cut_does_not_keep_sems_own_cut_as_the_mode(self):
        """The read still shows the old cut. Three cuts, three put-backs:
        each one sends the operator's mode."""
        a, read, calls, clock = await self._restarted_and_released()
        for _ in range(3):
            await a.command_limit_export(0.0)
            await a.command_release_export()
        assert calls == [DI, ZERO, DI, ZERO, DI, ZERO, DI], (
            "a put-back shut the meter again")

    async def test_it_also_holds_with_the_read_out(self):
        a, read, calls, clock = await self._restarted_and_released("unavailable")
        await a.command_limit_export(0.0)
        await a.command_release_export()
        assert calls == [DI, ZERO, DI]

    async def test_a_mode_read_later_replaces_the_saved_one(self):
        """The owner set a 70 % cap after the restart: that is put back."""
        a, read, calls, clock = await self._restarted_and_released()
        read["mode"] = "Limited to 70.0 %"
        read["attrs"] = {"maximum_power_percent": 70.0}
        await a.command_limit_export(0.0)
        assert a.export_release_recipe()["data"]["power_percentage"] == 70.0
        await a.command_release_export()
        assert calls[-1] == UNCAPPED

    async def test_the_released_adapter_holds_no_cut_and_no_adopted_recipe(self):
        a, read, calls, clock = await self._restarted_and_released()
        assert not a.holds_export_cut() and a._adopted_recipe is None

    async def test_the_dry_run_shows_the_saved_put_back(self):
        a, read, calls, clock = await self._restarted_and_released()
        row = a.export_dry_run(ExportIntent.RELEASE, 0.0)
        assert row["service"].endswith(DI), row
        assert a.export_dry_run(ExportIntent.LIMIT, 0.0)["service"].endswith(ZERO)


# ── the seam and the guard: "not now" is not a "no" ──────────────────────
@pytest.mark.asyncio
async def test_the_seam_says_not_now_and_not_sent():
    a, read, calls, clock = _adapter()
    said = await ae.actuate_export(
        ExportDecision(ExportIntent.LIMIT, 0.0, "t"), a)
    assert said and said.not_now and not said.sent


def test_the_guard_asks_again_after_a_not_now():
    g = ExportGuard()
    g.update(0.0, "closed", 3000.0)
    cmd = g.update(ENGAGE + 1, "closed", 3000.0)
    assert cmd.intent == LIMIT_EXPORT
    g.command_withheld("export cut waits: cannot read the mode yet")
    assert g.state != "refused" and g.state != "engaged"
    assert "waits" in g.reason and g._refusals == 0
    assert g.update(ENGAGE + 11, "closed", 3000.0).intent == LIMIT_EXPORT


def _huawei_chain(mode="unavailable"):
    """The coordinator's real export chain over a Huawei adapter."""
    hass = _Hass()
    read = {"mode": mode}
    hass._states[APC] = SimpleNamespace(state=mode, attributes={})

    def _get(entity):
        if entity == APC:
            return SimpleNamespace(state=read["mode"], attributes={})
        return hass._states.get(entity)
    hass.states = SimpleNamespace(get=_get)
    fake, _gen = _live(hass)
    a = HuaweiBatteryAdapter(hass, {
        "inverter_device_id": "dev-battery", "export_device_id": INV,
        "export_guard_override_external": True,
        "export_control_readback_entity": APC})
    clock = {"t": 0.0}
    a._mono = lambda: clock["t"]
    fake._battery_adapters = {"b1": a}
    return fake, a, hass, read, clock


def _services(hass):
    return [c[1] for c in hass.calls]


@pytest.mark.asyncio
class TestTheWholeChain:
    async def test_a_blind_minute_delays_the_cut_and_does_not_lose_it(self):
        fake, a, hass, read, clock = _huawei_chain()
        for t in (0.0, 60.0, ENGAGE + 10, ENGAGE + 20, ENGAGE + 30):
            clock["t"] = t
            await _cycle(fake, CLOSED, 3000.0, t)
        g = fake._export_guard
        assert _services(hass) == [] and g.state != "refused", g.reason
        assert "waits" in g.reason
        read["mode"] = "DI Active Scheduling"
        clock["t"] = ENGAGE + 40
        await _cycle(fake, CLOSED, 3000.0, ENGAGE + 40)
        assert _services(hass) == [ZERO] and g.state == "engaged"
        await _release_due(fake)
        assert _services(hass) == [ZERO, DI]

    async def test_blind_for_good_ends_as_a_refusal_with_nothing_sent(self):
        fake, a, hass, read, clock = _huawei_chain()
        t = 0.0
        while t <= ENGAGE + a.EXPORT_MODE_WAIT_S + 30:
            clock["t"] = t
            await _cycle(fake, CLOSED, 3000.0, t)
            t += 10.0
        g = fake._export_guard
        assert g.state == "refused" and "cannot read" in g.reason
        assert _services(hass) == []
        await _cycle(fake, OPEN, 0.0, t)
        await _cycle(fake, OPEN, 0.0, t + 301)
        assert _services(hass) == [], "a put-back went out for a cut never made"

    async def test_a_waiting_cut_is_not_saved_as_made(self):
        from custom_components.solar_energy_management.tests.test_1495_export_put_back_refused import (
            _Store,
        )
        store = _Store()
        fake, a, hass, read, clock = _huawei_chain()
        fake._export_guard_store = lambda: store
        for t in (0.0, 60.0, ENGAGE + 10, ENGAGE + 20):
            clock["t"] = t
            await _cycle(fake, CLOSED, 3000.0, t)
        assert not any((s or {}).get("engaged") for s in store.saved), store.saved
