"""#1581 — a sale on a number set outside SEM still showed on.

A battery that sells or charges through a power number (Sessy, Growatt,
Victron's grid setpoint, a Huawei number) got the value once. When the number
was set to another value outside SEM (an app, a device restart), SEM still
showed the sale and never wrote it again: the "same value, skip" check in
``base._write_force_discharge`` compared with SEM's last write only (class
97: a "don't send again" check keyed on what SEM sent, not on what the
entity says).

Now the skip asks the entity first. A reading taken after SEM's write (and
its grace) that shows another value ends SEM's record: the sale or charge is
not shown, and it goes out again, at once the first time, then after 60 s,
doubling to 15 min (``EndedWait``, the #1579 rule).

Pinned through the real adapters on a number stand-in whose readings carry
a time:

* the app and the device restart: the sale goes out again, for each sign
  setting (signed, inverted, direction select), a kW number, and a charge on
  a bidirectional setpoint;
* the twins: a number that shows SEM's value, a reading from before SEM's
  write or inside its grace, a number with no reading time, a value within
  one step of the number, a 0 W record and a value set by hand;
* a number that drops the value at once is not written every cycle; the wait
  is no strike, a stop never waits and starts the count again, a number that
  shows SEM's value again holds it, the other direction does not wait;
* a direction select set outside SEM, or one that did not keep SEM's write,
  is written again;
* two batteries on one number: the writer's wait holds the other back, and
  a stop from either one starts the count again;
* a device that keeps less than SEM's value (its own limit) is not fought;
* Huawei on a number: a sale that waits is not shown, and the block end
  still sends the stop;
* one structural check: the skip asks the entity.
"""
from __future__ import annotations

