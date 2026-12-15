"""#1497 — the battery charge cap put back, refused without SEM seeing it.

Found while fixing #1495. When charge pacing ends a cap, SEM writes the old
charge power back. Three paths did it the same way: they dropped SEM's
record first, then sent the write without ``blocking=True``
(``ChargePacingWriter.apply``, ``_adopt`` for a setting that moved, and
``async_release_pacing`` on disable or removal). Home Assistant then runs
such a call as its own task, and a refusal reaches only its log. The battery
stayed capped, and nothing put the old value back.

The fake ``hass`` keeps Home Assistant's rule: a refusal reaches the caller
only when the call waits for its answer.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import logging
from collections import Counter
from types import SimpleNamespace

import pytest

from custom_components.solar_energy_management.coordinator import charge_pacing
from custom_components.solar_energy_management.coordinator.charge_pacing import (
    PACING_OLD_GONE_AFTER_S,
    PACING_OLD_OFFLINE_AFTER_S,
    PACING_PUT_BACK_RETRY_MAX_S,
    PACING_PUT_BACK_RETRY_S,
    PACING_PUT_BACK_SEEN_S,
    ChargePacingWriter,
    async_pending_pacing_release,
    async_release_pacing,
)
from custom_components.solar_energy_management.tests import ha_plugin
from custom_components.solar_energy_management.utils import answered_call
from custom_components.solar_energy_management.utils.log_gate import (
    reset_log_gate,
)

LIMIT = "number.battery_max_charge_power"
OLD = "number.old_charge_limit"
HW_MAX = 5000.0


class CloudError(Exception):
    """What a cloud or a busy Modbus link raises on a write."""


class _Hass:
    """Home Assistant's service rule: a refusal reaches the caller only with
    ``blocking=True``; without it the call returns and the error is only
    logged (``lost``). A ``number.set_value`` that is taken lands on the
    state."""

    def __init__(self, values=None, clock=None):
        self._states: dict = {}
        for eid, v in (values or {LIMIT: 5000}).items():
            self.put(eid, v)
        self.calls: list[tuple] = []
        self.lost: list[str] = []
        self.refuse = 0                   # calls still to refuse
        self.slow_s = 0.0                 # how long a "no" takes
        self.clock = clock
        self.states = SimpleNamespace(get=self._states.get)
        self.services = SimpleNamespace(async_call=self._call)

    def put(self, eid, value, restored=False, step=1):
        attrs = {"min": 0, "max": 10000, "step": step,
                 "unit_of_measurement": "W"}
        if restored:
            # what Home Assistant writes at start for an entity whose
            # integration did not load
            attrs = {"restored": True, "supported_features": 0}
        self._states[eid] = SimpleNamespace(state=str(value), attributes=attrs)

    async def _call(self, domain, service, data, blocking=False, **kw):
        self.calls.append((domain, service, dict(data), blocking))
        if self.refuse > 0:
            self.refuse -= 1
            if self.clock is not None:
                self.clock.t += self.slow_s
            err = CloudError("rate limit")
            if not blocking:
                self.lost.append(f"Error executing service: {err}")
                return None
            raise err
        if domain == "number" and service == "set_value":
            self.put(data["entity_id"], data["value"])

    def read(self, eid=LIMIT):
        return float(self._states[eid].state)

    def writes(self, eid=LIMIT):
        return [c[2]["value"] for c in self.calls
                if c[2].get("entity_id") == eid]


class _Store:
    def __init__(self, rec=None):
        self.rec = rec
        self.removes = 0

    async def async_load(self):
        return self.rec

    async def async_save(self, data):
        self.rec = dict(data)

    async def async_remove(self):
        self.rec = None
        self.removes += 1


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _fresh_log_gate():
    reset_log_gate()
    yield
    reset_log_gate()


def _writer(store, clock):
    w = ChargePacingWriter(store=store)
    w._clock = clock
    return w


def _engaged(hass=None, store=None):
    """A writer holding a 1500 W cap on a register that read 5000 W."""
    clock = _Clock()
    hass = hass or _Hass(clock=clock)
    hass.clock = clock
    store = store if store is not None else _Store()
    w = _writer(store, clock)
    assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                        hw_max_w=HW_MAX)) == "wrote"
    assert hass.read() == 1500.0
    return w, hass, store, clock


def _release(w, hass, entity=LIMIT):
    return _run(w.apply(hass, entity, None, observer=False, hw_max_w=HW_MAX))


# ── the release in apply ───────────────────────────────────────────────
class TestTheRelease:
    def test_a_refused_put_back_keeps_the_cap_owed(self):
        w, hass, store, _ = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        assert hass.lost == [], "the refusal went to the log only"
        assert w.engaged, "SEM let go of a cap still on the register"
        assert store.rec is not None and store.rec["entity_id"] == LIMIT, (
            "the record was dropped before the put-back landed")
        assert hass.read() == 1500.0

    def test_every_put_back_waits_for_its_answer(self):
        w, hass, _, _ = _engaged()
        assert _release(w, hass) == "restored"
        put_back = hass.calls[-1]
        assert put_back[2] == {"entity_id": LIMIT, "value": 5000.0}
        assert put_back[3] is True, "a put-back must wait for its answer"

    def test_it_goes_out_again_after_the_wait(self):
        w, hass, store, clock = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        sent = len(hass.calls)
        clock.t += PACING_PUT_BACK_RETRY_S - 1
        assert _release(w, hass) == "release_refused"
        assert len(hass.calls) == sent, "sent again inside the wait"
        clock.t += 1
        assert _release(w, hass) == "restored"
        assert hass.read() == 5000.0
        assert store.rec is None and not w.engaged

    def test_the_wait_doubles_up_to_fifteen_minutes(self):
        w, hass, _, clock = _engaged()
        hass.refuse = 10_000
        waits = []
        for _ in range(8):
            assert _release(w, hass) == "release_refused"
            waits.append(w._put_back_retry_at - clock.t)
            clock.t = w._put_back_retry_at
        assert waits == [60.0, 120.0, 240.0, 480.0, 900.0, 900.0, 900.0, 900.0]
        assert PACING_PUT_BACK_RETRY_MAX_S == 900.0
        for _ in range(2000):                       # never given up
            _release(w, hass)
            clock.t = w._put_back_retry_at
        assert w.engaged and w._put_back_retry_at - clock.t <= 0.0

    def test_the_wait_counts_from_the_answer(self):
        w, hass, _, clock = _engaged()
        hass.refuse, hass.slow_s = 1, 40.0
        start = clock.t
        assert _release(w, hass) == "release_refused"
        assert w._put_back_retry_at == start + 40.0 + PACING_PUT_BACK_RETRY_S

    def test_a_cap_the_register_takes_ends_the_wait(self):
        """(review 2) The device takes writes again: the next put-back
        does not wait out a refusal from before."""
        w, hass, _, clock = _engaged()
        hass.refuse = 3
        for _ in range(3):
            _release(w, hass)
            clock.t = w._put_back_retry_at
        assert w._put_back_refusals == 3
        clock.t += 1
        assert _run(w.apply(hass, LIMIT, 3000.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        clock.t += 10
        _run(w.apply(hass, LIMIT, 3000.0, observer=False, hw_max_w=HW_MAX))
        assert w._put_back_refusals == 0 and w._put_back_retry_at is None
        assert w.put_back_refused is None

    def test_a_cap_that_comes_and_goes_keeps_the_wait(self):
        """(review) Each try can hold a cycle up to a minute on a device
        that never answers: a cap that comes and goes must not start the
        doubling wait again every time it goes."""
        w, hass, _, clock = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        sent = len(hass.calls)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "held"
        assert _release(w, hass) == "release_refused"
        assert len(hass.calls) == sent, "a new put-back inside the wait"
        clock.t += PACING_PUT_BACK_RETRY_S
        assert _release(w, hass) == "restored"
        assert hass.read() == 5000.0
        assert w._put_back_refusals == 0 and w._put_back_retry_at is None

    def test_a_restart_while_it_is_owed_puts_it_back(self):
        w, hass, store, clock = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        fresh = _writer(store, clock)
        assert _release(fresh, hass) == "restored"
        assert hass.read() == 5000.0 and store.rec is None

    def test_an_unload_while_it_is_owed_hands_it_back(self):
        w, hass, store, _ = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        held = _run(async_pending_pacing_release(SimpleNamespace(
            _charge_pacing_writer=w,
            config={"battery_max_charge_power_w": HW_MAX})))
        assert held == (LIMIT, 5000.0, store)
        said = _run(async_release_pacing(hass, held, "disabled"))
        assert said and "restored" in said
        assert hass.read() == 5000.0 and store.rec is None

    def test_observer_mode_never_sends_it_again(self):
        w, hass, store, clock = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        sent = len(hass.calls)
        clock.t += 10_000
        assert _run(w.apply(hass, LIMIT, None, observer=True,
                            hw_max_w=HW_MAX)) == "observer"
        assert len(hass.calls) == sent
        assert store.rec is not None, "the record of the cap stands"

    def test_a_yielded_battery_is_not_touched(self):
        w, hass, _, clock = _engaged()
        hass.refuse = 1
        assert _release(w, hass) == "release_refused"
        sent = len(hass.calls)
        clock.t += 10_000
        assert _run(w.apply(hass, LIMIT, None, observer=False, yielded=True,
                            hw_max_w=HW_MAX)) == "yielded"
        assert len(hass.calls) == sent


class TestTheRegisterEndsIt:
    """(review) After a refused put-back, a register that holds a value
    other than SEM's cap for 15 min ends it: the put-back landed late, or
    the user set the limit by hand. Before, it stayed "refused" for good."""

    def _refusing(self):
        w, hass, store, clock = _engaged()
        hass.refuse = 10_000
        assert _release(w, hass) == "release_refused"
        return w, hass, store, clock

    def _cycles(self, w, hass, clock, seconds, step=60.0):
        out = []
        for _ in range(int(seconds // step)):
            clock.t += step
            out.append(_release(w, hass))
        return out

    def test_a_put_back_set_by_hand_ends_it(self):
        w, hass, store, clock = self._refusing()
        hass.put(LIMIT, 5000)
        # the time starts at the first read of it, one cycle later
        before = self._cycles(w, hass, clock, PACING_PUT_BACK_SEEN_S)
        assert set(before) == {"release_refused"}
        assert self._cycles(w, hass, clock, 60) == ["restored"]
        assert store.rec is None and not w.engaged
        sent = len(hass.calls)
        self._cycles(w, hass, clock, 3600)
        assert len(hass.calls) == sent

    def test_a_value_below_the_put_back_is_not_taken_for_it(self):
        """(review 2) A read below the put-back value, and not the value
        from before the cap, does not end it: it may be an older cap of
        SEM's."""
        w, hass, store, clock = self._refusing()
        hass.put(LIMIT, 4000)
        self._cycles(w, hass, clock, 2 * PACING_PUT_BACK_SEEN_S)
        assert w.engaged and store.rec is not None

    def test_an_older_cap_still_on_is_not_taken_for_the_put_back(self):
        """(review 2) A 1500 W cap landed; the next cap, 3000 W, was
        refused, and so is every put-back. The register still holds SEM's
        1500 W: the engagement must stay."""
        w, hass, store, clock = _engaged()
        clock.t += 400                              # past the write interval
        hass.refuse = 10_000
        assert _run(w.apply(hass, LIMIT, 3000.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read() == 1500.0
        assert _release(w, hass) == "release_refused"
        self._cycles(w, hass, clock, 2 * 3600)
        assert w.engaged and store.rec is not None, (
            "SEM let go of its 1500 W cap, still on the battery")

    def test_a_value_set_above_the_put_back_ends_it(self):
        """(review 3) No cap of SEM's is above the put-back value."""
        w, hass, store, clock = self._refusing()
        hass.put(LIMIT, 8000)
        self._cycles(w, hass, clock, PACING_PUT_BACK_SEEN_S + 60)
        assert not w.engaged and store.rec is None

    def test_the_value_from_before_a_cap_that_never_landed_ends_it(self):
        """(review 3) The device refused the cap too: the register still
        holds the user's 3000 W, and the put-back is the 5000 W full power."""
        clock = _Clock()
        hass = _Hass({LIMIT: 3000}, clock=clock)
        hass.refuse = 10_000
        store = _Store()
        w = _writer(store, clock)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read() == 3000.0 and hass.lost, "the cap never landed"
        assert _release(w, hass) == "release_refused"
        self._cycles(w, hass, clock, PACING_PUT_BACK_SEEN_S + 60)
        assert not w.engaged and store.rec is None

    def test_a_cap_one_coarse_step_below_is_still_a_cap(self):
        """(review 3) A register in 1000 W steps holds SEM's 4000 W cap;
        the 5000 W put-back is refused. One step is no rounding."""
        clock = _Clock()
        hass = _Hass(clock=clock)
        hass.put(LIMIT, 2000, step=1000)            # the user's 2000 W
        store = _Store()
        w = _writer(store, clock)
        assert _run(w.apply(hass, LIMIT, 4000.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read() == 4000.0
        hass.put(LIMIT, 4000, step=1000)
        hass.refuse = 10_000
        assert _release(w, hass) == "release_refused"
        self._cycles(w, hass, clock, 2 * PACING_PUT_BACK_SEEN_S)
        assert w.engaged and store.rec is not None

    def test_an_observer_cycle_starts_the_time_again(self):
        w, hass, store, clock = self._refusing()
        hass.put(LIMIT, 5000)
        self._cycles(w, hass, clock, 600)
        clock.t += 600
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=True,
                            hw_max_w=HW_MAX)) == "observer"
        self._cycles(w, hass, clock, 600)
        assert w.engaged, "15 min counted across a cycle SEM only watched"

    def test_a_cycle_sem_did_not_act_in_starts_the_time_again(self):
        w, hass, store, clock = self._refusing()
        hass.put(LIMIT, 5000)
        self._cycles(w, hass, clock, 600)
        clock.t += 600
        assert _run(w.apply(hass, LIMIT, None, observer=False, yielded=True,
                            hw_max_w=HW_MAX)) == "yielded"
        self._cycles(w, hass, clock, 600)
        assert w.engaged, "15 min counted across a cycle SEM was away"

    def test_a_cloud_that_shows_the_refused_value_until_its_poll(self):
        """The cloud shows the refused 5000 W for a few minutes, then its
        poll reads SEM's cap again: that is no put-back."""
        w, hass, store, clock = self._refusing()
        for _ in range(3):
            hass.put(LIMIT, 5000)
            self._cycles(w, hass, clock, 600)
            hass.put(LIMIT, 1500)
            self._cycles(w, hass, clock, 60)
        assert w.engaged and store.rec is not None

    def test_a_moved_setting_whose_old_entity_was_set_by_hand(self):
        w, hass, store, clock = _moved()
        hass.refuse = 10_000
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "release_refused"
        hass.put(OLD, 5000)                 # every write is still refused
        actions = []
        for _ in range(int(PACING_PUT_BACK_SEEN_S // 60) + 1):
            clock.t += 60
            actions.append(_run(w.apply(hass, LIMIT, 1500.0, observer=False,
                                        hw_max_w=HW_MAX)))
        assert set(actions[:-1]) == {"release_refused"}
        assert actions[-1] == "wrote", "the new entity never got to pace"
        assert hass.writes(LIMIT) and store.rec["entity_id"] == LIMIT

    def test_the_first_put_back_always_goes_out(self):
        w, hass, _, _ = _engaged()
        hass.put(LIMIT, 5000)
        sent = len(hass.calls)
        assert _release(w, hass) == "restored"
        assert len(hass.calls) == sent + 1


class TestWhatItSays:
    def test_tries_one_two_four_and_eight_are_warned(self, caplog):
        w, hass, _, clock = _engaged()
        hass.refuse = 9
        with caplog.at_level(logging.WARNING, logger=charge_pacing.__name__):
            for _ in range(9):
                _release(w, hass)
                clock.t = w._put_back_retry_at
        said = [r.getMessage() for r in caplog.records
                if "was not put back" in r.getMessage()]
        assert [m.split("try ")[1].split(")")[0] for m in said] == [
            "1", "2", "4", "8"]
        assert all(r.levelname == "WARNING" for r in caplog.records
                   if "was not put back" in r.getMessage())
        assert LIMIT in said[0] and "rate limit" in said[0]

    def test_a_put_back_that_lands_after_a_no_is_said(self, caplog):
        w, hass, _, clock = _engaged()
        hass.refuse = 1
        _release(w, hass)
        clock.t = w._put_back_retry_at
        with caplog.at_level(logging.INFO, logger=charge_pacing.__name__):
            assert _release(w, hass) == "restored"
        assert "after 1 refusal" in caplog.text

    def test_a_timeout_names_itself_and_waits_long_enough(self, monkeypatch):
        seen = []

        async def _slow(hass, domain, service, data, timeout_s=0.0):
            seen.append(timeout_s)
            raise TimeoutError

        w, hass, store, _ = _engaged()
        monkeypatch.setattr(charge_pacing, "async_call_answered", _slow)
        assert _release(w, hass) == "release_refused"
        assert w.put_back_refused == "TimeoutError"
        assert seen == [answered_call.SLOW_ANSWER_TIMEOUT_S]
        assert answered_call.SLOW_ANSWER_TIMEOUT_S > 40.0, (
            "a Modbus write measured 17-40 s; a shorter wait cancels it")
        assert store.rec is not None


# ── a setting that moved ───────────────────────────────────────────────
def _moved(old_value="1500", restore=4000.0, cap=1500.0):
    clock = _Clock()
    values = {LIMIT: 5000}
    if old_value is not None:
        values[OLD] = old_value
    hass = _Hass(values, clock=clock)
    store = _Store({"entity_id": OLD, "restore_value": restore, "cap_w": cap})
    return _writer(store, clock), hass, store, clock


class TestASettingThatMoved:
    def test_a_refused_put_back_on_the_old_entity_is_kept(self):
        w, hass, store, _ = _moved()
        hass.refuse = 1
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "release_refused"
        assert hass.lost == []
        assert hass.writes(LIMIT) == [], (
            "a cap on the new entity overwrote the only record of the old one")
        assert store.rec["entity_id"] == OLD
        assert hass.read(OLD) == 1500.0

    def test_the_old_entity_gets_it_back_then_the_new_one_paces(self):
        w, hass, store, clock = _moved()
        hass.refuse = 1
        _run(w.apply(hass, LIMIT, 1500.0, observer=False, hw_max_w=HW_MAX))
        clock.t += PACING_PUT_BACK_RETRY_S
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read(OLD) == 5000.0, "the larger of 4000 W and full power"
        assert hass.read(LIMIT) == 1500.0
        assert store.rec["entity_id"] == LIMIT

    def test_a_put_back_on_the_old_entity_waits_for_its_answer(self):
        w, hass, _, _ = _moved()
        _run(w.apply(hass, LIMIT, None, observer=False, hw_max_w=HW_MAX))
        assert hass.calls[0][2]["entity_id"] == OLD
        assert hass.calls[0][3] is True

    def test_a_capture_of_sems_own_cap_still_gives_full_power(self):
        """Before, a record whose value to put back was SEM's own cap
        wrote that cap back, or nothing at all."""
        w, hass, store, _ = _moved(restore=1500.0, cap=1500.0)
        _run(w.apply(hass, LIMIT, None, observer=False, hw_max_w=HW_MAX))
        assert hass.writes(OLD) == [5000.0]
        assert store.rec is None

    def test_an_unavailable_old_entity_is_waited_for(self):
        w, hass, store, _ = _moved(old_value="unavailable")
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "limit_unreadable"
        assert hass.writes(LIMIT) == []
        assert store.rec["entity_id"] == OLD, "dropped while it was away"
        hass.put(OLD, 1500)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read(OLD) == 5000.0

    @pytest.mark.parametrize("state,after", [
        (None, PACING_OLD_GONE_AFTER_S),
        ("restored", PACING_OLD_OFFLINE_AFTER_S),
        ("unavailable", PACING_OLD_OFFLINE_AFTER_S),
    ], ids=["missing", "integration_not_loaded", "device_offline"])
    def test_an_old_entity_that_stays_unreadable_is_let_go_and_said(
            self, caplog, state, after):
        """(review) An integration that no longer loads leaves its entity
        "unavailable" (``restored: True``), not missing. (reviews 2-3) Home
        Assistant shows a device offline, or an integration waiting to set
        up again, the same way: everything it still knows waits a day."""
        w, hass, store, clock = _moved(
            old_value=None if state is None else "unavailable")
        if state == "restored":
            hass.put(OLD, "unavailable", restored=True)
        with caplog.at_level(logging.WARNING, logger=charge_pacing.__name__):
            assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                                hw_max_w=HW_MAX)) == "limit_unreadable"
            clock.t += after - 1
            assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                                hw_max_w=HW_MAX)) == "limit_unreadable"
            assert hass.writes(LIMIT) == []
            assert "could not be read" not in caplog.text
            clock.t += 1
            assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                                hw_max_w=HW_MAX)) == "wrote"
        assert "could not be read" in caplog.text and "by hand" in caplog.text
        assert OLD in caplog.text
        assert store.rec["entity_id"] == LIMIT

    def test_a_read_between_starts_the_unreadable_time_again(self):
        w, hass, store, clock = _moved(old_value=None)
        hass.refuse = 10_000
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "limit_unreadable"
        clock.t += PACING_OLD_GONE_AFTER_S - 60
        hass.put(OLD, 1500)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "release_refused"
        del hass._states[OLD]
        clock.t += 120
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "limit_unreadable"
        assert store.rec["entity_id"] == OLD

    def test_an_old_entity_still_loading_after_a_restart_gets_it_back(self):
        w, hass, store, clock = _moved(old_value=None)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "limit_unreadable"
        clock.t += 120
        hass.put(OLD, 1500)
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read(OLD) == 5000.0 and hass.read(LIMIT) == 1500.0

    def test_a_cleared_setting_whose_put_back_is_refused_is_kept(self):
        w, hass, store, clock = _moved()
        hass.refuse = 1
        assert _run(w.apply(hass, "", None, observer=False,
                            hw_max_w=HW_MAX)) == "release_refused"
        assert store.rec["entity_id"] == OLD
        clock.t += PACING_PUT_BACK_RETRY_S
        assert _run(w.apply(hass, "", None, observer=False,
                            hw_max_w=HW_MAX)) == "idle"
        assert hass.read(OLD) == 5000.0 and store.rec is None

    def test_a_setting_moved_while_sem_runs(self):
        """A runtime change of the setting skips the reload: the writer
        still holds a cap on the old entity."""
        clock = _Clock()
        hass = _Hass({OLD: 5000, LIMIT: 5000}, clock=clock)
        w = _writer(_Store(), clock)
        assert _run(w.apply(hass, OLD, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        hass.refuse = 1
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "release_refused"
        assert hass.writes(LIMIT) == [] and hass.read(OLD) == 1500.0
        clock.t += PACING_PUT_BACK_RETRY_S
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=False,
                            hw_max_w=HW_MAX)) == "wrote"
        assert hass.read(OLD) == 5000.0 and hass.read(LIMIT) == 1500.0

    def test_observer_never_touches_the_old_entity(self):
        w, hass, store, _ = _moved()
        assert _run(w.apply(hass, LIMIT, 1500.0, observer=True,
                            hw_max_w=HW_MAX)) == "observer"
        assert hass.calls == [] and store.rec["entity_id"] == OLD


