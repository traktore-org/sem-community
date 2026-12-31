"""Internal force-charge actuation per brand (#624).

Moved from ``coordinator/battery_charge_adapter.py``: these classes are
NOT a public adapter surface any more — they are the brand-specific
force-charge implementation composed by the ``BatteryControlAdapter``
subclasses in this package (see huawei.py / goodwe.py / generic.py).
No **production** module outside ``battery_adapters/`` may import them — that
is what the arch test in test_battery_charge_scheduler.py enforces, and it
scans production packages only. Tests import them directly on purpose.
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, cast

from homeassistant.core import HomeAssistant

from ...utils.answered_call import (
    AnotherWriteOut, AnswerLate, async_call_answered, late_answer, write_out)
from ...utils.log_gate import log_on_change
from .charge_record import ForcedChargeRecord
from .charge_select import (
    AWAY_FOR_S, SHOW_WITHIN_S, PutBackWait, charge_option, permit_switch,
    read_select, select_setup)
from ...utils.select_option import listed_option, unlisted_options
from .charge_target import ChargeTargetHold
from ..units import finite_float

_LOGGER = logging.getLogger(__name__)


class ChargeCommandStatus(Enum):
    """Status of a forced charge command."""

    IDLE = "idle"
    CHARGING = "charging"
    TARGET_REACHED = "target_reached"
    FAILED = "failed"
    UNSUPPORTED = "unsupported"


@dataclass
class ChargeCommand:
    """Parameters for a forced grid-to-battery charge command."""

    target_soc: float  # 0-100%
    max_power_w: float  # Max charge power in watts
    duration_minutes: int = 480  # Safety timeout (default 8h)


@dataclass
class ChargeStatus:
    """Current status of the battery charge adapter."""

    status: ChargeCommandStatus
    current_soc: float = 0.0
    target_soc: float = 0.0
    charge_power_w: float = 0.0
    message: str = ""


def _nothing_to_stop(why: str) -> ChargeStatus:
    """A stop with nothing to stop is DONE, not FAILED (#1005).

    Every ``stop_forced_charge`` below needs the actuator that its own
    ``start_forced_charge`` refuses to run without. When that actuator is not
    configured, no forced charge can be running, so the stop has nothing to
    send and is already complete.

    Reporting FAILED instead is what @RienduPre hit on 2× Sessy: the caller
    (``command_stop_force_charge``) treats FAILED as "transient — retry next
    cycle" and deliberately does NOT record the intent, which is the very
    thing the #757 flood guard reads. A fault that can never clear then turns
    honest retry into an endless one: the whole stop path ran on every cycle
    for 28 h — the #523 zero-write to the battery setpoint (refused by the
    device, so it spent the #840 strikes that withdraw battery-to-grid) and
    the strategy write back to self-consumption. A retry policy written for a
    dropped Modbus write was answering a config gap.

    So: a permanent, knowable "there is nothing to do" is IDLE and sends
    nothing. Only a real refusal by real hardware is FAILED.
    """
    return ChargeStatus(
        status=ChargeCommandStatus.IDLE,
        message=f"Nothing to stop — {why}",
    )


def _said(exc: BaseException) -> str:
    """(#1362) An error's words; a timeout has none, so its name."""
    return str(exc) or type(exc).__name__


def _say_nothing_to_stop(adapter: Any, why: str) -> ChargeStatus:
    """:func:`_nothing_to_stop`, said once per adapter.

    ``ChargeStatus.message`` is only ever surfaced on the FAILED branch, so
    without this the fix trades a false diagnostic line for no line at all
    and a battery with no force-charge actuator looks like a healthy one
    (found in review). Once, at INFO: it is a standing config fact, not an
    event (#762).
    """
    if not getattr(adapter, "_nothing_to_stop_said", False):
        adapter._nothing_to_stop_said = True
        _LOGGER.info(
            "Battery: asked to stop a forced charge, but %s — nothing can be "
            "forcing, so nothing is sent (#1005)", why,
        )
    return _nothing_to_stop(why)


class BatteryChargeAdapter(ABC):
    """Abstract base class for inverter-specific forced charge control."""

    #: (#1281) the record, read whole, does not name this battery
    not_started_by_sem: bool = False

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config = config
        self._active = False
        self._target_soc: float = 0.0
        #: (#1180) the charge-target number as SEM found it. The coordinator
        #: hands every battery the entry's one hold; a stand-in gets its own.
        hold = config.get("charge_target_hold")
        self.target_hold = (
            hold if isinstance(hold, ChargeTargetHold)
            else ChargeTargetHold(
                hass, configured=(config.get("battery_target_soc_entity", ""),)))
        #: (#1181) the forced charges SEM started, across a restart. The
        #: coordinator hands every battery the entry's one record.
        record = config.get("forced_charge_record")
        self.charge_record = (record if isinstance(record, ForcedChargeRecord)
                              else ForcedChargeRecord())

    # ── (#1362) a stop whose call failed waits before the next try ────
    #: the first wait after a stop's call failed; it doubles per failure up
    #: to ``STOP_RETRY_MAX_S``. A stop is never given up (#757), but a cloud
    #: that rate-limits is not asked on every cycle (class 108).
    STOP_RETRY_S = 60.0
    STOP_RETRY_MAX_S = 15 * 60.0
    _stop_fails: int = 0
    _stop_failed_at: "float | None" = None
    _stop_failed_why: str = ""

    def _stop_waits(self) -> "ChargeStatus | None":
        """FAILED with the last reason while the wait after a failed stop
        call runs; None when a stop may go out."""
        if not self._stop_fails or self._stop_failed_at is None:
            return None
        wait = min(self.STOP_RETRY_S * 2 ** (self._stop_fails - 1),
                   self.STOP_RETRY_MAX_S)
        if time.monotonic() - self._stop_failed_at < wait:
            return ChargeStatus(status=ChargeCommandStatus.FAILED,
                                message=self._stop_failed_why)
        return None

    def _stop_call_failed(self, why: str) -> None:
        self._stop_fails += 1
        self._stop_failed_at = time.monotonic()
        self._stop_failed_why = why

    def _stop_call_ok(self) -> None:
        self._stop_fails, self._stop_failed_at, self._stop_failed_why = 0, None, ""

    # ── (#1516) a start whose call the integration refused waits too ──
    START_RETRY_S = STOP_RETRY_S
    START_RETRY_MAX_S = STOP_RETRY_MAX_S
    _start_fails: int = 0
    _start_failed_at: "float | None" = None
    _start_failed_why: str = ""

    def _start_call_waits(self) -> "ChargeStatus | None":
        """The wait after a start the integration refused (60 s, doubling to
        15 min, as a stop's): FAILED with its reason, or CHARGING while a
        charge SEM started still reads on (its next send just waits). None
        when a start may go out."""
        if not self._start_fails or self._start_failed_at is None:
            return None
        wait = min(self.START_RETRY_S * 2 ** min(self._start_fails - 1, 10),
                   self.START_RETRY_MAX_S)
        if time.monotonic() - self._start_failed_at >= wait:
            return None
        if self._active and self.actuator_charging() is True:
            return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                                target_soc=self._target_soc,
                                message=self._start_failed_why)
        return ChargeStatus(status=ChargeCommandStatus.FAILED,
                            message=self._start_failed_why)

    def _start_call_failed(self, why: str) -> None:
        self._start_fails += 1
        self._start_failed_at = time.monotonic()
        self._start_failed_why = f"{why} — SEM tries again"
        self._start_owed = not self._active
        self._start_late = False

    def _start_call_ok(self) -> None:
        self._start_fails, self._start_failed_at = 0, None
        self._start_failed_why = ""
        self._start_owed = False
        self._start_late = False

    #: (#1516, review 2) the last switch, GoodWe or Huawei start had no
    #: answer in time and went on
    _start_late: bool = False

    async def _late_start_no(self, key: str) -> "ChargeStatus | None":
        """(#1516, review 2) The last start had no answer in time and has
        answered since. Taken (``late_answer``), or the actuator reads the
        charge: it counts as sent. Refused, or not known while the actuator
        reads no charge: a cloud's "no". No charge counts, the stop still
        looks (``owes_stop``), and the next try waits as after a "no" in
        time. Before, the next cycle sent it again at once, late again, and
        SEM read a charge that did not run. None: nothing to say."""
        if not self._start_late or write_out(self.hass, key):
            return None
        charging = self.actuator_charging()
        taken = late_answer(self.hass, key)
        if charging is True or taken is True:
            self._start_late = False
            return None
        if charging is None and taken is None:
            return None                     # not known: the next send asks
        self._active, self._target_soc = False, 0.0
        await self._release_target()        # (review 3) as a "no" in time
        self._start_call_failed("the start's late answer left no charge")
        return ChargeStatus(status=ChargeCommandStatus.FAILED,
                            message=self._start_failed_why)

    #: (#1516, review 2) the wait after the charge target of a switch or
    #: GoodWe start said no; None when its next write may go out
    _target_wait: "PutBackWait | None" = None
    #: (review 3) the value the number refused: another value goes out
    _target_refused: "int | None" = None

    def _target_waits(self, value: float) -> bool:
        wait = self._target_wait
        return (wait is not None and not wait.due(time.monotonic())
                and self._target_refused == int(value))

    def _target_no(self, entity: str, value: float, why: str) -> None:
        if self._target_refused != int(value):
            self._target_wait = None        # (review 3) a new value: 60 s
        wait = self._target_wait if self._target_wait is not None else PutBackWait()
        secs = wait.failed(time.monotonic())
        self._target_wait, self._target_refused = wait, int(value)
        log_on_change(_LOGGER, f"charge_target_no:{entity}", logging.WARNING,
                      "Battery: %s did not take the charge target %s: %s — "
                      "the charge runs to SEM's own target, and SEM tries "
                      "again in %.0f s (#1516)", entity, int(value), why, secs)

    def _stop_write_out(self, *entities: str) -> "ChargeStatus | None":
        """(#1516) A stop while SEM's start write has had no answer: FAILED,
        and not counted as a failed stop. Sent now, it would be refused
        (``AnotherWriteOut``), or the start would land after it."""
        for entity in entities:
            if entity and write_out(self.hass, entity):
                return ChargeStatus(status=ChargeCommandStatus.FAILED,
                                    message=f"SEM's write to {entity} has had "
                                    "no answer yet — the stop waits for it")
        return None

    async def _write_own_target(self, entity: str, value: float) -> None:
        """(#1516) The charge target of a switch or GoodWe start. A "no" is
        said and the start goes on: the scheduler stops the charge at its
        own target (the #1180 rule for a value that cannot be written), and
        the value SEM may have set goes back after the block.

        (review 2) After a "no" the next write waits 60 s, doubling to 15
        min: a number that refuses every value (one out of its range) was
        written, and its record saved three times, on every cycle. Under a
        charge that runs the hold stays: the stop puts it back at once."""
        if self._target_waits(value):
            return
        try:
            await self.target_hold.write(entity, int(value))
        except AnotherWriteOut:
            return                  # an earlier write answers first: unchanged
        except Exception as exc:  # noqa: BLE001
            self._target_no(entity, value, _said(exc))
            if not (self._active and self.actuator_charging() is True):
                await self._release_target()
            return
        self._target_wait = None

    async def _shows_own_charge(self, target: str, value: float) -> bool:
        """(#1516) SEM's own charge of this lifetime runs and shows: the
        actuator reads it and the target reads SEM's value. Then nothing is
        written again; each write now waits for its answer, and this start
        is asked on every cycle. Not after a stop (``_active`` is False): a
        cloud read can still show SEM's last values then."""
        if not self._active or self._start_fails or self.actuator_charging() is not True:
            return False
        if not target:
            return True
        try:
            # (review 2) a late write is read once it has answered: else
            # each late answer that landed sent both writes again
            if await self.target_hold.late_refused(target):
                self._target_no(target, value, "it does not show SEM's value "
                                "after the write answered late")
            if self._target_waits(value):
                return True         # the charge runs; the target waits
            return await self.target_hold.shows(target, value)
        except Exception:  # noqa: BLE001 — a read never costs a cycle
            return False

    def _start_write_out(self, *entities: str) -> "ChargeStatus | None":
        """(#1516) SEM's last write to one of ``entities`` has had no answer
        yet: nothing goes out over it, and nothing is decided from a read.
        CHARGING while SEM counts a charge, else FAILED. None: none is out."""
        for entity in entities:
            if entity and write_out(self.hass, entity):
                return ChargeStatus(
                    status=(ChargeCommandStatus.CHARGING if self._active
                            else ChargeCommandStatus.FAILED),
                    target_soc=self._target_soc,
                    message=f"SEM's write to {entity} has had no answer yet")
        return None

    @property
    def is_active(self) -> bool:
        """Whether a forced charge session is currently active."""
        return self._active

    @property
    def start_given_up(self) -> bool:
        """(#1362) This block's charge was given up: no write goes out for
        it until the block ends. The base has no give-up."""
        return False

    #: (#1516) a start call the integration refused: a cloud's timeout is
    #: no proof it did nothing, so the stop (and the unload) still look
    _start_owed: bool = False

    @property
    def owes_stop(self) -> bool:
        """(#1362) No charge runs, but a start SEM sent may still have
        landed: the stop (and the unload) must look. (#1516) The base owes
        one after a start call that raised."""
        return self._start_owed

    async def start_blocked(self) -> "str | None":
        """(#1362) Why no start can go out now, whatever the mode select
        shows, or None. Reads only. The base can always try."""
        return None

    def charge_actuator(self) -> str:
        """(#1181) The entity this brand's start turns on and only its stop
        turns back, kept in the record — ``""`` when it has none."""
        return ""

    def _charging_state(self, state: str) -> bool:
        """(#1181) Does the actuator's state say a forced charge runs?"""
        return False

    def actuator_charging(self) -> "bool | None":
        """(#1181) True: the actuator reads a forced charge. False: it reads
        one of its other states. None: it cannot be read yet."""
        actuator = self.charge_actuator()
        try:
            st = self.hass.states.get(actuator) if actuator else None
        except Exception:  # noqa: BLE001
            st = None
        state = getattr(st, "state", None) if st is not None else None
        if not isinstance(state, str) or state in ("", "unknown", "unavailable"):
            return None
        return self._charging_state(state)

    def _battery(self) -> str:
        return str(self.config.get("battery_id", "") or "")

    async def adopt_running(self) -> bool:
        """(#1181) True when a charge SEM started for this battery is found
        still on, now: the record names this battery for the actuator, and
        the actuator still reads a charge. Such a charge is active from now on,
        so Off, the unload hand-back and the next decision stop it.

        Until the actuator can be read nothing is adopted, and this is asked
        again on the next cycle: a stop sent to an entity HA has not loaded
        yet is dropped without a word, and the name with it. An actuator
        that reads no charge drops the name: the charge has ended. Reads
        only, except that drop. Never raises."""
        if self._active or getattr(self, "_adoption_settled", False):
            return False                        # True only when adopted now
        actuator = self.charge_actuator()
        if not actuator:
            self._adoption_settled = True
            return False
        try:
            if not await self.charge_record.running(actuator, self._battery()):
                self._adoption_settled = True
                # (#1281) a record read whole that does not name this
                # battery: no charge on its actuator is SEM's to stop.
                self.not_started_by_sem = bool(
                    getattr(self.charge_record, "trusted", False))
                return False
            charging = self.actuator_charging()
            if charging is None:
                return False                    # not readable yet: next cycle
            if not charging and not await self._may_drop_stopped(actuator):
                return False                    # (#1377) the restore's first
            self._adoption_settled = True
            if not charging:
                await self.charge_record.stopped(actuator)
                return False
        except Exception:  # noqa: BLE001 — a record never costs a cycle
            _LOGGER.debug("forced charge record not read", exc_info=True)
            return False
        self._active = True
        _LOGGER.info("Battery: %s is still on from a forced charge SEM "
                     "started — SEM stops it unless the plan still wants it "
                     "(#1181)", actuator)
        return True

    async def _may_drop_stopped(self, actuator: str) -> bool:
        """(#1377) May adoption drop the name of an actuator that reads no
        charge? A brand that sends something first says no."""
        return True

    async def note_kind(self, is_hold: bool) -> None:
        """(#1465) The charge that landed is the keep-full hold or another
        charge: saved with this battery's names, for the next lifetime."""
        await self.charge_record.note_kind(self._battery(), is_hold)

    async def kind_of(self) -> "bool | None":
        """(#1465) The kind saved for this battery's charge, or None."""
        return await self.charge_record.kind_of(self._battery())

    async def _note_stopped(self, readable: bool = True) -> None:
        """(#1181) The actuator is back: it leaves the record. Not when it
        could not be read before the stop: HA drops a call to an entity it
        has not loaded without a word. The name then stays, and adoption
        asks again until the actuator reads (review)."""
        if not readable:
            self._adoption_settled = False
            return
        try:
            await self.charge_record.stopped(self.charge_actuator())
        except Exception:  # noqa: BLE001 — the stop has landed regardless
            _LOGGER.warning("Battery: SEM could not drop %s from its record "
                            "of forced charges (#1181)",
                            self.charge_actuator(), exc_info=True)

    async def _note_failed_start(self) -> None:
        """(#1181) A start that raised: the name stays only while the
        actuator reads a charge — the write may have landed anyway. One
        that reads no charge is not SEM's to stop later."""
        if self.actuator_charging() is False:
            await self._note_stopped()

    async def _note_started(self, prior: "str | None" = None,
                            option: "str | None" = None
                            ) -> "ChargeStatus | None":
        """(#1181) Before the start's write: the actuator goes in the
        record. A FAILED status when it could not: no start goes out.
        ``prior`` (#1346): the option a select shows before SEM's start."""
        try:
            saved = await self.charge_record.started(
                self.charge_actuator(), self._battery(), prior=prior,
                option=option)
        except Exception:  # noqa: BLE001
            saved = False
        if saved:
            return None
        return ChargeStatus(
            status=ChargeCommandStatus.FAILED,
            message="SEM could not save its record of the charge (#1181)",
        )

    async def _put_target_back(self) -> None:
        """(#1180) The stop's last step: the charge-target number back to
        the value SEM found. One that has not landed is checked and sent
        again on later cycles — the stop itself has landed, so it is not
        sent again for it. Never raises."""
        try:
            await self.target_hold.put_back(
                self.config.get("battery_target_soc_entity", ""))
        except Exception:  # noqa: BLE001 — the stop has landed regardless
            _LOGGER.warning("Battery: putting the charge target back failed "
                            "(#1180)", exc_info=True)

    async def _release_target(self) -> None:
        """(#1180) A start that failed after the target went out: nothing
        stops a charge that never started, so the value goes back on the
        next cycle without a forced charge. Never raises."""
        try:
            await self.target_hold.release(
                self.config.get("battery_target_soc_entity", ""))
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Battery: releasing the charge target failed "
                            "(#1180)", exc_info=True)

    @abstractmethod
    async def start_forced_charge(self, command: ChargeCommand) -> ChargeStatus:
        """Start forced grid-to-battery charging.

        Returns status indicating success or failure.
        """

    @abstractmethod
    async def stop_forced_charge(self) -> ChargeStatus:
        """Stop forced charging and restore normal operation."""

    @abstractmethod
    async def get_status(self) -> ChargeStatus:
        """Get current charge status (SOC, power, active state)."""

    # ``should_stop(current_soc)`` lived here until #659. Nothing called it.
    # The live target-reached decision is the scheduler's, made against the
    # coordinator's SOC reading (``battery_charge_scheduler.py``, "Already at
    # target SOC"). This was a second statement of the same rule, on an object
    # the scheduler doesn't consult, kept alive only by its own unit tests.
    #
    # NOTE for the next sweep: ``get_status()`` below is in the same position
    # — abstract, implemented three times, zero production callers, and it
    # computes TARGET_REACHED that nobody reads. It is out of #659's scope
    # (still UNTRIAGED in tests/test_653_orphan_methods.py) but it is the same
    # finding, not a live consumer of these fields.


