"""#1362 (14.12.2026) — the 06:00 put-back the cloud refused.

@matekogon, two batteries behind one inverter, steered through DESS Monitor
(a cloud). At 03:46 SEM held the packs for the cheap hours: the mode select
went to "Utility" (the house runs from the grid). At 06:00 the dear hours
began and SEM sent "SBU" back. The DESS cloud refused it (``RateLimitError``)
and the house stayed on the grid until about 10:30.

SEM never saw the refusal: the write went out without ``blocking=True``, so
Home Assistant ran it as a task of its own and only logged "Error executing
service". SEM dropped its record as if the select went back, and nothing
ever sent "SBU" again.

The fake ``hass`` here keeps Home Assistant's own rule: a refusal reaches
the caller only when the call waits for its answer. A call that does not
wait returns normally and the error goes to a log nobody reads. (The fakes
in the older tests raise on every call, so their ``except`` paths passed
while production never reached them.)
"""
from __future__ import annotations

import importlib
import ast
import json
import pathlib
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
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.hold_select import (
    MAX_WRITES_PER_DAY,
    PUT_BACK_MAX_WAIT_S,
    SelectHold,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.tests import ha_plugin

MODE = "select.q00_set_output_source_priority"
SOURCE = "select.q00_set_charger_source_priority"
SBU, SOLAR, UTILITY = "SBU", "Solar", "Utility"
MAINS, SOLAR_ONLY = "Solar and mains", "Solar only"


class RateLimitError(Exception):
    """What the DESS Monitor integration raised on 14.12 at 06:00:31."""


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
        }
        self.calls: list[tuple] = []      # every call that went out
        self.lost: list[str] = []         # errors only HA's log saw
        self.refuse: dict = {}            # (entity, option) -> refusals left
        self.ignore: set = set()          # (entity, option) taken, not done
        self.shows_refused: set = set()   # (entity, option) shown, then refused
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, entity, value):
        old = self._states[entity]
        self._states[entity] = SimpleNamespace(state=value,
                                               attributes=old.attributes)

    def read(self, entity=MODE):
        return self._states[entity].state

    async def _call(self, domain, service, data, blocking=False, **kw):
        key = (data["entity_id"], data.get("option"))
        self.calls.append((key, blocking))
        if self.refuse.get(key, 0) > 0:
            self.refuse[key] -= 1
            if key in self.shows_refused:   # an optimistic cloud entity
                self.put(data["entity_id"], data["option"])
            err = RateLimitError("ERR_SYSTEM_EXCEPTION (err=3, action=ctrlDevice)")
            if not blocking:
                self.lost.append(f"Error executing service: {err}")
                return None
            raise err
        if key in self.ignore:
            return None
        if service == "select_option":
            self.put(data["entity_id"], data["option"])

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


def _adapter(hass, rec, bid="b1", guard=False):
    cfg = {"battery_hold_select_entity": MODE,
           "battery_hold_select_option": UTILITY,
           "battery_hold_record": rec,
           "battery_id": bid}
    if guard:
        cfg.update({"battery_charge_select_entity": SOURCE,
                    "battery_charge_select_option": MAINS,
                    "forced_charge_record": ForcedChargeRecord(_Store())})
    return GenericBatteryAdapter(hass, cfg)


def _hold(bid="b1"):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.LIMIT_DISCHARGE,
                           discharge_limit_w=0.0)


def _normal(bid="b1"):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.NORMAL)


async def _both(a, b, decide):
    await actuate_battery(decide("b1"), a)
    await actuate_battery(decide("b2"), b)


async def _settle(clock, *packs):
    """(#1362) The record keeps a put-back ``AWAY_FOR_S`` after the last
    one the service took; then the source follows the mode."""
    for _ in range(3):
        clock += hold_select.AWAY_FOR_S + 1
        for adapter, bid in packs:
            await actuate_battery(_normal(bid), adapter)