# ── the hand-backs on disable and removal ──────────────────────────────
class TestTheHandBacks:
    def test_a_disable_whose_put_back_fails_keeps_the_record(self, caplog):
        hass = _Hass({LIMIT: 1500})
        store = _Store({"entity_id": LIMIT, "restore_value": 5000.0,
                        "cap_w": 1500.0})
        hass.refuse = 1
        with caplog.at_level(logging.WARNING, logger=charge_pacing.__name__):
            said = _run(async_release_pacing(hass, (LIMIT, 5000.0, store),
                                             "disabled"))
        assert said is None, "said restored over a battery still capped"
        assert hass.calls[0][3] is True
        assert store.rec is not None and store.removes == 0
        assert "NOT put back" in caplog.text and "by hand" in caplog.text

    def test_a_disable_whose_put_back_lands_clears_the_record(self):
        hass = _Hass({LIMIT: 1500})
        store = _Store({"entity_id": LIMIT, "restore_value": 5000.0,
                        "cap_w": 1500.0})
        said = _run(async_release_pacing(hass, (LIMIT, 5000.0, store),
                                         "disabled"))
        assert said and "restored" in said
        assert hass.read() == 5000.0 and store.rec is None

    def test_the_removal_says_a_no(self, caplog, monkeypatch):
        import custom_components.solar_energy_management as sem
        hass = _Hass({LIMIT: 1500})
        hass.refuse = 1
        entry = SimpleNamespace(entry_id="e1497")
        sem._PENDING_PACING_RESTORE["e1497"] = (LIMIT, 5000.0, _Store())

        async def _nothing(hass, entry):
            return None
        monkeypatch.setattr(sem, "_async_take_sems_own_files", _nothing)
        with caplog.at_level(logging.INFO):
            _run(sem.async_remove_entry(hass, entry))
        assert hass.calls[0][3] is True, "the removal must wait for the answer"
        assert "NOT put back" in caplog.text
        assert "charge limit number.battery_max_charge_power restored" \
            not in caplog.text


