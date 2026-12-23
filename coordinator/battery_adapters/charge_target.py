"""(#1180) The pack's charge-target number, put back after a forced charge.

GoodWe and the generic switch setup write SEM's charge target into the
``battery_target_soc_entity`` number when a grid charge starts. On many
inverters that number is the pack's standing upper limit
(``soc_upper_limit``, ``battery_max_charge_soc`` …). The stop turned the
switch or the mode back and never wrote the old value back, so a night
charge to 60 % left the pack stopping at 60 % on every sunny day after.

The rules came with charge pacing (#949, #820; removed in #1529):

* the value is SAVED before SEM's first write and PUT BACK on the stop;
* the saved value is PERSISTED, so the next lifetime adopts it instead of
  saving SEM's own 60 % as the user's value (an HA restart never unloads
  the entry, so the number keeps SEM's value across it);
* a number whose value cannot be read is never written: the saved value is
  the only way back. Nor is one whose record could not be read or saved;
* EVERY value SEM wrote since the save is remembered, and a number reading
  any of them is SEM's write not yet read back, never the user's setting
  (class 95). A target can rise during a charge (60, then 70), and two
  packs on one number can ask for two;
* the put-back is not done when it is sent, but when a read shows it
  landed. Until then it is PENDING: tried again on a cycle with no forced
  charge, at most ``MAX_TRIES`` times ``RETRY_S`` apart, never by sending
  the whole stop again (class 108). A number that reads neither SEM's
  values nor the saved one was set by the user: that ends it too, and the
  memory of SEM's values is dropped at once;
* (#1426) a put-back that reads back keeps the memory, with nothing
  sent: a cloud number (Tesla Fleet) shows a write at once, and its next
  poll can show SEM's value again for minutes. A start in that time takes
  such a read as SEM's, not as the user's. (#1429) The memory ends once
  the put-back, or SEM's value, has read ``LANDED_KEEP_S`` with no read of
  the other: a read of the other starts the time again. So a poll that
  shows SEM's value late, and for long, is still SEM's; and a user who
  picks one of SEM's values on purpose is not overruled after that time.

ONE hold per config entry, keyed by the ENTITY and shared by every
battery: there is no per-battery target list, so two packs behind one
inverter write the same number. A hold per battery would let the second
pack save the first one's 60 % as its own value to put back.

The store is injected at runtime and duck-typed (``async_load`` /
``async_save``), so this module stays free of Home Assistant imports.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, TYPE_CHECKING

from ...utils.answered_call import (
    AnotherWriteOut, AnswerLate, async_call_answered, late_answer, write_out)
from ...utils.log_gate import log_on_change

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


@dataclass
class _Target:
    #: the value to put back (as SEM found it); None = lost
    prior: Optional[float]
    #: every value SEM wrote since the save
    sent: list[Any] = field(default_factory=list)
    #: SEM's value is on the number now (a charge holds it)
    held: bool = False
    #: the put-back has not been seen to land
    pending: bool = False
    #: put-backs sent while pending, and when the last one went
    tries: int = 0
    tried_at: Optional[float] = None
    #: held in the last lifetime: read again before SEM writes over it
    adopted: bool = False
    #: (#1426) when (epoch s) the put-back read back; the memory of SEM's
    #: values is kept ``LANDED_KEEP_S`` after it, nothing is sent. (#1429)
    #: Since when the number has read what it reads now: the put-back, or
    #: (``landed_sem``) one of SEM's values
    landed_at: Optional[float] = None
    landed_sem: bool = False
    #: (#1439 r2) the value SEM wrote last in this hold: the one in force.
    #: ``sent`` can carry values of an earlier hold (a put-back still in
    #: memory), so its highest is not what the number holds now
    last: Optional[float] = None
    #: (#1516) the value of SEM's last write when its answer came late (the
    #: write went on); read once it has answered. In memory only
    late: Optional[float] = None


def _as_number(raw: Any) -> Optional[float]:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _wire(value: float) -> float:
    """Whole numbers go out as int, as the charge target always did."""
    return int(value) if float(value).is_integer() else float(value)


class ChargeTargetHold:
    """What SEM put on each charge-target number, and what goes back."""

    #: a put-back the number has not taken is sent again no faster than this
    RETRY_S: float = 300.0
    #: …and no more often than this, then SEM says so and stops
    MAX_TRIES: int = 3
    #: the longest a put-back may hold the cycle
    SEND_TIMEOUT_S: float = 10.0
    #: (#1426) after a put-back read back, a read of SEM's value is still
    #: SEM's until the put-back or SEM's value has read this long with no
    #: read of the other (#1429): the cloud wait of the mode and permit
    #: (``charge_select.AWAY_FOR_S``, ``PUT_BACK_SETTLE_S``)
    LANDED_KEEP_S: float = 15 * 60.0

    def __init__(self, hass: HomeAssistant, store: Any = None,
                 configured: Iterable[str] = ()) -> None:
        self._hass = hass
        self._store = store
        #: the target entities SEM's config names now; a held one that is
        #: not among them is put back (the user moved the setting)
        self._configured = {str(e) for e in configured if e}
        self._targets: dict[str, _Target] = {}
        self._adopted = store is None
        #: the record could not be read: SEM cannot tell its own value from
        #: the user's, so it writes no target this lifetime
        self._blind = False
        self._lock = asyncio.Lock()
        self._clock = time.monotonic
        #: (#1426) wall time: ``landed_at`` is kept across a restart
        self._wall = time.time

    # ─── the commands ────────────────────────────────────────────────

    async def write(self, entity_id: str, value: float) -> bool:
        """Save the number's value (first write only), then write ``value``.

        False when nothing was written: the value could never be put back.
        The charge goes on without it — the scheduler stops the charge at
        its own target anyway. (#1516) Raises the integration's "no" (the
        caller releases the hold or tries again), and ``AnotherWriteOut``,
        with nothing changed, while SEM's last write to it has had no
        answer. A write with no answer in ``SEND_TIMEOUT_S`` goes on and
        counts as written."""
        entity_id = str(entity_id)
        value = float(value)
        if write_out(self._hass, entity_id):
            # (#1516) SEM's last write to it has had no answer yet: nothing
            # is changed or sent over it
            raise AnotherWriteOut(
                f"{entity_id}: SEM's last write has had no answer yet")
        async with self._lock:
            await self._adopt()
            if self._blind:
                self._say(entity_id, logging.WARNING,
                          "Battery: SEM could not read its record of %s — it "
                          "writes no charge target there until the next start "
                          "(#1180)", entity_id)
                return False
            t = self._targets.get(entity_id)
            if t is not None and self._landed_out(t):
                t = None        # (#1426) its time is up: a read is the user's
            #: (#1516) the value in force before this write, for a "no"
            before = t.last if t is not None and t.held else None
            new = t if t is not None and t.held and not t.adopted else None
            if new is None:
                read = self._read(entity_id)
                if read is None:
                    self._say(entity_id, logging.WARNING,
                              "Battery: %s cannot be read — SEM does not write "
                              "its charge target there, as the value could not "
                              "be put back (#1180)", entity_id)
                    return False
                tol = self._tol(entity_id)
                sent = list(t.sent) if t is not None else []
                if any(abs(read - v) < tol for v in sent):
                    # SEM's own value, not yet read back (class 95)
                    prior = t.prior  # type: ignore[union-attr]  # sent is empty when t is None
                elif t is not None and t.prior is not None and abs(read - t.prior) < tol:
                    prior = t.prior
                else:
                    prior, sent = read, []      # the user's own value
                if prior is None:
                    self._say(entity_id, logging.WARNING,
                              "Battery: %s reads SEM's own %s and the value it "
                              "had before is lost — SEM writes no charge target "
                              "there; check its value (#1180)", entity_id, read)
                    return False
                new = _Target(prior=prior, sent=sent, held=True)
            grows = not any(abs(value - v) < 0.5 for v in new.sent)
            if grows:
                new.sent = [*new.sent, value]
            # (#1439 r2) the value in force. Saved with the next new value,
            # not on its own: two packs asking 100 and 60 would save every
            # cycle (#1180 review). A record a step behind costs at most one
            # write of a value the number holds already, after a restart.
            was_last = new.last
            new.last = value
            if new is not t or grows:
                # saved BEFORE the write: the record must describe a number
                # that may already carry SEM's value (#949). No record, no
                # write — the next lifetime would take SEM's value for the
                # user's.
                old = self._targets.get(entity_id)
                self._targets[entity_id] = new
                if not await self._save():
                    if old is None:
                        self._targets.pop(entity_id, None)
                    else:
                        self._targets[entity_id] = old
                    if grows and new is old:
                        new.sent = new.sent[:-1]
                    if new is old:
                        new.last = was_last             # (#1439 r2)
                    self._say(entity_id, logging.WARNING,
                              "Battery: SEM could not save the value of %s — "
                              "it does not write its charge target there "
                              "(#1180)", entity_id)
                    return False
                if new is not t:
                    self._say(entity_id, logging.INFO,
                              "Battery: %s saved at %s before SEM's charge "
                              "target (#1180)", entity_id, new.prior)
            try:
                # (#1516) it waits for the answer: sent without it, a
                # cloud's "no" reached only Home Assistant's log, and SEM
                # took a charge target for set that the battery never got
                await async_call_answered(
                    self._hass, "number", "set_value",
                    {"entity_id": entity_id, "value": _wire(value)},
                    timeout_s=self.SEND_TIMEOUT_S)
            except AnswerLate:
                # the write goes on and may land: SEM's value stays held
                # (the stop puts it back), and ``late_refused`` reads it
                # once it has answered
                new.late = value
                return True
            except Exception:
                # a "no": the value is not in force. It stays among SEM's
                # values (a cloud's timeout may still have set it), and the
                # caller releases the hold or tries again. (review) Saved,
                # or a restart reads the refused value as in force
                new.last, new.late = (was_last if new is t else before), None
                await self._save()
                raise
            new.late = None
            return True

    async def shows(self, entity_id: str, value: float) -> bool:
        """(#1516) SEM holds this number, its last write was ``value`` and
        had its answer, and the number reads it. Reads only."""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._adopt()
            t = self._targets.get(entity_id)
            if (t is None or not t.held or t.adopted or t.late is not None
                    or t.last is None or abs(t.last - float(value)) >= 0.5
                    or write_out(self._hass, entity_id)):
                return False
            read = self._read(entity_id)
            return read is not None and abs(read - float(value)) < self._tol(entity_id)

    async def late_refused(self, entity_id: str) -> bool:
        """(#1516) SEM's write whose answer came late, read once it has
        answered. True (once) when the number does not show it but shows
        the value it had before: the integration said no, and the value in
        force is that one again (``in_force``), so a charge that asks more
        writes it again. (review 2) A write the integration took
        (``late_answer``) is no "no", shown or not: a cloud number can show
        it on a later poll. An unreadable number is asked again on the next
        call; a value set since is the user's (``in_force`` says so). Never
        raises."""
        entity_id = str(entity_id or "")
        try:
            async with self._lock:
                t = self._targets.get(entity_id)
                if (t is None or t.late is None or not t.held
                        or write_out(self._hass, entity_id)):
                    return False
                read = self._read(entity_id)
                if read is None:
                    return False
                late, t.late = t.late, None
                tol = self._tol(entity_id)
                if (abs(read - late) < tol
                        # (review 2) taken: a cloud shows it on a later poll
                        or late_answer(self._hass, entity_id) is True):
                    return False                # it landed
                for v in (*t.sent, t.prior):
                    if v is not None and abs(read - v) < tol:
                        t.last = v
                        self._say(entity_id, logging.WARNING,
                                  "Battery: %s reads %s after SEM's write of "
                                  "%s answered late — the write was refused "
                                  "(#1516)", entity_id, read, _wire(late))
                        return True
                return False
        except Exception:  # noqa: BLE001 — a read never costs a cycle
            _LOGGER.debug("late charge target not read", exc_info=True)
            return False

    async def put_back(self, entity_id: str) -> None:
        """The stop: write the saved value back now."""
        async with self._lock:
            await self._adopt()
            t = self._targets.get(str(entity_id or ""))
            if t is not None and t.held:
                t.held, t.pending, t.tries, t.tried_at = False, True, 0, None
                await self._send_back(str(entity_id), t)
                await self._save()

    async def release(self, entity_id: str) -> None:
        """A start that failed after the target went out: nothing charges,
        so the value goes back — ``RETRY_S`` later on a cycle with no forced
        charge, not now: a switch that keeps failing would flip the number
        on every cycle of the block (the block's own retries take it over
        again and restart the wait)."""
        async with self._lock:
            await self._adopt()
            t = self._targets.get(str(entity_id or ""))
            if t is not None and t.held:
                t.held, t.pending, t.tries = False, True, 0
                t.tried_at = self._clock()
                await self._save()

    async def settle(self) -> None:
        """A cycle with no forced charge: see whether each put-back landed,
        and send the ones that did not."""
        async with self._lock:
            await self._adopt()
            changed = False
            for entity_id, t in list(self._targets.items()):
                if t.held or not (t.pending or t.landed_at is not None):
                    continue
                if self._landed_out(t):
                    del self._targets[entity_id]    # (#1426) its time is up
                    changed = True
                    continue
                read = self._read(entity_id)
                if read is None:
                    continue                    # unreadable: wait, send nothing
                tol = self._tol(entity_id)
                ours = any(abs(read - v) < tol for v in t.sent)
                at_prior = t.prior is not None and abs(read - t.prior) < tol
                if not ours and not at_prior:
                    # the user set a value of their own
                    del self._targets[entity_id]
                    changed = True
                    self._say(entity_id, logging.INFO,
                              "Battery: %s reads %s — SEM's charge target is "
                              "gone (#1180)", entity_id, read)
                    continue
                if t.landed_at is not None:
                    # (#1426) it read back once: SEM's value read now is a
                    # cloud poll that has not caught up — nothing is sent.
                    # (#1429) A read of the other value starts the time again
                    changed = self._shows(t, ours) or changed
                    continue
                if t.tries and at_prior:
                    # a put-back that went out reads back. A put-back never
                    # sent is sent once whatever the read says: it may
                    # predate SEM's write. (#1426) The memory of SEM's
                    # values stays ``LANDED_KEEP_S``: a cloud number shows
                    # a write at once, and a poll can show SEM's value again
                    t.pending, t.landed_at = False, self._wall()
                    t.landed_sem = False
                    changed = True
                    self._say(entity_id, logging.INFO,
                              "Battery: %s reads %s — SEM's charge target is "
                              "put back (#1180)", entity_id, read)
                    continue
                if t.prior is None:
                    continue                    # nothing known to put back
                if t.tries >= self.MAX_TRIES:
                    self._say(entity_id, logging.WARNING,
                              "Battery: %s still reads SEM's %s after %d "
                              "put-backs to %s — set it back by hand (#1180)",
                              entity_id, read, t.tries, t.prior)
                    continue
                if (t.tried_at is not None
                        and self._clock() - t.tried_at < self.RETRY_S):
                    continue                    # sent, or released, too lately
                await self._send_back(entity_id, t)
                changed = True
            if changed:
                await self._save()

    async def observe(self, entity_id: str) -> None:
        """(#1429) Every cycle, reads only: a put-back that read back, and
        now reads the other value (SEM's, or the put-back again), starts
        its time again. ``settle`` does this too, but it sends put-backs,
        so it does not run on every cycle (a forced charge, watch-only, a
        yield). Nothing is sent here. A memory whose time is up, or a
        number that reads a value set since, ends the memory, as in
        ``settle``: else a later read of SEM's value would start the time
        again and take the user's own pick for SEM's (review)."""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._adopt()
            t = self._targets.get(entity_id)
            if t is None or t.held or t.pending or t.landed_at is None:
                return
            if self._landed_out(t):
                del self._targets[entity_id]
                await self._save()
                return
            read = self._read(entity_id)
            if read is None:
                return
            tol = self._tol(entity_id)
            ours = any(abs(read - v) < tol for v in t.sent)
            if not ours and not (t.prior is not None
                                 and abs(read - t.prior) < tol):
                # the user set a value of their own
                del self._targets[entity_id]
                await self._save()
                self._say(entity_id, logging.INFO,
                          "Battery: %s reads %s — SEM's charge target is "
                          "gone (#1180)", entity_id, read)
                return
            if self._shows(t, ours):
                await self._save()

    def _shows(self, t: _Target, ours: bool) -> bool:
        """(#1429) The number reads SEM's value (``ours``) or the put-back:
        a read of the other one starts the time again. True if it did."""
        if ours == t.landed_sem:
            return False
        t.landed_sem, t.landed_at = ours, self._wall()
        return True

    def _landed_out(self, t: _Target) -> bool:
        """(#1426) A put-back that read back, and (#1429) the number has read
        the same one of the two (the put-back or SEM's value) for
        ``LANDED_KEEP_S`` or more: SEM's values are no longer remembered.
        A time ahead of the clock (the clock was set back since) is over
        too: it would keep the memory as long as the clock was wrong."""
        if t.landed_at is None or t.held:
            return False
        age = self._wall() - t.landed_at
        return not 0.0 <= age < self.LANDED_KEEP_S

    async def in_force(self, entity_id: str) -> Optional[float]:
        """(#1439 r2) The value SEM wrote last in the hold that stands now.
        None: SEM holds none there, a record from before this was kept, or
        the number reads a value set by hand since (never written over)."""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._adopt()
            t = self._targets.get(entity_id)
            if t is None or not t.held or t.last is None:
                return None
            read = self._read(entity_id)
            if read is not None:
                tol = self._tol(entity_id)
                if not any(abs(read - v) < tol for v in t.sent) and not (
                        t.prior is not None and abs(read - t.prior) < tol):
                    return None
            return t.last

    def user_value(self, entity_id: str) -> Optional[float]:
        """(#1439 r2) The value the user has on this number, as far as SEM
        can tell: the saved one while SEM holds the number or remembers a
        put-back, else what it reads. None: not read yet or unreadable.
        Reads only; no lock (no await)."""
        entity_id = str(entity_id or "")
        if not self._adopted or self._blind or not entity_id:
            return None
        t = self._targets.get(entity_id)
        if t is not None and (t.held or t.pending or t.landed_at is not None):
            return t.prior
        return self._read(entity_id)

    def readable(self, entity_id: str) -> bool:
        """(#1377) Does the number give a value now? ``write`` writes none
        that does not: the old value could not be put back."""
        return self._read(str(entity_id or "")) is not None

    def snapshot(self) -> dict[str, Any]:
        """For diagnostics: each number SEM holds or still has to put back."""
        out: dict[str, Any] = {e: {"saved": t.prior, "sent": list(t.sent),
                         "held": t.held, "pending": t.pending,
                         "tries": t.tries}
                     for e, t in self._targets.items() if t.held or t.pending}
        if self._blind:
            out["record"] = "unreadable"
        elif not self._adopted:
            out["record"] = "not read yet"
        return out

    # ─── inside ──────────────────────────────────────────────────────

    async def _send_back(self, entity_id: str, t: _Target) -> None:
        if t.prior is None:
            return                              # nothing known to put back
        if self._read(entity_id) is None:
            # Home Assistant drops a write to an unavailable entity without
            # a word; it goes once the number can be read
            self._say(entity_id, logging.WARNING,
                      "Battery: %s cannot be read — SEM puts %s back once it "
                      "can (#1180)", entity_id, t.prior)
            return
        t.tries += 1
        t.tried_at = self._clock()
        try:
            # blocking: a refusal must reach SEM, not only HA's log — and
            # bounded, so a device that never answers cannot hold the cycle.
            # (#1362) Only the wait is bounded: a wait cut short cancelled
            # the put-back itself on a slow cloud or Modbus device.
            await async_call_answered(
                self._hass, "number", "set_value",
                {"entity_id": entity_id, "value": _wire(t.prior)},
                timeout_s=self.SEND_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — tried again, never fatal
            self._say(entity_id, logging.WARNING,
                      "Battery: putting %s back to %s failed (%s) — SEM "
                      "tries again (#1180)", entity_id, t.prior, exc)
            return
        self._say(entity_id, logging.INFO,
                  "Battery: %s put back to %s after the forced charge "
                  "(#1180)", entity_id, t.prior)

    def _read(self, entity_id: str) -> Optional[float]:
        try:
            state = self._hass.states.get(entity_id)
        except Exception:  # noqa: BLE001
            return None
        return _as_number(getattr(state, "state", None)) if state is not None else None

    def _tol(self, entity_id: str) -> float:
        """Two values are one when they differ by less than the number's
        step: an inverter that rounds SEM's 62 to 60 still shows SEM's."""
        try:
            attrs = getattr(self._hass.states.get(entity_id), "attributes", None)
            step = _as_number(attrs.get("step")) if isinstance(attrs, dict) else None
        except Exception:  # noqa: BLE001
            step = None
        return max(0.5, step) if step is not None and step > 0 else 0.5

    @staticmethod
    def _say(entity_id: str, level: int, fmt: str, *args: str | float | Exception | None) -> None:
        log_on_change(_LOGGER, f"charge_target:{entity_id}", level, fmt, *args)

    async def _adopt(self) -> None:
        """Take over what the last lifetime left on the numbers. Once."""
        if self._adopted:
            return
        self._adopted = True
        try:
            record = await self._store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Battery: SEM's record of the charge targets it "
                            "wrote cannot be read (#1180)", exc_info=True)
            self._blind = True
            return
        if record is None:
            return
        entities = record.get("entities") if isinstance(record, dict) else None
        if not isinstance(entities, dict) or not all(
                isinstance(v, dict) for v in entities.values()):
            # a record of another shape says nothing SEM can trust
            _LOGGER.warning("Battery: SEM's record of the charge targets it "
                            "wrote is damaged (#1180)")
            self._blind = True
            return
        for entity_id, raw in entities.items():
            if not entity_id:
                continue
            sent = raw.get("sent")
            t = _Target(
                prior=_as_number(raw.get("prior")),
                sent=[v for v in (_as_number(x) for x in sent) if v is not None]
                if isinstance(sent, list) else [],
                held=raw.get("held") is True,
                pending=raw.get("pending") is True,
                landed_at=_as_number(raw.get("landed_at")),      # (#1426)
                landed_sem=raw.get("landed_sem") is True,        # (#1429)
                last=_as_number(raw.get("last")))                # (#1439)
            if t.held or t.pending:
                t.landed_at, t.landed_sem = None, False
            elif t.landed_at is None:
                continue
            if t.held and str(entity_id) not in self._configured:
                # no longer SEM's target setting: hand it back
                t.held, t.pending = False, True
            # read again before SEM writes over it: the user may have set it
            # while SEM was down, or its value may be lost (then SEM's own
            # value is refused, not saved)
            t.adopted = t.held
            self._targets[str(entity_id)] = t
            if t.landed_at is not None:
                continue                # (#1426) put back: a memory only
            _LOGGER.info(
                "Battery: %s may still carry SEM's charge target %s — %s "
                "goes back (#1180)", entity_id, t.sent, t.prior)

    async def _save(self) -> bool:
        if self._store is None:
            return True
        data = {"entities": {
            e: {"prior": t.prior, "sent": list(t.sent), "held": t.held,
                "pending": t.pending,
                **({"last": t.last} if t.last is not None else {}),  # (#1439)
                **({"landed_at": t.landed_at}
                   if t.landed_at is not None else {}),       # (#1426)
                **({"landed_sem": True}
                   if t.landed_at is not None and t.landed_sem else {})}
            for e, t in self._targets.items()
            if t.held or t.pending or t.landed_at is not None}}
        try:
            await self._store.async_save(data)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Battery: SEM could not save its record of the "
                            "charge targets it wrote (#1180)", exc_info=True)
            return False
        return True
