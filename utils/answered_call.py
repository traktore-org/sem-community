"""(#1362) A service call whose "no" reaches SEM.

Home Assistant runs a call made without ``blocking=True`` as a task of its
own. An integration that refuses it (a cloud's rate limit, a device that
does not answer) raises inside that task, and Home Assistant only logs
"Error executing service". The caller sees a normal return, so its
``except`` never runs and SEM takes the write as done (class 97).

A write that puts something of the user's back goes through here: it waits
for the answer, for at most ``ANSWER_TIMEOUT_S``, so a device that never
answers cannot hold the cycle. A timeout raises like a refusal; the caller
reads the entity to learn what happened.
"""
from __future__ import annotations

import asyncio
from typing import Any

#: the longest a put-back waits for the integration's answer
ANSWER_TIMEOUT_S = 10.0

#: (#1495) the same for a slow export-limit write: one Modbus inverter's
#: measured 17-40 s (17.09.2026), and a wait cut short cancels the write
SLOW_ANSWER_TIMEOUT_S = 60.0


async def async_call_answered(hass: Any, domain: str, service: str,
                              data: dict,
                              timeout_s: float = ANSWER_TIMEOUT_S) -> None:
    """``hass.services.async_call`` with ``blocking=True``, bounded. Raises
    what the service raises, or ``TimeoutError``."""
    async with asyncio.timeout(timeout_s):
        await hass.services.async_call(domain, service, data, blocking=True)
