"""(#1362, 28.12.2026) The house must end on the battery, or SEM says so.

Four reports in two weeks were one act: SEM set the inverter's mode for the
cheap hours and did not get it back. Each fix closed the way the cloud had
failed that day. These tests ask the question the reporter asks, of every
way the stand-in cloud can fail (``cloud_inverter_rig``):

    after SEM's decision goes back to normal and the faults are over, is
    the inverter back on the battery within the time SEM allows itself, or
    does SEM report an error?

A quiet house on the grid is the failure: the inverter in the hold mode, no
record of SEM's, and no error.
"""
from __future__ import annotations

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
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)

from .cloud_inverter_rig import (
    MAINS, MODE, SOURCE, UTILITY, CloudInverter, Store,
)

CYCLE_S = 55.0
#: the longest SEM may take to get the house back on the battery once the
#: cloud works again: one full put-back wait and two cycles
BACK_WITHIN_S = hold_select.PUT_BACK_MAX_WAIT_S + 2 * CYCLE_S


@pytest.fixture
def inv(monkeypatch):
    rig = CloudInverter()
    monkeypatch.setattr(hold_select.time, "monotonic", rig.monotonic)
    monkeypatch.setattr(hold_select.time, "time", rig.epoch)
    return rig


class House:
    """Two packs behind one inverter, as in the report."""

    def __init__(self, inv: CloudInverter, guard: bool = True) -> None:
        self.inv, self.store, self.guard = inv, Store(), guard
        self.charge_store = Store()
        self.start()

    def start(self) -> None:
        """A (re)start: new adapters, the records read from their stores."""
        rec = ForcedChargeRecord(self.store)
        charge = ForcedChargeRecord(self.charge_store)
        self.packs = []
        for bid in ("b1", "b2"):
            cfg = {"battery_hold_select_entity": MODE,
                   "battery_hold_select_option": UTILITY,
                   "battery_hold_record": rec, "battery_id": bid}
            if self.guard:
                cfg.update({"battery_charge_select_entity": SOURCE,
                            "battery_charge_select_option": MAINS,
                            "forced_charge_record": charge})
            self.packs.append((bid, GenericBatteryAdapter(self.inv, cfg)))

    async def cycle(self, intent: BatteryIntent, seconds: float = CYCLE_S) -> None:
        for bid, adapter in self.packs:
            adopt = getattr(adapter, "async_adopt_hold", None)
            if adopt is not None:
                await adopt()
            await actuate_battery(BatteryDecision(
                battery_id=bid, intent=intent, discharge_limit_w=0.0,
                pack_w=self.inv.pack_w(),
                pack_idle_soc=self.inv.idle_soc()), adapter)
        self.inv.advance(seconds)

    async def run(self, intent: BatteryIntent, seconds: float) -> None:
        end = self.inv.t + seconds
        while self.inv.t < end:
            await self.cycle(intent)

    def says(self) -> str:
        return " | ".join(str(a.last_error) for _, a in self.packs if a.last_error)


HOLD, NORMAL = BatteryIntent.LIMIT_DISCHARGE, BatteryIntent.NORMAL


async def _held(house: House) -> None:
    await house.run(HOLD, 4 * 3600)
    assert house.inv.truth[MODE] == UTILITY, "the hold itself did not land"


def _back_or_said(house: House) -> None:
    inv = house.inv
    assert inv.on_battery() or house.says(), (
        "the house is still on the grid and SEM says nothing: "
        f"inverter '{inv.truth[MODE]}', select shows '{inv.shown[MODE]}', "
        f"mode writes {inv.sent()[-6:]}")


class TestThePutBack:
    async def test_a_clean_cloud(self, inv):
        house = House(inv)
        await _held(house)
        await house.run(NORMAL, BACK_WITHIN_S)
        assert inv.on_battery()

    async def test_refused_for_two_hours(self, inv):
        house = House(inv)
        await _held(house)
        inv.refuse_until = inv.t + 2 * 3600
        await house.run(NORMAL, 2 * 3600)
        _back_or_said(house)
        await house.run(NORMAL, BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_the_select_is_down_for_two_hours(self, inv):
        house = House(inv)
        await _held(house)
        inv.down_until = inv.t + 2 * 3600
        await house.run(NORMAL, 2 * 3600)
        _back_or_said(house)
        await house.run(NORMAL, BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    @pytest.mark.parametrize("poll_s", [0.0, 300.0, 1200.0, 3600.0])
    async def test_taken_by_the_cloud_and_not_done(self, inv, poll_s):
        """The cloud takes the put-back and shows it; the inverter's logger
        is offline for an hour and never gets it."""
        inv.poll_s = poll_s
        inv._next_poll = inv.t + poll_s if poll_s else None
        house = House(inv)
        await _held(house)
        inv.swallow_until = inv.t + 3600
        await house.run(NORMAL, 3600)
        _back_or_said(house)
        await house.run(NORMAL, 3600 + BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_done_late_by_the_inverter(self, inv):
        inv.apply_delay_s = 600.0
        house = House(inv)
        await house.run(HOLD, 4 * 3600)
        await house.run(NORMAL, 600 + BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_a_restart_in_the_hold_then_the_select_down(self, inv):
        """27.12: a restart at 14:11 in the weekend hold, the select
        unavailable from 16:54, the hold over at 06:00."""
        house = House(inv)
        await _held(house)
        house.start()
        await house.run(HOLD, 2.5 * 3600)
        inv.down_until = inv.t + 3 * 3600
        await house.run(HOLD, 13 * 3600)
        await house.run(NORMAL, BACK_WITHIN_S)
        assert inv.on_battery(), house.says()

    async def test_a_restart_while_the_put_back_is_refused(self, inv):
        house = House(inv)
        await _held(house)
        inv.refuse_until = inv.t + 1800
        await house.run(NORMAL, 600)
        house.start()
        await house.run(NORMAL, 1800 + BACK_WITHIN_S)
        assert inv.on_battery(), house.says()
