"""Safe battery power-control writes.

SEM decisions use watts while Home Assistant number entities may expose another
native unit. Every automatic discharge-limit write passes through this module
so current, percentage, unavailable, and out-of-range controls fail closed.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Callable
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING, cast

from ..utils.log_gate import log_on_change
from .units import (
    is_battery_control_power_unit,
    normalize_unit,
    power_unit_scale,
)
from .units import finite_float

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_UNREADABLE_STATES = {"unknown", "unavailable", "none", ""}


@dataclass(frozen=True)
class PreparedPowerSetpoint:
    """A validated Home Assistant native-unit setpoint."""

    domain: str
    value: float
    current_value: float
    scale_to_watts: float
    unit: str


def _looks_like_current(entity_id: str) -> bool:
    name = entity_id.lower()
    return "current" in name or "ampere" in name or name.endswith("_amps")


def _percent_base(percent_of_w: Any) -> float | None:
    """The watts that 100 % stands for, or ``None`` when not known."""
    try:
        base = float(percent_of_w)
    except (TypeError, ValueError, OverflowError):
        return None
    return base if math.isfinite(base) and base > 0 else None


def is_percent_control(hass: HomeAssistant, entity_id: str) -> bool:
    """(#1158) Does this control take percent of the pack's rating?"""
    try:
        state = hass.states.get(entity_id) if entity_id else None
    except Exception:  # noqa: BLE001
        return False
    return state is not None and normalize_unit(state) == "%"


def _native_power_scale(
    hass: HomeAssistant,
    entity_id: str,
    *,
    require_explicit_unit: bool = False,
    percent_of_w: float | None = None,
) -> float | None:
    """Return native-unit-to-watts scale, or ``None`` when unsafe.

    (#1158) A control in percent is a power control only for a caller that
    knows what 100 % is (``percent_of_w``, the pack's maximum power): one
    percent is then a hundredth of it. Without that it stays refused — a
    percent written as watts is the wrong number by a factor of the rating.
    """
    state = hass.states.get(entity_id)
    if state is None:
        return None

    raw_state = str(getattr(state, "state", "")).strip().lower()
    if raw_state in _UNREADABLE_STATES:
        return None

    attrs = getattr(state, "attributes", None)
    if not isinstance(attrs, Mapping):
        # Lightweight legacy test doubles and helper-like entities may not
        # expose a real attributes mapping. Keep the historical base-unit
        # assumption while still blocking obvious current-register names.
        return None if _looks_like_current(entity_id) else 1.0

    unit = normalize_unit(state)
    if unit == "%":
        base = _percent_base(percent_of_w)
        if base is None:
            log_on_change(
                _LOGGER, f"power_control:{entity_id}", logging.WARNING,
                "Battery power control %s rejected: it takes percent, and "
                "the power that 100 %% stands for is not known here",
                entity_id,
            )
            return None
        return base / 100.0
    if unit:
        if not is_battery_control_power_unit(state):
            log_on_change(
                _LOGGER, f"power_control:{entity_id}", logging.WARNING,
                "Battery power control %s rejected: unit %r is not a supported "
                "power-control unit",
                entity_id,
                attrs.get("unit_of_measurement"),
            )
            return None
        return power_unit_scale(state)

    if require_explicit_unit or _looks_like_current(entity_id):
        log_on_change(
            _LOGGER, f"power_control:{entity_id}", logging.WARNING,
            "Battery power control %s rejected: explicit power unit required",
            entity_id,
        )
        return None

    # Unitless number helpers have historically meant watts when explicitly
    # selected by the user. Preserve that supported configuration.
    return 1.0


def control_state_readable(hass: HomeAssistant, entity_id: str) -> bool:
    """(#1479) Does the entity have a state SEM can read now?

    ``native_power_scale`` answers ``None`` both for an entity whose unit is
    not power and for one it cannot read (not loaded yet, unavailable). The
    two need different words: only the first is the user's choice to fix.
    """
    try:
        state = hass.states.get(entity_id) if entity_id else None
    except Exception:  # noqa: BLE001 — a stand-in without states
        return False
    if state is None:
        return False
    raw = str(getattr(state, "state", "")).strip().lower()
    return raw not in _UNREADABLE_STATES


def native_power_scale(
    hass: HomeAssistant,
    entity_id: str,
    *,
    require_explicit_unit: bool = False,
    percent_of_w: float | None = None,
) -> float | None:
    """Public face of :func:`_native_power_scale` (#749): the forcible-
    discharge setpoint write shares the ONE validation rule with the
    discharge-limit path instead of growing a second, laxer one."""
    return _native_power_scale(
        hass, entity_id, require_explicit_unit=require_explicit_unit,
        percent_of_w=percent_of_w)


def clamp_to_entity_range(
    attrs: dict[str, Any] | None,
    watts: float,
    scale: float,
    *,
    round_down_to_step: bool = False,
) -> float:
    """Clamp a watt value to a number entity's own min/max (#523).

    ``min``/``max``/``step`` are the entity's NATIVE units, so they are
    scaled to watts with ``scale`` (from :func:`native_power_scale`); the
    result stays in watts. Home Assistant REFUSES a ``number.set_value``
    outside the range, and a non-blocking call never hears about it — the
    register keeps its old value while the writer believes it moved
    (RienduPre's Sessy setpoint stuck at 0, #523; Arne's charge limit stuck
    at 1560 W, #820). ONE clamp for every power write.

    ``round_down_to_step`` is for a ceiling (a charge cap): rounding it up
    to the next step would let through more than was decided. The grid
    starts at zero (#820: min 10, step 100 means 1400, not 1410). A cap
    below the first grid point lands on the entity's MIN — Home Assistant
    always accepts the min, and it is the smallest cap the entity has.
    """
    if not isinstance(attrs, Mapping):
        return watts
    lo = attrs.get("min")
    lo_w = (float(lo) * scale
            if isinstance(lo, (int, float)) and math.isfinite(lo) else None)
    hi = attrs.get("max")
    hi_w = (float(hi) * scale
            if isinstance(hi, (int, float)) and math.isfinite(hi) else None)
    step = attrs.get("step")
    step_w = (float(step) * scale
              if round_down_to_step and isinstance(step, (int, float))
              and math.isfinite(step) and step > 0 else None)

    def _floor(value: float) -> float:
        # (#820, 02.10) The grid starts at ZERO. Arne's Sungrow template
        # number has min 10 and step 100; a grid anchored at the min gave
        # 1410 W and, with step 10, 1151 W — values off the step the user
        # sees. A min that sits on its own step's grid is the same grid.
        # The tiny tolerance keeps 2.4 kW / 0.1 kW at 24 steps, not 23.
        return math.floor(value / step_w + 1e-9) * step_w  # type: ignore[operator]  # called only when step_w is known

    if step_w is not None:
        watts = _floor(watts)
    if hi_w is not None:
        if step_w is not None and watts > hi_w:
            # a capped ceiling is still a value on the step (#820 review)
            hi_w = _floor(hi_w)
        watts = min(hi_w, watts)
    if lo_w is not None:
        # The entity's own floor wins over the grid: Home Assistant
        # accepts its min, and nothing lower — a cap below the first
        # grid point lands here.
        watts = max(lo_w, watts)
    return watts


#: (#1571) What a number's range lacks for a setpoint's sign.
SIGN_NO_MINUS = "no_minus"
SIGN_NO_PLUS = "no_plus"


def setpoint_sign_cut(attrs: Mapping[str, Any] | None, wire: float) -> str:
    """(#1571) Does the wire value ``wire`` keep its sign through the
    entity's own range (:func:`clamp_to_entity_range`, the one clamp)?

    ``""`` when it does, when ``wire`` is 0, or when the range is not known
    (no state yet, no min/max). Else what the range lacks:
    :data:`SIGN_NO_MINUS` (min ≥ 0: the clamp turns a minus number into the
    min, 0 W or even the other way) or :data:`SIGN_NO_PLUS`. Only the sign is
    asked, so the unit scale does not matter.

    A Solplanet Schedule Output Power takes 0 to 10000 W. With "Plus charges,
    minus discharges" a sale is a minus number, the clamp made it 0 W, and
    SEM showed a sale that never went out.
    """
    try:
        wire = float(wire)
    except (TypeError, ValueError):
        return ""
    if not wire or not math.isfinite(wire) or not isinstance(attrs, Mapping):
        return ""
    if clamp_to_entity_range(dict(attrs), wire, 1.0) * wire > 0:
        return ""
    return SIGN_NO_MINUS if wire < 0 else SIGN_NO_PLUS


def is_valid_power_control_entity(
    hass: HomeAssistant,
    entity_id: str,
    *,
    require_explicit_unit: bool = False,
) -> bool:
    """Return whether a live entity is safe for a battery power setpoint."""
    return _native_power_scale(
        hass,
        entity_id,
        require_explicit_unit=require_explicit_unit,
    ) is not None


def entity_max_watts(hass: HomeAssistant, entity_id: str, *,
                     percent_of_w: float | None = None) -> float | None:
    """The highest value the control entity accepts, in watts.

    ``None`` when the entity, its unit or its ``max`` attribute cannot be
    read; the caller then keeps its configured ceiling.
    """
    if not entity_id:
        return None
    if percent_of_w is None and is_percent_control(hass, entity_id):
        return None      # (#1158) no base here: the caller keeps its ceiling
    scale_to_watts = _native_power_scale(
        hass, entity_id, percent_of_w=percent_of_w)
    if scale_to_watts is None:
        return None
    attrs = getattr(hass.states.get(entity_id), "attributes", None)
    if not isinstance(attrs, Mapping):
        return None
    try:
        bound = float(attrs.get("max"))  # type: ignore[arg-type]  # a None raises and is caught below
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(bound) or bound < 0:
        return None
    return bound * scale_to_watts


def prepare_power_setpoint(
    hass: HomeAssistant,
    entity_id: str,
    watts: float,
    *,
    require_explicit_unit: bool = False,
    percent_of_w: float | None = None,
) -> PreparedPowerSetpoint | None:
    """Validate and convert a watt request to the entity's native unit.

    (#1158) A percent control takes whole steps inside its own range, and
    that range often starts above zero (1–100 %). The request is fitted to
    it — rounded down to the step, never below the entity's minimum —
    because "as little as this control can say" is the honest answer to a
    0 W limit there, and a refused write would leave the old limit in force.
    """
    scale_to_watts = _native_power_scale(
        hass,
        entity_id,
        require_explicit_unit=require_explicit_unit,
        percent_of_w=percent_of_w,
    )
    if scale_to_watts is None:
        return None

    state = hass.states.get(entity_id)
    if state is None:  # defensive; _native_power_scale already checked
        return None
    try:
        current_value = finite_float(state.state)
        if normalize_unit(state) == "%":
            attrs_pct = getattr(state, "attributes", None)
            if isinstance(attrs_pct, Mapping) and not isinstance(
                    attrs_pct.get("step"), (int, float)):
                attrs_pct = {**attrs_pct, "step": 1.0}
            watts = clamp_to_entity_range(
                attrs_pct, max(0.0, float(watts)), scale_to_watts,
                round_down_to_step=True)
        native_value = float(watts) / scale_to_watts
    except (TypeError, ValueError, OverflowError):
        log_on_change(
            _LOGGER, f"power_control:{entity_id}", logging.WARNING,
            "Battery power control %s rejected: unreadable state or setpoint",
            entity_id,
        )
        return None
    if not all(math.isfinite(value) for value in (
        current_value, native_value, scale_to_watts,
    )):
        log_on_change(
            _LOGGER, f"power_control:{entity_id}", logging.WARNING,
            "Battery power control %s rejected: non-finite state or setpoint",
            entity_id,
        )
        return None

    attrs = getattr(state, "attributes", None)
    if isinstance(attrs, Mapping):
        bounds: tuple[tuple[str, Callable[[float, float], bool]], ...]
        bounds = (
            ("min", lambda value, bound: value < bound),
            ("max", lambda value, bound: value > bound),
        )
        for key, compare in bounds:
            raw_bound = attrs.get(key)
            if raw_bound is None:
                continue
            try:
                bound = float(raw_bound)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(bound):
                log_on_change(
                    _LOGGER, f"power_control:{entity_id}", logging.WARNING,
                    "Battery power control %s rejected: non-finite %s bound",
                    entity_id,
                    key,
                )
                return None
            if compare(native_value, bound):
                log_on_change(
                    _LOGGER, f"power_control:{entity_id}", logging.WARNING,
                    "Battery power control %s rejected: %.3f is outside %s=%s",
                    entity_id,
                    native_value,
                    key,
                    raw_bound,
                )
                return None

    domain = entity_id.split(".", 1)[0]
    if domain not in {"number", "input_number"}:
        log_on_change(
            _LOGGER, f"power_control:{entity_id}", logging.WARNING,
            "Battery power control %s rejected: unsupported domain %s",
            entity_id,
            domain,
        )
        return None

    return PreparedPowerSetpoint(
        domain=domain,
        value=native_value,
        current_value=current_value,
        scale_to_watts=scale_to_watts,
        unit=normalize_unit(state),
    )


async def async_write_power_setpoint_verbose(
    hass: HomeAssistant,
    entity_id: str,
    watts: float,
    *,
    context: str,
    force: bool = False,
    percent_of_w: float | None = None,
) -> tuple[Any, ...]:
    """Validate, convert, and write a watt setpoint.

    Returns ``(ok, wrote)``: ``ok`` is success as before; ``wrote`` is True
    only when a service call actually went out. The idempotent same-value
    skip (#900/#538) is ``(True, False)`` — and that distinction is what the
    #915 read-back needs: noting a "write" that never happened re-armed its
    grace timer every cycle and no verdict could ever be reached (06.09
    audit).

    ``force`` skips the same-value check, for a caller that knows it wrote
    another value last: the entity can still show the value from before
    that write until the integration next reads it (#1175).
    """
    prepared = prepare_power_setpoint(
        hass, entity_id, watts, percent_of_w=percent_of_w)
    if prepared is None:
        return False, False
    # (#900) Idempotency for EVERY writer, not one adapter (#538 had it on
    # the Huawei path only; the generic adapter — where the wizard had pinned
    # a Huawei install — wrote its max every cycle). Compare in native units
    # to the LIVE entity state, so an external change is still re-asserted;
    # one native unit is the resolution the entity can express.
    if (not force and abs(prepared.current_value - prepared.value)
            < 1.0 / prepared.scale_to_watts):
        log_on_change(
            _LOGGER, f"setpoint-skip:{entity_id}", logging.DEBUG,
            "%s: %s already at %.3f — no write", context, entity_id, prepared.value,
        )
        return True, False
    try:
        await hass.services.async_call(
            prepared.domain,
            "set_value",
            {"entity_id": entity_id, "value": prepared.value},
            blocking=True,
        )
    except Exception as err:  # noqa: BLE001 - HA service exceptions vary
        log_on_change(
            _LOGGER, f"power_control:set:{entity_id}", logging.WARNING,
            "%s: failed to set %s: %s", context, entity_id, err,
        )
        return False, False
    return True, True


async def async_write_power_setpoint(
    hass: HomeAssistant,
    entity_id: str,
    watts: float,
    *,
    context: str,
    force: bool = False,
    percent_of_w: float | None = None,
) -> bool:
    """Validate, convert, and write a watt setpoint. Return success."""
    ok, _wrote = await async_write_power_setpoint_verbose(
        hass, entity_id, watts, context=context, force=force,
        percent_of_w=percent_of_w)
    return cast(bool, ok)
