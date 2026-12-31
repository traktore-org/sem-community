"""GenericBatteryAdapter — brand-agnostic fallback.

Works with any inverter that exposes:
- A number entity for the battery discharge limit
- (optionally) A switch entity to force charge + a number entity
  for the SOC target

If forced-charge entities aren't configured, the adapter still
serves NORMAL / LIMIT_DISCHARGE (the reactive protection only).
"""
from __future__ import annotations

import logging
from typing import Optional, Any, TYPE_CHECKING, cast

from ..charger_types import BatteryIntent, ExportIntent
from ..power_control import (
    async_write_power_setpoint_verbose,
    prepare_power_setpoint,
)
from .base import BatteryControlAdapter
from .charge_select import select_setup
from .hold_select import (
    SETTLING,
    SelectHold,
    hold_option_text,
    hold_setup,
    refused_hold_option,
)
from ...utils.answered_call import async_call_answered
from ...utils.select_option import listed_option

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from .force_charge import ChargeStatus, GenericChargeAdapter

_LOGGER = logging.getLogger(__name__)


class _StrategyOption:
    """(#1039) A configured power-strategy value, read as the option the
    strategy select LISTS. Every compare against the select's state and
    every write uses it — a value typed as the label a person sees (``API``
    for ``api``) would otherwise never be read as landed, and the user's own
    mode would be captured as the "prior" to restore."""

    def __set_name__(self, owner: Any, name: str) -> None:
        self._raw = f"{name}_raw"

    def __get__(self, obj: GenericBatteryAdapter | None, objtype: type[GenericBatteryAdapter] | None = None) -> Any:
        if obj is None:
            return self
        return listed_option(getattr(obj, "_hass", None),
                             getattr(obj, "_strategy_entity", ""),
                             getattr(obj, self._raw, None))

    def __set__(self, obj: GenericBatteryAdapter, value: Any) -> None:
        setattr(obj, self._raw, value)


def _charge_message(what: str, status: ChargeStatus) -> str:
    """(#1377) The charge path's last answer, for the diagnostics."""
    try:
        return f"{what}: {status.status.value} — {status.message}"
    except AttributeError:
        return f"{what}: {status!r}"


