"""#1362 (21.12.2026) — the mode select flipped every minute from 13:00.

@matekogon, two batteries behind one inverter, steered through the DESS
Monitor cloud. At 13:00 the plan's day charge began (13:00-15:00 is cheap on
the G12w tariff). A grid charge sets the mode select to "Utility" first and
then the charge source to "Solar and mains". The cloud was slow: both
writes of the charge source timed out (13:03:10 after 63 s, 13:04:37 after
73 s), and Home Assistant only logged "Error executing service".

Two faults, one after the other:

1. The charge source's write did not wait for its answer, so SEM never
   heard the cloud's "no". After two writes the select still showed "Solar
   only", and SEM read that as the inverter refusing the charge: the
   attempt was given up, and the refusal kept for 24 h, so the night plan
   would leave both packs' charge out too.
2. The plan block stayed open. Each cycle the charge set the mode to
   "Utility", the given-up start failed at once, and the failed start put
   the mode back to "SBU". From 13:07 to 13:30 the log shows a mode write
   every 65 s, "write sent" and "put back sent" in turn.

The fake ``hass`` keeps Home Assistant's rule: a refusal reaches the caller
only when the call waits for its answer.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator.actuate_battery import (
    actuate_battery,
)
from custom_components.solar_energy_management.coordinator.battery_adapters import (
    force_charge as fc,
    hold_select,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    GenericChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.hold_select import (
    SelectHold,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.utils import answered_call
from custom_components.solar_energy_management.utils.answered_call import write_out

MODE = "select.q00_set_output_source_priority"
SOURCE = "select.q00_set_charger_source_priority"
PERMIT = "switch.q00_grid_charge"
SBU, SOLAR, UTILITY = "SBU", "Solar", "Utility"
MAINS, SOLAR_ONLY = "Solar and mains", "Solar only"
#: the reporter's cycle on 21.12, from the log's write times
CYCLE_S = 65


class TransportError(Exception):
    """What the DESS Monitor integration raised on 21.12 at 13:03:10."""


class _Hass:
    """Home Assistant's service rule: a refusal reaches the caller only
    with ``blocking=True``; without it the call returns and the error is
    only logged (``lost``)."""

    def __init__(self, mode=SBU, source=SOLAR_ONLY):
        self._states = {
            MODE: SimpleNamespace(state=mode, attributes={
                "options": [SBU, SOLAR, UTILITY]}),
            SOURCE: SimpleNamespace(state=source, attributes={
                "options": [SOLAR_ONLY, MAINS]}),
            PERMIT: SimpleNamespace(state="off", attributes={}),
        }
        self.calls: list[tuple] = []
        self.lost: list[str] = []
        self.refuse: dict = {}            # (entity, value) -> refusals left
        self.ignore: set = set()          # (entity, value) taken, not done
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, entity, value):
        old = self._states[entity]
        self._states[entity] = SimpleNamespace(state=value,
                                               attributes=old.attributes)

    def read(self, entity=MODE):
        return self._states[entity].state

    async def _call(self, domain, service, data, blocking=False, **kw):
        value = data.get("option", {"turn_on": "on", "turn_off": "off"}.get(service))
        key = (data["entity_id"], value)
        self.calls.append((key, blocking))
        if self.refuse.get(key, 0) > 0:
            self.refuse[key] -= 1
            err = TransportError("HTTP request timed out")
            if not blocking:
                self.lost.append(f"Error executing service: {err}")
                return None
            raise err
        if key in self.ignore:
            return None
        self.put(data["entity_id"], value)

    def sent(self, entity=MODE):
        return [k[1] for k, _ in self.calls if k[0] == entity]


class _Store:
    def __init__(self):
        self.raw = None

    async def async_load(self):
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data):
        self.raw = json.dumps(data)


class _Clock:
    def __init__(self, monkeypatch):
        self.t = 1000.0
        monkeypatch.setattr(hold_select.time, "monotonic", lambda: self.t)

    def __iadd__(self, s):
        self.t += s
        return self


@pytest.fixture
def clock(monkeypatch):
    for name in ("MIN_HOLD_S", "SHOW_WITHIN_S", "AWAY_FOR_S"):
        monkeypatch.setattr(SelectHold, name, getattr(hold_select, name))
    return _Clock(monkeypatch)


def _home(hass, permit=False):
    """The reporter's two packs: one hold record, one charge record, as
    the coordinator hands every battery the entry's one record."""
    hold_rec = ForcedChargeRecord(_Store())
    charge_rec = ForcedChargeRecord(_Store())

    def one(bid):
        cfg = {"battery_hold_select_entity": MODE,
               "battery_hold_select_option": UTILITY,
               "battery_hold_record": hold_rec,
               "battery_charge_select_entity": SOURCE,
               "battery_charge_select_option": MAINS,
               "forced_charge_record": charge_rec,
               "battery_id": bid}
        if permit:
            cfg["battery_force_charge_switch"] = PERMIT
        return GenericBatteryAdapter(hass, cfg)
    return one("b1"), one("b2")