class EndedWait:
    """(#1579) When SEM sends again a forcible op the battery ended.

    The battery's own reading said it no longer runs SEM's op: a stop in the
    app, an inverter restart, or its own charge or discharge limit. The
    first send after that goes out at once. Each next end waits 60 s, then
    twice as long each time, up to 15 min: a battery that ends the op as soon
    as it gets it (at its own limit) is not sent it on every cycle. The count
    starts again once a stop or a sale goes to the device."""

    FIRST_S = 60.0
    MAX_S = 900.0

    def __init__(self) -> None:
        self.ends = 0
        self.at: "float | None" = None

    def ended(self, now: float) -> float:
        """One more end, at ``now``; returns the wait before the next send."""
        self.ends += 1
        self.at = now
        return self.wait_s()

    def wait_s(self) -> float:
        if self.ends <= 1:
            return 0.0
        return float(min(self.FIRST_S * 2 ** min(self.ends - 2, 10), self.MAX_S))

    def left_s(self, now: float) -> float:
        if self.at is None:
            return 0.0
        return max(0.0, self.at + self.wait_s() - now)

    def reset(self) -> None:
        self.ends, self.at = 0, None


class HuaweiChargeAdapter(BatteryChargeAdapter):
    """Huawei SUN2000 + LUNA2000 forced charge via huawei_solar integration.

    Uses the `huawei_solar.forcible_charge_soc` service which sets:
    - Target SOC (12-100 %)
    - Charge power (at most the battery's own maximum, checked by the service)
    It runs until the target or a stop: the SOC service has no duration.
    """

    #: (#1509, class 26) Where the battery device comes from. Nothing in
    #: setup writes ``inverter_device_id``: ``HuaweiBatteryAdapter`` finds
    #: the device in the registry and hands its own lookup here, so the
    #: charge, its stop and the sale take one device. Built alone (no
    #: owner), the part reads its settings.
    device_lookup: "Callable[[], str] | None" = None

    def device_id(self) -> str:
        """The battery device the forcible services take; "" = none."""
        lookup = self.device_lookup
        if lookup is None:
            return str(self.config.get("inverter_device_id", "") or "")
        try:
            return str(lookup() or "")
        except Exception:  # noqa: BLE001 — an owner that cannot say: none
            return ""

    #: (#1509) the target range ``forcible_charge_soc`` takes (its schema)
    SOC_RANGE = (12, 100)
    #: (#1509) a standing charge is not sent again for a smaller change
    RESEND_W = 100.0
    #: (#1509) the (target %, power W) of SEM's last send
    _sent: "tuple[int, int] | None" = None
    #: (#1579) when SEM's last charge went out (wall clock, s)
    _sent_at: "float | None" = None

    #: (#1579, class 97) What the battery device itself runs now, by its own
    #: "Forcible charge" sensor. The owner hands its reader here: it takes a
    #: wall-clock time and answers ``"charge"``, ``"discharge"``,
    #: ``"stopped"``, or None (no sensor, not readable, or not read again
    #: since that time). Built alone: None, and the charge is judged by
    #: SEM's own sends, as before.
    status_lookup: "Callable[[float | None], str | None] | None" = None
    #: (#1579, class 161) the record the packs on one device share (the
    #: owner's); None: this pack's own sends only
    device_record: "Callable[[], dict[str, Any] | None] | None" = None
    #: (#1579) set when the battery ended SEM's charge; the owner reads it
    ended_outside: bool = False
    _ends: "EndedWait | None" = None

    def _end_wait(self) -> EndedWait:
        if self._ends is None:
            self._ends = EndedWait()
        return self._ends

    def _reads(self, since: "float | None") -> "str | None":
        lookup = self.status_lookup
        if lookup is None:
            return None
        try:
            return lookup(since)
        except Exception:  # noqa: BLE001 — a read never costs a cycle
            return None

    def actuator_charging(self) -> "bool | None":
        """(#1579) The battery device's own reading: True, it runs a forced
        charge; False, it runs none (stopped, or a sale); None: SEM cannot
        tell. A reading from before SEM's last send says nothing."""
        reads = self._reads(self._sent_at)
        return None if reads is None else reads == "charge"

    def _stands(self, target: int, power: int) -> bool:
        """(#1509) SEM's charge runs with these numbers: nothing to send. A
        re-send writes four registers on every cycle, which the LUNA2000
        does not take (the sale's rule, #523). (#1579) The battery's own
        reading ends it first (``_ended_outside``)."""
        sent = self._sent
        return (self._active and not self._start_late and not self._start_fails
                and sent is not None and sent[0] == target
                and abs(sent[1] - power) < self.RESEND_W)

    def _ended_outside(self, device_id: str) -> "ChargeStatus | None":
        """(#1579, class 97) SEM counts a charge, and the battery says it
        runs none: it was stopped outside SEM (the app, an inverter restart,
        its own charge limit). Before, SEM's own send was the only proof, so
        SEM showed "charging" until the block ended and sent nothing. Now
        SEM's record goes, and the start goes out again (``EndedWait``).
        FAILED while that wait runs; None when a start may go out."""
        wait = self._end_wait()
        now = time.monotonic()
        if (self._active and not self._start_late
                and self.actuator_charging() is False):
            self._active, self._target_soc, self._sent = False, 0.0, None
            self.ended_outside = True
            secs = wait.ended(now)
            _LOGGER.log(
                logging.WARNING if wait.ends == 1 else logging.DEBUG,
                "Huawei battery %s shows no forcible charge, though SEM sent "
                "one (stopped in the app, an inverter restart, or its own "
                "charge limit) — SEM sends it again in %.0f s (#1579)",
                device_id, secs)
        if wait.left_s(now) > 0:
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=("the battery ended SEM's charge — SEM sends it again "
                         f"in {wait.wait_s():.0f} s"))
        return None

    def _device_rec(self) -> "dict[str, Any] | None":
        lookup = self.device_record
        if lookup is None:
            return None
        try:
            rec = lookup()
        except Exception:  # noqa: BLE001 — no record: this pack's own
            return None
        return rec if isinstance(rec, dict) else None

    def _take_device_charge(self, target: int, power: int, soc: float) -> None:
        """(#1579, class 161) Packs on one device share one charge. Another
        pack sent these numbers to the device, and the device shows a charge
        since: this pack counts it as its own, and sends nothing. Before,
        each pack sent the same charge, two writes back to back. (review)
        Also for a pack whose own charge has other numbers: the plan's power
        moved, and the other pack sent the new numbers first."""
        if self._stands(target, power):
            return
        rec = self._device_rec()
        held = rec.get("charge") if rec is not None else None
        if (not isinstance(held, tuple) or len(held) != 3
                or held[0] != target or abs(held[1] - power) >= self.RESEND_W):
            return
        if self._reads(held[2]) != "charge":
            return
        self._active, self._target_soc = True, soc
        self._sent, self._sent_at = (held[0], held[1]), held[2]

    def _note_device_charge(self, target: int, power: int, at: float) -> None:
        rec = self._device_rec()
        if rec is not None:
            rec["charge"] = (target, power, at)

    def forget_sent(self) -> None:
        """(#1509 review) Another command reached the device (a sale, a
        stop): SEM's last charge no longer runs, so the next one goes out."""
        self._active, self._target_soc, self._sent = False, 0.0, None
        self._start_late = False
        self._end_wait().reset()                    # (#1579) a new block

    async def start_forced_charge(self, command: ChargeCommand) -> ChargeStatus:
        """Start forced charge via huawei_solar.forcible_charge_soc."""
        device_id = self.device_id()
        if not device_id:
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message="no Huawei battery device found (inverter_device_id)",
            )
        # (#1509) only the fields the service lists: it refuses any other
        # (a ``duration`` was sent, and it belongs to ``forcible_charge``)
        lo, hi = self.SOC_RANGE
        target = min(hi, max(lo, int(command.target_soc)))
        power = max(0, int(command.max_power_w))

        waits = (self._start_write_out(device_id)
                 or await self._late_start_no(device_id)   # (review 2)
                 or self._start_call_waits())
        if waits is not None:                       # (#1516)
            return waits
        ended = self._ended_outside(device_id)      # (#1579)
        if ended is not None:
            return ended
        self._take_device_charge(target, power, command.target_soc)  # (#1579)
        if self._stands(target, power):
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING,
                target_soc=self._target_soc,
                charge_power_w=float(self._sent[1]) if self._sent else 0.0,
                message="Forced charge active",
            )
        # (#1579) before the call: huawei_solar reads the device again inside
        # it, so a reading taken after this time is the device's answer
        sent_at = time.time()
        try:
            # (#1516) it waits for the answer: a "no" reaches the except
            await async_call_answered(
                self.hass,
                "huawei_solar",
                "forcible_charge_soc",
                {"device_id": device_id, "target_soc": target, "power": power},
            )
            self._start_call_ok()
            self._active = True
            self._target_soc = command.target_soc
            self._sent, self._sent_at = (target, power), sent_at
            self._note_device_charge(target, power, sent_at)   # (#1579)
            _LOGGER.info(
                "Huawei forced charge started: target=%d%%, power=%dW",
                target, power,
            )
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING,
                target_soc=command.target_soc,
                charge_power_w=float(power),
                message="Forced charge active",
            )
        except AnswerLate:
            # (#1516) the write goes on and may land: SEM's, as before
            self._active, self._target_soc = True, command.target_soc
            self._sent, self._sent_at = (target, power), sent_at
            self._start_late = True                 # (review 2) read later
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING,
                target_soc=command.target_soc,
                message="Forced charge sent — no answer yet")
        except Exception as exc:
            _LOGGER.error("Failed to start Huawei forced charge: %s", _said(exc))
            self._start_call_failed(f"Service call failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Service call failed: {_said(exc)}",
            )

    async def stop_forced_charge(self) -> ChargeStatus:
        """Stop forced charge via huawei_solar.stop_forcible_charge.

        Deliberately unconditional (no ``_active`` short-circuit): after a
        restart the in-memory ``_active`` is False while the inverter may still
        be force-charging (an orphan from the prior lifetime), so the first
        stop MUST reach the hardware. The #757 per-cycle flood is closed one
        layer up, at ``command_stop_force_charge``'s ``_last_intent`` guard —
        which only ever calls this once, on the transition.

        (#1005) ``start_forced_charge`` needs the device id and refuses
        without it, so with no device id this adapter never started a charge
        and has nothing to stop. A forcible DISCHARGE is stopped one layer up,
        by ``_stop_forcible`` / ``_issue_stop``'s number-entity path. FAILED
        here was retried every cycle for the life of the install and left
        "stop_forced_charge failed" standing in diagnostics as the last word.

        (#1509) The device comes from ``device_id()``: the one the owner
        found, the same one the start used. Before, this part read only its
        settings, which no install has, so no Huawei grid charge ever ran.
        The grid charge stays the user's choice: the scheduler plans none
        unless it is switched on (``battery_charge_scheduler_enabled``).
        """
        device_id = self.device_id()
        if not device_id:
            self._active = False
            self._target_soc = 0.0
            return _say_nothing_to_stop(
                self, "no Huawei battery device found")

        waits = self._stop_write_out(device_id) or self._stop_waits()
        if waits is not None:                       # (#1362, #1516)
            return waits
        try:
            # (#1362) a stop waits for its answer: a "no" must reach the
            # except below, not only Home Assistant's log
            await async_call_answered(
                self.hass,
                "huawei_solar",
                "stop_forcible_charge",
                {"device_id": device_id},
            )
            self._stop_call_ok()
            self._start_call_ok()                   # (#1516)
            self._target_wait = None                # (review 2) a new block
            self._active = False
            self._target_soc = 0.0
            self._end_wait().reset()                # (#1579) a new block
            _LOGGER.info("Huawei forced charge stopped")
            return ChargeStatus(
                status=ChargeCommandStatus.IDLE,
                message="Forced charge stopped",
            )
        except Exception as exc:
            _LOGGER.error("Failed to stop Huawei forced charge: %s", _said(exc))
            self._stop_call_failed(f"Stop failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Stop failed: {_said(exc)}",
            )

    async def get_status(self) -> ChargeStatus:
        """Read current SOC from battery entity."""
        soc_entity = self.config.get("battery_soc_entity", "")
        if not soc_entity:
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING if self._active else ChargeCommandStatus.IDLE,
                message="No SOC entity configured",
            )

        state = self.hass.states.get(soc_entity)
        current_soc = 0.0
        if state and state.state not in ("unknown", "unavailable"):
            try:
                current_soc = finite_float(state.state)
            except (ValueError, TypeError):
                pass

        if self._active and current_soc >= self._target_soc:
            return ChargeStatus(
                status=ChargeCommandStatus.TARGET_REACHED,
                current_soc=current_soc,
                target_soc=self._target_soc,
                message=f"Target SOC {self._target_soc}% reached",
            )

        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING if self._active else ChargeCommandStatus.IDLE,
            current_soc=current_soc,
            target_soc=self._target_soc,
        )


