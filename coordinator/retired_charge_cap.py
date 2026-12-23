"""(#1529) Battery charge pacing is removed. A cap it left on is put back.

Charge pacing wrote a cap to the battery's charge-power limit and kept a
record of it (the store ``sem.pacing.<entry_id>``): the entity, the value
the entity held before, and the cap. A home that had pacing switched on
when it updated may still carry that cap on its inverter. Nothing else in
SEM writes that entity, so the cap would stay for good.

This module puts it back, once, by the rules the removed code used for an
entity it no longer paced (#949, #1497):

* the value put back is the larger of the value held before and the
  battery's full charge power; a "value held before" that is SEM's own cap
  is no value. Full charge power is the configured one; when none is
  configured it is the limit's own maximum, and 5000 W only when that
  cannot be read either;
* the write waits for its answer. A "no" keeps the record and the write
  goes out again after a wait that doubles from 1 to 15 minutes;
* an entity that cannot be read is waited for without end: it is looked at
  every cycle (a read, nothing is sent) and at every start, and the value
  goes back in the cycle it can be read again. The record is never dropped
  while the cap may still be on;
* a put-back that has not happened after an hour is said once, in the log
  and as ONE Repair that names the entity to set by hand. The Repair goes
  when the put-back is taken or the value is seen back;
* observer mode and a battery yielded to another party write nothing.

When no value held before was saved, the limit the home had before the cap
is not known. Full charge power is put back then, as the removed switch-off
did; a lower limit that was set by hand before pacing is not restored.

A home with no record is asked once per start and never again. The record
is removed when the put-back was taken; this module can go once no install
can still hold one.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Optional, TYPE_CHECKING

from ..utils.answered_call import SLOW_ANSWER_TIMEOUT_S, async_call_answered

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

#: the store charge pacing kept its record in, per config entry
STORE_KEY_FORMAT = "sem.pacing.{entry_id}"
#: (#1497) a refused put-back goes out again after this wait, doubling up to
#: the maximum; it is never given up
RETRY_S = 60.0
RETRY_MAX_S = 900.0
#: a put-back still owed this long after SEM could first act is said once:
#: a WARNING and one Repair. Nothing is given up
REPAIR_AFTER_S = 3600.0
#: the battery's full charge power when none is configured and the limit's
#: own maximum cannot be read
DEFAULT_FULL_POWER_W = 5000.0
#: (#1497) after a refusal, a limit that reads the put-back value this long
#: holds it: it landed late, or was set by hand
SEEN_S = 900.0


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _scale(hass: HomeAssistant, entity_id: str) -> Optional[float]:
    from .power_control import native_power_scale
    scale = native_power_scale(hass, entity_id)
    return scale if scale is not None and scale > 0 else None


def _read_watts(hass: HomeAssistant, entity_id: str) -> Optional[float]:
    """The limit's value in watts, or None when it cannot be read."""
    state = hass.states.get(entity_id)
    value = _as_float(getattr(state, "state", None)) if state is not None else None
    scale = _scale(hass, entity_id)
    if value is None or scale is None:
        return None
    return value * scale


def _step_w(hass: HomeAssistant, entity_id: str) -> float:
    state = hass.states.get(entity_id)
    attrs = getattr(state, "attributes", None) if state is not None else None
    scale = _scale(hass, entity_id)
    if not isinstance(attrs, dict) or scale is None:
        return 0.0
    step = _as_float(attrs.get("step"))
    return step * scale if step and step > 0 else 0.0


def _fit(hass: HomeAssistant, entity_id: str, watts: float) -> tuple[float, float] | None:
    """``(native value, watts)`` the limit can take, or None: scaled to the
    entity's unit and clamped to its range by the one shared clamp."""
    from .power_control import clamp_to_entity_range
    scale = _scale(hass, entity_id)
    if scale is None:
        return None
    state = hass.states.get(entity_id)
    attrs = getattr(state, "attributes", None) if state is not None else None
    fitted = clamp_to_entity_range(attrs, float(watts), scale,
                                   round_down_to_step=False)
    return round(fitted / scale, 6), fitted


def full_power_w(hass: HomeAssistant | None, entity_id: str, configured: Any) -> float:
    """The battery's full charge power in watts: the configured one; when
    none is configured, the limit's own maximum; else the default."""
    value = _as_float(configured)
    if value is not None and value > 0:
        return value
    if hass is not None and entity_id:
        state = hass.states.get(entity_id)
        attrs = getattr(state, "attributes", None) if state is not None else None
        scale = _scale(hass, entity_id)
        top = _as_float(attrs.get("max")) if isinstance(attrs, dict) else None
        if scale is not None and top is not None and top > 0:
            return top * scale
    return DEFAULT_FULL_POWER_W


