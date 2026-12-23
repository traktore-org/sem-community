"""#955 — the export guard: a limit at the meter, mirroring ``peak_guard``.

The peak guard caps IMPORT per billing slot and every device below it obeys.
This is the same rule mirrored: while the grid-export sink is CLOSED (the
tariff level is NEGATIVE — read, not guessed), cap export at zero. Nothing
here reasons about money: a verdict says the meter is closed and SEM honours
it the way it honours a reserve SOC.

Three rules, each load-bearing:

* **Hysteresis both ways.** Spot prices cross zero repeatedly; a curtailment
  that engages on every crossing is the flapping this project spent months
  removing and a measurable harvest loss. CLOSED must hold ``engage_hold_s``
  before the inverter is touched, OPEN must hold ``release_hold_s`` before it
  is released.
* **Last, not first.** The battery, the car and the loads ran THIS cycle on
  the same verdict. Only export that is still MEASURED at the meter after
  that is clipped — a kWh kept beats a kWh destroyed.
* **Refusal is a state.** A brand with no export control, an adapter that
  raises, a read-back that disagrees: the guard says so, holds, and asks for
  a Repair after three — it never idles silently (class 86: silence reads
  as health).
* **A refused release is owed.** (#1495) SEM's cut still stands, so the old
  limit goes out again after a wait, never dropped.
* **A cut that was sent is SEM's.** (#1496) The cut waits for its answer, so
  a "no" reads "refused", not "engaged". A write that left SEM may still
  land (a timeout, a cloud that answers late), so its put-back is owed when
  the meter opens.

Pure: the coordinator feeds a monotonic ``now`` and the measured export.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from . import reason_codes as RC

ENGAGE_HOLD_S: float = 120.0
RELEASE_HOLD_S: float = 300.0
EXPORT_EPS_W: float = 50.0        # "export pinned at ~0" — same as the probe's
REFUSALS_FOR_REPAIR: int = 3
#: (#1495) A release that was refused goes out again after this wait,
#: doubling each time up to ``RELEASE_RETRY_MAX_S`` (the #1362 put-back rule).
RELEASE_RETRY_S: float = 60.0
RELEASE_RETRY_MAX_S: float = 900.0

LIMIT_EXPORT = "limit_export"
RELEASE_EXPORT = "release_export"


@dataclass(frozen=True)
class ExportCommand:
    intent: Optional[str]          # LIMIT_EXPORT | RELEASE_EXPORT | None
    watts: float                   # the cap: 0.0 for a zero-export window
    reason: str
    #: (#1174) why, as a stable code and its numbers — recorded only
    reason_code: str = field(default="", compare=False)
    reason_params: Dict[str, Any] = field(default_factory=dict, compare=False)


class ExportGuard:
    """States: idle → holding → engaged → releasing → idle; ``refused`` from
    holding/engaged, cleared on the OPEN side once ``release_hold_s`` holds."""

    def __init__(self, engage_hold_s: float = ENGAGE_HOLD_S,
                 release_hold_s: float = RELEASE_HOLD_S) -> None:
        self.engage_hold_s = float(engage_hold_s)
        self.release_hold_s = float(release_hold_s)
        self.state: str = "idle"
        self.reason: str = "export guard idle"
        self._closed_since: Optional[float] = None
        self._open_since: Optional[float] = None
        self._refusals: int = 0
        self.repair_wanted: bool = False
        #: (live on .175) Did this guard ever actually APPLY a cut? A guard
        #: that only ever HELD has nothing to undo, and releasing anyway
        #: would call the inverter's reset over a limit SEM never set — or
        #: over one somebody ELSE set. #908: hand back only what you took.
        self._applied: bool = False
        #: (#1479) The guard's state before this cycle's ``update``, kept
        #: while that update emitted a write, for ``command_withheld``.
        self._before_write: Optional[tuple[Any, ...]] = None
        #: (#1495) The intent this cycle's ``update`` emitted, so a refusal
        #: knows whether the cut or its release was refused, and the clock
        #: of that update.
        self._emitted: Optional[str] = None
        self._now: float = 0.0
        #: (#1495) A refused release: when it goes out again, and how many
        #: releases in a row were refused.
        self._release_retry_at: Optional[float] = None
        self._release_refusals: int = 0
        #: (#1495) A refused release not sent since: a refused re-cut must
        #: not drop it (the first cut still stands).
        self._release_owed: bool = False

    @property
    def release_in_flight(self) -> bool:
        """(#1498) This cycle's update sent a release that has not been
        answered yet. The guard reads "idle" then, but the cut is still on
        the inverter: a saved old value must be kept until the release
        lands, not dropped."""
        return self._emitted == RELEASE_EXPORT

    def _snapshot(self) -> tuple[Any, ...]:
        return (self.state, self._applied, self._closed_since,
                self._open_since, self._refusals, self.repair_wanted,
                self._release_retry_at, self._release_refusals,
                self._release_owed)

    def command_withheld(self, why: Optional[str] = None) -> None:
        """(#1479) This cycle's cut or release was not written: SEM yields to
        another party. Undo the step, so the guard sends it again on the
        first cycle SEM steers. Left as it was, the guard sat "engaged" over
        a cut it never made: no cut once the yield ended, and later a
        release of it (#908: hand back only what you took).

        (#1496) ``why``: the adapter could not cut in this cycle (it cannot
        read what it would replace yet) — the same undo, said in its words."""
        before, self._before_write = self._before_write, None
        self._emitted = None          # (#1495) not sent: neither taken nor refused
        if before is None:
            return
        (self.state, self._applied, self._closed_since,
         self._open_since, self._refusals, self.repair_wanted,
         self._release_retry_at, self._release_refusals,
         self._release_owed) = before
        self.reason = why or "export command withheld — another party steers"

    def report_refused(self, why: str, elapsed_s: float = 0.0,
                       sent: bool = False) -> None:
        """The adapter could not (or may not) apply the cut. Sticky until the
        meter has been OPEN for the release hold; three in a row want a Repair.

        (#1495) A refused RELEASE is not this: SEM's cut still stands, so the
        release stays owed and goes out again (``_release_refused``).
        ``elapsed_s``: how long the write took, so the wait counts from its
        answer. ``sent``: (#1496) the cut left SEM before the "no" (or no
        answer) came, so it may still land: its release is owed."""
        emitted, self._emitted = self._emitted, None
        if emitted == RELEASE_EXPORT:
            self._release_refused(why, max(0.0, float(elapsed_s or 0.0)))
            return
        if emitted == LIMIT_EXPORT and self._before_write and self._before_write[1]:
            # (#1495) a re-cut refused over a cut SEM already made: that
            # first cut still stands, so its release stays owed
            self._release_owed = True
        unsure = emitted == LIMIT_EXPORT and bool(sent)
        if unsure:
            # (#1496) the write left SEM: a cut that lands after its "no"
            # (or after the wait ran out) must still be put back
            self._release_owed = True
        self._refusals += 1
        self.state = "refused"
        # CAUSE: report_refused came for the LIMIT_EXPORT this guard emitted
        # this cycle, and the write raised after it was sent (``sent``)
        self.reason = (f"export cut refused: {why}"
                       + (" — the old limit goes back when the price does"
                          if unsure else ""))
        if self._refusals >= REFUSALS_FOR_REPAIR:
            self.repair_wanted = True

    def _release_refused(self, why: str, elapsed_s: float = 0.0) -> None:
        """(#1495) The old export limit did not go back. The release had
        already set the guard idle; before this, the refusal then made it
        "refused", which never releases, and the export limit stayed at SEM's
        cut with nothing left to put it back. Now the cut is still SEM's
        (``_applied``) and the release goes out again after a wait that
        doubles up to ``RELEASE_RETRY_MAX_S``. Three in a row want a Repair."""
        self._release_refusals += 1
        wait = min(RELEASE_RETRY_S * 2 ** min(self._release_refusals - 1, 10),
                   RELEASE_RETRY_MAX_S)
        self.state = "releasing"
        self._applied = True
        self._release_owed = True
        self._open_since = None
        self._release_retry_at = self._now + elapsed_s + wait
        # CAUSE: report_refused came for the RELEASE_EXPORT this guard emitted
        # this cycle (``emitted``): the release write raised
        self.reason = (f"export limit put back refused: {why} — "
                       f"sent again in {wait:.0f}s")
        if self._release_refusals >= REFUSALS_FOR_REPAIR:
            self.repair_wanted = True

    def update(self, now: float, verdict_state: str,
               export_w: Optional[float], *, reason_code: str = "",
               reason_params: Optional[Dict[str, Any]] = None) -> ExportCommand:
        """``reason_code`` / ``reason_params``: (#1174) why the verdict is
        what it is — closed (the cut) or open (the release: the price came
        back, the guard was switched off, the price is unknown) — carried
        onto the command so the decision log can say it."""
        before = self._snapshot()
        if self._emitted == RELEASE_EXPORT:
            # (#1495) the last release met no refusal: it was taken
            self._release_refusals = 0
        self._now = now
        cmd = self._update(now, verdict_state, export_w,
                           reason_code=reason_code, reason_params=reason_params)
        self._emitted = cmd.intent
        self._before_write = before if cmd.intent is not None else None
        return cmd

    def _update(self, now: float, verdict_state: str,
                export_w: Optional[float], *, reason_code: str = "",
                reason_params: Optional[Dict[str, Any]] = None) -> ExportCommand:
        closed = verdict_state == "closed"
        exp = float(export_w or 0.0)          # a BLIND meter is not export
        if closed:
            self._open_since = None
            # (#1495) closed again before a refused release went out: SEM's
            # cut stands (``_applied``), the release waits for the next open
            self._release_retry_at = None
            if self._closed_since is None:
                self._closed_since = now
            held = now - self._closed_since
            if self.state == "refused":
                return ExportCommand(None, 0.0, self.reason)
            if self.state == "engaged":
                self.reason = "export cut holding — the meter is closed"
                return ExportCommand(None, 0.0, self.reason)
            if held < self.engage_hold_s:
                self.state = "holding"
                self.reason = (f"meter closed for {held:.0f}s of "
                               f"{self.engage_hold_s:.0f}s — waiting it out")
                return ExportCommand(None, 0.0, self.reason)
            if export_w is None:
                self.state = "holding"
                self.reason = "meter closed but unreadable — not cutting on a guess"
                return ExportCommand(None, 0.0, self.reason)
            if exp < EXPORT_EPS_W:
                self.state = "holding"
                self.reason = "meter closed and the sinks absorb everything — nothing to clip"
                return ExportCommand(None, 0.0, self.reason)
            self.state = "engaged"
            self._applied = True
            self.reason = f"export {exp:.0f} W into a closed meter — cutting to 0 W"
            return ExportCommand(LIMIT_EXPORT, 0.0, self.reason,
                                 reason_code=reason_code or RC.EXPORT_NEGATIVE_PRICE,
                                 reason_params=dict(reason_params or {}))
        # OPEN (HELD is not a grid state) — release with hysteresis
        self._closed_since = None
        if self.state == "idle":
            return ExportCommand(None, 0.0, "export guard idle")
        if not self._applied and self.state != "refused":
            # Only ever HELD — nothing was written, so there is nothing to put
            # back. Straight to idle, silently (live on .175: the guard emitted
            # a release after a hold that never cut, which on Huawei is a real
            # reset service call over a limit SEM never set).
            self.state = "idle"
            self.reason = "meter open — nothing was cut, nothing to release"
            self._open_since = None
            return ExportCommand(None, 0.0, self.reason)
        if self._release_retry_at is not None:
            # (#1495) a refused release: sent again once its wait is over
            if now < self._release_retry_at:
                return ExportCommand(None, 0.0, self.reason)
            self._release_retry_at = None
            self._release_owed = False
            self.state = "idle"
            self._applied = False
            self.repair_wanted = False
            self.reason = "meter open — the old export limit is sent again"
            return ExportCommand(RELEASE_EXPORT, 0.0, self.reason,
                                 reason_code=reason_code or RC.EXPORT_RELEASED,
                                 reason_params=dict(reason_params or {}))
        if self._open_since is None:
            self._open_since = now
        held = now - self._open_since
        if held < self.release_hold_s:
            if self.state != "refused":
                self.state = "releasing"
            self.reason = (f"meter open for {held:.0f}s of "
                           f"{self.release_hold_s:.0f}s — holding the cut")
            return ExportCommand(None, 0.0, self.reason)
        was_refused = self.state == "refused"
        applied = self._applied
        # (#1495) a refused re-cut over a release still owed: the first cut
        # still stands, so it is released all the same
        owed, self._release_owed = self._release_owed, False
        self.state = "idle"
        self.reason = "export guard idle"
        self._refusals = 0
        self.repair_wanted = False
        self._open_since = None
        self._applied = False
        return ExportCommand(RELEASE_EXPORT if applied and (owed or not was_refused)
                             else None,
                             0.0, "meter open — releasing the cut",
                             reason_code=reason_code or RC.EXPORT_RELEASED,
                             reason_params=dict(reason_params or {}))
