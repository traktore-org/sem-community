"""#1465 — after a restart the hold ran a night charge on in a gap.

The keep-full hold (#1439) may take over only its own charge, or a charge
that reached its target: the select path writes no lower target, so a
taken-over night charge runs on to its own 100 %. Which kind of charge
runs was kept in memory only. After an HA restart it was unknown, and the
hold took the adopted night charge as its own: in the gap between two
plan blocks the reserve stayed at 100 % and the pack charged on.

Now the kind is saved with SEM's record of the charge
(``ForcedChargeRecord``, under ``hold``) and read back when the charge is
adopted after a restart. A kind the record does not hold is not known to
be the hold: the charge is stopped first, then held. Each test runs the
real chain over a JSON store, so the saved types round trip.
"""
from __future__ import annotations

import json

from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_charge_scheduler import (
    SchedulerState,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryIntent,
)
from custom_components.solar_energy_management.tests.test_1439_hold_and_night_charge import (  # noqa: F401
    CFG,
    LATER_BLOCK,
    OPEN_BLOCK,
    RESERVE,
    SOC,
    _Store,
    _adapter,
    _cycle,
    _no_cloud_wait,
    _powerwall,
    _scheduled,
    _sched,
)


def _saved(store) -> dict:
    return json.loads(store.raw) if store.raw else {}


class TestRestartInTheNightBlock:
    async def test_the_gap_after_a_restart_stops_the_charge_then_holds(self):
        """The reporter's shape: the night block charges to 100 %, HA
        restarts, the block ends at 62 % with the next one later. The
        charge is stopped (the reserve back to the user's 0), then held."""
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _adapter(hass, rec, hold)
        d = await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "100")
        assert _saved(rec)["hold"] == {"b1": False}
        b = _adapter(hass, rec, hold)                    # HA restarts
        hass.put(SOC, "62")                              # the block ends
        d = await _cycle(b, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.STOP_FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        assert "hold" not in _saved(rec)                 # no charge, no kind
        d = await _cycle(b, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "60")
        assert _saved(rec)["hold"] == {"b1": True}

    async def test_a_manual_charge_is_not_run_on_after_a_restart(self):
        hass = _powerwall("50")
        rec, hold = _Store(), _Store()
        nn = _sched(SchedulerState.NOT_NEEDED, 0.0)
        manual = {**CFG, "battery_mode": "force_charge"}
        await _cycle(_adapter(hass, rec, hold), hass, "cheap", sched=nn,
                     cfg=manual)
        assert hass.settings() == ("autonomous", "on", "100")
        assert _saved(rec)["hold"] == {"b1": False}
        b = _adapter(hass, rec, hold)                    # HA restarts
        d = await _cycle(b, hass, "cheap", sched=nn)     # back to Auto
        assert d.intent is not BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        await _cycle(b, hass, "cheap", sched=nn)
        assert hass.settings() == ("autonomous", "on", "50")


class TestRestartInTheHold:
    async def test_a_hold_after_a_restart_writes_nothing(self):
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _adapter(hass, rec, hold)
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert hass.settings() == ("autonomous", "on", "40")
        b = _adapter(hass, rec, hold)                    # HA restarts
        n = len(hass.calls)
        for _ in range(3):
            d = await _cycle(b, hass, "cheap", sched=_scheduled(),
                             gate=LATER_BLOCK)
            assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "40")
        assert len(hass.calls) == n
        await _cycle(b, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert hass.read(RESERVE) == "100"

    async def test_a_charge_the_hold_took_at_its_target_stays_held(self):
        """The night charge reached 100 % and the hold took it over: its
        kind is now the hold's, so a restart keeps it as it is."""
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _adapter(hass, rec, hold)
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        hass.put(SOC, "100")
        d = await _cycle(a, hass, "cheap", sched=_sched())
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert _saved(rec)["hold"] == {"b1": True}
        b = _adapter(hass, rec, hold)                    # HA restarts
        hass.put(SOC, "97")
        n = len(hass.calls)
        for _ in range(3):
            d = await _cycle(b, hass, "cheap", sched=_sched())
            assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "100")
        assert len(hass.calls) == n

    async def test_a_record_with_no_kind_stops_first(self):
        """A record from before #1465 names the charge but not its kind:
        not known to be the hold, so it is stopped, then held."""
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        await _cycle(_adapter(hass, rec, hold), hass, "cheap",
                     sched=_scheduled(), gate=LATER_BLOCK)
        old = _saved(rec)
        old.pop("hold")
        rec.raw = json.dumps(old)
        b = _adapter(hass, rec, hold)                    # HA restarts
        d = await _cycle(b, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.STOP_FORCE_CHARGE
        assert hass.settings() == ("autonomous", "off", "0")
        d = await _cycle(b, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert d.intent is BatteryIntent.FORCE_CHARGE
        assert hass.settings() == ("autonomous", "on", "40")


class TestBeforeTheWrite:
    async def test_another_charge_is_on_disk_before_its_write(self):
        """Review: the hold runs (True on disk) and the night block opens.
        "Another charge" is saved before the write that raises the reserve,
        so a restart before it lands never reads a running hold."""
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _adapter(hass, rec, hold)
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=LATER_BLOCK)
        assert _saved(rec)["hold"] == {"b1": True}
        seen = []
        start = a.command_force_charge

        async def _spy(*args, **kw):
            seen.append(_saved(rec).get("hold"))
            return await start(*args, **kw)

        a.command_force_charge = _spy
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK)
        assert seen == [{"b1": False}]
        assert hass.read(RESERVE) == "100"
        assert a._charge_is_hold is False

    async def test_watch_only_saves_no_kind(self):
        from custom_components.solar_energy_management.coordinator.actuate_battery import (
            actuate_battery,
        )
        from custom_components.solar_energy_management.coordinator.charger_types import (
            BatteryDecision,
        )
        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _adapter(hass, rec, hold)
        d = BatteryDecision(battery_id="b1", intent=BatteryIntent.FORCE_CHARGE,
                            target_soc=100.0, charge_power_w=5000.0,
                            duration_min=60, reason="plan")
        await actuate_battery(d, a, observer=True)
        assert rec.raw is None
        assert not hass.calls


