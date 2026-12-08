"""Canonical per-battery control-mode names (#523 multi-battery).

One named intent per battery, the battery-side mirror of the EV
``charge_mode`` selector. Lives in ``consts/`` so the entity layer
(``select.py``) and the pure decision (``coordinator/decide_battery.py``)
import the same source of truth — no duplicated tuple.

Mode semantics (all map to EXISTING ``BatteryIntent`` values — no new
adapter commands):

* ``auto``             — today's behaviour: the scheduler / arbitrage /
  protection logic decides. No override.
* ``self_consumption`` — charge from surplus + discharge to the house as
  normal, but NEVER sell to grid (suppresses the arbitrage verdict for
  this battery even when arbitrage is globally on).
* ``allow_arbitrage``  — permit THIS battery to sell to grid when export
  beats recharge cost. **Removed from the selector in v1.7.3** (automatic
  battery→grid arbitrage is deactivated for the stable release — #533;
  returns in v1.7.4). The value + its handling stay so an existing config
  doesn't error, but it's no longer offered and the coordinator never
  evaluates arbitrage for it.
* ``force_charge``     — manual FORCE_CHARGE to full now.
* ``force_discharge``  — manual FORCE_DISCHARGE (sell to grid) down to the
  battery's reserve SOC now.
* ``off``              — SEM is fully hands-off this battery (RienduPre
  request). One-time clean handoff on entry (clear force, release strategy,
  un-limit), then SEM issues NOTHING — no protection, no scheduler, no
  arbitrage. The inverter manages the battery on its own.
"""
from __future__ import annotations

# Order matters: it's the order shown in the HA select UI.
# NOTE: ``allow_arbitrage`` is intentionally absent in v1.7.3 — automatic
# battery→grid arbitrage is deactivated for the stable release (#533, returns
# in v1.7.4). ``arbitrage_allowed_for_mode`` still recognises the value so an
# existing/stale config is handled gracefully, but it isn't offered here.
BATTERY_MODES: dict[str, str] = {
    "auto": "Auto",
    "self_consumption": "Self-consumption only",
    "force_charge": "Force charge",
    "force_discharge": "Force discharge",
    "off": "Off (SEM hands-off)",
}

DEFAULT_BATTERY_MODE: str = "auto"

# Default reserve-SOC floor (%) for force/allow discharge — the battery
# never sells below this. Conservative so a fresh install can't drain a
# battery flat by accident.
DEFAULT_BATTERY_RESERVE_SOC: float = 20.0


def reserve_soc_of(cfg) -> float:
    """(#1071) The reserve floor a battery's config asks for.

    UNSET (missing, None, "") is ``DEFAULT_BATTERY_RESERVE_SOC`` — the value
    the reserve number shows for it. It was 0 %, so a manual sell drained
    past the 20 % on screen. An explicit 0 is a choice and is honoured."""
    value = (cfg or {}).get("battery_reserve_soc")
    if value in (None, ""):
        return DEFAULT_BATTERY_RESERVE_SOC
    return float(value)


def fleet_reserve_soc_of(cfg, per_battery: bool = False) -> float:
    """(#1362) The reserve the FLEET stops at: the highest pack's own.

    With per-battery controls each pack stops at its own slot of
    ``battery_reserve_socs`` (an empty slot shows, and is, the 20 % default —
    never the install-wide key; ``_per_battery_config``). The plan, the day
    and night sizing and the refill budget read one fleet floor, so it is the
    highest of those: below it a pack already refuses to give. Without
    per-battery controls the install-wide key drives every pack, as before
    (``reserve_soc_of``).

    @matekogon (#1362): two packs at 35 % each, no install-wide reserve — the
    plan and the day charge sized from 20 %, the packs stopped at 35 %, and
    the dear evening ran out at 18:00."""
    if per_battery:
        lst = (cfg or {}).get("battery_reserve_socs")
        if isinstance(lst, list) and lst:
            vals = []
            for v in lst:
                if v in (None, ""):
                    vals.append(DEFAULT_BATTERY_RESERVE_SOC)
                    continue
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    vals.append(DEFAULT_BATTERY_RESERVE_SOC)
            return max(vals)
    return reserve_soc_of(cfg)