# ── the coordinator and the card say it ────────────────────────────────
def _day():
    from datetime import datetime, timedelta
    t0 = datetime(2026, 9, 30, 8, 0)
    return [SimpleNamespace(
        start=t0 + timedelta(hours=i), end=t0 + timedelta(hours=i + 1),
        hours=1.0, soc_kwh=6.0, home_batt_kwh=0.0, solar_w=6800.0,
        cap_override_w=6000.0, grid_committed_w=0.0,
    ) for i in range(8)]


def _soc(pct):
    from custom_components.solar_energy_management.coordinator.types import (
        PowerReadings,
    )
    return PowerReadings(battery_soc=pct, battery_soc_unavailable=False,
                         battery_soc_known=True, battery_soc_stale_s=None)


@pytest.mark.asyncio
async def test_the_pacing_sensor_says_the_put_back_was_refused():
    from custom_components.solar_energy_management.coordinator.coordinator import (
        SEMCoordinator,
    )
    hass = _Hass({LIMIT: 5000})
    fake = SimpleNamespace(
        hass=hass, data={"battery_soc": 40.0}, battery_capacity_kwh=19.0,
        config={
            "battery_charge_pacing_enabled": True,
            "battery_charge_power_limit_entity": LIMIT,
            "battery_max_target_soc": 100.0,
            "inverter_ac_limit_w": 20000.0,
            "battery_max_charge_power_w": HW_MAX,
        },
        _planning_evidence={"forecast_trust_d1": 0.9},
        _observer_mode=False, _charge_pacing_writer=None,
        external_yielding=lambda key: False, _today_pacing_ledger=_day,
    )
    await SEMCoordinator._run_charge_pacing(fake, _soc(70.0))
    assert fake._charge_pacing_state["action"] == "wrote"
    cap = hass.read()
    assert cap < HW_MAX
    hass.refuse = 1
    await SEMCoordinator._run_charge_pacing(fake, _soc(25.0))
    state = fake._charge_pacing_state
    assert state["action"] == "release_refused", state
    assert "not put back" in state["reason"]
    assert state["cap_w"] == pytest.approx(cap), (
        "the cap still on the register is the one the battery runs at")