class TestTheRecord:
    async def test_the_kind_round_trips(self):
        store = _Store()
        r = ForcedChargeRecord(store)
        assert await r.started("select.mode", "b1")
        await r.note_kind("b1", True)
        again = ForcedChargeRecord(store)
        assert await again.kind_of("b1") is True
        await again.note_kind("b1", False)
        assert await ForcedChargeRecord(store).kind_of("b1") is False

    async def test_no_name_no_kind(self):
        store = _Store()
        r = ForcedChargeRecord(store)
        await r.note_kind("b1", True)
        assert await r.kind_of("b1") is None
        assert store.raw is None

    async def test_the_kind_goes_with_the_last_name(self):
        store = _Store()
        r = ForcedChargeRecord(store)
        assert await r.started("select.mode", "b1")
        assert await r.started("switch.permit", "b1")
        assert await r.started("select.mode", "b2")
        await r.note_kind("b1", True)
        await r.note_kind("b2", False)
        await r.left("select.mode", "b1")
        assert await ForcedChargeRecord(store).kind_of("b1") is True
        await r.stopped("switch.permit")
        assert await ForcedChargeRecord(store).kind_of("b1") is None
        assert _saved(store)["hold"] == {"b2": False}
        await r.stopped("select.mode")
        assert "hold" not in _saved(store)

    async def test_saved_only_when_it_changes(self):
        class _Counting(_Store):
            saves = 0

            async def async_save(self, data):
                self.saves += 1
                await super().async_save(data)

        store = _Counting()
        r = ForcedChargeRecord(store)
        assert await r.started("select.mode", "b1")
        n = store.saves
        for _ in range(3):
            await r.note_kind("b1", True)
        assert store.saves == n + 1

    async def test_a_failed_save_is_tried_again(self):
        class _Flaky(_Store):
            fail = False

            async def async_save(self, data):
                if self.fail:
                    raise OSError("disk")
                await super().async_save(data)

        store = _Flaky()
        r = ForcedChargeRecord(store)
        assert await r.started("select.mode", "b1")
        await r.note_kind("b1", True)
        store.fail = True
        await r.note_kind("b1", False)
        assert await r.kind_of("b1") is True             # as on disk
        store.fail = False
        await r.note_kind("b1", False)
        assert await ForcedChargeRecord(store).kind_of("b1") is False

    async def test_no_store_drops_the_kind_with_the_name(self):
        r = ForcedChargeRecord()
        assert await r.started("select.mode", "b1")
        await r.note_kind("b1", True)
        await r.stopped("select.mode")
        assert await r.started("select.mode", "b1")
        assert await r.kind_of("b1") is None

    async def test_a_damaged_kind_is_not_known(self):
        store = _Store()
        store.raw = json.dumps({"running": {"select.mode": ["b1"]},
                                "hold": {"b1": "yes"}})
        r = ForcedChargeRecord(store)
        assert await r.running("select.mode", "b1")
        assert await r.kind_of("b1") is None
        store.raw = json.dumps({"running": {"select.mode": ["b1"]},
                                "hold": ["b1"]})
        r = ForcedChargeRecord(store)
        assert await r.running("select.mode", "b1")      # the rest is kept
        assert await r.kind_of("b1") is None


class TestTheSwitchSetup:
    async def test_a_switch_charge_saves_its_kind_too(self):
        """The same chain on a switch setup (no select): the kind goes in
        the record beside the switch's name, and a restart reads it."""
        from custom_components.solar_energy_management.coordinator.battery_adapters.charge_target import (
            ChargeTargetHold,
        )
        from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
            GenericBatteryAdapter,
        )
        from custom_components.solar_energy_management.tests.test_1439_keep_full_until_cheap_end import (
            MODE,
            PERMIT,
        )
        cfg = {k: v for k, v in CFG.items()
               if k not in ("battery_charge_select_entity",
                            "battery_charge_select_option")}

        def _switch_adapter(hass, rec, hold):
            return GenericBatteryAdapter(hass, {
                **cfg,
                "forced_charge_record": ForcedChargeRecord(rec),
                "charge_target_hold": ChargeTargetHold(
                    hass, hold, configured=(RESERVE,)),
            })

        rec, hold = _Store(), _Store()
        hass = _powerwall("43")
        a = _switch_adapter(hass, rec, hold)
        await _cycle(a, hass, "cheap", sched=_scheduled(), gate=OPEN_BLOCK,
                     cfg=cfg)
        assert hass.read(PERMIT) == "on"
        assert _saved(rec)["running"] == {PERMIT: ["b1"]}
        assert _saved(rec)["hold"] == {"b1": False}
        assert hass.read(MODE) == "autonomous"           # never written
        b = _switch_adapter(hass, rec, hold)              # HA restarts
        await b.async_adopt_running_charge()
        assert b._charge_is_hold is False
        hass.put(SOC, "62")
        d = await _cycle(b, hass, "cheap", sched=_scheduled(),
                         gate=LATER_BLOCK, cfg=cfg)
        assert d.intent is BatteryIntent.STOP_FORCE_CHARGE
        assert hass.read(PERMIT) == "off"
