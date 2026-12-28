"""(#1181) The forced charges SEM started, kept across a restart.

GoodWe and the generic switch setup start a grid charge by setting the
work mode (``inverter_work_mode_entity``) or turning a switch on
(``battery_force_charge_switch``). Only the stop turns it back. An HA
restart never unloads the entry, so a charge running at the restart keeps
running, and the next lifetime did not know SEM had started it. With night
charging turned off by then, no stop came: the pack charged from the grid
with nothing watching it, and the charge target SEM wrote stayed (#1180).

The rule is #936's: stop what SEM started, leave the rest. So the record
names each switch or mode select SEM turned on, and the batteries whose
charge turned it on:

* the name is SAVED before the start's write, so no lifetime turns one on
  without the next one knowing. A save that raises means no start. (Home
  Assistant's own store logs a disk error and returns, so trouble on disk
  does not hold a charge back.);
* it is DROPPED when a stop has landed, or when the entity reads that no
  charge runs. A start that failed keeps it while the entity reads on:
  the write may have landed anyway;
* the next lifetime reads it before each battery's decision
  (``BatteryControlAdapter.async_adopt_running_charge``). A battery named
  for an entity that still reads on has a charge SEM started and has not
  seen stop, so the stop goes out unless the plan still wants the charge.
  Until the entity can be read, nothing is adopted and nothing is dropped;
* (#1346) a select that starts the charge (instead of a switch) also keeps
  the option it showed BEFORE SEM changed it, under ``prior``, saved with
  the name and dropped with it: the stop writes it back, in any lifetime;
* a record that cannot be read names nothing: SEM cannot tell its own
  charge from the user's, so it stops none. The next start writes over it;
* (#1465) each battery's charge kind is kept under ``hold``: the keep-full
  hold (True) or another charge (False), as the last charge that landed
  says. It goes when the battery's last name goes, so a kind never
  outlives the charge it describes. After a restart the hold reads it: a
  night charge adopted in the gap between two plan blocks is stopped, not
  taken over (the select path writes no lower target).

ONE record per config entry, keyed by the entity: packs behind one
inverter share its work mode select, and the switch key is not per
battery. Each name lists its batteries, so a pack in Off does not stop the
charge another pack started.

The store is injected at runtime and duck-typed (``async_load`` /
``async_save``), like ``ChargeTargetHold``'s, so this module stays free of
Home Assistant imports.
"""
from __future__ import annotations

import asyncio
import time
import logging
from typing import Any, cast

from ...utils.log_gate import log_on_change
from ..put_back_watch import Events, Watch

_LOGGER = logging.getLogger(__name__)


