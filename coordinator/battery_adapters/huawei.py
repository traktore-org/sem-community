"""HuaweiBatteryAdapter — Huawei SUN2000 + LUNA2000.

Wraps:
- Today's HuaweiChargeAdapter (forcible_charge_soc service) for
  command_force_charge / command_stop_force_charge
- The number.set_value path that BatteryProtectionMixin used for
  command_limit_discharge / command_normal

Brand quirks:
- LUNA2000 supports power-based forced charge (not just SOC ramp)
- Discharge limit entity is brand-specific (typically
  ``number.batteries_maximale_entladeleistung``)
- Force-charge service requires target_soc + power + duration
"""
from __future__ import annotations

import logging
import time
from typing import Any, TYPE_CHECKING, cast

from ..charger_types import BatteryIntent, ExportIntent, ExportNotNow
from ..power_control import async_write_power_setpoint_verbose
from .base import BatteryControlAdapter

from ...utils.answered_call import SLOW_ANSWER_TIMEOUT_S, async_call_answered
from ...utils.log_gate import log_on_change
from ...utils.device_fields import device_only_field

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceRegistry
    from .force_charge import ChargeStatus

_LOGGER = logging.getLogger(__name__)


def _huawei_identifiers(dev: Any) -> list[Any]:
    """Every ``huawei_solar`` identifier on ``dev``, sorted.

    Sorted because the registry holds identifiers in a SET: picking "the
    first" gives a different answer on different runs, and the answer here
    decides which battery SEM commands.
    """
    out = []
    for ident in getattr(dev, "identifiers", ()) or ():
        try:
            domain, value = ident
        except (ValueError, TypeError):
            continue
        if domain == "huawei_solar":
            out.append(str(value))
    return sorted(out)


def _forcible_word(state: Any) -> str | None:
    """(#1579) The words of ``huawei_solar``'s "Forcible charge" sensor:
    ``Stopped``, ``Charging at 2500W until 100%``, ``Discharging at …``.
    Returns ``"charge"``, ``"discharge"``, ``"stopped"``; None for an
    unreadable state or words SEM does not know."""
    v = str(state or "").strip().lower()
    if v in ("", "unknown", "unavailable", "none"):
        return None
    if v.startswith("discharg"):
        return "discharge"
    if v.startswith("charg"):
        return "charge"
    if "stop" in v or v == "idle":
        return "stopped"
    return None


def _read_at(st: Any) -> float | None:
    """(#1579) When Home Assistant last took a reading of ``st`` (wall clock,
    s): ``last_reported`` moves on every read, ``last_updated`` only on a
    change."""
    stamp = getattr(st, "last_reported", None) or getattr(st, "last_updated", None)
    if stamp is None:
        return None
    try:
        return float(stamp.timestamp())
    except Exception:  # noqa: BLE001 — no time: not known
        return None


def _huawei_solar_devices(hass: HomeAssistant, reg: DeviceRegistry) -> list[Any]:
    """Every ``huawei_solar`` device, asked the way Home Assistant supports.

    (#1026) The two resolvers below used to read ``reg.devices``. In HA 2026.8
    that became a view that logs a deprecation for every custom integration
    that reads it as a mapping, and it is removed in 2027.9. Both resolvers
    swallow their errors, so the removal would have arrived as "no Huawei
    inverter found": forcible charge, forcible discharge and the feed-in cut
    all quietly gone (bug class 48).

    ``reg.async_get`` and ``async_entries_for_config_entry`` read the registry's
    real containers, not that view — checked against HA's own source, so the
    log line goes away rather than moving. Asking per config entry is also the
    better question: only a ``huawei_solar`` device can ever match here, so
    there is no reason to walk the whole fleet.

    Nothing is caught here. A host lookup that changed shape must reach the
    caller's WARNING, never be read as an empty house.
    """
    from homeassistant.helpers import device_registry as dr
    out: list[Any] = []
    seen: set[str] = set()
    for entry in hass.config_entries.async_entries("huawei_solar"):
        entry_id = str(getattr(entry, "entry_id", "") or "")
        if not entry_id:
            continue
        for dev in dr.async_entries_for_config_entry(reg, entry_id) or ():
            dev_id = str(getattr(dev, "id", "") or "")
            if dev_id and dev_id not in seen:
                seen.add(dev_id)
                out.append(dev)
    # A stable order, which the old fleet walk had and a per-entry index does
    # not: HA re-indexes a device on every update, so "the first battery" would
    # otherwise move to another battery after the inverter reports a new
    # firmware version.
    out.sort(key=lambda d: (_huawei_identifiers(d), str(getattr(d, "id", ""))))
    return out


