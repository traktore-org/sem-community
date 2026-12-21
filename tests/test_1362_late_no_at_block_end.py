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

from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    GenericChargeAdapter,
)
from custom_components.solar_energy_management.tests.test_1362_mode_flip_on_refused_charge import (  # noqa: F401
    MAINS, MODE, SBU, SOLAR_ONLY, SOURCE, UTILITY, _Hass, _home, _normal, _charge,
    _cycles, _slow_cycles, _SlowCloud, clock, hold_select, slow_clock,
)

WATCH_S = 30 * 60.0
from custom_components.solar_energy_management.utils.answered_call import write_out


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
    from types import SimpleNamespace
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