class ForcedChargeRecord:
    """The switches and mode selects SEM turned on for a grid charge."""

    def __init__(self, store: Any = None) -> None:
        self._store = store
        #: entity → the batteries whose charge turned it on
        self._running: dict[str, set[str]] = {}
        #: (#1346) entity → the option a select showed before SEM's start
        self._prior: dict[str, str] = {}
        #: (#1346) entity → the option SEM set, so a restart with the
        #: setting cleared still knows what to look for
        self._option: dict[str, str] = {}
        #: (#1346) entity → when SEM changed it (epoch seconds): a record
        #: older than two days is not acted on after a restart
        self._since: dict[str, float] = {}
        #: (#1465) battery → its running charge is the keep-full hold
        #: (True) or another charge (False). Only while the battery has a
        #: name in ``_running``.
        self._hold: dict[str, bool] = {}
        #: (#1362) entity → when a hold on it was refused (epoch seconds)
        self._refused: dict[str, float] = {}
        #: (#1362) entity → [day, writes SEM made to it that day]
        self._wrote: dict[str, list[Any]] = {}
        #: (#1426) entity → [SEM's charge value, the value SEM put back,
        #: since when (epoch s), the value read since then]: a cloud read can
        #: show SEM's own charge value for minutes after the put-back, and
        #: that read is SEM's, not the user's. (#1429) The time is when the
        #: entity began to show that value, not when SEM wrote
        self._put_back: dict[str, list[Any]] = {}
        #: (#1362, 21.12.2026) entity → the wait after a charge start that
        #: the integration refused (a cloud's "no"). In memory only, and
        #: one per entity, so two packs on one select share it: a cloud
        #: that says no is not asked once per pack.
        self.start_waits: dict[str, Any] = {}
        #: (#1362, 28.12.2026) entity → the put-back SEM still watches: the
        #: select showed it, the battery has not been seen at work since
        #: (``put_back_watch``)
        self._watch: dict[str, Watch] = {}
        #: (#1362) the last writes and what followed, for the diagnostics
        self.events = Events()
        self._loaded = store is None
        self._readable = store is not None
        self._lock = asyncio.Lock()
        #: (#1362) ``(entity, battery)`` whose start write went out in this
        #: lifetime and has not been stopped. A name on the record alone may
        #: be a battery that only watches for its own late write, also after
        #: a reload: no charge to join.
        self.wrote: set[tuple[str, str]] = set()

    async def started(self, entity_id: str, battery_id: str = "",
                      prior: "str | None" = None,
                      option: "str | None" = None) -> bool:
        """Before the start's write. False: the name was not saved, so
        the start must not go out. ``prior`` (#1346): the option a select
        shows now; kept once per entity, the first start's."""
        entity_id, battery_id = str(entity_id or ""), str(battery_id or "")
        if not entity_id:
            return True
        async with self._lock:
            await self._load()
            owners = self._running.get(entity_id)
            if owners is not None and battery_id in owners:
                return True
            self._running.setdefault(entity_id, set()).add(battery_id)
            new_prior = prior is not None and entity_id not in self._prior
            if new_prior:
                self._prior[entity_id] = str(prior)
                if option is not None:
                    self._option[entity_id] = str(option)
                self._since[entity_id] = time.time()
            if await self._save():
                return True
            if new_prior:
                self._prior.pop(entity_id, None)
                self._option.pop(entity_id, None)
                self._since.pop(entity_id, None)
            if owners is None:
                self._running.pop(entity_id, None)
            else:
                owners.discard(battery_id)
            return False

    async def note_kind(self, battery_id: str, is_hold: bool) -> None:
        """(#1465) The charge that landed for this battery is the keep-full
        hold (True) or another charge (False). Saved only when it changes,
        and only while the record names the battery: a kind with no charge
        has nothing to describe."""
        battery_id = str(battery_id or "")
        async with self._lock:
            await self._load()
            if not self._names(battery_id):
                return
            was = self._hold.get(battery_id)
            if was is bool(is_hold):
                return
            self._hold[battery_id] = bool(is_hold)
            if not await self._save():
                # (review) not on disk: the next note tries again
                if was is None:
                    self._hold.pop(battery_id, None)
                else:
                    self._hold[battery_id] = was

    async def kind_of(self, battery_id: str) -> "bool | None":
        """(#1465) The kind saved for this battery's running charge: True
        the hold, False another charge, None not known."""
        battery_id = str(battery_id or "")
        async with self._lock:
            await self._load()
            if not self._names(battery_id):
                return None
            return self._hold.get(battery_id)

    def _names(self, battery_id: str) -> bool:
        return any(battery_id in owners for owners in self._running.values())

    def _drop_kinds(self) -> None:
        """(#1465) A battery with no name left has no charge: its kind goes."""
        self._hold = {b: k for b, k in self._hold.items() if self._names(b)}

    async def refuse(self, entity_id: str) -> None:
        """(#1362) A hold on this select was refused: kept across a restart."""
        async with self._lock:
            await self._load()
            self._refused[str(entity_id or "")] = time.time()
            await self._save()

    async def refused_at(self, entity_id: str) -> "float | None":
        """(#1362) When a hold on it was refused (epoch seconds), or None."""
        async with self._lock:
            await self._load()
            return self._refused.get(str(entity_id or ""))

    async def clear_refusal(self, entity_id: str) -> None:
        async with self._lock:
            await self._load()
            if self._refused.pop(str(entity_id or ""), None) is not None:
                await self._save()

    async def count_write(self, entity_id: str, day: str) -> int:
        """(#1362) One select write SEM made today; the count of ``day``."""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._load()
            row = self._wrote.get(entity_id)
            if not row or row[0] != day:
                row = self._wrote[entity_id] = [day, 0]
            row[1] += 1
            await self._save()
            return cast(int, row[1])

    async def writes_on(self, entity_id: str, day: str) -> int:
        """(#1362) Writes SEM made to this select on ``day``."""
        async with self._lock:
            await self._load()
            row = self._wrote.get(str(entity_id or ""))
            return int(row[1]) if row and row[0] == day else 0

    async def note_put_back(self, entity_id: str, sem_value: str,
                            back: str, at: float) -> None:
        """(#1426) SEM wrote ``back`` over its own ``sem_value``. The entity
        shows ``back`` from ``at``: a cloud entity shows a write at once."""
        entity_id = str(entity_id or "")
        if not entity_id or str(sem_value) == str(back):
            return
        async with self._lock:
            await self._load()
            self._put_back[entity_id] = [str(sem_value), str(back), float(at),
                                         str(back)]
            await self._save()

    async def put_back_of(self, entity_id: str) -> 'tuple[Any, ...] | None':
        """(#1426) ``(sem_value, back, since, shown)`` of SEM's last put-back:
        the entity has shown ``shown`` (one of the two) since ``since``. None
        when there is none."""
        async with self._lock:
            await self._load()
            row = self._put_back.get(str(entity_id or ""))
            return tuple(row) if row else None

    async def put_back_shows(self, entity_id: str, shown: str,
                             since: float) -> None:
        """(#1429) The entity now shows the other one of the two values:
        its time starts again."""
        async with self._lock:
            await self._load()
            row = self._put_back.get(str(entity_id or ""))
            if row is None or str(shown) not in row[:2]:
                return
            row[2], row[3] = float(since), str(shown)
            await self._save()

    async def forget_put_back(self, entity_id: str) -> None:
        async with self._lock:
            await self._load()
            if self._put_back.pop(str(entity_id or ""), None) is not None:
                await self._save()

    async def watch_start(self, entity_id: str, sem_value: str, back: str,
                          at: float, sent: int = 0, left: bool = False) -> None:
        """(#1362) The select shows SEM's put-back; from now SEM asks the
        battery whether it is back (``put_back_watch``)."""
        entity_id = str(entity_id or "")
        if not entity_id or not sem_value or not back or sem_value == back:
            return
        async with self._lock:
            await self._load()
            if entity_id in self._watch:
                return                  # one watch per put-back: its counts stay
            self._watch[entity_id] = Watch(str(sem_value), str(back),
                                           float(at), int(sent), bool(left))
            await self._save()

    async def watch_of(self, entity_id: str) -> "Watch | None":
        """(#1362) The watch itself: its counts of this lifetime stay on it."""
        async with self._lock:
            await self._load()
            return self._watch.get(str(entity_id or ""))

    async def watch_save(self) -> None:
        async with self._lock:
            await self._load()
            await self._save()

    async def watch_end(self, entity_id: str) -> None:
        async with self._lock:
            await self._load()
            if self._watch.pop(str(entity_id or ""), None) is not None:
                await self._save()

    def watch_snapshot(self) -> dict[str, Any]:
        """For diagnostics: each put-back SEM still watches."""
        return {e: {"sem_value": w.sem_value, "back": w.back,
                    "since": w.since, "sent": w.sent, "left": w.left}
                for e, w in sorted(self._watch.items())}

    async def prior_of(self, entity_id: str) -> "str | None":
        """(#1346) The option a select showed before SEM's start, or None."""
        async with self._lock:
            await self._load()
            return self._prior.get(str(entity_id or ""))

    async def option_of(self, entity_id: str) -> "str | None":
        """(#1362) The option SEM's start wrote to this select, or None."""
        async with self._lock:
            await self._load()
            return self._option.get(str(entity_id or ""))

    async def select_records(self, battery_id: str) -> list[Any]:
        """(#1346) ``(entity, prior, option)`` for each select this battery
        helped turn to a charge option and has not seen put back."""
        async with self._lock:
            await self._load()
            return [(e, self._prior[e], self._option.get(e, ""))
                    for e in sorted(self._prior)
                    if str(battery_id or "") in self._running.get(e, ())]

    async def age_h(self, entity_id: str) -> "float | None":
        """(#1346) Hours since SEM changed this select; None = not known
        (a record from before the time was stored)."""
        async with self._lock:
            await self._load()
            at = self._since.get(str(entity_id or ""))
            return None if at is None else max(0.0, (time.time() - at) / 3600.0)

    async def others(self, entity_id: str, battery_id: str) -> bool:
        """(#1346) Does another battery's charge also hold ``entity_id``?
        A shared select goes back only when the LAST owner leaves."""
        async with self._lock:
            await self._load()
            owners = self._running.get(str(entity_id or ""), set())
            return bool(owners - {str(battery_id or "")})

    async def others_wrote(self, entity_id: str, battery_id: str) -> bool:
        """(#1362) ``others`` whose own start write set the select: is there
        a charge to join, or must this battery write its own start?"""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._load()
            owners = self._running.get(entity_id, set()) - {str(battery_id or "")}
            return any((entity_id, o) in self.wrote for o in owners)

    async def left(self, entity_id: str, battery_id: str) -> None:
        """(#1346) This battery's charge on ``entity_id`` is over. Its name
        goes; the entity's own (prior, option) go with the last name."""
        entity_id, battery_id = str(entity_id or ""), str(battery_id or "")
        async with self._lock:
            await self._load()
            owners = self._running.get(entity_id)
            if owners is None:
                return
            owners.discard(battery_id)
            if not owners:
                self._running.pop(entity_id, None)
                self._prior.pop(entity_id, None)
                self._option.pop(entity_id, None)
                self._since.pop(entity_id, None)
            await self._save()

    async def stopped(self, entity_id: str) -> None:
        """The entity is back: a stop landed, or it reads that no charge
        runs. Every battery's name for it goes. Never raises: a name left
        on disk is checked against the entity in the next lifetime."""
        entity_id = str(entity_id or "")
        async with self._lock:
            await self._load()
            gone = self._running.pop(entity_id, None)
            self._option.pop(entity_id, None)
            self._since.pop(entity_id, None)
            if self._prior.pop(entity_id, None) is None and gone is None:
                return
            await self._save()

    async def running(self, entity_id: str, battery_id: str = "") -> bool:
        """Did this battery's charge turn ``entity_id`` on, with no stop
        seen since?"""
        async with self._lock:
            await self._load()
            return str(battery_id or "") in self._running.get(
                str(entity_id or ""), ())

    @property
    def trusted(self) -> bool:
        """(#1281) True when the record is kept on disk and was read whole,
        so a battery it does not name started no charge of SEM's."""
        return self._readable and self._loaded

    def snapshot(self) -> dict[str, Any]:
        """For diagnostics: each entity SEM turned on, and for which
        batteries."""
        return {e: sorted(b) for e, b in sorted(self._running.items())}

    async def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            record = await self._store.async_load()
        except Exception:  # noqa: BLE001
            self._readable = False
            _LOGGER.warning("Battery: SEM's record of the forced charges it "
                            "started cannot be read — it stops none it may "
                            "have started before the restart (#1181)",
                            exc_info=True)
            return
        if record is None:
            return
        running = record.get("running") if isinstance(record, dict) else None
        if not isinstance(running, dict) or not all(
                isinstance(e, str) and isinstance(b, list)
                and all(isinstance(x, str) for x in b)
                for e, b in running.items()):
            self._readable = False
            _LOGGER.warning("Battery: SEM's record of the forced charges it "
                            "started is damaged — it stops none it may have "
                            "started before the restart (#1181)")
            return
        prior = record.get("prior", {})
        if not isinstance(prior, dict) or not all(
                isinstance(e, str) and isinstance(o, str)
                for e, o in prior.items()):
            self._readable = False
            _LOGGER.warning("Battery: SEM's record of the options it changed "
                            "for a grid charge is damaged — it puts none "
                            "back (#1346)")
            return
        option = record.get("option", {})
        if not isinstance(option, dict):
            option = {}                 # (#1346) only a restore hint
        self._running = {e: set(b) for e, b in running.items() if e and b}
        self._prior = {e: o for e, o in prior.items() if e in self._running}
        self._option = {e: str(o) for e, o in option.items()
                        if e in self._prior and isinstance(o, str)}
        since = record.get("since", {})
        self._since = {e: float(t) for e, t in (since.items() if isinstance(since, dict) else ())
                       if e in self._prior and isinstance(t, (int, float))
                       and not isinstance(t, bool)}
        self._load_hold_limits(record)
        kinds = record.get("hold", {})              # (#1465) a hint only
        self._hold = {b: k for b, k in (
            kinds.items() if isinstance(kinds, dict) else ())
            if isinstance(b, str) and isinstance(k, bool)}
        self._drop_kinds()
        if self._running:
            _LOGGER.info("Battery: SEM started a forced charge on %s and has "
                         "not seen it stop (#1181)",
                         ", ".join(sorted(self._running)))

    def _load_hold_limits(self, record: dict[str, Any]) -> None:
        """(#1362) The hold's refusal times and daily write counts; a part
        that cannot be read is left out, never a reason to drop the rest."""
        refused = record.get("refused", {})
        self._refused = {e: float(t) for e, t in (
            refused.items() if isinstance(refused, dict) else ())
            if isinstance(t, (int, float)) and not isinstance(t, bool)}
        wrote = record.get("wrote", {})
        self._wrote = {e: [str(r[0]), int(r[1])] for e, r in (
            wrote.items() if isinstance(wrote, dict) else ())
            if isinstance(r, list) and len(r) == 2 and isinstance(r[1], int)}
        watch = record.get("watch", {})             # (#1362) a hint only
        self._watch = {e: w for e, w in (
            (str(e), Watch.from_row(r)) for e, r in (
                watch.items() if isinstance(watch, dict) else ()))
            if e and w is not None}
        put_back = record.get("put_back", {})       # (#1426) a hint only
        # (#1429) what shows, beside the rows: a SEM before it reads them
        shown = record.get("put_back_shown", {})
        shown = shown if isinstance(shown, dict) else {}
        self._put_back = {e: [str(r[0]), str(r[1]), float(r[2]),
                              # none, or neither of the two: as SEM's
                              # put-back left it
                              str(shown[e]) if e in shown and str(
                                  shown[e]) in (str(r[0]), str(r[1]))
                              else str(r[1])]
                          for e, r in (put_back.items()
                                       if isinstance(put_back, dict) else ())
                          if isinstance(r, list) and len(r) == 3
                          and isinstance(r[2], (int, float))
                          and not isinstance(r[2], bool)}

    async def _save(self) -> bool:
        self._drop_kinds()          # (#1465) never outlives the names
        if self._store is None:
            return True
        try:
            record: dict[str, Any] = {"running": self.snapshot()}
            if self._hold:
                record["hold"] = dict(self._hold)
            if self._prior:         # (#1346) old files stay as they were
                record["prior"] = dict(self._prior)
                if self._option:
                    record["option"] = dict(self._option)
                if self._since:
                    record["since"] = dict(self._since)
            if self._refused:       # (#1362)
                record["refused"] = dict(self._refused)
            if self._wrote:
                record["wrote"] = {e: list(r) for e, r in self._wrote.items()}
            if self._watch:         # (#1362)
                record["watch"] = {e: w.row() for e, w in self._watch.items()}
            if self._put_back:      # (#1426)
                record["put_back"] = {e: list(r[:3])
                                      for e, r in self._put_back.items()}
                shown = {e: r[3] for e, r in self._put_back.items()
                         if r[3] != r[1]}
                if shown:           # (#1429)
                    record["put_back_shown"] = shown
            await self._store.async_save(record)
        except Exception as exc:  # noqa: BLE001
            log_on_change(_LOGGER, "forced_charge_record:save", logging.WARNING,
                          "Battery: SEM could not save its record of the "
                          "forced charges it started (%s) (#1181)", exc)
            return False
        return True