def test_the_card_names_a_refused_put_back_in_every_language():
    import json
    import pathlib
    # the row itself: dashboard/card/test/next-review-1118-r2.test.js
    root = pathlib.Path(charge_pacing.__file__).resolve().parent.parent
    tables = json.loads((root / "dashboard/translations.json").read_text(
        encoding="utf-8"))
    assert len(tables) == 16
    en = tables["en"]["pacing_release_refused"]
    for lang, table in tables.items():
        assert table.get("pacing_release_refused"), lang
        if lang != "en":
            assert table["pacing_release_refused"] != en, lang
    bundle = (root / "dashboard/card/dist/sem-cards.js").read_text(
        encoding="utf-8")
    assert "pacing_release_refused" in bundle, "the card bundle was not rebuilt"


# ── no put-back goes out unheard ───────────────────────────────────────
def _raw_calls(tree) -> dict:
    """``{function: [blocking keyword or None]}`` for every
    ``*.async_call(...)`` in a module."""
    out: dict = {}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "async_call"):
                out.setdefault(fn.name, []).append(node)
    return out


def _unheard(source: str) -> set:
    """Functions of the pacer that send a raw service call. Only ``_write``
    may: the cap is read back by ``_judge`` (#820). Every put-back goes
    through ``async_call_answered``."""
    return set(_raw_calls(ast.parse(source))) - {"_write"}