import ast
import datetime as dt
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.solar_energy_management.coordinator.battery_adapters import (
    base as base_mod,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.generic import (
    GenericBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.battery_adapters.huawei import (
    HuaweiBatteryAdapter,
)
from custom_components.solar_energy_management.coordinator.charger_types import (
    BatteryDecision,
    BatteryIntent,
    BatteryPower,
)
from custom_components.solar_energy_management.coordinator.coordinator import (
    SEMCoordinator,
)
from custom_components.solar_energy_management.coordinator.install_modules import (
    Module, Presence,
)

ROOT = Path(__file__).resolve().parents[1]
SP = "number.battery_sale_power"
LIMIT = "number.battery_1_max_discharge"
LIMIT2 = "number.battery_2_max_discharge"
DIR = "select.battery_direction"
MAX_W = 5000.0


class _Clock:
    """The wall clock and the monotonic clock ``base`` reads."""

    def __init__(self):
        self.wall = 1_800_000_000.0
        self.mono = 10_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def step(self, s):
        self.wall += s
        self.mono += s


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(base_mod, "time", c, raising=False)
    return c


class _Hass:
    """A number that takes what is written to it, read again on a poll.

    Every state carries the time Home Assistant read it (``last_reported``).
    A write is stamped inside the call, as an integration that updates the
    state at once does. ``keeps=False``: the device takes the call and keeps
    nothing (a poll shows ``dropped_to``)."""

    def __init__(self, clock, *, unit="W", scale=1.0, step=None, stamped=True,
                 direction=None):
        self.clock, self.unit, self.scale = clock, unit, scale
        self.step, self.stamped = step, stamped
        self.keeps, self.dropped_to = True, 0.0
        self.cap_w = None                 # the device keeps at most this
        self.select_keeps = True
        self.calls: list = []
        self._states: dict = {}
        self._states[SP] = self._num(0.0)
        for e in (LIMIT, LIMIT2):
            self._states[e] = SimpleNamespace(state=str(MAX_W), attributes={
                "unit_of_measurement": "W", "min": 0, "max": MAX_W})
        if direction is not None:
            self._states[DIR] = SimpleNamespace(
                state=direction,
                attributes={"options": ["charge", "discharge", "idle"]})
            self._stamp(self._states[DIR])
        self.states = SimpleNamespace(get=self._states.get,
                                      async_all=lambda *a, **k: [])
        self.services = SimpleNamespace(async_call=self._call)
        self.data = {}

    def _num(self, native):
        attrs = {"unit_of_measurement": self.unit,
                 "min": -MAX_W / self.scale, "max": MAX_W / self.scale}
        if self.step is not None:
            attrs["step"] = self.step
        st = SimpleNamespace(state=str(native), attributes=attrs)
        self._stamp(st)
        return st

    def _stamp(self, st):
        if self.stamped:
            st.last_reported = dt.datetime.fromtimestamp(
                self.clock.wall, tz=dt.timezone.utc)

    async def _call(self, domain, service, data=None, **kw):
        data = dict(data or {})
        self.calls.append((domain, service, data))
        ent = data.get("entity_id")
        if service == "set_value" and ent == SP:
            self._states[SP] = self._num(float(data["value"]))
        elif service == "select_option" and ent == DIR and self.select_keeps:
            self._states[DIR].state = data["option"]
            self._stamp(self._states[DIR])

    # what happens outside SEM
    def poll(self):
        """The integration reads the device again."""
        native = (float(self._states[SP].state) if self.keeps
                  else self.dropped_to / self.scale)
        if self.cap_w is not None:
            native = min(native, self.cap_w / self.scale)
        self._states[SP] = self._num(native)
        if DIR in self._states:
            self._stamp(self._states[DIR])

    def set_outside(self, watts_native):
        self._states[SP] = self._num(float(watts_native))

    def flip_direction(self, option):
        self._states[DIR].state = option
        self._stamp(self._states[DIR])

    def writes(self):
        return [c[2]["value"] for c in self.calls
                if c[1] == "set_value" and c[2].get("entity_id") == SP]

    def direction_writes(self):
        return [c[2]["option"] for c in self.calls if c[1] == "select_option"]


def _battery(hass, **extra):
    cfg = {"battery_discharge_control_entity": LIMIT,
           "battery_force_discharge_control_entity": SP,
           "battery_max_discharge_power": MAX_W,
           "battery_max_charge_power": MAX_W, **extra}
    return GenericBatteryAdapter(hass, cfg)


async def _sell(ad, w=3000.0):
    ad._sale_sent = False
    await ad.command_force_discharge(w, 20.0)


async def _later(hass, clock, s=30.0, poll=True):
    """Time passes; the integration reads the device once."""
    clock.step(s)
    if poll:
        hass.poll()


# ─────────────────────────────────────────────────────────────────
# 1. The reported case: the number set outside SEM
# ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestSetOutsideSem:
    async def test_the_app_sets_another_value_the_sale_goes_out_again(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        assert hass.writes() == [3000.0]
        await _later(hass, clock)
        hass.set_outside(1500.0)          # the app
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0], "SEM never wrote it again"
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE
        assert ad._sale_sent is True
        assert float(hass._states[SP].state) == 3000.0

    async def test_a_device_restart_to_zero_the_sale_goes_out_again(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(0.0)             # came back at 0 W
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0]
        assert ad._force_discharge_failures == 0

    async def test_inverted_number(self, clock):
        """Victron's grid setpoint: + imports, so SEM's sale is −3000 there."""
        hass = _Hass(clock)
        ad = _battery(hass, battery_setpoint_model="inverted")
        await _sell(ad)
        assert hass.writes() == [-3000.0]
        await _later(hass, clock)         # it shows −3000: SEM's sale
        await _sell(ad)
        assert hass.writes() == [-3000.0], "the sign setting was not read back"
        hass.set_outside(0.0)
        await _later(hass, clock, poll=False)
        await _sell(ad)
        assert hass.writes() == [-3000.0, -3000.0]

    async def test_a_kw_number(self, clock):
        hass = _Hass(clock, unit="kW", scale=1000.0)
        ad = _battery(hass)
        await _sell(ad)
        assert hass.writes() == [3.0]
        await _later(hass, clock)         # 3.0 kW = SEM's 3000 W
        await _sell(ad)
        assert hass.writes() == [3.0]
        hass.set_outside(0.0)
        await _later(hass, clock, poll=False)
        await _sell(ad)
        assert hass.writes() == [3.0, 3.0]

    async def test_a_charge_on_a_bidirectional_setpoint(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass, battery_setpoint_bidirectional=True)
        await ad.command_force_charge(100.0, 2000.0, 60)
        assert hass.writes() == [-2000.0]
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE
        await _later(hass, clock)
        hass.set_outside(0.0)
        await ad.command_force_charge(100.0, 2000.0, 60)
        assert hass.writes() == [-2000.0, -2000.0]
        assert ad.last_intent is BatteryIntent.FORCE_CHARGE


# ─────────────────────────────────────────────────────────────────
# 2. The twins: nothing to send again
# ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestNothingToSendAgain:
    async def test_the_number_shows_sems_value(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        for _ in range(4):
            await _sell(ad)
            await _later(hass, clock)
        assert hass.writes() == [3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE

    async def test_a_reading_from_before_sems_write_is_no_news(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        clock.step(-60.0)
        hass.set_outside(0.0)             # read a minute before the write
        clock.step(60.0)
        hass._states[SP].last_reported = dt.datetime.fromtimestamp(
            clock.wall - 60.0, tz=dt.timezone.utc)
        ad._last_force_discharge_w = 3000.0
        ad._watch().sent_at = clock.wall
        await _sell(ad)
        assert hass.writes() == []

    async def test_a_reading_inside_the_grace_is_no_news(self, clock):
        """Read 2 s after the write: the device may not have taken it yet."""
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        clock.step(2.0)
        hass.set_outside(0.0)
        await _sell(ad)
        assert hass.writes() == [3000.0]

    async def test_a_number_with_no_reading_time(self, clock):
        hass = _Hass(clock, stamped=False)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(0.0)
        await _sell(ad)
        assert hass.writes() == [3000.0], "no time: SEM's own record, as before"

    async def test_a_value_within_one_step(self, clock):
        """A number in whole kW holds 2.5 kW as 3."""
        hass = _Hass(clock, unit="kW", scale=1000.0, step=1.0)
        ad = _battery(hass)
        await _sell(ad, 2500.0)
        await _later(hass, clock)
        hass.set_outside(3.0)
        await _sell(ad, 2500.0)
        assert hass.writes() == [2.5]

    async def test_a_zero_record_leaves_a_value_set_by_hand(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        await ad.command_normal()
        assert hass.writes() == [0.0]
        await _later(hass, clock)
        hass.set_outside(1500.0)          # the user sells from the app
        await ad.command_normal()
        assert hass.writes() == [0.0], "SEM took the user's own value back"


# ─────────────────────────────────────────────────────────────────
# 3. A number that drops the value at once
# ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestDropsAtOnce:
    async def _dropped_twice(self, clock):
        hass = _Hass(clock)
        hass.keeps = False
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        await _sell(ad)                   # the first end: at once
        await _later(hass, clock)
        await _sell(ad)                   # the second end: waits 60 s
        return hass, ad

    async def test_the_second_send_waits(self, clock):
        hass, ad = await self._dropped_twice(clock)
        assert hass.writes() == [3000.0, 3000.0]
        assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE, \
            "SEM showed a sale the number did not keep"
        assert ad._sale_sent is False
        assert "sends it again in 60 s" in (ad.last_error or "")
        assert ad._force_discharge_failures == 0, "a wait is no strike"
        await _later(hass, clock, 30.0)
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0]
        await _later(hass, clock, 31.0)
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0, 3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE

    async def test_the_wait_doubles(self, clock):
        hass, ad = await self._dropped_twice(clock)
        await _later(hass, clock, 61.0)
        await _sell(ad)                   # third send
        await _later(hass, clock, 30.0)
        await _sell(ad)                   # third end: 120 s
        assert "sends it again in 120 s" in (ad.last_error or "")
        await _later(hass, clock, 100.0)
        await _sell(ad)
        assert len(hass.writes()) == 3
        await _later(hass, clock, 21.0)
        await _sell(ad)
        assert len(hass.writes()) == 4

    async def test_a_stop_never_waits_and_starts_the_count_again(self, clock):
        hass, ad = await self._dropped_twice(clock)
        await ad.command_stop_force_discharge()
        assert hass.writes()[-1] == 0.0
        assert ad.last_intent is BatteryIntent.STOP_FORCE_DISCHARGE
        await _later(hass, clock)
        await _sell(ad)
        assert hass.writes()[-1] == 3000.0, "the new block waited"
        await _later(hass, clock)
        await _sell(ad)                   # dropped again: the first end
        assert hass.writes()[-2:] == [3000.0, 3000.0]

    async def test_a_number_that_shows_sems_value_again_holds_it(self, clock):
        hass, ad = await self._dropped_twice(clock)
        clock.step(10.0)
        hass.set_outside(3000.0)          # the app put it back
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE
        assert ad._sale_sent is True

    async def test_a_moving_value_does_not_start_the_count_again(self, clock):
        """Review: a new value of the same op is no new block. Before, each
        change of 100 W or more started the count again, so a device that
        drops each value was written twice per change."""
        hass = _Hass(clock)
        hass.keeps = False
        ad = _battery(hass)
        for i in range(40):
            await _sell(ad, 3000.0 if (i // 2) % 2 == 0 else 3150.0)
            await _later(hass, clock)
        assert len(hass.writes()) < 20, hass.writes()

    async def test_the_other_direction_does_not_wait(self, clock):
        hass = _Hass(clock)
        hass.keeps = False
        ad = _battery(hass, battery_setpoint_bidirectional=True)
        await _sell(ad)
        await _later(hass, clock)
        await _sell(ad)
        await _later(hass, clock)
        await _sell(ad)                   # the sale waits
        assert hass.writes() == [3000.0, 3000.0]
        await ad.command_force_charge(100.0, 2000.0, 60)
        assert hass.writes()[-1] == -2000.0, "a charge waited for the sale's wait"


@pytest.mark.asyncio
class TestDeviceKeepsLess:
    async def test_a_device_limit_below_sems_value_is_not_fought(self, clock):
        """Review: the device keeps at most 2000 W of SEM's 3000 W sale. It
        sells 2000 W: SEM sends once more, then takes that as the device's
        own limit, shows the sale and sends nothing."""
        hass = _Hass(clock)
        hass.cap_w = 2000.0
        ad = _battery(hass)
        for _ in range(20):
            await _sell(ad)
            await _later(hass, clock)
        assert hass.writes() == [3000.0, 3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE
        assert ad._sale_sent is True

    async def test_a_value_set_outside_sem_is_no_limit(self, clock):
        """The twin: 1500 W set once in the app, SEM's value kept after
        SEM sent it again — no limit taken."""
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(1500.0)
        await _sell(ad)
        await _later(hass, clock)
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0]
        assert ad._watch().cap_w is None

    async def test_the_app_twice_with_sems_value_between_is_no_limit(self, clock):
        """Review 2: the app sets 1000 W, SEM sends 3000 W again and the
        number keeps it; later the app sets 1000 W again. Not the device's
        limit: the second miss, so the send waits."""
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(1000.0)
        await _sell(ad)                   # first miss: sent again
        await _later(hass, clock)         # the number keeps 3000 W
        await _sell(ad)
        await _later(hass, clock, 120.0)
        hass.set_outside(1000.0)
        await _sell(ad)
        assert ad._watch().cap_w is None, "an app value taken as the device's limit"
        assert hass.writes() == [3000.0, 3000.0]
        assert "sends it again in 60 s" in (ad.last_error or "")

    async def test_two_different_smaller_values_are_no_limit(self, clock):
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(1500.0)
        await _sell(ad)
        await _later(hass, clock, poll=False)
        hass.set_outside(1000.0)
        await _sell(ad)
        assert ad._watch().cap_w is None
        assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE

    async def test_the_other_sign_is_no_limit(self, clock):
        """The number shows a 1000 W charge where SEM sells: a miss."""
        hass = _Hass(clock)
        ad = _battery(hass)
        await _sell(ad)
        await _later(hass, clock)
        hass.set_outside(-1000.0)
        await _sell(ad)
        await _later(hass, clock, poll=False)
        hass.set_outside(-1000.0)
        await _sell(ad)
        assert ad._watch().cap_w is None
        assert hass.writes() == [3000.0, 3000.0]

    async def test_the_limit_is_asked_again_after_15_min(self, clock):
        """Review 2: a short derate taken as the limit is not kept for the
        whole block: SEM asks for its value once more, the sale shown."""
        hass = _Hass(clock)
        hass.cap_w = 2000.0
        ad = _battery(hass)
        for _ in range(3):
            await _sell(ad)
            await _later(hass, clock)
        assert hass.writes() == [3000.0, 3000.0]
        hass.cap_w = None                 # the derate is over
        clock.step(900.0)
        hass.poll()
        hass.set_outside(2000.0)          # still shows the old value
        await _sell(ad)
        assert hass.writes() == [3000.0, 3000.0, 3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE
        await _later(hass, clock)
        await _sell(ad)
        assert len(hass.writes()) == 3

    async def test_a_device_at_zero_is_no_limit(self, clock):
        hass = _Hass(clock)
        hass.keeps = False
        ad = _battery(hass)
        for _ in range(3):
            await _sell(ad)
            await _later(hass, clock)
        assert ad._watch().cap_w is None
        assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE


@pytest.mark.asyncio
class TestStatus:
    async def test_not_selling_while_the_sale_waits(self, clock):
        """Review 2: the status word "selling" (``sale_stands``) asked a
        flag that stays set while the sale waits."""
        from custom_components.solar_energy_management.coordinator.actuate_battery import (
            sale_stands,
        )
        hass = _Hass(clock)
        hass.keeps = False
        ad = _battery(hass)
        ad._sem_forced_discharge = True   # the sale landed once
        d = _sale("b1")
        await _sell(ad)
        assert sale_stands(d, ad) is True
        for _ in range(2):
            await _later(hass, clock)
            ad._forced_waits = ""         # the pipeline, each cycle
            await _sell(ad)
        assert ad._forced_waits
        assert sale_stands(d, ad) is False, "shown as selling while it waits"

    async def test_inert_hand_back_starts_the_count_again(self, clock):
        """A Sessy handed back to its own mode: the zero is not written
        (#1005), and the next block's sale goes out at once."""
        hass = _Hass(clock)
        hass.keeps = False
        st = "select.battery_strategy"
        hass._states[st] = SimpleNamespace(state="api", attributes={
            "options": ["api", "nom", "eco", "idle"]})
        ad = _battery(hass, battery_strategy_control_entity=st)
        for _ in range(3):
            await _sell(ad)
            await _later(hass, clock)
        assert hass.writes() == [3000.0, 3000.0]
        hass._states[st].state = "nom"
        assert ad._setpoint_is_inert()
        await ad._zero_setpoint()
        assert hass.writes() == [3000.0, 3000.0]
        hass._states[st].state = "api"
        await _sell(ad)
        assert hass.writes()[-1] == 3000.0 and len(hass.writes()) == 3


# ─────────────────────────────────────────────────────────────────
# 4. The direction select (Anker Solix)
# ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
class TestDirectionSelect:
    CFG = {"battery_setpoint_model": "direction_select",
           "battery_power_direction_entity": DIR}

    async def test_a_direction_set_outside_sem_is_written_again(self, clock):
        hass = _Hass(clock, direction="discharge")
        ad = _battery(hass, **self.CFG)
        await _sell(ad)
        assert hass.writes() == [3000.0]
        await _later(hass, clock)
        hass.flip_direction("charge")     # the app
        await _sell(ad)
        assert hass.direction_writes() == ["discharge"], \
            "the select was never written back"
        assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE
        await _later(hass, clock)
        await _sell(ad)                   # the select shows it: the number
        assert hass.writes() == [3000.0, 3000.0]
        assert ad.last_intent is BatteryIntent.FORCE_DISCHARGE

    async def test_a_direction_changed_soon_after_sems_write(self, clock):
        """The select showed SEM's direction, then the app changed it 30 s
        after SEM wrote it: written again at once, not after 60 s."""
        hass = _Hass(clock, direction="charge")
        ad = _battery(hass, **self.CFG)
        await _sell(ad)                   # the select first
        assert hass.direction_writes() == ["discharge"]
        await _later(hass, clock, 10.0)
        await _sell(ad)                   # it shows: the number
        assert hass.writes() == [3000.0]
        await _later(hass, clock, 20.0)
        hass.flip_direction("charge")
        await _sell(ad)
        assert hass.direction_writes() == ["discharge", "discharge"]

    async def test_a_direction_write_the_select_did_not_keep(self, clock):
        hass = _Hass(clock, direction="charge")
        hass.select_keeps = False
        ad = _battery(hass, **self.CFG)
        await _sell(ad)
        await _later(hass, clock)
        await _sell(ad)
        assert hass.direction_writes() == ["discharge"]
        await _later(hass, clock, 31.0)
        await _sell(ad)
        assert hass.direction_writes() == ["discharge", "discharge"], \
            "SEM waited for ever on a write the select did not keep"
        await _later(hass, clock, 100.0)  # the next wait is 120 s
        await _sell(ad)
        assert len(hass.direction_writes()) == 2
        await _later(hass, clock, 21.0)
        await _sell(ad)
        assert len(hass.direction_writes()) == 3
        assert hass.writes() == []

    async def test_a_select_read_only_at_sems_write_is_not_written(self, clock):
        """Review 2: the select is stamped at SEM's write and not read
        after it: it may not show the write yet."""
        hass = _Hass(clock, direction="charge")
        hass.select_keeps = False
        ad = _battery(hass, **self.CFG)
        await _sell(ad)
        clock.step(120.0)                 # no poll: no reading since
        await _sell(ad)
        assert hass.direction_writes() == ["discharge"]

    async def test_a_stop_lets_the_next_block_write_the_select_at_once(self, clock):
        """Review 2: block 1's direction write was not kept; the next block
        writes it at once, though the select was not read since."""
        hass = _Hass(clock, direction="charge")
        hass.select_keeps = False
        ad = _battery(hass, **self.CFG)
        await _sell(ad)
        await ad.command_stop_force_discharge()
        clock.step(10.0)
        await _sell(ad)
        assert hass.direction_writes() == ["discharge", "discharge"]

    async def test_a_select_not_read_since_sems_write_is_not_written(self, clock):
        """A cloud select that has not been read again since SEM's write
        may not show it yet: no second write."""
        hass = _Hass(clock, direction="charge", stamped=False)
        hass.select_keeps = False
        ad = _battery(hass, **self.CFG)
        for _ in range(6):
            await _sell(ad)
            await _later(hass, clock, 60.0)
        assert hass.direction_writes() == ["discharge"]


# ─────────────────────────────────────────────────────────────────
# 5. Two batteries on one number, through the real pipeline
# ─────────────────────────────────────────────────────────────────

def _stub(hass, adapters):
    stub = MagicMock()
    stub.hass = hass
    stub.setup_presence = {m: Presence.PRESENT for m in Module}
    stub._observer_mode = False
    stub._battery_charge_scheduler.enabled = False
    stub.config = {}
    stub._per_battery_config = lambda *a, **k: {}
    stub._battery_adapters = dict(adapters)
    stub._last_battery_decisions = {}
    stub._apply_export_decision = AsyncMock()
    stub._finish_manual_battery_modes = lambda *a, **k: None
    stub._arbitrage_enabled = lambda n: False
    stub._energy_plan_actuation = False
    stub._cycle_fleet_state = None
    stub.external_yielding = lambda key: False
    return stub


def _power(ids):
    return SimpleNamespace(
        inputs_degraded=False,
        batteries={b: BatteryPower(battery_id=b, power_w=0.0, soc_pct=60.0,
                                   power_read=True) for b in ids},
        battery_soc=60.0, battery_power=0.0, battery_soc_known=True,
        battery_soc_unavailable=False, battery_power_unavailable=False,
        battery_power_read=True)


def _normal(bid):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.NORMAL,
                           reason="test")


def _sale(bid, w=3000.0):
    return BatteryDecision(battery_id=bid, intent=BatteryIntent.FORCE_DISCHARGE,
                           reason="test", discharge_power_w=w, floor_soc=20.0)


async def _cycle(monkeypatch, stub, wants):
    from custom_components.solar_energy_management.coordinator import (
        decide_battery as db,
    )
    monkeypatch.setattr(db, "decide_battery",
                        lambda view: wants[view.runtime.battery_id])
    await SEMCoordinator._run_battery_pipeline(
        stub, _power(list(wants)), SimpleNamespace(), "idle")


@pytest.mark.asyncio
class TestTwoBatteriesOneNumber:
    async def test_one_send_again_and_one_wait(self, monkeypatch, clock):
        hass = _Hass(clock)
        hass.keeps = False
        b1, b2 = _battery(hass), _battery(hass, battery_discharge_control_entity=LIMIT2)
        stub = _stub(hass, {"b1": b1, "b2": b2})
        both = {"b1": _sale("b1"), "b2": _sale("b2")}
        await _cycle(monkeypatch, stub, both)
        assert hass.writes() == [3000.0]
        await _later(hass, clock)
        await _cycle(monkeypatch, stub, both)
        assert hass.writes() == [3000.0, 3000.0], "one send again, not two"
        await _later(hass, clock)
        await _cycle(monkeypatch, stub, both)
        assert hass.writes() == [3000.0, 3000.0], "b2 wrote while b1 waited"
        for ad in (b1, b2):
            assert ad._sale_sent is False
            assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE
        assert b2._setpoint_watch is b1._setpoint_watch

    async def test_one_miss_counts_once_when_the_writer_fails(
            self, monkeypatch, clock):
        """Review 2: b1 sees the miss and its send again raises; b2 takes
        the number with the same reading. That is still the first miss:
        b2 sends at once, it does not wait."""
        hass = _Hass(clock)
        b1, b2 = _battery(hass), _battery(hass, battery_discharge_control_entity=LIMIT2)
        stub = _stub(hass, {"b1": b1, "b2": b2})
        both = {"b1": _sale("b1"), "b2": _sale("b2")}
        await _cycle(monkeypatch, stub, both)
        await _later(hass, clock)
        hass.set_outside(0.0)
        real, fails = hass.services.async_call, [1]

        async def _once(domain, service, data=None, **kw):
            if service == "set_value" and fails:
                fails.pop()
                hass.calls.append((domain, "refused", dict(data or {})))
                raise RuntimeError("modbus")
            return await real(domain, service, data, **kw)
        hass.services.async_call = _once
        await _cycle(monkeypatch, stub, both)
        assert hass.writes() == [3000.0, 3000.0], "b2 waited on b1's miss"
        assert b2._sale_sent is True

    async def test_a_stop_by_the_other_battery_starts_the_count_again(
            self, monkeypatch, clock):
        """Review: b2's sale waits; b1 writes the 0 W at the block end. The
        next sale goes out at once, not after b2's old wait."""
        hass = _Hass(clock)
        hass.keeps = False
        b1, b2 = _battery(hass), _battery(hass, battery_discharge_control_entity=LIMIT2)
        stub = _stub(hass, {"b1": b1, "b2": b2})
        selling = {"b1": _normal("b1"), "b2": _sale("b2")}
        for _ in range(3):
            await _cycle(monkeypatch, stub, selling)
            await _later(hass, clock)
        assert hass.writes() == [3000.0, 3000.0]
        await _cycle(monkeypatch, stub, {"b1": _normal("b1"), "b2": _normal("b2")})
        assert hass.writes()[-1] == 0.0
        hass.keeps = True
        await _later(hass, clock, 10.0)
        await _cycle(monkeypatch, stub, selling)
        assert hass.writes()[-1] == 3000.0, "the new block waited"


# ─────────────────────────────────────────────────────────────────
# 6. Huawei on a number
# ─────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_huawei_number_sale_that_waits(clock):
    hass = _Hass(clock)
    hass.keeps = False
    ad = HuaweiBatteryAdapter(hass, {
        "battery_discharge_control_entity": LIMIT,
        "battery_force_discharge_control_entity": SP,
        "battery_max_discharge_power": MAX_W})
    ad._inverter_device_id = ""
    ad._startup_orphan_checked = True
    for _ in range(3):
        await _sell(ad)
        await _later(hass, clock)
    assert hass.writes() == [3000.0, 3000.0]
    assert ad.last_intent is not BatteryIntent.FORCE_DISCHARGE
    assert ad._sale_sent is False
    hass.set_outside(1500.0)              # the app, during the wait
    await ad.command_stop_force_discharge()
    assert hass.writes()[-1] == 0.0, "review: the block end sent no stop"


@pytest.mark.asyncio
async def test_huawei_device_sale_that_waits_is_not_selling(clock, monkeypatch):
    """Review 2, the #1579 sibling: a Huawei device sale the battery ended
    twice waits, and the status does not say "selling" meanwhile."""
    import time as real_time
    from custom_components.solar_energy_management.coordinator.actuate_battery import (
        sale_stands,
    )
    hass = _Hass(clock)
    ad = HuaweiBatteryAdapter(hass, {"battery_max_discharge_power": MAX_W})
    ad._inverter_device_id = "dev1"
    ad._startup_orphan_checked = True
    ad._forcible_discharging = True
    ad._last_force_discharge_w = 3000.0
    ad._sem_forced_discharge = True
    ad._sale_ends.ended(real_time.monotonic())      # one end already
    monkeypatch.setattr(ad, "_device_forcible", lambda since=None: "stopped")
    monkeypatch.setattr(ad, "_within_device_max", lambda w, k: w)
    await ad.command_force_discharge(3000.0, 20.0)
    assert ad._forced_waits
    assert sale_stands(_sale("b1"), ad) is False


# ─────────────────────────────────────────────────────────────────
# 7. Structural: the same-value skip asks the entity
# ─────────────────────────────────────────────────────────────────

def _skip_asks_entity(src: str) -> bool:
    tree = ast.parse(textwrap.dedent(src))
    for fn in ast.walk(tree):
        if not (isinstance(fn, ast.AsyncFunctionDef)
                and fn.name == "_write_force_discharge"):
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.If):
                continue
            test = ast.unparse(node.test)
            if "_last_force_discharge_w" in test and "< 100.0" in test:
                return "_setpoint_left_outside" in test
    return False


def test_the_same_value_skip_asks_the_entity():
    src = (ROOT / "coordinator/battery_adapters/base.py").read_text()
    assert _skip_asks_entity(src)


def test_the_pin_bites_on_the_old_skip():
    old = '''
    async def _write_force_discharge(self, watts):
        if (self._last_force_discharge_w is not None
                and abs(watts - self._last_force_discharge_w) < 100.0):
            return True
    '''
    assert not _skip_asks_entity(old)
