"""Step-7.5a orchestration helpers (#629): the night lane and night targets.

Extracted from the coordinator's multi-charger orchestration block: the
per-charger kWh-remaining map used for night charging (#193). Pure READ
computation over config + delivered energy — the only side effect is the
log-once inheritance notice (#259) tracked on the coordinator.

(#1530) The night gate lives here too: ``NightLane`` answers "is the
fleet's night charge on this cycle", and this module answers "how much
does each charger still need tonight". The gate used to be read back from
the fleet state name (NIGHT_CHARGING_ACTIVE / TARIFF_WAITING_FOR_CHEAP,
#247), a name made for the screen.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional, TYPE_CHECKING, cast

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from .charging_control import ChargingContext
    from .ev_tariff_planner import NightChargePlan

_LOGGER = logging.getLogger(__name__)


class NightModeVote:
    """(#290) "Does any charger's mode charge at night?", held until the
    new answer has stood for two cycles.

    The raw answer can flip for one cycle during HA-internal races right
    after a config entry update — seen live on PROD 2026-05-29 21:47 UTC as
    ``NIGHT_CHARGING_ACTIVE → NIGHT_DISABLED → NIGHT_CHARGING_ACTIVE``
    right after a slider write. It costs 10 s of response and is asked once
    per 10 s cycle. (#1530) Moved here unchanged from the state machine,
    with the gate it feeds.
    """

    def __init__(self) -> None:
        self._cached: Optional[bool] = None    # the answer given
        self._pending: Optional[bool] = None   # a new answer, not yet given
        self._pending_cycles: int = 0

    def read(self, raw: bool) -> bool:
        """This cycle's answer. Call it once per cycle: each call counts."""
        # First call — commit at once, nothing to hold.
        if self._cached is None:
            self._cached = raw
            self._pending = None
            self._pending_cycles = 0
            return raw

        # Same as the answer given — forget any pending change.
        if raw == self._cached:
            self._pending = None
            self._pending_cycles = 0
            return self._cached

        # A different answer: start, or go on with, the two-cycle wait.
        if raw == self._pending:
            self._pending_cycles += 1
        else:
            self._pending = raw
            self._pending_cycles = 1

        if self._pending_cycles >= 2:
            _LOGGER.info(
                "Night charging enabled state flipped: %s → %s (after 2-cycle debounce)",
                self._cached, raw,
            )
            self._cached = raw
            self._pending = None
            self._pending_cycles = 0

        # Until then the answer given stands.
        return self._cached


def any_mode_charges_at_night(config: dict[str, Any], hass: HomeAssistant) -> bool:
    """The raw answer for ``NightModeVote``: True when any charger's
    ``charge_mode`` charges at night (``solar_plus_cheap`` /
    ``min_plus_solar`` / ``always_max``).

    No chargers configured: nothing to enable (the global
    ``switch.sem_night_charging`` went with #277 Phase C).

    (#634) ``solar_only`` joins the night lane ONLY when its "At least"
    floor is set — the floor is the mode-independent guarantee (floor 0 =
    classic never-grids-at-night). (#679) The rule is the shared
    ``mode_allows_night_charging``, the one the per-charger gate asks.
    """
    from ..consts.ev_charge_modes import mode_allows_night_charging

    chargers = config.get("ev_chargers") or []
    if not chargers:
        return False
    return any(
        mode_allows_night_charging(config, c, hass)
        for c in chargers if isinstance(c, dict)
    )


@dataclass(frozen=True)
class NightLane:
    """(#1530) Is the fleet's night charge on this cycle? An input of the
    charger loop, read once per cycle by ``read_night_lane``.

    While ``open``, each charger gets its night target
    (``build_night_target_map``) and its night plan, and a charger whose
    mode does not charge at night is left out of the loop (the #193 gate,
    with the #740 pass that keeps it stopped). While closed, a charger's
    target is its own remaining "At least", it has no night plan, and the
    *Finish by departure* plan may run by day.

    It is a FLEET fact built from the first charger: ``car_connected`` is
    "a car on any charger", ``target_kwh`` and ``tariff_wait`` are the
    first charger's. So the first charger reaching its target closes the
    lane for every charger. That is how the state machine's name always
    worked; this object says it in the open and changes nothing.

    The fleet state name is said FROM this
    (``ChargingStateMachine.update_state``), never the other way round.
    """

    night: bool = False
    #: a car on any charger SEM can drive
    car_connected: bool = False
    #: some charger's mode charges at night (``NightModeVote``); asked only
    #: at night with a car connected
    mode_charges: bool = False
    #: the first charger's remaining "At least", kWh
    target_kwh: float = 0.0
    #: the first charger's plan waits for a cheap hour (#247)
    tariff_wait: bool = False

    @property
    def target_reached(self) -> bool:
        return self.target_kwh <= 0.1

    @property
    def open(self) -> bool:
        return bool(self.night and self.car_connected and self.mode_charges
                    and not self.target_reached)


def read_night_lane(*, night: bool, context: ChargingContext, vote: NightModeVote,
                    config: dict[str, Any], hass: HomeAssistant) -> NightLane:
    """This cycle's ``NightLane``, from the night clock and the charging
    context. The vote is asked only at night with a car connected, as the
    state machine asked it (#290): each ask counts toward its two cycles.
    """
    if not night:
        return NightLane()
    if not context.ev_connected:
        return NightLane(night=True)
    return NightLane(
        night=True,
        car_connected=True,
        mode_charges=vote.read(any_mode_charges_at_night(config, hass)),
        target_kwh=context.night_target_kwh,
        tariff_wait=bool(context.night_tariff_wait),
    )


def charger_target_type(config: dict[str, Any], cfg: dict[str, Any]) -> str:
    """Which need ``build_night_target_map`` builds for this charger:
    ``soc`` or ``kwh`` (per-charger key, the legacy ``ev_target_mode``,
    then the integration default).

    (#939) Shared with ``_plan_car_full``, whose car-full gate must know
    which of the two needs it stands in front of, so it mirrors this map's
    resolution exactly. (``_calculate_remaining_need`` additionally honours
    an integration-level ``ev_target_mode``; unchanged here.)
    """
    cfg = cfg or {}
    return (cast(str, cfg.get("ev_target_type") or cfg.get("ev_target_mode")
            or (config or {}).get("ev_target_type", "kwh")))


def build_night_target_map(coord: Any, energy: Any) -> Dict[str, float]:
    """Per-charger remaining night-charge need, in kWh (#193/#245/#464).

    - ``soc`` target type: kWh to reach the PER-CHARGER SOC floor (#245
      propagation fix) — not the kWh daily_ev_target.
    - ``kwh`` target type: per-charger daily target − this charger's
      delivered energy, on the display-consistent basis (the ONE accessor,
      #536 + the 2026-07-17 night-idle basis-mismatch fix). A charger with
      no own target inherits the global floor, surfaced once per charger
      (#259; behaviour change deferred to #255).
    """
    out: Dict[str, float] = {}
    ev_chargers_cfg = coord.config.get("ev_chargers", [])
    charger_cfg_by_id: Dict[str, Any] = {c.get("id"): c for c in ev_chargers_cfg}

    for cid in coord._ev_devices:
        cfg = charger_cfg_by_id.get(cid, {})
        ttype = charger_target_type(coord.config, cfg)
        if ttype == "soc":
            per_soc = coord._resolve_charger_soc(cid, cfg)
            out[cid] = coord._calculate_remaining_need(
                energy, per_soc, cfg, bound="min",
            )
        else:
            target = night_kwh_target(coord.config, cfg)
            if cfg.get("daily_ev_target") is None:
                if cid not in coord._night_global_fallback_logged:
                    _LOGGER.info(
                        "Charger %s has no per-charger night target; "
                        "inheriting global %.1f kWh", cid, target,
                    )
                    coord._night_global_fallback_logged.add(cid)
            daily = coord._charger_daily_kwh(cid, energy)
            out[cid] = max(0, target - daily)
    return out


def night_kwh_target(config: dict[str, Any], cfg: dict[str, Any]) -> Any:
    """A kWh-target charger's night target: its own, else the main
    settings' (#259), else 10 kWh. Read by ``build_night_target_map`` and by
    the plan's ask signature (``night_need_term``)."""
    cfg = cfg or {}
    target = cfg.get("daily_ev_target")
    if target is None:
        target = (config or {}).get("daily_ev_target", 10)
    return target


def night_need_term(coord: Any, cid: str, cfg: dict[str, Any]) -> tuple[Any, ...]:
    """(#1509) The plan's ask-signature term for this charger's night need:
    the inputs of ``build_night_target_map`` that a delivery does not
    explain, read by the same readers.

    * ``kwh`` target: the target (own, else the main settings').
    * ``soc`` target: the % target, the pack size, and whether the need
      comes from a level at all — the need's own test (``_soc_need``: no
      reading and no measured ceiling). With no level the need is the whole
      pack (``_calculate_remaining_need``), so the first reading changes
      the ask: on 23.12.2026 a car asleep since a
      restart read nothing all day, the plan was made for its 79 kWh pack
      and did not cover it, and when the car woke and said 1.6 kWh at
      17:12 nothing made the plan again — it charged on at the dear rate.

    The level itself is left out: it rises while the car charges, and that
    is the plan working (as a running load's shrinking deficit). A blink
    after a reading does not move the term either: this plug-in's reading
    leaves a measured ceiling until the unplug (#939 restamped on every
    blink). A level that goes dark is not news (``demand_signature_changed``):
    after a restart the plan made on a real level stands while the car
    sleeps.
    """
    cfg = cfg or {}
    ttype = charger_target_type(coord.config, cfg)
    if ttype == "soc":
        need, capacity, target = coord._soc_need(
            cfg, coord._resolve_charger_soc(cid, cfg), "min")
        # the need's own whole-pack test, not "a sensor reads now"
        level = need.effective_kwh is not None
        return ("ev_need", cid, "soc", round(float(target), 1),
                round(float(capacity or 0.0), 1), level)
    return ("ev_need", cid, "kwh",
            round(float(night_kwh_target(coord.config, cfg) or 0.0), 1))


def resolve_night_effective_state(base_state: str, charging_state: str, pc_target: float, plan: NightChargePlan | None,
                                  night_active_state: str, tariff_wait_state: str,
                                  target_reached_state: str) -> str:
    """(#629 slice 3) The per-charger NIGHT effective-state tri-state, pure.

    Given the off-override-adjusted ``base_state``: outside the two night
    states it passes through unchanged. Inside them: a met target (< 0.1 kWh)
    is NIGHT_TARGET_REACHED; otherwise the plan's tariff-wait flag picks
    TARIFF_WAITING_FOR_CHEAP vs NIGHT_CHARGING_ACTIVE (#247). The state
    enums are passed in so this module stays import-light."""
    if charging_state not in (night_active_state, tariff_wait_state):
        return base_state
    if pc_target is None or pc_target <= 0.1:
        return target_reached_state
    if plan is not None and plan.should_wait_for_cheap:
        return tariff_wait_state
    return night_active_state


def night_state_after_decision(state: str, *, mode: str, charging: bool, skipped: bool) -> str:
    """(#1402) The night state, said again from what the decision does.

    ``resolve_night_effective_state`` picks the night state from the saved
    mode's night plan, before ``decide()`` runs. Two things act without
    that plan, so the state follows them, not the plan:

    * ``always_max`` ignores the plan, whether it is the saved mode or the
      mode a one-off "Start now" gives ``decide()``
      (``plan_override.charger_mode_for``). While it charges, the state is
      NIGHT_CHARGING_ACTIVE — not "waiting for cheap", "target reached" or
      "disabled" while SEM sends the full current.
    * A one-off "Skip tonight" stops what the plan would charge. While it
      holds and the charger does not charge, a state that promises a charge
      tonight reads NIGHT_DISABLED.

    ``mode`` is the mode ``decide()`` ran with; ``charging`` is the final
    decision's intent (after the override, the stability layer and the
    safety gate). A day state passes through: the caller derives it from
    the decision already. Every other night state passes through too."""
    from ..consts.states import NIGHT_STATES, ChargingState as CS

    if state not in NIGHT_STATES:
        return state
    if charging and mode == "always_max":
        return CS.NIGHT_CHARGING_ACTIVE
    if skipped and not charging and state in (
            CS.NIGHT_CHARGING_ACTIVE,
            CS.TARIFF_WAITING_FOR_CHEAP,
            CS.NIGHT_WAITING_FOR_WINDOW):
        return CS.NIGHT_DISABLED
    return state


def resolve_per_charger_mode(coord: Any, cid: str, charger_cfg: dict[str, Any]) -> Any:
    """(#629 slice 4) Per-charger effective mode + the mismatch diagnostic.

    ``_effective_charge_mode_for`` corrects the primary-only mode for THIS
    charger (an OFF primary must not bleed its terminate into siblings).
    The warning fires only when an explicitly-set mode disagrees with the
    resolution — ``raw_mode = None`` is the legitimate default fallback."""
    per_mode = coord._effective_charge_mode_for(charger_cfg)
    raw_mode = charger_cfg.get("charge_mode") if isinstance(charger_cfg, dict) else None
    if raw_mode is not None and raw_mode != per_mode:
        _LOGGER.warning(
            "per-charger mode mismatch: cid=%s raw_cfg=%r per_mode=%r",
            cid, raw_mode, per_mode,
        )
    return per_mode
