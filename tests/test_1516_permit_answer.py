"""#1516 — a cloud's "no" on the charge permit read as a refusal.

A Powerwall charges from the grid only with three things set: the operating
mode (the charge select), the backup reserve (the charge target) and "allow
grid charging" (the permit). SEM turned the permit on and set the reserve
without waiting for the answer. A cloud that said no (a timeout, a rate
limit) reached only Home Assistant's log: SEM then read the permit as off
six times, gave the charge up and left it out of the plan for 24 h. A
refused reserve was never written again, so the charge did not run.

The switch, GoodWe and Huawei starts did not wait either: their "no" read
as a charge that runs.

The fake ``hass`` keeps Home Assistant's rule: a refusal reaches the caller
only when the call waits for its answer (``blocking=True``); without it the
call returns and the error is only logged (``lost``).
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
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_record import (
    ForcedChargeRecord,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.charge_target import (
    ChargeTargetHold,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.force_charge import (
    ChargeCommand,
    ChargeCommandStatus,
    GenericChargeAdapter,
    GoodWeChargeAdapter,
    HuaweiChargeAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.goodwe import (
    GoodWeBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
)
from custom_components.solar_energy_management.utils import answered_call
from custom_components.solar_energy_management.utils.answered_call import write_out

MODE = "select.my_home_operation_mode"
PERMIT = "switch.my_home_allow_charging_from_grid"
RESERVE = "number.my_home_backup_reserve"
SWITCH = "switch.inverter_force_charge"
WORK_MODE = "select.goodwe_work_mode"
TARGET = "number.inverter_charge_target"
OPTIONS = ["autonomous", "backup", "self_consumption"]
CYCLE_S = 10


class CloudError(Exception):
    """What a cloud integration raises when it cannot do a write."""


class _Cloud:
    """A battery behind a cloud. ``refuse[(entity, value)]``: refusals
    left. ``slow[(entity, value)]``: the request waits for ``open()``, then
    "take" or "refuse"; a cancel before that drops it."""

    def __init__(self, clock):
        self._clock = clock
        self._states = {
            MODE: SimpleNamespace(state="self_consumption",
                                  attributes={"options": OPTIONS}),
            PERMIT: SimpleNamespace(state="off", attributes={}),
            RESERVE: SimpleNamespace(state="20", attributes={"step": 1}),
            SWITCH: SimpleNamespace(state="off", attributes={}),
            WORK_MODE: SimpleNamespace(state="General", attributes={
                "options": ["General", "Eco Charge"]}),
            TARGET: SimpleNamespace(state="90", attributes={"step": 1}),
        }
        self.data: dict = {}                # Home Assistant's own dict
        self.calls: list[tuple] = []        # (entity, value, blocking, t)
        self.lost: list[str] = []
        self.refuse: dict = {}
        self.lands: set = set()             # refused, but the device did it
        self.hide: set = set()              # taken, a read still shows the old
        self.slow: dict = {}
        self.gate = asyncio.Event()
        self.tasks: list = []
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, entity, value):
        old = self._states[entity]
        self._states[entity] = SimpleNamespace(state=value,
                                               attributes=old.attributes)

    def read(self, entity):
        return self._states[entity].state

    async def open(self):
        gate, self.gate = self.gate, asyncio.Event()
        gate.set()
        for _ in range(10):
            await asyncio.sleep(0)

    async def _call(self, domain, service, data, blocking=False, **kw):
        entity = data.get("entity_id") or data.get("device_id")
        if "option" in data:
            value = data["option"]
        elif service in ("turn_on", "turn_off"):
            value = service[5:]
        elif "value" in data:
            value = str(data["value"])
        else:
            value = service
        key = (entity, value)
        self.calls.append((entity, value, blocking, self._clock.t))

        async def _request(how):
            if how is not None:
                await self.gate.wait()
            if how == "refuse" or (how is None and self.refuse.get(key, 0) > 0):
                if how is None:
                    self.refuse[key] -= 1
                if key in self.lands and entity in self._states:
                    self.put(entity, value)
                raise CloudError("request timed out")
            if entity in self._states and key not in self.hide:
                self.put(entity, value)

        how = self.slow.get(key)
        if blocking:
            return await _request(how)

        async def _logged():                # Home Assistant's own task
            try:
                await _request(how)
            except CloudError as err:
                self.lost.append(f"Error executing service: {err}")
        task = asyncio.get_running_loop().create_task(_logged())
        self.tasks.append(task)
        for _ in range(3):
            await asyncio.sleep(0)

    def sent(self, entity, value=None):
        return [c[3] for c in self.calls
                if c[0] == entity and (value is None or c[1] == value)]


class _Store:
    def __init__(self):
        self.raw = None

    async def async_load(self):
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data):
        self.raw = json.dumps(data)


@pytest.fixture
def clock(monkeypatch):
    """The adapters' clock only: patching ``time.monotonic`` itself would
    stop the event loop's clock, and no wait for an answer would end."""
    monkeypatch.setattr(answered_call, "ANSWER_TIMEOUT_S", 0.02)
    monkeypatch.setattr(ChargeTargetHold, "SEND_TIMEOUT_S", 0.02)
    c = SimpleNamespace(t=1000.0)
    monkeypatch.setattr(fc, "time", SimpleNamespace(
        monotonic=lambda: c.t, time=time.time))
    return c