def _charge(bid):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.FORCE_CHARGE,
                           target_soc=100.0, charge_power_w=1276.0,
                           duration_min=120)


def _normal(bid):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.NORMAL)


async def _cycles(clock, a, b, decide, n, every=CYCLE_S):
    for _ in range(n):
        await actuate_battery(decide("b1"), a)
        await actuate_battery(decide("b2"), b)
        clock += every


# ── the report ──────────────────────────────────────────────────────────
class TestTheReportersAfternoon:
    async def test_a_slow_cloud_on_the_source_does_not_flip_the_mode(self, clock):
        hass = _Hass()
        a, b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 2            # 13:03:10 and 13:04:37
        await _cycles(clock, a, b, _charge, 30)     # 13:00 to 13:32
        modes = hass.sent(MODE)
        assert modes.count(SBU) == 0, f"the mode went back and forth: {modes}"
        assert modes == [UTILITY]
        assert hass.lost == [], "the refusal went only to Home Assistant's log"
        assert hass.read(SOURCE) == MAINS, "the charge starts once the cloud answers"
        assert a.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_a_cloud_no_is_not_the_inverter_refusing(self, clock):
        # the night plan must not leave the packs' charge out for 24 h
        hass = _Hass()
        a, b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 99
        await _cycles(clock, a, b, _charge, 20)
        assert a.charge_refused is False and b.charge_refused is False
        assert "SEM tries again" in (a.last_error or "")

    async def test_each_try_waits_longer(self, clock):
        hass = _Hass()
        a, b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 99
        sent_at = []
        for _ in range(2 * 3600 // 10):             # a 2 h block, 10 s cycles
            n = len(hass.sent(SOURCE))
            await actuate_battery(_charge("b1"), a)
            await actuate_battery(_charge("b2"), b)
            if len(hass.sent(SOURCE)) > n:
                sent_at.append(clock.t)
            clock += 10
        gaps = [y - x for x, y in zip(sent_at, sent_at[1:], strict=False)]
        assert gaps[:4] == [60, 120, 240, 480], gaps
        assert len(sent_at) < 15
        assert hass.sent(MODE) == [UTILITY]

    async def test_the_block_end_puts_both_back(self, clock):
        hass = _Hass()
        a, b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 99
        await _cycles(clock, a, b, _charge, 10)
        hass.refuse.clear()
        await _cycles(clock, a, b, _normal, 3)
        await _cycles(clock, a, b, _normal, 3, every=hold_select.AWAY_FOR_S + 1)
        assert hass.read(MODE) == SBU and hass.read(SOURCE) == SOLAR_ONLY


# ── a charge given up keeps its hands off the mode ───────────────────
class TestAGivenUpChargeWritesNothing:
    async def test_a_source_that_takes_and_never_shows_is_given_up_once(self, clock):
        # the inverter takes the write and keeps "Solar only": the charge is
        # given up after the re-send, the mode goes back ONCE, and nothing
        # more is written for the rest of the block
        hass = _Hass()
        a, b = _home(hass)
        hass.ignore.add((SOURCE, MAINS))
        await _cycles(clock, a, b, _charge, 40)
        assert hass.sent(MODE) == [UTILITY, SBU], hass.sent(MODE)
        assert hass.sent(SOURCE).count(MAINS) == 2
        assert hass.read(MODE) == SBU
        assert a.charge_refused is True, "the plan hears the inverter refused"
        assert a.last_intent is not BatteryIntent.FORCE_CHARGE

    async def test_an_unreadable_source_takes_no_mode(self, clock):
        hass = _Hass()
        hass.put(SOURCE, "unavailable")
        a, b = _home(hass)
        await _cycles(clock, a, b, _charge, 10)
        assert hass.sent(MODE) == []
        assert "unavailable" in (a.last_error or "")
        assert a.last_intent is not BatteryIntent.FORCE_CHARGE

    async def test_an_unreadable_permit_takes_no_mode(self, clock):
        hass = _Hass()
        hass.put(PERMIT, "unavailable")
        a, b = _home(hass, permit=True)
        await _cycles(clock, a, b, _charge, 10)
        assert hass.sent(MODE) == []
        assert PERMIT in (a.last_error or "")

    async def test_a_source_lost_mid_charge_keeps_the_mode(self, clock):
        # a cloud entity that reads "unavailable" for a cycle: the charge
        # runs on, and the mode is not put back and set again
        hass = _Hass()
        a, b = _home(hass)
        await _cycles(clock, a, b, _charge, 3)
        assert hass.read(MODE) == UTILITY and hass.read(SOURCE) == MAINS
        hass.put(SOURCE, "unavailable")
        await _cycles(clock, a, b, _charge, 2)
        hass.put(SOURCE, MAINS)
        await _cycles(clock, a, b, _charge, 2)
        assert hass.sent(MODE) == [UTILITY], hass.sent(MODE)
        assert a.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_a_mode_lost_for_a_read_keeps_the_charge(self, clock):
        # 13:13:57 on the reporter's log: the mode select read "unavailable".
        # A charge running then is not stopped and started again
        hass = _Hass()
        a, b = _home(hass)
        await _cycles(clock, a, b, _charge, 3)
        assert hass.read(MODE) == UTILITY and hass.read(SOURCE) == MAINS
        hass.put(MODE, "unavailable")
        await _cycles(clock, a, b, _charge, 2)
        hass.put(MODE, UTILITY)
        await _cycles(clock, a, b, _charge, 2)
        assert hass.sent(SOURCE) == [MAINS], hass.sent(SOURCE)
        assert hass.sent(MODE) == [UTILITY]
        assert a.last_intent is BatteryIntent.FORCE_CHARGE

    async def test_a_mode_changed_by_hand_still_ends_the_charge(self, clock):
        # the read gap above is not a hand change: that one still ends it
        # (one pack: the record of two packs is its own rule)
        hass = _Hass()
        a, _b = _home(hass)
        for _ in range(3):
            await actuate_battery(_charge("b1"), a)
            clock += CYCLE_S
        hass.put(MODE, SOLAR)
        for _ in range(2):
            await actuate_battery(_charge("b1"), a)
            clock += CYCLE_S
        assert hass.read(SOURCE) == SOLAR_ONLY and hass.read(MODE) == SOLAR
        assert a.last_intent is not BatteryIntent.FORCE_CHARGE

    async def test_a_hand_change_with_two_packs_is_not_written_over(self, clock):
        # the second pack joined the first pack's mode write; after the hand
        # change it wrote "Utility" again, as a hold of its own
        hass = _Hass()
        a, b = _home(hass)
        await _cycles(clock, a, b, _charge, 3)
        hass.put(MODE, SOLAR)
        await _cycles(clock, a, b, _charge, 3)
        assert hass.sent(MODE) == [UTILITY], hass.sent(MODE)
        assert hass.read(MODE) == SOLAR and hass.read(SOURCE) == SOLAR_ONLY
        assert b.last_intent is not BatteryIntent.FORCE_CHARGE

    async def test_the_next_block_tries_again(self, clock):
        hass = _Hass()
        a, b = _home(hass)
        hass.ignore.add((SOURCE, MAINS))
        await _cycles(clock, a, b, _charge, 10)
        await _cycles(clock, a, b, _normal, 3, every=hold_select.AWAY_FOR_S + 1)
        hass.ignore.clear()
        assert GenericChargeAdapter.REFUSAL_MEMORY_S > 0
        await _cycles(clock, a, b, _charge, 3)
        assert hass.read(MODE) == UTILITY and hass.read(SOURCE) == MAINS


# ── the cloud's real timing: no answer in 10 s, then a "no" ───────────
class _SlowCloud(_Hass):
    """A write to a ``slow`` key waits for ``open()``; then it lands
    ("take") or raises ("refuse"), as the DESS requests did after 63 and
    73 s. A cancel before that drops it, as a cancelled request does."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.data: dict = {}               # Home Assistant's own dict
        self.slow: dict = {}
        self.gate = asyncio.Event()
        self.tasks: list = []

    async def open(self):
        gate, self.gate = self.gate, asyncio.Event()
        gate.set()
        for _ in range(10):
            await asyncio.sleep(0)

    async def _call(self, domain, service, data, blocking=False, **kw):
        value = data.get("option", {"turn_on": "on", "turn_off": "off"}.get(service))
        key = (data["entity_id"], value)
        how = self.slow.get(key)
        if how is None:
            return await super()._call(domain, service, data, blocking=blocking)
        self.calls.append((key, blocking))

        async def _request():
            await self.gate.wait()
            if how == "refuse":
                raise TransportError("HTTP request timed out")
            self.put(data["entity_id"], value)

        if blocking:
            return await _request()

        async def _logged():                # Home Assistant's own task
            try:
                await _request()
            except TransportError as err:
                self.lost.append(f"Error executing service: {err}")
        self.tasks.append(asyncio.get_running_loop().create_task(_logged()))


@pytest.fixture
def slow_clock(monkeypatch):
    """The adapters' clocks only: patching ``time.monotonic`` itself would
    stop the event loop's clock, and no wait for an answer would end."""
    for name in ("MIN_HOLD_S", "SHOW_WITHIN_S", "AWAY_FOR_S"):
        monkeypatch.setattr(SelectHold, name, getattr(hold_select, name))
    monkeypatch.setattr(answered_call, "ANSWER_TIMEOUT_S", 0.02)
    clock = SimpleNamespace(t=1000.0)
    fake = SimpleNamespace(monotonic=lambda: clock.t, time=time.time)
    monkeypatch.setattr(hold_select, "time", fake)
    monkeypatch.setattr(fc, "time", fake)
    return clock


async def _slow_cycles(clock, a, b, decide, n, every=CYCLE_S):
    for _ in range(n):
        await actuate_battery(decide("b1"), a)
        await actuate_battery(decide("b2"), b)
        clock.t += every


class TestTheLateAnswers:
    async def test_the_reporters_1300(self, slow_clock):
        hass = _SlowCloud()
        a, b = _home(hass)
        hass.slow[(SOURCE, MAINS)] = "refuse"
        await _slow_cycles(slow_clock, a, b, _charge, 1)        # 13:00
        assert hass.read(MODE) == UTILITY
        assert write_out(hass, SOURCE), "the write goes on after the wait"
        await _slow_cycles(slow_clock, a, b, _charge, 3)
        assert hass.sent(SOURCE) == [MAINS], "nothing else while it is out"
        await hass.open()                                       # 13:03:10, "no"
        await _slow_cycles(slow_clock, a, b, _charge, 1)
        assert a.charge_refused is False and b.charge_refused is False
        assert "SEM tries again" in (a.last_error or "")
        await _slow_cycles(slow_clock, a, b, _charge, 2)
        assert len(hass.sent(SOURCE)) == 2, "one try for both packs"
        await hass.open()                                       # 13:04:37, "no"
        hass.slow[(SOURCE, MAINS)] = "take"                     # the cloud is back
        await _slow_cycles(slow_clock, a, b, _charge, 3)        # waits 120 s
        assert len(hass.sent(SOURCE)) == 3
        await hass.open()
        await _slow_cycles(slow_clock, a, b, _charge, 3)
        assert hass.read(SOURCE) == MAINS
        assert hass.sent(MODE) == [UTILITY], hass.sent(MODE)
        assert a.last_intent is BatteryIntent.FORCE_CHARGE
        assert b.last_intent is BatteryIntent.FORCE_CHARGE
        assert a.charge_refused is False

    async def test_a_block_end_while_the_write_is_out_waits_for_it(self, slow_clock):
        hass = _SlowCloud()
        a, b = _home(hass)
        hass.slow[(SOURCE, MAINS)] = "take"
        await _slow_cycles(slow_clock, a, b, _charge, 1)
        assert write_out(hass, SOURCE)
        await _slow_cycles(slow_clock, a, b, _normal, 2)        # 15:00
        assert hass.sent(SOURCE) == [MAINS], "no put-back crosses the write"
        await hass.open()                                       # it lands late
        assert hass.read(SOURCE) == MAINS
        await _slow_cycles(slow_clock, a, b, _normal, 3)
        await _slow_cycles(slow_clock, a, b, _normal, 3,
                           every=hold_select.AWAY_FOR_S + 1)
        assert hass.read(SOURCE) == SOLAR_ONLY, "the late write is put back"
        assert hass.read(MODE) == SBU


# ── review: the record, a sibling's NORMAL, the reading, the join ─────
class TestReview:
    async def test_a_refused_re_send_keeps_the_record(self, clock):
        # the first write is taken and not shown; the re-send is refused.
        # The next re-send writes no record of its own, so the first one's
        # must stay, or the block end leaves "Solar and mains" behind
        hass = _Hass()
        a, _b = _home(hass)
        hass.ignore.add((SOURCE, MAINS))
        await actuate_battery(_charge("b1"), a)
        clock += CYCLE_S
        hass.ignore.clear()
        hass.refuse[(SOURCE, MAINS)] = 1
        for _ in range(4):
            await actuate_battery(_charge("b1"), a)
            clock += CYCLE_S
        assert hass.sent(SOURCE) == [MAINS] * 3, "taken, refused, landed"
        assert hass.read(SOURCE) == MAINS
        assert await a._charge_adapter.charge_record.prior_of(SOURCE) == SOLAR_ONLY
        for every in (CYCLE_S, CYCLE_S, hold_select.AWAY_FOR_S + 1,
                      hold_select.AWAY_FOR_S + 1):
            await actuate_battery(_normal("b1"), a)
            clock += every
        assert hass.read(SOURCE) == SOLAR_ONLY and hass.read(MODE) == SBU

    async def test_a_sibling_in_normal_keeps_the_wait(self, clock):
        hass = _Hass()
        a, b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 999
        for _ in range(60):                         # 10 min of 10 s cycles
            await actuate_battery(_charge("b1"), a)
            await actuate_battery(_normal("b2"), b)
            clock += 10
        assert len(hass.sent(SOURCE)) <= 4, hass.sent(SOURCE)

    async def test_a_refused_write_that_lands_later_is_put_back(self, clock):
        # "HTTP request timed out" is no proof the cloud did nothing
        hass = _Hass()
        a, _b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 1
        await actuate_battery(_charge("b1"), a)
        assert a._charge_adapter.is_active is False
        hass.put(SOURCE, MAINS)                     # it landed after all
        clock += CYCLE_S
        for every in (CYCLE_S, hold_select.AWAY_FOR_S + 1,
                      hold_select.AWAY_FOR_S + 1):
            await actuate_battery(_normal("b1"), a)
            clock += every
        assert hass.read(SOURCE) == SOLAR_ONLY

    async def test_a_joined_pack_waits_out_a_cloud_lag(self, clock):
        # the mode reads its old value for a cycle: neither pack writes the
        # hold option again
        hass = _Hass()
        a, b = _home(hass)
        await _cycles(clock, a, b, _charge, 3)
        hass.put(MODE, SBU)
        await _cycles(clock, a, b, _charge, 2)
        hass.put(MODE, UTILITY)
        await _cycles(clock, a, b, _charge, 2)
        assert hass.sent(MODE) == [UTILITY], hass.sent(MODE)
        rec = a._hold.record
        assert await rec.running(MODE, "b1") and await rec.running(MODE, "b2")


class TestReviewLate:
    async def test_after_a_late_no_nothing_reads_as_charging(self, slow_clock):
        hass = _SlowCloud()
        a, b = _home(hass)
        hass.slow[(SOURCE, MAINS)] = "refuse"
        await _slow_cycles(slow_clock, a, b, _charge, 1)
        await hass.open()
        await _slow_cycles(slow_clock, a, b, _charge, 1)
        assert a._charge_adapter.is_active is False
        assert a.last_intent is not BatteryIntent.FORCE_CHARGE
        assert a._charge_adapter.owes_stop is True
        await hass.open()

    async def test_a_late_no_read_first_by_the_other_pack_is_no_join(self, slow_clock):
        hass = _SlowCloud()
        a, b = _home(hass)
        hass.slow[(SOURCE, MAINS)] = "refuse"
        await _slow_cycles(slow_clock, a, b, _charge, 1)
        await hass.open()                           # answered before b2's turn
        slow_clock.t += CYCLE_S
        await actuate_battery(_charge("b2"), b)
        await actuate_battery(_charge("b1"), a)
        await _slow_cycles(slow_clock, a, b, _charge, 4)
        assert b.charge_refused is False and a.charge_refused is False
        assert not b._charge_adapter.start_given_up
        await hass.open()


class TestReview2:
    async def test_a_refused_put_back_of_a_landed_start_goes_out_again(self, clock):
        hass = _Hass()
        a, _b = _home(hass)
        hass.refuse[(SOURCE, MAINS)] = 1
        await actuate_battery(_charge("b1"), a)
        hass.put(SOURCE, MAINS)                     # it landed after all
        hass.refuse[(SOURCE, SOLAR_ONLY)] = 1       # the first put-back: "no"
        for every in (CYCLE_S,) * 6 + (hold_select.AWAY_FOR_S + 1,) * 3:
            await actuate_battery(_normal("b1"), a)
            clock += every
        assert hass.sent(SOURCE).count(SOLAR_ONLY) >= 2, hass.sent(SOURCE)
        assert hass.read(SOURCE) == SOLAR_ONLY

    async def test_the_permit_stays_on_under_a_start_that_landed(self, clock):
        hass = _Hass()
        a, _b = _home(hass, permit=True)
        hass.refuse[(SOURCE, MAINS)] = 1
        await actuate_battery(_charge("b1"), a)
        hass.put(SOURCE, MAINS)                     # it landed after all
        for _ in range(4):
            clock += CYCLE_S
            await actuate_battery(_charge("b1"), a)
        assert a.last_intent is BatteryIntent.FORCE_CHARGE
        assert hass.read(PERMIT) == "on", hass.sent(PERMIT)
        for every in (CYCLE_S,) * 3 + (hold_select.AWAY_FOR_S + 1,) * 3:
            await actuate_battery(_normal("b1"), a)
            clock += every
        assert hass.read(PERMIT) == "off" and hass.read(SOURCE) == SOLAR_ONLY

    async def test_the_users_option_with_an_unreadable_permit_takes_no_mode(self, clock):
        hass = _Hass(source=MAINS)
        hass.put(PERMIT, "unavailable")
        a, b = _home(hass, permit=True)
        await _cycles(clock, a, b, _charge, 5)
        assert hass.sent(MODE) == []