class GoodWeChargeAdapter(BatteryChargeAdapter):
    """GoodWe inverter forced charge via work mode entity.

    GoodWe uses a select entity to switch between work modes.
    Forced charge = "Eco Charge" or "General" mode with SOC target.
    """

    def charge_actuator(self) -> str:
        return str(self.config.get("inverter_work_mode_entity", "") or "")

    def _charging_state(self, state: str) -> bool:
        return state == "Eco Charge"

    def _mode_unlisted(self, entity: str, mode: str) -> ChargeStatus | None:
        """(#1544) FAILED when the select does not list ``mode`` as SEM
        writes it: Home Assistant refuses it on every try, so nothing is
        sent. None: it may go out, or nobody can say."""
        options = unlisted_options(self.hass, entity, mode, exact=True)
        if options is None:
            return None
        why = (f"{entity} does not list '{mode}' "
               f"(it lists: {', '.join(options)})")
        log_on_change(_LOGGER, f"work_mode_unlisted:{entity}:{mode}",
                      logging.WARNING, "Battery: %s — not sent (#1544)", why)
        return ChargeStatus(status=ChargeCommandStatus.FAILED, message=why)

    async def start_forced_charge(self, command: ChargeCommand) -> ChargeStatus:
        """Start forced charge by setting work mode and SOC target."""
        work_mode_entity = self.config.get("inverter_work_mode_entity", "")
        soc_target_entity = self.config.get("battery_target_soc_entity", "")

        if not work_mode_entity:
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message="No inverter_work_mode_entity configured",
            )
        unlisted = self._mode_unlisted(work_mode_entity, "Eco Charge")
        if unlisted is not None:                    # (#1544)
            return unlisted
        waits = (self._start_write_out(work_mode_entity, soc_target_entity)
                 or await self._late_start_no(work_mode_entity)   # (review 2)
                 or self._start_call_waits())        # (#1516)
        if waits is not None:
            return waits
        if await self._shows_own_charge(       # (#1516; review 2: the int
                soc_target_entity, int(command.target_soc)):   # it wrote)
            self._target_soc = command.target_soc
            return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                                target_soc=command.target_soc,
                                message="Eco Charge mode active")
        unsaved = await self._note_started()     # (#1181)
        if unsaved is not None:
            return unsaved

        try:
            if soc_target_entity:
                # (#1180) saved first, put back on the stop
                await self._write_own_target(
                    soc_target_entity, command.target_soc)

            # (#1516) it waits for the answer: a "no" reaches the except
            await async_call_answered(
                self.hass,
                "select",
                "select_option",
                {"entity_id": work_mode_entity, "option": "Eco Charge"},
            )
        except AnswerLate:
            # (#1516) the write goes on and may land: SEM's (the record
            # stays). (review 2) Its answer is read once it has come
            # (``_late_start_no``)
            self._active, self._target_soc = True, command.target_soc
            self._start_late = True
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING,
                target_soc=command.target_soc,
                message="Eco Charge sent — no answer yet")
        except Exception as exc:
            _LOGGER.error("Failed to start GoodWe forced charge: %s", _said(exc))
            if not (self._active and self.actuator_charging() is True):
                # (#1516) a "no" on a re-send under a charge that runs keeps
                # the target held: the stop puts it back at once
                await self._release_target()
            await self._note_failed_start()      # (#1181)
            self._start_call_failed(f"Service call failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Service call failed: {_said(exc)}",
            )
        self._start_call_ok()
        self._active = True
        self._target_soc = command.target_soc
        _LOGGER.info("GoodWe forced charge started: target=%d%%", command.target_soc)
        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING,
            target_soc=command.target_soc,
            message="Eco Charge mode active",
        )

    async def stop_forced_charge(self) -> ChargeStatus:
        """Restore normal work mode.

        Unconditional by design — this restore is GoodWe's only boot-orphan
        clear (no persistent snapshot, no status-sensor reconcile), so after a
        restart it must fire even though the in-memory ``_active`` is False.
        The #757 per-cycle flood is closed by the ``_last_intent`` guard in
        ``command_stop_force_charge``, which calls this only on the transition.

        Unconditional in ``_active``, NOT in the work-mode entity (#1005):
        without it ``start_forced_charge`` refuses, so no Eco Charge was ever
        set and there is no mode to restore. ``select_option`` with an empty
        ``entity_id`` is rejected by Home Assistant, and the FAILED that came
        back was retried on every cycle forever.
        """
        work_mode_entity = self.config.get("inverter_work_mode_entity", "")
        normal_mode = self.config.get("inverter_normal_work_mode", "General")
        if not work_mode_entity:
            self._active = False
            self._target_soc = 0.0
            return _say_nothing_to_stop(
                self, "no inverter_work_mode_entity configured")

        unlisted = self._mode_unlisted(work_mode_entity, normal_mode)
        if unlisted is not None:                    # (#1544)
            return unlisted
        readable = self.actuator_charging() is not None   # (#1181)
        waits = (self._stop_write_out(work_mode_entity, self.config.get(
            "battery_target_soc_entity", "")) or self._stop_waits())
        if waits is not None:                       # (#1362, #1516)
            return waits
        try:
            await async_call_answered(              # (#1362) its "no" too
                self.hass,
                "select",
                "select_option",
                {"entity_id": work_mode_entity, "option": normal_mode},
            )
            self._stop_call_ok()
            self._start_call_ok()                   # (#1516)
            self._target_wait = None                # (review 2) a new block
            self._active = False
            self._target_soc = 0.0
            await self._note_stopped(readable)   # (#1181)
            log_on_change(_LOGGER, f"goodwe_stop:{work_mode_entity}",
                          logging.INFO, "GoodWe forced charge stopped (%s)",
                          normal_mode)
            # (#1180) the mode first: a higher target under Eco Charge would
            # charge on from the grid
            await self._put_target_back()
            return ChargeStatus(
                status=ChargeCommandStatus.IDLE,
                message=f"Restored {normal_mode} mode",
            )
        except Exception as exc:
            # (#1181) Off retries a failed stop every cycle: say it once
            log_on_change(_LOGGER, f"goodwe_stop:{work_mode_entity}",
                          logging.ERROR,
                          "Failed to stop GoodWe forced charge: %s", _said(exc))
            self._stop_call_failed(f"Stop failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Stop failed: {_said(exc)}",
            )

    async def get_status(self) -> ChargeStatus:
        """Read SOC from battery entity."""
        soc_entity = self.config.get("battery_soc_entity", "")
        current_soc = 0.0

        if soc_entity:
            state = self.hass.states.get(soc_entity)
            if state and state.state not in ("unknown", "unavailable"):
                try:
                    current_soc = finite_float(state.state)
                except (ValueError, TypeError):
                    pass

        if self._active and current_soc >= self._target_soc:
            return ChargeStatus(
                status=ChargeCommandStatus.TARGET_REACHED,
                current_soc=current_soc,
                target_soc=self._target_soc,
            )

        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING if self._active else ChargeCommandStatus.IDLE,
            current_soc=current_soc,
            target_soc=self._target_soc,
        )


