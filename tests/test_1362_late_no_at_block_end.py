"""(#1362, review 3) A late "no" at the block end, then the write lands.

The start of a grid charge through a cloud select got no answer in 10 s,
so the write went on (``AnswerLate``). The block ended while it was out;
the stop waited for it, as it should. Then the cloud said no. The stop read
the old option and dropped SEM's record — the late write was neither one
SEM had made (``_sel_writes``) nor one it owed (``_sel_owed``), so the old
option was not sent once more and no put-back was watched. When the cloud
did the write after all, the charge source stayed on mains with nobody
owning it.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    GenericChargeAdapter,
)
from custom_components.solar_energy_management.tests.test_1362_mode_flip_on_refused_charge import (  # noqa: F401
    MAINS, MODE, SBU, SOLAR_ONLY, SOURCE, UTILITY, _Hass, _home, _normal, _charge,
    _cycles, _slow_cycles, _SlowCloud, clock, hold_select, slow_clock,
)

from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.utils.answered_call import write_out

WATCH_S = 30 * 60.0


async def test_a_late_no_at_the_block_end_then_the_write_lands(slow_clock):
    hass = _SlowCloud()
    a, b = _home(hass)
    hass.slow[(SOURCE, MAINS)] = "refuse"
    await _slow_cycles(slow_clock, a, b, _charge, 1)
    assert write_out(hass, SOURCE), "the start write is still out"
    await _slow_cycles(slow_clock, a, b, _normal, 1)      # the block ends
    await hass.open()                                     # the late "no"
    await _slow_cycles(slow_clock, a, b, _normal, 2)
    hass.put(SOURCE, MAINS)                               # it landed after all
    await _slow_cycles(slow_clock, a, b, _normal, 3)
    await _slow_cycles(slow_clock, a, b, _normal, 3, every=hold_select.AWAY_FOR_S + 1)
    assert hass.read(SOURCE) == SOLAR_ONLY, "the charge source is put back"
    assert hass.read(MODE) == SBU


async def test_a_late_no_with_nothing_landing_writes_the_old_option_once(slow_clock):
    """The old option goes out once, not on every cycle."""
    hass = _SlowCloud()
    a, b = _home(hass)
    hass.slow[(SOURCE, MAINS)] = "refuse"
    await _slow_cycles(slow_clock, a, b, _charge, 1)
    await _slow_cycles(slow_clock, a, b, _normal, 1)
    await hass.open()
    await _slow_cycles(slow_clock, a, b, _normal, 6)
    sent_back = [v for v in hass.sent(SOURCE) if v == SOLAR_ONLY]
    assert len(sent_back) <= 1, hass.sent(SOURCE)
    assert hass.read(SOURCE) == SOLAR_ONLY


async def test_a_refusal_in_the_block_that_lands_after_the_block_end(clock):
    """The cloud says no in the block; the write lands after the block end."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99                    # every start refused
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)               # the block ends
    assert a._charge_adapter.owes_stop is True, "SEM still owns the write"
    hass.put(SOURCE, MAINS)                              # it landed after all
    await _cycles(clock, a, b, _normal, 3)
    assert hass.read(SOURCE) == SOLAR_ONLY


async def test_the_watch_lets_go_after_its_time(clock):
    """Nothing landed: after the watch SEM drops the record and writes no
    more, and a charge option set later is the user's."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    await _cycles(clock, a, b, _normal, 3, every=WATCH_S / 2)
    ca = a._charge_adapter
    assert ca.owes_stop is False
    assert await ca.charge_record.prior_of(SOURCE) is None
    sent = len(hass.sent(SOURCE))
    hass.put(SOURCE, MAINS)                              # the user's, now
    await _cycles(clock, a, b, _normal, 3)
    assert hass.read(SOURCE) == MAINS
    assert len(hass.sent(SOURCE)) == sent, "nothing written over the user's choice"


async def test_a_choice_made_by_hand_during_the_watch_is_kept(clock):
    """The user picks a third option during the watch: never written over."""
    hass = _Hass()
    hass._states[SOURCE] = SimpleNamespace(
        state=SOLAR_ONLY, attributes={"options": [SOLAR_ONLY, MAINS, "Solar first"]})
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    assert a._charge_adapter.owes_stop is True
    hass.put(SOURCE, "Solar first")
    await _cycles(clock, a, b, _normal, 3)
    assert hass.read(SOURCE) == "Solar first"
    assert a._charge_adapter.owes_stop is False, "a hand choice ends the watch"


def test_the_watch_is_thirty_minutes():
    assert GenericChargeAdapter.LATE_LAND_WATCH_S == WATCH_S


async def test_it_still_lands_near_the_end_of_the_watch(clock):
    """Many cycles say "normal" in between; the watch goes on through them."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 27, every=60.0)
    sent = len(hass.sent(SOURCE))
    assert a._charge_adapter.owes_stop is True
    hass.put(SOURCE, MAINS)
    await _cycles(clock, a, b, _normal, 2)
    assert hass.read(SOURCE) == SOLAR_ONLY
    assert len(hass.sent(SOURCE)) - sent <= 2, "one put-back, not one a cycle"


