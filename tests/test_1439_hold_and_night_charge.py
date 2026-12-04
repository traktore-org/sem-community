"""#1439 round 2 — the keep-full hold on a Powerwall, with the night charge.

The hold keeps a pack SEM cannot cap through its grid charge's settings:
the reserve at the level the pack holds, the grid charge switch on. Two
faults, found while looking at fburgod's 04.12 morning:

* A pack at or under its reserve has nothing to keep. The hold still went
  out "at 0 %": the reserve it already had, and the grid charge switch on
  for the cheap hours (class 204: alone each write says nothing, the pair
  lets the inverter charge). Under the reserve it lowered the user's
  reserve. Now no hold: nothing is written.
* A hold that starts before the night charge's block (cheap from 20:00,
  block at 23:00) and the charge share one attempt. The select path writes
  the target once per attempt, so the charge to 100 % found the select
  showing its option and wrote nothing: the reserve stayed at the hold's
  40 % and no charge ran (class 177: "already charging" left out the
  target). Now a higher target in a running charge is written; a lower one
  is not (a settling level never steps the reserve down).

Each test runs the real chain: ``decide_battery`` → ``actuate_battery`` →
``GenericBatteryAdapter`` → the select charge path → a Powerwall whose
writes land.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_target import (
    ChargeTargetHold,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    GenericChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    _forced_charge_is_hold,
    _keep_full_floor,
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
    keep_full_tonight,
)
from custom_components.solar_energy_management.tests.test_1439_keep_full_until_cheap_end import (
    CFG,
    MODE,
    PERMIT,
    RESERVE,
    SOC,
    _Hass,
    _Store,
    _adapter,
    _kept_by_charge,
    _sched,
    _verdicts,
)


@pytest.fixture(autouse=True)
def _no_cloud_wait(monkeypatch):
    monkeypatch.setattr(GenericChargeAdapter, "SHOW_WITHIN_S", 0.0)
    monkeypatch.setattr(GenericChargeAdapter, "AWAY_FOR_S", 0.0)


def _powerwall(soc: str, *, mode="autonomous", reserve="0") -> _Hass:
    """fburgod's Powerwall: the mode is already the charge option, the
    backup reserve is 0 and grid charging is off."""
    hass = _Hass(soc=soc)
    hass.put(MODE, mode)
    hass.put(RESERVE, reserve)
    return hass


#: the coordinator as ``_keep_full_floor`` reads it: the switch is on
_ON = SimpleNamespace(config={"battery_keep_full_to_cheap_end": True})

OPEN_BLOCK = SimpleNamespace(covered=True, in_block=True, block_power_w=5000.0)
LATER_BLOCK = SimpleNamespace(covered=True, in_block=False, block_power_w=0.0,
                              next_block_start=None)


async def _cycle(adapter, hass, level, *, sched, gate=None, cfg=CFG):
    """One battery cycle as ``battery_cycle`` runs it: adopt (reads the
    records), the view with the coordinator's own keep-full inputs, the
    decision, the actuation."""
    await adapter.async_adopt_running_charge()
    keep_full = keep_full_tonight(True, False)        # switch on, little sun
    kept = _kept_by_charge(adapter, keep_full)
    view = BatteryView(
        runtime=BatteryRuntime(battery_id="b1",
                               last_known_soc=float(hass.read(SOC))),
        config=cfg, fleet=FleetContext(), charging_state="idle",
        ev_charging=False, ev_connected=False, home_consumption_w=900.0,
        scheduler_decision=sched, plan_gate=gate,
        sink_verdicts=_verdicts(level, keep_full=keep_full),
        sem_forced_charge=forced_ops(adapter)[0],
        keep_full_by_charge=kept,
        keep_full_floor_pct=_keep_full_floor(_ON, adapter, cfg),
        forced_charge_is_hold=_forced_charge_is_hold(adapter))
    d = decide_battery(view)
    await actuate_battery(d, adapter)
    return d


def _scheduled(target=100.0):
    return _sched(SchedulerState.SCHEDULED, target)


# ── nothing to keep ──────────────────────────────────────────────────────

class TestNothingToKeep:
    async def test_an_empty_pack_turns_nothing_on(self):
        """20:00, cheap, the pack at 0 % and its block later in the night:
        no hold, so the grid charge switch stays off."""
        hass = _powerwall("0")
        a = _adapter(hass, _Store(), _Store())
        for _ in range(3):
            d = await _cycle(a, hass, "cheap", sched=_scheduled(),
                             gate=LATER_BLOCK)
            assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        assert not [c for c in hass.calls if c[0] in ("switch", "number")]

    async def test_a_pack_at_its_reserve_is_not_held(self):
        hass = _powerwall("22", reserve="20")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap",
                         sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "20")

    async def test_a_pack_under_its_reserve_never_lowers_it(self):
        """The battery's reserve 30, SEM's setting unset (20): a pack at 27 %
        is under the battery's own reserve — nothing written, never 25."""
        hass = _powerwall("27", reserve="30")
        a = _adapter(hass, _Store(), _Store())
        for _ in range(2):
            d = await _cycle(a, hass, "cheap",
                             sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
            assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.read(RESERVE) == "30"
        assert hass.read(PERMIT) == "off"

    async def test_the_batterys_own_zero_reserve_keeps_what_is_above_it(self):
        """fburgod's reserve is 0 and SEM's setting is unset (20): a pack at
        22 % is kept at 20 % — the battery's own reserve decides."""
        hass = _powerwall("22")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap",
                         sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "20")

    async def test_a_standing_hold_does_not_flap_on_one_step(self):
        """Kept at 25 %; the level wobbles 24.9 / 25: the hold stands, and
        nothing is written again until the dear hours."""
        hass = _powerwall("27", reserve="20")
        a = _adapter(hass, _Store(), _Store())
        nn = _sched(SchedulerState.NOT_NEEDED, 0.0)
        await _cycle(a, hass, "cheap", sched=nn)
        assert hass.settings() == ("autonomous", "on", "25")
        n = len(hass.calls)
        for soc in ("24.9", "25", "24.9", "25", "24.9"):
            hass.put(SOC, soc)
            d = await _cycle(a, hass, "cheap", sched=nn)
            assert d.intent is BatteryIntent.FORCE_CHARGE
        assert len(hass.calls) == n
        await _cycle(a, hass, "normal", sched=nn)
        assert hass.settings() == ("autonomous", "off", "20")

    async def test_an_explicit_zero_reserve_still_holds_what_is_there(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        cfg = {**CFG, "battery_reserve_soc": 0}
        d = await _cycle(a, hass, "cheap", cfg=cfg,
                         sched=_sched(SchedulerState.NOT_NEEDED, 0.0))
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "40")

    async def test_the_charged_pack_is_still_kept(self):
        hass = _powerwall("100")
        a = _adapter(hass, _Store(), _Store())
        d = await _cycle(a, hass, "cheap", sched=_sched())
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "100")