def test_no_put_back_goes_out_unheard():
    source = inspect.getsource(charge_pacing)
    assert _unheard(source) == set()
    names = {}
    for fn in ast.walk(ast.parse(source)):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names[fn.name] = {
                getattr(n.func, "id", None) for n in ast.walk(fn)
                if isinstance(n, ast.Call)}
    for fn in ("_put_back", "async_release_pacing"):
        assert "async_call_answered" in names[fn], fn


def test_the_check_can_fail():
    probe = (
        "async def _put_back(self, hass):\n"
        "    await hass.services.async_call('number', 'set_value', {},\n"
        "                                   blocking=False)\n")
    assert _unheard(probe) == {"_put_back"}


#: (#1497) The service calls of the package that do not wait for their
#: answer, outside ``battery_adapters`` (#1362 lists those). None is a
#: put-back: notifications, a Home Assistant restart the user asked for,
#: SEM's own service, the pacer's cap (read back by ``_judge``) and the
#: recorder purge. Shrink only.
NOT_ANSWERED = {
    "__init__.py::_delayed_restart": 1,
    "__init__.py::_maybe_emit_upgrade_notification": 1,
    "__init__.py::async_generate_dashboard_service": 3,
    "__init__.py::async_migrate_entry": 1,
    "__init__.py::async_setup_entry": 1,
    "button.py::async_press": 1,
    "coordinator/charge_pacing.py::_write": 1,
    "coordinator/notifications.py::_send_charger_notification": 1,
    "coordinator/notifications.py::_send_mobile_notification": 1,
    "coordinator/retention.py::run_purge": 1,
}
_SKIP = ("tests/", "scripts/", "tools/", "dashboard/", "docs/",
         "coordinator/battery_adapters/")