class GenericChargeAdapter(BatteryChargeAdapter):
    """Generic adapter for inverters with a simple charge switch + SOC target.

    Works with any inverter that exposes:
    - A switch entity to enable/disable forced charging
    - A number entity for target SOC
    """

    def charge_actuator(self) -> str:
        chosen = select_setup(self.config)
        if chosen:                                        # (#1346)
            return cast(str, chosen[0])
        return str(self.config.get("battery_force_charge_switch", "") or "")

    def _charging_state(self, state: str) -> bool:
        chosen = select_setup(self.config)
        if chosen:                                        # (#1346)
            return state == charge_option(self.hass, *chosen)
        return state == "on"

    async def start_forced_charge(self, command: ChargeCommand) -> ChargeStatus:
        """Enable forced charge switch and set SOC target."""
        if select_setup(self.config):                     # (#1346)
            return await self._start_by_select(command)
        charge_switch = self.config.get("battery_force_charge_switch", "")
        soc_target_entity = self.config.get("battery_target_soc_entity", "")

        if not charge_switch:
            return ChargeStatus(
                status=ChargeCommandStatus.UNSUPPORTED,
                message="No battery_force_charge_switch configured",
            )
        waits = (self._start_write_out(charge_switch, soc_target_entity)
                 or await self._late_start_no(charge_switch)   # (review 2)
                 or self._start_call_waits())        # (#1516)
        if waits is not None:
            return waits
        if await self._shows_own_charge(       # (#1516; review 2: the int
                soc_target_entity, int(command.target_soc)):   # it wrote)
            self._target_soc = command.target_soc
            return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                                target_soc=command.target_soc,
                                message="Force charge switch enabled")
        unsaved = await self._note_started()     # (#1181)
        if unsaved is not None:
            return unsaved

        try:
            if soc_target_entity:
                # (#1180) saved first, put back on the stop
                await self._write_own_target(
                    soc_target_entity, command.target_soc)

            # (#1516) it waits for the answer: a "no" reaches the except
            await async_call_answered(
                self.hass,
                "switch",
                "turn_on",
                {"entity_id": charge_switch},
            )
        except AnswerLate:
            # (#1516) the write goes on and may land: SEM's (the record
            # stays). (review 2) Its answer is read once it has come
            # (``_late_start_no``)
            self._active, self._target_soc = True, command.target_soc
            self._start_late = True
            return ChargeStatus(
                status=ChargeCommandStatus.CHARGING,
                target_soc=command.target_soc,
                message="Force charge switch sent — no answer yet")
        except Exception as exc:
            if not (self._active and self.actuator_charging() is True):
                # (#1516) a "no" on a re-send under a charge that runs keeps
                # the target held: the stop puts it back at once
                await self._release_target()
            await self._note_failed_start()      # (#1181)
            self._start_call_failed(f"Failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Failed: {_said(exc)}",
            )
        self._start_call_ok()
        self._active = True
        self._target_soc = command.target_soc
        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING,
            target_soc=command.target_soc,
            message="Force charge switch enabled",
        )

    async def stop_forced_charge(self) -> ChargeStatus:
        """Disable forced charge switch.

        Unconditional by design — this ``turn_off`` is the generic adapter's
        only boot-orphan clear (no persistent snapshot, no status reconcile),
        so after a restart it must fire even though the in-memory ``_active``
        is False. The #757 per-cycle flood is closed by the ``_last_intent``
        guard in ``command_stop_force_charge`` (called only on the transition).

        Unconditional in ``_active``, NOT in the switch (#1005): with no
        switch there is nothing this adapter could ever have turned on —
        ``start_forced_charge`` refuses — so there is no orphan to clear and
        nothing to stop. Sending ``turn_off`` with an empty ``entity_id`` is
        rejected by Home Assistant, and a FAILED stop is retried every cycle
        for the life of the install (see the class note below).
        """
        if select_setup(self.config):                     # (#1346)
            return await self._stop_by_select()
        charge_switch = self.config.get("battery_force_charge_switch", "")
        if not charge_switch:
            self._active = False
            self._target_soc = 0.0
            return _say_nothing_to_stop(
                self, "no battery_force_charge_switch configured")

        readable = self.actuator_charging() is not None   # (#1181)
        waits = (self._stop_write_out(charge_switch, self.config.get(
            "battery_target_soc_entity", "")) or self._stop_waits())
        if waits is not None:                       # (#1362, #1516)
            return waits
        try:
            await async_call_answered(              # (#1362) its "no" too
                self.hass,
                "switch",
                "turn_off",
                {"entity_id": charge_switch},
            )
            self._stop_call_ok()
            self._start_call_ok()                   # (#1516)
            self._target_wait = None                # (review 2) a new block
            self._active = False
            self._target_soc = 0.0
            await self._note_stopped(readable)   # (#1181)
            # (#1180) the switch first: a higher target with the switch on
            # would charge on from the grid
            await self._put_target_back()
            return ChargeStatus(
                status=ChargeCommandStatus.IDLE,
                message="Force charge switch disabled",
            )
        except Exception as exc:
            self._stop_call_failed(f"Stop failed: {_said(exc)}")
            return ChargeStatus(
                status=ChargeCommandStatus.FAILED,
                message=f"Stop failed: {_said(exc)}",
            )

    # ── (#1346) the select path ──────────────────────────────────────
    #: writes one charge attempt may make: the start and ONE retry
    SELECT_WRITES_PER_ATTEMPT = 2
    #: failed stops, in a row on one options list, before the Repair
    SELECT_STOP_STRIKES = 3
    #: a record older than this is not acted on after a restart: the select
    #: may long since serve another purpose
    ORPHAN_MAX_AGE_H = 48.0
    #: how long a refusal is remembered for the plan (the plan must not
    #: promise a charge the inverter just refused)
    REFUSAL_MEMORY_S = 24 * 3600.0
    _sel_refused_at: "float | None" = None

    @property
    def charge_refused(self) -> bool:
        """(#1346) The inverter did not take the charge option lately."""
        at = self._sel_refused_at
        return at is not None and (time.monotonic() - at) < self.REFUSAL_MEMORY_S

    #: (#1413) when SEM last gave up a charge because the hold would not
    #: write the charge target (``_target_not_set``)
    _sel_unset_at: "float | None" = None

    @property
    def charge_target_unset(self) -> bool:
        """(#1413) SEM gave up a charge lately because it could not set the
        charge target (the reserve on a Powerwall). The plan leaves this
        pack's charge out for as long as it remembers a refusal, and says
        why. A target the hold writes again clears it."""
        at = self._sel_unset_at
        return at is not None and (time.monotonic() - at) < self.REFUSAL_MEMORY_S
    #: this attempt's writes, whether the option was ever read back, why it
    #: ended (a message), and the stop's (failed cycles, options listed)
    _sel_writes: int = 0
    _permit_writes: int = 0     # (#1377) turn_on writes of this attempt
    #: (#1377) cycles the permit has read OFF since SEM turned it on. A
    #: cloud-backed switch may take 20–40 s to show the new state: re-send
    #: "on" once at the 3rd off read, give up at the 6th (~60 s at 10 s)
    _permit_off_reads: int = 0
    PERMIT_RESEND_AT = 3
    PERMIT_GIVE_UP_AT = 6
    #: (#1516) the permit's last "on" had no answer in time and went on;
    #: and how many "on" writes of this attempt the integration refused
    #: (a cloud's "no" is not a write the switch ignored)
    _permit_late: bool = False
    _permit_noes: int = 0
    _sel_seen: bool = False
    _sel_spent: "str | None" = None
    _sel_stop_miss: tuple[Any, ...] = (0, ())
    #: (#1377) a cloud read can lag a write by minutes (``AWAY_FOR_S``,
    #: ``SHOW_WITHIN_S``): when SEM last wrote the option, since when the
    #: select (and the permit) read their old value after showing SEM's, and
    #: whether the permit showed on at all and the old option went out again
    AWAY_FOR_S = AWAY_FOR_S
    SHOW_WITHIN_S = SHOW_WITHIN_S
    #: (#1362, review 3) After a stop, how long SEM still owns a start write
    #: the cloud refused or answered late: if it lands in this time, the stop
    #: puts the select back. Counted from the write.
    LATE_LAND_WATCH_S = 30 * 60.0
    _sel_wrote_at: "float | None" = None
    _sel_away_since: "float | None" = None
    _permit_away_since: "float | None" = None
    _permit_seen_on: bool = False
    _permit_wrote_at: "float | None" = None
    _sel_prior_sent: bool = False
    #: (#1377) this pack joined a charge SEM started for another pack, or
    #: in the last lifetime: SEM's "on" may stand on the permit
    _sel_joined: bool = False
    #: (#1426) after SEM put the user's value back, a read of SEM's own
    #: charge value is taken as SEM's until one of the two has read this
    #: long without a break (a cloud shows a write minutes late). The memory
    #: also ends when the entity shows a value set since or SEM writes it
    #: again — NOT when it shows the put-back: a cloud entity shows SEM's
    #: write at once, and its next poll can still show SEM's charge value
    #: (round 2, 25.11.2026)
    PUT_BACK_SETTLE_S = AWAY_FOR_S
    #: (#1362) a second pack joins a write this young that it cannot see yet
    JOIN_WITHIN_S = SHOW_WITHIN_S

    async def _as_user_sees(self, entity: str, state: "str | None") -> "str | None":
        """(#1426) The value the user has, as far as SEM can tell. After SEM
        put the user's value back, a read of SEM's own charge value is a
        cloud read that has not caught up: the user's value is the one SEM
        put back. A read of the put-back keeps the memory (round 2): Tesla
        Fleet shows a write at once, then a poll can show SEM's value again
        for minutes.

        (#1429) The memory ends on a read, the start's rule (``AWAY_FOR_S``
        in ``_wait_while_away``): once one of the two values has read
        ``PUT_BACK_SETTLE_S`` with no read of the other, it counts. The
        put-back has landed; or SEM's value is the user's, since no cloud
        read lags that long. A read of the other one starts the time again:
        the cloud's old copy can show up minutes after the put-back and
        last past 15 minutes from SEM's write (the 23.11 History: 16 min).
        A value that is neither ends the memory at once: it is the user's.
        An unreadable state is no read."""
        if not entity or state is None:
            return state
        row = await self.charge_record.put_back_of(entity)
        if row is None:
            return state
        sem_value, back, since, shown = row
        now = time.time()
        # a time ahead of the clock (set back since) is over too
        if (state in (sem_value, back)
                and 0.0 <= now - since < self.PUT_BACK_SETTLE_S):
            if state != shown:
                await self.charge_record.put_back_shows(entity, state, now)
            return cast("str | None", back)
        await self.charge_record.forget_put_back(entity)
        return state

    async def user_value(self, entity: str, state: "str | None") -> "str | None":
        """(#1362) The hold's way in: the value the user has on a select
        SEM shares with the hold (see ``_as_user_sees``)."""
        return await self._as_user_sees(entity, state)

    async def note_put_back(self, entity: str, sem_value: str, back: str) -> None:
        """(#1362) The hold put ``back`` over its own ``sem_value``."""
        await self._note_put_back(entity, sem_value, back)

    async def _note_put_back(self, entity: str, sem_value: str, back: str) -> None:
        try:
            await self.charge_record.note_put_back(entity, sem_value, back,
                                                   time.time())
        except Exception:  # noqa: BLE001 — a hint, never a reason to fail
            _LOGGER.debug("put-back not noted", exc_info=True)

    async def _refresh_put_backs(self) -> None:
        """(#1426) Each stop, and each cycle, looks once: an entity that
        shows a value set since, or whose value has read long enough, ends
        the memory; (#1429) one that shows the other value starts its time
        again."""
        try:
            entity = (select_setup(self.config) or ("", ""))[0]
            if entity:
                await self._as_user_sees(entity, read_select(self.hass, entity)[0])
            permit = permit_switch(self.config)
            if permit:
                await self._as_user_sees(permit, self._permit_state(permit))
            # (#1429) the reserve too: its hold's ``settle`` is skipped on a
            # charge cycle, in watch-only mode and while yielded
            target = str(self.config.get("battery_target_soc_entity", "") or "")
            if target:
                await self.target_hold.observe(target)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("put-back memory not refreshed", exc_info=True)

    def _select_failed(self, why: str) -> ChargeStatus:
        log_on_change(_LOGGER, f"select_charge:{self.charge_actuator()}",
                      logging.WARNING, "Battery: grid charge by select: %s "
                      "(#1346)", why)
        return ChargeStatus(status=ChargeCommandStatus.FAILED, message=why)

    @property
    def start_given_up(self) -> bool:
        """(#1362) This block's charge was given up (``_sel_spent``)."""
        return bool(select_setup(self.config)) and bool(self._sel_spent)

    #: (#1362) a start the integration refused left SEM's record: the
    #: write may have landed anyway (a cloud's timeout is not a "not done")
    _sel_owed: bool = False

    @property
    def owes_stop(self) -> bool:
        if select_setup(self.config):
            return self._sel_owed
        return self._start_owed                     # (#1516) the switch

    async def start_blocked(self) -> "str | None":
        """(#1362, 21.12.2026) Why no start can go out now, whatever the
        mode select shows, or None. The battery adapter asks this BEFORE it
        sets the mode for a charge: the mode went to "Utility", the start
        failed at once, the failed start put "SBU" back, and the next cycle
        did it again — a mode write every minute. Read in the order the
        start reads (``_start_by_select``): the select, its option, a give-up
        (a select that shows the option joins, as the start does), the parts
        a first write reads. Reads only, never raises."""
        chosen = select_setup(self.config)
        if not chosen:
            return None
        try:
            entity, option = chosen
            state, options = read_select(self.hass, entity)
            if state is None:
                return (f"{entity} is unavailable — SEM cannot ask it, so no "
                        "charge is started")
            wanted = listed_option(self.hass, entity, option)
            if wanted not in options:
                return f"{entity} does not list '{option}'"
            if self._sel_spent:
                if state != wanted:
                    return self._sel_spent
                if (self._join_needs_writes()
                        and await self.charge_record.prior_of(entity) is None):
                    return self._sel_spent  # ``_join_with_permit_and_target``
                return None
            if not self._sel_writes and not self._sel_late:
                if state != wanted:
                    return self._unreadable_why()
                if (self._join_needs_writes()
                        and await self.charge_record.prior_of(entity) is None):
                    # (review 2) the user's option with a permit or target to
                    # set: ``_join_with_permit_and_target`` reads them
                    return self._unreadable_why()
        except Exception:  # noqa: BLE001 — the start reads it again itself
            _LOGGER.debug("start pre-check failed", exc_info=True)
        return None

    #: (#1362) the last start write had no answer in time and went on
    _sel_late: bool = False

    def _start_wait(self, entity: str) -> PutBackWait:
        """(#1362) The wait after a start the integration refused, shared
        by every pack on this select (``ForcedChargeRecord.start_waits``)."""
        waits = self.charge_record.start_waits
        wait = waits.get(entity)
        if not isinstance(wait, PutBackWait):
            wait = waits[entity] = PutBackWait()
            wait.late_by = None             # the pack whose write is late
            wait.taken_at = None            # (#1516) a late write taken at
        wait.owner = self._battery()        # the pack whose try set it
        return wait

    def _start_parts(self) -> tuple[Any, ...]:
        """(#1516) The entities a select charge writes: the select, the
        permit, the charge target ("" when not set up)."""
        return ((select_setup(self.config) or ("", ""))[0],
                permit_switch(self.config),
                str(self.config.get("battery_target_soc_entity", "") or ""))

    def _charge_waits(self, why: str) -> ChargeStatus:
        """(#1516) No charge counts while a part of it waits after a cloud's
        "no", but what SEM set stays SEM's: the stop and the unload look at
        it (``owes_stop``), for this pack too when it joined the charge."""
        self._active, self._target_soc = False, 0.0
        self._sel_owed = True
        return self._select_failed(why)

    def _part_no(self, entity: str, why: str) -> ChargeStatus:
        """(#1516, 21.12.2026) The integration did not take SEM's write to
        the permit or the charge target of a select charge: it raised, or
        its late answer left the old value. Before, those writes did not
        wait for the answer: a cloud's "no" on the permit read as a switch
        that ignores SEM, six off reads gave the charge up, and the plan
        left it out for 24 h. Now it is the select's rule (``_cloud_no``):
        no give-up, no 24 h refusal; every pack on the entity waits 60 s,
        doubling to 15 min, then the write goes out again."""
        wait: Any
        wait = self._start_wait(entity)
        wait.late_by = None
        wait.failed(time.monotonic())
        wait.why = f"start failed: {why} — SEM tries again"
        if entity == permit_switch(self.config):
            self._permit_late = False
            self._permit_off_reads = 0
        return self._charge_waits(wait.why)

    def _part_waits(self, entity: str) -> "PutBackWait | None":
        """(#1516) The wait after a cloud's "no" on ``entity``, or None."""
        wait = self.charge_record.start_waits.get(entity) if entity else None
        return wait if isinstance(wait, PutBackWait) and wait.tries else None

    def _forget_attempt(self) -> None:
        """(#1346) A stop ends the attempt: the next start may try again."""
        self._sel_late = self._sel_owed = False     # (#1362)
        self._permit_late, self._permit_noes = False, 0     # (#1516)
        self._stop_call_ok()        # (#1362, review 2) the stop is over too
        # (#1516) the select's, the permit's and the target's waits
        for entity in self._start_parts():
            wait = self.charge_record.start_waits.get(entity) if entity else None
            if getattr(wait, "owner", None) == self._battery():
                # only the pack whose try set the wait: a sibling in NORMAL
                # runs this every cycle and dropped it for the pack still
                # trying
                self.charge_record.start_waits.pop(entity, None)
        self._sel_writes, self._sel_seen = 0, False
        self._permit_writes = self._permit_off_reads = 0
        self._sel_spent = None
        self._sel_stop_miss = (0, ())
        self._sel_wrote_at = self._sel_away_since = None     # (#1377)
        self._permit_away_since = self._permit_wrote_at = None
        self._permit_seen_on = self._sel_prior_sent = False
        self._sel_joined = False

    async def _select_over(self, entity: str, why: str) -> ChargeStatus:
        """(#1346) The charge did not start or is gone: nothing counts it,
        the record forgets this pack, and no write follows in this attempt
        (a select the inverter flips back is its own logic, not a fight)."""
        self._active, self._target_soc = False, 0.0
        self._sel_spent = why
        self._sel_refused_at = time.monotonic()
        await self._release_target()
        await self._send_prior_once(entity)         # (#1377)
        await self._put_permit_back()               # (#1377) best effort
        await self.charge_record.left(entity, self._battery())
        return self._select_failed(why)

    async def _send_prior_once(self, entity: str) -> None:
        """(#1377) A select SEM wrote, that reads its old option when the
        charge ends: the old option goes out ONCE more. On a cloud select
        SEM's own write may still be on its way and land later (a Tesla
        Powerwall showed the old mode, then SEM's again 11 minutes on); the
        old option sent after it puts the battery back. A select that shows
        it already is not changed by it. A value set since (neither SEM's
        nor the old one) is the user's and is never written over, nor is a
        select another pack still charges through. Never raises."""
        # (#1362, review 3) a start write whose answer came late counts too:
        # at a block end the stop waits for that answer, and a late "no"
        # left neither a write nor a debt, so the old option was not sent,
        # no put-back was watched, and a write that landed after all left
        # the charge on with no record
        if self._sel_prior_sent or not (self._sel_writes or self._sel_owed
                                        or self._sel_late):
            return
        try:
            prior = await self.charge_record.prior_of(entity)
            option = (select_setup(self.config) or ("", ""))[1]
            if prior is None or prior == charge_option(self.hass, entity, option):
                return                      # SEM never wrote this select
            state, options = read_select(self.hass, entity)
            if state != prior or prior not in options:
                return
            if await self.charge_record.others(entity, self._battery()):
                return
            # (#1362) sent once means a call the select took
            if await self._put_select_back(entity, option, prior, options) is None:
                self._sel_prior_sent = True
        except Exception:  # noqa: BLE001 — the end has happened regardless
            _LOGGER.debug("old option not sent again", exc_info=True)

    async def _start_by_select(self, command: ChargeCommand) -> ChargeStatus:
        """Set the select to the charge option. Nothing goes out when the
        select cannot be read or does not list the option; a select that
        already shows it is not written again. A select that keeps its old
        option gets ONE retry, then no more writes in this attempt."""
        entity, option = cast("tuple[Any, ...]", select_setup(self.config))
        for part in self._start_parts():
            if part and write_out(self.hass, part):
                # (#1362) a write of SEM's to this select has had no answer
                # yet: what it shows says nothing about it, so nothing is
                # decided. (#1516) The same for the permit and the target
                return ChargeStatus(
                    status=(ChargeCommandStatus.CHARGING if self._active
                            else ChargeCommandStatus.FAILED),
                    target_soc=command.target_soc,
                    message=f"SEM's write to {part} has had no answer yet")
        state, options = read_select(self.hass, entity)
        if state is None:
            return self._select_failed(f"{entity} is unavailable — SEM cannot "
                                       "ask it, so no charge is started")
        if not self._sel_writes:
            # (#1426) a new start counts from the user's value, never from
            # SEM's own value a cloud read still shows after the put-back
            state = await self._as_user_sees(entity, state)
        wanted = listed_option(self.hass, entity, option)   # (#1039)
        if wanted not in options:
            return self._select_failed(f"{entity} does not list '{option}'")
        if self._sel_late:
            # (#1362) the write whose answer came late has answered now
            self._sel_late = False
            taken = late_answer(self.hass, entity) is True
            if state != wanted and not taken:
                return await self._cloud_no(
                    entity, f"{entity} does not show '{wanted}' after SEM's "
                    "write answered late")
            self._sel_writes += 1           # it landed: SEM's write, its time
            self._sel_owed = False
            self.charge_record.start_waits.pop(entity, None)
            if state != wanted:
                # (#1516, review 2) taken, not shown yet: a cloud select
                # shows it on a later poll. Its time runs from the answer,
                # and a select that never shows it is given up as before.
                # (review 3) Another pack on the select joins it from the
                # answer on: the record's time is the send's, and a pack
                # that found it too old started over and dropped this one
                self._sel_wrote_at = time.monotonic()
                self._start_wait(entity).taken_at = self._sel_wrote_at
        waits = self._start_waits(entity) if state != wanted else None
        if waits is not None and not self._sel_writes:
            # (#1362) before a join: a pack whose write the cloud refused
            # left its name in the record, and a join would read that write
            # as one not shown and give the charge up
            return waits
        if (state != wanted and not self._sel_writes
                and await self._another_pack_just_wrote(entity, wanted)):
            # (#1362) two packs, one select: the other pack wrote the
            # option this cycle and the select does not show it yet. This
            # pack joins that charge; a start of its own would drop the
            # record and save the old read as the value to put back.
            return await self._join_select_charge(entity, command)
        if state == wanted:
            # (#1377) a cloud select shows a write at once, before any poll
            # says the device took it: it counts as seen only once it still
            # shows the option ``SHOW_WITHIN_S`` after the write. Until then
            # an old option read back is a write not taken (the re-send and
            # the give-up below), not a charge that went back.
            if self._sel_writes and self._since_write() >= self.SHOW_WITHIN_S:
                self._sel_seen = True
            if not self._sel_spent or not self._join_needs_writes():
                # it took the option. (#1377) Not after a give-up where the
                # option alone is a mode (a permit or a target beside it):
                # a mode that was the user's before the charge still shows
                # it, and the plan must still hear that this attempt ended
                self._sel_refused_at = None
            self._sel_away_since = None            # (#1377) back, or never away
            return await self._join_select_charge(entity, command)
        if self._sel_spent:
            return self._select_failed(self._sel_spent)
        went_back = (f"{entity} went back to '{state}' by itself — the "
                     "charge is over and SEM does not write it again")
        if self._sel_writes:
            # (#1377) a value that is neither SEM's nor the one it had before
            # was set since — by hand or by the inverter — and a cloud read
            # can only lag to the old one: over at once, seen or not
            prior = await self.charge_record.prior_of(entity)
            if prior is not None and state != prior:
                return await self._select_over(entity, went_back)
        if self._sel_writes and self._sel_seen:
            waiting = await self._wait_while_away(entity, state, wanted, command)
            if waiting is not None:
                return waiting
            return await self._select_over(entity, went_back)
        if self._sel_writes and self._since_write() < self.SHOW_WITHIN_S:
            # (#1377) a cloud select shows a write on its next poll: the
            # re-send, and the give-up after it, wait for that
            return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                                target_soc=command.target_soc,
                                message=f"Charge option set — {entity} does "
                                "not show it yet")
        if self._sel_writes >= self.SELECT_WRITES_PER_ATTEMPT:
            return await self._select_over(
                entity, f"{entity} did not take '{wanted}' — could not start "
                "the charge, no more writes for it")
        if waits is not None:
            return waits                        # (#1362) a re-send waits too
        return await self._write_charge_option(entity, wanted, state, command)

    def _start_waits(self, entity: str) -> "ChargeStatus | None":
        """(#1362) FAILED with the last "no" while the wait after a start
        the integration refused runs; None when a start may go out."""
        wait = self.charge_record.start_waits.get(entity)
        if not isinstance(wait, PutBackWait):
            return None
        late_by = getattr(wait, "late_by", None)
        if late_by is not None and late_by != self._battery():
            # (review) another pack's late write has answered, and that
            # pack has not read its answer yet: a join here would read a
            # refused write as one the inverter ignored
            return ChargeStatus(status=ChargeCommandStatus.FAILED,
                                message=f"another pack's write to {entity} "
                                "is not read back yet")
        if not wait.due(time.monotonic()):
            return ChargeStatus(status=ChargeCommandStatus.FAILED,
                                message=wait.why)
        return None

    async def _cloud_no(self, entity: str, why: str) -> ChargeStatus:
        """(#1362, 21.12.2026) The integration did not take a start: it
        raised, or its late answer left the select on the old option. That
        is a cloud's "no" (a timeout, a rate limit), not the inverter
        refusing the charge: it does not count toward the give-up, and the
        plan keeps the charge (no 24 h refusal). Before, the start did not
        wait for its answer: two refused writes read as two writes the
        inverter ignored, and the charge was given up for the block and
        left out of the plan for 24 h. Every pack on this select waits 60 s,
        doubling to 15 min, then the next try goes out.

        Nothing counts a charge meanwhile (``_active`` is False), but what
        SEM set stays SEM's (review): a cloud that timed out may have done
        the write, and a re-send or a join of SEM's own record writes no
        record, target or permit of its own (review 2: a permit put back
        here stayed off under the charge that landed). The stop and the
        unload look at all of it (``owes_stop``)."""
        wait: Any
        wait = self._start_wait(entity)
        wait.late_by = wait.taken_at = None
        wait.failed(time.monotonic())
        wait.why = f"start failed: {why} — SEM tries again"
        self._sel_late = False
        self._active, self._target_soc = False, 0.0
        self._sel_owed = True
        if self._sel_wrote_at is None:      # (#1362, review 3) the watch's clock
            self._sel_wrote_at = time.monotonic()
        return self._select_failed(wait.why)

    async def _another_pack_just_wrote(self, entity: str, wanted: str) -> bool:
        """(#1362) Another pack's charge on ``entity`` set ``wanted`` less
        than ``SHOW_WITHIN_S`` ago: a read may not show it yet."""
        try:
            if not await self.charge_record.others(entity, self._battery()):
                return False
            if await self.charge_record.prior_of(entity) is None:
                return False
            if await self.charge_record.option_of(entity) != wanted:
                return False
            # (#1516, review 3) a late write taken but not shown yet counts
            # from its answer (``_sel_late``)
            mark = self.charge_record.start_waits.get(entity)
            taken_at = getattr(mark, "taken_at", None)
            if (taken_at is not None
                    and 0.0 <= time.monotonic() - taken_at < self.JOIN_WITHIN_S):
                return True
            if not await self.charge_record.others_wrote(entity, self._battery()):
                return False                # (#1362) it only watches
            age = await self.charge_record.age_h(entity)
            return age is not None and age * 3600.0 < self.JOIN_WITHIN_S
        except Exception:  # noqa: BLE001 — no join is the old way
            return False

    def _since_write(self) -> float:
        at = self._sel_wrote_at
        return float("inf") if at is None else time.monotonic() - at

    async def _wait_while_away(self, entity: str, state: str, wanted: str,
                               command: ChargeCommand) -> "ChargeStatus | None":
        """(#1377) The select showed SEM's option and now reads the option
        it had before SEM's write. A cloud read may show that for minutes
        after a write that landed: the charge is kept, unwritten, until the
        old option has read for ``AWAY_FOR_S``. None: it is over now — the
        wait ran out, or the select reads a value set since."""
        prior = await self.charge_record.prior_of(entity)
        if prior is None or state != prior or prior == wanted:
            return None
        now = time.monotonic()
        if self._sel_away_since is None:
            self._sel_away_since = now
        if now - self._sel_away_since >= self.AWAY_FOR_S:
            return None
        minutes = int(self.AWAY_FOR_S // 60)
        log_on_change(_LOGGER, f"select_charge_away:{entity}", logging.INFO,
                      "Battery: %s reads '%s' again — SEM waits up to %d min "
                      "for '%s' before it ends the charge: a cloud read can "
                      "show the old value for minutes (#1377)",
                      entity, state, minutes, wanted)
        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING, target_soc=command.target_soc,
            message=(f"{entity} reads '{state}' again — SEM waits up to "
                     f"{minutes} min for '{wanted}' before it ends the charge"))

    # ── (#1377) the reserve that starts the charge ───────────────────
    def _unreadable_part(self) -> "ChargeStatus | None":
        """Before any record or write: each entity a select charge sets up
        must give a value, or nothing starts. The select and the permit
        already followed this rule; the charge target joins them. On a
        Powerwall the reserve is what starts the charge (the mode alone is
        a mode), and the hold writes no value it cannot read — so a target
        that reads nothing would leave the mode and the permit set and the
        battery idle. One rule for every select setup with a target: SEM
        cannot tell a reserve from an upper limit. Not given up: the next
        cycle asks again, and nothing is saved meanwhile."""
        why = self._unreadable_why()
        return None if why is None else self._select_failed(why)

    def _unreadable_why(self) -> "str | None":
        """(#1362) ``_unreadable_part``'s reads, without its log line."""
        target = str(self.config.get("battery_target_soc_entity", "") or "")
        if target and not self.target_hold.readable(target):
            return (f"{target} is unavailable — SEM cannot ask it, so no "
                    "charge is started")
        permit = permit_switch(self.config)
        if permit and self._permit_state(permit) is None:
            return (f"{permit} is unavailable — SEM cannot ask it, so no "
                    "charge is started")
        return None

    async def _target_not_set(self, entity: str) -> ChargeStatus:
        """The hold wrote no reserve (its record could not be read or saved,
        or the old value is lost): without it no charge runs. Nothing was
        sent yet — the reserve goes first — so only the records go, and
        the attempt is given up until the block ends."""
        target = self.config.get("battery_target_soc_entity", "")
        await self._put_permit_back()       # off and SEM's: only the record
        await self.charge_record.left(entity, self._battery())
        self._active, self._target_soc = False, 0.0
        why = (f"{target} was not set — SEM could not keep its old value "
               "to put back, so no charge is started")
        self._sel_spent = why
        self._sel_unset_at = time.monotonic()     # (#1413) for the plan
        return self._select_failed(why)

    async def _write_charge_option(self, entity: str, wanted: str, state: str,
                                   command: ChargeCommand) -> ChargeStatus:
        retry = self._sel_writes > 0
        if not retry:
            unreadable = self._unreadable_part()            # (#1377)
            if unreadable is not None:
                return unreadable
        if not retry:
            # a name left from a charge that has ended (the select no longer
            # shows the option) must not hand its old prior to this one
            await self.charge_record.stopped(entity)
            unsaved = await self._note_started(prior=state, option=wanted)
            if unsaved is not None:                    # before the write
                return unsaved
            unsaved = await self._note_permit_started()
            if unsaved is not None:
                await self._note_failed_start()
                return unsaved
        sent = False        # (#1362) the select write itself went out
        try:
            if not retry and self.config.get("battery_target_soc_entity", ""):
                wrote = await self.target_hold.write(
                    self.config["battery_target_soc_entity"],
                    int(command.target_soc))
                if not wrote:                          # (#1377) its "no"
                    return await self._target_not_set(entity)
                self._sel_unset_at = None              # (#1413) it wrote
            if not retry:
                await self._permit_on()                # (#1377)
            # (#1362) it waits for the answer: sent without it, a cloud's
            # "no" reached only Home Assistant's log
            sent = True
            await async_call_answered(
                self.hass, "select", "select_option",
                # (#1039) the option as the select lists it (mapped again
                # here: it is the same value, and the write is then safe
                # whoever calls this)
                {"entity_id": entity,
                 "option": listed_option(self.hass, entity, wanted)})
        except AnswerLate:
            # (#1362) no answer in time: the write goes on and may land, so
            # it stays SEM's (the record, the target, the permit, a stop
            # looks at it). The read after its answer says if it landed.
            self._sel_late = True
            self._sel_wrote_at = time.monotonic()
            self._active, self._target_soc = True, command.target_soc
            self._start_wait(entity).late_by = self._battery()
            await self.charge_record.forget_put_back(entity)   # (#1426)
            return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                                target_soc=command.target_soc,
                                message=f"Charge option sent — {entity} has "
                                "not answered yet")
        except Exception as exc:  # noqa: BLE001
            if sent:
                return await self._cloud_no(entity, _said(exc))
            # (#1377) the reserve or the permit said no before the select
            # was written: nothing of the charge went out, so they go back
            # and the name goes with them. (#1362) The next try waits too.
            await self._release_target()
            await self._put_permit_back()              # (#1377) best effort
            await self._note_failed_start()
            wait: Any
            wait = self._start_wait(entity)
            wait.late_by = None
            wait.failed(time.monotonic())
            wait.why = f"start failed: {_said(exc)} — SEM tries again"
            return self._select_failed(wait.why)
        await self.charge_record.forget_put_back(entity)   # (#1426) SEM's again
        self.charge_record.start_waits.pop(entity, None)   # (#1362) taken
        self.charge_record.wrote.add((entity, self._battery()))
        self._sel_owed = False
        self._sel_writes += 1
        self._sel_wrote_at = time.monotonic()          # (#1377)
        self._active, self._target_soc = True, command.target_soc
        return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                            target_soc=command.target_soc,
                            message="Charge option set")

    async def _join_select_charge(self, entity: str,
                                  command: ChargeCommand) -> ChargeStatus:
        """The select already shows the charge option: nothing to write. A
        charge SEM's record names (another pack's start) gains this pack as
        an owner; any other is the user's or the inverter's, left alone."""
        if await self.charge_record.prior_of(entity) is not None:
            if not await self.charge_record.started(entity, self._battery()):
                return self._select_failed("SEM could not save its record")
            if not self._sel_writes:
                # (#1377) a pack joining SEM's own charge (another pack's
                # start, or the last lifetime's) writes nothing of its own:
                # its writes count as spent. It sees the option like the
                # starter, from a read ``SHOW_WITHIN_S`` after it joined;
                # an old option later waits, sooner it ends its part.
                self._sel_writes = self.SELECT_WRITES_PER_ATTEMPT
                self._sel_wrote_at = time.monotonic()
                self._sel_joined = True
            # (#1377) a pack joining a charge another pack started owns the
            # permit too: the first pack's stop must not turn it off
            permit = permit_switch(self.config)
            if permit and await self.charge_record.prior_of(permit) is not None:
                await self.charge_record.started(permit, self._battery())
            self._active, self._target_soc = True, command.target_soc
            refused = await self._check_permit(entity)
            if refused is not None:
                return refused
            refused = await self._raise_target(command)     # (#1439 r2)
            if refused is not None:                         # (#1516)
                return refused
        elif self._join_needs_writes():
            # (#1377) The option was set by someone else, but where a permit
            # switch or a charge target is set up, the option alone is a
            # mode, not a charge: a battery whose time-based mode is the
            # option charges from the grid only with the permit ON and the
            # reserve raised. SEM sets those two and puts back only them.
            return await self._join_with_permit_and_target(entity, command)
        return ChargeStatus(status=ChargeCommandStatus.CHARGING,
                            target_soc=command.target_soc,
                            message="Select already shows the charge option")

    def _join_needs_writes(self) -> bool:
        return bool(permit_switch(self.config)
                    or self.config.get("battery_target_soc_entity", ""))

    async def _raise_target(self, command: ChargeCommand
                            ) -> "ChargeStatus | None":
        """(#1439 r2, class 177) SEM's charge runs and asks a higher target
        than the one in force: the higher one is written. The start writes
        the target once, and every later cycle found the select showing the
        option and wrote nothing. So a hold kept at 40 % from 20:00 stayed
        at 40 % when the night charge to 100 % began at 23:00, and no charge
        ran. A lower target is not written: the charge ends by its stop,
        and a level that settles never steps the reserve down.

        (#1516) The write waits for its answer. A "no" (in time, or a late
        answer that left the old value) is a cloud's: no charge counts, the
        charge waits 60 s doubling to 15 min (``_part_no``), and then the
        target goes out again. A FAILED status then; None otherwise."""
        target = str(self.config.get("battery_target_soc_entity", "") or "")
        if not target or write_out(self.hass, target):
            return None                     # (#1516) its answer first
        wait = self._part_waits(target)
        if wait is not None and not wait.due(time.monotonic()):
            return self._charge_waits(wait.why)
        try:
            if await self.target_hold.late_refused(target):
                return self._part_no(target, f"{target} does not show SEM's "
                                     "charge target after its write answered "
                                     "late")
            in_force = await self.target_hold.in_force(target)
            want = int(command.target_soc)
            if in_force is None or want <= in_force:
                return None
            if await self.target_hold.write(target, want):
                self._sel_unset_at = None          # (#1413) it wrote
                if not write_out(self.hass, target):
                    # taken in time: the wait after an earlier "no" ends
                    self.charge_record.start_waits.pop(target, None)
        except AnotherWriteOut:
            return None                     # an earlier write answers first
        except Exception as exc:  # noqa: BLE001
            return self._part_no(target, _said(exc))
        return None

    async def _join_with_permit_and_target(
            self, entity: str, command: ChargeCommand) -> ChargeStatus:
        """(#1377) The select goes in the record with the option it shows
        as its prior: a restart then adopts the charge and its stop puts the
        permit and the reserve back, while the select itself is never
        written (its prior is the option). Every later cycle takes the
        branch above, so this runs once per charge."""
        if self._sel_spent:              # given up in this attempt: no rewrite
            return self._select_failed(self._sel_spent)
        waits = self._start_waits(entity)                   # (#1516)
        if waits is not None:
            return waits
        unreadable = self._unreadable_part()                # (#1377)
        if unreadable is not None:
            return unreadable
        state, _options = read_select(self.hass, entity)
        unsaved = await self._note_started(prior=state, option=state)
        if unsaved is not None:                        # before any write
            return unsaved
        unsaved = await self._note_permit_started()
        if unsaved is not None:
            await self.charge_record.stopped(entity)
            return unsaved
        wrote = []
        try:
            target = self.config.get("battery_target_soc_entity", "")
            if target:
                # (#1377) its answer is read: the option alone is a mode, so
                # with no reserve raised no charge runs (class 192)
                if not await self.target_hold.write(
                        target, int(command.target_soc)):
                    return await self._target_not_set(entity)
                self._sel_unset_at = None              # (#1413) it wrote
                wrote.append("reserve")
            if permit_switch(self.config):
                before = self._permit_writes
                await self._permit_on()
                if self._permit_writes > before:
                    wrote.append("permit")
        except Exception as exc:  # noqa: BLE001
            await self._release_target()
            await self._put_permit_back()
            await self.charge_record.stopped(entity)
            # (#1516) now that the writes wait for their answer, a cloud's
            # "no" lands here: the next try waits, as a start's does
            wait: Any
            wait = self._start_wait(entity)
            wait.late_by = None
            wait.failed(time.monotonic())
            wait.why = f"start failed: {_said(exc)} — SEM tries again"
            return self._select_failed(wait.why)
        self.charge_record.start_waits.pop(entity, None)    # (#1516)
        self._active, self._target_soc = True, command.target_soc
        # the option counts as seen: a mode changed by hand since ends the
        # charge (the "went back by itself" rule), SEM does not force it back
        self._sel_writes, self._sel_seen = max(self._sel_writes, 1), True
        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING, target_soc=command.target_soc,
            message=("Select already showed the charge option; set: "
                     + (", ".join(wrote) or "nothing, both already set")))

    async def _check_permit(self, entity: str) -> "ChargeStatus | None":
        """(#1377) SEM turned the permit on and it reads OFF. Never shown on:
        a switch that ignores the write — one more try, then the charge is
        given up, the mode and the reserve go back and the plan says it was
        refused. Shown on, now off: a cloud read may show the old value for
        minutes, so the charge ends only once it has read off for
        ``AWAY_FOR_S`` (a read of "on" starts the wait again), and nothing
        is sent meanwhile.

        (#1516) SEM's "on" waits for its answer. A "no" (in time, or a late
        answer after which it reads off) is a cloud's, not a switch that
        ignores SEM: it counts no off read and gives nothing up; the charge
        waits (``_part_no``) and then "on" goes out again. While SEM's "on"
        has had no answer, nothing is read or counted."""
        permit = permit_switch(self.config)
        if not permit or await self.charge_record.prior_of(permit) is None:
            return None
        if write_out(self.hass, permit):
            return None                     # (#1516) its answer first
        state = self._permit_state(permit)
        wait: Any
        wait = self.charge_record.start_waits.get(permit)
        wait = wait if isinstance(wait, PutBackWait) else None
        if self._permit_late:
            # (#1516) this pack's "on" had no answer in time; it has now
            if state is None:
                return None                 # unreadable: read it next cycle
            self._permit_late = False
            if state != "on" and late_answer(self.hass, permit) is not True:
                self._permit_noes += 1      # a "no": not a write ignored
                return self._part_no(permit, f"{permit} does not show on "
                                     "after SEM's write answered late")
            if state != "on":
                # (review 2) taken, not shown yet: a cloud switch shows it on
                # a later poll. Its time runs from the answer, and a switch
                # that never shows on is given up as before
                self._permit_wrote_at = time.monotonic()
            self.charge_record.start_waits.pop(permit, None)    # it took
            wait = None
        elif wait is not None and wait.late_by not in (None, self._battery()):
            # (#1516) another pack's late "on" has answered and that pack
            # has not read it yet: an off read here says nothing
            return None
        if wait is not None and wait.tries:
            if not wait.due(time.monotonic()):
                return self._charge_waits(wait.why)
            if state == "off":
                # (#1516) the next try after a cloud's "no"
                try:
                    await self._permit_on()
                except Exception as exc:  # noqa: BLE001
                    return self._part_no(permit, _said(exc))
                self._permit_off_reads = 0
                if not self._permit_late:
                    self.charge_record.start_waits.pop(permit, None)
                return None
            if state is None:
                # (review) a permit refused and now unreadable is no charge
                return self._charge_waits(wait.why)
            self.charge_record.start_waits.pop(permit, None)    # it reads on
        if state == "on":                   # SEM's "on" (its record)
            # it took, once a read ``SHOW_WITHIN_S`` after SEM's last write
            # still says so (a cloud switch shows "on" at once); an "on"
            # from the last lifetime has long been read back
            at = self._permit_wrote_at
            if at is None or time.monotonic() - at >= self.SHOW_WITHIN_S:
                self._permit_seen_on = True
            self._permit_away_since = None
            return None
        if state != "off":
            return None                     # unreadable: no count either way
        if self._permit_seen_on:
            now = time.monotonic()
            if self._permit_away_since is None:
                self._permit_away_since = now
            if now - self._permit_away_since < self.AWAY_FOR_S:
                log_on_change(
                    _LOGGER, f"select_charge_away:{permit}", logging.INFO,
                    "Battery: %s reads off again — SEM waits up to %d min "
                    "before it ends the charge: a cloud read can show the "
                    "old value for minutes (#1377)",
                    permit, int(self.AWAY_FOR_S // 60))
                return None
            why = (f"{permit} went back to off by itself — the charge is "
                   "over and SEM does not turn it on again")
        else:
            self._permit_off_reads += 1
            if self._permit_off_reads < self.PERMIT_GIVE_UP_AT:
                if (self._permit_off_reads == self.PERMIT_RESEND_AT
                        # (#1516) a write the cloud refused was not ignored
                        and self._permit_writes - self._permit_noes
                        < self.SELECT_WRITES_PER_ATTEMPT):
                    try:
                        await self._permit_on()
                    except Exception as exc:  # noqa: BLE001
                        return self._part_no(permit, _said(exc))
                return None
            why = (f"{permit} did not turn on — could not start the charge, "
                   "no more writes for it")
        await self._stop_by_select()
        self._sel_spent, self._sel_refused_at = why, time.monotonic()
        return self._select_failed(why)

    async def _stop_by_select(self) -> ChargeStatus:
        """Put the select back to what it showed before SEM's start, but
        only while it still shows the charge option: a choice made by hand
        since is the user's and is never written over. A select that other
        packs still charge through goes back with the last of them."""
        entity, option = cast("tuple[Any, ...]", select_setup(self.config))
        self.charge_record.wrote.discard((entity, self._battery()))
        for part in self._start_parts():
            if part and write_out(self.hass, part):
                # (#1362) SEM's start write has had no answer yet and may
                # still land: the stop waits for it, or it would land with
                # no record. (#1516) The permit's and the target's too
                return ChargeStatus(status=ChargeCommandStatus.FAILED,
                                    message=f"SEM's write to {part} has had "
                                    "no answer yet — the stop waits for it")
        await self._refresh_put_backs()                    # (#1426)
        prior = await self.charge_record.prior_of(entity)
        # (#1377) the reserve goes back FIRST and each restore is tried on
        # its own: a mode or permit that cannot be read must never hold the
        # reserve high (it blocks the battery's discharge to the house)
        await self._put_target_back()
        if prior is None:
            self._active, self._target_soc = False, 0.0
            self._forget_attempt()
            failed = await self._put_permit_back()
            if failed is not None:
                return failed
            return _say_nothing_to_stop(self, f"SEM changed no option of {entity}")
        shared = await self.charge_record.others(entity, self._battery())
        may_land = self._sel_late or self._sel_owed
        failed = await self._put_mode_back(entity, option, prior, shared)
        failed = await self._put_permit_back() or failed
        if failed is not None:
            return failed
        self._clear_stuck_repair(entity)    # it is back, watched or not (#933)
        if (may_land and not shared
                and self._since_write() < self.LATE_LAND_WATCH_S
                and read_select(self.hass, entity)[0] == prior):
            # (#1362, review 3) the select reads its old option, but the
            # cloud refused SEM's start or answered it late: that write may
            # still land. SEM keeps its record and its debt (``owes_stop``),
            # so each cycle asks this stop again and puts the select back if
            # the charge option shows up. After LATE_LAND_WATCH_S it lets go.
            self._sel_late = False
            self._sel_owed = True
            self._active, self._target_soc = False, 0.0
            log_on_change(_LOGGER, f"select_watch:{self.charge_actuator()}",
                          logging.INFO, "Battery: %s reads its old option; SEM "
                          "watches it for %d min for its start write that may "
                          "still land (#1362)", entity,
                          int(self.LATE_LAND_WATCH_S // 60))
            # Stopped, as far as anyone can read: "failed" here kept a sale
            # and Off back for the whole watch. ``owes_stop`` keeps asking.
            return ChargeStatus(status=ChargeCommandStatus.IDLE,
                                message=f"{entity} reads its old option — SEM "
                                "watches for its start write that may still land")
        self._active, self._target_soc = False, 0.0
        self._forget_attempt()
        if shared:      # another pack still charges: its name keeps the prior
            await self.charge_record.left(entity, self._battery())
        else:
            await self._note_stopped(True)
        return ChargeStatus(status=ChargeCommandStatus.IDLE,
                            message="Select put back")

    async def _put_mode_back(self, entity: str, option: str, prior: str,
                             shared: bool) -> "ChargeStatus | None":
        state, options = read_select(self.hass, entity)
        if state is None:
            return self._select_failed(f"{entity} is unavailable — the charge "
                                       "option is put back when it answers")
        if not shared and state == charge_option(self.hass, entity, option):
            if prior == state:           # (#1377) it showed the option before
                return None
            return await self._put_select_back(entity, option, prior, options)
        if not shared and state == prior and self._stop_fails:
            # (#1362) the last stop call failed: a cloud select can show the
            # option of a call it refused, so this read is no proof — it
            # goes out again (after the stop's wait) until a call is taken
            return await self._put_select_back(entity, option, prior, options)
        if not shared and state == prior:
            # (#1377) it reads the old option: SEM's write may still land
            await self._send_prior_once(entity)
        return None

    # ── (#1377) the permit switch beside the select ──────────────────
    def _permit_state(self, entity: str) -> "str | None":
        """"on" / "off", or None when the switch cannot be read."""
        try:
            state = getattr(self.hass.states.get(entity), "state", None)
        except Exception:  # noqa: BLE001
            return None
        return state if state in ("on", "off") else None

    async def _note_permit_started(self) -> "ChargeStatus | None":
        """Before any write: a permit that is OFF goes in the record with
        its prior. One already ON is the user's and is left alone. A permit
        that cannot be read or recorded means no start."""
        entity = permit_switch(self.config)
        if not entity:
            return None
        # (#1426) an "on" that is SEM's own, not yet shown put back, is off
        state = await self._as_user_sees(entity, self._permit_state(entity))
        if state is None:
            return self._select_failed(f"{entity} is unavailable — SEM cannot "
                                       "ask it, so no charge is started")
        if state == "on":
            return None
        try:
            saved = await self.charge_record.started(
                entity, self._battery(), prior="off", option="on")
        except Exception:  # noqa: BLE001
            saved = False
        if saved:
            return None
        return self._select_failed("SEM could not save its record")

    async def _permit_on(self) -> None:
        """"on" to the permit when it reads off and SEM's record holds it.
        (#1516) It waits for the answer: the integration's "no" is raised
        (the caller waits and tries again); a write with no answer in time
        goes on (``_permit_late``), and ``_check_permit`` reads it once it
        has answered."""
        entity = permit_switch(self.config)
        if not entity:
            return
        # (#1426) a cloud "on" that is SEM's own, not yet shown put back
        state = await self._as_user_sees(entity, self._permit_state(entity))
        if (state == "off"
                and await self.charge_record.prior_of(entity) is not None):
            self._permit_writes += 1
            self._permit_wrote_at = time.monotonic()       # (#1377)
            try:
                await async_call_answered(
                    self.hass, "switch", "turn_on", {"entity_id": entity})
            except AnswerLate:
                # it may land: SEM's again, and another pack waits for this
                # pack to read the answer (as on the select, ``late_by``)
                self._permit_late = True
                self._start_wait(entity).late_by = self._battery()
            except Exception:
                self._permit_noes += 1
                raise
            else:
                # (review 2) taken in time: an older late "on" says nothing
                # now, for this pack or (``late_by``) another
                self._permit_late = False
                wait: Any
                wait = self.charge_record.start_waits.get(entity)
                if getattr(wait, "late_by", None) == self._battery():
                    wait.late_by = None
            await self.charge_record.forget_put_back(entity)

    async def _put_permit_back(self, resend_off: bool = False
                               ) -> "ChargeStatus | None":
        """The permit goes back OFF, with the last pack's stop: when it
        reads ON, and (#1377) when it reads OFF but SEM turned it on — in
        this lifetime, or ``resend_off`` (the record of the last one says
        so): a cloud read can show "off" while SEM's "on" is on its way.
        A hand change to ON is never made here. None: done or nothing to
        do. A status: the switch cannot be read, the record stays and the
        next stop asks again."""
        entity = permit_switch(self.config)
        prior = await self.charge_record.prior_of(entity) if entity else None
        if prior is None:
            return None
        if write_out(self.hass, entity):
            # (#1516) SEM's "on" has had no answer yet and may still land:
            # the record stays, so it is put back after it
            return self._select_failed(f"SEM's write to {entity} has had no "
                                       "answer yet — it is put back after")
        if await self.charge_record.others(entity, self._battery()):
            await self.charge_record.left(entity, self._battery())
            return None
        state = self._permit_state(entity)
        if state is None:
            return self._select_failed(f"{entity} is unavailable — it is put "
                                       "back when it answers")
        # (#1377) one SEM turned on this lifetime goes off even when it
        # reads off: a cloud read can show the old value while SEM's "on"
        # is still on its way, and lands later. Off is never the user's on.
        if prior == "off" and (state == "on" or self._permit_writes > 0
                               or resend_off or self._sel_joined):
            waits = self._stop_waits() if state == "on" else None
            if waits is not None:                   # (#1362)
                return waits
            try:
                await async_call_answered(          # (#1362) its "no" too
                    self.hass, "switch", "turn_off", {"entity_id": entity})
                await self._note_put_back(entity, "on", "off")   # (#1426)
                self._stop_call_ok()
            except Exception as exc:  # noqa: BLE001
                if state == "on":
                    self._stop_call_failed(f"stop failed: {_said(exc)}")
                    return self._select_failed(f"stop failed: {_said(exc)}")
                # it reads off: the "off" was sent once, in case; a cloud
                # that keeps failing is not asked again every cycle
                _LOGGER.debug("permit off not sent again", exc_info=True)
        await self.charge_record.stopped(entity)
        return None

    async def _put_select_back(self, entity: str, option: str, prior: str,
                               options: list[Any]) -> "ChargeStatus | None":
        """The write of ``prior``. None: it went out. A status: it did not;
        a ``prior`` the select no longer lists is counted, and the third
        failed cycle on one list files a Repair (#1346)."""
        if prior not in options:
            count, seen = self._sel_stop_miss
            count = count + 1 if seen == tuple(options) else 1
            self._sel_stop_miss = (count, tuple(options))
            if count >= self.SELECT_STOP_STRIKES:
                self._raise_stuck_repair(entity, option)
            return self._select_failed(f"{entity} no longer lists '{prior}'")
        waits = self._stop_waits()                  # (#1362)
        if waits is not None:
            return waits
        try:
            await async_call_answered(              # (#1362) its "no" too
                self.hass, "select", "select_option",
                {"entity_id": entity,
                 "option": listed_option(self.hass, entity, prior)})
        except Exception as exc:  # noqa: BLE001
            self._stop_call_failed(f"stop failed: {_said(exc)}")
            return self._select_failed(f"stop failed: {_said(exc)}")
        self._stop_call_ok()
        # (#1426) a cloud may show SEM's option for minutes after this write
        await self._note_put_back(entity, charge_option(self.hass, entity, option),
                                  listed_option(self.hass, entity, prior))
        return None

    def _raise_stuck_repair(self, entity: str, option: str) -> None:
        try:
            from .. import repair_issues as _ri
            _ri.raise_charge_select_stuck(self.hass, entity=entity,
                                          option=option)
        except Exception:  # noqa: BLE001 — a repair never costs a cycle
            _LOGGER.debug("select repair not raised", exc_info=True)

    def _clear_stuck_repair(self, entity: str) -> None:
        try:
            from .. import repair_issues as _ri
            _ri.clear_charge_select_stuck(self.hass, entity)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("select repair not cleared", exc_info=True)

    async def restore_orphan_select(self, observer: bool = False) -> None:
        """(#1346) A restart with the select settings cleared: the record
        still names the select this pack turned to the charge option. Put it
        back once if it still shows that option, then drop the name. Through
        the observer gate like every write: in observer mode nothing is sent
        and the record stays. Never raises."""
        await self._refresh_put_backs()      # (#1426) reads only, every cycle
        if getattr(self, "_orphans_settled", False):
            return
        wait = getattr(self, "_orphan_wait", None)
        if wait is None:
            wait = self._orphan_wait = PutBackWait()
        if not wait.due(time.monotonic()):
            return                              # (#1496) a "no" waits
        try:
            # (#1377) the permit is live beside the select: not an orphan
            live = {(select_setup(self.config) or ("",))[0],
                    permit_switch(self.config)}
            for entity, prior, option in await self.charge_record.select_records(
                    self._battery()):
                if entity not in live and not await self._restore_one(
                        entity, prior, option, observer):
                    return                      # asked again next cycle
            if not await self._restore_stale_select(observer):
                return
            if not await self._restore_stale_permit(observer):
                return
            self._orphans_settled = True
        except Exception as err:  # noqa: BLE001 — a record never costs a cycle
            secs = wait.failed(time.monotonic())
            if wait.said():
                _LOGGER.warning("Battery: the charge select was not put back "
                                "after a restart (try %d): %s — sent again in "
                                "%.0f s (#1496)", wait.tries, err, secs)
            else:
                _LOGGER.debug("orphan select not restored", exc_info=True)

    async def _may_drop_stopped(self, actuator: str) -> bool:
        """(#1377) A select that reads its old option after a restart is
        left to ``_restore_stale_select``, which sends it once (not in
        watch-only mode) before the name goes."""
        chosen = select_setup(self.config)
        if not chosen or actuator != chosen[0]:
            return True
        prior = await self.charge_record.prior_of(actuator)
        state, options = read_select(self.hass, actuator)
        return not (prior is not None and state == prior and prior in options
                    and prior != charge_option(self.hass, *chosen))

    def _touched_this_lifetime(self) -> bool:
        """(#1377) A charge of this lifetime: its own rules end it, never
        the restart's."""
        return bool(self._active or self._sel_writes or self._permit_writes)

    async def _restore_stale_select(self, observer: bool) -> bool:
        """(#1377) After a restart SEM's record names the live select with
        an old option, and the select reads that old option: the charge
        ended, or a cloud read still shows the old value while SEM's write
        is on its way. The old option goes out once, so that write cannot
        land later with no owner, and this pack's name goes. A select that
        shows the option is adoption's; any other value was set since and
        is left. True: settled; False: asked again (unreadable, observer)."""
        chosen = select_setup(self.config)
        if not chosen or self._touched_this_lifetime():
            return True
        entity, option = chosen
        if not await self.charge_record.running(entity, self._battery()):
            return True
        prior = await self.charge_record.prior_of(entity)
        state, options = read_select(self.hass, entity)
        if state is None or observer:
            return False
        if (prior is None or state != prior or prior not in options
                or prior == charge_option(self.hass, entity, option)):
            return True
        # no charge runs (the select reads its old option): the reserve SEM
        # raised goes back too — once the name goes, no stop comes for it
        await self._put_target_back()
        age = await self.charge_record.age_h(entity)
        if (not await self.charge_record.others(entity, self._battery())
                and (age is None or age <= self.ORPHAN_MAX_AGE_H)):
            await self._put_select_back(entity, option, prior, options)
            _LOGGER.info("Battery: %s reads '%s' after a restart — sent once "
                         "more, in case SEM's charge option still lands "
                         "(#1377)", entity, prior)
        await self.charge_record.left(entity, self._battery())
        return True

    async def _restore_stale_permit(self, observer: bool) -> bool:
        """(#1377) A crash between the permit and the select write leaves
        the permit on with the select at its old option: no charge runs, so
        the permit goes back. True: settled; False: asked again next cycle
        (unreadable, or observer mode, which sends nothing)."""
        permit = permit_switch(self.config)
        if (not permit or self._touched_this_lifetime()
                or await self.charge_record.prior_of(permit) is None):
            return True
        entity, option = cast("tuple[Any, ...]", select_setup(self.config))
        state, _ = read_select(self.hass, entity)
        if state is None or observer:
            return False
        if state == charge_option(self.hass, entity, option):
            return True                         # a charge runs: its stop
        # (#1377) the record says SEM turned it on: "off" goes out even
        # when it reads off, in case that "on" still lands
        return await self._put_permit_back(resend_off=True) is None

    async def _restore_one(self, entity: str, prior: str, option: str,
                           observer: bool) -> bool:
        """True: this record is settled (restored or nothing to do)."""
        state, options = read_select(self.hass, entity)
        if state is None or observer:
            return False
        age = await self.charge_record.age_h(entity)
        if age is not None and age > self.ORPHAN_MAX_AGE_H:
            # too old to trust: the select may serve another purpose now
            _LOGGER.warning("Battery: SEM's record for %s is %.0f h old — it "
                            "is dropped and the select is left as it is "
                            "(#1346)", entity, age)
            await self.charge_record.stopped(entity)
            return True
        if await self.charge_record.others(entity, self._battery()):
            await self.charge_record.left(entity, self._battery())
            return True
        if entity.startswith("switch."):                 # (#1377) the permit
            if state == "on" and prior == "off":
                await async_call_answered(          # (#1362) its "no" too
                    self.hass, "switch", "turn_off", {"entity_id": entity})
        elif option and state == charge_option(self.hass, entity, option):
            if prior not in options:
                self._select_failed(f"{entity} no longer lists '{prior}'")
                return False
            await async_call_answered(              # (#1362) its "no" too
                self.hass, "select", "select_option",
                {"entity_id": entity,
                 "option": listed_option(self.hass, entity, prior)})
            _LOGGER.info("Battery: %s put back to '%s' after a restart with "
                         "the charge select unset (#1346)", entity, prior)
        await self.charge_record.stopped(entity)
        return True

    async def get_status(self) -> ChargeStatus:
        """Read SOC from battery entity."""
        soc_entity = self.config.get("battery_soc_entity", "")
        current_soc = 0.0

        if soc_entity:
            state = self.hass.states.get(soc_entity)
            if state and state.state not in ("unknown", "unavailable"):
                try:
                    current_soc = finite_float(state.state)
                except (ValueError, TypeError):
                    pass

        if self._active and current_soc >= self._target_soc:
            return ChargeStatus(
                status=ChargeCommandStatus.TARGET_REACHED,
                current_soc=current_soc,
                target_soc=self._target_soc,
            )

        return ChargeStatus(
            status=ChargeCommandStatus.CHARGING if self._active else ChargeCommandStatus.IDLE,
            current_soc=current_soc,
            target_soc=self._target_soc,
        )


# ``create_charge_adapter`` (and its ``_has_integration`` helper) lived here
# until #659. It was a second brand-selection factory — same platform key,
# same auto-detect order — running in parallel with the live one,
# ``battery_adapters.adapter_for`` (called from coordinator.py). Nothing in
# production ever called this copy; only its own unit tests did, which is
# what kept it looking healthy.
#
# The classes above are NOT dead: each brand adapter (huawei.py, goodwe.py,
# generic.py) constructs its matching *ChargeAdapter directly to implement
# ``command_force_charge``. It is only the selection of which one to build
# that had two implementations, and this was the invisible one — the #651
# shape. Brand selection belongs in ``adapter_for``; add new platforms there.