# ── the hold, then the night charge ──────────────────────────────────────

class TestTheNightChargeAfterAHold:
    async def _night(self, hass, a):
        # 20:00 cheap: the block opens at 23:00, the pack is kept at 40 %
        d = await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.read(RESERVE) == "40"
        # 23:00 the block opens: the charge to 100 % raises the reserve
        d = await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert d.target_soc == 100.0
        assert hass.settings() == ("autonomous", "on", "100")

    async def test_the_block_raises_the_reserve(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await self._night(hass, a)
        n = len(hass.calls)
        # the charge runs: nothing more is written while it does
        for _ in range(3):
            await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert len(hass.calls) == n

    async def test_full_then_kept_then_put_back_at_four(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await self._night(hass, a)
        hass.put(SOC, "100")
        n = len(hass.calls)
        for soc in ("100", "99", "96", "94"):    # settles: never stepped down
            hass.put(SOC, soc)
            d = await _cycle(a, hass, "cheap", sched=_sched())
            assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.read(RESERVE) == "100"
        assert len(hass.calls) == n
        # 04:00 the dear hours: the user's own values, not the hold's 40 %
        await _cycle(a, hass, "normal", sched=_sched())
        assert hass.settings() == ("autonomous", "off", "0")

    async def test_the_mode_written_by_the_hold_works_the_same(self):
        hass = _powerwall("43", mode="self_consumption")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.settings() == ("autonomous", "on", "40")
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "100"
        await _cycle(a, hass, "normal", sched=_sched())
        assert hass.settings() == ("self_consumption", "off", "0")

    async def test_a_restart_between_hold_and_block_still_raises(self):
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        await _cycle(_adapter(hass, rec, hold), hass, "cheap",
                     sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.read(RESERVE) == "40"
        b = _adapter(hass, rec, hold)           # HA restarts
        await b.async_adopt_running_charge()
        await _cycle(b, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "100"
        await _cycle(b, hass, "normal", sched=_sched())
        for _ in range(3):        # a put-back pending is retried by the stop
            await _cycle(b, hass, "normal", sched=_sched())
        assert hass.settings() == ("autonomous", "off", "0")


# ── the select charge's target, in one attempt ───────────────────────────

    async def test_a_second_hold_after_a_stop_still_raises(self):
        """Review: a stop puts the reserve back, a new hold starts while the
        put-back is still remembered — the block's 100 % is still written
        (the value in force is the last one written, not the highest the
        record ever held)."""
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await self._night(hass, a)                       # 40, then 100
        await _cycle(a, hass, "normal", sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.settings() == ("autonomous", "off", "0")
        hass.put(SOC, "62")
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.read(RESERVE) == "60"
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "100"

    async def test_a_reserve_set_by_hand_is_not_written_over(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.read(RESERVE) == "40"
        hass.put(RESERVE, "55")                          # the user's own
        n = len(hass.calls)
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "55"
        assert not [c for c in hass.calls[n:] if c[0] == "number"]


class TestNotTheHold:
    """Review r2, HIGH: the hold took over any charge SEM ran in a cheap
    hour, and the select path writes no lower target: the night charge ran
    on through the gap between its blocks, and a manual Force charge ran on
    to 100 % after Auto."""

    async def test_the_gap_between_blocks_stops_the_charge_then_holds(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.settings() == ("autonomous", "on", "100")
        hass.put(SOC, "62")                  # the block ends at 62 %
        d = await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.STOP_FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        d = await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "60")
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "100"   # the next block raises it

    async def test_a_manual_charge_is_not_run_on_after_auto(self):
        hass = _powerwall("50")
        a = _adapter(hass, _Store(), _Store())
        nn = _sched(SchedulerState.NOT_NEEDED, 0.0)
        manual = {**CFG, "battery_mode": "force_charge"}
        d = await _cycle(a, hass, "cheap", sched=nn, cfg=manual)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "100")
        d = await _cycle(a, hass, "cheap", sched=nn)       # back to Auto
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        await _cycle(a, hass, "cheap", sched=nn)
        assert hass.settings() == ("autonomous", "on", "50")

    async def test_a_charge_that_reached_its_target_is_kept_as_it_is(self):
        hass = _powerwall("43")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        hass.put(SOC, "100")
        n = len(hass.calls)
        for _ in range(3):
            d = await _cycle(a, hass, "cheap", sched=_sched())
            assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "100")
        assert len(hass.calls) == n


class TestOneAttempt:
    async def test_a_rising_target_is_written_once(self):
        hass = _powerwall("30")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "normal", sched=_scheduled(60.0), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "60"
        await _cycle(a, hass, "normal", sched=_scheduled(80.0), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "80"
        n = len(hass.calls)
        await _cycle(a, hass, "normal", sched=_scheduled(80.0), gate=OPEN_BLOCK)
        assert len(hass.calls) == n

    async def test_a_lower_target_is_not_written(self):
        hass = _powerwall("30")
        a = _adapter(hass, _Store(), _Store())
        await _cycle(a, hass, "normal", sched=_scheduled(80.0), gate=OPEN_BLOCK)
        n = len(hass.calls)
        await _cycle(a, hass, "normal", sched=_scheduled(60.0), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "80"
        assert len(hass.calls) == n

    async def test_an_unreadable_reserve_is_not_written(self):
        """After a restart the hold reads the number before it writes: one
        that gives no value is left, and the charge runs on."""
        rec, hold = _Store(), _Store()
        hass = _powerwall("30")
        await _cycle(_adapter(hass, rec, hold), hass, "normal",
                     sched=_scheduled(60.0), gate=OPEN_BLOCK)
        b = _adapter(hass, rec, hold)
        await b.async_adopt_running_charge()
        hass.put(RESERVE, "unavailable")
        n = len(hass.calls)
        d = await _cycle(b, hass, "normal", sched=_scheduled(80.0),
                         gate=OPEN_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert not [c for c in hass.calls[n:] if c[0] == "number"]


class TestInForce:
    async def test_none_until_held_then_the_last_written(self):
        hass = _powerwall("30")
        hold = ChargeTargetHold(hass, _Store(), configured=(RESERVE,))
        assert await hold.in_force(RESERVE) is None
        assert await hold.write(RESERVE, 40)
        assert await hold.write(RESERVE, 100)
        assert await hold.in_force(RESERVE) == 100.0
        assert await hold.write(RESERVE, 40)
        assert await hold.in_force(RESERVE) == 40.0
        await hold.put_back(RESERVE)
        assert await hold.in_force(RESERVE) is None
        assert hass.read(RESERVE) == "0"

    async def test_the_last_value_survives_a_restart(self):
        store = _Store()
        hass = _powerwall("30")
        hold = ChargeTargetHold(hass, store, configured=(RESERVE,))
        assert await hold.write(RESERVE, 100)
        assert await hold.write(RESERVE, 40)
        again = ChargeTargetHold(hass, store, configured=(RESERVE,))
        assert await again.in_force(RESERVE) == 40.0

    async def test_the_user_value_is_the_saved_one_while_held(self):
        hass = _powerwall("30", reserve="15")
        hold = ChargeTargetHold(hass, _Store(), configured=(RESERVE,))
        assert hold.user_value(RESERVE) is None          # record not read yet
        assert await hold.in_force(RESERVE) is None      # reads the record
        assert hold.user_value(RESERVE) == 15.0
        assert await hold.write(RESERVE, 80)
        assert hold.user_value(RESERVE) == 15.0          # not SEM's 80


class TestWiring:
    def test_the_view_gets_the_floor_from_the_coordinator(self):
        """AST: every battery view passes ``keep_full_floor_pct`` from
        ``_keep_full_floor`` (a field nothing fills reads as unknown)."""
        import ast
        from ._coordinator_source import coordinator_source
        tree = ast.parse(coordinator_source())
        views = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "BatteryView"]
        assert views
        for c in views:
            kw = {k.arg: k for k in c.keywords}
            assert "keep_full_floor_pct" in kw
            assert "_keep_full_floor" in ast.unparse(
                kw["keep_full_floor_pct"].value)

    def test_the_view_gets_the_charge_kind_from_the_adapter(self):
        import ast
        from ._coordinator_source import coordinator_source
        tree = ast.parse(coordinator_source())
        views = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
                 and getattr(c.func, "id", None) == "BatteryView"]
        assert views
        for c in views:
            kw = {k.arg: k for k in c.keywords}
            assert "_forced_charge_is_hold" in ast.unparse(
                kw["forced_charge_is_hold"].value)

    def test_a_switch_setup_keeps_sems_reserve(self):
        """Review r2: on a switch setup the number is often an upper limit
        (100): it is not read as the battery's reserve."""
        class _Hold:
            def user_value(self, entity):
                return 100.0
        adapter = SimpleNamespace(_charge_adapter=SimpleNamespace(
            target_hold=_Hold()))
        switch_cfg = {"battery_force_charge_switch": PERMIT,
                      "battery_target_soc_entity": RESERVE}
        assert _keep_full_floor(_ON, adapter, switch_cfg) is None

    def test_switch_off_reads_nothing(self):
        asked = []

        class _Hold:
            def user_value(self, entity):
                asked.append(entity)
                return 0.0

        adapter = SimpleNamespace(_charge_adapter=SimpleNamespace(
            target_hold=_Hold()))
        assert _keep_full_floor(SimpleNamespace(config={}), adapter, CFG) is None
        assert asked == []
        assert _keep_full_floor(_ON, adapter, CFG) == 0.0
        assert asked == [RESERVE]