def _parents_and_owners(tree):
    """Each node's parent, and the innermost function it sits in."""
    parent, owner = {}, {}
    todo = [(tree, "<module>")]
    while todo:
        node, fn = todo.pop()
        for child in ast.iter_child_nodes(node):
            parent[id(child)] = node
            inner = (child.name if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn)
            owner[id(child)] = inner
            todo.append((child, inner))
    return parent, owner


def _unanswered_sites(files) -> Counter:
    """``{file::function: count}`` (the innermost function) of every service
    call that does not wait for its answer: an ``async_call`` whose
    ``blocking`` is not the constant True, one that is not awaited where it
    is made (a task, ``partial``), a reference kept in a name or taken with
    ``getattr``; the same for ``async_call_answered`` that is not awaited
    where it is made."""
    out: Counter = Counter()
    for rel, source in files:
        tree = ast.parse(source)
        parent, owner = _parents_and_owners(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value in ("async_call",
                                               "async_call_answered")):
                out[f"{rel}::{owner.get(id(node), '<module>')}"] += 1
                continue
            name = (node.attr if isinstance(node, ast.Attribute)
                    else node.id if isinstance(node, ast.Name) else None)
            if name not in ("async_call", "async_call_answered"):
                continue
            if not isinstance(getattr(node, "ctx", None), ast.Load):
                continue
            call = parent.get(id(node))
            up = parent.get(id(call))
            if (isinstance(up, ast.Call) and call in up.args
                    and getattr(up.func, "attr", getattr(up.func, "id", None))
                    == "wait_for"):
                up = parent.get(id(up))        # ``await asyncio.wait_for(…)``
            heard = (isinstance(call, ast.Call) and call.func is node
                     and isinstance(up, ast.Await))
            if heard and name == "async_call":
                blocking = [k.value for k in call.keywords
                            if k.arg == "blocking"]
                heard = bool(blocking and isinstance(blocking[0], ast.Constant)
                             and blocking[0].value is True)
            if not heard:
                out[f"{rel}::{owner.get(id(node), '<module>')}"] += 1
    return out


