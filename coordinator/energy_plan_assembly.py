"""Plan assembly for the coordinator: the shadow energy plan, its demand signature, the plan tick and tomorrow's preview.

Moved out of ``coordinator.py`` as a pure move (#1463 follow-up): the method
bodies are unchanged except that every name they used from
``coordinator.py``'s module namespace is read as ``_c.<name>``. That keeps
each lookup going through coordinator.py at call time, exactly as before,
so behaviour, log names and tests that patch coordinator-module attributes
stay the same.
"""
from __future__ import annotations

from typing import Any, TYPE_CHECKING, cast
from datetime import datetime
from collections.abc import Collection, Callable

from . import coordinator as _c
from .ev_availability import PLAN_CAR_FULL

if TYPE_CHECKING:
    from .types import PowerReadings, EnergyTotals
    from .battery_charge_scheduler import BatteryChargeScheduler
    from .coordinator_host import CoordinatorHost as _TypedHost
else:
    _TypedHost = object


def plan_ev_ends(host: Any, cid: str, cfg: dict[str, Any],
                 now: datetime) -> tuple[datetime, datetime | None]:
    """(#1609) What the plan packs this car toward: its departure, and where
    a kWh need stops counting (the car's day roll, ``kwh_day_end``; None
    for a % target). One reader for the demand collector and the ask
    signature (class 220). Both move as the clock passes them, though no
    setting changed: the signature holds them, so a plan made for the old
    ones does not stand."""
    config = getattr(host, "config", None) or {}
    return (_c.departure_for(cfg, now, config,
                             calendar_next=_c._calendar_next_for(host, cid)),
            _c.kwh_day_end(cfg, now, config))


def plan_ev_size(host: Any, cid: str, cfg: dict[str, Any]) -> tuple[int, float, float]:
    """(#1509) The sizes the plan packs a car with: its priority (the
    canonical one-list slot, #576 — a drag wins at once; the saved
    ``priority`` if that cannot be read) and its max and min current.
    The demand collector and the ask signature both read them here, so a
    change to one makes the plan again."""
    try:
        prio = int(host._ev_priority_for(cid))
    except Exception:  # noqa: BLE001
        prio = int(cfg.get("priority") or 0)
    return (prio,
            float(cfg.get("ev_max_current") or _c.DEFAULT_MAX_CHARGING_CURRENT),
            float(cfg.get("ev_min_current") or 6))


def plan_no_sale(host: Any, power: Any = None) -> bool:
    """(#1570) Does the plan leave the sale out? True when the host asked
    its batteries and none takes a sale command (``_sale_command_set`` is
    False). The sale blocks and the ask signature both read it here, so a
    fleet found unable to sell makes the plan again.

    Could not ask (no adapter yet, a stand-in, a raise): the last answer it
    had (``_plan_no_sale_seen``); after a restart, the one the saved plan
    was made with (its signature's ``no_sale`` term), so a restored plan is
    not made again for a cycle that cannot ask (review). Never asked: False,
    the plan plans the sale as before."""
    try:
        fn = getattr(host, "_sale_command_set", None)
        got = fn(power) if callable(fn) else None
    except Exception:  # noqa: BLE001 — could not ask
        got = None
    if isinstance(got, bool):
        try:
            host._plan_no_sale_seen = not got
        except Exception:  # noqa: BLE001 — a host that keeps nothing
            pass
        return not got
    seen = getattr(host, "_plan_no_sale_seen", None)
    if isinstance(seen, bool):
        return seen
    saved = getattr(host, "_plan_ev_conn_sig", None)
    try:
        return any(isinstance(t, tuple) and len(t) == 2 and t[0] == "no_sale"
                   and t[1] is True for t in (saved or ()))
    except TypeError:
        return False