def _say_not_put_back(hass: HomeAssistant, entity_id: str, target_w: float, current_w: float | None) -> None:
    """The one Repair. Never raises."""
    try:
        from .repair_issues import raise_battery_charge_limit_not_put_back
        raise_battery_charge_limit_not_put_back(
            hass, entity_id=entity_id, target_w=target_w, current_w=current_w)
    except Exception:  # noqa: BLE001 — a Repair never costs a cycle
        _LOGGER.debug("retired charge cap: Repair not raised", exc_info=True)


def _unsay_not_put_back(hass: HomeAssistant) -> None:
    try:
        from .repair_issues import clear_battery_charge_limit_not_put_back
        clear_battery_charge_limit_not_put_back(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("retired charge cap: Repair not cleared", exc_info=True)


def owed_from_record(record: Any, hw_max_w: float) -> Optional[tuple[Any, ...]]:
    """``(entity_id, watts, value held before)`` a record still owes, or
    None."""
    if not isinstance(record, dict):
        return None
    entity = str(record.get("entity_id") or "")
    restore = _as_float(record.get("restore_value"))
    cap = _as_float(record.get("cap_w"))
    if restore is not None and cap is not None and abs(restore - cap) < 1.0:
        # (#949) a value to restore that is SEM's own cap restores nothing
        # but the battery's full power
        restore = None
    candidates = [v for v in (restore, _as_float(hw_max_w))
                  if v is not None and v > 0]
    if not entity or not candidates:
        return None
    return (entity, max(candidates), restore)


async def async_send(hass: HomeAssistant, entity_id: str, native: float) -> None:
    """The put-back itself. Raises when the integration says no."""
    # The longer wait: a slow Modbus write is cancelled by a wait cut short
    # (#1495), and the limit can be any brand's.
    await async_call_answered(
        hass, "number", "set_value",
        {"entity_id": entity_id, "value": native},
        timeout_s=SLOW_ANSWER_TIMEOUT_S)


class RetiredChargeCap:
    """The put-back, driven once per coordinator cycle until it is done.

    ``store`` is duck-typed (``async_load`` / ``async_remove``), so this
    module holds no Home Assistant import and a test can hand it a dict.
    """

    def __init__(self, store: Any = None) -> None:
        self._store = store
        #: nothing is owed (any more) in this lifetime
        self.done: bool = store is None
        self._owed: Optional[tuple[Any, ...]] = None
        self._record: Any = None
        self._loaded: bool = False
        #: when SEM could first act on a put-back that is still owed
        self._owed_since: Optional[float] = None
        #: the hour has passed and the home was told, once
        self._said: bool = False
        self._refusals: int = 0
        self._retry_at: Optional[float] = None
        self._seen_since: Optional[float] = None
        self._clock = time.monotonic

    async def _load(self, hw_max_w: float) -> None:
        self._loaded = True
        try:
            record = await self._store.async_load()
        except Exception:  # noqa: BLE001 — asked again at the next start
            _LOGGER.debug("retired charge cap: record unreadable", exc_info=True)
            self.done = True
            return
        self._record = record
        self._owed = owed_from_record(
            record, full_power_w(None, "", hw_max_w))
        if self._owed is None:
            self.done = True

    async def _forget(self) -> None:
        try:
            await self._store.async_remove()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("retired charge cap: could not clear the record",
                          exc_info=True)

    async def pending(self, hw_max_w: float, hass: HomeAssistant | None = None) -> Optional[tuple[Any, ...]]:
        """``(entity_id, watts, store)`` still owed, for an unload: read
        from the record when no cycle has asked yet. Never raises."""
        if self._store is None:
            return None
        if not self._loaded:
            try:
                record = await self._store.async_load()
            except Exception:  # noqa: BLE001 — a lost record is not a lost unload
                return None
        else:
            record = None if self.done else self._record
        entity = (str(record.get("entity_id") or "")
                  if isinstance(record, dict) else "")
        owed = owed_from_record(record, full_power_w(hass, entity, hw_max_w))
        return (owed[0], owed[1], self._store) if owed else None

    async def step(self, hass: HomeAssistant, *, hw_max_w: float, observer: bool,
                   yielded: bool = False) -> Optional[str]:
        """One cycle. Returns None when nothing is owed, else a token:
        restored | refused | waiting | unreadable | observer | yielded."""
        if self.done:
            return None
        if yielded or observer:
            # the 15 minutes of reads count only cycles in which SEM acted,
            # and so does the hour before the home is told
            self._seen_since = None
            self._owed_since = None
            return "yielded" if yielded else "observer"
        if not self._loaded:
            await self._load(hw_max_w)
            if self.done:
                return None  # type: ignore[unreachable]  # the awaited load sets it
        entity = self._owed[0]  # type: ignore[index]  # not done means a record is owed
        # asked every cycle: a limit read only now may name its own maximum
        entity, watts, restore = owed_from_record(  # type: ignore[misc]  # not done means a record is owed
            self._record, full_power_w(hass, entity, hw_max_w)) or self._owed
        prepared = _fit(hass, entity, watts)
        now = self._clock()
        if self._owed_since is None:
            self._owed_since = now
        if prepared is None:
            # After a restart the entity may only be loading, a device may
            # be offline for days, and an entity may be gone from Home
            # Assistant. The cap may still be on in each case, so the
            # record stays and the read is tried again next cycle.
            self._say_once(hass, entity, watts, now)
            return "unreadable"
        native, fitted = prepared
        if self._refusals and self._seen(hass, entity, fitted, restore, now):
            _LOGGER.info(
                "Battery charge pacing was removed: %s has read a value that "
                "is no cap of SEM's for %.0f min — the put-back is done",
                entity, SEEN_S / 60.0)
            await self._finish(hass)
            return "restored"
        if self._retry_at is not None and now < self._retry_at:
            self._say_once(hass, entity, fitted, now)
            return "waiting"
        try:
            await async_send(hass, entity, native)
        except Exception as err:  # noqa: BLE001 — any "no" keeps the record
            self._refused(entity, fitted, err)
            self._say_once(hass, entity, fitted, now)
            return "refused"
        _LOGGER.info(
            "Battery charge pacing was removed: the charge limit %s is put "
            "back to %.0f W", entity, fitted)
        await self._finish(hass)
        return "restored"

    async def _finish(self, hass: HomeAssistant) -> None:
        self.done = True
        self._owed = None
        self._record = None
        # always: a Repair raised before a reload is this entry's too
        self._said = False
        _unsay_not_put_back(hass)
        await self._forget()

    def _say_once(self, hass: HomeAssistant, entity: str, watts: float, now: float) -> None:
        """An hour after SEM could first act and the cap may still be on:
        one WARNING and one Repair. The limit's own reading is named when
        there is one, else the cap the record holds."""
        if self._said or now - self._owed_since < REPAIR_AFTER_S:  # type: ignore[operator]  # set by step before it asks
            return
        self._said = True
        current = _read_watts(hass, entity)
        if current is None and isinstance(self._record, dict):
            current = _as_float(self._record.get("cap_w"))
        _LOGGER.warning(
            "Battery charge pacing was removed, and the charge limit %s was "
            "not put back to %.0f W in %.0f min. The battery may still "
            "charge slowly. SEM keeps trying; set the limit by hand to end "
            "it sooner.", entity, watts, REPAIR_AFTER_S / 60.0)
        _say_not_put_back(hass, entity, watts, current)

    def _seen(self, hass: HomeAssistant, entity: str, watts: float, restore: Any, now: float) -> bool:
        """(#1497) Has the limit read a value that is no cap of SEM's for
        ``SEEN_S``? A cap never passes the battery's full power, and the
        put-back is at least that, so a read at or above it counts, and so
        does the value held before the cap. Any other read starts the time
        again."""
        register_w = _read_watts(hass, entity)
        if register_w is None:
            return False
        band = max(100.0, _step_w(hass, entity) / 2.0)
        if not (register_w >= watts - band
                or (restore is not None and abs(register_w - restore) < band)):
            self._seen_since = None
            return False
        if self._seen_since is None:
            self._seen_since = now
        return now - self._seen_since >= SEEN_S

    def _refused(self, entity: str, watts: float, err: Exception) -> None:
        """A WARNING on tries 1, 2, 4, 8 …; the wait counts from the
        answer."""
        self._refusals += 1
        n = self._refusals
        wait = min(RETRY_S * 2 ** min(n - 1, 10), RETRY_MAX_S)
        self._retry_at = self._clock() + wait
        if n & (n - 1) == 0:
            _LOGGER.warning(
                "Battery charge pacing was removed, and the charge limit on "
                "%s was not put back to %.0f W (%s, try %d). The battery "
                "stays capped; SEM sends it again in %.0f s.",
                entity, watts, str(err) or type(err).__name__, n, wait)


async def async_put_back_on_unload(hass: HomeAssistant, held: Optional[tuple[Any, ...]],
                                   reason: str) -> Optional[str]:
    """One try for an entry that is disabled or removed: put the value
    back, and drop the record once the integration took it. Never raises."""
    if not held:
        return None
    try:
        entity, value, store = held
    except (TypeError, ValueError):
        return None
    try:
        prepared = _fit(hass, entity, float(value))
        if prepared is None:
            # A raw watt value could land 1000x off on a kW limit. Keep the
            # record: the next start puts it back.
            _LOGGER.warning(
                "The charge limit %s cannot be read on %s — it stays at the "
                "cap of the removed charge pacing", entity, reason)
            return None
        await async_send(hass, entity, prepared[0])
    except Exception as err:  # noqa: BLE001 — an unload must not fail on this
        _LOGGER.warning(
            "The charge limit on %s was NOT put back on %s (%s). It stays at "
            "the cap of the removed charge pacing. Set it back by hand.",
            entity, reason, str(err) or type(err).__name__)
        return None
    if store is not None:
        try:
            await store.async_remove()
        except Exception:  # noqa: BLE001
            pass
    _unsay_not_put_back(hass)
    return f"charge limit {entity} restored to {float(value):.0f} W ({reason})"