class HuaweiBatteryAdapter(BatteryControlAdapter):
    #: (#1427) the limit is written in watts only (no percent base)
    PERCENT_LIMIT_OK = False
    """Huawei battery control. Delegates forced charge to the
    existing :class:`HuaweiChargeAdapter` for backward compat."""

    # ── (#955) export control is SERVICE-shaped on huawei_solar ──────────
    _EXTERNAL_MODES = ("di active scheduling", "remote scheduling")

    def _export_readback_entity(self) -> str:
        """The huawei_solar ``*_active_power_control`` sensor — configured, or
        found in the entity registry (review of the first cut: the config key
        is never written by the flow, so a config-only read was dead code and
        the guard WOULD have written under DI Active Scheduling)."""
        ent = str(self._config.get("export_control_readback_entity", "") or "")
        if ent:
            return ent
        try:
            from homeassistant.helpers import entity_registry as er
            reg = er.async_get(self._hass)
            for e in reg.entities.values():
                if (str(getattr(e, "platform", "")) == "huawei_solar"
                        and "active_power_control" in str(e.entity_id)):
                    return str(e.entity_id)
        except Exception:  # noqa: BLE001 — no registry, no read-back
            pass
        return ""

    #: States that are the absence of an answer, not an answer.
    _UNREAD = ("", "unavailable", "unknown", "none")

    def _export_mode_read(self) -> str | None:
        """The inverter's active-power mode, or ``None`` for UNREAD.

        Three states, never two: a missing entity and an ``unavailable`` one
        are both "I could not ask", and the caller must not fold that into
        "no". `.175`'s readback sensor sat ``unavailable`` for two hours on
        17.09 while the inverter was under DI scheduling the whole time.
        """
        ent = self._export_readback_entity()
        st = self._hass.states.get(ent) if ent else None
        if st is None:
            return None
        mode = str(getattr(st, "state", "") or "").strip()
        return None if mode.lower() in self._UNREAD else mode

    def _external_scheduling(self) -> bool | None:
        """Is the inverter under an operator's digital-input / remote schedule?

        ``True`` / ``False`` / ``None`` — a zero-export write REPLACES this
        mode rather than sitting beside it, so an unreadable mode is not
        permission. It used to be: ``unavailable`` matched none of
        ``_EXTERNAL_MODES`` and the guard cut as if the inverter were free.
        """
        mode = self._export_mode_read()
        if mode is None:
            return None
        return any(m in mode.lower() for m in self._EXTERNAL_MODES)

    def _export_device_id(self) -> str:
        """The INVERTER device — not the battery one every other call uses.

        `huawei_solar` splits its services by device TYPE: `forcible_charge`
        resolves a battery (`.../battery_1`), while the feed-in verbs go
        through `get_inverter_data`, which raises `wrong_device_type` for
        anything that is not the inverter itself. `_inverter_device_id` is,
        despite its name, the BATTERY device — `_autodetect_battery_device`
        looks for `connected_energy_storage` or `/battery` on purpose (#523).

        Handing that to `set_zero_power_grid_connection` refuses EVERY time, on
        every zero-config Huawei install — which is the common one. It never
        surfaced because the unit tests stub the id and the rig ran in observer
        mode, where the call is never made. Found on PROD by reading the
        device registry rather than by firing at it: `Inverter` is
        `('huawei_solar', 'BT2470369058')`, `Battery 1` is
        `('huawei_solar', 'BT2470369058/battery_1')` with `via_device_id`
        pointing at the inverter.
        """
        cached = getattr(self, "_export_device_id_cache", None)
        if cached is not None:
            return cast(str, cached)
        found = self._resolve_inverter_device() or ""
        self._export_device_id_cache = found
        return found

    def _resolve_inverter_device(self) -> str | None:
        """The huawei_solar device the feed-in verbs accept.

        An explicit ``export_device_id`` wins. Otherwise: the battery hangs off
        its inverter via ``via_device_id``, which is the authoritative link;
        failing that (a solar-only Huawei), a root device whose identifier
        carries no ``/`` sub-part — optimizers and batteries both have one.
        """
        explicit = str(self._config.get("export_device_id", "") or "")
        if explicit:
            return explicit
        try:
            from homeassistant.helpers import device_registry as dr
            reg = dr.async_get(self._hass)
        except Exception:  # noqa: BLE001 — resolution never breaks a cycle
            return None
        try:
            batt_id = str(getattr(self, "_inverter_device_id", "") or "")
            if batt_id:
                batt = reg.async_get(batt_id)
                via = device_only_field(batt, "via_device_id")
                if via and _huawei_identifiers(reg.async_get(via)):
                    return cast("str | None", via)
            for dev in _huawei_solar_devices(self._hass, reg):
                idents = _huawei_identifiers(dev)
                if not idents or any("/" in i for i in idents):
                    continue
                if device_only_field(dev, "via_device_id") is None:
                    return cast("str | None", dev.id)
        except Exception as err:  # noqa: BLE001
            # (#1026, class 48) The old body read `reg.devices` and let the
            # caller's silence cover anything that went wrong. A host lookup
            # that changed shape must be said out loud, not read as "no
            # Huawei inverter on this install".
            _LOGGER.warning(
                "Huawei: cannot resolve the inverter device: %s", err)
        return None

    async def command_limit_export(self, watts: float) -> None:
        device_id = self._export_device_id()
        if not device_id:
            raise NotImplementedError("no Huawei battery/inverter device found (inverter_device_id)")
        w = max(0.0, float(watts))
        if self._last_export_limit_w is not None and abs(self._last_export_limit_w - w) < 1.0:
            return                       # #538 — a repeat is pure cost
        # The mode check comes AFTER the repeat check on purpose: a repeat of
        # what SEM already wrote replaces nothing, and SEM's own write is what
        # knocks the readback `unavailable` for ~60 s (live, 17.09 — every
        # write did it). Checked first, the cut would have refused itself.
        external = self._external_scheduling()          # True / False / None
        override = bool(self._config.get("export_guard_override_external", False))
        if external is True and not override:
            raise NotImplementedError(
                "inverter is under external scheduling — an operator's mode is "
                "not SEM's to replace")
        self._export_recall()
        # (#908) Capture what SEM is about to replace, BEFORE replacing it.
        self._capture_export_prior()
        # (#1496) No cut without a mode to put back. The override used to
        # let a cut out while the mode read ``unavailable``: nothing was
        # kept, and the put-back then took the cap off, so an inverter
        # found in "DI Active Scheduling" was left at "Limited to 100 %".
        # A mode that does not read now is asked again next cycle, and
        # refused only once it stayed unread for ``EXPORT_MODE_WAIT_S``.
        if not self._export_found_known() or (external is None and not override):
            self._export_mode_unread()
        self._export_unread_since = None
        # (#1496) SEM's from the moment it is sent: a write that timed out
        # or was refused may still land, so its put-back must go out. It
        # waits for the answer (the slow Modbus wait, as the put-back), so a
        # "no" reaches the guard. The repeat check above keys on
        # ``_last_export_limit_w``, set only once the write was taken.
        self._last_export_intent = ExportIntent.LIMIT
        self._export_cut_sent_w = w          # (#1496) what the read may echo
        self._export_remember()
        await self._export_cut_leaves()
        if w <= 0.0:
            await async_call_answered(
                self._hass, "huawei_solar", "set_zero_power_grid_connection",
                {"device_id": device_id}, timeout_s=SLOW_ANSWER_TIMEOUT_S)
        else:
            await async_call_answered(
                self._hass, "huawei_solar", "set_maximum_feed_grid_power",
                {"device_id": device_id, "power": int(round(w))},
                timeout_s=SLOW_ANSWER_TIMEOUT_S)
        self._last_export_limit_w = w

    #: Mode string (the readback sensor's own words) -> how to put it back.
    #: ``reset_maximum_feed_grid_power`` is NOT a universal restore: the
    #: integration documents it as *"Set Active Power Control to 'Unlimited'"*,
    #: so using it on an inverter that was under DI scheduling or a percent cap
    #: silently moves it to a THIRD state (#908 — hand back what SEM found).
    _RESTORE = {
        "unlimited": ("reset_maximum_feed_grid_power", None),
        "di active scheduling": ("set_di_active_power_scheduling", None),
        "zero power": ("set_zero_power_grid_connection", None),
    }

    def _capture_export_prior(self) -> None:
        """(#908) Read the inverter's CURRENT active-power mode, once per cut.

        Found on PROD, whose SUN2000 has sat in ``DI Active Scheduling`` — the
        grid operator's ripple-control receiver driving the dry contacts — for
        as long as its history goes back. ``ACTIVE_POWER_CONTROL_MODE`` is ONE
        register with five mutually exclusive values, so SEM's zero-export does
        not sit beside the operator's mode, it REPLACES it; and the old release
        would then have left the inverter ``Unlimited``, out of the operator's
        scheme entirely, with nothing in SEM aware of it.
        """
        known = getattr(self, "_export_prior_mode", None)
        if known is not None and known[0]:
            return          # already known — see the note on the release
        # (#1496) Only a mode READ is kept as what SEM found. An unread one
        # (the sensor ``unavailable`` while the override lets the cut out)
        # was kept too, for the whole lifetime: every later release then
        # took the cap off, even once the mode read "DI Active Scheduling".
        # Unread, the release still takes the cap off (the last resort),
        # and the next cut reads again. A read of SEM's own cut is not the
        # inverter's mode: the read lags a write by minutes (see the note
        # on the release), so it stays unread.
        mode, nums = self._read_export_prior()
        if mode and self._echoes_own_cut(mode, nums):
            mode = ""
        self._export_prior_mode = (mode, nums) if mode else None

    def _echoes_own_cut(self, mode: str, nums: Any) -> bool:
        """(#1496) Is ``mode`` what a cut SEM sent in this lifetime shows?"""
        sent = getattr(self, "_export_cut_sent_w", None)
        if sent is None:
            return False
        key = str(mode).strip().lower()
        if sent <= 0.0:
            return key == "zero power"
        watt = (nums or {}).get("watt")
        try:
            return (key.startswith("limited to") and not key.endswith("%")
                    and watt is not None and int(watt) == int(round(sent)))
        except (TypeError, ValueError):
            return False

    #: (#1496) How long a cut waits for the inverter's mode to read before
    #: it is refused. SEM's own write knocks the read out for about a minute.
    #: A wait last asked about longer ago than this is an older one; a
    #: refusal ends its wait, so the next window starts its own.
    EXPORT_MODE_WAIT_S: float = 300.0
    _export_unread_since: float | None
    _export_unread_since = None
    _export_unread_asked: float | None
    _export_unread_asked = None
    #: (#1496) The put-back a previous lifetime saved, kept after it was
    #: sent: what SEM found, for a cut made before the mode reads again.
    _export_found_recipe: Any
    _export_found_recipe = None
    _mono = staticmethod(time.monotonic)

    def _export_found_known(self) -> bool:
        """(#1496) Does SEM know what a cut would replace?"""
        known = getattr(self, "_export_prior_mode", None)
        return bool((known and known[0]) or self._adopted_recipe
                    or self._export_found_recipe)

    def _export_mode_unread(self) -> None:
        """(#1496) The mode did not read: wait, then refuse. Always raises."""
        now = self._mono()
        asked, self._export_unread_asked = self._export_unread_asked, now
        if (self._export_unread_since is None or asked is None
                or now - asked > self.EXPORT_MODE_WAIT_S):
            self._export_unread_since = now
        if now - self._export_unread_since < self.EXPORT_MODE_WAIT_S:
            raise ExportNotNow(
                "cannot read the inverter's active-power mode yet — "
                "SEM asks again")
        self._export_unread_since = None
        ent = self._export_readback_entity()
        if not ent or self._hass.states.get(ent) is None:
            # huawei_solar ships this sensor switched off
            raise NotImplementedError(
                "cannot read the inverter's active-power mode — its "
                "\"Active power control\" sensor has no state (switched "
                "off?), and SEM does not replace a mode it cannot see")
        raise NotImplementedError(
            "cannot read the inverter's active-power mode — refusing "
            "to replace a mode SEM cannot see")

    # ── (#1496) what SEM found outlives the adapter, for a while ─────────
    #: huawei_solar shows a write only minutes later (measured 8-14 min),
    #: for as long as Home Assistant runs. A reload builds a new adapter
    #: inside that time, so what the old one found, and that its cut may
    #: still show, is kept in ``hass.data`` per inverter — and taken over
    #: only this long after SEM's last write. Later the read is true again
    #: and a new adapter reads it itself (the owner may have changed it).
    EXPORT_READ_LAG_S: float = 1800.0
    _EXPORT_MEMORY_KEY = "solar_energy_management_huawei_export_found"
    _export_recalled = False

    def _export_memory(self) -> Any | None:
        data = getattr(self._hass, "data", None)
        device_id = self._export_device_id()
        if not isinstance(data, dict) or not device_id:
            return None
        return data.setdefault(self._EXPORT_MEMORY_KEY, {}).setdefault(device_id, {})

    def _export_recall(self) -> None:
        """Once per adapter: take over what an earlier adapter found. Only
        what this one does not know itself. Never raises."""
        if self._export_recalled:
            return
        self._export_recalled = True
        try:
            mem = self._export_memory()
            if not mem or (self._mono() - float(mem["written_at"])
                           > self.EXPORT_READ_LAG_S):
                return
            known = getattr(self, "_export_prior_mode", None)
            if not (known and known[0]) and mem.get("prior_mode"):
                self._export_prior_mode = tuple(mem["prior_mode"])
            if self._export_found_recipe is None and mem.get("found"):
                self._export_found_recipe = dict(mem["found"])
            if getattr(self, "_export_cut_sent_w", None) is None \
                    and mem.get("cut_sent_w") is not None:
                self._export_cut_sent_w = float(mem["cut_sent_w"])
        except Exception:  # noqa: BLE001 — a memory never costs the cut
            _LOGGER.debug("Huawei: export memory not read", exc_info=True)

    def _export_remember(self) -> None:
        """After each export write of SEM's. Never raises."""
        try:
            mem = self._export_memory()
            if mem is None:
                return
            known = getattr(self, "_export_prior_mode", None)
            mem["prior_mode"] = known if (known and known[0]) else None
            mem["found"] = (dict(self._export_found_recipe)
                            if self._export_found_recipe else None)
            mem["cut_sent_w"] = getattr(self, "_export_cut_sent_w", None)
            mem["written_at"] = self._mono()
        except Exception:  # noqa: BLE001 — a memory never costs the cut
            _LOGGER.debug("Huawei: export memory not written", exc_info=True)

    def adopt_export_prior(self, recipe: dict[str, Any]) -> None:
        """(#1496) The cut a previous lifetime made is what the read may
        still show for minutes: it is SEM's own, never the mode SEM found."""
        super().adopt_export_prior(recipe)
        self._export_cut_sent_w = 0.0

    def _export_own_recipe(self, recipe: dict[str, Any] | None) -> bool:
        """(#1496) Is ``recipe`` a mode of THIS inverter, in its own words?"""
        if not isinstance(recipe, dict) or recipe.get("domain") != "huawei_solar":
            return False
        device_id = self._export_device_id()
        data = recipe.get("data")
        return bool(device_id) and isinstance(data, dict) \
            and data.get("device_id") == device_id

    def _read_export_prior(self) -> tuple[Any, ...]:
        """The inverter's mode as ``(mode, {watt, percent})`` — a pure read,
        shared by the capture (which stores it) and the dry-run (which never
        does). UNREAD is recorded as UNREAD — never as the literal word
        "unavailable", which would read like a fifth inverter mode."""
        ent = self._export_readback_entity()
        st = self._hass.states.get(ent) if ent else None
        if st is None:
            return ("", None)
        attrs = getattr(st, "attributes", None) or {}
        mode = self._export_mode_read()
        return (mode or "",
                {"watt": attrs.get("maximum_power_watt"),
                 "percent": attrs.get("maximum_power_percent")})

    def export_release_recipe(self) -> dict[str, Any] | None:
        """How to put the inverter back exactly as SEM found it."""
        adopted = getattr(self, "_adopted_recipe", None)
        if adopted:
            # A previous lifetime's capture beats anything readable now: the
            # inverter currently reports SEM's own cut, so re-deriving here
            # would restore "Zero Power" or fall back to "Unlimited".
            return dict(adopted)
        self._export_recall()
        mode, nums = getattr(self, "_export_prior_mode", None) or ("", None)
        if not mode and self._export_found_recipe:
            # (#1496) no mode read in this lifetime: what the last one found
            return dict(self._export_found_recipe)
        device_id = self._export_device_id()
        if not device_id:
            return None
        return self._recipe_for_prior(device_id, mode, nums)

    def _recipe_for_prior(self, device_id: str, mode: str, nums: Any) -> dict[str, Any]:
        """The service that puts the inverter back into ``mode``."""
        key = str(mode).strip().lower()
        if key in self._RESTORE:
            service, _ = self._RESTORE[key]
            return {"domain": "huawei_solar", "service": service,
                    "data": {"device_id": device_id}}
        if key.startswith("limited to") and nums:
            if key.endswith("%") and nums.get("percent") is not None:
                return {"domain": "huawei_solar",
                        "service": "set_maximum_feed_grid_power_percent",
                        "data": {"device_id": device_id,
                                 "power_percentage": float(nums["percent"])}}
            if nums.get("watt") is not None:
                return {"domain": "huawei_solar",
                        "service": "set_maximum_feed_grid_power",
                        "data": {"device_id": device_id,
                                 "power": int(nums["watt"])}}
        return self._uncapped_recipe(device_id)

    @staticmethod
    def _uncapped_recipe(device_id: str) -> dict[str, Any]:
        """Take the cap off, in a dialect the hardware accepts.

        Measured on the reference SUN2000 (17.09.2026, .175 against the same
        inverter PROD talks to): ``reset_maximum_feed_grid_power`` — mode 0,
        ``Unlimited`` — does not land. The service returns cleanly and the
        register then reads ``DI Active Scheduling``: a value that call never
        wrote, so the inverter is choosing its own fallback rather than
        accepting mode 0. Tried from two different starting modes, three
        times. The same register through the same code path took mode 7
        (``set_maximum_feed_grid_power_percent(100)``) and mode 1 without
        complaint, and mode 7 then held untouched for eight minutes. 100 % of
        nominal IS the inverter's maximum, so the intent is identical to
        ``Unlimited`` and only the dialect differs.

        (The write itself takes 17-40 s either way — that is ordinary modbus
        latency on this link, not a symptom. The refusal is the OUTCOME.)

        So the last resort — prior unknown or unreadable — asks for no cap,
        never for ``Unlimited``. A prior that was READ as ``Unlimited`` still
        gets the plain reset: that is what the inverter itself reported.
        """
        return {"domain": "huawei_solar",
                "service": "set_maximum_feed_grid_power_percent",
                "data": {"device_id": device_id, "power_percentage": 100.0}}

    async def command_release_export(self) -> None:
        # Put back the mode SEM found — NOT always 'Unlimited'. One register,
        # five mutually exclusive values (#908).
        # (#1498) A saved put-back carries its own device, so it goes out
        # without the lookup: taken, then refused for a device not found,
        # it could never be sent in this lifetime.
        recipe = self.export_release_recipe()
        if not recipe:
            raise NotImplementedError("no Huawei battery/inverter device found (inverter_device_id)")
        # (#1495) wait for the answer: a "no" raises here, before the record
        # is dropped, so the guard sends it again. The longer wait: a wait
        # cut short cancels this slow Modbus write.
        await async_call_answered(
            self._hass, recipe["domain"], recipe["service"],
            dict(recipe["data"]), timeout_s=SLOW_ANSWER_TIMEOUT_S)
        # The prior is KEPT, not cleared. `huawei_solar` polls the
        # configuration registers on its own slow schedule — PROD's view of
        # this mode lagged a real write by 7m55s and then 14m21s (measured
        # 17.09.2026). Clearing it here means the NEXT cut re-reads, and a
        # cut → release → cut inside that window reads back SEM's OWN
        # `Zero Power` as the inverter's baseline. The release would then
        # "restore" the meter shut, and keep restoring it: a latch that
        # never lets the house export again, with SEM believing it had let
        # go. The operator's mode is a standing configuration, not a
        # per-cycle value, so the FIRST honest read is the one to keep.
        # (`export_release_recipe` already refuses to re-derive for exactly
        # this reason after a restart, via `_adopted_recipe`.)
        # (#1496) The same after a restart: the saved put-back just sent is
        # what SEM found. Dropped, the next cut inside that window read
        # SEM's own "Zero Power" as the inverter's mode and every later
        # release shut the meter again. A mode read later replaces it.
        # Only a put-back in this inverter's own words: one taken over from
        # another adapter (a number's old value) is not this register's mode.
        # And only one for this inverter.
        if self._export_own_recipe(self._adopted_recipe):
            self._export_found_recipe = dict(cast("dict[str, Any]", self._adopted_recipe))
        self._adopted_recipe = None
        self._export_remember()
        self._last_export_limit_w = None
        self._last_export_intent = ExportIntent.RELEASE

    def export_dry_run(self, intent: Any, watts: float) -> dict[str, Any]:
        """(#955) The verb's answer without the write — see the base class.

        Walks the SAME checks as ``command_limit_export`` in the same order
        (device, mode — the repeat check is skipped: a dry-run always shows
        the recipe), and for a release derives the recipe the way the real
        release would: the adopted one, else the captured prior, else — an
        observer rig has never cut — from what the readback says right now.
        """
        device_id = self._export_device_id()
        if not device_id:
            return {"service": None, "data": None,
                    "why": "no Huawei battery/inverter device found (inverter_device_id)"}
        self._export_recall()
        if intent is ExportIntent.LIMIT:
            external = self._external_scheduling()          # True / False / None
            override = bool(self._config.get("export_guard_override_external", False))
            if external is True and not override:
                return {"service": None, "data": None, "why": (
                    "inverter is under external scheduling — an operator's mode is "
                    "not SEM's to replace")}
            # (#1496) the cut's own rule, without the capture: no cut
            # without a mode to put back
            mode, nums = self._read_export_prior()
            if mode and self._echoes_own_cut(mode, nums):
                mode = ""
            if not (mode or self._export_found_known()) or (
                    external is None and not override):
                return {"service": None, "data": None, "why": (
                    "cannot read the inverter's active-power mode — refusing "
                    "to replace a mode SEM cannot see")}
            w = max(0.0, float(watts))
            if w <= 0.0:
                return {"service": "huawei_solar.set_zero_power_grid_connection",
                        "data": {"device_id": device_id}, "why": None}
            return {"service": "huawei_solar.set_maximum_feed_grid_power",
                    "data": {"device_id": device_id, "power": int(round(w))}, "why": None}
        recipe = self.export_release_recipe()
        # (#1496) a cut SEM holds shows what its release sends; only an
        # adapter that never cut derives it from the read
        if recipe is None or not self.holds_export_cut() \
                and getattr(self, "_export_prior_mode", None) is None \
                and not getattr(self, "_adopted_recipe", None):
            mode, nums = self._read_export_prior()
            if mode and self._echoes_own_cut(mode, nums):
                mode = ""         # (#1496) SEM's own cut read back
            if mode or not self._export_found_recipe:
                recipe = self._recipe_for_prior(device_id, mode, nums)
        return {"service": f"{recipe['domain']}.{recipe['service']}",  # type: ignore[index]  # an adapter that cut has its recipe
                "data": dict(recipe["data"]), "why": None}  # type: ignore[index]  # an adapter that cut has its recipe

    @classmethod
    def expected_operating_modes(cls) -> set[str]:
        """(#845) SEM's whole model assumes the LUNA sits in
        maximise_self_consumption — the mode where ``forcible_charge`` /
        ``forcible_discharge_soc`` are proven to override cleanly. The other
        selector states (fully_fed_to_grid, time_of_use_luna2000,
        fixed_charge_discharge, adaptive) run the inverter's OWN schedule
        underneath SEM; whether the force services still bite there is
        UNVERIFIED (the issue's item 4 — a guided live test, not a guess)."""
        return {"maximise_self_consumption"}

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        super().__init__(hass, config)
        # Lazy import the existing forced-charge adapter so this
        # module's imports stay lightweight + the legacy adapter
        # can be deleted later without breaking the structural
        # plan.
        from .force_charge import HuaweiChargeAdapter
        self._charge_adapter = HuaweiChargeAdapter(hass, config)
        # Config keys for discharge limit
        self._discharge_control_entity = config.get(
            "battery_discharge_control_entity", "",
        )
        self._max_discharge_w = float(
            config.get("battery_max_discharge_power", 5000),
        )
        # Forced battery→grid discharge (#523). Real Huawei LUNA2000 has NO
        # "forcible discharge power" NUMBER entity — it's driven by the
        # ``huawei_solar.forcible_discharge_soc`` SERVICE (device_id +
        # target_soc + power), the discharge mirror of the forced-charge
        # service this adapter already uses. We override the base number-
        # write path to call that service when an inverter device_id is
        # configured; if instead a number entity is wired
        # (``battery_force_discharge_control_entity``) the base path is used.
        self._inverter_device_id = config.get("inverter_device_id", "")
        # Auto-detect the Huawei battery device when it isn't configured, so
        # forcible charge/discharge works with ZERO manual config (#523). The
        # huawei_solar services target the BATTERY device (identifier
        # ``.../connected_energy_storage`` or ``.../battery_<n>``), not the
        # inverter device.
        if not self._inverter_device_id:
            self._inverter_device_id = self._autodetect_battery_device() or ""
        # (#1509, class 26) The grid charge part takes the device found
        # here. It read only the settings, where no install has it, so
        # every Huawei grid charge failed with "no device".
        self._charge_adapter.device_lookup = lambda: self._inverter_device_id
        # (#1579) …and the device's own reading of what it runs, and the
        # record the packs on the device share
        self._charge_adapter.status_lookup = self._device_forcible
        self._charge_adapter.device_record = (
            lambda: self._device_sale_record() if self._inverter_device_id
            else None)
        # Target SOC (reserve floor) for the in-flight forced discharge.
        self._fd_floor_soc = 0.0
        # Whether a forcible discharge is currently active. The LUNA2000
        # BLOCKS if it gets stop_forcible_charge + another Modbus write
        # (e.g. the discharge-limit register) back-to-back in one cycle, so
        # every transition issues exactly ONE command and defers the rest to
        # the next cycle. This flag is the state that makes that possible.
        self._forcible_discharging = False
        # (#1175) The last sale cycle was spent on handing back SEM's limit,
        # so this one sends the sale, whether that write landed or not.
        self._sale_limit_tried = False
        # Whether a forcible CHARGE is currently active (started by SEM this
        # lifetime). Guards the startup orphan-clear from wrongly stopping a
        # charge that SEM itself issued this run (#589 Part C).
        self._forcible_charging = False
        # (#1509 review) the device's stop count when SEM's charge went out:
        # a stop sent since (by any pack) ended it, so it goes out again
        self._charge_epoch: Any = None
        # Stop-retry budget. Huawei Modbus writes are queued and can be
        # dropped / reordered under a flaky connection — a single
        # stop_forcible_charge sometimes doesn't land, leaving the battery
        # discharging. After exiting forcible we re-issue the (idempotent)
        # stop for a few extra cycles so it self-heals. forcible_discharge_soc
        # also self-terminates at target_soc=reserve, so this is belt-and-
        # braces over an already-bounded action.
        self._stop_retries = 0
        # #532 (PROD incident 2026-06-19): forcible_discharge_soc runs
        # AUTONOMOUSLY on the inverter until target_soc. A SEM restart / config
        # reload mid-discharge gives a fresh adapter ``_forcible_discharging =
        # False``, so ``_stop_forcible()`` returns early and never cancels the
        # in-flight op — the inverter drains the battery to the reserve floor
        # unsupervised (drained a PROD LUNA2000 80%→20% to grid). On the first
        # non-force-discharge cycle after startup we detect and cancel any
        # forcible op THIS adapter didn't start. One-shot; only consumed once
        # huawei_solar is actually loaded (so the status sensor is readable).
        self._startup_orphan_checked = False
        # H2 (review): shared across a fleet's adapters by the coordinator so a
        # multi-battery setup behind ONE inverter issues exactly one orphan
        # stop per device per startup (back-to-back stops block the LUNA2000).
        # Defaults to a private dict so a standalone adapter / unit test works.
        self._orphan_guard: dict[str, Any] = {}
        # (#1275) Packs on one device sell through one service call, and a
        # stop to the device ends every sale on it. The coordinator shares
        # this record across the packs; a standalone adapter gets its own.
        shared = config.get("device_sales")
        self._device_sales: dict[str, Any] = shared if isinstance(shared, dict) else {}
        self._sale_epoch = None
        # (#1579) when SEM's last sale went out (wall clock), and the wait
        # before a sale the battery ended goes out again
        from .force_charge import EndedWait
        self._sale_sent_at: float | None = None
        self._sale_ends = EndedWait()

    # ─── Capability ────────────────────────────────────────────

    @property
    def max_charge_power_w(self) -> float:
        return float(self._config.get("battery_max_charge_power", 5000))

    @property
    def max_discharge_power_w(self) -> float:
        return cast(float, self._max_discharge_w)

    @property
    def supports_forced_charge(self) -> bool:
        # (#1509) The charge is a service on the battery device and there is
        # no other charge control: no device, no charge. The plan asks the
        # same (``charge_command_configured``), so it plans none it can't run.
        return bool(self._inverter_device_id)

    @property
    def supports_forced_discharge(self) -> bool:
        # Service-based (inverter device_id) OR a wired number entity.
        # (#1571) A number whose range does not take the sale's sign is no
        # sale control; the service path writes no number, so it has no cut.
        if self.forced_sign_cut(BatteryIntent.FORCE_DISCHARGE):
            return False
        return bool(self._inverter_device_id) or bool(self._force_discharge_entity)

    def sale_setpoint_entity(self) -> str:
        """(#1182) With a device id the sale and its stop are services on
        the device; the number entity is never written."""
        if self._inverter_device_id:
            return ""
        return super().sale_setpoint_entity()

    def sale_surface(self) -> str:
        """(#1182) Packs on one device sell through one service call."""
        if self._inverter_device_id:
            return f"huawei_solar device {self._inverter_device_id}"
        return super().sale_surface()

    # ─── Forced discharge: huawei_solar service (no number entity) ──────

    async def command_force_discharge(
        self, power_w: float, floor_soc: float,
    ) -> None:
        """Sell to grid via ``huawei_solar.forcible_discharge_soc`` —
        discharge at ``power_w`` until SOC falls to ``floor_soc`` (the
        reserve). Issued ONCE; while already discharging at ~this power the
        call is a no-op (re-hammering the inverter blocks the LUNA2000)."""
        # #532: we are (re)asserting the forcible op ourselves — opt out of the
        # startup orphan-stop so a restart that resumes arbitrage continues
        # selling instead of stopping then restarting.
        self._startup_orphan_checked = True
        self._fd_floor_soc = floor_soc
        watts = max(0.0, min(float(power_w), self._max_discharge_w))
        # (#1175) SEM's own discharge limit (a 0 W hold) would cap the sale.
        # It goes back to the max first, as this cycle's only command (one
        # write per cycle, see __init__); the sale goes out on the next. If
        # that write failed, the sale still goes out next, and the write is
        # tried again after it, so a register that refuses it never holds
        # the sale back.
        if self._own_limit_held() and not self._sale_limit_tried:
            self._sale_limit_tried = True
            await self._hand_back_own_limit()
            return
        self._sale_limit_tried = False
        if not self._inverter_device_id:
            # No service → number-entity fallback (a user who wired one).
            await self._send_sale(power_w)
            self._forcible_discharging = bool(self._force_discharge_entity)
            return
        # (#1509) what forcible_discharge_soc takes: no more than the
        # battery's own maximum, a target of 12-100 % (a lower reserve was
        # refused on every try)
        watts = self._within_device_max(
            watts, "storage_maximum_discharging_power")
        floor_soc = float(max(self.SOC_SERVICE_MIN, int(floor_soc)))
        self._fd_floor_soc = floor_soc
        record = self._device_sale_record()
        if self._sale_ended_outside(record):       # (#1579)
            return
        if (self._forcible_discharging
                and abs(watts - self._last_force_discharge_w) < 100.0  # type: ignore[operator]  # set together with _forcible_discharging
                and self._sale_epoch == record["epoch"]):
            # (#1165 review) The sale stands: a success, so no error from an
            # earlier write is left in ``last_error`` (the base clears it on
            # every sale it sends, de-duplicated or not).
            self._last_error: str | None
            self._last_error = None
            self._last_intent = BatteryIntent.FORCE_DISCHARGE
            self._sale_sent = True   # (#1178) the sale runs this cycle
            return
        # (#1579) before the call: huawei_solar reads the device again inside
        # it, so a reading taken after this time is the device's answer
        sent_at = time.time()
        try:
            await self._hass.services.async_call(
                "huawei_solar", "forcible_discharge_soc",
                {
                    "device_id": self._inverter_device_id,
                    "target_soc": int(floor_soc),
                    "power": int(watts),
                }, blocking=True,
            )
            self._forcible_discharging = True
            self._last_force_discharge_w = watts
            self._sale_epoch = record["epoch"]
            self._sale_sent_at = sent_at
            record["sellers"].add(id(self))
            record["charge"] = None  # (#1579) no pack's charge runs there now
            self._forget_charge()    # (#1509 review) the sale replaced it
            self._sale_sent = True   # (#1178)
            _LOGGER.info(
                "Huawei battery: forcible discharge %.0f W to SOC %d%% "
                "(manual sell / arbitrage)", watts, int(floor_soc),
            )
            self._last_error = None
            self._last_intent = BatteryIntent.FORCE_DISCHARGE
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning(
                "Huawei battery: forcible_discharge_soc failed: %s", e,
            )
            self._last_error = f"forcible_discharge_soc failed: {e}"
            # _last_intent intentionally NOT updated — retry next cycle (#589)

    async def command_stop_force_discharge(self) -> None:
        # #532: also catch an orphan op from a prior instance (the flag-gated
        # _stop_forcible alone misses it on a fresh adapter).
        # #589: record STOP_FORCE_DISCHARGE only when the stop landed.
        cleared = await self._maybe_clear_startup_orphan()
        if not cleared:
            stopped = await self._stop_forcible()
            if not stopped and self._forcible_discharging:
                # Stop didn't land — leave _last_intent unchanged so the
                # next cycle re-issues. _stop_forcible already logged.
                self._last_error = "stop_forcible failed"
                return
        self._sale_ends.reset()     # (#1579 review) the sale's block is over
        self._last_error = None
        self._last_intent = BatteryIntent.STOP_FORCE_DISCHARGE

    async def _stop_forcible(self) -> bool:
        """Stop an active forcible discharge — ONE Modbus command, nothing
        else. Returns True if it issued a stop, so the caller does NOTHING
        else this cycle (a second write right after stop_forcible_charge
        makes the LUNA2000 ignore the stop / block). No-op when not
        currently forcing, so it's safe to call from every command."""
        if not self._forcible_discharging:
            return False
        ok = await self._issue_stop()
        if not ok:
            return False  # the stop was refused — keep forcing, retry next cycle
        self._forcible_discharging = False
        self._last_force_discharge_w = 0.0
        # Re-issue the stop on the next couple of NORMAL cycles — a single
        # Modbus stop can be dropped/reordered on a flaky link.
        self._stop_retries = 2
        return True

    def _device_sale_record(self) -> dict[str, Any]:
        """(#1275) What the packs on this device share: ``epoch`` counts the
        stops sent to it, ``sellers`` holds the packs whose sale stands.
        (#1579) ``charge``: ``(target %, power W, sent at)`` of the last
        charge a pack sent there, None once a stop or a sale went out."""
        return cast("dict[str, Any]", self._device_sales.setdefault(
            self._inverter_device_id,
            {"epoch": 0, "sellers": set(), "charge": None}))

    def _sibling_sells(self) -> bool:
        """(#1275) Does another pack's sale stand on this device?"""
        if not self._inverter_device_id:
            return False
        return bool(self._device_sale_record()["sellers"] - {id(self)})

    def _device_epoch(self) -> Any:
        """(#1509 review) How many stops went to this device; None: none."""
        if not self._inverter_device_id:
            return None
        return self._device_sale_record()["epoch"]

    def _forget_charge(self) -> None:
        """(#1509 review) The device does not run SEM's last charge now."""
        self._forcible_charging = False
        forget = getattr(self._charge_adapter, "forget_sent", None)
        if callable(forget):
            forget()

    def _count_device_stop(self) -> None:
        """(#1275, #1509 review) A stop landed on the device: it sells and
        charges for no pack now. (#1579) This pack's waits start again."""
        record = self._device_sale_record()
        record["epoch"] += 1
        record["sellers"].clear()
        record["charge"] = None
        self._sale_ends.reset()

    def _charge_ended_by_sibling_stop(self, counted: bool = True) -> bool:
        """(#1579, class 161) This pack counts a charge, and a stop went to
        the device since (another pack's, ``_issue_stop`` forgets this
        pack's own). That stop ended the charge here too: SEM's record goes,
        and no second stop is sent — the LUNA2000 does not take two writes
        back to back. ``counted=False`` (the charge's stop, review): also
        when this pack's charge was already ended by the battery — the stop
        that landed since covers it as well."""
        if self._charge_epoch is None:
            return False
        if counted and not self._forcible_charging:
            return False
        if self._device_epoch() == self._charge_epoch:
            return False
        self._forget_charge()
        return True

    #: (#1579) ``huawei_solar``'s "Forcible charge" sensor sits on the
    #: battery device, unique id ``<inverter serial>_<key>``: 2.0 names it
    #: the first way; the second is the register's older name (review)
    FORCIBLE_STATUS_KEYS = ("forcible_charge_discharge_write",
                            "storage_forcible_charge_discharge_write")

    def _device_forcible(self, since: float | None = None) -> str | None:
        """(#1579, class 97) What THIS battery device runs now, by its own
        "Forcible charge" sensor: ``"charge"``, ``"discharge"`` or
        ``"stopped"``. None: no device, no such sensor, not readable, or
        (``since``, wall clock) not read again since then — a reading from
        before SEM's send says nothing about it. ``huawei_solar`` reads the
        device again after each of its services, and every 15 min.

        Not the fleet-wide scan of ``_forcible_status_reading`` (#532): on
        two inverters the other device's sensor is not this one's."""
        if not self._inverter_device_id:
            return None
        try:
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er
            dev = dr.async_get(self._hass).async_get(self._inverter_device_id)
            ents = er.async_get(self._hass)
            idents = _huawei_identifiers(dev)
        except Exception:  # noqa: BLE001 — a read never costs a cycle
            return None
        for ident in idents:
            st = None
            for key in self.FORCIBLE_STATUS_KEYS:
                try:
                    entity_id = ents.async_get_entity_id(
                        "sensor", "huawei_solar",
                        f"{ident.split('/', 1)[0]}_{key}")
                    st = self._hass.states.get(entity_id) if entity_id else None
                except Exception:  # noqa: BLE001 — not readable: not this one
                    st = None
                if st is not None:
                    break
            if st is None:
                continue
            reading = _forcible_word(getattr(st, "state", None))
            if reading is None:
                return None
            if since is not None:
                at = _read_at(st)
                if at is None or at < since:
                    return None
            return reading
        return None

    def _sale_ended_outside(self, record: dict[str, Any]) -> bool:
        """(#1579, class 97) The sale's twin of the charge part's
        ``_ended_outside``. SEM counts a sale, and the battery says it runs
        none (stopped in the app, an inverter restart, its own discharge
        limit): SEM's record goes, and the sale goes out again — at once the
        first time, then after ``EndedWait``'s wait. True while that wait
        runs: nothing is sent this cycle."""
        now = time.monotonic()
        if (self._forcible_discharging
                and self._device_forcible(self._sale_sent_at)
                in ("stopped", "charge")):
            self._forcible_discharging = False
            self._last_force_discharge_w = 0.0
            record["sellers"].discard(id(self))
            if self._last_intent is BatteryIntent.FORCE_DISCHARGE:
                self._last_intent = None    # nothing of SEM's runs there
            secs = self._sale_ends.ended(now)
            _LOGGER.log(
                logging.WARNING if self._sale_ends.ends == 1 else logging.DEBUG,
                "Huawei battery %s shows no forcible discharge, though SEM "
                "sent one (stopped in the app, an inverter restart, or its "
                "own discharge limit) — SEM sends it again in %.0f s (#1579)",
                self._inverter_device_id, secs)
        if self._sale_ends.left_s(now) <= 0:
            return False
        self._last_error = ("the battery ended SEM's sale — SEM sends it "
                            f"again in {self._sale_ends.wait_s():.0f} s")
        return True

    #: (#1509) the lowest target the forcible ``*_soc`` services take
    SOC_SERVICE_MIN = 12

    def _within_device_max(self, watts: float, key: str) -> float:
        """(#1509) ``watts``, at most the battery's own maximum for ``key``.

        The forcible services refuse a power above the battery's maximum
        charge or discharge power ("Power cannot be more than … W").
        ``huawei_solar`` shows that maximum as the range of its number
        ``<inverter serial>_<key>``, so it is read there. Not found or not a
        number: ``watts`` as asked, and the device answers."""
        from ..units import finite_float
        watts = max(0.0, float(watts))
        try:
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er
            dev = dr.async_get(self._hass).async_get(self._inverter_device_id)
            ents = er.async_get(self._hass)
            idents = _huawei_identifiers(dev)
        except Exception:  # noqa: BLE001 — a lookup never costs the command
            return watts
        for ident in idents:
            try:
                entity_id = ents.async_get_entity_id(
                    "number", "huawei_solar",
                    f"{ident.split('/', 1)[0]}_{key}")
                state = self._hass.states.get(entity_id) if entity_id else None
                if state is None:
                    continue
                top = finite_float(state.attributes.get("max"))
            except Exception:  # noqa: BLE001 — not a number: not this one
                continue
            if top > 0:
                return min(watts, top)
        return watts

    async def _issue_stop(self) -> bool:
        """Raw stop (service or number-entity). True on success."""
        self._sent_stop = True       # (#1178) no shared limit write after it
        if self._inverter_device_id:
            try:
                await self._hass.services.async_call(
                    "huawei_solar", "stop_forcible_charge",
                    {"device_id": self._inverter_device_id}, blocking=True,
                )
                self._count_device_stop()   # the device sells for no pack now
                self._forget_charge()    # (#1509 review) nor charges
                _LOGGER.info("Huawei battery: stopped forcible discharge")
                return True
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning(
                    "Huawei battery: stop_forcible_charge failed: %s", e,
                )
                return False
        ok = await super()._zero_setpoint()   # the one #523 door (#1005)
        if self._setpoint_writer is not None:
            # (#1182) another battery writes the shared entity: no stop went
            # out yet. If the pipeline sends it after all, it marks it then.
            self._sent_stop = False
            self._stop_withheld = True
        return ok

    async def _stop_forced_charge(self) -> ChargeStatus:
        """The forced charge's stop, through the charge adapter. (#1178) It
        sends one only with a battery device (#1509: the one found here);
        then the shared discharge limit is not written right after it."""
        found = getattr(self._charge_adapter, "device_id", None)
        sends = callable(found) and bool(found())
        if sends:
            self._sent_stop = True
        status = await self._charge_adapter.stop_forced_charge()
        from .force_charge import ChargeCommandStatus
        if sends and getattr(status, "status", None) is ChargeCommandStatus.IDLE:
            # (#1509 review) the stop went to the device: it ends any sale
            # on it too (#1275), so the record counts it
            self._count_device_stop()
        return status

    def _forcible_status_reading(self) -> str:
        """Classify the ``huawei_solar`` "Forcible charge/discharge" status
        sensor (#532). Returns one of:

        * ``"active"``  — an op is running (charge or discharge).
        * ``"stopped"`` — a forcible sensor is readable and says stopped/idle.
        * ``"pending"`` — a forcible sensor exists but is still
          unknown/unavailable (just after the integration loads — don't act
          yet, the next cycle will have a real reading).
        * ``"absent"``  — no forcible sensor at all (e.g. a number-entity
          Huawei, or a non-storage inverter).

        Brand-agnostic on the entity id (installs name it
        ``sensor.batteries_forcible_charge`` / ``battery_<n>_forcible_*`` /
        …): scan the ``sensor`` domain for any ``forcible`` entity.
        """
        try:
            states = self._hass.states.async_all("sensor")
        except Exception:  # noqa: BLE001
            return "absent"
        found = False
        any_readable = False
        try:
            for st in states:
                eid = getattr(st, "entity_id", "") or ""
                if "forcible" not in eid:
                    continue
                found = True
                val = str(getattr(st, "state", "") or "").strip().lower()
                if val in ("", "unknown", "unavailable", "none"):
                    continue  # this one not ready — keep scanning
                any_readable = True
                if "stop" not in val and val != "idle":
                    return "active"
        except TypeError:
            # states wasn't iterable (MagicMock in a unit test) — can't tell.
            return "absent"
        if not found:
            return "absent"
        return "stopped" if any_readable else "pending"

    def _forcible_status_active(self) -> bool:
        """True iff a forcible op is actively running (#532)."""
        return self._forcible_status_reading() == "active"

    async def _maybe_clear_startup_orphan(self) -> bool:
        """Cancel a forcible op (charge OR discharge) left running by a prior
        SEM instance (#532, #589 Part C).

        One-shot, consumed only once ``huawei_solar`` is loaded so the status
        sensor is readable (the same startup race the adapter self-heal guards
        against). Issues exactly ONE ``stop_forcible_charge`` if an op is
        active that THIS adapter didn't start. Returns True when it issued the
        stop so the caller defers other Modbus writes this cycle (back-to-back
        writes after a stop block the LUNA2000).

        Conservative: if the status sensor is unreadable or absent, we do
        NOTHING (fail-safe). Only issues a stop command — never a new
        charge/discharge. Does NOT touch generic/Sessy setpoint boot-clear.
        # TODO(#589 3b): extend to generic adapter setpoint-based orphan-clear."""
        if self._startup_orphan_checked:
            return False
        from . import _integration_loaded
        if not _integration_loaded(self._hass, "huawei_solar"):
            # Integration still coming up — re-check next cycle, don't burn
            # the one-shot on an unreadable sensor.
            return False
        status = self._forcible_status_reading()
        if status == "pending":
            # Sensor exists but hasn't polled a real value yet — wait one more
            # cycle so we don't miss an in-flight op to sensor lag.
            return False
        if self._forcible_discharging or self._forcible_charging:
            # We started this op in the current lifetime — the normal path
            # owns it; nothing orphaned.
            self._startup_orphan_checked = True
            return False
        if self._inverter_device_id:
            record = self._device_sale_record()
            if record.get("charge") is not None or record["sellers"]:
                # (#1579 review) another pack on this device sent the op in
                # this lifetime: it is SEM's, not an orphan. Before, the
                # second pack's first cycle after a restart stopped the
                # first pack's fresh charge or sale.
                self._startup_orphan_checked = True
                return False
        if status != "active":
            self._startup_orphan_checked = True
            return False
        # H2 (review): in a multi-battery fleet sharing ONE inverter, a sibling
        # adapter may have already issued the stop for this device THIS cycle.
        # Firing a second back-to-back stop_forcible_charge blocks the LUNA2000
        # (the very failure the fix guards against) — defer to the sibling.
        dev = self._inverter_device_id
        if dev and self._orphan_guard.get(dev):
            self._startup_orphan_checked = True
            return False
        _LOGGER.warning(
            "Huawei battery: a forcible charge/discharge is active that SEM "
            "did not start (restart/reload mid-op?) — issuing stop so the "
            "inverter doesn't drain the battery to the floor unsupervised "
            "(#532)",
        )
        ok = await self._issue_stop()
        if not ok:
            # H1 (review): the stop didn't land (flaky Modbus). Do NOT consume
            # the one-shot — re-detect and retry next cycle — but still defer
            # other writes this cycle (no back-to-back Modbus after a stop).
            self._stop_retries = 2
            return True
        if dev:
            self._orphan_guard[dev] = True
        self._startup_orphan_checked = True
        self._forcible_discharging = False
        self._last_force_discharge_w = 0.0
        # Belt-and-braces re-issue on the next couple of cycles (flaky Modbus).
        self._stop_retries = 2
        return True

    # ─── Commands ──────────────────────────────────────────────

    async def command_normal(self) -> None:
        """Restore discharge to max — undoes any LIMIT_DISCHARGE in effect.
        If exiting a forcible discharge, issue ONLY the stop this cycle (the
        discharge-limit write is deferred to the next cycle — back-to-back
        Modbus writes after stop_forcible_charge block the LUNA2000)."""
        if await self._maybe_clear_startup_orphan():
            self._last_intent = BatteryIntent.NORMAL
            return
        # #589 3b (review HIGH): command_normal is the teardown / return-to-
        # normal primitive, but a forcible CHARGE is stopped via the charge
        # adapter — NOT _stop_forcible (which only cancels a forcible DISCHARGE).
        # Without this, a reload mid-force-charge left the LUNA2000 charging
        # until the next boot's orphan-clear (~45s). Guarded on _forcible_charging
        # so it's a no-op in the common NORMAL cycle; defer other writes this
        # cycle (back-to-back Modbus writes after a stop block the LUNA2000).
        # Honest-retry: on failure leave the flag + intent so the next cycle
        # re-issues instead of falsely reporting NORMAL.
        if self._charge_ended_by_sibling_stop():    # (#1579)
            self._last_intent = BatteryIntent.NORMAL
            return
        if self._forcible_charging:
            try:
                await self._stop_forced_charge()
            except Exception as e:  # noqa: BLE001
                self._last_error = f"stop_forced_charge failed: {e}"
                return
            self._forcible_charging = False
            self._last_intent = BatteryIntent.NORMAL
            return
        if await self._stop_forcible():
            self._last_intent = BatteryIntent.NORMAL
            return
        # Self-healing stop retries (flaky Modbus can drop a single stop).
        if self._stop_retries > 0:
            self._stop_retries -= 1
            if self._sibling_sells():
                # (#1275) the device sells for a sibling: a stop would end it
                self._stop_retries = 0
                self._last_intent = BatteryIntent.NORMAL
                return
            await self._issue_stop()
            self._last_intent = BatteryIntent.NORMAL
            return
        await self._apply_discharge_limit(self._max_discharge_w)
        self._clear_no_limit_error()                    # (#1066)
        self._last_intent = BatteryIntent.NORMAL

    async def command_limit_discharge(self, watts: float) -> None:
        """Apply the 1:1 home-consumption protection limit.
        Honours 100 W hysteresis to avoid log spam."""
        # Cancel any orphan forcible op left by a prior instance first (#532).
        if await self._maybe_clear_startup_orphan():
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        # Forced discharge is mutually exclusive with limiting it (#523).
        # If forcing, stop cleanly this cycle and apply the limit next cycle.
        if await self._stop_forcible():
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        if self._discharge_limit_unwritable():          # (#1066)
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        # Clamp to [0, max]
        watts = max(0.0, min(watts, self._max_discharge_w))
        # Hysteresis (matches battery_protection.py:106-109)
        if self._limit_already_sent(watts):
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        await self._apply_discharge_limit(watts)
        self._last_intent = BatteryIntent.LIMIT_DISCHARGE

    async def command_force_charge(
        self, target_soc: float, charge_power_w: float, duration_min: int,
    ) -> None:
        """Delegate to HuaweiChargeAdapter.start_forced_charge."""
        # Cancel an orphan forcible op from a prior instance first (#532) —
        # never start a charge on top of an in-flight discharge.
        if await self._maybe_clear_startup_orphan():
            self._last_intent = BatteryIntent.FORCE_CHARGE
            return
        # Can't force-charge and force-discharge at once (#523). If a forcible
        # discharge is active, STOP it this cycle and start the charge next
        # cycle — never discharge-stop + charge-start back-to-back.
        if await self._stop_forcible():
            self._last_intent = BatteryIntent.FORCE_CHARGE
            return
        if self._sibling_sells() and self._device_forcible() == "discharge":
            # (#1579 review, class 161: a sale wins) another pack's sale runs
            # on this device. A charge would replace it, and that pack would
            # send its sale again: two packs taking turns on one device.
            self._forget_charge()
            if self._last_intent is BatteryIntent.FORCE_CHARGE:
                self._last_intent = None
            self._last_error = ("start_forced_charge waits: another battery "
                                "on this device sells now")
            return
        from .force_charge import ChargeCommand, ChargeCommandStatus
        # (#1509) the service refuses more than the battery's own maximum
        cmd = ChargeCommand(
            target_soc=target_soc,
            max_power_w=self._within_device_max(
                charge_power_w, "storage_maximum_charging_power"),
            duration_minutes=duration_min,
        )
        epoch = self._device_epoch()
        if epoch != self._charge_epoch:
            self._forget_charge()          # (#1509 review) a stop went out since
        status = await self._charge_adapter.start_forced_charge(cmd)
        ended = getattr(self._charge_adapter, "ended_outside", False) is True
        self._charge_adapter.ended_outside = False
        if status.status is ChargeCommandStatus.FAILED:
            self._last_error = f"start_forced_charge failed: {status.message}"
            # _last_intent intentionally NOT updated — retry next cycle (#589)
            if ended:
                # (#1579) …but the battery runs no charge of SEM's now: the
                # charge SEM sent before is not in force, so it is not shown
                self._forcible_charging = False
                if self._last_intent is BatteryIntent.FORCE_CHARGE:
                    self._last_intent = None
        else:
            self._forcible_charging = True  # guard orphan-clear from stopping us
            self._charge_epoch = epoch
            self._last_error = None
            self._last_intent = BatteryIntent.FORCE_CHARGE

    async def command_stop_force_charge(self) -> None:
        # STOP any forced op — also clears an arbitrage discharge (#523),
        # so the scheduler's idle/target-reached verdict can't leave the
        # battery silently selling to grid. Forcible discharge and forced
        # charge share the same huawei stop service, so one clean stop covers
        # both; only fall through to the charge adapter when not forcing.
        if await self._maybe_clear_startup_orphan():
            self._forcible_charging = False
            self._last_error = None
            self._last_intent = BatteryIntent.STOP_FORCE_CHARGE
            return
        if await self._stop_forcible():
            self._forcible_charging = False
            self._last_error = None
            self._last_intent = BatteryIntent.STOP_FORCE_CHARGE
            return
        # (#757) Everything above is a real edge — an orphan cleared, a
        # forcible discharge cancelled. Below is the steady state, and
        # the steady state is where the storm lived: hours of "stop" for
        # a battery that stopped at the first one. Ask the shared
        # predicate, then honour its contract — record the intent ONLY on
        # a stop that landed, so a dropped Modbus write is retried next
        # cycle instead of being remembered as a success.
        if self._force_charge_already_stopped():
            return
        if self._charge_ended_by_sibling_stop(counted=False):    # (#1579)
            self._last_error = None
            self._last_intent = BatteryIntent.STOP_FORCE_CHARGE
            return
        if not self._forcible_charging and self._sibling_sells():
            # (#1509) no charge of this pack runs, and the device's one stop
            # would end another pack's sale (#1275): nothing to send
            self._last_error = None
            self._last_intent = BatteryIntent.STOP_FORCE_CHARGE
            return
        from .force_charge import ChargeCommandStatus
        status = await self._stop_forced_charge()
        if getattr(status, "status", None) is ChargeCommandStatus.FAILED:
            self._last_error = (
                f"stop_forced_charge failed: {getattr(status, 'message', '')}"
            )
            return
        self._forcible_charging = False
        self._last_error = None
        self._last_intent = BatteryIntent.STOP_FORCE_CHARGE

    # ─── Helpers ───────────────────────────────────────────────

    async def _apply_discharge_limit(self, watts: float, *,
                                     force: bool = False) -> None:
        if self._limit_not_mine(watts, force):          # (#1178)
            return
        if not self._discharge_control_entity:
            log_on_change(   # (#762) a standing config gap is one line, not 806/day
                _LOGGER, "no_discharge_entity", logging.DEBUG,
                "HuaweiBatteryAdapter: no battery_discharge_control_entity "
                "configured — skipping limit %.0f W", watts,
            )
            self._last_discharge_limit_w = watts
            return
        if self._percent_limit_unwritable():            # (#1158, #1427)
            return
        # Idempotency (#538): skip the Modbus write when the control entity
        # is already at this value. ``command_normal`` re-issues max every
        # cycle, and a redundant write on the single serial Modbus
        # connection is not free — it collides with the huawei_solar read
        # coordinators (transaction-ID mismatches + read timeouts observed
        # on PROD). Compare to the LIVE entity state so an external change
        # is still re-asserted; if the state is unknown/unavailable, write.
        # Self-heal window: if the inverter silently reverts the register,
        # the HA entity reflects the stale commanded value until huawei_solar
        # next polls it (~30-60s / 1-2 SEM cycles); the next cycle sees the
        # divergence and re-asserts. Bounded, and acceptable vs the per-cycle
        # Modbus flooding this guard removes.
        # (#900) The compare-to-live-state skip now lives in
        # ``async_write_power_setpoint`` itself, for every adapter.
        ok, wrote = await async_write_power_setpoint_verbose(
            self._hass,
            self._discharge_control_entity,
            watts,
            context="Huawei battery discharge limit",
            force=force,
        )
        if ok:
            self._last_discharge_limit_w = watts
            if wrote:
                # (#915) judged on the next cycle: did the register keep it?
                # Only a write that went OUT — not the #538 same-value skip.
                self._note_pending_write(self._discharge_control_entity, watts)
            _LOGGER.debug(
                "Huawei battery: discharge limit %.0f W → %s",
                watts, self._discharge_control_entity,
            )

    def _autodetect_battery_device(self) -> str | None:
        """Find the huawei_solar BATTERY device id that the
        ``forcible_*_soc`` services target — the combined
        ``connected_energy_storage`` device (preferred), else a per-battery
        device. Lets forcible charge/discharge work with zero manual config."""
        try:
            from homeassistant.helpers import device_registry as dr
            reg = dr.async_get(self._hass)
        except Exception:  # noqa: BLE001 — detection must never break setup
            return None
        try:
            fallback = None
            for dev in _huawei_solar_devices(self._hass, reg):
                for value in _huawei_identifiers(dev):
                    v = value.lower()
                    if "connected_energy_storage" in v:
                        _LOGGER.info(
                            "Huawei battery device auto-detected: %s (%s)",
                            dev.id, value,
                        )
                        return cast("str | None", dev.id)
                    if "/battery" in v:
                        fallback = fallback or dev.id
            if fallback:
                _LOGGER.info("Huawei battery device auto-detected: %s", fallback)
            return fallback
        except Exception as err:  # noqa: BLE001
            # (#1026, class 48) This handler used to cover the registry read
            # too, so a host lookup that stopped answering would have read as
            # "this install has no Huawei battery" — and forcible charge and
            # discharge would have gone quiet with nothing in the log.
            _LOGGER.warning(
                "Huawei: cannot find the battery device: %s", err)
            return None
