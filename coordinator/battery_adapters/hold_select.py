"""(#1362) A battery HELD by a select, not by a discharge limit.

Some inverters have no discharge-limit number; only a mode select with an
option that stops the battery giving (the loads run from the grid and the
battery rests). The user names the select and that option. SEM sets it to
hold the battery for a dearer hour and puts it back to what it showed before.

Asleep until BOTH settings are set, and only when no discharge-limit entity
is set: that number is the better control and keeps its own path.

A select says yes or no, never "500 W": SEM holds only when the decision is
0 W. Any other limit releases the hold, and the adapter says it cannot cap.

The record is ``ForcedChargeRecord`` (#1181), a second file: the same
prior-before-write rule and shared owners per pack, apart from the grid
charge's, so one restore never blocks the other (class 183).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Optional, cast

from homeassistant.util import dt as dt_util

from ...utils.answered_call import AnswerLate, async_call_answered, write_out
from ...utils.log_gate import log_on_change
from ...utils.select_option import listed_option
from .. import put_back_watch as pbw
from .charge_record import ForcedChargeRecord
from ...consts.role_lexicon import hold_charge_source, hold_option_order
from .charge_select import (
    AWAY_FOR_S, PUT_BACK_MAX_WAIT_S, SELECT_KEY as CHARGE_SELECT_KEY,
    SHOW_WITHIN_S, PutBackWait, read_select,
    select_setup)

_LOGGER = logging.getLogger(__name__)

HOLD_SELECT_KEY = "battery_hold_select_entity"
HOLD_OPTION_KEY = "battery_hold_select_option"
RECORD_KEY = "battery_hold_record"

#: what a hold that is waiting is answered with: not an error
SETTLING = "settling"

# The numbers below are limits on how hard SEM leans on a select. WHY: a
# mode select is often a cloud call, and some inverters keep a mode in
# flash memory that wears with every write; a limit that moves between 0 W
# and a cover must never turn into one write per cycle.

#: a hold, once set, stays at least this long, and a release waits as long
#: after a hold (Off, unload and a restore after a refusal never wait)
MIN_HOLD_S = 30 * 60.0
#: select writes SEM may make to the hold select in one local day (the
#: count is on disk and starts again at the day roll). A start over it
#: stays in the current option; a put-back is never held back by it: it
#: gives the battery back to the house (#1362). Nor is a grid charge.
MAX_WRITES_PER_DAY = 12
# (#1377) ``SHOW_WITHIN_S`` (60 s, shared with the charge select, imported
# above): the select must show the hold option that long after a write (a
# cloud integration is slow); then ONE re-send, then the hold is refused.
#: a battery that keeps discharging above this while the select shows the
#: hold option, for this long, ignores the hold: it is refused
DISCHARGE_REFUSE_W = 100.0
DISCHARGE_REFUSE_S = 5 * 60.0
#: after a refusal no hold is tried again for this long
REFUSAL_MEMORY_S = 24 * 3600.0
#: (#1362) a put-back that failed, or that the select does not show
#: ``SHOW_WITHIN_S`` after it went out, goes out again. The wait starts at
#: ``SHOW_WITHIN_S`` and doubles per try up to this, so a cloud that says
#: no for a minute (a rate limit) is asked again soon, and one that keeps
#: saying no is asked a few times an hour. A put-back never gives up: it
#: gives the battery back to the house.
# (imported above from ``charge_select``, shared with the charge select)
#: (#1362) a put-back the service took this many times while the select
#: still shows the hold option is left as it is, with a warning: the select
#: or a hand keeps it there, and SEM does not fight it
PUT_BACK_TAKEN_TRIES = 4


@dataclass
class _Back:
    """(#1362) One put-back on its way to its read."""
    tries: int = 0                      # writes tried
    taken: int = 0                      # writes the service took
    at: Optional[float] = None          # monotonic time of the last
    failed: Optional[str] = None        # why the last one failed
    #: after a failed try: since when the select reads the old option
    prior_since: Optional[float] = None


def _said(exc: BaseException) -> str:
    """(#1362) An error's words; a timeout has none, so its name."""
    return str(exc) or type(exc).__name__


def _failed(exc: BaseException) -> str:
    """(#1362) What a write that raised says: a late answer did not fail,
    it has not answered yet, and the write goes on."""
    if isinstance(exc, AnswerLate):
        return f"sent, {_said(exc)}"
    return f"failed: {_said(exc)}"


def refused_hold_option(config: Any) -> Optional[tuple[str, str, str]]:
    """(#1544) ``(select entity, option, order)`` when the hold option set by
    the user orders a discharge or a charge by its own words, else None. It
    would do the opposite of a hold, so SEM does not hold with it."""
    config = config or {}
    entity = str(config.get(HOLD_SELECT_KEY) or "").strip()
    option = str(config.get(HOLD_OPTION_KEY) or "").strip()
    order = hold_option_order(option) if entity and option else None
    return (entity, option, order) if order else None


def hold_option_text(refused: tuple[str, str, str]) -> str:
    """(#1544) Why SEM does not hold with that option."""
    entity, option, order = refused
    return (f"the option '{option}' of {entity} orders a {order}, so SEM "
            "does not hold the battery with it")


def hold_setup(config: dict[str, Any]) -> Optional[tuple[Any, ...]]:
    """``(select entity, hold option)`` when both are set, else None. The
    grid charge's own select is never the hold select: one entity, two
    meanings, one record. (#1544) Nor is an option that orders a discharge
    or a charge ever a hold."""
    config = config or {}
    entity = str(config.get(HOLD_SELECT_KEY) or "").strip()
    option = str(config.get(HOLD_OPTION_KEY) or "").strip()
    if not entity or not option:
        return None
    if entity == str(config.get(CHARGE_SELECT_KEY) or "").strip():
        return None
    if refused_hold_option(config) is not None:
        return None
    return entity, option


def guard_setup(config: dict[str, Any]) -> Optional[tuple[Any, ...]]:
    """(#1362) ``(charge-source select, its grid-charge option)`` when a hold
    select AND a charge select are both set, else None. The hold mode runs
    the house from the grid; on many inverters it then also charges the
    battery from the grid when the charge source allows it, so a hold must
    keep the charge source on an option without the grid."""
    if hold_setup(config) is None:
        return None
    return select_setup(config)


class SelectHold:
    """Holds one battery through the hold select and puts it back."""

    #: writes one hold may make: the write and ONE re-send
    WRITES_PER_ATTEMPT = 2
    #: the numbers, as attributes so a test can move them
    MIN_HOLD_S = MIN_HOLD_S
    SHOW_WITHIN_S = SHOW_WITHIN_S
    #: (#1377) the old option read after SEM's was shown counts this late
    AWAY_FOR_S = AWAY_FOR_S
    #: a record older than this is not acted on after a restart
    ORPHAN_MAX_AGE_H = 48.0

    def __init__(self, hass: Any, config: dict[str, Any]) -> None:
        self.hass, self.config = hass, config
        rec = config.get(RECORD_KEY)
        self.record = rec if isinstance(rec, ForcedChargeRecord) else ForcedChargeRecord()
        self.active = False
        #: a hold on this select was refused lately (read from the record)
        self.refused = False
        self._why = ""
        self._spent: str | None
        self._writes, self._seen, self._spent = 0, False, None
        self._wrote_at: Optional[float] = None
        #: (#1377) since when the select reads its old option after it
        #: showed the hold option
        self._away_since: Optional[float] = None
        self._discharging_since: Optional[float] = None
        self._adopted = False
        #: (#1362) the hold was asked for a grid charge: its put-back never
        #: waits for the minimum hold (that rule stops flip-flop, not a charge)
        self._for_charge = False
        #: (#1362) the grid charge's adapter, set by the battery adapter: one
        #: memory of what the user set on the charge source, for both
        self.source_view: Any = None
        #: (#1362) each put-back that went out and is not yet read back
        self._back: dict[str, _Back] = {}
        #: (#1362) entities a put-back write reached since last asked
        self._sent_ok: set[str] = set()
        #: (#1362) hold writes that raised in a row, when the last did, why
        self._hold_failed_at: float | None
        self._hold_fails, self._hold_failed_at, self._hold_why = 0, None, ""
        #: (#1362) the last hold write had no answer in time and went on
        self._hold_late = False
        #: (#1362, 21.12.2026) this pack holds through a hold option SEM's
        #: record names and this pack did not write (another pack's write,
        #: the last lifetime's)
        self._joined = False
        #: (#1362, review 2) this pack's own hold of the last lifetime,
        #: adopted: it is written again as before, not joined
        self._adopted_hold = False
        #: (#1362, 28.12.2026) why a put-back the select showed is not done
        #: yet (``put_back_watch``), or None
        self.watch_text: Optional[str] = None
        #: (#1362) ``(entity, option put back, option shown)`` once SEM has
        #: sent it as often as it may and leaves it: for the Repair
        self.watch_left: Optional[tuple[str, str, str]] = None
        #: (review 2) when the watch was last asked: a story nobody has
        #: asked about for a while (Off, watch only) is not told as true
        self._watch_at: Optional[float] = None

    def _battery(self) -> str:
        return str(self.config.get("battery_id", "") or "")

    def _own_write_out(self) -> bool:
        """(#1362) A write SEM sent to the hold select or to the charge
        source still waits for its answer. It was not cancelled and may
        still land: until it answers, no read is taken as its result, no
        record is dropped and no other write goes to either select."""
        return any(write_out(self.hass, e) for e in (
            (hold_setup(self.config) or ("",))[0],
            (guard_setup(self.config) or ("",))[0]) if e)

    def refused_text(self, entity: str) -> str:
        """(#1427) What a hold refused lately says — the hold's own error
        and the adapter's "cannot cap" answer use the same words."""
        return (f"{self._why or entity + ' did not hold the battery lately'}"
                " — no new hold for 24 h")

    def _fail(self, why: str) -> str:
        log_on_change(_LOGGER, f"hold_select:{self._battery()}", logging.WARNING,
                      "Battery: hold by select: %s (#1362)", why)
        return why

    def _since_write(self) -> float:
        at = self._wrote_at
        return float("inf") if at is None else time.monotonic() - at

    def _recent(self) -> bool:
        return self._since_write() < self.MIN_HOLD_S

    def forget(self) -> None:
        """The attempt ends: the next hold may write again."""
        self._writes, self._seen, self._spent = 0, False, None
        self._discharging_since = None
        self._for_charge = False
        self._away_since = None
        self._hold_fails = 0                    # (#1362)
        self._joined = self._adopted_hold = False
        # (#1362, review 2) a late hold write still out stays SEM's: a
        # release in between must not lose it before it lands
        self._hold_late = self._hold_late and self._own_write_out()

    @staticmethod
    def _day() -> str:
        return dt_util.now().date().isoformat()

    async def _select(self, entity: str, option: str) -> None:
        """The one select write: the option as the select lists it, counted
        for the day. Raises what the service raises. (#1362) It waits for
        the answer: sent without it, a cloud's "no" reached only Home
        Assistant's log, and SEM took its put-back as done."""
        listed = listed_option(self.hass, entity, option)
        try:
            await async_call_answered(
                self.hass, "select", "select_option",
                {"entity_id": entity, "option": listed})
        except Exception as exc:
            self._event(entity, "write", listed, _failed(exc))
            raise
        self._event(entity, "write", listed, "taken")
        if entity == (hold_setup(self.config) or ("",))[0]:
            # (#1362) the minimum hold is about the mode: the charge
            # source's write before a hold made the hold wait 30 min
            self._wrote_at = time.monotonic()
        await self.record.count_write(entity, self._day())

    def _event(self, entity: str, what: str, value: Any = None,
               result: Any = None) -> None:
        """(#1362) One line for the diagnostics. Never raises."""
        try:
            self.record.events.add(
                dt_util.now().isoformat(timespec="seconds"), entity, what,
                value, result)
        except Exception:  # noqa: BLE001 — a note never costs a cycle
            _LOGGER.debug("hold event not kept", exc_info=True)

    def _hold_waits(self) -> bool:
        """(#1362) A hold write raised lately and its wait is not over."""
        return bool(self._hold_fails) and (
            time.monotonic() - self._hold_failed_at  # type: ignore[operator]  # set together with the count of fails
            < self._retry_wait(self._hold_fails))

    async def _mode_write_waits(self, entity: str) -> Optional[str]:
        """(#1362) Why no first hold write can go out now (the minimum
        hold, a cloud's "no", the day's count), or None."""
        if self._recent() and not self._for_charge:
            return SETTLING
        if self._hold_waits():
            return self._hold_why
        return None if self._for_charge else await self._capped(entity)

    async def _capped(self, entity: str) -> Optional[str]:
        """Text when today's writes to this select are used up."""
        if await self.record.writes_on(entity, self._day()) < MAX_WRITES_PER_DAY:
            return None
        return self._fail(f"{entity} has had {MAX_WRITES_PER_DAY} writes from "
                          "SEM today — it stays as it is until tomorrow")

    async def read_refusal(self) -> None:
        """(#1427) Is a hold refused lately? Reads only. Watch-only never
        tries a hold, which is where the refusal is read, so its list asks
        here before it shows a 0 W hold."""
        chosen = hold_setup(self.config)
        if chosen is None:
            return
        at = await self.record.refused_at(chosen[0])
        self.refused = at is not None and (time.time() - at) < REFUSAL_MEMORY_S

    async def _read_refusal(self, entity: str) -> None:
        at = await self.record.refused_at(entity)
        self.refused = at is not None and (time.time() - at) < REFUSAL_MEMORY_S
        if at is not None and not self.refused:
            await self.record.clear_refusal(entity)

    async def hold(self, pack_w: Optional[float] = None,
                   for_charge: bool = False) -> Optional[str]:
        """None: the battery is held. ``SETTLING``: not yet, no error. Any
        other text: why it is not. ``pack_w`` is this battery's own power
        (SEM's sign: below 0 is discharge), for the check that the inverter
        keeps the hold. Nothing is written when the select cannot be read or
        does not list the option, and a select that shows it is not written."""
        chosen = hold_setup(self.config)
        if chosen is None:
            return "no hold select set"
        entity, option = chosen
        self._for_charge = for_charge
        self.watch_text = self.watch_left = None    # (#1362) a hold is asked
        if self._own_write_out():
            # (#1362) a write of SEM's has had no answer yet: what the
            # selects show says nothing about it, so nothing is decided
            return SETTLING
        await self._read_refusal(entity)
        if self.refused:
            await self._release(entity, option, urgent=True)
            return self._fail(self.refused_text(entity))
        state, options = read_select(self.hass, entity)
        if state is None:
            if not await self.record.running(entity, self._battery()):
                await self._unguard()           # never half a hold
            return self._fail(f"{entity} is unavailable — SEM cannot ask it, "
                              "so the battery is not held")
        wanted = listed_option(self.hass, entity, option)
        if wanted not in options:
            return self._fail(f"{entity} does not list '{option}'")
        if for_charge:
            # (#1362) a grid charge needs the charge option: the charge
            # adapter writes it, with the user's own value as its prior
            await self._unguard(for_charge=True)
        else:
            if state != wanted and not self._writes and not self._spent:
                # (#1362) no mode write can go out now: the charge source
                # is not set for a hold that does not come
                waits = await self._mode_write_waits(entity)
                if waits is not None:
                    return waits
            blocked = await self._guard(entity)
            if blocked is not None:
                if await self.record.running(entity, self._battery()):
                    await self._release(entity, option, urgent=True)
                return self._fail(blocked)
        if state == wanted:
            if self._hold_late and not self._writes:
                # (#1362) the hold write that had no answer in time landed:
                # it is SEM's write, with its time, like one answered at once
                self._writes, self._wrote_at = 1, self._hold_failed_at
                self._hold_fails, self._hold_late = 0, False
            # (#1377) seen once a read SHOW_WITHIN_S after the write still
            # shows it: a cloud select shows a write at once, before a poll
            if self._writes and self._since_write() >= self.SHOW_WITHIN_S:
                self._seen = True
            self._away_since = None
            return await self._join(entity, pack_w)
        return await self._not_shown(entity, option, wanted, state)

    def readable(self) -> bool:
        """(#1362) The hold select gives a value now."""
        chosen = hold_setup(self.config)
        return chosen is not None and read_select(self.hass, chosen[0])[0] is not None

    def shows(self) -> bool:
        """(#1362) The hold select shows the hold option now."""
        chosen = hold_setup(self.config)
        if chosen is None:
            return False
        state, _ = read_select(self.hass, chosen[0])
        return state is not None and state == listed_option(self.hass, *chosen)

    async def _not_shown(self, entity: str, option: str, wanted: str,
                         state: str) -> Optional[str]:
        if self._spent:
            return self._spent
        went_back = (f"{entity} went back to '{state}' by itself — SEM "
                     "does not hold it again")
        # (#1362, 21.12.2026) a pack that joined a hold SEM's record names
        # (another pack's write, or the last lifetime's) and wrote nothing
        # itself: with no write of its own it wrote the hold option again,
        # over the user's hand change, and its first-write path dropped the
        # other pack's name from the record
        joined = (self._joined and not self._writes
                  and await self.record.running(entity, self._battery()))
        if self._writes or joined:
            # (#1377) neither SEM's option nor the old one: set since, and a
            # cloud read only lags to the old one — over at once, seen or not
            prior = await self.record.prior_of(entity)
            if prior is not None and state != prior:
                return await self._give_up(entity, went_back)
        if (self._writes and self._seen) or joined:
            if await self._away_waits(entity, state, wanted):
                return SETTLING
            return await self._give_up(entity, went_back)
        if self._writes:                        # a write waits to be shown
            if self._since_write() < self.SHOW_WITHIN_S:
                return SETTLING
            if self._writes >= self.WRITES_PER_ATTEMPT:
                return await self._refuse(
                    entity, option, f"{entity} did not show '{wanted}' after "
                    "a second write — the hold is refused")
        elif self._recent() and not self._for_charge:
            return SETTLING
        if self._hold_waits():
            return self._hold_why               # (#1362) a cloud's "no" waits
        # (#1362) a grid charge the plan booked is not held back by the
        # day's count: a night of holds used it up by 22:00 and the cheap
        # hours went by with no charge. Its writes still count, and its own
        # limits stay: two writes per attempt, then a refusal for 24 h.
        capped = None if self._for_charge else await self._capped(entity)
        return capped or await self._write(entity, wanted, state)

    async def _join(self, entity: str, pack_w: Optional[float]) -> Optional[str]:
        """The select shows the option. A hold SEM's record names (another
        pack's) gains this pack as an owner; any other is the user's and is
        left alone. A hold of SEM's is watched against the pack's own power."""
        if await self.record.prior_of(entity) is None:
            watch = await self.record.watch_of(entity)
            state = read_select(self.hass, entity)[0]
            if watch is None or not watch.sent or state != watch.sem_value:
                # (#1426) the user's hold: nothing is saved or written.
                # (review 2) Also with a watch that never had to send: no
                # reading said the put-back was lost, so a hold option on
                # the select is a hand's
                self.active = False
                return None
            # (#1362, 28.12.2026) the hold option of a put-back that never
            # reached the inverter (SEM had to send it again): it is SEM's,
            # with the option to put back
            if not await self.record.started(
                    entity, self._battery(), prior=watch.back,
                    option=watch.sem_value):
                return self._fail("SEM could not save its record")
            self._event(entity, "hold", state, "SEM's own, never put back")
        if not await self.record.started(entity, self._battery()):
            return self._fail("SEM could not save its record")
        await self.record.watch_end(entity)     # (#1362) held again
        self._back.pop(entity, None)            # (#1362) held again
        if not self._writes and not self._adopted_hold:
            self._joined = True                 # (#1362) not this pack's write
        self.active = True
        return await self._watch(entity, pack_w)

    async def _watch(self, entity: str, pack_w: Optional[float]) -> Optional[str]:
        """A battery that goes on discharging while the select shows the hold
        option is not held: after ``DISCHARGE_REFUSE_S`` the hold is refused.
        No reading keeps the count; a pack under the limit ends it."""
        if pack_w is None:
            return None
        if pack_w >= -DISCHARGE_REFUSE_W:
            self._discharging_since = None
            return None
        now = time.monotonic()
        if self._discharging_since is None:
            self._discharging_since = now
        if now - self._discharging_since < DISCHARGE_REFUSE_S:
            return None
        option = (hold_setup(self.config) or ("", ""))[1]
        return await self._refuse(
            entity, option, f"{entity} shows the hold option but the battery "
            f"still gives {abs(pack_w):.0f} W — the hold is refused")

    async def _refuse(self, entity: str, option: str, why: str) -> str:
        """The inverter does not keep the hold: no new hold for 24 h, and the
        select goes back to what it showed before."""
        await self.record.refuse(entity)
        self.refused, self._why = True, why
        await self._send_prior_once(entity)         # (#1377) never shown
        await self._release(entity, option, urgent=True)
        return self._fail(why)

    async def _away_waits(self, entity: str, state: str, wanted: str) -> bool:
        """(#1377) The select showed the hold option and reads the option it
        had before SEM's write: a cloud read may show that for minutes after
        a write that landed. True: wait, write nothing, until it has read so
        for ``AWAY_FOR_S``. Any other option is a change made since."""
        prior = await self.record.prior_of(entity)
        if prior is None or state != prior or prior == wanted:
            return False
        now = time.monotonic()
        if self._away_since is None:
            self._away_since = now
        if now - self._away_since >= self.AWAY_FOR_S:
            return False
        log_on_change(_LOGGER, f"hold_select_away:{entity}", logging.INFO,
                      "Battery: %s reads '%s' again — SEM waits up to %d min "
                      "for '%s' before it ends the hold: a cloud read can "
                      "show the old value for minutes (#1377)", entity, state,
                      int(self.AWAY_FOR_S // 60), wanted)
        return True

    async def _send_prior_once(self, entity: str) -> None:
        """(#1377) A hold SEM wrote ends while the select reads its old
        option: that option goes out once more, so a hold write still on its
        way in the cloud cannot land later with no one to put it back. A
        select that shows it is not changed by it; a value set since is the
        user's; a select another pack holds is left. Never raises."""
        if not self._writes:
            return
        try:
            prior = await self.record.prior_of(entity)
            state, options = read_select(self.hass, entity)
            if (prior is None or state != prior or prior not in options
                    or await self.record.others(entity, self._battery())):
                return
            await self._select(entity, prior)
        except Exception:  # noqa: BLE001 — the end has happened regardless
            _LOGGER.debug("old hold option not sent again", exc_info=True)

    async def _give_up(self, entity: str, why: str) -> str:
        self._spent = why
        self.active = False
        await self._send_prior_once(entity)         # (#1377)
        await self.record.left(entity, self._battery())
        await self._unguard()
        return self._fail(why)

    async def _write(self, entity: str, wanted: str, state: str) -> Optional[str]:
        retry = self._writes > 0
        self._joined = False                    # (#1362) this pack's own write
        if not retry:
            await self.record.stopped(entity)   # a name from a hold that ended
            saved = await self.record.started(
                entity, self._battery(), prior=state, option=wanted)
            if not saved:                       # saved BEFORE the write
                return self._fail("SEM could not save its record")
            await self.record.watch_end(entity)     # (#1362) a new hold
        self._back.pop(entity, None)            # (#1362) SEM's again
        try:
            await self._select(entity, wanted)
        except Exception as exc:  # noqa: BLE001
            # (#1362) a cloud's "no" (a rate limit, a timeout) is not the
            # inverter refusing the hold: it does not count toward the
            # refusal, and goes out again after a wait that doubles. It
            # counts for the day, which bounds the tries. The record keeps
            # SEM's name, so a write that lands late is still put back.
            self._hold_fails += 1
            self._hold_failed_at = time.monotonic()
            # (#1362) a late answer: the write goes on and may land, so the
            # hold may be in force (the unload hands it back)
            self._hold_late = isinstance(exc, AnswerLate)
            if self._hold_late:
                self.active = True
            self._hold_why = self._fail(f"write {_failed(exc)} — SEM "
                                        "tries again")
            await self.record.count_write(entity, self._day())
            return self._hold_why
        self._hold_fails, self._hold_late = 0, False
        self._writes += 1
        self._discharging_since = None
        self.active = True
        return None

    async def _guard(self, hold_entity: str) -> Optional[str]:
        """(#1362) Keep the charge source off the grid for the hold. None:
        the hold may go on (no charge select, it already shows an option
        without the grid, or SEM set one). Text: no hold — the select
        cannot be read, or no option is surely without the grid (a Repair
        says so, and the user picks the charge source)."""
        from ..repair_issues import (
            clear_battery_hold_would_charge, raise_battery_hold_would_charge)
        g = guard_setup(self.config)
        if g is None:
            return None
        src, charge = g
        state, options = read_select(self.hass, src)
        if state is None:
            return (f"{src} is unavailable — SEM cannot check that the hold "
                    "takes no grid charge, so the battery is not held")
        if await self.record.running(src, self._battery()):
            shown = await self._guard_option(src)
            if shown is not None and state == shown:
                return None                     # SEM's guard still shows
        # (#1362) the user's value, not a read of SEM's own: right after
        # the charge put the source back, a slow read still shows the charge
        # option, and saved as the prior it would come back after the hold
        state = await self._source_as_user_sees(src, state)
        verdict, target = hold_charge_source(
            options, state, listed_option(self.hass, src, charge))
        if verdict == "keep":
            clear_battery_hold_would_charge(self.hass, src)
            return None
        if verdict == "none":
            raise_battery_hold_would_charge(
                self.hass, src, hold_entity=hold_entity, state=state)
            return (f"{src} shows '{state}', which lets the inverter charge "
                    "from the grid during a hold, and no option is surely "
                    "without the grid — the battery is not held")
        clear_battery_hold_would_charge(self.hass, src)
        if not await self.record.running(src, self._battery()):
            if not await self.record.started(
                    src, self._battery(), prior=state, option=target):
                return "SEM could not save its record"
        self._back.pop(src, None)               # (#1362) SEM's again
        try:
            await self._select(src, target)
        except Exception as exc:  # noqa: BLE001
            # (#1362) a write still out may land: SEM's name stays on it,
            # so it is put back after
            if (not write_out(self.hass, src)
                    and read_select(self.hass, src)[0] != target):
                await self.record.left(src, self._battery())
            return f"{src}: write {_failed(exc)} — the battery is not held"
        _LOGGER.info("Battery: %s set to '%s' for the hold, so the inverter "
                     "takes no grid charge; it goes back to '%s' after (#1362)",
                     src, target, state)
        return None

    async def _source_as_user_sees(self, src: str, state: str) -> str:
        """(#1362) The charge source as the user set it: the charge
        adapter's memory of its own put-back. Never raises."""
        if self.source_view is None:
            return state
        try:
            seen = await self.source_view.user_value(src, state)
        except Exception:  # noqa: BLE001 — a hint, never a reason to fail
            _LOGGER.debug("charge source memory not read", exc_info=True)
            return state
        return seen if seen is not None else state

    async def _guard_option(self, src: str) -> Optional[str]:
        for entity, _prior, option in await self.record.select_records(
                self._battery()):
            if entity == src:
                return cast("Optional[str]", option)
        return None

    async def _unguard(self, for_charge: bool = False) -> None:
        """(#1362) Put the charge source back to what it showed before the
        hold — only while it still shows SEM's option: a choice made since
        is the user's. The mode goes back first: while SEM's record still
        names the mode select (a pack holds it, or its put-back is not read
        back), the source keeps SEM's option — the hold mode with a mains
        source charges from the grid.
        Then any pack puts it back, whichever pack set it; a grid charge
        (``for_charge``) needs it back at once. Followed to its read like
        the mode (``_follow_back``). Never raises."""
        try:
            g = guard_setup(self.config)
            if g is None:
                return
            src = g[0]
            chosen = hold_setup(self.config)
            if self._own_write_out():
                return                          # put back once it answers
            if not for_charge and chosen is not None:
                if await self.record.others(chosen[0], ""):
                    # the mode is not back: a pack holds it, or its put-back
                    # has not been read back. Never the live read alone: a
                    # cloud select can show an option it refused.
                    return
                mode_now = read_select(self.hass, chosen[0])[0]
                if mode_now is None or mode_now == listed_option(self.hass, *chosen):
                    # (review 3) nor while it shows the hold option with no
                    # record: a put-back SEM left after its tries
                    return
            if not await self.record.others(src, ""):
                return
            prior = await self.record.prior_of(src)
            option = await self.record.option_of(src)
            state, options = read_select(self.hass, src)
            if state is None:
                return                          # put back when it answers
            if option is None or prior is None or prior not in options:
                await self._back_done(src)
                return
            self._sent_ok.discard(src)
            why = await self._follow_back(src, option, prior)
            if src in self._sent_ok and self.source_view is not None:
                # (#1362) the charge's next start reads the user's value
                # while a slow read still shows the hold's
                await self.source_view.note_put_back(src, option, prior)
            self._sent_ok.discard(src)
            if why not in (None, SETTLING):
                log_on_change(_LOGGER, f"hold_unguard:{src}", logging.WARNING,
                              "Battery: %s not put back to '%s' after the "
                              "hold: %s (#1362)", src, prior, why)
        except Exception:  # noqa: BLE001 — a put-back never costs a cycle
            _LOGGER.debug("charge source not put back after the hold",
                          exc_info=True)

    async def release(self, urgent: bool = True,
                      pack_w: Optional[float] = None,
                      idle_soc: Optional[float] = None) -> Optional[str]:
        """Put the select back to what it showed before SEM's hold, but only
        while it still shows the hold option: a choice made by hand since is
        the user's. A select another pack still holds goes back with the
        last of them. None: nothing is left to put back. Not ``urgent``
        (normal, a partial limit) waits out the minimum hold and the day's
        write limit; Off, an unload and a refusal never wait."""
        chosen = hold_setup(self.config)
        urgent = urgent or self._for_charge     # (#1362) a charge's put-back
        self.forget()
        if chosen is None:
            return None
        entity, option = chosen
        err = await self._release(entity, option, urgent)
        if err is None:
            await self._unguard()               # mode first, then the source
            # (#1362) the select shows the put-back: is the battery back?
            self.watch_text = await self._watch_step(entity, pack_w, idle_soc)
        else:
            self.watch_text = self.watch_left = None
        return err

    async def _watch_step(self, entity: str, pack_w: Optional[float],
                          idle_soc: Optional[float]) -> Optional[str]:
        """(#1362, 28.12.2026) One cycle of the watch on a put-back the
        select showed (``put_back_watch``): done once a pack gives the house
        power; sent again while the pack sends nothing although the house
        buys, or while the select shows the hold option again. None: done,
        or nothing to say. Text: why the battery is not back. Never raises."""
        try:
            self._watch_at = time.monotonic()
            watch = await self.record.watch_of(entity)
            if watch is None:
                self.watch_left = None
                return None
            if self._own_write_out():
                return self.watch_text          # nothing is read as its result
            shown, options = read_select(self.hass, entity)
            now, was_left = time.monotonic(), watch.left
            what, why = pbw.step(watch, shown, pbw.effect_of(pack_w, idle_soc),
                                 now, time.time())
            if what is pbw.Step.DONE:
                self._event(entity, "put back", shown, "done")
                await self.record.watch_end(entity)
                self.watch_left = None
                return None
            if what is pbw.Step.SEND and watch.back not in options:
                what, why = pbw.Step.KEEP, (
                    f"no longer lists '{watch.back}' — set it by hand")
            if what is pbw.Step.SEND:
                pbw.sent(watch, now)
                try:
                    await self._select(entity, watch.back)
                except Exception as exc:  # noqa: BLE001 — sent again later
                    why = f"{why} ({_failed(exc)})"
                await self.record.watch_save()
            if watch.left:
                if not was_left:
                    self._event(entity, "put back", shown, "left")
                    await self.record.watch_save()
                self.watch_left = (entity, watch.back,
                                   "unavailable" if shown is None else shown)
            if why is None:
                return None
            return self._fail(f"{entity} {why}")
        except Exception:  # noqa: BLE001 — a watch never costs a cycle
            _LOGGER.debug("put-back watch failed", exc_info=True)
            self.watch_left = None
            return None

    #: a left story is told this long after the watch was last asked
    WATCH_TOLD_S = 15 * 60.0

    def left_story(self) -> Optional[tuple[str, str, str]]:
        """(#1362) ``watch_left`` while the watch is still being asked."""
        if (self.watch_left is None or self._watch_at is None
                or time.monotonic() - self._watch_at > self.WATCH_TOLD_S):
            return None
        return self.watch_left

    async def _release(self, entity: str, option: str, urgent: bool) -> Optional[str]:
        if not await self.record.running(entity, self._battery()):
            self.active = False
            self._back.pop(entity, None)
            return None
        if self._own_write_out():
            # (#1362) a hold or put-back of SEM's has had no answer yet and
            # may still land: nothing is read, sent or dropped until it has
            return SETTLING
        # (#1362) a put-back gives the battery back to the house: the day's
        # write limit never holds it back, only the writes that take it away.
        # One that went out is followed to its end, with no new wait.
        if not urgent and entity not in self._back and self._recent():
            return SETTLING
        if await self.record.others(entity, self._battery()):
            await self.record.left(entity, self._battery())
            self._back.pop(entity, None)
            self.active = False
            return None
        prior = await self.record.prior_of(entity)
        return await self._put_back(entity, option, prior or "", urgent)

    async def _put_back(self, entity: str, option: str, prior: str,
                        urgent: bool = False) -> Optional[str]:
        """(#1362) The mode select goes back to ``prior`` and is followed to
        its read (``_follow_back``): a put-back the cloud refused, or one it
        took and did not do, keeps the battery held. A refusal that reached
        only Home Assistant's log left the house on the grid for hours.
        None: done. ``SETTLING``: sent, its read is not due yet — and Off
        and the unload (``urgent``, they ask once) wait for that read. Text:
        why the battery is still held."""
        shown = listed_option(self.hass, entity, option)
        state, options = read_select(self.hass, entity)
        if state is None:
            return self._fail(f"{entity} is unavailable — it is put back "
                              "when it answers")
        if state == shown and prior not in options:
            self.active = True
            return self._fail(f"{entity} no longer lists '{prior}' — "
                              "the battery stays held until you set it")
        why = await self._follow_back(entity, shown, prior)
        self.active = (why is not None
                       and read_select(self.hass, entity)[0] == shown)
        if why is None and urgent and entity in self._back:
            return SETTLING
        if why in (None, SETTLING):
            return why
        return self._fail(why)

    async def _follow_back(self, entity: str, shown: str, prior: str) -> Optional[str]:
        """(#1362) Put ``entity`` back from SEM's ``shown`` to ``prior`` and
        follow it until a read shows it. None: done, the record dropped the
        entity — or it reads back and waits for one more read. ``SETTLING``:
        sent, and it still shows ``shown``. Text: not back.

        A cloud select shows a write at once, before its next read says the
        inverter took it, so no single read ends this:

        - It shows ``shown``: ``prior`` goes out again after ``_retry_wait``.
          Once the service took ``PUT_BACK_TAKEN_TRIES`` of them and the
          select still shows ``shown``, it is left, with a warning: the
          select or a hand keeps it, and SEM does not fight it.
        - It shows another option: done once SEM's last put-back is
          ``SHOW_WITHIN_S`` old. After a put-back that FAILED, a read of
          ``prior`` may be the cloud's copy of the write it refused: it
          goes out again, and the read counts once it has lasted
          ``AWAY_FOR_S``. Any other option is the user's."""
        state, _ = read_select(self.hass, entity)
        back = self._back.get(entity)
        now = time.monotonic()
        if state != shown:
            if back is None or back.failed is None or state != prior:
                return await self._back_read(entity)
            if back.prior_since is None:
                back.prior_since = now
            if now - back.prior_since >= self.AWAY_FOR_S:
                return await self._back_done(entity)
            return await self._send_back(entity, prior)
        if back is not None:
            back.prior_since = None
            if (back.taken >= PUT_BACK_TAKEN_TRIES
                    and now - back.at >= self._retry_wait(back.tries)):  # type: ignore[operator]  # a put-back that was taken has its time
                await self._back_done(entity, left=True)
                return (f"{entity} still shows '{shown}' after SEM put back "
                        f"'{prior}' {back.taken} times — SEM leaves it; set "
                        "it by hand if it should not hold the battery")
        why = await self._send_back(entity, prior)
        if why is not None:
            return why
        if read_select(self.hass, entity)[0] != shown:
            return await self._back_read(entity)
        if self._back[entity].tries >= 2:
            return (f"{entity} still shows '{shown}' after SEM put back "
                    f"'{prior}' — SEM sends it again")
        return SETTLING

    async def _back_read(self, entity: str) -> Optional[str]:
        """The select shows another option than SEM's: back, as far as the
        decisions go. The record drops the entity once SEM's last put-back
        is ``AWAY_FOR_S`` old (review 3: a cloud that polls slower than a
        minute showed the hold option again after a minute of the old
        one); until then it stays, a later release reads it again, and a
        read of the hold option sends the put-back again."""
        back = self._back.get(entity)
        if (back is not None and back.at is not None
                and time.monotonic() - back.at < max(self.SHOW_WITHIN_S,
                                                     self.AWAY_FOR_S)):
            await self._watch_begin(entity, back)   # (#1362) asked from now
            return None
        return await self._back_done(entity)

    async def _watch_begin(self, entity: str, back: Optional[_Back],
                           left: bool = False) -> None:
        """(#1362, 28.12.2026) The mode select shows a put-back SEM sent:
        from here the battery is asked whether it is back
        (``put_back_watch``). One watch per put-back; ``left`` marks one SEM
        sent as often as it may while the select kept the hold option."""
        chosen = hold_setup(self.config)
        if (back is None or not back.tries or chosen is None
                or entity != chosen[0]):
            return
        watch = await self.record.watch_of(entity)
        if watch is not None:
            if left and not watch.left:
                watch.left, watch.sent = True, max(watch.sent, back.taken)
                await self.record.watch_save()
            return
        prior = await self.record.prior_of(entity)
        if not prior:
            return
        await self.record.watch_start(
            entity, listed_option(self.hass, *chosen), prior, time.time(),
            sent=back.taken if left else 0, left=left)
        self._event(entity, "put back", prior,
                    "left" if left else "shown, watched")

    async def _back_done(self, entity: str, left: bool = False) -> Optional[str]:
        """The read rule is met: the record drops the entity. (#1362,
        28.12.2026) A put-back SEM sent to the mode select is watched from
        here until the battery gives the house power: a cloud select shows
        a write the inverter never got. ``left``: SEM sent it as often as it
        may and the select still shows the hold option."""
        await self._watch_begin(entity, self._back.pop(entity, None), left)
        await self.record.stopped(entity)
        return None

    def _retry_wait(self, tries: int) -> float:
        """(#1362) The wait before the next try after ``tries`` tries:
        ``SHOW_WITHIN_S``, doubled per try, up to ``PUT_BACK_MAX_WAIT_S``."""
        return min(self.SHOW_WITHIN_S * 2 ** max(0, tries - 1),
                   PUT_BACK_MAX_WAIT_S)

    async def _send_back(self, entity: str, prior: str) -> Optional[str]:
        """(#1362) One put-back write of ``prior``, when one is due: the
        first at once, each next one after ``_retry_wait``. The day's write
        count never holds it back: it gives the battery back to the house.
        None: it went out, or the last one did and waits. Text: the last
        one failed."""
        back = self._back.setdefault(entity, _Back())
        now = time.monotonic()
        if back.at is not None and now - back.at < self._retry_wait(back.tries):
            return back.failed
        back.tries, back.at = back.tries + 1, now
        try:
            await self._select(entity, prior)
        except Exception as exc:  # noqa: BLE001 — tried again after the wait
            back.failed = f"put back {_failed(exc)} — SEM tries again"
            return back.failed
        back.failed, back.taken = None, back.taken + 1
        self._sent_ok.add(entity)
        if back.tries > 1:
            _LOGGER.info("Battery: %s set to '%s' again, try %d (#1362)",
                         entity, prior, back.tries)
        return None

    async def adopt(self) -> None:
        """Before the decisions after a restart: a hold SEM's record names
        for this pack, still shown by the select, is active again, so the
        unload hand-back and the next release see it. Reads only; asked
        again until the select can be read."""
        chosen = hold_setup(self.config)
        if self._adopted or chosen is None:
            return
        entity, option = chosen
        if self._own_write_out():
            return                  # (#1362) a write of the last lifetime
        if not await self.record.running(entity, self._battery()):
            self._adopted = True
            await self._unguard()               # (#1362) no hold, no guard
            return
        state, _ = read_select(self.hass, entity)
        if state is None:
            return
        self._adopted = True
        if state == listed_option(self.hass, entity, option):
            self.active = True
            self._adopted_hold = True
        else:
            # (#1362, 28.12.2026) the last lifetime's put-back shows: it is
            # watched until the battery gives power, like one of this lifetime
            prior = await self.record.prior_of(entity)
            await self.record.left(entity, self._battery())
            if prior and not await self.record.others(entity, ""):
                await self.record.watch_start(
                    entity, listed_option(self.hass, entity, option), prior,
                    time.time())

    async def restore_orphan(self, observer: bool = False) -> None:
        """A restart with the hold settings cleared: the record still names a
        select this pack turned to the hold option. Put it back once if it
        still shows that option, then drop the name. Observer mode sends
        nothing and keeps the record. Never raises."""
        if getattr(self, "_orphans_settled", False):
            return
        wait = getattr(self, "_orphan_wait", None)
        if wait is None:
            wait = self._orphan_wait = PutBackWait()
        if not wait.due(time.monotonic()):
            return                              # (#1496) a "no" waits
        try:
            live = {(hold_setup(self.config) or ("",))[0],
                    (guard_setup(self.config) or ("",))[0]}
            for entity, prior, option in await self.record.select_records(
                    self._battery()):
                if entity not in live and not await self._restore_one(
                        entity, prior, option, observer):
                    return                      # asked again next cycle
            self._orphans_settled = True
        except Exception as err:  # noqa: BLE001 — a record never costs a cycle
            secs = wait.failed(time.monotonic())
            if wait.said():
                _LOGGER.warning("Battery: the hold select was not put back "
                                "after a restart (try %d): %s — sent again in "
                                "%.0f s (#1496)", wait.tries, err, secs)
            else:
                _LOGGER.debug("orphan hold not restored", exc_info=True)

    async def _restore_one(self, entity: str, prior: str, option: str,
                           observer: bool) -> bool:
        """True: this record is settled (restored or nothing to do)."""
        state, options = read_select(self.hass, entity)
        if state is None or observer:
            return False
        age = await self.record.age_h(entity)
        if age is not None and age > self.ORPHAN_MAX_AGE_H:
            _LOGGER.warning("Battery: SEM's hold record for %s is %.0f h old — "
                            "dropped, the select is left as it is (#1362)",
                            entity, age)
            await self.record.stopped(entity)
            return True
        if await self.record.others(entity, self._battery()):
            await self.record.left(entity, self._battery())
            return True
        if option and state == listed_option(self.hass, entity, option):
            if prior not in options:
                self._fail(f"{entity} no longer lists '{prior}'")
                return False
            await self._select(entity, prior)
            _LOGGER.info("Battery: %s put back to '%s' after a restart with "
                         "the hold select unset (#1362)", entity, prior)
        await self.record.stopped(entity)
        return True