def _running(store) -> dict:
    return json.loads(store.raw)["running"] if store.raw else {}


# ── the report ──────────────────────────────────────────────────────────
class TestTheReportersMorning:
    async def test_the_refused_0600_put_back_goes_out_again(self, clock):
        hass, store = _Hass(), _Store()
        rec = ForcedChargeRecord(store)
        a, b = _adapter(hass, rec, "b1"), _adapter(hass, rec, "b2")
        await _both(a, b, _hold)                        # 03:46
        assert hass.read() == UTILITY
        clock += 2 * 3600                               # 06:00
        hass.refuse[(MODE, SBU)] = 1                    # the cloud says no once
        await _both(a, b, _normal)
        assert hass.read() == UTILITY
        assert hass.lost == [], "the refusal went only to Home Assistant's log"
        assert "put back failed" in (b.last_error or "")
        assert _running(store), "SEM dropped its record of a hold still standing"
        for _ in range(3):                              # the next minutes
            clock += 55
            await _both(a, b, _normal)
        assert hass.read() == SBU
        assert hass.sent().count(SBU) == 2              # one refused, one landed
        clock += 120
        await _both(a, b, _normal)
        await _settle(clock, (a, "b1"), (b, "b2"))   # the 15 min read-back
        assert _running(store) == {}
        assert a.last_error is None and b.last_error is None
        assert a.hold_active is False and b.hold_active is False

    async def test_every_put_back_call_waits_for_its_answer(self, clock):
        hass, rec = _Hass(), ForcedChargeRecord(_Store())
        a = _adapter(hass, rec)
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        await actuate_battery(_normal(), a)
        assert [blk for k, blk in hass.calls if k == (MODE, SBU)] == [True]


