"""#983 — the battery half of the #548 actuation truth.

The EV side has carried an actuation block since #548: for each charger, what
SEM commanded, what the hardware reads back, and what the reconciler last did.
The battery side had nothing, so every battery-control report cost a round
trip for facts SEM was already holding.

@RienduPre's #983 (surplus exporting while the battery looked unfilled) and
#978 (a power-strategy flip cached as done) both turn on two of those facts —
what the strategy select READS versus what SEM believes it set, and whether
the setpoint write was refused — and neither was in his download.

A module of its own, rather than a closure inside the service, so the shape
can be tested against a fabricated adapter: the cases worth pinning are the
ones nobody can reproduce on demand (a select stuck on ``nom``, an entity that
has vanished, an adapter that raises).
"""
from __future__ import annotations

from typing import Any, TYPE_CHECKING
from collections.abc import Callable

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def battery_actuation_diag(hass: HomeAssistant, coordinator: Any) -> dict[str, Any]:
    """Per-battery actuation truth — the #548 block's battery half (#983).

    The EV side has had this since #548; the battery side had nothing, so
    every battery-control report cost a round-trip for facts SEM already
    held. @RienduPre's #983 needed exactly two of them — what the power
    strategy READS versus what SEM believes it set, and whether the
    setpoint write was refused — and neither was in the download.

    Per battery: the adapter, the strategy select (entity, live state,
    what SEM believes, the configured values, flips sent and not yet
    seen), the power setpoint (entity, live state, last written and
    attempted, the refusals behind #840's withdrawal), the capability
    verdicts and the last intent + error. Live reads, never raises — a
    battery whose adapter has not been built yet is SAID to be missing
    rather than omitted (#925: absence is a value).
    """
    import time as _time

    out: dict[str, Any] = {}
    adapters = getattr(coordinator, "_battery_adapters", None) or {}

    def _state(eid: str | None) -> str | None:
        if not eid:
            return None
        st = hass.states.get(eid)
        return st.state if st is not None else "<missing>"

    def _g(obj: Any, name: str, default: str | int | None = None) -> Any:
        return getattr(obj, name, default)

    def _sign_cut(obj: Any, intent: str) -> str | None:
        """(#1571) ``forced_sign_cut`` for one direction; None when the
        adapter cannot say."""
        from .charger_types import BatteryIntent
        fn = getattr(obj, "forced_sign_cut", None)
        try:
            cut = fn(BatteryIntent(intent)) if callable(fn) else None
        except Exception:  # noqa: BLE001 — diagnostics never raise
            return None
        return cut if isinstance(cut, str) else None

    if not adapters:
        return {"note": "no battery control adapter built yet (no battery "
                        "configured, or the first cycle has not run)"}

    now = _time.monotonic()
    for bid, ad in adapters.items():
        try:
            strat_entity = _g(ad, "_strategy_entity", "") or None
            setpoint = _g(ad, "_force_discharge_entity", "") or None
            sent = dict(_g(ad, "_strategy_sent", None) or {})
            intent = _g(ad, "last_intent", None)
            out[str(bid)] = {
                "adapter": type(ad).__name__,
                "strategy": {
                    "entity": strat_entity,
                    # The two facts #978 turns on: what it READS, and what
                    # SEM believes it set. A disagreement here is the bug.
                    "reads": _state(strat_entity),
                    "sem_believes": _g(ad, "_last_strategy", None),
                    "values": {
                        "active": _g(ad, "_strategy_active", None),
                        "idle": _g(ad, "_strategy_idle", None),
                        "self_consume": _g(ad, "_strategy_self_consume", None),
                        "off": _g(ad, "_strategy_off", None),
                    },
                    "sem_took_control": bool(_g(ad, "_took_control", False)),
                    "restore_to": _g(ad, "_restore_strategy", None),
                    # value → seconds since SEM sent it without seeing it
                    "sent_not_seen": {
                        str(k): round(max(0.0, now - float(v)), 1)
                        for k, v in sent.items()
                    },
                },
                "setpoint": {
                    "entity": setpoint,
                    "reads": _state(setpoint),
                    "sem_believes_w": _g(ad, "_last_force_discharge_w", None),
                    "last_attempt_w": _g(ad, "_last_force_discharge_attempt_w", None),
                    "device_refusals": int(_g(ad, "_force_discharge_failures", 0) or 0),
                    "unit_refusals": int(_g(ad, "_fd_unit_refusals", 0) or 0),
                    # (#1571) what the range lacks for a sale / a charge
                    # through it: "no_minus", "no_plus" or ""
                    "sign_cut": {
                        "sale": _sign_cut(ad, "force_discharge"),
                        "charge": _sign_cut(ad, "force_charge"),
                    },
                },
                "discharge_limit": {
                    "entity": _g(ad, "_discharge_control_entity", "") or None,
                    "last_commanded_w": _g(ad, "_last_discharge_limit_w", None),
                },
                "verdicts": {
                    "supports_forced_discharge": bool(
                        _g(ad, "supports_forced_discharge", False)),
                    "supports_forced_charge": bool(
                        _g(ad, "supports_forced_charge", False)),
                    "write_not_taken_strikes": int(
                        _g(ad, "write_not_taken_strikes", 0) or 0),
                    "last_verified_entity": _g(ad, "last_verified_entity", "") or None,
                    "last_unverified": {
                        "entity": _g(ad, "last_unverified_entity", "") or None,
                        "wanted": _g(ad, "last_unverified_wanted", "") or None,
                        "seen": _g(ad, "last_unverified_seen", "") or None,
                    },
                },
                "charge_path": _charge_path(ad, _state),            # (#1377)
                "last_intent": getattr(intent, "value", intent) if intent else None,
                "last_error": _g(ad, "_last_error", None),
            }
        except Exception as exc:  # noqa: BLE001 — one battery never costs the rest
            out[str(bid)] = {"error": str(exc)}
    return out


def _charge_path(ad: Any, read: Callable[[str | None], str | None]) -> dict[str, Any]:
    """(#1377) How a grid charge reaches the battery: the select and its
    option, the switch, the charge target — each with what it reads now —
    and what SEM last did with them. A battery report showed "commanded
    force_charge, not observed" and none of these, so it could not tell a
    write that never went out from one the battery ignored."""
    try:
        return _charge_path_of(ad, read)
    except Exception as exc:  # noqa: BLE001 — the block never costs the rest
        return {"error": str(exc)}


def _charge_path_of(ad: Any, read: Callable[[str | None], str | None]) -> dict[str, Any]:
    cfg = getattr(ad, "_config", None) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    ca = getattr(ad, "_charge_adapter", None)
    select = str(cfg.get("battery_charge_select_entity") or "") or None
    switch = str(cfg.get("battery_force_charge_switch") or "") or None
    target = str(cfg.get("battery_target_soc_entity") or "") or None
    return {
        "select": {"entity": select, "reads": read(select),
                   "option": cfg.get("battery_charge_select_option") or None},
        # beside a select the switch is the permit; alone it is the start
        "switch": {"entity": switch, "reads": read(switch),
                   "role": ("permit" if select and switch
                            else "start" if switch else None)},
        "target": {"entity": target, "reads": read(target)},
        "active": bool(getattr(ca, "_active", False)) if ca else None,
        "target_soc": getattr(ca, "_target_soc", None) if ca else None,
        "select_writes": getattr(ca, "_sel_writes", None) if ca else None,
        "permit_writes": getattr(ca, "_permit_writes", None) if ca else None,
        "given_up": getattr(ca, "_sel_spent", None) if ca else None,
        "last": getattr(ad, "_last_charge_message", None),
    }