class EnergyPlanAssemblyMixin(_TypedHost):
    """Mixin for :class:`SEMCoordinator` (``self`` is the coordinator)."""

    def _energy_plan_demand_signature(self, power: PowerReadings, energy: EnergyTotals | None = None) -> tuple[Any, ...]:
        """(#638) What the night is being ASKED for, as a comparable value.

        The stamp is once per night; this is how it learns the night changed
        underneath it. #638 specified the re-plan triggers as "price update,
        floor change, unplug, big deviation" — only unplug shipped, so on
        armed night 1 the EV target went 3.5 → 6.0 kWh at 22:19 and the
        ledger kept describing the old night while execution correctly
        followed the new floor.

        Deliberately COARSE: floors are rounded to 0.1 kWh and prices to the
        cent, so sensor jitter cannot re-plan the night every cycle — only a
        real change of the ask does. Anything unreadable degrades to a
        constant rather than raising, because a signature that throws would
        take the whole trigger down with it.
        """
        sig: list[Any] = []
        # 0. The collector's own gates, mirrored (round 4, 15.08). #759's
        #    rule — watch what the plan READS — has three more instances,
        #    and the collector names them: it stops at the charge MODE
        #    before it asks the plug or the car, and at the load's control
        #    MODE (then night-eligibility) before it asks the deficit or
        #    the room. A term past a closed gate is unread, so it can only
        #    restamp a plan that cannot change: live on .175 the mode sat
        #    at ``off``, the shared KEBA's plug flickered one cycle, and
        #    the night restamped TWICE with byte-identical output.
        #    Unevaluable gates fail VISIBLE (include the term) — the same
        #    direction the collector takes, for the same reason.
        from ..devices.base import DeviceControlMode as _DCM_SIG
        from ..consts.ev_charge_modes import at_least_kwh
        from .ev_night_targets import build_night_target_map, night_need_term
        _cfgs = {str(c.get("id") or ""): c
                 for c in (self.config.get("ev_chargers") or [])}
        # (#1509 round 3) Each car's night need itself, read by the
        # collector's own reader. The terms below name what the need is
        # made of; a level that moves is in none of them. A plan made by
        # day for a car that needed nothing stood when its level then read
        # 3.2 kWh lower, and the car charged at the dear rate from 17:16.
        try:
            _asks = (build_night_target_map(self, energy)
                     if energy is not None else {})
        except Exception:  # noqa: BLE001 — no need read is no term
            _asks = {}

        def _night_ok(cid: str) -> bool:
            """This charger's mode gate — ``off``, and ``solar_only`` with
            an "At least" of 0 (#634), never reach the plug/car questions."""
            try:
                return bool(self._mode_allows_night_charging(_cfgs.get(cid) or {}))
            except Exception:  # noqa: BLE001
                return True

        def _sem_may_switch(dev: Any) -> bool:
            """The load/comfort collectors' first gate: SURPLUS only."""
            try:
                return getattr(dev, "control_mode",
                               _DCM_SIG.SURPLUS) == _DCM_SIG.SURPLUS
            except Exception:  # noqa: BLE001
                return True

        def _night_may_serve(dev: Any) -> bool:
            """The load collector's ``day_only`` gate."""
            try:
                return bool(getattr(dev, "battery_eligible_overnight", False)
                            or getattr(dev, "top_up_policy", "") == "cheap_hours")
            except Exception:  # noqa: BLE001
                return True

        # 1. Connection — the original trigger, per-charger when available.
        #    ``power`` is the cycle's CONFIRMED plug answer
        #    (``_confirm_ev_connection``), so a UDP-polled charger's missed
        #    poll cannot restamp the night: the blip family arriving in the
        #    planner is what #753/N2-15.08 caught.
        _pc = getattr(power, "ev_connected_per_charger", None) or {}
        _fleet = bool(getattr(power, "ev_connected", False))
        _conn = tuple(sorted(
            (str(k), bool(self._plan_ev_connected(
                str(k), _cfgs.get(str(k)) or {}, power)))
            for k in _pc if _night_ok(str(k))
        ))
        if not _conn and not _pc and (not _cfgs or any(_night_ok(c) for c in _cfgs)):
            # No per-charger map at all: the fleet flag is the only answer
            # there is — but not on an install whose every charger has
            # opted out, where nobody reads it either.
            _conn = (("fleet", _fleet),)
        sig.append(("conn", _conn))
        # 2. Per-charger ask: floor, deadline, mode — and whether the car
        #    is still full (#756). Anchoring full happens mid-night with
        #    the plug still in; nothing else here moves, so without this
        #    term the stamped plan keeps its phantom EV blocks until an
        #    unrelated trigger fires.
        for cfg in (self.config.get("ev_chargers") or []):
            try:
                cid = str(cfg.get("id") or "")
                # The car-full question sits BELOW the mode gate in the
                # collector, so an opted-out charger's taper anchor is
                # unread — the knobs above stay, they are the opt-in.
                # (#1611) skip or plan, not the word: "full" and "no power
                # flowed" both skip, and the word the plan stamped stays
                # true when the other one joins it. A word-only change
                # re-planned the night on a restart that drops the level.
                _full = (bool(self._plan_car_left_out(cid, power))
                         if _night_ok(cid) else False)
                sig.append((
                    "ev", cid,
                    round(at_least_kwh(self.config, cfg), 1),
                    _c.departure_signature(
                        cfg, self.config,
                        calendar_next=_c._calendar_next_for(self, cid)),  # (#1023/#1087)
                    bool(cfg.get("ev_plan_one_block", False)),
                    _c.late_charge_s(cfg),
                    # (#1020) the mode it runs in, a schedule's included, so
                    # a schedule switching it re-plans
                    _c._ev_mode_now(cast(Any, getattr(self, "hass", None)), self.config, cfg),
                    _full,
                ))
            except Exception:  # noqa: BLE001 — one odd charger cfg is not fatal
                continue
            # (#1509) What the night need is made of — the % target, the
            # pack size, whether the car's level is read — behind the
            # collector's own gates (mode, then a plug that says no). The
            # term above holds only the kWh target, so a plan made while
            # the car's level was dark (the whole pack) stood after the car
            # said 1.6 kWh, and the car charged on at the dear rate.
            try:
                _plug = (self._plan_ev_connected(cid, cfg, power)
                         if _night_ok(cid) else False)
                if _plug is not False:
                    sig.append(night_need_term(self, cid, cfg))
                    # (#1509 round 3) the need the collector books: news
                    # when it GROWS (``demand_signature_changed``). Only
                    # while a plug sensor says the car is here: with none,
                    # a car on the road reads lower at each percent it
                    # uses, and each would make a new plan.
                    if _plug is True and cid in _asks:
                        sig.append(("ev_ask", cid,
                                    round(max(0.0, float(_asks[cid])), 1)))
                    # (#1509 sweep) the sizes the collector packs the car
                    # with: a lower max current left blocks sized for the
                    # old one, and a wait counted on power the car no
                    # longer gets
                    sig.append(("ev_size", cid, *plan_ev_size(self, cid, cfg)))
                    # (#1609) the departure the collector packs toward: it
                    # moves when the clock passes it, and a plan made for
                    # Saturday 07:14 stood all day with nothing placed
                    _dep, _day_end = plan_ev_ends(
                        self, cid, cfg, _c.dt_util.now())
                    sig.append(("ev_departure", cid, "|".join((
                        _dep.isoformat(),
                        _day_end.isoformat() if _day_end else ""))))
            except Exception:  # noqa: BLE001 — one odd charger cfg is not fatal
                continue
        # 3. Each load's remaining runtime deficit — the loads' equivalent of
        #    a floor. Rounded to 6-minute steps: a deficit shrinks every
        #    cycle while a device runs, and that is NOT a demand change.
        #    The stop flag (#760) is a demand-set input: the collector skips
        #    a stopped load, so the stop clearing mid-night (the room cooled
        #    back into the band) must re-plan to re-admit it.
        controller = getattr(self, "_surplus_controller", None)
        # (#1021) the relay locking or releasing a load changes what the
        # night may book — one term, so the lock lifting re-plans too.
        try:
            sig.append(("operator_locked", tuple(sorted(
                str(d.device_id) for d in (
                    controller.get_devices_sorted() if controller else [])
                if (getattr(d, "locked_by_operator", False) is True)))))
        except Exception:  # noqa: BLE001 — no roster is a valid shape
            pass
        for dev in (controller.get_devices_sorted() if controller else []):
            try:
                if not getattr(dev, "has_runtime_deficit", False):
                    continue
                if _c._band_engaged(dev):
                    continue  # (#1102) the collector leaves it out too
                if getattr(dev, "locked_by_operator", False) is True:
                    continue  # (#1021) the collector leaves it out too
                if not (_sem_may_switch(dev) and _night_may_serve(dev)):
                    continue  # the collector left it out before the deficit
                deficit_h = max(0.0, (dev.daily_min_runtime_sec
                                      - dev._daily_runtime_accumulated_sec) / 3600.0)
                sig.append(("load", str(dev.device_id), round(deficit_h * 10) / 10,
                            bool(getattr(dev, "stop_condition_met", False))))
            except Exception:  # noqa: BLE001
                continue
        # 4. Each engaged band's plannable ask (#638 Phase 3) — a comfort
        #    demand appearing or materially changing re-plans the day.
        #    Deliberately COARSE like the rest: kWh in 0.5 steps, the
        #    deadline in 30-min steps — a drifting thermometer must not
        #    re-plan every cycle.
        try:
            _now_sig = _c.dt_util.now()
            for dev in (controller.get_devices_sorted() if controller else []):
                try:
                    if not _sem_may_switch(dev):
                        continue  # the band of a device SEM may not switch
                    _fn = getattr(dev, "comfort_plan_demand", None)
                    # (#1369) the plan asks the GOAL (Keep at): a tank that
                    # cools below its start line after the stamp must re-plan
                    # — the drift ask needs a learned model a fresh install
                    # or a restart does not have. Presence only: a running
                    # goal's shrinking kWh must not re-plan every minute.
                    try:
                        goal = _fn(_now_sig, goal=True) if callable(_fn) else None
                    except TypeError:
                        goal = None
                    if goal:
                        # (#1081) the pre-heat tick changes what is asked
                        _pre = getattr(dev, "comfort_preheat_on", None)
                        _top = callable(_pre) and _pre() is True
                        sig.append(("comfort", str(dev.device_id),
                                    "goal-preheat" if _top else "goal"))
                        continue
                    ask = _fn(_now_sig) if callable(_fn) else None
                    if not ask:
                        continue
                    sig.append((
                        "comfort", str(dev.device_id),
                        round(float(ask["energy_kwh"]) * 2) / 2,
                        int(ask["deadline"].timestamp() // 1800),
                    ))
                except Exception:  # noqa: BLE001 — one band, not the trigger
                    continue
        except Exception:  # noqa: BLE001
            pass
        # 5. The SUPPLY side (the week picture, 2026-08-08): the day's
        #    free energy is a forecast that revises through the morning
        #    — Aug 6 was a 34-kWh day a dawn stamp would have priced at
        #    ~55, and nothing on the ask side would have re-planned it.
        #
        #    The term watches what the PLAN READS: the hours still AHEAD
        #    (``forecast_remaining_today_kwh``) and TOMORROW's day (the
        #    sunrise floor, and the room arbitrage may buy into). It used
        #    to watch the day TOTAL — a number the builder consumes
        #    nowhere. With dampening live (.175, 15.08) the total is
        #    rewritten every ~30 min as the correction re-prices hours
        #    ALREADY PRODUCED: 11 restamps in 7.3 h, one of which
        #    (16:42:05, 42 → 38 kWh) rebuilt byte-identical blocks. A
        #    retrospective correction is not news about the night.
        #
        #    The remaining does burn down every daylight minute, and that
        #    is time passing rather than the ask changing — so measured
        #    production EXPLAINS the decay: expected = anchored remaining
        #    − what has been produced since the anchor. Only the gap
        #    between expectation and reality (clouds, a real revision)
        #    re-anchors. Without a production reading the expectation is
        #    flat and the plain #759 deadband applies — never worse than
        #    before, which is also how a frozen counter (#681) degrades.
        try:
            _fd = _c.available_forecast(self)
            # (#1068) the SAME helper the day slots read — the anchor
            # watches what the plan reads.
            _rem = _c.plan_day_remaining_kwh(self)
            _tom = float(getattr(_fd, "forecast_tomorrow_kwh", 0.0) or 0.0)
            _made = getattr(energy, "daily_solar", None)
            _made = (float(_made) if isinstance(_made, (int, float))
                     and not isinstance(_made, bool) else None)
            # (#759) Quantizing alone cannot damp a value that LIVES at a
            # bucket edge: on N1 the dampened forecast wobbled 66.9↔67.1
            # around the 67 boundary, the rounding turned that into 66↔68,
            # and every flip was a full replan — coverage changed hands
            # every 20 s and no load could start under it. So the term is
            # computed from an ANCHOR that only moves when reality has
            # left the expectation by ≥ 3 kWh (1.5 buckets): jitter orbits
            # the anchor forever, a real revision re-anchors once.
            _a = getattr(self, "_sig_solar_anchor", None)
            if not (isinstance(_a, tuple) and len(_a) == 2):
                _a = None          # a pre-#759 float anchor: start over
            if _a is None:
                _expected = None
            else:
                _a_rem, _a_made = _a
                _expected = (max(0.0, _a_rem - max(0.0, _made - _a_made))
                             if _made is not None and _a_made is not None
                             else _a_rem)
            if _expected is None or abs(_rem - _expected) >= 3.0:
                self._sig_solar_anchor = _a = (_rem, _made)
            sig.append(("solar", round(_a[0] / 2.0) * 2.0))  # type: ignore[index]  # a None raises and is caught below
            _at = getattr(self, "_sig_solar_anchor_tomorrow", None)
            if _at is None or abs(_tom - _at) >= 3.0:
                self._sig_solar_anchor_tomorrow = _at = _tom
            sig.append(("solar_tomorrow", round(_at / 2.0) * 2.0))
        except Exception:  # noqa: BLE001 — no forecast is a valid shape
            # A transient read failure keeps the anchors: flipping to 0.0
            # and back would be two replans for one hiccup (#759).
            _a = getattr(self, "_sig_solar_anchor", None)
            _a_rem = _a[0] if isinstance(_a, tuple) and len(_a) == 2 else None
            sig.append(("solar",
                        round(_a_rem / 2.0) * 2.0 if _a_rem is not None
                        else 0.0))
            _at = getattr(self, "_sig_solar_anchor_tomorrow", None)
            sig.append(("solar_tomorrow",
                        round(_at / 2.0) * 2.0 if _at is not None else 0.0))
        # 6. The night's price curve — a provider publishing tomorrow's
        #    prices mid-evening changes where everything should go.
        try:
            ups = getattr(
                self._tariff_provider.get_tariff_data(), "upcoming_prices", None
            ) or []
            # (#1418) The whole list, which the provider bounds by time.
            # A cap of 96 points never took effect (the provider sent 48);
            # on the longer list it would cut a window that slides, and a
            # new point at its end every 15 minutes reads as news below.
            # (#765) ABSOLUTE keys, not window order: the upcoming window
            # slides every hour, and fingerprinting its contents by
            # position made a past slot dropping off read as "the night
            # changed" — 10 restamps in one N2 night with prices at
            # absolute timestamps identical throughout. Pairs of
            # (timestamp, price) let demand_signature_changed apply the
            # one rule that matters; index keys are the fallback for
            # providers whose points carry no timestamp.
            sig.append(("price", tuple(
                ((p.timestamp.isoformat()
                  if getattr(p, "timestamp", None) is not None else i),
                 round(float(p.price), 2))
                for i, p in enumerate(ups)
                if getattr(p, "price", None) is not None
            )))
        except Exception:  # noqa: BLE001 — no tariff is a valid shape
            sig.append(("price", ()))
        # 7. (#1362) "keep the battery in cheap hours" moves the battery's
        #    path through the night: turning it on or off is a new night
        from .sink_verdicts import plan_house_sink
        sig.append(("keep_pack", plan_house_sink(
            self.config, getattr(self, "_battery_adapters", None),
            keep_full=_c._keep_full_now(self))))
        # 8. (#1362) …and so does the hold through a one-price day: the
        #    cycle's own fact (``DearHold.night_fits``), the coming night's
        #    answer at the pack's level now
        sig.append(("keep_dear", _c._dear_hold_of(self).night_fits))
        # 9. (#1506) …and so does saving a small pack for the dearest
        #    hours: a new cut price keeps other hours
        sig.append(("save_dear", _c._plan_save_for_dear(self).signature()))
        # 10. (#1570) …and so does a fleet found unable to take a sale (its
        #     adapters built after the first plan, or a sale control
        #     withdrawn, #840): the plan then drops its sale blocks
        sig.append(("no_sale", plan_no_sale(self, power)))
        return tuple(sig)

    def _compose_tomorrow_preview(self, power: Any = None) -> dict[str, Any] | None:
        """(#638 consolidation / #722) The next energy day's books,
        previewed for the card's Tomorrow view — or None when the frame
        is unknowable. Anchored to TOMORROW's date throughout (the #722
        review's open MEDIUM was a tomorrow view composed from
        today-anchored values, whose rows changed with the hour you
        looked at it)."""
        from .day_ledger import tomorrow_preview
        from .ev_tariff_planner import resolve_deadline
        now = _c.dt_util.now()
        try:
            ns_s, ne_s = self.time_manager.get_night_window()
            sr_s = self.time_manager.get_sunrise_time()
            ss_s = self.time_manager.get_sunset_plus_10_time()

            # The COMING energy day is the one that stamps at the next
            # period boundary — whose date is NOT always calendar-
            # tomorrow: at 00:07 the boundary (06:07) is TODAY, and a
            # "now + 1 day" anchor previewed the day AFTER next — a
            # ~36 h axis with every window in the second day (PROD,
            # 00:07 on 2026-08-09). Every anchor derives from the
            # boundary's own date.
            stamps_at = resolve_deadline(now, ne_s)
            if stamps_at is None:
                return None
            _day = stamps_at

            def _at(hhmm: str) -> datetime:
                h, m = (int(x) for x in hhmm.split(":"))
                return _day.replace(
                    hour=h, minute=m, second=0, microsecond=0)

            sunrise, sunset = _at(sr_s), _at(ss_s)
            day_start, day_end = sunrise, _at(ns_s)
        except Exception:  # noqa: BLE001 — no frame, no preview
            return None
        if day_end <= day_start:
            return None
        try:
            _fd = _c.available_forecast(self)
            day_kwh = float(getattr(_fd, "forecast_tomorrow_kwh", 0.0) or 0.0)
        except Exception:  # noqa: BLE001 — no forecast, dark preview
            day_kwh = 0.0
        from .day_ledger import rate_cheap_fn, tariff_edges, tariff_price_at
        from .price_view import PriceView
        prov = self._tariff_provider
        # (#1456) where tomorrow's price changes inside an hour
        _edges = tariff_edges(prov, day_start, day_end)
        # (#820) tomorrow's hours, read off the weekday profile
        _home_at_day = self._day_home_w_at(day_start)
        preview = tomorrow_preview(
            day_start=day_start, day_end=day_end, day_kwh=day_kwh,
            sunrise=sunrise, sunset=sunset,
            home_w_at=_home_at_day,
            price_at=lambda ts: tariff_price_at(prov, ts),
            level_cheap_at=PriceView(prov).cheap_at,
            # (#1310) the cheap windows show the tariff's rate, not the
            # gate that refuses a day with one rate
            rate_cheap_at=rate_cheap_fn(prov),
            stamps_at=stamps_at,
            export_rate=self._export_rate_at(),   # (#924)
            edges=_edges,
        )
        # (08-08: "forecast and home consumption is something we
        # already know") — the preview's real content is what tomorrow
        # will ASK: each load's daily min-runtime × its calibrated draw,
        # each charger's daily target. Knowable today because the day
        # counters reset at midnight; no packing, no verdicts — that
        # plan honestly does not exist until it stamps.
        asks: list[dict[str, Any]]
        asks = []
        # (#1081) the COP function of each ask, by index — kept beside the
        # asks, not in them: ``known_asks`` is published as it is
        ask_cop: dict[int, Any] = {}
        _t_now_c2: list[Any] = []
        try:
            from ..devices.base import DeviceControlMode as _DCM
            _ctrl = getattr(self, "_surplus_controller", None)
            for _dev in (_ctrl.get_devices_sorted() if _ctrl else []):
                try:
                    # The preview must mirror the demand builder's intent
                    # gate (finding #1, PROD night 1 — and again 09.08:
                    # three peak_only Pro4PM metering channels showed
                    # 10 kWh asks). A device SEM never proactively runs —
                    # off / peak_only — asks nothing tomorrow.
                    if getattr(_dev, "control_mode", _DCM.SURPLUS) \
                            != _DCM.SURPLUS:
                        continue
                    _min_s = float(getattr(_dev, "daily_min_runtime_sec", 0)
                                   or 0)
                    _rated = float(getattr(_dev, "rated_power", 0.0) or 0.0)
                    if _min_s <= 0 or _rated <= 0:
                        continue
                    asks.append({
                        # (#1321) the same id tonight's plan uses, so one
                        # device is one row on the chart, not two
                        "id": f"load:{_dev.device_id}",
                        "kind": "load",
                        # (#1053) None = no name; the card shows the kind
                        # in the user's language, never the device id.
                        "label": str(getattr(_dev, "name", "") or "").strip()
                        or None,
                        "kwh": round(_rated * _min_s / 3600.0 / 1000.0, 2),
                        "power_w": _rated,
                    })
                    _cop_fn = _c._plan_cop_fn(self, _dev, _t_now_c2)
                    if _cop_fn is not None:
                        ask_cop[len(asks) - 1] = _cop_fn
                except Exception:  # noqa: BLE001 — one device, not the list
                    continue
            for _cfg in (self.config.get("ev_chargers") or []):
                try:
                    from ..consts.ev_charge_modes import at_least_kwh
                    _tgt = at_least_kwh(self.config, _cfg)   # (#1539) 0 is 0
                    if _tgt <= 0.05:
                        continue
                    # (#1321) the charger's own mode decides: off asks
                    # nothing, a full car takes nothing, and a sun-only
                    # mode never charges from the grid by day.
                    from ..consts.ev_charge_modes import effective_charge_mode_for
                    try:
                        _mode = effective_charge_mode_for(self.hass, self.config, _cfg)
                    except Exception:  # noqa: BLE001 — unknown mode: the old grid ask
                        _mode = None
                    if _mode == "off":
                        continue
                    _cid = str(_cfg.get("id") or "")
                    try:
                        if _cid and self._plan_car_left_out(_cid, power):
                            continue
                    except Exception:  # noqa: BLE001 — unknown fullness: keep the ask
                        pass
                    asks.append({
                        "id": f"ev:{_cfg.get('id')}" if _cfg.get("id") else None,
                        "kind": "ev",
                        "label": _c.charger_own_name(_cfg),  # (#1053)
                        "kwh": round(_tgt, 2),
                        "sun_only": _mode in ("solar_only", "solar_plus_battery"),
                    })
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001 — asks are additive, never fatal
            asks = []
        preview["known_asks"] = asks
        # (08-08: "we can also predict the battery level and when
        # the devices get surplus — pull it together") — the PROVISIONAL
        # pack: tomorrow's asks placed into tomorrow's own books by the
        # same packer, the battery seeded with the level TODAY'S plan
        # predicts for the morning (its walk already ends there). No
        # stamped plan → no honest seed → no provisional, rather than an
        # invented battery level.
        preview["provisional"] = None
        try:
            # The SAME capacity source the plan itself walks with — the
            # coordinator attribute, not a config key (a parallel source
            # is how the clone's battery row went missing while its
            # arbitrage line happily said /15.0).
            cap_kwh2 = _c._fleet_capacity_of(self, power)
            _stash = getattr(self, "_energy_plan_shadow", None)
            _sl = (_stash.get("slots") if isinstance(_stash, dict)
                   else None) or []
            soc_seed = None
            if _sl:
                soc_seed = float(_sl[-1].get("soc_kwh") or 0.0)
            elif (power is not None
                  and getattr(power, "battery_soc", None) is not None
                  # (#1284) a SOC never read is no seed — unless there is
                  # no pack, whose row is empty either way
                  and (getattr(power, "battery_soc_known", True)
                       or cap_kwh2 <= 0)):
                # (PROD, 08-08) an IDLE today has no trajectory
                # to seed from — but the live SOC is not an invented
                # number, and a quiet today must not erase tomorrow's
                # battery row.
                soc_seed = max(0.0, float(power.battery_soc)) / 100.0                     * cap_kwh2
            if soc_seed is not None:
                from .day_ledger import (build_day_slots,
                                         provisional_soc_curve)
                from .energy_planner import (Demand, battery_at_end,
                                                build_night_ledger, pack_night)
                from .sink_verdicts import plan_house_sink
                slots2 = build_day_slots(
                    start=day_start, end=day_end, day_kwh=day_kwh,
                    sunrise=sunrise, sunset=sunset,
                    home_w_at=self._day_home_w_at(day_start),   # (#820)
                    price_at=lambda ts: tariff_price_at(prov, ts),
                    level_cheap_at=PriceView(prov).cheap_at,
                    rate_cheap_at=rate_cheap_fn(prov),
                    # (#924) These slots go to build_night_ledger and the
                    # REAL pack_night below — this is a packing site, and
                    # unpriced it preferred the sun by fiat while the
                    # stamped plan priced it. One forecast, one tariff,
                    # two different answers; the preview was the wrong one.
                    export_rate=self._export_rate_at(),
                    co2_at=lambda ts: self._co2_at(ts),
                    # (#1456) the same slots tomorrow_preview read
                    edges=_edges,
                    # (#1566) the peak hold below asks each slot's peak word
                    level_peak_at=lambda ts: PriceView(prov).at(ts).peak,
                )
                labels2 = {}
                demands2 = []
                for i, ask in enumerate(asks):
                    did = ask.get("id") or f"{ask['kind']}:{i}"
                    labels2[did] = ask["label"]
                    power = float(ask.get("power_w") or 0.0)
                    if ask["kind"] == "ev" and power <= 0:
                        # the min-amps floor rate — the honest EV pace
                        power = 4140.0
                    if power <= 0:
                        continue
                    demands2.append(Demand(
                        # DEMAND-KIND: the preview asks are load and ev only
                        id=did, kind=ask["kind"],
                        energy_kwh=float(ask["kwh"]),
                        max_power_w=power, min_power_w=power,
                        deadline=day_end, priority=i, source="grid",
                        cop_at=ask_cop.get(i),     # (#1081)
                    ))
                # the reserve, as tonight's plan reads it
                _reserve = _c._battery_floor_for(self)[0]
                _floor2 = _reserve / 100.0 * cap_kwh2
                _md_w = float(self.config.get(
                    "battery_max_discharge_power", 5000.0) or 5000.0)
                # (#1069) the PLANNING limit (cap − hysteresis), as the real
                # ledger uses: the preview sized against the raw cap and
                # promised a band the night it previews would not book.
                try:
                    _peak_w = float(self._planning_peak_w() or 0.0)
                except Exception:  # noqa: BLE001
                    _peak_w = 0.0
                ledger2 = build_night_ledger(
                    slots2, soc_kwh=soc_seed, floor_kwh=_floor2,
                    max_discharge_w=_md_w, peak_limit_w=_peak_w,
                    capacity_kwh=cap_kwh2,
                    # (#1362) the live hold's WHEN, as tonight's plan reads it
                    house_sink_enabled=plan_house_sink(
                        self.config, getattr(self, "_battery_adapters", None),
                        keep_full=_c._keep_full_now(self)),
                    # (#970, #1460) …and the live peak hold
                    peak_hold=_c._plan_peak_hold(self, soc_seed, cap_kwh2),
                    # (#1362) …and the hold through a one-price day: this
                    # is the night AFTER the coming one, so its own sun
                    keep_for_dear=_c._dear_hold_of(self).later_sun_kwh,
                    # (#1506) …and a pack saved for the dearest hours
                    save_for_dear=_c._plan_save_for_dear(self),
                    # (#1601) the room for that sun, up to where the packs stop
                    sun_top_pct=_c._sun_top_of(self))
                plan2 = pack_night(
                    demands2, ledger2, floor_kwh=_floor2,
                    max_discharge_w=_md_w, peak_limit_w=_peak_w)
                from .energy_planner import keep_sun_only
                _sun_starts = {s.start for s in slots2
                               if getattr(s, "cap_override_w", None) is not None}
                _sun_only = [a.get("id") or f"{a['kind']}:{i}"
                             for i, a in enumerate(asks) if a.get("sun_only")]
                _allocs2, _no_sun = keep_sun_only(
                    plan2.allocations, _sun_starts, _sun_only)
                curve = provisional_soc_curve(
                    ledger2, capacity_kwh=cap_kwh2,
                    max_charge_w=float(self.config.get(
                        "battery_max_charge_power_w", 5000.0) or 5000.0))

                # Compress for the recorder budget: ≤ 5 waypoints + end.
                if len(curve) > 6:
                    step = max(1, (len(curve) - 1) // 5)
                    curve = curve[:-1:step] + [curve[-1]]
                # Allocations arrive SLOT-major — merge each ask's
                # back-to-back windows into runs (the #638 G3c lesson:
                # group by id first, neighbours in the list never merge).
                _by_id: dict[str, Any]
                _by_id = {}
                for a in _allocs2:
                    _by_id.setdefault(a.demand_id, []).append(a)
                _blocks2: list[Any]
                _blocks2 = []
                for _did, _rows in _by_id.items():
                    _rows.sort(key=lambda a: a.start)
                    for a in _rows:
                        if (_blocks2 and _blocks2[-1]["id"] == _did
                                and _blocks2[-1]["end"] == a.start.isoformat()):
                            _blocks2[-1]["end"] = a.end.isoformat()
                        else:
                            _blocks2.append({
                                "id": _did,
                                "label": labels2.get(_did),
                                "start": a.start.isoformat(),
                                "end": a.end.isoformat(),
                            })
                preview["provisional"] = {
                    "soc_start": round(soc_seed, 2),
                    "soc_curve": curve,
                    "fits": plan2.fits and not _no_sun,
                    "blocks": _blocks2,
                    # (#1321) asks the sun cannot carry in their mode
                    "not_enough_sun": [{"id": d, "label": labels2.get(d)}
                                       for d in _no_sun],
                    # (#1321) the battery when tomorrow's preview ends
                    "battery_end": battery_at_end(ledger2, _floor2, cap_kwh2),
                }
        except Exception:  # noqa: BLE001 — provisional is additive, never fatal
            preview["provisional"] = None
        return preview

    def _energy_plan_tick(self, power: PowerReadings, energy: EnergyTotals) -> None:
        """(#638) The once-per-night stamp + demand-shape replan trigger.

        (#638 G3) Runs in BOTH modes — the plan is itself an observer
        construct, and it does not depend on the battery scheduler being
        enabled (PROD: static tariff, summer — EV floors + Tier-2 loads
        still need a plan). Two live placement lessons in one: the
        scheduler.enabled gate AND the observer gate each silenced it on
        the machine it was soaking on. Own once-per-NIGHT trigger; the
        scheduler's evaluate/replans recompute on top when it runs.

        (night 3) Called BEFORE the charging decisions in the update cycle:
        the EV chain used to run first, so the cycle in which a car
        connected was decided against the stale plan — one honest `active`
        blip in observer, one real enable-then-revoke against hardware.
        """
        try:
            _sched = self._battery_charge_scheduler
            _now_l = _c.dt_util.now()
            # (#638 Phase 3) Feed the drift learners — every cycle, not
            # only at stamp time: the comfort model needs continuous
            # ON/OFF temperature history to say when a room hits its
            # limit and what banking back costs.
            try:
                _ctrl = getattr(self, "_surplus_controller", None)
                for _dev in (_ctrl.get_devices_sorted() if _ctrl else []):
                    try:
                        _rec = getattr(_dev, "record_comfort_sample", None)
                        if callable(_rec):
                            _rec(_now_l)
                        self._record_drift_rows(_dev, _now_l)    # (#1081)
                    except Exception:  # noqa: BLE001 — one device, not all
                        continue
            except Exception:  # noqa: BLE001 — sampling must never gate
                pass
            # (horizon-spanning) One plan per ENERGY DAY — night-end to
            # night-end — not one per night: the plan always covers now →
            # the coming night's end, so a daytime tick stamps the
            # day+night plan (comfort banking and load scheduling into
            # surplus windows need a daytime answer) and the sunrise
            # boundary opens the next period. The night end is the same
            # sunset/sunrise-anchored min(sunrise, latest_end) every
            # night source runs on. A restart at any hour still owes the
            # rest of the horizon a plan.
            _night_of = None
            try:
                from .ev_tariff_planner import resolve_deadline as _resolve
                _ne = _resolve(_now_l, self.time_manager.get_night_end_time())
                if _ne is not None:
                    _night_of = _ne.date()
            except Exception:  # noqa: BLE001 — degrade to the old night key
                _night_of = None
            if _night_of is None:
                _night_of = (_now_l - _c.timedelta(hours=12)).date()
            # (P3, 13.08) A COLD world is not a changed night. The first
            # boot ticks run before the device-runtime restore (and, until
            # the eager fix above, before the per-charger detectors), so a
            # signature computed here reads wrong deficits and a cold
            # fullness term — and comparing it against the restored stamp's
            # warm signature restamped the night on every reboot
            # (11:13:26 restamp vs 11:13:37 restore, P3 provocation).
            # Neither compare NOR stamp until the restore has run; the tick
            # retries within a cycle. Default True: only the real setup
            # path sets False, so bare test fakes keep their behaviour.
            if not getattr(self, "_runtimes_restored", True):
                return
            # (#1503) A stamp whose period has ended is cleared at once, wait
            # or not: that night is over, and its record closes now, not
            # when the next plan can be made (a restart at 07:05 kept the
            # night open through the forecast's wait).
            if getattr(self, "_shadow_plan_date", None) not in (None, _night_of):
                self._shadow_plan_date = None
            # (#1503) A forecast still loading after a start is a cold world
            # too: no reading is not "no sun". Compared, its 0 kWh moved the
            # solar term and restamped a restored plan; built, the plan
            # booked the car and the loads on the grid for sun that was on
            # its way. Neither compare NOR stamp until the forecast reads
            # (``forecast_ready_for_plan``: the battery plan's rule, at most
            # ``FORECAST_PLAN_WAIT_S`` of uptime). A restored plan steers
            # meanwhile; the samples above keep running.
            if not _c.forecast_ready_for_plan(self):
                _c.log_on_change(
                    _c._LOGGER, "energy_plan:forecast_wait",
                    _c.logging.DEBUG,
                    "ENERGY-PLAN: waiting for the solar forecast to load "
                    "(#1503)")
                return
            _c.log_on_change(_c._LOGGER, "energy_plan:forecast_wait",
                             _c.logging.DEBUG,
                             "ENERGY-PLAN: solar forecast wait over")
            # (#638) DEMAND-SHAPE replan. #638 specified the triggers as
            # "price update, floor change, unplug, big deviation"; only
            # unplug shipped, so raising the EV target at 22:19 on armed
            # night 1 left the ledger describing a night that no longer
            # existed while execution correctly followed the new floor.
            # One signature over every input that changes WHAT is asked of
            # the night — connection, EV floor/deadline/mode, each load's
            # runtime deficit, and the night's price curve.
            _demand_sig = self._energy_plan_demand_signature(power, energy)
            cause = "initial"
            # (#1503) A plan another path owed while the forecast loaded
            # (the day charge found switched off) is made now. The stamp
            # stays: cleared, it would close the night's record, and a
            # build that cannot run yet (no battery level) would leave it
            # cleared. The flag ends only when the plan is made.
            owed = getattr(self, "_replan_after_forecast", False) is True
            if owed:
                cause = ("forecast loaded"
                         if _c.available_forecast(self) is not None
                         else "forecast wait over")
            # (00:30 on 08-09) the explicit re-plan lever — now
            # that the plan survives reboots, restart-as-replan retires
            # and the service is the honest test/ops lever.
            if getattr(self, "_manual_replan_requested", False):
                self._manual_replan_requested = False
                self._shadow_plan_date = None
                cause = "manual"
                _c._LOGGER.info(
                    "ENERGY-PLAN (#638): manual re-plan requested — "
                    "restamping the period")
            # (#775) A revision re-PLANS unconditionally, but whether it
            # re-STAMPS is decided AFTER the rebuild, against the packed
            # answer — so the sig diff and the outgoing plan are carried
            # to the stamp site instead of logged here.
            _prev_sig_775 = _prev_plan_775 = None
            if (not owed
                    and getattr(self, "_shadow_plan_date", None) == _night_of
                    and self._plan_ev_conn_sig is not None
                    and _c.demand_signature_changed(
                        self._plan_ev_conn_sig, _demand_sig)):
                _prev_sig_775 = self._plan_ev_conn_sig
                _prev_plan_775 = getattr(self, "_energy_plan_shadow", None)
                self._shadow_plan_date = None
                # (night 3, finding 3) the re-stamp says why it exists —
                # shrinking the ASK to 0.5 kWh silently became "the"
                # night, indistinguishable from the first answer.
                cause = "ask changed"
            if owed or getattr(self, "_shadow_plan_date", None) != _night_of:
                # Stamp only on a READY-world answer: the first refresh
                # after a restart sees zero registered devices (delayed
                # rediscovery) — that degenerate shape retries next cycle.
                # Same for a battery SOC that hasn't reported yet (armed
                # night 1, second stamp): the 21:53:30 restart stamped
                # 86 s before the SOC's first reading, the trajectory
                # walked from nothing, takeover landed on the FIRST slot
                # and every battery demand yielded a battery that was
                # actually at 63 %. A silent sensor is not an empty
                # battery (#638 finding #3) — wait for the reading.
                # A saved capacity is not proof of a battery (#1063): the
                # settings flow saves a default even on battery-less homes.
                # Use the same presence check as battery_capacity_kwh so
                # an absent pack cannot leave EV/load plans stale forever.
                # A pack that is merely not read YET (UNKNOWN presence, SOC and
                # capacity sensors still loading after a restart) is not an
                # absent one: only a plain ABSENT, or an unseen pack that
                # stayed unseen for 10 minutes of uptime, may plan without it.
                _batt_ready = _c.battery_soc_ready_for_plan(self, power)
                if _batt_ready and self._shadow_energy_plan(
                        _sched, energy, power,
                        replan_cause=cause):
                    if (cause == "ask changed"
                            and isinstance(_prev_plan_775, dict)
                            and _c.plan_decision_core(self._energy_plan_shadow)
                            == _c.plan_decision_core(_prev_plan_775)):
                        # (#775) The ask moved, the rebuild ran, and the
                        # packed answer is byte-for-byte the decision the
                        # night already has — an identical repack is free.
                        # Keep the stamp (computed_at marks a DECISION),
                        # advance the signature baseline so this revision
                        # does not re-fire every cycle. Manual re-plans
                        # never take this path: "decide again, now" must
                        # visibly answer, even with "same answer".
                        if _c.intraday_forecast_on(self) and isinstance(
                                self._energy_plan_shadow, dict):
                            # (#1068) same decision, fresh sky.
                            self._energy_plan_shadow = (
                                _c.keep_decision_take_trajectory(_prev_plan_775,
                                    self._energy_plan_shadow,
                                    _c.dt_util.now().isoformat()))
                        else:
                            self._energy_plan_shadow = _prev_plan_775
                        _c._LOGGER.debug(
                            "ENERGY-PLAN (#775): the ask moved (%s → %s) "
                            "but the packed answer is identical — "
                            "stamp kept", _c.signature_for_log(_prev_sig_775),
                            _c.signature_for_log(_demand_sig))
                    elif cause == "ask changed":
                        _c._LOGGER.info(
                            "ENERGY-PLAN (#638): the night's demands "
                            "changed (%s → %s) — replanning",
                            _c.signature_for_log(_prev_sig_775),
                            _c.signature_for_log(_demand_sig))
                    if owed:
                        self._replan_after_forecast = False
                        _c._LOGGER.info(
                            "ENERGY-PLAN (#1503): the plan is made again "
                            "after the wait for the solar forecast (%s)",
                            cause)
                    self._shadow_plan_date = _night_of
                    self._plan_ev_conn_sig = _demand_sig
                    # (#638) the stamp is state — persist it so a reboot
                    # re-seats the SAME night (saved by the normal
                    # delayed-save cycle, the W/A precedent).
                    _st = getattr(self, "_storage", None)
                    if _st is not None:
                        try:
                            from .battery_charge_scheduler import (
                                serialize_battery_verdict,
                            )
                            from .thin_sun import refs_to_store
                            _st.set_energy_plan_state({
                                "plan": self._energy_plan_shadow,
                                "period": _night_of.isoformat(),
                                "sig": _demand_sig,
                                "day_refs": refs_to_store(      # (#1538)
                                    getattr(self, "_thin_sun_refs", None)),
                                # (#638 C4c) the WHAT beside the WHEN — a
                                # reboot mid-block outside the evaluation
                                # window must still actuate.
                                "battery_verdict": serialize_battery_verdict(
                                    getattr(_sched, "_decision", None)
                                    if _sched is not None else None),
                            })
                        except Exception:  # noqa: BLE001 — persist is best-effort
                            pass
        except Exception:  # noqa: BLE001 — shadow must never break the cycle
            _c._LOGGER.debug("shadow energy plan trigger skipped", exc_info=True)

    def _shadow_energy_plan(self, scheduler: BatteryChargeScheduler, energy: Any, power: PowerReadings | None = None,
                               replan_cause: str = "initial") -> bool:
        """#638 G3 — compute the joint energy plan in shadow mode.

        Demands are built from the REAL models — ``build_night_target_map``
        per charger (mode-gated), load runtime deficits, the scheduler's own
        battery deficit — under one hourly price curve and one peak cap.
        Output: INFO summary (the 22:00 answer), DEBUG per-allocation lines,
        and ``self._energy_plan_shadow`` for diagnostics. No actuation.

        Returns True when the answer came from a READY world and the night
        may be stamped; False on the degenerate warm-up shape (first refresh
        after startup: zero devices registered, empty target map, zero
        deficit — caught live on TEST) so the trigger retries next cycle.
        """
        from . import build_view as _bv  # (#1440) the one battery-help reader
        try:
            from datetime import timedelta as _td
            from .energy_planner import (
                Demand, LedgerSlot, battery_at_end, build_night_ledger, demand_why,
                pack_night,
            )
            from .sink_verdicts import plan_house_sink
            from .ev_night_targets import build_night_target_map
            from .ev_tariff_planner import (
                night_charge_end, resolve_deadline)

            now = _c.dt_util.now()
            # (#638 G4) the log tag is the honest mode of THIS stamp: while
            # the actuation switch is on, the plan's blocks feed the night
            # signals — the lines must say so.
            tag = ("active" if getattr(self, "_energy_plan_actuation", False)
                   else "shadow")
            try:
                night_end_s = self.time_manager.get_night_end_time()
            except Exception:  # noqa: BLE001 — window end is best-effort
                night_end_s = None
            night_end = resolve_deadline(now, night_end_s) or (now + _td(hours=8))
            # (#1330) The day part's end, read once: the slots below and
            # the load demands' daylight wait both stop there.
            plan_day_end = _c._plan_day_end(
                getattr(self, "time_manager", None), now, night_end)

            demands = []
            # Display names per demand id, for the card (#638 G3c). Kept OUT
            # of the pure planner: ``Demand`` stays free of presentation.
            labels = {}
            # EV floors — the REAL per-charger night-need map (#652 closure).
            targets = build_night_target_map(self, energy) if energy is not None else {}
            cfg_by_id = {c.get("id"): c for c in self.config.get("ev_chargers", [])
                         if isinstance(c, dict)}
            mode_opted_out = []
            disconnected = []
            car_full: list[str] = []
            car_declined: list[str] = []    # (#1611) took no power when offered
            # (#638 C7) The load side's twin of those lists.
            left_out_loads = []
            for cid, kwh in targets.items():
                cfg = cfg_by_id.get(cid, {})
                # Mirror the execution gate (finding #4, TEST night 2026-07-30).
                # ``build_night_target_map`` answers "how much does this charger
                # still NEED" — not "will SEM give it any tonight". The night
                # loop decides that separately, with
                # ``_mode_allows_night_charging`` (``off``, and ``solar_only``
                # with an "At least" of 0, #634). Live: EV mode
                # Off, SEM's own state reading "Night charging disabled", and
                # the shadow still planned 10 kWh of grid for it. Sibling of
                # finding #1 (the off-mode load) — the plan is only worth
                # trusting where it packs what execution would actually run.
                try:
                    mode_night_ok = bool(self._mode_allows_night_charging(cfg))
                except Exception:  # noqa: BLE001 — unevaluable: plan it
                    # Over-planning shows up in the summary; a demand deleted
                    # by a broken gate would be invisible. Fail visible.
                    mode_night_ok = True
                if not mode_night_ok:
                    mode_opted_out.append(cid)
                    continue
                # (#638 night 3) A car that is KNOWN absent is not a demand:
                # both machines packed kWh for unplugged cars — ledger spent
                # on a demand that can never draw, real demands starved
                # behind it. Only a configured plug sensor may answer "no"
                # (None = nothing to ask → plan it, the mode-gate
                # precedent). The plug-in re-plans within a cycle because
                # connection is term 1 of the demand signature — proven
                # live on the clone: connect 00:07:32, stamp same second.
                if self._plan_ev_connected(cid, cfg, power) is False:
                    disconnected.append(cid)
                    continue
                # (#756, N1) A car that is KNOWN full is not a demand. The
                # target map answers ``target − daily`` off the calendar
                # counter, which rolls at midnight — at 00:01 the ask for a
                # 100 % car jumped to the full 20 kWh and the phantom
                # displaced the real loads under the peak cap (sim_heizband
                # fits→yields at exactly 00:01; the morning unplug flipped
                # it straight back). Only a definite yes skips; an unknown
                # car is planned — the two gates above set the precedent.
                # (N2, 15.08) The accessor asks the meter too: a car that
                # is DRAWING is not a full car, however the anchor's
                # arithmetic reads mid-delivery.
                # (#1611) A refused start is left out too, under its own
                # word: the card said "car is already full" for a car that
                # had just been plugged in and took no power.
                _car_out = self._plan_car_left_out(cid, power)
                if _car_out:
                    (car_full if _car_out == PLAN_CAR_FULL
                     else car_declined).append(cid)
                    continue
                if kwh <= 0.05:
                    continue
                # (#638 armed night 1) MEASURED W/A, nameplate fallback: the
                # packer sized the floor at nameplate 6.9 kW, found no slot
                # under the 6.0 kW peak, and yielded a car that then charged
                # at 4.85 kW below the threshold all night.
                # (#716) still called WITH power: this is the live feed of the
                # EMA fallback (it learns on the call); the block sizes below
                # read the #846 table first.
                self._ev_watts_per_amp(cid, cfg, power)
                # (#1023) The departure the card shows: a charger without
                # a time of its own leaves at the global one, not at the
                # night window's end.
                deadline, ev_day_end = plan_ev_ends(self, cid, cfg, now)
                # (#1509) priority and the current range, read by the one
                # helper the ask signature reads too
                ev_prio, ev_max_a, ev_min_a = plan_ev_size(self, cid, cfg)
                labels[f"ev:{cid}"] = _c.charger_own_name(cfg)  # (#1053)
                # (#1381 D23, #1469) one predicate: the thin-sun booking and
                # the no-cheaper-hour day gate both ask it, once
                _sun_tariff = bool(_c._sun_tariff_day_of(self, cfg))
                demands.append(Demand(
                    id=f"ev:{cid}", kind="ev", energy_kwh=float(kwh),
                    # (#846) sized from the measured table per setpoint —
                    # on the PROD Zoe the 8 A floor is 3.3 kW, not 8 × W/A
                    max_power_w=self._ev_watts_for_amps(cid, cfg, ev_max_a),
                    min_power_w=self._ev_watts_for_amps(cid, cfg, ev_min_a),
                    # (#1609) a kWh need ends where the car's day rolls
                    deadline=night_charge_end(
                        deadline, night_end, None, need_end=ev_day_end),
                    # The one list counts 1 = HIGHEST (get_devices_sorted)
                    # and the packer packs LOWEST first — the directions
                    # already agree. The old negation REVERSED the list:
                    # armed night 1 packed rank 14 first and the EV (rank 1)
                    # dead last (#638).
                    priority=ev_prio,
                    source="grid",   # never-EV-from-battery (standing rule)
                    # (#638 one-gate C3) The contactor's anti-cycle window
                    # moved from the retired dwell hysteresis into the
                    # packer's #688 quantization: a 15-minute jagged market
                    # cannot hand the charger scattered quarter-hour blocks.
                    min_run_s=int(self.config.get(
                        "ev_min_block_minutes", 15)) * 60,
                    min_gap_s=int(self.config.get(
                        "ev_min_block_minutes", 15)) * 60,
                    # (#1023) one continuous block, per charger, off by
                    # default
                    contiguous=bool(cfg.get("ev_plan_one_block", False)),
                    # (#1023) the late charge right before departure
                    late_s=_c.late_charge_s(cfg),
                    # (#1383) cheap-hours mode: a thin sun hour may be topped
                    # up from the grid at its import price — but only for the
                    # Min floor, the one need the live gate buys grid for
                    # (``kwh`` is that floor: bound="min", > 0.1 as in decide)
                    # (#1440) …and only with the battery switch OFF: with it
                    # on, the pack pays a thin sun hour and the live gate
                    # says "battery_would_pay" — the plan must not book a
                    # grid block the charger will never run. One reader,
                    # ``_battery_may_assist_ev``, for plan and gate.
                    grid_in_sun=bool(_sun_tariff
                                     and float(kwh) > 0.1
                                     and not _bv._battery_may_assist_ev(
                                         self.config, cfg)),
                    # (#1417) a charger on its own tariff is planned on it —
                    # the same reader the loads and its live gate use (#812)
                    tariff=_c._ev_plan_tariff(self, cid),
                    # (#1469) Sun + tariff, help on or off: a dark day hour
                    # only while waiting gains nothing — the live step's rule
                    no_cheaper_day=bool(_sun_tariff and float(kwh) > 0.1),
                ))
            # Load min-runtime deficits eligible for a night source.
            controller = getattr(self, "_surplus_controller", None)
            # (#812) a device on its own tariff is planned on it (one reader:
            # the same ``DeviceTariffs`` the live gate stamps from)
            _dtariffs = getattr(controller, "device_tariffs", None)
            _plan_tariff = ((lambda d: _dtariffs.plan_tariff(d)) if _dtariffs is not None
                            else (lambda d: None))
            # (#1081) A heat pump with a COP curve ranks its hours by the
            # price of HEAT: price ÷ COP at that hour's outdoor temperature
            # (the forecast SEM already reads; the reading now where the
            # forecast has no row; the flat COP when neither says). RANK
            # ONLY: the kWh it asks for and the cost the plan reports stay
            # electricity. No curve → None → the packer sees exactly today's
            # demand.
            _t_now_c: list[Any] = []

            def _plan_cop_at(dev: Any) -> Any:
                return _c._plan_cop_fn(self, dev, _t_now_c)
            loads_seen = 0
            loads_eligible = 0
            from ..devices.base import DeviceControlMode as _DCM
            from .surplus_controller import grid_top_up_waits_until
            # (#1330) By day, execution buys a load's grid finish only once
            # the sun is out of time (#953). A block the plan puts before
            # that is a run the card shows and SEM does not do.
            # A battery-run load (night only, #633) is not moved here: the
            # day part's battery path has no sun refill, so its night would
            # read empty.
            try:
                _sun = _c._daylight_frame(self.time_manager, now)
            except Exception:  # noqa: BLE001 — no sun frame: the wait is off too
                _sun = None

            def _load_sun_wait(dev: Any, tier2: bool) -> Any | None:
                if plan_day_end is None or tier2 or _sun is None:
                    return None            # no day hours, or no wait to copy
                waits = grid_top_up_waits_until(
                    dev, sunrise=_sun[0], sunset=_sun[1])
                return None if waits is None else min(waits, plan_day_end)

            # (#638 C7) Every load the collector leaves out owes the user a
            # why — the EV side has said so since C7 while the load side
            # skipped in five places silently, and "why isn't my heater in
            # tonight's plan?" had no answer anywhere on the card.
            # (#744) …and it owes it BY NAME. ``labels`` was assigned only
            # after every gate passed, so precisely the rows that need a
            # name never got one and the card fell back to the id slug:
            # PROD read `energy_dashboard_shellyplus1pm_441793d5470c`
            # where its roster says "Bad / Dusche / Gäste".
            def _left_out(dev: Any, why: str) -> None:
                left_out_loads.append({
                    "id": f"load:{dev.device_id}", "why": why,
                    "label": str(getattr(dev, "name", "") or "").strip() or None,
                })

            for dev in (controller.get_devices_sorted() if controller else []):
                try:
                    loads_seen += 1
                    # (#744) Is this a night candidate AT ALL? A device that
                    # was never asked for guaranteed runtime cannot become a
                    # night demand in ANY mode — the demand's energy is
                    # ``rated × (min_runtime − accumulated)``, which is zero
                    # by construction. Asked FIRST, and silently: the mode
                    # gate below used to answer for these, so a roster of
                    # Energy-Dashboard imports (control_mode defaults to
                    # PEAK_ONLY) printed its own default state as a why-not
                    # list every night — nine of PROD's eleven rows, ~45 of
                    # #744's forty-seven. A non-candidate owes no
                    # explanation; ``loads_seen`` still counts it, so the
                    # quiet night keeps saying "no load needs a night run".
                    if int(getattr(dev, "daily_min_runtime_sec", 0) or 0) <= 0:
                        continue
                    # The plan must mirror the intent gate (finding #1, PROD
                    # night 1): an off/peak_only device is never night-run by
                    # compute_load_intent — planning it (the off-mode heizband
                    # "yielded" 3.1 kWh) diverges from execution.
                    if getattr(dev, "control_mode", _DCM.SURPLUS) != _DCM.SURPLUS:
                        _left_out(dev, "load_mode")
                        continue
                    # (#1021) the operator's relay holds it: the plan must
                    # not book energy the relay will not let through.
                    if getattr(dev, "locked_by_operator", False) is True:
                        _left_out(dev, "operator_lock")
                        continue
                    if not getattr(dev, "has_runtime_deficit", False):
                        _left_out(dev, "no_runtime_need")
                        continue
                    # (#1102) a heater with a thermometer band: the band
                    # leads, its run time asks nothing (layer 1 mirrors it).
                    # (#1335) One rule per load: the layers always switch.
                    if _c._band_engaged(dev):
                        _left_out(dev, "band_leads")
                        continue
                    # (#760, N1) The intent's HARD STOP outranks the deficit:
                    # a banked comfort band (room already past target+offset)
                    # sets ``stop_condition_met`` and clause 3 kills the run
                    # ABOVE tier-2 — every cycle, covered or not. The
                    # heizband spent a whole night packed fits+COVERED while
                    # the executor was rightly refusing. Fourth mirrored
                    # gate (mode, connectivity, car-full, this); the stop
                    # state rides the demand signature, so it CLEARING
                    # re-plans and re-admits the demand within a cycle.
                    if getattr(dev, "stop_condition_met", False):
                        _left_out(dev, "stop_condition")
                        continue
                    night_ok = (getattr(dev, "battery_eligible_overnight", False)
                                or getattr(dev, "top_up_policy", "") == "cheap_hours")
                    if not night_ok:
                        _left_out(dev, "day_only")
                        continue
                    loads_eligible += 1
                    deficit_h = max(0.0, (dev.daily_min_runtime_sec
                                          - dev._daily_runtime_accumulated_sec) / 3600.0)
                    # rated_power is the CALIBRATED draw (learned from the real
                    # consumption, #576) — the plan is only as accurate as this.
                    rated = float(getattr(dev, "rated_power", 0.0) or 0.0)
                    if deficit_h <= 0 or rated <= 0:
                        _left_out(dev, "no_rated_power")
                        continue
                    tier2 = bool(getattr(dev, "battery_eligible_overnight", False))
                    labels[f"load:{dev.device_id}"] = (
                        str(getattr(dev, "name", "") or "").strip() or None)
                    demands.append(Demand(
                        id=f"load:{dev.device_id}", kind="load",
                        energy_kwh=rated * deficit_h / 1000.0,
                        max_power_w=rated, min_power_w=rated,
                        deadline=night_end,
                        # (#1330) the grid waits while the sun has time
                        sun_waits_until=_load_sun_wait(dev, tier2),
                        # 1 = highest in BOTH the one list and the packer —
                        # no negation (see the EV demand above).
                        priority=int(getattr(dev, "priority", 0) or 0),
                        # Tier-2 runs off the home battery: no grid meter, no
                        # peak cap, no price — it spends the trajectory.
                        source="battery" if tier2 else "grid",
                        # A cheap-hours load EXECUTES only when the provider's
                        # level says cheap — the plan must pack the same way.
                        needs_cheap_level=(not tier2 and getattr(
                            dev, "top_up_policy", "") == "cheap_hours"),
                        # (#688) the plan quantizes to the anti-cycle window.
                        min_run_s=int(getattr(dev, "min_on_seconds", 0) or 0),
                        min_gap_s=int(getattr(dev, "min_off_seconds", 0) or 0),
                        # (#812) its own tariff, when it has one — the
                        # reader the live gate uses
                        tariff=_plan_tariff(dev),
                        cop_at=_plan_cop_at(dev),     # (#1081)
                    ))
                except Exception:  # noqa: BLE001 — one bad device won't kill the plan
                    continue
            # Comfort banking (#638 Phase 3 / #705): a drifting room is a
            # deadline-shaped demand — "hits the limit at T, banking back
            # costs E kWh". needs_cheap_level because banking is
            # opportunism: free sun or a cheap level, never plain-rate
            # paid power (a breach is the FORCED tier's job, on the
            # user's own source-axis terms). The ask lives on the device
            # — the band owns its model; a device without a band simply
            # has no method to call.
            for dev in (controller.get_devices_sorted() if controller else []):
                try:
                    if getattr(dev, "control_mode", _DCM.SURPLUS) != _DCM.SURPLUS:
                        continue
                    _ask_fn = getattr(dev, "comfort_plan_demand", None)
                    # (#1102/#1335) Keep at is a goal — layer 1 heats to it
                    ask = _ask_fn(now, goal=True) if callable(_ask_fn) else None
                    if not ask:
                        continue
                    # (#1344) an ampere load has no rating: its run power
                    _run_w = getattr(dev, "comfort_run_power_w", None)
                    _said = _run_w() if callable(_run_w) else None
                    rated = (float(_said) if isinstance(_said, (int, float))
                             and not isinstance(_said, bool)
                             else float(getattr(dev, "rated_power", 0.0) or 0.0))
                    if rated <= 0:
                        continue
                    did = dev.device_id
                    labels[f"comfort:{did}"] = (
                        str(getattr(dev, "name", "") or "").strip() or None)
                    _deadline = _c.comfort_deadline(ask, night_end)  # (#1395)
                    demands.append(Demand(
                        id=f"comfort:{did}", kind="comfort",
                        energy_kwh=float(ask["energy_kwh"]),
                        max_power_w=rated, min_power_w=rated,
                        deadline=_deadline,
                        priority=int(getattr(dev, "priority", 0) or 0),
                        source="grid",
                        needs_cheap_level=True,
                        min_run_s=int(getattr(dev, "min_on_seconds", 0) or 0),
                        min_gap_s=int(getattr(dev, "min_off_seconds", 0) or 0),
                        tariff=_plan_tariff(dev),     # (#812)
                        # (#1102) a goal is placed even with no price published
                        unpriced_ok=True,
                        # (#1369) …and on a day with one price: a dark hour.
                        # The Keep at GOAL only (it carries no deadline of
                        # its own) — banking never buys at the plain rate.
                        one_price_ok=ask.get("deadline") is None,
                        # (#1081) the pre-heat part is for cheap hours only
                        cheap_only_kwh=float(ask.get("cheap_only_kwh") or 0.0),
                        cop_at=_plan_cop_at(dev),     # (#1081)
                    ))
                except Exception:  # noqa: BLE001 — one bad band won't kill the plan
                    continue
            # Battery pre-charge — the scheduler's own computed deficit.
            # (Grid-sourced: charging the battery draws through the meter.)
            dec = getattr(scheduler, "decision", None)
            deficit = float(getattr(dec, "deficit_kwh", 0.0) or 0.0)
            # (#1311) SEM grid-charges the battery only when the scheduler
            # says so: "not profitable", "not needed" and "target reached"
            # carry a deficit but no charge.
            from .battery_charge_scheduler import SchedulerState as _SS
            if getattr(dec, "state", None) in (
                    _SS.NOT_PROFITABLE, _SS.NOT_NEEDED, _SS.TARGET_REACHED):
                deficit = 0.0
            # (#1367) Plan only the charge SEM can send: a pack whose
            # adapter takes no charge command gets none, and the card says
            # so instead of showing a charge that never happens.
            # (#1388) The scheduler's deficit is the day's; the packer caps it
            # to the pack's room where the charge lands. The rest is house
            # demand the grid covers, not a battery charge.
            plan_deficit = deficit
            batt_room = _c._battery_room_kwh(self, dec, scheduler, power)
            batt_max_w = float(getattr(
                getattr(scheduler, "_config", None),
                "battery_max_charge_power_w", 5000.0))
            battery_left_out: list[Any] = []
            _share_fn = getattr(self, "_charge_command_share", None)
            _cs = _share_fn(power) if callable(_share_fn) and deficit > 0.1 else None
            if isinstance(_cs, tuple):
                _share, _unable = _cs
                battery_left_out = [
                    {"id": "battery" if _share <= 0 else f"battery:{_bid}",
                     "why": ("charge_refused" if _bid in getattr(
                         self, "_charge_refused_ids", ())
                         else "charge_target_unset" if _bid in getattr(
                             self, "_charge_unset_ids", ())
                         else "no_charge_control"),
                     "label": None}
                    for _bid in (_unable if _share > 0 else _unable[:1])]
                plan_deficit = deficit * _share
                batt_max_w = batt_max_w * _share
            # (#1362) the day window's deadline, or None for a night verdict
            _day_dl = getattr(dec, "day_deadline", None)
            if not isinstance(_day_dl, _c.datetime):
                _day_dl = None
            if plan_deficit > 0.1:
                try:
                    # The battery's drag-set slot in the ONE list (#576).
                    batt_prio = int(self._device_registry.battery_surplus_priority())
                except Exception:  # noqa: BLE001
                    batt_prio = 0
                demands.append(Demand(
                    id="battery", kind="battery", energy_kwh=plan_deficit,
                    max_power_w=batt_max_w,
                    priority=batt_prio,
                    source="grid",
                    # (#1311) A grid charge runs at night only: a priced day
                    # hour is closed to it, a sun hour stays open (the sun
                    # fills the pack). (#1362) A verdict planned in the DAY
                    # window is for the cheap day hours: no day wait, and
                    # it must land before those hours end.
                    sun_waits_until=(None if _day_dl is not None
                                     else plan_day_end),
                    deadline=_day_dl,
                    room_kwh=batt_room,
                    # (#1362) the scheduler's break-even, per hour: a deficit
                    # the cheap hours cannot hold is not bought at the peak
                    max_price=getattr(dec, "max_charge_price", None),
                ))

            # ── Readiness, before anything gets stamped ─────────────────
            # Whatever is written below stands for the WHOLE night (one stamp
            # per night, and only a restart re-fires it), so a half-read world
            # must not produce one — not even the "nothing needs the night"
            # answer, which is just as final as a full ledger.
            soc = getattr(power, "battery_soc", None) if power is not None else None
            cap_kwh = _c._fleet_capacity_of(self, power)
            # Power readiness is the SECOND warm-up dimension (finding #2,
            # PROD night 1): at the first refresh the SOC sensor read
            # unavailable → None → the ledger put a 77%-full battery at
            # 0 kWh and derived a bogus 03:00 takeover. A configured battery
            # with no SOC reading yet is a not-ready world — retry.
            if cap_kwh > 0 and soc is None:
                _c._LOGGER.debug(
                    "ENERGY-PLAN (%s #638): battery SOC not ready — "
                    "retrying next cycle", tag)
                return False
            # Finding #3 (TEST, night 2026-07-29): readiness has a THIRD
            # dimension — a multi-battery fleet resolves one unit at a time.
            # Battery 1's modbus SOC took 2m43s to publish after a restart, so
            # ten seconds in the "fleet" SOC was battery 2's 65% (real fleet:
            # 74.5%) and the plan was stamped for the night on a battery
            # 1.4 kWh too small: takeover 04:00 → 02:00, a tier-2 load yielding
            # 0 kWh it would in fact get. A subset is not the fleet — wait for
            # every unit to report.
            #
            # Bounded, though: waiting FOREVER turns a skewed plan into no
            # plan at all, which is the worse failure. A unit still silent
            # ten minutes in is offline, not warming — plan on the units
            # that do report and carry the shortfall on the plan itself.
            read = int(getattr(power, "battery_soc_units_read", 0) or 0)
            known = int(getattr(power, "battery_soc_units_expected", 0) or 0)
            configured = int(
                getattr(power, "battery_soc_units_configured", 0) or 0)
            if (power is not None
                    and getattr(power, "battery_soc_partial", False)):
                since = self._shadow_partial_since
                if since is None:
                    self._shadow_partial_since = since = now
                if (now - since).total_seconds() < _c._SHADOW_PARTIAL_GRACE_S:
                    _c._LOGGER.debug(
                        "ENERGY-PLAN (%s #638): battery fleet only "
                        "%s/%s units resolved — retrying next cycle",
                        tag, read, known)
                    return False
                _c._LOGGER.warning(
                    "ENERGY-PLAN (%s #638): battery fleet still only "
                    "%s/%s units after %.0f min — planning on the units that "
                    "report. A unit silent this long is offline, not warming.",
                    tag, read, known, _c._SHADOW_PARTIAL_GRACE_S / 60.0)
            else:
                self._shadow_partial_since = None
            # Label the plan whenever its battery figures came from a SUBSET,
            # whichever reason: a unit that never reported (above) or one whose
            # SOC sensor was never findable at all. Both make "9.8 kWh usable"
            # a half-truth, and reading it as the fleet's is what cost a night.
            partial_note = (
                f"battery fleet partial: {read}/{configured} units"
                if configured and read < configured else None)

            # (15.08, .175 campaign) A quiet night is still a night. The
            # "nothing needs tonight" answer used to be RETURNED right here,
            # BEFORE the ledger was ever built — so a night with nothing to
            # schedule lost its price axis, its self-consumption expectation
            # and its arbitrage verdict, and the advisor's own ADVICE-ALWAYS
            # contract was quietly false in the one regime where the advice
            # is the only thing left to say. Decide the answer here; SPEAK
            # it below, once the books are open.
            quiet_night = not demands
            if quiet_night and loads_seen == 0 and not targets \
                    and deficit <= 0.0:
                # Warm-up shape: nothing registered yet (first refresh after
                # a restart) — not an answer, retry next cycle.
                _c._LOGGER.debug(
                    "ENERGY-PLAN (%s #638): world not ready "
                    "(0 devices, empty target map) — retrying next cycle", tag)
                return False

            def _slot_rows(rows: list[Any]) -> list[dict[str, Any]]:
                """The card's hour axis and battery trajectory.

                ONE shape, two callers (quiet night and packed night): a
                quiet night that drew a different strip would be a second
                bug wearing this fix. ``home_grid_w > 0`` is the takeover
                made visible per slot — the hour the battery stopped
                covering the house on its own.

                (#1063) ``home_grid_w == 0`` alone does not say WHO covers
                the house: a sun slot has no net draw at all. ``batt`` is
                set only where the walk really drew the battery for the
                house, so the card never paints a battery the plan did not
                use — on a home with none, never. The entity carries the
                marks as index runs (``sensor._batt_runs``), not per slot.
                """
                return [{
                    "start": s.start.isoformat(),
                    # ``end`` is carried explicitly rather than left for the
                    # card to infer from the next slot's start: the last slot
                    # has no successor, and market slots are not always
                    # hourly (15-min curves exist), so the strip's time axis
                    # needs a real end.
                    "end": s.end.isoformat(),
                    "price": s.price,
                    # (#1310) the tariff's word, not the packer's: a sun
                    # slot is cheap for the packer at any tariff.
                    # PRICE-ASK: a field name of the published slot, not a level
                    "cheap": bool(s.tariff_cheap),
                    # (#1390) a sun slot's ``price`` is the feed-in rate;
                    # ``buy`` is what a grid kWh costs there (None: unknown)
                    **({"sun": True, "buy": s.import_price}
                       if s.cap_override_w is not None else {}),
                    "home_w": round(s.home_w, 1),
                    "soc_kwh": round(s.soc_kwh, 2),
                    "home_grid_w": round(s.home_grid_w, 1),
                    # (#1085 Part A) kg/kWh; None when no CO2 source is
                    # configured or the slot is beyond the forecast.
                    "co2": None if s.co2 is None else round(s.co2, 4),
                    **({"batt": True} if s.home_batt_kwh > 1e-6 else {}),
                } for s in rows]

            def _cost_keys(ledger_slots: list[Any] | None, device_cost: float | None, device_if_now: float | None = None,
                           has_grid_blocks: bool = False) -> dict[str, dict[str, Any] | float | Any | None]:
                # (#1325) The night's cost is the placed demands PLUS what the
                # house buys once the battery's walk is done. Unknown stays
                # None with its reason, never 0.
                from .energy_planner import house_grid_cost
                house = house_grid_cost(ledger_slots)
                total = (None if house["cost"] is None or device_cost is None
                         else round(float(device_cost) + house["cost"], 4))
                # (#1321) what the plan saves against buying now — the
                # comparison is stated in ``energy_planner.plan_savings``.
                from .energy_planner import plan_savings
                return {
                    "total_cost": total,
                    "device_cost": device_cost,
                    "house_grid": house,
                    **plan_savings(total, device_if_now, house["cost"],
                                   has_grid_blocks),
                }

            # (#1358) the floor the ledger used, published with the plan
            _plan_floor: list[Any]
            _plan_floor = [None, None]

            def _quiet_answer(arb: dict[str, Any] | None = None, fsell: dict[str, Any] | None = None, ledger_rows: Collection[Any] | list[dict[str, Any]] = (), self_cons: dict[str, Any] | None = None, ledger_slots: list[Any] | None = None,
                              battery_end: dict[str, Any] | None = None) -> dict[str, list[Any] | list[str] | bool | dict[str, Any] | str | Any | None]:
                # "Nothing needs the night" IS a valid 22:00 answer — say it,
                # WITH the why (a silent shadow is indistinguishable from a
                # broken one; burned three placement bugs learning that).
                why = (f"ev_targets={ {k: round(v, 2) for k, v in targets.items()} }, "
                       f"mode_opted_out={mode_opted_out}, "
                       f"disconnected={disconnected}, "
                       # (#939) the fourth gate the collector skips on — its
                       # absence here left a false anchor invisible in the log.
                       f"car_full={car_full}, "
                       f"car_declined={car_declined}, "  # (#1611)
                       f"loads_seen={loads_seen}, loads_eligible={loads_eligible}, "
                       f"battery_deficit={deficit:.2f} kWh")
                _c._LOGGER.info(
                    "ENERGY-PLAN (%s #638): no overnight demands — %s", tag, why)
                # (#638 C7 follow-up, first live look) The card
                # renders translated SENTENCES from these codes; the raw
                # prose above stays for logs/diagnose — a rendered surface
                # showing `ev_targets={...}` read as unfinished.
                why_codes = []
                if targets and not disconnected and not mode_opted_out                         and all(v <= 0.05 for v in targets.values()):
                    why_codes.append("ev_target_met")
                if loads_seen and not loads_eligible:
                    why_codes.append("no_load_needs_night")
                if cap_kwh <= 0:
                    # (#1063 round 2) No pack was walked. ABSENT needs no
                    # sentence (the card shows no battery); UNKNOWN says
                    # that none was found, so "no battery" reads as an
                    # answer and not as a missing row.
                    if _c.presence_of(self).get(_c.Module.BATTERY) is _c.Presence.UNKNOWN:
                        why_codes.append("battery_unseen")
                elif deficit <= 0.05:
                    why_codes.append("battery_no_deficit")
                return {
                    "computed_at": now.isoformat(),
                    "fits": True,
                    # (08-08) the quiet answer must explain itself ON the
                    # card, not only in diagnose — "the plan disappeared"
                    # was a correct idle answer nobody could read.
                    "why": why,
                    "why_codes": why_codes,
                    "not_scheduled": (
                        _c.ev_not_scheduled(
                            self.config, mode_opted_out, disconnected,
                            car_full, car_declined)
                        + left_out_loads
                        + battery_left_out),
                    "summary": [f"no overnight demands tonight ({why})"],
                    # (#638 G3c) Same keys as a full plan, empty — the card
                    # renders "nothing needs the night" from the SHAPE, not
                    # from a missing key it would have to treat as an error.
                    "demands": [],
                    # …and the keys that are LEDGER facts rather than
                    # packing results are filled, not emptied: the night
                    # still has prices, a battery trajectory, a share it
                    # expects to keep and an arbitrage verdict. Only the
                    # scheduling is empty.
                    "slots": list(ledger_rows),
                    "blocks": [],
                    "arbitrage": arb,
                    "forecast_sell": fsell,
                    "self_consumption": self_cons,
                    "battery_fleet_partial": partial_note,
                    # (#1063) whether this ledger walked a battery at all.
                    "has_battery": cap_kwh > 0,
                    "battery_floor_pct": _plan_floor[0],
                    "battery_floor_source": _plan_floor[1],
                    # (night 3, finding 3) a re-stamped night must be
                    # distinguishable from the first answer.
                    "replan_cause": replan_cause,
                    **_cost_keys(ledger_slots, 0.0),
                    # (#1321) where the battery ends tonight, when walked
                    "battery_end": battery_end,
                }

            # ── The Night Ledger (spec) ─────────────────────────────────
            # Battery state: live SOC → kWh; the sunrise floor reserves
            # tomorrow's need = max(reserve, the scheduler's target SOC).
            soc_kwh = max(0.0, float(soc or 0.0) / 100.0 * cap_kwh)
            # The floor the house may draw the battery down to at night is the
            # RESERVE (the inverter's own end of discharge, 20 % by default),
            # not the priority level — that one says when the car waits for
            # the battery, and the house kept running below it (PROD 13.11:
            # the plan called a 28 % pack empty while it powered the house).
            # (#1358) …or the inverter's own end of discharge when it is higher
            reserve_pct, _plan_floor_src = _c._battery_floor_for(self)
            _plan_floor[0], _plan_floor[1] = reserve_pct, _plan_floor_src
            target_pct = float(getattr(getattr(scheduler, "decision", None),
                                       "target_soc", 0.0) or 0.0)
            floor_kwh = max(reserve_pct, target_pct) / 100.0 * cap_kwh
            max_discharge_w = float(
                self.config.get("battery_max_discharge_power", 5000.0) or 5000.0)
            # The SAME peak authority execution uses (finding #5, TEST night
            # 2026-07-30): the load manager's live target, config
            # ``target_peak_limit`` (kW) behind it. This used to read
            # ``config["peak_limit_w"]`` — a key NOTHING writes: not the config
            # flow, not a migration, nowhere in the repo outside its own
            # readers. So it was 0 on every install, the packer ran with
            # INFINITE headroom, and the plan handed a 10 kW EV slot to a house
            # on a 6 kW limit. A cap execution would enforce and the plan
            # ignores makes every "fits" verdict meaningless.
            # …and the limit is a SHED THRESHOLD, not a target to sit on
            # (finding #6, TEST night 2026-07-30) — the hysteresis-adjusted
            # level execution actually holds. ONE accessor for the ledger AND
            # the EV's peak-managed rate: see ``_planning_peak_w``.
            peak_w = float(self._planning_peak_w())

            # Home per slot: the weekday-aware hourly profile when trained,
            # else the flat night estimate (same fallback chain as the EV
            # peak-managed rate). (#820) This closure was the original; it
            # now lives on the coordinator so both tomorrow previews read
            # the same house instead of a flat night.
            _home_at = self._day_home_w_at(now, energy)
            # The advisor below prices tomorrow's free sun against a FLAT
            # daytime house (12 h of it), so it keeps its own scalar.
            try:
                flat_home_w = float(self._expected_night_home_w(energy))
            except Exception:  # noqa: BLE001
                flat_home_w = 300.0

            # Slots follow the market: honest None price when the day-ahead
            # has no data (the fingerprint replan re-derives later); the
            # level comes from the shared get_price_level_at accessor so the
            # plan packs exactly what execution's cheap-gate would fire on.
            # ONE set of accessors for EVERY planner surface (night slots,
            # day slots, the tomorrow preview) — a second copy is how a
            # parallel price path starts (day_ledger.tariff_price_at).
            from .day_ledger import (market_step_s, next_slot_end,
                                     rate_cheap_fn, tariff_edges,
                                     tariff_price_at)
            from .price_view import PriceView
            prov = self._tariff_provider
            _price_at: Callable[[datetime], float | None]
            _price_at = lambda ts: tariff_price_at(prov, ts)  # noqa: E731
            _cheap_at = PriceView(prov).cheap_at
            # (#1310) The rows' ``cheap``: the tariff's rate, asked of its
            # week. ``_cheap_at`` (the packer's) refuses a day with one rate,
            # so a whole off-peak Sunday was not cheap beside Monday 00:00.
            _rate_cheap_at = rate_cheap_fn(prov)
            _co2_at: Callable[[datetime], float | None]
            _co2_at = lambda ts: self._co2_at(ts)  # noqa: E731
            # (Rien's shape, 08-08) slots follow the MARKET: 15-min where
            # the published curve is 15-min, hourly where there is no
            # curve to ask. An hourly slot on a 15-min market wears its
            # first quarter's price for the whole hour and hides sub-hour
            # cheap windows.
            _step_s = market_step_s(prov)
            # (#1456) …and a slot ends where a price changes off that grid:
            # a calendar's 06:30 off-peak end gave the 06:00 slot the cheap
            # price for the whole hour. The house tariff and every demand's
            # own tariff (#1417) price slots, so all of them split.
            _edges = tariff_edges(
                [prov] + [getattr(d.tariff, "provider", None)
                          for d in demands
                          if getattr(d, "tariff", None) is not None],
                now.replace(microsecond=0), night_end)

            slots = []
            # Start AT the stamp (the 00:01 midnight-pause finding,
            # 09.08): the first slot is the PARTIAL remainder of the
            # current market interval, so a mid-interval re-plan can
            # continue an interrupted run instead of pausing it to the
            # next boundary. The loop's aligned ends return to the grid
            # from the second slot on; the gate's stamp-authority rule
            # (c45326f) now simply has a slot where it always claimed
            # authority.
            t = now.replace(microsecond=0)
            # (horizon-spanning) The DAY part — now → tonight's window
            # open. Expected-surplus hours arrive as price-0 slots capped
            # at the surplus W (day_ledger, sine-shaped from the scalar
            # forecast); with no forecast the day degrades to plain
            # priced slots — the horizon still spans, nothing free is
            # invented. Absent only when stamped inside the night.
            day_end = plan_day_end
            if day_end is not None and t < day_end:
                day_kwh = 0.0
                sunrise = sunset = now
                try:
                    day_kwh = _c.plan_day_remaining_kwh(self)
                except Exception:  # noqa: BLE001 — no forecast, priced day
                    day_kwh = 0.0
                try:
                    _sr_h, _sr_m = (int(x) for x in
                                    self.time_manager.get_sunrise_time()
                                    .split(":"))
                    _ss_h, _ss_m = (int(x) for x in
                                    self.time_manager.get_sunset_plus_10_time()
                                    .split(":"))
                    sunrise = now.replace(hour=_sr_h, minute=_sr_m,
                                          second=0, microsecond=0)
                    sunset = now.replace(hour=_ss_h, minute=_ss_m,
                                         second=0, microsecond=0)
                except Exception:  # noqa: BLE001 — no curve, priced day
                    day_kwh = 0.0
                from .day_ledger import build_day_slots, day_total_for_rest
                # (#1533) ``day_kwh`` is what is LEFT today; the builder
                # takes the day's total and gives [start, end) its share.
                day_kwh = day_total_for_rest(day_kwh, now,
                                             sunrise=sunrise, sunset=sunset)
                slots.extend(build_day_slots(
                    start=t, end=day_end, day_kwh=day_kwh,
                    sunrise=sunrise, sunset=sunset,
                    home_w_at=_home_at,
                    price_at=_price_at, level_cheap_at=_cheap_at,
                    rate_cheap_at=_rate_cheap_at,
                    # (#755) The sun is not free — it costs the feed-in you
                    # forgo. At 0 the packer preferred solar by fiat and a
                    # night hour cheaper than the export rate could never
                    # win; priced, the preference is economic and can lose.
                    export_rate=self._export_rate_at(),
                    co2_at=_co2_at,
                    step_s=_step_s,
                    # (#1411) the thin-sun rule's two words about a sun
                    # hour: is the export price one the user gave, and
                    # is the tariff at a peak level
                    export_known=_c._export_known_of(self),
                    level_peak_at=lambda ts: PriceView(prov).at(ts).peak,
                    edges=_edges,
                ))
                t = day_end
            while t < night_end:
                # Align to market boundaries even after an off-grid
                # day/night boundary (a 20:38 window open must not shift
                # every slot to :38 — prices change on the market grid),
                # and end at a price change off it (#1456).
                end = next_slot_end(t, night_end, _step_s, _edges)
                try:
                    co2 = _co2_at(t)
                except Exception:  # noqa: BLE001 — no reading, honestly
                    co2 = None
                gate_cheap = bool(_cheap_at(t))
                try:
                    # (#1460) the tariff's peak word, as a day slot carries
                    # it: the plan's peak hold yields to a dear hour
                    _dear = bool(PriceView(prov).at(t).peak)
                except Exception:  # noqa: BLE001 — unread is not dear
                    _dear = False
                slots.append(LedgerSlot(
                    start=t, end=end,
                    price=_price_at(t),
                    level_cheap=gate_cheap,
                    tariff_cheap=(gate_cheap if _rate_cheap_at is None
                                  else bool(_rate_cheap_at(t))),
                    home_w=_home_at(t),
                    co2=co2,
                    import_peak=_dear,
                ))
                t = end
            if not slots:
                _c._LOGGER.info(
                    "ENERGY-PLAN (%s #638): empty night window "
                    "(now past %s?) — no plan", tag, night_end)
                # An empty window is not a reason to erase a correct quiet
                # answer: with nothing to schedule, "nothing needs tonight"
                # is still what the card must show (it is what this branch
                # published before the answer moved below the ledger).
                self._energy_plan_shadow = (
                    _quiet_answer() if quiet_night else None)
                # No plan means no partial wait either — don't leave a clock
                # running that a later night would inherit.
                self._shadow_partial_since = None
                return True

            ledger = build_night_ledger(
                slots, soc_kwh=soc_kwh, floor_kwh=floor_kwh,
                max_discharge_w=max_discharge_w, peak_limit_w=peak_w,
                capacity_kwh=cap_kwh,
                # (#1362) "keep the battery in cheap hours": the live hold
                # keeps the pack there, so the walk does too — the card
                # showed the battery feeding the house while SEM held it
                house_sink_enabled=plan_house_sink(
                    self.config, getattr(self, "_battery_adapters", None),
                    keep_full=_c._keep_full_now(self)),
                # (#970, #1460) the live peak hold, as the walk reads it
                peak_hold=_c._plan_peak_hold(self, soc_kwh, cap_kwh),
                # (#1362) the hold through a one-price day for the next
                # dear hour, as the live rule keeps it
                keep_for_dear=_c._dear_hold_of(self).night_sun_kwh,
                # (#1506) a pack too small for the dearest hours waits in
                # the hours the live rule saves it in
                save_for_dear=_c._plan_save_for_dear(self),
                # (#1601) the room for that sun counts up to where the packs
                # stop, as the live hold counts it
                sun_top_pct=_c._sun_top_of(self))
            # ── Arbitrage advice (#638, the last string) ────────────────
            # The advisor reads the SAME walked ledger the pack consumes
            # — prices on both horizons, the home's hour-by-hour grid
            # draw, the SOC room, the power caps, tomorrow's forecast.
            # ADVICE ALWAYS (it is the framework's sharpest audit: if
            # the books lie anywhere, an absurd advice is the first
            # symptom); demand injection is config-gated OFF and nothing
            # actuates from it (#533 state — live proof post-1.8 on
            # a decision).
            # (#1570) Plan only a sale SEM can send, as the charge does
            # (#1367): with no battery that takes a sale command, neither
            # the arbitrage nor the forecast spend gets a sale block.
            _no_sale = plan_no_sale(self, power)
            arb = None
            try:
                from .arbitrage import arbitrage_advice
                from .arbitrage import NO_SALE_CONTROL, cannot_sell   # (#1570)
                try:
                    _fd2 = _c.available_forecast(self)
                    _tom = float(getattr(
                        _fd2, "forecast_tomorrow_kwh", 0.0) or 0.0)
                except Exception:  # noqa: BLE001 — no forecast, no cap
                    _tom = 0.0
                # Never grid-charge what tomorrow's sun fills free:
                # tomorrow's production minus a flat 12-h daytime home
                # draw ≈ what could reach the battery unpaid. Over-
                # estimating the free sun UNDER-buys — restraint is the
                # safe direction for a shadow advisor.
                _tomorrow_free = max(0.0, _tom - flat_home_w * 12.0 / 1000.0)
                _adv = arbitrage_advice(
                    ledger,
                    soc_kwh=soc_kwh, capacity_kwh=cap_kwh,
                    max_charge_w=float(getattr(
                        getattr(scheduler, "_config", None),
                        "battery_max_charge_power_w", 5000.0) or 5000.0),
                    max_discharge_w=max_discharge_w,
                    round_trip_efficiency=float(self.config.get(
                        "battery_roundtrip_efficiency", 0.92) or 0.92),
                    # (arch audit) the scheduler's own wear per stored kWh:
                    # one setting, one break-even for advice and live.
                    cycle_cost_per_kwh=_c._wear_per_kwh(scheduler, self.config),
                    tomorrow_free_kwh=_tomorrow_free,
                )
                if _no_sale:
                    # the advisor's reading stays in the log; the plan
                    # carries no cycle, no blocks and no money
                    _c._LOGGER.debug("ENERGY-PLAN (%s) arbitrage, no battery "
                                     "can sell: %s", tag, _adv.reason)
                    _adv = cannot_sell()
                _iso: Callable[[Any], list[Any]]
                _iso = lambda rows: [  # noqa: E731 — local shape adapter
                    {**b, "start": b["start"].isoformat(),
                     "end": b["end"].isoformat()} for b in rows]
                # (C7, the PROD card 16.08) The advice is computed on
                # every stamp because it audits the ledger — but on an
                # install where arbitrage cannot act it is an instrument
                # readout, not an answer. Publish the gate WITH the verdict
                # so the card can stay silent about a closed feature while
                # diagnostics and the log line keep the full reading.
                _arb_on = self._arbitrage_enabled(
                    len(getattr(power, "batteries", {}) or {}))
                arb = {
                    "enabled": _arb_on,
                    "opportunity": _adv.opportunity,
                    "charge_kwh": _adv.charge_kwh,
                    "est_profit": _adv.est_profit,
                    "reason": _adv.reason,
                    "charge_blocks": _iso(_adv.charge_blocks),
                    "discharge_blocks": _iso(_adv.discharge_blocks),
                    # (#1570) why there is no sale, for the card
                    "reason_code": NO_SALE_CONTROL if _no_sale else None,
                }
                _c._LOGGER.info("ENERGY-PLAN (%s) arbitrage: %s",
                             tag, _adv.reason)
                if _adv.opportunity and self.config.get(
                        "arbitrage_shadow_demand"):
                    # Worst priority is a hard property: the shadow cycle
                    # must never displace a real need from a slot.
                    labels["arbitrage:battery"] = None
                    demands.append(Demand(
                        id="arbitrage:battery", kind="battery",
                        energy_kwh=float(_adv.charge_kwh),
                        max_power_w=float(getattr(
                            getattr(scheduler, "_config", None),
                            "battery_max_charge_power_w", 5000.0) or 5000.0),
                        min_power_w=0.0,
                        deadline=night_end, priority=999, source="grid",
                        # (#1362) no buy dearer than one that can pay
                        max_price=_adv.max_buy_price,
                    ))
            except Exception:  # noqa: BLE001 — advice must never cost a plan
                arb = None
            # (#778) The forecast-led SPEND's plan block — the WHEN the
            # budget never had. One just-in-time block ending at the night
            # window's start: latest-possible selling lands after the solar
            # tail by construction and is done the minute the night takes
            # over. Exists only while the arc's master switch is on;
            # everything downstream (gate, verdict, decide) is inert
            # without it.
            fsell = None
            try:
                _spend_on = bool(self.config.get("forecast_spending_enabled", False))
                if _spend_on and _no_sale:
                    # (#1570) no battery takes a sale: no block, so the
                    # window never says "scheduled" for a sale nobody sends
                    _c._LOGGER.info("ENERGY-PLAN (%s) forecast spend: no "
                                    "battery can sell — no block", tag)
                elif _spend_on:
                    from .forecast_sell import forecast_sell_blocks
                    _pe0 = getattr(self, "_planning_evidence", {}) or {}
                    _ns_hhmm, _ = self.time_manager.get_night_window()
                    _night_start0 = self.time_manager.get_offset_time(_ns_hhmm)
                    _blocks = forecast_sell_blocks(
                        _c.dt_util.now(), _night_start0,
                        float(_pe0.get("battery_spendable_kwh") or 0.0),
                        max_discharge_w,
                        # (#1184) a running sale keeps its block open
                        selling=bool(getattr(
                            self, "_forecast_sell_active", False)))
                    if _blocks:
                        fsell = {
                            "enabled": True,
                            "kwh": _blocks[0]["kwh"],
                            "blocks": [
                                {**b, "start": b["start"].isoformat(),
                                 "end": b["end"].isoformat()}
                                for b in _blocks],
                        }
                        _c._LOGGER.info(
                            "ENERGY-PLAN (%s) forecast spend: %.1f kWh "
                            "before the night (%s–%s)", tag,
                            _blocks[0]["kwh"],
                            _blocks[0]["start"].strftime("%H:%M"),
                            _blocks[0]["end"].strftime("%H:%M"))
            except Exception:  # noqa: BLE001 — a spend block never costs a plan
                fsell = None
            # (#1411) The live thin-sun rule compares against THIS ledger's
            # hours, per charger that may take grid power in a sun hour.
            try:
                from .thin_sun import refs_from_ledger
                self._thin_sun_refs = {
                    str(d.id)[3:]: refs_from_ledger(
                        ledger, deadline=d.deadline,
                        min_w=d.min_power_w, max_w=d.max_power_w)
                    for d in demands
                    if d.kind == "ev"
                    and (d.grid_in_sun or d.no_cheaper_day)
                    and str(d.id).startswith("ev:")}
            except Exception:  # noqa: BLE001 — no refs = the rule stays off
                self._thin_sun_refs = {}
            from .self_consumption import predict_self_consumption
            if quiet_night and not demands:
                # Nothing to pack — but the books are open now, so the quiet
                # answer carries what the ledger knows. (``demands`` can have
                # grown by exactly one above: with ``arbitrage_shadow_demand``
                # on, the shadow cycle IS tonight's plan and gets packed like
                # any other demand — that branch used to be unreachable.)
                self._energy_plan_shadow = _quiet_answer(
                    arb, fsell, _slot_rows(ledger),
                    predict_self_consumption(ledger, []).as_dict(),
                    ledger_slots=ledger,
                    battery_end=battery_at_end(ledger, floor_kwh, cap_kwh))
                return True
            plan = pack_night(demands, ledger, floor_kwh=floor_kwh,
                              max_discharge_w=max_discharge_w,
                              peak_limit_w=peak_w)
            real_ev = round(sum(d.energy_kwh for d in demands
                                if d.kind == "ev"), 2)
            _c._LOGGER.info(
                "ENERGY-PLAN (%s #638): %d demand(s), %d slot(s), "
                "est cost %s, fits=%s | EV %.1f kWh (per-charger map)",
                tag, len(demands), len(slots),
                "unknown" if plan.total_cost is None else f"{plan.total_cost:.2f}", plan.fits,
                real_ev,
            )
            if cap_kwh <= 0:
                # (#1063) no battery: there is nothing to hand over. Round
                # 2: UNKNOWN with nothing read walks no pack either — the
                # log says which of the two it was.
                _c._LOGGER.info("ENERGY-PLAN (%s): no home battery (%s) — the "
                             "house runs on the sun or the grid", tag,
                             "none found" if _c.presence_of(self).get(
                                 _c.Module.BATTERY) is _c.Presence.UNKNOWN
                             else "module absent")
            elif plan.takeover is not None:
                _c._LOGGER.info(
                    "ENERGY-PLAN (%s): battery carries home until "
                    "%s — the grid takes over from there "
                    "(floor %.1f kWh of %.1f kWh)",
                    tag, f"{plan.takeover:%H:%M}", floor_kwh, soc_kwh)
            else:
                _c._LOGGER.info(
                    "ENERGY-PLAN (%s): battery carries home through "
                    "the whole night (floor %.1f kWh of %.1f kWh)",
                    tag, floor_kwh, soc_kwh)
            for line in plan.summary_lines():
                _c._LOGGER.info("ENERGY-PLAN (%s): %s", tag, line)
            for a in plan.allocations:
                _c._LOGGER.debug("ENERGY-PLAN (%s) alloc: %s", tag, a.reason)
            # (#638 G3c) STRUCTURED shape for the card, beside the log-shaped
            # strings the diagnose payload has always carried. The card must
            # not have to parse "ev:x: YIELDS 1.5 kWh — 0.5/2.0 kWh (peak
            # cap)" back apart: the packer already has this as dataclasses,
            # so publish the fields, not the sentence. Both stay — the
            # strings are what the log lines and the soak notes quote.
            kind_of = {d.id: d.kind for d in demands}
            source_of = {d.id: d.source for d in demands}
            cop_of = {d.id: d.cop_at for d in demands}       # (#1081)
            allocs_of: dict[str, Any]
            allocs_of = {}
            for _a in plan.allocations:
                allocs_of.setdefault(_a.demand_id, []).append(_a)
            rows = [{
                "id": r.demand_id,
                "kind": kind_of.get(r.demand_id, "load"),
                # None = no device name to show; the card localizes by kind.
                "label": labels.get(r.demand_id),
                "status": r.status,
                "planned_kwh": round(r.planned_kwh, 2),
                "needed_kwh": round(r.needed_kwh, 2),
                "est_cost": (round(r.est_cost, 2) if r.est_cost is not None else None),
                "note": r.note or None,
                # (#1354) the note as codes the card translates
                "notes": [{"code": c, "params": dict(p)}
                          for c, p in getattr(r, "note_codes", ())],
                # (#1321) why its runs landed where they did — one code
                # for the Plan card's "Why this plan" list
                "why": demand_why(allocs_of.get(r.demand_id, ()), ledger,
                                  source_of.get(r.demand_id, "grid"),
                                  cop_of.get(r.demand_id)),
            } for r in plan.results]
            # The ledger itself — the card's hour axis and battery
            # trajectory, in the ONE shape a quiet night draws too.
            slot_rows = _slot_rows(ledger)
            from .energy_plan_actuation import plan_blocks
            blocks = plan_blocks(plan.allocations)
            try:
                heat_cost = _c._plan_heat_cost(
                    controller, demands, plan.allocations, ledger,
                    _plan_cop_at)
            except Exception:  # noqa: BLE001 — Diagnose never costs a plan
                heat_cost = {}
            self._energy_plan_shadow = {
                **({"heat_cost": heat_cost} if heat_cost else {}),
                "computed_at": now.isoformat(),
                "fits": plan.fits,
                **_cost_keys(ledger, plan.total_cost, plan.cost_if_now,
                             any(d.source != "battery" for d in demands
                                 if any(a.demand_id == d.id
                                        for a in plan.allocations))),
                "takeover": (plan.takeover.isoformat()
                             if plan.takeover is not None else None),
                "demands": rows,
                "slots": slot_rows,
                "blocks": blocks,
                "summary": plan.summary_lines() + (
                    # Say what was left OUT and why, next to what was packed
                    # (finding #4): "the plan has no EV line" reads identically
                    # whether the charger opted out or the builder lost it.
                    [f"ev opted out of the night by mode: "
                     f"{', '.join(mode_opted_out)}"] if mode_opted_out else []
                ) + (
                    # Same rule for an absent car (night 3): the missing EV
                    # line must say it was the plug, not the packer.
                    [f"ev not planned, no car connected: "
                     f"{', '.join(disconnected)}"] if disconnected else []),
                "allocations": [a.reason for a in plan.allocations],
                # (#638 C7) Every device deliberately left out, with a
                # MACHINE why — the card translates per user language.
                # Prose in ``summary`` is for logs, not for rendering.
                "not_scheduled": (
                    _c.ev_not_scheduled(
                        self.config, mode_opted_out, disconnected, car_full,
                        car_declined)
                    + left_out_loads
                    + battery_left_out),
                # None on a whole fleet. A string here means the battery
                # figures above cover a SUBSET — the plan is still the best
                # available answer, but it is not the fleet's answer (#638
                # finding #3). Never silently absent: a degraded plan that
                # reads like a healthy one is what made this bug invisible.
                "battery_fleet_partial": partial_note,
                # (#1063) False when the ledger walked no battery: the card
                # then draws no battery icon and no hand-over time.
                "has_battery": cap_kwh > 0,
                "battery_floor_pct": _plan_floor[0],
                "battery_floor_source": _plan_floor[1],
                # (night 3, finding 3) a re-stamped night must be
                # distinguishable from the first answer.
                "replan_cause": replan_cause,
                # (#638, the last string) the advisor's verdict with its
                # numbers — always present on a full plan, None only when
                # the advisor itself failed (never costs a plan).
                "arbitrage": arb,
                "forecast_sell": fsell,
                # (#755 pillar 2) The share of the horizon's solar this
                # schedule expects to keep, and how much of the keeping is
                # the plan's own doing rather than the house being awake.
                # Stated up front so the morning can be a comparison
                # instead of an anecdote.
                "self_consumption": predict_self_consumption(
                    ledger, blocks).as_dict(),
                # (#1321) where the battery ends tonight, on the plan's own
                # trajectory and floor — the Plan card's "Expected" tile
                "battery_end": battery_at_end(ledger, floor_kwh, cap_kwh),
            }
            return True
        except Exception:  # noqa: BLE001 — shadow must never break the cycle
            # WARNING during the shadow soak: a swallowed failure here is
            # invisible in a 100-line journal window and cost a night of
            # verification. Never breaks the cycle either way. True: stamp
            # the night — one WARNING per night, not one per 10 s cycle.
            _c._LOGGER.warning("energy plan shadow failed (shadow-phase, "
                            "no impact on control)", exc_info=True)
            return True
