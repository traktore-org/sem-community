"""(#1362) A service call whose "no" reaches SEM.

Home Assistant runs a call made without ``blocking=True`` as a task of its
own. An integration that refuses it (a cloud's rate limit, a device that
does not answer) raises inside that task, and Home Assistant only logs
"Error executing service". The caller sees a normal return, so its
``except`` never runs and SEM takes the write as done (class 97).

A write that puts something of the user's back goes through here: it waits
for the answer, for at most ``ANSWER_TIMEOUT_S``, so a device that never
answers cannot hold the cycle. A wait that runs out raises ``AnswerLate``
(a ``TimeoutError``) like a refusal; the caller reads the entity to learn
what happened.

(#1362, 18.12.2026) The wait ends; the WRITE does not. Home Assistant runs a
blocking call inside the caller's own task, so a timeout around it cancelled
the write itself. The DESS Monitor cloud gives one request up to 45 s (its
server is far away and a lost connect is tried again for 35 s), so at 15:00
SEM's 10 s wait killed the "SBU" put-back, and each new try was killed the
same way. Now the call runs as its own task: it goes on after the wait and
lands when the integration answers, bounded only by ``WRITE_MAX_S``. While a
write to one entity is still out, no other write goes to it
(``AnotherWriteOut``): a late write can never land after a newer one.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional, TYPE_CHECKING, cast
from collections.abc import Callable

if TYPE_CHECKING:
    from asyncio import Task

_LOGGER = logging.getLogger(__name__)

#: the longest a put-back waits for the integration's answer
ANSWER_TIMEOUT_S = 10.0

#: (#1495) the same for a slow export-limit write: one Modbus inverter's
#: measured 17-40 s (17.09.2026), and a wait cut short cancels the write
SLOW_ANSWER_TIMEOUT_S = 60.0

#: (#1362) the longest a write may stay out after its wait ended. Only a call
#: that never answers meets it (a cloud's own limit is far shorter); it is
#: then cancelled, so one hung call cannot block its entity for good.
WRITE_MAX_S = 300.0

#: where the writes still out are kept, per Home Assistant
_OUT_KEY = "sem_answered_calls_out"
#: (#1516) how the last late write to each entity ended, per Home Assistant
_LATE_KEY = "sem_answered_calls_late"


class AnswerLate(TimeoutError):
    """No answer within the wait. The write was NOT cancelled: it goes on
    and lands if the integration takes it."""


class WriteGivenUp(TimeoutError):
    """A write that had no answer in ``WRITE_MAX_S``: SEM cancelled it."""


class AnotherWriteOut(RuntimeError):
    """An earlier write to the same entity still waits for its answer.
    Nothing was sent."""


def _key(data: dict[str, Any]) -> Optional[str]:
    """The one thing a call writes: its entity, or its device."""
    for name in ("entity_id", "device_id"):
        value = (data or {}).get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _per_hass(hass: Any, key: str) -> dict[str, Any]:
    data = getattr(hass, "data", None)
    if isinstance(data, dict):
        return cast("dict[str, Any]", data.setdefault(key, {}))
    attr = f"_{key}"
    out = getattr(hass, attr, None)
    if not isinstance(out, dict):
        out = {}
        try:
            setattr(hass, attr, out)
        except Exception:  # noqa: BLE001 — a frozen stand-in: no record
            pass
    return out


def _calls_out(hass: Any) -> dict[str, Any]:
    return _per_hass(hass, _OUT_KEY)


def late_answer(hass: Any, entity_or_device: str) -> Optional[bool]:
    """(#1516) How SEM's last write to this entity (or device) ended when
    its answer came after the wait: True taken, False refused or given up,
    None not known (no late write, one still out, or Home Assistant stopped
    it). A cloud that took a write can show it on a later poll only, so an
    old value read after a late answer is a "no" only when this says so."""
    return _per_hass(hass, _LATE_KEY).get(entity_or_device)


def write_out(hass: Any, entity_or_device: str) -> bool:
    """(#1362) Is a write SEM sent to this entity (or device) still waiting
    for its answer? Then what it shows says nothing yet about that write."""
    task = _calls_out(hass).get(entity_or_device)
    return task is not None and not task.done()


async def async_settle_writes(hass: Any, timeout_s: float) -> None:
    """(#1362) A teardown: let SEM's writes that are still out answer first,
    for at most ``timeout_s``, without cancelling them. A release sent while
    one is out is refused (``AnotherWriteOut``), and a late cut that lands
    after it would stay. Never raises."""
    tasks = {t for t in list(_calls_out(hass).values()) if not t.done()}
    if not tasks:
        return
    try:
        await asyncio.wait(tasks, timeout=timeout_s)
    except Exception:  # noqa: BLE001 — a teardown must finish
        _LOGGER.debug("writes still out not settled", exc_info=True)


def _late_answer(label: str, key: Optional[str], started: float, out: dict[str, Any],
                 answers: Optional[dict[str, Any]] = None) -> Callable[[Task[Any]], None]:
    """What a write that outlived its wait does when it ends: it leaves the
    record of writes out, says how it ended, and (#1516) keeps how it ended
    for ``late_answer``."""
    def _done(task: asyncio.Task[Any]) -> None:
        if key is not None and out.get(key) is task:
            out.pop(key, None)
        took = time.monotonic() - started
        if task.cancelled():
            return                       # Home Assistant is stopping
        exc = task.exception()           # read here, so never "not retrieved"
        if key is not None and answers is not None and not out.get(key):
            answers[key] = exc is None   # (#1516) unless a newer write is out
        if isinstance(exc, WriteGivenUp):
            _LOGGER.warning("%s: SEM's write had no answer after %.0f s and "
                            "was given up (#1362)", label, took)
        elif exc is None:
            _LOGGER.info("%s took SEM's write after %.0f s (#1362)", label, took)
        else:
            _LOGGER.warning("%s refused SEM's write after %.0f s: %s (#1362)",
                            label, took, str(exc) or type(exc).__name__)
    return _done


async def async_await_answered(coro: Any, timeout_s: float,
                               label: str = "a write") -> Any:
    """(#1362) Wait ``timeout_s`` for ``coro`` and no longer, without
    cancelling it: it runs as its own task, bounded only by
    ``WRITE_MAX_S``. Returns its result or raises its error; raises
    ``AnswerLate`` when the wait ends first (the work goes on)."""
    return await _answered(coro, timeout_s, label, None, None)


async def _answered(coro: Any, timeout_s: float, label: str,
                    key: Optional[str], out: Optional[dict[str, Any]],
                    answers: Optional[dict[str, Any]] = None) -> Any:
    async def _bounded() -> Any:
        limit = asyncio.timeout(WRITE_MAX_S)
        try:
            async with limit:
                return await coro
        except TimeoutError:
            if limit.expired():
                raise WriteGivenUp(
                    f"no answer after {WRITE_MAX_S:.0f} s") from None
            raise

    task = asyncio.get_running_loop().create_task(_bounded())
    if key is not None and out is not None:
        out[key] = task
    if key is not None and answers is not None:
        answers.pop(key, None)           # (#1516) a new write: not known yet
    started = time.monotonic()
    late = _late_answer(label, key, started, out if out is not None else {},
                        answers)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout_s)
    except BaseException:
        task.add_done_callback(late)     # the caller was cancelled: it goes on
        raise
    if task in done:
        if key is not None and out is not None and out.get(key) is task:
            out.pop(key, None)
        return task.result()
    task.add_done_callback(late)
    raise AnswerLate(f"no answer after {timeout_s:.0f} s — the write goes on")


async def async_call_answered(hass: Any, domain: str, service: str,
                              data: dict[str, Any],
                              timeout_s: Optional[float] = None) -> None:
    """``hass.services.async_call`` with ``blocking=True``. Raises what the
    service raises; ``AnswerLate`` when no answer came in ``timeout_s``
    (``ANSWER_TIMEOUT_S`` when not given; the write goes on);
    ``AnotherWriteOut`` when an earlier write to the same entity is still
    out (nothing is sent)."""
    if timeout_s is None:
        timeout_s = ANSWER_TIMEOUT_S
    key = _key(data)
    out = _calls_out(hass)
    if key is not None and write_out(hass, key):
        raise AnotherWriteOut(
            f"{key}: SEM's last write has had no answer yet")

    async def _call() -> None:
        await hass.services.async_call(domain, service, data, blocking=True)

    await _answered(_call(), timeout_s, key or f"{domain}.{service}", key, out,
                    _per_hass(hass, _LATE_KEY))
