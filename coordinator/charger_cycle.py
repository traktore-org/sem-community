"""Charger work of the cycle: the charging context, the per-charger
intelligence and the per-charger session loop.

Moved out of ``coordinator.py`` as a pure move (#1462, #1463): the method
bodies are unchanged except that every name they used from
``coordinator.py``'s module namespace is read as ``_c.<name>``. That keeps
each lookup going through coordinator.py at call time, exactly as before.
Every per-charger read still names its charger (``docs/MULTI_CHARGER.md``).
Names coordinator.py no longer uses itself are imported here.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, cast, Any
from collections.abc import Mapping

from . import coordinator as _c
from .charger_types import assist_min_surplus_w
from .charging_control import ChargingContext
from .ev_availability import operational_night_target
from .ev_night_targets import NightLane, NightModeVote, night_needs, read_night_lane

if TYPE_CHECKING:  # annotations only (strings under __future__)
    from typing import Dict, Optional

    from .types import EVIntelligenceData, PowerReadings, PowerFlows, EnergyTotals
    from .coordinator_host import CoordinatorHost as _TypedHost
else:
    _TypedHost = object


class ChargerCycleMixin(_TypedHost):
    """The charger half of the cycle; mixed into ``SEMCoordinator``."""

    def _track_charger_sessions(self, power: PowerReadings, book_flows: PowerFlows) -> None:
        """Step 4.5: each charger's session — energy, cost, source and its
        record (#112, #1024). (#1462) One charger at a time, with THAT
        charger's device, session and plug state passed in; nothing on the
        host or on the shared ``power`` reading is swapped. A cycle with no
        charger devices tracks the host's one session."""
        if self._ev_devices:
            # Collect per-charger power to proportionally attribute flows (#15)
            charger_powers: Dict[str, float] = {}
            for cid, ev_dev in self._ev_devices.items():
                # (#643) canonical smoothed per-charger read — the raw
                # entity blips to 0 mid-charge on UDP-polled chargers.
                charger_powers[cid] = self._charger_power_w(cid, power, ev_dev)
            total_charger_power = sum(charger_powers.values())

            for cid, ev_dev in self._ev_devices.items():
                if cid not in self._session_data_per_charger:
                    self._session_data_per_charger[cid] = _c.SessionData()
                if cid not in self._last_ev_connected_per_charger:
                    self._last_ev_connected_per_charger[cid] = False
                # #351 M3 — prefer the flow_calculator's native
                # priority-correct per-charger attribution
                # (``book_flows.per_charger[cid]``) when populated.
                # Higher-priority chargers got first claim on solar
                # there; this re-proportionalisation by power share
                # would otherwise mix the priority signal back out.
                # Falls back to the proportional split when
                # per_charger isn't populated (single-charger or
                # missing per-charger power data).
                pc_flows = (book_flows.per_charger or {}).get(cid)
                if pc_flows is not None:
                    from .types import PowerFlows as _PF
                    charger_flows = _PF(
                        solar_to_ev=pc_flows.solar_to_ev,
                        grid_to_ev=pc_flows.grid_to_ev,
                        battery_to_ev=pc_flows.battery_to_ev,
                        solar_to_home=book_flows.solar_to_home,
                        solar_to_battery=book_flows.solar_to_battery,
                        solar_to_grid=book_flows.solar_to_grid,
                        grid_to_home=book_flows.grid_to_home,
                        grid_to_battery=book_flows.grid_to_battery,
                        battery_to_home=book_flows.battery_to_home,
                    )
                elif total_charger_power > 0:
                    # Legacy fallback — fraction of fleet (pre-Step 5
                    # behaviour, kept for single-charger installs and
                    # cases where per_charger wasn't populated).
                    frac = charger_powers[cid] / total_charger_power
                    from .types import PowerFlows as _PF
                    charger_flows = _PF(
                        solar_to_ev=book_flows.solar_to_ev * frac,
                        grid_to_ev=book_flows.grid_to_ev * frac,
                        battery_to_ev=book_flows.battery_to_ev * frac,
                        solar_to_home=book_flows.solar_to_home,
                        solar_to_battery=book_flows.solar_to_battery,
                        solar_to_grid=book_flows.solar_to_grid,
                        grid_to_home=book_flows.grid_to_home,
                        grid_to_battery=book_flows.grid_to_battery,
                        battery_to_home=book_flows.battery_to_home,
                    )
                else:
                    charger_flows = book_flows
                # (#1462) No swap: THIS charger's device, session, last
                # plug state and plug answer are passed in, and what comes
                # back is stored. The host's fields and the shared
                # ``power`` flags are never overwritten, so nothing can be
                # left behind if a step raises. (#1405) No car level is set
                # here: nothing in session tracking reads one.
                ev_chargers_cfg = self.config.get("ev_chargers", [])
                charger_cfg: dict[str, Any]
                charger_cfg = next((c for c in ev_chargers_cfg if c.get("id") == cid), {})
                # (#846) the device's way back to the coordinator, so the
                # adapter's amps↔watts conversions can consult the
                # measured-W/A learner and the phase BELIEF.
                try:
                    ev_dev._coordinator = self
                except Exception:  # noqa: BLE001
                    pass
                # Per-charger plug state (#193, #351 M7, #638, #1150): the
                # reader's per-charger answer, CONFIRMED for this cycle by
                # ``_confirm_ev_connection`` — not the fleet OR, so the
                # session end fires on THIS charger's unplug while another
                # car stays connected, and a charger with no plug sensor
                # answers from its own draw.
                from .ev_availability import charger_state, has_plug_sensor
                connected_this_cid = charger_state(
                    cid, power, self.config, "connected")
                was_connected_this_cid = self._last_ev_connected_per_charger[cid]
                # (#1153) a sensor-less charger's "no car" is no unplug
                sess, now_connected = self._update_session_tracking(
                    power, charger_flows,
                    plug_known=(bool(connected_this_cid)
                                or has_plug_sensor(charger_cfg, self.config)),
                    dev=ev_dev,
                    session=self._session_data_per_charger[cid],
                    last_connected=was_connected_this_cid,
                    connected=connected_this_cid,
                )
                self._session_data_per_charger[cid] = sess
                self._last_ev_connected_per_charger[cid] = now_connected
                self._reset_per_charger_estimate_state(
                    cid, was_connected_this_cid, now_connected=now_connected)
            # Primary charger session = first charger's session
            primary_id = next(iter(self._ev_devices))
            self._session_data = self._session_data_per_charger.get(
                primary_id, self._session_data
            )
            self._last_ev_connected = self._last_ev_connected_per_charger.get(
                primary_id, self._last_ev_connected
            )
        else:
            self._update_session_tracking(power, book_flows)

    def _build_charging_context(
        self,
        power: PowerReadings,
        energy: Any,
    ) -> ChargingContext:
        """Build charging context for state machine.

        Assembles all inputs the state machine needs: battery flags, EV
        budget, charging strategy (from SOC zones), and night-specific
        fields (NT period, night end time, EV max power, forecast-adjusted
        night target). Computes the canonical EV budget once via
        ``flow_calculator.calculate_canonical_ev_budget`` and caches it
        on ``self._cycle_ev_budget`` so the actuator can read the
        same value on the same cycle (#282 Phase B/D unification).

        Args:
            power: Current sensor readings.
            energy: Daily/monthly energy totals.

        Returns:
            Populated ChargingContext for state machine decision.
        """
        # Calculate charging-related flags.
        # Note: `battery_priority_soc` was previously read here with default 80,
        # while `_calculate_charging_strategy` (above) reads it with default 30.
        # Same key, two semantics — see #98. The 4-zone strategy meaning is
        # canonical: SOC below this = "all solar to battery, EV blocked".
        # The legacy "needs priority" check is just a safety gate and works
        # correctly with the 30 default too (it just unblocks earlier).
        # ``battery_minimum_soc`` retired (misleading "hard stop" — never
        # gated discharge). The legacy ``battery_too_low`` safety flag now
        # references the canonical zone floor ``battery_priority_soc``
        # (this whole legacy state-machine feed is removed in the legacy
        # retirement; the repoint keeps it sane until then).
        battery_priority_soc = self.config.get("battery_priority_soc", 30)

        # (#875/#1284) a SOC never read is no level: not low, no priority
        _soc_low = (bool(getattr(power, "battery_soc_known", True))
                    and power.battery_soc < battery_priority_soc)
        battery_too_low = _soc_low
        battery_needs_priority = _soc_low
        # Ceiling (Max, default full) gates the surplus stop; floor (Min) drives
        # night top-up (#245). Resolve the (primary) charger's config so the base
        # context honors the PER-CHARGER targets, not just global. One car per
        # charger; the multi-charger loop still overrides per charger downstream.
        # #351 M9 — capture the cycle SOC into a local before the two
        # calls so both reads see the same value (mirrors the
        # per-charger-loop fix above).
        _primary_cfg = self._primary_charger_cfg()
        # (#1405) the first charger's own car level, never another car's
        cycle_soc_local = self._own_vehicle_soc(self.primary_charger_id())
        remaining = self._calculate_remaining_need(
            energy, cycle_soc_local, _primary_cfg, bound="max"
        )
        remaining_floor = self._calculate_remaining_need(
            energy, cycle_soc_local, _primary_cfg, bound="min"
        )
        # "daily_target_reached" here means the surplus CEILING (Max) is reached.
        daily_target_reached = remaining <= 0.1

        # Surplus stops at the Max ceiling (#245). Max defaults to full, so by
        # default this is only true at car-full — i.e. surplus charges freely.
        # (The ev_limit_surplus switch from #235 was folded into Max.)
        soc_limit_active = daily_target_reached

        # Calculate excess solar
        excess_solar = power.solar_power - power.home_consumption_power - power.battery_charge_power

        # Build the FleetCycleState — the single source of truth for
        # fleet inputs this cycle. Both the primary view (built below)
        # and the multi-charger loop downstream derive their views
        # from this SAME state object. Eliminates the post-#358
        # plumbing-asymmetry class: any new fleet input lands as a
        # field on FleetCycleState and is automatically visible to
        # every charger's decide() in this cycle.
        self._tick_battery_boost(power)   # (#1025) before the fleet state
        fleet_state = self._build_fleet_cycle_state(power, energy)
        self._cycle_fleet_state = fleet_state
        forecast_remaining = fleet_state.forecast_remaining_kwh

        battery_capacity = self.battery_capacity_kwh

        # Compute the night plan BEFORE the primary view so its
        # deadline_amps + should_wait_for_cheap (tariff_wait) flow
        # into the primary charger's ``decide()`` call. Pre-this
        # commit the night plan was computed at the END of
        # ``_build_charging_context``, after ``decide()`` had
        # already run — so the primary charger never saw the
        # tariff wait flag and ``SolarPlusCheapMode`` could only
        # take the non-wait branch. Multi-charger loop downstream
        # already had access via the cached ChargingContext; this
        # brings the primary to parity.
        night_target = operational_night_target(self._ev_devices, remaining_floor)
        night_plan = None
        deadline_amps = 0
        deadline_active = False
        tariff_wait = False
        deadline_reachable = True
        # (#1308) *Finish by departure*: the one plan made by day, in the
        # gap after the night end.
        _gap = (not self.time_manager.is_night_mode()
                and self._departure_gap_for(_primary_cfg))
        if (self.time_manager.is_night_mode() or _gap) and night_target > 0.1:
            night_plan = self._compute_night_plan(
                _primary_cfg, night_target, energy, night_over=_gap)
            # (#638 G4) the joint-plan overlay for the PRIMARY charger —
            # the same overlay the multi-charger loop applies to every
            # charger it visits. The primary's plan is computed HERE, at a
            # second site, so skipping it would actuate every charger
            # except the one a single-charger install actually has (the
            # per-charger-vs-primary parity class, #683/#684).
            try:
                from .energy_plan_actuation import apply_ev_overlay
                from .ev_phases import running_phases as _running_phases
                _pcid = _primary_cfg.get("id") or "ev_charger"
                _gate = self._energy_plan_gate(f"ev:{_pcid}")
                # Same measured W/A the demand was packed with (see the
                # multi-charger site) — plan and floor share one power model.
                _wpa = self._ev_watts_per_amp(_pcid, _primary_cfg, power)
                # (#1415) the same helper as the per-charger site: it reads
                # every flag off this plan and writes the result back.
                apply_ev_overlay(
                    night_plan, _gate,
                    remaining_kwh=night_target,
                    watts_per_amp=_wpa,
                    wpa_table=self._wpa_table_for(_pcid),   # (#904)
                    nominal_wpa=(float(_running_phases(self, _pcid, _primary_cfg))
                                 * float(_primary_cfg.get("ev_voltage") or 230)),
                    min_amps=int(_primary_cfg.get("ev_min_current") or 6),
                    max_amps=int(_primary_cfg.get("ev_max_current")
                                   or _c.DEFAULT_MAX_CHARGING_CURRENT),
                    # (#1415) a peak limit or a phase guard: no departure wait
                    rate_capped=self._ev_rate_capped(),
                )
            except Exception:  # noqa: BLE001 — overlay must never break the
                # night path; a crash equals "no plan", the safe direction.
                _c._LOGGER.debug("#638 G4 primary EV overlay skipped",
                              exc_info=True)
            deadline_amps = night_plan.deadline_amps
            deadline_active = night_plan.deadline_active
            tariff_wait = night_plan.should_wait_for_cheap
            deadline_reachable = night_plan.reachable
        self._cycle_night_plan = night_plan

        # Step 7: use the new architecture's decide() for the primary
        # charger's strategy + reason. The legacy
        # _determine_charging_strategy / _self_consumption_strategy /
        # _zone_based_strategy / _canonical_strategy_from_legacy are
        # gone — every per-charger decision flows through decide(view).
        from .build_view import build_charger_view
        from .charger_types import ChargerIntent as _CI
        from .decide import decide as _decide
        from .flow_calculator import EVBudgetStrategy

        # Primary view — built from the FleetCycleState above.
        # All fleet inputs (power readings, is_night, tariff_level,
        # forecast_remaining_kwh) come from fleet_state. Only per-
        # charger overrides are direct kwargs.
        _primary_view = build_charger_view(
            fleet_state,
            charger_id=(_primary_cfg.get("id") or "ev_charger"),
            # #576 — the primary charger's slot in the one priority list.
            ev_priority=self._ev_priority_for(_primary_cfg.get("id") or "ev_charger"),
            wpa_table=self._wpa_table_for(_primary_cfg.get("id") or "ev_charger"),
            # (#1412) the phases SEM set or measured
            active_phases=self._active_phases_for(
                _primary_cfg.get("id") or "ev_charger", _primary_cfg),
            thin_sun=_c._thin_sun_of(                   # (#1411)
                self, _primary_cfg.get("id") or "ev_charger", _primary_cfg),
            charger_cfg=_primary_cfg,
            mode=self._effective_charge_mode_for(_primary_cfg),
            daily_ev_kwh=self._charger_daily_kwh(
                _primary_cfg.get("id") or "ev_charger", energy,
            ),
            target_kwh=remaining_floor,
            # Night plan flags (#246 deadline + #247 tariff wait).
            # Computed above so the primary view's decide() sees the
            # same wait-for-cheap and deadline-floor info the
            # multi-charger loop downstream gets.
            plan=_c.verdict_from_night_plan(night_plan),
            deadline_amps=deadline_amps,
            departure_floor=bool(getattr(night_plan, "to_departure", False)) if night_plan else False,
            top_up_amps=int(getattr(night_plan, "top_up_amps", 0) or 0) if night_plan else 0,
            night_deliverable_kwh=self._night_deliverable_kwh(_primary_cfg),
            # #548 — max-SOC ceiling; stop surplus charging at the car's max.
            soc_ceiling_reached=soc_limit_active,
            # #678 — same ceiling the actuator clamps to. ``effective_max_current``
            # already folds in the control number's own max (#536), so the
            # strategy string can't advertise amps the hardware refuses.
            hardware_max_a=self._primary_hardware_max_a(_primary_cfg),
        )
        _primary_decision = _decide(_primary_view)
        strategy = _primary_decision.intent.value
        reason = _primary_decision.reason

        # (#657) "Is there meaningful sun?" — read off the SAME view decide()
        # just consumed, so the flag the user sees can't disagree with the
        # gate that produced the decision (``decide.py`` calls the sun gone
        # below ``min_solar_w``). Deliberately not re-derived from config:
        # the min_solar_w fallback chain lives in build_view and duplicating
        # it is how the 200-vs-1000 divergence happened.
        #
        # Scope note: this is the SOLAR gate only, not "everything is fine".
        # A car can be blocked with solar_sufficient=True — by tariff (see the
        # already-published ``ev_tariff_waiting`` / ``ev_next_cheap_window``
        # attributes) or by the battery buffer (``battery_too_low`` /
        # ``battery_needs_priority``). The three flags plus the tariff pair are
        # the answer set; none of them alone is.
        solar_sufficient = (
            float(_primary_view.fleet.solar_w)
            >= float(_primary_view.fleet.min_solar_w)
        )

        # Map ChargerIntent → EVBudgetStrategy for the canonical budget
        # consumer (sem_available_power, sem_calculated_current).
        if _primary_decision.intent in (_CI.DISABLE, _CI.RELEASE):
            canonical_strategy = EVBudgetStrategy.IDLE
        elif _primary_decision.intent is _CI.IDLE:
            canonical_strategy = EVBudgetStrategy.IDLE
        elif _primary_decision.intent is _CI.CHARGE_MAX:
            canonical_strategy = EVBudgetStrategy.NOW
        elif (_primary_view.fleet.is_night
              and _primary_view.mode not in (
                  # (#885) solar_plus_battery shares solar_only's night
                  # contract — its night decision is the same floor
                  # top-up or idle, never the MIN_PV night lane.
                  "solar_only", "solar_plus_battery")):
            # min_plus_solar / solar_plus_cheap night top-up uses MIN_PV
            canonical_strategy = EVBudgetStrategy.MIN_PV
        elif (_primary_view.mode == "solar_plus_cheap"
              and "day (cheap tariff)" in str(_primary_decision.reason)):
            # (#856) a cheap DAYTIME hour tops the Min floor up from grid
            # through the same seam as the night window — it is a grid
            # top-up, not solar, and the budget sensors must say so.
            canonical_strategy = EVBudgetStrategy.MIN_PV
        elif _primary_view.mode == "solar_only":
            canonical_strategy = EVBudgetStrategy.SOLAR_ONLY
        else:
            # min_plus_solar / solar_plus_cheap day → zone-aware
            # battery-assist OR self-consumption.
            from .decide import soc_zone as _zone
            _z = _zone(
                _primary_view.fleet.battery_soc,
                _primary_view.fleet.auto_start_soc,
                _primary_view.fleet.buffer_soc,
                _primary_view.fleet.priority_soc,
            )
            canonical_strategy = (
                EVBudgetStrategy.BATTERY_ASSIST if _z >= 3
                else EVBudgetStrategy.SOLAR_ONLY
            )
        # MIN_PV needs a min_power_floor; NOW needs an override. The
        # state machine doesn't read either, so leave them at defaults
        # here (the actuator's own dispatch fills those in when relevant —
        # see ev_control._cycle_ev_budget consumer in Phase B/C).
        min_power_floor_w = 0.0
        override_max_w = None
        # (#1476) The numbers the primary's view and decide() run on: its
        # phases NOW (``running_phases``), its voltage, its own minimum and
        # its maximum (the charger's row first, clamped to the hardware).
        # The configured count asked a charger SEM switched to one phase for
        # 4140 W to start a 1380 W charge; the amps below were always read
        # on 3 × 230; and the flat ``ev_max_current`` is not mirrored from
        # the charger (#255), so a 16 A charger's Now cap read 32 A.
        _vc: Mapping[str, Any]
        _vc = _primary_view.config

        def _num(key: str, default: int) -> float:
            try:
                val = float(_vc.get(key) or 0)
            except (TypeError, ValueError):
                val = 0.0
            return val if val > 0 else float(default)

        _phases = int(_num("ev_phases", 3))
        _volts = _num("ev_voltage", 230)
        _phase_v = _phases * _volts
        _min_a = _num("ev_min_current", 6)
        _max_a = _num("ev_max_current", _c.DEFAULT_MAX_CHARGING_CURRENT)
        if canonical_strategy == EVBudgetStrategy.MIN_PV:
            # min current × phases × voltage — KEBA / Wallbox EU minimum.
            min_power_floor_w = _min_a * _phase_v
        elif canonical_strategy == EVBudgetStrategy.BATTERY_ASSIST:
            # #501: BATTERY_ASSIST consumes the floor as the assist
            # top-up bound (assist fills surplus→min gap only), NOT
            # as a net_w floor — see the strategy branch.
            min_power_floor_w = _min_a * _phase_v
        elif canonical_strategy == EVBudgetStrategy.NOW:
            override_max_w = _max_a * _phase_v

        ev_budget_obj = self._flow_calculator.calculate_canonical_ev_budget(
            power,
            strategy=canonical_strategy,
            battery_soc=power.battery_soc,
            battery_capacity_kwh=battery_capacity,
            forecast_remaining_kwh=forecast_remaining,
            # (#1601) the battery's need for sun counts up to where it stops
            battery_top_pct=_c._sun_top_of(self),
            battery_auto_start_soc=self.config.get("battery_auto_start_soc", 90),
            battery_buffer_soc=self.config.get("battery_buffer_soc", 70),
            battery_assist_max_power_w=self.config.get(
                "battery_assist_max_power",
                self.config.get("super_charger_power", 4500),
            ),
            battery_assist_min_surplus_w=assist_min_surplus_w(self.config, role="ev"),
            min_power_floor_w=min_power_floor_w,
            override_max_w=override_max_w,
            phases=_phases,
            voltage=_volts,
            # (#1477) the amps stop at this charger's own maximum, not 16 A
            max_current_a=_max_a,
        )
        # Cache for the actuator — ev_control reads self._cycle_ev_budget
        # instead of recomputing.
        self._cycle_ev_budget = ev_budget_obj
        ev_budget = ev_budget_obj.net_w
        ev_current = ev_budget_obj.current_a

        # (The #545 observe-only assist-headroom diagnostic was retired here
        # once #545 shipped + closed — the chicken-and-egg is fixed.)

        # (#762) transition-gated — 1792 identical idle lines per day.
        _c.log_on_change(
            _c._LOGGER, "charging_strategy", _c.logging.DEBUG,
            "Charging strategy: %s — %s",
            strategy, reason,
        )

        # Night plan was computed earlier (before primary view's decide())
        # — variables ``night_target``, ``deadline_amps``,
        # ``deadline_active``, ``tariff_wait``, ``deadline_reachable``
        # are already populated and consumed below.

        return ChargingContext(
            ev_connected=_c.operational_ev_connected(self._ev_devices, power.ev_connected),
            ev_charging=bool(self._ev_devices) and power.ev_charging,
            battery_soc=power.battery_soc,
            battery_too_low=battery_too_low,
            battery_needs_priority=battery_needs_priority,
            solar_sufficient=solar_sufficient,
            calculated_current=ev_current,
            excess_solar=excess_solar,
            available_power=ev_budget,
            daily_target_reached=daily_target_reached,
            daily_ev_energy=energy.daily_ev,
            daily_ev_energy_offset=0,  # TODO: Support offset utility meter
            remaining_ev_energy=remaining,
            charging_strategy=strategy,
            charging_strategy_reason=reason,
            # EVBudgetStrategy is a string-constant class (not an Enum),
            # so canonical_strategy is already the value string.
            canonical_strategy=canonical_strategy,
            night_target_kwh=night_target,
            soc_limit_active=soc_limit_active,
            night_deadline_amps=deadline_amps,
            night_deadline_active=deadline_active,
            night_tariff_wait=tariff_wait,
            night_deadline_reachable=deadline_reachable,
            night_departure_floor=bool(getattr(night_plan, "to_departure", False)) if night_plan else False,
        )

    def _read_night_lane(self, context: ChargingContext,
                         energy: EnergyTotals | None = None,
                         power: PowerReadings | None = None) -> NightLane:
        """(#1530) This cycle's night lane, from the night clock and the
        charging context. Read ONCE per cycle, after the context: every
        read counts toward the two-cycle vote (#290).

        (#1553) With several chargers the lane stays open until the last
        one that charges tonight has its own "At least" (``night_needs``).
        With one charger the context's need is that charger's: not asked
        again."""
        vote = getattr(self, "_night_mode_vote", None)
        if not isinstance(vote, NightModeVote):
            vote = self._night_mode_vote = NightModeVote()
        night = bool(self.time_manager.is_night_mode())
        needs = None
        if (night and context.ev_connected and energy is not None
                and len(getattr(self, "_ev_devices", None) or {}) > 1):
            needs = night_needs(self, energy, power)
        return read_night_lane(
            night=night,
            context=context, vote=vote,
            config=self.config, hass=cast(Any, getattr(self, "hass", None)),
            needs=needs,
        )

    def _update_ev_intelligence(
        self, power: PowerReadings, energy: EnergyTotals,
    ) -> "EVIntelligenceData":
        """Update EV taper detection, virtual SOC, and charge skip logic (#106).

        Multi-charger (#112): runs taper detection per charger using per-charger
        power readings. The primary charger's results drive virtual SOC and
        charge skip decisions (only one EV vehicle assumed for SOC tracking).
        """
        from .types import EVIntelligenceData, EVTaperData

        now = _c.dt_util.now()
        interval_hours = cast(Any, self.update_interval).total_seconds() / 3600

        # #589 (EV W2/W3): the PRIMARY charger's own per-charger taper result,
        # captured in the loop below so the fleet-sum re-update is not needed.
        primary_id = next(iter(self._ev_devices)) if self._ev_devices else None
        primary_taper_data = None
        # Multi-charger (#112): run per-charger taper detection
        if self._ev_devices and len(self._ev_devices) >= 1:
            own_counters = self._own_ev_counters()  # (#1049)
            for cid, ev_dev in self._ev_devices.items():
                if cid not in self._ev_taper_detectors:
                    # (#1127) its own car's size and target, not the flat copy
                    self._ev_taper_detectors[cid] = _c.EVTaperDetector(
                        self.config, charger_id=cid)
                    # Restore state if available
                    if self._storage:
                        stored = self._storage.get_ev_intelligence_state()
                        per_charger_state = (stored or {}).get("chargers", {}).get(cid)
                        if per_charger_state:
                            self._ev_taper_detectors[cid].restore_state(per_charger_state)

                # (#643) canonical smoothed per-charger read — the taper
                # detector was ingesting the raw 0-blip the rest of the
                # system median-filters away.
                charger_power = self._charger_power_w(cid, power, ev_dev)

                charger_setpoint = getattr(ev_dev, "_current_setpoint", 0.0)
                # Use per-charger session state; fall back to power threshold
                # as proxy — do NOT OR with global ev_connected which belongs
                # to the primary charger only.
                charger_connected = getattr(ev_dev, "_session_active", False)
                if not charger_connected and ev_dev.power_entity_id:
                    charger_connected = charger_power > 50

                # Accumulate per-charger daily energy (#193).
                #
                # Boundary: each charger's "EV day" ends at its own ``Charge by``
                # deadline (#280) — not sunrise. The legacy sunrise boundary
                # wiped the counter between hitting Min (~03:00) and the night
                # window's end (~07:00) on short summer nights, causing SEM to
                # see ``remaining = daily_target`` again and re-fire night
                # charging until 07:00 — billing the user twice for the same
                # daily target. Resetting at the deadline instead means the
                # counter only rolls over once today's commitment is closed.
                # Solar charging between sunrise and the deadline accumulates
                # into yesterday's bucket — harmless, since Min was already hit.
                # Per-charger daily rollover — MUST run every cycle, even when
                # the charger draws no power. #517: nesting the reset inside
                # ``if charger_power > 0`` meant an unplugged/idle charger never
                # rolled over, so its "today" counter carried yesterday's value
                # forward indefinitely and grew across idle days (RienduPre saw
                # 81.5 kWh "Vandaag" on a charger that wasn't even connected,
                # while the correctly-resetting fleet total showed 0). Only the
                # INCREMENT is gated on power; the date check / reset is not.
                cfg_for_cid: dict[str, Any]
                cfg_for_cid = (
                    next((c for c in (self.config.get("ev_chargers") or [])
                          if c.get("id") == cid), {})
                ) or {}
                target_time = self._charger_target_time(cfg_for_cid)
                ev_day = self.time_manager.get_current_meter_day_offset_based(
                    target_time
                ).isoformat()
                # (#1146) The sensors' day is the calendar day: it starts
                # at local midnight, before the EV-day check below.
                self._charger_calendar_day_roll(
                    cid, _c.dt_util.now().date().isoformat())
                if self._daily_ev_per_charger_date.get(cid) != ev_day:
                    # (#1132) The bucket closing is this car's own EV day:
                    # learn it, so its away-day estimate drops by its own
                    # use, not by every car's.
                    if self._daily_ev_per_charger_date.get(cid) is not None:
                        self._predictor.observe_car_ev(
                            _c.dt_util.now() - _c.timedelta(days=1), cid,
                            self._daily_ev_per_charger.get(cid, 0.0))
                    # (#1146) …and today's kWh stay on the calendar day.
                    self._charger_calendar_day_carry(cid)
                    # Per-charger reset (Car A at 07:00, Car B at 08:00 don't
                    # disturb each other) — only this cid's bucket rolls over.
                    self._daily_ev_per_charger[cid] = 0.0
                    self._daily_ev_per_charger_date[cid] = ev_day
                if charger_power > 0:
                    increment = charger_power * interval_hours / 1000  # W → kWh
                    self._daily_ev_per_charger[cid] = (
                        self._daily_ev_per_charger.get(cid, 0.0) + increment
                    )
                # (#1049) …held to this charger's own counter, like the fleet
                # row: a power sensor that reads high is not kept.
                self._daily_ev_per_charger[cid] = (
                    self._energy_calculator.follow_charger_counter(
                        cid, ev_day,
                        self._daily_ev_per_charger.get(cid, 0.0),
                        own_counters.get(cid),
                    )
                )

                if charger_power > 0 or charger_connected:
                    _td = self._ev_taper_detectors[cid].update(
                        charger_power, charger_setpoint, charger_connected, now,
                        charger_offering=self._charger_offering(cid),
                    )
                    # this charger's own minutes-to-full for its sensor block
                    self.__dict__.setdefault("_last_taper_per_charger", {})[cid] = _td
                    # #589 (EV W2/W3): keep the primary's OWN taper result so we
                    # don't re-feed the fleet sum into the primary detector below
                    # (that false-anchored the primary's SOC on another charger's
                    # power). Its own per-charger power is the correct input.
                    if cid == primary_id:
                        primary_taper_data = _td
                else:
                    # no car, no draw: no minutes to full for this charger
                    self.__dict__.setdefault("_last_taper_per_charger", {}).pop(cid, None)

                # Per-charger energy update (#318). Without this every
                # per-charger detector keeps ``_energy_since_full=0`` so
                # the SOC estimator falls through to the same default for
                # every charger — symptom: "Charger 1 and Charger 2 show
                # identical SOC, both rise when only one is charging"
                # (RienduPre, 2026-05-31 multi-charger Wallbox + Growatt).
                # The primary detector's update_energy below at line ~3326
                # was only feeding the global ``self._ev_taper_detector``,
                # not the per-charger detectors in ``self._ev_taper_detectors``.
                self._update_per_charger_detector_energy(
                    cid, charger_power, interval_hours,
                )

                # (#1011) A start THIS charger did not take is recorded on THIS
                # charger's detector — connected, a real offer, no draw for
                # ~3 min. Never a full charge (only a taper or a sensor says
                # full); a real draw clears it via update_energy above, an
                # unplug via reset_session. This is the per-charger home of the
                # decline; the global block below is a deviceless fallback.
                _offered = max(int(charger_setpoint or 0),
                               self._last_commanded_amps_per_charger.get(cid, 0))
                if charger_connected and charger_power < 50 and _offered >= 6:
                    _dc = self._decline_stall_count.get(cid, 0) + 1
                    self._decline_stall_count[cid] = _dc
                    if _dc >= 18:  # ~3 min of 0 W while connected and offered
                        _pcdet = self._ev_taper_detectors[cid]
                        if not _pcdet.declined_start:
                            _c._LOGGER.info(
                                "Charger %s: start declined — connected, %d A "
                                "offered, 0 W for 3+ min; recorded as declined, "
                                "not full (#1011)", cid, int(charger_setpoint),
                            )
                        _pcdet.note_declined_start(now.isoformat())
                        self._decline_stall_count[cid] = 0
                else:
                    self._decline_stall_count[cid] = 0

        # #589 Surface-B retirement: the primary charger's detector is now
        # resolved by the _ev_taper_detector property (computed from
        # _ev_taper_detectors[primary_id]) — no per-cycle swap. The former
        # `_ev_taper_detector = _ev_taper_detectors[primary_id]`
        # reassignment was one of the two parallel per-charger swap surfaces
        # (#589); deleting it removes a state-leak surface.

        # Get current EV setpoint (0 if no EV device)
        ev_setpoint = 0.0
        if self._ev_device:
            ev_setpoint = getattr(self._ev_device, "_current_setpoint", 0.0)

        # Run taper detection. #589 (EV W2/W3): for multi-charger the primary
        # charger's OWN detector was already updated per-charger above (#318),
        # and its result is in ``primary_taper_data``. The previous code then
        # re-updated that same primary detector with the FLEET sum
        # (``power.ev_power``) every cycle — so another charger's draw
        # false-anchored the primary's SOC/peak (the exact fleet-read class the
        # AST lint can't catch because the read was annotated). Now the fleet
        # update ONLY runs on the legacy single-detector path (no per-charger
        # devices configured at all).
        if self._ev_devices:
            taper_data = (
                primary_taper_data if primary_taper_data is not None
                else EVTaperData()
            )
        # FLEET-READ: legacy single-detector path — reached ONLY when no
        # per-charger devices exist, so the fleet total IS this one charger.
        elif power.ev_power > 0 or power.ev_connected:  # FLEET-READ: legacy single-detector gate
            taper_data = self._ev_taper_detector.update(
                power.ev_power, ev_setpoint, power.ev_connected, now,  # FLEET-READ: legacy single-detector input
            )
        else:
            taper_data = EVTaperData()

        # Track energy since last full charge (hardware counter preferred).
        # (#639, audit class 3) LEGACY-ONLY like the #589 W2/W3 update() gate:
        # on per-charger installs the primary detector is already fed its OWN
        # increment + counter by _update_per_charger_detector_energy — running
        # this fleet-sum block too double-fed it (energy_since_full at ~2x →
        # virtual SOC reads LOW → night over-charge + delayed nearly-full).
        if hasattr(energy, "daily_ev") and not self._ev_devices:
            # FLEET-READ: ``daily_ev`` is the fleet daily total; matches
            # the fleet-level ``sensor.sem_daily_ev_energy``. Per-charger
            # daily energy is on ``charger_<id>_daily_energy`` populated
            # separately by ``_update_per_charger_detector_energy``.
            ev_increment = power.ev_power * interval_hours / 1000
            # Read hardware total energy counter for drift-free tracking
            hw_total = None
            ev_total_entity = self.config.get("ev_total_energy_sensor") or getattr(
                self._sensor_reader.config, 'ev_daily_energy_sensor', None
            )
            if ev_total_entity:
                hw_state = self.hass.states.get(ev_total_entity)
                if hw_state and hw_state.state not in ("unknown", "unavailable"):
                    try:
                        hw_total = _c.finite_float(hw_state.state)
                    except (ValueError, TypeError):
                        pass
            self._ev_taper_detector.update_energy(ev_increment, hw_total)

        # Reset on disconnect
        self._finish_fleet_session(power)

        # Stall detection → full charge: if car is connected AND SEM has
        # been commanding a charge AND the EV still draws 0 W for ~3 min,
        # the BMS is refusing further current and the car is genuinely
        # full. The ``commanded_amps_fleet >= 6`` gate is the load-bearing
        # bit: without it, ``solar_only`` with insufficient surplus
        # (e.g. cloudy day, 869 W < 3-phase 4 140 W floor) trips the
        # stall and falsely anchors SOC at 100 %, after which
        # ``charge_needed`` stays False forever and the EV never starts.
        # Legacy single-detector stall path; runs only when multi-charger
        # isn't configured (per-charger stall lives on
        # ``_ev_stalled_since_per_charger``). Demo of the v1.6.16
        # ``.as_fleet_total(reason)`` form — the reason rides in the
        # bytecode rather than a comment line above the read.
        if (not self._ev_devices                    # (#1011) per-charger loop owns it otherwise
                and power.ev_connected and not power.ev_charging
                and power.ev_power.as_fleet_total("legacy single-detector stall path") < 50
                and self._last_commanded_amps_fleet >= 6):
            stall_count = getattr(self, '_full_stall_count', 0) + 1
            self._full_stall_count = stall_count
            if stall_count >= 18:  # ~3 minutes of 0W while connected
                # (#1011) A start the car did not take is recorded as exactly
                # that — never as a full charge. This used to pin the
                # estimate to 100 %, stamp "last full charge" and zero the
                # deficit: on PROD 27.09.2026 it stamped a full charge on a
                # day nothing charged (the box's total was unchanged since
                # the real full the evening before), and on #983's install it
                # called a 54 % pack full. A refusal has other causes; only a
                # taper or a sensor may say full. The night plan still treats
                # a declining car as no sink (ev_availability), under its own
                # name.
                det = self._ev_taper_detector
                if not det.declined_start:
                    _c._LOGGER.info(
                        "EV start declined: car connected, %d A offered, 0 W "
                        "for 3+ min — recorded as declined, not as full (#1011)",
                        int(self._last_commanded_amps_fleet),
                    )
                det.note_declined_start(_c.dt_util.now().isoformat())
                self._full_stall_count = 0
        else:
            self._full_stall_count = 0

        # Virtual SOC (prefer real vehicle SOC if available).
        # (#1405) The detector is the first charger's, so it is fed that
        # car's own level: the main-settings sensor may name the car on
        # another charger, and a fuller car there stopped this one early
        # (its anchor caps the stop, #708). No charger list: the flat one.
        primary_soc = (self._own_vehicle_soc(primary_id) if self._ev_devices
                       else self._cycle_vehicle_soc)
        estimated_soc = self._ev_taper_detector.get_virtual_soc(primary_soc)

        # Self-healing: if SOC is at 0% but car just charged, something is wrong
        # Reset to a reasonable estimate based on recent session energy
        if estimated_soc <= 0 and self._session_data.energy_kwh > 1.0 and power.ev_connected:
            capacity = self._ev_taper_detector.capacity_kwh  # (#1127) this car's pack
            session_soc = min(95.0, self._session_data.energy_kwh / capacity * 100 * 0.92) if capacity > 0 else 0.0
            self._ev_taper_detector._energy_since_full = (100 - session_soc) / 100 * capacity
            self._ev_taper_detector._estimated_soc = session_soc
            # #708 — anchor what we just wrote. ``update_energy`` is inert
            # until the detector is anchored, so a healed-but-unanchored
            # estimate would FREEZE for the rest of the charge: worse than
            # the moving-but-wrong value it replaced. The stall→full anchor
            # below sets this for the same reason.
            self._ev_taper_detector._soc_anchored = True
            self._ev_taper_detector.set_anchor("session", _c.dt_util.now().isoformat())  # (#1011)
            estimated_soc = session_soc
            _c._LOGGER.warning(
                "SOC self-healed: was 0%% after %.1f kWh session → %.0f%%",
                self._session_data.energy_kwh, session_soc,
            )

        # EV consumption prediction (display-only — feeds the
        # ``predicted_daily_ev_kwh`` diagnostic sensor; no longer
        # drives skip decisions per #440).
        predicted_daily = self._predictor.predict_ev_consumption_tomorrow(now)

        # No real SOC and no calibration yet → the virtual 100% default is
        # misleading. Report None so the sensor shows "unknown" until a real
        # reference (sensor / taper / stall) — do NOT prefill a guessed value.
        # Matches the per-charger path in _build_per_charger_intelligence. (#245)
        _d = self._ev_taper_detector
        if primary_soc is None and not _d._soc_anchored and _d._energy_since_full == 0.0:
            estimated_soc_display: Optional[float] = None
        else:
            estimated_soc_display = round(estimated_soc, 1)

        return EVIntelligenceData(
            taper=taper_data,
            estimated_soc_pct=estimated_soc_display,
            last_full_charge=self._ev_taper_detector.last_full_timestamp,
            energy_since_full_kwh=round(self._ev_taper_detector.energy_since_full, 2),
            predicted_daily_ev_kwh=predicted_daily,
            ev_battery_health_pct=self._ev_taper_detector.battery_health_pct,
        )

    def _build_per_charger_intelligence(self) -> dict[str, Any]:
        """Build per-charger intelligence data from per-charger taper detectors (#193)."""
        if not self._ev_taper_detectors:
            return {}

        ev_chargers_cfg = self.config.get("ev_chargers", [])
        result = {}
        for cid, detector in self._ev_taper_detectors.items():
            # Per-charger vehicle SOC pass-through (#193): without this, every
            # detector starts at _energy_since_full=0 and reports 100% forever
            # — even when the user configured a real vehicle_soc_entity.
            charger_cfg: dict[str, Any]
            charger_cfg = next((c for c in ev_chargers_cfg if c.get("id") == cid), {})
            per_charger_soc_entity = charger_cfg.get("vehicle_soc_entity", "")
            per_charger_vehicle_soc: Optional[float] = None
            # Explicit per-iteration reset: the provenance memo below reads
            # this, and a charger without a SOC entity must not inherit the
            # previous charger's state object (#708 / the #616 class).
            soc_state = None
            if per_charger_soc_entity:
                soc_state = self.hass.states.get(per_charger_soc_entity)
                if soc_state and soc_state.state not in (_c.STATE_UNKNOWN, _c.STATE_UNAVAILABLE):
                    try:
                        per_charger_vehicle_soc = _c.finite_float(soc_state.state)
                    except (ValueError, TypeError):
                        _c._LOGGER.debug("Vehicle SOC %s not numeric: %r (#259)", per_charger_soc_entity, soc_state.state)

            # If we have no real SOC and the detector has no calibration data,
            # the virtual 100% default is misleading — return None so the sensor
            # displays as unavailable until first real reading.
            if per_charger_vehicle_soc is None and not detector._soc_anchored and detector._energy_since_full == 0.0:
                soc: Optional[float] = None
            else:
                soc = detector.get_virtual_soc(per_charger_vehicle_soc)

            # (a ruflo review, 03.12.2026) the detector never had a
            # ``get_taper_data``; this charger's last update result has it.
            taper_data = (getattr(self, "_last_taper_per_charger", None) or {}).get(cid)

            # (#440) Per-charger skip-decision latch removed alongside the
            # skip-decision wiring — charge mode is the sole authority
            # on whether to charge at night now.
            #
            # #708 — provenance of the SOC reading: WHAT was last read and
            # WHEN. The instant comes from the reading's own
            # ``last_changed``, deliberately: a poll that re-publishes the
            # same value bumps only ``last_reported``, and for steering a
            # value that hasn't CHANGED in 28 minutes of charging is
            # exactly as stale as one that wasn't re-published.
            #
            # It is remembered, equally deliberately. When an entity goes
            # unavailable HA writes a NEW state, so reading ``last_changed``
            # off the live entity dates the OUTAGE, not the reading — a
            # sensor dead for half an hour reported "0 min ago", and the
            # card's info line lost the value it was explaining at the
            # moment the estimate took over the gauge. The age of a reading
            # is measured from the reading, so we keep the last usable one.
            if per_charger_vehicle_soc is not None and soc_state is not None:
                self._soc_last_seen[cid] = (
                    per_charger_vehicle_soc, soc_state.last_changed
                )
            _seen = self._soc_last_seen.get(cid) if per_charger_soc_entity else None
            soc_last: Optional[float] = None
            soc_last_at: Optional[str] = None
            soc_age_min: Optional[float] = None
            if _seen is not None and _seen[1] is not None:
                soc_last, _seen_at = _seen
                soc_last_at = _seen_at.isoformat()
                soc_age_min = round(
                    (_c.dt_util.utcnow() - _seen_at).total_seconds() / 60
                )

            result[cid] = {
                "estimated_soc": round(soc, 1) if soc is not None else None,
                # (#1011) provenance of the estimate + a refusal as its own
                # fact — attributes of the estimated_soc sensor, no entities.
                "estimated_soc_anchor": getattr(detector, "anchor_kind", None),
                "estimated_soc_anchor_at": getattr(detector, "anchor_at", None),
                "start_declined_since": getattr(detector, "_start_declined_at", None),
                "start_declined_last": getattr(detector, "_start_declined_last_at", None),
                # #383: surface the real per-charger vehicle SOC reading
                # so each charger card can display its own car's SOC
                # instead of falling back to the global ``sem_vehicle_soc``
                # sensor (which gets context-swap clobbered across the
                # per-charger loop). ``None`` when no
                # ``vehicle_soc_entity`` is configured for this charger.
                "vehicle_soc": (
                    round(per_charger_vehicle_soc, 1)
                    if per_charger_vehicle_soc is not None else None
                ),
                "minutes_to_full": taper_data.minutes_to_full if taper_data else None,
                "battery_health": detector.battery_health_pct,
                # #708 — measurement-only session estimate + sensor age,
                # for the charger card's stale-sensor info line. NOT a
                # SOC display value: the gauge keeps showing the sensor.
                "energy_accounted_soc": (
                    round(det_ea, 1)
                    if (det_ea := detector.energy_accounted_soc()) is not None
                    else None
                ),
                # #708 — provenance: the last usable reading and the instant
                # it was taken. The card renders "Car: {soc}% ({age} min
                # ago)" from these, so the line survives the sensor it
                # describes going unavailable. A TIMESTAMP, not an age: an
                # age attribute moves every minute and would re-arm the
                # #581 recorder churn; the card ticks the clock itself.
                "vehicle_soc_last": soc_last,
                "vehicle_soc_last_at": soc_last_at,
                "vehicle_soc_age_min": soc_age_min,
                "estimate_stop_active": detector._estimate_stop_active,
            }

        return result