class GenericBatteryAdapter(BatteryControlAdapter):
    _strategy_active = _StrategyOption()
    _strategy_idle = _StrategyOption()
    _strategy_self_consume = _StrategyOption()
    _strategy_off = _StrategyOption()

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        super().__init__(hass, config)
        self._discharge_control_entity = config.get(
            "battery_discharge_control_entity", "",
        )
        self._max_discharge_w = float(
            config.get("battery_max_discharge_power", 5000),
        )
        self._force_charge_switch = config.get(
            "battery_force_charge_switch", "",
        )
        self._target_soc_entity = config.get("battery_target_soc_entity", "")
        # AC-coupled batteries (Sessy, …) gate the power setpoint behind a
        # "power strategy" mode select — the setpoint is IGNORED unless the
        # strategy is the active/API value (in eco/NOM the battery just self-
        # consumes). SEM switches it to the active value before forcing a
        # discharge and back to the idle/self-consumption value when done.
        self._strategy_entity = config.get("battery_strategy_control_entity", "")
        self._strategy_active = config.get("battery_strategy_active_value", "api")
        self._strategy_idle = config.get("battery_strategy_idle_value", "eco")
        # #523 (Rien, beta.42): map each per-battery MODE to the right Sessy
        # power strategy. ``eco`` is NOT self-consumption — ``nom`` (zero-on-
        # meter) is — so Auto / Self-consumption must set ``nom``, and ``Off``
        # must idle the battery, not leave it in ``eco``. Force charge/discharge
        # keep using ``_strategy_active`` (api). All configurable for other
        # AC-coupled brands.
        self._strategy_self_consume = config.get(
            "battery_strategy_self_consume_value", "nom")
        self._strategy_off = config.get("battery_strategy_off_value", "idle")
        #: the strategy the select was last SEEN at (#978) — never what SEM
        #: last sent. A flip is cached only once the entity reads it.
        self._last_strategy: str | None
        self._last_strategy = None
        #: value → monotonic of the last SEND the select has not been seen to
        #: take. Per value, so an interleaved NORMAL (the select already reads
        #: ``nom``) cannot erase the evidence that ``api`` never landed — the
        #: reviewer's repro: a flap every cycle re-sent ``api`` forever and
        #: counted nothing (#978 challenge record).
        self._strategy_sent: dict[str, Any]
        self._strategy_sent = {}
        #: (value, seen) of the last miss said aloud — say each once
        self._strategy_miss_said: tuple[str, str] | None
        self._strategy_miss_said = None
        #: a miss / a landing not yet turned into a #915 verdict
        self._strategy_verdict: bool | None
        self._strategy_verdict = None
        #: (wanted, seen) of the miss in ``_strategy_verdict`` — (#1124) the
        #: limit's own verdict can re-point the ledger before it is reported
        self._strategy_miss = ("", "")
        self._setpoint_withheld_said = False
        # #523: AC-coupled batteries (Sessy, …) expose ONE bidirectional power
        # setpoint — the same ``battery_force_discharge_control_entity`` that
        # SEM writes a positive value to for discharge takes a NEGATIVE value
        # to charge. There is no separate force-charge switch, so the
        # switch-based GenericChargeAdapter can't drive them. When this flag is
        # set, force-charge writes ``-power`` to that same setpoint (gated by
        # strategy → active), mirroring force-discharge's ``+power``.
        # (#869) a direction select is two directions by construction.
        self._setpoint_bidirectional = bool(
            config.get("battery_setpoint_bidirectional", False)
            or (str(config.get("battery_setpoint_model") or "") == "direction_select"
                and config.get("battery_power_direction_entity")),
        )
        # #523: the user's own strategy before SEM took control (e.g. a Sessy
        # running ``nom``/``roi`` for self-consumption). Captured when SEM
        # switches to the active value and restored when SEM releases — so we
        # don't clobber their normal mode with the ``eco`` fallback.
        self._restore_strategy: "Optional[str]" = None
        # True once SEM has switched the strategy to the active/API value this
        # episode. Distinguishes "SEM took control → must hand it back" from
        # "SEM never touched it → leave the user's mode alone" (#523).
        self._took_control: bool = False
        # Lazy import for delegate
        try:
            from .force_charge import GenericChargeAdapter
            self._charge_adapter: GenericChargeAdapter | None
            self._charge_adapter = GenericChargeAdapter(hass, config)
        except Exception:  # noqa: BLE001
            self._charge_adapter = None
        # (#1362) a battery held through a select (no discharge-limit number)
        self._hold = SelectHold(hass, config)
        # (#1362) the hold reads and leaves the charge source through the
        # charge's own memory of SEM's put-backs
        self._hold.source_view = self._charge_adapter
        # #531: adopt a stranded API strategy left by a prior instance.
        self._detect_stranded_strategy()

    def _detect_stranded_strategy(self) -> None:
        """Detect a strategy left in the active/API value across a reload.

        If SEM is reloaded mid-discharge/arbitrage episode, a fresh adapter
        starts ``_took_control=False`` and would never hand the strategy
        back — stranding an AC-coupled battery in API (setpoint-controlled)
        instead of self-consumption. If the strategy entity is already at the
        active value at construction, the previous instance left it there:
        adopt control so the next NORMAL/STOP restores cleanly. The user's
        true prior mode is unrecoverable across the reload, so release falls
        to the idle default (the documented unreadable-prior fallback).
        """
        if not self._strategy_entity:
            return
        try:
            st = self._hass.states.get(self._strategy_entity)
        except Exception:  # noqa: BLE001
            return
        cur = getattr(st, "state", None)
        if isinstance(cur, str) and cur == self._strategy_active:
            self._took_control = True
            self._last_strategy = cur
            _LOGGER.info(
                "Generic battery: adopting stranded '%s' strategy on %s "
                "(reload mid-episode) — will restore idle on release",
                cur, self._strategy_entity,
            )

    #: (#978) a flip that did not land is re-sent no faster than this
    STRATEGY_RETRY_S: float = 60.0

    def _read_strategy(self) -> "Optional[str]":
        """What the strategy select READS now — ``None`` when it cannot be
        read (no state, unknown/unavailable, not a string). Three states
        (#925): "unreadable" is not "did not land"."""
        if not self._strategy_entity:
            return None
        try:
            st = self._hass.states.get(self._strategy_entity)
        except Exception:  # noqa: BLE001
            return None
        cur = getattr(st, "state", None)
        if not isinstance(cur, str) or cur in ("", "unknown", "unavailable"):
            return None
        return cur

    def _strategy_state_text(self) -> str:
        """The raw state for a message — ``missing`` when there is none."""
        try:
            st = self._hass.states.get(self._strategy_entity)
        except Exception:  # noqa: BLE001
            st = None
        cur = getattr(st, "state", None) if st is not None else None
        return str(cur) if isinstance(cur, str) and cur else "missing"

    def _strategy_landed(self, value: str) -> None:
        """The select reads ``value``. Everything cleared here is keyed on
        THIS value: a NORMAL finding ``nom`` already there says nothing
        about the ``api`` the select never took (challenge record)."""
        sent = self._strategy_sent.pop(value, None) is not None
        if self._strategy_miss_said and self._strategy_miss_said[0] == value:
            self._strategy_miss_said = None
        if value == self._strategy_active:
            self._setpoint_withheld_said = False
        if sent or self._last_strategy != value:
            _LOGGER.info(
                "Generic battery: power strategy → %s (%s)%s",
                value, self._strategy_entity, "" if sent else " — read, not sent",
            )
        self._last_strategy = value
        # (#915) the same read-back ledger the setpoint uses: the landing of
        # the value that MISSED clears the strikes it earned and files a
        # True verdict.
        if (self.last_unverified_entity == self._strategy_entity
                and self.last_unverified_wanted == value):
            self.write_not_taken_strikes = 0
            self.last_unverified_entity = ""
            self.last_verified_entity = self._strategy_entity
            self._strategy_verdict = True
        elif sent and self._strategy_verdict is None:
            # (#1124, class 84) A flip SEM SENT that the select now reads is
            # proof too. Before, only a landing after a miss in this same
            # lifetime proved the select, so its Repair from before a
            # restart never cleared. The strikes stay: they may be the
            # limit entity's.
            self._strategy_verdict = True

    def _strategy_missed(self, value: str, age_s: float) -> None:
        seen = self._strategy_state_text()
        self.write_not_taken_strikes += 1
        self.last_unverified_entity = self._strategy_entity
        self.last_unverified_wanted = value
        self.last_unverified_seen = seen
        self._last_error: str | None
        self._last_error = (
            f"power strategy not taken by {self._strategy_entity}: "
            f"wanted {value}, reads {seen}")
        self._strategy_verdict = False
        self._strategy_miss = (value, seen)
        if self._strategy_miss_said != (value, seen):
            self._strategy_miss_said = (value, seen)
            _LOGGER.warning(
                "Generic battery: asked %s for power strategy '%s' %.0f s ago "
                "and it still reads %s — the flip did not land. SEM is NOT "
                "caching it and re-sends every %.0f s; the setpoint stays "
                "withheld until the select reads '%s'. If HA logs 'Referenced "
                "entities … missing or not currently available' for it, the "
                "id SEM targets is not the live select — check "
                "battery_strategy_control_entity (#978).",
                self._strategy_entity, value, age_s, seen,
                self.STRATEGY_RETRY_S, value,
            )

    async def _set_strategy(self, value: str) -> None:
        """Switch the battery's power-strategy mode — and believe the ENTITY,
        not the service call (#978).

        ``select_option`` on a target HA cannot resolve is a WARNING in HA's
        log and a normal return here; the first cut cached the value on that
        return and the de-dup then blocked every retry for the life of the
        process, so one dropped flip withdrew battery-to-grid for good
        (@RienduPre's Sessy, still on ``nom``). Now: nothing is sent when the
        select already reads ``value``; a flip is cached only once the
        select reads it; one that has not landed after ``STRATEGY_RETRY_S``
        is a MISS on the #915 read-back ledger (a Repair after three) and
        is re-sent. No-op without a strategy entity."""
        if not self._strategy_entity:
            return
        value = listed_option(self._hass, self._strategy_entity, value)
        import time as _time
        if self._read_strategy() == value:
            self._strategy_landed(value)
            return
        if not self._select_takes(self._strategy_entity, value):   # (#1544)
            self._strategy_sent.pop(value, None)
            return
        now = _time.monotonic()
        sent_at = self._strategy_sent.get(value)
        if sent_at is not None:
            age = now - sent_at
            if age < self.STRATEGY_RETRY_S:
                return          # sent recently — the select may be catching up
            self._strategy_missed(value, age)
        # Domain-aware: real batteries expose a ``select.*`` strategy; a user
        # may also point it at an ``input_select.*`` helper. Both have
        # ``select_option``.
        domain = self._strategy_entity.split(".", 1)[0]
        if domain not in ("select", "input_select"):
            domain = "select"
        try:
            await self._hass.services.async_call(
                domain, "select_option",
                {"entity_id": self._strategy_entity, "option": value},
                blocking=True,
            )
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("Generic battery: failed to set strategy: %s", e)
            self._strategy_sent[value] = now
            return
        self._strategy_sent[value] = now
        if self._read_strategy() == value:
            self._strategy_landed(value)
        else:
            _LOGGER.debug(
                "Generic battery: power strategy '%s' sent to %s, not "
                "reflected yet (reads %s)",
                value, self._strategy_entity, self._strategy_state_text(),
            )

    def _strategy_is_active(self) -> bool:
        """True when the setpoint will be honoured: no strategy select to
        gate it, or the select reads the active value."""
        if not self._strategy_entity:
            return True
        return cast(bool, self._read_strategy() == self._strategy_active)

    def _setpoint_is_inert(self) -> bool:
        """(#1005) The strategy select READS a mode that ignores the setpoint.

        #978's rule — the setpoint is refused unless the strategy is active,
        and a refused setpoint spends a strike against the DEVICE for a fault
        that is not the device's — was applied to the two force paths only.
        The mutual-exclusion zero in NORMAL / OFF / LIMIT_DISCHARGE / the two
        stops kept writing, so an AC-coupled battery sitting in ``nom``
        collected a refusal per cycle: @RienduPre's 2× Sessy, 165 each in
        28 h, three of which are enough to withdraw battery-to-grid (#840).

        NOT the same test as ``_strategy_is_active``. That one asks "will a
        write land?" and answers no when the select is unreadable. This one
        asks "is the register already controlling nothing?", and an unreadable
        select cannot say so (#925). Unread → write the zero: it can only
        ever stop the battery, never start it.

        "Not the active value" is NOT the same answer either, and the first
        cut said that (found in review). ``battery_strategy_active_value`` is
        a user-editable option and the roster rewrites the whole vocabulary
        per brand, so a select reading a mode SEM cannot place — a Sessy in
        ``roi``, or an install whose active value is misconfigured while the
        battery really is in its API mode exporting 1700 W — would have been
        read as proof the register was dead, and SEM would have reported
        NORMAL while the battery kept selling. Only the modes SEM sets itself
        to hand the battery back count as inert. Everything else gets the
        zero, for the same reason an unreadable select does.
        """
        if not self._strategy_entity:
            return False
        cur = self._read_strategy()
        return cur is not None and cur in self._inert_strategy_values()

    def _inert_strategy_values(self) -> set[str]:
        """The modes SEM KNOWS ignore the power setpoint: the self-consumption,
        idle and off values it sets itself on release. Never the active value,
        however the user has configured these."""
        return {
            v for v in (self._strategy_self_consume, self._strategy_idle,
                        self._strategy_off)
            if isinstance(v, str) and v and v != self._strategy_active
        }

    def _withhold_setpoint(self, what: str) -> None:
        """(#978) The setpoint is IGNORED unless the strategy is active, and
        a refused setpoint would spend a strike against the DEVICE for a
        fault that is the strategy's. Say so once, write nothing."""
        seen = self._strategy_state_text()
        self._last_error = (
            f"power strategy {self._strategy_entity} reads {seen}, not "
            f"'{self._strategy_active}' — {what} setpoint withheld")
        if not self._setpoint_withheld_said:
            self._setpoint_withheld_said = True
            _LOGGER.info(
                "Battery: %s reads %s, not '%s' — the %s setpoint would be "
                "refused, so SEM is not writing it (and not counting it "
                "against the device) until the strategy lands (#978)",
                self._strategy_entity, seen, self._strategy_active, what,
            )

    def verify_pending_write(self) -> bool | None:
        """(#915) The setpoint's verdict — and, when nothing is pending
        there, the strategy select's (#978): a miss and a landing each speak
        once through the same channel, so the same Repair covers both."""
        v = super().verify_pending_write()
        if v is None and self._strategy_verdict is not None:
            v, self._strategy_verdict = self._strategy_verdict, None
            # (#1124) The held verdict speaks for the SELECT. A limit write
            # judged since has pointed the ledger at its own entity, and a
            # kept write clears only the entity it names.
            if v is True:
                self.last_verified_entity = self._strategy_entity
            else:
                self.last_unverified_entity = self._strategy_entity
                (self.last_unverified_wanted,
                 self.last_unverified_seen) = self._strategy_miss
        return v

    async def _enter_active_strategy(self) -> bool:
        """Capture the user's current strategy (once), mark that SEM has taken
        control, then switch to the active (API) value so the setpoint takes
        effect."""
        if self._strategy_entity and not self._took_control:
            st = self._hass.states.get(self._strategy_entity)
            cur = getattr(st, "state", None)
            # Only remember a real, restorable option — never the active value
            # itself, and not a MagicMock/unknown/unavailable.
            if (isinstance(cur, str)
                    and cur not in (self._strategy_active, "unknown",
                                    "unavailable", "")):
                self._restore_strategy = cur
            self._took_control = True
        await self._set_strategy(self._strategy_active)
        return self._strategy_is_active()

    async def _release_strategy(self) -> None:
        """Hand strategy control back. Only restore a strategy SEM actually
        CHANGED (captured the user's prior value when it switched to the
        active/API value). If SEM never took control, leave the user's
        strategy alone — forcing the configured idle default (e.g. ``eco``)
        would clobber their self-consumption mode (e.g. Sessy ``nom`` =
        zero-on-meter), which stops the battery charging from solar surplus
        (#523: battery sat idle at 20 % SOC while 1 kW of surplus exported).

        When SEM DID take control, hand it back to the captured prior mode —
        or the configured idle fallback if the prior was unreadable (never
        leave the battery stranded in API)."""
        if not self._took_control:
            return
        await self._set_strategy(self._restore_strategy or self._strategy_idle)
        self._restore_strategy = None
        self._took_control = False

    def forced_sign_cut(self, intent: BatteryIntent) -> str:
        """(#1571) A charge on a bidirectional setpoint writes minus watts
        (through the sign setting) to the sale power entity: its range must
        take that sign too. A sale asks the base."""
        if intent is BatteryIntent.FORCE_CHARGE:
            if not (self._setpoint_bidirectional and self._force_discharge_entity):
                return ""
            return self._setpoint_sign_cut(-1.0)
        return super().forced_sign_cut(intent)

    async def command_force_discharge(
        self, power_w: float, floor_soc: float,
    ) -> None:
        # Switch to the active (API) strategy BEFORE writing the setpoint —
        # an AC-coupled battery ignores the setpoint in eco/self-consumption.
        # (#978) And write NOTHING until the select reads it: a setpoint
        # into a battery still on ``nom`` is refused by the firmware and
        # would spend the device's strikes for the strategy's fault.
        if not await self._enter_active_strategy():
            self._withhold_setpoint("discharge")
            return
        await super().command_force_discharge(power_w, floor_soc)

    @property
    def max_charge_power_w(self) -> float:
        return float(self._config.get("battery_max_charge_power", 5000))

    @property
    def max_discharge_power_w(self) -> float:
        return cast(float, self._max_discharge_w)

    @property
    def charge_refused(self) -> bool:
        """(#1346) The inverter did not take the charge command lately: the
        plan leaves this pack's charge out and says why."""
        if self._hold_wired() and self._hold.refused:    # (#1362) no mode, no charge
            return True
        return bool(getattr(self._charge_adapter, "charge_refused", False))

    @property
    def charge_target_unset(self) -> bool:
        """(#1413) SEM gave up a charge lately because it could not set the
        charge target: the plan leaves this pack's charge out and says why."""
        return getattr(self._charge_adapter, "charge_target_unset", False) is True

    @property
    def supports_forced_charge(self) -> bool:
        # A bidirectional setpoint can charge via a negative value on the
        # same entity — no charge switch needed (#523, Sessy). (#1571) Not
        # when the entity's range does not take the charge's sign: the
        # charge goes through this setpoint and would go out as 0 W.
        if self._setpoint_bidirectional and self._force_discharge_entity:
            return not self.forced_sign_cut(BatteryIntent.FORCE_CHARGE)
        # (#1346) a grid charge set by a select: no target entity needed,
        # SEM ends it itself (the plan's target or block end)
        if select_setup(self._config):
            return True
        return bool(self._force_charge_switch and self._target_soc_entity)

    # ── (#955) export control is a writable number, when there is one ────
    async def command_limit_export(self, watts: float) -> None:
        ent = str(self._config.get("export_limit_entity", "") or "")
        if not ent:
            raise NotImplementedError("no export limit entity configured")
        if not ent.startswith("number."):
            raise NotImplementedError(
                f"{ent} is read-only — an export limit SEM can see but not set")
        if getattr(self, "_export_prior", None) is None:
            st = self._hass.states.get(ent)
            try:
                self._export_prior: float | None
                self._export_prior = float(getattr(st, "state", None))  # type: ignore[arg-type]  # a None raises and is caught below
            except (TypeError, ValueError):
                raise NotImplementedError(
                    f"{ent} is unreadable — nothing to restore to") from None
        w = max(0.0, float(watts))
        # (#1496) The cut is SEM's from the moment it is sent: a write that
        # timed out or was refused may still land, so its put-back must go
        # out when the price comes back. It waits for the answer, so a "no"
        # reaches the guard and the cut does not read as held.
        self._last_export_intent = ExportIntent.LIMIT
        await self._export_cut_leaves()
        await async_call_answered(
            self._hass, "number", "set_value", {"entity_id": ent, "value": w})
        self._last_export_limit_w = w

    def export_control_wired(self) -> bool:
        """(#1183) Only a writable number can cut export here."""
        ent = str(self._config.get("export_limit_entity", "") or "")
        return ent.startswith("number.")

    def export_release_recipe(self) -> dict[str, Any] | None:
        ent = str(self._config.get("export_limit_entity", "") or "")
        prior = getattr(self, "_export_prior", None)
        if not ent or prior is None:
            return None
        return {"domain": "number", "service": "set_value",
                "data": {"entity_id": ent, "value": float(prior)}}

    def adopt_export_prior(self, recipe: dict[str, Any]) -> None:
        try:
            self._export_prior = float((recipe or {}).get("data", {}).get("value"))
        except (TypeError, ValueError):
            self._export_prior = None
        self._last_export_limit_w = 0.0
        self._last_export_intent = ExportIntent.LIMIT

    async def command_release_export(self) -> None:
        ent = str(self._config.get("export_limit_entity", "") or "")
        prior = getattr(self, "_export_prior", None)
        if ent and prior is not None:
            # (#1495) wait for the answer: a "no" raises here, before the
            # old value is dropped, so the guard sends it again
            await async_call_answered(
                self._hass, "number", "set_value",
                {"entity_id": ent, "value": float(prior)})
        self._export_prior = None
        self._last_export_limit_w = None
        self._last_export_intent = ExportIntent.RELEASE

    def export_dry_run(self, intent: Any, watts: float) -> dict[str, Any]:
        """(#955) The number write that WOULD happen — see the base class."""
        ent = str(self._config.get("export_limit_entity", "") or "")
        if not ent:
            return {"service": None, "data": None, "why": "no export limit entity configured"}
        if not ent.startswith("number."):
            return {"service": None, "data": None,
                    "why": f"{ent} is read-only — an export limit SEM can see but not set"}
        prior = getattr(self, "_export_prior", None)
        if prior is None:
            try:
                prior = float(getattr(self._hass.states.get(ent), "state", None))  # type: ignore[arg-type]  # a None raises and is caught below
            except (TypeError, ValueError):
                return {"service": None, "data": None,
                        "why": f"{ent} is unreadable — nothing to restore to"}
        value = max(0.0, float(watts)) if intent is ExportIntent.LIMIT else float(prior)
        return {"service": "number.set_value",
                "data": {"entity_id": ent, "value": value}, "why": None}

    async def command_normal(self) -> None:
        # (#1181) Off and the unload hand-back come here: only the stop turns
        # the charge switch off, so a forced charge SEM started stops first.
        # A failed stop records no NORMAL; the rest still goes out.
        stopped = await self._stop_own_charge()
        stopped = await self._release_hold() and stopped    # (#1362)
        # (#1346) the block is over: a select that refused may be asked
        # again in the next block (at most two writes each)
        _ca = self._charge_adapter
        if (_ca is not None and not getattr(_ca, "_active", False)
                # (#1362, review 2) a start the cloud refused may have landed:
                # its stop failed this cycle and must be asked again
                and getattr(_ca, "owes_stop", False) is not True
                and hasattr(_ca, "_forget_attempt")):
            _ca._forget_attempt()
        await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        # AC-coupled (Sessy): self-consumption is its OWN power strategy
        # (``nom`` = zero-on-meter), NOT the setpoint. Actively set it so a
        # battery left in eco/api/idle by a prior mode returns to self-
        # consuming — #523 (Rien): Auto / Self-consumption used to leave the
        # Sessy stuck in ``eco`` (which doesn't self-consume). De-dup'd, so a
        # battery already in ``nom`` isn't re-written.
        await self._set_strategy(self._strategy_self_consume)
        await self._apply_discharge_limit(self._max_discharge_w)
        self._clear_no_limit_error()                    # (#1066)
        if stopped:
            self._last_intent = BatteryIntent.NORMAL
        elif self._last_intent is BatteryIntent.NORMAL:
            # (#1362) a hold put-back still on its way: a NORMAL of an
            # earlier cycle must not let Off (base ``command_off``) latch
            self._last_intent = None

    async def command_off(self) -> None:
        self._hand_back = True          # (#1362) Off never waits to release
        try:
            await self._command_off()
        finally:
            self._hand_back = False

    async def _command_off(self) -> None:
        """#523 (Rien): a Sessy in 'Off' should sit IDLE (no charge/discharge),
        not self-consume and not stay in ``eco``. Set the idle power strategy
        and zero the setpoint, then stay silent (one-shot like the base). A
        non-AC-coupled battery (no strategy entity) has no native idle — defer
        to the base hands-off behaviour."""
        if self._last_intent is BatteryIntent.OFF:
            await self._undo_late_start()
            return
        if not self._strategy_entity:
            await super().command_off()
            return
        # (#1181) idle means no grid charge of SEM's either; a stop that
        # failed records no OFF, so the next cycle tries again
        stopped = await self._stop_own_charge()
        stopped = await self._release_hold() and stopped    # (#1362)
        await self._zero_setpoint()  # (#1005)
        await self._set_strategy(self._strategy_off)
        # (#1175) Hands off means no limit of SEM's left behind either.
        await self._hand_back_own_limit()
        if stopped:
            self._last_intent = BatteryIntent.OFF

    async def command_limit_discharge(self, watts: float) -> None:
        await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        await self._set_strategy(self._strategy_self_consume)
        if self._hold_wired():                          # (#1362)
            await self._limit_by_hold(watts)
            return
        if self._discharge_limit_unwritable():          # (#1066)
            self._last_error = (self._hold_option_refused()     # (#1544)
                                or self._last_error)
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        watts = max(0.0, min(watts, self._max_discharge_w))
        if self._limit_already_sent(watts):
            self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        await self._apply_discharge_limit(watts)
        self._last_intent = BatteryIntent.LIMIT_DISCHARGE

    def discharge_limit_gap(self, watts: float) -> "Optional[str]":
        """(#1427) The base rule, after the hold: a select holds the battery
        at 0 W and caps nothing above it (:meth:`_limit_by_hold`), and a
        hold the inverter refused lately is not tried."""
        if self._hold_wired():
            if watts > 0:
                return self.NO_PARTIAL_HOLD_ERROR
            if self.hold_refused:
                return (f"{self.HOLD_ERROR}: "
                        f"{self._hold.refused_text(hold_setup(self._config)[0])}")  # type: ignore[index]  # a wired hold has its setup
            return None
        return self._hold_option_refused() or super().discharge_limit_gap(watts)

    def _hold_option_refused(self) -> "Optional[str]":
        """(#1544) No limit entity, and the hold option is no hold: why."""
        refused = refused_hold_option(self._config)
        if self._discharge_control_entity or refused is None:
            return None
        return hold_option_text(refused)

    def _picked_options(self) -> list[tuple[str, str]]:
        """(#1544) The charge and the hold select check their option before
        a write themselves; here it is only named for the Repair."""
        picked = []
        charge = select_setup(self._config)
        if charge and not (self._setpoint_bidirectional
                           and self._force_discharge_entity):
            picked.append((str(charge[0]), str(charge[1])))
        hold = hold_setup(self._config) if self._hold_wired() else None
        if hold:
            picked.append((str(hold[0]), str(hold[1])))
        return picked

    # ── (#1362) a hold through a select ──────────────────────────────
    def _hold_wired(self) -> bool:
        """The select holds the battery only where no discharge-limit number
        exists: that number is the better control."""
        return (not self._discharge_control_entity
                and hold_setup(self._config) is not None)

    @property
    def hold_active(self) -> bool:
        """SEM holds this battery through the select and has not put it
        back: the unload hand-back must release it."""
        return self._hold.active

    async def async_adopt_hold(self, observer: bool = False) -> None:
        """Before the decisions: take over a hold of the last lifetime, or
        put back one whose setting was cleared (reads only in observer)."""
        await self._hold.restore_orphan(observer)
        await self._hold.adopt()
        if observer:
            # (#1427) the list must not show a hold the inverter refused
            await self._hold.read_refusal()

    @property
    def put_back_left(self) -> "Optional[tuple[str, str, str]]":
        """(#1362) ``(select, option put back, option shown)`` when SEM put
        the hold select back as often as it may and the battery still does
        not give the house power: for the Repair. Else None."""
        return self._hold.left_story() if self._hold_wired() else None

    @property
    def hold_refused(self) -> bool:
        """The inverter did not keep SEM's hold lately: none is tried for
        24 h, and nothing may count a battery as held."""
        return self._hold.refused

    async def _release_hold(self, urgent: "bool | None" = None) -> bool:
        """Put the select back. False: it is still held (``last_error``).
        Off and the unload hand-back never wait for the minimum hold."""
        err = await self._hold.release(
            self._hand_back if urgent is None else urgent,
            pack_w=self._pack_w, idle_soc=self._pack_idle_soc)
        if err is None:
            self._charge_took_hold = False              # (#1362)
            # (#1362, 28.12.2026) the select shows the put-back, but the
            # battery is not back yet: said, and the release still counts
            note = self._hold.watch_text
            if note:
                self._last_error = f"{self.HOLD_ERROR}: {note}"
            else:
                self._clear_hold_error()
            return True
        if err != SETTLING:
            self._last_error = f"{self.HOLD_ERROR}: {err}"
        return False

    def _clear_hold_error(self) -> None:
        if str(self._last_error or "").startswith(self.HOLD_ERROR):
            self._last_error = None

    async def _limit_by_hold(self, watts: float) -> None:
        """A select holds or releases; it cannot cap. Hold only for 0 W.
        Any other limit releases the hold and says SEM cannot cap."""
        if watts > 0:
            if await self._release_hold(urgent=False):
                self._last_discharge_limit_w = -1.0
                self._last_error = self.NO_PARTIAL_HOLD_ERROR
                self._last_intent = BatteryIntent.LIMIT_DISCHARGE
            return
        err = await self._hold.hold(self._pack_w)
        if err == SETTLING:
            return
        if err is not None:
            self._last_discharge_limit_w = -1.0
            self._last_error = f"{self.HOLD_ERROR}: {err}"
        else:
            self._last_discharge_limit_w = 0.0
            self._clear_no_limit_error()
            self._clear_hold_error()
        self._last_intent = BatteryIntent.LIMIT_DISCHARGE

    async def command_force_charge(
        self, target_soc: float, charge_power_w: float, duration_min: int,
    ) -> None:
        # #523 AC-coupled bidirectional setpoint (Sessy): charge = NEGATIVE
        # power on the same setpoint entity. Set the active strategy first
        # (the setpoint is ignored in self-consumption mode) then write the
        # negative value — the mirror of command_force_discharge.
        if self._setpoint_bidirectional and self._force_discharge_entity:
            if not await self._enter_active_strategy():
                self._withhold_setpoint("charge")           # (#978)
                return
            watts = max(0.0, min(float(charge_power_w), self.max_charge_power_w))
            ok = await self._write_force_discharge(-watts)
            if ok:
                self._last_error = None
                self._last_intent = BatteryIntent.FORCE_CHARGE
            else:
                # (#1571) a charge the sign setting cut keeps its own text;
                # (#1581) so does one that waits
                self._last_error = (self._sign_cut_refused
                                    or self._setpoint_waits
                                    or "bidirectional charge write failed")
                # _last_intent intentionally NOT updated — retry next cycle (#589)
            return
        ok_zero = await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        if not ok_zero:
            self._last_error = "mutual-exclusion zero-write failed"
            return
        if self._charge_adapter is None:
            _LOGGER.warning(
                "GenericBatteryAdapter: no forced-charge backend — "
                "command_force_charge ignored",
            )
            return
        # (#1362) Some inverters charge from the grid only in one mode, the
        # mode where the house runs from the grid and the battery does not
        # give: the hold option. With a hold select set, the charge waits
        # until the select shows it, and goes out only then. A mode that
        # cannot be set means no charge, said, never a charge counted that
        # the inverter cannot make.
        if await self._start_blocked():
            return
        if not await self._hold_for_charge():
            return
        from .force_charge import ChargeCommand, ChargeCommandStatus
        cmd = ChargeCommand(
            target_soc=target_soc,
            max_power_w=charge_power_w,
            duration_minutes=duration_min,
        )
        status = await self._charge_adapter.start_forced_charge(cmd)
        self._last_charge_message = _charge_message("start", status)  # (#1377)
        if status.status is ChargeCommandStatus.FAILED:
            self._last_error = f"start_forced_charge failed: {status.message}"
            # _last_intent intentionally NOT updated — retry next cycle (#589)
            if ((select_setup(self._config)
                    or getattr(self._charge_adapter, "owes_stop", False) is True)
                    and not self._charge_adapter.is_active):
                # (#1346) a select that refused or flipped back: an earlier
                # write left FORCE_CHARGE here, and nothing may count it.
                # (#1516) A switch start the integration refused may still
                # have landed: a STOP of an earlier cycle must not latch
                self._last_intent = None
            await self._give_back_charge_hold()        # (#1362)
        else:
            self._last_error = None
            self._last_intent = BatteryIntent.FORCE_CHARGE

    #: (#1362) the select went to the hold option for a grid charge (it did
    #: not show it before): a charge that does not start gives it back
    _charge_took_hold = False

    async def _give_back_charge_hold(self) -> None:
        """(#1362, 21.12.2026) The mode the charge took goes back only once
        the charge is given up for this block. A start that waits to try
        again (a cloud's "no", a read it lacks) keeps it: before, each
        failed start put the mode back and the next cycle set it again, a
        mode write every minute (13:07–13:30 on the reporter's log)."""
        if (self._charge_took_hold
                and getattr(self._charge_adapter, "start_given_up", False) is True):
            await self._release_hold(urgent=True)

    async def _start_blocked(self) -> bool:
        """(#1362) True: no start can go out now, whatever the mode shows
        (the charge adapter's ``start_blocked``), so the mode is not set for
        it. ``last_error`` says why, nothing counts a charge, and a charge
        given up gives back the mode it took."""
        if not self._hold_wired():
            return False
        try:
            why = await self._charge_adapter.start_blocked()  # type: ignore[union-attr]  # a None raises and is caught below
        except Exception:  # noqa: BLE001 — the start reads it again itself
            _LOGGER.debug("charge start pre-check failed", exc_info=True)
            return False
        if not isinstance(why, str) or not why:
            return False
        self._last_error = f"start_forced_charge failed: {why}"
        if select_setup(self._config) and not self._charge_adapter.is_active:  # type: ignore[union-attr]  # a select setup makes the charge adapter
            self._last_intent = None
        await self._give_back_charge_hold()
        return True

    async def _hold_for_charge(self) -> bool:
        """(#1362) Put the hold select on its option for a grid charge. True:
        the charge may go out (no hold select, or it shows the option). False:
        no charge this cycle — the select is on its way (the charge starts
        when it shows), or it cannot be set (``last_error`` says why and
        nothing counts a charge). The hold's discharge watch does not judge
        a charge start."""
        if not self._hold_wired():
            return True
        was_held = self._hold.active
        err = await self._hold.hold(None, for_charge=True)
        if self._hold.active and not was_held:
            self._charge_took_hold = True
        if err == SETTLING:
            return False
        if err is not None:
            # Each hold error already left the select right: a refusal put it
            # back, a hand change is the user's, the rest wrote nothing. No
            # reset here, or the next cycle would write the mode again.
            if not self._hold.active:
                self._charge_took_hold = False
            if (self._last_intent is BatteryIntent.FORCE_CHARGE
                    and not self._hold.readable()):
                # (#1362, 21.12.2026) a mode that cannot be read is not a
                # mode lost: the charge runs on and nothing is written.
                # Before, a cloud select's one "unavailable" read stopped
                # the charge, and the next cycle started it again.
                self._last_error = f"{self.HOLD_ERROR}: {err}"
                return False
            if self._last_intent is BatteryIntent.FORCE_CHARGE:
                # a charge that was running loses its mode: stop it, so the
                # charge source goes back and nothing counts a charge
                try:
                    await self._charge_adapter.stop_forced_charge()  # type: ignore[union-attr]  # a None raises and is caught below
                except Exception:  # noqa: BLE001 — best effort, said below
                    _LOGGER.debug("charge stop after a lost mode", exc_info=True)
                self._last_intent = None
            self._last_error = (f"{self.HOLD_ERROR}: {err} — no grid charge "
                                "without that mode")
            return False
        if not self._hold.shows():          # written, not shown yet: wait
            return False
        self._clear_hold_error()
        return True

    async def command_stop_force_charge(self) -> None:
        if self._force_charge_already_stopped():
            return  # (#757) already stopped — a repeat is noise, not a command
        ok = await self._zero_setpoint()  # #523 mutual exclusion (#1005)
        # Back to self-consumption (nom), not the old eco/idle release.
        await self._set_strategy(self._strategy_self_consume)
        if self._charge_adapter is not None:
            from .force_charge import ChargeCommandStatus
            status = await self._charge_adapter.stop_forced_charge()
            self._last_charge_message = _charge_message("stop", status)  # (#1377)
            # #757 honest retry: a failed stop must not record the intent, or
            # the guard above would suppress the retry (#589 class 4).
            if status.status is ChargeCommandStatus.FAILED:
                self._last_error = f"stop_forced_charge failed: {status.message}"
                return
        if not ok:
            self._last_error = "mutual-exclusion zero-write failed on stop"
            return
        self._last_error = None
        self._last_intent = BatteryIntent.STOP_FORCE_CHARGE

    async def _apply_discharge_limit(self, watts: float, *,
                                     force: bool = False) -> None:
        if self._limit_not_mine(watts, force):          # (#1178)
            return
        if not self._discharge_control_entity:
            self._last_discharge_limit_w = watts
            return
        if self._percent_limit_unwritable():            # (#1158)
            return
        # (#1158) What the control can SAY for these watts: a percent
        # control takes whole steps inside its own range, so 0 W on a
        # 1–100 % register is 1 %. The read-back is judged against that.
        prepared = prepare_power_setpoint(
            self._hass, self._discharge_control_entity, watts,
            percent_of_w=self._percent_base_w)
        ok, wrote = await async_write_power_setpoint_verbose(
            self._hass,
            self._discharge_control_entity,
            watts,
            context="Generic battery discharge limit",
            force=force,
            percent_of_w=self._percent_base_w,
        )
        if ok:
            sent_w = (prepared.value * prepared.scale_to_watts
                      if prepared is not None else watts)
            # (#1158) The limit IN FORCE is what the control was sent, not
            # what was asked: a 1–100 % control asked for 0 W still lets
            # 1 % through. Recorded and said as that — the pack is held
            # down to N W, it is not kept out.
            self._last_discharge_limit_w = sent_w
            self._note_limit_floor(watts, sent_w)
            if wrote:
                # only a write that went OUT is judged; the same-value skip
                # is not a write and must not re-arm the grace (06.09 audit)
                self._note_pending_write(self._discharge_control_entity, sent_w)
