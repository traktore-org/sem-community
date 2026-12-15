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


def _adapter(mode="unavailable", override=True, attrs=None, world=None):
    """A Huawei adapter over a mode sensor the test can change, a clock the
    test moves, and the list of services it called. ``world``: an earlier
    adapter's ``(hass, read, calls, clock)``, for a reload in the same Home
    Assistant run."""
    if world is None:
        hass = MagicMock()
        hass.data = {}
        calls: list = []

        async def _call(domain, service, data, *args, **kw):
            calls.append(service)
            hass.sent.append((service, dict(data)))
        hass.sent = []
        hass.services.async_call = MagicMock(side_effect=_call)
        read = {"mode": mode, "attrs": dict(attrs or {})}
        hass.states.get = MagicMock(side_effect=lambda e: {
            APC: SimpleNamespace(state=read["mode"], attributes=read["attrs"])}.get(e))
        clock = {"t": 1000.0}
    else:
        hass, read, calls, clock = world
    a = HuaweiBatteryAdapter(hass, {
        "inverter_device_id": "dev-battery", "export_device_id": INV,
        "export_guard_override_external": override,
        "export_control_readback_entity": APC})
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
        assert "switched off" not in str(exc.value), "the sensor has a state"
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

    async def test_without_the_override_a_known_mode_is_no_leave_to_cut_blind(self):
        """The operator may have taken the inverter over since the last read."""
        a, read, calls, clock = _adapter("Unlimited", override=False)
        await a.command_limit_export(0.0)
        await a.command_release_export()
        read["mode"] = "unavailable"
        row = a.export_dry_run(ExportIntent.LIMIT, 0.0)
        assert row["service"] is None and "cannot read" in row["why"]
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        assert calls == [ZERO, "reset_maximum_feed_grid_power"]

    async def test_asked_now_and_then_it_still_ends_as_a_refusal(self):
        """Export comes and goes, so the guard asks once a minute, not every
        cycle: the same wait, not a new one each time."""
        a, read, calls, clock = _adapter()
        for _ in range(4):
            with pytest.raises(ExportNotNow):
                await a.command_limit_export(0.0)
            clock["t"] += 70
        clock["t"] += 70
        with pytest.raises(NotImplementedError) as exc:
            await a.command_limit_export(0.0)
        assert not isinstance(exc.value, ExportNotNow)

    async def test_the_window_after_a_refusal_waits_again(self):
        a, read, calls, clock = _adapter()
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] += a.EXPORT_MODE_WAIT_S
        with pytest.raises(NotImplementedError) as exc:
            await a.command_limit_export(0.0)
        assert not isinstance(exc.value, ExportNotNow)
        clock["t"] += 90                          # the shortest holds: a new window
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)

    async def test_a_read_that_came_ends_the_wait(self):
        """290 s unread, then a read and a cut: the next blind moment starts
        its own wait, it is not refused on the old one."""
        a, read, calls, clock = _adapter(override=False)
        for _ in range(29):
            with pytest.raises(ExportNotNow):
                await a.command_limit_export(0.0)
            clock["t"] += 10
        read["mode"] = "Unlimited"
        await a.command_limit_export(0.0)
        clock["t"] += 10
        await a.command_release_export()
        read["mode"] = "unavailable"
        clock["t"] += 10
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)

    async def test_a_sensor_with_no_state_says_so(self):
        """huawei_solar ships the mode sensor switched off."""
        a, read, calls, clock = _adapter()
        a._hass.states.get = MagicMock(return_value=None)
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] += a.EXPORT_MODE_WAIT_S
        with pytest.raises(NotImplementedError, match="switched off"):
            await a.command_limit_export(0.0)

    async def test_no_sensor_at_all_says_so_too(self):
        hass = MagicMock()
        hass.data = {}
        hass.states.get = MagicMock(return_value=None)
        a = HuaweiBatteryAdapter(hass, {
            "inverter_device_id": "dev-battery", "export_device_id": INV,
            "export_guard_override_external": True})
        a._export_readback_entity = lambda: ""
        clock = {"t": 0.0}
        a._mono = lambda: clock["t"]
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        clock["t"] = a.EXPORT_MODE_WAIT_S
        with pytest.raises(NotImplementedError, match="switched off"):
            await a.command_limit_export(0.0)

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
        await a.command_release_export()
        assert a._hass.sent[-1] == (UNCAPPED, {"device_id": INV,
                                               "power_percentage": 70.0})

    async def test_the_released_adapter_holds_no_cut_and_no_adopted_recipe(self):
        a, read, calls, clock = await self._restarted_and_released()
        assert not a.holds_export_cut() and a._adopted_recipe is None

    async def test_a_put_back_in_another_adapters_words_is_not_kept(self):
        """A cut made through an export-limit number, taken over by this
        adapter: the number's old value is not this inverter's mode."""
        a, read, calls, clock = _adapter("unavailable")
        number = {"domain": "number", "service": "set_value",
                  "data": {"entity_id": "number.inv_export_limit", "value": 9000.0}}
        a.adopt_export_prior(dict(number))
        await a.command_release_export()
        assert calls == ["set_value"] and a._export_found_recipe is None
        with pytest.raises(ExportNotNow):
            await a.command_limit_export(0.0)
        assert calls == ["set_value"], "a cut went out with a number's value to put back"

    async def test_a_put_back_for_another_inverter_is_not_kept(self):
        a, read, calls, clock = _adapter("unavailable")
        other = {"domain": "huawei_solar", "service": DI,
                 "data": {"device_id": "dev-other-inverter"}}
        a.adopt_export_prior(dict(other))
        await a.command_release_export()
        assert a._export_found_recipe is None

    async def test_another_integrations_call_on_this_device_is_not_kept(self):
        a, read, calls, clock = _adapter("unavailable")
        a.adopt_export_prior({"domain": "modbus", "service": "write_register",
                              "data": {"device_id": INV}})
        await a.command_release_export()
        assert a._export_found_recipe is None

    async def test_a_cut_still_held_can_be_cut_in_the_dry_run(self):
        """A cut taken over from the store with the read out: the dry run of
        a cut still names the service."""
        a, read, calls, clock = _adapter("unavailable")
        a.adopt_export_prior(dict(DI_RECIPE))
        assert a.export_dry_run(ExportIntent.LIMIT, 0.0)["service"].endswith(ZERO)

    async def test_the_dry_run_of_a_held_cut_is_what_the_release_sends(self):
        """The cut was made on the saved put-back; the read came later. The
        dry run shows the saved one, as the release sends it."""
        a, read, calls, clock = await self._restarted_and_released()
        saved = {"domain": "huawei_solar", "service": UNCAPPED,
                 "data": {"device_id": INV, "power_percentage": 60.0}}
        a._export_found_recipe = dict(saved)
        await a.command_limit_export(0.0)         # the read still shows the cut
        read["mode"] = "DI Active Scheduling"     # … and catches up later
        row = a.export_dry_run(ExportIntent.RELEASE, 0.0)
        await a.command_release_export()
        assert row["data"] == saved["data"] == a._hass.sent[-1][1]

    async def test_the_dry_run_shows_the_saved_put_back(self):
        a, read, calls, clock = await self._restarted_and_released()
        row = a.export_dry_run(ExportIntent.RELEASE, 0.0)
        assert row["service"].endswith(DI), row
        assert a.export_dry_run(ExportIntent.LIMIT, 0.0)["service"].endswith(ZERO)