# ── the waits ──────────────────────────────────────────────────────────
class TestTheWaits:
    async def test_a_put_back_refused_again_and_again_waits_longer_each_time(self, clock):
        hass, rec = _Hass(), ForcedChargeRecord(_Store())
        a = _adapter(hass, rec)
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 99
        start, sent_at = clock.t, []
        for _ in range(int(3 * 3600 / 10)):             # 3 h of 10 s cycles
            n = len(hass.sent())
            await actuate_battery(_normal(), a)
            if len(hass.sent()) > n:
                sent_at.append(clock.t - start)
            clock += 10
        gaps = [y - x for x, y in zip(sent_at, sent_at[1:], strict=False)]
        assert gaps[:4] == [60, 120, 240, 480]
        assert max(gaps) == PUT_BACK_MAX_WAIT_S         # never given up …
        assert len(sent_at) < 20                        # … never every cycle
        assert hass.read() == UTILITY and "put back failed" in a.last_error
        hass.refuse.clear()
        clock += PUT_BACK_MAX_WAIT_S
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU

    async def test_a_put_back_taken_but_not_done_is_sent_again(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.ignore.add((MODE, SBU))                    # "ok", and nothing moves
        await actuate_battery(_normal(), a)
        assert hass.sent().count(SBU) == 1
        clock += 30
        await actuate_battery(_normal(), a)
        assert hass.sent().count(SBU) == 1              # its read is not due yet
        clock += 40
        await actuate_battery(_normal(), a)
        assert hass.sent().count(SBU) == 2
        assert "still shows" in a.last_error
        assert _running(store)
        hass.ignore.clear()
        clock += 130
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU
        clock += 70
        await actuate_battery(_normal(), a)
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert _running(store) == {} and a.last_error is None

    async def test_a_put_back_that_lands_sends_nothing_more(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        for _ in range(10):
            await actuate_battery(_normal(), a)
            clock += 30
        assert hass.sent() == [UTILITY, SBU]
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert _running(store) == {} and a.last_intent is BatteryIntent.NORMAL

    async def test_the_day_count_never_holds_a_put_back(self, clock):
        hass, store = _Hass(), _Store()
        rec = ForcedChargeRecord(store)
        a = _adapter(hass, rec)
        await actuate_battery(_hold(), a)
        for _ in range(MAX_WRITES_PER_DAY):
            await rec.count_write(MODE, SelectHold._day())
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        await actuate_battery(_normal(), a)
        clock += 61
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU


# ── what the put-back leaves alone ─────────────────────────────────────
class TestLeftAlone:
    async def test_a_choice_by_hand_while_it_waits_is_never_written_over(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        await actuate_battery(_normal(), a)
        hass.put(MODE, SOLAR)                           # the user picks a mode
        for _ in range(5):
            clock += 120
            await actuate_battery(_normal(), a)
        assert hass.read() == SOLAR and hass.sent().count(SBU) == 1
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert _running(store) == {}

    async def test_a_hold_again_while_it_waits_joins_and_writes_nothing(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        await actuate_battery(_normal(), a)
        clock += 30
        await actuate_battery(_hold(), a)               # dear hour over: hold
        assert hass.sent() == [UTILITY, SBU] and a.hold_active is True
        clock += 3600
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU and hass.sent() == [UTILITY, SBU, SBU]

    async def test_a_restart_while_it_waits_puts_it_back(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        await actuate_battery(_normal(), a)
        b = _adapter(hass, ForcedChargeRecord(store))   # HA restarted
        await b.async_adopt_running_charge()
        assert b.hold_active is True
        await actuate_battery(_normal(), b)
        assert hass.read() == SBU


# ── the charge source the hold set ─────────────────────────────────────
class TestTheChargeSource:
    async def test_a_refused_source_put_back_goes_out_again(self, clock):
        hass, store = _Hass(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        await actuate_battery(_hold(), a)
        assert hass.read(SOURCE) == SOLAR_ONLY          # no grid charge in a hold
        clock += 2 * 3600
        hass.refuse[(SOURCE, MAINS)] = 1
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU and hass.read(SOURCE) == SOLAR_ONLY
        assert hass.lost == []
        for _ in range(3):
            clock += 61
            await actuate_battery(_normal(), a)
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert hass.read(SOURCE) == MAINS
        clock += 61
        await actuate_battery(_normal(), a)
        assert _running(store) == {}


# ── the grid charge's own put-backs (the same shape) ───────────────────
class TestTheChargeStops:
    async def test_a_refused_charge_select_stop_is_said_and_tried_again(self, clock):
        hass = _Hass(source=SOLAR_ONLY)
        rec = ForcedChargeRecord(_Store())
        ca = fc.GenericChargeAdapter(hass, {
            "battery_charge_select_entity": SOURCE,
            "battery_charge_select_option": MAINS,
            "forced_charge_record": rec, "battery_id": "b1"})
        st = await ca.start_forced_charge(fc.ChargeCommand(
            target_soc=50.0, max_power_w=2000.0, duration_minutes=60))
        assert hass.read(SOURCE) == MAINS, st.message
        hass.refuse[(SOURCE, SOLAR_ONLY)] = 1
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.FAILED
        assert hass.lost == []
        clock += 10                                     # the next cycle
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.FAILED
        assert hass.sent(SOURCE).count(SOLAR_ONLY) == 1   # it waits a minute
        clock += 60
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.IDLE
        assert hass.read(SOURCE) == SOLAR_ONLY

    @pytest.mark.parametrize("cfg,key", [
        ({"battery_force_charge_switch": "switch.force"}, ("switch.force", None)),
    ])
    async def test_a_refused_switch_stop_is_said(self, cfg, key):
        hass = _Hass()
        hass._states["switch.force"] = SimpleNamespace(state="on", attributes={})
        hass.refuse[key] = 1
        st = await fc.GenericChargeAdapter(hass, cfg).stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.FAILED and hass.lost == []


# ── review of the first build ──────────────────────────────────────────
class TestTwoPacksAndTheSource:
    async def test_the_source_waits_until_the_mode_reads_back(self, clock):
        """Review HIGH: b1 set the charge source for the hold, b2 the mode.
        b1 left first and put the source back to mains while b2's "SBU" was
        refused: the hold mode with a mains source charges from the grid."""
        hass, store = _Hass(source=MAINS), _Store()
        rec = ForcedChargeRecord(store)
        a = _adapter(hass, rec, "b1", guard=True)
        b = _adapter(hass, rec, "b2", guard=True)
        for _ in range(3):
            await _both(a, b, _hold)
            clock += 60
        assert hass.read() == UTILITY and hass.read(SOURCE) == SOLAR_ONLY
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        for _ in range(3):
            await _both(a, b, _normal)
            assert not (hass.read() == UTILITY and hass.read(SOURCE) == MAINS), \
                "the hold mode with a mains source: a grid charge at a dear hour"
            clock += 30
        for _ in range(6):
            clock += 61
            await _both(a, b, _normal)
        await _settle(clock, (a, "b1"), (b, "b2"))   # the 15 min read-back
        assert hass.read() == SBU and hass.read(SOURCE) == MAINS
        assert _running(store) == {}


class TestARefusalTheSelectStillShows:
    async def test_a_refused_put_back_shown_at_once_goes_out_again(self, clock):
        """Review HIGH: a cloud entity may show the option of a call it
        refused; its next poll shows the hold option again."""
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        hass.shows_refused.add((MODE, SBU))
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU                       # shown, not done
        clock += 61
        await actuate_battery(_normal(), a)
        assert hass.sent().count(SBU) == 2, "a read of the refused option ended it"
        assert _running(store)
        clock += 61
        await actuate_battery(_normal(), a)
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert _running(store) == {}


class TestOffWaitsForTheRead:
    async def test_off_keeps_sending_until_the_select_shows_it(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.ignore.add((MODE, SBU))
        off = BatteryDecision(battery_id="b1", intent=BatteryIntent.OFF)
        for _ in range(4):
            await actuate_battery(off, a)
            clock += 70
        assert hass.sent().count(SBU) >= 2
        assert a.last_intent is not BatteryIntent.OFF
        hass.ignore.clear()
        clock += 300
        await actuate_battery(off, a)
        assert hass.read() == SBU


class TestACloudNoIsNotARefusal:
    async def test_two_cloud_errors_never_stop_holds_for_a_day(self, clock):
        """Review MEDIUM: two rate-limit errors a minute apart counted as
        the inverter refusing the hold: no hold for 24 h."""
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        hass.refuse[(MODE, UTILITY)] = 2
        sent_at, start = [], clock.t
        for _ in range(40):
            n = len(hass.sent())
            await actuate_battery(_hold(), a)
            if len(hass.sent()) > n:
                sent_at.append(clock.t - start)
            clock += 10
        assert a.hold_refused is False
        assert hass.read() == UTILITY and a.hold_active is True
        assert sent_at[:3] == [0, 60, 180]              # it waits, doubling

    async def test_a_cloud_that_keeps_saying_no_stops_at_the_day_count(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        hass.refuse[(MODE, UTILITY)] = 999
        for _ in range(int(12 * 3600 / 60)):
            await actuate_battery(_hold(), a)
            clock += 60
        assert len(hass.sent()) <= MAX_WRITES_PER_DAY + 1
        assert a.hold_refused is False

    async def test_a_timeout_says_what_it_was(self, clock, monkeypatch):
        from custom_components.solar_energy_management.utils import answered_call

        async def _slow(domain, service, data, blocking=False, **kw):
            raise TimeoutError()
        hass = _Hass()
        a = _adapter(hass, ForcedChargeRecord(_Store()))
        monkeypatch.setattr(hass.services, "async_call", _slow)
        await actuate_battery(_hold(), a)
        assert "TimeoutError" in a.last_error
        assert answered_call.ANSWER_TIMEOUT_S == 10.0


# ── review of the second build ─────────────────────────────────────────
def _never_grid_in_hold(hass):
    assert not (hass.read() == UTILITY and hass.read(SOURCE) == MAINS), \
        "the hold mode with a mains source: a grid charge at a dear hour"


class TestNoSingleReadEndsIt:
    async def test_a_put_back_shown_at_once_then_undone_by_the_poll(self, clock):
        """Review BLOCKER: the read right after the write showed "SBU" (a
        cloud shows a write at once); the next poll showed "Utility". That
        was taken as a choice made since, and the source went to mains."""
        hass, store = _Hass(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        await actuate_battery(_hold(), a)
        assert hass.read() == UTILITY and hass.read(SOURCE) == SOLAR_ONLY
        clock += 2 * 3600
        await actuate_battery(_normal(), a)
        assert hass.read() == SBU
        hass.put(MODE, UTILITY)                         # the poll: not taken
        for _ in range(3):
            clock += 30
            await actuate_battery(_normal(), a)
            _never_grid_in_hold(hass)
        assert hass.sent().count(SBU) == 2
        clock += 200
        await actuate_battery(_normal(), a)
        clock += 61
        await actuate_battery(_normal(), a)
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert hass.read() == SBU and hass.read(SOURCE) == MAINS
        assert _running(store) == {}

    async def test_a_select_kept_on_the_hold_option_is_left_after_four(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.ignore.add((MODE, SBU))                    # taken, never done
        for _ in range(int(3 * 3600 / 30)):
            await actuate_battery(_normal(), a)
            clock += 30
        # (28.12.2026) four in the first quarter of an hour, as before; then
        # it is left with a standing story and one more write an hour, so a
        # cloud that works again later gives the battery back
        sent = hass.sent().count(SBU)
        assert hold_select.PUT_BACK_TAKEN_TRIES < sent <= hold_select.PUT_BACK_TAKEN_TRIES + 3
        assert _running(store) == {}
        assert a.put_back_left == (MODE, SBU, UTILITY)
        assert "set it by hand" in a.last_error

    async def test_two_packs_a_refusal_shown_then_undone(self, clock):
        """Review HIGH: b2's refused "SBU" showed, b1 read it and put the
        source back to mains; the poll showed "Utility" again."""
        hass, store = _Hass(source=MAINS), _Store()
        rec = ForcedChargeRecord(store)
        a = _adapter(hass, rec, "b1", guard=True)
        b = _adapter(hass, rec, "b2", guard=True)
        await _both(a, b, _hold)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 1
        hass.shows_refused.add((MODE, SBU))
        await _both(a, b, _normal)
        clock += 30
        await actuate_battery(_normal("b1"), a)         # b1 reads "SBU"
        hass.put(MODE, UTILITY)                         # the poll
        _never_grid_in_hold(hass)
        for _ in range(4):
            clock += 30
            await _both(a, b, _normal)
            _never_grid_in_hold(hass)
        for _ in range(6):
            clock += 61
            await _both(a, b, _normal)
        await _settle(clock, (a, "b1"), (b, "b2"))   # the 15 min read-back
        assert hass.read() == SBU and hass.read(SOURCE) == MAINS

    async def test_put_backs_that_time_out_but_land_end_after_the_wait(self, clock):
        """Review MEDIUM: a cloud slower than the answer time: each call
        fails, each lands. It ends once the old option has read 15 min."""
        hass, store = _Hass(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.refuse[(MODE, SBU)] = 999
        hass.shows_refused.add((MODE, SBU))             # it lands anyway
        for _ in range(int(20 * 60 / 30)):
            await actuate_battery(_normal(), a)
            clock += 30
        assert hass.read() == SBU and hass.read(SOURCE) == MAINS
        await _settle(clock, (a, "b1"))   # the 15 min read-back
        assert _running(store) == {}
        assert hass.sent().count(SBU) < 8

    async def test_the_source_write_does_not_hold_back_the_hold(self, clock):
        """Review MEDIUM: the charge source's write started the 30 min
        minimum hold, so the mode went out half an hour late."""
        hass = _Hass(source=MAINS)
        a = _adapter(hass, ForcedChargeRecord(_Store()), guard=True)
        await actuate_battery(_hold(), a)
        assert hass.read() == UTILITY and hass.read(SOURCE) == SOLAR_ONLY

    async def test_no_source_write_for_a_hold_that_cannot_go_out(self, clock):
        hass = _Hass(source=MAINS)
        rec = ForcedChargeRecord(_Store())
        for _ in range(MAX_WRITES_PER_DAY):
            await rec.count_write(MODE, SelectHold._day())
        a = _adapter(hass, rec, guard=True)
        await actuate_battery(_hold(), a)
        assert hass.calls == [] and hass.read(SOURCE) == MAINS


class TestReview3:
    async def test_a_poll_slower_than_a_minute_still_gets_the_put_back(self, clock):
        hass, store = _Hass(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        await actuate_battery(_normal(), a)             # shown at once
        for _ in range(7):
            clock += 10
            await actuate_battery(_normal(), a)
            _never_grid_in_hold(hass)
        hass.put(MODE, UTILITY)                         # the poll, at +70 s
        for _ in range(30):
            clock += 30
            await actuate_battery(_normal(), a)
            _never_grid_in_hold(hass)
        assert hass.read() == SBU and hass.sent().count(SBU) == 2

    async def test_a_put_back_left_after_its_tries_keeps_the_source_safe(self, clock):
        hass, store = _Hass(source=MAINS), _Store()
        a = _adapter(hass, ForcedChargeRecord(store), guard=True)
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        hass.ignore.add((MODE, SBU))                    # taken, never done
        for _ in range(int(2 * 3600 / 30)):
            await actuate_battery(_normal(), a)
            _never_grid_in_hold(hass)
            clock += 30
        assert hass.read() == UTILITY and hass.read(SOURCE) == SOLAR_ONLY

    async def test_off_right_after_normal_waits_for_the_read(self, clock):
        hass, store = _Hass(), _Store()
        a = _adapter(hass, ForcedChargeRecord(store))
        await actuate_battery(_hold(), a)
        clock += 2 * 3600
        await actuate_battery(_normal(), a)
        assert a.last_intent is BatteryIntent.NORMAL
        hass.put(MODE, UTILITY)                         # the poll: not taken
        hass.ignore.add((MODE, SBU))
        off = BatteryDecision(battery_id="b1", intent=BatteryIntent.OFF)
        clock += 20
        await actuate_battery(off, a)
        assert a.last_intent is not BatteryIntent.OFF
        hass.ignore.clear()
        for _ in range(5):
            clock += 120
            await actuate_battery(off, a)
        assert hass.read() == SBU


class TestTheChargeStopShownRefusal:
    async def test_a_refused_stop_the_select_shows_goes_out_again(self, clock):
        hass = _Hass(source=SOLAR_ONLY)
        rec = ForcedChargeRecord(_Store())
        ca = fc.GenericChargeAdapter(hass, {
            "battery_charge_select_entity": SOURCE,
            "battery_charge_select_option": MAINS,
            "forced_charge_record": rec, "battery_id": "b1"})
        await ca.start_forced_charge(fc.ChargeCommand(
            target_soc=50.0, max_power_w=2000.0, duration_minutes=60))
        hass.refuse[(SOURCE, SOLAR_ONLY)] = 1
        hass.shows_refused.add((SOURCE, SOLAR_ONLY))
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.FAILED
        hass.put(SOURCE, MAINS)                         # the poll
        hass.put(SOURCE, SOLAR_ONLY)                    # …or not yet
        clock += 10
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.FAILED, "a refused stop read as done"
        assert await rec.running(SOURCE, "b1")
        clock += 61
        st = await ca.stop_forced_charge()
        assert st.status is fc.ChargeCommandStatus.IDLE
        assert hass.sent(SOURCE).count(SOLAR_ONLY) == 2


# ── a real Home Assistant ──────────────────────────────────────────────
_real = pytest.mark.skipif(ha_plugin.SPEC is None,
                           reason="no Home Assistant test plugin installed; CI runs these")


async def _real_select(hass, refusals: dict):
    """A ``select`` whose write goes through a service of its own, like a
    cloud integration: it raises while ``refusals`` holds a count for the
    option."""
    from homeassistant.setup import async_setup_component

    async def _cloud(call):
        option = call.data["option"]
        if refusals.get(option, 0) > 0:
            refusals[option] -= 1
            raise RateLimitError("ERR_SYSTEM_EXCEPTION (err=3, action=ctrlDevice)")
        await hass.services.async_call(
            "input_select", "select_option",
            {"entity_id": "input_select.inv_out", "option": option}, blocking=True)

    hass.services.async_register("dess_cloud", "set_mode", _cloud)
    assert await async_setup_component(hass, "input_select", {"input_select": {
        "inv_out": {"options": [UTILITY, SOLAR, SBU], "initial": SBU}}})
    assert await async_setup_component(hass, "template", {"template": [{
        "select": [{
            "name": "Q00 set output source priority",
            "state": "{{ states('input_select.inv_out') }}",
            "options": "{{ state_attr('input_select.inv_out', 'options') }}",
            "select_option": {"action": "dess_cloud.set_mode",
                              "data": {"option": "{{ option }}"}},
        }]}]})
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == SBU


@_real
async def test_the_reporters_morning_in_a_real_home_assistant(sem_real_hass, monkeypatch):
    hass, refusals = sem_real_hass, {}
    await _real_select(hass, refusals)
    for name in ("MIN_HOLD_S", "SHOW_WITHIN_S", "AWAY_FOR_S"):
        monkeypatch.setattr(SelectHold, name, 0.0)
    store = _Store()
    rec = ForcedChargeRecord(store)
    a, b = _adapter(hass, rec, "b1"), _adapter(hass, rec, "b2")
    await _both(a, b, _hold)
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == UTILITY
    refusals[SBU] = 1                                   # 06:00:31
    await _both(a, b, _normal)
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == UTILITY
    assert "put back failed" in (b.last_error or "")
    await _both(a, b, _normal)                          # the next cycle
    await hass.async_block_till_done()
    assert hass.states.get(MODE).state == SBU
    await _both(a, b, _normal)
    assert _running(store) == {}


@_real
async def test_a_refused_switch_stop_in_a_real_home_assistant(sem_real_hass, monkeypatch):
    from homeassistant.setup import async_setup_component

    monkeypatch.setattr(fc.BatteryChargeAdapter, "STOP_RETRY_S", 0.0)
    hass, refusals = sem_real_hass, {"off": 1}

    async def _off(call):
        if refusals["off"] > 0:
            refusals["off"] -= 1
            raise RateLimitError("ERR_SYSTEM_EXCEPTION")
        await hass.services.async_call("input_boolean", "turn_off",
                                       {"entity_id": "input_boolean.fc"},
                                       blocking=True)

    hass.services.async_register("dess_cloud", "charge_off", _off)
    assert await async_setup_component(hass, "input_boolean", {
        "input_boolean": {"fc": {"initial": True}}})
    on = {"action": "input_boolean.turn_on",
          "target": {"entity_id": "input_boolean.fc"}}
    off = {"action": "dess_cloud.charge_off"}
    # Loaded by name: Hassfest reads a plain import here as the integration
    # itself using the template component, and fails the manifest check.
    template_switch = importlib.import_module(
        "homeassistant.components." + "template.switch")
    if hasattr(template_switch, "SWITCH_YAML_SCHEMA"):
        # HA 2026.10 (the floor CI runs) refuses a template switch under
        # the ``switch:`` key: it lives under ``template:`` there.
        assert await async_setup_component(hass, "template", {"template": [{
            "switch": [{"name": "force_charge",
                        "state": "{{ is_state('input_boolean.fc', 'on') }}",
                        "turn_on": on, "turn_off": off}]}]})
    else:                                   # an older local Home Assistant
        assert await async_setup_component(hass, "switch", {"switch": [{
            "platform": "template",
            "switches": {"force_charge": {
                "value_template": "{{ is_state('input_boolean.fc', 'on') }}",
                "turn_on": on, "turn_off": off}}}]})
    await hass.async_block_till_done()
    assert hass.states.get("switch.force_charge").state == "on"
    ca = fc.GenericChargeAdapter(hass, {
        "battery_force_charge_switch": "switch.force_charge",
        "forced_charge_record": ForcedChargeRecord(_Store())})
    st = await ca.stop_forced_charge()
    assert st.status is fc.ChargeCommandStatus.FAILED, "the refusal was lost"
    st = await ca.stop_forced_charge()
    await hass.async_block_till_done()
    assert st.status is fc.ChargeCommandStatus.IDLE
    assert hass.states.get("switch.force_charge").state == "off"


# ── the guard ──────────────────────────────────────────────────────────
ADAPTERS = pathlib.Path(__file__).resolve().parents[1] / "coordinator" / "battery_adapters"

#: (file, function) of the service calls in ``battery_adapters`` that still
#: go out without waiting for the answer. The export cut waits since #1496
#: (its release since #1495), the charge select's start since 21.12.2026
#: (#1362: a slow cloud read as the inverter refusing), and the permit, the
#: charge target and the switch, GoodWe and Huawei starts since #1516 (a
#: cloud's "no" on the permit read as the switch refusing). Empty: every
#: battery write waits for its answer, and none may be added.
NOT_ANSWERED: frozenset = frozenset()


def _unanswered(source: str, name: str) -> set:
    tree = ast.parse(source)
    found = set()

    def visit(node, fn):
        for child in ast.iter_child_nodes(node):
            here = (child.name if isinstance(child, (ast.FunctionDef,
                                                     ast.AsyncFunctionDef))
                    else fn)
            if (isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "async_call"):
                kw = {k.arg: k.value for k in child.keywords}
                b = kw.get("blocking")
                if not (isinstance(b, ast.Constant) and b.value is True):
                    found.add((name, fn))
            visit(child, here)

    visit(tree, "<module>")
    return found


def test_every_put_back_in_the_battery_adapters_waits_for_its_answer():
    found = set()
    for p in sorted(ADAPTERS.glob("*.py")):
        found |= _unanswered(p.read_text(), p.name)
    assert found <= NOT_ANSWERED, (
        "a battery service call that does not wait for its answer: a "
        "refusal reaches only Home Assistant's log (#1362). Use "
        f"utils.answered_call.async_call_answered: {sorted(found - NOT_ANSWERED)}")
    assert ("hold_select.py", "_select") not in found
    assert not {f for f in found if f[1].startswith(("stop", "_put", "_restore"))}
    assert not {f for f in found if "release" in f[1]}, "(#1495) a release waits"
    assert not {f for f in found if "export" in f[1]}, "(#1496) a cut waits"


def test_the_guard_can_fail():
    seeded = ("async def stop_forced_charge(self):\n"
              "    await self.hass.services.async_call('switch', 'turn_off', {})\n"
              "async def ok(self):\n"
              "    await self.hass.services.async_call('a', 'b', {}, blocking=True)\n")
    assert _unanswered(seeded, "x.py") == {("x.py", "stop_forced_charge")}