def _powerwall(hass, bid="b1", record=None, hold=None):
    return GenericBatteryAdapter(hass, {
        "battery_charge_select_entity": MODE,
        "battery_charge_select_option": "autonomous",
        "battery_force_charge_switch": PERMIT,
        "battery_target_soc_entity": RESERVE,
        "forced_charge_record": record or ForcedChargeRecord(_Store()),
        "charge_target_hold": hold or ChargeTargetHold(
            hass, _Store(), configured=(RESERVE,)),
        "battery_id": bid})


def _charge(bid="b1", soc=100.0):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.FORCE_CHARGE,
                           target_soc=soc, charge_power_w=5000.0,
                           duration_min=240)


def _stop(bid="b1"):
    return BatteryDecision(battery_id=bid,
                           intent=BatteryIntent.STOP_FORCE_CHARGE)


async def _cycles(clock, adapters, decide, n, every=CYCLE_S):
    for _ in range(n):
        for a in adapters:
            await actuate_battery(decide(a._config["battery_id"]), a)
        clock.t += every


def _charging(adapter):
    ca = adapter._charge_adapter
    return (ca.is_active and adapter.last_intent is BatteryIntent.FORCE_CHARGE
            and adapter.last_error is None)


# ── the permit ──────────────────────────────────────────────────────────
@pytest.mark.asyncio
class TestThePermitNo:
    async def test_a_cloud_no_on_the_permit_is_not_a_refusal(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.refuse[(PERMIT, "on")] = 2
        await _cycles(clock, [pw], _charge, 30)             # 5 min
        assert hass.lost == [], "the refusal went only to Home Assistant's log"
        ca = pw._charge_adapter
        assert ca.charge_refused is False, "a cloud's no is no 24 h refusal"
        assert ca.start_given_up is False
        assert hass.read(PERMIT) == "on"
        assert hass.read(MODE) == "autonomous"
        assert hass.read(RESERVE) == "100"
        assert _charging(pw)

    async def test_each_try_waits_longer(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.refuse[(PERMIT, "on")] = 3
        await _cycles(clock, [pw], _charge, 60)             # 10 min
        on = hass.sent(PERMIT, "on")
        assert [b - a for a, b in zip(on, on[1:], strict=False)] == [60, 120, 240], on
        assert hass.sent(MODE, "autonomous") == [on[-1]], \
            "no mode write before the permit took"

    async def test_a_no_on_the_re_send_waits_and_does_not_give_up(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        # the first "on" is taken but not done (the switch shows off), the
        # re-send on the third off read is refused, the next one lands
        state = {"n": 0}
        real = hass._call

        async def _call(domain, service, data, blocking=False, **kw):
            if data.get("entity_id") == PERMIT and service == "turn_on":
                state["n"] += 1
                if state["n"] == 1:
                    hass.calls.append((PERMIT, "on", blocking, clock.t))
                    return None
                if state["n"] == 2:
                    hass.refuse[(PERMIT, "on")] = 1
            return await real(domain, service, data, blocking=blocking, **kw)
        hass.services.async_call = _call
        await _cycles(clock, [pw], _charge, 6)
        ca = pw._charge_adapter
        assert state["n"] == 2
        assert not ca.is_active and pw.last_error, "nothing counts a charge"
        assert ca.owes_stop, "what SEM set stays SEM's"
        await _cycles(clock, [pw], _charge, 12)
        assert state["n"] == 3, "one more try, after the wait"
        assert ca.charge_refused is False and ca.start_given_up is False
        assert hass.read(PERMIT) == "on"
        assert _charging(pw)

    async def test_a_refused_permit_at_the_start_goes_back(self, clock):
        hass = _Cloud(clock)
        hold = ChargeTargetHold(hass, _Store(), configured=(RESERVE,))
        hold._clock = lambda: clock.t
        pw = _powerwall(hass, hold=hold)
        hass.refuse[(PERMIT, "on")] = 99
        await _cycles(clock, [pw], _charge, 3)
        assert hass.read(MODE) == "self_consumption", "no mode without a permit"
        assert hass.sent(PERMIT, "off"), "an 'on' that may have landed goes back"
        await _cycles(clock, [pw], _stop, 2)
        await _cycles(clock, [pw], lambda b: BatteryDecision(
            battery_id=b, intent=BatteryIntent.NORMAL), 40, every=60)
        assert hass.read(RESERVE) == "20", "the reserve goes back after the block"


@pytest.mark.asyncio
class TestTheLateAnswers:
    async def test_a_late_no_on_the_permit_waits_and_tries_again(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "refuse"
        await _cycles(clock, [pw], _charge, 1)
        assert write_out(hass, PERMIT), "the write goes on after the wait"
        await _cycles(clock, [pw], _charge, 10)            # past six reads
        ca = pw._charge_adapter
        assert ca.start_given_up is False, "an off read while out says nothing"
        assert hass.sent(PERMIT, "on") == [1000.0], "nothing else while out"
        await hass.open()                                   # the cloud's "no"
        await _cycles(clock, [pw], _charge, 1)
        assert not ca.is_active, "after a late no nothing counts a charge"
        assert "SEM tries again" in (pw.last_error or "")
        assert ca.charge_refused is False
        del hass.slow[(PERMIT, "on")]                       # the cloud is back
        await _cycles(clock, [pw], _charge, 7)
        assert len(hass.sent(PERMIT, "on")) == 2
        assert hass.read(PERMIT) == "on"
        assert _charging(pw)

    async def test_a_late_yes_on_the_permit_counts(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "take"
        await _cycles(clock, [pw], _charge, 5)
        await hass.open()
        await _cycles(clock, [pw], _charge, 20)
        assert hass.sent(PERMIT, "on") == [1000.0]
        assert _charging(pw)

    async def test_a_block_end_while_the_permit_is_out_waits_for_it(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "take"
        await _cycles(clock, [pw], _charge, 1)
        await _cycles(clock, [pw], _stop, 3)
        assert hass.sent(PERMIT, "off") == [], "no put-back crosses the write"
        assert hass.read(MODE) == "autonomous"
        await hass.open()                                   # it lands late
        assert hass.read(PERMIT) == "on"
        await _cycles(clock, [pw], _stop, 3)
        assert hass.read(PERMIT) == "off", "the late 'on' is put back"
        assert hass.read(MODE) == "self_consumption"
        assert hass.read(RESERVE) == "20"

    async def test_a_late_no_on_the_reserve_is_written_again(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(RESERVE, "100")] = "refuse"
        await _cycles(clock, [pw], _charge, 3)
        await hass.open()                                   # the cloud's "no"
        assert hass.read(RESERVE) == "20"
        await _cycles(clock, [pw], _charge, 1)
        ca = pw._charge_adapter
        assert not ca.is_active and "SEM tries again" in (pw.last_error or "")
        assert ca.charge_target_unset is False, "no 24 h refusal"
        del hass.slow[(RESERVE, "100")]
        await _cycles(clock, [pw], _charge, 3)
        assert hass.sent(RESERVE, "100")[1:] == [], "it waits before the next try"
        await _cycles(clock, [pw], _charge, 4)
        assert len(hass.sent(RESERVE, "100")) == 2
        assert hass.read(RESERVE) == "100"
        assert _charging(pw)

    async def test_two_packs_wait_for_one_late_permit(self, clock):
        hass = _Cloud(clock)
        record = ForcedChargeRecord(_Store())
        hold = ChargeTargetHold(hass, _Store(), configured=(RESERVE,))
        a = _powerwall(hass, "b1", record, hold)
        b = _powerwall(hass, "b2", record, hold)
        hass.slow[(PERMIT, "on")] = "refuse"
        await _cycles(clock, [a, b], _charge, 2)
        await hass.open()
        del hass.slow[(PERMIT, "on")]
        await _cycles(clock, [a, b], _charge, 3)
        assert len(hass.sent(PERMIT, "on")) == 1, "neither pack asks again at once"
        assert not a._charge_adapter.is_active
        assert not b._charge_adapter.is_active
        await _cycles(clock, [a, b], _charge, 6)
        assert len(hass.sent(PERMIT, "on")) == 2, "one try for both packs"
        assert _charging(a) and _charging(b)
        await _cycles(clock, [a, b], _stop, 2)
        assert hass.read(PERMIT) == "off"
        assert hass.read(MODE) == "self_consumption"


@pytest.mark.asyncio
class TestTheReserveNo:
    async def test_a_refused_raise_waits_and_goes_out_again(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        await _cycles(clock, [pw], lambda b: _charge(b, 60.0), 2)
        assert hass.read(RESERVE) == "60"
        hass.refuse[(RESERVE, "100")] = 1
        await _cycles(clock, [pw], _charge, 4)
        assert len(hass.sent(RESERVE, "100")) == 1, "not every cycle"
        assert not pw._charge_adapter.is_active
        await _cycles(clock, [pw], _charge, 4)
        assert len(hass.sent(RESERVE, "100")) == 2
        assert hass.read(RESERVE) == "100"
        assert _charging(pw)


# ── the switch, GoodWe and Huawei starts ───────────────────────────────
def _switch(hass):
    return GenericChargeAdapter(hass, {
        "battery_force_charge_switch": SWITCH,
        "battery_target_soc_entity": TARGET,
        "forced_charge_record": ForcedChargeRecord(_Store()),
        "charge_target_hold": ChargeTargetHold(hass, None, configured=(TARGET,))})


def _goodwe(hass):
    return GoodWeChargeAdapter(hass, {
        "inverter_work_mode_entity": WORK_MODE,
        "battery_target_soc_entity": TARGET,
        "forced_charge_record": ForcedChargeRecord(_Store()),
        "charge_target_hold": ChargeTargetHold(hass, None, configured=(TARGET,))})


_STARTS = {"switch": (_switch, SWITCH, "on"),
           "goodwe": (_goodwe, WORK_MODE, "Eco Charge")}
_CMD = ChargeCommand(target_soc=60.0, max_power_w=3000)


@pytest.mark.asyncio
class TestTheStarts:
    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_no_reaches_sem(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.refuse[(actuator, on)] = 1
        st = await ca.start_forced_charge(_CMD)
        assert hass.lost == []
        assert st.status is ChargeCommandStatus.FAILED, "a no is no charge"
        assert not ca.is_active

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_no_waits_before_the_next_try(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.refuse[(actuator, on)] = 2
        for _ in range(24):                                 # 4 min
            st = await ca.start_forced_charge(_CMD)
            clock.t += CYCLE_S
        sent = hass.sent(actuator, on)
        assert [b - a for a, b in zip(sent, sent[1:], strict=False)][:2] == [60, 120], sent
        assert st.status is ChargeCommandStatus.CHARGING
        assert hass.read(actuator) == on

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_late_start_is_not_sent_over(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(actuator, on)] = "take"
        for _ in range(3):
            st = await ca.start_forced_charge(_CMD)
            assert st.status is ChargeCommandStatus.CHARGING
            clock.t += CYCLE_S
        assert len(hass.sent(actuator, on)) == 1, "nothing over a write still out"
        await hass.open()
        assert hass.read(actuator) == on

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_refused_target_still_starts(self, clock, kind):
        """(review) A number that always refuses (out of its range) must not
        block the charge: the scheduler stops it at its own target."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.refuse[(TARGET, "60")] = 99
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING
        assert hass.read(actuator) == on
        assert hass.read(TARGET) == "90"
        assert hass.lost == []

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_charge_that_shows_is_not_written_every_cycle(self, clock, kind):
        """(review) The start is asked every cycle and each write waits for
        its answer: a charge that shows is not written again."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        for _ in range(10):
            st = await ca.start_forced_charge(_CMD)
            assert st.status is ChargeCommandStatus.CHARGING
            clock.t += CYCLE_S
        assert len(hass.sent(actuator, on)) == 1
        assert len(hass.sent(TARGET, "60")) == 1
        hass.put(actuator, "off" if kind == "switch" else "General")
        await ca.start_forced_charge(_CMD)
        assert len(hass.sent(actuator, on)) == 2, "a charge that went is sent again"
        await ca.start_forced_charge(ChargeCommand(target_soc=70.0, max_power_w=3000))
        assert hass.read(TARGET) == "70", "a new target is written"

    async def test_huawei(self, clock):
        hass = _Cloud(clock)
        ca = HuaweiChargeAdapter(hass, {"inverter_device_id": "dev1"})
        hass.refuse[("dev1", "forcible_charge_soc")] = 1
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.FAILED
        assert hass.lost == [] and not ca.is_active
        clock.t += 60
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING


# ── review ─────────────────────────────────────────────────────────────
def _battery(kind, hass):
    record = ForcedChargeRecord(_Store())
    hold = ChargeTargetHold(hass, None, configured=(TARGET,))
    if kind == "switch":
        return GenericBatteryAdapter(hass, {
            "battery_force_charge_switch": SWITCH,
            "battery_target_soc_entity": TARGET,
            "forced_charge_record": record, "charge_target_hold": hold,
            "battery_id": "b1"})
    return GoodWeBatteryAdapter(hass, {
        "inverter_work_mode_entity": WORK_MODE,
        "battery_target_soc_entity": TARGET,
        "forced_charge_record": record, "charge_target_hold": hold,
        "battery_id": "b1"})


_OFF = {"switch": "off", "goodwe": "General"}


@pytest.mark.asyncio
class TestReview:
    @pytest.mark.parametrize("end", ["stop", "normal"])
    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_refused_start_that_landed_is_stopped(self, clock, kind, end):
        """HIGH: the start raised, the device did it. A STOP of an earlier
        cycle latched, and nothing counted a charge: no stop went out."""
        _, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        bat = _battery(kind, hass)
        await actuate_battery(_stop(), bat)                 # before the block
        hass.refuse[(actuator, on)] = 1
        hass.lands.add((actuator, on))
        await actuate_battery(_charge(soc=60.0), bat)
        assert hass.read(actuator) == on, "the device did it"
        assert bat._charge_adapter.owes_stop
        clock.t += CYCLE_S
        decide = _stop() if end == "stop" else BatteryDecision(
            battery_id="b1", intent=BatteryIntent.NORMAL)
        await actuate_battery(decide, bat)
        assert hass.read(actuator) == _OFF[kind], "the block end stops it"
        assert not bat._charge_adapter.owes_stop

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_stop_while_the_start_is_out_is_no_strike(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(actuator, on)] = "take"
        await ca.start_forced_charge(_CMD)
        st = await ca.stop_forced_charge()
        assert st.status is ChargeCommandStatus.FAILED
        assert hass.sent(actuator, _OFF[kind]) == [], "nothing crosses the start"
        await hass.open()
        clock.t += CYCLE_S
        st = await ca.stop_forced_charge()
        assert st.status is ChargeCommandStatus.IDLE, "no wait for a failed stop"
        assert hass.read(actuator) == _OFF[kind]

    @pytest.mark.parametrize("kind", ["switch"])
    async def test_a_no_on_a_re_send_under_a_running_charge_keeps_the_target(
            self, clock, kind):
        """LOW: released, the target went back only 5 min after the block."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        await ca.start_forced_charge(_CMD)
        hass.refuse[(actuator, on)] = 1
        st = await ca.start_forced_charge(ChargeCommand(target_soc=70.0,
                                                        max_power_w=3000))
        assert st.status is ChargeCommandStatus.FAILED
        await ca.stop_forced_charge()
        assert hass.read(TARGET) == "90", "the stop puts the target back at once"

    async def test_an_unreadable_permit_after_a_no_is_no_charge(self, clock):
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "refuse"
        await _cycles(clock, [pw], _charge, 1)
        await hass.open()
        await _cycles(clock, [pw], _charge, 1)              # the late "no"
        del hass.slow[(PERMIT, "on")]
        hass.put(PERMIT, "unavailable")
        await _cycles(clock, [pw], _charge, 8)              # past the wait
        assert not _charging(pw), "a refused permit that reads nothing"
        hass.put(PERMIT, "off")
        await _cycles(clock, [pw], _charge, 2)
        assert hass.read(PERMIT) == "on"
        assert _charging(pw)

    async def test_a_refused_raise_is_not_saved_as_in_force(self, clock):
        hass = _Cloud(clock)
        store = _Store()
        hold = ChargeTargetHold(hass, store, configured=(RESERVE,))
        assert await hold.write(RESERVE, 60)
        hass.refuse[(RESERVE, "100")] = 1
        with pytest.raises(CloudError):
            await hold.write(RESERVE, 100)
        again = ChargeTargetHold(hass, store, configured=(RESERVE,))   # restart
        assert await again.in_force(RESERVE) == 60


class _CountingStore(_Store):
    def __init__(self):
        super().__init__()
        self.saves = 0

    async def async_save(self, data):
        self.saves += 1
        await super().async_save(data)


def _gaps(times):
    return [b - a for a, b in zip(times, times[1:], strict=False)]


async def _open_cycles(clock, hass, adapters, decide, n):
    """Cycles where each slow request answers before the next cycle."""
    for _ in range(n):
        await _cycles(clock, adapters, decide, 1)
        await hass.open()


@pytest.mark.asyncio
class TestReview2:
    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_target_that_always_refuses_waits(self, clock, kind):
        """HIGH: written, and its record saved three times, on every cycle."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        store = _CountingStore()
        ca.target_hold = ChargeTargetHold(hass, store, configured=(TARGET,))
        hass.refuse[(TARGET, "60")] = 999
        for _ in range(60):                                 # 10 min
            st = await ca.start_forced_charge(_CMD)
            assert st.status is ChargeCommandStatus.CHARGING
            clock.t += CYCLE_S
        sent = hass.sent(TARGET, "60")
        assert _gaps(sent)[:3] == [60, 120, 240], sent
        assert len(hass.sent(actuator, on)) <= len(sent)
        assert store.saves <= 3 * len(sent), store.saves
        assert hass.read(actuator) == on

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_refused_raise_under_a_charge_keeps_the_hold(self, clock, kind):
        """HIGH (same path): released, the old value came back only 5 min
        after the stop."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        await ca.start_forced_charge(_CMD)
        hass.refuse[(TARGET, "70")] = 1
        clock.t += CYCLE_S
        st = await ca.start_forced_charge(ChargeCommand(target_soc=70.0,
                                                        max_power_w=3000))
        assert st.status is ChargeCommandStatus.CHARGING
        await ca.stop_forced_charge()
        assert hass.read(TARGET) == "90", "the stop puts the target back at once"

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_fractional_target_that_shows_is_not_written_again(
            self, clock, kind):
        """MEDIUM: the hold keeps 79, the check compared 79.67."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        cmd = ChargeCommand(target_soc=79.67, max_power_w=3000)
        for _ in range(10):
            st = await ca.start_forced_charge(cmd)
            assert st.status is ChargeCommandStatus.CHARGING
            clock.t += CYCLE_S
        assert len(hass.sent(TARGET, "79")) == 1
        assert len(hass.sent(actuator, on)) == 1

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_late_no_on_the_start_is_no_charge(self, clock, kind):
        """MEDIUM: sent again at each answer, late again, and read as a
        charge that ran."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(actuator, on)] = "refuse"
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING
        clock.t += CYCLE_S
        await hass.open()                                   # the late "no"
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.FAILED
        assert not ca.is_active and ca.owes_stop
        assert len(hass.sent(actuator, on)) == 1, "the next try waits"
        del hass.slow[(actuator, on)]
        for _ in range(7):
            clock.t += CYCLE_S
            st = await ca.start_forced_charge(_CMD)
        assert len(hass.sent(actuator, on)) == 2
        assert st.status is ChargeCommandStatus.CHARGING
        assert hass.read(actuator) == on

    async def test_a_late_no_on_the_huawei_start_is_no_charge(self, clock):
        hass = _Cloud(clock)
        ca = HuaweiChargeAdapter(hass, {"inverter_device_id": "dev1"})
        hass.slow[("dev1", "forcible_charge_soc")] = "refuse"
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING
        clock.t += CYCLE_S
        await hass.open()
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.FAILED and not ca.is_active

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_late_target_that_landed_is_not_written_again(self, clock, kind):
        """MEDIUM: only the select path read a late target; here each late
        answer that landed sent both writes again."""
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(TARGET, "60")] = "take"
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING
        clock.t += CYCLE_S
        await hass.open()
        for _ in range(12):
            st = await ca.start_forced_charge(_CMD)
            assert st.status is ChargeCommandStatus.CHARGING
            clock.t += CYCLE_S
            await hass.open()
        assert len(hass.sent(TARGET, "60")) == 1, hass.sent(TARGET)
        assert len(hass.sent(actuator, on)) == 1

    async def test_an_on_taken_in_time_ends_an_older_late_on(self, clock):
        """LOW: the permit's "on" was late and refused, the select said no;
        the next try's "on" was taken in time, and its first off read (a
        cloud that shows it a poll later) still counted as a "no"."""
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "refuse"
        hass.refuse[(MODE, "autonomous")] = 1
        await _cycles(clock, [pw], _charge, 1)
        await hass.open()                                   # its late "no"
        del hass.slow[(PERMIT, "on")]
        hass.hide.add((PERMIT, "on"))                       # shows on later
        await _cycles(clock, [pw], _charge, 7)              # past the wait
        assert len(hass.sent(PERMIT, "on")) == 2
        assert hass.read(MODE) == "autonomous"
        await _cycles(clock, [pw], _charge, 1)
        assert "SEM tries again" not in (pw.last_error or ""), pw.last_error
        hass.hide.clear()
        hass.put(PERMIT, "on")
        await _cycles(clock, [pw], _charge, 2)
        assert _charging(pw)

    async def test_a_late_yes_on_a_permit_that_never_shows_is_given_up(self, clock):
        """LOW: a late answer that took the write, and a switch that never
        shows on, read as a cloud's "no" each time: never given up."""
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(PERMIT, "on")] = "take"
        hass.hide.add((PERMIT, "on"))
        await _open_cycles(clock, hass, [pw], _charge, 20)
        ca = pw._charge_adapter
        assert len(hass.sent(PERMIT, "on")) == 2, "the start and one re-send"
        assert ca.charge_refused is True
        assert "did not turn on" in (pw.last_error or "")

    async def test_a_late_yes_on_a_select_that_never_shows_is_given_up(self, clock):
        """LOW, the select's own start (#1362): the same."""
        hass = _Cloud(clock)
        pw = _powerwall(hass)
        hass.slow[(MODE, "autonomous")] = "take"
        hass.hide.add((MODE, "autonomous"))
        await _open_cycles(clock, hass, [pw], _charge, 40)
        ca = pw._charge_adapter
        assert len(hass.sent(MODE, "autonomous")) == 2, hass.sent(MODE)
        assert ca.charge_refused is True


@pytest.mark.asyncio
class TestReview3:
    async def test_a_late_yes_on_a_shared_select_is_joined_not_written_over(self, clock):
        """MEDIUM: the second pack found the record too old to join (its time
        is the send's), started over and dropped the first pack's name."""
        hass = _Cloud(clock)
        rec = ForcedChargeRecord(_Store())
        hold = ChargeTargetHold(hass, _Store(), configured=(RESERVE,))
        a = _powerwall(hass, "b1", rec, hold)
        b = _powerwall(hass, "b2", rec, hold)
        hass.slow[(MODE, "autonomous")] = "take"
        hass.hide.add((MODE, "autonomous"))
        await _cycles(clock, [a, b], _charge, 7)            # 70 s out
        rec._since[MODE] -= 7 * CYCLE_S     # the record's time is wall time
        await hass.open()                                   # taken, not shown
        await _cycles(clock, [a, b], _charge, 1)
        assert hass.sent(MODE, "autonomous") == [1000.0], hass.sent(MODE)
        assert await rec.running(MODE, "b1") and await rec.running(MODE, "b2")
        hass.hide.clear()
        hass.put(MODE, "autonomous")                        # the next poll
        await _cycles(clock, [a, b], _charge, 3)
        assert _charging(a) and _charging(b)
        assert len(hass.sent(MODE, "autonomous")) == 1

    async def test_late_answer_says_how_a_late_write_ended(self, clock):
        hold = {"gate": asyncio.Event(), "no": False}

        async def call(domain, service, data, blocking=False, **kw):
            if data.get("slow"):
                await hold["gate"].wait()
                if hold["no"]:
                    raise CloudError("no")
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=call))

        async def late(no):
            hold["gate"], hold["no"] = asyncio.Event(), no
            with pytest.raises(answered_call.AnswerLate):
                await answered_call.async_call_answered(
                    hass, "switch", "turn_on", {"entity_id": "switch.a", "slow": 1})
            assert answered_call.late_answer(hass, "switch.a") is None, "still out"
            hold["gate"].set()
            for _ in range(5):
                await asyncio.sleep(0)
        await late(False)
        assert answered_call.late_answer(hass, "switch.a") is True
        await answered_call.async_call_answered(
            hass, "switch", "turn_on", {"entity_id": "switch.a"})
        assert answered_call.late_answer(hass, "switch.a") is None, "a new write"
        await late(True)
        assert answered_call.late_answer(hass, "switch.a") is False
        assert answered_call.late_answer(hass, "switch.b") is None

    async def test_a_late_target_taken_but_not_shown_is_no_no(self, clock):
        hass = _Cloud(clock)
        hold = ChargeTargetHold(hass, None, configured=(RESERVE,))
        assert await hold.write(RESERVE, 60)
        hass.slow[(RESERVE, "100")] = "take"
        hass.hide.add((RESERVE, "100"))
        assert await hold.write(RESERVE, 100)               # late: it goes on
        await hass.open()
        assert await hold.late_refused(RESERVE) is False
        assert await hold.in_force(RESERVE) == 100

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_late_start_taken_but_not_shown_is_no_no(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(actuator, on)] = "take"
        hass.hide.add((actuator, on))
        await ca.start_forced_charge(_CMD)
        clock.t += CYCLE_S
        await hass.open()
        del hass.slow[(actuator, on)]
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.CHARGING, st.message
        assert not ca.owes_stop

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_late_no_on_the_start_releases_the_target(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.slow[(actuator, on)] = "refuse"
        await ca.start_forced_charge(_CMD)
        assert ca.target_hold.snapshot()[TARGET]["held"] is True
        clock.t += CYCLE_S
        await hass.open()
        st = await ca.start_forced_charge(_CMD)
        assert st.status is ChargeCommandStatus.FAILED
        assert ca.target_hold.snapshot()[TARGET]["held"] is False

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_stop_ends_the_target_wait(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.refuse[(TARGET, "60")] = 1
        await ca.start_forced_charge(_CMD)
        clock.t += CYCLE_S
        await ca.stop_forced_charge()
        clock.t += CYCLE_S
        await ca.start_forced_charge(_CMD)                  # the next block
        assert len(hass.sent(TARGET, "60")) == 2
        assert hass.read(TARGET) == "60"

    @pytest.mark.parametrize("kind", list(_STARTS))
    async def test_a_new_target_does_not_wait_for_a_refused_one(self, clock, kind):
        make, actuator, on = _STARTS[kind]
        hass = _Cloud(clock)
        ca = make(hass)
        hass.refuse[(TARGET, "100")] = 99
        await ca.start_forced_charge(ChargeCommand(target_soc=100.0, max_power_w=3000))
        clock.t += CYCLE_S
        await ca.start_forced_charge(ChargeCommand(target_soc=80.0, max_power_w=3000))
        assert hass.read(TARGET) == "80"
