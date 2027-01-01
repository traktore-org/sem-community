"""The battery cycle around ``decide_battery`` and ``actuate_battery``: the
per-cycle battery pipeline, the end of the manual battery modes and the
battery session tracking.

Moved out of ``coordinator.py`` as a pure move (#1463): the method bodies
are unchanged except that every name they used from ``coordinator.py``'s
module namespace is read as ``_c.<name>``. That keeps each lookup going
through coordinator.py at call time, exactly as before, so behaviour, log
names and tests that patch coordinator-module attributes stay the same.
Names coordinator.py no longer uses itself are imported here.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from . import coordinator as _c
from .home_battery_size import saved_home_size
from .charger_types import assist_min_surplus_w

if TYPE_CHECKING:  # annotations only (strings under __future__)
    from typing import Dict

    from .battery_adapters.base import BatteryControlAdapter
    from .types import PowerReadings, EnergyTotals
    from .charger_types import BatteryRuntime
    from .coordinator_host import CoordinatorHost as _TypedHost
else:
    _TypedHost = object


class BatteryCycleMixin(_TypedHost):
    """The battery half of the cycle; mixed into ``SEMCoordinator``."""

    def _finish_manual_battery_modes(
        self, battery_items: list[tuple[str, BatteryRuntime]], soc_read: dict[str, Any], count: int,
        power_read: 'dict[str, Any] | None' = None, site: tuple[float, float] | None = None,
    ) -> None:
        """(#1131) Put a battery back on Auto when its manual job is done.

        Force charge stayed on at 100 %: the house took 1 % and SEM bought it
        back from the grid at once, for as long as nobody changed the mode.
        Force discharge did the same at the reserve with the next day's sun.
        Each is one job; ``manual_mode_done`` says when it is finished.

        A mode write, not a command — the same as picking Auto by hand, so the
        cycle that follows decides as Auto and stops the forced op SEM
        started (#1066). It reads the user's mode. The store written is the
        one ``_per_battery_config`` reads, so the control on screen shows it.

        One control, one job: with a per-battery select each battery ends its
        own mode; the one shared select ends only when EVERY battery it drives
        is done (review: b1 full must not stop b2's charge at 60 %). The done
        state must hold ``BATTERY_SOC_STEP_CONFIRM_READS`` cycles in a row, so
        one bad read (a unit's 0 % blink) does not end a sale for good.

        (#1164) A pack whose inverter stops below 100 % never got there, so
        its Force charge never ended. A charge is also done once the pack
        has taken no more for ``MANUAL_CHARGE_STALL_S`` at a high level,
        while SEM's charge was on (``charge_stall_read``). The window runs
        on this cycle's readings against what the actuator last sent: the
        command before this cycle is what the pack was answering.
        ``power_read`` says, per battery id, whether that battery's own
        power sensor was read; the window ends on any other answer. So does
        a gap of more than ``MANUAL_CHARGE_STALL_GAP_S`` between two checks.
        (#1167) It is a map and nothing else: one fleet flag let a dark
        sensor on one pack stop the check of every pack.

        (#1166) A pack whose inverter stops it below 90 % stalls from its
        own end level (``battery_charge_end_soc_entity``, per battery) less
        a small margin; with no level read, 90 % as before.

        (#1165) A sale ends the same way when the inverter stops it above
        the reserve (its own lower level): the pack sends no more while the
        home buys from the grid with no sun (``sale_stall_read``). ``site``
        is this cycle's ``(grid import W, sun W)``, or ``None`` when those
        reads are no measurement. It is the home's, not a pack's: it says
        no export limit can be what holds the pack back.
        """
        from .decide_battery import (
            charge_stall_read, charge_stall_soc, charge_stall_step, forced_ops,
            manual_mode_done, sale_stall_read, sale_stall_step,
        )
        from ..consts.core import BATTERY_SOC_STEP_CONFIRM_READS
        if self.config_entry is None or not battery_items:
            self._manual_charge_stalls: dict[str, Any]
            self._manual_charge_stalls = {}
            self._manual_sale_stalls: dict[str, Any]
            self._manual_sale_stalls = {}
            return          # too early to persist anything
        streaks = getattr(self, "_manual_done_streaks", None)
        if not isinstance(streaks, dict):
            self._manual_done_streaks: dict[Any, Any]
            streaks = self._manual_done_streaks = {}
        per_battery = _c.has_per_battery_controls(self, count)
        if per_battery and count < 2:
            # A cold start runs one synthetic battery on the fleet level
            # while the per-battery selects own each unit: no unit's level
            # is known, so no unit's job is finished.
            streaks.clear()
            self._manual_charge_stalls = {}
            self._manual_sale_stalls = {}
            return
        stalls = getattr(self, "_manual_charge_stalls", None)
        stalls = stalls if isinstance(stalls, dict) else {}
        sales = getattr(self, "_manual_sale_stalls", None)
        sales = sales if isinstance(sales, dict) else {}
        power_read = power_read if isinstance(power_read, dict) else {}
        adapters = getattr(self, "_battery_adapters", None)
        adapters = adapters if isinstance(adapters, dict) else {}
        # Observer sends nothing, so nothing was asked of the pack.
        commands = not bool(getattr(self, "_observer_mode", False))
        now_s = _c._manual_stall_clock()
        from . import plan_override as _po
        _ov_now = _c.dt_util.now()
        _ovs = getattr(self, "_plan_overrides", None)
        _ovs = _ovs if isinstance(_ovs, dict) else {}
        new_stalls: dict[str, Any] = {}
        new_sales: dict[str, Any] = {}
        stalled_ids: set[str] = set()
        done: list[Any] = []

        def _asked(adapter: Any, attr: str) -> float:
            # What actuate_battery last SENT this battery (0 when it sent a
            # stop, held one, or sent anything else).
            w = getattr(adapter, attr, 0.0)
            return (0.0 if isinstance(w, bool) or not isinstance(w, (int, float))
                    else w)

        def _own_limit(adapter: Any) -> float:
            # (#1165 review) The discharge limit SEM last wrote (-1: none).
            # A value that is no number may be a limit: read it as 0 W.
            # One entity for both the limit and the sale power the adapter
            # really writes is the sale's own register: the sale wrote over
            # that limit (#1175). A sale by a service writes no entity.
            sale_eid = getattr(adapter, "sale_setpoint_entity", None)
            sale_eid = sale_eid() if callable(sale_eid) else ""
            limit_eid = getattr(adapter, "_discharge_control_entity", None)
            if limit_eid and limit_eid == sale_eid:
                return -1.0
            w = getattr(adapter, "last_discharge_limit_w", -1.0)
            return (0.0 if isinstance(w, bool) or not isinstance(w, (int, float))
                    else w)

        for idx, (battery_id, runtime) in enumerate(battery_items):
            cfg = self._per_battery_config(idx, count)
            mode = str(cfg.get("battery_mode", "auto") or "auto").lower()
            soc = getattr(runtime, "last_known_soc", None)
            is_read = bool(soc_read.get(battery_id, False))
            own_w = getattr(runtime, "last_known_w", None)
            own_power_read = power_read.get(battery_id) is True
            adapter = adapters.get(battery_id)
            stalled = False
            # (#1085) A one-off "force" rides the same road as Force charge,
            # so it must end the same way: at the target, or on a stall.
            _ov = _po.active_override(_ovs, battery_id, _ov_now)
            by_override = (_ov is not None and _ov.action == "force"
                           and mode != "off")
            if mode == "force_charge" or by_override:
                window, stalled = charge_stall_step(
                    stalls.get(battery_id), now_s, soc, charge_stall_read(
                        soc, own_w, soc_read=is_read,
                        power_read=own_power_read,
                        asked_w=_asked(adapter, "_sem_charge_asked_w"),
                        sem_charging=(forced_ops(adapter)[0]
                                      if commands else None),
                        stall_soc=charge_stall_soc(
                            self._charge_end_soc(cfg))))
                if window is not None:
                    new_stalls[battery_id] = window
            elif mode == "force_discharge":
                window, stalled = sale_stall_step(
                    sales.get(battery_id), now_s, soc, sale_stall_read(
                        soc, own_w, soc_read=is_read,
                        power_read=own_power_read,
                        asked_w=_asked(adapter, "_sem_discharge_asked_w"),
                        sem_selling=(forced_ops(adapter)[1]
                                     if commands else None),
                        site=site, limit_w=_own_limit(adapter)))
                if window is not None:
                    new_sales[battery_id] = window
            if stalled:
                stalled_ids.add(battery_id)
            done.append((mode, manual_mode_done(
                mode, soc, soc_read=is_read, reserve=_c.reserve_soc_of(cfg),
                charge_stalled=stalled and mode == "force_charge",
                sale_stalled=stalled and mode == "force_discharge")))
            if by_override:
                okey = ("override", battery_id)
                if manual_mode_done("force_charge", soc, soc_read=is_read,
                                    reserve=_c.reserve_soc_of(cfg),
                                    charge_stalled=stalled):
                    n_ov = streaks.get(okey, (None, 0))[1] + 1
                    if n_ov >= BATTERY_SOC_STEP_CONFIRM_READS:
                        streaks.pop(okey, None)
                        self._plan_overrides = _po.clear_override(
                            self._plan_overrides, battery_id)
                        if self._storage is not None:
                            self._storage.set_plan_overrides(
                                _po.serialize(self._plan_overrides))
                        _c._LOGGER.info(
                            "Battery %s: forced charge finished at %s%% — "
                            "plan override ended (#1085)", battery_id, soc)
                    else:
                        streaks[okey] = ("force_charge", n_ov)
                else:
                    streaks.pop(okey, None)
        self._manual_charge_stalls = new_stalls
        self._manual_sale_stalls = new_sales
        # Each control and the batteries it drives.
        groups = ({idx: [idx] for idx in range(len(done))} if per_battery
                  else {None: list(range(len(done)))})
        for key, members in groups.items():
            mode = done[members[0]][0]
            if not all(done[i][1] for i in members):
                streaks.pop(key, None)
                continue
            prev_mode, prev_n = streaks.get(key, (None, 0))
            n_reads = prev_n + 1 if prev_mode == mode else 1
            if n_reads < BATTERY_SOC_STEP_CONFIRM_READS:
                streaks[key] = (mode, n_reads)
                continue
            streaks.pop(key, None)
            from .. import persist_global_option, persist_per_battery_option
            if key is None:
                persist_global_option(
                    self.hass, self.config_entry, self, "battery_mode",
                    _c.DEFAULT_BATTERY_MODE)
            else:
                slugs = getattr(self, "battery_control_slugs", None)
                n = max(count, len(slugs) if isinstance(slugs, tuple) else 0)
                persist_per_battery_option(
                    self.hass, self.config_entry, self, key, "battery_modes",
                    _c.DEFAULT_BATTERY_MODE, n)
            _c._LOGGER.info(
                "Battery %s: %s finished at %s%s — mode back to %s (#1131)",
                "all" if key is None else battery_items[key][0], mode,
                ", ".join(f"{float(battery_items[i][1].last_known_soc):.0f}%"
                          for i in members),
                ((" (the pack took no more charge, #1164)"
                  if mode == "force_charge" else
                  " (the pack sent no more, #1165)")
                 if any(battery_items[i][0] in stalled_ids for i in members)
                 else ""),
                _c.DEFAULT_BATTERY_MODE)
            for i in members:
                self._manual_charge_stalls.pop(battery_items[i][0], None)
                self._manual_sale_stalls.pop(battery_items[i][0], None)

    async def _run_battery_pipeline(self, power: PowerReadings, energy: EnergyTotals, charging_state: str) -> None:
        """Per-cycle battery control via decide_battery + actuate_battery.

        Replaces the legacy 7.5c + 7.5d hooks
        (``_apply_battery_discharge_protection`` from
        the deleted BatteryProtectionMixin (#624) + ``_execute_battery_charge_scheduler``)
        with the unified per-device-primary pipeline mirroring the EV
        side rebuild (PR #358).

        Pipeline (one iteration per battery in ``power.batteries``):
          1. (Re-)evaluate the scheduler if it's time (preserved verbatim
             from the legacy hook). Fires ONCE per cycle — the scheduler
             plans against the fleet, not per battery.
          2. For each battery_id in ``power.batteries`` (or a synthetic
             ``"primary"`` entry on legacy single-battery installs):
                a. Build a :class:`BatteryView` from per-battery runtime
                   + the shared scheduler decision + fleet context.
                b. ``decide_battery(view)`` → :class:`BatteryDecision`.
          3. Once every battery has decided, ``actuate_batteries`` sends
             each decision through ``actuate_battery(decision, adapter)``,
             with one writer per shared discharge limit entity (#1178).

        Adapters are cached per-battery in ``self._battery_adapters``
        (#375) — keyed by ``battery_id`` so brand-specific hysteresis
        state (``last_discharge_limit_w``) doesn't leak between
        batteries. Recreating each cycle would lose that state.

        Single-battery installs (the 99% case today) see exactly one
        loop iteration and the same actuation pattern as v1.7.0 —
        the only difference is the adapter cache is now a dict-of-one
        keyed by ``"primary"``.
        """
        # (#923) No battery module, no battery control. With the battery
        # ABSENT SEM reads no SOC and no power, and a brand adapter
        # auto-detected from a loaded inverter integration would act blind —
        # "limit discharge 0 W, SoC unknown", seen live on .175 with the
        # battery removed. PRESENT and UNKNOWN run exactly as before.
        if _c.presence_of(self).get(_c.Module.BATTERY) is _c.Presence.ABSENT:
            self._last_battery_decisions: dict[str, Any]
            self._last_battery_decisions = {}
            # (#1498) A cut saved before the battery went away is still put
            # back; before, the release was never sent and the store stayed
            # "engaged". No NEW cut: an adapter cached while the answer was
            # still UNKNOWN (#1499: the first refresh has the answer now) is
            # not SEM's to cut with, so the cut is refused, not shown as made
            # (#923).
            _fs = getattr(self, "_cycle_fleet_state", None)
            _cmd = getattr(_fs, "export_command", None)
            try:
                from .export_guard import LIMIT_EXPORT
                _guard = getattr(self, "_export_guard", None)
                if getattr(_cmd, "intent", None) == LIMIT_EXPORT:
                    if _guard is not None:
                        _guard.report_refused("no battery module — SEM cuts no export")
                else:
                    await self._apply_export_decision(SimpleNamespace(
                        export_command=_cmd,
                        export_guard_enabled=bool(
                            getattr(_fs, "export_guard_enabled", False))))
            except Exception:  # noqa: BLE001 — never costs a cycle
                _c._LOGGER.warning("Export guard FAILED this cycle (#955)",
                                   exc_info=True)
            finally:
                self._publish_export_guard_state()
            return
        from .actuate_battery import (
            actuate_battery, sale_stands, unsent_code, unsent_verb)
        from .battery_adapters import adapter_for, auto_brand
        from .battery_shared_limit import actuate_batteries
        from .charger_types import (
            BatteryRuntime, BatteryView, FleetContext, unit_soc_dark,
        )
        from .decide_battery import (
            decide_battery, effective_battery_count, forced_ops,
            may_take_the_sale, sale_surface_count, stop_misses,
        )

        # Per-battery adapter cache (#375 — was a single
        # ``self._battery_adapter``). Adapters carry the
        # ``last_discharge_limit_w`` hysteresis state, so they're
        # cached for the coordinator's lifetime.
        if not hasattr(self, "_battery_adapters"):
            self._battery_adapters: Dict[str, "BatteryControlAdapter"] = {}

        # 1. Trigger scheduler evaluation (preserve legacy schedule cycle)
        scheduler = self._battery_charge_scheduler
        if scheduler.enabled:
            try:
                await self._maybe_run_scheduler_evaluation(power, energy)
            except Exception as e:  # noqa: BLE001
                _c._LOGGER.warning(
                    "Battery scheduler evaluate failed: %s", e, exc_info=True,
                )
            # (#1575 r2) what this window's plan stands on outlives a restart
            self._persist_scheduler_night()

        scheduler_decision = (
            scheduler._decision if scheduler.enabled else None
        )


        # #523 export arbitrage — the scheduler's discharge mirror. Runs
        # whenever arbitrage is enabled (independent of the night-charge
        # scheduler), but NEVER while a charge is planned/active — the
        # battery can't sell and charge at once. When it fires, its
        # decision replaces the charge decision for this cycle and
        # decide_battery actuates it as FORCE_DISCHARGE. The signed export
        # price + cheapest upcoming import price (recharge cost basis) are
        # only looked up when arbitrage is on.
        # (#845) The inverter's operating-policy selector, WATCHED never
        # written. Publishes the mode beside the battery evidence and warns
        # once (a Repair) when it is a mode SEM's model does not expect —
        # after the reading has held steadily, because this feed is blind
        # 5 % of wall time on the reference install and a dropout is not a
        # mode change. A deliberate other mode is the user's choice; the
        # Repair names the disagreement and nothing fights it.
        try:
            _mode_ent = str(self.config.get(
                "battery_operating_mode_entity") or "")
            if _mode_ent:
                _watch = getattr(self, "_battery_mode_watch", None)
                if _watch is None:
                    from .battery_mode_watch import BatteryModeWatch
                    _exp = None
                    _ad0 = self._primary_battery_adapter()
                    if _ad0 is not None:
                        _exp = type(_ad0).expected_operating_modes()
                    elif str(self.config.get(
                            "battery_charge_platform") or "").lower() == "huawei":
                        _exp = {"maximise_self_consumption"}
                    _watch = self._battery_mode_watch = BatteryModeWatch(_exp)
                _mst = self.hass.states.get(_mode_ent)
                _watch.feed(getattr(_mst, "state", None))
                self._battery_operating_mode = _watch.last_mode
                if _watch.changed:
                    from .repair_issues import (
                        clear_battery_operating_mode_unexpected,
                        raise_battery_operating_mode_unexpected,
                    )
                    if _watch.raised:
                        raise_battery_operating_mode_unexpected(
                            self.hass, _mode_ent,
                            mode=str(_watch.last_mode),
                            expected=", ".join(sorted(_watch.expected or [])))
                        _c._LOGGER.warning(
                            "#845 battery operating mode '%s' is not the "
                            "expected %s — SEM's plans assume "
                            "self-consumption; observing only",
                            _watch.last_mode, sorted(_watch.expected or []))
                    else:
                        clear_battery_operating_mode_unexpected(
                            self.hass, _mode_ent)
                        if _watch.recovered:    # (#933) not a first verdict
                            _c._LOGGER.info(
                                "#845 battery operating mode back to '%s' — "
                                "repair cleared", _watch.last_mode)
        except Exception:  # noqa: BLE001 — a watch never costs a cycle
            _c._LOGGER.debug("battery mode watch skipped", exc_info=True)

        _charge_active = (
            scheduler_decision is not None and scheduler_decision.should_charge
        )
        # #691: the LIMIT_DISCHARGE home split must divide by the batteries
        # that actually CONSUME the budget — a mode=off battery never gets
        # the clamp, and batteries sharing one discharge-limit entity are a
        # single actuation surface.
        _n_cfg = len(getattr(power, "batteries", {}) or {})
        _pbcs = [self._per_battery_config(i, _n_cfg) for i in range(_n_cfg)]
        _eff_battery_count = effective_battery_count(_pbcs) if _n_cfg else 1
        # (#1182) …and the C6 sell split by what a sale lands on: two
        # batteries on one sale power entity sell as one, and two on their
        # own sale entities sell twice even when they share one limit.
        _bat_ids = list((getattr(power, "batteries", {}) or {}).keys())
        # (#1277) …counting only the batteries that may take THIS sale: the
        # arbitrage sale and the forecast spend read different switches.
        _sale_units = [
            (pbc, self._battery_adapters.get(_bat_ids[i])
             if i < len(_bat_ids) else None)
            for i, pbc in enumerate(_pbcs)]
        _shared = self.config if isinstance(self.config, dict) else {}
        _sale_count = sale_surface_count(
            _sale_units,
            lambda p: may_take_the_sale(p, _shared, spend=False)
        ) if _n_cfg else 1
        _fsale_count = sale_surface_count(
            _sale_units,
            lambda p: may_take_the_sale(p, _shared, spend=True)
        ) if _n_cfg else 1

        # Evaluate arbitrage ONLY when globally enabled. In v1.7.3 the global
        # toggle is forced off (#533) so this whole block is dormant — automatic
        # battery→grid arbitrage is deactivated for the stable release.
        #
        # (#638 one-gate C6) The per-battery ``allow_arbitrage`` opt-in scan
        # is real again — the v1.7.3 hardcode is gone. Every DEFAULT stays
        # dormant (#533 stands): no battery ships in allow_arbitrage mode and
        # the global toggle defaults off; a user must open the valve, and the
        # sell then fires only inside the plan's own sell block.
        _any_allow_arb = self._arbitrage_enabled(_n_cfg)
        # Market signals are computed ONCE here (#533) and carried on the
        # FleetContext below — single source of truth, no ad-hoc tariff/power
        # reads in the decision. ``None`` unless arbitrage is being evaluated
        # (the whole block is dormant while the toggle + _any_allow_arb are off).
        arb_signals = None
        if _any_allow_arb:
            arb_signals = self._compute_arbitrage_signals(power)
            # #531 charge-first: never sell while there's storable solar surplus
            # the battery could absorb — storing free solar avoids a future
            # ~retail import, worth far more than the export price.
            if arb_signals.storable:
                _c._LOGGER.debug(
                    "Arbitrage held: %0.0f W storable solar surplus — "
                    "charge-first (#531)", arb_signals.storable_surplus_w,
                )
        if arb_signals is not None and not _charge_active and not arb_signals.storable:
            try:
                _arb = scheduler.evaluate_arbitrage(
                    current_soc=float(getattr(power, "battery_soc", 0.0) or 0.0),
                    export_rate=arb_signals.export_rate,
                    import_forecast_min=arb_signals.import_forecast_min,
                    # Run the economic check when globally enabled OR any
                    # battery is in allow_arbitrage mode (#523); decide_battery
                    # gates per battery which units actually sell.
                    enabled_override=_any_allow_arb,
                    # (#1090) None while the value rules are off: the
                    # arbitrage floor alone decides, as before
                    export_threshold=self._active_export_threshold(),
                )
                if _arb.state.value == "discharging_arbitrage":
                    scheduler_decision = _arb
                else:
                    # #531: arbitrage evaluated but isn't selling this cycle.
                    # Propagate its non-firing verdict so decide_battery emits
                    # an explicit STOP rather than falling back to a possibly
                    # stale night decision — BUT never override an active or
                    # planned night charge (scheduled / should_charge), which
                    # owns this channel while it's running.
                    _night = scheduler_decision
                    _night_state = getattr(
                        getattr(_night, "state", None), "value", None
                    )
                    _night_charging = _night is not None and (
                        bool(getattr(_night, "should_charge", False))
                        or _night_state == "scheduled"
                    )
                    if not _night_charging and _arb.state.value in (
                        "not_profitable", "not_needed",
                    ):
                        scheduler_decision = _arb
            except Exception as e:  # noqa: BLE001
                _c._LOGGER.warning("Export arbitrage evaluate failed: %s", e)

        # (#638 C6) The plan's WHEN for the arbitrage sell, computed once
        # per cycle and fleet-split — decide_battery receives the per-
        # battery share (the #531/#691 treatment).
        #
        # (#758) Behind the same kill switch as every other plan-driven
        # action. ``_energy_plan_gate`` opens with "actuation off" when
        # the switch is down; this gate reached the plan directly, so a user
        # who turned night actuation off still had the plan discharging the
        # battery to the grid. A kill switch that some callers ask is not a
        # kill switch.
        _sell_in, _sell_total_w = False, 0.0
        if getattr(self, "_energy_plan_actuation", False):
            from .energy_plan_actuation import arbitrage_sell_gate
            _sell_in, _sell_total_w = arbitrage_sell_gate(
                getattr(self, "_energy_plan_shadow", None), _c.dt_util.now())
        _arb_sell = (_sell_in, _sell_total_w / _sale_count)

        # (#778) The forecast-led SPEND — same discipline, own switch, own
        # gate. Behind the SAME #758 kill switch: a kill switch some
        # callers ask is not a kill switch.
        _fsell_in, _fsell_total_w = False, 0.0
        _spend_on = bool(self.config.get("forecast_spending_enabled", False))
        if _spend_on and getattr(self, "_energy_plan_actuation", False):
            from .energy_plan_actuation import forecast_sell_gate
            _fsell_in, _fsell_total_w = forecast_sell_gate(
                getattr(self, "_energy_plan_shadow", None), _c.dt_util.now())
        _fsell = (_fsell_in, _fsell_total_w / _fsale_count)
        _sell_status = None
        if _spend_on:
            _arb_fired = (
                scheduler_decision is not None
                and getattr(getattr(scheduler_decision, "state", None),
                            "value", None) == "discharging_arbitrage")
            if not _charge_active and not _arb_fired:
                from .forecast_sell import evaluate_forecast_sell
                _pe0 = getattr(self, "_planning_evidence", {}) or {}
                # (#931) the CURRENT export price, three-state. A dynamic
                # provider answers from its entity; the static one answers
                # the configured feed-in — the same number the budget priced
                # with, so a fixed-tariff install is unchanged. A provider
                # that raises, or none at all with no configured rate, is
                # UNKNOWN, and the sell refuses rather than guess.
                _xr, _xr_known = None, False
                try:
                    _prov = getattr(self, "_tariff_provider", None)
                    if _prov is not None and hasattr(_prov, "get_current_export_rate"):
                        _xr = float(_prov.get_current_export_rate())
                        _xr_known = True
                    else:
                        _xr = float(self._configured_export_rate())
                        _xr_known = True
                except Exception:  # noqa: BLE001 — unreadable is a state, not 0
                    _xr, _xr_known = None, False
                _fs = evaluate_forecast_sell(
                    _c.dt_util.now(), enabled=True, in_block=_fsell_in,
                    block_w=_fsell[1],
                    spendable_kwh=float(
                        _pe0.get("battery_spendable_kwh") or 0.0),
                    max_discharge_w=float(self.config.get(
                        "battery_max_discharge_power", 5000.0) or 5000.0),
                    dynamic_floor_pct=_pe0.get("battery_dynamic_floor_pct"),
                    # (#1362) the packs' own reserve where they have one
                    reserve_pct=_c._fleet_reserve_or(self, float(
                        self.config.get(
                            "battery_reserve_soc", 20.0) or 20.0)),
                    export_rate=_xr, export_rate_known=_xr_known,
                    # (#1090) None while the value rules are off
                    export_threshold=self._active_export_threshold(),
                )
                if _fs.state.value == "discharging_arbitrage":
                    scheduler_decision = _fs
                    if not getattr(self, "_forecast_sell_active", False):
                        _c._LOGGER.info("#778 forecast spend OPEN: %s", _fs.reason)
                    self._forecast_sell_active = True
                    _sell_status = "selling"
                elif getattr(self, "_forecast_sell_active", False):
                    # The window closed or the budget emptied — propagate the
                    # stop ONCE (never over a planned/active night charge,
                    # which owns this channel while it runs).
                    _night = scheduler_decision
                    _night_charging = _night is not None and (
                        bool(getattr(_night, "should_charge", False))
                        or getattr(getattr(_night, "state", None),
                                   "value", None) == "scheduled")
                    if not _night_charging:
                        scheduler_decision = _fs
                    self._forecast_sell_active = False
                    _c._LOGGER.info("#778 forecast spend CLOSED: %s", _fs.reason)
            _fs_blocks = ((getattr(self, "_energy_plan_shadow", None) or {})
                          .get("forecast_sell") or {}).get("blocks") or []
            if _sell_status is None and _fs_blocks:
                _sell_status = "scheduled"
            self._forecast_sell_status: dict[str, str | Any | float | None] | None
            self._forecast_sell_status = {
                "state": _sell_status,
                "until": (_fs_blocks[0].get("end") if _fs_blocks else None),
                "rate_w": round(_fsell[1], 0) if _fsell_in else None,
            }
        else:
            self._forecast_sell_status = None

        # Shared fleet context — same for every battery this cycle.
        _fs = getattr(self, "_cycle_fleet_state", None)   # Step 6's answer (#955)
        # (#1580) the house without the car's own step its reading trails
        from .own_step import house_without_own_step_w
        _house_w = house_without_own_step_w(
            float(getattr(power, "home_consumption_power", 0.0) or 0.0),
            getattr(_fs, "house_own_step_w", 0.0))
        fleet = FleetContext(
            solar_w=float(getattr(power, "solar_power", 0.0) or 0.0),
            home_w=_house_w,
            battery_soc=float(getattr(power, "battery_soc", 0.0) or 0.0),
            # (#875) a never-read SOC is not a 0 % pack.
            battery_soc_known=bool(getattr(power, "battery_soc_known", True)),
            is_night=self.time_manager.is_night_mode(),
            # #531: split per-battery LIMIT_DISCHARGE across the real fleet
            # (#691: effective consumers, not configured rows).
            battery_count=_eff_battery_count,
            # Solar gate for the unified discharge clamp (decide_battery):
            # below this much pure solar surplus the battery is off-limits
            # to the EV in any mode/time (0 = always allow).
            battery_assist_min_surplus_w=assist_min_surplus_w(self.config, role="ev"),
            # Buffer SoC = the self-consumption reserve floor. Below it the
            # battery is off-limits to the EV in EVERY zone (the discharge
            # clamp keys on it so Zone 1/2 protect the battery regardless of
            # surplus — the surplus gate alone left it draining below buffer).
            buffer_soc=float(self.config.get("battery_buffer_soc", 70)),
            # #533: arbitrage market signals, computed once above (None unless
            # arbitrage is being evaluated → dormant until v1.7.4).
            arbitrage=arb_signals,
            # (#955, found LIVE on .175, 17.09 21:00) The export axis rides the
            # ONE fleet-state Step 6 computed (`_cycle_fleet_state`, built at
            # 3288, before this pipeline at 4157). This context is the fleet
            # `_apply_export_decision` reads, and it carried NEITHER field: the
            # arc threaded them through build_view's FleetContext — the
            # charger view — and pinned that site, while this second producer
            # went on saying "guard off" to decide_export on every cycle. The
            # seam then only ever re-published the STANDING row, which is
            # indistinguishable from a command on the observer surface — so
            # an engaged guard that had written nothing looked proven on two
            # rigs since 15.09. With observer OFF the log had no "WOULD" line
            # and no service call, the store no row, the inverter no change.
            # Bug class: two producers of one context.
            export_command=getattr(_fs, "export_command", None),
            export_guard_enabled=bool(getattr(_fs, "export_guard_enabled", False)),
            sink_verdicts=dict(getattr(_fs, "sink_verdicts", None) or {}),
            ev_morning_window_open=bool(getattr(_fs, "morning_window_open", False)),
            # (#1025) the battery boost — both producers of this context
            boost_charger_id=getattr(_fs, "boost_charger_id", None),
            boost_floor_soc=getattr(_fs, "boost_floor_soc", None),
            # (#1003) The ceiling, and whether this cycle could see. Same
            # class as the export axis above and found the same way: the
            # battery decider hands part of the house's draw to the meter (the
            # #879 hold, the #620 clamp) and could not see the limit it has to
            # stay under, because these rode build_view's charger context from
            # #864/#818 on and never this second producer. Bug class: two
            # producers of one context, a field threaded through one of them.
            peak_slot_allowed_w=getattr(_fs, "peak_slot_allowed_w", None),
            # (#1069) …and what the chargers were offered this cycle. They
            # run first, so a forced battery charge takes only the room the
            # car left; without it the pack charged at full power on top.
            # The accumulator is reset only inside the charger loop, so an
            # install without chargers reads 0, never a stale total.
            peak_committed_w=float(
                getattr(self, "_peak_committed_w_per_cycle", 0.0) or 0.0)
            if getattr(self, "_ev_devices", None) else 0.0,
            # (#818) any dark steering read moves the energy balance, and
            # ``home_consumption_power`` IS that balance's residual — so the
            # floor that reads it must know when it is not a measurement.
            inputs_degraded=bool(getattr(power, "inputs_degraded", False)),
            dark_inputs=tuple(getattr(power, "dark_inputs", ()) or ()),
            # (#660/#1003) …and a balance that did not close, which is the
            # other way that number stops being a measurement.
            home_residual_clamped_w=float(
                getattr(power, "home_residual_clamped_w", 0.0) or 0.0),
        )

        # 2. Source per-battery iteration. Multi-battery installs
        # populate ``power.batteries`` from the Energy Dashboard's
        # battery_power_list (multi-meter setup). Single-battery
        # installs leave it empty and we fall back to a synthetic
        # ``"primary"`` entry built from the fleet sensors — identical
        # behaviour to v1.7.0.
        battery_items: list[tuple[str, BatteryRuntime]] = []
        # (#1131) Which units have a level at all: one whose SOC sensor has
        # not answered yet carries 0.0, which is no level. Not a held value
        # either: this is what may end a manual mode. (#1167) Each unit on
        # its own read — a unit's ``soc_pct`` is never held, and the fleet's
        # SOC flag is the average's (one dark unit moves it, and the #902
        # step hold then darkens every unit).
        soc_seen: dict[str, bool] = {}
        # (#1167) …and which have a power that is a reading, each on its own
        # sensor: one dark unit must not make another unit's 0 W unread.
        power_seen: dict[str, bool] = {}
        if power.batteries:
            for battery_id, bp in power.batteries.items():
                soc_seen[battery_id] = bool(
                    bp.soc_pct is not None and bp.soc_read is not False)
                power_seen[battery_id] = getattr(bp, "power_read", False) is True
                battery_items.append((battery_id, BatteryRuntime(
                    battery_id=battery_id,
                    last_known_soc=float(bp.soc_pct or 0.0),
                    last_known_w=float(bp.power_w or 0.0),
                    # (#1306) its own nameplate, else its share of the fleet
                    capacity_kwh=self._pack_share_kwh(battery_id, power),
                    # (#932) "populated → it reported this cycle" was false:
                    # a HELD reading is populated too. Per-unit flag when the
                    # reading carries one, else the fleet's — never a bare
                    # True, which is what let a multi-battery install sell
                    # through a dark SOC. decide_battery gates the sell on it.
                    available=not unit_soc_dark(
                        bp, getattr(power, "battery_soc_unavailable", False)),  # DARK-SOC: action — the sell gates ask this (#932)
                    name=bp.name or battery_id,
                    # (#1179) the limit's floor rule reads only readings
                    soc_read=soc_seen[battery_id],
                    power_read=power_seen[battery_id],
                )))
        else:
            # Legacy single-battery fallback — synthesise one runtime.
            soc_seen["primary"] = bool(
                getattr(power, "battery_soc_known", True)
                and not getattr(power, "battery_soc_unavailable", False))  # DARK-SOC: action — a held level ends no manual mode (#1131)
            # (#1164) one battery, so the fleet's flags are its own: a dark
            # or impossible power is no reading, and neither is the 0.0 of
            # a battery with no power sensor
            power_seen["primary"] = (
                bool(getattr(power, "battery_power_read", False))
                and not bool(getattr(power, "battery_power_unavailable", False)))
            battery_items.append(("primary", BatteryRuntime(
                battery_id="primary",
                last_known_soc=float(getattr(power, "battery_soc", 0.0) or 0.0),
                last_known_w=float(getattr(power, "battery_power", 0.0) or 0.0),
                capacity_kwh=float(saved_home_size(self.config, 0.0)),
                available=not bool(
                    getattr(power, "battery_soc_unavailable", False)  # DARK-SOC: action — the sell gates ask this (#932)
                ),
                soc_read=soc_seen["primary"],       # (#1179)
                power_read=power_seen["primary"],
            )))

        # #523: reset the per-cycle "selling to grid" flag. (#1569) It is set
        # after the commands, from a sale that went out and stands, never
        # from the decision: a battery with no sale control was "selling".
        self._battery_arbitrage_active = False

        # #531: live battery count gates the global-mode fall-through in
        # _per_battery_config (single→multi bleed fix).
        _bat_count = len(battery_items)
        self._known_battery_ids = {bid for bid, _rt in battery_items}
        self._battery_ids_read = True
        # (#1124) …and which cached adapters are batteries THIS cycle: a
        # synthetic "primary" from the first cycles stays in the cache once
        # b1/b2 exist, and its frozen write ledger is no battery's answer.
        self._live_battery_ids = frozenset(bid for bid, _ in battery_items)
        # (#1195) The batteries changed while SEM runs: their settings moved
        # to their new places and the entry reloads. Until it does, the
        # cached adapters hold the old places' entities and this cycle's
        # readings may be in the old order — so nothing is written. Asked
        # again before the commands: the scheduler above awaits.
        if getattr(self, "_battery_reload_pending", False) is True:
            return
        # (#1131) A manual charge or sale that has done its job hands the
        # battery back to Auto before this cycle decides — on a level that is
        # a reading this cycle (not held, not the never-read 0.0).
        # (#1165) …and the home's grid import and sun, for a sale the pack
        # stopped, when they are a measurement (``sale_stall_site``).
        # (#1179) …and the same measurement rides on every view, for the
        # discharge limit's floor rule.
        from .decide_battery import sale_stall_site
        try:
            _sun = self.hass.states.get("sun.sun")
        except Exception:  # noqa: BLE001 — never break a cycle over the sun
            _sun = None
        try:
            _site = sale_stall_site(power, sun_down=(
                getattr(_sun, "state", None) == "below_horizon"))
        except Exception:  # noqa: BLE001 — no measurement is no site
            _site = None
        try:
            self._finish_manual_battery_modes(
                battery_items, soc_seen, _bat_count, power_read=power_seen,
                site=_site)
        except Exception as err:  # noqa: BLE001 — a mode write must not end a cycle
            # (#762/#1092-class) a persistent fault here logged a full
            # traceback every cycle; log_on_change makes it a transition.
            _c.log_on_change(
                _c._LOGGER, "manual_battery_mode_finish_failed", _c.logging.WARNING,
                "ending a finished manual battery mode failed (#1131): %s", err,
            )

        # (#1178) Every battery decides before any command goes out: two
        # batteries on one discharge limit entity need ONE writer, and the
        # rule needs both decisions (battery_shared_limit).
        _cycle_rows: list[Any] = []
        # (#1362) every pack's own power, for the hold check: one select
        # holds them all, so one pack's discharge counts only up to their sum
        _packs_w = tuple(
            float(_rt.last_known_w) if power_seen.get(_bid) is True else None
            for _bid, _rt in battery_items)
        for batt_idx, (battery_id, runtime) in enumerate(battery_items):
            # Per-battery adapter cache. Each battery gets its OWN control
            # entities when configured (#523 multi-battery — RienduPre's
            # 2-battery setup), so both units can sell to grid / be limited
            # independently. Falls back to the global single-entity keys.
            self._check_battery_platform_pin(battery_id, batt_idx, _bat_count)
            self._check_soc_zone_order()      # (#870)
            adapter = self._battery_adapters.get(battery_id)
            if adapter is None:
                # #709: runtime context — injects the persistent Deye snapshot
                # store + config-entry/battery scope at build time (never part of
                # entry data/options, and never for non-Deye brands).
                _pbc = self._battery_adapter_context(battery_id, batt_idx, _bat_count)
                self._warn_battery_entity_collision(battery_id, _pbc)
                adapter = adapter_for(self.hass, _pbc)
                # H2 (review): share one orphan-stop guard across the fleet so a
                # multi-battery setup behind one inverter issues a single
                # stop_forcible_charge per device on restart (#532).
                if hasattr(adapter, "_orphan_guard"):
                    if not hasattr(self, "_battery_orphan_guard"):
                        self._battery_orphan_guard: dict[str, Any]
                        self._battery_orphan_guard = {}
                    adapter._orphan_guard = self._battery_orphan_guard
                self._battery_adapters[battery_id] = adapter
                self._adopt_pending_export_prior(battery_id, adapter)
                # (#764) Startup recovery is a real write — the #532
                # orphan-stop that saved a LUNA2000 from draining to grid.
                # Building the adapter under observer is fine (reads only);
                # recovering is not. The shadow stays a shadow.
                if not self._observer_mode:
                    recovered = await adapter.async_recover_pending()
                    if not recovered:
                        _c._LOGGER.warning(
                            "Battery %s: startup recovery blocked active control: %s",
                            battery_id, getattr(adapter, "last_error", "unknown error"),
                        )
                _c._LOGGER.info(
                    "Battery %s: %s (forced-discharge support=%s)",
                    battery_id, type(adapter).__name__,
                    getattr(adapter, "supports_forced_discharge", "n/a"),
                )
                if (_bat_count > 1
                        and type(adapter).__name__ == "GenericBatteryAdapter"
                        and auto_brand(self.hass, {}) is not None):
                    # (#1183) say why a fleet battery is not the brand's
                    _c._LOGGER.info(
                        "Battery %s: none of its own entities (%s) belong to "
                        "%s, so SEM drives it as a generic battery (#1183)",
                        battery_id,
                        ", ".join(_pbc.get("battery_own_entity_ids") or ())
                        or "none found",
                        auto_brand(self.hass, {}))
            elif type(adapter).__name__ == "GenericBatteryAdapter":
                # Self-heal a startup race: the brand integration (e.g.
                # huawei_solar) can finish loading AFTER SEM's first battery
                # cycle, so the cached adapter is a Generic fallback for a
                # battery that's really a Huawei/GoodWe. Re-detect once a
                # brand integration is actually loaded and upgrade in place
                # (cheap: only while still Generic + a brand entry exists).
                # #531: never self-heal a battery that has its OWN AC-coupled
                # control surface (strategy select / bidirectional setpoint —
                # e.g. a Sessy b2 in a Huawei fleet), and (#1183) never one
                # whose own entities name no loaded brand in a home of more
                # batteries: ``auto_brand`` asks what adapter_for() asks, so
                # a mixed-brand fleet doesn't churn an adapter that can't
                # change, and a sibling's brand is never this battery's.
                # (#1180) built like the first one, so it gets the entry's
                # charge-target hold and runtime scope too
                _pbc = self._battery_adapter_context(
                    battery_id, batt_idx, _bat_count)
                if ((_pbc.get("battery_charge_platform") or "auto")
                        .lower() == "auto"
                        and auto_brand(self.hass, _pbc) is not None):
                    _rebuilt = adapter_for(self.hass, _pbc)
                    if type(_rebuilt).__name__ != "GenericBatteryAdapter":
                        # (#1498) a cut the generic one holds is saved
                        # first, not dropped with it
                        self._keep_export_cut_of(battery_id, adapter)
                        adapter = _rebuilt
                        if hasattr(adapter, "_orphan_guard"):
                            if not hasattr(self, "_battery_orphan_guard"):
                                self._battery_orphan_guard = {}
                            adapter._orphan_guard = self._battery_orphan_guard
                        self._battery_adapters[battery_id] = adapter
                        self._adopt_pending_export_prior(battery_id, adapter)
                        _c._LOGGER.info(
                            "Battery %s: upgraded GenericBatteryAdapter → %s "
                            "(brand integration finished loading)",
                            battery_id, type(adapter).__name__,
                        )

            # (#1181) a switch charge SEM started before a restart is SEM's
            # to stop. Asked every cycle until the actuator can be read, then
            # a no-op; reads only, so observer mode too. Never raises.
            try:
                await adapter.async_adopt_running_charge(
                    observer=bool(self._observer_mode))
            except Exception:  # noqa: BLE001 — a stand-in adapter in tests
                pass
            _forced = ((False, False) if self._observer_mode
                       else forced_ops(adapter))
            _battery_cfg = self._per_battery_config(batt_idx, _bat_count)
            try:
                from . import plan_override as _po
                _battery_cfg = _po.apply_to_battery_config(
                    self._plan_overrides, battery_id, _battery_cfg, _c.dt_util.now())
            except Exception:  # noqa: BLE001 — a bad override is no override
                _c._LOGGER.debug("plan override read skipped for %s", battery_id,
                              exc_info=True)
            view = BatteryView(
                runtime=runtime,
                config=_battery_cfg,
                fleet=fleet,
                packs_w=_packs_w,
                charging_state=getattr(charging_state, "value", str(charging_state)),
                ev_charging=bool(getattr(power, "ev_charging", False)),
                # (#778) The forecast budget and its dynamic floor. Both
                # come from the single published computation, so the export
                # decision cannot drift from the number the user was shown.
                battery_spendable_kwh=float(
                    (getattr(self, "_planning_evidence", None) or {})
                    .get("battery_spendable_kwh") or 0.0),
                forecast_spending_enabled=bool(
                    self.config.get("forecast_spending_enabled", False)),
                # (03.09) the charger-side consent: a connected car whose
                # mode is Solar + battery — the clamp reads it too.
                ev_wants_pack=self._ev_wants_pack(power),
                ev_drew_recently=self._ev_drew_recently(power),
                # (#1130) …and how much of the pack those cars may have
                # while a connected car may not use it.
                ev_pack_shared_w=self._ev_pack_shared_w(power),
                # (#778) The permission axis, resolved from the per-battery
                # config so a multi-battery install can grant export on one
                # pack and withhold it on another.
                # (#1381) the chargers' own battery-help switch, one answer
                ev_help_allowed=self._ev_help_allowed(power),
                ev_step_brake=bool(_c._no_cheaper_driving(self)),
                battery_permissions=(
                    self._per_battery_config(batt_idx, _bat_count).get(
                        "battery_permissions")
                    or self.config.get("battery_permissions")),
                dynamic_floor_pct=(
                    getattr(self, "_planning_evidence", None) or {}
                ).get("battery_dynamic_floor_pct"),
                # Same operational gate as the charging context: a legacy flat
                # sensor with no registered charger must not make the battery
                # hold discharge protection for a phantom EV.
                ev_connected=_c.operational_ev_connected(
                    self._ev_devices, getattr(power, "ev_connected", False)
                ),
                home_consumption_w=_house_w,   # (#1580) see above
                scheduler_decision=scheduler_decision,
                grid_funded_load_w=self._surplus_controller.grid_funded_draw_w(),
                # (#638 one-gate C4) the joint plan's WHEN for the battery
                # demand — same helper, same coverage log as every consumer.
                plan_gate=self._energy_plan_gate("battery"),
                # (#638 one-gate C6) the plan's WHEN for the sell, pre-split.
                arbitrage_sell=_arb_sell,
                # (arc #921) the cycle's sink verdicts, computed once in the fleet state
                sink_verdicts=getattr(self, "_sink_verdicts", None) or {},
                # (#892) pre-gated: the switch AND the verdict, never the raw state
                morning_window_open=bool(
                    getattr((getattr(self, "_sink_verdicts", None) or {}).get("ev"),
                            "state", "") == "open"
                    and self.config.get("ev_morning_window_enabled", False)),
                # (#1025) a running battery boost's floor, else None
                battery_boost_floor_soc=getattr(
                    getattr(self, "_battery_boost", None), "floor_soc", None),
                forecast_sell=_fsell,
                # (#1066) the scheduler's stop outranks the protection
                # branches only while its forced op may still run. Observer
                # commands nothing, so its shadow shows the armed steady
                # state rather than a stop that never lands.
                sem_forced_charge=_forced[0],
                sem_forced_discharge=_forced[1],
                # (#1439) a pack kept full by its charge settings, and
                # (r2) the reserve of its own that already keeps it
                keep_full_by_charge=_c._keeps_full_by_charge(
                    self, adapter, _battery_cfg),
                keep_full_floor_pct=_c._keep_full_floor(
                    self, adapter, _battery_cfg),
                forced_charge_is_hold=_c._forced_charge_is_hold(adapter),
                sem_stop_misses=(0 if self._observer_mode
                                 else stop_misses(adapter)),
                grid_and_sun=_site,      # (#1179)
            )

            # 3. Decide
            decision = decide_battery(view)
            # (#762) transition-gated: 1423 identical lines per steady
            # day on .175. An unchanged intent is silent; every change
            # (and each edge of a flap) logs.
            _c.log_on_change(
                _c._LOGGER, f"decide_battery:{battery_id}", _c.logging.DEBUG,
                "decide_battery(%s) → intent=%s :: %s",
                battery_id, decision.intent.value, decision.reason,
            )
            # Capture the last decision per battery for diagnostics (#523) —
            # "is the EV draining the battery?" is answerable in one line.
            if not hasattr(self, "_last_battery_decisions"):
                self._last_battery_decisions = {}
            self._last_battery_decisions[battery_id] = {
                "intent": decision.intent.value,
                "reason": decision.reason,
                "mode": (view.config or {}).get("battery_mode", "auto"),
                "soc": getattr(runtime, "last_known_soc", None),
                "adapter": type(adapter).__name__,
                "supports_forced_discharge": getattr(
                    adapter, "supports_forced_discharge", None),
            }
            # (#1569) a forced sale or charge this battery cannot take: SEM
            # sends nothing, and every reader of the decision is told so
            _unsent = unsent_verb(decision, adapter)
            if _unsent is not None:
                self._last_battery_decisions[battery_id]["unsent"] = _unsent
                # (#1571) and why: a sign the entity does not take names
                # the setting, so the live answer keeps that sentence
                self._last_battery_decisions[battery_id]["unsent_code"] = (
                    unsent_code(decision, adapter, _unsent))

            _cycle_rows.append((battery_id, adapter, decision))

        # 4. Actuate (#764: observer cuts here, inside the actuator).
        # (#1178) One writer per shared discharge limit entity.
        _degraded = bool(getattr(power, "inputs_degraded", False))

        async def _send(decision: Any, adapter: Any) -> None:
            await actuate_battery(
                decision, adapter,
                observer=self._observer_mode,
                controller=self._surplus_controller,
                # (#818) same signal the charger side uses
                inputs_degraded=_degraded,
                # (#1079) another party steers the battery, SEM yields
                yielded=self.external_yielding("battery"),
            )

        if getattr(self, "_battery_reload_pending", False) is True:
            return          # (#1195) see above: an adapter may await
        _sale_writers: dict[str, Any] = {}
        _writers = await actuate_batteries(
            _cycle_rows, _send, observer=self._observer_mode,
            inputs_degraded=_degraded, sale_writers=_sale_writers,
            controller=self._surplus_controller)
        for battery_id, writer_id in _writers.items():
            self._last_battery_decisions[battery_id]["limit_written_by"] = writer_id
        for battery_id, writer_id in _sale_writers.items():   # (#1182)
            self._last_battery_decisions[battery_id]["sale_power_written_by"] = writer_id
        # (#1569) "selling" is a sale SEM sent that stands, after the commands
        _yielded = self.external_yielding("battery")
        self._battery_arbitrage_active = any(
            sale_stands(d, a, observer=self._observer_mode, yielded=_yielded)
            for _bid, a, d in _cycle_rows)

        # Reset scheduler when night ends — preserved from legacy
        # (#1362) A verdict planned in the DAY window is the day's own: the
        # night-end reset is for the night's verdict only.
        if (scheduler.enabled
                and not self.time_manager.is_night_mode()
                and not isinstance(getattr(scheduler.decision, "day_deadline", None),
                                   _c.datetime)
                and scheduler.state.value not in ("idle", "not_needed", "not_profitable")):
            scheduler.reset()
        # (#955) The house's meter limit, after every battery had its say:
        # ONE decision, ONE seam, ONE adapter — the one that can actually cut,
        # not whichever was inserted first. Never costs a cycle: a guard that
        # dies must say so loudly, not vanish (the peak guard's lesson, #864).
        try:
            await self._apply_export_decision(fleet)
        except Exception:  # noqa: BLE001
            _c._LOGGER.warning("Export guard FAILED this cycle — no export cap is being "
                            "applied (#955)", exc_info=True)
        finally:
            # The card reads the TRACKER, so it must be refreshed even when the
            # dispatch blew up — otherwise a failed store write leaves the rig
            # reading "engaged" while the axis is broken, and silence looks
            # like health (#925).
            self._publish_export_guard_state()

    def _update_battery_session_tracking(self, power: PowerReadings) -> None:
        """Track battery charge/discharge sessions, for their average power.

        Hysteresis on three axes so the session reflects the
        user-visible continuous flow, not the inverter's micro-
        rebalancing during sunset / cloud transits / load steps:

        - **Power dead-band** = 200 W. Below this the cycle counts as
          idle. Wider than the inverter's idle-state drift; still well
          below any meaningful charge/discharge.
        - **Idle cycles to end** = 18 (~3 min at the default 10 s
          interval). A 30 s gap that comes back into discharge keeps
          the session intact; 3 min of true idle ends it.
        - **Direction-change cycles to flip** = 3. A single cycle of
          the opposite direction (briefly +50 W of charge during a
          discharge transient) does NOT end the session. Three in a
          row does.

        Pre-hysteresis (50 W / 3 idle / 1-cycle flip) caused
        screenshots where the user's 1-hour continuous discharge was
        reported as a 2-minute session because the inverter briefly
        rebalanced through 0 W during the sunset transition (#405).
        """
        POWER_THRESHOLD = 200.0
        IDLE_CYCLES_TO_END = _c.BATTERY_SESSION_IDLE_CYCLES
        OPPOSITE_CYCLES_TO_FLIP = 3

        charging = power.battery_charge_power > POWER_THRESHOLD
        discharging = power.battery_discharge_power > POWER_THRESHOLD
        session = self._battery_session

        # Determine current activity
        if charging:
            current_type = "charge"
        elif discharging:
            current_type = "discharge"
        else:
            current_type = "idle"

        # Direction-change hysteresis — require N consecutive cycles
        # in the opposite direction before treating it as a real flip.
        if (
            session.active
            and current_type != "idle"
            and current_type != session.session_type
        ):
            self._battery_session_opposite_count += 1
            if self._battery_session_opposite_count >= OPPOSITE_CYCLES_TO_FLIP:
                session.active = False
                self._battery_session_opposite_count = 0
                _c._LOGGER.debug(
                    "Battery session ended (direction flip after %d cycles): %s, %.2f kWh, %d min",
                    OPPOSITE_CYCLES_TO_FLIP,
                    session.session_type,
                    session.energy_kwh,
                    session.duration_minutes,
                )
            else:
                # Transient opposite-direction blip — keep session
                # alive but skip accumulation this cycle.
                return
        elif current_type == session.session_type:
            # Matched the active session direction → reset the counter.
            self._battery_session_opposite_count = 0

        # Handle idle — count consecutive idle cycles
        if current_type == "idle":
            if session.active:
                self._battery_session_idle_count += 1
                if self._battery_session_idle_count >= IDLE_CYCLES_TO_END:
                    session.active = False
                    self._battery_session_opposite_count = 0
                    _c._LOGGER.debug(
                        "Battery session ended (idle): %s, %.2f kWh, %d min",
                        session.session_type, session.energy_kwh, session.duration_minutes,
                    )
            return

        # Reset idle counter when power is active
        self._battery_session_idle_count = 0

        # Accumulate energy. Use the actual update interval (the
        # DataUpdateCoordinator base may throttle this under HA load —
        # config["update_interval"] is the REQUESTED interval, not the
        # observed one). #351 L1.
        interval_s = cast(Any, self.update_interval).total_seconds()
        hours = interval_s / 3600.0

        # Start new session. (#1155) This cycle books one whole interval of
        # energy, so the session starts one interval back: the duration
        # then spans the same time as the energy. Started at now(), the
        # first average divided a full interval of kWh by a few
        # microseconds (548 MW on a 5.5 kW battery), and every later one
        # was (n+1)/n too high.
        if not session.active:
            self._battery_session = _c.BatterySessionData(
                active=True,
                session_type=current_type,
                start_time=(_c.dt_util.now() - _c.timedelta(seconds=interval_s)).isoformat(),
            )
            session = self._battery_session
            _c._LOGGER.debug("Battery session started: %s", current_type)

        if session.session_type == "charge":
            session.energy_kwh += (power.battery_charge_power * hours) / 1000.0
        else:  # discharge
            session.energy_kwh += (power.battery_discharge_power * hours) / 1000.0

        # Update duration and average power
        if session.start_time:
            try:
                start = _c.dt_util.parse_datetime(session.start_time)
                if start:
                    elapsed = (_c.dt_util.now() - start).total_seconds() / 60.0
                    session.duration_minutes = max(0, elapsed)
                    if session.duration_minutes > 0:
                        session.avg_power_w = (session.energy_kwh * 60000) / session.duration_minutes
            except (ValueError, TypeError):
                pass