def _package_files():
    import pathlib
    root = pathlib.Path(charge_pacing.__file__).resolve().parent.parent
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(_SKIP) or "node_modules" in rel or "/." in rel:
            continue
        yield rel, path.read_text(encoding="utf-8")


def test_no_new_write_goes_out_unheard():
    """Counted per function, so a new call inside a listed one fails too."""
    found = _unanswered_sites(_package_files())
    grown = {k: v for k, v in found.items() if v > NOT_ANSWERED.get(k, 0)}
    assert not grown, (
        f"a service call that does not wait for its answer: {grown}. A "
        "put-back must go through utils.answered_call.async_call_answered "
        "(#1362, #1495, #1497).")
    gone = {k: v for k, v in NOT_ANSWERED.items() if found.get(k, 0) < v}
    assert not gone, f"gone, shrink the list: {gone}"


@pytest.mark.parametrize("body", [
    "    await hass.services.async_call('number', 'set_value', {})\n",
    "    await hass.services.async_call('n', 's', {}, blocking=flag)\n",
    "    hass.async_create_task(\n"
    "        hass.services.async_call('n', 's', {}, blocking=True))\n",
    "    call = hass.services.async_call\n"
    "    await call('n', 's', {}, blocking=True)\n",
    "    hass.async_create_task(async_call_answered(hass, 'n', 's', {}))\n",
    "    async def inner():\n"
    "        await hass.services.async_call('n', 's', {})\n"
    "    await inner()\n",
    "    await getattr(hass.services, 'async_call')('n', 's', {},\n"
    "                                                blocking=True)\n",
    "    await async_call('n', 's', {})\n",
], ids=["no_blocking", "blocking_variable", "task", "alias",
        "answered_as_task", "nested", "getattr", "bare_name"])
