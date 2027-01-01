"""Build a :class:`ChargerView` from the coordinator's per-cycle data.

The bridge between the existing fleet-primary data model and the new
per-charger-primary architecture (Steps 1-4). Lives standalone so the
coordinator imports a single function and the construction details
stay together.

Step 6 will invert the data model so the coordinator HAS the
per-charger primaries natively; until then this module is the seam.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Optional

from .charger_types import (
    assist_min_surplus_w,
    ChargerEnergy,
    ChargerPower,
    ChargerView,
    FleetContext,
    FleetCycleState,
)
from .ev_availability import (
    charger_power_known, charger_power_raw_w, charger_state, has_plug_sensor,
)
from .home_battery_size import saved_home_size
from .own_step import house_without_own_step_w  # (#1580)
from .plan_verdict import NO_OPINION, PlanVerdict

if TYPE_CHECKING:  # pragma: no cover — type-only
    pass



def _battery_may_assist_ev(config: Mapping[str, Any] | dict[str, Any], charger_cfg: Mapping[str, Any] | dict[str, Any] | None = None) -> bool:
    """(#778/#885/#1381/#1440) May the house battery help THIS charger's car?

    ONE reader: the charger's own battery switch (``battery_help_of`` — the
    stored strategy for the four sun modes, the remembered switch for Now
    and Off, and a per-charger "never" ``ev_battery_may_assist: False``
    always off). Until #1440 this read only the legacy key, which reads
    yes when unset, so the switch on the card was not part of the answer:
    the thin-sun rule always concluded "the battery pays" and waited.
    ``battery_mode: off`` still means SEM is hands-off the battery
    entirely, so no car gets it then.
    """
    from ..consts.ev_charge_modes import battery_help_of
    mode = str(config.get("battery_mode") or "auto").lower()
    if mode == "off":
        return False
    if isinstance(charger_cfg, Mapping):
        return bool(battery_help_of(charger_cfg))
    return True


def _battery_boost_allowed(config: Mapping[str, Any] | dict[str, Any], charger_cfg: Mapping[str, Any] | dict[str, Any] | None = None) -> bool:
    """(#1025/#1440) May the user's one-off battery boost feed this car?

    A boost is an explicit command ("into the car down to N %"), so it is
    refused only by the per-charger "never" (``ev_battery_may_assist:
    False``) and by ``battery_mode: off`` — not by the battery switch,
    which governs what SEM does on its own.
    """
    mode = str(config.get("battery_mode") or "auto").lower()
    if mode == "off":
        return False
    if isinstance(charger_cfg, Mapping):
        per_charger = charger_cfg.get("ev_battery_may_assist")
        if per_charger is not None:
            return bool(per_charger)
    return True


def build_charger_view(
    fleet_state: FleetCycleState,
    *,
    charger_id: str,
    charger_cfg: Mapping[str, Any],
    mode: str,
    daily_ev_kwh: float,
    target_kwh: Optional[float] = None,
    target_soc: Optional[float] = None,
    deadline_amps: int = 0,
    top_up_amps: int = 0,
    departure_floor: bool = False,
    plan: PlanVerdict = NO_OPINION,
    solar_committed_w: float = 0.0,
    assist_committed_w: float = 0.0,
    peak_committed_w: float = 0.0,
    night_deliverable_kwh: float = float("inf"),
    soc_ceiling_reached: bool = False,
    ev_priority: int = 999,
    hardware_max_a: Optional[float] = None,
    wpa_table: Optional[Mapping[int, float]] = None,
    redirect_allowed: bool = True,
    active_phases: Optional[int] = None,
    thin_sun: Any = None,
) -> ChargerView:
    """Construct a ChargerView from a per-cycle FleetCycleState +
    per-charger overrides.

    The :class:`FleetCycleState` is the single source of truth for
    fleet-level inputs (power readings, SOC thresholds, is_night,
    tariff_level, forecast_remaining_kwh). Every ``decide()`` for
    every charger in the same cycle sees the SAME ``fleet_state`` —
    eliminating the post-#358 plumbing-asymmetry class where some
    callers passed ``tariff_level`` / ``forecast_remaining_kwh`` /
    night-plan signals and others didn't.

    Per-charger fields stay as direct kwargs because they LEGITIMATELY
    vary across chargers in the same cycle:

      * ``target_kwh`` / ``target_soc`` — per-charger remaining need
      * ``deadline_amps`` — per-charger night-plan floor (#246)
      * ``plan`` — the planning layer's verdict for this charger (#638)
      * ``solar_committed_w`` — solar already claimed by
        higher-priority chargers in the cascade

    Args:
        fleet_state: The cycle's fleet inputs. Built ONCE per cycle
            by ``coordinator._build_fleet_cycle_state``.
        charger_id: The charger's id (matches ``ev_chargers[i]["id"]``).
        charger_cfg: The per-charger config dict.
        mode: Resolved per-charger charge mode (from
            ``effective_charge_mode_for``).
        daily_ev_kwh: Per-charger calendar-reset kWh today.
        target_kwh: Per-charger remaining-to-Min kWh, or None.
        target_soc: Per-charger SOC target, or None.
        deadline_amps: Pre-computed deadline floor amps (#246), or 0.
        plan: The planning layer's verdict for this charger this
            cycle (#638) — a hold placed by the energy planner (or
            the #247 tariff planner, which speaks through the same
            type). Defaults to no opinion, meaning "behave as though no
            planner exists".
        peak_committed_w: Watts higher-priority chargers have already
            claimed against this 15-minute peak slot (#864).
        assist_committed_w: Battery assist already committed this cycle —
            higher-priority chargers' draws plus any pack watts
            reserved for Tier-1 loads that outrank this charger
            in the one device list (#885).
        solar_committed_w: Solar already committed to higher-priority
            chargers in this cycle.

    Returns:
        An immutable :class:`ChargerView` for ``decide()``.
    """
    power_reading = fleet_state.power
    config = fleet_state.config

    # Per-charger power slice. ``ev_power_per_charger`` is populated by
    # ``_read_ev_fleet_power`` for every charger that has its own power sensor
    # — single-charger installs included (#642 removed the old ``len > 1``
    # split). It is empty only when no charger carries a nested sensor; then
    # the fleet ``ev_power`` IS this charger's draw, in watts. Without this
    # fallback ``this_charger_w`` was always 0 on such setups, so
    # ``actual_charging`` never saw the car drawing and the start escalation
    # never settled (#536).
    ev_power_per_charger = getattr(power_reading, "ev_power_per_charger", None) or {}
    if charger_id in ev_power_per_charger:
        this_charger_w = float(ev_power_per_charger[charger_id])
    else:
        # FLEET-READ: single-charger fallback — the fleet sum is this one
        # charger's draw (W). Multi-charger always has a per-charger entry above.
        this_charger_w = float(getattr(power_reading, "ev_power", 0.0) or 0.0)

    # Per-charger connected / charging state: this charger's own sensor
    # first. Without one, the fleet flag is its own only when it is the
    # one charger; in a fleet the flag is true when ANY charger has a car
    # or charges, so a charger with no sensor answers from its own draw
    # (#1150) — its car is then unknown at rest (#1153, below).
    connected = charger_state(charger_id, power_reading, config, "connected")
    charging = charger_state(charger_id, power_reading, config, "charging")

    # (#1153) A charger with no plug sensor shows a car only while it
    # draws (the physics defence); once the draw stops its "not
    # connected" is no answer. Unknown is not gone: decide, the
    # stability layer and the reconciler read ``car_absent``.
    plug_known = connected or has_plug_sensor(charger_cfg, config)

    cp = ChargerPower(
        charger_id=charger_id,
        power_w=this_charger_w,
        connected=connected,
        charging=charging,
        plug_known=plug_known,
        # (#1422) a dark sensor's 0 W is no reading: the reconciler must
        # not take it for a stopped charger
        power_known=charger_power_known(charger_id, power_reading),
        # (#1425) the read the median has not followed yet
        power_raw_w=charger_power_raw_w(charger_id, power_reading),
        # (#1580) SEM's own step the meter shows and the reading not yet
        own_step_w=float((getattr(fleet_state, "own_step_w", None) or {})
                         .get(charger_id, 0.0) or 0.0),
    )

    ce = ChargerEnergy(charger_id=charger_id, day_kwh=daily_ev_kwh)

    # FleetContext — derived ENTIRELY from fleet_state. The ONLY
    # per-call variable is ``solar_committed_w`` (carries the
    # priority cascade state from higher-priority chargers).
    #
    # Adding a new fleet input is a ONE-PLACE change: add the field
    # to FleetCycleState (in charger_types.py) + read it here. The
    # AST lint at ``tests/test_fleet_state_completeness.py`` fails
    # CI if any ``build_charger_view`` call site bypasses this state
    # and passes a fleet-level kwarg directly.
    fleet = FleetContext(
        solar_w=float(getattr(power_reading, "solar_power", 0.0) or 0.0),
        # (#818) Derived here, like every other fleet input, from the
        # unchanged PowerReadings: did any steering input read as the
        # 0.0 fallback this cycle? Consumed by ChargeStability, which
        # holds the committed command rather than steering blind.
        inputs_degraded=bool(getattr(power_reading, "inputs_degraded", False)),
        dark_inputs=tuple(getattr(power_reading, "dark_inputs", ()) or ()),
        # (#1080) the closed-meter grant rides the same one-place
        # thread as every other fleet input.
        curtailment_grant_w=float(
            getattr(fleet_state, "curtailment_grant_w", 0.0) or 0.0,
        ),
        # (arc #921) the sink verdicts ride the same one-place thread.
        sink_verdicts=dict(getattr(fleet_state, "sink_verdicts", None) or {}),
        # (#955) the house's meter limit rides the same one-place thread
        export_command=getattr(fleet_state, "export_command", None),
        export_guard_enabled=bool(getattr(fleet_state, "export_guard_enabled", False)),
        ev_morning_window_open=bool(getattr(fleet_state, "morning_window_open", False)),
        # (#1025) the battery boost rides the same one-place thread
        boost_charger_id=getattr(fleet_state, "boost_charger_id", None),
        boost_floor_soc=getattr(fleet_state, "boost_floor_soc", None),
        # (#1580) the house without the cars' own steps their readings trail
        home_w=house_without_own_step_w(
            float(getattr(power_reading, "home_consumption_power", 0.0) or 0.0),
            getattr(fleet_state, "house_own_step_w", 0.0)),
        battery_charge_w=float(getattr(power_reading, "battery_charge_power", 0.0) or 0.0),
        battery_discharge_w=float(getattr(power_reading, "battery_discharge_power", 0.0) or 0.0),
        battery_soc=float(getattr(power_reading, "battery_soc", 0.0) or 0.0),
        # (#875) a never-read SOC is not a 0 % pack.
        battery_soc_known=bool(getattr(power_reading, "battery_soc_known", True)),
        grid_import_w=float(getattr(power_reading, "grid_import_power", 0.0) or 0.0),
        grid_export_w=float(getattr(power_reading, "grid_export_power", 0.0) or 0.0),
        # (#660/#1003) a balance that did not close is not a house reading.
        home_residual_clamped_w=float(
            getattr(power_reading, "home_residual_clamped_w", 0.0) or 0.0),
        # (#906) unread is not zero — the guard needs to know.
        grid_import_known=not bool(
            getattr(power_reading, "grid_power_unavailable", False)),
        is_night=fleet_state.is_night,
        # (#1417) a charger on its own tariff reads its own level
        tariff_level=(getattr(fleet_state, "charger_tariff_levels", None) or {}).get(
            str(charger_id), fleet_state.tariff_level),
        # (#747) the peak posture rides the one-place thread.
        peak_state=getattr(fleet_state, "peak_state", "normal"),
        # (#864) so does the slot-budget allowance.
        peak_slot_allowed_w=getattr(fleet_state, "peak_slot_allowed_w", None),
        # (#1069) SEM's own forced battery charge yields to the car.
        battery_forced_grid_w=float(
            getattr(fleet_state, "battery_forced_grid_w", 0.0) or 0.0),
        # (#864/#885) what higher-priority chargers already claimed this
        # cycle — PER-CHARGER, like its two siblings above. It rode the
        # frozen ``fleet_state`` until #885: that object is built once,
        # BEFORE the loop resets the accumulator and runs, so every charger
        # read the same stale total and the cascade the peak guard depends
        # on never happened. Two chargers connecting in the same cycle each
        # saw 0 committed and both claimed the whole slot; a SOLO charger
        # read its own previous commitment as a rival's and either floored
        # itself or oscillated. ``test_874_peak_guard_is_fleet_wide``
        # hand-injects this value into the view, so it proved the clamp
        # correct and could not see that nothing produced its input.
        peak_committed_w=float(peak_committed_w),
        auto_start_soc=float(config.get("battery_auto_start_soc", 90)),
        buffer_soc=float(config.get("battery_buffer_soc", 70)),
        priority_soc=float(config.get("battery_priority_soc", 30)),
        battery_capacity_kwh=float(saved_home_size(config, 15)),
        # (#1601) the battery's need for sun counts up to where it stops
        battery_sun_top_pct=float(
            getattr(fleet_state, "battery_sun_top_pct", 100.0) or 100.0),
        battery_assist_max_power_w=float(config.get(
            "battery_assist_max_power",
            config.get("super_charger_power", 4500),
        )),
        battery_assist_min_surplus_w=assist_min_surplus_w(config, role="ev"),
        battery_may_assist_ev=_battery_may_assist_ev(config, charger_cfg),
        battery_spendable_kwh=float(
            getattr(fleet_state, "battery_spendable_kwh", 0.0) or 0.0),
        # (#878) NOT coerced to a float with a 0.0 fallback like its
        # neighbour: None here means "no budget computed", and 0.0 would be
        # read as a floor of zero — the one reading that licenses draining
        # the pack to empty. It stays None all the way to the formula.
        dynamic_floor_pct=getattr(fleet_state, "dynamic_floor_pct", None),
        # (#878) what higher-priority chargers already took from the pack
        # (#885) PER-CHARGER, like ``solar_committed_w`` beside it — not
        # read off ``fleet_state``. That state is built ONCE per cycle
        # (frozen, before the loop), so every charger saw the same number
        # and the running total could never cascade from one charger to
        # the next: the netting was there but inert. The loop threads the
        # live accumulator (plus what higher-ranked Tier-1 loads have
        # reserved) through here instead.
        assist_committed_w=float(assist_committed_w),
        forecast_spending_enabled=bool(
            config.get("forecast_spending_enabled", False)),
        solar_committed_w=float(solar_committed_w),
        forecast_remaining_kwh=fleet_state.forecast_remaining_kwh,
        # The user's "Minimum Solar Power" slider (number entity key
        # ``minimum_solar_power``) — the floor below which solar_only won't
        # charge and the deep-deficit guard treats solar as "none". The
        # fallback matches the seeded default (DEFAULT_MIN_SOLAR_POWER =
        # 1000 W) so a legacy config missing the key gates the same as a
        # fresh install — fixes the old 200-vs-1000 inconsistency where a
        # keyless config silently used 200 W.
        min_solar_w=float(
            config.get("minimum_solar_power", 1000)
        ),
        # #576 — the one priority list: the battery's slot + command state
        # (fleet-level; one home battery). The per-charger ``ev_priority``
        # is compared against ``battery_priority`` in decide's reclaim gate.
        battery_priority=fleet_state.battery_priority,
        battery_commanded=fleet_state.battery_commanded,
    )

    # A working copy of the per-charger config, filled in below with the
    # hardware keys the entry does not carry (#678).
    #
    # (#638) This dict used to smuggle the planner's verdict too, as
    # ``_tariff_wait`` — "avoids extending the ChargerView signature with
    # an opaque kwarg", said the comment that lived here. The opacity was
    # the problem: an untyped key is invisible to a reader of ``decide()``,
    # so two of the three night modes never consulted it. It is a typed
    # ``plan`` field on the view now.
    cfg_resolved = dict(charger_cfg) if isinstance(charger_cfg, dict) else {}

    # #678 — fill the hardware keys the per-charger dict does not carry.
    #
    # ``decide()`` reads all four of these off ``view.config``, i.e. the
    # raw ``ev_chargers[i]`` entry. Nothing writes ``ev_max_current`` or
    # ``ev_voltage`` into that entry — there is no config-flow field for
    # either, and ``__init__._SEED_KEYS`` covers only ``ev_min_current``
    # and ``ev_phases``, and only for entries migrated from schema v3.
    # A fresh install carries NONE of them, so decide fell back to its
    # own literals: 32 A, 230 V, 6 A, 3 phases. Verified live on HA-TEST
    # — all four read as None on a normally-installed entry, top-level
    # config included.
    #
    # The adapters clamp before the write (``min(amps, max_current_a)``),
    # so no over-current ever reached hardware — which is exactly why
    # this stayed invisible. What it DID do is over-credit the priority
    # cascade: a 16 A charger commanded at 32 claims 22 kW of solar it
    # cannot draw, and the difference is taken off what the next charger
    # in the list is allowed to see.
    # (#1069) ``peak_hysteresis`` is a house setting the peak slot clamp
    # reads for the restart margin; no charger entry carries it.
    for _key in ("ev_max_current", "ev_min_current", "ev_phases", "ev_voltage",
                 "peak_hysteresis"):
        if cfg_resolved.get(_key) is None:
            _fleet_val = config.get(_key)
            if _fleet_val is not None:
                cfg_resolved[_key] = _fleet_val

    # (#1412) A charger that changes phases has no fixed phase count: the
    # count SEM set, or measured, is the one this cycle's amps run on.
    # ``decide()`` priced the minimum current at the configured count, so
    # after a switch to one phase it still asked the sun for 4140 W to
    # start a 1380 W charge. Unknown (None) keeps the configured count.
    if (active_phases in (1, 3)
            and cfg_resolved.get("ev_phase_switching_enabled", False)):
        cfg_resolved["ev_phases"] = int(active_phases)

    # ``hardware_max_a`` is the adapter's ``max_current_a`` — the SAME
    # value the adapter clamps every command to, and the only ceiling
    # that is true regardless of whether anyone filled in a config key.
    # For an entity-controlled charger it already folds in the control
    # number's own max (``devices.base.effective_max_current``, #536).
    #
    # Take the MINIMUM of it and any configured value: a config key can
    # ask for less than the hardware allows (a user throttling a shared
    # supply), never for more. Deciding above the clamp is precisely the
    # drift that over-credits the cascade — same principle as #627's
    # ``can_stop_charging``, where the probe ends at the predicate the
    # action dispatches on so the two cannot disagree.
    if hardware_max_a is not None:
        try:
            _hw = float(hardware_max_a)
        except (TypeError, ValueError):
            _hw = None
        if _hw is not None and _hw > 0:
            _cfg_max = cfg_resolved.get("ev_max_current")
            try:
                if _cfg_max is not None and float(_cfg_max) > _hw:
                    # (#1376) The charger's own limit is lower than what
                    # was asked of it: keep the asked number, so the
                    # reason can say who holds the line (the entity's max
                    # may be a placeholder: the text only asks to check).
                    cfg_resolved["hardware_limited_from_a"] = int(float(_cfg_max))
                _hw = min(_hw, float(_cfg_max)) if _cfg_max is not None else _hw
            except (TypeError, ValueError):
                pass
            cfg_resolved["ev_max_current"] = int(_hw)

    return ChargerView(
        power=cp,
        energy=ce,
        mode=mode,
        config=cfg_resolved,
        fleet=fleet,
        plan=plan,
        target_kwh=target_kwh,
        target_soc=target_soc,
        deadline_amps=deadline_amps,
        top_up_amps=top_up_amps,
        departure_floor=bool(departure_floor),
        night_deliverable_kwh=night_deliverable_kwh,
        soc_ceiling_reached=soc_ceiling_reached,
        ev_priority=ev_priority,
        wpa_table=dict(wpa_table or {}),
        redirect_allowed=bool(redirect_allowed),
        # (#1411) None = not evaluated: the view's own default says no
        **({} if thin_sun is None else {"thin_sun": thin_sun}),
    )
