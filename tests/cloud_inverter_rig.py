"""(#1362) One stand-in for an inverter steered through a slow cloud.

Every fix of the hold-by-select was tested against a fake written for that
fix, so each new way a cloud can fail was first met in a user's house. This
rig keeps the two things a cloud keeps apart: what the inverter DOES
(``truth``) and what Home Assistant's select SHOWS (``shown``). A test sets
faults by time and then asks one question of any writer: is the inverter
where SEM's decision wants it, or does SEM say that it is not?

Faults, each with an end time on the rig's clock:

- ``refuse_until``: a write raises (a rate limit).
- ``swallow_until``: a write returns normally and the select shows it, but
  the inverter does nothing (the cloud took it, the logger was offline).
- ``down_until``: the select reads ``unavailable``.
- ``poll_s``: every so many seconds the select shows the inverter's truth
  again; 0 means it only ever shows what was written to it.
- ``apply_delay_s``: the inverter does a taken write this late.

Not a pytest file: the scenarios live in the tests that import it.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

MODE = "select.q00_set_output_source_priority"
SOURCE = "select.q00_set_charger_source_priority"
SBU, SOLAR, UTILITY = "SBU", "Solar", "Utility"
MAINS, SOLAR_ONLY = "Solar and mains", "Solar only"
OPTIONS = {MODE: [SBU, SOLAR, UTILITY], SOURCE: [SOLAR_ONLY, MAINS]}


class CloudRefused(Exception):
    """What a cloud integration raises for a write it does not take."""


class Store:
    """A store that keeps its JSON, so a restart reads what was saved."""

    def __init__(self) -> None:
        self.raw: str | None = None

    async def async_load(self) -> Any:
        return None if self.raw is None else json.loads(self.raw)

    async def async_save(self, data: Any) -> None:
        self.raw = json.dumps(data)


class CloudInverter:
    """The inverter, its cloud, and the ``hass`` a writer talks to."""

    def __init__(self, mode: str = SBU, source: str = SOLAR_ONLY,
                 poll_s: float = 0.0) -> None:
        self.t = 1000.0
        self.truth = {MODE: mode, SOURCE: source}
        self.shown = dict(self.truth)
        self.refuse_until = 0.0
        self.swallow_until = 0.0
        self.down_until = 0.0
        self.poll_s = poll_s
        self.apply_delay_s = 0.0
        self._next_poll = self.t + poll_s if poll_s else None
        self._due: list[tuple[float, str, str]] = []
        self.calls: list[tuple[float, str, str, str]] = []  # t, entity, option, result
        self.house_w = 600.0
        self.soc = 90.0
        self.states = SimpleNamespace(get=self._get)
        self.services = SimpleNamespace(async_call=self._call)
        self.data: dict[str, Any] = {}

    # ── time ───────────────────────────────────────────────────────────
    def advance(self, seconds: float) -> None:
        """Move the clock; late writes land and polls show the truth."""
        end = self.t + seconds
        while True:
            nxt = min([d[0] for d in self._due] + (
                [self._next_poll] if self._next_poll is not None else []),
                default=None)
            if nxt is None or nxt > end:
                break
            self.t = nxt
            for due in [d for d in self._due if d[0] <= self.t]:
                self._due.remove(due)
                self.truth[due[1]] = due[2]
            if self._next_poll is not None and self._next_poll <= self.t:
                self.shown = dict(self.truth)
                self._next_poll = self.t + self.poll_s
        self.t = end

    def monotonic(self) -> float:
        return self.t

    # ── Home Assistant's side ──────────────────────────────────────────
    def _get(self, entity: str) -> Any:
        if entity not in self.shown:
            return None
        state = "unavailable" if self.t < self.down_until else self.shown[entity]
        return SimpleNamespace(state=state,
                               attributes={"options": list(OPTIONS[entity])})

    async def _call(self, domain: str, service: str, data: dict[str, Any],
                    blocking: bool = False, **kw: Any) -> None:
        entity, option = data["entity_id"], data.get("option")
        if self.t < self.down_until or self.t < self.refuse_until:
            self.calls.append((self.t, entity, option, "refused"))
            if blocking:
                raise CloudRefused("ERR_SYSTEM_EXCEPTION (err=3, action=ctrlDevice)")
            return
        self.shown[entity] = option
        if self.t < self.swallow_until:
            self.calls.append((self.t, entity, option, "swallowed"))
            return
        self.calls.append((self.t, entity, option, "taken"))
        if self.apply_delay_s:
            self._due.append((self.t + self.apply_delay_s, entity, option))
        else:
            self.truth[entity] = option

    # ── what the house sees ────────────────────────────────────────────
    def pack_w(self) -> float:
        """One of two packs' power, SEM's sign: below 0 is discharge."""
        if self.truth[MODE] == UTILITY or self.soc <= 10.0:
            return 0.0
        return -self.house_w / 2.0

    def idle_soc(self) -> "float | None":
        """The pack's level when it sends nothing while the house buys
        from the grid with no sun (``decide_battery.pack_reading``)."""
        return self.soc if self.pack_w() == 0.0 and self.house_w >= 200.0 else None

    def epoch(self) -> float:
        return 1_800_000_000.0 + self.t

    def on_battery(self) -> bool:
        return self.truth[MODE] != UTILITY

    def sent(self, entity: str = MODE) -> list[str]:
        return [c[2] for c in self.calls if c[1] == entity]