def test_the_package_check_can_fail(body):
    probe = [("coordinator/x.py", "async def restore(hass, flag):\n" + body)]
    found = set(_unanswered_sites(probe))
    assert found and found <= {"coordinator/x.py::restore",
                               "coordinator/x.py::inner"}, found
    if "inner" in body:
        assert found == {"coordinator/x.py::inner"}, "credited to the outer"


def test_a_second_unheard_call_in_a_listed_function_is_seen():
    probe = [("button.py",
              "async def async_press(hass):\n"
              "    await hass.services.async_call('a', 'b', {})\n"
              "    await hass.services.async_call('number', 'set_value', {})\n")]
    assert _unanswered_sites(probe)["button.py::async_press"] == 2


def test_the_package_check_passes_a_put_back_that_waits():
    probe = [("coordinator/x.py",
              "async def restore(hass):\n"
              "    await hass.services.async_call('n', 's', {}, blocking=True)\n"
              "    await async_call_answered(hass, 'n', 's', {})\n"
              "    await asyncio.wait_for(hass.services.async_call(\n"
              "        'n', 's', {}, blocking=True), 10)\n")]
    assert not _unanswered_sites(probe)


# ── a real Home Assistant ──────────────────────────────────────────────
_real = pytest.mark.skipif(ha_plugin.SPEC is None,
                           reason="no Home Assistant test plugin installed; CI runs these")


@_real
async def test_a_refused_put_back_in_a_real_home_assistant(sem_real_hass):
    """A template number whose write goes through a cloud service that says
    no once: the refusal reaches SEM, and the next try puts it back."""
    from homeassistant.setup import async_setup_component

    hass, refusals = sem_real_hass, {"n": 0}

    async def _cloud(call):
        if refusals["n"] > 0:
            refusals["n"] -= 1
            raise CloudError("rate limit")
        await hass.services.async_call(
            "input_number", "set_value",
            {"entity_id": "input_number.batt_limit",
             "value": call.data["value"]},
            blocking=True)

    hass.services.async_register("batt_cloud", "set_limit", _cloud)
    assert await async_setup_component(hass, "input_number", {"input_number": {
        "batt_limit": {"min": 0, "max": 5000, "step": 1, "initial": 5000}}})
    assert await async_setup_component(hass, "template", {"template": [{
        "number": [{
            "name": "Battery max charge power",
            "state": "{{ states('input_number.batt_limit') }}",
            "min": 0, "max": 5000, "step": 1,
            "set_value": {"action": "batt_cloud.set_limit",
                          "data": {"value": "{{ value }}"}},
        }]}]})
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 5000.0
    store, clock = _Store(), _Clock()
    w = _writer(store, clock)
    assert await w.apply(hass, LIMIT, 1500.0, observer=False,
                         hw_max_w=HW_MAX) == "wrote"
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 1500.0
    refusals["n"] = 1
    assert await w.apply(hass, LIMIT, None, observer=False,
                         hw_max_w=HW_MAX) == "release_refused"
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 1500.0
    assert store.rec is not None, "the refusal was lost"
    clock.t += PACING_PUT_BACK_RETRY_S
    assert await w.apply(hass, LIMIT, None, observer=False,
                         hw_max_w=HW_MAX) == "restored"
    await hass.async_block_till_done()
    assert float(hass.states.get(LIMIT).state) == 5000.0
    assert store.rec is None