@pytest.mark.parametrize("command", ["sale", "off"])
async def test_the_watch_holds_back_no_sale_and_no_off(clock, command):
    """The select reads its old option: the stop is done. "Failed" here kept
    a sale and Off back for the 30 minutes of the watch."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    assert a._charge_adapter.owes_stop is True, "the watch runs"
    assert await a._stop_own_charge() is True
    assert not str(a._last_error or "").startswith(a.STOP_OWN_CHARGE_FAILED)
    sold = []

    async def _sale(power_w):
        sold.append(power_w)
    a._send_sale = _sale
    if command == "sale":
        await a.command_force_discharge(2000.0, 20.0)
        assert sold == [2000.0]
    else:
        await a.command_off()
        assert a.last_intent is BatteryIntent.OFF
    # and the late write is still put back, whatever was asked meanwhile
    hass.put(SOURCE, MAINS)
    for _ in range(3):
        if command == "sale":
            await a.command_force_discharge(2000.0, 20.0)
        else:
            await a.command_off()
        clock += 30.0
    assert hass.read(SOURCE) == SOLAR_ONLY


async def test_off_stays_silent_when_nothing_lands(clock):
    """Off is hands off: the watch alone sends nothing."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    await a.command_off()
    before = (len(hass.sent(SOURCE)), len(hass.sent(MODE)))
    for _ in range(40):
        clock += 60.0
        await a.command_off()
    assert (len(hass.sent(SOURCE)), len(hass.sent(MODE))) == before
    assert a._charge_adapter.owes_stop is False, "the watch ended"


async def _a_watches(clock):
    """The first pack's start was refused, the block is over, it watches."""
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 1
    await actuate_battery(_charge("b1"), a)
    clock += 30.0
    await _cycles(clock, a, b, _normal, 3)
    assert a._charge_adapter.owes_stop is True
    return hass, a, b


@pytest.mark.parametrize("a_then", [BatteryIntent.NORMAL, BatteryIntent.OFF])
@pytest.mark.parametrize("a_lands", [False, True])
async def test_the_other_pack_charges_while_one_only_watches(clock, a_then, a_lands):
    """Two packs, one select. The second took the first one's name on the
    record for a charge to join, wrote nothing, and never charged."""
    hass, a, b = await _a_watches(clock)
    rest = BatteryDecision(battery_id="b1", intent=a_then)
    for i in range(20):
        if a_lands and i == 5:
            hass.put(SOURCE, MAINS)          # the first pack's write, at last
        await actuate_battery(rest, a)
        await actuate_battery(_charge("b2"), b)
        clock += 30.0
        assert hass.read(SOURCE) == MAINS, f"cycle {i}: the second pack charges"
    assert a._charge_adapter.owes_stop is False, "the second pack owns it now"
    for _ in range(4):                       # its block ends too
        await actuate_battery(rest, a)
        await actuate_battery(_normal("b2"), b)
        clock += 30.0
    assert hass.read(SOURCE) == SOLAR_ONLY
    assert hass.sent(SOURCE).count(MAINS) == 2, "one start each, no storm"


async def test_a_put_back_that_raises_after_off_is_asked_again(clock, monkeypatch):
    hass = _Hass()
    a, b = _home(hass)
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    await a.command_off()
    assert a.last_intent is BatteryIntent.OFF
    assert a._charge_adapter.owes_stop is True
    real = a._charge_adapter.stop_forced_charge

    async def _raises():
        raise RuntimeError("the cloud is gone")
    monkeypatch.setattr(a._charge_adapter, "stop_forced_charge", _raises)
    hass.put(SOURCE, MAINS)
    await a.command_off()                    # raised out of here before
    monkeypatch.setattr(a._charge_adapter, "stop_forced_charge", real)
    await a.command_off()
    assert hass.read(SOURCE) == SOLAR_ONLY


async def test_a_reload_during_the_watch_blocks_no_other_pack(clock):
    """After a reload the first pack's name is still on the record; what it
    did is not known. The second pack writes its own start."""
    hass, a, b = await _a_watches(clock)
    record = a._charge_adapter.charge_record
    record.wrote.clear()                     # what a new lifetime knows
    record.start_waits.clear()
    a, b = (GenericBatteryAdapter(hass, dict(x._config)) for x in (a, b))
    for i in range(20):
        await actuate_battery(_normal("b1"), a)
        await actuate_battery(_charge("b2"), b)
        clock += 30.0
        assert hass.read(SOURCE) == MAINS, f"cycle {i}"
    await _cycles(clock, a, b, _normal, 4)
    assert hass.read(SOURCE) == SOLAR_ONLY


class _HassWithNumbers(_Hass):
    async def _call(self, domain, service, data, blocking=False, **kw):
        if service == "set_value":
            self.calls.append(((data["entity_id"], data["value"]), blocking))
            self.put(data["entity_id"], str(data["value"]))
            return None
        return await super()._call(domain, service, data, blocking, **kw)


async def test_a_landing_during_a_real_sale_is_put_back(clock):
    """Through ``actuate_battery``, on a battery that can sell."""
    power = "number.sale_power"
    hass = _HassWithNumbers()
    hass._states[power] = SimpleNamespace(
        state="0", attributes={"min": 0, "max": 5000, "unit_of_measurement": "W"})
    a, b = _home(hass)
    a = GenericBatteryAdapter(
        hass, {**a._config, "battery_force_discharge_control_entity": power})
    hass.refuse[(SOURCE, MAINS)] = 99
    await _cycles(clock, a, b, _charge, 1)
    await _cycles(clock, a, b, _normal, 2)
    assert a._charge_adapter.owes_stop is True
    sale = BatteryDecision(battery_id="b1", intent=BatteryIntent.FORCE_DISCHARGE,
                           discharge_power_w=2000.0, floor_soc=20.0)
    for i in range(8):
        if i == 3:
            hass.put(SOURCE, MAINS)
        await actuate_battery(sale, a)
        clock += 30.0
        assert a.last_intent is BatteryIntent.FORCE_DISCHARGE, f"cycle {i}"
    sent = hass.sent(power)
    assert 0.0 not in sent[sent.index(2000.0):], f"the sale goes on: {sent}"
    assert hass.read(SOURCE) == SOLAR_ONLY
