"""Pure-dispatch ``actuate_export(decision, adapter)`` (#955).

The seam for the house's meter limit, mirroring :func:`actuate_battery`: one
intent, one adapter method, no branch on brand. Observer mode cuts the trigger
here and records what SEM WOULD command.

**The key belongs to this seam.** The first build borrowed the battery's
(``battery:<id>``), so the export cut and the battery's own discharge decision
overwrote each other every cycle and the cut was invisible on the rig — found
live on .175 with the compressed sun sim, for a feature whose whole promise is
that it is holding the meter shut (#855: a case is judged on what would hit
the wire, so the wire must be readable).

Returns the refusal text when the write could not happen (no adapter, a brand
with no export control, an adapter that raised), else ``None``. The caller
hands that to the guard; the seam knows nothing about hysteresis. Observer mode
never refuses: nothing was attempted, so nothing was declined.

(#1496) The text says whether the write left SEM (``ExportRefusal.sent``): a
``NotImplementedError`` is raised before anything is sent; any other error
came from the write itself (a "no", a timeout), and that write may still land.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Optional, Any, cast
from collections.abc import Coroutine

from .charger_types import ExportIntent, ExportNotNow
from .decision_log import (
    EXPORT_DEVICE_ID, KIND_EXPORT, log_of, note_command, record_export)
from ..utils.log_gate import log_on_change

if TYPE_CHECKING:  # pragma: no cover
    from .battery_adapters.base import BatteryControlAdapter
    from .charger_types import ExportDecision
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

#: The one key this axis publishes under. A house has one meter.
OBSERVER_KEY = "export_guard"


#: (#1496) How long a cycle waits for the export write's answer. A cloud
#: number answers in a second or two; a Modbus inverter's write took 17-40 s
#: (17.09.2026), and the cycle waited all of it (up to 60 s), so nothing else
#: was controlled meanwhile. A write still out after this goes on alone, and
#: the guard waits for its answer (``export_write_running``).
EXPORT_INLINE_WAIT_S = 5.0
#: (#1496) The longest an export write may take, answer and all. A write
#: with no timeout of its own (a checked select write) must not hold the guard
#: for good; a saved put-back after a restart can be several slow writes.
EXPORT_WRITE_MAX_S = 300.0


def export_write_running(coord: Any) -> bool:
    """(#1496) Is an export write of an earlier cycle still waiting for its
    answer? Then the guard does not move: its answer is handled when it
    comes, against the command that was sent."""
    task = getattr(coord, "_export_write", None)
    if task is None:
        return False
    if not task.done():
        return True
    coord._export_write = None
    return False


def _said_late(started: float, late: dict[str, Any]) -> Any:
    def _done(task: Any) -> None:
        if task.cancelled():
            _LOGGER.warning("export guard: the export write was cancelled "
                            "before its answer came")
            return
        exc = task.exception()            # read here, so never "not retrieved"
        if not late["late"]:
            return                        # the cycle took the answer itself
        if exc is not None:
            _LOGGER.warning("export guard FAILED handling a late answer "
                            "(#955): %s", exc, exc_info=exc)
            return
        _LOGGER.info("export guard: the export write answered after %.0f s",
                     time.monotonic() - started)
    return _done


async def run_export_write(coord: Any, coro: Coroutine[Any, Any, None]) -> None:
    """(#1496) Run ``coro`` (the write and its answer handling) for at most
    ``EXPORT_INLINE_WAIT_S`` inside the cycle; a write still out then goes
    on as its own task. Not cancelled: a wait cut short cancels a slow
    Modbus write (#1495). Known to ``export_write_running`` from the start,
    so a teardown or a cancelled cycle in those seconds still waits for it.
    A bug inside it is raised here, as before, when it ends in time."""
    started = time.monotonic()
    late = {"late": False}
    task = asyncio.get_running_loop().create_task(coro)
    coord._export_write = task
    task.add_done_callback(_said_late(started, late))
    try:
        done, _ = await asyncio.wait({task}, timeout=EXPORT_INLINE_WAIT_S)
    except BaseException:
        late["late"] = True              # the cycle was cancelled: it goes on alone
        raise
    if task in done:
        if getattr(coord, "_export_write", None) is task:
            coord._export_write = None
        task.result()
        return
    late["late"] = True
    _LOGGER.info("export guard: no answer to the export write after %.0f s — "
                 "control goes on, the guard waits for it",
                 EXPORT_INLINE_WAIT_S)


async def settle_export_write(coord: Any, timeout_s: float = 70.0) -> None:
    """(#1496) Teardown: let a write that is still out answer first, so a
    release does not cross it and a reload saves what it did. Bounded by
    ``timeout_s``, not by the write (``EXPORT_WRITE_MAX_S``): a teardown
    must finish. Never raises."""
    started = time.monotonic()
    task = getattr(coord, "_export_write", None)
    if task is not None and not task.done():
        try:
            await asyncio.wait({task}, timeout=timeout_s)
        except Exception:  # noqa: BLE001 — teardown must finish
            _LOGGER.debug("export write not settled", exc_info=True)
    # (#1362) the write itself can outlive the task above: that task ends
    # at its answer wait, and the write goes on until the device answers
    hass = getattr(coord, "hass", None)
    if hass is not None:
        from ..utils.answered_call import async_settle_writes
        await async_settle_writes(
            hass, max(0.0, timeout_s - (time.monotonic() - started)))


class ExportRefusal(str):
    """(#1496) A refusal's text, and whether the write left SEM. A cut that
    was sent and then refused or not answered may still land: its put-back
    is owed when the meter opens. One that never left (no adapter, no
    export control) put nothing on the inverter."""

    sent: bool = False
    #: (#1496) Not a refusal at all: nothing was sent and the adapter asks
    #: for the same cut again next cycle (a mode that did not read yet).
    not_now: bool = False

    def __new__(cls, text: str, sent: bool = False,
                not_now: bool = False) -> "ExportRefusal":
        obj = super().__new__(cls, text)
        obj.sent = bool(sent)
        obj.not_now = bool(not_now)
        return obj


#: Guard states that mean "SEM is holding the meter shut RIGHT NOW". A guard
#: merely counting up to its engage hold has written nothing, so it says
#: nothing — the surface answers "what would hit the wire", not "what am I
#: thinking about".
_STANDING = ("engaged", "releasing", "refused")


async def actuate_export(decision: "ExportDecision",
                         adapter: "Optional[BatteryControlAdapter]", *,
                         observer: bool = False,
                         controller: Any = None,
                         standing: Optional[str] = None,
                         withheld: Optional[list[Any]] = None,
                         yielded: bool = False) -> Optional[str]:
    """Apply this cycle's export decision. See the module docstring.

    ``withheld`` (observer only): a list the caller owns for THIS cycle; the
    seam appends the adapter's dry-run row — the exact service + payload the
    write would have been, or the refusal in the verb's own words. #855's
    contract, extended to the meter: an observer rig is judged on what would
    hit the wire, and until this the export axis showed only its decision.
    """
    if decision.intent is ExportIntent.NONE:
        if observer and standing in _STANDING:
            _publish_standing(controller, standing)
            if withheld is not None:
                # (live on .175, 17.09) SAY that this is the roster's
                # re-publish, not a command: the standing row and a command
                # row were indistinguishable, and a dispatch that never saw
                # a command still produced a perfect-looking withheld row.
                row = _dry_run(
                    adapter, ExportIntent.RELEASE if standing == "releasing"
                    else ExportIntent.LIMIT, 0.0)
                row["standing"] = True
                withheld.append(row)
        return None

    watts = float(decision.watts or 0.0)
    if yielded and not observer:
        # (#1079, #1460) Another party steers the inverter and the user said
        # SEM yields: nothing is written, as on the battery path. Not a
        # refusal — the cut was not tried. Observer mode, when on, still
        # takes its own path below.
        log_on_change(
            _LOGGER, f"yield:{OBSERVER_KEY}", logging.INFO,
            "YIELD · the inverter is steered by another party, SEM "
            "withholds %s", decision.intent.value)
        return None
    if observer:
        # (#764) the decision still ran for real; this seam only records the
        # command it WOULD send, under its own key.
        _would = dict(key=OBSERVER_KEY, name="grid export",
                      action=decision.intent.value, power_w=watts,
                      kind="battery")
        if withheld is not None:
            row = _dry_run(adapter, decision.intent, watts)
            row["standing"] = False          # the command itself, this cycle
            withheld.append(row)
        # (#1174) the decision log's export row, flagged as observed, and
        # (#1530) the watch-only row beside it: one call, one reason
        record_export(log_of(controller), decision, observer=True,
                      controller=controller, would=_would)
        log_on_change(   # (#762) transition-gated
            _LOGGER, OBSERVER_KEY, logging.INFO,
            "OBSERVER · WOULD %s at %.0f W — %s",
            decision.intent.value.upper(), watts, decision.reason)
        return None

    if adapter is None:
        return ExportRefusal("no adapter can write the export limit on this install")
    try:
        if decision.intent is ExportIntent.LIMIT:
            await adapter.command_limit_export(watts)
        else:
            await adapter.command_release_export()
    except ExportNotNow as exc:
        # (#1496) nothing sent, and not a "no": the same cut is asked for
        # again next cycle
        log_on_change(
            _LOGGER, f"wait:{OBSERVER_KEY}", logging.INFO,
            "export %s waits — %s", decision.intent.value, exc)
        return ExportRefusal(f"export cut waits: {exc}", not_now=True)
    except NotImplementedError as exc:
        # raised before anything is sent (#1496)
        return ExportRefusal(f"export control not available: {exc}")
    except Exception as exc:  # noqa: BLE001 — a refused cut is a state, not a crash
        # (#1495) a timeout has no text of its own
        # (#1496) the write left SEM: it may still land
        return ExportRefusal(
            f"export control failed: {str(exc) or type(exc).__name__}", sent=True)
    # (#1174) the write left: the decision log's export row
    record_export(log_of(controller), decision)
    log_on_change(   # (#762) transition-gated
        _LOGGER, OBSERVER_KEY, logging.INFO,
        "export %s at %.0f W — %s", decision.intent.value, watts, decision.reason)
    return None


async def replay_saved_cuts(hass: HomeAssistant, pending: dict[str, Any]) -> list[Any]:
    """(#1498) Send each saved put-back that no adapter holds, as saved.

    The saved recipe IS the release: it is what the adapter that made the
    cut would send (the removal path replays it the same way). A put-back
    that lands leaves ``pending``; one that is refused stays, so it goes
    out again. Returns one line per refusal."""
    from ..utils.answered_call import SLOW_ANSWER_TIMEOUT_S, async_call_answered
    failed: list[Any] = []
    for bid, rec in list((pending or {}).items()):
        try:
            # the longer wait: a slow inverter's write is cancelled by a
            # wait cut short (#1495)
            await async_call_answered(
                hass, rec["domain"], rec["service"], dict(rec.get("data") or {}),
                timeout_s=SLOW_ANSWER_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — a refusal is a state
            failed.append(f"{bid}: {str(exc) or type(exc).__name__}")
            continue
        pending.pop(bid, None)
        _LOGGER.info("export guard: saved export limit put back on %s via %s.%s",
                     bid, rec["domain"], rec["service"])
    return failed


class SavedCutRelease:
    """(#1498) The release of a cut that lives in a saved put-back.

    A cut made before a restart through a battery that is gone, or whose
    adapter cannot send its put-back, is held by no adapter. The release
    used to go to any adapter with export control, and that one wrote its
    own "no cap" over a limit SEM never cut there. Now the saved put-backs
    are sent as saved, and the picked adapter is asked only if it holds a
    cut of its own (#908: hand back only what SEM took). In observer mode
    or while SEM yields ``actuate_export`` calls no verb of it; the observer
    row shows the saved put-back."""

    def __init__(self, hass: HomeAssistant, pending: dict[str, Any], adapter: Any) -> None:
        self._hass = hass
        self._pending = pending
        self._adapter = adapter

    def _holder(self) -> Any | None:
        try:
            if self._adapter is not None and self._adapter.holds_export_cut():
                return self._adapter
        except Exception:  # noqa: BLE001 — a brand that cannot answer holds nothing
            pass
        return None

    async def command_limit_export(self, watts: float) -> None:
        raise NotImplementedError("a saved put-back only releases")

    async def command_release_export(self) -> None:
        # The holder first, the saved put-backs last: a saved value is the
        # older one, and on one inverter the last write is what stays.
        failed: list[Any] = []
        holder_exc = None
        holder = self._holder()
        if holder is not None:
            try:
                await holder.command_release_export()
            except Exception as exc:  # noqa: BLE001 — the saved ones still go out
                holder_exc = exc
        failed += await replay_saved_cuts(self._hass, self._pending)
        if holder_exc is not None and not failed:
            raise holder_exc
        if holder_exc is not None:
            failed.insert(0, str(holder_exc) or type(holder_exc).__name__)
        if failed:
            raise RuntimeError("saved export limit not put back: " + "; ".join(failed))

    def export_dry_run(self, intent: Any, watts: float) -> dict[str, Any]:
        """The saved put-back the release WOULD send (observer row)."""
        if intent is ExportIntent.RELEASE:
            for rec in (self._pending or {}).values():
                return {"service": f"{rec['domain']}.{rec['service']}",
                        "data": dict(rec.get("data") or {}), "why": None}
        if self._adapter is None:
            return {"service": None, "data": None,
                    "why": "no adapter can write the export limit on this install"}
        return cast("dict[str, Any]", self._adapter.export_dry_run(intent, watts))


def _publish_standing(controller: Any, standing: str) -> None:
    """(#764) Keep the cut on the observer ROSTER while it is being held.

    ``observer_decisions`` is swept every cycle by
    ``retire_unpublished_observer_decisions``: *whoever published this cycle
    stays; everyone else is dropped.* The seam speaks when a COMMAND fires —
    once, at the transition — so without this the cut appears for one cycle
    and vanishes while SEM is still holding the meter shut.

    Found live on .175 (16.09) for the second time, from the opposite
    mistake: the first build published the standing row and I removed it,
    reading the map's "always carries the CURRENT would-state" as persistence.
    It is a ROSTER, and that sentence is true only because everyone
    re-publishes. Exactly one publisher per cycle either way — the seam's
    command when there is one, this when there is not.
    """
    if controller is None:
        return
    action = "release_export" if standing == "releasing" else "limit_export"
    # (#992, class 99) One sentence for three states was one too few:
    # ``refused`` means the adapter could not or may not apply the cut, so
    # the meter is NOT shut — and this row is the surface someone reads to
    # verify the #955 guarantee. Say what each state actually is.
    said = {
        "engaged": "export cut engaged — holding the meter shut",
        "releasing": "export cut releasing — handing the meter back",
        "refused": "export cut refused — the adapter declined the write, "
                   "the meter is NOT held",
    }.get(standing, f"export cut {standing}")
    # (#1530) through the one record; nothing is sent, so no log row
    note_command(
        controller, kind=KIND_EXPORT, device_id=EXPORT_DEVICE_ID, verb=action,
        text=said, observer=True, sends=False,
        would=dict(key=OBSERVER_KEY, name="grid export", action=action,
                   power_w=0.0, kind="battery"))


def _dry_run(adapter: BatteryControlAdapter | None, intent: Any, watts: float) -> dict[str, Any]:
    """The adapter's dry-run row, or a row that says why there is none. Never
    raises: the surface never breaks the seam."""
    if adapter is None:
        return {"service": None, "data": None,
                "why": "no adapter can write the export limit on this install"}
    try:
        row = adapter.export_dry_run(intent, watts)
        if not isinstance(row, dict):
            raise TypeError(f"dry-run returned {type(row).__name__}")
        return {"service": row.get("service"), "data": row.get("data"),
                "why": row.get("why"), "intent": intent.value}
    except Exception as exc:  # noqa: BLE001 — the surface never breaks the seam
        return {"service": None, "data": None, "why": f"dry-run failed: {exc}",
                "intent": intent.value}