def lowest_set_reserve_of(cfg, per_battery: bool = False) -> "float | None":
    """(#1362) The lowest reserve the USER set for a pack, or ``None``.

    For the health check that asks whether the packs stop there. An install
    that never set a reserve has only the 20 % default, which no one chose for
    this inverter: ``None``, and the check stays silent. The lowest pack's,
    because a fleet level under it means some pack is under its own."""
    cfg = cfg or {}
    if per_battery:
        lst = cfg.get("battery_reserve_socs")
        if isinstance(lst, list) and lst:
            vals = []
            for v in lst:
                if v in (None, "") or isinstance(v, bool):
                    continue
                try:
                    vals.append(float(v))
                except (TypeError, ValueError):
                    continue
            if not vals:
                return None
            if len(vals) < len(lst):                # an unset slot is the default
                vals.append(DEFAULT_BATTERY_RESERVE_SOC)
            return min(vals)
    value = cfg.get("battery_reserve_soc")
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def battery_floor_of(cfg, discharge_end=None,
                     per_battery: bool = False) -> "tuple[float, str]":
    """(#1358) The lowest level the pack really discharges to, and why.

    The higher of SEM's reserve (``reserve_soc_of``) and the inverter's own
    end-of-discharge level, when that one was read: the inverter stops there
    whatever SEM's reserve says, and someone may change it in the vendor's
    app. ``discharge_end`` counts only as a real number from 0 to 100; an
    entity that is not set, not read, unknown or out of range neither raises
    nor lowers the floor — the reserve stands. Returns ``(pct, source)`` with
    source ``"inverter"`` or ``"reserve"``. (#1362) ``per_battery``: the
    reserve is the fleet's (``fleet_reserve_soc_of``)."""
    reserve = fleet_reserve_soc_of(cfg, per_battery)
    if isinstance(discharge_end, bool) or discharge_end is None:
        return reserve, "reserve"
    try:
        level = float(discharge_end)
    except (TypeError, ValueError):
        return reserve, "reserve"
    if level != level or level < 0.0 or level > 100.0:
        return reserve, "reserve"
    if level > reserve:
        return level, "inverter"
    return reserve, "reserve"


def arbitrage_allowed_for_mode(
    mode: str, global_enabled: bool, permissions: dict = None,
) -> bool:
    """Whether a battery in ``mode`` may act on a DISCHARGING_ARBITRAGE
    verdict this cycle.

    * ``self_consumption`` / ``off`` → never.
    * ``allow_arbitrage``  → always (per-battery opt-in).
    * ``auto`` / unknown   → follow the global arbitrage toggle.
    """
    # (#778) The permission axis now owns this question. The mapping below
    # keeps every existing install behaving exactly as it did — the legacy
    # values migrate to the permissions they always were — while making
    # "self-consumption posture AND permitted to sell" expressible, which a
    # single-select enum never could. See consts/battery_permissions.py.
    from .battery_permissions import (
        LEGACY_ARBITRAGE_MODE, effective_permissions, may_export,
    )

    m = (mode or "auto").lower()

    # ``allow_arbitrage`` stays a short-circuit. It is a per-battery opt-in
    # that overrides the global switch in SHIPPED behaviour, pinned by
    # tests/test_638_c6_arbitrage_sell.py, and routing it through may_export
    # would make the global kill switch absolute for it — a real behaviour
    # change on existing installs, and not the one this fix is for. The two
    # functions genuinely disagree about whether a per-battery opt-in beats
    # the master switch; that is worth settling deliberately, not here.
    if m == LEGACY_ARBITRAGE_MODE:
        # …but an EXPLICIT revocation beats it. The paragraph above left one
        # question open on purpose ("worth settling deliberately, not here"),
        # and #920's guard settled it by asking every combination: a user on
        # this legacy mode who turns "Battery may sell to grid" OFF was still
        # sold to the grid, with the switch showing off. A mode value chosen
        # once and a permission revoked deliberately are not equal claims —
        # the newer, more specific "no" wins, and selling against an explicit
        # no is the one outcome this whole axis exists to prevent. An UNSET
        # permission still short-circuits, so no existing install moves.
        from .battery_permissions import _perm
        if _perm(permissions, "may_export") is False:
            return False
        return True

    # Everything else routes through the permission axis — INCLUDING
    # self_consumption, which used to short-circuit to False and so could
    # never be granted an explicit may_export. That contradicted the comment
    # above: "self-consumption posture AND permitted to sell" was the one
    # thing this arc existed to make expressible, and it was the one
    # combination still impossible. may_export preserves the legacy meaning
    # for UNSET (self_consumption never sold), so no existing install moves.
    return may_export(m, effective_permissions(m, permissions), bool(global_enabled))