# ── a reload: a new adapter in the same Home Assistant run ──────────────
@pytest.mark.asyncio
class TestAfterAReload:
    """Saving the options builds a new adapter. huawei_solar still shows the
    old cut for minutes, and the new adapter knew nothing of it."""

    async def test_a_cut_after_a_reload_puts_the_operators_mode_back(self):
        world = _adapter("DI Active Scheduling")
        a, read, calls, clock = world
        await a.command_limit_export(0.0)
        await a.command_release_export()
        read["mode"] = "Zero Power"               # the read still shows the cut
        b, *_ = _adapter(world=(a._hass, read, calls, clock))     # the reload
        for _ in range(2):
            await b.command_limit_export(0.0)
            await b.command_release_export()
        assert calls == [ZERO, DI, ZERO, DI, ZERO, DI], (
            "the new adapter took SEM's own cut for the inverter's mode")

    async def test_a_restart_then_a_reload(self):
        world = _adapter("Zero Power")
        a, read, calls, clock = world
        a.adopt_export_prior(dict(DI_RECIPE))
        await a.command_release_export()
        b, *_ = _adapter(world=(a._hass, read, calls, clock))
        await b.command_limit_export(0.0)
        await b.command_release_export()
        assert calls == [DI, ZERO, DI]

    async def test_the_dry_run_after_a_reload(self):
        world = _adapter("DI Active Scheduling")
        a, read, calls, clock = world
        await a.command_limit_export(0.0)
        await a.command_release_export()
        read["mode"] = "Zero Power"
        b, *_ = _adapter(world=(a._hass, read, calls, clock))
        assert b.export_dry_run(ExportIntent.RELEASE, 0.0)["service"].endswith(DI)

    async def test_a_reload_while_the_cut_is_on(self):
        """The mode is kept from the moment the cut is sent."""
        world = _adapter("DI Active Scheduling")
        a, read, calls, clock = world
        await a.command_limit_export(0.0)
        read["mode"] = "Zero Power"
        b, *_ = _adapter(world=(a._hass, read, calls, clock))
        await b.command_limit_export(0.0)
        await b.command_release_export()
        assert calls == [ZERO, ZERO, DI]

    async def _released_then_reloaded(self, mode_after="Zero Power"):
        world = _adapter("DI Active Scheduling")
        a, read, calls, clock = world
        await a.command_limit_export(0.0)
        await a.command_release_export()
        read["mode"] = mode_after
        b, *_ = _adapter(world=(a._hass, read, calls, clock))
        return a, b, read, calls, clock

    async def test_the_put_back_alone_knows_it_after_a_reload(self):
        a, b, read, calls, clock = await self._released_then_reloaded()
        assert b.export_release_recipe()["service"] == DI

    async def test_the_dry_run_of_a_cut_knows_it_after_a_reload(self):
        a, b, read, calls, clock = await self._released_then_reloaded("unavailable")
        assert b.export_dry_run(ExportIntent.LIMIT, 0.0)["service"].endswith(ZERO)

    async def test_hours_later_the_new_adapter_reads_the_mode_itself(self):
        """The read is true again long after SEM's last write: the owner set
        a 70 % cap since, and that is what goes back."""
        a, b, read, calls, clock = await self._released_then_reloaded()
        clock["t"] += 6 * 3600
        read["mode"] = "Limited to 70.0 %"
        read["attrs"] = {"maximum_power_percent": 70.0}
        await b.command_limit_export(0.0)
        await b.command_release_export()
        assert a._hass.sent[-1] == (UNCAPPED, {"device_id": INV,
                                               "power_percentage": 70.0})

    async def test_the_new_adapter_keeps_what_it_knows_itself(self):
        a, b, read, calls, clock = await self._released_then_reloaded()
        own = ("Limited to 70.0 %", {"watt": None, "percent": 70.0})
        b._export_prior_mode = own
        b._export_recall()
        assert b._export_prior_mode == own

    async def test_it_is_taken_over_once(self):
        a, b, read, calls, clock = await self._released_then_reloaded()
        b._export_recall()
        b._export_prior_mode = None
        b._export_recall()
        assert b._export_prior_mode is None

    async def test_a_dry_run_and_a_probe_leave_the_memory_alone(self):
        import copy
        a, b, read, calls, clock = await self._released_then_reloaded()
        before = copy.deepcopy(a._hass.data)
        clock["t"] += 60
        b.export_dry_run(ExportIntent.LIMIT, 0.0)
        b.export_dry_run(ExportIntent.RELEASE, 0.0)
        assert b.replays_export_prior(dict(DI_RECIPE))
        assert a._hass.data == before

    async def test_a_broken_memory_costs_nothing(self):
        """An error before the write would read as a cut that was sent."""
        a, b, read, calls, clock = await self._released_then_reloaded("DI Active Scheduling")
        slot = a._hass.data[b._EXPORT_MEMORY_KEY][INV]
        slot.update(prior_mode="x", found="y", cut_sent_w="z", written_at="w")
        await b.command_limit_export(0.0)
        await b.command_release_export()
        assert calls[-2:] == [ZERO, DI]

    async def test_another_inverter_knows_nothing_of_it(self):
        world = _adapter("DI Active Scheduling")
        a, read, calls, clock = world
        await a.command_limit_export(0.0)
        await a.command_release_export()
        other = HuaweiBatteryAdapter(a._hass, {
            "inverter_device_id": "dev-battery-2", "export_device_id": "dev-inverter-2",
            "export_guard_override_external": True,
            "export_control_readback_entity": APC})
        other._export_recall()
        assert getattr(other, "_export_prior_mode", None) is None
        assert getattr(other, "_export_cut_sent_w", None) is None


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
