"""Forecast and analytics bookkeeping for the coordinator: the analytics phases of each cycle and the forecast-horizon records.

Moved out of ``coordinator.py`` as a pure move (#1463 follow-up): the method
bodies are unchanged except that every name they used from
``coordinator.py``'s module namespace is read as ``_c.<name>``. That keeps
each lookup going through coordinator.py at call time, exactly as before,
so behaviour, log names and tests that patch coordinator-module attributes
stay the same.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from . import coordinator as _c

if TYPE_CHECKING:  # annotations only (strings under __future__)
    from typing import Any, Optional

    from .types import PowerReadings


class AnalyticsCycleMixin:
    """Mixin for :class:`SEMCoordinator` (``self`` is the coordinator)."""

    async def _update_analytics_phases(
        self,
        power: PowerReadings,
        energy: Any,
        energy_flows: Any,
        performance: Any,
        available_power: float,
    ) -> tuple:
        """Run analytics phases: forecast, tariff, surplus, PV, assistant (#29).

        Extracted from _async_update_data to reduce cyclomatic complexity.
        Each phase is independent and fails gracefully.
        """
        # (#1369) "no" until this cycle's surplus pass says otherwise
        self._legionella_good_hour = False
        self._legionella_sun_holds = False
        self._legionella_cheap_hour = False
        # Forecast (Phase 0.3)
        forecast_data = _c.ForecastSensorData()
        try:
            # (arch audit) the one forecast read: the cycle's read when it
            # answered, the last good forecast on a blip — every path the same
            forecast = _c.available_forecast(self)
            if forecast is not None:
                forecast_data.forecast_today_kwh = forecast.forecast_today_kwh
                forecast_data.forecast_tomorrow_kwh = forecast.forecast_tomorrow_kwh
                # (#884) The day-2 figure and WHY it is absent. Carried
                # explicitly because ForecastSensorData is hand-copied from
                # ForecastData field by field — a fourth place a new value
                # must be named before it reaches anyone.
                forecast_data.forecast_d2_kwh = forecast.forecast_d2_kwh
                forecast_data.forecast_d2_path = forecast.forecast_d2_path
                forecast_data.forecast_remaining_today_kwh = forecast.forecast_remaining_today_kwh
                forecast_data.forecast_power_now_w = forecast.power_now_w
                forecast_data.forecast_power_next_hour_w = forecast.power_next_hour_w
                forecast_data.forecast_peak_power_today_w = forecast.peak_power_today_w
                forecast_data.forecast_peak_time_today = forecast.peak_time_today or ""
                forecast_data.forecast_peak_power_path = getattr(
                    forecast, "peak_power_path", "unsupported_by_source")
                forecast_data.forecast_source = forecast.source
                # (#819) carry the install's available sources through to
                # the dashboard picker
                forecast_data.forecast_sources_available = list(
                    getattr(forecast, "sources_available", []) or [])
                forecast_data.forecast_available = forecast.available
                daily_ev_target = self.config.get("daily_ev_target", 10)
                forecast_data.charging_recommendation = self._forecast_reader.get_charging_recommendation(
                    daily_ev_target, energy.daily_ev,
                )
        except (ValueError, TypeError) as e:
            _c._LOGGER.debug("Forecast data parsing error: %s", e)
        except AttributeError as e:
            _c._LOGGER.debug("Forecast source not available: %s", e)

        # Forecast tracker — update BEFORE applying dampening to remaining/surplus
        tracker_data = {}
        try:
            # Dynamic weather entity detection — find any weather.* entity,
            # skip forecast_* subentities (HA auto-generated, unusable)
            weather_state = None
            for state in self.hass.states.async_all("weather"):
                if state.entity_id.startswith("weather.forecast_"):
                    continue
                weather_state = state
                break
            weather_condition = weather_state.state if weather_state else _c.STATE_UNKNOWN
            # (#743, 1.8 half) a day the probe CONFIRMED curtailed teaches
            # nothing: measured solar is clamped to consumption, and learning
            # from it sinks the dampening factor — every dampened consumer
            # (fleet remaining-solar, forecast night target) then under-plans
            # exactly the hidden kilowatts the probe reveals.
            if getattr(self, "_curtailment_day", None) == _c.dt_util.now().date():
                _c._LOGGER.debug(
                    "Forecast tracker: skipping today's sample — curtailment "
                    "confirmed, measured solar is not the sky's answer (#743)")
            else:
                self._forecast_tracker.update(
                    forecast_data.forecast_today_kwh, energy.daily_solar, weather_condition,
                    day_counts=self._solar_day_counts(power),
                )
            tracker_data = self._forecast_tracker.get_data()
            # (#544) forecast_corrected_tomorrow removed — dead sensor.

            # (#778) The horizon ledger. The tracker above scores ONE horizon —
            # what we said about today. This scores the others: what we said
            # two days ago about today, and whether that deserved believing.
            # Settling runs every cycle (idempotent, so the last value before
            # midnight becomes the day's final); the forecasts are recorded
            # once a day, which fixes the convention to "what we believed at
            # the start of the day" for every horizon alike.
            try:
                self._record_forecast_horizons(forecast_data, energy, _c.dt_util.now(), power)
            except (AttributeError, TypeError, ValueError, KeyError) as _fe:
                # Narrow deliberately. A broad `except Exception` here caught a
                # NameError for two hours on .175 and reported it as a DEBUG
                # line, so the suite stayed green while six sensors sat
                # unavailable. A programming error must not be indistinguishable
                # from a missing sensor reading.
                _c._LOGGER.warning(
                    "forecast ledger update skipped (%s): %s",
                    type(_fe).__name__, _fe,
                )
        except (ValueError, TypeError, AttributeError) as e:
            _c._LOGGER.debug("Forecast tracker update failed: %s", e)

        # Apply real-time dampening to the *planning* view of remaining solar
        # (surplus + best-window). (#598) The dampened value is kept LOCAL and
        # deliberately NOT written back to
        # ``forecast_data.forecast_remaining_today_kwh`` — that field feeds the
        # user-facing "Remaining" tile, which must stay on the SAME (raw) basis
        # as the "Forecast today" tile beside it. Dampening the display field
        # while today stays raw produced a self-contradictory pair at dawn
        # (e.g. today 70.8 kWh / remaining 35 kWh with almost nothing produced,
        # because the morning dampening factor sits near its 0.5 clamp floor).
        # The EV/battery control path re-derives its own dampened remaining from
        # the raw forecast (``available_forecast``, see _build_fleet_cycle_state), so it is
        # unaffected by keeping the display field raw.
        try:
            if forecast_data.forecast_available:
                dampening = self._forecast_tracker.dampening_factor
                forecast_data.forecast_dampening_factor = dampening
                dampened_remaining = round(
                    forecast_data.forecast_remaining_today_kwh * dampening, 2
                )
                if _c.intraday_forecast_on(self):
                    # (#1068) one producer: the outlook reads what the
                    # plan's day reads, evidenced floor included.
                    dampened_remaining = (
                        self._forecast_tracker.corrected_remaining_kwh(
                            forecast_data.forecast_remaining_today_kwh))
                battery_target_soc = self.config.get("battery_priority_soc", 90)
                battery_need_kwh = max(0, (battery_target_soc - power.battery_soc) / 100 * self.battery_capacity_kwh)
                predicted_home = self._predictor.predict_consumption_today_kwh(_c.dt_util.now())
                remaining_home = predicted_home if predicted_home > 0 else energy.daily_home * 0.5
                forecast_data.forecast_surplus_kwh = max(
                    0, dampened_remaining - remaining_home - battery_need_kwh
                )
                # Surplus window uses dampened remaining
                forecast_sig = f"{dampened_remaining:.1f}:{forecast_data.forecast_peak_time_today}"
                if forecast_sig != getattr(self, '_last_forecast_sig', ''):
                    self._last_forecast_sig = forecast_sig
                    self._cached_surplus_window = self._estimate_best_surplus_window(
                        _c.available_forecast(self), power, energy, dampened_remaining
                    )
                forecast_data.best_surplus_window = getattr(self, '_cached_surplus_window', '')
        except (ValueError, TypeError, AttributeError) as e:
            _c._LOGGER.debug("Forecast dampening failed: %s", e)

        # Tariff (Phase 1)
        tariff_data = _c.TariffSensorData()
        try:
            tariff = self._tariff_provider.get_tariff_data()
            tariff_data.tariff_current_import_rate = tariff.current_import_rate
            tariff_data.tariff_current_export_rate = tariff.current_export_rate
            # (#1077) the tiered fee's position, for the diagnose action
            _ytd = getattr(tariff, "export_ytd_kwh", 0.0)
            _fee = getattr(tariff, "feed_in_fee_rate", 0.0)
            tariff_data.tariff_export_ytd_kwh = (
                round(float(_ytd), 1) if isinstance(_ytd, (int, float)) else 0.0)
            tariff_data.tariff_feed_in_fee_rate = (
                float(_fee) if isinstance(_fee, (int, float)) else 0.0)
            _tier = getattr(tariff, "next_fee_tier_kwh", None)
            tariff_data.tariff_next_fee_tier_kwh = (
                float(_tier) if isinstance(_tier, (int, float)) else None)
            # (#994) ``price_level`` is tri-state now. ``.value`` on None
            # raised AttributeError — caught by this block's own except — so
            # a flat or not-yet-loaded tariff silently dropped the WHOLE
            # payload (rates, min/max, windows) and published the dataclass
            # defaults: a confident "normal" beside a classifier_path of
            # "unknown". Found on the .175 rig within a minute of deploying.
            tariff_data.tariff_price_level = (
                tariff.price_level.value if tariff.price_level is not None
                else tariff.level_absence)
            tariff_data.tariff_provider = tariff.provider
            tariff_data.tariff_is_dynamic = tariff.is_dynamic
            tariff_data.tariff_today_min_price = tariff.today_min_price
            tariff_data.tariff_today_max_price = tariff.today_max_price
            tariff_data.tariff_today_avg_price = tariff.today_avg_price
            tariff_data.tariff_classifier_path = tariff.classifier_path
            if tariff.next_cheap_window_start:
                tariff_data.tariff_next_cheap_start = tariff.next_cheap_window_start.isoformat()
        except (ValueError, TypeError, AttributeError) as e:
            _c._LOGGER.debug("Tariff read failed: %s", e)

        # Vacation mode (#594) — resolve + apply BEFORE the surplus
        # allocation below so this cycle's activation pass already sees the
        # gate on the heat-pump / hot-water controllers. Own try: a failure
        # here must not take out the surplus phase.
        try:
            await self._apply_vacation_mode()
        except Exception as e:  # noqa: BLE001 — never break the cycle
            _c._LOGGER.debug("Vacation mode apply failed: %s", e)
        # (#1323) …and the outdoor outlook, for a unit that picks heat or
        # cool itself. A stamp like the vacation flag: the device reports
        # its mode to layer 1, nothing is switched here.
        try:
            self._stamp_outdoor_outlook()
        except Exception as e:  # noqa: BLE001 — never break the cycle
            _c._LOGGER.debug("Outdoor outlook stamp failed: %s", e)

        # Surplus controller (Phase 0.2)
        surplus_data = _c.SurplusControlData()
        surplus_data.vacation_active = self._vacation_active
        try:
            # #508 W7 — feed the TRUE house surplus, not the EV budget.
            # ``grid_export_power`` is what the house is exporting after the
            # EV and battery take their share (less the import, #1102 below);
            # add back this controller's
            # own active device draw so the signal is feedback-free (a
            # device it turned on doesn't shrink the surplus it reads next
            # cycle and oscillate). Heat pump / hot water now boost on real
            # spare solar instead of competing for the EV's allocation.
            # #576 — above the reserve zone, offer the loads the power that
            # would otherwise charge the battery (the inverter self-consumes
            # the residual), so the surplus loads — walked by their own
            # priority — outrank battery charging and the battery is the sink.
            # Gated only by the reserve floor (``battery_priority_soc``): below
            # it the battery still fills first. Battery control already ran this
            # cycle (Step 7.5c+d, above), so ``_last_battery_decisions`` reflects
            # THIS cycle: an explicit/scheduled FORCE_CHARGE (or FORCE_DISCHARGE
            # arbitrage) is honored — no reclaim.
            # Same definition the EV reclaim gate uses — one source of truth.
            battery_commanded = self._battery_commanded()
            # #576 — pass the export surplus and the reclaimable battery-charge
            # power SEPARATELY (plus the battery's slot in the priority walk).
            # The controller offers the reclaim only to loads ABOVE the battery
            # and hands it back at the battery's slot, so its drag position
            # decides who charges before the battery.
            # (#938) The reclaim is the pool's SECOND addend and the #620 bound
            # covered only the first: a battery charging from the GRID at night
            # (an inverter TOU window — nothing SEM commanded, so U6 did not
            # apply) handed a Solar-only pump 3 kW of "surplus" with the sun at
            # 0 W. Two independent ceilings, both physics: only the share of
            # the charge the meter is not importing is solar-funded, and the
            # pool as a whole never exceeds the sun (``surplus + reclaim ≤
            # solar``). The sun ceiling fails closed (a dark solar sensor
            # reads 0 W); the import ceiling rides on the last readable
            # meter value through a dark cycle — the reader's 0.0 fallback
            # would credit the whole charge for one blink (#925: a dark
            # meter is no evidence either way) — and is blind only until
            # the meter has been read once this lifetime.
            _grid_known = not bool(getattr(power, "grid_power_unavailable", False))
            reclaim_import_w = _c.held_grid_import(
                getattr(self, "_reclaim_import_w", None),
                grid_import_w=float(getattr(power, "grid_import_power", 0.0) or 0.0),
                grid_import_known=_grid_known,
            )
            self._reclaim_import_w = reclaim_import_w
            _now_mono = _c.time.monotonic()
            # (#1102) The import the loads' pool carries: export alone read
            # 2 kW of import as 0 W and a 3 kW boiler rode its own add-back.
            # The mean of two minutes (a kettle's 20 s is not a deficit);
            # while a car may charge, only an import that LASTED (lowest
            # reading of two minutes — a charger's power sensor can trail
            # the meter at a start, a ramp or a stop) less the car's highest
            # draw of the same two minutes; none on a dark meter. A charger
            # leaves a running load above it its sun (#885).
            if not hasattr(self, "_loads_import_window"):
                self._loads_import_window = {}
                self._loads_car_start = {}
                self._loads_car_window = {}
            if not hasattr(self, "_loads_discharge_window"):
                self._loads_discharge_window = {}
            # FLEET-READ: every charger's grid draw is its own, not the loads'
            ev_live_w = float(getattr(power, "ev_power", 0.0) or 0.0)
            # a car plugged in or out, SEM's offer moving, or the car's draw
            # falling — each comes before a lagging power sensor reads it.
            # Not ``ev_charging``: #739 holds it False until that sensor
            # reads 500 W, so it lags with it.
            car_active = _c.car_may_be_charging(
                self._loads_car_start, _now_mono,
                # FLEET-READ: any plugged car may start and lag
                plugged=bool(getattr(power, "ev_connected", False)),
                commanded_amps=getattr(
                    self, "_last_commanded_amps_fleet", 0),
                ev_draw_w=ev_live_w,
            )
            loads_import_w = _c.sustained_import(
                self._loads_import_window, _now_mono,
                grid_import_w=float(getattr(power, "grid_import_power", 0.0) or 0.0),
                grid_import_known=_grid_known,
                car_active=car_active,
            )
            ev_draw_w = _c.sustained_car_draw(
                self._loads_car_window, _now_mono,
                ev_draw_w=ev_live_w, car_active=car_active,
            )
            # (#1112) The pack's discharge is the other power the sun did
            # not make: in a battery home it covers a load the sun no
            # longer funds and the meter reads 0 W. Held the same two
            # minutes as the import; a dark battery reading adds nothing.
            loads_discharge_w = _c.sustained_import(
                self._loads_discharge_window, _now_mono,
                grid_import_w=float(
                    getattr(power, "battery_discharge_power", 0.0) or 0.0),
                grid_import_known=not bool(
                    getattr(power, "battery_power_all_unavailable", False)),
                car_active=car_active,
            ) or 0.0
            loads_export_w = float(getattr(power, "grid_export_power", 0.0) or 0.0)
            loads_draw_w = self._surplus_controller.active_surplus_draw_w()
            # (#620) Feedback-free SOLAR surplus, physically bounded by the live
            # solar production — one invariant ("surplus ≤ sun") that pins the
            # figure to 0 overnight and kills phantom surplus from the add-back,
            # a noisy sensor, or battery→grid flow (@onkelfu's night report).
            true_surplus_w = _c.solar_bounded_surplus(
                grid_export_w=loads_export_w,
                active_draw_w=loads_draw_w,
                solar_w=getattr(power, "solar_power", None),
                grid_import_w=loads_import_w,
                ev_draw_w=ev_draw_w,
                battery_discharge_w=loads_discharge_w,
            )
            # (#1331) the Why card's "Surplus" for loads, battery and export
            self._loads_true_surplus_w = true_surplus_w
            _dlog = getattr(self._surplus_controller, "decision_log", None)
            if _dlog is not None:
                _dlog.set_input("surplus_w", true_surplus_w)
            # (#1102) …and the reclaim takes off only the import this side
            # could not, so a running load does not pay it twice.
            absorbed_w = _c.import_absorbed_by_loads_w(
                grid_export_w=loads_export_w,
                active_draw_w=loads_draw_w,
                grid_import_w=loads_import_w,
                ev_draw_w=ev_draw_w,
            )
            if _grid_known:
                self._reclaim_import_seen_mono = _now_mono
            _seen = getattr(self, "_reclaim_import_seen_mono", None)
            import_held_s = 0.0 if (_grid_known or _seen is None) else _now_mono - _seen
            reclaim_raw_w = _c.reclaimable_battery_w(
                battery_charge_power=float(getattr(power, "battery_charge_power", 0.0) or 0.0),
                soc=float(getattr(power, "battery_soc", 0.0) or 0.0),
                priority_soc=float(self.config.get("battery_priority_soc", 30)),
                battery_commanded=battery_commanded,
                grid_import_w=reclaim_import_w,
                absorbed_w=absorbed_w,
            )
            reclaim_w = _c.solar_bounded_reclaim(
                reclaim_raw_w,
                surplus_w=true_surplus_w,
                solar_w=getattr(power, "solar_power", None),
            )
            # (#625) per-cycle registry priority sync + peak posture — both
            # extracted; see UnifiedDeviceRegistry.sync_cycle_priorities and
            # surplus_controller.effective_peak_state for the full rationale.
            _reg = getattr(self, "_device_registry", None)
            battery_priority = (
                _reg.sync_cycle_priorities(
                    getattr(power, "battery_soc", None) is not None,
                    self._charger_priority_rows(),
                ) if _reg is not None else None
            )
            peak_state = _c.effective_peak_state(
                self._load_manager.get_state() if self._load_manager else None,
                bool(getattr(self, "_vpp_shed_loads", False)),
            )
            # (#576) stash the priority-walk inputs for the 3-layer trace so
            # "why did the pool pump stop early?" is answerable: the battery's
            # slot, how much charge power it yielded, and whether it's commanded.
            self._cycle_reclaim = {
                "reclaim_w": round(float(reclaim_w)),
                # (#938) what the pack was charging at before the solar/import
                # ceilings — a night with reclaim_w 0 and reclaim_raw_w 3000
                # reads as "grid charge, not surplus" in the trace.
                "reclaim_raw_w": round(float(reclaim_raw_w)),
                # (#938) how long the import ceiling has been riding on a
                # held value — 0 while the meter is readable (class 79: a
                # held value's consumer can read how long it has been held).
                "import_held_s": round(float(import_held_s)),
                "battery_priority": battery_priority,
                "battery_commanded": battery_commanded,
                # (#1102) the import the loads carried this cycle (sustained,
                # less the chargers' share and the deadband) — "the boiler
                # stopped when the car started" reads from a dump.
                "loads_deficit_w": round(_c.loads_import_deficit_w(
                    loads_import_w, ev_draw_w=ev_draw_w,
                    battery_discharge_w=loads_discharge_w)),
            }
            # ONE pipeline, observer or not. Layers 1+2 (management + decision)
            # always run against the live sensors; the ``observer`` flag cuts the
            # trigger at the single execution seam (``reconcile_load`` logs the
            # command it WOULD send instead of actuating). No separate read-only
            # path — a clean layer cut makes observation a one-flag branch, and
            # HA-TEST gets the full real decision trace with zero hardware risk.
            #
            # (#620/#625) battery context for the device battery tiers —
            # pure computation extracted to build_battery_tier_context.
            btc = _c.build_battery_tier_context(
                self.config, getattr(power, "battery_soc", None), true_surplus_w,
                # (#885) The charger loop ran earlier this cycle and has
                # already been offered its share of the pack; the loads see
                # what is left, and the same floor the EV side respects.
                assist_committed_w=float(
                    getattr(self, "_assist_committed_w_per_cycle", 0.0) or 0.0),
                dynamic_floor_pct=(
                    (getattr(self, "_planning_evidence", None) or {})
                    .get("battery_dynamic_floor_pct")),
                # (#1114) a load above the battery reads the charger's gate
                reclaim_w=reclaim_w,
            )
            # (#653) Tick the appliance scheduler BEFORE allocation.
            #
            # ``schedule_appliance`` registers a ``ScheduleDevice`` with the
            # surplus controller and the deadline force-start works, but the
            # lifecycle half was never called from anywhere — so a dishwasher
            # that finished at 15:00 stayed ``_started`` for the rest of the
            # day. That is not merely a stale status: ``ScheduleDevice``
            # refuses to deactivate while ``_started`` and ``adjust_power``
            # keeps returning ``rated_power``, so the finished appliance held
            # its full allocation against every lower-priority load until the
            # next restart. Ticking here (before ``update``) means a run that
            # completed this cycle has already released its claim by the time
            # the controller allocates.
            self._tick_appliance_scheduler()
            allocation = await self._surplus_controller.update(
                true_surplus_w,
                price_level=tariff_data.tariff_price_level,
                import_price=getattr(tariff_data, "tariff_current_import_rate", None),
                peak_state=peak_state,
                reclaim_w=reclaim_w,
                battery_priority=battery_priority,
                battery_soc=btc.soc,
                # (#885) the EFFECTIVE floor, not the raw buffer: each
                # load stops where the house's overnight need begins.
                battery_buffer_soc=btc.effective_floor_soc,
                battery_reserve_soc=btc.reserve_soc,
                battery_assist_budget_w=btc.assist_budget_w,
                battery_assist_budget_above_w=btc.assist_budget_above_battery_w,
                observer=self._observer_mode,
                # (#633) overnight sources are NIGHT sources.
                is_night=bool(self.time_manager.is_night_mode()),
                # (#638 G4) joint-plan window verdicts; empty unless the
                # actuation switch is on AND tonight's plan covers the load.
                plan_windows=self._energy_plan_load_windows(
                    self._surplus_controller.get_devices_sorted()),
                # (#864) the security layer's live slot allowance.
                peak_slot_allowed_w=getattr(self, "_peak_slot_allowed_w", None),
                grid_import_w=float(getattr(
                    power, "grid_import_power", 0.0) or 0.0),
                # (#925 audit) the twin flag travels with the watts
                grid_import_known=not bool(getattr(
                    power, "grid_power_unavailable", False)),
                # (#953) how long the FREE window still has to run — the
                # "finish" gate on the cheap-hours grid top-up.
                daylight_remaining_s=self._daylight_remaining_s_now(),
                # (#1335) solar production itself, for the no-sun stop. A
                # dark solar sensor reads 0.0, so its flag travels with it:
                # no reading is not night.
                solar_w=(None if (
                    getattr(power, "solar_power_unavailable", False) is True
                    or getattr(power, "solar_power_read", True) is False)
                    else getattr(power, "solar_power", None)),
                # (#871, arc #921) the loads absorb before anything is clipped
                grid_closed=bool(getattr(
                    (getattr(self, "_sink_verdicts", None) or {}).get("grid_export"),
                    "state", "open") == "closed"),
                # (#1321) the user's one-offs on loads ("run now"/"not now"),
                # purged of expired ones at the top of this cycle.
                load_overrides=self._load_override_payloads(),
            )
            # (#1369) May a Legionella run due within a day start now? Only
            # in an hour the sun alone could carry it, or a cheap one.
            self._legionella_good_hour = self._legionella_good_hour_now(
                true_surplus_w, tariff_data)
            self._legionella_sun_holds = self._legionella_good_hour_now(
                true_surplus_w, tariff_data, share=0.5)
            # (#1368) the tank's own price level is cheap this cycle
            try:
                from .device_tariff import device_price_level as _dpl
                from .price_view import answer_for_level as _afl
                _hw = (getattr(self._surplus_controller, "_devices", {}) or {}).get("hot_water")
                self._legionella_cheap_hour = bool(_hw is not None and _afl(
                    _dpl(_hw, getattr(tariff_data, "tariff_price_level", None))).is_cheap)
            except Exception:  # noqa: BLE001 — unread is "not cheap"
                self._legionella_cheap_hour = False
            surplus_data.surplus_total_w = allocation.total_surplus_w
            surplus_data.surplus_distributable_w = allocation.distributable_surplus_w
            surplus_data.surplus_regulation_offset_w = allocation.regulation_offset_w
            surplus_data.surplus_allocated_w = allocation.allocated_w
            surplus_data.surplus_unallocated_w = allocation.unallocated_w
            surplus_data.surplus_active_devices = allocation.active_devices
            surplus_data.surplus_total_devices = allocation.total_devices

            # (#559 Phase 0) debounced surplus availability for user
            # automations (peak_only devices are self-managed — this is
            # their interface to the surplus). Event fires on transitions
            # only, so flapping clouds can't storm the automation bus.
            threshold_w = float(self.config.get("surplus_event_threshold", 1500))
            transition = self._surplus_availability.update(
                allocation.unallocated_w, threshold_w, _c.time.monotonic()
            )
            surplus_data.surplus_available = self._surplus_availability.available
            if transition:
                self.hass.bus.async_fire(
                    f"{_c.DOMAIN}_surplus",
                    {
                        "available": transition.available,
                        "surplus_w": round(transition.surplus_w),
                        "unallocated_w": round(allocation.unallocated_w),
                        "threshold_w": round(transition.threshold_w),
                    },
                )
                _c._LOGGER.info(
                    "Surplus %s (unallocated %.0fW vs threshold %.0fW) — "
                    "event fired",
                    "available" if transition.available else "gone",
                    allocation.unallocated_w, threshold_w,
                )
        except (ValueError, TypeError) as e:
            _c._LOGGER.debug("Surplus controller update failed: %s", e)

        # Device runtimes. (#620) The load "day" rolls over at
        # SUNRISE, not calendar midnight: if the counter reset at 00:00, a
        # Tier-2 battery-eligible load would see 0/target in the small hours
        # and drain the battery overnight to refill a brand-new day's target
        # BEFORE the day's surplus has any chance.
        #
        # (#704) The day comes from the SAME TimeManager meter-day class the
        # EV uses (#279) — stateless, so it is restart-proof by construction.
        # The previous inline latch (hold the day while is_night_mode()) fell
        # back to the CALENDAR date when a mid-night restart cleared it: a
        # boot at 02:00 stamped the new day, reset every deficit hours early,
        # and re-armed exactly the battery drain this boundary exists to
        # prevent. Also feeds the #703 force-expiry boundary via
        # ``device._daily_runtime_meter_day`` — one class, one day.
        try:
            meter_day = self.time_manager.get_current_meter_day_sunrise_based()
            self._load_meter_day = meter_day   # observability/back-compat
            for device in self._surplus_controller._devices.values():
                device.update_daily_runtime(meter_day)
            # (#769) The tick that accrued the energy is the tick that files
            # it. Same meter day, so the device's four horizons all rest on
            # the one day boundary.
            self._file_device_energy(meter_day, power)
            # (#773) The W twin of the daily residual: home minus the live
            # device draws SEM can see. A device with no readable power
            # contributes nothing — its draw simply stays inside the
            # baseload, which is exactly what "SEM cannot see it" means.
            # NOT clamped at zero: negative is the diagnostic's sharpest
            # finding (a double-count or a sign error), and the drift/
            # partition checks depend on seeing it.
            # (#1044) Home members only: ``home`` has already taken out
            # the draw of the chargers ``ev_power`` read.
            # (#1394) Both sides as a 120 s mean: ``home`` mixes meter
            # reads up to ~20 s apart, so one cycle's subtraction meets a
            # plug's new draw against the house's old one. See
            # ``baseload_window``.
            from .baseload_window import BaseloadWindow, live_baseload
            _window = getattr(self, "_baseload_window", None)
            if not isinstance(_window, BaseloadWindow):
                _window = self._baseload_window = BaseloadWindow()
            _controlled_w = 0.0
            for device in _c.home_members(
                    self._surplus_controller._devices.values(),
                    _c.chargers_outside_home(_c.sem_ev_chargers(self), power)):
                try:
                    _controlled_w += float(device.observed_power_w() or 0.0)
                except (AttributeError, TypeError, ValueError):
                    continue
            energy.true_baseload_power = round(live_baseload(
                _window, _c.time.monotonic(),
                float(power.home_consumption_power or 0.0), _controlled_w), 1)
        except (AttributeError, TypeError) as e:
            _c._LOGGER.debug("Device runtime update failed: %s", e)

        # PV analytics (Phase 5)
        pv_data = _c.PVAnalyticsData()
        try:
            pv = self._pv_analyzer.update(
                daily_solar_kwh=energy.daily_solar,
                monthly_solar_kwh=energy.monthly_solar,
                current_solar_power_w=power.solar_power,
                forecast_today_kwh=forecast_data.forecast_today_kwh,
                monthly_hours=energy.monthly_hours,   # (#1508)
            )
            pv_data.pv_daily_specific_yield = pv.daily_specific_yield
            pv_data.pv_performance_vs_forecast = pv.performance_vs_forecast
            pv_data.pv_estimated_annual_degradation = pv.estimated_annual_degradation
            pv_data.pv_degradation_trend = pv.degradation_trend
            # (#422) Carry the attribution across too. Copying four of the
            # analyzer's thirteen fields is what left "why is degradation
            # blank?" unanswerable from a diagnostics dump.
            pv_data.pv_yield_path = pv.yield_path
            pv_data.pv_performance_path = pv.performance_path
            pv_data.pv_degradation_path = pv.degradation_path
            pv_data.pv_system_age_path = pv.system_age_path
        except (ValueError, TypeError, AttributeError) as e:
            _c._LOGGER.debug("PV analytics update failed: %s", e)

        # Energy assistant (Phase 6)
        assistant_data = _c.EnergyAssistantSensorData()
        try:
            # (#1046) the car's flows on the EV day — the hours "Today" counts.
            # None on the upgrade day: its rows start at the restart, so the
            # calendar flows say more.
            ev_flows = self._energy_calculator.ev_day_flows()
            if ev_flows is None:
                ev_flows = (energy_flows.solar_to_ev, energy_flows.grid_to_ev,
                            energy_flows.battery_to_ev)
            ev_solar, ev_grid, ev_battery = ev_flows
            assistant = self._energy_assistant.analyze(
                daily_solar_kwh=energy.daily_solar,
                daily_home_kwh=energy.daily_home,
                daily_ev_kwh=energy.daily_ev,
                daily_grid_import_kwh=energy.daily_grid_import,
                daily_grid_export_kwh=energy.daily_grid_export,
                daily_battery_export_kwh=energy.daily_grid_export_battery,
                daily_battery_charge_kwh=energy.daily_battery_charge,
                daily_battery_discharge_kwh=energy.daily_battery_discharge,
                solar_to_ev_kwh=ev_solar,
                grid_to_ev_kwh=ev_grid,
                battery_to_ev_kwh=ev_battery,
                self_consumption_rate=performance.self_consumption_rate,
                autarky_rate=performance.autarky_rate,
                current_price_level=tariff_data.tariff_price_level,
                forecast_remaining_kwh=forecast_data.forecast_surplus_kwh,
                forecast_tomorrow_kwh=forecast_data.forecast_tomorrow_kwh,
                best_surplus_window=forecast_data.best_surplus_window,
                peak_time_today=forecast_data.forecast_peak_time_today,
                battery_soc=power.battery_soc,
            )
            assistant_data.energy_optimization_score = assistant.optimization_score
            assistant_data.energy_tip = assistant.current_tip or "No recommendations"
            assistant_data.energy_tip_category = assistant.tip_category or "none"
            assistant_data.energy_ev_solar_percentage = assistant.ev_solar_percentage
        except (ValueError, TypeError, AttributeError) as e:
            _c._LOGGER.debug("Energy assistant update failed: %s", e)

        # Heat pump data (#437): populate ``registered`` from the
        # surplus controller's device list so the dashboard auto-hide
        # can distinguish "no controller registered" from "in NORMAL
        # state". When a HeatPumpController IS registered, its current
        # sg_ready_state / mode / boost flags will override below.
        registered_flag = (
            "heat_pump" in getattr(
                getattr(self, "_surplus_controller", None),
                "_devices",
                {},
            )
        )
        # #432: compute the registration status string + live entity
        # state attributes so users with non-standard SG-Ready wiring
        # (ESP relays, Shellies, Modbus-bridged template switches) can
        # self-diagnose via ``sensor.sem_heat_pump_registration_status``.
        # Reads the saved option values once per cycle + queries
        # ``hass.states.get()`` for each configured entity.
        hp_relay1 = self.config.get("heat_pump_relay1_entity") or None
        hp_relay2 = self.config.get("heat_pump_relay2_entity") or None
        hp_climate = self.config.get("heat_pump_climate_entity") or None

        def _entity_state(eid: _c.Optional[str]) -> _c.Optional[str]:
            """Return the live HA state of an entity, or "entity_missing"
            if the entity id is set but does not exist in ``hass.states``."""
            if not eid:
                return None
            st = self.hass.states.get(eid)
            return st.state if st else "entity_missing"

        if registered_flag:
            if hp_relay1 and hp_relay2 and hp_climate:
                _hp_status = "registered_sg_ready_and_climate"
            elif hp_relay1 and hp_relay2:
                _hp_status = "registered_sg_ready"
            elif hp_climate:
                _hp_status = "registered_climate_only"
            else:
                # Defensive — registration flag true but no config matches.
                # Surfaces as a useful "investigate" signal.
                _hp_status = "registered_unknown_mode"
        else:
            if hp_relay1 and not hp_relay2 and not hp_climate:
                _hp_status = "partial_sg_ready_only_relay1"
            elif hp_relay2 and not hp_relay1 and not hp_climate:
                _hp_status = "partial_sg_ready_only_relay2"
            else:
                _hp_status = "not_configured"

        relay1_state = _entity_state(hp_relay1)
        relay2_state = _entity_state(hp_relay2)
        climate_state = _entity_state(hp_climate)

        # v1.7.2-beta.2: surface the #421 audit's ``_last_*_path``
        # recorders to a user-visible diagnostic surface. The
        # controller already records these on every cycle; we just
        # publish them through. Falls back to ``"no_controller"`` when
        # heat-pump isn't registered so the diagnostic surface stays
        # consistent (vs missing keys).
        hp_controller = None
        if registered_flag and hasattr(self, "_surplus_controller"):
            hp_controller = self._surplus_controller._devices.get("heat_pump")

        def _hp_attr(name: str) -> _c.Optional[str]:
            if hp_controller is None:
                return "no_controller" if registered_flag else None
            return getattr(hp_controller, name, None)

        hp_current_temp: Optional[float] = None
        if hp_controller is not None:
            hp_current_temp = _c.asked_temperature(hp_controller)  # #1380

        # #570: wire the registered controller's LIVE SG-Ready state into
        # the sensor surface — the override the comment above promised but
        # that was never implemented. Without this, heat_pump_mode /
        # heat_pump_sg_ready_state / heat_pump_solar_boost stayed at the
        # dataclass defaults (normal / 2 / False) forever.
        hp_mode, hp_sg_state, hp_solar_boost = self._heat_pump_sensor_state(
            hp_controller
        )

        # (#769) Read the ledger row back out. The device booked the kWh
        # (#768) and the seam filed it; here it becomes four horizons plus
        # the SEM-caused split. ``shifted`` sums the SG-Ready states that
        # mean "SEM asked for this" — energy booked in NORMAL is energy the
        # pump's own thermostat would have taken anyway, and keeping the two
        # apart is what makes "SG-Ready shifted X kWh" a measurement.
        hp_ledger, hp_shifted_today, hp_shifted_total, hp_starts = (
            self._heat_pump_ledger_view(hp_controller))

        # (#1081 Slice A) heat's real price is price / COP, not the raw
        # electricity price — cheaper on a mild day than a cold one even
        # at the same rate. The device's own tariff (#812) if it has one,
        # else the house's; never invents a price when neither can say.
        try:
            self._feed_cop_learners()          # (#1081)
        except Exception:  # noqa: BLE001 — learning never costs a cycle
            _c._LOGGER.debug("COP learner failed", exc_info=True)
        _hp_cop, _hp_cop_source, _hp_cop_outdoor = self._heat_pump_cop_view(
            hp_controller)
        from .heat_cost import heat_pump_price as _heat_pump_price_fn
        _hp_price = None
        if hp_controller is not None:
            try:
                _dtariffs = getattr(
                    getattr(self, "_surplus_controller", None),
                    "device_tariffs", None)
                _hp_tariff = (_dtariffs.plan_tariff(hp_controller)
                             if _dtariffs is not None else None)
                _hp_price = _heat_pump_price_fn(
                    _hp_tariff, getattr(self, "_tariff_provider", None),
                    _c.dt_util.now())
            except Exception:  # noqa: BLE001 — a missing price is no price
                _hp_price = None
        from .heat_cost import cost_of_heat as _cost_of_heat_fn
        _hp_cost_of_heat = _cost_of_heat_fn(_hp_price, _hp_cop)

        heat_pump_data = _c.HeatPumpSensorData(
            heat_pump_registered=registered_flag,
            heat_pump_mode=hp_mode,
            heat_pump_sg_ready_state=hp_sg_state,
            heat_pump_solar_boost=hp_solar_boost,
            heat_pump_registration_status=_hp_status,
            heat_pump_relay1_entity=hp_relay1,
            heat_pump_relay2_entity=hp_relay2,
            heat_pump_climate_entity=hp_climate,
            heat_pump_relay1_state=relay1_state,
            heat_pump_relay2_state=relay2_state,
            heat_pump_climate_state=climate_state,
            heat_pump_activation_path=_hp_attr("_last_activation_path"),
            heat_pump_deactivation_path=_hp_attr("_last_deactivation_path"),
            heat_pump_relay_path=_hp_attr("_last_relay_path"),
            heat_pump_temperature_reading_path=_hp_attr("_last_temperature_reading_path"),
            heat_pump_offpeak_path=_hp_attr("_last_offpeak_path"),
            heat_pump_current_temperature=hp_current_temp,
            heat_pump_energy_today=hp_ledger["daily_kwh"],
            heat_pump_energy_month=hp_ledger["monthly_kwh"],
            heat_pump_energy_year=hp_ledger["yearly_kwh"],
            heat_pump_energy_total=hp_ledger["lifetime_kwh"],
            heat_pump_energy_shifted_today=hp_shifted_today,
            heat_pump_energy_shifted_total=hp_shifted_total,
            heat_pump_day_start=hp_starts.get("day"),
            heat_pump_month_start=hp_starts.get("month"),
            heat_pump_year_start=hp_starts.get("year"),
            heat_pump_energy_source=getattr(
                hp_controller, "daily_energy_source", "none"
            ) or "none",
            heat_pump_energy_measured=bool(getattr(
                hp_controller, "daily_energy_is_measured", False
            )),
            heat_pump_cop=_hp_cop,
            heat_pump_cop_source=_hp_cop_source,
            heat_pump_cop_outdoor_c=_hp_cop_outdoor,
            heat_pump_cost_of_heat=_hp_cost_of_heat,
        )

        # ── Hot water data (#454) ───────────────────────────────────
        # Same pattern as heat_pump_data above: pull live state from
        # the registered controller (if any) into a sensor dataclass
        # so the Diagnose modal + future UI surfaces show concrete
        # decision branches instead of black-box state.
        hw_controller = None
        hw_entity_cfg = self.config.get("hot_water_entity") or None
        if hasattr(self, "_surplus_controller"):
            hw_controller = self._surplus_controller._devices.get("hot_water")

        def _hw_attr(name: str) -> _c.Optional[str]:
            if hw_controller is None:
                return "no_controller" if hw_entity_cfg else None
            return getattr(hw_controller, name, None)

        hw_current_temp: Optional[float] = None
        hw_hours_since_leg: Optional[float] = None
        hw_leg_active: bool = False
        if hw_controller is not None:
            # #508 C1 — drive the legionella state machine every cycle.
            # check_legionella_cycle() had no production caller, so the
            # disinfection cycle never ran and hours_since_legionella was
            # pinned at the 999 sentinel forever. Running it each cycle
            # advances the hold-timer and fires completion correctly.
            if hasattr(hw_controller, "check_legionella_cycle"):
                try:
                    # (#1335) state only — layer 1 switches the run
                    await hw_controller.check_legionella_cycle(
                        good_hour=bool(getattr(self, "_legionella_good_hour", False)),
                        sun_holds=bool(getattr(self, "_legionella_sun_holds", False)),
                        cheap_hour=bool(getattr(self, "_legionella_cheap_hour", False)),
                        cheap_hours_left=self._legionella_cheap_hours_left(hw_controller))
                except Exception as e:  # noqa: BLE001 — never break the cycle
                    _c._LOGGER.debug("Legionella cycle check failed: %s", e)
            # (#1369) a due Legionella run skipped under the user's own stop:
            # say it once in Repairs, clear it when the stop no longer blocks
            try:
                from .repair_issues import (
                    clear_legionella_below_stop, raise_legionella_below_stop)
                _did = str(getattr(hw_controller, "device_id", "hot_water"))
                _blocked = (getattr(hw_controller, "legionella_blocked_by_stop", False) is True
                            and getattr(hw_controller, "_last_legionella_path", "") == "blocked_by_stop")
                _up = getattr(self, "_legionella_stop_repair_up", None)
                if _blocked and _up is not True:
                    raise_legionella_below_stop(
                        self.hass, _did,
                        name=str(getattr(hw_controller, "name", _did)),
                        stop_c=float(hw_controller.user_stop_c() or 0.0),
                        target_c=float(hw_controller.legionella_target_temp))
                    self._legionella_stop_repair_up = True
                elif (getattr(hw_controller, "legionella_blocked_by_stop", False) is not True
                      and _up is not False):
                    clear_legionella_below_stop(self.hass, _did)
                    self._legionella_stop_repair_up = False
            except Exception as e:  # noqa: BLE001 — never break the cycle
                _c._LOGGER.debug("Legionella stop repair failed: %s", e)
            # (#1396) the tank's own maximum is below the Legionella target:
            # say it in Repairs, clear it when the target fits
            try:
                from .repair_issues import (
                    clear_legionella_above_unit_max, raise_legionella_above_unit_max)
                _did = str(getattr(hw_controller, "device_id", "hot_water"))
                _max = getattr(hw_controller, "legionella_above_unit_max", None)
                _max = _max if isinstance(_max, (int, float)) and not isinstance(_max, bool) else None
                _up = getattr(self, "_legionella_max_repair_up", None)
                if _max is not None and _up is not True:
                    raise_legionella_above_unit_max(
                        self.hass, _did,
                        name=str(getattr(hw_controller, "name", _did)),
                        max_c=float(_max),
                        target_c=float(hw_controller.legionella_target_temp))
                    self._legionella_max_repair_up = True
                elif _max is None and _up is not False:
                    clear_legionella_above_unit_max(self.hass, _did)
                    self._legionella_max_repair_up = False
            except Exception as e:  # noqa: BLE001 — never break the cycle
                _c._LOGGER.debug("Legionella max repair failed: %s", e)
            # (#1369) heating that does not warm the tank is a fault
            if hasattr(hw_controller, "check_heating_works"):
                try:
                    changed = hw_controller.check_heating_works()
                    if changed is not None:
                        from .repair_issues import (
                            clear_heater_no_rise, raise_heater_no_rise)
                        did = str(getattr(hw_controller, "device_id", "hot_water"))
                        if changed:
                            raise_heater_no_rise(
                                self.hass, did,
                                name=str(getattr(hw_controller, "name", did)),
                                minutes=int(getattr(
                                    hw_controller, "HEAT_CHECK_MINUTES_USED", 120)),
                                temp_c=float(getattr(hw_controller, "heating_fault_temp", 0.0)))
                            _c._LOGGER.warning(
                                "%s drew power for two hours and did not warm",
                                getattr(hw_controller, "name", did))
                        else:
                            clear_heater_no_rise(self.hass, did)
                except Exception as e:  # noqa: BLE001 — never break the cycle
                    _c._LOGGER.debug("Heating check failed: %s", e)
            hw_current_temp = _c.asked_temperature(hw_controller)  # #1380
            try:
                hw_hours_since_leg = float(hw_controller.hours_since_legionella) if hasattr(hw_controller, "hours_since_legionella") else None
            except (ValueError, TypeError, AttributeError):
                hw_hours_since_leg = None
            hw_leg_active = bool(getattr(hw_controller, "_legionella_cycle_active", False))

        hot_water_data = _c.HotWaterSensorData(
            hot_water_registered=hw_controller is not None,
            hot_water_entity=hw_entity_cfg,
            hot_water_temperature_sensor=self.config.get("hot_water_temperature_sensor") or None,
            hot_water_current_temperature=hw_current_temp,
            hot_water_solar_target=(
                float(hw_controller.solar_target_temp) if hw_controller else None
            ),
            hot_water_legionella_target=(
                float(hw_controller.legionella_target_temp) if hw_controller else None
            ),
            hot_water_hours_since_legionella=hw_hours_since_leg,
            hot_water_legionella_cycle_active=hw_leg_active,
            hot_water_activation_path=_hw_attr("_last_activation_path"),
            hot_water_deactivation_path=_hw_attr("_last_deactivation_path"),
            hot_water_temperature_safety_path=_hw_attr("_last_temperature_safety_path"),
            hot_water_temperature_reading_path=_hw_attr("_last_temperature_reading_path"),
            hot_water_legionella_path=_hw_attr("_last_legionella_path"),
        )

        # #546 — KEBA failsafe Repair, ONLY in don't-arm mode
        # (``keba_arm_failsafe`` off). Default is managed-neutralize: SEM arms a
        # long non-tripping failsafe itself, so there's nothing for the user to
        # fix → no Repair. In don't-arm mode SEM leaves the box's failsafe alone,
        # so surface a Repair while it reads on (guides disabling it at the box).
        try:
            from . import repair_issues as _ri_fs
            if bool(self.config.get("keba_arm_failsafe", True)):
                # Managed mode (default) → SEM arms the failsafe itself; nothing
                # for the user to fix. Clear any stale Repair from a prior
                # don't-arm config.
                _ri_fs.clear_keba_failsafe_active(self.hass)
            else:
                # Don't-arm mode → SEM leaves the box's failsafe alone; surface a
                # Repair while it reads on so the user disables it at the charger.
                _keba_devs = [
                    d for d in (self._ev_devices or {}).values()
                    if str(getattr(d, "charger_service", "") or "").lower().startswith("keba.")
                ]
                if not _keba_devs and str(
                    getattr(self._ev_device, "charger_service", "") or ""
                ).lower().startswith("keba."):
                    _keba_devs = [self._ev_device]
                if _keba_devs:
                    _fs_on = _ri_fs.detect_keba_failsafe_state(self.hass)
                    if _fs_on is True:
                        # H1 — name the KEBA device, not just the first charger.
                        _ri_fs.raise_keba_failsafe_active(
                            self.hass, charger_name=_keba_devs[0].name,
                        )
                    elif _fs_on is False:
                        _ri_fs.clear_keba_failsafe_active(self.hass)
                    # _fs_on None (sensor absent/unavailable) → hold, don't clear.
                else:
                    # M1 — no KEBA configured (anymore) → clear stale Repair.
                    _ri_fs.clear_keba_failsafe_active(self.hass)
        except Exception as _e_fs:  # noqa: BLE001 — never fail the cycle over a repair
            _c._LOGGER.debug("KEBA failsafe repair check failed: %s", _e_fs)

        # #432 — relay unavailability tracking + Repair issue. Mirrors the
        # SensorReader pattern (``_sensor_unavailable_since``). Per-relay
        # outage timer; if a configured relay stays unavailable past the
        # 5-minute threshold, file a Repair so the user knows WHICH relay
        # to investigate (ESP / Shelly / Modbus template switch). Cleared
        # the moment the entity returns a real state.
        try:
            import time as _ri_time
            from . import repair_issues as _ri
            _now_mono = _ri_time.monotonic()
            if not hasattr(self, "_heat_pump_relay_unavailable_since"):
                self._heat_pump_relay_unavailable_since = {}
            tracked = self._heat_pump_relay_unavailable_since
            # v1.7.2-beta.5 (2026-06-08): one-time orphan sweep per
            # coordinator instance. Cleans repairs left behind from a
            # PRIOR config (e.g. user replaced `switch.old_entity` with
            # `switch.new_entity` — the old repair stayed stuck in the
            # registry because the per-cycle clear only addresses
            # currently-configured entities). RienduPre #448.
            if not getattr(self, "_heat_pump_orphan_sweep_done", False):
                _ri.clear_orphan_heat_pump_relay_repairs(
                    self.hass,
                    currently_configured_ids={
                        eid for eid in (hp_relay1, hp_relay2) if eid
                    },
                )
                self._heat_pump_orphan_sweep_done = True
            # v1.7.2-beta.2 (2026-06-07): the prior in-memory ``raised``
            # set was reset on every reload, so once a config change
            # cleared the underlying condition AFTER a reload, the
            # ``clear_*`` calls never fired and the Repair stuck in the
            # registry forever. ``async_create_issue`` and
            # ``async_delete_issue`` are both idempotent — call them
            # unconditionally based on current state. The only thing we
            # still need to track in-memory is the *since-when*
            # threshold for the unavailable timer.
            for slot, eid, state in (
                ("relay1", hp_relay1, relay1_state),
                ("relay2", hp_relay2, relay2_state),
            ):
                if not eid:
                    # No entity configured for this slot — clear any
                    # stale issue from before the config change and
                    # forget the timer.
                    _ri.clear_heat_pump_relay_unavailable(
                        self.hass, slot, eid or "",
                    )
                    continue
                key = f"{slot}:{eid}"
                is_bad = state in (None, "unavailable", "unknown", "entity_missing")
                if is_bad:
                    if key not in tracked:
                        tracked[key] = _now_mono
                    outage_s = _now_mono - tracked[key]
                    if outage_s >= _ri.UNAVAILABLE_REPAIR_THRESHOLD_S:
                        # Idempotent — re-raises with current minute
                        # count on every cycle past threshold; HA
                        # collapses identical creates.
                        _ri.raise_heat_pump_relay_unavailable(
                            self.hass, slot, eid,
                            minutes_unavailable=int(outage_s // 60),
                        )
                else:
                    tracked.pop(key, None)
                    # Idempotent — no-op if the issue isn't currently
                    # in the registry. Crucial across reloads.
                    _ri.clear_heat_pump_relay_unavailable(
                        self.hass, slot, eid,
                    )
            # Partial SG-Ready repair — fires when exactly one relay is
            # set with no climate fallback. Same idempotent pattern: no
            # in-memory flag, just always raise/clear based on current
            # status. ``_hp_status`` is already computed above from the
            # live config.
            partial = _hp_status in (
                "partial_sg_ready_only_relay1",
                "partial_sg_ready_only_relay2",
            )
            if partial:
                _ri.raise_heat_pump_partial_sg_ready(self.hass)
            else:
                _ri.clear_heat_pump_partial_sg_ready(self.hass)
            # (#801) A contact pointing at a text/number/select entity needs
            # BOTH values SEM must write. The config flow refuses to save one
            # of them empty, but the dashboard Config card writes each field
            # through set_option on its own — so the rule is enforced HERE,
            # against the live config, where both surfaces meet. Idempotent,
            # same as its siblings above.
            from ..consts.devices import CONTACT_VALUE_SERVICES as _CVS
            for _slot, _eid in (("relay1", hp_relay1), ("relay2", hp_relay2)):
                _missing = []
                if _eid and str(_eid).split(".", 1)[0] in _CVS:
                    for _kind in ("on", "off"):
                        if not str(self.config.get(
                                f"heat_pump_{_slot}_{_kind}_value") or "").strip():
                            _missing.append(_kind.upper())
                if _missing:
                    _ri.raise_heat_pump_contact_values_missing(
                        self.hass, contact=_slot, entity_id=_eid,
                        missing=" and ".join(_missing))
                else:
                    _ri.clear_heat_pump_contact_values_missing(
                        self.hass, contact=_slot)
        except Exception as e:  # noqa: BLE001 — never fail a cycle over a repair
            _c._LOGGER.debug("Heat-pump repair tracking failed: %s", e)

        # ── Hot water repair tracking (#454) ────────────────────────
        # Mirror of the heat-pump repair block. Two distinct Repair
        # surfaces:
        #   * boiler-control entity unavailable for >5 min
        #   * temperature sensor unavailable for >5 min
        # Both auto-raise/clear idempotently — no in-memory ``raised``
        # flag (lesson from beta.2/5 — flags don't survive reload).
        try:
            import time as _ri_time
            from . import repair_issues as _ri
            _now_mono = _ri_time.monotonic()
            if not hasattr(self, "_hot_water_unavailable_since"):
                self._hot_water_unavailable_since = {}
            tracked_hw = self._hot_water_unavailable_since
            # One-time orphan sweep per coordinator instance (catches
            # stale repairs from a prior config).
            if not getattr(self, "_hot_water_orphan_sweep_done", False):
                _ri.clear_orphan_hot_water_repairs(
                    self.hass,
                    currently_configured_entity=hw_entity_cfg,
                    currently_configured_temp_sensor=self.config.get(
                        "hot_water_temperature_sensor"
                    ) or None,
                )
                self._hot_water_orphan_sweep_done = True

            hw_temp_sensor_cfg = self.config.get("hot_water_temperature_sensor") or None
            for kind, eid in (
                ("entity", hw_entity_cfg),
                ("temp_sensor", hw_temp_sensor_cfg),
            ):
                if not eid:
                    # Slot not configured — defensive clear of any
                    # stale repair from before the config change.
                    if kind == "entity":
                        _ri.clear_hot_water_entity_unavailable(self.hass, eid or "")
                    else:
                        _ri.clear_hot_water_temperature_sensor_unavailable(self.hass, eid or "")
                    continue
                key = f"{kind}:{eid}"
                st = self.hass.states.get(eid)
                state_str = st.state if st else "entity_missing"
                is_bad = state_str in (None, "unavailable", "unknown", "entity_missing")
                if is_bad:
                    if key not in tracked_hw:
                        tracked_hw[key] = _now_mono
                    outage_s = _now_mono - tracked_hw[key]
                    if outage_s >= _ri.UNAVAILABLE_REPAIR_THRESHOLD_S:
                        mins = int(outage_s // 60)
                        if kind == "entity":
                            _ri.raise_hot_water_entity_unavailable(
                                self.hass, eid, minutes_unavailable=mins,
                            )
                        else:
                            _ri.raise_hot_water_temperature_sensor_unavailable(
                                self.hass, eid, minutes_unavailable=mins,
                            )
                else:
                    tracked_hw.pop(key, None)
                    if kind == "entity":
                        _ri.clear_hot_water_entity_unavailable(self.hass, eid)
                    else:
                        _ri.clear_hot_water_temperature_sensor_unavailable(self.hass, eid)
        except Exception as e:  # noqa: BLE001 — never fail a cycle over a repair
            _c._LOGGER.debug("Hot-water repair tracking failed: %s", e)

        # Phase 8: Consumption/solar predictor (#3)
        try:
            now = _c.dt_util.now()
            # (#1082) the hour's temperature teaches the load-per-degree
            # slope always; the plans use it only behind the soak flag
            _t_now = self._outdoor_temperature_or_none()
            self._predictor.set_temperature(
                self._temperature_at,
                bool((self.config or {}).get(_c.CONF_TEMPERATURE_LOAD_FORECAST,
                                             _c.DEFAULT_TEMPERATURE_LOAD_FORECAST)))
            self._maybe_refresh_temperature_forecast()
            self._predictor.observe(
                now,
                consumption_w=power.home_consumption_power,
                solar_w=power.solar_power,
                temp_c=_t_now,
            )
            # Feed EV consumption predictor (#106) — deduplicates by day
            if hasattr(energy, "daily_ev") and energy.daily_ev > 0:
                self._predictor.observe_ev(now, energy.daily_ev)
        except (ValueError, TypeError) as e:
            _c._LOGGER.debug("Predictor observation failed: %s", e)

        return (
            forecast_data, tracker_data, tariff_data, surplus_data,
            pv_data, assistant_data, heat_pump_data,
            hot_water_data,
        )

    def _warn_empty_forecast(self, forecast_data, today_s) -> None:
        """(#1502, class 86) Say once a day that the day's forecast could
        not be recorded — not while the forecast is still loading.

        After a restart the forecast integration loads after SEM, and until
        then every value reads 0. The record is tried again each cycle, so a
        warning on each try wrote one line per cycle on every restart, and
        all day on a home with no forecast. An empty read counts only once
        Home Assistant runs and it has stayed empty for
        ``UNAVAILABLE_REPAIR_THRESHOLD_S`` (the wait a missing sensor gets
        before its Repair); then one warning per day. The wait
        (``_forecast_empty_since``: day, monotonic start) belongs to one
        day, so each day waits again — also the day after a restart's wait.
        """
        from . import repair_issues as _ri
        from .forecast_reader import ha_is_running

        values = (
            getattr(forecast_data, "forecast_today_kwh", None),
            getattr(forecast_data, "forecast_tomorrow_kwh", None),
            getattr(forecast_data, "forecast_d2_kwh", None),
        )
        waited = None
        if ha_is_running(getattr(self, "hass", None)):
            now = _c.time.monotonic()
            since = getattr(self, "_forecast_empty_since", None)
            # Each day waits on its own: a source that is back a minute
            # after midnight has not failed the new day.
            if since is None or since[0] != today_s:
                since = self._forecast_empty_since = (today_s, now)
            waited = now - since[1]
        else:
            self._forecast_empty_since = None   # not started: wait again
        if waited is None or waited < _ri.UNAVAILABLE_REPAIR_THRESHOLD_S:
            _c.log_on_change(
                _c._LOGGER, f"forecast_ledger_wait:{today_s}", _c.logging.DEBUG,
                "#778 ledger: no forecast to record for %s yet — waiting for "
                "it to load (today=%r tomorrow=%r d2=%r)", today_s, *values)
            return
        if getattr(self, "_forecast_empty_warned_day", None) == today_s:
            return
        self._forecast_empty_warned_day = today_s
        _c._LOGGER.warning(
            "#778 ledger: nothing recorded for %s — the solar forecast read "
            "0 for %d+ minutes: today=%r tomorrow=%r d2=%r",
            today_s, _ri.UNAVAILABLE_REPAIR_THRESHOLD_S // 60, *values)

    def _record_forecast_horizons(
        self, forecast_data, energy, now_time, power=None,
    ) -> None:
        """(#778) Keep the per-horizon forecast ledger up to date.

        Records what we believe today about today, tomorrow and the day after,
        and settles today with what the sun has actually delivered so far. The
        settle is deliberately every-cycle and idempotent: the last value
        written before midnight is the day's final figure, which needs no
        rollover hook and cannot be lost to a restart at 23:59.
        """
        from datetime import timedelta

        from .forecast_ledger import ForecastLedger

        led = getattr(self, "_forecast_ledger", None)
        if led is None:
            raw = {}
            if self._storage is not None:
                try:
                    raw = self._storage.get_forecast_ledger_state() or {}
                except Exception:  # noqa: BLE001
                    raw = {}
            led = ForecastLedger.from_dict(raw)
            self._forecast_ledger = led

        today = now_time.date()
        today_s = str(today)

        # Settle today with what has actually arrived (idempotent). (#1022)
        # A day the solar input was dark for is marked, not settled.
        actual = getattr(energy, "daily_solar", None)
        dark_min = getattr(power, "solar_downtime_min_today", 0.0)
        if actual is not None and led.settle_day(today_s, actual, dark_min):
            self._persist_forecast_ledger(led)

        # Record the horizons once a day — once SUCCESSFULLY, which is not the
        # same thing. The first version marked the day done before knowing
        # whether anything had been recorded, so a restart on a cycle where the
        # forecast was not yet populated burned that day permanently: the rig
        # showed `horizons=[]` against a settled actual, for a day whose
        # forecast was sitting right there.
        if getattr(self, "_forecast_ledger_day", None) != today_s:
            horizons = (
                (0, getattr(forecast_data, "forecast_today_kwh", None)),
                (1, getattr(forecast_data, "forecast_tomorrow_kwh", None)),
                (2, getattr(forecast_data, "forecast_d2_kwh", None)),
            )
            # (#1507, class 86) A figure read while the right forecast still
            # loads is not the day's figure: a source read in place of a
            # higher or a chosen one, or one roof of two. A restart records
            # the day again, and the record then stands until tomorrow. Wait
            # as the plan waits (``forecast_ready_for_plan``, at most its ten
            # minutes). An empty read does not wait here: it goes on to
            # #1502's warning, which has a wait of its own.
            loading = (any(value for _h, value in horizons)
                       and not _c.forecast_ready_for_plan(self))
            recorded = 0
            for horizon, value in (() if loading else horizons):
                # 0.0 means "this source does not publish that far" — recording
                # it as a forecast of nothing would teach the ledger a lie.
                if value:
                    led.record(str(today + timedelta(days=horizon)), horizon, value)
                    recorded += 1
            if recorded:
                self._forecast_ledger_day = today_s
                _c._LOGGER.info(
                    "#778 ledger: recorded %d horizon(s) for %s "
                    "(today=%s tomorrow=%s d2=%s)",
                    recorded, today_s,
                    getattr(forecast_data, "forecast_today_kwh", None),
                    getattr(forecast_data, "forecast_tomorrow_kwh", None),
                    getattr(forecast_data, "forecast_d2_kwh", None),
                )
            elif not loading:
                self._warn_empty_forecast(forecast_data, today_s)
            if recorded and self._storage is not None:
                try:
                    self._storage.set_forecast_ledger_state(led.to_dict())
                except (AttributeError, TypeError, ValueError) as _se:
                    _c._LOGGER.warning("forecast ledger not persisted: %s", _se)

        # (#822) The same question, asked of every installed source.
        #
        # Users install two or three forecast integrations to find out which
        # one is right for their roof, and SEM has been picking one and
        # ignoring the rest. The obvious comparison — put their numbers side
        # by side — is worthless: on the dev rig they read 125.6 / 47.2 / 20.0
        # kWh for one day, and that 6x spread was three DIFFERENT CONFIGURED
        # ARRAYS, not three opinions. SEM cannot see how a third-party
        # integration was configured, so it cannot normalise them.
        #
        # What it can do is score each against what the roof actually
        # produced — exactly what the ledger above already does for the active
        # source. One ledger per source, same settle, same trust maths: a
        # source configured for the wrong array scores badly and says so, and
        # the answer is measured rather than assumed.
        try:
            self._record_source_ledgers(now_time, energy, today_s, today, dark_min)
        except Exception:  # noqa: BLE001 — comparison never costs a cycle
            _c._LOGGER.debug("source ledgers skipped", exc_info=True)

        # (#778 phase 1) Publish the evidence, act on none of it. These are the
        # quantities honestly computable today; the spendable budget itself
        # waits for the day ledger's refill term (phase 3), because publishing
        # it from a raw forecast would systematically over-promise.
        def _round_or_none(value, digits):
            """Round for publication, preserving an honest None."""
            return None if value is None else round(float(value), digits)

        from .measured_capacity import measured_capacity, capacity_progress

        tracker = getattr(self, "_battery_night", None)
        cap = None
        try:
            # `sealed` is a METHOD, not a property (the sibling reader 25
            # lines below says so, having been bitten once already). Passing
            # it uncalled handed measured_capacity a bound method, which
            # raises on iteration — and the blanket except below turned that
            # into "no verdict yet", so the card read "Learning · 7 / 5
            # Nights" forever: progress counted the real records, the verdict
            # never saw them. Spotted from the dashboard, 30.08.
            _recs = None
            if tracker is not None:
                _recs = (tracker.sealed() if callable(tracker.sealed)
                         else tracker.sealed)
            cap = measured_capacity(_recs)
        except (AttributeError, TypeError, ValueError) as err:
            # NARROWED and LOUD (audit, 30.08). The bug above was caught by
            # a bare ``except Exception`` that turned it into "no verdict
            # yet", and the card read "Learning · 7 / 5 Nights" for months
            # while the verdict silently never resolved. Leaving the same
            # handler in place ten lines under its own postmortem would keep
            # the next instance just as quiet — and a recurrence is not
            # cosmetic: ``usable_kwh`` falls back to the NAMEPLATE, which
            # spendable_budget's docstring calls failing in the dangerous
            # direction, selling energy the pack does not have.
            _c._LOGGER.warning(
                "Battery capacity verdict FAILED — falling back to the "
                "configured nameplate, which sizes every budget against a "
                "pack that may not exist (#778/#873): %s", err, exc_info=True,
            )
            cap = None

        nameplate = self.config.get("battery_capacity_kwh")
        drift = None if cap is None else cap.drift_vs(nameplate)

        # (#778 phases 3-4) Assemble the budget from measured inputs. Every
        # term prefers evidence over configuration and falls back honestly:
        #   capacity  — measured kWh/% if enough qualifying nights, else the
        #               configured nameplate;
        #   need      — the high-percentile observed drain (the learner-safe
        #               envelope), else None, which spends nothing;
        #   refill    — tomorrow's forecast AFTER the house and committed
        #               demands, trust-scaled per horizon, never the raw scalar.
        from .measured_capacity import expected_overnight_need
        from .refill_estimate import (
            committed_ev_demand_kwh,
            estimate_refill,
        )
        from .spendable_budget import spendable_budget

        # `sealed` is a METHOD on BatteryNightTracker, not a property — reading
        # it without calling handed measured_capacity a bound method and every
        # sensor went unavailable. Caught on .175 only because the handler above
        # was narrowed to WARNING; as a DEBUG line it was invisible.
        sealed = []
        try:
            if tracker is not None:
                sealed = tracker.sealed() if callable(tracker.sealed) else tracker.sealed
        except (AttributeError, TypeError):
            sealed = []

        usable_kwh = cap.usable_kwh if cap is not None else _c._f_or_none(nameplate)
        need_kwh = expected_overnight_need(sealed)
        # (#925 audit, then SEEN on .175 07.09) `battery_soc` is 0.0 by
        # dataclass default and never None — the twin flag is the only way
        # to know it was read. Ungated, a dark SOC computed the whole
        # budget against a literal 0 %, and the rig showed exactly that:
        # `sensor.sem_battery_soc` unavailable, and the published reason
        # reading "nothing spendable — tonight's own load needs all 0.0 kWh
        # stored" with a confident dynamic_floor_pct beside it. Both
        # dawn_headroom_kwh() and spendable_budget() HAVE an honest
        # "SOC unknown" branch; neither could ever be reached.
        #
        # It fails safe numerically — the reserve always exceeds a stored
        # zero, so the answer is 0.0 either way — but a number a user
        # cannot explain is one they will not trust, which is the module's
        # own rule 5. `_run_charge_pacing` sixty lines away already asks
        # this question correctly.
        soc_now = (
            None if getattr(power, "battery_soc_unavailable", False)  # DARK-SOC: action — spendable rule 4, an unknown input spends nothing; a blink costs one cycle's budget (#934, decision)
            else getattr(power, "battery_soc", None))

        # (#778, found live on .175 30.08) The room that answers "will
        # tomorrow put the spend back" is the room at DAWN, after the
        # overnight draw — not the room at sunset. Measuring it now zeroed
        # the refill for a FULL pack, which is the one case where spending
        # is provably free, and made spendable non-monotonic in SOC (95 %
        # spent 0.75 kWh, 100 % spent 0.00). One expression, in one place,
        # with its own tests: see refill_estimate.dawn_headroom_kwh.
        from .refill_estimate import dawn_headroom_kwh
        headroom = dawn_headroom_kwh(usable_kwh, soc_now, need_kwh)

        refill = estimate_refill(
            getattr(forecast_data, "forecast_tomorrow_kwh", None),
            house_tomorrow_kwh=need_kwh,
            # (#778) The FLEET's claim, not one global key — see
            # committed_ev_demand_kwh. A multi-charger install used to commit
            # one car's worth of demand for the whole fleet, overstating what
            # tomorrow refills and therefore what tonight may spend.
            committed_demand_kwh=committed_ev_demand_kwh(self.config),
            pack_headroom_kwh=headroom,
            trust=led.trust(1),
        )

        budget = spendable_budget(
            soc_pct=soc_now,
            usable_capacity_kwh=usable_kwh,
            overnight_need_kwh=need_kwh,
            expected_refill_kwh=refill.refill_kwh,
            # A dict default does NOT fire when the key is present holding
            # null, which is how an install that never set a reserve looks.
            # Pass the absence through and let spendable_budget name what
            # silence means, in one place.
            static_floor_pct=_c._fleet_reserve_or(   # (#1362) the packs' own
                self, self.config.get("battery_reserve_soc")),
            # Absences pass through; spendable_budget names what silence
            # means, in one place, for all three tunables.
            pessimism=self.config.get("forecast_pessimism"),
            discharge_efficiency=self.config.get("battery_discharge_efficiency"),
            # (Build 0) measured trust on the refill relaxes the default
            # pessimism to 1.0 — the p20 measurement does that job now.
            refill_trusted=bool(getattr(refill, "trusted", False)),
        )

        # (#778 phase 6) The state a card renders, published rather than
        # inferred. See planning_phase for why the reason strings must not be
        # matched on.
        from .measured_capacity import MIN_NEED_SAMPLES, usable_nights
        # (2.1 audit, item 3) The reason to wait, shown while waiting: with
        # hindsight, how much of last night's stored energy was genuinely
        # surplus — the pack ended above its floor by that much. Same
        # arithmetic as the budget, with the actual drain in place of the
        # forecast and no forecast margin: a demonstration, not a promise.
        last_surplus, last_date = None, None
        try:
            from .spendable_budget import spendable_budget as _sb
            for _r in reversed(sealed or []):
                if not _r.get("trainable") or _r.get("reserve_hit"):
                    continue
                _hind = _sb(
                    soc_pct=_r.get("soc_start"),
                    usable_capacity_kwh=usable_kwh,
                    overnight_need_kwh=_r.get("drain_kwh"),
                    expected_refill_kwh=1e9,
                    static_floor_pct=_c._fleet_reserve_or(   # (#1362)
                        self, self.config.get("battery_reserve_soc")),
                    pessimism=1.0,
                    discharge_efficiency=self.config.get(
                        "battery_discharge_efficiency"),
                    refill_trusted=True,
                )
                last_surplus = round(max(0.0, _hind.spendable_kwh), 2)
                last_date = _r.get("date")
                break
        except Exception:  # noqa: BLE001 — a demonstration never costs a cycle
            last_surplus, last_date = None, None
        from .forecast_ledger import MIN_SAMPLES_FOR_TRUST
        from .planning_phase import planning_phase

        phase = planning_phase(
            nights_sealed=usable_nights(sealed),
            nights_required=MIN_NEED_SAMPLES,
            overnight_need_kwh=need_kwh,
            usable_capacity_kwh=usable_kwh,
            spendable_kwh=budget.spendable_kwh,
        )

        self._planning_evidence = {
            "planning_phase": phase,
            "battery_last_night_surplus_kwh": last_surplus,
            "battery_last_night_date": last_date,
            # The progress a user watches while the evidence accrues. Without
            # these the learning state is a bare 0.0, which reads as "nothing
            # to spend" rather than "not measured yet".
            # The count the GATE uses, not the raw record length: a night
            # sealed twice, or sealed untrainable, is not progress.
            "nights_sealed": usable_nights(sealed),
            "nights_recorded_raw": len(sealed),
            "nights_required": MIN_NEED_SAMPLES,
            "forecast_days_d1": led.settled_samples(1),
            "forecast_days_d2": led.settled_samples(2),
            "forecast_days_required": MIN_SAMPLES_FOR_TRUST,
            # False means no source publishes this horizon at all — a fact
            # that never resolves by waiting, unlike thin evidence.
            "forecast_d1_available": led.has_horizon(1),
            "forecast_d2_available": led.has_horizon(2),
            # (#884) The three-state answer the card needs. `available`
            # is kept for older cards, but it cannot tell "no records
            # yet" from "this source has none" — which is how a fresh
            # install got told its provider does not publish d2.
            "forecast_d1_state": led.horizon_state(1),
            "forecast_d2_state": led.horizon_state(2),
            "forecast_d2_path": getattr(
                forecast_data, "forecast_d2_path", "unknown"),
            "battery_measured_capacity_kwh": None if cap is None else cap.usable_kwh,
            "battery_capacity_kwh_per_pct": None if cap is None else cap.kwh_per_pct,
            # (#778) progress counts what already qualifies — the verdict
            # is None below MIN_SAMPLES and must not drag the count to 0
            "battery_capacity_samples": capacity_progress(sealed),
            "battery_capacity_drift_pct": (
                None if drift is None else round(drift * 100.0, 1)),
            "battery_capacity_reason": (
                "not enough qualifying nights yet" if cap is None else cap.reason),
            # Trust stays None until a horizon has earned it — never a
            # confident-looking 1.0 (see forecast_ledger).
            # Rounded at the publisher (bug class 51): trust is a ratio a
            # person reads as a percentage, and 0.840207806207237 churns a
            # recorder row on every cycle for digits nobody can act on.
            "forecast_trust_d1": _round_or_none(led.trust(1), 3),
            "forecast_trust_d2": _round_or_none(led.trust(2), 3),
            # (#778) The budget itself — still driving nothing. Published so a
            # season of mornings can judge it before it is allowed to spend.
            "battery_overnight_need_kwh": need_kwh,
            "battery_expected_refill_kwh": refill.refill_kwh,
            "battery_refill_clipped_kwh": refill.clipped_kwh,
            "battery_refill_reason": refill.reason,
            "battery_spendable_kwh": budget.spendable_kwh,
            "battery_dynamic_floor_pct": budget.floor_pct,
            "battery_spendable_reason": budget.reason,
        }
