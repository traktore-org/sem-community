"""Main coordinator for Solar Energy Management.

This is a slim orchestrator that delegates to specialized modules:
- SensorReader: Hardware sensor reading
- EnergyCalculator: Energy integration from power
- FlowCalculator: Power and energy flow calculations
- ChargingStateMachine: The fleet charging state name for the UI
- EVControlMixin: EV charging control (solar, night, Min+PV, session tracking)
- EnergyPlanAssemblyMixin: plan assembly (energy_plan_assembly.py)
- AnalyticsCycleMixin: forecast and analytics bookkeeping (analytics_cycle.py)
- SEMStorage: Persistence
- NotificationManager: Mobile/KEBA notifications
"""

from __future__ import annotations

from .price_view import PriceView  # (#1372)
from .own_step import house_shift_w as _house_shift_w, own_step_by_charger as _own_step_by_charger  # (#1580)
from ..utils.device_names import charger_display_name, charger_own_name  # (#1053)

import logging
import math
import time
from types import SimpleNamespace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Optional, cast
from collections.abc import Callable, Mapping, Collection

if TYPE_CHECKING:
    # Names used only in annotations. Their real imports are function-local
    # (circular-import avoidance) or live on an adapter package we do not want
    # to pull in at module load; without this block the annotations referenced
    # nothing at all (#786).
    from .charger_types import ArbitrageSignals, FleetCycleState, ChargerView
    from .thin_sun import ThinSun
    from ..devices.base import ControllableDevice
    from .energy_planner import Demand
    from .battery_adapters.base import BatteryControlAdapter
    from .dear_hold import DearHold
    from .save_for_dear import SaveForDear
    from .charging_control import ChargingContext
    from .types import EnergyTotals, CostData, PerformanceMetrics
    from .cycle_trace import CycleTrace
    from .sink_verdicts import SinkVerdict
    from .battery_charge_scheduler import BatteryChargeScheduler
    from .energy_plan_actuation import PlanGate
    from .battery_boost import BatteryBoost
    from .shed_signal import ShedSignal
    from ..analytics.pv_health import PvHealth
    from .charger_adapters.base import ChargerAdapter
    from ..features.shed_ledger import OrphanRecovery
    from .demand_outcome import Draw
    from asyncio import Task

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.util import dt as dt_util

from .external_control import (
    MODE_NONE,
    SUSPECT_STRIKES,
    ExternalControlBook,
    Spec,
    friendly_name,
    normalise_mode,
    yielded_charger_decision,
)

from ..consts.core import CAPABILITY_MISS_CONFIRM_READS, CAPABILITY_MISS_HOLD_S
from ..consts.core import CONF_INTRADAY_FORECAST, DEFAULT_INTRADAY_FORECAST
from ..consts.core import (DEFAULT_BATTERY_BUFFER_SOC,
                           DEFAULT_TARGET_PEAK_LIMIT,
                           DEFAULT_WARNING_PEAK_LEVEL)
from ..consts.core import (CONF_CO2_LIVE_INTENSITY, CONF_GRID_CO2_ENTITY,
                           DEFAULT_CO2_LIVE_INTENSITY)
from ..consts.core import (CONF_OUTDOOR_TEMPERATURE_ENTITY,
                           CONF_TEMPERATURE_LOAD_FORECAST,
                           DEFAULT_TEMPERATURE_LOAD_FORECAST)
from ..consts.core import (CONF_SHED_SIGNAL_ENTITY, CONF_SHED_SIGNAL_LIMIT,
                           DEFAULT_SHED_SIGNAL_LIMIT)
from ..const import (
    BATTERY_FLIP_SENSORS_KEY,
    DOMAIN,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_BATTERY_CAPACITY_KWH,
    DEFAULT_ELECTRICITY_IMPORT_RATE,
    DEFAULT_MAX_CHARGING_CURRENT,
    DEFAULT_LOAD_MANAGEMENT_ENABLED,
    ED_RESOLVE_MAX_ATTEMPTS,
    ChargingState,
    ENTITY_OBSERVER_MODE_SWITCH,
    ENTITY_VACATION_MODE_SWITCH,
    ENTITY_SOLAR_POWER,
    STATE_UNKNOWN,
    STATE_UNAVAILABLE,
)
from ..utils.time_manager import TimeManager
from ..ha_energy_reader import (
    read_energy_dashboard_config_outcome, EnergyDashboardConfig, battery_units,
    battery_units_before_derive, energy_counters, one_battery_soc,
    unit_energy_counters, yield_found_units_to_picks,
)
from .home_battery_size import energy_size_in_force, saved_home_size
from .install_modules import Module, Presence, module_reload_due, module_verdict, presence_of
from .battery_controls import (  # (#1071, #1195)
    PER_BATTERY_ENTITY_LISTS, PER_BATTERY_SETTING_LISTS, align_battery_slots,
    captured_battery_control_slugs, has_per_battery_controls,
)
from ..consts.battery_modes import (
    DEFAULT_BATTERY_MODE, DEFAULT_BATTERY_RESERVE_SOC,
    reserve_soc_of,  # noqa: F401 — battery_cycle reads it through this module
    battery_floor_of, fleet_reserve_soc_of, lowest_set_reserve_of,
)

from .types import (
    SEMData, PowerReadings, PowerFlows, SystemStatus, LoadManagementData,
    SurplusControlData, ForecastSensorData, TariffSensorData,
    HeatPumpSensorData, HotWaterSensorData, PVAnalyticsData, EnergyAssistantSensorData,
    SessionData, BatterySessionData, shown_w,
)
from .health_check import (
    chargers_outside_home, home_member_evidence, home_member_totals,
    home_members, HealthCheck, sem_ev_chargers,
)
from .units import energy_state_to_kwh, power_state_to_watts, temperature_state_to_celsius
from ..devices.temperature import asked_temperature  # (#1380)
from .distance_units import distance_to_km
from .ev_availability import operational_ev_connected
from .departure import (
    departure_for,
    departure_hhmm,
    departure_signature,
    kwh_day_end,
    late_charge_s,
    weekday_departures,
)
from ..consts.ev_charge_modes import effective_charge_mode_for as _ev_mode_now
from .surplus_availability import SurplusAvailability
from .sensor_reader import SensorReader
from .energy_calculator import EnergyCalculator
from .flow_calculator import FlowCalculator
from .charging_control import ChargingStateMachine
from .plan_verdict import verdict_from_night_plan
from .demand_labels import demand_label, ev_not_scheduled, labelled_review
from .per_charger_context import PerChargerContext, PerChargerState
from .storage import SEMStorage
from .notifications import NotificationManager
from .surplus_controller import (
    SurplusController, solar_bounded_surplus, solar_bounded_reclaim,
    build_battery_tier_context,
    import_absorbed_by_loads_w, loads_import_deficit_w,
)
from .cycle_trace import (
    TraceCollector, LayerRecord, LayerStatus, CrossCheck,
    ev_layer_match, battery_layer_match, device_layer_match, battery_list_role,
    heat_pump_layer_match,
    commanded_per_charger, ev_match_per_charger,   # (#961)
)
from .energy_reclaim import (
    reclaimable_battery_w, held_grid_import, sustained_import,
    car_may_be_charging, sustained_car_draw,
)
from .forecast_reader import ForecastData, ForecastReader
from .forecast_tracker import ForecastTracker
from .battery_cycle import BatteryCycleMixin
from .charger_cycle import ChargerCycleMixin
from .ev_control import EVControlMixin
from .energy_plan_assembly import EnergyPlanAssemblyMixin  # (#1463) plan assembly
from .analytics_cycle import AnalyticsCycleMixin  # (#1463) analytics bookkeeping
from ..tariff import StaticTariffProvider, DynamicTariffProvider
from ..tariff.calendar_provider import CalendarTariffProvider
from ..tariff.tariff_provider import _local_date as _tariff_local_date
from ..tariff.value_layer import settings_from_config as value_settings_from_config
from ..analytics.pv_performance import PVPerformanceAnalyzer
from ..analytics.consumption_predictor import ConsumptionPredictor
from .ev_taper_detector import EVTaperDetector
from .ev_soc_need import SocRemaining, estimate_stop_step, soc_remaining_need
from .level_memory import PlugFacts
from ..utils.log_gate import log_on_change
from ..utils.helpers import battery_export_part, solar_export
from ..analytics.energy_assistant import EnergyAssistant
from .units import finite_float

_LOGGER = logging.getLogger(__name__)

# (#1463) The plan-assembly and analytics mixins read these as
# ``_c.<name>`` through this module at call time, so they stay bound
# here (and patchable here) although nothing below names them.
_MIXIN_NAMESPACE = (
    charger_own_name,
    CONF_TEMPERATURE_LOAD_FORECAST,
    DEFAULT_TEMPERATURE_LOAD_FORECAST,
    SurplusControlData,
    ForecastSensorData,
    TariffSensorData,
    HeatPumpSensorData,
    HotWaterSensorData,
    PVAnalyticsData,
    EnergyAssistantSensorData,
    asked_temperature,
    departure_signature,
    _ev_mode_now,
    ev_not_scheduled,
    solar_bounded_surplus,
    solar_bounded_reclaim,
    build_battery_tier_context,
    import_absorbed_by_loads_w,
    loads_import_deficit_w,
    reclaimable_battery_w,
    held_grid_import,
    sustained_import,
    car_may_be_charging,
    sustained_car_draw,
)


#: (#405) idle cycles that end a battery session (~3 min at 10 s); (#1436)
#: a session saved longer ago than that comes back ended
BATTERY_SESSION_IDLE_CYCLES = 18


def charger_own_session_kwh(hass: Any, sensor_id: Any) -> Optional[float]:
    """(#135) The charger's own session counter in kWh, for the
    ``_session_energy_external`` sensor: 0.0 with no counter set up.

    (#641) Wh and MWh counters convert, on the rule the energy path uses.
    (#1436) None while the counter cannot be read, not 0: the sensor counts
    up, and Home Assistant takes a fall as a new session, so 0 and back
    counted the whole session again.
    """
    if not sensor_id:
        return 0.0
    value = energy_state_to_kwh(hass.states.get(sensor_id), default=None)
    return round(value, 2) if value is not None else None


def _calendar_next_for(host: Any, cid: str) -> Optional[datetime]:
    """(#1087) ``host._calendar_departure_for(cid)``, or ``None`` when
    ``host`` has no such METHOD at all — a unit test building this
    coordinator's methods on a bare ``SimpleNamespace`` (several of the
    ``#638`` shadow-plan tests do) has neither the method nor the cache
    behind it, and must read as "no calendar", not crash. A ``MagicMock``
    host answers ANY attribute, including this one, with another
    MagicMock — real, callable, but not a ``datetime`` — so the result
    is checked too, not just whether the call succeeded. Mirrors
    ``ev_control.py``'s own ``_calendar_next_for``."""
    fn = getattr(host, "_calendar_departure_for", None)
    result = fn(cid) if callable(fn) else None
    return result if isinstance(result, datetime) else None


def _charger_tariff_levels(coord: Any) -> dict[str, Any]:
    """(#1417) charger id → its own tariff's price level, for a charger on
    its own tariff (stamped each cycle by ``DeviceTariffs.stamp``). A charger
    without one is absent, so its view reads the house level as before."""
    from .device_tariff import tariff_of
    out = {}
    for cid, dev in (getattr(coord, "_ev_devices", None) or {}).items():
        if not tariff_of(dev).configured:
            continue
        lvl = getattr(dev, "_tariff_level", None)
        if isinstance(lvl, str):
            out[str(cid)] = lvl
    return out


def _ev_plan_tariff(coord: Any, cid: str) -> Any:
    """(#1417) The charger's own tariff as the planner reads it, or None
    (the house tariff — no own tariff set, or its price cannot be read)."""
    dev = (getattr(coord, "_ev_devices", None) or {}).get(cid)
    tariffs = getattr(getattr(coord, "_surplus_controller", None),
                      "device_tariffs", None)
    if dev is None or tariffs is None:
        return None
    try:
        return tariffs.plan_tariff(dev)
    except Exception:  # noqa: BLE001 — a bad tariff never costs a plan
        return None


def _sun_tariff_day_of(host: Any, charger_cfg: Any) -> bool:
    """(#1381 D23) Does this charger run the Sun + tariff day rule (either
    stored strategy behind "Sun + tariff")? The planner's thin-sun booking
    and the live thin-sun inputs ask THIS, so plan and gate agree for both.

    A function, not a method: it asks the host's existing
    ``_tariff_optimized_for`` (the help-off strategy) first, so a host that
    lacks the new name behaves exactly as before, then adds the help-on
    strategy (``min_plus_solar``) by its stored mode."""
    fn = getattr(host, "_tariff_optimized_for", None)
    try:
        if callable(fn) and fn(charger_cfg) is True:
            return True
    except Exception:  # noqa: BLE001 — an unreadable mode is not this rule
        pass
    if getattr(host, "hass", None) is None or not isinstance(charger_cfg, dict):
        return False
    try:
        from ..consts.ev_charge_modes import (
            MODE_SUN_TARIFF_DAY,
            effective_charge_mode_for,
        )
        return effective_charge_mode_for(
            host.hass, getattr(host, "config", {}) or {}, charger_cfg,
        ) in MODE_SUN_TARIFF_DAY
    except Exception:  # noqa: BLE001
        return False


def _now_car_gone(host: Any, power: Any, charger_cfg: Any, cid: str) -> Optional[bool]:
    """(#1381 D22) True only for a KNOWN unplug: no car on a charger that
    has a plug sensor. A sensor-less charger's "no car" is no unplug (#1153),
    so it ends nothing — None.

    (#1424) THIS charger's car, by the rule ``build_charger_view`` uses
    (``charger_state``). The fleet ``ev_connected`` is true when ANY charger
    has a car: with two chargers, a Now on one survived its unplug while the
    other had a car (the next car got full power), and a Now picked with
    the car away started at once."""
    try:
        from .ev_availability import charger_state, has_plug_sensor
        config = getattr(host, "config", {}) or {}
        if charger_state(cid, power, config, "connected"):
            return False
        return True if has_plug_sensor(charger_cfg, config) else None
    except Exception:  # noqa: BLE001 — an unreadable plug state ends nothing
        return None


def _thin_sun_of(host: Any, cid: str, charger_cfg: Any) -> ThinSun | None:
    """(#1411) ``host._thin_sun_for(cid, charger_cfg)``, or None when the
    host has no such method — a test fake built on a bare namespace — or
    answers with anything but a ``ThinSun`` (a ``MagicMock`` host answers
    every attribute with another mock). None = not evaluated: the rule
    stays off, exactly as before it existed."""
    from .thin_sun import ThinSun
    fn = getattr(host, "_thin_sun_for", None)
    try:
        result = fn(cid, charger_cfg) if callable(fn) else None
    except Exception:  # noqa: BLE001 — a rule input must never cost a cycle
        # …but a rule that is silently off is a rule nobody can debug
        _LOGGER.debug("#1411 thin-sun inputs skipped for %s", cid, exc_info=True)
        result = None
    return result if isinstance(result, ThinSun) else None


#: (#1469) Plan block reasons the "no cheaper hour" step does not act in:
#: the sun alone (the plan counts on that sun — a cloud is no reason to buy)
#: and the battery. A grid block and a sun-plus-grid block both say "the
#: plan buys the car's grid share now"; the step charges at the minimum.
_NOT_GRID_BLOCK = frozenset({"solar", "from_battery"})


def _thin_sun_block_state(plan: Any, cid: str, now: datetime,
                          grid: bool = False) -> tuple[Any, ...]:
    """(#1411) ``(in_block, near, end)`` — is a "spare sun plus grid" block
    of this charger open in the stamped plan right now (and when does it
    end), and is one open or opening within the next slot
    (``thin_sun.NEXT_SLOT_S``)?

    Read off the plan's own ``blocks`` rows (the shape ``plan_blocks``
    writes), so the card and the charger look at one list. A plan older
    than the planner's own staleness bound (``_MAX_PLAN_AGE``, the one
    ``plan_gate`` refuses on), or one that does not say when it was
    stamped, books nothing. That bound is redundant for the blocks
    themselves — they carry full dates, so yesterday's block cannot match
    today — and harmless: it is kept so this reader refuses exactly the
    plans ``plan_gate`` refuses, and a plan nobody can date is not trusted.
    Anything unreadable is a no."""
    try:
        from .energy_plan_actuation import _MAX_PLAN_AGE, _parse_dt
        from .thin_sun import NEXT_SLOT_S
        computed = _parse_dt((plan or {}).get("computed_at"))
        if computed is None or now - computed > _MAX_PLAN_AGE:
            return (False, False, None)
        in_block = near = False
        block_end = None
        for b in plan.get("blocks") or ():
            if b.get("id") != f"ev:{cid}":
                continue
            if grid:
                # (#1469) a plain grid block: any reason but sun / battery
                if b.get("reason") in _NOT_GRID_BLOCK:
                    continue
            elif b.get("reason") != "sun_plus_grid":
                continue
            start = datetime.fromisoformat(str(b.get("start")))
            end = datetime.fromisoformat(str(b.get("end")))
            if start <= now < end:
                in_block = near = True
                block_end = end if block_end is None else max(block_end, end)
            elif now < start and (start - now).total_seconds() <= NEXT_SLOT_S:
                near = True
        return (in_block, near, block_end)
    except Exception:  # noqa: BLE001 — a plan nobody can read holds no block
        return (False, False, None)


def _thin_sun_sessions_of(host: Any) -> dict[str, Any]:
    sessions = getattr(host, "_thin_sun_sessions", None)
    if not isinstance(sessions, dict):
        sessions = {}
        try:
            host._thin_sun_sessions = sessions
        except Exception:  # noqa: BLE001 — a host that cannot hold it
            pass
    return sessions


def _thin_sun_rec(host: Any, cid: str) -> Optional[dict[str, Any]]:
    rec = _sweep_sessions(host).get(str(cid))
    return rec if isinstance(rec, dict) else None


def _thin_sun_started(host: Any, cid: str) -> Optional[datetime]:
    """(#1411) When this charger's running thin-sun session started."""
    rec = _thin_sun_rec(host, cid)
    started = rec.get("started") if rec else None
    return started if isinstance(started, datetime) else None


#: (#1411) Most samples one window keeps per charger. Readings closer
#: together than window ÷ this are merged into one bucket, so a fast cycle
#: (or three views in one cycle) cannot grow the list.
_THIN_SUN_MAX_SAMPLES = 64


def _window_add(buckets: list[Any], now: datetime, value: float,
                window_s: float) -> None:
    """Add one reading to a session window, in place. A bucket is
    ``[time, sum, count]``; readings within one bucket width of the last
    bucket join it; buckets older than the window are dropped."""
    width = float(window_s) / max(1, _THIN_SUN_MAX_SAMPLES - 2)
    if buckets and (now - buckets[-1][0]).total_seconds() < width:
        buckets[-1][1] += float(value)
        buckets[-1][2] += 1
    else:
        buckets.append([now, float(value), 1])
    edge = now - timedelta(seconds=float(window_s))
    while buckets and buckets[0][0] < edge:
        buckets.pop(0)
    del buckets[:-_THIN_SUN_MAX_SAMPLES]


def _window_mean(buckets: Any, now: datetime, window_s: float) -> Optional[float]:
    """The mean of the readings in the window; None until the window is
    full (``thin_sun.WINDOW_FULL_SHARE`` of its length is covered)."""
    from .thin_sun import WINDOW_FULL_SHARE
    try:
        edge = now - timedelta(seconds=float(window_s))
        live = [b for b in (buckets or ()) if b[0] >= edge]
        if not live:
            return None
        if (now - live[0][0]).total_seconds() < WINDOW_FULL_SHARE * float(window_s):
            return None
        count = sum(int(b[2]) for b in live)
        return sum(float(b[1]) for b in live) / count if count else None
    except Exception:  # noqa: BLE001 — a window nobody can read says nothing
        return None


def _thin_sun_sun_mean(host: Any, cid: str, now: datetime) -> Optional[float]:
    """(#1411) The session's mean spare sun over the last three minutes;
    None until that window is full."""
    from .thin_sun import NO_SUN_GRACE_S
    rec = _thin_sun_rec(host, cid)
    return _window_mean(rec.get("sun") if rec else None, now, NO_SUN_GRACE_S)


def _thin_sun_min_block_s(host: Any) -> float:
    try:
        cfg = getattr(host, "config", None) or {}
        return max(0.0, float(cfg.get("ev_min_block_minutes", 15)) * 60.0)
    except (TypeError, ValueError, AttributeError):
        return 900.0


def _spare_sun_of(view: Any) -> Optional[float]:
    """(#1411) The spare sun the decision saw, for the session's no-sun
    clock; None when it cannot be read (then the clock is left alone)."""
    try:
        from .decide import self_consumption_surplus_w
        return max(0.0, float(self_consumption_surplus_w(view)))
    except Exception:  # noqa: BLE001 — unknown is not "no sun"
        return None


#: (#1469) A session not noted for this long is stale: its charger was
#: skipped (the night gate, a removed charger) and the cycle never ended it.
SESSION_NOTED_MAX_S = 60.0


def _sweep_sessions(host: Any, now: Optional[datetime] = None) -> dict[str, Any]:
    """(#1469) THE one place a stale session is dropped: past its ``until``,
    or not noted by ``_note_thin_sun`` for ``SESSION_NOTED_MAX_S`` — every
    path that skips a charger (the night gate, a removed charger, an
    unplug that never reached the loop) ends here. Returns the store."""
    sessions = _thin_sun_sessions_of(host)
    try:
        now = now or dt_util.now()
        for key in list(sessions):
            rec = sessions.get(key)
            if not isinstance(rec, dict):
                sessions.pop(key, None)
                continue
            until, noted = rec.get("until"), rec.get("noted")
            if (isinstance(until, datetime) and now > until) or (
                    isinstance(noted, datetime)
                    and (now - noted).total_seconds() > SESSION_NOTED_MAX_S):
                sessions.pop(key, None)
    except Exception:  # noqa: BLE001 — bookkeeping never costs a cycle
        pass
    return sessions


def _no_cheaper_driving(host: Any) -> set[str]:
    """(#1469) The chargers the "no cheaper hour" step drives right now (a
    live session of that kind). Unreadable = none."""
    try:
        from .restart_hold import kept_going
        return {str(k) for k, r in _sweep_sessions(host).items()
                if isinstance(r, dict) and r.get("kind") == "no_cheaper"
                } | kept_going(host)    # (#1538) and one kept going after a start
    except Exception:  # noqa: BLE001 — bookkeeping never costs a cycle
        return set()


#: (#1411) The mode whose day decisions may carry a thin-sun session.
#: (#1440) Both stored strategies behind "Sun + tariff" run the one day
#: rule (#1381 D23): help off ``solar_plus_cheap``, help on ``min_plus_solar``.
#: Until #1440 only the help-off one was listed, so every session of a
#: charger with the battery switch on was dropped on its first cycle.
_THIN_SUN_MODES = frozenset({"solar_plus_cheap", "min_plus_solar"})


def _note_thin_sun(host: Any, cid: str, decision: Any,
                   sun_w: Optional[float] = None, *,
                   is_night: bool = False) -> None:
    """(#1411) Keep the thin-sun session of one charger.

    It STARTS the moment a decision first carries the rule's reason code.

    It SURVIVES a strong-sun stretch: while the car charges on the sun
    alone the session stays, start time and all, so a cloud back under the
    minimum is the same session on its "keep running" thresholds — not a
    new start with strict ones, which stopped a car that ran a minute
    before.

    It ENDS — a session is not a licence —
    * with the charge mode (the decision's mode is no longer the tariff
      mode: a switch to Always (max), a schedule, a pause);
    * at night;
    * with the car (any decision that does not charge: unplugged, idle);
    * with any charge the sun does not fund and the rule did not make (a
      night block, a deadline floor, a cheap-hour top-up, Start now);
    * a minimum block after the end of its plan block — the block it
      started in, or a following one it kept charging thin sun in. A
      session that strong sun carries for hours must not come back as a
      running one in the evening.

    Beside the start it keeps the session's spare-sun readings of the last
    three minutes (``sun_gone``, a hard limit, is their mean).
    ``_thin_sun_for`` hands the session to the next cycle's view. Never
    raises."""
    try:
        from . import reason_codes as _rc
        from .charger_types import ChargerIntent
        from .thin_sun import NO_SUN_GRACE_S
        sessions = _thin_sun_sessions_of(host)
        key = str(cid)
        code = getattr(decision, "reason_code", None)
        # (#1469) the "no cheaper hour" step keeps its charge in the same
        # store: one session, one minimum block, no second timer
        now_step = code == _rc.CHARGER_NO_CHEAPER_HOUR
        thin = code == _rc.CHARGER_SUN_PLUS_GRID or now_step
        sun_funded = (code == _rc.CHARGER_SUN
                      and getattr(decision, "intent", None)
                      is ChargerIntent.CHARGE_AT_AMPS)
        rec = sessions.get(key)
        if not isinstance(rec, dict):
            rec = None
        if (is_night or getattr(decision, "mode", None) not in _THIN_SUN_MODES
                or not (thin or (sun_funded and rec is not None))):
            sessions.pop(key, None)
            return
        now = dt_util.now()
        block_s = _thin_sun_min_block_s(host)
        if thin:
            if rec is None:
                rec = sessions[key] = {"started": now}
            # (#1469) which step drives the car now: "no_cheaper" brakes
            # the pack (``_ev_help_allowed``); a thin-sun charge does not
            rec["kind"] = "no_cheaper" if now_step else "thin"
            _in, _near, end = _thin_sun_block_state(
                getattr(host, "_energy_plan_shadow", None), cid, now,
                grid=now_step)
            until = (end or now) + timedelta(seconds=block_s)
            prev = rec.get("until")
            rec["until"] = max(prev, until) if isinstance(prev, datetime) else until
        # (#1469) noted this cycle: the one sweep drops a session nobody
        # notes any more (``_sweep_sessions``)
        rec["noted"] = now  # type: ignore[index]  # rec was made above when it was not there
        # every cycle of the session, thin or strong: the window's mean is
        # what says "the sun is gone", not this cycle's reading
        if sun_w is not None:
            _window_add(rec.setdefault("sun", []), now, float(sun_w),  # type: ignore[union-attr]  # a None raises and is caught below
                        NO_SUN_GRACE_S)
        until = rec.get("until")  # type: ignore[union-attr]  # a None raises and is caught below
        if isinstance(until, datetime) and now > until:
            sessions.pop(key, None)
    except Exception:  # noqa: BLE001 — bookkeeping must never cost a cycle
        return


def _export_known_of(host: Any) -> bool:
    """(#1411) ``host._export_price_known()`` as a plain bool; False when
    the host has no such method (a test fake on a bare namespace) or the
    answer is not a bool (a ``MagicMock`` host). Unknown = the thin-sun
    rule stays off."""
    fn = getattr(host, "_export_price_known", None)
    try:
        result = fn() if callable(fn) else False
    except Exception:  # noqa: BLE001 — unreadable is unknown
        result = False
    return result is True


def _capability_clock() -> float:
    """(#996) The clock the capability miss streak is measured on — its own
    name so a test can move it without moving the event loop's."""
    return time.monotonic()


def _manual_stall_clock() -> float:
    """(#1164) The clock a Force charge's stall window is measured on — its
    own name so a test can move it."""
    return time.monotonic()


def _ev_draw_clock() -> float:
    """(#1199) The clock the car's last draw is measured on."""
    return time.monotonic()


#: (#1199) How long the battery stays capped after a plugged-in car last
#: drew. Covers a car that pulses on and off (PROD 24.06: a Zoe drained the
#: pack 93 → 41 % between bursts); an idle car leaves the pack alone.
EV_CLAMP_HOLD_S = 900.0
#: (#1199) A draw above this counts, so a car that never reaches the 500 W
#: charging flag still keeps the cap.
EV_CLAMP_DRAW_W = 100.0


def _yielded_draw_w(view: ChargerView) -> float:
    """(#1391) What a charger another party steers draws now, in watts.

    The other party's commitment, as far as SEM can see it: SEM sends that
    charger nothing, so there is no setpoint or decision of SEM's to count.
    A charger with no reading draws nothing here."""
    try:
        return max(0.0, float(getattr(view.power, "power_w", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _f_or_none(value: Any) -> float | None:
    """(#778) A float, or None — so "unconfigured" never reads as zero."""
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _iso_or_none(value: Any) -> Optional[str]:
    """A time as ISO text for the store, or None."""
    return value.isoformat() if isinstance(value, datetime) else None


def _kwh_before_day(device: ControllableDevice, increment: float, now: datetime) -> float:
    """(#1302) How much of a device's kWh this cycle may be from before
    local midnight: the step reaches back ``last_cycle_energy_window_s``
    (a whole-kWh counter's first step of the day is partly the evening).
    At most twice the device's rating for the part of the step before
    midnight, a day at most (any load's #782 bound, ``_MAX_PLAUSIBLE_LOAD_W``, when it has
    none), so a lifetime counter read as a day is not hidden by it — not
    even after an idle evening. Only the check reads this; no meter reading
    is refused. Window not known: the whole step."""
    from ..devices.base import _MAX_PLAUSIBLE_LOAD_W

    kwh = max(0.0, float(increment or 0.0))
    window = getattr(device, "last_cycle_energy_window_s", None)
    if isinstance(window, bool) or not isinstance(window, (int, float)):
        return kwh
    start = now - timedelta(seconds=float(window))
    # A day at most: a seasonal load's last move can be months back.
    before_s = min(
        86_400.0,
        (dt_util.start_of_local_day(now) - start).total_seconds())
    rated = getattr(device, "rated_power", None)
    watts = _MAX_PLAUSIBLE_LOAD_W
    if (isinstance(rated, (int, float)) and not isinstance(rated, bool)
            and rated > 0):
        watts = min(watts, 2.0 * float(rated))
    return min(kwh, max(0.0, before_s) * watts / 3_600_000.0)

# (#638 finding #3) How long the energy plan shadow waits for every battery
# unit to report before planning on the ones that do. Long enough that a
# boot warm-up (seconds) always wins the wait, short enough that a failed
# unit costs one night's plan quality rather than the plan itself.
_SHADOW_PARTIAL_GRACE_S = 600.0


def _cfg_rate(config: dict[str, Any], *keys: str, default: float) -> float:
    """First explicitly-configured numeric value among ``keys``.

    ``config.get(key) or default`` treats a configured 0.0 rate as
    missing and substitutes the constant (#485 F4) — a real value for
    free/zero-rate plans. Only ``None`` / non-numeric values fall
    through here.
    """
    for key in keys:
        value = config.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return default


def _cfg_tariff_rates(config: dict[str, Any], peak_default: float = DEFAULT_ELECTRICITY_IMPORT_RATE,
                      ) -> tuple[float, float]:
    """(#1040) The import (peak) and off-peak rates of a Static or Calendar tariff.

    An unsaved off-peak rate IS the import rate: one price, so no spread
    nobody entered. A fixed default made the night dearer than the day for
    anyone whose saved import rate was below it — and still called it cheap.
    """
    peak = _cfg_rate(config, "electricity_import_rate", default=peak_default)
    off_peak = _cfg_rate(config, "electricity_off_peak_rate", "electricity_nt_rate",
                         default=peak)
    return peak, off_peak


# (#625 phase 3) moved to publish_diag; alias kept for existing imports.


def plan_decision_core(plan: Any) -> tuple[Any, ...]:
    """(#775) A stamped plan's DECISION, as a comparable value.

    Forecast.Solar re-publishes hourly and each revision is real — so the
    night re-PLANS on every one, but a repack that reaches the identical
    answer must not re-STAMP it. "Identical" means what the user reads as
    the decision: the blocks, each demand's verdict, the why-nots, the
    takeover hour, whether it fits, what it costs, and the arbitrage
    ACTIONABLES. Trajectory cosmetics (slots, self-consumption outlook,
    prose summaries, allocation reasons) re-derive from live numbers on
    every build and must not hold a restamp hostage. Anything unreadable
    degrades to a non-equal constant — a broken shape restamps, never
    silences.

    (#1184) Every field a plan gate acts on is the decision: the sale
    blocks and their kWh (the rate a gate sells at) are compared too. A
    sale left out moved unseen on a kept stamp. The forecast sale's times
    are compared to the minute and its kWh to 0.1: its start is a float
    anchored to the night, and a few seconds are the same sale."""
    if not isinstance(plan, dict):
        return ("<no-plan>",)
    try:
        blocks = tuple(sorted(
            (str(b.get("id")), str(b.get("start")), str(b.get("end")),
             round(float(b.get("power_w") or 0.0)))
            for b in (plan.get("blocks") or []) if isinstance(b, dict)))
        demands = tuple(sorted(
            (str(d.get("id")), str(d.get("status")),
             round(float(d.get("planned_kwh") or 0.0), 2),
             round(float(d.get("needed_kwh") or 0.0), 2))
            for d in (plan.get("demands") or []) if isinstance(d, dict)))
        whys = tuple(sorted(
            (str(n.get("id")), str(n.get("why")))
            for n in (plan.get("not_scheduled") or []) if isinstance(n, dict)))
        arb = plan.get("arbitrage")
        if isinstance(arb, dict):
            arb_core = (
                bool(arb.get("opportunity")),
                round(float(arb.get("charge_kwh") or 0.0), 1),
                tuple(sorted(
                    (str(b.get("start")), str(b.get("end")))
                    for b in (arb.get("charge_blocks") or [])
                    if isinstance(b, dict))),
                tuple(sorted(
                    (str(b.get("start")), str(b.get("end")),
                     round(float(b.get("kwh") or 0.0), 1))
                    for b in (arb.get("discharge_blocks") or [])
                    if isinstance(b, dict))),
                # (#1570) "no battery can sell" is the plan's answer too
                str(arb.get("reason_code")),
            )
        else:
            arb_core = None
        fsell = plan.get("forecast_sell")
        fsell_core = tuple(sorted(
            (str(b.get("start"))[:16], str(b.get("end"))[:16],
             round(float(b.get("kwh") or 0.0), 1))
            for b in ((fsell.get("blocks") or [])
                      if isinstance(fsell, dict) else [])
            if isinstance(b, dict)))
        return (
            blocks, demands, whys,
            str(plan.get("takeover")),
            bool(plan.get("fits")),
            # (#1325) the PLACED demands' cost is the decision; the house's
            # own grid draw follows the trajectory (TRAJECTORY_KEYS).
            round(float(plan.get("device_cost", plan.get("total_cost")) or 0.0), 2),
            str(plan.get("battery_fleet_partial")),
            arb_core,
            fsell_core,
        )
    except Exception:  # noqa: BLE001 — an unreadable plan restamps, safely
        return ("<unreadable>", id(plan))


def intraday_forecast_on(owner: Any) -> bool:
    """(#1068) The soak flag: the plan's day follows measured yield."""
    return bool((getattr(owner, "config", None) or {}).get(
        CONF_INTRADAY_FORECAST, DEFAULT_INTRADAY_FORECAST))


def available_forecast(owner: Any, now: datetime | None = None) -> Any | None:
    """(#1362) The owner's forecast data when the reader has a forecast,
    else None. Availability lives on the DATA (``ForecastData.available``):
    ``ForecastReader`` itself has no ``available``, so a read of it there
    answered "no forecast" on every real install.

    (arch audit) The reader keeps its last good forecast when a read finds
    no source, so a short blip gives every path the same sun. That last good
    forecast is used only while it is younger than the scheduler's
    ``stale_forecast_hours`` (default 6 h): past it — the integration removed
    or dark — every reader (sensors, plan, live) sees no forecast. Nor one
    read on an earlier local day: its "today" and "remaining today" are
    yesterday's, so across midnight there is no forecast until a read
    succeeds, never a wrong one."""
    _fd = getattr(getattr(owner, "_forecast_reader", None), "forecast_data", None)
    if getattr(_fd, "available", False) is not True:
        return None
    read_at = getattr(_fd, "last_update", None)
    if isinstance(read_at, datetime):
        from .battery_charge_scheduler import stale_forecast_hours
        limit_h = stale_forecast_hours(getattr(owner, "config", None) or {})
        _now = now or dt_util.now()
        try:
            age_s = (_now - read_at).total_seconds()
            other_day = (dt_util.as_local(read_at).date()
                         != dt_util.as_local(_now).date())
        except (TypeError, ValueError):  # naive vs aware: cannot judge the age
            return _fd
        if age_s > limit_h * 3600.0 or other_day:
            return None
    return _fd


def _wear_per_kwh(scheduler: BatteryChargeScheduler, config: Mapping[str, Any]) -> float:
    """(arch audit) The battery's wear per stored kWh, from the scheduler's
    own config when it has one, else read from the options the same way."""
    from .battery_charge_scheduler import SchedulerConfig
    cfg = getattr(scheduler, "_config", None)
    if isinstance(cfg, SchedulerConfig):
        return cfg.wear_per_kwh
    return SchedulerConfig.from_config(cast("dict[str, Any]", config or {})).wear_per_kwh


def plan_day_remaining_kwh(owner: Any) -> float:
    """(#1068) What the plan's day slots believe is left today.

    Flag off: the provider's raw remaining, exactly as before. Flag on: the
    same number scaled by what today has really made — PROD 08.10.2026
    planned 0 W grid for the afternoon of a 4.3-kWh day because this read
    18 kWh worth of sky that never came. A module function, not a method,
    so the plan builder's test fakes reach it the same way the cycle does."""
    _fd = available_forecast(owner)
    raw = float(getattr(_fd, "forecast_remaining_today_kwh", 0.0) or 0.0)
    if not intraday_forecast_on(owner):
        return raw
    tracker = getattr(owner, "_forecast_tracker", None)
    if tracker is None:
        return raw
    return cast(float, tracker.corrected_remaining_kwh(raw))


# (#1068) The keys ``plan_decision_core`` deliberately ignores: they are the
# sky, not the decision. An identical repack keeps its stamp (#775) but must
# not keep a stale sky — PROD 08.10 showed "0 W grid 10–17" all afternoon.
# (#1184) Never a key a plan gate acts on: ``forecast_sell`` sat here, so a
# kept stamp sold at the new build's times. ``slots`` stays — a gate reads
# only its span, and every build of one period ends it at the night end.
TRAJECTORY_KEYS = ("slots", "self_consumption", "summary",
                   # (#1325) the house's grid draw re-derives from the live
                   # battery walk like ``slots``; the total follows it.
                   "house_grid", "total_cost",
                   # (#1321) both follow total_cost; always present (None
                   # when unknown) so a kept stamp never keeps a stale one
                   "cost_if_now", "saved")


def keep_decision_take_trajectory(prev: dict[str, Any], fresh: dict[str, Any], now_iso: str) -> dict[str, Any]:
    """(#1068) The outgoing plan's decision and stamp, the new build's
    trajectory, and when that trajectory was drawn."""
    kept = dict(prev)
    for key in TRAJECTORY_KEYS:
        if key in fresh:
            kept[key] = fresh[key]
    kept["trajectory_at"] = now_iso
    return kept


def demand_signature_changed(old: Any, new: tuple[Any, ...]) -> bool:
    """(#765) Did the night's ASK really change between two signatures?

    Every term compares strictly except a running load's shrinking
    deficit, a car's shrinking need and its level going dark (#1509, see
    below), a car's departure on one side only (#1609) and ``price``,
    which gets the one rule the sliding window needs: a price differing at a SHARED absolute
    timestamp is a change, NEW timestamps (tomorrow's curve landing) are a
    change, and a PAST slot expiring off the front of the window is
    silence — time passing is not the night changing. An unrecognizable
    shape (a stored signature from an older build) reads as changed: one
    restamp after an upgrade, never a crash, never a stale night.
    """
    if old == new:
        return False
    try:
        def _split(sig: tuple[Any, ...]) -> tuple[tuple[Any, ...], tuple[Any, ...], dict[str, tuple[Any, ...]], dict[str, tuple[Any, ...]], dict[str, Any], dict[str, Any]]:
            rest, price, loads, needs, asks = [], (), {}, {}, {}
            deps: dict[str, Any] = {}
            for term in sig:
                if (isinstance(term, tuple) and len(term) == 3
                        and term[0] == "ev_departure"):
                    # (#1609) compared below, both sides only
                    deps[term[1]] = term[2]
                    continue
                if isinstance(term, tuple) and term and term[0] == "price":
                    price = term[1] if len(term) > 1 else ()
                elif (isinstance(term, tuple) and len(term) >= 3
                        and term[0] == "load"):
                    loads[term[1]] = term[2:]
                elif (isinstance(term, tuple) and len(term) >= 3
                        and term[0] == "ev_need"):
                    needs[term[1]] = term[2:]
                elif (isinstance(term, tuple) and len(term) == 3
                        and term[0] == "ev_ask"):
                    asks[term[1]] = float(term[2])
                else:
                    rest.append(term)
            return tuple(rest), price, loads, needs, asks, deps

        (old_rest, old_price, old_loads, old_needs, old_asks,
         old_deps) = _split(old)
        (new_rest, new_price, new_loads, new_needs, new_asks,
         new_deps) = _split(new)
        if old_rest != new_rest:
            return True

        # (#1609) The departure a car is packed toward moved: the clock
        # passed it (or a kWh car's day rolled), and the plan made for the
        # old one has no hour for the car. News when both sides have it; on
        # one side only (a signature saved before this term, a car that
        # joins or leaves — its ``ev_need`` term says that) it is not.
        for cid, new_dep in new_deps.items():
            if cid in old_deps and old_deps[cid] != new_dep:
                return True

        # (#1509) A car's level arriving is news: the plan made for the
        # whole pack must be made again for what the car says. A level that
        # goes DARK is not: the need falls back to the whole pack only for
        # want of a reading (a restart, a car asleep), and the plan made on
        # the real level is the better picture of the night. Made again, it
        # packed the battery and the loads around a 79 kWh car all night.
        if set(old_needs) != set(new_needs):
            return True
        for cid, new_need in new_needs.items():
            old_need = old_needs[cid]
            if old_need == new_need:
                continue
            if (old_need[:-1] == new_need[:-1]
                    and old_need[-1] is True and new_need[-1] is False):
                continue                         # the level went dark
            return True

        # (#1509 round 3) The car's need itself, as the collector books it.
        # It SHRINKS while the car charges: the plan working, as a running
        # load's deficit. It GROWS when the level reads lower than the plan
        # was made for (a stale reading put right, a car that cooled or was
        # driven, a day counter that rolled), and then the plan has too
        # little or nothing for the car: the night start finds it not
        # covered and charges at once, at any price. That is news. Growing
        # because the level went dark is not (the rule above). A car that
        # joins or leaves moves its ``ev_need`` term; an ask on one side
        # only (a signature saved before this term, a need not read this
        # cycle) is no news by itself.
        for cid, new_kwh in new_asks.items():
            if cid not in old_asks or new_kwh <= old_asks[cid]:
                continue                         # the plan working
            was_term, now_term = old_needs.get(cid), new_needs.get(cid)
            if (was_term is not None and now_term is not None
                    and was_term[-1] is True and now_term[-1] is False):
                continue                         # the level went dark
            return True

        # (#765, second sighting) A RUNNING load's deficit shrinks through
        # the 0.1 h buckets — one replan per bucket, every 6 minutes, for
        # as long as it runs. Shrinking-but-nonzero is the plan WORKING;
        # news is: a demand appearing or vanishing, a deficit GROWING, or
        # any other field (the #760 stop flag) moving.
        if set(old_loads) != set(new_loads):
            return True
        for did, new_term in new_loads.items():
            old_term = old_loads[did]
            if old_term[1:] != new_term[1:]:
                return True                      # stop flag etc. moved
            if new_term[0] > old_term[0]:
                return True                      # the deficit grew
        return _price_changed(old_price, new_price)

    except Exception:  # noqa: BLE001 — unknown shapes replan once, safely
        return True


def signature_for_log(sig: tuple[Any, ...] | None) -> tuple[Any, ...] | None:
    """(#1418) A demand signature as a log line. The price term is shown as
    its size, its first and last time and a checksum, not as every (time,
    price) pair: on a 15-minute market it holds up to ~190 pairs, and the
    re-plan line printed two signatures in full."""
    try:
        import zlib
        out = []
        for term in sig:  # type: ignore[union-attr]  # a None raises and is caught below
            if isinstance(term, tuple) and term and term[0] == "price":
                pairs = tuple(term[1]) if len(term) > 1 else ()
                keys = [p[0] for p in pairs if isinstance(p, tuple) and p]
                span = f" {keys[0]}..{keys[-1]}" if keys else ""
                out.append(("price", f"{len(pairs)} points{span} "
                            f"#{zlib.crc32(repr(pairs).encode()):08x}"))
            else:
                out.append(term)
        return tuple(out)
    except Exception:  # noqa: BLE001 — a log line never breaks the cycle
        return sig


def _lifetime_ev_shares(lifetime: dict[str, Any]) -> dict[str, Any]:
    """The lifetime EV energy split, all three ways (#793).

    Only the solar share used to be derived — battery-sourced kWh sat in the
    denominator without appearing in any displayed number, so the "not solar"
    remainder and the "actually charged for" fraction read as the same split
    when they were two different numbers. Solar + battery + grid always sum
    to ~100 of what was attributed.
    """
    total = lifetime.get("total_energy_kwh", 0)
    if not total or total <= 0:
        return {
            "lifetime_ev_solar_share": 0,
            "lifetime_ev_battery_share": 0,
            "lifetime_ev_grid_share": 0,
        }
    return {
        "lifetime_ev_solar_share": round(
            lifetime.get("total_solar_kwh", 0) / total * 100, 1),
        "lifetime_ev_battery_share": round(
            lifetime.get("total_battery_kwh", 0) / total * 100, 1),
        "lifetime_ev_grid_share": round(
            lifetime.get("total_grid_kwh", 0) / total * 100, 1),
    }


def _price_changed(old_price: Collection[Any], new_price: Collection[Any]) -> bool:
    """(#765) Shared-timestamp price change or new slots = news; a past
    slot expiring off the window = silence. Raises on old-format terms —
    the caller's except turns that into one safe restamp."""
    def _as_map(pairs: Collection[Any]) -> dict[str, Any]:
        m: dict[str, Any]
        m = {}
        for item in pairs:
            if not (isinstance(item, tuple) and len(item) == 2):
                raise ValueError("old-format price term")
            m[item[0]] = item[1]
        return m

    old_map, new_map = _as_map(old_price), _as_map(new_price)
    if set(new_map) - set(old_map):
        return True                          # tomorrow landed / new slots
    return any(old_map.get(k) != v for k, v in new_map.items())


#: (#1063 review) how often a battery look that found nothing is retried.
BATTERY_DETECT_RETRY_S: float = 60.0


def _fleet_capacity_of(coordinator: Any, power: PowerReadings | None) -> float:
    """(#1306) The fleet's kWh for a plan: the coordinator's fleet accessor
    when it has one and answers a number, else its one-number size — a
    test double without the accessor plans as before."""
    fn = getattr(coordinator, "fleet_battery_capacity_kwh", None)
    if callable(fn):
        try:
            return float(fn(power) or 0.0)
        except (TypeError, ValueError):
            pass
    return float(getattr(coordinator, "battery_capacity_kwh", 0.0) or 0.0)


def _battery_room_kwh(coordinator: Any, dec: Any, scheduler: BatteryChargeScheduler, power: PowerReadings | None) -> Optional[float]:
    """(#1388) The room the pack has now up to the scheduler's target, in
    kWh: per pack when several report (the fleet SOC is a plain average, so
    a small full pack must not hide a big empty one), else (target - SOC)
    on the fleet capacity SEM uses. None when a reading is missing."""
    try:
        target = float(dec.target_soc)
        soc = float(power.battery_soc)  # type: ignore[union-attr]  # a None raises and is caught below
    except (AttributeError, TypeError, ValueError):
        return None
    if target <= 0:
        return None
    units = getattr(power, "batteries", None) or {}
    if (isinstance(units, dict) and len(units) > 1 and all(
            isinstance(getattr(u, "soc_pct", None), (int, float))
            for u in units.values())):
        return sum(max(0.0, target - float(u.soc_pct)) / 100.0
                   * float(coordinator._pack_share_kwh(bid, power))
                   for bid, u in units.items())
    cap = _fleet_capacity_of(coordinator, power)
    return max(0.0, target - soc) / 100.0 * cap if cap > 0 else None


def energy_size_awaited(coordinator: Any) -> bool:
    """(#1518) Is the battery's size from the Energy settings still awaited?

    Its size sensor has given no good value yet AND the run is younger than
    ten minutes. After that the saved size is the answer, as it was before:
    a sensor that never reads well does not hold the plan or the night
    tracker for the whole run. One rule for both.
    """
    pending = getattr(getattr(coordinator, "_sensor_reader", None),
                      "energy_size_pending", None)
    boot = getattr(coordinator, "_boot_monotonic", None)
    return bool(
        callable(pending)
        and isinstance(boot, (int, float)) and not isinstance(boot, bool)
        and time.monotonic() - boot < 600.0 and pending() is True)


def night_tracker_size(coordinator: Any) -> Optional[float]:
    """(#1518) The size the night tracker bridges a sampling hole with: the
    saved size in force. None while the size from the Energy settings is
    still awaited: the tracker then cannot know, bridges nothing and leaves
    that night refused, as with no size at all."""
    if energy_size_awaited(coordinator):
        return None
    size = saved_home_size(getattr(coordinator, "config", None) or {})
    try:
        return None if size is None else float(size)
    except (TypeError, ValueError):
        return None


def _pack_moves_w(power: Any) -> Optional[float]:
    """(#1600) The most any one pack moves this cycle, either way, in W; None
    when one pack's power is no reading. Each pack on its own power (class
    3): the fleet's charge power is 0 W for a discharging pack, and a pack
    that charges beside one that discharges cancels out in the fleet sum."""
    try:
        units = getattr(power, "batteries", None)
        if isinstance(units, dict) and units:
            moves = []
            for unit in units.values():
                if getattr(unit, "power_read", False) is not True:
                    return None
                moves.append(abs(float(unit.power_w)))
            return max(moves)
        if (getattr(power, "battery_power_read", False) is not True
                or getattr(power, "battery_power_unavailable", False)
                or getattr(power, "battery_power", None) is None):
            return None
        return abs(float(power.battery_power))
    except (TypeError, ValueError, AttributeError):
        return None


def _open_day_battery_row(tracker: Any) -> Optional[Dict[str, Any]]:
    """(#1599) The battery row the open day gives now, or None: it changes
    when the pack fills or clips by day, and the card must follow."""
    from .demand_review import review_battery_night
    try:
        return review_battery_night(tracker.current_record())
    except Exception:  # noqa: BLE001 — a verdict never costs a cycle
        return None


def battery_unseen(coordinator: Any) -> bool:
    """(#1063 round 2) No battery SEM can see — the one question every
    battery surface asks: the pack size, the plan, the tomorrow preview,
    the night recorder, the backfill service.

    ABSENT (#923) is a plain no and PRESENT a plain yes. UNKNOWN is "could
    not ask" (#925) — and that is not a battery either, unless SEM is
    reading one: a SOC the reader has measured this process, or a pack it
    detected on a device. The reporter's install (Fronius, no battery) was
    UNKNOWN, not ABSENT, so the ABSENT-only check answered the 15 kWh
    default and the plan walked a pack that does not exist: the sun filled
    it by day and it "covered the house" in the plan's colours. A real
    battery on a slow boot is wired (PRESENT) or declared in the Energy
    Dashboard (PRESENT once read); one SEM neither reads nor detects is
    not one it can plan with.
    """
    presence = presence_of(coordinator).get(Module.BATTERY)
    if presence is Presence.ABSENT:
        return True
    if presence is Presence.PRESENT:
        return False
    reader = getattr(coordinator, "_sensor_reader", None)
    if getattr(reader, "_last_valid_soc", None) is not None:
        return False
    # (#1284) A first level that waits for its repeat came from a battery's
    # SOC sensor too: the wait changes when the level counts, not whether
    # there is a pack.
    if getattr(reader, "_soc_step_candidate", None) is not None:
        return False
    detected = getattr(coordinator, "_detected_battery_capacity_kwh", None)
    if detected:
        return False
    # Only a HIT is cached. A miss is looked at again (at most once a
    # minute): at startup the pack's capacity sensor may not be loaded yet,
    # and a cached miss would hide a real battery for the whole session.
    now = time.monotonic()
    last = getattr(coordinator, "_battery_detect_miss_at", None)
    if last is not None and now - last < BATTERY_DETECT_RETRY_S:
        return True
    detect = getattr(reader, "auto_detect_battery_capacity_kwh", None)
    try:
        found = detect() if callable(detect) else None
    except Exception:  # noqa: BLE001 — a failed look is not a battery
        found = None
    detected = float(found) if found is not None else 0.0
    try:
        if detected > 0:
            coordinator._detected_battery_capacity_kwh = detected
        else:
            coordinator._battery_detect_miss_at = now
    except AttributeError:  # pragma: no cover — a frozen double
        pass
    return not detected > 0


def battery_soc_ready_for_plan(coordinator: Any, power: PowerReadings) -> bool:
    """May a plan be made on this cycle's battery SOC?

    A silent sensor is not an empty battery (#638 finding #3): with a pack
    to plan for, wait for a reading. A saved capacity is not proof of a
    battery (#1063): the settings flow saves a default even on battery-less
    homes. A pack that is merely not read YET (UNKNOWN presence, SOC and
    capacity sensors still loading after a restart, or #1284's first level
    waiting for its repeat) is not an absent one: only a plain ABSENT, or an
    unseen pack that stayed unseen for 10 minutes of uptime, may plan
    without it. One rule for the energy plan and the night scheduler.
    """
    no_pack = (
        presence_of(coordinator).get(Module.BATTERY) is Presence.ABSENT
        or (battery_unseen(coordinator)
            and time.monotonic() - getattr(
                coordinator, "_boot_monotonic", 0.0) >= 600.0))
    # (#1518) The battery's size sensor from the Energy settings still
    # loads: the same wait, so no plan is made on the default size first.
    if not no_pack and energy_size_awaited(coordinator):
        return False
    return (
        no_pack
        or float(saved_home_size(coordinator.config, 0) or 0) <= 0
        or not getattr(power, "battery_soc_unavailable", False)  # DARK-SOC: plan — a skipped plan retries next cycle
    )


#: (#1503) How long after a start a plan waits for the solar forecast to
#: load: the wait an unseen battery gets
#: (``battery_soc_ready_for_plan``).
FORECAST_PLAN_WAIT_S: float = 600.0


def _forecast_planes(reader: Any) -> tuple[Any, ...]:
    """(#1503) ``(planes that read, planes there are)`` over the forecast's
    today and tomorrow entities. A source with several planes (two roofs)
    counts as available once ONE plane reads (#838), and its sum then holds
    only that plane: after a start, half a forecast. ``(0, 0)`` when the
    reader keeps no planes or cannot be asked."""
    groups = getattr(reader, "_entity_groups", None)
    state_ok = getattr(reader, "_entity_state_ok", None)
    if not isinstance(groups, dict) or not callable(state_ok):
        return 0, 0
    try:
        planes = [entity
                  for role in ("forecast_today", "forecast_tomorrow")
                  for entity in (groups.get(role) or ())]
        return sum(1 for entity in planes if state_ok(entity)), len(planes)
    except Exception:  # noqa: BLE001 — a failed look does not hold the plan
        return 0, 0


def forecast_ready_for_plan(coordinator: Any) -> bool:
    """(#1503) May a plan be made on this cycle's solar forecast? One rule
    for the battery plan and the energy plan (the car and the loads).

    A forecast that has not loaded YET is not a day without sun. After a
    restart the forecast integration loads after SEM; a night plan made in
    that gap counted no sun and could book a grid charge, and stood until
    the next half-hourly evaluation. So, for the first
    ``FORECAST_PLAN_WAIT_S`` of uptime: plan with a forecast from the chosen
    source whose planes all read. Plan without one on a house that has no
    forecast integration — a registry fact (``installed_answer``), False
    only once Home Assistant runs. Else wait. A source read in place of a
    higher one that is installed and still loading is not it either (#1507).
    Past the wait the plan is made
    on what there is, as before; one made with no forecast at all is made
    again when a forecast arrives (``_plan_made_without_forecast``).
    """
    boot = getattr(coordinator, "_boot_monotonic", None)
    if (isinstance(boot, bool) or not isinstance(boot, (int, float))
            or not math.isfinite(boot)):
        return True                 # no start time (a stand-in): never hang
    if time.monotonic() - boot >= FORECAST_PLAN_WAIT_S:
        return True
    reader = getattr(coordinator, "_forecast_reader", None)
    if available_forecast(coordinator) is not None:
        # A stand-in for the chosen source is not the forecast yet: the
        # reader looks again every cycle until the chosen one is found.
        # (#1507) Nor, with none chosen, one read while a source higher in
        # the order is installed and still loading: the reader moves up to
        # it once it reads.
        if (getattr(reader, "honoured", True) is False
                or getattr(reader, "higher_source_loading", False) is True):
            return False
        reading, planes = _forecast_planes(reader)
        return cast(bool, reading == planes)
    try:
        installed = reader.installed_answer() if reader is not None else False
    except Exception:  # noqa: BLE001 — a failed look is "could not ask"
        installed = None
    return installed is False


def _entity_device_lookup(hass: HomeAssistant) -> Callable[[str], str | None]:
    """(#1159) ``entity_id → device id`` from the entity registry, or None.
    No registry (no hass, a test double) or any failure answers None."""
    from homeassistant.helpers import entity_registry as er
    try:
        reg = er.async_get(hass) if hass is not None else None
    except Exception:  # noqa: BLE001 — no registry is no answer
        reg = None

    def device_of(entity_id: str) -> Optional[str]:
        if reg is None or not entity_id:
            return None
        try:
            device = getattr(reg.async_get(entity_id), "device_id", None)
        except Exception:  # noqa: BLE001 — a failed look is not an answer
            return None
        return device if isinstance(device, str) and device else None

    return device_of


def _control_device_says_not_now(hass: HomeAssistant, entity_id: str) -> bool:
    """(#1032) Read the device beside a control entity for
    ``control_entity.device_says_not_now``: the entity's own attributes and
    the ``(state, attributes)`` of every other enabled entity on its device
    from the same config entry, so neither SEM's own entities nor another
    integration's can speak for a charger.
    No registry entry, device or config entry answers no, and so does any
    failure: the entity is then judged on its own state, as before.
    """
    from homeassistant.helpers import entity_registry as er
    from .control_entity import device_says_not_now
    try:
        reg = er.async_get(hass)
        entry = reg.async_get(entity_id)
        if entry is None or not entry.device_id or not entry.config_entry_id:
            return False
        siblings = []
        for sib in er.async_entries_for_device(reg, entry.device_id):
            # Only the control's own integration may answer for it: a router
            # tracker or a helper linked to the same device stays live while
            # the charger is offline.
            if (sib.entity_id == entity_id
                    or sib.config_entry_id != entry.config_entry_id):
                continue
            st = hass.states.get(sib.entity_id)
            if st is not None:
                siblings.append((st.state, st.attributes))
        own = hass.states.get(entity_id)
        return device_says_not_now(getattr(own, "attributes", None), siblings)
    except Exception:  # noqa: BLE001 — a failed look is not an answer
        _LOGGER.debug("#1032 device look for %s failed", entity_id,
                      exc_info=True)
        return False



def _override_load_ids(coord: Any) -> set[str]:
    """(#1321) The load ids a one-off override may name: the surplus walk's
    own devices (the ids of the device map), never a charger it hands to
    the per-charger loop (``managed_externally``) nor a battery id."""
    sc = getattr(coord, "_surplus_controller", None)
    devs = getattr(sc, "_devices", None) or {}
    batteries = set(getattr(coord, "_known_battery_ids", set()) or set())
    return {str(did) for did, d in devs.items()
            if not getattr(d, "managed_externally", False)
            and str(did) not in batteries and str(did) != "primary"}


def _override_load(coord: Any, device_id: str) -> Any | None:
    """(#1321) The load named ``device_id``, or None."""
    if device_id not in _override_load_ids(coord):
        return None
    return coord._surplus_controller._devices.get(device_id)


def _band_engaged(dev: Any) -> bool:
    """(#1102) The load has a working thermometer band."""
    return getattr(dev, "comfort_state", None) in ("forced", "willing", "banked")


def _daylight_frame(time_manager: TimeManager, now: datetime) -> tuple[Any, Any] | None:
    """(#953/#1330) Today's ``(sunrise, sunset + 10 min)``, as the grid
    top-up's daylight wait reads them, or None when the sun integration did
    not give the sunset (the 20:30 fallback is not a reading). One reader
    for the live wait and the plan that copies it."""
    hhmm = time_manager.get_sunset_plus_10_time()
    if getattr(time_manager, "_last_sunset_source", None) != "sun_integration":
        return None
    h, m = (int(x) for x in hhmm.split(":"))
    sunset = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return time_manager.get_sunrise_datetime(), sunset


def _plan_day_end(time_manager: Any, now: datetime, night_end: datetime) -> datetime | None:
    """(#1330) Where the plan's day part ends: tonight's night window start,
    or None when the plan is made inside the night (no day part). The slot
    builder and the load demands read this one value."""
    from .ev_tariff_planner import resolve_deadline
    try:
        night_start_s, _ = time_manager.get_night_window()
        day_end = resolve_deadline(now, night_start_s)
        if day_end is not None and day_end < night_end:
            return day_end
    except Exception:  # noqa: BLE001 — no window → night-only shape
        pass
    return None


def _discharge_end_reading(coord: Any, cfg: dict[str, Any]) -> "float | None":
    """(#1358) The inverter's own end-of-discharge level, or ``None``.

    Read from ``battery_discharge_end_soc_entity`` — the twin of
    ``SEMCoordinator._charge_end_soc``. SEM only reads it, never writes it.
    Unset, missing, unavailable or not a number → ``None``. Module level and
    read through ``getattr`` so every caller (and a stand-in coordinator)
    reaches it the same way."""
    eid = (cfg or {}).get("battery_discharge_end_soc_entity")
    hass = getattr(coord, "hass", None)
    states = getattr(hass, "states", None)
    if not eid or not isinstance(eid, str) or states is None:
        return None
    try:
        st = states.get(eid)
        return finite_float(st.state) if st is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def _sun_top_of(coord: Any) -> float:
    """(#1601) The level up to which the packs still take sun, in % of the
    whole battery (``SEMCoordinator._sun_top_pct``, once per cycle). One
    value for the plan, the hold for the dear hour and the refill budget,
    so they never disagree. None worked out yet, or no level: 100."""
    from .charge_end import top_pct_or_full
    return top_pct_or_full(getattr(coord, "_sun_top", None))


def _kwh_until_full(soc: Any, cap_kwh: Any, top_pct: Any) -> "float | None":
    """(#1601) What a charging pack still takes before it is full, in kWh,
    for the card's "full at" time: up to ``top_pct``, where the packs stop
    (``_sun_top_of``). ``None`` when it is full already (from 99 %, or at
    its top) or a reading is missing."""
    from .charge_end import room_to_top_kwh, top_pct_or_full
    try:
        if soc is None or float(soc) >= min(99.0, top_pct_or_full(top_pct)):
            return None
    except (TypeError, ValueError):
        return None
    return room_to_top_kwh(cap_kwh, soc, top_pct)


def _battery_floor_for(coord: Any) -> "tuple[float, str]":
    """(#1358) The pack's real floor: SEM's reserve or the inverter's own end
    of discharge, whichever is higher (``battery_floor_of``)."""
    cfg = getattr(coord, "config", None) or {}
    per_battery, count = _per_battery_reserves(coord, cfg)
    return battery_floor_of(cfg, _discharge_end_reading(coord, cfg),
                            per_battery=per_battery, count=count)


def _per_battery_reserves(coord: Any, cfg: dict[str, Any]) -> "tuple[bool, int]":
    """(#1362) Do the packs stop at their own reserves, and how many are
    there? The same question ``_per_battery_config`` asks before it hands
    each pack its slot. The count is the controls SEM built, else the slots."""
    lst = (cfg or {}).get("battery_reserve_socs")
    count = len(lst) if isinstance(lst, list) else 0
    try:
        slugs = captured_battery_control_slugs(coord)
        if slugs is not None:
            count = len(slugs)
        return bool(has_per_battery_controls(coord, count)), count
    except Exception:  # noqa: BLE001 — unknown: the install-wide key, as before
        return False, count


def _fleet_reserve_for(coord: Any) -> float:
    """(#1362) The fleet's reserve without the inverter's own floor: what the
    refill budget and the night tracker count as untouchable."""
    cfg = getattr(coord, "config", None) or {}
    per_battery, count = _per_battery_reserves(coord, cfg)
    return fleet_reserve_soc_of(cfg, per_battery, count)


def _fleet_reserve_or(coord: Any, otherwise: float) -> float:
    """(#1362) The packs' own reserve where the packs have one, else
    ``otherwise`` — what the caller read before, to the letter."""
    cfg = getattr(coord, "config", None) or {}
    per_battery, count = _per_battery_reserves(coord, cfg)
    if not per_battery:
        return otherwise
    return fleet_reserve_soc_of(cfg, True, count)


def _set_reserve_for(coord: Any) -> "float | None":
    """(#1362) The lowest reserve the user set for a pack, or ``None``: what
    the health check holds the packs' real behaviour against. ``None`` while
    SEM keeps its hands off every pack (mode Off: the reserve plans nothing),
    and on any doubt — a check must not break the cycle it watches."""
    try:
        cfg = getattr(coord, "config", None) or {}
        per_battery, count = _per_battery_reserves(coord, cfg)
        if per_battery:
            modes = cfg.get("battery_modes")
            modes = modes if isinstance(modes, list) else []
            modes = [modes[i] if i < len(modes) else None
                     for i in range(max(len(modes), count))]
        else:
            modes = [cfg.get("battery_mode")]
        if modes and all(str(m or "").lower() == "off" for m in modes):
            return None
        return lowest_set_reserve_of(cfg, per_battery, count)
    except Exception:  # noqa: BLE001
        return None


def _plan_cop_fn(coord: Any, dev: Any, t_now_cache: list[Any]) -> Any:
    """(#1081) ``ts -> COP`` for a heat pump whose COP follows the outdoor
    temperature, else None (the packer then sees the demand exactly as
    before). The forecast at that hour; the reading now where the forecast
    has no row (read once, kept in ``t_now_cache``). Tonight's plan and
    tomorrow's preview both ask here. A module function, not a method: the
    plan runs unbound in tests against fakes that carry only what it reads,
    and a device without a curve must not need anything of ``coord``."""
    from .heat_cost import device_cop_at, device_has_cop_shape
    if not device_has_cop_shape(dev):
        return None

    def _at(ts: datetime) -> Any:
        t = coord._temperature_at(ts)
        if t is None:
            if not t_now_cache:
                t_now_cache.append(coord._outdoor_temperature_or_none())
            t = t_now_cache[0]
        return device_cop_at(dev, t)[0]
    return _at


def _plan_heat_cost(controller: Any, demands: list[Demand], allocations: tuple[Any, ...], ledger: list[Any], cop_fn: Callable[..., Any]) -> dict[str, Any]:
    """(#1081) Diagnose only: ``{device_id: rows}`` of what a kWh of heat
    costs per slot, for each device with a COP shape or the pre-heat tick,
    and whether the plan chose the slot. Nothing reads it back. A module
    function like ``_plan_cop_fn``: the plan runs against fakes. ``{}`` when
    no device qualifies, so the plan is then exactly what it was."""
    from .heat_cost_view import (REASON_GOAL, REASON_HEAT, REASON_LOAD,
                                 REASON_PREHEAT, build_heat_cost, chosen_slots)
    from .heat_cost import device_has_cop_shape
    by_id = {d.id: d for d in demands}
    entries = []
    for dev in (controller.get_devices_sorted() if controller else []):
        try:
            on = getattr(dev, "comfort_preheat_on", None)
            preheat = callable(on) and on() is True
            cop_at = cop_fn(dev)
            if not (device_has_cop_shape(dev) or preheat):
                continue
            did = dev.device_id
            mine = {f"load:{did}", f"comfort:{did}"}

            def _why(a: Any, s: Any, _by: dict[str, Any] = by_id, _pre: bool = preheat, _heat: bool = cop_at is not None) -> str:
                d = _by.get(a.demand_id)
                if d is not None and d.kind == "comfort":
                    return (REASON_PREHEAT if _pre and d.cheap_only_kwh > 0
                            and s.tariff_cheap else REASON_GOAL)
                return REASON_HEAT if _heat else REASON_LOAD
            chosen = chosen_slots(
                [a for a in allocations if a.demand_id in mine], ledger, _why)
            # (#1081) the price the packer used: the device's own tariff,
            # carried on its demands (load and comfort share it)
            own = next((d.tariff for d in demands
                        if d.id in mine and getattr(d, "tariff", None) is not None),
                       None)
            entries.append({"id": did, "cop_at": cop_at, "chosen": chosen,
                            "tariff": own})
        except Exception:  # noqa: BLE001 — a diagnose row never costs a plan
            continue
    return build_heat_cost(ledger, entries)


#: (#1375) seconds between two tries of the immediate store save that
#: moves an old battery flip (a disk that refuses is not asked every cycle)
_FLIP_STORE_RETRY_S = 300.0
#: (#1509) the shortest time between two writes for a plug-in or an unplug
LEVEL_WRITE_GAP_S = 60.0


def comfort_deadline(ask: dict[str, Any], night_end: datetime) -> Any:
    """(#1395) When a comfort ask is due: its own deadline, else the night's
    end — and a Keep at goal before the room reaches its too-cold limit
    (``limit_at``) when that comes first. Past the limit SEM heats at any
    price, so a goal packed into the night's cheapest hours after it was
    bought at the plain rate anyway."""
    deadline = ask.get("deadline") or night_end
    limit_at = ask.get("limit_at")
    try:
        if limit_at is not None and (deadline is None or limit_at < deadline):
            return limit_at
    except TypeError:   # a naive next to an aware time: keep the deadline
        pass
    return deadline

#: (#1523) Who makes SEM, as its device says it: the owner of the repository
#: the device's link points at.
SEM_MAKER = "traktore-org"


def failure_site(err: BaseException) -> str:
    """(#1523) Where ``err`` was raised: ``file.py:123 in function``.

    The innermost frame inside SEM, or the innermost frame of all. One log
    line then names the place without a traceback.
    """
    import os
    import traceback
    frames = traceback.extract_tb(err.__traceback__)
    if not frames:
        return "no traceback"
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    own = [f for f in frames if os.path.abspath(f.filename).startswith(package)]
    frame = (own or frames)[-1]
    name = os.path.relpath(frame.filename, package) if own else os.path.basename(
        frame.filename)
    return f"{name}:{frame.lineno} in {frame.name}"


class SEMCoordinator(DataUpdateCoordinator, EVControlMixin,
                     EnergyPlanAssemblyMixin, AnalyticsCycleMixin,
                     BatteryCycleMixin, ChargerCycleMixin):
    """Coordinator for Solar Energy Management.

    Orchestrates the flow:
    1. Read sensors (SensorReader)
    2. Calculate energy from power (EnergyCalculator)
    3. Calculate power/energy flows (FlowCalculator)
    4. Read the night lane, decide and actuate each charger (decide → actuate)
    5. Send notifications (NotificationManager)
    6. Persist data (SEMStorage)

    EV control is provided by EVControlMixin to keep this file
    focused on orchestration; the startup battery discharge restore is
    ``actuate_battery.restore_discharge_limit_on_startup`` (#624).
    """

    # set below or by the owner; named here for the type checker
    _pinned_repair_verdict: Any
    _temp_forecast_task: Any

    # #485 G5: the reload-skip snapshot is a property so arming it
    # automatically timestamps it. async_update_options only honors a
    # snapshot younger than its TTL — a lingering snapshot from the
    # last runtime tweak hours ago must not swallow a future listener
    # invocation (HA fires the listener for data/title-only entry
    # updates too, where options still equal the stale snapshot).
    @property
    def _skip_options_reload(self) -> Any | None:
        return getattr(self, "_skip_options_reload_value", None)

    @_skip_options_reload.setter
    def _skip_options_reload(self, value: Any) -> None:
        # NB: stdlib ``time`` is shadowed by this package's time.py
        # platform under pytest's path insertion — use dt_util.
        self._skip_options_reload_value = value
        self._skip_options_reload_armed_at = (
            dt_util.utcnow().timestamp() if value is not None else None
        )

    def _primary_charger_cfg(self) -> Dict[str, Any]:
        """Config dict of the fleet-primary charger (ev_chargers[0]).

        Single accessor for the ``(config.get("ev_chargers") or
        [{}])[0]`` idiom that was inlined at five call sites (#485 H1).
        """
        chargers = self.config.get("ev_chargers") or [{}]
        first = chargers[0]
        return first if isinstance(first, dict) else {}

    def _primary_hardware_max_a(self, cfg: Dict[str, Any]) -> Optional[float]:
        """The primary charger's real current ceiling, or None (#678).

        ``effective_max_current`` is the device's configured max clamped to
        its control number entity's own max — the same value the adapter
        clamps every command to (#536). Feeding it into the primary view
        keeps the strategy string and the actuator from disagreeing about
        what the hardware will accept.

        None when there is no device yet (early boot, observer mode): the
        view then falls back to the config chain, which is the pre-#678
        behaviour and never worse than it.
        """
        cid = cfg.get("id") or "ev_charger"
        dev = (getattr(self, "_ev_devices", None) or {}).get(cid)
        if dev is None:
            dev = getattr(self, "_ev_device", None)
        if dev is None:
            return None
        # (#1477) ``effective_max_current`` is a METHOD. Read as a value it
        # was a bound method, ``float()`` raised, and this returned None on
        # every real device since #678: the primary view never had the
        # control number's own max. Call it, as the adapters do (#536).
        val = getattr(dev, "effective_max_current", None)
        if callable(val):
            try:
                val = val()
            except Exception:  # noqa: BLE001 — a reader in the cycle: no
                # answer falls back to the configured max below, never raises
                val = None
        # Only a number is an answer (the adapters' rule): a test double's
        # return value is not.
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            val = None
        if val is None:
            val = getattr(dev, "max_current", None)
        try:
            out = float(val) if val is not None else None
        except (TypeError, ValueError):
            return None
        if out is None or not math.isfinite(out) or out <= 0:
            return None
        return out

    def _charge_stability_kwargs(self) -> Dict[str, Any]:
        """Stability-layer tunables for ``ChargeStability.filter``.

        All keys are the v1.7.1-beta.14 stability config keys — they
        survived the arch rewrite even while the code that read them
        was orphaned (#461), so existing installs keep their values.
        """
        from .charge_stability import (
            DEFAULT_DEEP_DEFICIT_GRACE_S,
            DEFAULT_DISABLE_DELAY_S,
            DEFAULT_ENABLE_DELAY_S,
            DEFAULT_MIN_CHANGE_AMPS,
            DEFAULT_MIN_CHANGE_INTERVAL_S,
            DEFAULT_RAMP_AMPS,
            DEFAULT_SMOOTH_WINDOW,
        )
        return {
            "enable_delay_s": self.config.get(
                "ev_enable_delay_seconds", DEFAULT_ENABLE_DELAY_S),
            "disable_delay_s": self.config.get(
                "ev_disable_delay_seconds", DEFAULT_DISABLE_DELAY_S),
            "smooth_window": self.config.get(
                "ev_surplus_smooth_window", DEFAULT_SMOOTH_WINDOW),
            "min_change_amps": self.config.get(
                "ev_min_change_amps", DEFAULT_MIN_CHANGE_AMPS),
            "min_change_interval_s": self.config.get(
                "ev_min_change_interval_sec", DEFAULT_MIN_CHANGE_INTERVAL_S),
            "ramp_amps": self.config.get(
                "ev_ramp_rate_amps", DEFAULT_RAMP_AMPS),
            "deep_deficit_grace_s": self.config.get(
                "ev_deep_deficit_grace_sec", DEFAULT_DEEP_DEFICIT_GRACE_S),
        }

    def primary_charger_id(self) -> str:
        """Canonical id of the fleet-primary charger (#485 H1).

        Mirrors registration's fallback (``ev_charger_<idx>`` for
        id-less entries, __init__.py): the strategy-display gate used
        a DIFFERENT fallback ("ev_charger"), so on an id-less first
        charger the equality never held and the fleet strategy sensor
        froze. The flat-key single-charger shape (no ev_chargers list)
        keeps the legacy "ev_charger" id.
        """
        chargers = self.config.get("ev_chargers") or []
        if not chargers or not isinstance(chargers[0], dict):
            return "ev_charger"
        return chargers[0].get("id") or "ev_charger_0"

    @staticmethod
    def _resolve_battery_cycles(hw_state: str | None, throughput_cycles: float | None) -> tuple[Any, ...]:
        """#593 — prefer a hardware lifetime-cycle reading over the throughput
        estimate. ``hw_state`` is the raw sensor state (str) or None;
        ``throughput_cycles`` is the estimate (or None if no capacity). Returns
        ``(cycles, health_score)`` or ``(None, None)`` if neither is available.
        A present-but-unparseable hw reading falls back to the estimate (never
        drops the value)."""
        hw = None
        if hw_state is not None and hw_state not in ("unknown", "unavailable"):
            try:
                hw = round(float(hw_state), 1)
            except (ValueError, TypeError):
                hw = None
        cycles = hw if hw is not None else throughput_cycles
        if cycles is None:
            return None, None
        # 0.02% degradation per cycle (typical Li-ion), capped at 30%.
        health = round(100 - min(30, cycles * 0.02), 1)
        return cycles, health

    def _stamp_decision_inputs(self, power: PowerReadings, charging_context: ChargingContext, energy: EnergyTotals | None = None) -> None:
        """(#1084) Hand the decision log this cycle's inputs once, before any
        actuator runs. Every read is guarded: a missing price or SOC is left
        out of the record, never a reason to lose the cycle."""
        log = getattr(getattr(self, "_surplus_controller", None),
                      "decision_log", None)
        if log is None:
            return
        inputs: Dict[str, Any] = {}
        try:
            calc = getattr(self, "_energy_calculator", None)
            inputs["import_price"] = getattr(calc, "_import_rate", None)
            inputs["export_rate"] = getattr(calc, "_export_rate", None)
            # (#812) the house rate is the noise floor a device's own price
            # curve is classified against (``DeviceTariffs.provider_for``)
            _dt = getattr(self._surplus_controller, "device_tariffs", None)
            if _dt is not None:
                _dt.house_rate = inputs["import_price"]
            provider = getattr(self, "_tariff_provider", None)
            if provider is not None and getattr(provider, "available", True):
                from .price_view import PriceView
                level = PriceView(provider).compared_level()
                inputs["price_level"] = getattr(level, "value", level)
            # DARK-SOC: record — a blink leaves the log row without a SOC
            if (not getattr(power, "battery_soc_unavailable", False)
                    and getattr(power, "battery_soc_known", True)):
                inputs["soc"] = getattr(power, "battery_soc", None)
            # (#1084) the Why? card shows the sun SEM decided on
            inputs["solar_w"] = getattr(power, "solar_power", None)
            # (#1331) two figures: the car's budget (charger rows) and the
            # spare sun (the rest) — last cycle's, refreshed once this
            # cycle's is computed (``set_input`` in the loads step)
            inputs["budget_w"] = getattr(charging_context, "available_power", None)
            inputs["surplus_w"] = getattr(self, "_loads_true_surplus_w", None)
            inputs["target_kwh"] = getattr(charging_context, "night_target_kwh", None)
        except Exception:  # noqa: BLE001 — the log never costs a cycle
            _LOGGER.debug("decision inputs incomplete", exc_info=True)
        log.set_inputs(inputs)
        # (#1472) when the car day rolled over and each charger's kWh to go,
        # so a start right after the Charge-by time says "New car day"
        try:
            calc = getattr(self, "_energy_calculator", None)
            rolled = calc.ev_last_reset() if calc is not None else None
            need = {}
            if rolled is not None and energy is not None:
                from .ev_night_targets import build_night_target_map
                need = build_night_target_map(self, energy) or {}
            log.set_car_day(rolled, need)
        except Exception:  # noqa: BLE001 — the log never costs a cycle
            _LOGGER.debug("car day not stamped", exc_info=True)
        # the batteries' seam knows only b1/b2: name them by their device
        log.set_names(self._battery_display_names(power))

    def _battery_display_names(self, power: PowerReadings) -> Dict[str, str]:
        """(#1084) ``{"battery:<id>": name}`` from the HA device behind each
        battery's power sensor (a user's own name first). Empty when there is
        no per-battery breakdown or no device; never raises."""
        names: Dict[str, str] = {}
        try:
            batteries = getattr(power, "batteries", None) or {}
            if not batteries:
                return names
            from homeassistant.helpers import device_registry as dr
            from homeassistant.helpers import entity_registry as er
            ent_reg = er.async_get(self.hass)
            dev_reg = dr.async_get(self.hass)
            for bid, bp in batteries.items():
                ent = ent_reg.async_get(str(getattr(bp, "name", "") or ""))
                dev = dev_reg.async_get(ent.device_id) if ent and ent.device_id else None
                name = (dev.name_by_user or dev.name) if dev else None
                if name:
                    names[f"battery:{bid}"] = str(name)
            # two units on one device: the id tells them apart
            seen: Dict[str, int] = {}
            for v in names.values():
                seen[v] = seen.get(v, 0) + 1
            names = {k: (f"{v} {k.split(':', 1)[1]}" if seen[v] > 1 else v)
                     for k, v in names.items()}
        except Exception:  # noqa: BLE001 — a name is never worth a cycle
            _LOGGER.debug("battery names unread", exc_info=True)
        return names

    @property
    def decision_log(self) -> Any | None:
        """(#1084) The decision log, owned by the surplus controller."""
        return getattr(getattr(self, "_surplus_controller", None),
                       "decision_log", None)

    @staticmethod
    def _resolve_fleet_charging_state(global_state: str, effective_states: dict[str, Any]) -> Any:
        """The published fleet ``charging_state`` (#596).

        The global state machine computes ``global_state`` BEFORE the
        per-charger loop refines each charger's terminal state
        (NIGHT_TARGET_REACHED / SOLAR_IDLE / …). For a **single-charger**
        install that refinement IS the truth, so the fleet state must adopt it
        — otherwise the fleet state (and the ``night_charging_status`` /
        ``solar_charging_status`` sensors derived from it) stays "…_active"
        after the charger has reached target (the PROD symptom in #596).

        **Multi- (or zero-) charger** keeps ``global_state``: chargers can
        disagree and per-charger states are exposed separately (#351 M4), so
        they cannot collapse to one fleet value. Notifications are unaffected —
        they dispatch from ``_effective_states_per_charger`` when populated.
        """
        if len(effective_states) == 1:
            (only_eff, _name), = effective_states.values()
            if only_eff is not None:
                return only_eff
        return global_state

    def __init__(self, hass: HomeAssistant, config: Dict[str, Any]) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.config = config
        self.config_entry: Optional[ConfigEntry] = None
        # #255: the duplicate GLOBAL EV settings entities were removed; per-charger is
        # canonical. Mirror the primary charger's values into the legacy global config
        # keys so the remaining global-context consumers (recommendations, notifications,
        # forecast, summaries) read fresh per-charger values — exact for single-charger,
        # primary charger as representative for multi.
        self._mirror_primary_charger_to_global()

        # Update interval
        update_interval = config.get("update_interval", DEFAULT_UPDATE_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_interval),
        )

        # Initialize time manager
        self.time_manager = TimeManager(hass, config)

        # Battery capacity: config value, auto-detected, or default
        self._detected_battery_capacity_kwh: Optional[float] = None

        # Initialize modules
        self._sensor_reader = SensorReader(hass, config)
        self._energy_calculator = EnergyCalculator(config, self.time_manager)
        self._flow_calculator = FlowCalculator()
        self._state_machine = ChargingStateMachine(hass, config, self.time_manager)
        # Primary charger — set by __init__.py (backward compat). A PROPERTY
        # since the #589 swap retirement: in-loop reads resolve to the active
        # PerChargerContext's device; this assignment routes to the _default
        # backing via the setter.
        self._ev_device = None
        # (#846) fire → check → adjust: what each command ACTUALLY bought.
        from .watts_per_amp import WattsPerAmpLearner
        self._wpa_learner = WattsPerAmpLearner()
        self._wpa_replay_report: Dict[str, Any] = {}
        self._wpa_replay_scheduled = False
        self._wpa_replay_unsub: Callable[[], None] | None
        self._wpa_replay_unsub = None
        # (#1083) stops the Simulation tab's day-tag backfill (day_tag_store)
        self._day_tag_backfill_cancel = None
        # (#1083) the Simulation tab's job: one run at a time, stopped on unload
        from .simulation_job import SimulationJob
        self._simulation_job = SimulationJob(hass, self)
        # (#967) True once Home Assistant has started. Every read of the
        # recorder waits for it: setup waits for the first update cycle, and
        # HA cancels a setup that overruns its start-up budget — the whole
        # integration then fails to load, which is what @alexmc1510 saw.
        self._recorder_seeds_ready = False
        self._ev_devices: Dict[str, Any] = {}  # All chargers keyed by charger_id (#112)
        # #589 Surface-A: these three are PROPERTIES backed by the current
        # PerChargerContext's durable state; the _default variants back them
        # out-of-loop (no active pcc). Kept as plain assignments so that the
        # swap-attrs-initialized lint (which walks AST assignments) still fires
        # on accidental re-introduction of uninitialized attributes.
        self._ev_last_change_time_default: Optional[Any] = None
        self._ev_charge_started_at_default: Optional[float] = None
        self._ev_enable_surplus_since_default: Optional[float] = None
        # Solar stability primary view — also migrated (#589 Surface-A).
        self._ev_last_set_amps_ts_default: Optional[float] = None
        # #589 Surface-A — durable per-charger state objects (replacing the
        # parallel _ev_*_per_charger dicts field-by-field). Held by the loop's
        # PerChargerContext by reference; the migrated _ev_* properties read/
        # write it, so a field can't leak between chargers.
        self._pcc_store: Dict[str, PerChargerState] = {}
        # Per-charger state dicts for multi-charger (#112)
        # All 7 scalar Surface-A fields are migrated to _pcc_store (#589):
        #   _ev_stalled_since, _ev_enable_surplus_since, _ev_charge_started_at,
        #   _ev_last_change_time, _ev_reenable_attempts, _ev_charge_refused,
        #   _ev_last_set_amps_ts.
        # Their _per_charger dicts are retired; they are now coordinator
        # PROPERTIES backed by the durable PerChargerState object.
        # _ev_budget_history + _ev_budget_history_per_charger were DELETED
        # (#589 swap retirement): their only consumer (the ev_control
        # median-budget helper) was removed with the obsolete stability knobs
        # in #536; the swap machinery had been carrying dead state since.
        # Surplus smoothing lives in surplus_controller (median-of-3
        # pre-filter) and sensor_reader._smooth_ev_power.
        self._daily_ev_per_charger: Dict[str, float] = {}  # Per-charger daily energy (#193)
        # (#829) last calendar day the status-retention purge ran
        self._retention_last_day: Optional[str] = None
        # Per-charger "EV day" boundary, keyed by charger id. Each charger's day
        # ends at its own ``Charge by`` deadline (#246) — NOT at sunrise — so the
        # counter doesn't wipe between hitting Min and the deadline (which on
        # short summer nights happened between sunrise ~05:30 and night_end
        # 07:00, causing SEM to re-fire night charging and double-bill the user).
        self._daily_ev_per_charger_date: Dict[str, str] = {}
        # (#1146) The same kWh by the calendar day, for the per-charger
        # daily-energy sensors: per charger id, the local date and the offset
        # that turns the EV-day bucket into today's kWh. The bucket above
        # rolls at the charger's Charge-by time (#280), which is right for
        # night-charging decisions and wrong for a "daily" row, which must
        # roll at midnight like the fleet's ``daily_ev``.
        self._daily_ev_per_charger_cal: Dict[str, Dict[str, Any]] = {}
        # Warn-once guards so per-cycle surfacing (#259) doesn't spam the log.
        self._tariff_rate_warned: bool = False
        self._tariff_pause_warned: bool = False  # #274/L1 one-time provider-error warn
        self._night_global_fallback_logged: set[str] = set()
        self._notification_manager = NotificationManager(hass, config)
        # (#1404) the manager ties each charger's notice to its own display
        self._notification_manager.charger_identities = self._charger_identities

        # Storage will be initialized with entry_id later
        self._storage: Optional[SEMStorage] = None
        # (#1085 Part B) one-off per-device overrides; restored from
        # storage on the first cycle, see ``_async_update_data``.
        self._plan_overrides: Dict[str, Any] = {}
        # (#1321) The battery ids of the last cycle: what plan_override may name.
        self._known_battery_ids: set[str] = set()
        self._battery_ids_read = False
        # (#1087) a charger's departure-calendar's next event, cached —
        # departure_for stays sync/hass-free; this is the only async
        # reader, throttled, mirrors tariff/calendar_provider.py's hook.
        self._ev_calendar_next: Dict[str, Optional[datetime]] = {}
        self._ev_calendar_summary: Dict[str, str] = {}
        self._ev_calendar_read_at: Dict[str, datetime] = {}

        # Energy Dashboard config
        self._energy_dashboard_config: Optional[EnergyDashboardConfig] = None
        # (#923) The Energy Dashboard as the install-modules oracle sees it:
        # the parsed config even when it is not "minimally configured", and
        # whether the question got an answer at all (#925 — unread ≠ no).
        self._ed_raw_config: Optional[EnergyDashboardConfig] = None
        self._ed_answered: bool = False
        # The verdict the platforms were built with — captured once in
        # async_setup_entry, after the Energy Dashboard read and before any
        # platform loads, so every platform gates on the SAME answer.
        self.setup_presence: Optional[Dict[Module, Presence]] = None
        # (#1499) The verdict a cycle acts on before setup has taken its own:
        # the first refresh runs before the platforms, and with no verdict
        # it ran the battery steps on a home without a battery. Formed each
        # cycle until ``_setup_verdict_taken``; ``presence_of`` reads it only
        # while ``setup_presence`` holds none.
        self.boot_presence: Optional[Dict[Module, Presence]] = None
        self._setup_verdict_taken: bool = False
        # (#1071) Which battery mode/reserve controls the platforms build —
        # () = the one global select/number, ("b1", "b2", …) = one per
        # battery. Captured in async_setup_entry before the first refresh;
        # ``_per_battery_config`` reads the store of the controls that exist.
        # None until captured.
        self.battery_control_slugs: Optional[tuple[Any, ...]] = None
        # Cold-start recovery (#274): re-derive ED power sensors each cycle while
        # they're unresolved (source integration registered after SEM), bounded.
        self._ed_resolve_pending: bool = False
        self._ed_resolve_attempts: int = 0

        # Layered-trace observability (2026-07-11, 1.7.5). Read-only per-cycle
        # ring buffer of the management→process→integration chain, dumped by
        # the diagnose service. Never affects a decision; never a recorder row.
        self._trace = TraceCollector(maxlen=30)
        # (#1084) cid → the reason of this cycle's decision, per charger
        self._strategy_per_charger: Dict[str, str] = {}
        # (#576) priority-walk inputs for the 3-layer trace, refreshed each
        # cycle in the surplus block (battery slot / reclaim / commanded).
        self._cycle_reclaim: dict[str, Any] = {}

        # Phase 0: Surplus controller (always-on) & forecast reader
        regulation_offset = config.get("regulation_offset", 50)
        self._surplus_controller = SurplusController(hass, regulation_offset=regulation_offset)
        # (#559 Phase 0) debounced surplus availability signal
        self._surplus_availability = SurplusAvailability()
        self._surplus_controller.max_export_w = config.get("max_export_power", 0)  # 0 = no limit
        self._forecast_reader = ForecastReader(
            hass,
            custom_entities=None,  # Was config.get("forecast_entities") — never set via UI
            # (#819) The user's chosen forecast integration, when several
            # are installed side by side. Unset/"auto" keeps the ladder.
            preferred_source=config.get("solar_forecast_source"),
        )
        self._forecast_tracker = ForecastTracker()
        # (#824) When each broken charger control entity was first seen,
        # and which ones already have a Repair filed. Keyed by
        # (charger_id, entity_id) so two chargers naming the same helper
        # cannot clear each other's issue.
        self._control_broken_since: dict[tuple[Any, ...], float] = {}
        self._control_repair_raised: set[tuple[Any, ...]] = set()
        self._forecast_tracker.set_hass(hass)

        # Phase 1: Tariff provider
        tariff_mode = config.get("tariff_mode", "static")
        # Price-responsive mode is automatic: enabled when using dynamic tariffs
        self._surplus_controller.price_responsive_mode = (tariff_mode == "dynamic")
        currency = hass.config.currency
        if tariff_mode == "dynamic":
            self._tariff_provider = DynamicTariffProvider(
                hass,
                price_entity=config.get("dynamic_tariff_entity") or config.get("price_entity"),
                forecast_entity=config.get("dynamic_forecast_entity"),
                feedin_entity=config.get("dynamic_feedin_entity"),
                export_rate=config.get("electricity_export_rate", 0.075),
                cheap_threshold=config.get("cheap_price_threshold", 0.15),
                expensive_threshold=config.get("expensive_price_threshold", 0.35),
                currency=currency,
                # #359: percentile is the new default for users on
                # Tibber/Octopus/Amber/Nordpool where today's range
                # determines what "cheap" means — the static 0.15/0.35
                # CHF cutoffs misclassified the whole day on dynamic
                # tariffs.
                classification_mode=config.get(
                    "tariff_classification_mode", "percentile",
                ),
                # Last-resort rate when the price entity is unavailable
                # and no cached curve covers "now". The user's configured
                # import rate beats the CHF-shaped 0.30 constant on
                # SEK/NOK/HUF installs.
                fallback_price=_cfg_rate(
                    config, "electricity_import_rate", default=0.30,
                ),
                # Grid import surcharge: explicit constant
                # per-kWh network fee added to every IMPORTED kWh for
                # dynamic tariffs. 0 disables it. Defaults to 0.0 so an
                # existing config without the key is unaffected.
                grid_import_surcharge=config.get("grid_import_surcharge", 0.0),
            )
        elif tariff_mode == "calendar":
            # (#994) Read it after all. No UI writes `tariff_schedule` today,
            # so this is usually still empty — but hardcoding {} meant the
            # provider could never be told otherwise, and an empty rule set
            # made it answer CHEAP unconditionally, forever, for every
            # install that chose this mode. The provider now refuses to
            # classify without a reachable HT rule; a YAML/storage-set
            # schedule is honoured instead of discarded.
            #
            # (#1040) The Tariff page now has the field this mode lacked:
            # `tariff_schedule_entity`, a HA Schedule helper whose blocks
            # are the peak hours. It wins over the hand-written nested key.
            #
            # (#1040) An unsaved rate is the one the card and the Tariff page
            # show. Calendar used its own 0.35/0.22, so the screen showed one
            # price and SEM charged at a spread nobody entered.
            schedule = config.get("tariff_schedule", {}) or {}
            peak, off_peak = _cfg_tariff_rates(config)
            self._tariff_provider = CalendarTariffProvider(
                hass,
                peak_rate=peak,
                off_peak_rate=off_peak,
                export_rate=config.get("electricity_export_rate", 0.075),
                rules=schedule.get("rules", []),
                default_tariff=schedule.get("default_tariff", "off_peak"),
                holiday_entity=schedule.get("holiday_entity"),
                schedule_entity=(config.get("tariff_schedule_entity")
                                 or schedule.get("schedule_entity")),
                currency=currency,
            )
        else:
            peak, off_peak = _cfg_tariff_rates(config)
            self._tariff_provider = StaticTariffProvider(
                peak_rate=peak,
                off_peak_rate=off_peak,
                export_rate=config.get("electricity_export_rate", 0.075),
                currency=currency,
            )
        # (#1077) What a kWh is worth — tax, VAT and markup on import, the
        # feed-in fee off export — for every mode alike. All fields 0 (the
        # default) leaves every price exactly as it was.
        self._tariff_provider.value_settings = value_settings_from_config(config)

        # Phase 5: PV performance analyzer
        self._pv_analyzer = PVPerformanceAnalyzer(
            hass,
            system_size_kwp=config.get("system_size_kwp", 10.0),
            inverter_max_power_w=10000.0,  # Was config.get — never set via UI
            system_install_date=None,  # Was config.get — never set via UI
        )

        # Phase 6: Energy assistant
        self._energy_assistant = EnergyAssistant(hass)


        # Phase 8: Consumption/solar predictor (#3)
        self._predictor = ConsumptionPredictor()

        # Phase 9: Battery charge scheduler (#6). (#624) The scheduler is a
        # pure planner — actuation goes through the battery pipeline's
        # BatteryControlAdapter, so no standalone charge adapter exists.
        from .battery_charge_scheduler import BatteryChargeScheduler, SchedulerConfig
        self._battery_scheduler_config = SchedulerConfig.from_config(config)
        self._battery_charge_scheduler = BatteryChargeScheduler(
            hass, self._battery_scheduler_config,
        )

        # EV Intelligence: taper detection, virtual SOC, charge skip (#106)
        # #589 Surface-B retirement: the primary detector is now COMPUTED by the
        # _ev_taper_detector property (below) instead of swapped in each cycle.
        # This default backs the property before the per-charger detectors exist
        # (first-update restore) and for a bare single-charger install.
        # (#1127) charger_id=None: the primary's car (ev_chargers[0]).
        self._ev_taper_detector_default = EVTaperDetector(config, charger_id=None)  # Primary fallback
        self._ev_taper_detectors: Dict[str, EVTaperDetector] = {}  # Per-charger (#112)
        self._last_taper_per_charger: Dict[str, Any] = {}  # each charger's last taper result
        # (P3, 13.08) The energy plan tick holds off until the device
        # runtime restore has run — a cold-world demand signature must not
        # invalidate a warm restored stamp. Flipped in
        # ``_restore_device_runtimes`` (called unconditionally at setup and
        # re-invoked by the registry's rediscovery hook).
        self._runtimes_restored: bool = False

        # Calculation integrity checker (runs every cycle)
        self._health_check = HealthCheck()

        # Hourly activity tracker for schedule card (#63)
        self._today_surplus_hours: list[Any] = [False] * 24
        self._today_ev_hours: list[Any] = [False] * 24
        # Initialize to today: the arrays above start empty, so there is
        # nothing for a rollover to clear on the day of a restart.
        self._tracker_date = dt_util.now().date()
        # (#645) The virtual-SOC daily decay has its OWN date, restored from
        # storage in the first refresh. It used to ride on ``_tracker_date``,
        # which is re-initialised to today on every restart — so a restart
        # that spanned midnight silently skipped the decay for the day that
        # just ended. None until restore; see ``_run_due_daily_decay``.
        self._last_decay_date: date | None
        self._last_decay_date = None

        # Per-cycle caches (initialized here, populated in _async_update_data)
        self._cycle_forecast: ForecastData | None
        self._cycle_forecast = None
        # (#1021) the operator's relay this cycle; INERT until first read
        from .shed_signal import INERT as _SHED_INERT
        self._shed_signal = _SHED_INERT
        self._shed_signal_since: str | None
        self._shed_signal_since = None
        self._cycle_vehicle_soc: Optional[float] = None
        # (#657) The cycle's canonical EVBudget. ``_build_charging_context``
        # sets it on every cycle before ``SEMData`` is built, so this default
        # is never read on a healthy path — it exists so the ordering contract
        # is explicit rather than "it will exist by then", and so a future
        # early-return between the two can't turn into an AttributeError.
        self._cycle_ev_budget = None  # type: ignore[assignment]  # set every cycle before anybody reads it
        # Night charge plan for the (primary) charger this cycle (#246/#247)
        self._cycle_night_plan = None
        # Per-charger night plans for surfacing + the "unreachable deadline" notify
        # (notification dedup itself lives in NotificationManager._notified_flags)
        self._night_plan_per_charger: dict[str, Any]
        self._night_plan_per_charger = {}
        # Surplus-mode enable/disable delay timers (#461 flapping) — the
        # Hysteresis stability filter between decide() and actuate().
        from .charge_stability import ChargeStability
        self._charge_stability = ChargeStability()
        # Shared night peak budget (#274/H1): watts committed to higher-priority
        # chargers so far this cycle. Reset before the per-charger loop; each
        # charger's peak-managed sizing subtracts it so the fleet stays under peak.
        self._night_committed_w = 0.0
        # Tariff wait↔charge hysteresis (#274/M4): {cid: (should_wait, ts)} of the
        # last effective decision, so price hovering at the cheap boundary doesn't
        # stop/start the charger every cycle.
        self._tariff_decision_per_charger: dict[str, Any]
        self._tariff_decision_per_charger = {}
        # v1.6.9: per-charger effective state captured during the
        # multi-charger loop so ``_send_notifications`` can dispatch
        # ``notify_state_change`` per charger with its own
        # ``charger_id`` and flap-suppression key. Cleared at the top of
        # each loop pass; empty in single-charger setups (notification
        # falls back to the fleet-level call).
        # Shape: ``{cid: (effective_state, charger_name)}``. v1.6.14:
        # populated by ``PerChargerContext.__exit__`` (not by the loop
        # body directly) — pcc owns the write path now.
        self._effective_states_per_charger: Dict[str, tuple[Any, ...]] = {}
        # (#1404) Beside it, each charger's decided ``(amps, watts)`` this
        # cycle, written by the same ``PerChargerContext.__exit__``. The
        # charger notice reads it instead of the fleet budget current.
        self._offers_per_charger: Dict[str, tuple[Any, ...]] = {}

        # v1.6.14: short-lived pointer to the currently active
        # ``PerChargerContext`` so ``ev_control._this_charger_power``
        # can serve the cached value computed once at ``__enter__``
        # instead of re-reading the HA state every call. Set in
        # ``PerChargerContext.__enter__`` / cleared in ``__exit__``.
        # ``None`` outside any per-charger iteration.
        self._current_pcc: Any
        self._current_pcc = None

        # _current_charger_budget was DELETED (#589 swap retirement) and
        # ``pcc.budget_w``, which it mirrored, followed it in #651 — that
        # whole distribution had no reader at either end. The per-charger
        # solar share is ``fleet.solar_committed_w``, threaded into each
        # charger's view from the previous charger's actual decision.

        # EV stall detection for self-healing.
        # #589 Surface-A: ALL of these are PROPERTIES backed by the current
        # PerChargerContext's durable state (self._current_pcc.state) so they
        # can't leak between chargers. The _default variants back them when
        # there is no active PerChargerContext (out-of-loop / single-charger).
        self._ev_stalled_since_default: Optional[float] = None
        # False-stall guard: consecutive failed re-enables + "car full" latch (#243)
        self._ev_reenable_attempts_default: int = 0
        self._ev_charge_refused_default: bool = False
        # Highest commanded amps across all chargers in the most recent
        # decide() cycle. Gates the fleet-level "0W means full" stall
        # path so it can't fire when SEM itself decided not to charge
        # (e.g. solar_only with surplus below the 3-phase 6 A floor —
        # the stall detector would otherwise falsely anchor SOC at 100 %).
        self._last_commanded_amps_fleet: int = 0
        # (#1011) this cycle's DECIDED offer per charger — set even when the
        # actuation is withheld (observer mode), unlike the actual setpoint.
        # Keys the per-charger declined-start check: "SEM wanted to charge
        # THIS charger and the car drew nothing."
        self._last_commanded_amps_per_charger: Dict[str, int] = {}
        # (#638) Measured watts-per-amp EMA per charger. Nameplate
        # (phases × voltage) overstates cars that don't pull every phase to
        # the rail — PROD's Zoe draws ~485 W/A at 10 A against a 690 W/A
        # nameplate — and the night packer modelling the EV floor at
        # nameplate concluded 6.9 kW can never fit under a 6.0 kW peak,
        # yielding a demand the reactive layer then charged anyway (first
        # armed night). Learned only while the charger is actually drawing;
        # consumers fall back to nameplate when empty.
        self._ev_wpa_ema: Dict[str, float] = {}

        # Session cost tracking (primary charger + per-charger dict)
        self._session_data = SessionData()
        # (#753) the warm-up reference: a 'disconnect' in the first two
        # minutes after boot is the sensor stack loading, not the car.
        import time as _time
        self._boot_monotonic = _time.monotonic()
        # (#1503) True while the battery plan in force was made with no
        # solar forecast: it is made again as soon as one arrives.
        self._plan_made_without_forecast = False
        # (#1503) True when a path owed the energy plan a rebuild while the
        # forecast loaded: the plan tick makes it once the forecast reads.
        self._replan_after_forecast = False
        # (#1538) per charger: the wait after a start (``restart_hold``), and
        # what the store said about its session before the start
        self._restart_holds: Dict[str, Any] = {}
        self._chargers_before_start: Dict[str, Dict[str, Any]] = {}
        self._session_data_per_charger: Dict[str, SessionData] = {}
        self._last_ev_connected = False
        self._last_ev_connected_per_charger: Dict[str, bool] = {}
        # (#1011) per-charger "0 W while connected and offered" counter, so a
        # declined start is recorded on THIS charger's detector — the one the
        # per-charger card and sensor read.
        self._decline_stall_count: Dict[str, int] = {}
        # (#638) the plug debounce's own state — see
        # ``_confirm_ev_connection``. Keyed by charger id; ``""`` is the
        # flat/legacy fleet sensor.
        self._ev_conn_confirmed: Dict[str, bool] = {}
        self._ev_conn_streak: Dict[str, int] = {}
        # #708 — {charger_id: (last usable vehicle-SOC reading, the instant
        # it was taken)}. An unavailable entity rewrites its own
        # ``last_changed``, so the live state cannot date the reading it no
        # longer holds; this remembers it. In-memory only — after a restart
        # SEM honestly reports "unknown" until the sensor answers again.
        self._soc_last_seen: Dict[str, tuple[Any, ...]] = {}

        # Battery session tracking
        self._battery_session = BatterySessionData()
        self._battery_session_idle_count = 0
        # #405 — direction-change hysteresis counter. Counts cycles
        # spent in the opposite direction of the active session;
        # session only ends when this reaches OPPOSITE_CYCLES_TO_FLIP.
        self._battery_session_opposite_count = 0

        # (#440) the per-charger night-skip safety counter latch was
        # removed alongside the skip-decision wiring — charge mode is
        # the sole authority on whether to charge at night now.

        # Zone-transition debounce: holds the last stable SOC zone and the
        # candidate zone being observed. A new zone is only applied after it
        # is seen for N consecutive cycles (zone_debounce_cycles, default 2).
        # Prevents Charging→Idle→Charging flapping when a user nudges a zone
        # threshold (e.g., Priority SOC 50→51%) or SOC oscillates near a
        # boundary. Tracks last-seen thresholds so a deliberate config change
        # also resets the candidate counter rather than amplifying the blip.
        self._stable_zone: Optional[int] = None
        self._pending_zone: Optional[int] = None
        self._pending_zone_count: int = 0
        self._last_zone_thresholds: Optional[tuple[Any, ...]] = None

        # Initialize data with defaults
        self.data = self._get_initial_data()

        # Battery discharge protection state
        self._last_discharge_limit: Optional[float] = None

        # (#638) energy plan shadow state: the night it has been stamped
        # for, the plan itself, and when the battery fleet first came up
        # short (see _SHADOW_PARTIAL_GRACE_S).
        self._shadow_plan_date = None
        self._energy_plan_shadow: Optional[Dict[str, Any]] = None
        # (#1411) per charger: the stamped plan's own dark and strong-sun
        # hours, the live thin-sun rule's reference (``thin_sun.ThinSunRefs``)
        self._thin_sun_refs: Dict[str, Any] = {}
        # (#1411) per charger: when its running thin-sun session started
        self._thin_sun_sessions: Dict[str, Any] = {}
        self._shadow_partial_since: datetime | None
        self._shadow_partial_since = None
        # (#638 G4) actuation opt-in — the plan's blocks feed the existing
        # night signals only while this is True. Seeded from the persisted
        # option, then driven live by ``switch.sem_energy_plan_actuation``
        # (same persistence pattern as observer/vacation mode). Default ON
        # since the one-gate build (C8): the private cheap-window selectors
        # are retired, so with actuation off a solar_plus_cheap install
        # would have NO cheap-window timing at all — default-off would be
        # a silent feature regression. The switch is the kill-switch.
        self._energy_plan_actuation = config.get("energy_plan_actuation", True)
        # (#638 G4) EV connection signature at stamp time — a plug/unplug
        # during the night re-derives the plan (the doc's replan trigger).
        self._plan_ev_conn_sig: tuple[Any, ...] | None
        self._plan_ev_conn_sig = None
        # (#1570) the last "no battery can sell" answer (plan_no_sale)
        self._plan_no_sale_seen: bool | None = None

        # Observer mode: read-only monitoring, no hardware control
        self._observer_mode = config.get("observer_mode", False)

        # (#1079) Devices another party steers: who, since when, and whether
        # SEM yields. Every device defaults to mode "none" = no change.
        self._external_control = ExternalControlBook()

        # Vacation mode (#594): suppress comfort heating (heat pump boost +
        # hot water solar target) while away. Two activation sources OR'd
        # per cycle: SEM's own ``switch.sem_vacation_mode`` (pushed onto
        # ``_vacation_switch_on`` by the switch entity, backstopped from the
        # entity state each cycle) and the optional external
        # ``vacation_mode_entity`` config key (binary_sensor / input_boolean
        # / switch / calendar — active while its state is ``on``).
        self._vacation_switch_on = config.get("vacation_mode", False)
        self._vacation_active = False
        # (#1025) the one battery boost, in memory only — a restart ends it
        self._battery_boost: BatteryBoost | None
        self._battery_boost = None
        self._battery_boost_ended: Optional[Dict[str, Any]] = None
        # (#1131) per mode control: (mode, cycles in a row its job read done)
        self._manual_done_streaks: Dict[Any, Any] = {}

        # Tracking flags
        self._initial_update_done = False
        # #589 3a — warn-once-per-episode flag for enrichment-tail degradation.
        self._enrich_degraded = False
        self._load_manager = None  # Load management coordinator (external)
        self._shed_orphans: OrphanRecovery | None
        self._shed_orphans = None  # (#896) restore-only helper while LM is off
        self._device_registry = None  # UnifiedDeviceRegistry (set by __init__.py)

        if self._observer_mode:
            _LOGGER.info("Observer mode: hardware control disabled")
        _LOGGER.info("SEM Coordinator initialized with %ss update interval", update_interval)

    def _mirror_primary_charger_to_global(self) -> None:
        """Mirror the primary charger's per-charger EV settings into the legacy global
        config keys (#255).

        The duplicate global EV setting entities were removed — per-charger is canonical.
        A few global-context consumers (recommendations, notifications, forecast,
        summaries) still read the legacy global keys; this keeps those reads fresh from
        the primary charger so a single-charger setup is exact and multi-charger uses the
        primary as a representative. The per-charger control loop reads per-charger config
        directly and is unaffected.
        """
        chargers = self.config.get("ev_chargers") or []
        if not chargers or not isinstance(chargers[0], dict):
            return
        pc = chargers[0]
        # (#1539) Not ``daily_ev_target`` and ``ev_target_type``: the flat key
        # is the default of every charger that set none of its own, and the
        # screen shows it. Overwritten here, a second charger showing "At
        # least 10 kWh" was charged to the first one's 40, or to the first
        # one's %. Who wants the first charger's asks ``at_least_kwh``.
        for key in (
            "daily_ev_target_max",
            "ev_target_soc", "ev_target_soc_max",
            "ev_min_current",
            "ev_kwh_per_100km",
            # ``ev_charging_mode`` removed in #277 Phase C — the v6→v7
            # migration drops the field; there's nothing to mirror.
            "ev_phases",
            "ev_target_time",  # #246 charge-by deadline
        ):
            if pc.get(key) is not None:
                self.config[key] = pc[key]

    @staticmethod
    def _apply_per_charger_off_override(global_state: str, per_mode: str) -> str:
        """Per-charger override of the global solar charging state (v1.6.3 hotfix).

        The global ``charging_state`` is derived from the primary
        charger's config only. Two correctness gaps in the multi-charger
        loop need to be closed:

        1. **This charger is off**: force ``SOLAR_IDLE`` so the actuator's
           TERMINAL branch calls ``stop_session()`` regardless of what
           the primary charger is doing. Without this, charger[1]=off
           would never be stopped.
        2. **Primary is off but this charger isn't**: don't propagate
           the primary's terminate. Fall back to ``SOLAR_CHARGING_ALLOWED``
           (warm-waiting) so this charger keeps participating in surplus
           distribution.

        Pure function — no side effects, no coordinator state read.
        Directly unit-testable.
        """
        if per_mode == "off":
            return ChargingState.SOLAR_IDLE
        if global_state == ChargingState.SOLAR_IDLE:
            return ChargingState.SOLAR_CHARGING_ALLOWED
        return global_state

    def _effective_charge_mode_for(self, charger_cfg: dict[str, Any]) -> str:
        """Resolve the user-intent Charge mode for one charger (#277).

        Phase A introduced this as the read-point Phase B switched
        authority on. Phase C wires it into the strategy machine
        directly + makes ``_tariff_optimized_for`` mode-driven, so
        ``charge_mode`` is now the only intent input anywhere.

        Delegates to the shared free function so ``ChargingStateMachine``
        (which is a separate class, not a coordinator mixin) can use
        the same resolver — one source of truth.

        Returns one of ``EV_CHARGE_MODES`` keys; never raises.
        Defensive against test stubs that build a coordinator via
        ``__new__`` without ``hass`` — the free function ignores
        ``hass`` post-Phase-C anyway.
        """
        from ..consts.ev_charge_modes import effective_charge_mode_for
        return effective_charge_mode_for(
            cast(Any, getattr(self, "hass", None)),
            getattr(self, "config", {}) or {},
            charger_cfg,
        )

    def _published_review(self) -> Any:
        """(#1053) Last night's review as the card gets it: each row with
        the name the user gave, looked up now (a device found after the
        boot still gets its name). The stored review is not changed."""
        ctrl = getattr(self, "_surplus_controller", None)
        return labelled_review(
            getattr(self, "_demand_review", None),
            lambda did: demand_label(self.config, ctrl, did))

    def _device_run_rows(self, now: datetime, peak_t: Any) -> "List[Dict[str, Any]]":
        """(#576) Project each surplus device's run window for Today's Plan.

        MVP: a SURPLUS-mode device that hasn't met its daily goal is expected
        to run around the solar peak (when spare solar is most likely); a
        device that HAS met its goal shows a 'done' row at ``now``. EV and
        battery have their own rows. Coarse-but-honest — a precise per-device
        forecast simulation is a future refinement. Best-effort: never raises
        (the caller's cycle must not break on a plan detail).
        """
        rows: "List[Dict[str, Any]]" = []
        sc = getattr(self, "_surplus_controller", None)
        if sc is None:
            return rows
        # Resolve the solar peak to a datetime today (reuse compose's formats).
        # (#688) ``datetime`` was never imported in this module — only ``date``
        # and ``timedelta`` are — so the ISO branch below raised NameError,
        # which the ``except (ValueError, TypeError)`` does NOT catch, breaking
        # the docstring's "never raises". Normally ``peak_time_today`` arrives
        # as "HH:MM" (forecast_reader reformats it) and takes the other branch,
        # which is why this stayed hidden; the raw-passthrough fallback there
        # can still hand us an ISO string.
        from datetime import datetime as _dt
        anchor = None
        if peak_t is not None:
            try:
                s = str(peak_t)
                if "T" in s:
                    anchor = _dt.fromisoformat(s.replace("Z", "+00:00"))
                    if anchor.tzinfo and now.tzinfo:
                        anchor = anchor.astimezone(now.tzinfo)
                elif ":" in s:
                    h, m = s.split(":")[:2]
                    anchor = now.replace(hour=int(h), minute=int(m),
                                         second=0, microsecond=0)
            except (ValueError, TypeError):
                anchor = None
        try:
            from ..devices.base import DeviceControlMode
            for dev in sc.get_devices_sorted():
                if getattr(dev, "is_ev", False):
                    continue  # EV has its own rows
                if getattr(dev, "control_mode", None) != DeviceControlMode.SURPLUS:
                    continue  # only proactively-run devices
                # (#688) The floor is NOT the end of the day — past it a load
                # keeps riding free surplus up to the Max cap. "Done" must
                # mean SEM won't run it again today, so it needs the cap /
                # stop-condition, or a floor that's met with the load already
                # off. A load still running shows as running (at ``now``),
                # not as done — otherwise Today's Plan says "done" about a
                # device the user can hear working.
                active = bool(getattr(dev, "is_active", False))
                done = (bool(getattr(dev, "daily_max_runtime_reached", False))
                        or bool(getattr(dev, "stop_condition_met", False))
                        or (bool(getattr(dev, "daily_targets_met", False))
                            and not active))
                when = now if (done or active) else anchor
                if when is None or when < now:
                    when = now if (done or active) else None
                if when is None:
                    continue
                rows.append({"name": getattr(dev, "name", ""), "when": when,
                             "done": done})
        except Exception:  # pragma: no cover - never break the cycle
            return rows
        return rows

    def _ev_priority_for(self, cid: str) -> int:
        """(#576) This charger's authoritative list slot for decide()'s reclaim
        gate — a drag override wins IMMEDIATELY (read straight from the priority
        store), else the charger's config-seeded priority. Reading the store
        directly (not the cached ``dev.priority``, refreshed only on config
        events) means a drag takes effect next cycle, not after the next config
        change (ruflo review HIGH)."""
        dev = (self._ev_devices or {}).get(cid)
        seed = int(getattr(dev, "priority", 3) or 3)
        reg = getattr(self, "_device_registry", None)
        return reg.priority_for(cid, seed=seed) if reg is not None else seed

    def _attach_charger_priorities(self, power: PowerReadings) -> None:
        """Give the per-charger flow split each charger's priority, the one
        ``_ev_priority_for`` already answers for the reclaim gate. Without it
        the split fell back to charger-id order (a ruflo review, 03.12.2026:
        the field was only ever set by test fakes)."""
        per = getattr(power, "ev_power_per_charger", None) or {}
        if not per:
            return
        power.ev_priority_per_charger = {
            cid: SEMCoordinator._ev_priority_for(self, cid) for cid in per
        }

    def _ev_watts_per_amp(self, cid: str, cfg: dict[str, Any], power: PowerReadings | None = None) -> float:
        """(#638) This charger's real watts-per-amp: measured when known,
        nameplate otherwise.

        Nameplate (``phases × voltage``) is an upper bound, not a draw — a
        Zoe at 10 A pulls ~4.85 kW against a 6.9 kW nameplate. The night
        packer sizing the EV floor from nameplate declared it unplaceable
        under the peak on the first armed night while the car charged
        happily below the threshold.

        The sample is ``this charger's draw / commanded amps``, folded into
        a per-charger EMA while genuinely charging. SINGLE-charger installs
        only for the live sample: the fleet ``power.ev_power`` equals this
        charger's draw iff there is exactly one — on multi-charger installs
        we return the memo or nameplate rather than commit the fleet-read
        class bug (docs/MULTI_CHARGER.md).
        """
        # (#1412) on the phases the grid charge will run on: the night plan
        # sizes the car by this, and a charger that changes phases has no
        # one nameplate
        plan_phases = self._plan_phases_for(cid, cfg)
        nameplate = (float(plan_phases or cfg.get("ev_phases") or 3)
                     * float(cfg.get("ev_voltage") or 230))
        chargers = self.config.get("ev_chargers") or []
        if power is not None and len(chargers) == 1:
            amps = int(getattr(self, "_last_commanded_amps_fleet", 0) or 0)
            watts = float(getattr(power, "ev_power", 0.0) or 0.0)
            if amps >= 1 and watts > 400:
                sample = min(nameplate, max(100.0, watts / amps))
                prev = self._ev_wpa_ema.get(cid)
                self._ev_wpa_ema[cid] = (
                    sample if prev is None else 0.7 * prev + 0.3 * sample
                )
                # (#638 night 2) Mirror the learn into storage — the EMA
                # died at every restart, so a deploy minutes before the
                # night pack put the floor back at nameplate: 6.9 kW, no
                # slot under the peak, yield, and the reactive layer
                # charged a car the plan should have governed. Mirrored
                # on LEARN only; reads run several times per cycle.
                _st = getattr(self, "_storage", None)
                if _st is not None:
                    _st.set_ev_wpa_state(dict(self._ev_wpa_ema))
        # (#846) the per-setpoint table first, at this charger's max amps —
        # the setpoint the packer and the deadline floor size by. Then the
        # #716 EMA this accessor used to be, then nameplate.
        learner = getattr(self, "_wpa_learner", None)
        phases, _ok = self._wpa_phases_for(cid, cfg)
        if plan_phases:
            phases = plan_phases
        if learner is not None and phases:
            max_a = int(cfg.get("ev_max_current") or DEFAULT_MAX_CHARGING_CURRENT)
            if learner.watts_per_amp(cid, phases, max_a) is not None:
                return cast(float, learner.watts_for_amps(
                    cid, phases, max_a, phases * float(cfg.get("ev_voltage") or 230)) / max_a)
        learned = self._ev_wpa_ema.get(cid)
        if not learned:
            return nameplate
        # (#1412) on a charger that changed phases, never more than the
        # nameplate of the phases it runs on: an average learned on three
        # phases is no draw on one. Other chargers read as before.
        if plan_phases:
            return min(float(learned), nameplate)
        return float(learned)

    def request_replan(self) -> None:
        """(#638) The explicit re-plan action: the next cycle discards
        the current stamp and re-plans with cause 'manual'."""
        self._manual_replan_requested = True

    def _restore_energy_plan(self, state: Any) -> None:
        """(#638) Re-seat tonight's stamped plan after a reboot.

        The plan is STATE the actuation steers by — 'why would a reboot
        destroy the planning, it has to survive' (00:20 on
        2026-08-09, the Aug-5 follow-up note made acute). Restores
        the stash, the period key and the demand signature so the tick
        sees the same night and does not silently reshuffle it; the
        ask-change trigger still works because the signature is
        restored TUPLE-SHAPED — a JSON round-trip turns tuples into
        lists, and an unequal shape would re-plan immediately, defeating
        the persistence. Anything malformed restores nothing (the #563
        per-entry rule: fall back to re-plan-on-boot, never corrupt).
        """
        try:
            if not isinstance(state, dict):
                return
            plan = state.get("plan")
            period_s = state.get("period")
            if not isinstance(plan, dict) or not plan.get("computed_at"):
                return
            from datetime import date as _date
            period = _date.fromisoformat(str(period_s))

            def _tuples(v: Any) -> Any:
                if isinstance(v, list):
                    return tuple(_tuples(x) for x in v)
                return v

            self._energy_plan_shadow = plan
            self._shadow_plan_date = period
            self._plan_ev_conn_sig = _tuples(state.get("sig"))
            # (#1538) the hours the live day rule compares against: without
            # them a restored plan's grid block could not drive the car
            from .thin_sun import refs_from_store
            self._thin_sun_refs = refs_from_store(state.get("day_refs")) or {}
            # (#638 C4c) re-seat the scheduler's SCHEDULED verdict so the
            # restored night's battery block can actuate before the next
            # evaluation window re-derives the WHAT.
            _bcs = getattr(self, "_battery_charge_scheduler", None)
            if _bcs is not None:
                from .battery_charge_scheduler import restore_battery_verdict
                restore_battery_verdict(_bcs, state.get("battery_verdict"))
            _LOGGER.info(
                "ENERGY-PLAN (#638): restored the stamped plan for "
                "period %s (computed %s) — the reboot does not reshuffle "
                "the night", period, str(plan.get("computed_at"))[:19],
            )
        except Exception:  # noqa: BLE001 — a bad stash is a re-plan, not a crash
            _LOGGER.debug("energy plan restore skipped", exc_info=True)

    def _restore_scheduler_night(self, state: Any) -> None:
        """(#1575 r2, class 222) Put back the battery plan's night at boot:
        the level the night is counted from, the charge job and the verdict
        in force, as saved in this window (``BatteryChargeScheduler.
        restore_night_state``). Without it a restart mid-night took the
        level the first charge had reached as the night's start, counted
        the whole need again, and the stash's older verdict opened a charge
        that had ended. Runs after ``_restore_energy_plan``."""
        from .battery_charge_scheduler import BatteryChargeScheduler as _BCS
        scheduler = getattr(self, "_battery_charge_scheduler", None)
        if not isinstance(scheduler, _BCS):
            return
        try:
            now = dt_util.now()
            if scheduler.restore_night_state(state, now):
                _LOGGER.info(
                    "Battery scheduler: restored tonight's plan state "
                    "(counted from %s %%, charge %s) (#1575)",
                    scheduler._window_anchor_soc,
                    "open" if scheduler._job_window is not None else "none")
            self._scheduler_night_saved = scheduler.night_state(now)
        except Exception:  # noqa: BLE001 — a bad record plans afresh, never a crash
            _LOGGER.debug("battery scheduler state restore skipped",
                          exc_info=True)

    def _persist_scheduler_night(self) -> None:
        """(#1575 r2, class 222) Keep the battery plan's night in the store
        whenever it changes (``BatteryChargeScheduler.night_state``). The
        cycle's own write takes it within five minutes; a new anchor, a job
        opened or ended, or another verdict is written at once, so even an
        unclean restart right after finds it."""
        from .battery_charge_scheduler import BatteryChargeScheduler as _BCS
        scheduler = getattr(self, "_battery_charge_scheduler", None)
        storage = getattr(self, "_storage", None)
        if not isinstance(scheduler, _BCS) or storage is None:
            return
        try:
            state = scheduler.night_state(dt_util.now())
        except Exception:  # noqa: BLE001 — nothing to save this cycle
            return
        last = vars(self).get("_scheduler_night_saved")
        if state == last:
            return
        self._scheduler_night_saved = state
        try:
            storage.set_battery_scheduler_state(state)
        except Exception:  # noqa: BLE001 — saved with the next change
            return
        if _scheduler_night_facts(state) == _scheduler_night_facts(last):
            return
        hass = getattr(self, "hass", None)
        try:
            hass.async_create_task(storage.async_save_energy_now())  # type: ignore[union-attr]  # a None raises and is caught below
        except Exception:  # noqa: BLE001 — saved with the cycle's write
            pass

    def _restore_ev_wpa(self, state: dict[str, float]) -> None:
        """(#638 night 2) Seed the measured-W/A EMA from storage at boot.

        Per-entry repair (the #563 rule): a corrupt value is dropped
        alone, the rest restore. The bounds mirror the learn-time clamp —
        100 W/A is the accessor's own floor, 2000 comfortably covers any
        phases × voltage nameplate while rejecting the nonsense that
        would re-poison the pack this restore exists to protect.
        """
        for cid, val in (state or {}).items():
            try:
                wpa = float(val)
            except (TypeError, ValueError):
                continue
            if 100.0 <= wpa <= 2000.0:
                self._ev_wpa_ema[str(cid)] = wpa

    def _charger_priority_rows(self) -> "List[Dict[str, Any]]":
        """(#576 P2.1) Priority-list rows for every configured EV charger,
        keyed by CONTROL id, for the device registry.

        The registry emits these (suppressing the ED ``is_ev`` naming guess)
        so a charger's list position is its single authoritative priority —
        the same id the drag store and the reclaim gate use. Live power is
        best-effort from the charger's power sensor; the priority itself
        comes from ``dev.priority`` (already resolved from
        the drag store this cycle).
        """
        rows: "List[Dict[str, Any]]" = []
        for cid, dev in (self._ev_devices or {}).items():
            # (#643) canonical read path (raw fallback inside normalizes
            # kW — this display read previously showed a kW charger as ~0 W).
            pw = (
                self._charger_power_w(cid, None, dev)
                if getattr(self, "hass", None) is not None else 0.0
            )
            ent = getattr(dev, "power_entity_id", None)  # metadata only
            ph = int(getattr(dev, "phases", 3) or 3)
            volt = float(getattr(dev, "voltage", 230) or 230)
            max_a = float(getattr(dev, "max_current", 32) or 32)
            min_a = float(getattr(dev, "min_current", 6) or 6)
            connected = False
            per = getattr(self, "_last_ev_connected_per_charger", None)
            if isinstance(per, dict):
                connected = bool(per.get(cid, False))
            # (#1048) A charger's phase is measured, not said: the held
            # belief from the W/A estimate (#804), else the nameplate. Three
            # phases are "3ph"; one is a line SEM cannot name.
            believed = (getattr(self, "_phase_believed", None) or {}).get(cid)
            n_phases = believed if believed in (1, 3) else ph
            rows.append({
                "id": cid,
                "name": getattr(dev, "name", cid),
                "priority_seed": int(getattr(dev, "priority", 3) or 3),
                "power_entity": ent,
                # (#748) the charger's OTHER declared entities, so the registry's
                # identity fold + data-layer reconcile recognise an ED row or a
                # discovered switch that names the charger's stop switch /
                # current number / status sensor — not only its power sensor.
                # #700's fold saw only power_entity and missed "Billaddare"
                # (keyed on the stop switch). Empty strings ("" defaults on the
                # status / offer sensors) normalize to None; the registry
                # filters falsy entries.
                "control_entity": getattr(dev, "entity_id", None) or None,
                "current_entity": getattr(dev, "current_entity_id", None) or None,
                "current_sensor_entity": getattr(dev, "current_sensor_entity_id", None) or None,
                "status_entity": getattr(dev, "charging_status_entity", None) or None,
                "start_stop_entity": getattr(dev, "start_stop_entity", None) or None,
                "charge_mode_entity": getattr(dev, "charge_mode_entity", None) or None,
                "service_entity": getattr(dev, "charger_service_entity_id", None) or None,
                "current_power_w": pw,
                "is_on": pw > 50.0,
                # min = the surplus threshold to start (the meaningful "rating");
                # max kept for the EV status card.
                "min_power_w": min_a * ph * volt,
                "max_power_w": max_a * ph * volt,
                "connected": connected,
                "phase": "3ph" if n_phases == 3 else "unknown",
                "phase_measured": believed in (1, 3),
            })
        return rows

    # ─────────────────────────────────────────────────────────────────
    # Mode-driven adapters — #277 Phase B
    #
    # Phase A introduced ``_effective_charge_mode_for`` as the single
    # read-point for user intent. Phase B routes EVERY consumer of the
    # legacy four-toggle state through that mode. The strategy machine,
    # the night state machine, the EV-control loop, the dashboard sensor
    # — all derive their effective state from the per-charger mode, no
    # longer from individual switch reads.
    #
    # The mapping (see ``consts/ev_charge_modes.py`` for the source-of-
    # truth constants):
    #   solar_only        → no night, no tariff, smart N/A, mode≈auto
    #   solar_plus_cheap  → night ON, tariff ON, smart ON, mode≈auto
    #   min_plus_solar    → night ON, tariff OFF, smart ON, mode≈minpv
    #   always_max        → night ON (irrelevant, mode is now), tariff OFF, smart OFF, mode≈now
    #   off               → all OFF, mode≈off
    #
    # The legacy switch entities (`switch.sem_charger_<id>_night_charging`,
    # `_tariff_optimized`) stayed registered for automation
    # backward-compatibility; the forecast night-target switch and its
    # mode-derived twin went with #1318 (a no-op since #440).
    # ─────────────────────────────────────────────────────────────────

    def _mode_allows_night_charging(self, charger_cfg: dict[str, Any]) -> bool:
        """Does this charger's mode permit night/grid charging at all?

        (#634) solar_only participates while its "At least" is above 0 — the
        floor is the mode-independent overnight guarantee, and unset it is the
        amount the screen shows (#1539). Floor 0 keeps the classic
        never-grids-at-night contract (#346).

        (#679) The rule moved to ``consts.ev_charge_modes`` instead of being
        hand-copied here and in ``ChargingStateMachine._night_capable``. Both
        copies carried a "keep in sync" note; the shared function IS the sync.
        """
        from ..consts.ev_charge_modes import mode_allows_night_charging
        return mode_allows_night_charging(
            self.config, charger_cfg, getattr(self, "hass", None))

    def _night_gate_skips(self, cid: str, charger_cfg: dict[str, Any], now: datetime) -> bool:
        """Does the night gate (#193) leave this charger out of tonight's
        loop? Yes when its mode does not charge at night.

        (#1402) Not while a one-off "Start now" holds: that gives
        ``decide()`` a mode of its own (``plan_override.charger_mode_for``),
        and the gate asks the same mode. Asking only the saved mode left a
        Solar-only charger out of the loop, and the police pass (#740) kept
        it stopped, so Start now did nothing while another charger charged
        at night. A charger in ``off`` stays out: ``charger_mode_for``
        keeps it ``off``."""
        if self._mode_allows_night_charging(charger_cfg):
            return False
        from ..consts.ev_charge_modes import effective_charge_mode_for
        from . import plan_override as _po
        try:
            # The user's mode, as ``_mode_allows_night_charging`` reads it.
            mode = effective_charge_mode_for(
                cast(Any, getattr(self, "hass", None)),
                getattr(self, "config", {}) or {}, charger_cfg)
            return _po.charger_mode_for(
                getattr(self, "_plan_overrides", None) or {},
                cid, mode, now) == mode
        except Exception:  # noqa: BLE001 — a bad override is no override
            return True

    def _mode_uses_tariff(self, charger_cfg: dict[str, Any]) -> bool:
        """Does this charger's mode defer to tariff-cheap windows?

        Only ``solar_plus_cheap`` defers — all other night-charging modes
        run straight through. Replaces the legacy
        ``switch.sem_charger_<id>_tariff_optimized``.
        """
        from ..consts.ev_charge_modes import MODE_USES_TARIFF
        return self._effective_charge_mode_for(charger_cfg) in MODE_USES_TARIFF

    # ``_legacy_charging_mode_for`` belongs to Phase C — it's the helper
    # that the strategy-machine rewrite will introduce alongside the
    # call site that uses it. Adding it here in Phase B as orphaned
    # infrastructure would confuse the Phase C author about whether
    # Phase B forgot to wire it. The mapping constants
    # (``MODE_TO_LEGACY_CHARGING_MODE``) live in
    # ``consts/ev_charge_modes.py`` so Phase C just imports them.

    def _sweep_unconfigured_charger_state(self) -> List[str]:
        """(#1054 round 3) Drop per-charger state of chargers that are no
        longer configured — the daily kWh bucket, its date and the taper
        detector. A removed charger's bucket stayed published, so the
        health check warned every cycle ("9.45 kWh against a fleet total
        of 0.00") and its SOC rows lived on. Logged once per id.

        Only runs when every configured charger has an id: an id-less one
        registers under a positional id this list cannot name."""
        cfg = [c for c in (self.config.get("ev_chargers") or [])
               if isinstance(c, dict)]
        if any(not c.get("id") for c in cfg):
            return []
        live = {str(c["id"]) for c in cfg} | {str(k) for k in self._ev_devices}
        stale = sorted(
            (set(self._daily_ev_per_charger)
             | set(getattr(self, "_ev_taper_detectors", {}) or {})) - live)
        for cid in stale:
            self._daily_ev_per_charger.pop(cid, None)
            self._daily_ev_per_charger_date.pop(cid, None)
            (getattr(self, "_daily_ev_per_charger_cal", {}) or {}).pop(cid, None)
            (getattr(self, "_ev_taper_detectors", {}) or {}).pop(cid, None)
        if stale:
            _LOGGER.info(
                "Removed the stored state of %d charger(s) that are no longer "
                "configured: %s", len(stale), ", ".join(stale))
        return stale

    def _per_charger_daily_blob(self) -> Dict[str, Any]:
        """The per-charger daily kWh as the daily store keeps them: the
        EV-day buckets, their dates, and (#1146) the calendar-day slots."""
        return {
            "date": dict(self._daily_ev_per_charger_date),
            "values": dict(self._daily_ev_per_charger),
            "calendar": {
                cid: dict(slot) for cid, slot in
                SEMCoordinator._charger_calendar_slots(self).items()
            },
        }

    def _restore_per_charger_daily(self, pcd: Any) -> None:
        """Restore what ``_per_charger_daily_blob`` stored.

        It was in-memory only, so it reset to 0 on every restart while the
        global daily_ev persisted — desyncing the per-charger daily sensor
        AND (worse) the per-charger night-charge remaining, which would let
        a charger re-charge its full target after a restart in a
        multi-charger setup.
        """
        if not (isinstance(pcd, dict) and isinstance(pcd.get("values"), dict)):
            return
        self._daily_ev_per_charger = dict(pcd["values"])
        # Per-charger date is a dict[cid → iso-date] since #280. Legacy
        # stores hold a single string (global sunrise reset) — promote it so
        # every charger inherits the last reset cleanly. First cycle after
        # restore re-evaluates against each charger's own deadline, so any
        # drift self-heals within one update tick.
        raw_date = pcd.get("date")
        if isinstance(raw_date, dict):
            self._daily_ev_per_charger_date = dict(raw_date)
        elif isinstance(raw_date, str):
            self._daily_ev_per_charger_date = {
                cid: raw_date for cid in self._daily_ev_per_charger
            }
        else:
            self._daily_ev_per_charger_date = {}
        # (#1146) The calendar-day slots. A store from before has none: the
        # first cycle then keeps the bucket as today's. A slot dated before
        # today rolls on the first cycle, like a midnight SEM was up for.
        raw_cal = pcd.get("calendar")
        self._daily_ev_per_charger_cal = {
            str(cid): {"date": slot["date"],
                       "offset": float(slot.get("offset") or 0.0)}
            for cid, slot in (raw_cal if isinstance(raw_cal, dict) else {}).items()
            if isinstance(slot, dict) and isinstance(slot.get("date"), str)
        }

    def _charger_calendar_slots(self) -> Dict[str, Dict[str, Any]]:
        """(#1146) The calendar-day slots, created on a coordinator built
        without them."""
        cal = getattr(self, "_daily_ev_per_charger_cal", None)
        if not isinstance(cal, dict):
            cal = {}
            self._daily_ev_per_charger_cal = cal
        return cal

    def _charger_calendar_day_roll(self, cid: str, today: str) -> None:
        """(#1146) Start this charger's calendar day at local midnight.

        Runs before the EV-day check, on the bucket as it stood at the end
        of yesterday: from here on only what the bucket gains counts as
        today's. No date yet (first cycle, a store from before this field):
        the bucket is taken as today's, the reading it showed until now.
        """
        slot = SEMCoordinator._charger_calendar_slots(self).setdefault(cid, {})
        if slot.get("date") == today:
            return
        if slot.get("date") is None:
            slot["offset"] = 0.0
        else:
            slot["offset"] = -float(self._daily_ev_per_charger.get(cid, 0.0) or 0.0)
        slot["date"] = today

    def _charger_calendar_day_carry(self, cid: str) -> None:
        """(#1146) The EV-day bucket is about to roll to 0 at the Charge-by
        time: carry today's kWh so far into the offset, so the calendar day
        keeps them. Without it the row fell to 0 at 08:00 and stayed there
        although the car had charged 35 kWh since midnight."""
        slot = SEMCoordinator._charger_calendar_slots(self).get(cid)
        if not slot:
            return
        slot["offset"] = max(
            0.0,
            float(self._daily_ev_per_charger.get(cid, 0.0) or 0.0)
            + float(slot.get("offset", 0.0) or 0.0),
        )

    def _per_charger_daily_calendar(self) -> Dict[str, float]:
        """(#1146) Each charger's kWh since local midnight.

        Derived from the EV-day bucket, so the counter follow-up and the
        restore that bucket gets carry over unchanged. A charger with no
        calendar slot yet reports its bucket."""
        cal = getattr(self, "_daily_ev_per_charger_cal", None)
        if not isinstance(cal, dict):
            cal = {}
        out: Dict[str, float] = {}
        for cid, kwh in dict(self._daily_ev_per_charger).items():
            slot = cal.get(cid) or {}
            out[cid] = max(
                0.0, float(kwh or 0.0) + float(slot.get("offset", 0.0) or 0.0))
        return out

    def _per_charger_daily_fleet_basis(self) -> Dict[str, float]:
        """Each charger's kWh on the SAME day as the fleet daily EV row.

        The fleet row rolls at the Charge-by time the chargers share (#279)
        and at midnight when they disagree (#724). The health check compares
        the members with that row, so it must read them on that day: the EV-day
        bucket while the fleet rolls on a deadline, the calendar view when it
        rolls at midnight. Reading the calendar view always made a night
        charge before the deadline look like a double count all day."""
        calc = getattr(self, "_energy_calculator", None)
        offset = getattr(calc, "_ev_day_offset", None)
        if isinstance(offset, str) and offset != "00:00":
            return {
                cid: max(0.0, float(kwh or 0.0))
                for cid, kwh in dict(self._daily_ev_per_charger).items()
            }
        return SEMCoordinator._per_charger_daily_calendar(self)

    def _per_charger_daily_report(self, energy: EnergyTotals) -> Dict[str, float]:
        """Per-charger daily EV energy for the sensors.

        The per-charger integrator (``_daily_ev_per_charger``) is rebuilt from power
        each restart, while the GLOBAL daily_ev is persisted + sunrise-reset — so after a
        restart the per-charger value under-reports vs the global summary. For a SINGLE
        charger the two are the same quantity by definition, so report the global daily_ev
        to keep them consistent. Multiple chargers report their own (persisted) accumulators,
        which sum to the global.

        (#1146) …by the calendar day, like the global: the accumulators
        themselves roll at each charger's Charge-by time, so they are read
        through ``_per_charger_daily_calendar``. Decisions keep reading the
        EV-day bucket (``_charger_daily_kwh``).
        """
        pcd = SEMCoordinator._per_charger_daily_calendar(self)
        chargers = self.config.get("ev_chargers") or []
        if len(chargers) == 1 and isinstance(chargers[0], dict):
            # Same id fallback as registration (#485 H1) — an id-less
            # charger registers as ev_charger_0, and this key must hit
            # the same per-charger accumulator slot.
            cid = self.primary_charger_id()
            pcd[cid] = round(getattr(energy, "daily_ev", 0.0) or 0.0, 3)
        return pcd

    def _charger_daily_kwh(self, cid: str, energy: EnergyTotals) -> float:
        """THIS charger's delivered-today kWh, on the SAME basis the dashboard
        shows — the ONE accessor for every decision/preview read.

        PROD 2026-07-17 night-idle bug: the user raised the daily target to
        14.5 kWh with "Today" showing 13.09, but night charging stayed idle —
        ``_calculate_remaining_need`` read the RAW per-charger integrator
        (15.42 kWh, drifted high during a flap incident) while the dashboard
        showed the persisted global (13.09). Two accumulators for the same
        quantity → the paired-figure basis-mismatch class (BUG_CLASSES #11):
        the user tunes the target against the displayed figure, so decisions
        MUST measure against that same figure (same substitution
        ``_per_charger_daily_report`` applies for the sensors, #536).

        Contracts honoured (CI caught both on the first cut):
        - single charger → the persisted GLOBAL ``daily_ev`` (displayed basis);
        - multi-charger with own accounting → THIS charger's accumulator;
        - multi-charger, cid absent from the map → the FLEET total (#351 H1:
          conservative — over-counts consumed so a top-up never overshoots.
          Caveat since #724: on a fleet with DIFFERENT Charge-by times the
          fleet bucket rolls at midnight, so between 00:00 and this
          charger's own deadline it can UNDER-count a pre-midnight session
          — never-overshoot holds only from the charger's deadline onward.
          The path needs a fresh/unpersisted charger id AND a
          mixed-deadline fleet to matter);
        - defensive on stubs (no ``_daily_ev_per_charger`` attr → empty map).
        """
        pcd = getattr(self, "_daily_ev_per_charger", None) or {}
        chargers = self.config.get("ev_chargers") or []
        global_daily = float(getattr(energy, "daily_ev", 0.0) or 0.0)
        if len(chargers) == 1:
            return global_daily
        if cid in pcd:
            return float(pcd[cid] or 0.0)
        return global_daily

    @property
    def battery_capacity_kwh(self) -> float:
        """Battery capacity in kWh — auto-detected or from config (#84).

        (#1063) 0 when the install has no battery SEM can see
        (``battery_unseen``). The settings step saves a capacity for every
        install and the fallback below is a default, so neither proves a
        battery: read as one, the plan walked a 15 kWh pack that does not
        exist and the card drew it. Round 2: ABSENT alone was not enough —
        the reporter's module was UNKNOWN. A battery being read or detected
        keeps the old answer, so a slow boot never hides a real one.
        """
        if battery_unseen(self):
            return 0.0
        # (#1518) the saved size in force: Home Assistant's Energy settings
        # have it while the user set none in SEM
        val = saved_home_size(self.config)
        if val is not None and val > 0:
            return float(val)
        if self._detected_battery_capacity_kwh is None:
            detected = self._sensor_reader.auto_detect_battery_capacity_kwh()
            self._detected_battery_capacity_kwh = detected if detected is not None else 0.0
        if self._detected_battery_capacity_kwh > 0:
            return self._detected_battery_capacity_kwh
        return float(DEFAULT_BATTERY_CAPACITY_KWH)

    def energy_settings_battery_kwh(self) -> Optional[float]:
        """(#1518) The home's battery size when it is the one from Home
        Assistant's Energy settings, else None. For the screens that name
        the source; the size itself is ``saved_home_size``."""
        return energy_size_in_force(getattr(self, "config", None))

    def fleet_battery_capacity_kwh(self, power: PowerReadings | None = None) -> float:
        """(#1306) The fleet's nameplate: with two or more packs read this
        cycle, the sum of their own capacities (own sensor, else their
        share of the setting — ``_pack_share_kwh``); one pack or none
        read is ``battery_capacity_kwh`` exactly as before."""
        units = getattr(power, "batteries", None) or {}
        if len(units) < 2:
            return float(self.battery_capacity_kwh or 0.0)
        total = 0.0
        for bid in units:
            total += self._pack_share_kwh(bid, power)
        return total if total > 0 else float(self.battery_capacity_kwh or 0.0)

    def _pack_share_kwh(self, battery_id: str, power: PowerReadings | None = None) -> float:
        """(#1306) One pack's kWh for the scheduler: its own size
        (``BatteryPower.capacity_kwh``, the reader's ``_unit_size_kwh``) when it has one;
        else the configured total, minus what the other packs declare,
        split among the undeclared packs by their discharge ceilings (a
        pack that can give 5 kW is taken for twice one that can give 2.5)."""
        units = getattr(power, "batteries", None) or {}
        bp = units.get(battery_id)
        own = float(getattr(bp, "capacity_kwh", 0.0) or 0.0)
        if own > 0:
            return own
        total = float(self.battery_capacity_kwh or 0.0)
        declared = sum(float(getattr(u, "capacity_kwh", 0.0) or 0.0)
                       for u in units.values())
        remainder = max(0.0, total - declared)
        undeclared = [b for b, u in units.items()
                      if float(getattr(u, "capacity_kwh", 0.0) or 0.0) <= 0] or [battery_id]
        adapters = getattr(self, "_battery_adapters", None) or {}

        def _ceiling(b: Any) -> float | None:
            ad = adapters.get(b)
            w = float(getattr(ad, "_max_discharge_w", 0.0) or 0.0) if ad is not None else 0.0
            return w if w > 0 else None

        weights: dict[Any, Any]
        weights = {b: _ceiling(b) for b in undeclared}
        if any(w is None for w in weights.values()):
            weights = {b: 1.0 for b in undeclared}
        share = weights.get(battery_id, 1.0) / sum(weights.values())
        return cast(float, remainder * share)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        # (#1523) SEM is software, not a box: a service device. Its maker
        # is the project (the repository's owner), not Home Assistant.
        return DeviceInfo(
            identifiers={(DOMAIN, "sem")},
            name="SEM",
            manufacturer=SEM_MAKER,
            model="Solar EV Charging Controller",
            entry_type=DeviceEntryType.SERVICE,
            sw_version=self._get_version(),
            configuration_url="https://github.com/traktore-org/sem-community",
        )

    def _check_sign_flip(self, power: PowerReadings) -> bool:
        """Check energy balance and auto-correct grid sign if persistently negative.

        Returns True if the sign was flipped (caller should re-read power).

        (#1215) It acts only where the grid sign is learned: a pair (manual,
        the dashboard's two sensors, a found pair) has its sign by setup.
        That also ended the #166 wait for a low-confidence found pair: such a
        pick is a pair once read, and reads 0 W (no heal) until then. (#1294)
        Nor on a meter whose model sets its sign (a P1 meter).

        Two things it must NOT do (#690):

        1. **Fight the user.** A negative balance proves the inputs disagree,
           not WHICH one is wrong — this heal always blames the grid. With
           ``grid_sign_invert`` set it is worse than useless: that path
           short-circuits the autodetect, so the flag toggled here is never
           read, the balance can't change, and 3 min later it toggles again —
           ``sensor.sem_diag_grid_sign`` oscillating normal↔negated forever.
        2. **Oscillate.** If the balance is negative for a NON-grid reason
           (wrong battery sign, unmetered load, missing sensor) one attempt
           won't fix it. Revert that attempt and latch off rather than flip
           on every 3-min window for the rest of the day.
        """
        # (arch audit) the one balance formula, on PowerReadings
        from .types import balance_terms
        _in, _out = balance_terms(power)
        raw_balance = _in - _out
        if raw_balance < -500:
            # Guard 1 (#690): an explicit user decision is not a fault to heal.
            if getattr(self._sensor_reader, "grid_sign_user_override", False):
                return False
            # Guard 3 (#1215): a pair reads export minus import, so there is
            # no grid sign to flip, and the read never applies the lock to it.
            # A flip would change nothing but the saved state.
            if self._sensor_reader.grid_read_is_pair():
                return False
            # Guard 4 (#1294): a meter whose model fixes its sign (a P1) has
            # no sign to heal either; the read would put it straight back.
            if self._sensor_reader.grid_sign_fixed() is not None:
                return False
            # Guard 5 (#1525): a direction the user set in the Energy
            # settings, and SEM follows, is not SEM's to turn.
            # (a bool only: a stand-in reader answers anything to any call)
            _declared = getattr(self._sensor_reader, "grid_sign_declared", None)
            if callable(_declared) and isinstance(_declared(), bool):
                return False
            self._positive_balance_count = 0
            self._negative_balance_count = getattr(self, '_negative_balance_count', 0) + 1
            if self._negative_balance_count >= 18:  # ~3 min sustained negative
                # Guard 2 (#690): one attempt only. The previous flip didn't
                # fix the balance, so the grid sign wasn't the problem — put
                # it back (including the persisted lock, #476) and stand down.
                if getattr(self, "_sign_flip_latched", False):
                    self._negative_balance_count = 0
                    return False
                if getattr(self, "_sign_flip_attempted", False):
                    # (arch audit) the reader owns its sign; it puts it back
                    self._sensor_reader.revert_learned_grid_sign(
                        getattr(self, "_sign_flip_detected_before", False))
                    self._sign_flip_latched = True
                    self._sign_flip_attempted = False
                    self._negative_balance_count = 0
                    _LOGGER.warning(
                        "Grid-sign auto-correction did not fix the energy balance "
                        "(%.0fW still negative) — reverting it and standing down. "
                        "The imbalance is NOT the grid sign; check the battery "
                        "sign or an unmetered load. Use the Control-tab flip "
                        "button or reset_sign_detection to retry manually.",
                        raw_balance,
                    )
                    # True = "sign changed, re-read power". It changed BACK, so
                    # the re-read reproduces the pre-flip reading — one wasted
                    # read, but the contract stays honest and the caller's
                    # cached readings can't keep the reverted sign.
                    return True
                # Auto-correct: flip the grid sign
                # (#690) Remember the pre-flip lock so a failed attempt can be
                # reverted cleanly — the flip below stamps `_grid_sign_detected`,
                # which is PERSISTED (#476), so a wrong guess would otherwise
                # outlive the restart that might have healed it.
                self._sign_flip_detected_before = (
                    self._sensor_reader.flip_learned_grid_sign())
                self._sign_flip_attempted = True
                _LOGGER.warning(
                    "Energy balance negative (%.0fW) for 3+ min — auto-correcting grid sign "
                    "(now %s). Solar=%.0fW Grid=%.0fW Battery=%.0fW",
                    raw_balance,
                    "negated" if self._sensor_reader.grid_sign_negated else "normal",
                    power.solar_power, power.grid_power, power.battery_power,
                )
                self._negative_balance_count = 0
                return True
        else:
            self._negative_balance_count = max(0, getattr(self, '_negative_balance_count', 0) - 1)
            # (#690) The balance recovered, so the last flip was RIGHT — clear
            # the attempt so a genuinely new fault later (swapped hardware, a
            # re-configured meter) can still be healed once.
            #
            # Confirmation must be as sustained as the trip (~3 min), else an
            # INTERMITTENT non-grid fault re-opens the oscillation on a longer
            # period: negative ×18 → flip → one healthy cycle clears → negative
            # ×18 → flip back → … Symmetric thresholds close that.
            self._positive_balance_count = getattr(self, '_positive_balance_count', 0) + 1
            if self._positive_balance_count >= 18:
                self._sign_flip_attempted = False
        return False

    # Two-tier hold for transient home-consumption dips to 0 (#237, #444).
    #
    # The energy balance clamps ``home_consumption_power`` to 0 whenever the
    # instantaneous input sensors don't agree (one source updates 10–60 s before
    # another). On a typical Huawei + KEBA + LUNA2000 stack a 10-min PROD
    # recording on 2026-06-06 showed 16% of cycles with a zero clamp during
    # active EV charging.
    #
    # Two-tier hold exploits a strong signal already on hand: if the RAW balance
    # is strongly negative, energy is "flowing out faster than in" — physically
    # impossible, so we KNOW the inputs are inconsistent. Hold longer in that
    # case. For shallow zeros (raw ≈ 0), keep a short hold so a genuinely
    # sustained zero still gets reported as real.
    #
    # Simulated against the 2026-06-06 PROD recording: this drops the zero-clamp
    # rate from 37% (single-tier 2-cycle baseline) to 3% during active charging
    # at variable solar.
    HOME_HOLD_MAX_CYCLES = 10                  # ~100 s @ 10 s coordinator cycle
    HOME_HOLD_INCONSISTENT_MAX = 30            # ~5 min when raw balance is strongly negative
    SENSOR_INCONSISTENCY_THRESHOLD_W = -100.0  # raw_balance < this = guaranteed stale sensor
    # Spike guard (symmetric to the dip hold): a fast EV load ramp makes the
    # grid meter lead the KEBA ev_power sensor by a cycle, so home transiently
    # inflates by ~the EV draw. A one-cycle jump above last + this threshold is
    # treated as that lag and the last value is held — keeps the battery
    # discharge-protection limit (home/n) from briefly over-allowing discharge.
    HOME_SPIKE_THRESHOLD_W = 2000.0            # >2 kW one-cycle jump = likely sensor lag
    HOME_HOLD_SPIKE_MAX = 2                    # hold at most 2 cycles; a real rise is then accepted

    def _smooth_home_consumption(self, power: PowerReadings) -> None:
        """Hold the last positive home-consumption value through transient dips to 0 (#237, #444).

        The energy balance clamps ``home_consumption_power`` to 0 when instantaneous
        sensor readings momentarily lag a large load. Two-tier hold:

          • **Inconsistency hold** (``HOME_HOLD_INCONSISTENT_MAX`` cycles): when the
            raw balance is strongly negative (below
            ``SENSOR_INCONSISTENCY_THRESHOLD_W``), the inputs are guaranteed
            inconsistent — energy can't actually flow out faster than in. Hold
            the last positive value for up to ~5 min while the slow sensor
            (typically Huawei battery, KEBA EV at 60+ s push gap, or grid meter
            trailing a solar drop) catches up.
          • **Transient hold** (``HOME_HOLD_MAX_CYCLES`` cycles): when the raw
            balance is at or near zero, only a brief hold — a sustained zero
            past that window is real and gets reported.

        Runs before energy integration so the held value also keeps the
        home-energy total from under-counting.
        """
        # Whether THIS cycle's home value is a hold substitute. Read by
        # the health check (#461): a substituted value breaks the
        # supply≈demand identity by construction, so the balance check
        # must not count those cycles as violations.
        self._home_hold_active = False
        if power.home_consumption_power > 0:
            last = getattr(self, "_last_home_consumption", 0.0)
            held = getattr(self, "_home_hold_count", 0)
            # Upward-spike guard (symmetric to the dip hold below). A fast EV
            # load ramp makes the grid meter register the car's draw a cycle
            # before the KEBA ev_power sensor does, so ``grid_import`` counts
            # the car while ``ev`` doesn't → home inflates by ~the EV draw for
            # 1-2 cycles. That would inflate the discharge-protection limit
            # (home/n) and briefly let the inverter feed the battery into the
            # car below the buffer (PROD 2026-06-26, always_max ramp: limit
            # spiked to 9213 W). Hold the last good value through the brief
            # spike; a genuine, persistent rise (an appliance) is accepted
            # once the short hold window expires.
            if (
                last > 0
                and power.home_consumption_power > last + self.HOME_SPIKE_THRESHOLD_W
                and held < self.HOME_HOLD_SPIKE_MAX
            ):
                self._home_hold_count = held + 1
                self._home_hold_active = True
                _spike = power.home_consumption_power
                power.home_consumption_power = last
                _LOGGER.debug(
                    "Home consumption spike %.0fW (> last %.0fW + %.0f) — "
                    "holding %.0fW (%d/%d) — likely EV/grid sensor lag",
                    _spike, last, self.HOME_SPIKE_THRESHOLD_W, last,
                    self._home_hold_count, self.HOME_HOLD_SPIKE_MAX,
                )
                return
            self._last_home_consumption = power.home_consumption_power
            self._home_hold_count = 0
            return
        last = getattr(self, "_last_home_consumption", 0.0)
        held = getattr(self, "_home_hold_count", 0)
        if last <= 0:
            # No prior positive value — accept the zero (cold start / first cycles).
            self._home_hold_count = held + 1
            return

        # Decide which hold tier applies using the raw balance.
        raw_in = (
            getattr(power, "solar_power", 0.0)
            + getattr(power, "grid_import_power", 0.0)
            + getattr(power, "battery_discharge_power", 0.0)
        )
        raw_out = (
            getattr(power, "ev_power", 0.0)
            + getattr(power, "grid_export_power", 0.0)
            + getattr(power, "battery_charge_power", 0.0)
        )
        raw_balance = raw_in - raw_out
        is_inconsistent = raw_balance < self.SENSOR_INCONSISTENCY_THRESHOLD_W
        max_cycles = (
            self.HOME_HOLD_INCONSISTENT_MAX if is_inconsistent
            else self.HOME_HOLD_MAX_CYCLES
        )

        if held < max_cycles:
            self._home_hold_count = held + 1
            self._home_hold_active = True
            power.home_consumption_power = last
            _LOGGER.debug(
                "Home consumption clamped to 0 — holding last %.0fW (%d/%d, raw_balance=%.0fW, %s)",
                last, self._home_hold_count, max_cycles, raw_balance,
                "inconsistent" if is_inconsistent else "transient",
            )
        else:
            # Hold window exhausted — accept the zero as real.
            self._home_hold_count = held + 1

    # (#1047) Overridable clock for the shown-home hold below.
    _shown_home_clock = staticmethod(time.monotonic)
    #: (#1047) The balance inputs home is built from, each with the flag
    #: that blanks its entity (``SEMData.to_dict``).
    _SHOWN_HOME_INPUTS = (
        ("solar", "solar_power_unavailable"),
        ("grid", "grid_power_unavailable"),
        ("battery", "battery_power_all_unavailable"),
    )

    def _hold_shown_home(self, power: PowerReadings) -> None:
        """(#1047) Show the last home value while an input of it reads dark.

        Home is the remainder of the balance. When every read of solar,
        grid or battery is dark, the reader puts 0 W in that input (#818),
        and that input's entity keeps its last value for
        ``SENSOR_DARK_READ_GRACE_S``. Home was shown straight from the
        0 W: PROD 04.10 15:26 the battery went dark while charging 3.9 kW
        and home read the whole 4.7 kW of solar for 20 s. The #237/#444
        hold above only catches a DIP; its 2-cycle spike guard had been
        spent by the dip hold on the cycles before.

        So the SHOWN figure (``power.home_shown_w`` → the entity, the
        cards, the house-meter gap) keeps the last value shown while any
        input's entity is still holding: dark now, and read live within
        the grace (same ``<=`` as the entity layer), each input on its own
        clock. An input dark for longer than that — an inverter that is
        unavailable all night — has a blank entity and is 0 W in home
        anyway, so it neither holds home nor stops home being recorded.
        Nothing shown yet means nothing to hold: home never reads unknown.
        Blinks that overlap in turn can chain the hold, so the held value
        itself expires after two graces — a house load older than that is
        a guess, not a reading.

        It holds the HOUSE, not the dark input. A held battery inside
        the sum would make every move of solar or the car land on home;
        and ``home_consumption_power`` itself is left alone, because it
        steers (EV surplus, peak guard, discharge limit) beside the raw
        battery and grid fields — a held home next to a 0 W battery charge
        is a 3.9 kW surplus that is not there.
        """
        from ..consts.core import SENSOR_DARK_READ_GRACE_S
        now = float(self._shown_home_clock())
        power.home_shown_w = None
        seen = getattr(self, "_shown_home_input_seen", None)
        if seen is None:
            self._shown_home_input_seen: dict[Any, Any]
            seen = self._shown_home_input_seen = {}
        holding = False
        # (#1186) …and while a dark unit of an input is held: home is built
        # from that unit's 0 W, the input SEM shows from its last read.
        units = getattr(power, "held_w", None)
        units = units if isinstance(units, dict) else {}
        for name, flag in self._SHOWN_HOME_INPUTS:
            if not getattr(power, flag, False):
                seen[name] = now
                if name in units:
                    holding = True      # the reader holds the dark unit
            elif name in seen and now - seen[name] <= SENSOR_DARK_READ_GRACE_S:
                holding = True          # its entity still shows a value
        if not holding and self._battery_stop_not_reported(power, now):
            holding = True
        if not holding:
            val = float(power.home_consumption_power or 0.0)
            prev = getattr(self, "_shown_home_last", None)
            # (#1105, .175 14.10) The value to hold is one that STOOD: seen
            # on two cycles in a row. A one-cycle jump right before a reading
            # goes dark can carry an input older than the rest (solar 30 s
            # stale while the battery's charge fell for a cloud: 2437 W for a
            # ~550 W house) — the hold froze it for 70 s.
            if prev is not None and abs(val - prev[0]) <= max(
                    self.SHOWN_HOME_STABLE_W, 0.15 * abs(prev[0])):
                self._shown_home_stable = (val, now)
            self._shown_home_last = (val, now)
            if (getattr(power, "grid_power_unavailable", False)
                    or getattr(power, "battery_power_all_unavailable", False)):
                # (#1105 review) a 0 W fallback is no baseline for the
                # battery-stop check: forget it instead.
                self._shown_home_inputs = None
                return
            self._shown_home_inputs = (
                float(getattr(power, "grid_import_power", 0.0) or 0.0),
                float(getattr(power, "battery_discharge_power", 0.0) or 0.0))
            return
        last = getattr(self, "_shown_home_last", None)
        stable = getattr(self, "_shown_home_stable", None)
        if (stable is not None and last is not None and stable[0] != last[0]
                and last[1] - stable[1] <= 30.0):
            last = (stable[0], last[1])   # the jump stood one cycle only
        if last is not None and now - last[1] <= 2 * SENSOR_DARK_READ_GRACE_S:
            power.home_shown_w = last[0]

    #: (#1105) Two cycles closer than this (or 15 %) count as one standing
    #: value — the one a hold may keep.
    SHOWN_HOME_STABLE_W = 150.0
    #: (#1105) A grid step this big that matches the battery's still-
    #: reported discharge reads as a battery that stopped before its
    #: register said so.
    BATTERY_STOP_STEP_MIN_W = 500.0
    BATTERY_STOP_MATCH = 0.3          # |step − discharge| ≤ 30 % of the step
    BATTERY_STOP_HOLD_S = 90.0        # a slow register reports well within this

    def _battery_stop_not_reported(self, power: PowerReadings, now: float) -> bool:
        """(#1105) Every input is live, but the battery's reading is older
        than the meter's. PROD 13.10 19:29: the pack stopped at its reserve;
        the meter showed the 1.6 kW import at once, the Huawei register still
        said −1450 W and polls slower, so the stop counted twice and home
        read 3064 W for a cycle. The signature: grid import rose by about
        the discharge the battery still reports, and that discharge did not
        fall. Hold the SHOWN home until the battery reports again, at most
        ``BATTERY_STOP_HOLD_S`` — a real load the size of the discharge is
        shown once the window ends. The steering figure is never touched."""
        prev = getattr(self, "_shown_home_inputs", None)
        if prev is None:
            return False
        imp = float(getattr(power, "grid_import_power", 0.0) or 0.0)
        dis = float(getattr(power, "battery_discharge_power", 0.0) or 0.0)
        step = imp - prev[0]
        suspect = (step >= self.BATTERY_STOP_STEP_MIN_W
                   and dis > 0
                   and abs(step - dis) <= self.BATTERY_STOP_MATCH * step
                   and (prev[1] - dis) < 0.5 * step)
        since = getattr(self, "_battery_stop_since", None)
        if not suspect:
            self._battery_stop_since = None
            return False
        if since is None:
            self._battery_stop_since = since = now
        return now - since <= self.BATTERY_STOP_HOLD_S

    # (#699) The published set must satisfy the equation within this
    # tolerance to be cached as "coherent". In a clean cycle the residual is
    # ~0 BY CONSTRUCTION (home is computed from the other terms), so
    # anything beyond rounding noise means a hold substituted home or the
    # negative-balance clamp fired — the two ways a published set lies.
    SNAPSHOT_RESIDUAL_TOLERANCE_W = 150.0
    # (#699 follow-up) Attribution guard: the residual check cannot see a
    # MISATTRIBUTED set — once the spike guard accepts an EV start into
    # home (the KEBA power sensor can push 60+ s late), the equation
    # balances again with the car's draw sitting on the home node. The
    # charger's charging BINARY is the fast disambiguator: charging=on
    # while ev_power reads ~0 means the EV sensor is lagging and the
    # balance cannot attribute correctly — keep shipping the last coherent
    # set until the sensor catches up. Bounded: past this many cycles the
    # 0 is believed (a paused charge legitimately draws nothing).
    SNAPSHOT_EV_LAG_MAX_CYCLES = 12          # ~2 min @ 10 s cycles
    SNAPSHOT_EV_LAG_POWER_FLOOR_W = 100.0

    def _build_power_snapshot(self, power: PowerReadings) -> dict[str, Any]:
        """(#699) The cards' balance set — the LAST SELF-CONSISTENT one.

        Publishing the raw per-cycle values reproduces the bug this fixes:
        during a source-cadence skew (grid meter leads the EV sensor on a
        fast ramp) the home hold (#237/#444) deliberately substitutes home
        while grid/EV carry the raw skewed reads — a set that violates its
        own equation, shipped to the view. The FIRST fix for this class
        was the held home entity itself (it protected home's value and the
        discharge limit, but knowingly published an inconsistent SET); the
        snapshot completes it: when this cycle's set is known-incoherent
        (hold active, or the residual exceeds tolerance), carry the whole
        previous coherent set forward — flagged ``held`` — instead of a
        chimera of fresh and substituted values. SOC is overlaid fresh:
        it is not balance-coupled, and a 5-minute-stale SOC would be worse
        than an honest one.
        """
        # DARK-SOC: display — the card's snapshot; the entity holds its own grace.
        soc = None if getattr(power, "battery_soc_unavailable", False) \
            else getattr(power, "battery_soc", None)
        snap = {
            "solar_w": power.solar_power,
            "grid_w": power.grid_power,
            "grid_import_w": power.grid_import_power,
            "grid_export_w": power.grid_export_power,
            "battery_w": power.battery_power,
            "battery_charge_w": power.battery_charge_power,
            "battery_discharge_w": power.battery_discharge_power,
            # FLEET-READ: the cards' EV node shows the fleet total draw —
            # the balance equation needs the sum, not one charger's share.
            "ev_w": power.ev_power,
            # (#1047) the figure the entity shows
            "home_w": (power.home_consumption_power
                       if getattr(power, "home_shown_w", None) is None
                       else power.home_shown_w),
            "battery_soc": soc,
            "held": False,
        }
        residual = abs(
            (power.solar_power or 0.0)
            + (power.grid_import_power or 0.0)
            + (power.battery_discharge_power or 0.0)
            - (power.grid_export_power or 0.0)
            - (power.battery_charge_power or 0.0)
            # FLEET-READ: same equation, same fleet-total semantics.
            - (power.ev_power or 0.0)
            - (power.home_consumption_power or 0.0)
        )
        # (#699 follow-up) EV-sensor lag: charging binary on, power sensor
        # still ~0 → any step the balance just absorbed into home may be
        # the car's. Hold the coherent set rather than misattribute; the
        # counter bounds it and only resets when the condition clears, so
        # a genuinely paused charge (binary on, truly 0 W) is believed
        # after the window instead of pinning the view forever.
        ev_lag = (
            bool(getattr(power, "ev_charging", False))
            # FLEET-READ: fleet charging-binary OR vs fleet power total —
            # the lag test compares like with like.
            and (power.ev_power or 0.0) <= self.SNAPSHOT_EV_LAG_POWER_FLOOR_W
        )
        if ev_lag:
            self._snapshot_ev_lag_count = getattr(
                self, "_snapshot_ev_lag_count", 0) + 1
        else:
            self._snapshot_ev_lag_count = 0
        ev_lag_hold = ev_lag and (
            self._snapshot_ev_lag_count <= self.SNAPSHOT_EV_LAG_MAX_CYCLES
        )
        incoherent = (
            getattr(self, "_home_hold_active", False)
            or residual > self.SNAPSHOT_RESIDUAL_TOLERANCE_W
            or ev_lag_hold
            # (#1047) a dark input's 0 W closes the balance by
            # construction, so the residual cannot see it — but the set
            # carries a number nobody read
            or getattr(power, "home_shown_w", None) is not None
        )
        last = getattr(self, "_last_coherent_snapshot", None)
        if incoherent and last is not None:
            held = dict(last)
            held["battery_soc"] = soc
            held["held"] = True
            return held
        if not incoherent:
            cache = dict(snap)
            cache.pop("held", None)
            self._last_coherent_snapshot = cache
        # incoherent with no cache yet (cold start mid-transient): the raw
        # set is the best available — publish it rather than nothing.
        return snap

    # Class-level cache — the manifest never changes within a run, but
    # _get_version() used to re-open it on EVERY cycle (diag_version),
    # flagged live as "Detected blocking call to open" (#476 follow-up).
    # Setup warms the cache via async_add_executor_job so the single
    # file read happens off the event loop.
    _version_cache: str | None = None

    @classmethod
    def _get_version(cls) -> str:
        """Read version from manifest.json (single source of truth with HACS)."""
        if cls._version_cache is not None:
            return cls._version_cache
        import json as _json
        import os
        manifest = os.path.join(os.path.dirname(os.path.dirname(__file__)), "manifest.json")
        try:
            with open(manifest) as f:
                cls._version_cache = _json.load(f).get("version", "0.0.0")
        except (OSError, ValueError):
            cls._version_cache = "0.0.0"
        return cls._version_cache

    def _collect_ev_counter_entities(self) -> List[str]:
        """Every charger's own energy counter, for #658 reconciliation.

        The bucket being reconciled is the FLEET daily total, so this must
        gather the whole fleet — one charger's counter alone would be adopted
        as if it were all of them.

        Preference order, and why each level is exclusive rather than additive:

        1. Each charger's ``ev_total_energy_sensor`` (lifetime, per-charger —
           the drift-free source ``_update_per_charger_detector_energy``
           already trusts). The top-level key belongs to the PRIMARY charger by
           the auto-fill convention in ``__init__`` (#639), so it is a fallback
           for the primary only — never for siblings.
        2. Otherwise the legacy ``ev_daily_energy_sensor``, or
        3. Otherwise the Energy Dashboard's ``ev_energy``.

        2 and 3 are fallbacks and NOT merged into 1: a daily counter and a
        lifetime counter for the same charger both report the same kWh, and
        summing their deltas would double-count every session.
        """
        chargers = self.config.get("ev_chargers") or []
        top_level = self.config.get("ev_total_energy_sensor")

        counters: List[str] = []
        for index, charger in enumerate(chargers):
            if not isinstance(charger, dict):
                continue   # a broken row is skipped, as in ``_own_ev_counters``
            entity = charger.get("ev_total_energy_sensor")
            # "Primary" by POSITION, not by matching ``id`` against
            # ``chargers[0]["id"]`` — an id-less legacy entry would make that
            # comparison true for every sibling and lend them all the same
            # counter, which is the cross-contamination #639 removed.
            if not entity and index == 0:
                entity = top_level
            if entity:
                counters.append(entity)
        if not counters and top_level:
            counters.append(top_level)  # counters configured, no charger list yet

        if not counters:
            legacy = self.config.get("ev_daily_energy_sensor")
            ed_ev = getattr(self._energy_dashboard_config, "ev_energy", None)
            fallback = legacy or ed_ev
            if fallback:
                counters.append(fallback)
        return counters

    def _own_ev_counters(self) -> Dict[str, Optional[str]]:
        """(#1049) Per charger id: the energy counter that is its ALONE.

        The same choice as ``_collect_ev_counter_entities`` level 1 — the
        charger's own ``ev_total_energy_sensor``, the top-level one for the
        primary (by position) only. A counter two chargers name is neither's:
        it maps to None, because each would read the other's kWh as its own.
        The fallbacks (legacy daily sensor, Energy Dashboard ``ev_energy``)
        are never a charger's own — they are not tied to one box.
        """
        top_level = self.config.get("ev_total_energy_sensor")
        if not [c for c in (self.config.get("ev_chargers") or [])
                if isinstance(c, dict)]:
            # One box set up with flat keys registers as ``ev_charger``
            # (``primary_charger_id``); its top-level counter is its own.
            return {"ev_charger": top_level} if top_level else {}
        own: Dict[str, Optional[str]] = {}
        for index, charger in enumerate(self.config.get("ev_chargers") or []):
            if not isinstance(charger, dict):
                continue
            # Registration's id fallback (__init__), by the same position.
            cid = charger.get("id") or f"ev_charger_{index}"
            own[cid] = (charger.get("ev_total_energy_sensor")
                        or (top_level if index == 0 else None)) or None
        named = [e for e in own.values() if e]
        return {cid: (e if e and named.count(e) == 1 else None)
                for cid, e in own.items()}

    def _ev_counter_owners(self) -> Dict[str, str]:
        """(#1049) Counter → the charger whose power it counts."""
        return {e: cid for cid, e in self._own_ev_counters().items() if e}

    def _ev_counter_boxes(self) -> Dict[str, List[str]]:
        """(#1157) Every counter ``_collect_ev_counter_entities`` hands over →
        the charger ids whose charging it counts, so a jump can be checked
        against their power. A charger's own counter counts that charger; a
        counter two chargers name counts both. A fallback (legacy daily
        sensor, Energy Dashboard ``ev_energy``) counts the one charger SEM can
        tie it to (``_ev_counter_charger``, #1159), else it is given the whole
        fleet: more boxes only leave a jump more room. Ids and the primary's
        top-level counter as in ``_own_ev_counters``."""
        return SEMCoordinator._ev_counter_scope(self)[0]

    def _ev_counters_guessed(self) -> List[str]:
        """(#1159) The counters ``_ev_counter_boxes`` gives the whole fleet of
        several boxes only because SEM cannot tell which boxes they count.
        None of their draw is owed at the day's start: the Energy Dashboard's
        counter may count one box, and the others' draw would eat its moves."""
        return SEMCoordinator._ev_counter_scope(self)[1]

    def _ev_counter_scope(self) -> "tuple[Dict[str, List[str]], List[str]]":
        """(#1157 #1159) ``(boxes, guessed)`` — see the two methods above."""
        top_level = self.config.get("ev_total_energy_sensor")
        fleet: List[str] = []
        named: Dict[str, List[str]] = {}
        cards: Dict[str, Dict[str, Any]] = {}
        for index, charger in enumerate(self.config.get("ev_chargers") or []):
            if not isinstance(charger, dict):
                continue
            cid = charger.get("id") or f"ev_charger_{index}"
            fleet.append(cid)
            cards[cid] = charger
            entity = (charger.get("ev_total_energy_sensor")
                      or (top_level if index == 0 else None))
            if entity:
                named.setdefault(entity, []).append(cid)
        if not fleet:
            fleet = ["ev_charger"]  # flat keys: ``primary_charger_id``
        boxes: Dict[str, List[str]] = {}
        guessed: List[str] = []
        for entity in self._collect_ev_counter_entities():
            if entity in named:
                boxes[entity] = named[entity]
                continue
            tied = (SEMCoordinator._ev_counter_charger(self, entity, cards)
                    if len(fleet) > 1 else None)
            boxes[entity] = [tied] if tied else list(fleet)
            if not tied and len(fleet) > 1:
                guessed.append(entity)
        return boxes, guessed

    def _ev_counter_charger(
        self, counter: str, cards: Dict[str, Dict[str, Any]],
    ) -> Optional[str]:
        """(#1159) The one charger a counter no charger names belongs to, or
        None. A charger is it when the counter sits on that charger's device
        (entity registry), or — for the Energy Dashboard's counter — when the
        power sensor beside it there is the charger's own. Only one charger
        may answer, and it must read its own power sensor, so the step check
        and ``owed`` read that box alone. Two chargers on one device, or no
        answer: None."""
        from ..hardware_detection import charger_entity_ids
        ed = getattr(self, "_energy_dashboard_config", None)
        paired = (getattr(ed, "ev_power", None)
                  if counter == getattr(ed, "ev_energy", None) else None)
        device_of = _entity_device_lookup(cast(Any, getattr(self, "hass", None)))
        here = device_of(counter)
        found = set()
        for cid, card in cards.items():
            devices = {device_of(e) for e in charger_entity_ids(card)}
            devices.add(card.get("ev_service_device_id"))
            if ((paired and paired == card.get("ev_charging_power_sensor"))
                    or (here and here in devices)):
                found.add(cid)
        if len(found) != 1:
            return None
        cid = found.pop()
        card = cards[cid]
        # Read on its own: the reader keys a box's power by the card's id.
        return (cid if card.get("id") and card.get("ev_charging_power_sensor")
                else None)

    def _ev_counters_cover_fleet(self) -> bool:
        """(#1049) Does every charger have a counter of its own? Only then
        does the counter set see all the charging the power integral sees,
        and only then may it pull the EV rows down."""
        own = self._own_ev_counters()
        return bool(own) and all(own.values())

    def _take_boot_presence(self) -> None:
        """(#1499) The module verdict for a cycle that runs before setup has
        taken its own — the first refresh, and any cycle before the
        platforms are built. Same rules as the setup one (``install_presence``),
        asked after this cycle's sensor read, so a battery SEM reads counts.
        Once setup has taken its verdict (or failed to), nothing is formed
        here again: the platforms' answer stands, and a failed one keeps
        every entity. A verdict that cannot be formed is None — UNKNOWN,
        which runs as before."""
        if getattr(self, "_setup_verdict_taken", False):
            return
        try:
            self.boot_presence = SEMCoordinator.install_presence(self)
        except Exception:  # noqa: BLE001 — no verdict is UNKNOWN, never a crash
            self.boot_presence = None
            _LOGGER.debug("#1499 boot module verdict failed", exc_info=True)

    def install_presence(self) -> Dict[Module, Presence]:
        """(#923) What this install has right now — see install_modules.py."""
        # Called through the class so a bare test double (a SimpleNamespace
        # with the three attributes) still gets a verdict.
        return module_verdict(self.config, self._ed_raw_config, self._ed_answered,
                              runtime=SEMCoordinator._runtime_facts(self))

    def _runtime_facts(self) -> Dict[str, Optional[bool]]:
        """(#996) The two capability answers only the entity registry can
        give: a forecast integration and the inverter's export-limit entity.

        A live hit counts at any time; a live miss only from a read taken
        while Home Assistant was running — before that an integration may
        simply load after SEM. When there is no live answer, the last running-time verdict stored
        for this entry stands in, so a restart does not rebuild rows an
        earlier running read had removed (or drop rows it had kept). No
        live answer and nothing stored is None — UNKNOWN keeps every row."""
        live = SEMCoordinator._live_runtime_facts(self)
        storage = getattr(self, "_storage", None)
        stored: Dict[str, bool] = {}
        if storage is not None:
            try:
                stored = storage.get_capability_verdicts()
            except Exception:  # noqa: BLE001 — no store is "nothing stored"
                stored = {}
        changed = False
        now = _capability_clock()
        for name, value in live.items():
            to_store = SEMCoordinator._confirmed_capability(self, name, value, now)
            if to_store is not None and storage is not None:
                try:
                    changed = storage.set_capability_verdict(name, to_store) or changed
                except Exception:  # noqa: BLE001
                    pass
        if changed:
            hass = getattr(self, "hass", None)
            try:
                hass.async_create_task(storage.async_save_energy_now())  # type: ignore[union-attr]  # a None raises and is caught below
            except Exception:  # noqa: BLE001 — saved with the next cycle's write
                pass
        return {name: (value if value is not None else stored.get(name))
                for name, value in live.items()}

    def _confirmed_capability(self, name: str, value: Optional[bool],
                              now: float) -> Optional[bool]:
        """(#996) What may be REMEMBERED for a runtime capability this read.

        A hit is remembered at once. A miss only once it has held for
        ``CAPABILITY_MISS_CONFIRM_READS`` reads in a row and at least
        ``CAPABILITY_MISS_HOLD_S`` — the SOC-step confirm streak again: a
        forecast unavailable for one cycle (``cached_source_lost_redetected``)
        must not become "no forecast" for the next restart. "Not asked"
        neither confirms nor breaks a streak."""
        streaks = getattr(self, "_capability_miss_streak", None)
        if not isinstance(streaks, dict):
            streaks = {}
            try:
                self._capability_miss_streak = streaks
            except Exception:  # noqa: BLE001 — a frozen stand-in: no memory
                pass
        if value is None:
            return None
        if value is True:
            streaks.pop(name, None)
            return True
        count, since = streaks.get(name, (0, now))
        count += 1
        streaks[name] = (count, since)
        if (count >= CAPABILITY_MISS_CONFIRM_READS
                and now - since >= CAPABILITY_MISS_HOLD_S):
            return False
        return None

    def _live_runtime_facts(self) -> Dict[str, Optional[bool]]:
        """(#996) What the readers say right now; None for "not asked"."""
        # A HIT is definitive at any time — Solcast found before HA says it is
        # running is Solcast. A MISS counts only from a read taken while HA
        # was running; the readers answer None for an earlier one, and the
        # caller then falls back to the stored running-time verdict.
        facts: Dict[str, Optional[bool]] = {
            "solar_forecast": None, "export_limit": None, "battery": None}
        reader = getattr(self, "_forecast_reader", None)
        if reader is not None:
            try:
                # (#996) a registry fact — installed and enabled — never
                # "readable right now": an outage must not make it ABSENT.
                facts["solar_forecast"] = reader.installed_answer()
            except Exception:  # noqa: BLE001 — no answer is UNKNOWN, never a crash
                pass
        sensors = getattr(self, "_sensor_reader", None)
        # (#1376) A battery SEM READS (a measured SOC, or a detected pack):
        # a hit only. No reading is "not asked", never "no battery".
        # Only asked for a saved "generic" platform, the one case it decides.
        if str((self.config or {}).get("battery_charge_platform") or ""
               ).strip().lower() == "generic":
            def _num(v: Any) -> bool:
                return isinstance(v, (int, float)) and not isinstance(v, bool)
            if (_num(getattr(sensors, "_last_valid_soc", None))
                    or _num(getattr(sensors, "_soc_step_candidate", None))
                    or (_num(getattr(self, "_detected_battery_capacity_kwh", None))
                        and self._detected_battery_capacity_kwh > 0)):  # type: ignore[operator]  # _num says it is a number
                facts["battery"] = True
        if sensors is not None:
            config = self.config or {}
            try:
                facts["export_limit"] = sensors.export_limit_answer(
                    config.get("solar_production_sensor")
                    or config.get("solar_power_sensor"))
            except Exception:  # noqa: BLE001
                pass
        return facts

    def _check_module_growth(self) -> None:
        """(#923) Hardware SEM only DISCOVERS — a battery added to HA's Energy
        Dashboard — changes no SEM option, so no options reload creates its
        entities. When a module the platforms were built without is PRESENT
        now, reload once (see install_modules.module_reload_due)."""
        at_setup = self.setup_presence
        if not isinstance(at_setup, dict) or self.config_entry is None:
            return  # still setting up: the platforms read the fresh verdict
        # (#996) per entry: one entry's reload must not hold back another's.
        key = f"{DOMAIN}_module_reload_at_{self.config_entry.entry_id}"
        now_ts = dt_util.utcnow().timestamp()
        grown = module_reload_due(
            at_setup, self.install_presence(), now_ts, self.hass.data.get(key))
        if not grown:
            return
        self.hass.data[key] = now_ts
        _LOGGER.info(
            "#923 — %s appeared since setup; reloading once to create its entities",
            ", ".join(m.value for m in grown))
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    async def async_initialize_energy_dashboard(self, quiet: bool = False) -> bool:
        """Initialize sensors from HA Energy Dashboard.

        ``quiet`` demotes the routine INFO logs to DEBUG — used by the
        cold-start re-derivation retry (#274) so it doesn't spam the log each
        cycle while waiting for the source integration to register.
        """
        _info = _LOGGER.debug if quiet else _LOGGER.info
        try:
            dashboard_config, answered = await read_energy_dashboard_config_outcome(
                self.hass, quiet=quiet)
            self._ed_raw_config = dashboard_config
            self._ed_answered = answered

            # Activate whenever the dashboard is minimally configured (solar + grid),
            # not only when a stat_rate power sensor exists. ha_energy_reader already
            # derives missing power sensors from the energy sensor's device (#250); if
            # none can be derived we still want energy counters + SOC working instead
            # of dropping to the empty legacy path (→ all zeros).
            if dashboard_config and dashboard_config.is_minimally_configured():
                # (#1226) a pick for all of solar or the battery beats the
                # sensors SEM found itself
                yield_found_units_to_picks(
                    dashboard_config,
                    solar_pick=self.config.get("solar_production_sensor"),
                    battery_pick=self.config.get("battery_power_sensor"))
                self._energy_dashboard_config = dashboard_config
                self._sensor_reader.set_energy_dashboard_config(dashboard_config)
                # (#1195) each battery's saved settings follow it to the
                # number this read gives it
                self._align_battery_slots(dashboard_config)
                _info(
                    f"Using Energy Dashboard sensors: "
                    f"solar={dashboard_config.solar_power}, "
                    f"grid={dashboard_config.grid_import_power}, "
                    f"battery={dashboard_config.battery_power}"
                )

                # (#556) daily-solar reconciliation against the inverter's
                # production counters — gated by prefer_hardware_energy.
                self._energy_calculator.configure_solar_counters(
                    self.hass,
                    energy_counters(dashboard_config, "solar"),
                    self.config.get("prefer_hardware_energy", True),
                )

                # (#628) grid + battery reconciliation against the SAME
                # counters HA's Energy Dashboard reads. Until now those
                # registers were read exactly once, at boot, to seed lifetime
                # totals — so the daily rows the user compares against the
                # Energy Dashboard were pure power integration, and every
                # dropped or mis-signed sample stayed in them forever.
                meter_counters: Dict[str, List[str]] = {}
                for category in ("grid_import", "grid_export",
                                 "battery_charge", "battery_discharge"):
                    entities = energy_counters(dashboard_config, category)
                    if entities:
                        meter_counters[category] = entities
                self._energy_calculator.configure_meter_counters(
                    self.hass,
                    meter_counters,
                    self.config.get("prefer_hardware_energy", True),
                )

                # v1.7.0 / #312: auto-discover per-PV-string sensors and
                # plumb them to the sensor reader so every cycle populates
                # ``readings.solar_power_per_string``. Discovery is a
                # config-flow-time operation — done once here, not per
                # cycle. ``discover_pv_strings_from_registry`` was already
                # used by ``dashboard_generator`` for the K-Flow card; we
                # now also feed SEM's own sensors + cards.
                try:
                    from ..hardware_detection import (
                        discover_pv_strings_from_registry,
                        discover_pv_string_vi_pairs,
                    )
                    pv_strings = discover_pv_strings_from_registry(
                        self.hass, dashboard_config,
                    ) or {}
                    # V+I synthesis (v1.7.0): for integrations that
                    # publish per-string voltage + current but no
                    # per-string power (Huawei Solar Modbus, generic
                    # Modbus drivers). SEM multiplies V × I at read
                    # time so these users get the per-string sensors
                    # without writing a template themselves. Direct
                    # power match wins over V+I synthesis when both
                    # exist for the same slot (real sensor preferred).
                    vi_pairs = discover_pv_string_vi_pairs(
                        self.hass, dashboard_config,
                    ) or {}
                    self._sensor_reader.set_pv_strings(pv_strings, vi_pairs)
                    # (#566) user-chosen per-string display names from options
                    if self.config_entry is not None:
                        self._sensor_reader.set_pv_string_names(
                            self.config_entry.options.get("pv_string_names", {})
                        )
                    if pv_strings or vi_pairs:
                        _info(
                            "Per-PV-string discovery: %d direct power, "
                            "%d V+I pairs",
                            len(pv_strings), len(vi_pairs),
                        )
                except Exception as err:  # noqa: BLE001 — discovery never fatal
                    _LOGGER.debug(
                        "PV string discovery skipped (non-fatal): %s", err,
                    )
            else:
                _info("Energy Dashboard not configured or incomplete")
                # (#1208) the reader reads without one: say if that is sure
                self._sensor_reader.set_dashboard_answered(answered)

        except Exception as e:
            _LOGGER.warning("Failed to read Energy Dashboard: %s", e)

        # (#556) No Energy Dashboard — fall back to the explicitly
        # configured solar energy counter for daily-solar reconciliation.
        if not self._energy_dashboard_config:
            manual_counter = self.config.get("solar_energy_sensor")
            if manual_counter:
                self._energy_calculator.configure_solar_counters(
                    self.hass,
                    [manual_counter],
                    self.config.get("prefer_hardware_energy", True),
                )

        # (#658) daily-EV reconciliation against the wallbox counters. This was
        # parked for years because a midnight-resetting charger counter cannot be
        # compared ABSOLUTELY against a bucket that rolls at the charge deadline —
        # true, and no longer relevant: the reconciliation is delta-based now, and
        # a counter reset is just a reset (see ``_reconcile_ev_energy``). Power
        # integration is only "reliable enough" while SEM is running; the energy
        # this recovers is precisely the energy charged while it was not.
        self._energy_calculator.configure_ev_counters(
            self.hass,
            self._collect_ev_counter_entities(),
            self.config.get("prefer_hardware_energy", True),
            complete=self._ev_counters_cover_fleet(),
            owners=self._ev_counter_owners(),
            boxes=self._ev_counter_boxes(),
            guessed=self._ev_counters_guessed(),
        )

        # Log EV sensor configuration
        ev_power = self._sensor_reader.config.ev_power_sensor
        ed_ev = getattr(self._energy_dashboard_config, 'ev_power', None) if self._energy_dashboard_config else None
        _info(
            "EV sensors: ed_power=%s, config_power=%s",
            ed_ev, ev_power,
        )

        # Cold-start recovery flag (#274): if a source has an energy sensor but its
        # real-time power sensor couldn't be derived yet (the source integration
        # hadn't registered its entities when we ran), keep re-deriving each cycle.
        self._ed_resolve_pending = bool(
            self._energy_dashboard_config
            and self._energy_dashboard_config.power_resolution_incomplete()
        )

        self._check_module_growth()
        return self._energy_dashboard_config is not None

    def _align_battery_slots(self, dashboard_config: EnergyDashboardConfig) -> None:
        """(#1195) Put the per-battery lists in the order of the batteries
        just read (``battery_controls.align_battery_slots``). A loaded entry
        reloads when its battery list changed; at setup nothing is built."""
        entry = self.config_entry
        if entry is None:
            return
        try:
            from homeassistant.config_entries import ConfigEntryState
            align_battery_slots(
                self.hass, entry, self, battery_units(dashboard_config),
                running=getattr(entry, "state", None) is ConfigEntryState.LOADED,
                # (#1226) a first record: the slots stand in the old order
                before=battery_units_before_derive(dashboard_config))
        except Exception:  # noqa: BLE001 — a settings move never costs the read
            _LOGGER.warning("keeping battery settings with their batteries "
                            "failed (#1195)", exc_info=True)

    async def _save_cleared_battery_flip(self) -> None:
        """(#1375) The reader moved an old one-for-all battery flip off a home
        of several batteries: save that in the entry, as the flip service does
        (the reload skip armed first, so nothing restarts). The flag is
        cleared in memory only once the write is made; with no entry the
        request stays and is asked again next cycle."""
        reader = self._sensor_reader
        entry = self.config_entry
        if getattr(reader, "legacy_flip_cleared", False) is not True:
            return
        storage = self._storage
        if entry is None or storage is None:
            return
        # (#1375) a disk that refuses the write (full, read-only) is asked
        # again at most every 5 min, not every cycle: an immediate save is no
        # per-cycle write
        now = time.monotonic()
        last = vars(self).get("_flip_store_try_at")     # never a stand-in's attribute
        if isinstance(last, float) and now - last < _FLIP_STORE_RETRY_S:
            return
        self._flip_store_try_at = now
        # (#1375) The migrated locks and the marker reach the disk FIRST. The
        # flag goes only after that: a restart between the two must find the
        # flag set (and migrate once), never the flag gone with the old locks.
        storage.set_sign_state(reader.export_sign_state())
        basis = reader.export_battery_basis()
        if basis is not None:
            storage.set_battery_sign_basis(basis)
        if await storage.async_save_energy_now() is not True:
            return
        new_options = {**(entry.options or cast("dict[str, Any]", {})), "battery_sign_user_flip": False,
                       BATTERY_FLIP_SENSORS_KEY: []}
        self._skip_options_reload = dict(new_options)
        try:
            self.hass.config_entries.async_update_entry(entry, options=new_options)
        except Exception:  # noqa: BLE001 — a settings write never costs a cycle
            self._skip_options_reload = None
            if not getattr(self, "_flip_save_failed_said", False):
                self._flip_save_failed_said = True
                _LOGGER.warning("saving the cleared battery flip failed; "
                                "asking again next cycle (#1375)", exc_info=True)
            return
        raw = getattr(reader, "_raw_config", None)
        if isinstance(raw, dict):
            raw["battery_sign_user_flip"] = False
            raw[BATTERY_FLIP_SENSORS_KEY] = []
        reader.legacy_flip_cleared = False

    async def _retry_energy_dashboard_resolution(self) -> None:
        """Re-derive Energy Dashboard power sensors after a cold start (#274).

        On HA restart SEM can run its power-sensor derivation before the source
        integration (e.g. solax-modbus) has registered its entities, so the
        device-registry lookup finds nothing and every reading sits at 0 until the
        user manually reloads. Re-running the derivation each update cycle picks
        the sensors up the moment the source registers — no reload needed.

        Bounded by ``ED_RESOLVE_MAX_ATTEMPTS`` so a genuinely power-less setup
        (energy-only sensors) stops retrying instead of re-reading the energy
        prefs forever. ``async_initialize_energy_dashboard`` recomputes
        ``_ed_resolve_pending``, so this clears itself the cycle it succeeds.
        """
        if self._ed_resolve_attempts >= ED_RESOLVE_MAX_ATTEMPTS:
            self._ed_resolve_pending = False
            _LOGGER.warning(
                "Energy Dashboard power sensors still unresolved after %d attempts "
                "— giving up (check the source integration is loaded). #274",
                self._ed_resolve_attempts,
            )
            return
        self._ed_resolve_attempts += 1
        try:
            await self.async_initialize_energy_dashboard(quiet=True)
        except Exception as e:  # never let recovery break the update cycle
            _LOGGER.debug("Energy Dashboard re-resolution attempt failed: %s", e)
            return
        if not self._ed_resolve_pending:
            _LOGGER.info(
                "Energy Dashboard power sensors resolved on attempt %d — "
                "readings starting (#274)", self._ed_resolve_attempts,
            )

    async def async_initialize_load_management(self, config_entry: ConfigEntry) -> None:
        """Initialize load management after coordinator is set up."""
        # (#897) The constant, never a literal: a private fallback here kept
        # building a shedder after the install default was lowered.
        load_management_enabled = self.config.get(
            "load_management_enabled", DEFAULT_LOAD_MANAGEMENT_ENABLED)

        _LOGGER.debug("async_initialize_load_management called: enabled=%s", load_management_enabled)

        if load_management_enabled and not self._load_manager:
            try:
                from ..load_management import LoadManagementCoordinator

                _LOGGER.info("Creating LoadManagementCoordinator...")
                self._load_manager = LoadManagementCoordinator(self.hass, config_entry)
                # (#1084) from the first cycle, before the phase guard's sheds
                self._load_manager.decision_log = self.decision_log
                await self._load_manager.async_initialize()
                _LOGGER.info("LoadManagementCoordinator initialized with %s devices", len(self._load_manager._devices))
            except Exception as e:
                _LOGGER.warning("Failed to initialize load management: %s", e)
                self._load_manager = None
        elif not load_management_enabled and self._shed_orphans is None:
            # (#896) Off must not strand what SEM shed while it was on.
            try:
                from ..features.shed_ledger import OrphanRecovery
                helper = OrphanRecovery(self.hass, lambda: self._observer_mode)
                if await helper.async_start():
                    self._shed_orphans = helper
            except Exception as e:  # noqa: BLE001 — never costs a setup
                _LOGGER.warning("Shed recovery could not start: %s", e)

    def _get_initial_data(self) -> Dict[str, Any]:
        """Get initial data with defaults."""
        sem_data = SEMData()
        return sem_data.to_dict()

    # ── Layered-trace observability (1.7.5) ─────────────────────────────
    #
    # A READ-ONLY capture of this cycle's management→process→integration
    # chain into the trace ring buffer (dumped by the diagnose service).
    # It reads values the control layers already computed and NEVER feeds
    # anything back — so it cannot change a decision. The whole thing is
    # wrapped in try/except: observability must never break control.

    @property
    def _ev_taper_detector(self) -> "EVTaperDetector":
        """Primary charger's taper detector — COMPUTED, not swapped (#589
        Surface-B retirement).

        Returns the primary per-charger detector when the per-charger detectors
        exist; otherwise the default (the first-update restore window, before
        the per-charger loop has built them, and a bare single-charger install).
        Read-only: the ~30 call sites read or MUTATE the returned detector
        object (e.g. ``._full_detected = True``) — that still works, it mutates
        the resolved primary. The former per-cycle
        ``_ev_taper_detector = _ev_taper_detectors[primary_id]``
        reassignment (one of the two parallel per-charger swap surfaces) is
        gone: the primary is derived, so it can never drift out of sync.
        """
        devices = getattr(self, "_ev_devices", None)
        if devices:
            primary_id = next(iter(devices))
            det = self._ev_taper_detectors.get(primary_id)
            if det is not None:
                return det
        return self._ev_taper_detector_default

    @_ev_taper_detector.setter
    def _ev_taper_detector(self, value: Any) -> None:
        # Writes go to the default backing detector (construction + a test
        # harness that disables taper via ``= None``). When per-charger
        # detectors exist the getter still resolves the primary from them.
        self._ev_taper_detector_default = value

    def _reset_per_charger_estimate_state(self, cid: str, was_connected: bool,
                                          now_connected: Optional[bool] = None) -> None:
        """#708 — clear THIS charger's energy-accounted-SOC anchor and
        estimate-stop/resume flags on ITS OWN disconnect transition.

        ``_update_ev_intelligence`` resets the taper detector too, but only
        the PRIMARY charger's (``self._ev_taper_detector`` is computed from
        ``_ev_taper_detectors[primary_id]``), gated on the fleet-wide OR of
        every charger's connection state. #708 added steering-critical
        session fields (the SOC anchor) to the same detector class, so a
        secondary charger's stale anchor could otherwise survive into its
        next session and falsely cap the SOC target as already met. Call
        this from inside the per-charger loop with THIS charger's
        ``was_connected`` and ``now_connected`` (#1462: passed in, not
        swapped), so the reset is scoped correctly regardless of which
        charger is primary.
        """
        if now_connected is None:
            now_connected = self._last_ev_connected
        if not (was_connected and not now_connected):
            return
        det = (getattr(self, "_ev_taper_detectors", None) or {}).get(cid)
        if det is not None:
            det.reset_session()
        nm = getattr(self, "_notification_manager", None)
        if nm is not None:
            nm.clear_estimate_flags(flag_key=cid)

    @property
    def _ev_stalled_since(self) -> Optional[float]:
        """#589 Surface-A — this charger's stall timestamp, backed by the
        current PerChargerContext's durable state (``_current_pcc.state``).
        Out-of-loop (no active pcc) falls back to a default. Because the loop's
        context holds the ``_pcc_store[cid]`` object by reference, reads/writes
        mutate the stored per-charger object directly — no snapshot/write-back,
        so this field can't leak between chargers (the #315 class)."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast("Optional[float]", pcc.state.stalled_since)
        return self._ev_stalled_since_default

    @_ev_stalled_since.setter
    def _ev_stalled_since(self, value: Optional[float]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.stalled_since = value
        else:
            self._ev_stalled_since_default = value

    @property
    def _ev_enable_surplus_since(self) -> Optional[float]:
        """#589 Surface-A — enable-delay timer, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast("Optional[float]", pcc.state.enable_surplus_since)
        return self._ev_enable_surplus_since_default

    @_ev_enable_surplus_since.setter
    def _ev_enable_surplus_since(self, value: Optional[float]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.enable_surplus_since = value
        else:
            self._ev_enable_surplus_since_default = value

    @property
    def _ev_charge_started_at(self) -> Optional[float]:
        """#589 Surface-A — disable-delay hold timer, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast("Optional[float]", pcc.state.charge_started_at)
        return self._ev_charge_started_at_default

    @_ev_charge_started_at.setter
    def _ev_charge_started_at(self, value: Optional[float]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.charge_started_at = value
        else:
            self._ev_charge_started_at_default = value

    @property
    def _ev_last_change_time(self) -> Optional[Any]:
        """#589 Surface-A — reactive control timing, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return pcc.state.last_change_time
        return self._ev_last_change_time_default

    @_ev_last_change_time.setter
    def _ev_last_change_time(self, value: Optional[Any]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.last_change_time = value
        else:
            self._ev_last_change_time_default = value

    @property
    def _ev_reenable_attempts(self) -> int:
        """#589 Surface-A — consecutive failed re-enables, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast(int, pcc.state.reenable_attempts)
        return self._ev_reenable_attempts_default

    @_ev_reenable_attempts.setter
    def _ev_reenable_attempts(self, value: int) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.reenable_attempts = value
        else:
            self._ev_reenable_attempts_default = value

    @property
    def _ev_charge_refused(self) -> bool:
        """#589 Surface-A — "car full" latch, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast(bool, pcc.state.charge_refused)
        return self._ev_charge_refused_default

    @_ev_charge_refused.setter
    def _ev_charge_refused(self, value: bool) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.charge_refused = value
        else:
            self._ev_charge_refused_default = value

    @property
    def _ev_last_set_amps_ts(self) -> Optional[float]:
        """#589 Surface-A — solar stability timestamp, backed by _current_pcc.state."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            return cast("Optional[float]", pcc.state.last_set_amps_ts)
        return self._ev_last_set_amps_ts_default

    @_ev_last_set_amps_ts.setter
    def _ev_last_set_amps_ts(self, value: Optional[float]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None and pcc.state is not None:
            pcc.state.last_set_amps_ts = value
        else:
            self._ev_last_set_amps_ts_default = value

    @property
    def _ev_device(self) -> Optional[Any]:
        """#589 swap retirement — the ACTIVE charger's device.

        Inside the per-charger loop this resolves to ``_current_pcc.ev_dev``
        (so every downstream ``self._ev_device`` read — config lookup,
        adapter resolution, session tracking helpers — sees THIS charger);
        out-of-loop it falls back to the primary device set by
        ``__init__.py`` registration. Replaces the last ``_saved`` swap in
        ``PerChargerContext`` — with no restore left to forget, the
        #284/#315/#318 leak class is structurally closed.

        Writers (registration, discovery, the legacy session-tracking
        loop's manual swap) all run out-of-loop and land on the default
        backing; an in-context write targets the context object and dies
        with it."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None:
            return pcc.ev_dev
        return self._ev_device_default

    @_ev_device.setter
    def _ev_device(self, value: Optional[Any]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None:
            pcc.ev_dev = value
        else:
            self._ev_device_default = value

    @property
    def _cycle_vehicle_soc(self) -> Optional[float]:
        """#589 swap retirement — vehicle SOC for the ACTIVE charger.

        Inside the per-charger loop this resolves to ``_current_pcc.vehicle_soc``
        (seeded at ``__enter__`` with ``_own_vehicle_soc(cid)``: the charger's
        own car level, #1405); out-of-loop it falls back to the per-cycle
        value read from the main-settings ``vehicle_soc_entity`` — the first
        charger's car, read for a charger only through ``_own_vehicle_soc``.
        Replaces the ``_saved_vehicle_soc``
        snapshot/restore in ``PerChargerContext`` — the per-charger override
        dies with the context, so it cannot leak into the next charger."""
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None:
            return cast("Optional[float]", pcc.vehicle_soc)
        return self._cycle_vehicle_soc_default

    @_cycle_vehicle_soc.setter
    def _cycle_vehicle_soc(self, value: Optional[float]) -> None:
        pcc = getattr(self, "_current_pcc", None)
        if pcc is not None:
            pcc.vehicle_soc = value
        else:
            self._cycle_vehicle_soc_default = value

    def _collect_trace(self, sem_data: SEMData, power: PowerReadings, charging_context: ChargingContext) -> None:
        # ``charging_context`` reserved for a future management-layer capture.
        try:
            self._trace.begin(wall_iso=dt_util.now().isoformat())
            trace: Any
            trace = self._trace.current()
            self._trace_ev(trace, sem_data, power)
            self._trace_battery(trace, sem_data, power)
            self._trace_loads(trace, sem_data)
            self._trace_heat_pump(trace, sem_data)
            self._trace_perception(trace)
        except Exception as e:  # pragma: no cover - defensive
            _LOGGER.debug("trace capture failed (non-fatal): %s", e)
        finally:
            # commit even if a capture raised — the partial trace + its
            # mismatch streak still count (H1). commit() no-ops if no begin.
            self._trace.commit()

    def _trace_perception(self, trace: CycleTrace) -> None:
        """#589 — Perception-layer cross-checks (Layer 0): do the sign-corrected
        readings agree with the energy counters? Reads the observe-only sign
        audits (which already ran in read_power) and files one CrossCheck per
        signal, so a persistent sign/counter contradiction trips
        sem_layer_mismatch — the fault the three control layers cohere straight
        past because they all execute on the same mis-signed input. Read-only;
        never changes a reading or a decision.
        """
        reader = self._sensor_reader
        grid_fault = bool(
            getattr(reader, "_grid_sign_lock_contradiction", False)
            or getattr(reader, "_manual_grid_mismatch", False)
        )
        batt_fault = bool(getattr(reader, "_battery_sign_contradiction", False))
        # #590 — pre_debounced: the CounterCorrelationAudit behind these flags
        # already requires 5 consecutive contradiction votes; the trace health
        # engine must not stack its own >=3-cycle streak on top (one debounce).
        trace.cross_checks["grid_sign"] = CrossCheck(
            signal="grid_sign",
            status=LayerStatus.OK,
            detail="grid sign vs import/export counters",
            data={"agree": (not grid_fault)},
            pre_debounced=True,
        )
        # #647 — name the offending unit. On a multi-battery install "battery
        # sign disagrees" is not actionable; "b2 disagrees" points at one
        # inverter's power sensor.
        batt_bids = list(getattr(reader, "battery_sign_contradiction_bids", []) or [])
        trace.cross_checks["battery_sign"] = CrossCheck(
            signal="battery_sign",
            status=LayerStatus.OK,
            detail="battery sign vs charge/discharge counters",
            data={"agree": (not batt_fault), "batteries": batt_bids},
            pre_debounced=True,
        )
        # #661 — split-pair exclusivity. Judged at the netting site (the last
        # moment both raw sides exist); this only reports what the audits
        # already decided. ``health_check`` used to "check" this on the NETTED
        # readings, where max(0, ±x) had already made a contradiction
        # unrepresentable — so the fault had no way to reach the trace at all.
        pair_audits = dict(getattr(reader, "_split_pair_audits", None) or {})
        pair_faults = sorted(pid for pid, a in pair_audits.items() if a.flagged)
        trace.cross_checks["split_pair_exclusivity"] = CrossCheck(
            signal="split_pair_exclusivity",
            status=LayerStatus.OK,
            detail="split import/export and charge/discharge pairs are exclusive",
            data={"agree": (not pair_faults), "pairs": pair_faults},
            pre_debounced=True,
        )

    def _trace_ev(self, trace: CycleTrace, sem_data: SEMData, power: PowerReadings) -> None:
        st = trace.subsystem("ev")
        soc = round(float(getattr(power, "battery_soc", 0.0) or 0.0), 1)
        connected = bool(getattr(power, "ev_connected", False))
        try:
            night = bool(self.time_manager.is_night_mode())
        except Exception:
            night = None
        mgmt: dict[str, Any]
        mgmt = {"soc": soc, "connected": connected, "night": night}
        # (#1080) the closed-meter grant, only once it has ever been non-zero
        absorb = getattr(self, "_absorb_last", None)
        if absorb and absorb.get("grant_w"):
            mgmt["absorb"] = dict(absorb)
        st.management = LayerRecord(LayerStatus.OK, "policy inputs", mgmt)

        # (#961, from @RienduPre in #958) ``calculated_current`` is the FLEET canonical
        # budget — one number for the house, computed from the primary
        # charger's config — and it was published here under the name
        # ``commanded_amps``, directly beside a per-charger mode reason. On a
        # two-charger install those are about different things and nothing
        # said so, which is how a budget following the sun came to be read as
        # a control loop hunting. The budget keeps its own name; what SEM
        # actually ASKED each charger for is each device's own setpoint, the
        # same value ``sensor.sem_charger_<id>_commanded_current`` publishes.
        budget_amps = int(getattr(sem_data, "calculated_current", 0) or 0)
        reason = str(getattr(sem_data, "charging_strategy_reason", "") or "")
        budget = round(float(getattr(sem_data, "available_power", 0.0) or 0.0))
        per_charger = commanded_per_charger(getattr(self, "_ev_devices", None))
        amps = sum(per_charger.values()) if per_charger else budget_amps
        # (#961 review) Observer mode zeroes every setpoint on purpose
        # (_zero_charger_setpoints), so ``commanded_amps`` is honestly 0 there
        # — but the process layer must still say whether SEM WOULD charge, or
        # the observer rig this project verifies on loses the one signal it is
        # read for. The budget answers that when nothing is commanded.
        p_status = (LayerStatus.OK if (amps > 0 or budget_amps > 0)
                    else LayerStatus.IDLE)
        data = {
            "commanded_amps": amps,
            "budget_amps": budget_amps,
            "budget_w": budget,
        }
        fleet_ids = sorted(str(c) for c in (getattr(self, "_ev_devices", None) or {}))
        if len(fleet_ids) > 1:
            # Only a fleet needs the breakdown; a single charger's number is
            # already the whole story and a dict would just be noise. Gated on
            # the DEVICE count, not on how many parsed: a charger whose
            # setpoint could not be read must be visible by its absence from
            # the dict, not hidden by shrinking the fleet to one — and the
            # roster is published beside it (#961 review) so "absent" is
            # checkable without knowing the fleet from somewhere else.
            data["per_charger_amps"] = per_charger
            data["fleet_charger_ids"] = fleet_ids
        st.process = LayerRecord(p_status, reason, data)

        observed = round(float(getattr(power, "ev_power", 0.0) or 0.0))
        # Observer mode (global): SEM decided but does NOT command anything, so
        # there is no command to match against → match is N/A (never a false
        # mismatch). Uses the existing ``observer_mode`` flag.
        if getattr(self, "_observer_mode", False):
            st.integration = LayerRecord(
                LayerStatus.OK, "observer mode — not commanding",
                {"observed_w": observed, "commanded_amps": amps, "match": None},
            )
            return
        # match: we commanded a charge AND the car is plugged, but is it
        # actually drawing? (the flap linchpin). Unknowable (None) when we
        # aren't commanding or the car is disconnected.
        # real phases/voltage (M2 — a 1φ charger's nominal is far lower; a
        # hardcoded 3φ threshold false-mismatches every 1-phase install).
        # (#961 review) A FLEET's match cannot be one sum against one
        # phase/voltage pair. Amps do not add across chargers — a 1-phase box
        # and a 3-phase box mean different watts per amp — and the threshold
        # used ``self.config``'s single topology, necessarily the primary's.
        # The reviewer's case: a 1-phase charger drawing correctly and a
        # 3-phase charger STALLED at 0 W summed to a threshold the healthy one
        # cleared on its own, so the stall read OK. That is precisely the flap
        # this check exists to catch, so it is asked per charger, each against
        # its OWN topology and its OWN draw, and the fleet is degraded if any
        # charger is.
        # (#1476) Each against the phases it runs on NOW, not the configured
        # count: a charger SEM switched to one phase draws a third of what
        # three phases would, and a correct charge read as stalled.
        from .ev_phases import active_phases_of, running_phases
        per_match = ev_match_per_charger(
            getattr(self, "_ev_devices", None),
            getattr(power, "ev_power_per_charger", None),
            connected,
            int(self.config.get("ev_phases", 3) or 3),
            int(self.config.get("ev_voltage", 230) or 230),
            # unknown: the device's own (configured) count
            phases_for=lambda cid: active_phases_of(self, cid),
        )
        if per_match:
            verdicts = [v for v in per_match.values() if v is not None]
            match = (None if not verdicts else all(verdicts))
            stalled = sorted(c for c, v in per_match.items() if v is False)
        else:
            _pcfg = (self.config.get("ev_chargers") or [{}])[0]
            _pcfg = _pcfg if isinstance(_pcfg, dict) else {}
            match = ev_layer_match(
                amps, observed,
                running_phases(self, _pcfg.get("id") or "ev_charger", _pcfg),
                int(_pcfg.get("ev_voltage")
                    or self.config.get("ev_voltage", 230) or 230),
                connected,
            )
            stalled = []
        i_status = LayerStatus.OK if match in (None, True) else LayerStatus.DEGRADED
        detail = f"observed {observed:.0f}W"
        if stalled:
            detail += f" — not drawing: {', '.join(stalled)}"
        idata = {"observed_w": observed, "commanded_amps": amps, "match": match}
        if len(per_match) > 1:
            idata["per_charger_match"] = per_match
        st.integration = LayerRecord(i_status, detail, idata)

    def _trace_battery(self, trace: CycleTrace, sem_data: SEMData, power: PowerReadings) -> None:
        st = trace.subsystem("battery")
        soc = round(float(getattr(power, "battery_soc", 0.0) or 0.0), 1)
        status = getattr(sem_data, "status", None)
        reason = str(getattr(status, "battery_status", "") or "")
        charge_w = round(float(getattr(power, "battery_charge_power", 0.0) or 0.0))
        discharge_w = round(float(getattr(power, "battery_discharge_power", 0.0) or 0.0))
        # (#576) management layer — the battery's role in the ONE priority list,
        # so the trace explains who charges before whom this cycle.
        cr = getattr(self, "_cycle_reclaim", {}) or {}
        bp = cr.get("battery_priority")
        commanded = bool(cr.get("battery_commanded", False))
        prio_soc = float(self.config.get("battery_priority_soc", 30))
        role = battery_list_role(
            battery_priority=bp, battery_commanded=commanded,
            soc=soc, priority_soc=prio_soc, discharge_w=discharge_w,
        )
        st.management = LayerRecord(
            LayerStatus.OK, role,
            {"list_priority": bp, "reserve_soc": prio_soc,
             "reclaim_yielded_w": cr.get("reclaim_w", 0),
             # (#938) the charge power BEFORE the sun/import ceilings — a
             # night with 3000 here and 0 above reads "grid charge, not surplus".
             "reclaim_raw_w": cr.get("reclaim_raw_w", 0)},
        )
        # (#1201) the status word reads the shown power: with a dark unit of
        # two held, say what it adds, or the word and the watts below differ
        _held = getattr(power, "held_w", None)
        _held = _held.get("battery") if isinstance(_held, dict) else None
        st.process = LayerRecord(
            LayerStatus.OK, reason,
            {"soc": soc} if _held is None else {"soc": soc, "held_w": round(_held)})
        # match: an explicit force command must be observed (force_charge →
        # charging, force_discharge → discharging). Normal/idle → None.
        _bd = getattr(self, "_last_battery_decisions", None) or {}
        # (#1569) a forced op SEM could not send was never commanded
        _intents = {d.get("intent") for d in _bd.values() if not d.get("unsent")}
        b_intent = ("force_discharge" if "force_discharge" in _intents
                    else "force_charge" if "force_charge" in _intents else "normal")
        b_match = battery_layer_match(b_intent, charge_w, discharge_w)
        i_status = LayerStatus.OK if b_match in (None, True) else LayerStatus.DEGRADED
        st.integration = LayerRecord(
            i_status, "" if b_match in (None, True) else f"commanded {b_intent}, not observed",
            {"charge_w": charge_w, "discharge_w": discharge_w, "match": b_match},
        )

    def _trace_loads(self, trace: CycleTrace, sem_data: SEMData) -> None:
        sc = getattr(sem_data, "surplus_control", None)
        if sc is None:
            return
        total_dev = int(getattr(sc, "surplus_total_devices", 0) or 0)
        if total_dev == 0:
            return  # no controllable loads registered — nothing to trace
        st = trace.subsystem("loads")
        active = int(getattr(sc, "surplus_active_devices", 0) or 0)
        avail = bool(getattr(sc, "surplus_available", False))
        total_w = round(float(getattr(sc, "surplus_total_w", 0.0) or 0.0))
        dist_w = round(float(getattr(sc, "surplus_distributable_w", 0.0) or 0.0))
        alloc_w = round(float(getattr(sc, "surplus_allocated_w", 0.0) or 0.0))
        st.management = LayerRecord(
            LayerStatus.OK, "surplus policy",
            {"devices": total_dev, "surplus_available": avail},
        )
        p_status = LayerStatus.OK if active > 0 else LayerStatus.IDLE
        # (#576) show the battery-charge power the loads above the battery
        # reclaimed this cycle — the extra pool that let a pump run.
        _cr = getattr(self, "_cycle_reclaim", {}) or {}
        reclaim_w = int(_cr.get("reclaim_w", 0) or 0)
        st.process = LayerRecord(
            p_status, f"{active}/{total_dev} active",
            {"surplus_w": total_w, "distributable_w": dist_w,
             "allocated_w": alloc_w, "reclaim_w": reclaim_w,
             # (#938) what the pack was charging at before the sun/import
             # ceilings, and how long the import ceiling has been held.
             "reclaim_raw_w": int(_cr.get("reclaim_raw_w", 0) or 0),
             "import_held_s": int(_cr.get("import_held_s", 0) or 0),
             # (#1102) the import the loads carried this cycle.
             "loads_deficit_w": int(_cr.get("loads_deficit_w", 0) or 0)},
        )
        obs_mode = getattr(self, "_observer_mode", False)
        obs = "observer mode — not commanding" if obs_mode else f"{active} device(s) on"
        st.integration = LayerRecord(
            LayerStatus.OK, obs, {"active": active, "allocated_w": alloc_w, "match": None},
        )

        # (#576) per-device detail — "why didn't THIS device run?" answerable,
        # and each device's own commanded-vs-observed match feeds the watchdog.
        # Keyed "load:<name>". Skip the EV / heat pump (own subsystems) and
        # off-and-idle devices (noise). observed_on() reads the relay/mode, NOT
        # power — so a thermostat-satisfied heater (on @ 0 W) is not a fault.
        for did, dev in getattr(self._surplus_controller, "_devices", {}).items():
            if getattr(dev, "is_ev", False) or did == "heat_pump":
                continue
            mode = getattr(getattr(dev, "control_mode", None), "value", "surplus")
            is_active = bool(getattr(dev, "is_active", False))
            if mode == "off" and not is_active:
                continue
            dst = trace.subsystem(f"load:{getattr(dev, 'name', did)}")
            prio = int(getattr(dev, "priority", 0) or 0)
            dst.management = LayerRecord(
                LayerStatus.OK, f"prio {prio} · {mode}", {"priority": prio, "mode": mode},
            )
            try:
                draw = round(float(dev.get_current_consumption() or 0))
            except Exception:
                draw = 0
            pst = LayerStatus.OK if is_active else (
                LayerStatus.BLOCKED if mode == "off" else LayerStatus.IDLE)
            blocked = getattr(dev, "blocked_by_dependency", None)
            pdetail = ("on" if is_active else "mode off" if mode == "off"
                       else f"blocked: needs {blocked}" if blocked else "idle — no surplus / not its turn")
            dst.process = LayerRecord(
                pst, pdetail,
                {"rated_w": round(float(getattr(dev, "rated_power", 0) or 0)),
                 "sem_owned": bool(getattr(dev, "_sem_owned", False))},
            )
            try:
                observed_on = dev.observed_on() if hasattr(dev, "observed_on") else None
            except Exception:
                observed_on = None
            desired_on = is_active and bool(getattr(dev, "_sem_owned", False))
            d_match = None if obs_mode else device_layer_match(desired_on, observed_on)
            ist = LayerStatus.OK if d_match in (None, True) else LayerStatus.DEGRADED
            idetail = ("observer mode — not commanding" if obs_mode
                       else "commanded on, relay off" if d_match is False
                       else f"{'on' if observed_on else 'off'} · {draw}W")
            dst.integration = LayerRecord(
                ist, idetail,
                {"observed_on": observed_on, "draw_w": draw, "match": d_match},
            )

    def _trace_heat_pump(self, trace: CycleTrace, sem_data: SEMData) -> None:
        hp = getattr(sem_data, "heat_pump", None)
        if hp is None or not bool(getattr(hp, "heat_pump_registered", False)):
            return  # no heat pump configured — nothing to trace
        st = trace.subsystem("heat_pump")
        mode = str(getattr(hp, "heat_pump_mode", "normal") or "normal")
        sg = int(getattr(hp, "heat_pump_sg_ready_state", 2) or 2)
        boost = bool(getattr(hp, "heat_pump_solar_boost", False))
        st.management = LayerRecord(LayerStatus.OK, "hp policy", {"registered": True})
        st.process = LayerRecord(LayerStatus.OK, mode, {"solar_boost": boost})
        obs_mode = getattr(self, "_observer_mode", False)
        hp_match = None if obs_mode else heat_pump_layer_match(boost, sg)
        i_status = LayerStatus.OK if hp_match in (None, True) else LayerStatus.DEGRADED
        obs = ("observer mode — not commanding" if obs_mode
               else "boost commanded, relay not set" if hp_match is False
               else f"SG-Ready state {sg}")
        st.integration = LayerRecord(
            i_status, obs, {"sg_ready_state": sg, "match": hp_match},
        )

    def trace_recent(self, n: int = 30) -> list[dict[str, Any]]:
        """Serialised recent cycle traces for the diagnose service."""
        return self._trace.recent(n)

    def trace_latest_mismatch(self) -> dict[str, Any] | None:
        """Most recent layer-boundary fault, if any (health signal)."""
        return self._trace.latest_mismatch()

    def trace_health(self) -> dict[str, Any]:
        """Debounced health: is a layer-boundary mismatch persistent?"""
        return self._trace.health()

    def _zero_charger_setpoints(self) -> None:
        """Observer mode: command nothing — zero every charger's setpoint.

        ``commanded_current`` is published from each device's
        ``_current_setpoint``; left stale in observer mode, anything acting on
        that sensor (an external current-control bridge, a second SEM instance)
        would keep driving the charger. Zeroing makes SEM publish "not
        commanding" while it observes.

        ``_ev_devices`` is a ``{charger_id: device}`` dict — iterate VALUES, not
        keys. ``list(dict)`` yields the id strings, which have no
        ``_current_setpoint`` and crashed the whole update cycle (#542). The bug
        lay latent because this block never executed until the observer switch
        was un-broken.
        """
        devices = list((self._ev_devices or {}).values())
        if self._ev_device is not None and self._ev_device not in devices:
            devices.append(self._ev_device)
        for dev in devices:
            if dev is not None:
                dev._current_setpoint = 0.0

    def _sync_observer_mode_from_switch(self) -> None:
        """Backstop the observer flag from the switch entity each cycle.

        Only a DEFINITE ``on``/``off`` updates ``_observer_mode``. The switch is
        a CoordinatorEntity whose ``available`` flaps to False on any single
        failed update, so its state transiently reads ``unavailable``/``unknown``.
        Treating that as "not on" would clobber the value the switch pushed
        directly (see switch.py) back to False every cycle — silently
        re-enabling hardware control. So we hold the last known value across
        transient unavailability and only move on a real on/off.
        """
        observer_state = self.hass.states.get(ENTITY_OBSERVER_MODE_SWITCH)
        if observer_state is not None and observer_state.state in ("on", "off"):
            self._observer_mode = observer_state.state == "on"
        # getattr: `_sync_observer_mode_from_switch` is exercised on bare
        # stubs in tests (and the sync must never depend on the push).
        _push = getattr(self, "_push_observer_mode_to_devices", None)
        if _push is not None:
            _push()

    def _external_control_specs(self) -> Dict[str, Spec]:
        """(#1079) What the user set per device: ``charger:<id>`` for each
        charger (its own settings) and ``battery`` for the home battery."""
        specs: Dict[str, Spec] = {}
        for index, charger in enumerate(self.config.get("ev_chargers") or []):
            if not isinstance(charger, dict):
                continue
            mode = normalise_mode(charger.get("external_control_mode"))
            if mode == MODE_NONE:
                continue
            cid = charger.get("id") or f"ev_charger_{index}"
            entity = str(charger.get("external_control_indicator") or "")
            specs[f"charger:{cid}"] = Spec(
                mode, entity, friendly_name(self.hass, entity))
        mode = normalise_mode(self.config.get("battery_external_control_mode"))
        if mode != MODE_NONE:
            entity = str(self.config.get("battery_external_control_indicator") or "")
            specs["battery"] = Spec(
                mode, entity, friendly_name(self.hass, entity))
        return specs

    def _refresh_external_control(self) -> None:
        """(#1079) One look at every device with an external-control mode.
        Never raises: a bad setting must not stop a cycle."""
        book = getattr(self, "_external_control", None)
        if book is None:
            return
        from .repair_issues import (
            UNAVAILABLE_REPAIR_THRESHOLD_S, clear_external_write_seen,
            raise_external_write_seen)
        try:
            specs = self._external_control_specs()
            suspects: Dict[str, bool] = {}
            if specs:
                for key in specs:
                    if key.startswith("charger:"):
                        rec = (getattr(self, "_charger_reconcilers", None)
                               or {}).get(key[len("charger:"):])
                        suspects[key] = int(getattr(
                            rec, "_stop_commanded_while_drawing", 0) or 0
                        ) >= SUSPECT_STRIKES
                    else:
                        suspects[key] = any(
                            int(getattr(a, "write_not_taken_strikes", 0) or 0)
                            >= SUSPECT_STRIKES
                            for _bid, a in self._live_battery_adapters())
            _now_mono = time.monotonic()
            book.update(self.hass, specs, _now_mono, dt_util.now(),
                        suspects)
            # (#1479) A yield whose signal has not been read since the start
            # holds SEM's writes. Say so once, and louder once it has waited
            # as long as a missing sensor does before its Repair: a signal
            # that never loads (renamed, removed) keeps SEM's hands still.
            for key, spec in specs.items():
                waited = book.waiting_s(key, _now_mono)
                if waited is None:
                    continue
                long_wait = waited >= UNAVAILABLE_REPAIR_THRESHOLD_S
                log_on_change(
                    _LOGGER, f"external_control_wait:{key}",
                    logging.WARNING if long_wait else logging.INFO,
                    "%s: %s cannot be read%s — SEM holds its commands to "
                    "it until it can (yield to another party, #1479)",
                    key, spec.entity,
                    f" for {UNAVAILABLE_REPAIR_THRESHOLD_S // 60}+ minutes; "
                    "check the entity" if long_wait else " yet")
            # Every device SEM knows, not only those with a mode: a device
            # set back to none still gets its Repair cleared, and no memo is
            # needed to remember what was raised.
            known = ["battery"] + [
                f"charger:{c.get('id') or f'ev_charger_{i}'}"
                for i, c in enumerate(self.config.get("ev_chargers") or [])
                if isinstance(c, dict)]
            for key in known:
                name = key.split(":", 1)[-1] if ":" in key else "battery"
                if book.raising(key):
                    raise_external_write_seen(self.hass, key, name=name)
                else:
                    clear_external_write_seen(self.hass, key)
            # The seam's flag follows the book every cycle, both ways: a
            # device set back to none, or a charger that is not acted on this
            # cycle, never keeps a stale "yield".
            for cid, dev in list((getattr(self, "_ev_devices", None)
                                  or {}).items()):
                try:
                    dev.external_yield = (
                        not self._observer_mode
                        and book.yielding(f"charger:{cid}"))
                except AttributeError:
                    pass
        except Exception:  # noqa: BLE001 — a bad setting never stops a cycle
            _LOGGER.debug("external control refresh failed", exc_info=True)

    def external_yielding(self, key: str) -> bool:
        """(#1079) True while another party steers ``key`` and the user said
        SEM yields. ``charger:<id>`` or ``battery``."""
        book = getattr(self, "_external_control", None)
        return bool(book is not None and book.yielding(key))

    def _yields_charger(self, cid: str) -> bool:
        """(#1391) SEM sends this charger nothing this cycle: another party
        steers it and the user said SEM yields. Observer mode is not a
        yield (``_refresh_external_control``)."""
        return (not getattr(self, "_observer_mode", False)
                and self.external_yielding(f"charger:{cid}"))

    def _yield_or_stabilise(self, cid: str, decision: Any, view: Any, adapter: Any,
                            now_mono: float) -> Any:
        """(#1391) The stability layer for a charger SEM steers; for one it
        yields to another party, the yielded decision instead. SEM sends
        that charger nothing, so its start ladder, its "SEM starts charging"
        line and its amps would describe acts that never happen. Observer
        mode is not a yield (``_refresh_external_control``): it runs the
        charger's normal decision."""
        from .restart_hold import holding
        if holding(self, cid, now_mono):
            return decision     # (#1538) left as it is: nothing to smooth
        if self._yields_charger(cid):
            # (#1479) Only a yield SEM knows of forgets the charger's start
            # offers. While its signal is not read yet, SEM does not know
            # whether another party steers: the facts restored at the start
            # (#610 backoff, give-up streak) stay for a first "off". The
            # condition timers start again, since nobody watches them now.
            book = getattr(self, "_external_control", None)
            if (isinstance(book, ExternalControlBook) and book.waiting_s(
                    f"charger:{cid}", now_mono) is not None):
                self._charge_stability.restart_condition_timers(cid)
            else:
                self._charge_stability.stand_aside(cid)
            return yielded_charger_decision(decision)
        return self._charge_stability.filter(
            decision, view, adapter,
            **self._charge_stability_kwargs(),
            now_ts=now_mono,
        )

    def observer_withheld_commands(self) -> dict[str, Any]:
        """(#855, audit F7) THIS cycle's withheld hardware commands, keyed by
        device — the "exact service calls it withheld" half of the seam's
        promise. Collected from both discovery shapes, deduped by identity;
        devices with nothing withheld are dropped. Read by the observer
        switch's attributes beside would_decisions."""
        devs = list((getattr(self, "_ev_devices", None) or {}).values())
        single = getattr(self, "_ev_device", None)
        if single is not None and not any(d is single for d in devs):
            devs.append(single)
        out: dict[str, Any]
        out = {}
        for dev in devs:
            cmds = getattr(dev, "withheld_commands", None)
            if cmds:
                out[getattr(dev, "device_id", "?")] = list(cmds)
        # (#955) the meter's row, under the seam's own key — the exact
        # huawei_solar / number / select call the export guard would make.
        rows = getattr(self, "_export_withheld", None)
        if rows:
            out["export_guard"] = list(rows)
        return out

    def _push_observer_mode_to_devices(self) -> None:
        """(#855) Hand the flag DOWN to the single hardware seam.

        ``ControllableDevice.send`` is the one place a charger command
        reaches HA, and it is where observer mode is now honoured — so the
        devices have to know. Pushed every cycle rather than read at
        registration, because the switch can flip at any time and a device
        holding a stale ``False`` would actuate somebody's car.

        The withheld log is cleared on the same beat: it describes THIS
        cycle's suppressed commands, and a log that accumulates across
        cycles stops being an answer to "what would SEM do now".
        """
        obs = bool(getattr(self, "_observer_mode", False))
        # (coverage-audit F3) BOTH discovery shapes: the multi-charger dict
        # AND the legacy ``_ev_device`` slot. The late retry once filled only
        # that slot (#1136 now saves the find and setup builds it), so
        # iterating only the dict left a late-discovered charger holding
        # observer_mode=False forever —
        # masked today by actuate()'s older decision-level gate, which is
        # exactly the gate #855 wants to retire. Dedupe by identity: on a
        # normal install the fallback IS an entry of the dict.
        devs = list((getattr(self, "_ev_devices", None) or {}).values())
        single = getattr(self, "_ev_device", None)
        if single is not None and not any(d is single for d in devs):
            devs.append(single)
        # (#944) The same both-shapes walk links each CHARGER back to this
        # coordinator. The stand-down notification reaches the notifier
        # through ``_coordinator``, and the per-charger loop was the only
        # place that set it — so the late-discovered legacy ``_ev_device``
        # was never linked, and its notification died in silence (the split
        # F3 above closed for observer mode). Chargers only.
        for dev in devs:
            try:
                dev._coordinator = self
            except Exception:  # noqa: BLE001 — same contract as below
                continue
        # EVERY commandable device, not just the chargers. ``send()`` is the
        # one seam and it withholds only when the DEVICE knows, so a device
        # this push skips is a device that acts. Loads, climate and heat
        # pumps are protected on the per-cycle path by
        # ``reconcile_load(observer=...)`` one layer up — but the one-shot
        # Mode→Off handler in features/device_registry.py calls
        # ``deactivate()`` directly and lands straight on the seam. On .46 and
        # .175 that means a REAL load switching off while the rig reports it
        # is only watching, which is the single assumption those rigs rest on.
        sc = getattr(self, "_surplus_controller", None)
        for dev in list(getattr(sc, "_devices", {}).values() if sc else []):
            if not any(d is dev for d in devs):
                devs.append(dev)
        for dev in devs:
            try:
                dev.observer_mode = obs
                dev.withheld_commands = []
            except Exception:  # noqa: BLE001 — a device that cannot be
                continue       # told is left as it was, never crashed
        # getattr, like the push's own caller above: this method is exercised
        # on bare stubs in tests, and a stand-in must never crash a cycle.
        _readopt = getattr(self, "_readopt_on_leaving_observer", None)
        if _readopt is not None:
            _readopt(obs)

    def _readopt_on_leaving_observer(self, obs: bool) -> None:
        """(#1027) The cycle SEM starts commanding again takes the park back.

        A watching SEM adopts no charger park — taking one over is taking on
        the duty to hand the box back, and it cannot owe that. So the record
        stays on disk, and the first cycle after the switch goes off reads it.
        Without this, a rig watched for an hour and then took control of a
        box it did not know was parked: #935's hole, through the switch the
        user is invited to use. The pacer's rule, one layer over (#949).
        """
        prev = getattr(self, "_observer_mode_told_devices", None)
        try:
            self._observer_mode_told_devices = obs
        except Exception:  # noqa: BLE001 — a read-only stand-in in tests
            return
        if obs or prev is not True:
            return
        readopt = getattr(self, "_readopt_parked_chargers", None)
        if not callable(readopt):
            return
        try:
            readopt()
        except Exception as err:  # noqa: BLE001 — never fail a cycle on this
            _LOGGER.debug("park re-adoption not started: %s", err)

    def _sync_vacation_mode_from_switch(self) -> None:
        """Backstop the vacation switch flag from the entity each cycle (#594).

        Same contract as ``_sync_observer_mode_from_switch``: only a DEFINITE
        ``on``/``off`` updates the flag — transient unavailable/unknown holds
        the last known value (the switch also pushes directly, see switch.py).
        """
        vac_state = self.hass.states.get(ENTITY_VACATION_MODE_SWITCH)
        if vac_state is not None and vac_state.state in ("on", "off"):
            self._vacation_switch_on = vac_state.state == "on"

    def _compute_vacation_active(self) -> bool:
        """Vacation is active when EITHER source says so (#594).

        1. The optional external ``vacation_mode_entity`` (tunable config
           key, read per cycle): ``binary_sensor.*`` / ``input_boolean.*`` /
           ``switch.*`` are active while ``on``; ``calendar.*`` is ``on``
           exactly while an event is ongoing — same check covers all four.
        2. SEM's own ``switch.sem_vacation_mode``.
        """
        self._sync_vacation_mode_from_switch()
        if self._vacation_switch_on:
            return True
        ext_entity = self.config.get("vacation_mode_entity") or ""
        if ext_entity:
            ext_state = self.hass.states.get(ext_entity)
            if ext_state is not None and ext_state.state == "on":
                return True
        return False

    @staticmethod
    def _refresh_step_down(sc: Any, cfg: dict[str, Any]) -> None:
        """(#1323) Push each heat pump row's ``heat_pump_step_down`` onto
        its controller. Off for a row that does not name an action."""
        from ..devices.heat_pump_controller import step_down_action
        rows = [{"id": "heat_pump",
                 "heat_pump_step_down": (cfg or {}).get("heat_pump_step_down")}]
        # an additional unit's id, as the setup names it (#685/#990)
        rows += [{**r, "id": r.get("id") or f"heat_pump_{i + 2}"}
                 for i, r in enumerate((cfg or {}).get("heat_pumps") or [])
                 if isinstance(r, dict)]
        for row in rows:
            dev = sc.get_device(str(row["id"]))
            if dev is not None and hasattr(dev, "step_down_action"):
                dev.step_down_action = step_down_action(
                    row.get("heat_pump_step_down"))

    def _step_down_memos(self) -> Dict[str, Any]:
        """(#1323) ``{device_id: memo}`` for every load stepped down now."""
        out: Dict[str, Any] = {}
        for did, dev in (getattr(self._surplus_controller, "_devices", {}) or {}).items():
            memo_fn = getattr(dev, "step_down_memo", None)
            memo = memo_fn() if callable(memo_fn) else None
            if isinstance(memo, dict):
                out[str(did)] = memo
        return out

    def _setpoint_devices(self) -> Any:
        devs = getattr(self._surplus_controller, "_devices", None)
        return devs.items() if isinstance(devs, dict) else ()

    def _setpoint_memos(self) -> Dict[str, Any]:
        """(#1081) ``{device_id: memo}`` for every unit whose own setpoint SEM
        moved. A device not built yet keeps what is stored for it."""
        out = dict(self._storage.get_setpoint_memo_state()) if self._storage else {}
        for did, dev in self._setpoint_devices():
            out.pop(str(did), None)
            memo_fn = getattr(dev, "sp_memo", None)
            memo = memo_fn() if callable(memo_fn) else None
            if isinstance(memo, dict):
                out[str(did)] = memo
        return out

    async def _sweep_setpoint_memos(self) -> None:
        """(#1081) Seed each device's memo from the store once, then put back
        the setpoint of a unit SEM believes idle (a restart in a run, a write
        the seam held back). A failure here never costs a cycle."""
        if not self._storage:
            return
        try:
            stored = self._storage.get_setpoint_memo_state()
            for did, dev in list(self._setpoint_devices()):
                if getattr(dev, "_sp_seeded", True) is False:
                    dev.sp_adopt_memo(stored.get(str(did)))
                release = getattr(dev, "sp_release_orphan", None)
                if callable(release) and getattr(dev, "_sp_memo", None):
                    await release()
        except Exception:  # noqa: BLE001 — a memo sweep must not stop a cycle
            _LOGGER.debug("setpoint memo sweep skipped", exc_info=True)

    #: (#1323) the outlook is the mean over this many hours ahead
    _OUTLOOK_HOURS = 24

    def _outdoor_outlook_c(self) -> Optional[float]:
        """(#1323) The outdoor outlook in °C: the mean of the temperature
        forecast SEM already reads (#1082) over the next day, else what it
        measures now, else None. No new source and no new reader."""
        now = dt_util.now()
        ahead = now + timedelta(hours=self._OUTLOOK_HOURS)
        temps = []
        for start, t, kind in (getattr(self, "_temp_forecast", None) or []):
            if kind == "hourly":
                if now - timedelta(hours=1) <= start <= ahead:
                    temps.append(t)
            elif kind == "daily":
                # a day's row is the mean of its high and low (#1082): it
                # counts when its day overlaps the next 24 h
                if start <= ahead and start + timedelta(days=1) > now:
                    temps.append(t)
            # ``daily_high``: a day given by its high alone would read too
            # warm and lean every unit towards cooling — not used
        if temps:
            return sum(temps) / len(temps)
        return self._outdoor_temperature_or_none()

    def _stamp_outdoor_outlook(self) -> None:
        """(#1323) Hand the outlook to every unit that picks its season."""
        units = [d for d in (getattr(self._surplus_controller, "_devices", {}) or {}).values()
                 if callable(getattr(d, "update_season", None))
                 and getattr(d, "hvac_setting", "") == "by_forecast"]
        if not units:
            return
        outlook = self._outdoor_outlook_c()
        stored = None
        for dev in units:
            if getattr(dev, "_season_mode", None) is None:
                # a fresh unit (restart, rebuild): take up its stored season
                # first, so the dead band and the dwell go on
                if stored is None:
                    storage = getattr(self, "_storage", None)
                    try:
                        stored = storage.get_season_state() if storage else {}
                    except Exception:  # noqa: BLE001 — no store is no memo
                        stored = {}
                dev.restore_season(stored.get(str(dev.device_id)))
            dev.update_season(outlook)

    def _feed_cop_learners(self) -> None:
        """(#1081) Each heat pump with a heat meter learns its COP: once a
        cycle, the meter, the electricity SEM booked for that unit and the
        outdoor temperature go to ``cop_learner.observe``; a finished clock
        hour becomes one sample. Learning acts on nothing — the curve only
        counts when the user picks it (``cop_source`` "learned").

        Nothing is read and nothing stored for a unit without a heat meter.
        Electricity SEM only ESTIMATED (no power sensor or counter) is no
        reading: an hour on an estimate would teach the rated power's COP."""
        from . import cop_learner as _cl
        ctrl = getattr(self, "_surplus_controller", None)
        devs = [d for d in (getattr(ctrl, "_devices", {}) or {}).values()
                if hasattr(d, "cop_learned")]
        if not devs:
            return
        states = getattr(self, "_cop_learn_states", None)
        if states is None:
            storage = getattr(self, "_storage", None)
            try:
                states = storage.get_cop_learn_state() if storage else {}
            except Exception:  # noqa: BLE001 — no store is a fresh start
                states = {}
            self._cop_learn_states = states
        meters = [d for d in devs if getattr(d, "heat_energy_entity_id", None)]
        outdoor = self._outdoor_temperature_or_none() if meters else None
        # whole hours since the epoch: one id per real hour, DST or not
        hour_id = int(dt_util.now().timestamp() // 3600)
        calc = getattr(self, "_energy_calculator", None)
        for dev in devs:
            did = str(dev.device_id)
            meter = getattr(dev, "heat_energy_entity_id", None)
            if not meter:
                dev.cop_learned = []
                dev.cop_learn_summary = _cl.summary(None, has_meter=False)
                continue
            heat = energy_state_to_kwh(self.hass.states.get(meter))
            elec = None
            if calc is not None and getattr(dev, "daily_energy_is_measured", False):
                try:
                    _day = (getattr(dev, "_daily_runtime_meter_day", None)
                            or self.time_manager.get_current_meter_day_sunrise_based())
                    elec = calc.get_device_energy(did, _day)["lifetime_kwh"]
                except (AttributeError, KeyError, TypeError, ValueError):
                    elec = None
            # a meter blind since the last look booked nothing for that
            # time: the hour's electricity would read low and the COP high
            blind = float(getattr(dev, "daily_energy_blind_s", 0.0) or 0.0)
            if blind > float(getattr(dev, "_cop_blind_seen", blind)):
                elec = None
            dev._cop_blind_seen = blind
            try:
                watts = dev.observed_power_w()
            except Exception:  # noqa: BLE001 — an unread draw is "not running"
                watts = None
            rated = float(getattr(dev, "rated_power", 0) or 0)
            running = watts is not None and watts > max(100.0, 0.1 * rated)
            states[did] = _cl.observe(
                states.get(did), hour_id=hour_id, elec_kwh=elec,
                heat_kwh=heat, outdoor_c=outdoor, running=running,
                meter=str(meter),
                outdoor_age_s=(getattr(self, "_outdoor_temp_age_s", None)
                               if outdoor is not None else None))
            dev.cop_learned = _cl.learned_points(states[did])
            dev.cop_learn_summary = _cl.summary(states[did], has_meter=True)

    def _record_drift_rows(self, dev: Any, now: datetime) -> None:
        """(#1081) Restore a unit's stored drift rows once, then fold each
        finished free-running hour into them. RECORD ONLY — the plan reads
        none of it. A unit without a band has no such methods."""
        fold = getattr(dev, "drift_fold", None)
        if not callable(fold):
            return
        if getattr(dev, "_drift_restored", False) is not True:
            states = getattr(self, "_drift_states", None)
            if states is None:
                try:
                    states = self._storage.get_drift_state()  # type: ignore[union-attr]  # a None raises and is caught below
                except Exception:  # noqa: BLE001 — no store is a fresh start
                    states = {}
                self._drift_states = states
            dev.drift_restore(states.get(str(dev.device_id)), now)
        fold(now, self._outdoor_temperature_or_none)

    def _drift_memos(self) -> Dict[str, Any]:
        """(#1081) ``{device_id: memo}`` for every unit with drift rows."""
        out: Dict[str, Any] = {}
        for did, dev in (getattr(self._surplus_controller, "_devices", {}) or {}).items():
            memo_fn = getattr(dev, "drift_memo", None)
            memo = memo_fn() if callable(memo_fn) else None
            if isinstance(memo, dict):
                out[str(did)] = memo
        return out

    def _season_memos(self) -> Dict[str, Any]:
        """(#1323) ``{device_id: memo}`` for every unit with a season."""
        out: Dict[str, Any] = {}
        for did, dev in (getattr(self._surplus_controller, "_devices", {}) or {}).items():
            memo_fn = getattr(dev, "season_memo", None)
            memo = memo_fn() if callable(memo_fn) else None
            if isinstance(memo, dict):
                out[str(did)] = memo
        return out

    async def _apply_vacation_mode(self) -> bool:
        """Set the per-cycle vacation flag on the comfort-heating controllers
        and on every load that carries the comfort band (#594, #1344).
        (#1335) Layer 1 stops their comfort runs from the flag.

        Runs BEFORE ``SurplusController.update`` so this cycle's activation
        pass already sees the gate. SEM only stops ENCOURAGING: deactivation
        returns the heat pump to SG-Ready NORMAL (never BLOCKED) and the
        boiler to its own thermostat — frost/safety logic is untouched. EV,
        battery and loads without a comfort band are not touched.
        """
        vacation = self._compute_vacation_active()
        self._vacation_active = vacation
        devices = getattr(self._surplus_controller, "_devices", {})
        from ..devices.base import ComfortBandMixin
        for dev_id, dev in list(devices.items()):
            # (#1344) every device that carries the comfort band learns it
            # here, from this one read of the switch — the two controllers
            # and every load a user gave Keep at. Layer 1 decides what away
            # means for each (``away_pauses``).
            if dev is None or not (
                    dev_id in ("heat_pump", "hot_water")
                    or isinstance(dev, ComfortBandMixin)):
                continue
            dev.vacation = vacation
            if dev_id == "hot_water":
                dev.vacation_dhw_surplus = bool(
                    self.config.get("vacation_dhw_surplus", False)
                )
            # (#1335) Nothing is switched here. Layer 1 reads ``vacation``
            # every cycle: a comfort run stops through ``reconcile_load``
            # (anti-cycle, observer and the decision log apply), and the
            # optional hot-water dump keeps only free sun, re-targeted to
            # the minimum temperature by the tank itself (``target_stale``).
            # A missed edge (a restart while away) can no longer leave a
            # SEM-started run going.
        return vacation

    async def _async_update_data(self) -> Dict[str, Any]:
        """Update data from sensors and calculate derived values."""
        # Initialize storage on first update
        if self._storage is None and self.config_entry:
            self._storage = SEMStorage(self.hass, self.config_entry.entry_id)
            await self._storage.async_load()
            # Restore energy calculator state
            state = self._storage.export_energy_calculator_state()
            self._energy_calculator.restore_state(state)

            # Restore forecast tracker state
            forecast_state = self._storage.export_forecast_tracker_state()
            self._forecast_tracker.restore_state(forecast_state)

            # Restore consumption predictor state (#3)
            predictor_state = self._storage._daily_data.get("predictor", {})
            self._predictor.restore_state(predictor_state)

            # (#586) Device-runtime restore is deliberately NOT done here.
            # This first-refresh runs before the UnifiedDeviceRegistry is
            # initialised (see __init__.py:async_setup_entry), so no surplus
            # device exists yet and get_device() would find nothing — the
            # accrued "X/Y u op zon vandaag" progress would silently reset to
            # 0 on every restart. __init__ calls _restore_device_runtimes()
            # explicitly once the registry has (re-)registered the devices.

            # Restore EV session state (survives restarts)
            self._restore_ev_session_state()
            # (#1436) and the battery's, which a restart used to cut to 0
            self._restore_battery_session_state()

            # (#867) Restore the PV monthly history. Degradation compares a
            # month against the same month a year earlier and needs 13 of
            # them; a list that starts empty on every restart never gets
            # there, which is why the verdict read 0.0 on installs with
            # years of production.
            self._pv_analyzer.restore_state(
                self._storage.get_pv_performance_state())

            # Restore EV intelligence state (#106)
            ev_intel_state = self._storage.get_ev_intelligence_state()
            self._ev_taper_detector.restore_state(ev_intel_state)
            # (#756/P3) …and the whole per-charger fleet, EAGERLY. The
            # detectors used to be created+restored lazily inside the EV
            # cycle block, so the first boot tick computed the demand
            # signature's fullness term from an empty registry and
            # restamped a warm restored plan with "ask changed".
            self._restore_per_charger_detectors(ev_intel_state)

            # (#645) Restore the date the virtual-SOC daily decay last ran.
            # Must happen before the first rollover check, otherwise the
            # coordinator adopts today and the missed day is lost — exactly
            # the restart-spanning-midnight skip this fixes.
            self._restore_last_decay_date()

            # Restore sign-detection locks (#476 item 5) — without this
            # every restart re-learned grid/battery signs from possibly
            # ambiguous low-power samples and could lock the wrong sign
            # until the next reload.
            self._sensor_reader.restore_sign_state(
                self._storage.get_sign_state(),
                basis=self._storage.get_battery_sign_basis(),   # (#1208)
                fresh=self._storage.no_energy_file is True,     # (#1525)
            )

            # (#638 night 2) Restore the measured W/A — in-memory only,
            # every restart reset the energy packer to nameplate until
            # the car's next charge, and a deploy at 23:36 + a re-plan at
            # 23:46 yielded an EV demand the plan should have placed.
            self._restore_ev_wpa(self._storage.get_ev_wpa_state())
            # (#846) the per-setpoint W/A table — learned state that gates
            # behaviour is not allowed to die at boot; a charger it has never
            # been fed for replays itself from SEM's own recorded series.
            self._wpa_learner.restore(self._storage.get_wpa_learner_state())
            self._schedule_wpa_replay()
            self._restore_energy_plan(
                self._storage.get_energy_plan_state())
            # (#1575 r2) after the stash: the scheduler's own saved state
            # of this window replaces the stash's older verdict
            self._restore_scheduler_night(
                self._storage.get_battery_scheduler_state())
            # (#1085 Part B) a one-off override must still hold after a
            # reboot — nobody re-sets "don't charge tonight" at 2am.
            from . import plan_override as _po
            self._plan_overrides = _po.deserialize(
                self._storage.get_plan_overrides())
            # (#755) The night's outcome record restores beside the plan it
            # measures. A reboot mid-night that kept the plan but lost the
            # actuals would produce a night whose "took N kWh" starts at the
            # reboot — a quietly wrong number in the morning report and, worse,
            # a quietly wrong training sample.
            self._restore_demand_outcomes(
                self._storage.get_demand_outcome_state())

            # (#640) The legionella-timestamp restore MOVED to the hot_water
            # registration site in __init__.py — this first-refresh block runs
            # BEFORE the device exists, so restoring here was a no-op and every
            # restart forced a 65°C disinfection cycle (audit class 14).

            # Restore per-charger daily EV energy. It was in-memory only, so it reset to
            # 0 on every restart while the global daily_ev persisted — desyncing the
            # per-charger daily sensor AND (worse) the per-charger night-charge remaining,
            # which would let a charger re-charge its full target after a restart in a
            # multi-charger setup. Persisting it keeps each charger's start/stop on its
            # own delivered+target.
            self._restore_per_charger_daily(
                self._storage._daily_data.get("per_charger_daily", {}))

            # Restore daily flow accumulators (#282) — survives HA restart so
            # the new time-integrated flow_*_to_*_energy sensors don't rewind
            # mid-day. The flow_calculator checks the saved date against
            # today's and discards yesterday's snapshot automatically.
            flow_state = self._storage._daily_data.get("flow_accumulator", {})
            if isinstance(flow_state, dict):
                try:
                    self._flow_calculator.restore_flow_accumulator_state(flow_state)
                except (AttributeError, ValueError, TypeError) as e:
                    _LOGGER.debug("Flow accumulator restore skipped: %s", e)

            # (#967) The EV-intelligence seed reads 60 days of recorder
            # history. It used to run right here, inside the first update —
            # which setup waits for. Home Assistant cancels a setup that
            # overruns its start-up budget, and SEM then does not load at
            # all. It now runs from ``async_seed_from_recorder``, after HA
            # has started.

            # (#1079 review) This cycle's external-control reading must exist
            # BEFORE the startup restore below, or a battery yielded to
            # another party loses its limit to SEM on every restart — the
            # line below is otherwise a no-op the first cycle (fresh book).
            self._refresh_external_control()
            _yielded_at_startup = self.external_yielding("battery")
            # Ensure battery discharge limit is restored after restart
            # (protects against stale limit left by previous run)
            from .actuate_battery import restore_discharge_limit_on_startup
            await restore_discharge_limit_on_startup(
                self.hass, self.config, yielded=_yielded_at_startup)
            # (#1195) …and the limit of a battery taken out of the Energy
            # Dashboard while SEM was off. Its slot went at setup; the list
            # kept it before, and this restore lifted it. Each on its own: a
            # battery SEM no longer runs may not answer, and that must not
            # cost the start.
            for entity in getattr(self, "_dropped_battery_limit_entities", None) or []:
                try:
                    await restore_discharge_limit_on_startup(self.hass, {
                        **self.config, "battery_discharge_control_entity": "",
                        "battery_discharge_control_entities": [entity]},
                        yielded=_yielded_at_startup)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Could not lift the discharge limit of a battery no "
                        "longer in the Energy Dashboard (%s): %s (#1195)",
                        entity, err)
            self._dropped_battery_limit_entities: list[Any]
            self._dropped_battery_limit_entities = []

        # (#1081) a unit's own setpoint, remembered across a restart, and the
        # ones nobody's run is behind any more
        await self._sweep_setpoint_memos()

        # (#1085 Part B) Drop any override whose time is up, every cycle —
        # so a device that just lapsed reads as clear everywhere below,
        # and the persisted store does not grow forever.
        from . import plan_override as _po
        _now_override = dt_util.now()
        try:
            _purged_overrides = _po.purge_expired(self._plan_overrides, _now_override)
            if _purged_overrides != self._plan_overrides:
                self._plan_overrides = _purged_overrides
                if self._storage is not None:
                    self._storage.set_plan_overrides(_po.serialize(self._plan_overrides))
        except Exception:  # noqa: BLE001 — a bad override must not stop the cycle
            _LOGGER.warning("Plan overrides unreadable — cleared", exc_info=True)
            self._plan_overrides = {}

        # Run deployment health check once after startup
        if self._initial_update_done and not getattr(self, '_health_checked', False):
            self._health_checked = True
            issues = []
            if not self._ev_device and not self._ev_devices:
                issues.append("No EV charger registered")
            if not self._storage or not self._storage.is_loaded:
                issues.append("Storage not loaded")
            if self.hass.states.get(ENTITY_SOLAR_POWER) is None:
                issues.append("Solar power sensor missing")
            if issues:
                _LOGGER.warning("SEM health check: %s", "; ".join(issues))
            else:
                charger_names = [d.name for d in self._ev_devices.values()] if self._ev_devices else [self._ev_device.name if self._ev_device else "none"]
                _LOGGER.info("SEM health check: all OK (EV chargers: %s)", ", ".join(charger_names))

        # Read observer mode from switch entity (allows runtime toggle).
        # The switch ALSO pushes its state straight onto ``self._observer_mode``
        # (see switch.py) so a toggle takes effect immediately and even if this
        # entity_id ever changes; this per-cycle pull is the backstop.
        self._sync_observer_mode_from_switch()
        self._refresh_external_control()

        # #589 3a (publish isolation) — once the core snapshot is built we
        # alias it here; a failure in the ~550-line analytics/diagnostic
        # enrichment tail then degrades to core data instead of taking the
        # WHOLE coordinator UpdateFailed (every entity on all tabs stale).
        core_result = None
        # #589 — single injected clock for the charge-stability layer so all
        # timer comparisons within one coordinator cycle use the same ``now``.
        # Computed once here and threaded into both filter() call sites via
        # _charge_stability_kwargs(); this also feeds snapshot_timers() in
        # _save_ev_session_state so the persisted elapsed values are coherent
        # with the filter timestamps of the same cycle.
        _now_mono_cycle = time.monotonic()
        try:
            # Per-cycle caches — avoid redundant lookups within one 10s cycle (#52)
            # (#819) Re-apply the chosen source on the PER-CYCLE read —
            # this is the one that actually runs every cycle. Idempotent
            # when unchanged; a real change drops the cached source so
            # this read re-detects, which is what makes the picker apply
            # without reloading the entry.
            self._forecast_reader.set_preferred_source(
                self.config.get("solar_forecast_source"))
            self._cycle_forecast = self._forecast_reader.read_forecast()
            # (#1021) The grid operator's relay, read ONCE per cycle so the
            # plan, the signature and the load walk see one value.
            self._refresh_shed_signal()
            # Cache vehicle SOC (read in both _async_update_data and _determine_charging_strategy)
            _vehicle_soc_entity = self.config.get("vehicle_soc_entity", "")
            self._cycle_vehicle_soc = None
            if _vehicle_soc_entity:
                _soc_state = self.hass.states.get(_vehicle_soc_entity)
                if _soc_state and _soc_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    try:
                        self._cycle_vehicle_soc = finite_float(_soc_state.state)
                    except (ValueError, TypeError):
                        _LOGGER.debug("Vehicle SOC %s not numeric: %r (#259)", _vehicle_soc_entity, _soc_state.state)

            # Cold-start recovery (#274): re-derive Energy Dashboard power sensors
            # if they were unresolved at setup (source integration registered after
            # SEM). Bounded; clears itself once resolved. Runs BEFORE reading so the
            # very next read uses the recovered sensors.
            if self._ed_resolve_pending:
                await self._retry_energy_dashboard_resolution()

            # Step 1: Read power values from sensors
            power = self._sensor_reader.read_power()
            await self._save_cleared_battery_flip()      # (#1375)

            # Self-healing sign inversion: if balance goes negative with real
            # grid activity, the grid sign is wrong — auto-correct by flipping
            if power.grid_power != 0 and power.solar_power > 0:
                flipped = self._check_sign_flip(power)
                if flipped:
                    power = self._sensor_reader.read_power()

            # (#1499) Before setup has taken its module verdict, this cycle
            # forms one: on its reads, before any reader of it below.
            self._take_boot_presence()

            # (#1140) …and this cycle's reads are in: a sensor, battery entity
            # or device SEM no longer uses has nobody left to clear its Repair.
            try:
                self._sweep_orphan_repairs()
            except Exception:  # noqa: BLE001 — a Repair never costs a cycle
                _LOGGER.debug("orphan repair sweep failed", exc_info=True)
            # (#1188) A source the Energy Dashboard counts but SEM reads from
            # no sensor is told as a Repair, not only in the log.
            try:
                self._sensor_reader.report_unsourced_power(
                    waiting=self._ed_resolve_pending)
            except Exception:  # noqa: BLE001 — a Repair never costs a cycle
                _LOGGER.debug("missing power sensor report failed", exc_info=True)

            # (#638) One plug answer for the whole cycle. Runs on the
            # cycle's own reading, before any consumer — the state machine,
            # decide(), the plan tick, session tracking, the entities.
            self._confirm_ev_connection(power)
            # (#1509) …and whether a saved car level is this plug-in's,
            # before anything reads a car's level.
            self._note_plug_facts(power)

            # Smooth transient one-cycle home-consumption dips to 0 (#237).
            # Under a large load (EV ramp) the source sensors update on slightly
            # different cadences, so the energy balance momentarily clamps home to 0
            # for a single cycle. Hold the last positive value through brief dips.
            self._smooth_home_consumption(power)
            # (#1047) …and the figure SHOWN while an input of it reads dark.
            self._hold_shown_home(power)

            # Official Nord Pool core integration exposes its day-ahead
            # curve only via the get_prices_for_date action (no attribute
            # arrays, core#132856) — fetch it on the event loop before the
            # sync attribute-parsing below. (#1040) The calendar provider
            # reads its Schedule helper's week through the same hook.
            # Self-throttled inside the provider; no-op for every other
            # provider.
            _svc_refresh = getattr(
                self._tariff_provider, "async_refresh_service_prices", None,
            )
            if _svc_refresh is not None:
                try:
                    await _svc_refresh()
                except Exception as e:  # noqa: BLE001
                    _LOGGER.debug("Tariff service-price refresh failed: %s", e)

            # (#1087) a departure calendar's next event, same async hook.
            try:
                await self._async_refresh_calendar_departures()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("Calendar departure refresh failed: %s", e)

            # Update tariff rates before energy/cost calculation so cost accumulators
            # use the current rate for this cycle (fixes dynamic tariff mid-day bug)
            try:
                # (#1077) The tiered feed-in fee reads where this year's
                # export stands — the yearly export counter, persisted and
                # reset on 1 January by the energy calculator.
                self._tariff_provider.export_ytd_kwh = (
                    self._energy_calculator.export_year_to_date_kwh())
                _tariff = self._tariff_provider.get_tariff_data()
                self._energy_calculator._import_rate = _tariff.current_import_rate
                self._energy_calculator._export_rate = _tariff.current_export_rate
                if self._tariff_rate_warned:
                    _LOGGER.info("Tariff rate update recovered")
                    self._tariff_rate_warned = False
                self._check_price_repairs()
            except (ValueError, TypeError, AttributeError) as e:
                # Surface once at warning (#259): on failure cost calculations silently
                # keep using stale rates, so users get wrong cost feedback with no signal.
                # Warn on the first failure (and on recovery above); stay quiet otherwise.
                if not self._tariff_rate_warned:
                    _LOGGER.warning("Tariff rate update failed; using previous rates: %s", e)
                    self._tariff_rate_warned = True

            # (#1088) The grid's live CO2 intensity for the CO2-avoided books.
            try:
                self._energy_calculator.set_grid_co2_intensity(
                    self._grid_co2_reading(),
                    bool((self.config or {}).get(
                        CONF_CO2_LIVE_INTENSITY, DEFAULT_CO2_LIVE_INTENSITY)))
            except Exception as e:  # noqa: BLE001 — a CO2 read never costs a cycle
                _LOGGER.debug("Grid CO2 read failed: %s", e)
                self._energy_calculator.set_grid_co2_intensity(None, False)
            # (#1085 Part A) the forecast half, for the 24-48h plan card —
            # reads self._grid_co2_status, just populated above.
            try:
                self._maybe_refresh_co2_forecast()
            except Exception as e:  # noqa: BLE001 — a forecast read never costs a cycle
                _LOGGER.debug("Grid CO2 forecast read failed: %s", e)

            # Step 2a: Compute instantaneous power flows FIRST. v1.7.0
            # reorder — the autarky + cost-savings calculators need the
            # flow-attributed values (``solar_to_home``, ``grid_to_home``
            # etc.) so we can distinguish "grid → home" from "grid →
            # battery". Without this, autarky on HA-PROD was reading 0 %
            # any time the battery had been overnight-grid-charged
            # (raw ``daily_grid_import`` includes the battery-bound
            # slice; the flow attribution doesn't).
            self._attach_charger_priorities(power)
            power_flows = self._flow_calculator.calculate_power_flows(power)

            # Step 2b: Calculate energy from power integration. The
            # solar-self-consumed cost-savings accumulator inside
            # ``calculate_energy`` now uses ``power_flows.solar_to_home
            # + solar_to_ev`` directly instead of the legacy
            # subtraction heuristic. See the note inside the function.
            # (#812) devices on their own tariff take their share of this
            # cycle's import in the same booking
            try:
                self._stage_device_tariffs()
            except Exception:  # noqa: BLE001 — the books never cost a cycle
                _LOGGER.debug("device tariff staging skipped", exc_info=True)
            energy = self._energy_calculator.calculate_energy(power, power_flows)
            # (#1185) …and the readings and flows the books split by: a
            # dark input's held watts, not its 0 W (bug class 58). The flow
            # rows, the session splits, the night audit and the flow
            # entities take these; the health check and the battery-night
            # recorder check the cycle's own flows against its raw power.
            book_power = self._energy_calculator.book_power
            if not isinstance(book_power, PowerReadings):
                book_power = power
            book_flows = self._energy_calculator.book_flows
            if not isinstance(book_flows, PowerFlows):
                book_flows = power_flows

            # Step 2c: Time-integrate the per-cycle flows into daily
            # kWh totals. ``energy_flows.grid_to_home + grid_to_ev``
            # feeds the autarky calculator below.
            energy_flows = self._flow_calculator.integrate_energy_flows(
                book_flows, self.update_interval.total_seconds(),  # type: ignore[union-attr]  # a None raises and is caught below
            )
            # (#1324) With meters set up the split adds up to the day's rows,
            # on one base all day (#1382). The integrator keeps its raw sums;
            # only the published copy fits.
            _day_totals = getattr(self._energy_calculator, "calendar_day_totals", None)
            _day_totals = (_day_totals(getattr(self._flow_calculator, "flow_day", None))
                           if callable(_day_totals) else None)
            if isinstance(_day_totals, dict):
                from .flow_calculator import fit_flows_to_totals
                energy_flows = fit_flows_to_totals(energy_flows, _day_totals)
            # (#1382) a published daily flow never steps back within its day
            from .flow_calculator import hold_published_flows
            _calc = self._energy_calculator
            energy_flows, _calc.published_flows = hold_published_flows(
                energy_flows, getattr(_calc, "published_flows", None),
                getattr(self._flow_calculator, "flow_day", None))

            # Step 3: Calculate costs and performance. ``performance``
            # gets ``energy_flows`` so autarky uses the
            # flow-attributed grid-to-consumption rather than raw
            # grid_import.
            costs = self._energy_calculator.calculate_costs(energy)
            performance = self._energy_calculator.calculate_performance(
                power, energy, energy_flows,
            )

            # Step 4.5: Update session tracking (before charging decisions)
            # Multi-charger (#112): track sessions for each charger (#1462)
            self._track_charger_sessions(power, book_flows)

            # Step 4.5: Battery session tracking. (#1185) The books' watts.
            self._update_battery_session_tracking(book_power)
            self._save_battery_session_state()   # (#1436)

            # Step 4.6: EV taper detection and intelligence (#106)
            ev_intelligence = self._update_ev_intelligence(power, energy)
            self._last_ev_intelligence = ev_intelligence  # For notifications (#106)

            # Step 4.7: The energy plan stamp/replan trigger — BEFORE the
            # charging decisions (#638 night 3). The EV chain used to run
            # first, so the cycle in which a car connected was decided
            # against the stale plan: a 10 s `active` blip in observer mode;
            # against real hardware, an enable command taken straight back.
            # The plan's authority begins at the stamp — the stamp must come
            # before the first decision that reads it. Inputs (`power`,
            # `energy`) exist since Step 2; the scheduler's decision it
            # reads is last cycle's either way (the battery pipeline runs
            # later in both orderings).
            # (#1509 round 3) …and AFTER the steps above, so the plan reads
            # the car as the decisions do: a new level is taken in by the
            # taper step (its measured ceiling), a plug-in or unplug by the
            # session step, today's kWh per charger by both. Before them, a
            # car that read 2 % lower was planned on the old level while the
            # decision charged on the new one, for one cycle at the dear rate.
            self._energy_plan_tick(power, energy)

            # (``energy_flows`` was already computed up at step 2c so
            # ``calculate_performance`` could feed the autarky calculator
            # with flow-attributed grid_to_home + grid_to_ev. The
            # legacy step-5 ``integrate_energy_flows`` call here was
            # removed in v1.7.0 to avoid double-integration.)

            # Step 6: Build the charging context. The canonical EV budget
            # is computed inside (#282 unification, Phase B+D) and cached
            # on the coordinator as ``self._cycle_ev_budget`` for the
            # actuator to read on the same cycle. The previous step-6
            # ``calculate_available_power`` + ``calculate_charging_current``
            # bare-variable pair was dead-code after Phase B (their result
            # was passed in and ignored) and has been removed.
            await self._ensure_export_guard()   # (#955) before anything reads it
            charging_context = self._build_charging_context(power, energy)
            # (#1530) The night lane: is the fleet's night charge on this
            # cycle. The loop below asks it; the state name is only said
            # from it, for the screen, and gates nothing. (#1553) Open
            # until the last charger has its own "At least".
            night_lane = self._read_night_lane(charging_context, energy, power)
            charging_state = self._state_machine.update_state(
                charging_context, night_lane)
            # (#1084) what this cycle knew, for every command it changes
            self._stamp_decision_inputs(power, charging_context, energy)

            # Step 7.5a: Unified EV control via CurrentControlDevice
            # (#1130) The pack's assist offered this cycle — read later by
            # the battery clamp and the loads. Reset here too, so a cycle
            # that skips the charger loop never carries the last one's.
            self._assist_committed_w_per_cycle = 0.0
            # Evaluate the dual-source phase guard once per cycle before any
            # charger decision can reach an adapter.  The resulting state is
            # cached for every charger and for diagnostics publication.
            from .active_phase_guard import update_active_phase_guard
            if self.config.get("phase_guard_enabled", False):
                phase_guard_snapshot = update_active_phase_guard(self)
                await self._notification_manager.notify_phase_guard_transition(
                    phase_guard_snapshot,
                    enabled=True,
                )

            # Multi-charger (#112): control each charger in priority order
            if not self._ev_device and not self._ev_devices:
                await self._retry_ev_device_with_backoff()

            # Observer mode = read-only: command NOTHING to the chargers. The
            # decide/actuate blocks below are already gated by observer_mode,
            # but the published ``commanded_current`` is derived from each
            # device's ``_current_setpoint`` (sensor at coordinator.py:2230),
            # which would go STALE in observer mode — and anything acting on
            # that sensor (an external current-control bridge automation, a
            # second SEM instance) would keep driving the charger. So zero
            # every setpoint here: SEM then clearly publishes "not commanding"
            # while it observes. (#536 — HA-TEST's keba bridge automation drove
            # the real KEBA via the stale setpoint despite observer mode.)
            if self._observer_mode:
                self._zero_charger_setpoints()

            # (#764) The observer cut is at the WRITE, not here. Everything
            # below — adapters, views, decide(), the plan gate, the peak
            # cascade — runs for real under observer; ``actuate`` is handed
            # ``observer=`` and records what it WOULD command instead of
            # commanding it. Gating the block itself (the pre-#764 shape)
            # meant the executor half of #638 could not be simulated at all:
            # no adapter, no decision, nothing to observe.
            if self._ev_devices:
                # Multi-charger (#112): night targets. There is exactly ONE
                # solar allocator across chargers and it is
                # ``_solar_committed_w_per_cycle`` below — each charger's
                # decision subtracts what higher-priority chargers actually
                # committed. A second priority cascade
                # (``SurplusController.distribute_ev_budget`` →
                # ``pcc.budget_w``) used to run here every solar cycle with
                # its own 60 s / 500 W hysteresis; nothing ever read its
                # output. Deleted in #651 — do not reintroduce a parallel
                # per-charger budget without deleting this one.
                num_chargers = len(self._ev_devices)

                # Night target: use per-charger targets if configured (#193).
                # The lane is open while a charger waits for a cheap hour too
                # (#247), so a waiting charger can still re-plan.
                self._night_target_per_charger_map = {}
                # Per-charger night plans are rebuilt inside the loop each
                # night cycle; clear first so day cycles (and chargers whose
                # target was reached) don't serve yesterday's stale plan to
                # the per-charger today_plan composer (#464).
                self._night_plan_per_charger = {}
                if num_chargers >= 1 and night_lane.open:
                    # (#629 slice 1) per-charger night-need computation
                    # extracted to ev_night_targets.build_night_target_map.
                    from .ev_night_targets import build_night_target_map
                    self._night_target_per_charger_map = build_night_target_map(
                        self, energy,
                    )
                    # Backward compat: set the old scalar for single-value reads
                    self._night_target_per_charger = None

                sorted_chargers = sorted(
                    self._ev_devices.items(),
                    key=lambda x: x[1].priority,
                )
                # Shared night peak budget (#274/H1): chargers are sized in
                # priority order against one peak headroom; reset the running
                # commitment before the loop.
                self._night_committed_w = 0.0
                # Step 6: shared solar surplus budget across per-charger loop.
                # Each charger's decide(view) sees solar_committed_w reflecting
                # higher-priority chargers' already-committed surplus, so
                # two solar_only chargers don't each think they can have ALL
                # the surplus.
                self._solar_committed_w_per_cycle = 0.0
                # (#864) …and the peak slot's twin. One slot budget serves
                # the whole house, so a second charger must see what the
                # first was already offered — without this each charger
                # claimed the entire allowance and two landed 69 % over
                # target on review.
                self._peak_committed_w_per_cycle = 0.0
                # (#878) …and the pack's. One battery serves the fleet,
                # so the assist a senior charger was offered must not be
                # offered again to the next.
                self._assist_committed_w_per_cycle = 0.0
                # (#885) The pack's assist cap for this cycle, read once —
                # the ceiling on what chargers AND Tier-1 loads may take
                # between them, and the cap on any single reservation.
                from .surplus_controller import (
                    build_senior_view,
                    surplus_reserved_w as _surplus_reserved_w,
                    tier1_battery_reserved_w as _tier1_reserved_w,
                )
                from dataclasses import replace as _dc_replace
                from ..consts.core import (
                    DEFAULT_BATTERY_ASSIST_MAX_POWER as _DEF_ASSIST_MAX,
                )
                _assist_allowance_w = float(
                    self.config.get("battery_assist_max_power")
                    or self.config.get("super_charger_power")
                    or _DEF_ASSIST_MAX
                )
                # Same ``getattr`` guard every other reader of the
                # controller uses — a partially-built coordinator in a
                # test must reserve nothing rather than raise.
                _sc = getattr(self, "_surplus_controller", None)
                _tier1_devices = (
                    _sc.get_devices_sorted() if _sc is not None else ()
                )
                # (#885) Every charger id, so the reservation walk cannot
                # count a CHARGER as a load. A charger's claim already
                # cascades through solar_committed_w / assist_committed_w;
                # reserving for it as well bills the same watts twice.
                # get_devices_sorted() filters them via managed_externally
                # and both registration sites set it — but that invariant
                # lives in other files, so this does not rely on it.
                _charger_ids = set((self._ev_devices or {}).keys())
                _legacy_ev: Any
                _legacy_ev = getattr(self, "_ev_device", None)
                if _legacy_ev is not None:
                    _charger_ids.add(cast(str, getattr(_legacy_ev, "device_id", None)))
                # (#885) The sun a senior load may still claim. Capped at the
                # real headroom so a reservation can never exceed what the
                # roof is producing; an active load is already inside
                # ``home_consumption_power`` and so is already subtracted.
                _solar_headroom_w = max(0.0, float(
                    getattr(power, "solar_power", 0.0) or 0.0)
                    - float(getattr(power, "home_consumption_power", 0.0) or 0.0))
                # (#1435) What an idle load ranked above a charger gets in
                # the load pass, built once: the headroom without the pack's
                # charge unless the load ranks above a pack that yields it
                # (#576), the load pass's filter and offset, and (#1434) the
                # pack a "Solar + battery" load could add to its start,
                # before any charger took a share — each on the load pass's
                # own Tier-1 gates.
                _fs = getattr(self, "_cycle_fleet_state", None)
                _senior_view = build_senior_view(
                    self.config,
                    solar_w=getattr(power, "solar_power", 0.0),
                    home_w=getattr(power, "home_consumption_power", 0.0),
                    charge_w=getattr(power, "battery_charge_power", 0.0),
                    soc=getattr(power, "battery_soc", None),
                    soc_known=bool(getattr(power, "battery_soc_known", True)),
                    battery_priority=getattr(_fs, "battery_priority", None),
                    battery_commanded=bool(getattr(_fs, "battery_commanded", False)),
                    dynamic_floor_pct=(
                        (getattr(self, "_planning_evidence", None) or {})
                        .get("battery_dynamic_floor_pct")),
                    grid_closed=bool(getattr(
                        (getattr(self, "_sink_verdicts", None) or {}).get(
                            "grid_export"), "state", "open") == "closed"),
                    price_level=getattr(_fs, "tariff_level", None),
                    controller=_sc,
                )
                _pack_for_loads_w = _senior_view.pack_w
                # (#1435) What each charger took this cycle, by rank: a
                # senior ranked below it never gets that power.
                self._charger_takes_per_cycle: list[Any]
                self._charger_takes_per_cycle = []
                # v1.6.9: per-charger effective states are captured below
                # so the notification dispatch can fire per charger.
                # Reset before the loop so a removed charger's stale
                # state doesn't fire on the next cycle.
                self._effective_states_per_charger = {}
                self._offers_per_charger = {}
                # Reset the fleet-level commanded-amps tracker so the
                # stall path can tell "SEM isn't asking for charge this
                # cycle" from "SEM asked but EV refused" (see comment on
                # ``_last_commanded_amps_fleet`` in __init__).
                self._last_commanded_amps_fleet = 0
                # Pre-cache the per-charger configs once for the night
                # gate below — inline lookup is the same pattern other
                # branches use here. (#277 Phase B)
                _chargers_by_id = {
                    (c.get("id") or "ev_charger"): c
                    for c in (self.config.get("ev_chargers") or [])
                    if isinstance(c, dict)
                }
                for cid, ev_dev in sorted_chargers:
                    # Per-charger gate (#193): skip chargers whose mode
                    # opts out of night/grid charging. Pre-#277 Phase B
                    # this read ``switch.sem_charger_<cid>_night_charging``
                    # directly; post-B the named mode is authoritative —
                    # ``solar_only`` and ``off`` skip; the other three
                    # modes participate.
                    if night_lane.open:
                        per_cfg = _chargers_by_id.get(cid, {})
                        if self._night_gate_skips(cid, per_cfg, _now_override):
                            # #740 night sibling: skip means "no night
                            # budget", not "no supervision" — a box that
                            # auto-starts masterless at night must still
                            # be converged to stopped by its reconciler.
                            try:
                                await self._police_opted_out_charger(
                                    cid, ev_dev, per_cfg, power,
                                )
                            except Exception as _pol_exc:  # noqa: BLE001
                                _LOGGER.warning(
                                    "night-gate police failed for %s: %s",
                                    cid, _pol_exc,
                                )
                            continue  # mode opts this charger out of night

                    # v1.6.7: the swap/restore dance that used to live
                    # inline here as ``saved = {...}`` + a final
                    # ``finally`` block is now owned by
                    # ``PerChargerContext``. Everything in this block is
                    # the per-charger computation that was already
                    # specific to this iteration (SOC entity read, Min/Max
                    # remaining, night plan, etc.) — it stays inline for
                    # v1.6.7 and migrates onto the context object in
                    # v1.6.8/v1.6.9.
                    pcc = PerChargerContext.for_charger(
                        self, cid, ev_dev,
                        chargers_by_id=_chargers_by_id,
                        power=power,
                    )
                    with pcc:
                        # Set per-charger night target (#193). The
                        # scalar ``_night_target_per_charger`` is read by
                        # downstream methods that still expect it; the
                        # per-charger map drives the in-loop math.
                        per_charger_target = getattr(
                            self, '_night_target_per_charger_map', {},
                        ).get(cid)
                        if per_charger_target is not None:
                            self._night_target_per_charger = per_charger_target

                        # Per-charger SOC target and surplus limit (#215).
                        # ``_cycle_vehicle_soc`` is a pcc-dispatching
                        # property (#589), seeded by ``__enter__`` with
                        # THIS charger's own car level
                        # (``_own_vehicle_soc``, #1404/#1405): its own
                        # sensor (dark = no level, which plans the full
                        # pack, ``_calculate_remaining_need``); the
                        # main-settings one only for the first charger
                        # with none of its own. Never another car's level.
                        charger_cfg = pcc.charger_cfg
                        # Ceiling (Max) gates surplus; floor (Min) drives night top-up (#245).
                        # #351 M9 — capture the per-charger SOC into a
                        # local before the calls so both reads see the
                        # same value. Pre-fix both calls read
                        # ``self._cycle_vehicle_soc`` directly — fine
                        # under the current synchronous path, but a
                        # latent re-entry hazard mirroring the #345
                        # disagreement-class pattern.
                        cycle_soc_local = self._cycle_vehicle_soc
                        per_remaining = self._calculate_remaining_need(
                            energy, cycle_soc_local, charger_cfg, bound="max"
                        )
                        per_remaining_floor = self._calculate_remaining_need(
                            energy, cycle_soc_local, charger_cfg, bound="min"
                        )
                        # Surplus stops at this charger's Max ceiling (default full) (#245)
                        per_target_reached = per_remaining <= 0.1
                        charging_context.soc_limit_active = per_target_reached
                        charging_context.daily_target_reached = per_target_reached
                        charging_context.remaining_ev_energy = per_remaining
                        charging_context.night_target_kwh = (
                            per_charger_target
                            if per_charger_target is not None
                            else per_remaining_floor
                        )

                        # Per-charger deadline + tariff plan (#246/#247): recompute
                        # for THIS charger and pick its effective night state. Each car
                        # can have its own deadline / tariff toggle, so the displayed
                        # (primary) state isn't authoritative for the rest.
                        effective_state = charging_state
                        charging_context.night_deadline_amps = 0
                        charging_context.night_deadline_active = False
                        charging_context.night_tariff_wait = False
                        charging_context.night_deadline_reachable = True
                        charging_context.night_departure_floor = False
                        # (#638) Reset with the rest of the night inputs, not
                        # inside the branch below: ``decide()`` reads it at the
                        # bottom of every iteration, and a plan left over from
                        # a previous cycle would hold a charger the planner is
                        # no longer speaking about.
                        plan = None

                        # Per-charger off-mode override (v1.6.3 hotfix follow-up).
                        # The global ``charging_state`` is derived from the primary
                        # charger only — the multi-charger loop needs to correct it
                        # per charger so an OFF primary doesn't bleed its terminate
                        # into the other chargers. See the helper for details.
                        # (#629 slice 4) mode resolution + mismatch diagnostic
                        # extracted to ev_night_targets.resolve_per_charger_mode.
                        from .ev_night_targets import resolve_per_charger_mode
                        per_mode = resolve_per_charger_mode(self, cid, charger_cfg)
                        effective_state = self._apply_per_charger_off_override(
                            charging_state, per_mode
                        )
                        _night_state = night_lane.open
                        # (#1308) *Finish by departure*: the one plan made
                        # by day, in the gap after the night end.
                        _gap = (not _night_state
                                and self._departure_gap_for(charger_cfg))
                        # (#1402) A charger whose mode does not charge at
                        # night is here only through a one-off Start now
                        # (``_night_gate_skips``). It runs always_max, which
                        # ignores the plan: no night plan, no plan row and no
                        # "target not reachable" notice for it.
                        _night_capable = self._mode_allows_night_charging(charger_cfg)
                        # Set for every charger, here: a value left from the
                        # charger before would be read below as this one's.
                        pc_target = charging_context.night_target_kwh
                        if (_night_state and _night_capable) or _gap:
                            if pc_target > 0.1:
                                plan = self._compute_night_plan(
                                    charger_cfg, pc_target, energy, night_over=_gap)
                                # (#638 G4) the joint energy plan's overlay,
                                # written onto the SAME NightChargePlan the
                                # private planner produced so every downstream
                                # consumer (context fields, the tri-state
                                # resolve, decide()) sees one consistent
                                # decision. UNCOVERED → both signals are
                                # no-ops and the plan is untouched. The
                                # reactive guarantees stay senior: a forcing
                                # deadline or an unreachable floor is never
                                # gated (see ev_overlay).
                                try:
                                    from .energy_plan_actuation import apply_ev_overlay
                                    from .ev_phases import running_phases
                                    _gate = self._energy_plan_gate(f"ev:{cid}")
                                    # Same measured W/A the demand was packed
                                    # with — floor amps derived from the same
                                    # power model the plan promised.
                                    _wpa = self._ev_watts_per_amp(
                                        cid, charger_cfg, power)
                                    # (#1415) one helper reads every flag
                                    # off THIS charger's plan and writes it.
                                    apply_ev_overlay(
                                        plan, _gate,
                                        remaining_kwh=pc_target,
                                        watts_per_amp=_wpa,
                                        min_amps=int(charger_cfg.get("ev_min_current") or 6),
                                        max_amps=int(charger_cfg.get("ev_max_current")
                                                       or DEFAULT_MAX_CHARGING_CURRENT),
                                        # (#904) block watts → amps by the
                                        # learned ladder, not one bucket.
                                        wpa_table=self._wpa_table_for(cid),
                                        nominal_wpa=(
                                            float(running_phases(self, cid, charger_cfg))
                                            * float(charger_cfg.get("ev_voltage") or 230)),
                                        # (#1415) a peak limit or a phase
                                        # guard: no departure wait
                                        rate_capped=self._ev_rate_capped(),
                                    )
                                except Exception:  # noqa: BLE001 — overlay must
                                    # never break the night path; UNCOVERED-by-
                                    # crash equals "no plan", the safe direction.
                                    _LOGGER.debug(
                                        "#638 G4 EV overlay skipped",
                                        exc_info=True)
                                self._night_plan_per_charger[cid] = plan
                                charging_context.night_deadline_amps = plan.deadline_amps
                                charging_context.night_top_up_amps = plan.top_up_amps
                                charging_context.night_deadline_active = plan.deadline_active
                                charging_context.night_tariff_wait = plan.should_wait_for_cheap
                                charging_context.night_deadline_reachable = plan.reachable
                                charging_context.night_departure_floor = bool(
                                    getattr(plan, "to_departure", False))
                                await self._maybe_warn_unreachable_deadline(cid, charger_cfg, plan)
                        if _night_state and _night_capable:
                            # (#629 slice 3) the tri-state resolution is pure —
                            # see ev_night_targets.resolve_night_effective_state.
                            from .ev_night_targets import resolve_night_effective_state
                            effective_state = resolve_night_effective_state(
                                effective_state, charging_state, pc_target, plan,
                                ChargingState.NIGHT_CHARGING_ACTIVE,
                                ChargingState.TARIFF_WAITING_FOR_CHEAP,
                                ChargingState.NIGHT_TARGET_REACHED,
                            )
                        elif _night_state:
                            # (#1402) Let in by Start now only: its mode has no
                            # night charge, so the state is its own, not the
                            # fleet's. It reads "charging" once the decision
                            # charges (``night_state_after_decision``).
                            effective_state = ChargingState.NIGHT_DISABLED

                        # v1.6.14: write the effective state to ``pcc``;
                        # ``__exit__`` persists it into
                        # ``self._effective_states_per_charger`` so the
                        # post-loop ``_send_notifications`` dispatch sees
                        # the per-charger state. Writing through pcc
                        # makes the AST lint enforceable: no callsite
                        # outside the loop touches the parallel dict
                        # directly.
                        pcc.effective_state = effective_state

                        # ─── arch/multi-charger-primary: the new pipeline IS the actuator ───
                        # Build ChargerView → decide(view) → actuate(decision, adapter).
                        # The legacy _execute_ev_control is no longer authoritative
                        # for the per-charger loop. Every per-charger decision and
                        # command flows through this single pipeline.
                        #
                        # The structural payoff: the strategy/state-machine
                        # disagreement class (#346) cannot exist by construction —
                        # decide() is the only place a per-charger decision is made.
                        # Brand quirks (KEBA's 6A min, self-resume — #315/#346/#353)
                        # live entirely in ChargerAdapter, not in the actuator.
                        from .actuate import actuate
                        from .active_phase_guard import yield_override_reason
                        from .build_view import build_charger_view
                        from .charger_adapters import adapter_for
                        from .decide import decide as decide_v2

                        # Per-cycle adapter cache: KebaAdapter holds last_intent
                        # state used by is_self_charging(); recreating it each
                        # cycle would lose the self-resume detection. Stored on
                        # the coordinator keyed by charger_id.
                        adapter_cache = getattr(self, "_charger_adapters", None)
                        if adapter_cache is None:
                            adapter_cache = {}
                            self._charger_adapters = adapter_cache
                        adapter = adapter_cache.get(cid)
                        if adapter is None or adapter._device is not ev_dev:
                            adapter = adapter_for(ev_dev)
                            adapter_cache[cid] = adapter

                        # Per-charger reconciler (#392): owns convergence (idempotent idle/off,
                        # drift correction, failsafe heartbeat). Cached for the charger's life
                        # like the adapter — it holds transition state.
                        rec_cache = getattr(self, "_charger_reconcilers", None)
                        if rec_cache is None:
                            rec_cache = {}
                            self._charger_reconcilers = rec_cache
                        reconciler = rec_cache.get(cid)
                        if reconciler is None:
                            from .charger_reconciler import (
                                DEFAULT_IDLE_DISABLE_THRESHOLD,
                                ChargerReconciler,
                            )
                            reconciler = ChargerReconciler(
                                charger_id=cid,
                                heartbeat_s=float(getattr(ev_dev, "watchdog_refresh_interval_s", 5.0)),
                                idle_disable_threshold=DEFAULT_IDLE_DISABLE_THRESHOLD,
                            )
                            rec_cache[cid] = reconciler

                        # PR A — pass the same resolved per-charger target that
                        # the legacy state machine path above used
                        # (charging_context.night_target_kwh, lines 1287, 1323).
                        # Pre-fix this passed per_remaining_floor which can
                        # differ from per_charger_target, causing decide() to
                        # see 0.6 kWh remaining while the state machine path
                        # saw 0.05 — the resulting "Night mode - Target reached"
                        # sensor display vs CHARGE_AT_AMPS intent mismatch
                        # observed live on PROD 2026-06-01.
                        decide_target_kwh = (
                            charging_context.night_target_kwh
                            if charging_context.night_target_kwh is not None
                            else per_remaining_floor
                        )
                        try:
                            # (#1381 D22) a Now ends when its car leaves: the
                            # next car plugged in never inherits full power
                            self._now_follow_car(
                                cid, _now_car_gone(self, power, charger_cfg, cid))
                            _view_mode = _po.charger_mode_for(
                                self._plan_overrides, cid, per_mode, _now_override)
                        except Exception:  # noqa: BLE001 — a bad override is no override
                            _view_mode = per_mode
                        view = build_charger_view(
                            self._cycle_fleet_state,
                            charger_id=cid,
                            # #576 — this charger's slot in the one list (drag
                            # override wins immediately via the priority store).
                            ev_priority=self._ev_priority_for(cid),
                            wpa_table=self._wpa_table_for(cid),
                            # (#1412) the phases SEM set or measured
                            active_phases=self._active_phases_for(cid),
                            # (#899) a redirect the meter contradicted stays
                            # off for the rest of this plug-in.
                            redirect_allowed=not bool(getattr(
                                getattr(pcc, "state", None), "redirect_vetoed", False)),
                            # (#1411) the thin-sun rule's prices and forecast
                            thin_sun=_thin_sun_of(self, cid, charger_cfg),
                            charger_cfg=charger_cfg,
                            mode=_view_mode,
                            daily_ev_kwh=self._charger_daily_kwh(cid, energy),
                            target_kwh=decide_target_kwh,
                            deadline_amps=int(charging_context.night_deadline_amps or 0),
                            departure_floor=bool(getattr(charging_context, "night_departure_floor", False)),
                            top_up_amps=int(getattr(charging_context, "night_top_up_amps", 0) or 0),
                            # (#638) The planning layer's verdict, as a typed
                            # field. Its predecessor rode along in
                            # ``charger_cfg`` as ``_tariff_wait``, where two of
                            # the three night modes never saw it — and on
                            # 2026-08-06 this charger finished half an hour
                            # before its own planned window opened.
                            plan=verdict_from_night_plan(plan),
                            # #678 — the ceiling the adapter will clamp to.
                            # Without it decide reads ``ev_max_current`` off a
                            # per-charger dict that never carries the key and
                            # falls back to 32 A, over-crediting the cascade.
                            hardware_max_a=getattr(adapter, "max_current_a", None),
                            # (#885) Solar in the ONE device order too. The
                            # accumulator carries what higher-priority
                            # CHARGERS took; the reservation carries what
                            # higher-ranked LOADS are about to take. Without
                            # the second term the load pass simply ran later
                            # in the cycle, so a junior charger spent the sun
                            # before a senior load was ever asked.
                            solar_committed_w=(
                                float(self._solar_committed_w_per_cycle)
                                + _surplus_reserved_w(
                                    _tier1_devices,
                                    below_priority=self._ev_priority_for(cid),
                                    available_w=_solar_headroom_w,
                                    exclude_ids=_charger_ids,
                                    pack_w=_pack_for_loads_w,
                                    senior=_dc_replace(
                                        _senior_view,
                                        taken=tuple(self._charger_takes_per_cycle)),
                                )
                            ),
                            # (#885) One pack, spent in the ONE device
                            # order. Two things are already claimed before
                            # this charger may touch the battery: what
                            # higher-priority CHARGERS took (the running
                            # accumulator), and what Tier-1 LOADS ranked
                            # above it in the same drag list are going to
                            # want. Before this the loads were simply
                            # evaluated later in the cycle, so every
                            # charger drained the pack first regardless of
                            # the slot the user dragged it to.
                            # (#864/#885) the slot cascade, now per-charger
                            # for the same reason as its two siblings.
                            peak_committed_w=float(
                                self._peak_committed_w_per_cycle),
                            assist_committed_w=(
                                float(self._assist_committed_w_per_cycle)
                                + _tier1_reserved_w(
                                    _tier1_devices,
                                    below_priority=self._ev_priority_for(cid),
                                    allowance_w=_assist_allowance_w,
                                    exclude_ids=_charger_ids,
                                    sun_w=_solar_headroom_w,
                                    pack_w=_pack_for_loads_w,
                                    senior=_dc_replace(
                                        _senior_view,
                                        taken=tuple(self._charger_takes_per_cycle)),
                                )
                            ),
                            night_deliverable_kwh=self._night_deliverable_kwh(charger_cfg),
                            # #548 — max-SOC ceiling (bound="max"); stops surplus
                            # charging at the car's max SOC, in every mode.
                            soc_ceiling_reached=per_target_reached,
                        )
                        decision = decide_v2(view)
                        # (#1412) the decision's own source, before any layer
                        # below re-stamps the reason: the phase tick asks it
                        # whether the grid pays for this charge
                        _decide_code = decision.reason_code
                        _note_thin_sun(                          # (#1411)
                            self, cid, decision, sun_w=_spare_sun_of(view),
                            is_night=bool(view.fleet.is_night))
                        from .active_phase_guard import filter_charger_decision
                        from . import charger_owner as _owner
                        # (#1391) A charger SEM yields to another party
                        # gets no start ladder and shows no act of SEM's.
                        _yielded = self._yields_charger(cid)

                        def _plan_override_step(d: Any, cid: str = cid) -> Any:
                            try:
                                from . import plan_override as _po
                                return _po.apply_to_charger_decision(
                                    self._plan_overrides, cid, d, _now_override)
                            except Exception:  # noqa: BLE001 — a bad override is no override
                                _LOGGER.debug("plan override read skipped for %s",
                                              cid, exc_info=True)
                                return d

                        def _restart_step(d: Any, cid: str = cid, view: ChargerView = view,
                                          adapter: ChargerAdapter = adapter,
                                          reconciler: Any = reconciler,
                                          charger_cfg: dict[str, Any] = charger_cfg,
                                          _yielded: bool = _yielded) -> Any:
                            # (#1538) a car that charged through a restart
                            # is left as it is until SEM can decide
                            from .restart_hold import step as _hold_step
                            try:
                                return _hold_step(
                                    self, cid, d, view, adapter, reconciler,
                                    charger_cfg=charger_cfg, power=power,
                                    now=_now_mono_cycle, yielded=_yielded,
                                    skipped=_po.skips_charger(
                                        self._plan_overrides, cid, _now_override))
                            except Exception:  # noqa: BLE001 — a failed look is no wait
                                _LOGGER.warning(
                                    "restart wait skipped for %s", cid, exc_info=True)
                                return d

                        async def _phase_step(decision: Any, cid: str = cid,
                                              charger_cfg: dict[str, Any] = charger_cfg,
                                              adapter: ChargerAdapter = adapter, view: ChargerView = view,
                                              _decide_code: str = _decide_code,
                                              _yielded: bool = _yielded) -> Any:
                            # (#804 Phase B/C) The phase sequencer may hold
                            # the decision at IDLE while a switch walks its
                            # stop→switch→settle sequence. AFTER the safety
                            # gate on purpose: the tick only ever weakens a
                            # CHARGE into IDLE and passes emergency stops
                            # untouched. (#1391) Not for a charger another
                            # party steers: SEM plans no phases for a box it
                            # does not drive.
                            if _yielded:
                                return decision
                            from .restart_hold import holding
                            if holding(self, cid, _now_mono_cycle):
                                return decision     # (#1538) no switch: it stops the car
                            return await self._phase_switch_tick(
                                cid, charger_cfg, decision, view.power,
                                _now_mono_cycle,
                                setpoint_a=int(float(getattr(
                                    getattr(adapter, "_device", None),
                                    "_current_setpoint", 0) or 0)),
                                # (#1008) never ask for three phases the
                                # meter cannot pay for this quarter hour.
                                peak_allowed_w=getattr(
                                    view.fleet, "peak_slot_allowed_w", None),
                                # (#1015) the device that can set its phases
                                # by one current per phase, when it can
                                device=getattr(adapter, "_device", None),
                                # (#1412) no sun to judge by: the charger
                                # goes back to its configured phases
                                is_night=bool(getattr(
                                    view.fleet, "is_night", False)),
                                source_code=_decide_code,
                                # (#1407) the phases that carry the charge,
                                # by the charger's own current on each
                                leg_phases=self._charger_leg_phases(
                                    cid, getattr(adapter, "_device", None),
                                    view.power.power_w),
                                # (#1423) a dark 0 W is no "at rest": the
                                # reconciler's own reading of this charger
                                adapter=adapter,
                            )

                        # (#1381, charger owner S3) The chain, in the order
                        # it has always run — lowest precedence first, the
                        # safety gate last so nothing bridges or ramps
                        # around its stop, the sequencer after it because it
                        # only weakens a charge. ``resolve`` keeps the trail
                        # of who changed the decision.
                        decision, _trail = await _owner.resolve(decision, [
                            (_owner.SRC_PLAN_SKIP, _owner.CommandClass.USER,
                             _plan_override_step),
                            (_owner.SRC_RESTART, _owner.CommandClass.PLAN,
                             _restart_step),
                            # Hysteresis stability layer (#461 flapping) or
                            # the yield: BEFORE state display + actuation so
                            # the sensor, strategy and contactor agree.
                            (_owner.SRC_STABILITY, _owner.CommandClass.SUN,
                             lambda d, cid=cid, view=view, adapter=adapter:  # type: ignore[misc]  # the defaults bind this pass's values
                             self._yield_or_stabilise(
                                 cid, d, view, adapter, _now_mono_cycle)),
                            (_owner.SRC_PHASE_GUARD, _owner.CommandClass.SAFETY,
                             lambda decision, adapter=adapter, view=view, cid=cid,  # type: ignore[misc]  # the defaults bind this pass's values
                             charger_cfg=charger_cfg:
                             filter_charger_decision(
                                 self, decision, adapter=adapter, power=view.power,
                                 # (#804 B4d) the live phase belief — a 3→1
                                 # switch tightens the per-phase clamp at once.
                                 believed_phases=getattr(
                                     self, "_phase_believed", {}).get(cid),
                                 # (#1420) its "lower before the stop" switch
                                 charger_cfg=charger_cfg)),
                            (_owner.SRC_PHASE_SEQUENCER,
                             _owner.CommandClass.HARD_LIMIT, _phase_step),
                        ])
                        _owner.note_trail(self, cid, _trail)
                        # Track the highest commanded current across the
                        # fleet so the stall-detection path (line ~3725)
                        # can distinguish "SEM idle, EV at 0W is correct"
                        # from "SEM commanding, EV refused → really full".
                        if decision.commanded_amps > self._last_commanded_amps_fleet:
                            self._last_commanded_amps_fleet = decision.commanded_amps
                        # (#1011) per charger, this cycle's decided offer (set,
                        # not max) — the signal the declined-start check reads,
                        # available in observer mode where the write is withheld.
                        self._last_commanded_amps_per_charger[cid] = int(
                            decision.commanded_amps or 0)
                        # (#762) transition-gated — 833 identical idle
                        # lines per day on .175.
                        log_on_change(
                            _LOGGER, f"decide_ev:{cid}", logging.DEBUG,
                            "decide %s mode=%s → intent=%s amps=%d budget=%.0fW :: %s",
                            cid, per_mode, decision.intent.value,
                            decision.commanded_amps, decision.budget_w, decision.reason,
                        )
                        # Fleet-level strategy display: only the PRIMARY
                        # charger may write it, and it writes BOTH fields.
                        # Pre-fix every loop iteration overwrote
                        # ``charging_strategy`` (last charger won) while
                        # ``charging_strategy_reason`` kept the primary's
                        # value — RienduPre's dump showed strategy from
                        # charger 2 ("always_max …") next to reason from
                        # charger 1 ("off mode …"). Per-charger detail
                        # lives in ``charger_<id>_charging_state``.
                        _fleet_primary_cid = self.primary_charger_id()
                        # (#1084) …and every charger's own, published as
                        # ``charger_<id>_strategy`` beside its state.
                        if not isinstance(getattr(
                                self, "_strategy_per_charger", None), dict):
                            self._strategy_per_charger = {}
                        self._strategy_per_charger[cid] = decision.reason
                        if cid == _fleet_primary_cid:
                            charging_context.charging_strategy = decision.reason
                            charging_context.charging_strategy_reason = decision.reason
                            charging_context.charging_strategy_reason_code = str(getattr(decision, "reason_code", "") or "")
                            charging_context.charging_strategy_reason_params = dict(getattr(decision, "reason_params", None) or {})
                        # Reflect decision into the effective_state sensor
                        # (for dashboards that read sem_charging_state).
                        #
                        # PR A — preserve night-specific states set above.
                        # The pre-decide block at lines 1316-1338 already
                        # computed the correct effective_state for night
                        # operation (NIGHT_TARGET_REACHED /
                        # TARIFF_WAITING_FOR_CHEAP / NIGHT_CHARGING_ACTIVE).
                        # Only overwrite when the global charging_state is a
                        # solar / non-night state — otherwise the night state
                        # wins. Pre-fix the intent-derived state unconditionally
                        # clobbered NIGHT_TARGET_REACHED with
                        # SOLAR_CHARGING_ACTIVE.
                        from ..consts.states import NIGHT_STATES as _NIGHT_STATES
                        from .charger_types import ChargerIntent as _CI
                        if effective_state in _NIGHT_STATES:
                            # (#1402) The night state above came from the
                            # SAVED mode's plan; a one-off override reaches
                            # only decide(). Say it again from the decision
                            # where the decision ignores that plan: Start
                            # now (always_max) charging, or a skipped night.
                            try:
                                _skipped = _po.skips_charger(
                                    self._plan_overrides, cid, _now_override)
                            except Exception:  # noqa: BLE001 — a bad override is no override
                                _skipped = False
                            from .ev_night_targets import night_state_after_decision
                            effective_state = night_state_after_decision(
                                effective_state, mode=_view_mode,
                                charging=decision.intent in (
                                    _CI.CHARGE_AT_AMPS, _CI.CHARGE_MAX),
                                skipped=_skipped,
                                no_car=view.power.car_absent is True,
                            )
                        else:
                            # (#1403) CHARGE_MAX reads "Charging at full
                            # power", not "Battery assist" (#548 target too).
                            from .decide import solar_state_from_decision
                            effective_state = solar_state_from_decision(
                                decision.intent,
                                soc_ceiling_reached=bool(getattr(
                                    view, "soc_ceiling_reached", False)),
                            )
                            # Cosmetic: if we're commanding a charge but the car
                            # isn't actually drawing past a ramp-up grace, show
                            # "ready" not "charging" so a satisfied/full car
                            # doesn't read as Charging at 0 W. Power-based — the
                            # SoC estimate is unreliable, so it's display-only and
                            # never changes the command.
                            _no_draw = getattr(self, "_charge_no_draw_since", None)
                            if _no_draw is None:
                                _no_draw = {}
                                self._charge_no_draw_since = _no_draw
                            if decision.intent in (_CI.CHARGE_AT_AMPS, _CI.CHARGE_MAX):
                                import time as _t
                                _hs = float(getattr(adapter, "handshake_power_w", 500.0))
                                _drawing = float(getattr(view.power, "power_w", 0.0) or 0.0) > _hs
                                if _drawing:
                                    _no_draw.pop(cid, None)
                                else:
                                    _since = _no_draw.setdefault(cid, _t.monotonic())
                                    from .decide import solar_charge_display_override
                                    _ov = solar_charge_display_override(
                                        decision.intent, _drawing, _t.monotonic() - _since)
                                    if _ov is not None:
                                        effective_state = _ov
                            else:
                                _no_draw.pop(cid, None)
                        # (#1381) held off after the guard's stop: say so,
                        # never "night charging active" at 0 W
                        from . import charger_owner as _owner_state
                        effective_state = _owner_state.effective_state(
                            self, cid, effective_state)
                        pcc.effective_state = effective_state
                        # (#1404) The notice names THIS charger's amps and
                        # watts, from the decision its state was just read
                        # from — not the fleet budget current.
                        from .charger_types import commanded_power_w as _offer_w
                        pcc.offered_amps = int(decision.commanded_amps or 0)
                        # (#1612) "Solar" on the notice only when the sun
                        # pays: asked of decide's own reason (why SEM
                        # charges), not the stability layer's (how — a ramp,
                        # a start ladder), which names no source.
                        from .decide import SUN_PAID_CODES as _SUN_CODES
                        pcc.offered_sun = str(_decide_code or "") in _SUN_CODES
                        pcc.offered_w = float(_offer_w(
                            decision,
                            # the phases it charges on now (#804), else rated
                            phases=int(getattr(self, "_phase_believed", {}).get(cid)
                                       or adapter.phases),
                            voltage=adapter.voltage,
                            max_current_a=adapter.max_current_a,
                        ) or 0.0)
                        # #526: surface (as a repair) when an SOC-% cap can't be
                        # enforced because no real vehicle SOC is readable.
                        # (#1404) After the decision: the state it reads is
                        # this charger's own, not the fleet's from before.
                        self._maybe_warn_soc_cap(
                            cid, charger_cfg, cycle_soc_local,
                            effective_state, mode_off=(_view_mode == "off"))

                        # (#899) Commit-then-measure: the redirect counts only
                        # while the meter agrees. Import above tolerance with
                        # a redirect in the budget means the pack did not
                        # yield; three strikes veto it for the session.
                        _pstate = getattr(pcc, "state", None)
                        if _pstate is not None:
                            from .per_charger_context import note_redirect_outcome
                            if not view.power.connected:
                                _pstate.reset_session()
                            elif self._observer_mode:
                                # (#899 round 2) Observer writes nothing, so
                                # the car is not drawing what this decision
                                # offered and the meter is answering about
                                # somebody else. Striking here would latch a
                                # veto off a command SEM never gave, and the
                                # user would find it waiting when they hand
                                # control back.
                                pass
                            else:
                                note_redirect_outcome(
                                    _pstate,
                                    redirect_w=float(getattr(decision, "redirect_w", 0.0) or 0.0),
                                    grid_import_w=float(getattr(view.fleet, "grid_import_w", 0.0) or 0.0),
                                    charging=bool(view.power.charging),
                                    # (#925 audit) a dark meter is not
                                    # agreement — hold, do not forgive
                                    grid_import_known=bool(getattr(
                                        view.fleet, "grid_import_known", True)),
                                )
                        # (#1420) the guard asks THIS charger: one that
                        # draws nothing gets no stop
                        _ylds = self.external_yielding(f"charger:{cid}")
                        _pg_reason = yield_override_reason(
                            self, decision, adapter=adapter, power=view.power,
                            yielded=_ylds)
                        # (#1435) this charger's take, by its rank (below)
                        _sun_before_w = float(self._solar_committed_w_per_cycle)
                        _pack_before_w = float(self._assist_committed_w_per_cycle)
                        try:
                            await actuate(
                                decision, adapter, view.power,
                                reconciler=reconciler,
                                observer=self._observer_mode,
                                controller=self._surplus_controller,
                                yielded=_ylds,
                                phase_override=_pg_reason,
                            )
                            # (#1476) The phases this charger's amps run on,
                            # not the device's configured count: a charger on
                            # one phase claimed three phases' worth of sun,
                            # peak and night room from the chargers after it.
                            # The larger of the count the decision was priced
                            # on (the view's) and the count after this cycle's
                            # phase tick: a belief that rose this cycle (the
                            # switch reads three now) must not under-credit a
                            # charge at full power for one cycle (review).
                            from .ev_phases import running_phases as _ph_now
                            try:
                                _priced_ph = max(
                                    int(view.config.get("ev_phases")
                                        or adapter.phases),
                                    _ph_now(self, cid, charger_cfg))
                            except (AttributeError, TypeError, ValueError):
                                _priced_ph = int(getattr(adapter, "phases", 3) or 3)
                            # Add this charger's just-committed draw to the shared night
                            # peak budget so lower-priority chargers size against the
                            # remaining headroom (#274/H1). Estimate from the setpoint
                            # (the commitment), not the lagging measured power.
                            try:
                                if self._observer_mode:
                                    # (#764) Nothing writes a setpoint under
                                    # observer — they're zeroed above (#536) —
                                    # so read the commitment off the decision
                                    # the actuator WOULD have applied. Without
                                    # this the junior charger sees phantom
                                    # headroom and a fleet simulation is fiction.
                                    from .charger_types import commanded_power_w
                                    self._night_committed_w += commanded_power_w(
                                        decision,
                                        phases=_priced_ph,
                                        voltage=adapter.voltage,
                                        max_current_a=adapter.max_current_a,
                                    )
                                elif _yielded:
                                    # (#1391) SEM wrote no setpoint; the
                                    # other party's draw is what is taken.
                                    self._night_committed_w += _yielded_draw_w(view)
                                else:
                                    self._night_committed_w += max(0.0, (
                                        ev_dev._current_setpoint * _priced_ph * ev_dev.voltage
                                    ))
                            except (AttributeError, TypeError):
                                pass
                            # Step 6: thread solar commitment through to the next
                            # per-charger view so lower-priority chargers see only
                            # the surplus this one didn't take.
                            #
                            # The arithmetic lives in ``solar_commitment_w``
                            # (#665) so the scenario harness runs the SAME
                            # function rather than a test-side copy that can
                            # drift. Keep this a call, not an inline formula —
                            # tests/test_665_allocator_coverage.py fails CI if
                            # the reset or this call disappears.
                            from .charger_types import solar_commitment_w
                            # (#1391) A charger another party steers commits
                            # nothing of SEM's, but its draw is real, and the
                            # home's power leaves car charging out: without
                            # it here the next charger spends the same sun.
                            self._solar_committed_w_per_cycle += (
                                _yielded_draw_w(view) if _yielded else
                                solar_commitment_w(
                                    decision,
                                    phases=_priced_ph,
                                    voltage=adapter.voltage,
                                    max_current_a=adapter.max_current_a,
                                ))
                            # (#864) The peak slot's twin: what THIS charger
                            # was offered is unavailable to the next one, and
                            # it cannot show up in grid_import yet because the
                            # car has not drawn it. Same accumulator, same
                            # reset, same reason.
                            from .charger_types import commanded_power_w as _cpw
                            self._peak_committed_w_per_cycle += float(_cpw(
                                decision,
                                phases=_priced_ph,
                                voltage=adapter.voltage,
                                max_current_a=adapter.max_current_a,
                            ) or 0.0)
                            # (#878/#885) The share of that commitment the
                            # BATTERY is funding, accumulated so the next
                            # charger's potential — and the load pass that
                            # runs later — are net of it. One pack, one
                            # allowance, spent in device order.
                            #
                            # Read from the decision, NOT recomputed here.
                            # This briefly subtracted a locally-reconstructed
                            # "solar this charger could see" from the
                            # commitment; ``decide`` had already computed the
                            # same number with the real surplus in hand, and a
                            # second implementation of one value is the #282
                            # class that drifts. ``decide`` computes, ``decide``
                            # reports.
                            self._assist_committed_w_per_cycle += max(
                                0.0, float(getattr(decision, "assist_w", 0.0) or 0.0))
                        except (HomeAssistantError, ServiceValidationError) as e:
                            _LOGGER.error("EV control service failed for %s: %s", cid, e)
                        except ValueError as e:
                            _LOGGER.warning("EV control invalid value for %s: %s", cid, e)
                        # (#1435) A load ranked at or below this charger's
                        # rank was held nothing by its walk: what it took is
                        # gone before the load pass, for every later walk.
                        # Read off the two totals, so a failed step above
                        # still leaves the part that was booked.
                        self._charger_takes_per_cycle.append((
                            self._ev_priority_for(cid),
                            float(self._solar_committed_w_per_cycle) - _sun_before_w,
                            float(self._assist_committed_w_per_cycle) - _pack_before_w,
                        ))
                        # (#1381, charger owner S5) the guard's stop of a
                        # yielded charger leaves an owed undo in the ledger:
                        # keep it as this charger's record. Outside the
                        # actuate try, so a failed write elsewhere in the
                        # cycle still hands its facts and owed writes over.
                        try:
                            if _owner.after_charger_cycle(
                                    self, cid, adapter, view.power, _pg_reason,
                                    yielded=_yielded, now=time.time(),
                                    # (#1420) a lower current, not a stop
                                    step_down=_owner.is_guard_step_down(decision)):
                                await self._flush_guard_stops()
                        except Exception as e:  # noqa: BLE001
                            _LOGGER.error("phase guard hand-back record failed "
                                          "for %s: %s", cid, e)
                if getattr(self, "_restart_wait_began", False):
                    # (#1538) on disk now: a crash must not begin it again
                    self._restart_wait_began = False
                    await self._flush_guard_stops()
                # (#1381) one charger per cycle gets its guard stop undone
                from . import charger_owner as _owner_step
                try:
                    if await _owner_step.fleet_step(self, now=time.time()):
                        await self._flush_guard_stops()
                except Exception as e:  # noqa: BLE001 — never breaks the cycle
                    _LOGGER.error("phase guard hand-back failed: %s", e)
                self._save_ev_session_state()

            # Step 7.5c+d (unified): Battery control via decide_battery + actuate_battery
            #
            # Replaces the legacy split (7.5c the deleted BatteryProtectionMixin, #624, +
            # 7.5d BatteryChargeScheduler.update) with one pure pipeline
            # mirroring the EV-side rebuild.
            # (#638 night 3) The plan trigger moved ABOVE this block — see
            # _energy_plan_tick, called before the EV session/decision
            # chain: the stamp must precede the first decision that reads it.

            # (#764) Runs under observer too — the cut is inside
            # ``actuate_battery``. Pre-#764 this whole pipeline was skipped,
            # so a two-battery rig reported ``adapters = {}`` /
            # ``last_decisions = {}`` in diagnostics and no battery decision
            # could ever be simulated.
            discharge_limit = None
            try:
                await self._run_battery_pipeline(power, energy, charging_state)
                # (#625 phase 4) Surface the tightest ACTIVE
                # LIMIT_DISCHARGE for the sensor (#375) — extracted
                # to actuate_battery.active_discharge_limit.
                from .actuate_battery import active_discharge_limit
                discharge_limit = active_discharge_limit(
                    getattr(self, "_battery_adapters", None))
            except (HomeAssistantError, ServiceValidationError) as e:
                _LOGGER.error("Battery pipeline service failed: %s", e)
            except Exception as e:  # noqa: BLE001
                _LOGGER.warning(
                    "Battery pipeline error: %s", e, exc_info=True,
                )

            # Step 7.5a2 (#1048): the chargers have had their turn — a phase
            # still over its limit sheds loads, held until the guard's latch
            # clears. Before 7.5b: the peak's restore must see the hold.
            await self._phase_guard_loads(power)

            # Step 7.5b: Load management (peak tracking + device shedding, no EV)
            if self._load_manager:
                try:
                    await self._load_manager.async_sync_observer(self._observer_mode)
                except Exception:  # noqa: BLE001 — never costs a cycle
                    _LOGGER.debug("shed recovery on observer off failed", exc_info=True)
                self._load_manager._observer_mode = self._observer_mode
                # (#896) switched off at runtime: shed loads go back
                try:
                    await self._load_manager.async_sync_enabled(self.config.get(
                        "load_management_enabled", DEFAULT_LOAD_MANAGEMENT_ENABLED))
                except Exception:  # noqa: BLE001 — never costs a cycle
                    _LOGGER.debug("shed restore on LM off failed", exc_info=True)
                # (#1084) its sheds and restores go to the decision log too
                self._load_manager.decision_log = self.decision_log
                try:
                    lm_info = self._load_manager.get_load_management_data()
                    current_peak = lm_info.get("consecutive_peak_15min", 0)
                    monthly_peak = lm_info.get("monthly_consecutive_peak", 0)

                    await self._load_manager.process_peak_update(
                        current_peak,
                        monthly_peak,
                        ev_is_charging=False,
                        grid_import_w=power.grid_import_power,
                        # (#925 audit) a dark meter must not read as 0 W
                        # and idle the shed engine mid-emergency
                        grid_import_known=not bool(getattr(
                            power, "grid_power_unavailable", False)),
                        # FLEET-READ: load manager peak budget is a
                        # whole-house concept; fleet EV total is correct.
                        ev_power_w=power.ev_power,
                        # (#1069) the billed peak is the slot tracker's —
                        # one tracker, the utility's clock slots.
                        closed_slot=(
                            self._peak_slot_tracker.pop_closed()
                            if getattr(self, "_peak_slot_tracker", None)
                            is not None else None),
                    )
                except (HomeAssistantError, ServiceValidationError) as e:
                    _LOGGER.error("Load management service call failed: %s", e)
                except (ValueError, KeyError) as e:
                    _LOGGER.warning("Load management data error: %s", e)

            # Step 8: Update system status
            status = self._build_system_status(power, charging_state)

            # Step 9: Get load management data
            load_management = self._build_load_management_data(power)

            # Step 9a: Seed lifetime accumulators from hardware (runs once)
            if self._energy_dashboard_config and not self._energy_calculator._lifetime_seeded:
                self._energy_calculator.seed_lifetime_from_hardware(
                    self.hass, self._energy_dashboard_config
                )

            # Step 9a2: Detect system install date from statistics (runs once)
            # (#967) Both seeds below query the recorder, and the first update
            # cycle is one setup waits for. They start on the first cycle
            # AFTER Home Assistant has started instead.
            if (
                self._recorder_seeds_ready
                and self._energy_calculator._install_year_decimal is None
            ):
                try:
                    await self._energy_calculator.async_detect_install_date(self.hass)
                except Exception as e:
                    _LOGGER.debug("Install date detection skipped: %s", e)

            # Step 9b: Seed yearly accumulators from recorder statistics (runs once)
            # Also fire when only the COST backfill is outstanding (energy already
            # seeded on an older install) — the method no-ops the energy seed but
            # backfills the yearly cost so it stops equalling the monthly cost.
            # (#794) Gate on the property, not the two seed flags: both are
            # persisted, so an install carrying a bad seed restores them True
            # and would never call in again — the floor re-check that heals it
            # would be unreachable on exactly the system that needs it.
            if (
                self._recorder_seeds_ready
                and self._energy_dashboard_config
                and self._energy_calculator.yearly_seed_pending
            ):
                try:
                    await self._energy_calculator.seed_yearly_from_statistics(
                        self.hass, self._energy_dashboard_config
                    )
                except Exception as e:
                    _LOGGER.warning("Yearly seeding from statistics failed (will retry): %s", e)

            # Step 9b2: (#1245) the battery sale's recorded history, read once
            # into the year, month and lifetime rows. After the seeds above:
            # each row is held under the export they set. A dashboard that
            # could not be read is not "no dashboard" (#925): it waits.
            if (
                self._recorder_seeds_ready
                and self._ed_answered
                and self._energy_calculator.sale_history_pending
            ):
                try:
                    await self._energy_calculator.read_sale_history(
                        self.hass, self._energy_dashboard_config
                    )
                except Exception as e:
                    _LOGGER.warning("Battery sale history read failed (will retry): %s", e)

            # Step 9c: Calculate battery health metrics. #593 — a configured
            # HARDWARE lifetime-cycle sensor is preferred over the throughput
            # estimate (which only counts what SEM has seen since install and
            # can't match the manufacturer's counter, e.g. Sonnenbatterie 249 vs
            # SEM 165). Resolution + parse extracted to a pure helper for test.
            battery_capacity = self.battery_capacity_kwh
            hw_state = None
            # #593 — resolution order: manual override → autodetected cycle
            # sensor on the battery device (Sonnen/Huawei get it free) →
            # throughput estimate below. Manual wins; autodetect is primary.
            cycles_sensor = self.config.get("battery_cycles_sensor")
            if not cycles_sensor:
                _ed = self._energy_dashboard_config
                _anchor = (
                    self.config.get("battery_power_sensor")
                    or (getattr(_ed, "battery_power", None) if _ed else None)
                    # (#1373) a fleet's first pick is one battery of two
                    or (one_battery_soc(_ed) if _ed else None)
                )
                cycles_sensor = self._sensor_reader.detect_battery_cycles_sensor(_anchor)
            if cycles_sensor:
                _st = self.hass.states.get(cycles_sensor)
                hw_state = _st.state if _st is not None else None
            throughput_cycles = None
            if battery_capacity > 0:
                lifetime_charge = self._energy_calculator._get_lifetime("battery_charge")
                lifetime_discharge = self._energy_calculator._get_lifetime("battery_discharge")
                throughput_cycles = round(
                    (lifetime_charge + lifetime_discharge) / 2 / battery_capacity, 1
                )
            cycles, health = self._resolve_battery_cycles(hw_state, throughput_cycles)
            if cycles is not None:
                power.battery_cycles_estimated = cycles
                power.battery_health_score = health

            # Steps 10–10.5: Analytics phases (extracted for readability, #29)
            forecast_data, tracker_data, tariff_data, surplus_data, \
                pv_data, assistant_data, heat_pump_data, \
                hot_water_data = \
                await self._update_analytics_phases(
                    power, energy, energy_flows, performance,
                    charging_context.available_power,
                )

            # (#764) Every family has now had its say — chargers (step 7),
            # batteries (7.5), loads (inside the analytics phases). Sweep the
            # WOULD surface so it describes THIS cycle: a device that stopped
            # deciding leaves the map instead of lingering as a ghost row.
            if self._observer_mode and self._surplus_controller:
                self._surplus_controller.retire_unpublished_observer_decisions()

            # #596: reconcile the published fleet ``charging_state`` with the
            # per-charger effective state for single-charger installs (see
            # _resolve_fleet_charging_state).
            charging_state = self._resolve_fleet_charging_state(
                charging_state,
                getattr(self, "_effective_states_per_charger", None) or {},
            )
            # (#1381) a charger held off after the guard's stop, none drawing:
            # the fleet text says so instead of the plan's "charging"
            from . import charger_owner as _owner_fleet
            charging_state = _owner_fleet.fleet_state(self, charging_state)

            # Step 11: Build complete data structure
            sem_data = SEMData(
                power=power,
                power_flows=book_flows,
                energy=energy,
                energy_flows=energy_flows,
                costs=costs,
                performance=performance,
                status=status,
                load_management=load_management,
                charging_state=charging_state,
                charging_strategy=charging_context.charging_strategy,
                charging_strategy_reason=charging_context.charging_strategy_reason,
                charging_strategy_reason_code=getattr(charging_context, "charging_strategy_reason_code", ""),
                charging_strategy_reason_params=getattr(charging_context, "charging_strategy_reason_params", None) or {},
                # Publish canonical budget (#282 unification, Phase B).
                # The state machine and the actuator now read from the
                # same EVBudget instance; publishing from it as well
                # ensures the dashboard shows what those two see, not a
                # third lower number from calculate_available_power.
                available_power=charging_context.available_power,
                calculated_current=charging_context.calculated_current,
                # (#657) The EV "why am I blocked" flags + budget internals.
                # Computed in _build_charging_context every cycle; the hop
                # onto coordinator.data was missing, so the attributes on
                # sem_ev_charging_status / sem_available_power were null.
                battery_too_low=charging_context.battery_too_low,
                battery_needs_priority=charging_context.battery_needs_priority,
                solar_sufficient=charging_context.solar_sufficient,
                excess_solar=charging_context.excess_solar,
                # The SOC-graduated battery allowance the canonical EVBudget
                # actually granted (0 below the buffer SOC or below the solar
                # gate) — i.e. how much the car may take from the battery now.
                safe_discharge_power=float(
                    getattr(self._cycle_ev_budget, "battery_assist", 0.0) or 0.0
                ),
                surplus_control=surplus_data,
                forecast=forecast_data,
                tariff=tariff_data,
                heat_pump=heat_pump_data,
                hot_water=hot_water_data,
                pv_analytics=pv_data,
                energy_assistant=assistant_data,
                session=self._session_data,
                sessions=self._session_data_per_charger,
                battery_session=self._battery_session,
                currency=self.hass.config.currency or "EUR",
                ev_charger_count=len(self._ev_devices),
                ev_charger_ids=list(self._ev_devices.keys()),
                ev_intelligence=ev_intelligence,
                per_charger_intelligence=self._build_per_charger_intelligence(),
                per_charger_daily_energy=self._per_charger_daily_report(energy),
                last_update=dt_util.now(),
            )

            # Layered-trace observability (1.7.5) — read-only capture of this
            # cycle's management→process→integration chain. Wrapped so it can
            # NEVER affect the control path or break the cycle.
            self._collect_trace(sem_data, power, charging_context)

            # (#1054 round 3) a removed charger's buckets go first, so
            # neither the check below nor the sensors count them
            self._sweep_unconfigured_charger_state()

            # Step 11.5: Energy balance / calculation health check
            self._health_check.run_all_checks(
                power,
                flows=power_flows,
                costs=costs,
                # (#660) the autarky / self-consumption range check is gone —
                # their producer clamps them into range, so it could never
                # fire. What the calculator's clamps HAD to remove is passed
                # instead, and a sustained correction is the violation.
                clamp_engagement=getattr(
                    self._energy_calculator, "clamp_engagement", {},
                ),
                home_hold_active=getattr(self, "_home_hold_active", False),
                # (#771) The three published per-device breakdowns, so they
                # can be reconciled against the fleet rows they decompose.
                # ``live_charger_ids`` is what makes the diagnostic
                # actionable: a member that is no longer configured is the
                # one whose stale bucket is inflating the sum.
                energy=energy,
                energy_flows=energy_flows,
                # the fleet row's own day: its Charge-by day, or midnight
                # when the chargers disagree (#1146 follow-up)
                per_charger_daily=self._per_charger_daily_fleet_basis(),
                live_charger_ids=[
                    str(c.get("id"))
                    for c in (self.config.get("ev_chargers") or [])
                    if c.get("id")
                ],
                # (#773) The devices are members of the home row the way
                # chargers are members of the EV day (over-count only —
                # shortfall IS the baseload), and the sealed history feeds
                # the drift check that asks whether the leftover still
                # behaves like a house.
                # (#872) EV chargers are NOT members of the home row — the
                # home balance subtracts EV energy, so counting a charger
                # here compares it against a total it was removed from. Every
                # install charging a car reported a permanent double-count
                # that no amount of looking could resolve. One helper, so the
                # rule lives beside the check that depends on it.
                # (#1302) …each since local midnight, the home row's day
                # (the device's own day total rolls at sunrise), and only
                # the kWh sure to be that day's.
                per_device_daily=home_member_totals(
                    self._surplus_controller._devices.values(),
                    chargers_outside_home(sem_ev_chargers(self), power),
                    self._energy_calculator.controlled_loads_by_device(
                        dt_util.now().date(), sure_only=True)
                    if self._energy_calculator else {}),
                # (#979) …and where each member's number came from. A bucket
                # alone names the symptom; its source sensor and raw reading
                # name the fault, and the violation is usually gone by the
                # time anyone goes looking.
                per_device_evidence=home_member_evidence(
                    self._surplus_controller._devices.values()),
                baseload_history=getattr(
                    self._energy_calculator, "baseload_history", None,
                ) if self._energy_calculator else None,
                # (#1044) Not terms of the baseload, so never its suspect.
                charger_ids=[
                    str(d.device_id) for d in chargers_outside_home(
                        sem_ev_chargers(self), power)
                    if getattr(d, "device_id", None)
                ],
                # (#1362) the reserve the user set, to ask whether the packs
                # stop there; none set, or no battery: not asked
                set_reserve=_set_reserve_for(self),
            )

            # Step 12: Notifications (extracted for readability, #29)
            await self._send_notifications(
                charging_state, power, energy, costs, performance,
                charging_context, forecast_data, discharge_limit,
                charging_context.calculated_current,
                charging_context.available_power,
            )

            # Step 13: Persist data
            if self._storage:
                self._storage.import_energy_calculator_state(
                    self._energy_calculator.get_state()
                )
                # Persist forecast tracker state
                self._storage.import_forecast_tracker_state(
                    self._forecast_tracker.get_state()
                )
                # Persist device runtimes
                self._persist_device_runtimes()
                # Persist predictor state (#3)
                self._storage._daily_data["predictor"] = self._predictor.get_state()
                # Persist EV intelligence state (#106)
                self._storage.set_ev_intelligence_state(self._ev_taper_detector.get_state())
                # (#846) the W/A table rides the same throttled save
                self._storage.set_wpa_learner_state(self._wpa_learner.as_state())
                # (#635) per-charger detectors persist too — the restore has
                # always read chargers.<cid>; without this every restart
                # blanked the estimated SOC (not anchored → sensor None).
                _cid: Any
                for _cid, _det in (getattr(self, "_ev_taper_detectors", None) or {}).items():
                    self._storage.set_per_charger_intelligence_state(_cid, _det.get_state())
                # Persist per-charger daily EV energy so it survives restarts (so the
                # per-charger night-charge remaining + daily sensor stay correct).
                self._storage._daily_data["per_charger_daily"] = (
                    self._per_charger_daily_blob())
                # Persist daily flow accumulators (#282) — without this, an HA
                # restart mid-day rewinds flow_*_to_*_energy sensors to 0 and
                # users see broken Sankey totals for the rest of the day.
                self._storage._daily_data["flow_accumulator"] = (
                    self._flow_calculator.get_flow_accumulator_state()
                )
                # Persist sign-detection locks (#476 item 5) so a learned
                # grid/battery sign survives restarts.
                self._storage.set_sign_state(
                    self._sensor_reader.export_sign_state()
                )
                # (#1208) …and beside it, in a key an older build keeps
                basis = self._sensor_reader.export_battery_basis()
                if basis is not None:
                    self._storage.set_battery_sign_basis(basis)
                # (#1323) a stepped-down heat pump: what a restart must
                # know to take it back
                try:
                    self._storage.set_step_down_state(self._step_down_memos())
                except (AttributeError, TypeError, ValueError):
                    pass
                # (#1081) …and the setpoint each unit had before SEM moved it
                try:
                    self._storage.set_setpoint_memo_state(self._setpoint_memos())
                except (AttributeError, TypeError, ValueError):
                    pass
                # (#1323) …and each unit's season, merged over what is
                # stored: a unit not built yet keeps its stored season
                try:
                    self._storage.set_season_state({
                        **self._storage.get_season_state(),
                        **self._season_memos()})
                except (AttributeError, TypeError, ValueError):
                    pass
                # (#1081) each unit's free-running drift rows (record only),
                # merged over what is stored: a unit not built yet keeps its rows
                try:
                    _dm = self._drift_memos()
                    if _dm:
                        self._storage.set_drift_state({
                            **self._storage.get_drift_state(), **_dm})
                except (AttributeError, TypeError, ValueError):
                    pass
                # (#1081) each heat pump's COP learner, merged over what is
                # stored: a unit not built yet keeps its samples
                _cls = getattr(self, "_cop_learn_states", None)
                if _cls:
                    try:
                        self._storage.set_cop_learn_state({
                            **self._storage.get_cop_learn_state(), **_cls})
                    except (AttributeError, TypeError, ValueError):
                        pass
                # Persist the legionella timestamp (#508 I2).
                _hw = self._surplus_controller._devices.get("hot_water") \
                    if hasattr(self, "_surplus_controller") else None
                _leg_t = getattr(_hw, "_last_legionella_time", None) if _hw else None
                if _leg_t is not None:
                    try:
                        self._storage.set_legionella_time(_leg_t.isoformat())
                        # (#1368) and how long the last run took
                        _run_h = getattr(_hw, "_legionella_last_run_h", None)
                        if _run_h:
                            self._storage.set_legionella_run_hours(float(_run_h))
                    except (AttributeError, TypeError, ValueError):
                        pass
                await self._write_level_events()             # (#1509)
                # (#1252) a real write, at most every 5 min: the delayed
                # one re-arms each cycle and only lands at a clean stop.
                await self._storage.async_save_energy_throttled()
                # Flush the daily store too (device runtimes, predictor, EV
                # intelligence, flow/sign/per-charger state) on a throttled
                # immediate write — previously it only reached disk on a
                # graceful stop, so an unclean reboot lost the day's progress.
                await self._storage.async_save_daily_throttled()

            self._initial_update_done = True
            # (#996) The live runtime answers are read every cycle; a
            # capability present now that the platforms were built without
            # (enabled entity, renamed entity, new integration) reloads once,
            # rate-limited per entry. One mechanism for every such change.
            try:
                self._check_module_growth()
            except Exception:  # noqa: BLE001 — a growth check never costs a cycle
                _LOGGER.debug("#996 module growth check failed", exc_info=True)
            result = sem_data.to_dict()
            # (#699) the cards' atomic balance set — built HERE, where the
            # home-hold state lives, so a known-incoherent cycle ships the
            # last coherent set instead of a fresh/substituted chimera.
            result["power_snapshot"] = self._build_power_snapshot(power)
            # (#812) devices on their own tariff: book this cycle's grid
            # kWh at that tariff and publish today's cost per device.
            try:
                result.update(self._device_tariff_books())
            except Exception:  # noqa: BLE001 — the books never cost a cycle
                _LOGGER.debug("device tariff books skipped", exc_info=True)
            # 3a — core snapshot complete (power/flows/energy/battery/EV/
            # charging). Everything below is enrichment; a throw past this
            # point degrades to core data (see the except handler), it does
            # not discard the cycle. ``result`` is only mutated below (keys
            # added), never reassigned, so this alias stays valid.
            core_result = result

            # (#755) The third number. The plan writes down what each demand
            # ASKED and what the packer PROMISED it; what it actually DID was
            # never recorded, so "fits" has never been checked against
            # reality. Taken here, after the cycle's decisions, so the gate
            # sampled is the one this cycle's actuation actually obeyed.
            self._record_demand_outcomes(dt_util.now(), power, book_flows,
                                         book_power=book_power)
            # (#800) The battery's night rides the same cycle: drain /
            # refill / clipping series for the #778 budget's learner.
            try:
                await self._record_battery_night(power, power_flows, energy)
            except Exception:  # noqa: BLE001 — recording never costs a cycle
                _LOGGER.debug("battery night record skipped", exc_info=True)

            # Add per-charger data (#131): power + session
            per_charger_soc: Dict[str, float] = {}
            for cid, ev_dev in self._ev_devices.items():
                # (#643) canonical smoothed per-charger read
                charger_power = self._charger_power_w(cid, power, ev_dev)
                result[f"charger_{cid}_power"] = round(charger_power, 0)
                result[f"charger_{cid}_name"] = ev_dev.name
                result[f"charger_{cid}_connected"] = self._last_ev_connected_per_charger.get(cid, False)
                # (#846) fire → CHECK → adjust: THIS charger's setpoint against
                # THIS charger's draw, offered to the W/A learner. Here and not
                # in the fleet trace: on a two-charger install the trace holds
                # the summed ``power.ev_power`` and whichever device was bound
                # last (docs/MULTI_CHARGER.md — the class behind four
                # hotfixes). The learner decides for itself whether the moment
                # can teach; a failure here costs a debug line, never the cycle.
                try:
                    self._feed_wpa_learner(cid, ev_dev, charger_power,
                                           result[f"charger_{cid}_connected"])
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("wpa learner feed skipped", exc_info=True)
                # (#967) …and then ASK it. The learner's plausibility band is
                # the only place in SEM that can see a wrong ``ev_phases``,
                # and until now the sight went nowhere: @alexmc1510's car took
                # a third of the watts SEM thought it had bought, all night,
                # and the only trace was a counter no surface reads.
                try:
                    result[f"charger_{cid}_phase_verdict"] = (
                        self._surface_phase_verdict(
                            cid, ev_dev,
                            connected=result[f"charger_{cid}_connected"]))
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("phase verdict skipped", exc_info=True)
                # #351 M4 — surface per-charger effective state so the
                # fleet ``sem_charging_state`` no longer hides per-charger
                # disagreements (e.g. fleet says NIGHT_CHARGING_ACTIVE
                # while a solar_only charger's effective state is
                # SOLAR_IDLE). The pair comes from
                # ``_effective_states_per_charger`` populated by the
                # per-charger loop.
                _pcs_entry = (
                    getattr(self, "_effective_states_per_charger", None) or {}
                ).get(cid)
                # (#1084) this charger's strategy, not only the primary's
                _strat = (getattr(self, "_strategy_per_charger", None)
                          or {}).get(cid)
                if _strat is not None:
                    result[f"charger_{cid}_strategy"] = _strat
                if _pcs_entry is not None:
                    _eff_state, _ = _pcs_entry
                    # ChargingState is a str-enum; store the value for JSON
                    # serialisability.
                    result[f"charger_{cid}_charging_state"] = str(
                        getattr(_eff_state, "value", _eff_state)
                    )
                # Per-charger SEM-commanded current (#291). Authoritative
                # "what did SEM ask the charger to do" — diagnostic counterpart
                # to the upstream max_current sensor which can read stale.
                result[f"charger_{cid}_commanded_current"] = round(
                    float(getattr(ev_dev, "_current_setpoint", 0.0) or 0.0), 1,
                )
                # Per-charger session data
                session = self._session_data_per_charger.get(cid)
                # (#1436) the start rides with the energy, from one record:
                # the sensor's last_reset
                if session:
                    result[f"charger_{cid}_session_energy"] = round(session.energy_kwh, 2)
                    result[f"charger_{cid}_session_start"] = session.start_time
                    result[f"charger_{cid}_session_solar_share"] = round(session.solar_share_pct, 1)
                else:
                    result[f"charger_{cid}_session_energy"] = 0.0
                    result[f"charger_{cid}_session_start"] = None
                    result[f"charger_{cid}_session_solar_share"] = 0.0
                # #135: pass-through of the charger's own session-energy
                # sensor (e.g. KEBA's ``sensor.keba_p30_session_energy``).
                # Surfaces the charger's truth alongside SEM's internal
                # integration so users can compare on the dashboard. The
                # SEM-integrated value above stays load-bearing for the
                # solar-share / cost calculations.
                _per_charger_cfg: dict[str, Any]
                _per_charger_cfg = next(
                    (c for c in (self.config.get("ev_chargers") or [])
                     if c.get("id") == cid), {}
                )
                result[f"charger_{cid}_session_energy_external"] = (
                    charger_own_session_kwh(
                        self.hass,
                        _per_charger_cfg.get("ev_session_energy_sensor", "")))
                # Per-charger taper detection (#138)
                taper_det = self._ev_taper_detectors.get(cid)
                if taper_det:
                    result[f"charger_{cid}_taper_trend"] = taper_det._declining_phase and "declining" or "stable"
                    result[f"charger_{cid}_taper_ratio"] = round(
                        (charger_power / taper_det._session_peak_w * 100) if taper_det._session_peak_w > 0 else 0, 1
                    )
                # (#804 Phase A, observe-only) Active phases from measured
                # W/A — detects the car's actual phase use and will confirm
                # a commanded switch physically took (Phase B+). The switch
                # capability is the entity the user NAMES, validated never
                # probed (evcc #30143's lesson). INERT: nothing writes to
                # that entity until Phase B.
                from .ev_phases import (
                    estimate_active_phases, phases_from_leg_currents,
                    validate_phase_switch_entity,
                )
                # (#1407) The charger's own current on each phase comes
                # first: it holds whoever runs the charge. The W/A estimate
                # divides by SEM's command, so with SEM off (another system
                # charging) it has nothing to divide by — the card then read
                # "0 A" and the configured 3 phases for a 7 A one-phase car.
                # Legs another charger also reads are no one's (class 52),
                # and a reading the power disagrees with is shown as none.
                _leg_reader = getattr(ev_dev, "phase_leg_currents", None)
                _leg_amps, _leg_phases = phases_from_leg_currents(
                    _leg_reader(others=[d for c, d in self._ev_devices.items()
                                        if c != cid])
                    if callable(_leg_reader) else None,
                    power_w=charger_power)
                result[f"charger_{cid}_measured_current"] = _leg_amps
                result[f"charger_{cid}_active_phases"] = (
                    _leg_phases if _leg_phases is not None
                    else estimate_active_phases(
                        charger_power,
                        int(float(getattr(ev_dev, "_current_setpoint", 0) or 0)),
                        float(_per_charger_cfg.get("ev_voltage")
                              or self.config.get("ev_voltage") or 230),
                        # (#1494) the tick's rule: a charge known to run on
                        # one phase reads 1 on a grid above 230 V, not 2
                        one_phase=(getattr(self, "_phase_believed", None)
                                   or {}).get(cid) == 1,
                    ))
                _ps_entity, _ps_valid = validate_phase_switch_entity(
                    _per_charger_cfg.get("ev_phase_switch_entity"),
                    lambda eid: self.hass.states.get(eid) is not None,
                )
                # (#1015) no entity, but phases set by one current per phase:
                # the service is the capability, and it is shown as such
                _ps_service = getattr(ev_dev, "phase_service", None)
                if _ps_entity is None and isinstance(_ps_service, str):
                    _ps_entity, _ps_valid = _ps_service, True
                result[f"charger_{cid}_phase_switch_entity"] = _ps_entity
                result[f"charger_{cid}_phase_switch_valid"] = _ps_valid
                # (#824) The entities SEM COMMANDS, checked the same way.
                # A dead sensor makes the numbers look wrong and gets
                # reported; a dead control entity makes SEM look like it
                # is working while the car does as it likes, because the
                # write neither lands nor raises.
                self._check_charger_control_entities(
                    cid, _per_charger_cfg, result)
                # (#1412) …and the values SEM would write to the phase
                # switch: one the entity cannot take is refused every time.
                self._check_phase_switch_values(cid, _per_charger_cfg, result)
                # (#804 Phase B/C) The sequencer's live state and the held
                # belief — the belief outlives the instantaneous estimate
                # (which is None whenever the car isn't drawing).
                result[f"charger_{cid}_phase_switch_state"] = (
                    getattr(self, "_phase_switch_states", None) or {}
                ).get(cid, "idle")
                result[f"charger_{cid}_believed_phases"] = (
                    getattr(self, "_phase_believed", None) or {}
                ).get(cid)
                # (#940) The contactor's anti-cycle hold. SEM refusing to
                # toggle a relay is a DECISION the user is entitled to see —
                # #940's reporter watched his switch flip 60 s on / 20 s off
                # while the card said CHARGING. Seconds remaining, 0 when
                # nothing is held.
                _rec = (getattr(self, "_charger_reconcilers", None) or {}).get(cid)
                _ac = (_rec.anticycle_snapshot(time.monotonic())
                       if _rec is not None else None)
                result[f"charger_{cid}_anticycle_hold"] = (
                    (_ac or {}).get("holding"))
                result[f"charger_{cid}_anticycle_hold_s"] = float(
                    (_ac or {}).get("remaining_s") or 0.0)
                # (#944) SEM holding fire against a live draw — #763's
                # ceasefire. Without it the tile passed for an ordinary charge
                # while the house battery drained for an hour.
                _sd = (_rec.stand_down_snapshot(time.monotonic())
                       if _rec is not None else None) or {}
                result[f"charger_{cid}_stop_war_stand_down"] = bool(
                    _sd.get("standing_down"))
                result[f"charger_{cid}_stop_war_stand_down_s"] = float(
                    _sd.get("remaining_s") or 0.0)
                result[f"charger_{cid}_stop_war_stand_down_w"] = float(
                    _sd.get("power_w") or 0.0)
                # (#1023/#1025) the EV card's departure and boost rows
                result[f"charger_{cid}_departure"] = self._departure_view(
                    cid, _per_charger_cfg)
                # Per-charger vehicle SOC (#193) — collected for the global
                # vehicle_soc/range fallback below (no dedicated per-charger
                # sensor consumes this, so don't write it into result; #245 review #2).
                ev_chargers_cfg = self.config.get("ev_chargers", [])
                charger_cfg = next((c for c in ev_chargers_cfg if c.get("id") == cid), {})
                charger_soc_entity = charger_cfg.get("vehicle_soc_entity", "")
                if charger_soc_entity:
                    soc_state = self.hass.states.get(charger_soc_entity)
                    if soc_state and soc_state.state not in ("unknown", "unavailable"):
                        try:
                            per_charger_soc[cid] = finite_float(soc_state.state)
                        except (ValueError, TypeError):
                            pass

            # Add forecast tracker data (accuracy, correction factor)
            if tracker_data:
                result.update(tracker_data)

            # (#1021) the grid operator's relay — the Control tab's banner
            result.update(self._shed_signal_payload())

            # Add night window sensors
            try:
                night_start, night_end = self.time_manager.get_night_window()
                result["night_start_time"] = night_start
                result["night_end_time"] = night_end
                result["night_window_hours"] = round(self.time_manager.get_night_window_hours(), 1)
            except (ValueError, AttributeError):
                result["night_start_time"] = ""
                result["night_end_time"] = ""
                result["night_window_hours"] = 0

            # Add lifetime EV stats from storage
            if self._storage:
                lifetime = self._storage.get_lifetime_ev_stats()
                result["lifetime_ev_energy"] = lifetime.get("total_energy_kwh", 0)
                result["lifetime_ev_solar"] = lifetime.get("total_solar_kwh", 0)
                result["lifetime_ev_cost"] = lifetime.get("total_cost", 0)
                result["lifetime_ev_sessions"] = lifetime.get("total_sessions", 0)
                # (#793) all three shares — battery-sourced kWh were invisible
                result.update(_lifetime_ev_shares(lifetime))

            # Vehicle SOC (from per-cycle cache). Fall back to a per-charger SOC
            # when no GLOBAL vehicle_soc_entity is set but a charger has its own —
            # otherwise the global vehicle_soc/range sensors stay unavailable in a
            # multi-charger / per-charger-only setup (#245 review #3).
            if self._cycle_vehicle_soc is None and per_charger_soc:
                self._cycle_vehicle_soc = next(iter(per_charger_soc.values()))
            if self._cycle_vehicle_soc is not None:
                result["vehicle_soc"] = self._cycle_vehicle_soc

            # EV driving range (#245): prefer a real range entity, else derive
            # from SOC × usable capacity ÷ consumption (ev_kwh_per_100km).
            _range_entity = self.config.get("vehicle_range_entity", "")
            if _range_entity:
                _rs = self.hass.states.get(_range_entity)
                if _rs and _rs.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    _range_km = distance_to_km(
                        _rs.state,
                        _rs.attributes.get("unit_of_measurement"),
                    )
                    if _range_km is not None:
                        result["ev_remaining_range"] = round(_range_km)
                    else:
                        _LOGGER.warning(
                            "Ignoring vehicle range %s with unsupported/invalid unit %r",
                            _range_entity,
                            _rs.attributes.get("unit_of_measurement"),
                        )
            if "ev_remaining_range" not in result and self._cycle_vehicle_soc is not None:
                # Capacity + efficiency are per-car → read the (primary) charger's
                # values, falling back to global config. One car per charger (#245).
                _pcfg = self._primary_charger_cfg()

                def _per_car(key: str, default: int) -> Any:
                    v = _pcfg.get(key)
                    return v if v is not None else self.config.get(key, default)

                _cap = _per_car("ev_battery_capacity_kwh", 40)
                _cons = _per_car("ev_kwh_per_100km", 18)  # consumption, kWh/100km
                if _cons and _cons > 0:
                    result["ev_remaining_range"] = round(
                        self._cycle_vehicle_soc / 100 * _cap / _cons * 100
                    )

            # EV departure time (if configured via input_datetime entity)
            departure_entity = self.config.get("ev_departure_time_entity", "")
            if departure_entity:
                dep_state = self.hass.states.get(departure_entity)
                if dep_state and dep_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    result["ev_departure_time"] = dep_state.state

            # EV charge-target deadline (#246) + tariff-optimized status (#247) —
            # surfaced for the EV card / status. target_time + tariff toggle are
            # always available (config); the deadline/cheap-window fields come from
            # the per-cycle night plan (primary charger), present only at night.
            _dl_pcfg = self._primary_charger_cfg()
            result["ev_target_time"] = self._charger_target_time(_dl_pcfg)
            result["ev_tariff_optimized"] = self._tariff_optimized_for(_dl_pcfg)
            # (#1025) the battery boost for the card: running, or how it ended
            result["battery_boost"] = self.battery_boost_status(
                getattr(self, "_boost_power_seen", None))
            # …and what the card needs to say what one would give before it
            # starts: the default floor (D4) and the pack's capacity.
            result["battery_boost_preview"] = self._battery_boost_preview()
            _night_plan = self._cycle_night_plan
            if _night_plan is not None:
                result["ev_deadline_reachable"] = _night_plan.reachable
                result["ev_tariff_waiting"] = _night_plan.should_wait_for_cheap
                if _night_plan.hours_to_deadline is not None:
                    # (#829) 0.1 h. At two decimals this countdown moved
                    # every ~36 s and rewrote sensor.sem_charging_state
                    # with it; 6-minute resolution is all a deadline means.
                    result["ev_deadline_hours"] = round(
                        _night_plan.hours_to_deadline or 0.0, 1)
                if _night_plan.next_cheap_start is not None:
                    result["ev_next_cheap_window"] = _night_plan.next_cheap_start.isoformat()

            # (#778) Planning evidence — measured, not assumed. Written out
            # EXPLICITLY rather than looped: #657's guard cannot see keys
            # published through a dynamic loop, and it is right not to — a
            # phantom key hiding behind clever publishing reads to a user as
            # "measured, and null", which is worse than an absent attribute.
            _pe = getattr(self, "_planning_evidence", None) or {}
            result["battery_measured_capacity_kwh"] = _pe.get("battery_measured_capacity_kwh")
            result["battery_capacity_kwh_per_pct"] = _pe.get("battery_capacity_kwh_per_pct")
            result["battery_capacity_samples"] = _pe.get("battery_capacity_samples")
            result["battery_capacity_drift_pct"] = _pe.get("battery_capacity_drift_pct")
            result["battery_capacity_reason"] = _pe.get("battery_capacity_reason")
            # (#915) A report built at BOOT is unjudged (no live states yet),
            # and one built seconds after boot can still miss a slow modbus
            # integration's entities ("not loaded"). Heal it here rather
            # than trusting the STARTED hook alone: rebuild once HA is up
            # while it is unjudged, and up to five more times a minute
            # apart while any proposal still reads not-loaded. Observed on
            # the .46 rig: every Huawei proposal read "not loaded" for the
            # first minute after a clean install.
            try:
                self._reheal_detection_report()
            except Exception:  # noqa: BLE001
                pass
            # (#915) Did the last battery control write TAKE? A declared key
            # cannot say whether the register accepts a write, expires it, or
            # is a global setting the vendor says to leave alone — the answer
            # only exists after the first write. Same three-strike shape as
            # #824/#840, on the read-back side.
            try:
                self._verify_battery_writes(result)
            except Exception:  # noqa: BLE001
                pass
            # (#1544) …and do the battery entities the user picked fit?
            try:
                self._check_battery_picks()
            except Exception:  # noqa: BLE001 — a check never costs a cycle
                _LOGGER.debug("battery picks not checked", exc_info=True)
            # (#827) a brand whose discharge rate SEM cannot set says so.
            try:
                _cav = self._battery_discharge_rate_caveat()
                if _cav:
                    result["battery_discharge_rate_caveat"] = _cav
            except Exception:  # noqa: BLE001
                pass
            # (#846) what SEM has learned each command really buys
            try:
                _wl = getattr(self, "_wpa_learner", None)
                if _wl is not None:
                    _v = float(self.config.get("ev_voltage", 230) or 230)
                    _d = _wl.as_dict_with_nominal(lambda c, ph: ph * _v)
                    if _d:
                        result["ev_watts_per_amp"] = _d
                    _rep = getattr(self, "_wpa_replay_report", None)
                    if _rep:
                        result["ev_watts_per_amp_replay"] = dict(_rep)
            except Exception:  # noqa: BLE001
                pass
            _eg = getattr(self, "_export_guard_state", None)
            if _eg:
                result["export_guard"] = dict(_eg)
                result["export_guard_state"] = _eg.get("state") or "idle"
            _sv = getattr(self, "_sink_verdicts", None) or {}
            result["sink_verdicts"] = {k: v.to_dict() for k, v in _sv.items()
                                       if hasattr(v, "to_dict")}
            # (#891) Both None when no house sensor is named, which is every
            # install until somebody picks one. The sensors are not created
            # then either, so nothing publishes a hole.
            result["house_meter_power"] = getattr(self, "_house_meter_w", None)
            result["house_meter_gap"] = getattr(self, "_house_meter_gap_w", None)
            result["battery_last_night_surplus_kwh"] = _pe.get("battery_last_night_surplus_kwh")
            result["battery_last_night_date"] = _pe.get("battery_last_night_date")
            result["forecast_trust_d1"] = _pe.get("forecast_trust_d1")
            result["forecast_trust_d2"] = _pe.get("forecast_trust_d2")
            # (#1022) PV health: the colour is the state, the numbers ride
            # on the one sensor as attributes.
            _pvh = self._pv_health_verdict(power, forecast_data)
            result["pv_health"] = _pvh.state
            result["pv_health_attrs"] = _pvh.as_attributes()
            result["battery_overnight_need_kwh"] = _pe.get("battery_overnight_need_kwh")
            result["battery_expected_refill_kwh"] = _pe.get("battery_expected_refill_kwh")
            result["battery_refill_clipped_kwh"] = _pe.get("battery_refill_clipped_kwh")
            result["battery_refill_reason"] = _pe.get("battery_refill_reason")
            # (#925 audit) LEARNING IS NOT A MEASURED ZERO. The budget
            # dataclass collapses both into 0.0 — "0.0 whenever anything is
            # unknown" — which is right for the DECISION (spend nothing
            # while you do not know) and wrong for the DISPLAY. Only the
            # battery card read the `phase` attribute and rendered
            # "Learning, n of 5 nights"; History, the Logbook, a generic
            # entity card, an automation and a voice query all saw a
            # confident `0.0 kWh` on a brand-new install for a week.
            #
            # `planning_phase` already separates the two states, so the
            # sensor can too: unknown while learning, 0.0 once holding —
            # which IS a measurement. Decisions are untouched; they read
            # `_planning_evidence`, which still carries the number.
            _spend = _pe.get("battery_spendable_kwh")
            result["battery_spendable_kwh"] = (
                None if _pe.get("planning_phase") == "learning" else _spend)
            # (#925 audit, sibling of the spendable gate) a floor percentage
            # beside a budget that reads "learning" is a number the card
            # cannot explain — same rule, same phase, one line down.
            result["battery_dynamic_floor_pct"] = (
                None if _pe.get("planning_phase") == "learning"
                else _pe.get("battery_dynamic_floor_pct"))
            result["battery_spendable_reason"] = _pe.get("battery_spendable_reason")
            result["planning_phase"] = _pe.get("planning_phase")
            result["planning_nights_sealed"] = _pe.get("nights_sealed")
            result["planning_nights_required"] = _pe.get("nights_required")
            result["forecast_days_d1"] = _pe.get("forecast_days_d1")
            result["forecast_days_d2"] = _pe.get("forecast_days_d2")
            result["forecast_days_required"] = _pe.get("forecast_days_required")
            result["forecast_d1_available"] = _pe.get("forecast_d1_available")
            result["forecast_d2_available"] = _pe.get("forecast_d2_available")
            # (#884) THIRD copy of the same value. A field computed in the
            # ledger reaches a user only after being named in three separate
            # allowlists — here, then sensor.py's attribute dict, then the
            # card. Miss any one and it is silently None, which is how #867's
            # *_path telemetry was built and never seen by anyone.
            result["forecast_d1_state"] = _pe.get("forecast_d1_state")
            result["forecast_d2_state"] = _pe.get("forecast_d2_state")
            result["forecast_d2_path"] = _pe.get("forecast_d2_path")
            # (#845) the watched operating mode; (#778) the spend status —
            # exposed on the spendable sensor (assert the ENTITY, not the
            # dict: the #846 lesson).
            result["battery_operating_mode"] = getattr(
                self, "_battery_operating_mode", None)
            _fss = getattr(self, "_forecast_sell_status", None) or {}
            from .forecast_sell import shown_sell_state   # (#1569)
            result["battery_sell_state"] = shown_sell_state(
                _fss, getattr(self, "_battery_arbitrage_active", False) is True)
            result["battery_sell_until"] = _fss.get("until")
            result["battery_sell_rate_w"] = _fss.get("rate_w")

            # (#625 phase 3) Diagnostics summary for the System tab —
            # read-only assembly extracted to publish_diag.build_diagnostics.
            from .publish_diag import build_diagnostics
            result.update(build_diagnostics(self))
            # (#1379) the first-run checklist the Home card draws — the same
            # facts as the AI setup tool, published beside the detection report.
            try:
                from ..setup_status import build_setup_checklist
                result["setup_checklist"] = await build_setup_checklist(
                    self.hass, self)
            except Exception:  # noqa: BLE001 — a checklist must never cost a cycle
                result["setup_checklist"] = None

            # Tariff schedule for dashboard card (#25)
            if hasattr(self._tariff_provider, 'get_schedule_for_day'):
                result["tariff_schedule_today"] = self._tariff_provider.get_schedule_for_day()
                # v1.7.2-beta.3 (2026-06-07): diagnose-only counter so
                # users with a misclassifying schedule (RienduPre,
                # Tibber NL, Discussion #432) can paste back the
                # distribution + source-entity shape. The full price
                # array isn't published (would explode coordinator.data
                # for any cache > 24 points) — just the counts.
                try:
                    _prices_for_diag = getattr(
                        self._tariff_provider, "_prices_cache", None,
                    ) or []
                    _td_absence = getattr(
                        self._tariff_provider.get_tariff_data(),
                        "level_absence", "no_prices")
                    _today_for_diag = dt_util.now().date()
                    _today_prices = [
                        p for p in _prices_for_diag
                        if _tariff_local_date(p.timestamp) == _today_for_diag
                    ]
                    if _today_prices:
                        _level_counts: Dict[str, int] = {}
                        for p in _today_prices:
                            # (#994) a slot the classifier could not
                            # compare carries no level — count it under the
                            # absence the provider named, never as a
                            # confident word.
                            k = (p.level.value if hasattr(p.level, "value")
                                 else ((getattr(p, "level_absence", None)
                                        or _td_absence) if p.level is None
                                       else str(p.level)))
                            _level_counts[k] = _level_counts.get(k, 0) + 1
                        result["tariff_today_prices_count"] = len(_today_prices)
                        result["tariff_today_level_counts"] = _level_counts
                        result["tariff_today_first_price"] = round(_today_prices[0].price, 4)
                        result["tariff_today_last_price"] = round(_today_prices[-1].price, 4)
                    else:
                        result["tariff_today_prices_count"] = 0
                        result["tariff_today_level_counts"] = {}
                    # Parser diag: which attribute matched + the
                    # sample interval. Both are key for diagnosing
                    # 15-min vs hourly NL Tibber/ENTSO-E shapes.
                    result["tariff_parsed_attribute"] = getattr(
                        self._tariff_provider, "_last_parsed_attribute", None,
                    )
                    result["tariff_parsed_count"] = getattr(
                        self._tariff_provider, "_last_parsed_count", None,
                    )
                    result["tariff_parsed_interval_seconds"] = getattr(
                        self._tariff_provider, "_last_parsed_gap_seconds", None,
                    )
                except Exception as e:  # noqa: BLE001
                    _LOGGER.debug("Tariff diag-counts failed: %s", e)

            # Dynamic price visibility (#257): surface the upcoming price
            # curve + today's summary so the price card can render a live chart.
            # (#1418) The provider's whole list, which it bounds by time: a
            # cap of 48 points here was 12 h of a 15-minute market.
            # (#1501) …each price with the fees, as the sensor's value: the
            # raw list drew the future a third below the past.
            try:
                _td = self._tariff_provider.get_tariff_data()
                result["tariff_upcoming"] = (
                    self._tariff_provider.published_curve(_td))
                # (#1390) A schedule or a two-rate tariff has no curve in
                # ``upcoming``, and ``schedule_today`` ends at midnight: the
                # plan card drew tomorrow from the plan's night hours alone,
                # one rate, and called it a fixed price. Its own prices
                # for today and tomorrow, from the plan's price accessor.
                result["tariff_rate_steps"] = None
                if not _td.is_dynamic:
                    try:
                        from .day_ledger import rate_runs
                        _day0 = dt_util.start_of_local_day()
                        result["tariff_rate_steps"] = rate_runs(
                            self._tariff_provider, _day0,
                            _day0 + timedelta(days=2))
                    except Exception as e:  # noqa: BLE001 — no runs, no lane
                        _LOGGER.debug("Tariff rate runs failed (#1390): %s", e)
                result["tariff_currency"] = _td.currency
                result["tariff_today_min_price"] = _td.today_min_price
                result["tariff_today_max_price"] = _td.today_max_price
                result["tariff_today_avg_price"] = _td.today_avg_price
                result["tariff_next_cheap_end"] = (
                    _td.next_cheap_window_end.isoformat()
                    if _td.next_cheap_window_end else None
                )
            except Exception as e:
                _LOGGER.debug("Tariff price-curve surface failed (#257): %s", e)

            # Today's plan (#282): compose a forward-looking schedule from the
            # tariff curve + solar forecast + night window + EV state. Surfaced
            # on charging_state attributes for sem-today-plan-card. Pure helper
            # in coordinator/today_plan.py so logic is unit-testable.
            try:
                from .today_plan import compose_today_plan
                _now = dt_util.now()
                # Solar — read directly from the forecast reader's cached data
                _peak_t = None
                _solar_remaining = None
                # (arch audit) through the one forecast read
                _fcd = available_forecast(self)
                if _fcd is not None:
                    _peak_t = _fcd.peak_time_today
                    _solar_remaining = _fcd.forecast_remaining_today_kwh
                # Night window — get HH:MM endpoints, resolve to datetime.
                # If we're past the window's start today, the next window opens
                # tomorrow (handled by get_offset_time returning today's time
                # and us adding a day when it's already past).
                _night_start = None
                _night_end_dt = None
                try:
                    ns_hhmm, ne_hhmm = self.time_manager.get_night_window()
                    _night_start = self.time_manager.get_offset_time(ns_hhmm)
                    if _night_start <= _now:
                        _night_start = _night_start + timedelta(days=1)
                    _night_end_dt = self.time_manager.get_offset_time(ne_hhmm)
                    if _night_end_dt <= _now:
                        _night_end_dt = _night_end_dt + timedelta(days=1)
                except (AttributeError, ValueError):
                    pass
                # #298 — battery ETAs are fleet-shared; computed once.
                # Best-guess from the CURRENT power rate; steady-state at
                # the present rate is a useful approximation for "when
                # does this finish?" Suppress when SOC is already at the
                # boundary or the rate is too small for a sensible estimate.
                _MIN_USEFUL_RATE_KW = 0.2  # 200 W — below this an ETA is noise
                _battery_full_eta = None
                _battery_empty_eta = None
                try:
                    _bat_kw = (power.battery_power or 0.0) / 1000.0
                    _bat_cap = saved_home_size(self.config, 15.0)
                    _bat_soc = power.battery_soc if power.battery_soc is not None else None
                    # The battery-empty ETA references the real discharge
                    # floor — the reserve, where the inverter stops — not the
                    # priority level (the house runs on below it) nor the
                    # retired ``battery_minimum_soc`` knob.
                    _bat_floor = _battery_floor_for(self)[0]
                    # (#1601) full where the packs stop: a pack its
                    # inverter stops at 80 % is full there, not at 100 %
                    _to_full = _kwh_until_full(_bat_soc, _bat_cap,
                                               _sun_top_of(self))
                    if _bat_soc is not None and _bat_cap > 0:
                        if _bat_kw > _MIN_USEFUL_RATE_KW and _to_full is not None:
                            _battery_full_eta = _now + timedelta(
                                hours=_to_full / _bat_kw,
                            )
                        elif _bat_kw < -_MIN_USEFUL_RATE_KW and _bat_soc > _bat_floor:
                            remaining_kwh = (_bat_soc - _bat_floor) / 100 * _bat_cap
                            _battery_empty_eta = _now + timedelta(
                                hours=remaining_kwh / abs(_bat_kw),
                            )
                except (AttributeError, TypeError, ValueError, ZeroDivisionError):
                    pass

                # Per-charger plan composition (#464): night plan, target,
                # deadline, mode and live-session ETA are all PER-CHARGER
                # quantities, but the plan used to be composed once from the
                # primary charger's values — the EV card then rendered that
                # identical strip under every charger ("why is this bar the
                # same for both chargers?"). Compose one plan per charger;
                # the fleet ``today_plan`` stays the primary's plan for
                # sem-today-plan-card and as the card-side legacy fallback.
                _gv = (getattr(self, "_sink_verdicts", None) or {}).get("grid_export")
                _shared_plan_kwargs = dict(
                    now=_now,
                    upcoming_prices=result.get("tariff_upcoming"),
                    solar_peak_time=_peak_t,
                    solar_remaining_kwh=_solar_remaining,
                    night_start=_night_start,
                    night_end=_night_end_dt,
                    battery_full_eta=_battery_full_eta,
                    battery_empty_eta=_battery_empty_eta,
                    currency=result.get("tariff_currency", ""),
                    device_runs=self._device_run_rows(_now, _peak_t),
                    # (arc #921) the grid verdict's until: next closing / reopening
                    export_closes_at=(
                        getattr(_gv, "until", None)
                        if getattr(_gv, "state", "") == "open" else None),
                    export_reopens_at=(
                        getattr(_gv, "until", None)
                        if getattr(_gv, "state", "") == "closed" else None),
                )
                _primary_cid = (_dl_pcfg or {}).get("id")
                # Legacy flat-config installs have no ev_chargers list —
                # keep one (possibly empty) primary entry so the night
                # plan from the primary pipeline still yields EV rows.
                _plan_cfgs = [
                    c for c in (self.config.get("ev_chargers") or [])
                    if isinstance(c, dict) and c.get("id")
                ] or [_dl_pcfg if isinstance(_dl_pcfg, dict) else {}]
                _fleet_plan = None
                for _pcfg in _plan_cfgs:
                    _cid = _pcfg.get("id")
                    # Night plan: the per-charger one from the multi-charger
                    # loop; the primary additionally falls back to the
                    # primary-pipeline plan (single-charger installs never
                    # populate the per-charger dict). Both dicts are rebuilt
                    # each cycle, so day cycles see None here.
                    _np_c: Any
                    _np_c = self._night_plan_per_charger.get(_cid)
                    if _np_c is None and _cid == _primary_cid:
                        _np_c = self._cycle_night_plan
                    _ev_remaining = _np_c.remaining_kwh if _np_c else None
                    _ev_deadline_dt = _np_c.deadline_dt if _np_c else None
                    _ev_rate_kw = None
                    # (#967) the daytime preview's own three answers: what the
                    # row is (estimate vs booking), and whether a cheap-hours
                    # mode would hold through the window open.
                    _ev_row_detail = None
                    _ev_wait_preview = False
                    _ev_next_cheap_preview = None
                    if _np_c and _np_c.hours_to_deadline and _np_c.hours_to_deadline > 0 and _np_c.remaining_kwh:
                        # The planner's reachable=True implies remaining/rate <= hours_left;
                        # this is the rough effective rate (peak-managed unless forcing).
                        _ev_rate_kw = _np_c.remaining_kwh / max(0.1, _np_c.hours_to_deadline)
                    # Daytime fallback (#282): the night planner only runs inside the
                    # night window, so during the day the plan is None and the strip
                    # would have no EV rows. Estimate remaining_to_min from the daily
                    # target vs accumulated, and resolve deadline from the charger
                    # config so the EV card can show "tonight's plan" as a preview.
                    #
                    # Gate on the charge mode permitting night charging (#277
                    # Phase B): when the user's mode never grid-charges
                    # overnight, surfacing a "EV will charge at 21:22" row is
                    # misleading — the charger will NOT actually charge.
                    if _ev_remaining is None or _ev_remaining <= 0.1:
                        try:
                            _night_on = _cid and self._mode_allows_night_charging(_pcfg)
                            if not _night_on:
                                raise ValueError("charge mode disables night charging — no EV preview")
                            # (#967) ONE producer of the night need. This branch
                            # used to re-derive it from ``daily_ev_target`` — a
                            # per-DAY kWh knob that is not even the target type
                            # of a SOC-target charger — at a literal 4.1 kW.
                            # @alexmc1510's strip promised a 4.5 kWh / 4.1 kW bar
                            # (20:36–21:41, inside his punta band) for a 19.8 kWh
                            # need. ``build_night_target_map`` is the answer the
                            # planner and the reactive layer both charge on.
                            from .ev_control import amps_from_headroom
                            from .ev_night_targets import build_night_target_map
                            from .ev_tariff_planner import (
                                affordable_start, window_charge_end)
                            from .today_plan import ev_preview_inputs
                            _need = float(build_night_target_map(self, energy).get(_cid) or 0.0)
                            if _need > 0.1:
                                _wpa_p = self._ev_watts_per_amp(_cid, _pcfg)
                                _min_a = int(_pcfg.get("ev_min_current") or 6)
                                _max_a = int(_pcfg.get("ev_max_current")
                                             or DEFAULT_MAX_CHARGING_CURRENT)
                                # the rate the reactive night charge will actually
                                # run at — the same headroom math as _compute_night_plan
                                _pm_a = amps_from_headroom(
                                    self._planning_peak_w()
                                    - self._expected_night_home_w(energy),
                                    _wpa_p, _min_a, _max_a)
                                _ev_remaining, _ev_rate_kw, _ev_row_detail = ev_preview_inputs(
                                    night_need_kwh=_need, peak_managed_amps=_pm_a,
                                    watts_per_amp=_wpa_p, gate_covered=False)
                                # Resolve deadline from charger config — same path the
                                # planner uses, just without the full plan computation.
                                _ev_deadline_dt = departure_for(
                                    _pcfg, _now, self.config,
                                    calendar_next=_calendar_next_for(self, _cid))
                                # (#967) and the preview holds through an expensive
                                # window open exactly as the night will (D3), so the
                                # strip never promises a start in the peak band.
                                _lvl = PriceView(getattr(
                                    self, "_tariff_provider", None)).hold_level_at_fn()  # (#1372, #1387)
                                if (self._tariff_optimized_for(_pcfg) and _lvl is not None
                                        and _night_start and _ev_deadline_dt
                                        and _ev_rate_kw > 0):
                                    # (#1308) only the hours that night can
                                    # charge in, as the night plan counts them
                                    _w_end: Any
                                    _w_end = window_charge_end(
                                        _ev_deadline_dt, _night_start,
                                        _night_end_dt,
                                        bool(_pcfg.get("finish_by_departure")),
                                        # (#1609) a kWh day's roll, the
                                        # first after this window opens
                                        need_end=kwh_day_end(
                                            _pcfg, _night_start, self.config))
                                    from .day_ledger import tariff_edges
                                    _afford = affordable_start(
                                        _night_start, _w_end,
                                        _ev_remaining, _ev_rate_kw, _lvl,
                                        # (#1456) a change inside an hour
                                        tariff_edges(getattr(
                                            self, "_tariff_provider", None),
                                            _night_start, _w_end))
                                    if _afford is not None and _afford > _night_start:
                                        _ev_wait_preview = True
                                        _ev_next_cheap_preview = _afford
                        except (ValueError, TypeError, AttributeError):
                            pass
                    # #298 — live target ETA while THIS charger's session is in
                    # progress. Uses the charger's own power reading (already in
                    # ``result`` from the per-charger block above); falls back
                    # to the fleet total only when the per-charger key is
                    # missing (legacy single-charger path).
                    _ev_target_eta = None
                    _ev_target_kwh = None
                    try:
                        _pwr_w = result.get(f"charger_{_cid}_power")
                        if _pwr_w is None:
                            # FLEET-READ: legacy single-charger fallback — no
                            # per-charger power key exists, so the fleet
                            # total IS this charger's power.
                            _pwr_w = power.ev_power or 0.0
                        _ev_kw = float(_pwr_w or 0.0) / 1000.0
                        if _ev_kw > _MIN_USEFUL_RATE_KW:
                            # Target preference: explicit Max ceiling > daily
                            # target. Matches the surplus-stop semantics
                            # from #245 — Max is where solar charging stops,
                            # the natural ETA for an active session. Falls
                            # back to Min if Max isn't set so something is
                            # still surfaced.
                            # (#1539) A charger's own "At least" of 0 is a
                            # value: it no longer reads as the default.
                            from ..consts.ev_charge_modes import (
                                at_least_is_set,
                                at_least_kwh,
                            )
                            _ev_target = _pcfg.get("daily_ev_target_max") or (
                                None if at_least_is_set(_pcfg)
                                else self.config.get("daily_ev_target_max"))
                            if not _ev_target:
                                _ev_target = at_least_kwh(self.config, _pcfg)
                            _ev_daily = (
                                self._charger_daily_kwh(_cid, energy)
                                if _cid else (getattr(energy, "daily_ev", 0.0) or 0.0)
                            )
                            _remaining_to_target = max(
                                0.0, float(_ev_target) - float(_ev_daily),
                            )
                            if _remaining_to_target > 0.1:
                                _ev_target_eta = _now + timedelta(
                                    hours=_remaining_to_target / _ev_kw,
                                )
                                _ev_target_kwh = float(_ev_target)
                    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
                        pass

                    _plan = compose_today_plan(
                        **_shared_plan_kwargs,
                        ev_min_remaining_kwh=_ev_remaining,
                        ev_deadline=_ev_deadline_dt,
                        ev_tariff_optimized=self._tariff_optimized_for(_pcfg),
                        # (#967) by day the preview's own hold stands in for the
                        # night plan's — the same latest_affordable_start
                        ev_tariff_waiting=bool(
                            _np_c.should_wait_for_cheap if _np_c else _ev_wait_preview
                        ),
                        ev_next_cheap_window=(
                            _np_c.next_cheap_start
                            if _np_c and _np_c.next_cheap_start else _ev_next_cheap_preview
                        ),
                        # (#742) the joint plan's blocks drive the strip
                        # when covered; None = reactive fallback.
                        ev_plan_blocks=self._ev_blocks_for(_cid) if _cid else None,
                        ev_effective_rate_kw=_ev_rate_kw,
                        ev_row_detail=_ev_row_detail,
                        ev_target_eta=_ev_target_eta,
                        ev_target_kwh=_ev_target_kwh,
                    )
                    if _cid:
                        result[f"charger_{_cid}_today_plan"] = _plan
                    if _fleet_plan is None or _cid == _primary_cid:
                        _fleet_plan = _plan

                result["today_plan"] = (
                    _fleet_plan if _fleet_plan is not None
                    else compose_today_plan(**_shared_plan_kwargs)
                )
            except Exception as e:
                _LOGGER.debug("today_plan compose failed (#282): %s", e)
                result["today_plan"] = []

            # (#638 G3c) The shadow energy plan, published for the card.
            # Read from the stash rather than recomputed: the plan is stamped
            # ONCE per night by ``_shadow_energy_plan`` and must read the
            # same on every cycle after it — recomputing here would give the
            # card a value that drifts away from the one the logs quote.
            # (#638 G4) ``actuation`` rides along LIVE (not from the stash):
            # flipping the switch mid-night must change the chip on the next
            # cycle, not on the next stamp.
            _onp = getattr(self, "_energy_plan_shadow", None)
            # (#638 C7) ``coverage`` rides LIVE beside ``actuation``: a
            # demand falling to the reactive layer mid-night must change
            # the card on the next cycle, not on the next stamp.
            result["energy_plan"] = (
                {**_onp,
                 "actuation": bool(getattr(
                     self, "_energy_plan_actuation", False)),
                 "coverage": self._plan_coverage_view(),
                 "coverage_why": self._plan_coverage_why()}
                if isinstance(_onp, dict) else _onp)
            # (#638 consolidation / #722) the NEXT energy day's books,
            # previewed for the card's Tomorrow view — live like
            # ``actuation``, never stamped: the plan for that day honestly
            # does not exist yet.
            try:
                result["energy_plan_tomorrow"] = (
                    self._compose_tomorrow_preview(power))
            except Exception:  # noqa: BLE001 — a preview never costs a cycle
                result["energy_plan_tomorrow"] = None
            # (#1529) Charge pacing is removed. A cap it left on the
            # battery's charge-power limit goes back, once.
            try:
                await self._put_back_retired_charge_cap()
            except Exception:  # noqa: BLE001 — a put-back never costs a cycle
                _LOGGER.debug("retired charge cap: put-back failed",
                              exc_info=True)
            # (#755 pillar 4) Last night's verdict, on its OWN key. It has to
            # outlive the plan: ``energy_plan`` empties out in daylight, which
            # is exactly when somebody reads what the night taught.
            # (#1053) …with each row's name, looked up as it is published.
            result["energy_plan_review"] = self._published_review()

            # Hourly activity tracker for schedule card (#63)
            now_time = dt_util.now()
            today_date = now_time.date()
            if self._tracker_date != today_date:
                self._today_surplus_hours = [False] * 24
                self._today_ev_hours = [False] * 24
                self._tracker_date = today_date
                # (#1569) The solar downtime figure is per day, and the
                # reader starts each date's count itself, at the top of
                # the read. A reset here came after the analytics had
                # settled the new day with yesterday's minutes.
            # (#645) Decay is checked against its OWN persisted date, NOT the
            # in-memory tracker above — a restart re-initialises the tracker to
            # today and would swallow the rollover.
            self._run_due_daily_decay(now_time, today_date, power)
            # (#867) …and seal the month that just ended, once. Idempotent,
            # so running it every cycle costs a dict scan.
            self._record_completed_month(today_date)
            # (#829) Retention for SEM's own statistics-less status entities.
            # Off by default; the user sets it on the Config tab. Runs at most
            # once a calendar day and never touches an entity that carries
            # long-term statistics — see coordinator/retention.py.
            try:
                from .retention import retention_is_due, run_purge
                _ret = self.config.get("status_retention_days", 0)
                _today_s = str(today_date)
                if retention_is_due(_ret, self._retention_last_day, _today_s):
                    self._retention_last_day = _today_s
                    self.hass.async_create_task(run_purge(self.hass, _ret))
            except Exception as _e:  # noqa: BLE001
                _LOGGER.debug("retention purge skipped: %s", _e)
            hour = now_time.hour
            if surplus_data.surplus_total_w > 100:
                self._today_surplus_hours[hour] = True
            # FLEET-READ: "is the fleet drawing at all" gate for the
            # consumption hour-bucket — any charger counts.
            if power.ev_power > 10:
                self._today_ev_hours[hour] = True
            result["schedule_surplus_hours"] = list(self._today_surplus_hours)
            result["schedule_ev_hours"] = list(self._today_ev_hours)

            # Battery charge scheduler sensors (#6)
            bcs = self._battery_charge_scheduler
            result["battery_scheduler_state"] = bcs.state.value
            result["battery_scheduler_target_soc"] = bcs.decision.target_soc
            result["battery_scheduler_deficit_kwh"] = bcs.decision.deficit_kwh
            result["battery_scheduler_reason"] = bcs.decision.reason
            # (#638 C4c) the schedule view now derives from the stamped
            # plan's battery blocks — same dict shape as the deleted
            # NightChargeSchedule.as_dict, ev_w honestly 0.
            from .battery_charge_scheduler import schedule_view_from_plan
            result["battery_scheduler_schedule"] = schedule_view_from_plan(
                getattr(self, "_energy_plan_shadow", None), dt_util.now())

            # Predictor sensors (#3)
            result["predictor_training_status"] = self._predictor.training_status
            result["predictor_model_accuracy"] = self._predictor.model_accuracy_pct
            now = dt_util.now()
            # (#544) predicted_consumption_next_hour / _today_kwh /
            # predicted_solar_next_hour removed — published, never charted/read.
            surplus_window = self._predictor.predict_surplus_window(now)
            if surplus_window:
                result["predicted_surplus_window"] = surplus_window

            # (#1085 Part B) {device_id: {"action", "until"}} for every
            # device with an active override, for Diagnose and the
            # device cards. Empty dict = nothing active, the common case.
            from . import plan_override as _po
            _po_now = dt_util.now()
            result["plan_overrides"] = {
                device_id: _po.status_payload(self._plan_overrides, device_id, _po_now)
                for device_id in self._plan_overrides
                if _po.active_override(self._plan_overrides, device_id, _po_now) is not None
            }

            # 3a — full cycle incl. enrichment succeeded; clear the degrade flag
            # so the next enrichment failure warns again (warn-once per episode).
            self._enrich_degraded = False
            return result

        except Exception as e:
            if core_result is not None:
                # #589 3a — the failure is in the enrichment tail (the core
                # snapshot was already built). Publish the core data so
                # power/battery/EV/flows stay live instead of the whole
                # coordinator going UpdateFailed; only the analytics/diagnostic
                # keys added after the snapshot are missing this cycle.
                if not getattr(self, "_enrich_degraded", False):
                    self._enrich_degraded = True
                    _LOGGER.warning(
                        "SEM result enrichment failed after the core snapshot "
                        "(%s); publishing core data — some analytics/diagnostic "
                        "entities may be stale this cycle. Control (power, "
                        "battery, EV) is unaffected.", e, exc_info=True,
                    )
                return core_result
            # (#1523) No error line of SEM's own here. It was written on
            # every failed cycle, every ten seconds. Home Assistant's
            # coordinator writes one when the failing starts ("Error
            # fetching … data") and one when it works again ("Fetching …
            # data recovered"), through this logger. Its line has no
            # traceback, so the error says where it was raised.
            _what = f"{type(e).__name__}: {e} ({failure_site(e)})"
            if self.last_update_success:
                # the first failed cycle: the traceback, for a debug log
                _LOGGER.debug("SEM update failed: %s", _what, exc_info=True)
            raise UpdateFailed(
                f"Update failed: {_what}",
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": _what},
            ) from e

    # (#824) The capabilities SEM commands on a charger, and the phrase that
    # goes into the Repair so it says what was actually lost rather than
    # naming a config key at the user.
    _CONTROL_CAPABILITIES = (
        ("ev_current_control_entity", "set the charging current"),
        ("ev_start_stop_entity", "start and stop charging"),
    )

    #: (#915) strikes before a not-reflected battery write becomes a Repair
    BATTERY_WRITE_STRIKES: int = 3

    def _verify_battery_writes(self, result: dict[str, Any]) -> None:
        """(#915) Did each battery's last control write TAKE?

        (#1124) EVERY battery is asked. Through ``_primary_battery_adapter()``
        alone, a second battery (two Sessys) could ignore every write and
        only the log said so — no Repair, no verdict on the card.

        The card has one verdict for the house: False when any battery's
        write was judged not kept this cycle, else True when one was kept,
        else None (nothing judged). The strikes are the highest."""
        verdicts = []
        strikes = 0
        for bid, ad in self._live_battery_adapters():
            verify = getattr(ad, "verify_pending_write", None)
            if not callable(verify):
                continue
            try:
                v = verify()
            except Exception as exc:  # noqa: BLE001 — one battery never costs the rest
                _LOGGER.debug("battery %s: write read-back failed: %s", bid, exc)
                continue
            verdicts.append(v)
            strikes = max(strikes, int(
                getattr(ad, "write_not_taken_strikes", 0) or 0))
            try:
                self._raise_or_clear_battery_write_repair(ad, v)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("battery %s: write Repair failed: %s", bid, exc)
        if not verdicts:
            return
        result["battery_control_write_verified"] = (
            False if any(v is False for v in verdicts)
            else True if any(v is True for v in verdicts) else None)
        result["battery_control_write_strikes"] = strikes

    def _check_battery_picks(self) -> None:
        """(#1544) Three things a battery entity the user picked can get
        wrong, each told once as a Repair and cleared once it fits. Reads
        only: no command changes here.

        * a select that does not list the option SEM needs (held back by the
          adapter, ``select_misfits``);
        * a hold option whose own words order a discharge or a charge;
        * a discharge limit the entity shows and the battery ignores
          (``limit_ignored``), in a home with one battery."""
        from . import repair_issues as _ri
        from .battery_adapters.hold_select import refused_hold_option
        told: dict[str, Any]
        told = self.__dict__.setdefault("_battery_picks_told", {})

        def _tell(key: str, story: Any, raise_: Any, clear: Any) -> None:
            """Raise on a new story, clear once per lifetime and on the edge
            (the Repair of the last lifetime outlives a reload)."""
            if story != told.get(key, "?"):
                told[key] = story
                if story is None:
                    clear()
                else:
                    raise_()

        refused = refused_hold_option(self.config)
        _tell("hold", refused,
              lambda: _ri.raise_battery_hold_option_wrong(
                  self.hass, entity_id=refused[0], option=refused[1]),  # type: ignore[index]  # raised only with a story
              lambda: _ri.clear_battery_hold_option_wrong(self.hass))

        misfits: dict[str, Any] = {}
        ignoring: Any = None
        left: Any = None
        for _bid, ad in self._live_battery_adapters():
            # (#1362) a hold select SEM put back and the battery is not back
            story = getattr(ad, "put_back_left", None)
            if isinstance(story, tuple) and len(story) == 3:
                left = story
            ask = getattr(ad, "select_misfits", None)
            found = ask() if callable(ask) else None
            if isinstance(found, dict):
                misfits.update(found)
            ask = getattr(ad, "limit_ignored", None)
            if callable(ask) and ask() is True:
                ignoring = ad

        for ent in self._battery_repair_entities() | set(misfits):
            if ent.split(".", 1)[0] not in ("select", "input_select"):
                continue
            fit: Any = misfits.get(ent)
            if fit is not None and fit != told.get(f"option:{ent}"):
                # one Repair per fault: nothing is written any more
                _ri.clear_battery_control_write_not_taken(self.hass, ent)
            _tell(f"option:{ent}", fit,
                  lambda e=ent, f=fit: _ri.raise_battery_option_not_listed(
                      self.hass, e, wanted=", ".join(f[0]),
                      options=", ".join(f[1])),
                  lambda e=ent: _ri.clear_battery_option_not_listed(self.hass, e))

        _tell("put_back", left[:2] if left else None,   # the read may flip
              lambda: _ri.raise_battery_put_back_not_done(
                  self.hass, entity_id=left[0], back=left[1], shown=left[2]),
              lambda: _ri.clear_battery_put_back_not_done(self.hass))

        if ignoring is not None and not self._one_battery_home():
            ignoring = None
        limit_ent = str(getattr(ignoring, "_discharge_control_entity", "") or "")
        _tell("limit", limit_ent or None,
              lambda: _ri.raise_battery_limit_not_followed(
                  self.hass, limit_ent,
                  limit=f"{ignoring.last_discharge_limit_w:.0f} W",
                  power=f"{abs(ignoring._pack_w or 0.0):.0f} W"),
              lambda: _ri.clear_battery_limit_not_followed(self.hass))

    def _one_battery_home(self) -> bool:
        """(#1544) Is there one battery, as far as SEM can tell?

        With several, one power sensor may add up what a limit holds one by
        one (two at 1000 W each read 2000 W). No reading says that a sensor
        does so, so a home that shows any sign of a second battery is not
        judged: two batteries read, two battery rows in the Energy
        Dashboard, or a battery sensor that is a group of several (Home
        Assistant's sum helper names its members in ``entity_id``). One
        template sensor over several, in one row, shows none of these."""
        from ..ha_energy_reader import battery_units
        if len(self._live_battery_adapters()) != 1:
            return False
        ed = getattr(getattr(self, "_sensor_reader", None),
                     "_energy_dashboard_config", None)
        units = battery_units(ed)
        rows = [getattr(ed, key, None) for key in (
            "battery_charge_energy_list", "battery_discharge_energy_list")]
        if any(isinstance(r, (list, tuple)) and len(r) > 1
               for r in (units, *rows)):
            return False
        for eid in (*units, self.config.get("battery_power_sensor")):
            state = self.hass.states.get(eid) if isinstance(eid, str) and eid else None
            members = getattr(state, "attributes", {}).get("entity_id")
            if isinstance(members, (list, tuple)) and len(members) > 1:
                return False
        return True

    def _battery_discharge_rate_caveat(self) -> Any | None:
        """(#827) The note of a battery whose discharge rate the inverter
        sets, not SEM (a Deye in Selling First) — (#1124) whichever battery
        it is. Through the first battery alone, a Deye second in the list
        never had its note shown."""
        for _bid, ad in self._live_battery_adapters():
            cav = getattr(ad, "discharge_rate_caveat", None)
            if callable(cav) and getattr(ad, "_system_work_mode_control", False):
                return cav()
        return None

    def _charge_command_share(self, power: PowerReadings | None = None) -> tuple[float, list[Any]] | None:
        """(#1367) ``(share, unable_ids)``: the part of the fleet's kWh whose
        adapter has a charge command set up, and the packs that take none. None
        when SEM could not ask (no adapter built yet, or one failed to
        answer) — the caller then plans as before. A pack whose inverter
        refused the charge lately (#1346), or whose charge SEM gave up for a
        charge target it could not set (#1413), takes none either."""
        adapters = self._live_battery_adapters()
        if not adapters:
            return None
        # a pack read this cycle with no adapter yet: the share would be of
        # the wrong whole — could not ask
        packs = getattr(power, "batteries", None) or {}
        if len(packs) > len(adapters):
            return None
        able: list[Any]
        unable: list[Any]
        able, unable = [], []
        # (#1346) packs whose inverter refused the charge command lately
        self._charge_refused_ids = set()
        # (#1413) packs whose charge SEM gave up lately: no charge target set
        self._charge_unset_ids = set()
        from .battery_adapters import stand_in
        for bid, ad in adapters:
            try:
                # a configuration fact, never a live gate (the plan is
                # stamped once a night)
                ok = ad.charge_command_configured
                # (#1570) a generic stand-in for a brand still loading
                # answers for itself: could not ask
                if ok is False and stand_in(ad):
                    return None
            except Exception:  # noqa: BLE001 — could not ask
                return None
            if not isinstance(ok, bool):
                return None
            if ok and getattr(ad, "charge_refused", False) is True:
                ok = False
                self._charge_refused_ids.add(bid)
            elif ok and getattr(ad, "charge_target_unset", False) is True:
                ok = False
                self._charge_unset_ids.add(bid)
            (able if ok else unable).append(bid)
        if not unable:
            return 1.0, []
        if not able:
            return 0.0, unable
        caps = {}
        for bid, _ad in adapters:
            try:
                caps[bid] = float(self._pack_share_kwh(bid, power) or 0.0)
            except (TypeError, ValueError, AttributeError):
                caps[bid] = 0.0
        total = sum(caps.values())
        share = (sum(caps[b] for b in able) / total if total > 0
                 else len(able) / len(adapters))
        return share, unable

    def _sale_command_set(self, power: PowerReadings | None = None) -> bool | None:
        """(#1570) Does any battery take a sale command? The sale's twin of
        :meth:`_charge_command_share`, read when the plan is made.

        It asks ``supports_forced_discharge``, the rule the actuator drops a
        sale by (``unsent_why``): no sale control set, or one withdrawn after
        refusals (#840). False only when every battery says no. None when SEM
        could not ask (no adapter built yet, a pack read with no adapter, an
        answer that is no bool, a generic stand-in the cycle will still swap
        for its brand's, ``stand_in``): the plan then plans the sale as
        before.
        The user's mode and "may sell" switch are not asked: they change
        between plans, and the live sale reads them each cycle."""
        adapters = self._live_battery_adapters()
        if not adapters:
            return None
        packs = getattr(power, "batteries", None) or {}
        if len(packs) > len(adapters):
            return None
        from .battery_adapters import stand_in
        for _bid, ad in adapters:
            try:
                ok = ad.supports_forced_discharge
                # a stand-in's "no" is its own, not the battery's (review)
                if ok is False and stand_in(ad):
                    return None
            except Exception:  # noqa: BLE001 — could not ask
                return None
            if not isinstance(ok, bool):
                return None
            if ok:
                return True
        return False

    def _legionella_cheap_hours_left(self, hw: Any) -> Optional[float]:
        """(#1368) The cheap hours between now and the Legionella run's due
        time, from the tariff's own schedule or forecast. None = not known
        (no provider, a tank on its own tariff, no run yet, due later than
        a day): the tank then uses its plain 12-hour rule."""
        try:
            from .price_view import PriceView
            prov = getattr(self, "_tariff_provider", None)
            dev = (getattr(self._surplus_controller, "_devices", {}) or {}).get("hot_water")
            if (prov is None or PriceView(prov).level_at_fn() is None
                    or getattr(hw, "_last_legionella_time", None) is None
                    or any(getattr(dev, k, None) for k in
                           ("tariff_rate", "tariff_entity", "tariff_meter"))):
                return None
            left_h = float(hw.legionella_interval_hours) - float(hw.hours_since_legionella)
            if not 0.0 < left_h <= 24.0:
                return None
            now = dt_util.now()
            # a price forecast that ends before the due time (tomorrow's
            # prices are not out yet) would count too few cheap hours.
            # (#1372) Kept as it was: a curve whose last point starts up to
            # an hour before the due time still counts as complete, so the
            # tolerance is 1 h minus the slot length (0 on an hourly curve).
            slot_h = getattr(prov, "detect_slot_hours", None)
            slot_h = (slot_h() if callable(slot_h) else None) or 1.0
            return PriceView(prov, now=now).cheap_hours(
                now, now + timedelta(hours=left_h), step_min=15,
                tolerance_h=1.0 - float(slot_h))
        except Exception:  # noqa: BLE001 — not known
            return None

    def _legionella_good_hour_now(self, true_surplus_w: float, tariff_data: Any,
                                  share: float = 0.8) -> bool:
        """(#1369) A sunny hour for the hot water tank: the loads' free
        surplus (which already counts what running loads draw) covers its
        rating. This is the sun's half; a cheap hour is asked apart
        (#1368). A due run still runs from any source at its due time.
        Anything unread is no."""
        try:
            dev = (getattr(self._surplus_controller, "_devices", {}) or {}).get("hot_water")
            if dev is None:
                return False
            rated = float(getattr(dev, "rated_power", 0.0) or 0.0)
            if rated <= 0 or true_surplus_w is None:
                return False
            # the loads' surplus already adds back what running loads draw;
            # 80 % will do: the run buys all of it anyway once it is due
            return float(true_surplus_w) >= share * rated
        except Exception:  # noqa: BLE001 — a wrong read is "not a good hour"
            return False

    def _live_battery_adapters(self) -> list[tuple[Any, Any]]:
        """(#1124) ``(battery_id, adapter)`` for the batteries of the last
        cycle — every cached adapter before the first one has run."""
        adapters = getattr(self, "_battery_adapters", None) or {}
        live = getattr(self, "_live_battery_ids", None)
        return [(bid, ad) for bid, ad in list(adapters.items())
                if live is None or bid in live]

    #: (#1140) The sweep repeats this often once the first one has run.
    ORPHAN_REPAIR_PERIOD_S: float = 3600.0
    #: (#1140) Fewer reads than this in a window say too little about what
    #: SEM reads: the sensor Repairs are left alone that time.
    ORPHAN_REPAIR_MIN_READS: int = 3
    #: (#1140) The config keys that name a battery entity a battery Repair
    #: can be filed under — written (#915, #840), or watched (#845, #827).
    _BATTERY_REPAIR_ENTITY_KEYS = (
        "battery_force_discharge_control_entity",
        "battery_force_discharge_entities",
        "battery_discharge_control_entity",
        "battery_discharge_control_entities",
        "battery_strategy_control_entity",
        "battery_strategy_entities",
        "battery_operating_mode_entity",
        "deye_system_work_mode_entity",
        "battery_charge_select_entity",       # (#1346)
        "battery_hold_select_entity",         # (#1362)
        "battery_power_direction_entity",     # (#1544)
    )

    def _sweep_orphan_repairs(self) -> None:
        """(#1140) Clear the Repairs of a sensor, battery entity or device SEM
        no longer uses.

        Each of them is cleared only by the check that raised it, and that
        check runs only for what SEM still reads, writes or drives. Change the
        grid sensor, and the old one's "unavailable" Repair stayed for good.

        The first sweep waits until HA runs, the Energy Dashboard sensors are
        found, and ``UNAVAILABLE_REPAIR_THRESHOLD_S`` has passed — the wait a
        late entity gets everywhere else — so every read has been asked once.
        Then it repeats every ``ORPHAN_REPAIR_PERIOD_S``, for an owner that
        leaves while SEM runs (a load gone from the Energy Dashboard). A
        Repair wrongly cleared costs little: its check files it again if the
        fault is still there."""
        import time as _time
        from homeassistant.core import CoreState
        from . import repair_issues as _ri
        if (getattr(self.hass, "state", None) is not CoreState.running
                or getattr(self, "_ed_resolve_pending", False)):
            self._orphan_sweep_at = None        # not ready: wait again
            return
        now = _time.monotonic()
        due = getattr(self, "_orphan_sweep_at", None)
        if due is None:
            self._orphan_sweep_at = now + _ri.UNAVAILABLE_REPAIR_THRESHOLD_S
            return
        if now < due:
            return
        self._orphan_sweep_at = now + self.ORPHAN_REPAIR_PERIOD_S
        read, cycles = self._sensor_reader.entities_read()
        # Too few reads, or an Energy Dashboard SEM could not read (it then
        # reads the fallback keys, not the sensors it normally does), say
        # too little about what SEM reads: leave the sensor Repairs alone.
        judged = (cycles >= self.ORPHAN_REPAIR_MIN_READS
                  and getattr(self, "_ed_answered", False))
        _ri.clear_orphan_repairs(
            self.hass,
            read_entities=read if judged else None,
            battery_entities=self._battery_repair_entities(),
            device_ids=self._driven_device_ids(),
        )
        if judged:
            self._sensor_reader.forget_unread(read)

    def _battery_repair_entities(self) -> set[str]:
        """(#1140) Every entity a battery Repair may name: the ones the
        config names, and the ones the built adapters hold."""
        found = set()
        for key in self._BATTERY_REPAIR_ENTITY_KEYS:
            val = self.config.get(key)
            for v in (val if isinstance(val, (list, tuple)) else [val]):
                if isinstance(v, str) and v:
                    found.add(v)
        for ad in list((getattr(self, "_battery_adapters", None) or {}).values()):
            for attr in ("_force_discharge_entity", "_discharge_control_entity",
                         "_strategy_entity", "_system_work_mode_entity"):
                v = getattr(ad, attr, None)
                if isinstance(v, str) and v:
                    found.add(v)
        return found

    def _driven_device_ids(self) -> set[str]:
        """(#1140) Every id a ``charger_actuation_failed`` Repair may name:
        the devices registered for control now (chargers, and loads driven by
        current under their own id), every saved charger (a parked one comes
        back without a reload), and the primary charger the start-up retry
        may still find (#1139's rule)."""
        from ..charger_refs import REFS_KEY
        ids = set()
        sc = getattr(self, "_surplus_controller", None)
        evs = getattr(self, "_ev_devices", None) or {}
        for reg in (getattr(sc, "_devices", None) or {}, evs):
            for did, dev in list(reg.items()):
                ids.add(str(did))
                ids.add(str(getattr(dev, "device_id", did)))
        ev = getattr(self, "_ev_device", None)
        if ev is not None and getattr(ev, "device_id", None):
            ids.add(str(ev.device_id))
        for c in self.config.get("ev_chargers") or []:
            if isinstance(c, dict) and c.get("id"):
                ids.add(str(c["id"]))
        entry = getattr(self, "config_entry", None)
        if not evs and REFS_KEY not in (getattr(entry, "options", None) or {}):
            ids.add("ev_charger")
        return ids

    def _raise_or_clear_battery_write_repair(self, adapter: Any, verdict: Any) -> None:
        """(#915) Turn the adapter's read-back verdict into a Repair, once,
        and clear it the moment a write to that entity is reflected again."""
        from . import repair_issues as _ri
        entity_id = str(getattr(adapter, "last_unverified_entity", "") or "")
        raised = getattr(self, "_battery_write_repair_raised", None)
        if raised is None:
            self._battery_write_repair_raised: set[Any]
            raised = self._battery_write_repair_raised = set()
        strikes = int(getattr(adapter, "write_not_taken_strikes", 0) or 0)
        if verdict is True:
            # (#933) …and the entity this write proved, once per lifetime:
            # the Repair is persistent and ``raised`` is not, so one raised
            # before a restart or an options reload was never cleared.
            done = getattr(self, "_battery_write_reconciled", None)
            if done is None:
                self._battery_write_reconciled: set[Any]
                done = self._battery_write_reconciled = set()
            proved = str(getattr(adapter, "last_verified_entity", "") or "")
            # (#1124, class 83) A reflected write is evidence about the
            # entity it PROVED and nothing else. Every battery is asked now,
            # so clearing everything raised would let a healthy battery take
            # down the Repair of one that still ignores SEM — and that one
            # filed it again on each judged miss. Two batteries set up on
            # one entity (#531 warns about it) share one Repair: it stays
            # while the OTHER one has three strikes or more and its last
            # miss was on that entity.
            _live = getattr(self, "_live_battery_ids", None)
            ignored_elsewhere = any(
                other is not adapter
                and (_live is None or bid in _live)
                and str(getattr(other, "last_unverified_entity", "") or "") == proved
                and int(getattr(other, "write_not_taken_strikes", 0) or 0)
                >= self.BATTERY_WRITE_STRIKES
                for bid, other in list((getattr(self, "_battery_adapters", None)
                                        or {}).items()))
            if proved and not ignored_elsewhere:
                if proved in raised or proved not in done:
                    _ri.clear_battery_control_write_not_taken(self.hass, proved)
                raised.discard(proved)
                done.add(proved)
            # (#945) A reflected write retires the silence clock below — for
            # the entity it PROVED, not for every entity: a primary switch
            # would otherwise re-arm another battery's hold from zero.
            silent = getattr(self, "_battery_write_silent_since", None)
            if silent and proved:
                silent.pop(proved, None)
        elif (verdict is False and entity_id
              and strikes >= self.BATTERY_WRITE_STRIKES
              and entity_id not in raised):
            # (#945, bug class 86) A cycle count is not a clock.
            # ``verify_pending_write`` reports a vanished entity as "reads
            # missing" deliberately and that evidence stays — but silence is
            # also what EVERY entity looks like while its integration loads,
            # so on its own it must not file an ERROR Repair three cycles
            # into a restart. Silence waits out the same wall-clock hold
            # #824 gives the charger's control entities (#611's warm-up); a
            # register that answered with the WRONG number is evidence and
            # files at once.
            silent_since = getattr(self, "_battery_write_silent_since", None)
            if silent_since is None:
                self._battery_write_silent_since: dict[Any, Any]
                silent_since = self._battery_write_silent_since = {}
            _st = self.hass.states.get(entity_id)
            _sv = str(getattr(_st, "state", "") or "").strip().lower()
            if _st is None or _sv in ("unavailable", "unknown", "none", ""):
                import time as _time
                _now = _time.monotonic()
                if (_now - silent_since.setdefault(entity_id, _now)
                        < _ri.UNAVAILABLE_REPAIR_THRESHOLD_S):
                    return
            else:
                silent_since.pop(entity_id, None)
            raised.add(entity_id)
            _ri.raise_battery_control_write_not_taken(
                self.hass, entity_id=entity_id,
                wanted=getattr(adapter, "last_unverified_wanted", ""),
                seen=getattr(adapter, "last_unverified_seen", ""),
                strikes=strikes)

    #: (#1412) what the phase switch entity is for, in the Repair's words
    _PHASE_SWITCH_CAPABILITY = "switch between 1 and 3 phases"

    def _check_phase_switch_values(self, cid: str, charger_cfg: dict[str, Any], result: dict[str, Any]) -> None:
        """(#1412) The 1-phase and 3-phase values must fit the number they
        are written to.

        An install had 1000 and 4000 saved for a number that runs from 0 to
        32. Home Assistant refuses such a write, so no switch ever happened
        and nothing said why. The tick judges it (``_phase_switch_tick``:
        a real range, and a misfit that stands for several cycles) and no
        longer sends the write; this is the telling. The charger's
        ``phase_switch_valid`` goes False and the control-entity Repair
        (#824) names the entity and the value.

        Three answers from the tick, and only two act: a steady misfit
        raises; values that fit a real range clear; "could not ask" (the
        entity is not loaded, the tick has not run, the charger sets its
        phases by current) does neither — a Repair must not flash at every
        start, and one raised before a restart goes on the first cycle the
        values are seen to fit.
        """
        from . import repair_issues as _ri

        entity = charger_cfg.get("ev_phase_switch_entity")
        if not entity or not charger_cfg.get("ev_phase_switching_enabled", False):
            return
        raised = getattr(self, "_phase_values_repair_raised", None)
        if raised is None:
            self._phase_values_repair_raised: set[Any]
            raised = self._phase_values_repair_raised = set()
            self._phase_values_repair_reconciled: set[tuple[str, str]]
            self._phase_values_repair_reconciled = set()
        key = (str(cid), str(entity))
        problem = (getattr(self, "_phase_values_problem", None) or {}).get(cid)
        fits = (getattr(self, "_phase_values_ok", None) or {}).get(cid)
        if problem:
            result[f"charger_{cid}_phase_switch_valid"] = False
            if key not in raised:
                raised.add(key)
                _LOGGER.warning(
                    "#1412 %s: phase switch %s is %s — no phase switch is "
                    "sent until the values fit", cid, entity, problem)
                _ri.raise_charger_control_entity_broken(
                    self.hass, str(cid),
                    name=charger_display_name(self.hass, charger_cfg),
                    entity_id=str(entity),
                    capability=self._PHASE_SWITCH_CAPABILITY,
                    reason=problem,
                )
            return
        if fits is not True:
            return          # could not ask: neither raise nor clear
        # Never for an entity that is also a control entity: that Repair has
        # its own owner (``_check_charger_control_entities``).
        if any(str(charger_cfg.get(k) or "") == str(entity)
               for k, _cap in self._CONTROL_CAPABILITIES):
            return
        if key in raised or key not in self._phase_values_repair_reconciled:
            raised.discard(key)
            _ri.clear_charger_control_entity_broken(
                self.hass, str(cid), str(entity))
        self._phase_values_repair_reconciled.add(key)

    def _check_charger_control_entities(self, cid: str, charger_cfg: dict[str, Any], result: dict[str, Any]) -> None:
        """Pre-flight the entities SEM COMMANDS on this charger (#824).

        Not error handling: @onkelfu's template number carried an
        unsupported ``mode: slider``, so HA loaded it only as ``restored``
        and every write vanished WITHOUT raising. The existing
        ``charger_actuation_failed`` Repair needs three raised writes and
        therefore never fired. The failure produces no error, so the check
        has to look at the entity before trusting it.

        A broken entity waits out ``UNAVAILABLE_REPAIR_THRESHOLD_S`` before
        becoming a Repair — a restart's warm-up window must not cry wolf
        (#611) — but the per-charger verdict publishes immediately so the
        Configuration card can mark the row straight away.

        (#1032) ``unavailable`` is not always broken. Zaptec's "Charging"
        switch and Wallbox's pause switch go ``unavailable`` when their
        command does not apply — @OddmarDam got this ERROR Repair every
        time the car was unplugged. While the charger is not drawing, a
        start/stop entity its live device made unavailable is valid
        (``control_entity.device_says_not_now``). While it draws, the stop
        must be there, so it is judged on its state alone. The current
        entity is always judged alone: HA skips a write to an unavailable
        entity without an error, so this check is its only witness, while
        the switch has the enable path (#945) behind it.
        """
        from .control_entity import (
            CONTROL_ENTITY_DOMAINS, START_STOP_DOMAINS, validate_control_entity)
        from .sensor_reader import EV_ACTIVE_CHARGE_FLOOR_W
        from . import repair_issues as _ri

        try:
            drawing = (abs(float(result.get(f"charger_{cid}_power") or 0.0))
                       > EV_ACTIVE_CHARGE_FLOOR_W)
        except (TypeError, ValueError):
            drawing = False
        broken_now = None
        any_configured = False
        for key, capability in self._CONTROL_CAPABILITIES:
            start_stop = key == "ev_start_stop_entity"
            verdict = validate_control_entity(
                charger_cfg.get(key),
                lambda eid: (
                    self.hass.states.get(eid).state  # type: ignore[union-attr]  # asked for None on the next line
                    if self.hass.states.get(eid) is not None else None
                ),
                not_now=(
                    (lambda eid: _control_device_says_not_now(self.hass, eid))
                    if start_stop and not drawing else None),
                domains=(START_STOP_DOMAINS if start_stop
                         else CONTROL_ENTITY_DOMAINS),
            )
            result[f"charger_{cid}_{key}_valid"] = verdict.valid
            result[f"charger_{cid}_{key}_reason"] = verdict.reason
            if verdict.valid is None:
                continue
            any_configured = True
            entity_id = verdict.configured

            if verdict.valid:
                self._control_broken_since.pop((cid, entity_id), None)
                # (#933) …and once on this coordinator's first valid
                # verdict: the Repair is persistent and the raised-set is
                # not, so one raised before a restart — or before the reload
                # that fixing the helper caused — was never cleared.
                done = getattr(self, "_control_repair_reconciled", None)
                if done is None:
                    self._control_repair_reconciled: set[Any]
                    done = self._control_repair_reconciled = set()
                if ((cid, entity_id) in self._control_repair_raised
                        or (cid, entity_id) not in done):
                    self._control_repair_raised.discard((cid, entity_id))
                    _ri.clear_charger_control_entity_broken(
                        self.hass, str(cid), cast(str, entity_id))
                done.add((cid, entity_id))
                continue

            broken_now = broken_now or verdict.reason
            import time as _time
            now_mono = _time.monotonic()
            first = self._control_broken_since.setdefault(
                (cid, entity_id), now_mono)
            if ((cid, entity_id) not in self._control_repair_raised
                    and now_mono - first >= _ri.UNAVAILABLE_REPAIR_THRESHOLD_S):
                self._control_repair_raised.add((cid, entity_id))
                _ri.raise_charger_control_entity_broken(
                    self.hass, str(cid),
                    name=charger_display_name(self.hass, charger_cfg),  # (#1053)
                    entity_id=cast(str, entity_id),
                    capability=capability,
                    reason=verdict.reason or "unavailable",
                )

        # One roll-up for the card: False the moment any commanded entity is
        # broken, True when every configured one is live, None when this
        # charger names no control entity at all (service-driven brands).
        result[f"charger_{cid}_control_valid"] = (
            None if not any_configured else broken_now is None
        )
        result[f"charger_{cid}_control_reason"] = broken_now

    def _heat_pump_ledger_view(self, hp_controller: Any) -> tuple[dict[str, float], float, float, dict[str, str | None]]:
        """(#769) The heat pump's ledger row, its shifted part, and (#1432)
        when its day, month and year began — all read from ONE day key, the
        day the pump itself rolls on.

        A ``last_reset`` that moves in any other cycle than the row's drop
        makes Home Assistant count the drop as use, or the day twice. So the
        starts come from the same key as the kWh, in the same cycle.
        """
        hp_ledger = {
            "daily_kwh": 0.0, "monthly_kwh": 0.0,
            "yearly_kwh": 0.0, "lifetime_kwh": 0.0,
        }
        hp_shifted_today = 0.0
        hp_shifted_total = 0.0
        hp_starts: Dict[str, Optional[str]] = {}
        _calc = getattr(self, "_energy_calculator", None)
        if _calc is not None and hp_controller is not None:
            try:
                _day = getattr(hp_controller, "_daily_runtime_meter_day", None) \
                    or self.time_manager.get_current_meter_day_sunrise_based()
                hp_ledger = _calc.get_device_energy("heat_pump", _day)
                hp_shifted_today = _calc.get_device_shifted("heat_pump", _day)
                hp_shifted_total = _calc.get_device_shifted(
                    "heat_pump", _day, lifetime=True
                )
                hp_starts = dict(_calc.device_period_starts(_day))
            except (AttributeError, TypeError, ValueError):
                pass
        return hp_ledger, hp_shifted_today, hp_shifted_total, hp_starts

    @staticmethod
    def _heat_pump_sensor_state(hp_controller: Any) -> tuple[str, int, bool]:
        """Extract (mode, sg_ready_state_value, solar_boost) from a
        registered HeatPumpController for the sensor surface (#570).

        Returns the NORMAL defaults (``"normal"``, 2, ``False``) when no
        controller is registered — matching HeatPumpSensorData's own
        dataclass defaults. Before #570 the coordinator never copied the
        controller's live SG-Ready state into HeatPumpSensorData (the
        override promised in the pipeline comment was never implemented),
        so heat_pump_mode / heat_pump_sg_ready_state / heat_pump_solar_boost
        stayed frozen at those defaults even while the controller drove the
        relays to BOOST/FORCE_ON — RienduPre's Nibe read "normal · 2"
        with relay2 physically closed.
        """
        if hp_controller is None:
            return "normal", 2, False
        sg = getattr(hp_controller, "sg_ready_state", None)
        mode, sg_value = "normal", 2
        if sg is not None:
            sg_value = int(getattr(sg, "value", sg))
            mode = str(getattr(sg, "name", "normal")).lower()
        hp_stat = getattr(hp_controller, "hp_status", None)
        solar_boost = bool(getattr(hp_stat, "is_solar_boosted", False))
        return mode, sg_value, solar_boost

    def _per_battery_config(self, idx: int, count: int = 1) -> dict[str, Any]:
        """Config for the battery at position ``idx`` with per-battery
        control entities overlaid (#523 multi-battery).

        SEM senses each battery separately but historically controlled
        them with single global entities, so only one battery could be
        force-discharged / limited. The ``battery_*_entities`` LIST keys
        (parallel to the Energy-Dashboard ``battery_power_list`` order)
        give each unit its own control entity. Empty / missing → the
        global single-entity keys apply (single-battery installs and
        existing configs are unchanged).

        Mode + reserve follow the controls the install HAS (#1071), not
        whichever store happens to hold a value:

        * per-battery controls (``select.sem_battery_b<N>_mode``) → the
          ``battery_modes[idx]`` slot; an unset slot is ``auto``, the value
          that select shows. The global key must NOT bleed in (#531: a
          single→multi upgrade showed ``auto`` in the UI while a stale
          global ``force_discharge`` drove every battery).
        * the one global control (``select.sem_battery_mode``) → the scalar
          ``battery_mode`` for EVERY battery; the lists are ignored. A
          one-battery install that kept a ``battery_modes`` list let that
          list shadow every write to the select it shows (#1071).

        An unset reserve is ``DEFAULT_BATTERY_RESERVE_SOC`` in both cases —
        the value its number shows (an unset per-battery slot here, an unset
        scalar in ``reserve_soc_of``). It was 0 % while the number showed
        20 %, so a manual sell drained past the floor on screen.

        The control-entity lists drive only while more than one battery runs
        (``count``, #1089): a slot saved while a home had two batteries must
        not override the one shared entity it shows once it has one.

        Which controls exist is ``battery_control_slugs``, captured before
        the first refresh. ``count`` (the live battery count) stands in only
        where nothing was captured.
        """
        cfg = self.config
        overrides: dict[str, Any] = {}
        # Control-entity overlays (force-discharge / discharge-limit /
        # strategy). (#1089) Only while more than one battery runs NOW: a
        # home down to one battery shows the one shared entity, and a slot
        # saved while it had two must not override it unseen. The live
        # count, not the captured slugs: the capture can be stale after a
        # battery is removed, or empty on a cold boot while two run — and a
        # Sessy b2 that loses its strategy select is built as the
        # inverter's battery (#531).
        # (#1195) Slot ``idx`` is this battery's: ``align_battery_slots``
        # keeps the lists in the order of the batteries read now.
        if count > 1:
            for list_key, single_key in PER_BATTERY_ENTITY_LISTS:
                lst = cfg.get(list_key)
                if isinstance(lst, list) and idx < len(lst) and lst[idx]:
                    overrides[single_key] = lst[idx]
        # Per-battery mode + reserve SOC (#523). Only when the install has
        # per-battery controls (#1071) — with the one global control the
        # scalar keys stand as they are, for every battery.
        if has_per_battery_controls(self, count):
            shown_defaults = {"battery_mode": DEFAULT_BATTERY_MODE,
                              "battery_reserve_soc": DEFAULT_BATTERY_RESERVE_SOC}
            for list_key, single_key in PER_BATTERY_SETTING_LISTS:
                if single_key not in shown_defaults:
                    # (#1373) a size weights the total level only; the
                    # global capacity stays what every other reader sees
                    continue
                shown_default = shown_defaults[single_key]
                lst = cfg.get(list_key)
                if isinstance(lst, list) and idx < len(lst) and lst[idx] not in (None, ""):
                    overrides[single_key] = lst[idx]
                else:
                    # #531: no per-battery value → what its control shows,
                    # never the single-battery global key.
                    overrides[single_key] = shown_default
        # With the one global control an unset scalar stays unset: its
        # readers resolve it (``reserve_soc_of``, mode → ``auto``).
        return {**cfg, **overrides} if overrides else cfg

    def _charge_end_soc(self, cfg: dict[str, Any]) -> "float | None":
        """(#1166) The pack's own end-of-charge level, or ``None``.

        Read from ``battery_charge_end_soc_entity`` — this battery's, via
        ``_per_battery_config``. SEM only reads it, never writes it: it is
        the user's setting on the inverter. Unset, missing, unavailable or
        not a number → ``None``, and the stall check keeps its 90 % rule.
        """
        eid = cfg.get("battery_charge_end_soc_entity")
        hass = getattr(self, "hass", None)
        if not eid or not isinstance(eid, str) or hass is None:
            return None
        try:
            st = hass.states.get(eid)
            return finite_float(st.state) if st is not None else None
        except (TypeError, ValueError, AttributeError):
            return None

    def _night_pack_levels(self, power: Any) -> tuple[Any, ...]:
        """(#1600) Each pack's level and the level it counts full at, for the
        battery night: ``((soc or None, full), ...)`` in battery order.

        ``full`` is ``full_soc_of`` of the pack's own end-of-charge level
        (``_charge_end_soc`` on its ``_per_battery_config``, the read Force
        charge ends from). ``soc`` is None when it is no reading this cycle.
        Each pack on its own level (class 3): a total would let a pack above
        its low level hide one below its own. Any doubt gives ``()``, which
        is no pack at its level: a check must not break the cycle it rides
        on."""
        from .battery_night import full_soc_of
        try:
            units = getattr(power, "batteries", None)
            if isinstance(units, dict) and units:
                count = len(units)
                return tuple(
                    ((float(u.soc_pct) if getattr(u, "soc_pct", None) is not None
                      and getattr(u, "soc_read", None) is not False else None),
                     full_soc_of(self._charge_end_soc(
                         self._per_battery_config(i, count))))
                    for i, u in enumerate(units.values()))
            read = (getattr(power, "battery_soc_known", True) is not False
                    and not getattr(power, "battery_soc_unavailable", False))  # DARK-SOC: record — a dark level is no pack at its level
            soc = getattr(power, "battery_soc", None)
            return (((float(soc) if read and soc is not None else None),
                     full_soc_of(self._charge_end_soc(
                         self._per_battery_config(0, 1)))),)
        except Exception:  # noqa: BLE001 — no level read is the 99 % rule
            return ()

    def _sun_top_pct(self, power: Any, tracker: Any) -> float:
        """(#1601) The level, in % of the whole battery, up to which the packs
        still take sun.

        Each pack's own end-of-charge level (``_charge_end_soc``, the read
        Force charge ends from) once the night tracker saw the pack stop
        there (``shown_top``), else 100. The role may hold a level where
        only a grid charge stops, and the sun fills the pack past it: so a
        level counts only once the pack has shown it, and a pack that goes
        past it loses it (the same proof the night's "full" asks, #1600).
        Weighted by each pack's own size (``fleet_top_pct``); sizes not all
        known take the highest top. Any doubt gives 100, the room counted
        before."""
        from .battery_night import full_soc_of
        from .charge_end import charge_end_level, fleet_top_pct
        try:
            shown = getattr(tracker, "shown_top", None)
            if not callable(shown):
                return 100.0

            def _top(i: int, count: int) -> float:
                end = charge_end_level(self._charge_end_soc(
                    self._per_battery_config(i, count)))
                return (end if end is not None and shown(i, full_soc_of(end))
                        else 100.0)

            units = getattr(power, "batteries", None)
            if isinstance(units, dict) and len(units) > 1:
                count = len(units)
                # each pack's own size, as the total level weighs them
                # (``_soc_by_size``); a size it does not give is unknown. A
                # pack whose level is not read is out of the total level:
                # 100 % for it, so it hides no room in the others
                return fleet_top_pct([
                    ((_top(i, count)
                      if getattr(u, "soc_pct", None) is not None
                      and getattr(u, "soc_read", None) is not False
                      else 100.0),
                     getattr(u, "capacity_kwh", None))
                    for i, u in enumerate(units.values())])
            return fleet_top_pct([(_top(0, 1), 1.0)])
        except Exception:  # noqa: BLE001 — no level read is room to 100 %
            return 100.0

    def _discharge_end_soc(self, cfg: dict[str, Any]) -> "float | None":
        """(#1358) See ``_discharge_end_reading``."""
        return _discharge_end_reading(self, cfg)

    def _battery_floor(self) -> "tuple[float, str]":
        """(#1358) See ``_battery_floor_for``."""
        return _battery_floor_for(self)

    def _arbitrage_enabled(self, battery_count: int = 0) -> bool:
        """(#533 / #638 C6+C7) Can battery→grid arbitrage act on THIS install?

        ONE fact, two consumers. The battery pipeline asks it to decide
        whether to compute market signals at all; the plan payload carries
        the answer so the card knows the advisor's verdict describes a
        CLOSED feature. Before this the rule was an inline expression in the
        pipeline and nowhere else — which is why the PROD card (16.08,
        battery in ``auto``, global toggle off) still printed "Battery
        arbitrage — no room to buy into…", explaining a trade nothing was
        ever going to make.

        Every default keeps it shut (#533 stands): no battery ships in
        ``allow_arbitrage`` and the global toggle defaults off. The user
        opens the valve — and only then does arbitrage owe an explanation.

        Reads defensively in the CLOSED direction: a valve we cannot see is
        shut. Arbitrage is opt-in, so False is the safe default — and this
        accessor must never be able to void the advice it gates.
        """
        if getattr(getattr(self, "_battery_scheduler_config", None),
                   "arbitrage_enabled", False):
            return True
        per_battery = getattr(self, "_per_battery_config", None)
        if not callable(per_battery):
            return False
        return any(
            str((per_battery(i, battery_count) or {}).get(
                "battery_mode", "auto") or "auto").lower() == "allow_arbitrage"
            for i in range(battery_count)
        )

    def _battery_adapter_context(
        self, battery_id: str, index: int = 0, count: int = 1,
    ) -> Dict[str, Any]:
        """Runtime-only context used to build a battery adapter (#709).

        Merges the coordinator config with the per-battery entity overlays,
        then injects the runtime scope — ``config_entry_id``, ``battery_id``
        and, for the Deye platform, a persistent ``DeyeSnapshotStore``.

        The store and scope are *runtime attachments*: they are passed to the
        adapter constructor and held on the adapter object only.  They are
        never written into entry ``data``/``options`` (HA serialises those),
        so nothing here can leak into persisted config.
        """
        base = self._per_battery_config(index, count) or dict(self.config)
        ctx = dict(base)
        entry_id = str(getattr(self.config_entry, "entry_id", "") or "")
        ctx.setdefault("config_entry_id", "")
        if entry_id:
            ctx["config_entry_id"] = entry_id
        ctx["battery_id"] = str(battery_id)
        # (#1180) one hold for the entry, shared by every battery: the packs
        # behind one inverter write the same charge-target number
        ctx["charge_target_hold"] = self._charge_target_hold()
        # (#1181) …and one record of the forced charges SEM started
        ctx["forced_charge_record"] = self._forced_charge_record()
        # (#1362) …and one of the selects SEM turned to a hold option
        ctx["battery_hold_record"] = self._battery_hold_record()
        # (#1275) …and one record of the sales per device: a stop to a device
        # ends every pack's sale on it
        sales = getattr(self, "_device_sales_obj", None)
        if not isinstance(sales, dict):
            self._device_sales_obj: dict[Any, Any]
            sales = self._device_sales_obj = {}
        ctx["device_sales"] = sales
        # (#1183) Which brand drives this battery is asked of its own
        # entities once the home has more than one: a brand integration
        # loaded for another battery is not this one's.
        ctx["battery_fleet_size"] = int(count)
        if count > 1:
            ctx["battery_own_entity_ids"] = self._battery_own_entities(index)
        platform = (ctx.get("battery_charge_platform") or "auto").lower()
        if platform == "deye":
            if not entry_id:
                # Never share a degenerate ``entry_id=''`` persistence scope
                # between config entries.  The Deye adapter then remains
                # unavailable/fail-closed until runtime identity is complete.
                ctx["deye_snapshot_store"] = None
            else:
                from .battery_adapters.deye_snapshot_store import DeyeSnapshotStore

                ctx["deye_snapshot_store"] = DeyeSnapshotStore(
                    self.hass, entry_id, ctx["battery_id"],
                )
        return ctx

    def _battery_own_entities(self, index: int) -> tuple[Any, ...]:
        """(#1183) The entities that are the battery at ``index``'s alone.

        Its Energy Dashboard sensor (``battery_units``, the order of its
        ``b<N>`` id), the other sensor of a two-sensor pair, its own energy
        counters (``unit_energy_counters``), and its slot of each
        per-battery control list. Never a shared key: in a home of several
        batteries the global keys may be another battery's.
        """
        own: list[Any] = []
        ed = getattr(self, "_energy_dashboard_config", None)
        units = battery_units(ed)
        if 0 <= index < len(units):
            unit = units[index]
            own.append(unit)
            for pair in getattr(ed, "battery_power_pairs", None) or ():
                if isinstance(pair, (list, tuple)) and unit in pair:
                    own.extend(pair)
            own.extend(unit_energy_counters(ed, unit) or ())
        for list_key, _single_key in PER_BATTERY_ENTITY_LISTS:
            lst = self.config.get(list_key)
            if isinstance(lst, list) and 0 <= index < len(lst) and lst[index]:
                own.append(lst[index])
        return tuple(dict.fromkeys(
            eid for eid in own if isinstance(eid, str) and eid))

    def _charge_target_hold(self) -> Any:
        """(#1180) The charge-target number as SEM found it, for the whole
        entry. Persisted, like the pacer's capture (#949): an HA restart
        never unloads the entry, so the number still carries SEM's value
        when the next lifetime starts. Scoped to the config entry; no
        record without one (a shared scope is worse than none)."""
        hold = getattr(self, "_charge_target_hold_obj", None)
        if hold is not None:
            return hold
        from .battery_adapters.charge_target import ChargeTargetHold
        entry_id = str(getattr(
            getattr(self, "config_entry", None), "entry_id", "") or "")
        store: Any
        store = None
        if entry_id:
            try:
                from homeassistant.helpers.storage import Store
                store = Store(self.hass, 1, f"sem.charge_target.{entry_id}")
            except Exception:  # noqa: BLE001 — a store never costs a cycle
                store = None
        hold = self._charge_target_hold_obj = ChargeTargetHold(
            self.hass, store=store,
            configured=(self.config.get("battery_target_soc_entity", ""),))
        return hold

    def _forced_charge_record(self) -> Any:
        """(#1181) The switches and mode selects SEM turned on for a grid
        charge, for the whole entry. Persisted for the same reason as the
        charge target: an HA restart never unloads the entry, so the next
        lifetime must know which charge is SEM's to stop. No record
        without an entry id."""
        record = getattr(self, "_forced_charge_record_obj", None)
        if record is not None:
            return record
        from .battery_adapters.charge_record import ForcedChargeRecord
        entry_id = str(getattr(
            getattr(self, "config_entry", None), "entry_id", "") or "")
        store: Any
        store = None
        if entry_id:
            try:
                from homeassistant.helpers.storage import Store
                store = Store(self.hass, 1, f"sem.forced_charge.{entry_id}")
            except Exception:  # noqa: BLE001 — a store never costs a cycle
                store = None
        record = self._forced_charge_record_obj = ForcedChargeRecord(store)
        return record

    def _battery_hold_record(self) -> Any:
        """(#1362) The selects SEM turned to a hold option, for the whole
        entry: the grid charge's record class in its own file, so a restore
        of one never waits for the other."""
        record = getattr(self, "_battery_hold_record_obj", None)
        if record is not None:
            return record
        from .battery_adapters.charge_record import ForcedChargeRecord
        entry_id = str(getattr(
            getattr(self, "config_entry", None), "entry_id", "") or "")
        store: Any
        store = None
        if entry_id:
            try:
                from homeassistant.helpers.storage import Store
                store = Store(self.hass, 1, f"sem.battery_hold.{entry_id}")
            except Exception:  # noqa: BLE001 — a store never costs a cycle
                store = None
        record = self._battery_hold_record_obj = ForcedChargeRecord(store)
        return record

    def _warn_battery_entity_collision(self, battery_id: str, pbc: dict[str, Any]) -> None:
        """Warn (once per entity) when two batteries share a control entity.

        #531: per-battery control assumes each unit drives its OWN
        force-discharge / strategy / discharge-limit entity. If a multi-
        battery config accidentally points two batteries at the same
        entity (e.g. a mis-pasted ``battery_force_discharge_entities``
        list), SEM would have them fight over one setpoint — the second
        write clobbers the first. We can't auto-resolve it, but a loud,
        de-duplicated warning makes the mis-config visible.

        (#1178) Not the discharge limit: batteries behind one inverter often
        share it (#691), and the pipeline gives a shared limit ONE writer
        per cycle (``battery_shared_limit``), so they no longer fight.
        (#1182) Nor the sale power entity, for the same reason.
        """
        seen = getattr(self, "_battery_control_entity_owner", None)
        if seen is None:
            seen = {}
            self._battery_control_entity_owner = seen
        for key in (
            "battery_strategy_control_entity",
        ):
            ent = pbc.get(key)
            if not ent:
                continue
            owner = seen.get(ent)
            if owner is not None and owner != battery_id:
                _LOGGER.warning(
                    "Battery control-entity collision: %s is configured for "
                    "BOTH battery %s and battery %s (%s) — they will fight "
                    "over one setpoint. Give each battery its own entity.",
                    ent, owner, battery_id, key,
                )
            else:
                seen[ent] = battery_id

    def _compute_arbitrage_signals(self, power: PowerReadings) -> "ArbitrageSignals":
        """Compute the battery→grid arbitrage market signals in ONE place
        (#533) so the arbitrage decision reads them off the view instead of
        ad-hoc tariff/power reads scattered in the pipeline. Pure-ish: reads
        the tariff provider + power, no side effects. Only called when
        arbitrage is being evaluated (the block stays dormant until v1.7.4).
        """
        from .charger_types import ArbitrageSignals
        solar_w = float(getattr(power, "solar_power", 0.0) or 0.0)
        home_w = float(getattr(power, "home_consumption_power", 0.0) or 0.0)
        soc_now = float(getattr(power, "battery_soc", 0.0) or 0.0)
        surplus_w = solar_w - home_w
        # #531 charge-first: storable solar surplus the battery could absorb →
        # don't sell (storing free solar avoids a future ~retail import, worth
        # far more than the export price).
        storable = surplus_w > 200.0 and soc_now < 98.0
        export_rate = 0.0
        import_forecast_min = None
        provider = getattr(self, "_tariff_provider", None)
        if provider is not None:
            try:
                export_rate = float(provider.get_current_export_rate())
            except Exception:  # noqa: BLE001
                export_rate = 0.0
            try:
                ups = getattr(
                    provider.get_tariff_data(), "upcoming_prices", None
                ) or []
                prices = [
                    float(p.price) for p in ups
                    if getattr(p, "price", None) is not None
                ]
                if prices:
                    # Correct the raw spot min up to the all-in import floor so
                    # the break-even basis matches what the user pays to recharge
                    # (no-op for all-in providers like Tibber). #531.
                    raw_min = min(prices)
                    floor = getattr(provider, "effective_import_floor", None)
                    import_forecast_min = (
                        floor(raw_min) if callable(floor) else raw_min
                    )
            except Exception:  # noqa: BLE001
                import_forecast_min = None
        return ArbitrageSignals(
            export_rate=export_rate,
            import_forecast_min=import_forecast_min,
            storable_surplus_w=max(0.0, surplus_w),
            storable=storable,
        )

    def _ev_help_allowed(self, power: PowerReadings) -> bool:
        """(#1381) May the pack feed the connected cars? True with no car
        connected, else when at least one connected charger's own switch
        allows it (the per-charger loop still offers the pack only to those)."""
        from .build_view import _battery_may_assist_ev
        from .ev_availability import charger_state
        # (#1469) the battery brake, per charger: the car the "no cheaper
        # hour" step drives does not let the pack help it
        braked = _no_cheaper_driving(self)
        seen = False
        for cfg in (self.config.get("ev_chargers") or []):
            cid = str((cfg or {}).get("id") or "")
            if not cid or not bool(charger_state(cid, power, self.config, "connected")):
                continue
            seen = True
            # a car the step drives does not let the pack help it
            if cid not in braked and _battery_may_assist_ev(self.config, cfg):
                return True
        return not seen

    def _ev_pack_modes(self, power: PowerReadings) -> list[Any]:
        """(#1130) For each CONNECTED charger: does its mode take the pack?

        A mode is the user's consent for the pack to feed that car — the
        same consent ``_battery_assist_split`` acts on. Connection is per
        charger (#315 class: never the fleet OR for a per-charger
        question); a single-charger install falls back to the fleet flag.
        (#1115) The forecast switch is consent only for Min + Solar — the
        one other mode the charger side offers the pack under the gate.
        Solar only never takes it. A mode that cannot be read takes nothing.
        """
        takers = {"solar_plus_battery"}
        if self.config.get("forecast_spending_enabled", False):
            takers.add("min_plus_solar")
        out = []
        for cfg in (self.config.get("ev_chargers") or []):
            cid = str(cfg.get("id") or "")
            if not cid:
                continue
            # (#1150) the fleet flag only for the one charger
            from .ev_availability import charger_state
            connected = charger_state(cid, power, self.config, "connected")
            if not bool(connected):
                continue
            try:
                mode = self._effective_charge_mode_for(cfg)
            except Exception:  # noqa: BLE001 — an unresolvable mode is no consent
                mode = None
            # (#1381) the charger's own battery-help switch is part of its consent
            from .build_view import _battery_may_assist_ev
            # (#1469) a car the "no cheaper hour" step drives takes no pack
            out.append(mode in takers and cid not in _no_cheaper_driving(self)
                       and _battery_may_assist_ev(self.config, cfg))
        return out

    def _ev_drew_recently(self, power: PowerReadings) -> bool:
        """(#1199) Did any car draw in the last ``EV_CLAMP_HOLD_S``? A
        restart counts as a draw, so the cap holds for one window first."""
        now = _ev_draw_clock()
        last = getattr(self, "_ev_last_draw_at", None)
        try:
            draw_w = float(power.ev_power.as_fleet_total(
                "battery clamp: any car drawing at all"))
        except (AttributeError, TypeError, ValueError):
            draw_w = 0.0
        # A started session counts at once: the charging flag waits for
        # 500 W and can lag a minute behind the real start.
        starting = any(getattr(d, "_session_active", False)
                       for d in (getattr(self, "_ev_devices", None) or {}).values())
        if (last is None or starting or draw_w > EV_CLAMP_DRAW_W
                or bool(getattr(power, "ev_charging", False))):
            self._ev_last_draw_at = last = now
        return now - last <= EV_CLAMP_HOLD_S

    def _ev_wants_pack(self, power: PowerReadings) -> bool:
        """(03.09) Is any CONNECTED charger in a mode that takes the pack?
        The battery-side discharge clamp (``decide_battery``) reads it."""
        return any(self._ev_pack_modes(power))

    def _ev_pack_shared_w(self, power: PowerReadings) -> float | None:
        """(#1130) The pack's output a car may have, when a connected car
        must NOT have it: the assist the chargers that take the pack were
        offered this cycle (``ChargerDecision.assist_w``, summed in device
        order). ``None`` while every connected car takes the pack — then
        the clamp has nothing to keep apart.

        One pack serves the whole house, so "open" was a yes for every car:
        a Solar-only car beside a Solar + battery one drew the pack too."""
        modes = self._ev_pack_modes(power)
        if not modes or all(modes):
            return None
        # (#1469) the brake holds the pack at the house plus this share, so a
        # car the step drives gets none while a helped car keeps its own
        return max(0.0, float(
            getattr(self, "_assist_committed_w_per_cycle", 0.0) or 0.0))

    def _day_home_w_at(self, now: datetime, energy: Any = None) -> Any:
        """(#820) The house draw a DAY ledger prices its surplus against.

        ``build_day_slots`` computes ``surplus = solar - home_w_at(t)`` and
        its docstring names the input *"the predictor's hourly profile with
        the flat fallback"*. The night packer built exactly that inline; the
        pacing ledger and the tomorrow previews passed the average OVERNIGHT
        draw held flat across the whole day, so a busy evening was modelled
        as a sleeping house. @ArneGollin1987 (02.09): SEM paced 800 W to
        land full at 20:00, the kitchen ate the last two hours of sun, the
        pack stopped at 88 %. One accessor, every day-ledger consumer.

        A predicted 0 W hour is a data gap (``trained_with_fallback`` pads
        with zeros), not a house that switched off — it falls through to the
        flat estimate, same rule the night packer already used.
        """
        hourly = None
        predictor = getattr(self, "_predictor", None)
        if predictor is not None:
            try:
                hourly = predictor.predict_consumption_24h(now) or None
            except Exception:  # noqa: BLE001 — untrained is not an error
                hourly = None
        try:
            flat_w = float(self._expected_night_home_w(energy))
        except Exception:  # noqa: BLE001
            flat_w = 300.0

        def _at(t: datetime) -> float:
            if hourly:
                i = int((t - now).total_seconds() // 3600)
                if (0 <= i < len(hourly)
                        and hourly[i] is not None
                        and float(hourly[i]) > 0):
                    return float(hourly[i])
            return flat_w

        return _at

    def _configured_export_rate(self) -> float:
        """(#755/#924) What a kWh earns if it leaves the property, and
        therefore what consuming it here costs.

        Every day-slot builder in SEM prices its surplus slots with this
        when the tariff provider has no feed-in price of its own; a live
        feed-in tariff is read per slot through ``_export_rate_at`` (#1162).
        At 0 the packer prefers the sun BY FIAT and a night hour cheaper
        than the feed-in can never win; priced, the preference is economic
        and can correctly lose.

        It is one method because #755 passed the rate at the one call site
        it was written for and three siblings kept the free sun for a
        month — including one that packs (#924). A single reader makes
        "which sites are priced?" a question with one answer.
        """
        return float(self.config.get("electricity_export_rate", 0.075) or 0.0)

    def _export_rate_at(self) -> Callable[[Any], float]:
        """(#1162) The feed-in price per slot, for every day-slot builder.

        ``_configured_export_rate`` is the number typed into the config. On
        a live feed-in tariff that is not what export pays: the sensors and
        the export cost read the feed-in entity through the tariff provider,
        and the plans must price the sun with the same reader, at each
        slot's own hour. The configured rate stays the answer whenever the
        provider cannot give one, so static installs price as before.
        """
        from .day_ledger import tariff_export_rate_at
        prov = getattr(self, "_tariff_provider", None)
        fallback = self._configured_export_rate()
        return lambda ts: tariff_export_rate_at(prov, ts, fallback)

    def _export_price_known(self) -> bool:
        """(#1411) Did the user give SEM an export price?

        Known = ``electricity_export_rate`` is stored and is a number. That
        is the price SEM uses for every money figure, so it is the price
        this rule compares with — the settings pre-fill 0.075, and the
        guide says it must be right for this mode. The rule's own margin
        (``thin_sun.START_MARGIN``) is what keeps a rough number from
        buying grid power for a 3 % saving.

        Unknown = the key is absent or not a number. A live feed-in entity
        does not make it known: when that entity is unavailable the reader
        falls back to the stored rate, and with none stored there is no
        price to compare with.
        """
        try:
            raw = self.config.get("electricity_export_rate")
            if raw is None or isinstance(raw, bool):
                return False
            value = float(raw)
            return value == value and value not in (float("inf"), float("-inf"))
        except Exception:  # noqa: BLE001 — not a number is unknown
            return False

    def _thin_sun_for(self, cid: str, charger_cfg: Any) -> ThinSun | None:
        """(#1411) The live inputs of the thin-sun rule for one charger, or
        None (= not evaluated, the rule stays off).

        Only for the tariff mode, and only against a stamped plan: the
        cheapest later hour and the strong sun still to come are read off
        the plan's own ledger (``_thin_sun_refs``), so the charger compares
        against the same hours the plan on the card compared against. The
        two prices of NOW come from the tariff provider, as every planner
        surface reads them.
        """
        try:
            if not _sun_tariff_day_of(self, charger_cfg):
                return None
            refs = (getattr(self, "_thin_sun_refs", None) or {}).get(str(cid))
            if refs is None:
                return None
            from .day_ledger import tariff_export_rate_at, tariff_price_at
            from .thin_sun import ThinSun
            now = dt_util.now()
            prov = getattr(self, "_tariff_provider", None)
            export = (tariff_export_rate_at(
                prov, now, self._configured_export_rate())
                if self._export_price_known() else None)
            started = _thin_sun_started(self, cid)
            in_block, block_near, _end = _thin_sun_block_state(
                getattr(self, "_energy_plan_shadow", None), cid, now)
            # (#1469) the same plan, read for a plain grid block now
            grid_now, grid_near, _gend = _thin_sun_block_state(
                getattr(self, "_energy_plan_shadow", None), cid, now,
                grid=True)
            block_s = _thin_sun_min_block_s(self)
            import_now = tariff_price_at(prov, now)
            cheapest = refs.cheapest_after(now)
            # the share of the last five minutes in which a price was
            # unreadable in this session: a short gap is bridged, mostly
            # unreadable ends it (``price_unknown``)
            price_blind_share = None
            rec = _thin_sun_rec(self, cid)
            if rec is not None:
                from .thin_sun import PRICE_BRIDGE_S
                blind = (export is None or import_now is None
                         or cheapest is None)
                _window_add(rec.setdefault("price", []), now,
                            1.0 if blind else 0.0, PRICE_BRIDGE_S)
                price_blind_share = _window_mean(
                    rec.get("price"), now, PRICE_BRIDGE_S)
            return ThinSun(
                export_price=export,
                import_now=import_now,
                cheapest_later=cheapest,
                # no sun slot in the stamped plan = no forecast to ask:
                # unknown, and the rule does not fire on an unknown
                strong_sun_kwh=(refs.strong_kwh_after(now)
                                if refs.forecast_known else None),
                # the charger acts only inside a thin-sun block of the
                # stamped plan — read off the plan itself, if it is fresh
                in_block=in_block,
                block_near=block_near,
                session_s=(max(0.0, (now - started).total_seconds())
                           if started is not None else None),
                sun_mean_w=_thin_sun_sun_mean(self, cid, now),
                price_blind_share=price_blind_share,
                min_block_s=block_s,
                grid_block_now=grid_now,
                grid_block_near=grid_near,
                later_prices_known=refs.prices_known_after(now),
                session_kind=(rec.get("kind") if isinstance(
                    (rec := _thin_sun_rec(self, cid)), dict) else None),
            )
        except Exception:  # noqa: BLE001 — a rule input must never cost a cycle
            return None

    def _export_value_threshold(self) -> float:
        """(#1090) Below this export value a kWh is not worth sending out.
        Read from the config every cycle, so a change applies live."""
        from ..tariff.value_layer import export_value_threshold
        return export_value_threshold(self.config)

    def _active_export_threshold(self) -> "Optional[float]":
        """(#1090) The export threshold while the value rules are in force,
        else None — the consumer then keeps its pre-#1090 behaviour."""
        from ..tariff.value_layer import value_rules_active
        threshold = self._export_value_threshold()
        _vs = getattr(getattr(self, "_tariff_provider", None),
                      "value_settings", None)
        return threshold if value_rules_active(_vs, threshold) else None

    def _daylight_remaining_s_now(self) -> "Optional[float]":
        """(#953) Seconds of daylight left today, or None if we cannot tell.

        The free window's remaining LENGTH — what the cheap-hours grid
        top-up is gated on, so "Finish overnight from: Grid" finishes
        instead of pre-empting. Built from the same TimeManager sun frame
        ``is_night_mode()`` builds the night window from (one class, one
        day boundary — the #704 rule).

        Measured from ``max(now, sunrise)``, not from ``now``. Before
        sunrise ALL of today's daylight is still ahead, and the difference
        is not academic: the night window ends at ``min(sunrise, 07:00)``,
        so on a winter morning there is a real gap — 07:00 to an 08:03
        sunrise — where the clock says day and the sky says nothing. Ending
        it at ``now`` would have counted that dark hour as sun.

        **None means the sun integration did not answer.** That matters
        because ``get_sunset_plus_10_time()`` FABRICATES 20:30 on any
        failure and returns it like a reading (bug class 40); a gate on
        SPENDING must not defer the user's target to a sunset nobody
        measured, so the source is checked and an unmeasured one yields
        None — the gate then keeps its pre-#953 behaviour rather than
        guessing at the sun. It also makes the blink harmless: a cycle
        where ``sun.sun`` is briefly absent returns None, not a four-hour
        jump in believed daylight that would stop a running top-up.

        The 10 minutes in ``sunset_plus_10``'s name are left in: ten more
        minutes of believed daylight means ten more minutes before the
        meter pays, which is the safe direction for this gate.
        """
        try:
            now = dt_util.now()
            frame = _daylight_frame(self.time_manager, now)
            if frame is None:
                return None            # fabricated default, not a reading
            sunrise, sunset = frame
            start = now
            if sunrise is not None and sunrise > start:
                start = sunrise
            return max(0.0, (sunset - start).total_seconds())
        except Exception:  # noqa: BLE001 — no sun frame, no claim
            return None

    # ── arc #921 inputs to the sink verdicts ───────────────────────────
    def _ev_departure_dt(self) -> datetime | None:
        """(#892) The configured departure as a datetime — today, or tomorrow
        once it has passed — or None when no departure entity is set/readable."""
        ent = self.config.get("ev_departure_time_entity", "")
        st = self.hass.states.get(ent) if ent else None
        if not st or str(getattr(st, "state", "")) in ("unknown", "unavailable", ""):
            return None
        try:
            h, m = (int(x) for x in str(st.state).split(":")[:2])
        except (TypeError, ValueError):
            return None
        now = dt_util.now()
        dep = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return dep if dep > now else dep + timedelta(days=1)

    def _keep_full_tonight(self) -> bool:
        """(#1439) "Keep the battery full until the cheap hours end" applies
        now: the switch is on and the coming sun does not refill the pack.
        One answer for the live house verdict and every plan ledger
        (``sink_verdicts.keep_full_tonight``). Switch off: nothing is read."""
        from .sink_verdicts import keep_full_tonight
        if not bool(self.config.get("battery_keep_full_to_cheap_end", False)):
            return False
        try:
            return keep_full_tonight(
                True, self._sun_refills_whole_pack(next_day_only=True))
        except Exception:  # noqa: BLE001 — no forecast to ask is "little sun"
            return keep_full_tonight(True, None)

    def _forecast_refills_pack(self) -> bool:
        """(#892) Will today's remaining forecast put back what a morning window
        takes? Conservative on purpose: an unknown forecast is False."""
        _fd = available_forecast(self)
        remaining = getattr(_fd, "forecast_remaining_today_kwh", None)
        cap = float(getattr(self, "battery_capacity_kwh", 0.0) or 0.0)
        if remaining is None or cap <= 0:
            return False
        floor = float(self.config.get("battery_morning_drain_floor_soc", 50.0) or 50.0)
        # (#1601) back up to where the packs stop, not to 100 %
        top = _sun_top_of(self)
        return float(remaining) >= cap * (
            (top if top > floor else 100.0) - floor) / 100.0

    #: (#970) The hold aims this far under the limit when no load manager
    #: names a warning level — the ratio its own defaults keep.
    _PEAK_HOLD_TARGET_RATIO = DEFAULT_WARNING_PEAK_LEVEL / DEFAULT_TARGET_PEAK_LIMIT

    def _peak_hold_inputs(self, power: PowerReadings) -> dict[str, Any]:
        """(#970) What the house verdict needs for the peak hold — ``{}``
        while the switch is off, so an install that never turned it on reads
        nothing and can fail on nothing here."""
        if not bool(self.config.get("battery_peak_hold_enabled", False)):
            return {}
        return {
            "peak_hold_enabled": True,
            "peak_hold_target_w": self._peak_hold_target_w(),
            "peak_allowance_known": getattr(
                self, "_peak_slot_allowed_w", None) is not None,
            "pack_soc": self._peak_hold_pack_soc(power),
            "peak_hold_release_soc": float(
                self.config.get("battery_buffer_soc", DEFAULT_BATTERY_BUFFER_SOC)
                or DEFAULT_BATTERY_BUFFER_SOC),
            "sun_refills_pack": self._sun_refills_whole_pack(),
            "peak_hold_released": self._peak_hold_was_released(),
        }

    def _peak_hold_target_w(self) -> Optional[float]:
        """(#970) The import level the hold aims at: the load manager's
        warning level — the level SEM already treats as "near the limit" —
        or the same share of the limit when nothing names one. ``None``
        without a limit. Under the limit on purpose: the room banked early
        in the slot pays for a pack that follows a new limit late."""
        limit_kw = self._slot_ceiling_kw()
        if limit_kw is None or limit_kw <= 0:
            return None
        target_kw = float(limit_kw) * self._PEAK_HOLD_TARGET_RATIO
        lm = getattr(self, "_load_manager", None)
        if lm is not None:
            try:
                warning_kw = float(lm._effective_levels()[0])
                if 0.0 < warning_kw < float(limit_kw):
                    target_kw = warning_kw
            except Exception:  # noqa: BLE001 — no level, the ratio stands
                pass
        # (#1559) never above what the slot allowance lets the house buy: a
        # warning level within the hysteresis of the limit said "up to
        # 5400 W" while the meter was held at 5300.
        shed_w = self._shed_ceiling_w(limit_kw)
        if shed_w is not None:
            return min(target_kw * 1000.0, shed_w)
        return target_kw * 1000.0

    def _peak_hold_was_released(self) -> bool:
        """(#970) Did the hold last let go? Kept across a restart."""
        if getattr(self, "_peak_hold_released", None) is None:
            _store = getattr(self, "_storage", None)
            try:
                self._peak_hold_released = bool(
                    _store.get_peak_hold_released()) if _store else False
            except Exception:  # noqa: BLE001 — unread is "not released"
                self._peak_hold_released = False
        return bool(self._peak_hold_released)

    def _note_peak_hold(self, verdict: SinkVerdict | None) -> None:
        """(#970) Remember whether the hold let go. Only a cycle that judged
        the level moves it: a dear hour, an unread level or a missing budget
        say nothing about it, so a pack inside the return gap stays let go."""
        from .sink_verdicts import peak_hold_state
        state = peak_hold_state(verdict)
        if state not in ("held", "released"):
            return
        released = state == "released"
        if released != bool(getattr(self, "_peak_hold_released", False)):
            self._peak_hold_released = released
            _store = getattr(self, "_storage", None)
            if _store is not None:
                try:
                    _store.set_peak_hold_released(released)
                except Exception:  # noqa: BLE001 — a save must not end a cycle
                    pass

    def _sun_refills_whole_pack(self, next_day_only: bool = False) -> Optional[bool]:
        """(#970) Does the coming sun refill the pack from its reserve, after
        the house has taken its share? ``None``: no forecast to ask.

        (#1439) ``next_day_only``: only the NEXT daylight counts — today's
        rest before today's sunset (after midnight that is the whole coming
        day), tomorrow's after it. The default keeps the better of the two,
        which after midnight is the day AFTER the coming one.

        The better of what is left of today and tomorrow, each less the
        house's expected draw over those sun hours — the same hourly profile
        the day ledgers price their surplus against (``_day_home_w_at``).
        A forecast that only covers the house refills nothing. A forecast
        that reads 0, or a day with no sun frame, is False: the hold stays."""
        # asked of the class: a stand-in built from a few bound methods
        # (the tests' coordinators) has this one and not its helper
        nets = SEMCoordinator._coming_sun_net_kwh(self, next_day_only)
        if nets is None:
            return None
        if not nets:
            return False
        try:
            cap = float(getattr(self, "battery_capacity_kwh", 0.0) or 0.0)
            # (#1601) from the floor up to where the packs stop: a pack its
            # inverter stops at 80 % is whole there. A top at or under the
            # floor is no room to read: 100 %, as before.
            floor = float(_battery_floor_for(self)[0])
            top = _sun_top_of(self)
            need = cap * ((top if top > floor else 100.0) - floor) / 100.0
        except Exception:  # noqa: BLE001 — an estimate that fails refills nothing
            return False
        return cast("Optional[bool]", max(nets) >= need)

    def _coming_sun_net_kwh(self, next_day_only: bool = False) -> Optional[list[Any]]:
        """(#970, #1362) The coming sun after the house's share, in kWh: one
        figure per daylight asked (see ``_sun_refills_whole_pack``).
        ``None``: no forecast to ask. ``[]``: no pack, no sun frame, or an
        estimate that failed."""
        # (#1362) availability is the data's word, not the reader's
        _fd = available_forecast(self)
        if _fd is None:
            return None
        cap = float(getattr(self, "battery_capacity_kwh", 0.0) or 0.0)
        sunrise, sunset = self._pacing_day_start(), self._pacing_horizon_end()
        if cap <= 0 or sunrise is None or sunset is None or sunset <= sunrise:
            return []
        try:
            now = dt_util.now()
            left = float(getattr(_fd, "forecast_remaining_today_kwh", 0.0) or 0.0)
            tomorrow = float(getattr(_fd, "forecast_tomorrow_kwh", 0.0) or 0.0)
            day = timedelta(days=1)
            nets = [tomorrow - self._house_kwh_between(sunrise + day, sunset + day)]
            if now < sunset:
                today = left - self._house_kwh_between(max(now, sunrise), sunset)
                nets = [today] if next_day_only else nets + [today]
        except Exception:  # noqa: BLE001 — an estimate that fails refills nothing
            return []
        return nets

    def _coming_daylights(self) -> list[Any]:
        """(#1362) The coming daylights for ``DearHoldTracker``, in order:
        what is left of today while the sun is up (after midnight, the
        whole coming day), the day after it, and one more that no forecast
        reaches. Each with its sun after the house's share; ``None`` where
        no forecast says or the estimate failed. ``[]``: no sun frame."""
        from .dear_hold import Daylight
        sunrise, sunset = self._pacing_day_start(), self._pacing_horizon_end()
        if sunrise is None or sunset is None or sunset <= sunrise:
            return []
        now, day = dt_util.now(), timedelta(days=1)
        # availability is the data's word, not the reader's
        _fd = available_forecast(self)

        def _net(field: str, start: datetime, end: datetime) -> float | None:
            if _fd is None:
                return None
            try:
                return (float(getattr(_fd, field, 0.0) or 0.0)
                        - self._house_kwh_between(start, end))
            except Exception:  # noqa: BLE001 — a failed estimate is no figure
                return None

        out = []
        if now < sunset:
            start = max(now, sunrise)
            out.append(Daylight(start, sunset, _net(
                "forecast_remaining_today_kwh", start, sunset)))
        out.append(Daylight(sunrise + day, sunset + day, _net(
            "forecast_tomorrow_kwh", sunrise + day, sunset + day)))
        out.append(Daylight(sunrise + 2 * day, sunset + 2 * day, None))
        return out

    def _track_dear_hold(self, power: PowerReadings) -> Any:
        """(#1362) This cycle's ``DearHold`` (``dear_hold.py``): the facts
        the house verdict and the plan read to keep the pack through a
        one-price day for the next dear hour. The coordinator only gathers
        the inputs: the switches, the tariff's view, the coming daylights
        with their sun after the house, and the room the pack has. With
        both switches off nothing is read."""
        from .dear_hold import DearHoldTracker, NOTHING
        from .price_view import PriceView
        tracker = getattr(self, "_dear_hold_tracker", None)
        if tracker is None:
            tracker = self._dear_hold_tracker = DearHoldTracker()
        enabled = (bool(self.config.get("battery_house_sink_enabled", False))
                   or _keep_full_now(self))
        if not enabled:
            self._dear_hold = tracker.update(
                now=dt_util.now(), view=None, enabled=False,
                daylights=(), room_kwh=None, capacity_kwh=0.0)
            return self._dear_hold
        try:
            from .charge_end import room_to_top_kwh
            cap = float(getattr(self, "battery_capacity_kwh", 0.0) or 0.0)
            soc = self._peak_hold_pack_soc(power)
            # DARK-SOC: tracker — an unread level gives no room; the tracker keeps its last answer
            # (#1601) room up to where the packs stop, as the plan counts it
            room = (None if soc is None or cap <= 0 else
                    room_to_top_kwh(cap, soc, _sun_top_of(self)))
            self._dear_hold = tracker.update(
                now=dt_util.now(),
                view=PriceView(getattr(self, "_tariff_provider", None)),
                enabled=True,
                daylights=SEMCoordinator._coming_daylights(self),
                room_kwh=room, capacity_kwh=cap)
        except Exception:  # noqa: BLE001 — no facts keep nothing more
            _LOGGER.debug("dear-hour hold facts failed", exc_info=True)
            self._dear_hold = NOTHING
        return self._dear_hold

    def _learned_home_w_at(self, now: datetime) -> Callable[[datetime], float | None]:
        """(#1506) The house draw the profile has LEARNED for an hour, or
        ``None``: no profile yet, an hour it has no data for, or an hour
        past the two days it is asked for.

        ``_day_home_w_at`` fills those with the flat estimate from the
        settings, which is right for a plan that must show something. A
        rule that makes the house buy now must not act on that guess."""
        base = now.replace(minute=0, second=0, microsecond=0)
        hourly: list[Any] = []
        predictor = getattr(self, "_predictor", None)
        if predictor is not None:
            try:
                first = list(predictor.predict_consumption_24h(base) or [])
                hourly = first and first + list(
                    predictor.predict_consumption_24h(
                        base + timedelta(hours=24)) or [])
            except Exception:  # noqa: BLE001 — untrained is not an error
                hourly = []

        def _at(t: datetime) -> float | None:
            i = int((t - base).total_seconds() // 3600)
            if not 0 <= i < len(hourly):
                return None
            try:
                w = float(hourly[i])
            except (TypeError, ValueError):
                return None
            # a predicted 0 W hour is a gap in the data, not a dark house
            return w if w > 0.0 else None

        return _at

    def _coming_price_slots(self, now: datetime) -> list[Any]:
        """(#1506) The coming price slots for ``SaveForDearTracker``: the
        tariff's own slots from the one in progress to the end of its known
        prices, each with its price, the house's expected draw, the sun
        expected in it, and the tariff's word "cheap" (the house sink keeps
        the pack there already). The first slot counts from ``now``.

        ``None`` where nobody can say: a slot with no price; the house in
        an hour its profile has not learned; the sun of a slot in daylight
        with no forecast, no sun frame, or on a day no forecast reaches. A
        dark slot has 0 sun.

        The prices and the cheap word are read in one pass over the
        tariff's list (``PriceView.coming_slots``)."""
        from .day_ledger import (day_total_for_rest, expected_solar_kwh_between,
                                 market_step_s)
        from .price_view import PriceView
        from .save_for_dear import PriceSlot
        prov = getattr(self, "_tariff_provider", None)
        if prov is None:
            return []
        points = PriceView(prov).coming_slots()
        if not points:
            return []
        step = timedelta(seconds=market_step_s(prov))
        home_at = SEMCoordinator._learned_home_w_at(self, now)
        _rise, _down = self._pacing_day_start(), self._pacing_horizon_end()
        frame = ((_rise, _down) if _rise is not None and _down is not None
                 and _down > _rise else None)
        _fd = available_forecast(self)
        day = timedelta(days=1)
        # the day's total per coming daylight; None: no forecast reaches it
        totals: list[float | None] = [None, None, None]
        if frame is not None and _fd is not None:
            totals[0] = day_total_for_rest(
                plan_day_remaining_kwh(self), now,
                sunrise=frame[0], sunset=frame[1])
            totals[1] = float(getattr(_fd, "forecast_tomorrow_kwh", 0.0) or 0.0)

        def _sun(a: datetime, b: datetime) -> float | None:
            if frame is None:
                return None
            kwh = 0.0
            for i, total in enumerate(totals):
                rise, down = frame[0] + i * day, frame[1] + i * day
                if b <= rise or a >= down:
                    continue                    # dark for this daylight
                if total is None:
                    return None
                kwh += expected_solar_kwh_between(
                    a, b, day_kwh=total, sunrise=rise, sunset=down)
            return kwh

        out = []
        for ts, price, cheap in points:
            # in local time: the verdict's sentence names the hour
            start = dt_util.as_local(ts)
            end = start + step
            if end <= now:
                continue
            a = max(start, now)
            home_w = home_at(a)
            out.append(PriceSlot(
                start=start, end=end, price=price,
                house_kwh=(None if home_w is None else
                           home_w * (end - a).total_seconds() / 3_600_000.0),
                sun_kwh=_sun(a, end), kept_anyway=cheap))
        return out

    def _track_save_for_dear(self, power: PowerReadings) -> Any:
        """(#1506) This cycle's ``SaveForDear`` (``save_for_dear.py``): from
        which price the pack is spent when it cannot cover every hour until
        the sun refills it. The coordinator only gathers the inputs, once
        per price slot: the house sink switch, the coming price slots, and
        the pack's energy above its reserve. With the switch off, with
        "keep the battery for the peak limit" on (that hold answers first),
        or under a tariff with a rate word of its own (two rates, a
        calendar: the #1362 hold answers there), nothing is read."""
        from .dear_hold import _has_rate_word
        from .price_view import PriceView
        from .save_for_dear import NOTHING, SaveForDearTracker
        tracker = getattr(self, "_save_for_dear_tracker", None)
        if tracker is None:
            tracker = self._save_for_dear_tracker = SaveForDearTracker()
        now = dt_util.now()
        try:
            prov = getattr(self, "_tariff_provider", None)
            enabled = (bool(self.config.get("battery_house_sink_enabled", False))
                       and not bool(self.config.get(
                           "battery_peak_hold_enabled", False))
                       and prov is not None
                       and not _has_rate_word(PriceView(prov)))
            if not enabled:
                self._save_for_dear = tracker.update(
                    now=now, enabled=False, slots=(), spendable_kwh=None)
                return self._save_for_dear
            kept = tracker.standing(now)
            if kept is not None:
                self._save_for_dear = kept
                return kept
            cap = float(getattr(self, "battery_capacity_kwh", 0.0) or 0.0)
            soc = self._peak_hold_pack_soc(power)
            # DARK-SOC: tracker — an unread level decides nothing this cycle; the next cycle asks again
            spendable = (None if soc is None or cap <= 0 else max(
                0.0, cap * (min(100.0, soc)
                            - float(_battery_floor_for(self)[0])) / 100.0))
            self._save_for_dear = tracker.update(
                now=now, enabled=True, spendable_kwh=spendable,
                slots=(() if spendable is None else
                       SEMCoordinator._coming_price_slots(self, now)))
        except Exception:  # noqa: BLE001 — no facts save nothing more
            _LOGGER.debug("save-for-dearer facts failed", exc_info=True)
            self._save_for_dear = NOTHING
        return self._save_for_dear

    def _refill_sun_kwh(self, fc: Any) -> Optional[float]:
        """(#1599) The sun the rest of today can put in the pack: the
        forecast left today, dampened as the battery night's forecast is,
        less the house's expected draw from now until sunset
        (``_house_kwh_between``, the profile ``_coming_sun_net_kwh`` reads)
        and less the cars' daily claim (``committed_ev_demand_kwh``, as
        ``estimate_refill`` counts it). The house's draw before sunrise comes
        from the pack, so it counts as room the sun must fill too. Today
        only, never tomorrow's. None: no sun frame, or the estimate failed —
        no promise is made on it."""
        try:
            from .refill_estimate import committed_ev_demand_kwh
            sunrise = self._pacing_day_start()
            sunset = self._pacing_horizon_end()
            if sunrise is None or sunset is None or sunset <= sunrise:
                return None
            left = float(self._forecast_tracker.apply_dampening(float(
                getattr(fc, "forecast_remaining_today_kwh", 0.0) or 0.0)))
            cars = committed_ev_demand_kwh(getattr(self, "config", None) or {})
            return (left - self._house_kwh_between(dt_util.now(), sunset)
                    - cars)
        except Exception:  # noqa: BLE001 — an estimate that fails promises nothing
            return None

    def _house_kwh_between(self, start: datetime, end: datetime) -> float:
        """(#970) What the house is expected to draw between two times, from
        the day ledgers' own hourly profile (``_day_home_w_at``)."""
        home_at = self._day_home_w_at(start)
        kwh, t = 0.0, start
        while t < end:
            step = min(timedelta(hours=1), end - t)
            kwh += max(0.0, float(home_at(t))) * step.total_seconds() / 3_600_000.0
            t += step
        return kwh

    @staticmethod
    def _peak_hold_pack_soc(power: PowerReadings) -> float | None:
        """(#970) The pack's level this cycle, or None when it was not read."""
        # DARK-SOC: action — an unread level means no hold this cycle; the stored let-go state is kept
        if (getattr(power, "battery_soc_unavailable", False)
                or getattr(power, "battery_soc_known", True) is False):
            return None
        soc = getattr(power, "battery_soc", None)
        try:
            return None if soc is None else float(soc)
        except (TypeError, ValueError):
            return None

    def _pacing_horizon_end(self) -> datetime | None:
        """(#926) Sunset+10 today as a datetime — the end of the day's sun.
        (The name is from charge pacing, removed in #1529.)"""
        try:
            h, m = (int(x) for x in self.time_manager.get_sunset_plus_10_time().split(":"))
            return dt_util.now().replace(hour=h, minute=m, second=0, microsecond=0)
        except Exception:  # noqa: BLE001 — no frame, no horizon
            return None

    def _pacing_day_start(self) -> datetime | None:
        """(#820) Sunrise today as a datetime — where the day's charging
        window, and so the headroom's share of it, begins."""
        try:
            h, m = (int(x) for x in self.time_manager.get_sunrise_time().split(":"))
            return dt_util.now().replace(hour=h, minute=m, second=0, microsecond=0)
        except Exception:  # noqa: BLE001 — no frame, no fixed window
            return None

    def _ev_charger_cfg(self, cid: str) -> dict[str, Any]:
        """This charger's row in the multi-charger config, or {}."""
        for c in self.config.get("ev_chargers") or []:
            if str(c.get("id")) == str(cid):
                return cast("dict[str, Any]", c)
        return {}

    def _wpa_phases_for(self, cid: str, cfg: Optional[dict[str, Any]] = None) -> tuple[Any, ...]:
        """(#846) ``(phases, ok)`` — the phase count the learner files this
        charger's samples under, and whether that belief is fit to learn
        from.

        Without phase switching the CONFIGURED count is the belief: there is
        no machinery to dispute it, and the learner's own band is the honest
        check — a wrong config shows up as refusals named ``phase_belief``,
        never as a learned number. (The first wiring required the #804
        estimator's belief here, which is empty after every restart until
        the car charges and reads "2" for a Zoe at 8 A — PROD could never
        have learned its 8 A bucket.)

        With phase switching the sequencer's belief anchors the bucket — the
        physical phase count can change under SEM's own hand — and it must
        be undisputed: ``_phase_contradictions`` is the counter
        PHASE_NOT_TAKING_AFTER reads (not the plug memory, which only
        remembers whether the car was connected).
        """
        cfg = cfg if cfg is not None else self._ev_charger_cfg(cid)
        if not cfg.get("ev_phase_switching_enabled", False):
            ph = int(cfg.get("ev_phases") or self.config.get("ev_phases") or 3)
            return (ph if ph in (1, 3) else 3), True
        believed = (getattr(self, "_phase_believed", {}) or {}).get(cid)
        contra = (getattr(self, "_phase_contradictions", {}) or {}).get(cid) or {}
        if believed in (1, 3) and not contra.get("count"):
            return int(believed), True
        return None, False

    def _charger_leg_phases(self, cid: str, ev_dev: Any, power_w: float) -> int | None:
        """(#1412) How many phases carry this charger's charge, by its own
        current on each phase (#1407) — 1 to 3, or None when it has no such
        sensors, shares them with another charger (class 52), draws
        nothing, or its power says otherwise. The phase tick reads it to
        tell a one-phase CAR from a charger set to one phase."""
        from .ev_phases import phases_from_leg_currents
        reader = getattr(ev_dev, "phase_leg_currents", None)
        if not callable(reader):
            return None
        # FLEET-READ: the other chargers' leg sensors, only to refuse a
        # reading two chargers share — never their draw
        others = [d for c, d in (getattr(self, "_ev_devices", None) or {}).items()
                  if c != cid]
        try:
            _amps, phases = phases_from_leg_currents(
                reader(others=others), power_w=power_w)
        except Exception:  # noqa: BLE001 — a reading, never fatal
            return None
        return phases

    def _active_phases_for(self, cid: str, cfg: Optional[dict[str, Any]] = None) -> int | None:
        """(#1412) The phase count this charger runs on NOW, for a charger
        that changes phases: what SEM set or measured. None for a charger
        that cannot switch, and while nothing is known — the caller then
        keeps the configured count.

        The belief is used even while a switch is disputed
        (``_phase_contradictions``): by then the measured draw has replaced
        what SEM asserted, so it is the latest reading, not a claim. The
        W/A learner is stricter (``_wpa_phases_for``) because it files
        samples, and a sample under the wrong count stays."""
        # the tick's word that the switch is there and can be written; until
        # it has looked (first cycle), the configured count. ``running_phases``
        # adds that configured count for the callers that need a number.
        from .ev_phases import active_phases_of
        return active_phases_of(self, cid, cfg)

    def _plan_phases_for(self, cid: str, cfg: Optional[dict[str, Any]] = None) -> int | None:
        """(#1412) The phases tonight's grid charge will run on, for the
        plan's sizing — or None for a charger that cannot switch and while
        nothing is known. Not always ``_active_phases_for``: SEM's own one
        phase for thin sun goes back to the configured count at night
        (``ev_control._phases_now``)."""
        from .ev_control import _phases_now
        cfg = cfg if cfg is not None else self._ev_charger_cfg(cid)
        return _phases_now(self, cfg, 0) or None

    def _feed_wpa_learner(self, cid: str, ev_dev: Any, observed_w: float, connected: Any) -> None:
        """(#846) Offer this cycle's (setpoint, draw) pair for ONE charger.

        Gating lives here because this is where the cycle's context is: the
        phase belief, whether a phase switch is mid-sequence, whether the
        setpoint has been steady, and whether the car is tapering. The
        learner refuses anything implausible on top. Observer mode never
        learns: SEM is not commanding, so there is nothing to check."""
        learner = getattr(self, "_wpa_learner", None)
        if learner is None or not connected or self._observer_mode:
            return
        cid = str(cid)
        amps = float(getattr(ev_dev, "_current_setpoint", 0.0) or 0.0)
        prev = getattr(self, "_wpa_last_cmd", {}) or {}
        if amps < 1:
            self._wpa_last_cmd = {**prev, cid: 0}
            return
        cfg = self._ev_charger_cfg(cid)
        phases, belief_ok = self._wpa_phases_for(cid, cfg)
        voltage = float(cfg.get("ev_voltage") or self.config.get("ev_voltage", 230) or 230)

        # steady = the same commanded amps for two consecutive cycles. A
        # ramping setpoint measures the ramp, not the car.
        bucket = int(round(amps))
        # (#1580) …and a reading that shows that setpoint: right after a
        # step the median and the charger's poll still give the old draw,
        # so 6 A was paired with 8 A's watts ("implausible", 878 times on
        # the report's install) — refusals a phase verdict may count.
        _watch = getattr(self, "_own_step_watch", None)
        steady = prev.get(cid) == bucket and not (
            _watch is not None and _watch.in_flight(cid))
        self._wpa_last_cmd = {**prev, cid: bucket}

        seq = (getattr(self, "_phase_sequencers", None) or {}).get(cid)
        in_flight = bool(getattr(seq, "in_flight", False)) if seq else False

        # A car on a full battery reduces its own draw — evidence about the
        # battery, not about what the setpoint buys. ``full_detected`` on
        # THIS charger's taper detector is the question SEM already asks
        # (published as ``taper_detected``).
        det = ((getattr(self, "_ev_taper_detectors", None) or {}).get(cid)
               or getattr(self, "_ev_taper_detector", None))
        try:
            tapering = bool(det.full_detected) if det is not None else False
        except Exception:  # noqa: BLE001
            tapering = False

        learner.record(
            cid, phases=int(phases or 3), commanded_amps=amps,
            observed_w=float(observed_w), nominal_wpa=int(phases or 3) * voltage,
            belief_confirmed=belief_ok, setpoint_steady=steady,
            switch_in_flight=in_flight, tapering=tapering,
        )

    def _surface_phase_verdict(self, cid: str, ev_dev: Any, *, connected: bool = True) -> dict[str, Any] | None:
        """(#967) Raise or clear this charger's phase-count Repair, and return
        the verdict for the coordinator surface.

        The verdict follows the CONDITION, like #944's stand-down: raised
        while the measurements contradict the belief, deleted the cycle they
        stop doing so — correcting ``ev_phases`` moves the learner to a fresh
        (charger, phases) bucket, so the fix clears the notice by itself.

        Four things it will NOT do:

        * **accuse in observer mode** — SEM is not commanding the setpoint, so
          the amps the draw is divided by are not SEM's number to defend;
        * **accuse a phase-SWITCHING charger** — there the belief is the
          sequencer's, not ``ev_phases``, so the Repair would name a field
          that changes nothing; a mismatch under SEM's own commanded count is
          #804's not-taking question and wants a different notice;
        * **touch the registry with no car on the plug** — an idle box has
          nothing to be wrong about this cycle (#708's rule), so a standing
          notice is held rather than re-argued or retracted;
        * **re-file an unchanged accusation** — ``async_create_issue`` fires a
          registry event whenever a placeholder moves, and ``samples`` moves
          every cycle. Once per (believed, measured) pair, like #944's
          once-per-ceasefire serial.
        """
        from .repair_issues import (
            clear_charger_phase_count_mismatch,
            raise_charger_phase_count_mismatch,
        )
        learner = getattr(self, "_wpa_learner", None)
        cfg = self._ev_charger_cfg(str(cid))
        phases, belief_ok = self._wpa_phases_for(str(cid), cfg)
        switching = bool(cfg.get("ev_phase_switching_enabled", False))
        observer = getattr(self, "_observer_mode", False)
        verdict = None
        if (learner is not None and phases and belief_ok
                and not observer and not switching):
            verdict = learner.phase_verdict(str(cid), int(phases))
        shown = getattr(self, "_phase_repair_shown", None)
        if shown is None:
            self._phase_repair_shown: dict[Any, Any]
            shown = self._phase_repair_shown = {}
        if not verdict:
            if shown.pop(str(cid), None) is not None or connected:
                clear_charger_phase_count_mismatch(self.hass, str(cid))
            return None
        if not connected:
            return dict(verdict)
        stamp = (int(verdict["believed"]), int(verdict["measured"]))
        if shown.get(str(cid)) != stamp:
            shown[str(cid)] = stamp
            raise_charger_phase_count_mismatch(
                self.hass, str(cid),
                name=getattr(ev_dev, "name", None) or str(cid),
                believed=stamp[0],
                measured=stamp[1],
                watts_per_amp=float(verdict["watts_per_amp"]),
                nominal_wpa=float(verdict["nominal_wpa"]),
                samples=int(verdict["samples"]),
            )
        return dict(verdict)

    async def async_seed_from_recorder(self) -> None:
        """(#967) Everything SEM wants from the recorder at a cold start.

        Called once Home Assistant has started, never from setup. A read of
        the recorder can take minutes on a big database, and a setup that
        takes too long is cancelled by Home Assistant — the integration then
        does not load at all.
        """
        self._recorder_seeds_ready = True
        await self._seed_ev_intelligence_from_history()

    async def _seed_ev_intelligence_from_history(self) -> None:
        """(#232/#967) Teach the taper detector what the car did before SEM
        was watching — sessions, the last full charge, the weekday pattern.

        Improves a cold start and an upgrade from a version without EV
        intelligence. Skipped when the detector already holds an anchored
        SOC with a full charge behind it.
        """
        if self._storage is None:
            _LOGGER.debug("EV history seeding skipped: no storage yet")
            return
        # (#1576) the first charger's own sensor before the old top-level
        # key: the setup wizard wrote that once, so a card detection fixed
        # later (a charger saved with the home battery's power) kept teaching
        # the detector from the wrong history
        cards = self.config.get("ev_chargers") or []
        first = cards[0] if cards and isinstance(cards[0], dict) else {}
        ev_power_entity = (
            first.get("ev_charging_power_sensor")
            or self._sensor_reader.config.ev_power_sensor
            or (self._energy_dashboard_config.ev_power
                if self._energy_dashboard_config else None)
        )
        if not ev_power_entity:
            return
        if (self._ev_taper_detector._soc_anchored
                and self._ev_taper_detector._last_full_timestamp):
            return
        try:
            seed_result = await self._ev_taper_detector.async_seed_from_history(
                self.hass, ev_power_entity, days=60,
                # (#1470) SEM's own live verdicts outrank the restart scan
                session_records=self._storage.get_session_history(),
            )
            if not seed_result:
                return
            if seed_result.get("improved"):
                self._storage.set_ev_intelligence_state(
                    self._ev_taper_detector.get_state()
                )
            # Feed weekday consumption to predictor
            weekday_totals = seed_result.get("weekday_totals", {})
            if weekday_totals and getattr(self, "_predictor", None):
                for dow, avg_kwh in weekday_totals.items():
                    # Only seed if predictor has no data for this weekday
                    existing = self._predictor._ev_profile.predict(dow, 12)
                    if existing is None or existing == 0:
                        self._predictor._ev_profile.update(dow, 12, avg_kwh)
                        _LOGGER.info(
                            "EV predictor seeded from history: weekday %d → %.1f kWh/day",
                            dow, avg_kwh,
                        )
        except Exception as e:  # noqa: BLE001 — a cold start, not a crash
            _LOGGER.debug("EV history seeding skipped: %s", e)

    def _schedule_wpa_replay(self) -> None:
        """(#846) Once per boot: a charger the learner has never been fed
        for replays itself from SEM's own recorded series, in the
        background — the first cycle does not wait on the recorder."""
        if getattr(self, "_wpa_replay_scheduled", False):
            return
        learner = getattr(self, "_wpa_learner", None)
        chargers = [c for c in (self.config.get("ev_chargers") or []) if c.get("id")]
        if learner is None:
            return
        cold = False
        for c in chargers:
            phases, _ok = self._wpa_phases_for(str(c["id"]), c)
            if phases and learner.is_cold(str(c["id"]), phases):
                cold = True
        if not cold:
            return
        self._wpa_replay_scheduled = True
        # (#967) After Home Assistant has started, not during. The task is
        # not awaited either way, but a long replay competing with the boot
        # slows every other integration down with it.
        from .recorder_history import run_after_start
        self._wpa_replay_unsub = run_after_start(
            self.hass, self._replay_wpa_from_history, name="sem wpa replay",
        )

    def cancel_pending_recorder_work(self) -> None:
        """(#967) Forget the replay if the entry goes away before HA starts.

        SEM reloads itself during the boot on a fresh install (the welcome
        notification writes an option). Without this, the coordinator being
        torn down stays on the start event, and two of them replay — the
        second one writing through a storage nobody owns any more.
        """
        unsub, self._wpa_replay_unsub = self._wpa_replay_unsub, None
        if unsub is not None:
            try:
                unsub()
            except Exception:  # noqa: BLE001 — teardown must finish
                _LOGGER.debug("could not cancel the pending replay")
        # (#1083) the Simulation tab's day-tag backfill, pending or running
        from .day_tag_store import cancel_backfill
        cancel_backfill(self)
        # (#1083) a running Simulation stops; what ran stays, flagged
        job = getattr(self, "_simulation_job", None)
        if job is not None:
            try:
                job.cancel(persist=False)
            except Exception:  # noqa: BLE001 — teardown must finish
                _LOGGER.debug("could not stop the simulation run")

    async def _replay_wpa_from_history(self) -> None:
        from .wpa_replay import DEFAULT_LOOKBACK_DAYS, run_replay
        days = DEFAULT_LOOKBACK_DAYS
        try:
            from homeassistant.components.recorder import get_instance
            days = max(1, min(days, int(get_instance(self.hass).keep_days)))
        except Exception:  # noqa: BLE001 — no recorder, the default stands
            pass
        try:
            report = await run_replay(
                self.hass, self._wpa_learner, self.config.get("ev_chargers") or [],
                days=days,
                default_voltage=float(self.config.get("ev_voltage", 230) or 230))
        except Exception as err:  # noqa: BLE001 — a cold learner, not a crash
            _LOGGER.warning("#846 W/A replay from history failed: %s", err)
            return
        self._wpa_replay_report = report
        for cid, row in report.items():
            _LOGGER.info(
                "#846 %s: replayed %d day(s) of history — %d rows, %d samples, "
                "%d accepted, %d refused%s", cid, row["days"], row["rows"],
                row["samples"], row["accepted"], row["refused"],
                f" ({row['reason']})" if row.get("reason") else "")
        st = getattr(self, "_storage", None)
        if st is not None:
            try:
                st.set_wpa_learner_state(self._wpa_learner.as_state())
            except Exception:  # noqa: BLE001
                pass

    def _wpa_table_for(self, cid: str) -> dict[int, float]:
        """(#846) The measured ``{amps: W/A}`` table for the phase count SEM
        believes on this charger — what ``decide()`` converts with. Empty
        (→ nameplate) while nothing is earned or the belief is disputed:
        never a guess."""
        learner = getattr(self, "_wpa_learner", None)
        if learner is None:
            return {}
        phases, ok = self._wpa_phases_for(cid)
        if not ok or not phases:
            return {}
        return cast("dict[int, float]", learner.measured(cid, phases))

    def _ev_watts_for_amps(self, cid: str, cfg: dict[str, Any], amps: float) -> float:
        """(#846) What ``amps`` really buys on this charger: the measured
        table where one exists (bridged between measured setpoints), else
        ``amps`` × the scalar ``_ev_watts_per_amp`` (EMA, then nameplate).
        Never more than nameplate."""
        learner = getattr(self, "_wpa_learner", None)
        phases, _ok = self._wpa_phases_for(cid, cfg)
        phases = self._plan_phases_for(cid, cfg) or phases   # (#1412)
        if learner is not None and phases and learner.measured(cid, phases):
            nominal = phases * float(cfg.get("ev_voltage") or self.config.get("ev_voltage") or 230)
            return cast(float, learner.watts_for_amps(cid, phases, amps, nominal))
        return float(amps) * self._ev_watts_per_amp(cid, cfg)

    def _retired_charge_cap_store(self) -> Any | None:
        """(#1529) The record the removed charge pacing kept of its cap
        (#949), scoped to the config entry. Read once, to put the cap back
        (``retired_charge_cap.py``)."""
        entry_id = str(getattr(
            getattr(self, "config_entry", None), "entry_id", "") or "")
        if not entry_id:
            # A degenerate scope would be shared by every entry.
            return None
        try:
            from homeassistant.helpers.storage import Store
            from .retired_charge_cap import STORE_KEY_FORMAT
            return Store(self.hass, 1, STORE_KEY_FORMAT.format(entry_id=entry_id))
        except Exception:  # noqa: BLE001 — a store never costs a cycle
            return None

    def _retired_charge_cap_job(self) -> Any:
        """(#1529) This lifetime's put-back of a cap charge pacing left."""
        job = getattr(self, "_retired_charge_cap", None)
        if job is None:
            from .retired_charge_cap import RetiredChargeCap
            _make_store = getattr(self, "_retired_charge_cap_store", None)
            job = self._retired_charge_cap = RetiredChargeCap(
                store=_make_store() if callable(_make_store) else None)
        return job

    async def _put_back_retired_charge_cap(self) -> None:
        """(#1529) Charge pacing is removed. A home that had it on may
        still carry its cap on the battery's charge-power limit: it goes
        back once, and a home without one is asked once per start."""
        job = self._retired_charge_cap_job()
        if job.done:
            return
        await job.step(
            self.hass, observer=self._observer_mode,
            yielded=self.external_yielding("battery"),
            # None when no full charge power is configured: the limit's
            # own maximum is used then, not a fixed 5000 W
            hw_max_w=self.config.get("battery_max_charge_power_w"))

    async def _maybe_run_scheduler_evaluation(self, power: PowerReadings, energy: Any = None) -> None:
        """Trigger the scheduler's ``evaluate()`` at the daily time.

        Pure port of the daily-evaluation branch in the legacy
        ``_execute_battery_charge_scheduler``. The scheduler's
        ``evaluate()`` is itself a pure function; we just gather its
        inputs the same way the legacy hook did.

        (#1284) Not on a SOC that is no reading: the 0.0 of a SOC never
        read planned the night from an empty pack ("charge 0 % → 40 %"),
        and a drift to it asked for a re-plan. The plan's own rule decides;
        the window stays open, so the next cycle with a reading evaluates.
        """
        scheduler = self._battery_charge_scheduler
        now = dt_util.now()
        # (#1362) The day switch writes the running config in place; the
        # scheduler's copy (built once at setup) follows it every cycle.
        from .battery_charge_scheduler import (
            BatteryChargeScheduler as _BCS, SchedulerConfig as _SC)
        _scfg = getattr(scheduler, "_config", None)
        if isinstance(_scfg, _SC):
            _scfg.day_charge_enabled = bool(
                (self.config or {}).get("battery_day_cheap_charge", False))
            # (#1362) Switched off while a day verdict stands: end it now, so
            # a running day charge stops on the next cycle and the selects go
            # back — the day window no longer runs to re-plan it.
            if (not (_scfg.enabled and _scfg.day_charge_enabled)
                    and isinstance(getattr(scheduler.decision, "day_deadline",
                                           None), datetime)):
                scheduler.no_day_window(now, switched_off=True)
                # (#1503) Not on a forecast still loading after a start:
                # the plan tick makes the plan again once it has loaded.
                if forecast_ready_for_plan(self):
                    self._shadow_energy_plan(scheduler, energy, power)
                else:
                    self._replan_after_forecast = True
        if not battery_soc_ready_for_plan(self, power):
            log_on_change(
                _LOGGER, "scheduler:soc_wait", logging.DEBUG,
                "Battery scheduler: waiting for a battery SOC reading (#1284)")
            return
        log_on_change(_LOGGER, "scheduler:soc_wait", logging.DEBUG,
                      "Battery scheduler: battery SOC read")
        # (#1575) Every cycle: the window's charge is done once the pack is
        # seen at its target, also between two re-plans. Only the real
        # scheduler: a stand-in answers anything with a mock.
        if isinstance(scheduler, _BCS):
            scheduler.note_level(power.battery_soc, now)

        if not scheduler.should_trigger_evaluation(now):
            # (#1503) The plan in force counted no sun because there was no
            # forecast, and one has arrived: plan again on the next cycle,
            # not at the next half hour. Armed once: inside a window a
            # cleared date makes the next cycle evaluate, and that sets the
            # mark anew. Only inside a window: outside one nothing can plan,
            # and the window's own first evaluation reads the forecast.
            # Only none → a forecast: another source or one more plane is
            # the half-hourly evaluation's (a source that drops out and
            # comes back would plan twice on every blink).
            if (getattr(self, "_plan_made_without_forecast", False) is True
                    and available_forecast(self) is not None
                    and (scheduler._in_planning_window(now) is True
                         or scheduler.in_day_window(now) is True)):
                scheduler._last_evaluation_date = None
                _LOGGER.info(
                    "Battery scheduler: the solar forecast arrived after a "
                    "plan made without it — planning again (#1503)")
                return
            # Check for re-plan trigger (price update / SOC drift / EV change).
            # Operationally gated: a phantom EV (legacy sensor, no registered
            # charger) must not force scheduler re-plans either.
            ev_connected = operational_ev_connected(
                self._ev_devices, getattr(power, "ev_connected", False)
            )
            price_fp = None
            # Only worth computing when the scheduler holds a
            # fingerprint to compare against (#485 F2) — before the
            # first evaluation (or while a re-plan is already armed)
            # the comparison can't fire.
            if (
                getattr(scheduler, "has_price_fingerprint", False)
                and hasattr(self._tariff_provider, "price_series_fingerprint")
            ):
                price_fp = self._tariff_provider.price_series_fingerprint()
            if scheduler.should_replan(
                power.battery_soc, ev_connected, price_fingerprint=price_fp,
            ):
                scheduler._last_evaluation_date = None
                _LOGGER.info(
                    "Battery scheduler: re-plan triggered, will re-evaluate"
                )
            return

        # (#1503) Not on a forecast still loading after a start: no reading
        # is not "no sun". The window stays open, so the next cycle with a
        # forecast evaluates; a verdict restored from before the start
        # keeps running meanwhile.
        if not forecast_ready_for_plan(self):
            log_on_change(
                _LOGGER, "scheduler:forecast_wait", logging.DEBUG,
                "Battery scheduler: waiting for the solar forecast to load "
                "(#1503)")
            return
        log_on_change(_LOGGER, "scheduler:forecast_wait", logging.DEBUG,
                      "Battery scheduler: solar forecast wait over")
        # The ONE place the mark is set, before any path below can return:
        # every evaluation says anew whether it had a forecast. Set per
        # path, a day window that ended early kept an old mark and the
        # re-plan above ran in a loop.
        self._plan_made_without_forecast = available_forecast(self) is None

        # (#1362) The DAY window (switch ``battery_day_cheap_charge``): the
        # same evaluate(), fed the dear hours after the next cheap day window.
        # ``is True``: a stand-in scheduler answers anything with a mock
        if callable(getattr(scheduler, "in_day_window", None)) \
                and scheduler.in_day_window(now) is True:
            self._evaluate_day_window(scheduler, power, energy, now)
            return

        # (arch audit, one reader per fact) The forecast the cycle already
        # read, through the same helper the plan and the ledgers use. A
        # second read here answered "offline" on a blip while the plan read
        # the last good forecast, so the scheduler and the plan disagreed on
        # the sun. A stale or yesterday's forecast reads as none.
        forecast = available_forecast(self) or ForecastData()
        # Rolling horizon: evaluations after midnight plan for
        # *today's* solar day; the evening evaluation plans for tomorrow.
        forecast_tomorrow = 0.0
        # (#1362) One split for the forecast and the prices: the day the
        # plan is for.
        plans_today = now.hour < 12
        plan_day = (now if plans_today else now + timedelta(days=1)).date()
        if forecast.available:
            forecast_tomorrow = (
                forecast.forecast_today_kwh
                if plans_today
                else forecast.forecast_tomorrow_kwh
            )
        correction = self._forecast_tracker.correction_factor

        # (#1377) The same span as the forecast above: the plan day. The
        # evening plans tomorrow, so it needs tomorrow's whole use, not
        # the few hours of today that remain.
        if plans_today:
            expected_consumption = self._predictor.predict_consumption_today_kwh(now)
        else:
            _day0 = datetime.combine(plan_day, datetime.min.time(),
                                     tzinfo=now.tzinfo)
            expected_consumption = self._predictor.predict_consumption_for_day_kwh(_day0)
        if expected_consumption <= 0:
            expected_consumption = 12.0

        # Break-even rates: the next charge window and the plan day's
        # daytime, from the provider. (#1362) Never a sample of today's clock: the
        # old get_price_at(today 02:00 / 14:00) read the day just gone at
        # the 21:00 trigger, and 14:00 is off-peak in a Polish G12w
        # tariff, so a calendar or static tariff asked the wrong hour of
        # the wrong day. Every provider answers both questions now (the
        # base class asks get_price_at hour by hour); one that cannot
        # answers None and the configured rates stand in.
        # (#1566) The charge side is the cheapest price step ahead, the one
        # in progress too, over the hours the night plan can book (to its
        # night end, at most 12 h): the plan books each hour under the
        # verdict's ``max_charge_price``, so the verdict refuses only when no
        # such hour pays. The mean of the cheapest 4 h lost the hours a
        # running charge had used, and stopped it while its hour still paid.
        # The bridge hours (#1377) keep that mean: one cheap hour does not
        # hold the whole bridge.
        from .battery_charge_scheduler import BREAK_EVEN_STEP_H
        off_peak_rate = None
        bridge_rate = None
        peak_rate = None
        if hasattr(self._tariff_provider, "get_charge_window_rate"):
            off_peak_rate = self._tariff_provider.get_charge_window_rate(
                hours=BREAK_EVEN_STEP_H,
                within_hours=self._break_even_horizon_h(now),
            )
            bridge_rate = self._tariff_provider.get_charge_window_rate(
                hours=4.0, within_hours=12,
            )
        if hasattr(self._tariff_provider, "get_next_daytime_rate"):
            peak_rate = self._tariff_provider.get_next_daytime_rate(
                day=plan_day)
        _cfg_off = _cfg_rate(
            self.config, "electricity_off_peak_rate", "electricity_nt_rate",
            default=0.22,
        )
        if off_peak_rate is None:
            off_peak_rate = _cfg_off
        if bridge_rate is None:
            bridge_rate = _cfg_off
        if peak_rate is None:
            peak_rate = self.config.get("electricity_import_rate", 0.30)

        current_price = 0.0
        if hasattr(self._tariff_provider, "get_current_import_rate"):
            current_price = self._tariff_provider.get_current_import_rate()

        # (#638 one-gate C4) The phantom EV co-model is gone with the
        # scheduler's window pick (#652's model dies here): the joint plan
        # carries the real per-charger demands, so the scheduler needs
        # neither an EV estimate nor the tariff's cheap hours — the
        # provider is still handed over for the price fingerprint that
        # drives its replan trigger.
        _set_cap = getattr(scheduler, "set_fleet_capacity_kwh", None)
        if callable(_set_cap):
            _set_cap(_fleet_capacity_of(self, power))   # (#1306)
        # (#1377) The dear hours before solar, and the floor the plan reports.
        _floor_soc = _battery_floor_for(self)[0]
        _bridge = self._plan_bridge_slots(now, plan_day, plans_today)
        scheduler.evaluate(
            current_soc=power.battery_soc,
            forecast_tomorrow_kwh=forecast_tomorrow,
            expected_consumption_kwh=expected_consumption,
            off_peak_rate=off_peak_rate,
            peak_rate=peak_rate,
            tariff_provider=self._tariff_provider,
            correction_factor=correction,
            forecast_available=forecast.available,
            current_price=current_price,
            floor_soc=_floor_soc,
            bridge_slots=_bridge,
            bridge_rate=bridge_rate,
        )

        # (#638 G3) SHADOW: the joint energy plan, computed + logged next
        # to the reactive planners it replaced.
        self._shadow_energy_plan(scheduler, energy, power)

    def _break_even_horizon_h(self, now: datetime) -> float:
        """(#1566) Hours from ``now`` that the battery's night block can use:
        up to the plan's own night end (``time_manager.get_night_end_time``,
        else 8 h on, as the plan has it), at most 12 h. The slot that starts
        at the night end is a day slot: the window ends before it. Past the
        night end the plan's next bookable hour is tonight's night start
        (``_plan_day_end``); when that is 12 h or more away, no hour in reach
        is one the night plan books, and only the slot in progress is asked.
        Hours are counted in UTC, so a clock change counts true hours."""
        from .battery_charge_scheduler import BREAK_EVEN_NOW_H
        from .ev_tariff_planner import _hours_between, resolve_deadline
        tm: Any = getattr(self, "time_manager", None)
        try:
            night_end = resolve_deadline(now, tm.get_night_end_time())
        except Exception:  # noqa: BLE001 — no window → the plan's 8 h
            night_end = None
        if not isinstance(night_end, datetime):
            night_end = now + timedelta(hours=8)
        day_end = _plan_day_end(tm, now, night_end)
        if day_end is not None and _hours_between(now, day_end) >= 12.0:
            return BREAK_EVEN_NOW_H
        return min(12.0, max(BREAK_EVEN_NOW_H, _hours_between(now, night_end)))

    def _evaluate_day_window(self, scheduler: BatteryChargeScheduler, power: PowerReadings, energy: Any, now: datetime) -> None:
        """(#1362) A grid charge in the cheap DAY hours (a G12w 13:00-15:00).

        The day's cheapest price sets what a stored kWh costs; the next
        cheap run that also ENDS before tonight's trigger is the window (a
        weekend that stays cheap into the night is the night plan's). The
        need: the house's draw in the dear hours after the window up to the
        next cheap hour, less the weather forecast's sun in those hours
        (its surplus counts as free). Sun inside the window is the plan's:
        a sun slot is booked before a grid one. Through the one
        ``evaluate()``. No such window → the day verdict ends.

        No forecast → no sun is counted: the charge stays at or below the
        break-even and a kWh not used tonight stays in the pack for the
        night plan, so being wrong costs the round trip of that kWh, while
        not charging costs the whole price gap. Morning dear hours before
        the window are not counted — a charge at 13:00 cannot help 07:00."""
        from .battery_charge_scheduler import (
            bridge_slots, cheapest_price_before, forecast_sun_w,
            next_cheap_window)
        prov = self._tariff_provider
        price_at = getattr(prov, "get_price_at", None)
        cfg = scheduler._config
        trigger = now.replace(hour=cfg.trigger_hour, minute=cfg.trigger_minute,
                              second=0, microsecond=0)
        if trigger <= now:
            trigger += timedelta(days=1)
        off_peak = cheapest_price_before(now, price_at, trigger)
        win = None
        if off_peak is not None:
            cost = scheduler.charge_cost(float(off_peak))
            win = next_cheap_window(now, price_at, cost, open_before=trigger)
        if win is None or win[1] > trigger:
            scheduler.no_day_window(now)
            self._shadow_energy_plan(scheduler, energy, power)
            return
        _start, end = win
        rows = []
        forecast_ok = False
        try:
            from .day_ledger import tariff_edges
            cons = self._predictor.predict_consumption_24h(end) or []
            _fd = available_forecast(self)
            sun = [0.0] * len(cons)
            if _fd is not None:
                tm = self.time_manager
                sr_h, sr_m = (int(x) for x in tm.get_sunrise_time().split(":"))
                ss_h, ss_m = (int(x) for x in
                              tm.get_sunset_plus_10_time().split(":"))
                sunrise = now.replace(hour=sr_h, minute=sr_m, second=0,
                                      microsecond=0)
                sunset = now.replace(hour=ss_h, minute=ss_m, second=0,
                                     microsecond=0)
                sun = forecast_sun_w(
                    end, len(cons), now=now, sunrise=sunrise, sunset=sunset,
                    left_today_kwh=plan_day_remaining_kwh(self),
                    tomorrow_kwh=float(getattr(
                        _fd, "forecast_tomorrow_kwh", 0.0) or 0.0))
                forecast_ok = True
            edges = tariff_edges(prov, end, end + timedelta(hours=len(cons)))
            rows = bridge_slots(end, cons, sun, price_at, edges,
                                through_sun=True, stop_price=cost)
        except Exception:  # noqa: BLE001 — no bridge is the safe answer
            rows = []
        dear = [p for p, k in rows if k > 0 and p is not None and p > cost]
        peak = max(dear) if dear else None
        _set_cap = getattr(scheduler, "set_fleet_capacity_kwh", None)
        if callable(_set_cap):
            _set_cap(_fleet_capacity_of(self, power))
        current_price = 0.0
        if hasattr(prov, "get_current_import_rate"):
            current_price = prov.get_current_import_rate()
        scheduler.evaluate(
            current_soc=power.battery_soc,
            forecast_tomorrow_kwh=0.0,
            expected_consumption_kwh=0.0,
            off_peak_rate=off_peak,
            peak_rate=peak if peak is not None else off_peak,
            tariff_provider=prov,
            forecast_available=forecast_ok,
            current_price=current_price,
            floor_soc=_battery_floor_for(self)[0],
            bridge_slots=rows,
            day_deadline=end,
        )
        self._shadow_energy_plan(scheduler, energy, power)

    def _plan_bridge_slots(self, now: datetime, plan_day: date, plans_today: bool) -> list[Any]:
        """(#1377) The hours the battery must carry on the plan day: from
        its start (from now, in the small hours) until the sun covers the
        house, each with its price. [] when the profile is unknown."""
        from .battery_charge_scheduler import bridge_slots
        try:
            start = (now.replace(minute=0, second=0, microsecond=0)
                     if plans_today else datetime.combine(
                         plan_day, datetime.min.time(), tzinfo=now.tzinfo))
            cons = self._predictor.predict_consumption_24h(start)
            sun = self._predictor.predict_solar_24h(start)
            price_at = getattr(self._tariff_provider, "get_price_at", None)
            # (#1456) an hour holding a price change is priced per part
            from .day_ledger import tariff_edges
            edges = tariff_edges(self._tariff_provider, start,
                                 start + timedelta(hours=len(cons or [])))
            return bridge_slots(start, cons, sun, price_at, edges)
        except Exception:  # noqa: BLE001 — no bridge is the safe answer
            return []

    def _ev_blocks_for(self, cid: str, now: datetime | None = None) -> 'Optional[list[Any]]':
        """(#742) THIS charger's blocks from the stamped plan — only when
        the gate covers the demand. The today-strip's rows come from these;
        None keeps the composer's reactive fallback."""
        gate = self._energy_plan_gate(f"ev:{cid}", now)
        if not getattr(gate, "covered", False):
            return None
        plan = getattr(self, "_energy_plan_shadow", None)
        if not isinstance(plan, dict):
            return None
        blocks = [b for b in (plan.get("blocks") or [])
                  if b.get("id") == f"ev:{cid}"]
        return blocks or None

    def _plan_coverage_view(self) -> dict[str, Any]:
        """(#638 C7) The per-demand verdict map, user-shaped: ``covered``
        or the gate's named doubt. The card renders this as the
        "reactive — why" chip — the user-facing twin of the
        ``#638 coverage`` log line.

        EVALUATED per publish, never replayed. ``_plan_coverage_seen`` is
        the transition log's memory — a demand is written there only when
        somebody ASKS its gate, and the load gates are asked from
        ``_energy_plan_load_windows``, which returns early with actuation off
        or nothing stamped. Replaying that memory as a live view therefore
        showed the answer from before the kill-switch: on .175 (15.08) the
        EV row read ``actuation off`` while a load still read ``covered``
        — the one surface a user checks to see the kill-switch took hold,
        contradicting the kill-switch. The gate is pure and cheap, so the
        view asks it rather than remembering it.
        """
        seen = getattr(self, "_plan_coverage_seen", None) or {}
        if not seen:
            return {}
        now = dt_util.now()
        out = {}
        for demand_id in list(seen):
            # No try/except here on purpose: ``plan_gate`` is total (every
            # doubt has a named reason, nothing raises), and a swallowed
            # error would silently BLANK the row — the same "the card
            # doesn't say" failure this method exists to fix.
            gate = self._plan_gate_now(str(demand_id), now)
            out[str(demand_id)] = "covered" if gate.covered else (
                str(gate.reason) or "uncovered")
        return out

    def _heat_pump_cop_view(self, hp_controller: Any) -> tuple[Any, ...]:
        """(#1081) ``(cop, source, outdoor_c)`` for the cost-of-heat sensor.

        With a COP curve, or a learned one, the COP at the outdoor
        temperature now; without one the flat COP. The outdoor reading is
        always taken, so the sensor shows what SEM saw even on a flat COP."""
        if hp_controller is None:
            return None, None, None
        cop = float(getattr(hp_controller, "cop", 3.0) or 3.0)
        source = "flat"
        from .heat_cost import device_cop_at, device_has_cop_shape
        shaped = device_has_cop_shape(hp_controller)
        # a flat COP reads the outdoor sensor only when the user picked one
        outdoor = (self._outdoor_temperature_or_none()
                   if shaped or (getattr(self, "config", None) or {}).get(
                       CONF_OUTDOOR_TEMPERATURE_ENTITY) else None)
        if shaped:
            now_cop, source = device_cop_at(hp_controller, outdoor)
            if now_cop:
                cop = float(now_cop)
        return cop, source, outdoor

    def _plan_coverage_why(self) -> dict[str, Any]:
        """(#1081) A reason CODE for each ``comfort:``/``load:<device>`` the
        plan does not hold, saying why that device asked for nothing (the
        card turns it into words in the user's language). Read-only.

        The plan builder's own ``not_scheduled`` record answers first (one
        owner for "why not planned"); the device's own check answers only
        where the builder recorded nothing."""
        from . import reason_codes as RC
        out: dict[str, Any] = {}
        ctl = getattr(self, "_surplus_controller", None)
        devs = {str(d.device_id): d for d in
                (ctl.get_devices_sorted() if ctl else [])}
        plan = getattr(self, "_energy_plan_shadow", None)
        recorded = {str(r.get("id")): r.get("why")
                    for r in ((plan or {}).get("not_scheduled") or [])
                    if isinstance(r, dict)}
        for did, state in (self._plan_coverage_view() or {}).items():
            kind, _, dev_id = did.partition(":")
            dev = devs.get(dev_id)
            if state != "not in plan" or dev is None:
                continue
            try:
                why = self._no_ask_code(kind, dev, recorded.get(f"load:{dev_id}"), RC)
            except Exception:  # noqa: BLE001 — a note, never a cycle
                why = None
            if isinstance(why, str) and why:
                out[did] = why
        return out

    @staticmethod
    def _no_ask_code(kind: str, dev: Any, recorded: Any, RC: Any) -> Optional[str]:
        """(#1081) One device's reason code, or None when nothing true can
        be said. ``recorded`` is the builder's ``not_scheduled`` word."""
        if kind == "comfort":
            fn = getattr(dev, "comfort_plan_blocker", None)
            return fn() if callable(fn) else None
        if kind != "load":
            return None
        if recorded:
            return RC.LOAD_NOASK_MODE if recorded == "load_mode" else None
        if _band_engaged(dev) or getattr(dev, "daily_min_runtime_sec", cast(Any, 0)):
            return None     # the band leads / a runtime is set
        return cast("None", RC.LOAD_NOASK_NO_MIN_RUNTIME)

    def _plan_gate_now(self, demand_id: str, now: datetime | None = None) -> PlanGate:
        """THE verdict for one demand — the kill-switch rule included.

        The single evaluator behind both consumers: ``_energy_plan_gate``
        (which logs transitions) and ``_plan_coverage_view`` (which renders).
        Two copies of "is actuation on?" is precisely how the log line and
        the card came to disagree.
        """
        from .energy_plan_actuation import PlanGate, plan_gate
        if not getattr(self, "_energy_plan_actuation", False):
            return PlanGate(reason="actuation off")
        return plan_gate(getattr(self, "_energy_plan_shadow", None),
                         demand_id, now or dt_util.now())

    def _energy_plan_gate(self, demand_id: str, now: datetime | None = None) -> PlanGate:
        """(#638 G4) The trust-rule verdict for one demand against tonight's
        stamped plan. UNCOVERED (→ callers change nothing) whenever actuation
        is off, no plan is stamped, the plan is stale/out-of-span, or this
        demand's verdict is not ``fits`` — see energy_plan_actuation.plan_gate.

        (audit 2026-08-11) Every verdict CHANGE is logged with its reason —
        the one line that says which layer drove a demand's night. Without
        it the fail-open fallback is invisible in every soak artifact."""
        from .energy_plan_actuation import coverage_transition
        gate = self._plan_gate_now(demand_id, now)
        seen = getattr(self, "_plan_coverage_seen", None)
        if seen is None:
            self._plan_coverage_seen: dict[Any, Any]
            seen = self._plan_coverage_seen = {}
        msg = coverage_transition(seen, demand_id, gate)
        if msg:
            _LOGGER.info("#638 coverage: %s", msg)
        return gate

    # ── (#1025) battery boost ─────────────────────────────────────────
    def _charger_offering(self, cid: str) -> Optional[bool]:
        """(#1381) The charger's own word on whether it offers current.

        False when its enable switch reads ``off`` or its own current limit
        reads under 1 A — a stop the CHARGER made, whoever asked for it; True
        when either reads on / ≥ 1 A; None when neither entity is configured
        or readable. The taper detector must not call that stop "full".
        """
        cfg = self._charger_cfg_by_id(cid) or {}
        hass = getattr(self, "hass", None)
        if hass is None:
            return None
        seen = None
        for key in ("ev_start_stop_entity", "ev_current_control_entity"):
            entity_id: Any
            entity_id = cfg.get(key)
            state = hass.states.get(entity_id) if entity_id else None
            raw = getattr(state, "state", None)
            if raw in (None, "unknown", "unavailable", ""):
                continue
            if key == "ev_start_stop_entity":
                if entity_id.split(".", 1)[0] not in ("switch", "input_boolean"):
                    continue
                if raw == "off":
                    return False
                if raw == "on":
                    seen = True
            else:
                try:
                    amps = float(raw)
                except (TypeError, ValueError):
                    continue
                if amps < 1.0:
                    return False
                seen = True
        return seen

    def _charger_cfg_by_id(self, charger_id: str) -> Optional[Dict[str, Any]]:
        return next((c for c in (self.config.get("ev_chargers") or [])
                     if isinstance(c, dict) and c.get("id") == charger_id), None)

    def start_battery_boost(self, charger_id: str, floor_soc: Any = None) -> BatteryBoost:
        """(#1025) Start the one-off boost for ``charger_id``, replacing one
        that runs. Raises ``BoostRefused`` (the user's sentence) when it may
        not start. In memory only: a restart ends it."""
        from .battery_boost import BoostRefused, start_boost
        cfg = self._charger_cfg_by_id(charger_id)
        if cfg is None:
            raise BoostRefused("charger_not_found", charger=charger_id)
        # The last cycle's readings: a definite unplug refuses, nothing read
        # yet does not (the next cycle ends a boost on an unplug).
        power = getattr(self, "_boost_power_seen", None)
        boost = start_boost(
            charger_id, cfg, self.config,
            mode=self._effective_charge_mode_for(cfg),
            connected=self._plan_ev_connected(charger_id, cfg, power),
            now=dt_util.now(), floor_soc=floor_soc,
            soc=(getattr(power, "battery_soc", None)
                 if getattr(power, "battery_soc_known", True) else None))
        self._battery_boost = boost
        self._battery_boost_ended = None
        _LOGGER.info("Battery boost started for %s, down to %.0f%%",
                     charger_id, boost.floor_soc)
        return boost

    def stop_battery_boost(self, reason: str = "stopped") -> None:
        """(#1025) End the boost, if one runs, and say why."""
        boost = self._battery_boost
        if boost is None:
            return
        self._battery_boost = None
        self._battery_boost_ended = {
            "charger_id": boost.charger_id, "reason": reason,
            "at": dt_util.now().isoformat()}
        _LOGGER.info("Battery boost for %s ended: %s", boost.charger_id, reason)

    # ── (#1085 Part B) one-off plan overrides ──────────────────────────
    def set_plan_override(
        self, device_id: str, action: str, minutes: int,
        value: Optional[float] = None, *, user_now: bool = False,
        fixed_end: bool = False,
    ) -> None:
        """Set ``device_id``'s one-off override — tonight only, survives
        a restart, auto-expires. Replaces any override already on this
        device. Raises ``ValueError`` on a bad action (the schema already
        rejects one, this is belt-and-suspenders) or ``minutes`` outside 1 to 1440."""
        from . import plan_override as _po
        # (#1321) Only a charger or a battery acts on an override. Any other
        # id was stored and did nothing, and the caller read it as done.
        # Charger ids by the per-charger loop's own rule: the entry's id, else
        # ``ev_charger_<index>``; one box set up with flat keys is ``ev_charger``.
        raw = self.config.get("ev_chargers") or []
        chargers = [c for c in raw if isinstance(c, dict)]
        known = {str(c.get("id") or f"ev_charger_{i}") for i, c in enumerate(raw) if isinstance(c, dict)}
        if not chargers:
            known.add("ev_charger")
        batteries = set(getattr(self, "_known_battery_ids", set()) or set())
        known |= batteries | {"primary"}
        # (#1321) A load the surplus walk decides acts on skip and force too
        # (``compute_load_intent`` clause 3c) — in Smart mode only.
        load = None if device_id in known else _override_load(self, device_id)
        if load is not None:
            if action not in ("skip", "force"):
                raise ValueError(
                    f"a load acts only on skip or force, not {action!r}")
            from ..devices.base import DeviceControlMode as _DCM
            if getattr(load, "control_mode", None) != _DCM.SURPLUS:
                raise ValueError(
                    f"{device_id!r} acts on an override only in Smart mode")
        # Before the first cycle has read the battery ids, take the id.
        elif device_id not in known and getattr(self, "_battery_ids_read", False):
            raise ValueError(
                f"not a charger, a battery or a load: {device_id!r} "
                f"(one of {sorted(known | _override_load_ids(self))})")
        now = dt_util.utcnow()
        # (#1381 D30) A charger's force waits for its car: it starts on the
        # first cycle the car is known to be in (a relative Now counts its
        # minutes from then; a chosen clock time keeps that time). Until
        # then it holds at most a day, the override's own bound.
        is_charger = device_id in known and device_id not in batteries \
            and device_id != "primary"
        waits = action == "force" and is_charger
        if waits and not fixed_end:
            expires = now + timedelta(minutes=_po.MAX_OVERRIDE_MINUTES)
        else:
            expires = now + timedelta(minutes=minutes)
        self._plan_overrides = _po.set_override(
            self._plan_overrides, device_id, action, expires, now,
            value=value, user_now=bool(user_now and is_charger),
            started=not waits, minutes=int(minutes) if waits else None,
            fixed_end=bool(fixed_end))
        if self._storage is not None:
            self._storage.set_plan_overrides(_po.serialize(self._plan_overrides))
        _LOGGER.info("Plan override: %s %s for %d min", device_id, action, minutes)

    def _load_override_payloads(self) -> Dict[str, Dict[str, Any]]:
        """(#1321) ``{device_id: {"action", "until"}}`` for every load with
        an active override — what the surplus walk acts on this cycle and
        what the device map shows ("Boost until 14:30")."""
        from . import plan_override as _po
        out: Dict[str, Dict[str, Any]] = {}
        try:
            now = dt_util.now()
            loads = _override_load_ids(self)
            overrides = getattr(self, "_plan_overrides", None)
            if not isinstance(overrides, dict):
                return out
            for device_id in overrides:
                if device_id not in loads:
                    continue
                payload = _po.status_payload(overrides, device_id, now)
                if payload is not None:
                    out[device_id] = payload
        except Exception:  # noqa: BLE001 — an unreadable override is no override
            _LOGGER.debug("Load overrides unreadable", exc_info=True)
            return {}
        return out

    #: (#1381) the longest automatic "Now": a plan block that starts
    #: tomorrow must not hold a car at full power all day. A time the user
    #: chooses is honoured as set (up to the override's own 24 h bound).
    NOW_AUTO_MAX_MINUTES = 8 * 60
    NOW_DEFAULT_MINUTES = 120

    def now_minutes_for(self, cid: str, now: datetime | None = None) -> int:
        """(#1381 S11) How long "Now" runs when the user picks it: until the
        plan's next block for this charger starts, else two hours — never
        until the plan ends (#1424: pressed by day, that held a Sun charger
        at full power until morning). 1 to 480 minutes: an automatic end
        is never longer than eight hours; a time the user names goes
        through ``start_user_now(minutes=...)`` instead.

        Owner's rule: Now ends at the next plan block (or a time the user
        chooses). (#1381 D22) "Next block" is THIS charger's car's next
        block only; a block already running is not "next", and without one
        Now runs 120 minutes — never to the end of another device's block
        (a battery block ending at 06:00 kept a car at full power ~13 h).

        Never raises: a plan it cannot read (a naive or garbled timestamp)
        gives the 120-minute default, and says so once."""
        try:
            return self._now_minutes_from_plan(cid, now)
        except Exception:  # noqa: BLE001 — Now must start, plan or no plan
            if not getattr(self, "_now_plan_warned", False):
                self._now_plan_warned = True
                _LOGGER.warning(
                    "Now: the plan could not be read; using %d minutes",
                    self.NOW_DEFAULT_MINUTES, exc_info=True)
            return self.NOW_DEFAULT_MINUTES

    def _now_minutes_from_plan(self, cid: str, now: datetime | None = None) -> int:
        now = dt_util.as_utc(now) if now is not None else dt_util.utcnow()
        plan = getattr(self, "_energy_plan_shadow", None)
        starts = []
        if isinstance(plan, dict):
            for b in plan.get("blocks") or ():
                if not isinstance(b, dict) or b.get("id") != f"ev:{cid}":
                    continue
                try:
                    bs = dt_util.parse_datetime(str(b.get("start")))
                except (TypeError, ValueError):
                    continue
                if bs is None:
                    continue
                # a naive timestamp is the HA time zone's wall clock
                bs = dt_util.as_utc(bs)
                if bs > now:
                    starts.append(bs)
        if not starts:
            return self.NOW_DEFAULT_MINUTES
        minutes = int((min(starts) - now).total_seconds() // 60)
        return max(1, min(self.NOW_AUTO_MAX_MINUTES, minutes))

    def start_user_now(self, cid: str, minutes: Optional[int] = None, *,
                       fixed_end: bool = False, hand_back: bool = True) -> int:
        """(#1381 S11, #1430) THE one way a user's own Now starts: the plan
        override "force", marked as the user's (it lifts a standing Off or a
        pause until it ends). The mode select, ``set_option`` with
        ``charge_mode: now`` and the voice intents all call this, so the same
        word ends the same way on every route. ``minutes`` None = the
        automatic end (``now_minutes_for``); a number is a time the user
        chose. Returns the minutes used."""
        # (#1424) A timed Now on a charger that holds the untimed Now
        # ("until full", the stored ``always_max``) would never end: the
        # strategy stays after the timer. Hand the strategy back first.
        if hand_back:
            SEMCoordinator.leave_untimed_now(self, cid)
        used = self.now_minutes_for(cid) if minutes is None else int(minutes)
        self.set_plan_override(cid, "force", used, user_now=True,
                               fixed_end=fixed_end)
        return used

    def leave_untimed_now(self, cid: str) -> bool:
        """(#1424) End the untimed Now ("until full", stored ``always_max``)
        by storing Sun + tariff, with this charger's own battery-help
        switch. Anything else stored is left alone. True when it changed."""
        from ..consts.ev_charge_modes import battery_help_of, strategy_for
        conf = getattr(self, "config", None)
        cfg = next((c for c in ((conf.get("ev_chargers") if isinstance(conf, dict) else None) or [])
                    if isinstance(c, dict) and str(c.get("id")) == str(cid)), None)
        entry = getattr(self, "config_entry", None)
        if not cfg or entry is None or str(cfg.get("charge_mode") or "") != "always_max":
            return False
        from .. import persist_per_charger_option
        persist_per_charger_option(
            self.hass, entry, self, cid, "charge_mode",
            strategy_for("sun_tariff", battery_help_of(cfg)))
        _LOGGER.info("Charger %s: left the untimed Now for a timed one", cid)
        return True

    def _now_follow_car(self, cid: str, car_absent: Optional[bool]) -> None:
        """(#1381 D22/D30) A charger force waits for its car, then ends when
        the car leaves (``plan_override.end_now_on_unplug``)."""
        from . import plan_override as _po
        new = _po.end_now_on_unplug(
            self._plan_overrides, cid, car_absent, dt_util.utcnow())
        if new is self._plan_overrides:
            return
        self._plan_overrides = new
        if self._storage is not None:
            self._storage.set_plan_overrides(_po.serialize(self._plan_overrides))
        _LOGGER.info("Plan override %s: %s", cid,
                     "started — the car is in" if cid in new else "ended — the car left")

    def clear_plan_override(self, device_id: str) -> None:
        """End ``device_id``'s override now, if one is set."""
        from . import plan_override as _po
        self._plan_overrides = _po.clear_override(self._plan_overrides, device_id)
        if self._storage is not None:
            self._storage.set_plan_overrides(_po.serialize(self._plan_overrides))
        _LOGGER.info("Plan override cleared: %s", device_id)

    def _tick_battery_boost(self, power: PowerReadings) -> None:
        """(#1025) Once per cycle: end the boost when its car unplugs, its
        charger's mode changes, the pack reaches the floor or the permission
        goes off. An unknown plug or an unread SOC ends nothing."""
        self._boost_power_seen = power
        boost = getattr(self, "_battery_boost", None)
        if boost is None:
            return
        from .battery_boost import boost_end_reason
        from .build_view import _battery_boost_allowed
        cfg = self._charger_cfg_by_id(boost.charger_id)
        if cfg is None:
            self.stop_battery_boost("charger removed")
            return
        soc = (getattr(power, "battery_soc", None)
               if getattr(power, "battery_soc_known", True) else None)
        reason = boost_end_reason(
            boost,
            connected=self._plan_ev_connected(boost.charger_id, cfg, power),
            mode=self._effective_charge_mode_for(cfg),
            soc=soc,
            may_assist=_battery_boost_allowed(self.config, cfg))
        if reason:
            self.stop_battery_boost(reason)

    def battery_boost_status(self, power: Any = None) -> Optional[Dict[str, Any]]:
        """(#1025) For the card: the running boost and what it may still
        give, or how the last one ended."""
        from .battery_boost import boost_remaining_kwh
        boost = getattr(self, "_battery_boost", None)
        if boost is None:
            ended = getattr(self, "_battery_boost_ended", None)
            return {"active": False, "last_end": ended} if ended else None
        soc = getattr(power, "battery_soc", None) if power is not None else None
        try:
            cap = float(self.battery_capacity_kwh or 0.0)
        except Exception:  # noqa: BLE001 — no capacity, nothing to show
            cap = 0.0
        return {
            "active": True, "charger_id": boost.charger_id,
            "floor_soc": boost.floor_soc, "started": boost.started.isoformat(),
            "start_soc": boost.start_soc, "soc": soc,
            "remaining_kwh": round(boost_remaining_kwh(soc, boost.floor_soc, cap), 2),
        }

    def _battery_boost_preview(self) -> Dict[str, Any]:
        """(#1025) The default floor (D4) and the capacity, for the card's
        "about N kWh for the car" before a boost starts."""
        from .battery_boost import DEFAULT_FLOOR_KEY, DEFAULT_FLOOR_SOC
        floor = self.config.get(DEFAULT_FLOOR_KEY)
        try:
            floor = float(DEFAULT_FLOOR_SOC if floor is None else floor)
        except (TypeError, ValueError):
            floor = DEFAULT_FLOOR_SOC
        try:
            cap = float(self.battery_capacity_kwh or 0.0)
        except Exception:  # noqa: BLE001 — no capacity, nothing to show
            cap = 0.0
        return {"default_floor": floor, "capacity_kwh": round(cap, 2)}

    #: how often a charger's calendar is read again when nothing changed.
    _CALENDAR_DEPARTURE_REFRESH_S = 900

    def _calendar_departure_for(self, cid: str) -> Optional[datetime]:
        """(#1087) The cached next-event start for this charger's
        departure calendar, or ``None``. Pure read — ``departure_for``
        itself stays sync/hass-free; this is what feeds it. Defensive:
        a bare test-double coordinator built without ``__init__`` has
        no cache at all, which must read as "no calendar", not crash."""
        return (getattr(self, "_ev_calendar_next", None) or {}).get(cid)

    async def _async_refresh_calendar_departures(self) -> None:
        """(#1087) Each charger with ``departure_calendar_entity`` set:
        the calendar's own next event, read via ``calendar.get_events``
        and cached — throttled per charger, same hook/shape as
        ``tariff/calendar_provider.py``'s ``async_refresh_service_prices``.
        A charger with nothing configured, or a calendar read that fails,
        simply has no cached value — ``departure_for`` then falls back to
        the weekday table exactly as if no calendar existed."""
        chargers = self.config.get("ev_chargers") or []
        if not chargers:
            return
        services = getattr(self.hass, "services", None)
        if services is None or not services.has_service("calendar", "get_events"):
            return
        now = dt_util.now()
        for cfg in chargers:
            if not isinstance(cfg, dict):
                continue
            cid = str(cfg.get("id") or "")
            entity = str(cfg.get("departure_calendar_entity") or "").strip()
            if not cid:
                continue
            if not entity:
                self._ev_calendar_next.pop(cid, None)
                self._ev_calendar_summary.pop(cid, None)
                self._ev_calendar_read_at.pop(cid, None)
                continue
            last = self._ev_calendar_read_at.get(cid)
            if (last is not None
                    and (now - last).total_seconds() < self._CALENDAR_DEPARTURE_REFRESH_S):
                continue
            try:
                resp = await services.async_call(
                    "calendar", "get_events",
                    {"entity_id": entity,
                     "start_date_time": now,
                     "end_date_time": now + timedelta(days=14)},
                    blocking=True, return_response=True,
                )
            except Exception as err:  # noqa: BLE001 — an unreadable calendar is no calendar
                _LOGGER.debug("calendar departure: cannot read %s: %s", entity, err)
                continue
            self._ev_calendar_read_at[cid] = now
            events = ((resp or {}).get(entity) or {}).get("events") or []
            rows = []
            for event in events:
                if not isinstance(event, dict):
                    continue
                raw = event.get("start")
                if not isinstance(raw, str):
                    continue
                # (#1087) an all-day event's "start" is a bare DATE
                # ("2026-10-30", from HA's own CalendarEvent.start_date
                # path) — no "T" means no time, and it cannot name a
                # departure HOUR, so it is skipped rather than guessed
                # at (#925). ``parse_datetime`` on its own would accept
                # a bare date as midnight, which is not a real deadline.
                if "T" not in raw:
                    continue
                parsed = dt_util.parse_datetime(raw)
                if parsed is None:
                    continue
                if parsed.tzinfo is None:
                    parsed = dt_util.as_local(parsed)
                if parsed > now:
                    rows.append((parsed, str(event.get("summary") or "")))
            if rows:
                next_start, next_summary = min(rows, key=lambda r: r[0])
                self._ev_calendar_next[cid] = next_start
                self._ev_calendar_summary[cid] = next_summary
            else:
                self._ev_calendar_next[cid] = None
                self._ev_calendar_summary.pop(cid, None)

    def _departure_view(self, cid: str, charger_cfg: dict[str, Any]) -> Dict[str, Any]:
        """(#1023) One charger's departure, as the EV card shows it: the
        default time, each weekday's own, the departure tonight is planned
        for, the two plan knobs, the stamped top-up (when the plan covers
        the car) and whether the battery may be boosted into it (D5)."""
        from .build_view import _battery_boost_allowed
        cfg = charger_cfg or {}
        now = dt_util.now()
        late_min = late_charge_s(cfg) // 60
        late = None
        if late_min:
            kwh = cost = 0.0
            spans = []
            for b in self._ev_blocks_for(cid, now) or []:
                if not b.get("late"):
                    continue
                bs = dt_util.parse_datetime(str(b.get("start")))
                be = dt_util.parse_datetime(str(b.get("end")))
                if bs is None or be is None:
                    continue
                try:
                    e = float(b["power_w"]) / 1000.0 * max(
                        0.0, (be - bs).total_seconds() / 3600.0)
                    price = float(b.get("price") or 0.0)
                except (KeyError, TypeError, ValueError):
                    continue
                spans.append((bs, be))
                kwh += e
                cost += e * price
            if spans:
                late = {"start": min(s for s, _ in spans).isoformat(),
                        "end": max(e for _, e in spans).isoformat(),
                        "kwh": round(kwh, 2), "cost": round(cost, 2)}
        _cal_next = _calendar_next_for(self, cid)
        return {
            "default": departure_hhmm(cfg, self.config),
            "by_weekday": weekday_departures(cfg),
            "next": departure_for(cfg, now, self.config,
                                  calendar_next=_cal_next).isoformat(),
            # (#1087) the calendar event itself, when it's what "next"
            # came from — the card names the event, not just the time.
            "from_calendar": bool(_cal_next and _cal_next > now),
            "calendar_summary": (self._ev_calendar_summary.get(cid, "")
                                 if _cal_next and _cal_next > now else ""),
            "one_block": bool(cfg.get("ev_plan_one_block", False)),
            "late_min": late_min,
            "late": late,
            "boost_allowed": _battery_boost_allowed(self.config, cfg),
        }

    async def _phase_guard_loads(self, power: PowerReadings) -> None:
        """(#1048 C2) A phase over its limit sheds loads, not only chargers.

        Runs after the chargers were filtered, so the guard has had its first
        answer — stopping the car. A phase still over after that (or over
        with no car drawing) asks load management for its loads; the surplus
        controller gets the holds for the loads it owns. While the guard's
        latch stands nothing taken comes back. A guard that is off releases
        whatever it held."""
        from ..features.phase_shed import EV_DRAWING_W, single_phase_supply
        from .active_phase_guard import ActivePhaseGuard
        lm = getattr(self, "_load_manager", None)
        enforcer = getattr(self, "_active_phase_guard", None)
        verdict: Dict[str, Any] = {}
        try:
            if (self.config.get("phase_guard_enabled", False)
                    and isinstance(enforcer, ActivePhaseGuard)):
                snap = getattr(self, "_phase_guard_snapshot", None)
                request = enforcer.phase_shed_request(
                    ev_drawing=float(getattr(power, "ev_power", 0.0) or 0.0)
                    > EV_DRAWING_W)
                if lm is not None:
                    lm._observer_mode = self._observer_mode
                    verdict = await lm.process_phase_guard(
                        request, may_restore=enforcer.loads_may_return,
                        latched=enforcer.latched_phases,
                        single_phase=single_phase_supply(
                            snap if isinstance(snap, dict) else {}))
                elif request:
                    # nothing to shed with: say so where the guard is read
                    verdict = {"over": request, "path": "load_management_off"}
                if isinstance(snap, dict) and verdict:
                    snap["loads"] = {
                        k: verdict[k]
                        for k in ("over", "thrown", "latched", "shed", "path")
                        if k in verdict}
            elif lm is not None:
                # (#1335) the guard off still restores what it held: the
                # load manager is told about observer mode on this branch too
                lm._observer_mode = self._observer_mode
                verdict = await lm.process_phase_guard({}, may_restore=True)
        except Exception:  # noqa: BLE001 — never costs a cycle; logged
            _LOGGER.warning("Phase guard load shed failed", exc_info=True)
            verdict = {}
        self._apply_phase_holds(verdict)

    def _apply_phase_holds(self, verdict: Optional[Dict[str, Any]]) -> None:
        """(#1048) Hand the cycle's holds to the loads the surplus
        controller owns: ``hold`` blocks a start, ``shed`` also backs it off.
        Every other load is free — a hold is never left behind."""
        hold = (verdict or {}).get("hold") or {}
        shed = (verdict or {}).get("shed") or {}
        sc = getattr(self, "_surplus_controller", None)
        for did, dev in (getattr(sc, "_devices", None) or {}).items():
            dev._phase_hold = hold.get(did)
            dev._phase_shed = did in shed

    def _plan_ev_connected(self, cid: str, charger_cfg: dict[str, Any], power: PowerReadings | None) -> bool | None:
        """(#638) THE plan layer's answer to "is this car connected?".

        Tri-state, same contract as ``plan_connectivity``: True / False /
        ``None`` (nothing to ask). One accessor, so the demand collector and
        the demand signature cannot answer differently — an AST ratchet
        pins it as the only caller of ``plan_connectivity`` here.

        The NO needs no second-guessing at this layer: ``power`` arrives
        already CONFIRMED (``_confirm_ev_connection``, step 1 of the cycle),
        so a UDP-polled charger's missed poll never reaches the planner as
        an unplug. Before that filter existed, one blip restamped the night
        with the EV dropped and the blip clearing restamped it back — two
        restamps and a window where the plan said "no car tonight", against
        #638's ≤1 stop/start per device.
        """
        from .ev_availability import plan_connectivity
        return plan_connectivity(cid, charger_cfg, self.config, power)

    def _plan_car_left_out(self, cid: str, power: PowerReadings | None) -> str | None:
        """(#756, #1611) THE plan layer's answer to "does this car sit the
        night out, and why?".

        ``"car_full"`` / ``"car_declined"`` (skip the demand, with the word
        the card shows) or ``None`` (nothing to ask → plan it). One
        accessor, so the demand collector, the demand signature and the
        provisional asks cannot answer differently — answering differently
        is exactly what flipped the night on N2: the signature restamped
        because the car had "filled up", and the collector then built the
        new plan without it. It was ``_plan_car_full`` and answered a bare
        yes for a refused start too; the card then said "car is already
        full" on a car that had never charged (#1611).

        Two readings, one question: the taper detector's anchor and THIS
        charger's draw (``_charger_power_w``, the canonical per-charger
        read) against the charger's own handshake threshold.

        (#939) Not asked at all for a SOC-target charger. Its night need is
        already car-derived — ``target −`` the car's own reading, or, while
        the sensor is dark, the anchored virtual SOC the anchor itself pins
        (``_resolve_charger_soc``) — and a car at its target is skipped
        there (``kwh <= 0.05``). So the anchor adds nothing but a chance to
        disagree, and when it did the layers fought: live, a false taper
        anchor said "full" over a Tesla reading 71 %, the plan dropped the
        car, the reactive layer started it for the deadline, the draw
        un-fulled it (the N2 meter rule), the plan covered it again and
        stopped it outside the window — 60 s on, 20 s off, all evening.
        Keyed on the target TYPE, not on whether the sensor reads this
        cycle: a gate that changed hands with sensor availability would
        restamp the night on every blink. A kWh target — the calendar
        counter #756 was built for — still asks the anchor.
        """
        from .ev_availability import plan_car_left_out_why
        from ..consts.ev_charge_modes import charger_target_type
        try:
            config = getattr(self, "config", None) or {}
            cfg = next((c for c in (config.get("ev_chargers") or [])
                        if isinstance(c, dict)
                        and str(c.get("id") or "") == str(cid)), None) or {}
            if charger_target_type(config, cfg) == "soc":
                return None
        except Exception:  # noqa: BLE001 — unevaluable: the anchor answers, as before
            pass
        detector = (getattr(self, "_ev_taper_detectors", None) or {}).get(cid)
        if detector is None:
            return None
        drawing_w = None
        if power is not None:
            try:
                drawing_w = self._charger_power_w(cid, power)
            except Exception:  # noqa: BLE001 — no meter opinion, use the anchor
                drawing_w = None
        adapter = (getattr(self, "_charger_adapters", None) or {}).get(cid)
        handshake_w = float(getattr(adapter, "handshake_power_w", 500.0) or 500.0)
        return plan_car_left_out_why(detector, drawing_w=drawing_w,
                                     handshake_w=handshake_w)

    def _refresh_shed_signal(self) -> ShedSignal:
        """(#1021) Read the operator's relay and hand it to the load walk.

        Inert (no write anywhere) without a configured entity."""
        from .shed_signal import INERT, read_shed_signal
        entity = (self.config or {}).get(CONF_SHED_SIGNAL_ENTITY)
        if entity:
            sig = read_shed_signal(
                entity,
                (self.config or {}).get(CONF_SHED_SIGNAL_LIMIT,
                                        DEFAULT_SHED_SIGNAL_LIMIT),
                self.hass.states.get)
        else:
            sig = INERT
        # since when — the banner says it; cleared the moment it lifts
        if sig.active and not getattr(getattr(self, "_shed_signal", None),
                                      "active", False):
            self._shed_signal_since = dt_util.now().isoformat()
        elif not sig.active:
            self._shed_signal_since = None
        self._shed_signal = sig
        ctl = getattr(self, "_surplus_controller", None)
        if ctl is not None:
            ctl.shed_signal = sig
        # (#1021) Germany: the load manager defends the operator's limit
        # while the relay is on. Handed over every cycle, never saved.
        lm = getattr(self, "_load_manager", None)
        if lm is not None and hasattr(lm, "set_operator_cap"):
            lm.set_operator_cap(sig.cap_kw if sig.active else None)
        return sig

    def _shed_signal_payload(self) -> dict[str, Any]:
        """(#1021) The relay for the cards and diagnostics."""
        sig = getattr(self, "_shed_signal", None)
        ctl = getattr(self, "_surplus_controller", None)
        locked = []
        try:
            locked = sorted(
                str(d.device_id) for d in (
                    ctl.get_devices_sorted() if ctl is not None else [])
                if getattr(d, "locked_by_operator", False) is True)
        except Exception:  # noqa: BLE001 — a roster read never breaks a cycle
            locked = []
        return {
            "shed_signal_entity": getattr(sig, "source", None),
            "shed_signal_state": getattr(sig, "state", "none"),
            "shed_signal_active": bool(getattr(sig, "active", False)),
            "shed_signal_cap_kw": getattr(sig, "cap_kw", None),
            "shed_signal_since": getattr(self, "_shed_signal_since", None),
            "shed_signal_locked": locked,
        }

    #: (#1088) how often the crawler looks again for a CO2 source when it
    #: found none (a sensor added later is picked up without a restart)
    _GRID_CO2_RESCAN_S = 600

    def _grid_co2_reading(self) -> Optional[float]:
        """(#1088) The grid's CO2 intensity now, in kg/kWh, or None.

        The user's pick (``grid_co2_entity``) wins; otherwise the crawler's
        first sensor whose UNIT says CO2 per energy. None — unset, not
        found, unavailable or implausible — means the fixed Swiss average
        stays in force for this cycle. Publishes what it used for the
        sensor attributes and diagnostics (never the entity id)."""
        from ..hardware_detection import find_grid_co2_sensors, read_co2_intensity_kg
        picked = (self.config or {}).get(CONF_GRID_CO2_ENTITY) or None
        source = "configured" if picked else None
        eid = picked
        if not eid:
            now = time.monotonic()
            cached = getattr(self, "_grid_co2_found", None)
            if cached is None or (not cached and now - getattr(
                    self, "_grid_co2_scanned_at", 0.0) > self._GRID_CO2_RESCAN_S):
                cached = find_grid_co2_sensors(self.hass)
                self._grid_co2_found = cached
                self._grid_co2_scanned_at = now
            if cached:
                eid = cached[0]["entity_id"]
                source = "detected"
        kg = None
        has_forecast = False
        forecast_attribute = None
        if eid:
            st = self.hass.states.get(eid)
            if st is None and source == "detected":
                # the found sensor is gone (integration removed): look again
                # on the next rescan instead of holding a dead id forever
                self._grid_co2_found = []
                self._grid_co2_scanned_at = time.monotonic()
            kg = read_co2_intensity_kg(st)
            if st is not None:
                from ..hardware_detection import series_attribute
                forecast_attribute = series_attribute(getattr(st, "attributes", {}) or {})
                has_forecast = forecast_attribute is not None
        self._grid_co2_status = {
            "source": source or "none",
            "kg_per_kwh": None if kg is None else round(kg, 4),
            "fallback": kg is None,
            "has_forecast": has_forecast,
        }
        # (#1085 Part A) NOT on _grid_co2_status — that dict is published to
        # diagnostics/sensor attributes and the entity id is deliberately
        # never in it (test_the_status_never_holds_an_entity_id). Kept on
        # the instance instead, for _maybe_refresh_co2_forecast only.
        self._grid_co2_eid = eid
        self._grid_co2_forecast_attr = forecast_attribute
        return kg

    #: (#1085 Part A) how often the forecast ROWS are re-parsed. The data
    #: already sits in the entity's attributes (no I/O, unlike the weather
    #: service call temperature forecast needs) — this only bounds the
    #: parse cost, not a network cost.
    _CO2_FORECAST_REFRESH_S = 1800

    def _maybe_refresh_co2_forecast(self) -> None:
        """(#1085 Part A) Re-parse the CO2 entity's own forecast attribute,
        at most every ``_CO2_FORECAST_REFRESH_S``. Synchronous: the data is
        already in the entity's state, read fresh by ``_grid_co2_reading``
        this same cycle — no service call, no background task."""
        now = time.monotonic()
        if now - getattr(self, "_co2_forecast_at", -1e9) < self._CO2_FORECAST_REFRESH_S:
            return
        self._co2_forecast_at = now
        eid = getattr(self, "_grid_co2_eid", None)
        attribute = getattr(self, "_grid_co2_forecast_attr", None)
        if not eid or not attribute:
            self._co2_forecast: list[Any]
            self._co2_forecast = []
            return
        st = self.hass.states.get(eid)
        if st is None:
            self._co2_forecast = []
            return
        from ..hardware_detection import (
            CO2_INTENSITY_MAX_KG, co2_unit_factor, parse_co2_forecast_rows,
        )
        attrs = getattr(st, "attributes", {}) or {}
        factor = co2_unit_factor(attrs.get("unit_of_measurement"))
        if factor is None:
            self._co2_forecast = []
            return
        out = []
        for start, raw in parse_co2_forecast_rows(attrs, attribute):
            kg = raw * factor
            if 0.0 <= kg <= CO2_INTENSITY_MAX_KG:
                out.append((start, kg))
        self._co2_forecast = out

    def _co2_at(self, when: datetime) -> Optional[float]:
        """(#1085 Part A) Grid CO2 intensity (kg/kWh) at ``when``: the live
        reading for the next 30 minutes, else the forecast row covering
        it — a row's span runs to the NEXT row's start (or one hour, for
        the last row), since CO2 forecasts carry no explicit cadence the
        way the weather service's hourly/daily split does. None beyond
        the forecast, exactly like ``_temperature_at``."""
        try:
            now = dt_util.now()
            if when <= now + timedelta(minutes=30):
                status = getattr(self, "_grid_co2_status", None) or {}
                return status.get("kg_per_kwh")
            rows = getattr(self, "_co2_forecast", None) or []
            for i, (start, kg) in enumerate(rows):
                end = (rows[i + 1][0] if i + 1 < len(rows)
                       else start + timedelta(hours=1))
                if start <= when < end:
                    return cast("Optional[float]", kg)
            return None
        except Exception:  # noqa: BLE001
            return None

    def _intraday_forecast_on(self) -> bool:
        """(#1068) The soak flag: the day follows measured yield."""
        return intraday_forecast_on(self)

    def _plan_day_remaining_kwh(self) -> float:
        """(#1068) See :func:`plan_day_remaining_kwh`."""
        return plan_day_remaining_kwh(self)

    def _energy_plan_load_windows(self, devices: Any) -> dict[str, Any]:
        """(#638 G4) Per-device window verdicts for this cycle's surplus
        update: device_id → True/False for loads the plan covers; devices
        the plan has no say over are simply absent. Empty dict when
        actuation is off or nothing is stamped — the controller then
        behaves exactly as before G4."""
        windows: dict[str, Any] = {}
        if not getattr(self, "_energy_plan_actuation", False):
            return windows
        if not isinstance(getattr(self, "_energy_plan_shadow", None), dict):
            return windows
        from .energy_plan_actuation import merge_load_gates
        now = dt_util.now()
        for dev in devices:
            try:
                did = dev.device_id
                # (#638 C5) A device can carry TWO demands — its runtime
                # deficit (load:) and its comfort banking ask (comfort:).
                # The collector used to ask only load:, so a comfort block
                # could never reach its device. merge_load_gates carries
                # the rules; absence == no say, exactly as before.
                deficit_h = (max(0.0, float(getattr(dev, "daily_min_runtime_sec", 0) or 0)
                                 - float(getattr(dev, "_daily_runtime_accumulated_sec", 0) or 0))
                             / 3600.0)
                deficit_kwh = (deficit_h
                               * float(getattr(dev, "rated_power", 0.0) or 0.0) / 1000.0)
                verdict = merge_load_gates(
                    self._energy_plan_gate(f"load:{did}", now),
                    self._energy_plan_gate(f"comfort:{did}", now),
                    deficit_kwh=deficit_kwh, deficit_h=deficit_h)
                if verdict is not None:
                    windows[did] = verdict
            except Exception:  # noqa: BLE001 — one odd device won't gate the rest
                continue
        return windows

    def _record_demand_outcomes(self, now: datetime, power: PowerReadings, power_flows: PowerFlows | None = None,
                                book_power: PowerReadings | None = None) -> None:
        """(#755 pillar 1) Write down what each planned demand actually DID.

        The plan has always recorded two of the three numbers that matter —
        what a demand ASKED for and what the packer PROMISED it. The third was
        never written, so "fits" was a claim nobody checked, the morning report
        had nothing to compare, and a learning layer would have nothing to
        read.

        Called once per cycle after the decisions are taken. The night is keyed
        on ``_shadow_plan_date`` (the stamped energy day), NOT on the plan's
        ``computed_at``: a re-stamp because the ask changed is the SAME night
        and must keep the record it has accumulated so far.

        Every sample carries whether it was MEASURED (see ``demand_outcome``'s
        draw helpers). Nothing downstream re-decides that question.

        (#1185) The night's solar and export come from ``book_power``, the
        readings the daily rows book (a dark input's held watts), with the
        flows built from them. The demands' draws keep ``power``.
        """
        from .demand_outcome import (
            DemandOutcomeRecorder, battery_draw, device_draw, ev_draw,
        )
        rec = getattr(self, "_demand_outcomes", None)
        if rec is None:
            rec = self._demand_outcomes = DemandOutcomeRecorder()

        plan = getattr(self, "_energy_plan_shadow", None)
        night = getattr(self, "_shadow_plan_date", None)
        if not isinstance(plan, dict) or night is None:
            # The stamp cleared: the night is over, not paused. Seal it so a
            # later night can never append to yesterday's record.
            if rec.open_records():
                self._seal_demand_outcomes()
            return

        key = str(night)
        if rec.night != key:
            # (#755 pillar 2) The plan's own claim about the night travels
            # WITH the night, so the morning compares the claim that was
            # actually made — a re-stamp restates it and the comparison
            # follows rather than being judged against a superseded one.
            _sc = plan.get("self_consumption") or {}
            rec.open_night(key, plan.get("demands") or [],
                           predicted_share=_sc.get("share"))

        # The meter side of the same question, integrated over the SAME
        # window under the same gap guard — never a calendar-day sensor.
        try:
            # ``grid_export_power`` is the canonical derived split
            # (calculate_derived); re-deriving max(0, grid_power) here
            # would open a second sign path — the exact mistake #129
            # and the #588 sign work were about.
            totals = power if book_power is None else book_power
            export_w = float(getattr(totals, "grid_export_power", 0.0) or 0.0)
            rec.observe_totals(
                now,
                solar_w=float(getattr(totals, "solar_power", 0.0) or 0.0),
                # (#1191) solar's export: the plan's share is of solar, and a
                # battery sale in the window was never part of it
                export_w=solar_export(export_w, battery_export_part(
                    export_w, getattr(power_flows, "battery_to_grid", 0.0))))
        except Exception:  # noqa: BLE001
            pass

        devices = {}
        try:
            for d in self._surplus_controller.get_devices_sorted():
                devices[getattr(d, "device_id", None)] = d
        except Exception:  # noqa: BLE001 — a bad device list costs no record
            pass
        charger_count = len(getattr(self, "_ev_devices", None) or {}) or 1

        for record in rec.open_records():
            did = record.demand_id
            try:
                gate = self._energy_plan_gate(did, now)
                if did.startswith("ev:"):
                    cid = did[3:]
                    _dev = (getattr(self, "_ev_devices", None) or {}).get(cid)
                    draw: Draw | tuple[float, bool]
                    draw = ev_draw(
                        cid, power, charger_count,
                        # The canonical per-charger read (#643) — never a
                        # second path to the same number.
                        charger_w=self._charger_power_w(cid, power, _dev),
                        has_own_sensor=bool(
                            getattr(_dev, "power_entity_id", None)))
                elif did == "battery":
                    draw = battery_draw(power)
                else:
                    dev = devices.get(did.split(":", 1)[-1])
                    # A device can leave the list mid-night (reload, removal).
                    # Recording 0 kWh as fact would teach "it never ran".
                    draw = device_draw(dev) if dev is not None else (0.0, False)
                rec.observe(now, did, power_w=draw[0], measured=draw[1],
                            in_block=bool(gate.in_block),
                            covered=bool(gate.covered))
            except Exception:  # noqa: BLE001 — one odd demand won't cost the rest
                continue

        self._persist_demand_outcomes()

    def _seal_demand_outcomes(self) -> None:
        """Close the open night into history and persist it."""
        rec = getattr(self, "_demand_outcomes", None)
        if rec is None:
            return
        closed = rec.close_night()
        for r in closed:
            _LOGGER.info(
                "#755 outcome: %s asked %.2f, planned %.2f, took %.2f kWh "
                "(%.2f in-block)%s",
                r.demand_id, r.asked_kwh, r.planned_kwh, r.actual_kwh,
                r.in_block_kwh, "" if r.measured else " [estimated]")
        # (#772) The morning's comfort verdict: for every comfort demand the
        # night carried, the zone's running in/out-of-block ratio. This is
        # the feedback #705 Ph3 banks blind without — a pre-cool that ran
        # the AC in the block AND again at 17:00 shows up here as a low
        # banked share, where the per-night in_block_kwh above cannot see
        # it. Month figures, so one line answers the rolling question.
        calc = getattr(self, "_energy_calculator", None)
        if calc is not None and closed:
            try:
                _mday = self.time_manager.get_current_meter_day_sunrise_based()
                for r in closed:
                    demand_id = str(r.demand_id)
                    if not demand_id.startswith("comfort:"):
                        continue
                    did = demand_id.split(":", 1)[1]
                    split = calc.get_comfort_split(did, _mday)
                    in_m = split["in_block_month_kwh"]
                    out_m = split["out_block_month_kwh"]
                    total = in_m + out_m
                    if total <= 0:
                        continue
                    _LOGGER.info(
                        "#772 comfort: %s banked %.2f kWh in-block vs %.2f "
                        "outside this month (%d%% banked)",
                        did, in_m, out_m, round(100.0 * in_m / total),
                    )
            except Exception:  # noqa: BLE001 — a verdict never costs a seal
                _LOGGER.debug("#772 comfort ratio skipped", exc_info=True)
        self._persist_demand_outcomes()
        self._refresh_demand_review()

    def _refresh_demand_review(self) -> None:
        """(#755 pillar 4) Recompute the user-facing verdict.

        Only when a night CLOSES (and once at boot, from the restored
        record): the inputs cannot change in between, while the plan sensor
        this rides on is read every cycle. (#1599) The battery's row is the
        one exception: its open day changes when the pack fills or clips,
        and ``_record_battery_night`` calls this then.
        """
        from .demand_review import review_night
        rec = getattr(self, "_demand_outcomes", None)
        if rec is None:
            self._demand_review = None
            return
        try:
            self._demand_review = review_night(
                rec.history(), rec.night_summaries())
            # (#800 commit 2) The battery's sentence rides the same
            # verdict — last sealed night, same restraint rules.
            try:
                from .demand_review import review_battery_night
                tr = getattr(self, "_battery_night", None)
                # The OPEN record once its night half is done — a record
                # seals only at the NEXT night, and a morning verdict has
                # to be readable in the morning. Falls back to the last
                # sealed one (overnight, before the new night opens).
                rec = tr.current_record() if tr is not None else None
                if rec is None:
                    sealed = tr.sealed() if tr is not None else []
                    rec = sealed[-1] if sealed else None
                if rec is not None and isinstance(self._demand_review, dict):
                    batt = review_battery_night(rec)
                    if batt is not None:
                        self._demand_review["battery"] = batt
            except Exception:  # noqa: BLE001 — a verdict never costs a cycle
                pass
        except Exception:  # noqa: BLE001 — a verdict never costs a cycle
            _LOGGER.debug("demand review skipped", exc_info=True)
            self._demand_review = None

    async def _record_battery_night(self, power: PowerReadings, power_flows: PowerFlows,
                                    energy: EnergyTotals | None = None) -> None:
        """(#800) One tick of the battery-night recorder.

        Flow-attributed on purpose: a SOC delta would conflate the house
        drain with EV assist and export — the exact series separation the
        #778 budget needs. Night boundary = ``time_manager.is_night_mode``,
        the same clock the planner's night uses.
        """
        import time as _time

        from .battery_night import BatteryNightTracker, Sample

        # (#1063) No battery SEM can see, no battery night. With none every
        # flow reads 0 and the SOC its 0.0 default, so the nights sealed as
        # trainable and the plan card's review said "drained 0.0 kWh
        # overnight — the promised refill never came" about a battery that
        # does not exist. Round 2: UNKNOWN with nothing read is the same home.
        # (#1601) worked out again below, after the tick; a cycle that ends
        # before it reads room to 100 %, never an old level
        self._sun_top = None
        if battery_unseen(self):
            return
        tr = getattr(self, "_battery_night", None)
        # (#1599) Built in this call: the boot's review ran before the tracker
        # existed, so it has no battery row yet. Refresh once it is restored.
        built = tr is None
        if tr is None:
            tr = self._battery_night = BatteryNightTracker(
                # (#1362) the fleet's reserve: the packs' own when they have one
                reserve_soc=_fleet_reserve_or(self, float(
                    self.config.get("battery_reserve_soc", 20) or 20)),
                # (#800) The pack size, so a restart's sampling hole can be
                # bridged from the battery's own SOC instead of writing the
                # interval off. Users restart; a night must survive it.
                capacity_kwh=night_tracker_size(self),
            )
            store = getattr(self, "_storage", None)
            if store is not None:
                try:
                    tr.from_dict(store.get_battery_night_state())
                except Exception:  # noqa: BLE001
                    pass

        in_night = bool(self.time_manager.is_night_mode())
        if in_night and tr.phase == "idle":
            # ONE clock read answers both the record's date key and the
            # witness line (the #645 registry counts date() reads — two
            # would be two authorities for the same question).
            _opened_at = dt_util.now()
            tr.start(str(_opened_at.date()),
                     outdoor_temp_c=self._outdoor_temp_c())
            # Openings are witnessed like flips (#811 found a phantom
            # record whose birth nothing had logged — a night that opened
            # at 06:40, outside every window the sensors showed).
            try:
                _LOGGER.info(
                    "#800 night opened: date=%s at %s (window=%s-%s, "
                    "path=%s)",
                    _opened_at.date(),
                    _opened_at.strftime("%H:%M:%S"),
                    *self.time_manager.get_night_window(),
                    getattr(self.time_manager,
                            "_last_night_window_path", "?"),
                )
            except Exception:  # noqa: BLE001
                pass
        phase_before = tr.phase
        row_before = _open_day_battery_row(tr)
        # (#1518) asked when it is used: the size in force now, not the one
        # at the first night of this run
        tr.capacity_kwh = night_tracker_size(self)
        tr.tick(
            _time.time(), in_night,
            Sample(
                battery_to_home_w=float(
                    getattr(power_flows, "battery_to_home", 0.0) or 0.0),
                battery_to_ev_w=float(
                    getattr(power_flows, "battery_to_ev", 0.0) or 0.0),
                battery_to_grid_w=float(
                    getattr(power_flows, "battery_to_grid", 0.0) or 0.0),
                # (#778) The pack's own discharge POWER, so the recorder can
                # check its attributed flows against it per sample. Explicitly
                # NOT the daily energy counter: that resets at midnight while
                # a night does not, so comparing the two condemned ordinary
                # nights and silently starved the #778 learner.
                battery_discharge_w=(
                    max(0.0, -float(getattr(power, "battery_power", 0.0) or 0.0))
                    if getattr(power, "battery_power", None) is not None
                    else None),
                # (#1045) What goes back INTO the pack overnight. The SOC span
                # is net of it, so the capacity reader must be too.
                battery_charge_w=float(
                    getattr(power, "battery_charge_power", 0.0) or 0.0),
                grid_to_home_w=float(
                    getattr(power_flows, "grid_to_home", 0.0) or 0.0),
                home_w=float(
                    getattr(power, "home_consumption_power", 0.0) or 0.0),
                soc=getattr(power, "battery_soc", None),
                soc_available=not bool(
                    getattr(power, "battery_soc_unavailable", False)),  # DARK-SOC: record — marks the sample; nothing is written
                export_w=float(
                    getattr(power, "grid_export_power", 0.0) or 0.0),
                measured=not bool(
                    getattr(power, "battery_power_unavailable", False)),
                pack_moves_w=_pack_moves_w(power),
                # (#1600) each pack's level against its own end of charge;
                # asked of the class, and it never raises, so a stand-in
                # without it gives no pack at its level (99 %, as before)
                pack_levels=SEMCoordinator._night_pack_levels(self, power),
                # (#1601) a pack SEM forces shows no level of its own
                commanded=SEMCoordinator._battery_commanded(self),
            ),
        )
        # (#1601) …and the level up to which the packs still take sun, now
        # that this tick may have shown or dropped a level: the plan, the
        # hold for the dear hour and the refill budget read it (``_sun_top_of``)
        self._sun_top = SEMCoordinator._sun_top_pct(self, power, tr)
        if not in_night and tr.phase == "day" and tr.forecast_kwh is None:
            # The refill day's promise — dampened, first call wins. After
            # the tick, because the night→day flip happens inside it.
            try:
                fc = available_forecast(self)
                if fc is not None:
                    tr.set_forecast_kwh(
                        float(self._forecast_tracker.apply_dampening(
                            fc.forecast_today_kwh)),
                        # (#1599) the sun that can still reach the pack;
                        # asked of the class, and it never raises, so a
                        # stand-in without it still captures the forecast
                        refill_sun_kwh=SEMCoordinator._refill_sun_kwh(self, fc))
            except Exception:  # noqa: BLE001
                pass
        flipped = tr.phase != phase_before
        if flipped:
            # A flip is rare and load-bearing — log it WITH its inputs
            # (#762 transition-logging style). The first live nights showed
            # phase flips the window sensors could not explain; if that
            # ever recurs, this line is the witness: which branch of
            # is_night_mode fired, and what the window read as.
            try:
                _LOGGER.info(
                    "#800 phase flip %s -> %s (in_night=%s, window=%s-%s, "
                    "path=%s, sealed=%d)",
                    phase_before, tr.phase, in_night,
                    *self.time_manager.get_night_window(),
                    getattr(self.time_manager,
                            "_last_night_window_path", "?"),
                    len(tr.sealed()),
                )
            except Exception:  # noqa: BLE001
                pass
        # (#800 round 4) The verdict reads current_record()/sealed(), and
        # BOTH change at a phase flip — but the review otherwise refreshes
        # only at the demand ledger's seal (which runs BEFORE this tick in
        # the same sunrise update pass, while the tracker is still in night
        # phase) or at restart-restore. Without this, the morning battery
        # row shows the PREVIOUS night, all day. After the forecast capture,
        # so the flip's own verdict already knows the day's promise.
        # (#1599) …and when the open day's row changes: the pack filled or
        # clipped by day. Read at the flip only, the morning row stood until
        # the evening and "full again by" never showed while it was true.
        # And once after a restart, when the tracker is first restored.
        if flipped or built or _open_day_battery_row(tr) != row_before:
            try:
                self._refresh_demand_review()
            except Exception:  # noqa: BLE001 — a verdict never costs a cycle
                pass

        # Persist EVERY cycle, not only at seal: a restart mid-night would
        # otherwise drop the whole accumulated night, which is the silent
        # regression the store note warns about. The store is delayed-save,
        # so this costs a dict copy.
        store = getattr(self, "_storage", None)
        if store is not None:
            try:
                store.set_battery_night_state(tr.to_dict())
                # (#800 round 3) …and actually reach DISK, throttled. The
                # in-memory write above only survives a graceful stop; the
                # record exists to survive the other kind. Found live on
                # .175 mid-night: 35 min into the night, nothing on disk.
                await store.async_save_energy_throttled()
            except Exception:  # noqa: BLE001 — persist is best-effort
                pass

    def _outdoor_temp_c(self) -> float | None:
        """(#800) Covariate stamp for the battery night record — (#1082)
        now the one outdoor-temperature source, or None."""
        try:
            return SEMCoordinator._outdoor_temperature_or_none(self)
        except Exception:  # noqa: BLE001 — a stamp never costs a night
            return None

    def _persist_demand_outcomes(self) -> None:
        rec = getattr(self, "_demand_outcomes", None)
        store = getattr(self, "_storage", None)
        if rec is None or store is None:
            return
        try:
            store.set_demand_outcome_state(rec.get_state())
        except Exception:  # noqa: BLE001 — persist is best-effort
            pass

    def _restore_demand_outcomes(self, state: dict[str, Any]) -> None:
        """Re-seat the night's record after a restart (durable store)."""
        from .demand_outcome import DemandOutcomeRecorder
        rec = getattr(self, "_demand_outcomes", None)
        if rec is None:
            rec = self._demand_outcomes = DemandOutcomeRecorder()
        try:
            rec.restore_state(state or {})
        except Exception:  # noqa: BLE001 — a bad payload costs the record, not the cycle
            _LOGGER.debug("demand outcome restore skipped", exc_info=True)
        # A restart must not blank last night's verdict — it is read all day.
        self._refresh_demand_review()

    async def _send_notifications(
        self, charging_state: str, power: PowerReadings, energy: EnergyTotals, costs: CostData, performance: PerformanceMetrics,
        charging_context: ChargingContext, forecast_data: Any, discharge_limit: float | None,
        calculated_current: float, available_power: float,
    ) -> None:
        """Send state-change and event-based notifications (#29).

        Extracted from _async_update_data to reduce cyclomatic complexity.

        v1.6.9 multi-charger: when ``_effective_states_per_charger`` was
        populated by the per-charger loop, dispatch one
        ``notify_state_change`` per charger with its own ``charger_id``
        and flap-suppression key so a state change on charger A doesn't
        suppress one on charger B. Single-charger setups (empty dict)
        fall back to the fleet-level call — identical behaviour to
        v1.6.8.
        """
        from .decide import SUN_PAID_CODES as _SUN_PAID_CODES   # (#1612)

        def _clamp_state(text: str, limit: int = 255) -> str:
            """State values only — attributes are unlimited and keep the
            full reason."""
            t = str(text) if text is not None else None
            if t is None or len(t) <= limit:
                return t
            return t[: limit - 1] + "\u2026"

        common_data = {
            "battery_soc": power.battery_soc,
            "battery_soc_known": (bool(getattr(power, "battery_soc_known", True))
                                  # DARK-SOC: display — only the words of the charger text (#1288)
                                  and not getattr(power, "battery_soc_unavailable", False)),
            "calculated_current": calculated_current,
            "available_power": available_power,
            "daily_ev_energy": energy.daily_ev,
            # HA rejects any state longer than 255 chars OUTRIGHT — the
            # sensor falls back to "unknown" and homeassistant.core logs an
            # ERROR every cycle. The composed strategy (stability prefix +
            # mode reason + structural suffix) crossed that line live on
            # .175 the first time real hardware stacked all three. The STATE
            # is a display string, so clamp it; the FULL text rides
            # charging_strategy_reason, which becomes an attribute and has no
            # such limit. (#1399) This copy feeds the notifications only: the
            # sensor reads the SEMData copy, so the sensor clamps every text
            # state itself (``sensor._fit_state``).
            "charging_strategy": _clamp_state(
                charging_context.charging_strategy),
            "charging_strategy_reason": charging_context.charging_strategy_reason,
            "charging_strategy_reason_code": getattr(charging_context, "charging_strategy_reason_code", ""),
            # (#1612) the fleet notice: "Solar" only when the primary's own
            # reason says the sun pays (a charger's own notice sets its own)
            "sun_pays": str(getattr(charging_context,
                                    "charging_strategy_reason_code", "")
                            or "") in _SUN_PAID_CODES,
            "charging_strategy_reason_params": getattr(charging_context, "charging_strategy_reason_params", None) or {},
            "canonical_strategy": charging_context.canonical_strategy,
            "discharge_limit": discharge_limit,
            # (#631) the authoritative per-charger night remaining — what the
            # night decision actually consumed this cycle.
            "night_remaining_map": dict(
                getattr(self, "_night_target_per_charger_map", None) or {}),
        }
        per_charger_states = getattr(self, "_effective_states_per_charger", None) or {}
        if per_charger_states:
            # (#584) Don't push charging notifications for a charger with no car
            # connected. A charger with its own plug sensor uses its real state;
            # one without falls back to the fleet ``ev_connected`` on a
            # single-charger install (see below for a fleet) — so RienduPre's car-less "Laadpaal Links" stops firing a false
            # "solar charging started" whenever the OTHER charger has a car.
            # (#1150) In a fleet the fallback is the charger's own draw, not
            # the fleet flag: a sensor-less charger offered current while a
            # sibling charges has no car SEM can vouch for (#1153).
            from .ev_availability import charger_state
            # (#1404) Each charger's notice names its own decided amps and
            # watts. ``calculated_current`` is the fleet budget, sized from
            # the first charger's config: on a fleet it showed that
            # charger's amps on every charger.
            offers = getattr(self, "_offers_per_charger", None)
            if not isinstance(offers, dict):
                offers = {}
            for cid, (eff_state, name) in per_charger_states.items():
                if not charger_state(cid, power, self.config, "connected"):
                    continue
                offer = offers.get(cid)
                amps, watts, sun = (
                    (tuple(offer) + (False,))[:3]
                    if isinstance(offer, tuple) and len(offer) in (2, 3)
                    else (0, 0.0, False))
                await self._notification_manager.notify_state_change(
                    eff_state,
                    {**common_data, "calculated_current": amps,
                     "available_power": watts, "sun_pays": bool(sun)},
                    charger_id=cid, charger_name=name,
                )
        else:
            await self._notification_manager.notify_state_change(
                charging_state, common_data,
            )

        try:
            if power.battery_soc >= 99.5:
                await self._notification_manager.notify_battery_full(power.battery_soc)

            peak_pct = performance.current_vs_peak_percentage if hasattr(performance, 'current_vs_peak_percentage') else 0
            if peak_pct > 90:
                await self._notification_manager.notify_high_grid_import(power.grid_import_power, peak_pct)

            now = dt_util.now()
            if now.hour == 20 and now.minute < (self.config.get("update_interval", 30) // 60 + 1):
                await self._notification_manager.notify_daily_summary({
                    "daily_solar": energy.daily_solar,
                    "daily_home": energy.daily_home,
                    "autarky_rate": performance.autarky_rate,
                    "daily_savings": costs.daily_savings if hasattr(costs, 'daily_savings') else 0,
                    "daily_ev": energy.daily_ev,
                    "daily_net_cost": costs.daily_net_cost if hasattr(costs, 'daily_net_cost') else 0,
                    "forecast_tomorrow": forecast_data.forecast_tomorrow_kwh,
                })

            if (now.hour == 19
                    and forecast_data.forecast_tomorrow_kwh > 0
                    and forecast_data.forecast_tomorrow_kwh < 5):
                await self._notification_manager.notify_forecast_alert(
                    forecast_data.forecast_tomorrow_kwh
                )
            # EV Intelligence notifications — per-charger (#106, #193)
            per_charger_intel = self._build_per_charger_intelligence()
            chargers_cfg_by_id = {
                c["id"]: c for c in (self.config.get("ev_chargers") or [])
                if isinstance(c, dict) and "id" in c
            }
            for cid, intel in per_charger_intel.items():
                charger_name = self._ev_devices[cid].name if cid in self._ev_devices else cid
                charger_connected = self._last_ev_connected_per_charger.get(cid, False)
                # ``or 0`` covers both missing key AND None value — the
                # latter arises for chargers whose per-charger intel
                # builder hasn't populated the field yet (e.g. mock
                # chargers without a real upstream sensor). Without the
                # coercion the subsequent ``> 0`` comparison raised
                # ``TypeError`` every cycle (DEBUG log spam observed on
                # HA-TEST 2026-05-31 after the v1.6.14 deploy).
                mins_to_full = intel.get("minutes_to_full") or 0

                # Per-charger draw — gate nearly-full on THIS charger's
                # power, not the fleet flag. In a multi-charger fleet,
                # ``power.ev_charging`` is True whenever any charger is
                # drawing, which would fire nearly-full for an idle
                # charger that happens to have a stale ``minutes_to_full``
                # carry-over. ``ev_power_per_charger`` may be unpopulated
                # on single-charger installs — fall back to the fleet
                # flag in that case (still correct: one charger means
                # the fleet flag IS that charger's flag). #351 M6.
                per_charger_power = getattr(power, "ev_power_per_charger", None) or {}
                this_charger_drawing = (
                    (per_charger_power.get(cid) or 0) > 0
                    if per_charger_power
                    else bool(power.ev_charging)
                )

                # Nearly full: taper detector shows < 5 minutes remaining.
                # Pure informational — does NOT gate the charge command.
                # (#440: skip + recommended notifications removed — they
                # were gated on estimated_soc, which is no longer load-
                # bearing in any decision path.)
                if mins_to_full > 0 and mins_to_full < 5 and this_charger_drawing:
                    await self._notification_manager.notify_ev_nearly_full(
                        mins_to_full, charger_name=charger_name
                    )

                # #708 — estimate-stop / auto-resume announcements (#939:
                # one method, so the latch can be driven and pinned alone).
                await self._announce_estimate_stop(
                    cid, intel, chargers_cfg_by_id.get(cid) or {},
                    charger_name, charger_connected,
                )

        except (ValueError, TypeError) as e:
            _LOGGER.debug("Event notification failed: %s", e)
        except HomeAssistantError as e:
            _LOGGER.warning("Notification service call failed: %s", e)

    async def _announce_estimate_stop(
        self, cid: str, intel: dict[str, Any], cfg_708: dict[str, Any], charger_name: str,
        charger_connected: bool,
    ) -> None:
        """#708 — the estimate-stop / auto-resume announcements, ONE charger.

        The decision itself lives in ``_calculate_remaining_need`` (effective
        SOC = max(sensor, energy-accounted)); this only announces its two
        user-visible transitions: the estimate ends a charge the stale sensor
        would have kept running, and a fresh reading below target makes SEM
        resume. The latch lives on the per-charger detector (session-scoped,
        cleared on disconnect) and holds the BOUND it was set at (#939) —
        ``estimate_stop_step`` is the whole rule.
        """
        det_708 = self._ev_taper_detectors.get(cid)
        type_708 = (
            cfg_708.get("ev_target_type") or cfg_708.get("ev_target_mode")
            or self.config.get("ev_target_type")
            or self.config.get("ev_target_mode", "kwh")
        )
        ea_708 = intel.get("energy_accounted_soc")
        soc_708 = intel.get("vehicle_soc")
        if not (det_708 is not None and charger_connected
                and type_708 == "soc"
                and ea_708 is not None and soc_708 is not None):
            return
        # (#1127) the size the estimate itself was computed with
        cap_708 = det_708.capacity_kwh
        # (#708) same helper as the decision — see SITE 1.
        bounds_708 = [
            (b, self._resolve_target(cfg_708, "ev_target_soc", b, 80, 100))
            for b in ("min", "max")
        ]
        latched, event, tgt = estimate_stop_step(
            det_708._estimate_stop_bound, bounds_708, soc_708, ea_708, cap_708)
        det_708._estimate_stop_bound = latched
        if event == "stop":
            await self._notification_manager.notify_ev_estimate_stop(
                target_soc=cast(float, tgt), sensor_soc=soc_708,
                sensor_age_min=intel.get("vehicle_soc_age_min") or 0,
                charger_name=charger_name, flag_key=cid,
            )
        elif event == "resume":
            await self._notification_manager.notify_ev_estimate_resume(
                sensor_soc=soc_708, target_soc=cast(float, tgt),
                charger_name=charger_name, flag_key=cid,
            )
        elif event == "release":
            # The sensor caught up with the stop: nothing to say, but the
            # next estimate stop this session must be able to announce.
            self._notification_manager.release_ev_estimate_stop(
                charger_name=charger_name, flag_key=cid,
            )

    async def _retry_ev_device_with_backoff(self) -> None:
        """Retry EV device setup with exponential backoff (#27).

        Retries at increasing intervals: 10s, 20s, 40s, 80s, 160s, 320s.
        After max retries, creates a persistent notification so the user knows.
        """
        import time as _time

        # (#1054) With charger refs, "no charger" is the user's answer (they
        # removed it): never drive one they did not add. The crawler offers.
        from ..charger_refs import REFS_KEY
        _entry = getattr(self, "config_entry", None)
        if REFS_KEY in (getattr(_entry, "options", None) or {}):
            return

        if not hasattr(self, '_ev_retry_count'):
            self._ev_retry_count = 0
            self._ev_retry_next_at = 0.0

        now = _time.monotonic()
        if now < self._ev_retry_next_at:
            return  # Still in backoff period

        if self._ev_retry_count >= 10:
            return  # Give up after 10 retries

        self._ev_retry_count += 1
        backoff_seconds = min(320, 10 * (2 ** (self._ev_retry_count - 1)))
        self._ev_retry_next_at = now + backoff_seconds

        try:
            await self._retry_ev_device_setup()
            if self._ev_device or self._ev_devices:
                charger_count = len(self._ev_devices) if self._ev_devices else (1 if self._ev_device else 0)
                _LOGGER.info("EV device(s) discovered on retry %d (%d charger(s))", self._ev_retry_count, charger_count)
                self._ev_retry_count = 999  # Stop retrying
        except (HomeAssistantError, ValueError, AttributeError) as e:
            level = logging.WARNING if self._ev_retry_count >= 3 else logging.DEBUG
            _LOGGER.log(
                level,
                "EV device retry %d/10 failed (next in %ds): %s",
                self._ev_retry_count, backoff_seconds, e,
            )
            if self._ev_retry_count >= 10:
                _LOGGER.warning(
                    "EV charger not found after %d retries — EV control disabled. "
                    "Check that the KEBA integration is loaded.",
                    self._ev_retry_count,
                )

    def _configured_entity_ids(self) -> set[str]:
        """(#915) Every entity id this install already points SEM at.

        A proposal about one of them is not information — the Config card
        would be telling a working Huawei install about controls it is
        already driving.
        """
        out = set()
        try:
            for value in (self.config or {}).values():
                if isinstance(value, str) and "." in value and " " not in value:
                    out.add(value)
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            out |= {v for v in item.values()
                                    if isinstance(v, str) and "." in v
                                    and " " not in v}
                        elif isinstance(item, str) and "." in item:
                            out.add(item)
        except Exception:  # noqa: BLE001 — a filter never costs the report
            return set()
        # The RESOLVED reads too, from BOTH places they can live.
        #
        # ``sensor_reader.config`` is the legacy/manual surface — empty on an
        # install whose sources come from the Energy Dashboard. Those live on
        # the reader's dashboard config instead, and reading only the first
        # one told PROD's owner about `sensor.inverter_eingangsleistung` and
        # `sensor.power_meter_wirkleistung`: the two entities SEM reads every
        # ten seconds. A proposal about an entity already in use is noise, and
        # noise on this card is what the whole near-miss cleanup was for.
        try:
            cfg = getattr(self._sensor_reader, "config", None)
            for name in ("solar_power_sensor", "grid_power_sensor",
                         "battery_power_sensor", "battery_soc_sensor",
                         "ev_power_sensor"):
                val = getattr(cfg, name, None)
                if isinstance(val, str) and "." in val:
                    out.add(val)
            ed = getattr(self._sensor_reader, "_energy_dashboard_config", None)
            for name in ("solar_power", "grid_import_power", "grid_export_power",
                         "battery_power", "ev_power", "battery_soc"):
                val = getattr(ed, name, None)
                if isinstance(val, str) and "." in val:
                    out.add(val)
            for name in ("solar_power_list", "battery_power_list",
                         "grid_power_list"):
                for val in (getattr(ed, name, None) or []):
                    if isinstance(val, str) and "." in val:
                        out.add(val)
            # (#1171) a two-sensor battery is read on both of its sensors
            for pair in (getattr(ed, "battery_power_pairs", None) or []):
                for val in pair:
                    if isinstance(val, str) and "." in val:
                        out.add(val)
            # (#1189 review) …and the grid on its two sensors: the dashboard's
            # pair, or the pair SEM found itself and trusts. Left out, a DSMR
            # meter SEM already reads was offered as two "Use" buttons, and
            # one click on half the pair sets export to 0 W.
            grid_pair = [getattr(ed, "grid_power_from", None),
                         getattr(ed, "grid_power_to", None)]
            disc = getattr(self._sensor_reader, "_split_grid_discovery", None)
            proof = getattr(self._sensor_reader, "_split_grid_proof", None)
            if isinstance(disc, dict):
                held = (disc.get("import"), disc.get("export"))
                proven = (isinstance(proof, dict) and proof.get("verdict") is True
                          and tuple(proof.get("pair") or ()) == held)
                if proven or disc.get("confidence") in ("declared", "same-device"):
                    grid_pair += list(held)
            for val in grid_pair:
                if isinstance(val, str) and "." in val:
                    out.add(val)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _check_soc_zone_order(self) -> None:
        """(#870) Are the three battery SOC zones in ascending order?

        Since #870 all three are settable anywhere in 5..100 — the old
        minimums (buffer 50, auto-start 70) were enforcing the ordering by
        accident and made coppe218's 20/30/50 layout impossible. `soc_zone`
        sorts them so no zone is ever SKIPPED, but a user who wrote them
        out of order made a mistake and should hear about it.

        Asked every cycle, acted on only when the verdict CHANGES, and
        never before HA is running — the shape #919 taught: a question
        asked before the thing it asks about exists answers 'no' forever.
        """
        if not getattr(self.hass, "is_running", False):
            return
        from . import repair_issues as _ri_soc
        try:
            p = float(self.config.get("battery_priority_soc", 30) or 0)
            b = float(self.config.get("battery_buffer_soc", 70) or 0)
            a = float(self.config.get("battery_auto_start_soc", 90) or 0)
        except (TypeError, ValueError):
            return                      # unreadable is not out-of-order
        bad = not (p <= b <= a)
        if bad == getattr(self, "_soc_zone_order_bad", None):
            return                      # no change, no churn
        self._soc_zone_order_bad = bad
        if bad:
            _ri_soc.raise_soc_zones_out_of_order(
                self.hass, priority=p, buffer=b, auto_start=a)
            _LOGGER.warning(
                "battery SOC zones are out of order (priority %g, buffer %g, "
                "auto-start %g) — using %g/%g/%g as the boundaries",
                p, b, a, *sorted((p, b, a)))
        else:
            _ri_soc.clear_soc_zones_out_of_order(self.hass)

    def _check_battery_platform_pin(self, battery_id: str, batt_idx: int, bat_count: int) -> None:
        """(#900, fixed 07.09 for #919) Is this battery pinned to `generic`
        on an install whose brand integration is loaded?

        This used to be asked ONCE, inside the branch that builds the adapter
        — which runs during SEM's first refresh, while `huawei_solar` is
        still loading. `_integration_loaded` was therefore False, the check
        took its `else` branch and CLEARED the Repair, and never ran again:
        the one Repair that would have told PROD's owner why the #778 sell
        block was dropped every evening could not fire on any install, ever.
        Same shape as #166 and as the detection report's re-heal — a question
        asked before the thing it asks about exists.

        Asked every cycle now, acted on only when the verdict CHANGES, and
        never before HA is running (an unloaded integration is "not yet",
        not "no").

        (#933) "Changes" is measured from UNSEEN, not from None. The memo
        started empty and "not pinned" is None, so the first verdict of a
        fresh coordinator matched the empty memo and was dropped — and a
        fresh coordinator is exactly what the remedy produces (the options
        write reloads the entry) and what every restart produces, while the
        Repair is persistent and outlives them all. On PROD the remedy was
        applied as the Repair says, and the Repair stayed.

        The Repair has ONE id for the install, so the verdict is the
        install's: the first pinned battery's brand, or None when none is.
        It is not a verdict until every battery has answered in this cycle —
        or a healthy second battery's first answer would clear the first's —
        and "not pinned" is no answer while a Huawei/GoodWe entry is still
        loading: ``is_running`` holds from HA's ``starting`` state on, and an
        entry in SETUP_RETRY is not loaded. Acting on that None deleted the
        Repair (and the user's "ignore") only to re-raise it a minute later.
        """
        if not getattr(self.hass, "is_running", False):
            return
        from .battery_adapters import pinned_generic_brand, pinned_generic_pending
        from . import repair_issues as _ri_pin
        try:
            _pbc = self._battery_adapter_context(battery_id, batt_idx, bat_count)
            pinned = pinned_generic_brand(self.hass, _pbc)
            pending = pinned is None and pinned_generic_pending(self.hass, _pbc)
        except Exception:  # noqa: BLE001 — a Repair never costs a cycle
            return
        # This cycle's answers only: a battery that leaves the install takes
        # its answer with it.
        seen = getattr(self, "_pinned_verdicts", None)
        if seen is None or batt_idx == 0:
            self._pinned_verdicts: dict[Any, Any]
            seen = self._pinned_verdicts = {}
        seen[battery_id] = (pinned, pending)
        if batt_idx < bat_count - 1 or len(seen) < bat_count:
            return                      # not every battery has answered yet
        first_id, verdict = next(
            ((bid, b) for bid, (b, _p) in seen.items() if b), (None, None))
        if verdict is None and any(p for _b, p in seen.values()):
            return                      # a brand is still loading: "not yet"
        if (hasattr(self, "_pinned_repair_verdict")
                and self._pinned_repair_verdict == verdict):
            return
        self._pinned_repair_verdict = verdict
        if verdict:
            _ri_pin.raise_battery_platform_pinned_generic(self.hass, brand=verdict)
            _LOGGER.warning(
                "battery %s: platform is 'generic' but the %s integration is "
                "loaded — set Battery charge platform to Auto-detect (#900)",
                first_id, verdict)
        else:
            _ri_pin.clear_battery_platform_pinned_generic(self.hass)

    def _primary_battery_adapter(self) -> Any | None:
        """The adapter for the primary battery, or None before the first
        cycle has built one.

        (07.09 re-audit) THREE call sites read ``self._battery_adapter`` —
        singular — a name nothing has ever assigned: the per-battery loop
        has cached adapters in ``self._battery_adapters`` (plural, keyed by
        battery_id, ``"primary"`` on a single-battery install) since #375.
        ``getattr(..., None)`` turned each into a silent no-op, so #827's
        discharge-rate caveat, #845's expected-operating-mode seed and
        #915's write read-back were all dead code that raised nothing and
        published nothing. One accessor now, and it is the only way in.
        """
        adapters = getattr(self, "_battery_adapters", None) or {}
        if not adapters:
            return None
        return adapters.get("primary") or next(iter(adapters.values()), None)

    #: (#915) how many post-boot rebuilds a not-loaded proposal may buy
    REPORT_REHEAL_BUDGET: int = 5
    #: …and how many cycles apart (10 s cycles → about a minute)
    REPORT_REHEAL_EVERY: int = 6

    def _reheal_detection_report(self) -> bool:
        """Rebuild the detection report when the last one could not judge
        its proposals (built before HA was running) or judged some as not
        loaded while integrations were still coming up. Returns True when a
        rebuild happened. Bounded: unjudged → once; not-loaded → at most
        ``REPORT_REHEAL_BUDGET`` times, ``REPORT_REHEAL_EVERY`` cycles apart."""
        rep = getattr(self, "_detection_report", None)
        if not isinstance(rep, dict) or not getattr(self.hass, "is_running", False):
            return False
        cycles = int(getattr(self, "_reheal_cycles", 0)) + 1
        self._reheal_cycles = cycles
        if not rep.get("judged"):
            self.refresh_detection_report()
            self._reheal_last = cycles
            return True
        if not rep.get("not_loaded"):
            return False
        budget = int(getattr(self, "_reheal_budget", self.REPORT_REHEAL_BUDGET))
        if budget <= 0 or cycles - int(getattr(self, "_reheal_last", 0)) < self.REPORT_REHEAL_EVERY:
            return False
        self._reheal_budget = budget - 1
        self._reheal_last = cycles
        self.refresh_detection_report()
        return True

    def refresh_detection_report(self) -> None:
        """(#814 Pillar B) Rebuild the detection evidence report from the
        entity registry. Called at setup and after a late discovery; the
        result is published every cycle (``detection_report`` on
        coordinator.data → diag sensor attribute + diagnostics download +
        the Config tab's Detected-hardware section). Read-only, cheap."""
        try:
            from ..hardware_detection import build_detection_report
            _sv = {k: (self.config or {}).get(k)
                   for k in ("battery_strategy_active_value",
                             "battery_strategy_idle_value",
                             "battery_strategy_self_consume_value",
                             "battery_strategy_off_value")}
            # (#1054 follow-up) the chargers SEM drives: a unit one of them
            # points at is a configured charger row, never a near miss.
            _cfg = self.config or {}
            _chargers = [c for c in (_cfg.get("ev_chargers") or [])
                         if isinstance(c, dict)]
            if not _chargers and _cfg.get("ev_charging_power_sensor"):
                # the legacy flat-key charger (#595's has_managed_charger)
                _chargers = [{"id": "ev_charger", **{
                    k: v for k, v in _cfg.items()
                    if k.startswith("ev_") and isinstance(v, str) and v}}]
            # (#1158) an install SEM drives through program groups keeps
            # that setup: the same list the adapter choice reads
            from .battery_adapters import program_group_setup
            _prog_entities, _prog_platform = program_group_setup(_cfg)
            self._detection_report: dict[str, Any] | None
            self._detection_report = build_detection_report(
                self.hass, configured_entities=self._configured_entity_ids(),
                strategy_values=_sv, configured_chargers=_chargers,
                program_entities=_prog_entities,
                program_platform=_prog_platform)
        except Exception:  # noqa: BLE001 — evidence must never cost setup
            _LOGGER.debug("detection report skipped", exc_info=True)
            self._detection_report = None

    async def _retry_ev_device_setup(self) -> None:
        """Save a charger found after start-up; setup builds it (#1136).

        A charger whose integration loads after SEM is found here. This used
        to build the device itself — a second, smaller builder that wanted a
        current service, skipped load management and left the charger out
        of SEM's config, so its energy counter and priority row never saw
        it. Now the find is saved exactly as setup saves its own find
        (``build_discovered_charger_storage``). The options update reloads
        SEM, and setup's one builder builds it like any saved charger.
        """
        from ..hardware_detection import (
            charger_is_complete, discover_ev_charger_from_registry,
        )
        from .. import build_discovered_charger_storage

        entry = self.config_entry
        if entry is None or (self.config.get("ev_chargers") or []):
            # Not set up yet, or a saved charger exists: discovery must
            # never overwrite what the user saved.
            self._ev_retry_count = 999
            return
        ev_auto = discover_ev_charger_from_registry(self.hass)
        # The same gate setup's builder applies: a power reading and any
        # way to act. A half find waits for the next retry.
        if not ev_auto or not charger_is_complete(ev_auto):
            return

        _LOGGER.info("Late-discovered EV charger: %s", list(ev_auto.keys()))
        new_data, new_options, _ = build_discovered_charger_storage(
            dict(entry.data or {}), dict(entry.options or {}), ev_auto)
        self._ev_retry_count = 999  # Stop retrying: setup takes it from here
        # The options change reloads SEM (``async_update_options``).
        self.hass.config_entries.async_update_entry(
            entry, data=new_data, options=new_options)
        _LOGGER.info("EV charger saved via late discovery; SEM reloads to build it")

    # ─── Legacy strategy machine removed (arch Step 7) ──────────
    # _determine_charging_strategy / _self_consumption_strategy /
    # _zone_based_strategy / _canonical_strategy_from_legacy and the
    # zone helpers (_raw_zone, _get_zone, _debounce_zone) all lived
    # here. The new architecture (coordinator/decide.py) replaces
    # every per-charger decision they made. See PR #358.


    def _resolve_target(
        self, cfg: dict[str, Any], base_key: str, bound: str, default: float, full: float,
    ) -> float:
        """Resolve the floor (Min) or ceiling (Max) charge target (#245).

        The existing single-value key (e.g. ``daily_ev_target``) is the FLOOR
        (Min) — the grid-guaranteed amount that night charging tops up to. Night
        behaviour is therefore identical to pre-#245 and needs no migration.

        The new ``{base_key}_max`` key is the optional solar CEILING (Max):
        surplus charging may continue past Min up to Max. When Max is unset it
        defaults to ``full`` (100% / 100 kWh) — i.e. "charge freely from the sun",
        which preserves the pre-#245 default (surplus runs to car-full). Setting a
        Max below full caps surplus. Max is clamped to ``>= Min`` so a misconfigured
        Max can never fall below the guaranteed floor. (The old ev_limit_surplus
        switch was folded into Max: Max < full == limit on.)
        """
        min_val: Any
        if base_key == "daily_ev_target":
            from ..consts.ev_charge_modes import at_least_kwh
            min_val = at_least_kwh(self.config, cfg)   # (#1539) the one answer
        else:
            min_val = cfg.get(base_key) if cfg.get(base_key) is not None else self.config.get(base_key, default)
        if bound == "min":
            return cast(float, min_val)
        max_key = f"{base_key}_max"
        max_val: Any
        max_val = cfg.get(max_key) if cfg.get(max_key) is not None else self.config.get(max_key)
        if max_val is None:
            return full
        return cast(float, max(max_val, min_val))

    def _maybe_warn_soc_cap(self, cid: str, charger_cfg: dict[str, Any], real_soc: float | None, charging_state: str,
                            *, mode_off: bool = False) -> None:
        """#526: raise/clear a repair when a SOC-% charge cap can't be enforced.

        A ``%`` target needs a readable vehicle SOC to stop at the cap. When the
        car isn't reporting SOC (``real_soc is None``) but the charger is
        actively solar-charging, SEM keeps charging to taper (RienduPre: "car
        went past 80%"). Surface it as a persistent repair instead of silently
        overshooting; clear it the moment a real SOC returns, the target is
        not a percent, the car is unplugged, or the charger is set to Off
        (#1404: not when a charge merely pauses).

        (#708) ``charging_state`` is the FLEET state — the per-charger loop
        hands the same value to every charger, so one car drawing raised the
        repair on every box in the fleet, each naming its own target. Live on
        beta.9 with two EVSEs and one car (Azlinon). That is the fleet-read
        class (#616): a per-charger surface gated on a fleet term. The
        connected state is the missing per-charger half —
        ``_last_ev_connected_per_charger[cid]``, the same map the virtual-SOC
        decay gates on (#648) and the source of
        ``binary_sensor.sem_charger_<id>_connected``.

        A charger the map has not seen yet (first cycle after a restart, or no
        connected sensor) defaults to True: the fallback is the pre-#708
        behaviour, so missing tracking can never silently disable the cap
        warning on a charger that does have a car on it.

        (#1404) ``charging_state`` is THIS charger's state after its own
        decision. It used to be the state from before the decision, so an
        Always max charger at full power while the home battery was low read
        "Pause" and cleared the Repair. The Repair now stays until what it
        says stops being true: a real SOC returns, the target is not a
        percent, or the car is unplugged. A pause for a cloud keeps it; it
        used to clear and come back with every cloud.
        """
        cfg = charger_cfg or {}
        ttype = (cfg.get("ev_target_type") or cfg.get("ev_target_mode")
                 or self.config.get("ev_target_type") or "kwh")
        connected = (getattr(self, "_last_ev_connected_per_charger", None)
                     or {}).get(cid, True)
        charging = charging_state in self.SOLAR_CHARGING_STATES
        from . import repair_issues as _ri
        if ttype != "soc" or real_soc is not None or not connected or mode_off:
            # (#1404 review) Off: SEM charges nothing, so nothing to enforce.
            _ri.clear_soc_cap_unenforceable(self.hass, cid)
        elif charging:
            target = self._resolve_target(cfg, "ev_target_soc", "max", 80, 100)
            _ri.raise_soc_cap_unenforceable(
                self.hass, cid, name=charger_display_name(self.hass, cfg), target_soc=target,
            )
        # else: a SOC target, no SOC, a car on the plug, not charging now —
        # the Repair stays as it is.

    def _charger_identities(self) -> Dict[str, frozenset[str]]:
        """(#1404) Each charger's integration names: the domain of its
        service (the part before the dot) and the integration that owns
        each entity it is built from. The notification manager
        ties a display service to the one charger it is named for."""
        out: Dict[str, frozenset[str]] = {}
        reader = getattr(self, "_sensor_reader", None)
        for cid, dev in (getattr(self, "_ev_devices", None) or {}).items():
            names = set()
            svc = str(getattr(dev, "charger_service", "") or "").strip().lower()
            if "." in svc:
                names.add(svc.split(".", 1)[0])
            for attr in ("current_entity_id", "charger_service_entity_id",
                         "power_entity_id"):
                eid = getattr(dev, attr, None)
                if not isinstance(eid, str) or not eid or reader is None:
                    continue
                try:
                    platform = reader._owner_platform(eid)
                except Exception:  # noqa: BLE001 — unknown is no name
                    platform = None
                if isinstance(platform, str) and platform:
                    names.add(platform.lower())
            out[str(cid)] = frozenset(names)
        return out

    def _read_vehicle_soc(self, entity_id: str) -> float | None:
        """One car level sensor's reading; dark or not a number = None."""
        st = self.hass.states.get(entity_id)
        if not st or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            return finite_float(st.state)
        except (ValueError, TypeError):
            _LOGGER.debug("Vehicle SOC %s not numeric: %r (#259)",
                          entity_id, st.state)
            return None

    def _own_vehicle_soc(self, cid: str | None) -> float | None:
        """(#1405) THIS charger's car level, read this cycle.

        A charger that names a car level sensor reads only that one; dark
        is no level (#1404). The car level in the main settings
        (``vehicle_soc_entity``) is the first charger's car, as setup
        has it: only the first charger, and only when it names no sensor
        of its own, reads it — unless another charger names that same
        sensor as its own. Any other charger with no sensor has no
        level, never another car's (class 3). ``cid`` None is the
        one-charger shape with no charger list.
        """
        flat = getattr(self, "_cycle_vehicle_soc_default", None)
        if cid is None:
            return flat
        chargers = self.config.get("ev_chargers") or []
        # the registration id: an id-less entry is ``ev_charger_<index>``
        cfg = next((c for i, c in enumerate(chargers)
                    if isinstance(c, dict)
                    and (c.get("id") or f"ev_charger_{i}") == cid), None) or {}
        own = cfg.get("vehicle_soc_entity")
        if own:
            return self._read_vehicle_soc(own)
        if cid != self.primary_charger_id():
            return None
        # The main-settings sensor named as another charger's own sensor
        # is that car (a setting left from one-charger days): not ours.
        main = self.config.get("vehicle_soc_entity")
        if main and any(isinstance(c, dict) and c is not cfg
                        and c.get("vehicle_soc_entity") == main
                        for c in chargers):
            return None
        return flat

    def _resolve_charger_soc(self, cid: str, cfg: dict[str, Any]) -> float | None:
        """Per-charger vehicle SOC: real sensor, else anchored virtual SOC, else None."""
        ent = cfg.get("vehicle_soc_entity")
        if ent:
            st = self.hass.states.get(ent)
            if st and st.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    return finite_float(st.state)
                except (ValueError, TypeError):
                    pass
        # (#1470) a dark sensor may lean on the estimate only when a REAL
        # reading anchored it in this plug-in. A restored or taper-guessed
        # anchor is display only: an estimate must not set a car's need.
        # (#1509) nor may it lean on a level from before a restart: that one
        # reaches the need as the measured ceiling (``_soc_need``) only.
        det = (getattr(self, "_ev_taper_detectors", {}) or {}).get(cid)
        if (det is not None and getattr(det, "_soc_anchored", False)
                and getattr(det, "level_remembered", False) is not True
                and getattr(det, "_soc_anchor_value", None) is not None
                and getattr(det, "anchor_kind", None) == "sensor"):
            return cast("float | None", det.get_virtual_soc(None))
        return None

    async def _write_level_events(self) -> None:
        """(#1509) A plug-in began or ended, or a saved level was refused:
        write the energy store now, once for all chargers. Up to five minutes
        may pass until the regular save, and a crash in them brought the old
        plug-in's level back.

        Events within a minute of the last write share the next one (a
        flapping plug). A disk that refuses is asked again at most every
        five minutes, as in ``_save_cleared_battery_flip``; until then the
        regular save goes on as before."""
        due = [d for d in (getattr(self, "_ev_taper_detectors", None) or {}).values()
               if getattr(d, "level_write_due", False) is True]
        storage = self._storage
        if not due or storage is None:
            return
        now = time.monotonic()
        if now < vars(self).get("_level_write_not_before", float("-inf")):
            return
        written = await storage.async_save_energy_now() is True
        self._level_write_not_before = now + (
            LEVEL_WRITE_GAP_S if written else _FLIP_STORE_RETRY_S)
        if written:
            for det in due:
                det.level_write_due = False

    def _note_plug_facts(self, power: PowerReadings) -> None:
        """(#1509) Give each charger's detector what ITS OWN sensors say about
        the plug-in: is a car there, since when, and the two energy counters.
        A sensor two chargers share is neither's. A charger with no plug
        sensor cannot be asked, so it keeps no level over a restart."""
        from .ev_availability import charger_state, plug_sensor_entity

        detectors = getattr(self, "_ev_taper_detectors", None) or {}
        if not detectors:
            return
        try:
            now = dt_util.now()
            chargers = [c for c in (self.config.get("ev_chargers") or [])
                        if isinstance(c, dict)]
            primary = self.primary_charger_id()
            lifetime_of = self._own_ev_counters()
            session_of = {
                c.get("id") or f"ev_charger_{i}":
                    c.get("ev_session_energy_sensor")
                    or (self.config.get("ev_session_energy_sensor") if i == 0 else None)
                for i, c in enumerate(chargers)}
            shared = [e for e in session_of.values() if e]
            for cid, det in detectors.items():
                cfg = next((c for i, c in enumerate(chargers)
                            if (c.get("id") or f"ev_charger_{i}") == cid), {})
                plug = plug_sensor_entity(cfg, self.config)
                session = session_of.get(cid)
                if session and shared.count(session) > 1:
                    session = None
                lifetime = lifetime_of.get(cid)
                state = self.hass.states.get(plug) if plug else None
                connected: bool | None = None
                since = None
                if state is not None and str(state.state).lower() not in (
                        STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
                    connected = charger_state(cid, power, self.config, "connected")
                    if self._sensor_reader._read_binary_sensor(plug, "ev_plug"):
                        since = getattr(state, "last_changed", None)
                level = cfg.get("vehicle_soc_entity") or (
                    self.config.get("vehicle_soc_entity") if cid == primary else None)
                det.note_plug_facts(
                    PlugFacts(
                        connected=connected, plugged_since=since,
                        session_kwh=energy_state_to_kwh(
                            self.hass.states.get(session)) if session else None,
                        lifetime_kwh=energy_state_to_kwh(
                            self.hass.states.get(lifetime)) if lifetime else None,
                        sources=(level, plug, session, lifetime)),
                    now, level_now=self._own_vehicle_soc(cid))
        except Exception:  # noqa: BLE001 — no facts is no remembered level
            _LOGGER.debug("plug-in facts not read (#1509)", exc_info=True)

    def _soc_need(self, cfg: dict[str, Any] | None, vehicle_soc: float | None,
                  bound: str = "min") -> tuple[SocRemaining, Any, float]:
        """(#1509) A % target's need: ``(SocRemaining, pack size, % target)``.

        ``need.effective_kwh is None`` is the whole-pack case: no reading
        and no measured ceiling. ``_calculate_remaining_need`` then charges
        to taper; the plan's ask signature (``night_need_term``) reads the
        same test, so its "level read" bit moves exactly when the need
        leaves or enters that case. The pack size (this charger's, else the
        main settings', else 40 kWh) and the % target ``bound`` names are
        read here too, so a change to either makes the plan again.
        """
        cfg = cfg or {}
        ev_capacity: Any = (
            cfg.get("ev_battery_capacity_kwh")
            if cfg.get("ev_battery_capacity_kwh") is not None
            else self.config.get("ev_battery_capacity_kwh", 40)
        )
        soc_target = self._resolve_target(cfg, "ev_target_soc", bound, 80, 100)
        ceiling_soc = None
        detectors = getattr(self, "_ev_taper_detectors", None)
        det = detectors.get(cfg.get("id")) if (detectors and cfg) else None
        # (#1509) never another car's measured level: a second charger whose
        # detector is not built yet has none, not the primary's.
        if det is None and detectors and (
                not cfg.get("id") or cfg["id"] == self.primary_charger_id()):
            det = self._ev_taper_detector  # primary (single-charger installs)
        if det is not None:
            ceiling_soc = det.energy_accounted_soc()
        # (#708) ONE source for the effective-SOC remaining — same helper
        # the estimate-stop announcement uses, so the message can never
        # claim a stop the decision did not make. The measured ceiling
        # only ever caps (pulls the stop earlier); the speculative
        # estimate is not an input (#446).
        need = soc_remaining_need(
            soc_target, vehicle_soc, ceiling_soc, ev_capacity)
        return need, ev_capacity, soc_target

    def _calculate_remaining_need(
        self, energy: EnergyTotals, vehicle_soc: float | None = None, charger_cfg: dict[str, Any] | None = None,
        bound: str = "min",
    ) -> float:
        """Calculate remaining EV charging need in kWh.

        Clean ``if SOC else kWh`` branch — no fallback, no cross-mode
        contamination (#446). The mode is the saved per-charger
        ``ev_target_type`` (with legacy ``ev_target_mode`` for back-compat),
        falling back to the integration-level default, then "kwh".

        The Configuration tab GUI is the gatekeeper that ensures
        ``ev_target_type="soc"`` is only ever saved when a real
        ``vehicle_soc_entity`` is configured (#446 GUI gate), and the
        v10 → v11 schema migration cleans up any pre-existing entries
        that had the bad combination on disk (#446 migration). The
        runtime trusts the saved config — no override, no rescue path.

        Branches:
          * **SOC branch:** compute ``(target_soc − vehicle_soc) × capacity``.
            If the user's real SOC sensor is momentarily ``unavailable``,
            return the full ``ev_capacity`` as the remaining need so SEM
            keeps charging — taper detection (hardware-level) is the
            real "full" stop. Never substitutes ``estimated_soc``.
          * **kWh branch:** ``daily_target − delivered_today`` for this
            specific charger (per #351 H1 per-charger accounting).

        ``bound`` selects which target to measure against (#245):
          * ``"min"`` (default): the guaranteed-floor target. Night /
            grid tops up to this.
          * ``"max"`` (ceiling): surplus charges up to this then stops.
            Defaults to "effectively unlimited" when no Max is set.
        """
        cfg = charger_cfg or {}
        # ``ev_target_mode`` was renamed to ``ev_target_type`` (#235); read
        # both for back-compat. Per-charger config wins over the
        # integration-level default.
        ev_target_type = (
            cfg.get("ev_target_type") or cfg.get("ev_target_mode")
            or self.config.get("ev_target_type")
            or self.config.get("ev_target_mode", "kwh")
        )

        if ev_target_type == "soc":
            # Pre-condition guaranteed by GUI gate + v10→v11 migration:
            # a real ``vehicle_soc_entity`` is configured for this charger.
            #
            # #708 — the sensor value may be MINUTES old (OnStar polls every
            # 30; overshoot = lag × power). The pack cannot be emptier than
            # the last reading plus what this session measurably delivered
            # since, so the effective SOC is ``max(sensor, energy-accounted)``.
            # The sensor stays primary: every fresh value re-anchors the
            # estimate and wins (this is a CAP, not the #446-forbidden
            # substitution — the virtual/estimated SOC is still never used
            # here). When a later reading lands below target, the need goes
            # positive again and charging auto-resumes — the resumes are
            # spaced by the sensor's own update interval, and each round
            # shrinks, so the floor promise is kept without flapping.
            # (#1509) the need, read by the one helper the plan's ask
            # signature reads too (``_soc_need``)
            need, ev_capacity, _target = self._soc_need(cfg, vehicle_soc, bound)
            if need.effective_kwh is None:
                # No sensor, no anchor: pre-#708 fallback — charge to taper.
                return float(ev_capacity)
            return need.effective_kwh

        # kWh branch — the default mode for installs without a SOC sensor.
        daily_target = self._resolve_target(cfg, "daily_ev_target", bound, 10, 100)
        # #351 H1 — for a per-charger call (``charger_cfg`` provided),
        # subtract THIS charger's daily energy, not the fleet total.
        # Pre-fix charger B's "target reached" check was polluted by
        # charger A's energy: ``daily_target - energy.daily_ev`` would
        # underreport B's remaining need (or fire target-reached
        # spuriously) the moment A drew any energy.
        cid = cfg.get("id") if cfg else None
        # Display-consistent basis (#536 / night-idle 2026-07-17): the raw
        # per-charger integrator can drift from the persisted global the
        # dashboard shows; measure the target against the DISPLAYED figure.
        consumed = (
            self._charger_daily_kwh(cid, energy) if cid else energy.daily_ev
        )
        return max(0, daily_target - consumed)

    def _export_guard_store(self) -> Any | None:
        """(#955) Where an engaged export cut outlives this lifetime — an HA
        restart never unloads the entry, and a cut nobody remembers is an
        inverter stuck at zero feed-in with nothing left that knows why.
        Scoped to the config entry like every SEM store (cleanup inventories
        ``sem.export_guard.{entry_id}``)."""
        entry_id = str(getattr(getattr(self, "config_entry", None), "entry_id", "") or "")
        if not entry_id:
            return None
        try:
            from homeassistant.helpers.storage import Store
            return Store(self.hass, 1, f"sem.export_guard.{entry_id}")
        except Exception:  # noqa: BLE001 — a store never costs a cycle
            return None

    def export_release_recipes(self) -> dict[str, Any]:
        """(#955) Per battery, how to undo the cut WITHOUT the adapters —
        what unload stashes for a removal and what the store carries across
        a restart. Empty when nothing is engaged or nothing was written."""
        guard = getattr(self, "_export_guard", None)
        if (guard is None or not getattr(guard, "_applied", False)
                or bool(getattr(self, "_observer_mode", False))):
            return {}
        out = {}
        for bid, adapter in (getattr(self, "_battery_adapters", None) or {}).items():
            try:
                if not adapter.holds_export_cut():
                    continue   # (#908) SEM never cut this one — nothing of ours to undo
                rec = adapter.export_release_recipe()
            except Exception:  # noqa: BLE001
                rec = None
            if rec:
                out[str(bid)] = rec
        # (#1498) a saved put-back no adapter holds is still SEM's cut: the
        # store and the removal replay keep it, or it is lost for good
        # The saved one is the older value: it wins over a newer cut of the
        # same battery, whose capture can read SEM's own cut back.
        for bid, rec in (getattr(self, "_export_priors_pending", None) or {}).items():
            out[str(bid)] = dict(rec)
        return out

    async def _export_guard_persist(self, engaged: bool,
                                    unconfirmed: bool = False) -> None:
        """Write the cut's existence (and the release recipes) to the store.
        ``unconfirmed``: (#1496) the cut was sent but met a "no" or no
        answer, so a restart takes it over as refused, its put-back owed."""
        store = self._export_guard_store()
        if store is None:
            return
        try:
            if engaged:
                rec = {"engaged": True, "since": dt_util.now().isoformat(),
                       "recipes": self.export_release_recipes()}
                if unconfirmed:
                    rec["unconfirmed"] = True
                await store.async_save(rec)
            else:
                await store.async_save({"engaged": False})
        except Exception as exc:  # noqa: BLE001 — a store never costs a cycle
            _LOGGER.debug("export guard store write failed: %s", exc)

    async def _export_guard_adopt(self, guard: Any) -> None:
        """First tick of a lifetime: if a previous lifetime engaged the cut,
        take it over — the guard starts ENGAGED and the adapters get their
        priors back — so the cut is released when the meter reopens instead
        of being forgotten."""
        store = self._export_guard_store()
        if store is None:
            return
        try:
            rec = await store.async_load() or {}
        except Exception:  # noqa: BLE001
            rec = {}
        if not isinstance(rec, dict) or not rec.get("engaged"):
            return
        guard.state = "engaged"
        # an adopted cut WAS applied — by the previous lifetime — so the
        # release gate must see it, or the cut could never be handed back.
        guard._applied = True
        guard.reason = f"adopted an export cut from a previous lifetime (since {rec.get('since')})"
        if rec.get("unconfirmed"):
            # (#1496) sent, then a "no" or no answer: not known to hold, so
            # not "engaged"; it may have landed, so its put-back is owed
            guard.state = "refused"
            guard._release_owed = True
            guard._refusals = max(1, int(getattr(guard, "_refusals", 0) or 0))
            # CAUSE: the store says the previous lifetime's cut was sent and
            # never confirmed (``unconfirmed``)
            guard.reason = ("adopted an export cut that was sent but not "
                            f"confirmed (since {rec.get('since')}) — the old "
                            "limit goes back when the price does")
        recipes = rec.get("recipes") or {}
        if not isinstance(recipes, dict):
            recipes = {}
        # (#1274) Adapters are built later in the battery pipeline, so on a
        # real first tick there are none yet: a recipe with no adapter waits
        # for its battery instead of being dropped.
        # (#1498) It waits until an adapter that sends exactly it takes it,
        # or until it is sent and lands: a battery that is gone, or a generic
        # one built before its brand loads, never takes it.
        from .battery_adapters.base import (
            another_holds_export_cut, export_recipe_well_formed,
        )
        self._export_priors_pending = {
            str(bid): dict(prior) for bid, prior in recipes.items()
            if export_recipe_well_formed(prior)}
        adapters = getattr(self, "_battery_adapters", None) or {}
        for bid, adapter in adapters.items():
            prior = self._export_priors_pending.get(str(bid))
            if not prior:
                continue   # the previous lifetime held nothing on this one
            try:
                if (not adapter.replays_export_prior(prior)
                        or another_holds_export_cut(adapters, bid)):
                    continue   # (#1498) it cannot send it: the record stays
                adapter.adopt_export_prior(prior)
            except Exception:  # noqa: BLE001
                continue
            self._export_priors_pending.pop(str(bid), None)

    def _adopt_pending_export_prior(self, battery_id: str, adapter: Any) -> None:
        """Hand a battery the prior a previous lifetime saved for it, once,
        and only if its adapter sends exactly that put-back (#1498)."""
        pending = getattr(self, "_export_priors_pending", None)
        if not pending:
            return
        guard = getattr(self, "_export_guard", None)
        if getattr(guard, "release_in_flight", False) is True:
            # (#1498) the release goes out after the battery loop, this
            # cycle, and sends what is still saved: keep it until it lands
            return
        # (#1495) Asked of the cut, not of "engaged": with the meter open on
        # the first tick the guard is already "releasing" before any adapter
        # exists, and clearing then lost the old value, so the release wrote
        # nothing or took the cap off instead of the mode SEM found.
        if (getattr(guard, "state", None) == "idle"
                or not getattr(guard, "_applied", False)):
            pending.clear()   # the cut was handed back; an old recipe must not re-arm it
            return
        prior = pending.get(str(battery_id))
        if not prior:
            return   # the previous lifetime held nothing on this one
        from .battery_adapters.base import another_holds_export_cut
        try:
            if not adapter.replays_export_prior(prior):
                # (#1498) a generic battery built before its brand loads: the
                # record waits for the brand's adapter, or is sent as saved
                return
            if another_holds_export_cut(
                    getattr(self, "_battery_adapters", None), battery_id):
                return   # (#1498) one holder; this one is sent as saved
            adapter.adopt_export_prior(prior)
        except Exception:  # noqa: BLE001
            return
        pending.pop(str(battery_id), None)

    def _keep_export_cut_of(self, battery_id: str, adapter: Any) -> None:
        """(#1498) An adapter about to be replaced (a generic battery whose
        brand finished loading) may hold SEM's cut. Its put-back is saved
        first, so the new adapter takes it or the release sends it; before,
        it was dropped with the old adapter."""
        guard = getattr(self, "_export_guard", None)
        if guard is None or not (getattr(guard, "_applied", False)
                                 or getattr(guard, "release_in_flight", False) is True):
            # the cut was handed back. In the cycle that sends the release
            # the guard already reads idle: that release still needs it
            return
        try:
            if not adapter.holds_export_cut():
                return
            rec = adapter.export_release_recipe()
        except Exception:  # noqa: BLE001 — a brand that cannot answer holds nothing
            return
        from .battery_adapters.base import export_recipe_well_formed
        if not export_recipe_well_formed(rec):
            return
        pending = getattr(self, "_export_priors_pending", None)
        if not isinstance(pending, dict):
            pending = self._export_priors_pending = {}
        # an older saved value for this battery stays: it is what SEM found
        pending.setdefault(str(battery_id), dict(rec))

    async def async_release_export_guard(self, *, reason: str) -> str | None:
        """(#955, the #908 rule) Put the inverter's feed-in back if — and only
        if — SEM is the one holding it. Never raises: a teardown that fails
        half way must still let HA remove the entry. Returns a sentence for
        the log, or None when there was nothing to release."""
        # (#1496) a write still out answers first: a release that crosses a
        # late cut would leave the cut on
        from .actuate_export import settle_export_write
        await settle_export_write(self)
        guard = getattr(self, "_export_guard", None)
        if guard is None or not getattr(guard, "_applied", False):
            # #908 again: a guard that only ever HELD wrote nothing, so a
            # teardown has nothing to hand back.
            return None
        if bool(getattr(self, "_observer_mode", False)):
            # Observer mode recorded WOULDs and wrote nothing (#936: the rig's
            # batteries are left exactly as found) — releasing would be the
            # first real write of the lifetime, on hardware SEM never touched.
            guard.state = "idle"
            guard.reason = f"observer — nothing was written, nothing to release ({reason})"
            return None
        released, failed = [], []
        for bid, adapter in (getattr(self, "_battery_adapters", None) or {}).items():
            try:
                if not adapter.holds_export_cut():
                    # (#908/#936) The cut was made through ONE adapter. On a
                    # mixed fleet (#531) a blanket release would reset a
                    # feed-in limit its owner set and SEM never touched —
                    # Huawei's reset needs no prior, so it would have gone
                    # through silently.
                    continue
                await adapter.command_release_export()
                released.append(str(bid))
            except Exception as exc:  # noqa: BLE001 — teardown must finish
                failed.append(str(bid))
                _LOGGER.warning("export guard: could not release %s on %s: %s",
                                bid, reason, exc)
        # (#1498) A cut no adapter holds lives in its saved put-back (a
        # battery that is gone, or a brand still loading): it is sent as
        # saved, and stays saved if refused. Last: it is the older value.
        _pending = getattr(self, "_export_priors_pending", None) or {}
        if _pending:
            from .actuate_export import replay_saved_cuts
            _before = set(_pending)
            _refused = await replay_saved_cuts(self.hass, _pending)
            released += sorted(_before - set(_pending))
            failed += sorted(set(_pending))
            for _line in _refused:
                _LOGGER.warning("export guard: could not put back %s on %s",
                                _line, reason)
        _persist = getattr(self, "_export_guard_persist", None)
        if failed:
            # (#1495) The old export limit did not go back. The store keeps
            # the cut and its old value, so the next start of SEM adopts it
            # and sends it again. Before, it was saved as released, and
            # nothing ever put the export limit back.
            guard.reason = f"export limit put back failed on {reason}"
            if callable(_persist):
                await _persist(True)
            return (f"export guard could not release on {reason}: "
                    f"{', '.join(failed)} (kept, sent again on the next start)"
                    + (f"; released {', '.join(released)}" if released else ""))
        guard.state = "idle"
        guard.reason = f"released on {reason}"
        if callable(_persist):
            await _persist(False)
        return (f"export guard released on {reason}: "
                f"{', '.join(released) or 'nothing to release'}")

    async def _apply_export_decision(self, fleet: Any) -> None:
        """(#955) Decide the export axis and write it — the whole dispatch.

        Deliberately thin, and deliberately a METHOD: the decision is made by
        the pure ``decide_export`` and the write by the one ``actuate_export``
        seam, so all this owns is the order. Inline in the cycle it could not
        be exercised without a whole coordinator, which is how the first build
        shipped a guard that released a cut it never made.
        """
        from .actuate_export import (
            actuate_export, export_write_running, run_export_write,
        )
        from .charger_types import ExportIntent
        from .decide_export import decide_export
        if export_write_running(self):
            # (#1496) an earlier write has no answer yet: nothing new goes
            # out, and the guard did not move (``_compute_export_command``)
            return
        decision = decide_export(fleet)
        guard = getattr(self, "_export_guard", None)
        # (#855, the meter) THIS cycle's dry-run rows — a fresh list every
        # cycle, like the chargers' withheld log: it answers "what would SEM
        # send NOW", never what it once considered.
        _rows: list[Any] = []
        _ask = getattr(self, "external_yielding", None)
        _yielded = bool(callable(_ask) and _ask("battery"))
        import time as _time
        _ticked = getattr(self, "_export_tick_mono", None)
        _sent_at = _ticked if isinstance(_ticked, float) else _time.monotonic()
        _adapter = self._export_control_adapter()
        _pending = getattr(self, "_export_priors_pending", None)
        _saved_before = len(_pending or {})
        if _pending and decision.intent is ExportIntent.RELEASE:
            # (#1498) a cut no adapter holds: its saved put-back is the
            # release, and the picked adapter is asked only if it holds a
            # cut of its own — never its own "no cap" over the saved one.
            # In observer mode or while SEM yields actuate_export sends
            # nothing; the observer row shows the saved put-back.
            from .actuate_export import SavedCutRelease
            _adapter = SavedCutRelease(self.hass, _pending, _adapter)
        # (#1496) The write and its answer run together; the cycle waits for
        # them only a few seconds (``run_export_write``), so a slow inverter
        # no longer holds all control for up to a minute. Run on its own once
        # it outlasts that wait, it reads nothing of a later cycle.
        async def _write_and_answer() -> None:
            import asyncio as _asyncio
            from .actuate_export import EXPORT_WRITE_MAX_S, ExportRefusal
            _hooked = None
            _persist_first = getattr(self, "_export_guard_persist", None)
            if (decision.intent is ExportIntent.LIMIT and _adapter is not None
                    and not self._observer_mode and not _yielded
                    and callable(_persist_first)):
                # (#1496) the store learns of the cut before it leaves: a
                # restart while the write waits runs no unload
                async def _save_first() -> None:
                    await _persist_first(True, unconfirmed=True)
                try:
                    _adapter._export_before_send = _save_first
                    _hooked = _adapter
                except Exception:  # noqa: BLE001 — an adapter that takes no hook
                    _hooked = None
            try:
                # (#1496) bounded: a write with no timeout of its own must
                # not hold the guard for good
                refused = await _asyncio.wait_for(actuate_export(
                    decision, _adapter,
                    observer=self._observer_mode,
                    controller=getattr(self, "_surplus_controller", None),
                    # (#764) the roster is swept every cycle; a held cut has to keep
                    # saying so or it is retired while it is still being held.
                    standing=getattr(guard, "state", None),
                    withheld=_rows,
                    # (#1460) the inverter's yield, as on the battery path
                    yielded=_yielded), EXPORT_WRITE_MAX_S)
            except TimeoutError:
                refused = ExportRefusal(
                    f"export control failed: no answer in {EXPORT_WRITE_MAX_S:.0f} s",
                    sent=True)
            finally:
                if _hooked is not None:
                    _hooked._export_before_send = None
            self._export_withheld = _rows
            if (_yielded and not self._observer_mode and guard is not None
                    and decision.intent is not ExportIntent.NONE):
                # (#1479) the yield held the cut or release back: the guard must
                # not count it as made, or it never sends it once SEM steers
                guard.command_withheld()
            if getattr(refused, "not_now", False):
                # (#1496) the adapter could not cut in this cycle and sent
                # nothing: the guard steps back and asks again next cycle
                if guard is not None:
                    guard.command_withheld(str(refused))
            elif refused and guard is not None:
                # (#1495) the wait before a release goes out again counts from
                # the answer, not from the tick: a slow write can take 60 s
                _sent = bool(getattr(refused, "sent", False))
                guard.report_refused(refused, elapsed_s=_time.monotonic() - _sent_at,
                                     sent=_sent)
                if decision.intent is ExportIntent.LIMIT and _sent:
                    # (#1496) the cut left SEM and may still land: the store
                    # keeps it and its old value, so a restart puts it back
                    _persist = getattr(self, "_export_guard_persist", None)
                    if callable(_persist):
                        await _persist(True, unconfirmed=True)
                _n = int(getattr(guard, "_release_refusals", 0) or 0)
                if decision.intent is ExportIntent.RELEASE and _n & (_n - 1) == 0:
                    # try 1, 2, 4, 8 …: said, not repeated every 15 min
                    _LOGGER.warning("export guard: the old export limit was not "
                                    "put back (try %d) — %s", _n, guard.reason)
                if decision.intent is ExportIntent.RELEASE and _saved_before:
                    # (#1498) part may have gone back: the store keeps only what
                    # is still owed, or a restart sends a landed put-back again
                    _persist = getattr(self, "_export_guard_persist", None)
                    if callable(_persist):
                        await _persist(True)
            elif (decision.intent is not ExportIntent.NONE
                  and not self._observer_mode and not _yielded):
                # (#1460) a yielded cycle wrote nothing, so it claims no cut
                # The store remembers the cut across a restart; only a REAL write
                # may claim it (#936: observer leaves the house exactly as found).
                persist = getattr(self, "_export_guard_persist", None)
                if callable(persist):
                    await persist(decision.intent is ExportIntent.LIMIT)
        await run_export_write(self, _write_and_answer())

    async def _ensure_export_guard(self) -> None:
        """(#955) Build the tracker and adopt a prior lifetime's cut, ONCE.

        Awaited by the cycle before anything reads the guard, because a cut
        restored from the store has to be in place BEFORE the first
        ``update()`` — the previous build scheduled the adopt as a task from
        inside the tick, which lands a cycle late and loses the restored cut
        (#949's lesson: hand back only what SEM commanded — it must first
        remember that it commanded it).
        """
        if getattr(self, "_export_guard_adopted", False):
            return
        self._export_guard_adopted = True
        from .export_guard import ExportGuard
        if getattr(self, "_export_guard", None) is None:
            self._export_guard = ExportGuard(
                engage_hold_s=float(self.config.get("export_guard_engage_s", 120) or 120),
                release_hold_s=float(self.config.get("export_guard_release_s", 300) or 300))
        _adopt = getattr(self, "_export_guard_adopt", None)
        if callable(_adopt):
            try:
                await _adopt(self._export_guard)
            except Exception:  # noqa: BLE001 — a store that cannot be read is
                _LOGGER.debug("export guard: no prior cut adopted", exc_info=True)

    def _compute_export_command(self, power: PowerReadings, *, now: float | None = None) -> None:
        """(#955) Tick the export tracker and leave its command on the cycle.

        The peak guard's shape (``_compute_peak_slot_allowance`` →
        ``peak_slot_allowed_w``): no decision here and no write. The pure
        ``decide_export`` reads the command off the fleet and one seam —
        ``actuate_export`` — writes it, once, after the battery loop.

        On "last, not first": ``power`` is a fixed per-cycle snapshot and the
        dispatch still runs after the battery loop, so ticking here changes no
        input. The guard clips only export the sinks did not absorb in the
        previous cycle, which under 120 s / 300 s holds is the same statement.
        """
        import time as _time
        from . import reason_codes as RC
        from .export_guard import ExportGuard
        from .sink_verdicts import OPEN
        # (#1495) the real clock of this tick: a refused write's wait counts
        # from its answer, which comes after the battery pipeline
        self._export_tick_mono = _time.monotonic()
        if getattr(self, "_export_guard", None) is None:
            # Only a rig-shaped stand-in reaches here un-adopted: on a real
            # install ``_ensure_export_guard`` has already run, awaited, this
            # cycle. Never adopt from inside the tick — a task scheduled here
            # lands AFTER the update it was supposed to precede, so a restored
            # cut would be overwritten by an idle first tick.
            self._export_guard = ExportGuard(
                engage_hold_s=float(self.config.get("export_guard_engage_s", 120) or 120),
                release_hold_s=float(self.config.get("export_guard_release_s", 300) or 300))
        from .actuate_export import export_write_running
        if export_write_running(self):
            # (#1496) the last write has no answer yet: the guard stays as
            # it was, so the answer meets the command that was sent
            from .export_guard import LIMIT_EXPORT, ExportCommand
            if getattr(self._export_guard, "_emitted", None) == LIMIT_EXPORT:
                # CAUSE: this guard emitted the cut (``_emitted``) and its
                # write has not answered yet (``export_write_running``)
                self._export_guard.reason = ("export cut sent — waiting for "
                                             "the inverter to answer")
            self._export_command = ExportCommand(None, 0.0, self._export_guard.reason)
            return
        enabled = bool(self.config.get("export_guard_enabled", False))
        verdict = (getattr(self, "_sink_verdicts", None) or {}).get("grid_export")
        state = getattr(verdict, "state", OPEN) if enabled else OPEN
        # (#906) an unreadable meter is a BLIND sample (None), never a 0.
        export_w = (None if getattr(power, "grid_power_unavailable", False)
                    else float(getattr(power, "grid_export_power", 0.0) or 0.0))
        self._export_command = self._export_guard.update(
            _time.monotonic() if now is None else now, state, export_w,
            # (#1174) why the meter is closed or open, carried onto the cut
            # or its release; a guard switched off releases for that reason
            reason_code=(getattr(verdict, "reason_code", "") if enabled
                         else RC.EXPORT_GUARD_OFF),
            reason_params=getattr(verdict, "reason_params", None) if enabled else None)

    def _publish_export_guard_state(self) -> None:
        """(#955) What the card and ``sensor.sem_export_guard_state`` read.

        A different surface from the observer map, not a second mechanism for
        the same one: ``actuate_export`` publishes the COMMAND under its own
        key (and ``observer_decisions`` keeps the current would-state until
        something overwrites it), while this is the guard's LIVE state,
        refreshed every cycle — which is what makes "it is holding the meter
        shut right now" readable rather than a one-cycle flash (.175, 16.09).
        """
        g = getattr(self, "_export_guard", None)
        if g is None:
            return
        self._export_guard_state = {
            "enabled": bool(self.config.get("export_guard_enabled", False)),
            "state": g.state,
            "reason": g.reason,
            "would": (g.state if self._observer_mode
                      and g.state in ("engaged", "releasing", "refused") else None),
            "repair_wanted": g.repair_wanted,
            "verdict": getattr(
                (getattr(self, "_sink_verdicts", None) or {}).get("grid_export"),
                "reason", "no verdict"),
        }

    def _export_control_adapter(self) -> Any | None:
        """(#955) The adapter that can actually cut this house's export.

        NOT ``_primary_battery_adapter()``: that one is positional
        (``next(iter(adapters.values()))``) and says nothing about who owns the
        grid tie. On a #531 mixed fleet — a Sessy AC battery beside a Huawei
        inverter — the first-inserted adapter may have no export control at
        all, and offering it the cut would leave the guard ``refused`` forever
        while the inverter that CAN cut is never asked (#874's shape, for
        batteries).

        Continuity first: if one adapter is already holding SEM's cut, that
        is the one — you release what you cut. Then capability: any adapter
        that OVERRIDES the base's refusing verb. The primary last, so a
        single-battery install behaves exactly as before and a house whose
        brand has no export control still gets a REFUSAL with a brand in it
        rather than "no adapter".

        Not "has a release recipe": Huawei can always produce one (the
        integration owns the reset), so that test named an inverter SEM had
        never cut.

        (#1183) Capability is ``export_control_wired``: overriding the verb
        is not enough. The generic adapter overrides it with no number to
        write, so a generic battery listed before the Huawei one took every
        cut and refused it.
        """
        adapters = getattr(self, "_battery_adapters", None) or {}
        if not adapters:
            return None
        for adapter in adapters.values():
            try:
                if adapter.holds_export_cut():
                    return adapter
            except Exception:  # noqa: BLE001 — a brand that cannot answer is not the one
                continue
        for adapter in adapters.values():
            try:
                if adapter.export_control_wired() is True:
                    return adapter
            except Exception:  # noqa: BLE001 — a brand that cannot answer is not the one
                continue
        return self._primary_battery_adapter()

    def _resume_expired_pauses(self) -> None:
        """(#980) Put the charge mode back when a timed pause runs out.

        The ONE place a pause ends. It is a mode write, not a command — the
        charger goes back to doing what it was doing before the user pressed
        Pause, and today's control path takes it from there.

        Runs every cycle, and the whole decision is ``charge_pause.tick``.
        It answers three ways: nothing to do, give the mode back, or —
        because there is no Resume button, only the charge-mode select —
        forget a pause the user ended by hand. That third one is the reason
        this writes a dict rather than returning a mode: a cancelled pause
        whose record survived would fire the next time someone chose Off
        deliberately, and put the pre-pause mode back over it.

        A pause is a convenience, never a claim on the knob.
        """
        from .charge_pause import tick
        import homeassistant.util.dt as _dt
        if self.config_entry is None:
            return          # too early to persist anything
        _now = _dt.now()
        for cfg in (self.config.get("ev_chargers") or []):
            if not isinstance(cfg, dict):
                continue
            writes = tick(cfg, _now)
            if not writes:
                continue
            cid = cfg.get("id") or "ev_charger"
            from .. import persist_per_charger_option
            for key, value in writes.items():
                persist_per_charger_option(
                    self.hass, self.config_entry, self, cid, key, value)
            mode = writes.get("charge_mode")
            _LOGGER.info(
                "Charger %s: %s (#980)", cid,
                f"pause finished — charge mode restored to {mode}" if mode
                else "pause record cleared — the mode was set back by hand",
            )

    def _compute_peak_slot_allowance(self, power: PowerReadings) -> None:
        """(#864) The slot-budget allowance — the PREVENTIVE peak bound.

        The tracker integrates grid import over the current 15-minute clock
        slot; the allowance is what the rest of the slot may average so the
        slot lands on target. ``None`` means "no cap", which ``decide`` reads
        as no cap at all.

        (#1559) While the load manager sheds, the allowance never passes
        ``limit − hysteresis`` (:meth:`_shed_ceiling_w`). Its shed fires on
        the 15-minute rolling average at the limit itself and drops the car
        to its minimum; an allowance at the limit — or the end-of-slot burst
        above it — put that average on the line, and the car went 24 A ↔
        8 A every few minutes on a steady house.

        That is why this cannot fail quietly. ``None`` is ALSO what an
        unlimited install publishes when the Control-tab slider sits at MAX
        (#717/#830 — one off-switch, no second toggle), so a bug in
        ``slot_allowed_import_w`` or ``PeakSlotTracker`` produced a state
        byte-for-byte identical to the user having switched the guard off:
        a live control decision, on the feature framed as a security layer
        above every device, with no log line at any level. Found by an audit
        of the decision path's broad handlers, the day after the guard
        shipped.

        The old handler was half right — the guard must not kill a cycle, and
        it still doesn't. What it may not do is VANISH without saying so, so
        the failure is now loud and attributable, the way the #5090 NameError
        incident taught this file to treat its own bugs.

        The exception list is the shape of a CODING error (a wrong attribute,
        a bad conversion, a division by an empty slot). Anything outside it
        is not something this guard knows how to survive and belongs to the
        cycle's own circuit breaker.
        """
        allowed = None
        remaining_s: Optional[float] = None
        aim_w: Optional[float] = None
        try:
            from .peak_guard import SLOT_S, slot_allowed_import_w, tracker_from_state
            import homeassistant.util.dt as _dt
            _now = _dt.now()
            _store = getattr(self, "_storage", None)
            if getattr(self, "_peak_slot_tracker", None) is None:
                # (#1069) Resume the slot a restart interrupted — spent stays
                # spent. A fresh tracker granted up to 3× the limit for the
                # rest of a slot that may already have been over it.
                self._peak_slot_tracker = tracker_from_state(
                    _store.get_peak_slot_state() if _store else None, _now)
            # (#906) an unreadable meter is a BLIND sample (None), never 0.
            _grid_w = (
                None if getattr(power, "grid_power_unavailable", False)
                else float(getattr(power, "grid_import_power", 0.0) or 0.0))
            self._peak_slot_tracker.update(_now, _grid_w)
            if _store:
                _store.set_peak_slot_state(self._peak_slot_tracker.to_state())
            # The off-switch is the EXISTING one: the Control-tab slider's
            # MAX notch sets peak_limit_unlimited atomically (#717), and an
            # unlimited install computes no allowance — one mechanism, no
            # second toggle (#830: options are outsourced thinking).
            # (#1021) …unless the grid operator's relay is on: its limit
            # holds either way, and reaches the car, the battery's cover
            # and the forced charge through this one allowance.
            _ceiling_kw = self._slot_ceiling_kw()
            if _ceiling_kw is not None:
                # (#1559) While the load manager sheds, the slot lands UNDER
                # its shed line, not on it: the budget is the shed ceiling's,
                # and no end-of-slot burst passes it. Budgeting against the
                # ceiling (not only capping) is what corrects a car that
                # draws more than its amps predict (a 240 V grid read at
                # 230 V): its overspend lowers the rest of the slot.
                _shed_w = self._shed_ceiling_w(_ceiling_kw)
                _aim_kw = _ceiling_kw if _shed_w is None else _shed_w / 1000.0
                allowed = slot_allowed_import_w(
                    _aim_kw,
                    self._peak_slot_tracker.imported_kwh,
                    self._peak_slot_tracker.elapsed_s,
                    blind=bool(getattr(self._peak_slot_tracker, "blind", False)),
                )
                if allowed is not None and _shed_w is not None:
                    allowed = min(float(allowed), _shed_w)
                # (#1568) how long the slot still runs: with the allowance
                # it says whether a pause can be waited out
                remaining_s = max(
                    0.0, SLOT_S - float(self._peak_slot_tracker.elapsed_s))
                # …and what the slot is to land on: an allowance below it
                # says the slot so far runs above it
                aim_w = float(_aim_kw) * 1000.0
        except (AttributeError, TypeError, ValueError,
                ZeroDivisionError, ImportError):
            _LOGGER.warning(
                "Peak slot guard FAILED this cycle — the 15-minute peak cap "
                "is not being applied, and this is NOT the slider's MAX "
                "off-switch. Charging offers are uncapped until it recovers, "
                "and the battery holds that give the house to the meter stop "
                "covering it (#864/#1003).", exc_info=True,
            )
            allowed = None
            remaining_s = None
            aim_w = None
        self._peak_slot_allowed_w = allowed
        self._peak_slot_remaining_s = remaining_s
        self._peak_slot_aim_w = aim_w

    def _slot_ceiling_kw(self) -> Optional[float]:
        """(#1021) The limit the 15-minute slot allowance defends, or None.

        With a load manager: its limit in force (the user's, lowered by the
        operator's). Without one the slot guard was off before, and stays
        off — unless the operator's relay is on, whose limit holds anyway."""
        lm = getattr(self, "_load_manager", None)
        if lm is not None:
            # No except here: a broken accessor is a coding error, and the
            # allowance's caller logs it loudly (#864) rather than reading
            # it as the user's off-switch.
            if not lm._limit_active():
                return None
            return float(lm._active_target_kw())
        return self._operator_cap_kw()

    def _shed_ceiling_w(self, limit_kw: float) -> Optional[float]:
        """(#1559) The most a live offer may fill while the load manager
        sheds: ``limit − hysteresis``, the level it sheds back down to.

        ``None`` when the load manager does not shed (none, or switched
        off): no shed line, nothing to keep away from. A load manager that
        cannot say whether it sheds is taken as shedding — the lower number
        is the safe one. The hysteresis is the load manager's own, the one
        its restore uses; one that is not a number is the default, never a
        reason for the guard to fail.

        While it still holds loads shed for the peak, the load manager stays
        in SHEDDING from its WARNING level up (``warning_zone_keep_shedding``)
        and lets them back only below it. Then the line is the warning level
        less the hysteresis: a car at ``limit − hysteresis`` sat inside that
        band and went to its minimum until every load was back."""
        lm = getattr(self, "_load_manager", None)
        if lm is None:
            return None
        enabled = getattr(lm, "is_enabled", None)
        if callable(enabled) and not enabled():
            return None
        from ..consts.core import DEFAULT_PEAK_HYSTERESIS
        from .peak_guard import below_shed_trigger_w
        hyst = getattr(lm, "_hysteresis", None)
        if hyst is None:
            hyst = (getattr(self, "config", None) or {}).get(
                "peak_hysteresis", DEFAULT_PEAK_HYSTERESIS)
        try:
            hyst_kw = float(hyst or 0.0)
        except (TypeError, ValueError):
            hyst_kw = float(DEFAULT_PEAK_HYSTERESIS)
        if not math.isfinite(hyst_kw):
            hyst_kw = float(DEFAULT_PEAK_HYSTERESIS)
        line_w = below_shed_trigger_w(float(limit_kw) * 1000.0, hyst_kw)
        held = getattr(lm, "_devices_shed", None) or ()
        is_phase = getattr(lm, "_is_phase_shed", None)
        if any(not (callable(is_phase) and is_phase(d)) for d in held):
            warning_kw = float(lm._effective_levels()[0])
            if 0.0 < warning_kw < float(limit_kw):
                line_w = min(line_w, below_shed_trigger_w(
                    warning_kw * 1000.0, hyst_kw))
        return line_w

    def _battery_forced_grid_w(self, power: PowerReadings) -> float:
        """(#1069) Grid watts of a forced battery charge SEM is running.

        Only SEM's own: a pack the inverter charges by itself does not
        yield to the car, so it stays somebody else's draw. Only the grid
        share: the sun past the house reaches the pack before the meter.
        """
        adapters = getattr(self, "_battery_adapters", None) or {}
        if not any(getattr(a, "_sem_forced_charge", None) is True
                   or getattr(a, "_forcible_charging", False) is True
                   for a in adapters.values()):
            return 0.0
        charge_w = max(0.0, float(getattr(power, "battery_charge_power", 0.0) or 0.0))
        sun_left_w = max(0.0, float(getattr(power, "solar_power", 0.0) or 0.0)
                         - float(getattr(power, "home_consumption_power", 0.0) or 0.0))
        return max(0.0, charge_w - sun_left_w)

    def _build_fleet_cycle_state(
        self, power: PowerReadings, energy: Any,
    ) -> "FleetCycleState":
        """Build the per-cycle FleetCycleState that every charger's
        ``decide()`` sees this cycle.

        The single point of resolution for ALL fleet-level inputs:
        forecast_remaining, tariff_level, is_night, and the power
        readings + config snapshot. Both ``_build_charging_context``
        (for the primary view) and the multi-charger loop in
        ``_async_update_data`` consume this same object — so a new
        fleet input added here lands automatically in every charger's
        view, no per-call kwarg threading required.

        This eliminates the gap class that produced the v1.7 prep
        SOLAR_ONLY redirect / tariff_level / night-plan ordering
        regressions. The AST lint at
        ``tests/test_fleet_state_completeness.py`` keeps the
        invariant by forbidding any ``build_charger_view`` caller
        from bypassing this state.
        """
        from .charger_types import FleetCycleState

        # Forecast (dampened solar remaining today).
        forecast_remaining = 0.0
        try:
            forecast = available_forecast(self)
            if forecast is not None:
                forecast_remaining = self._forecast_tracker.apply_dampening(
                    forecast.forecast_remaining_today_kwh
                )
        except Exception:
            pass

        # Tariff price level (#524). The provider exposes ``get_price_level()``
        # (a PriceLevel enum) — there is NO ``current_level`` attribute, so the
        # old read of that non-existent attribute ALWAYS returned None. That
        # left FleetView.tariff_level dead for the whole EV decision layer:
        # solar_plus_cheap / min_plus_solar never saw their expensive windows,
        # so the daytime tariff pause never engaged. Read the canonical API and
        # take the enum's string value (same value the ``tariff_price_level``
        # sensor publishes via to_data()).
        tariff_level: Optional[str] = None
        try:
            provider = getattr(self, "_tariff_provider", None)
            if provider is not None and getattr(provider, "available", True):
                # (#994) through the one vocabulary: a level only exists
                # when a comparison stands behind it, so a flat tariff
                # threads None and every comparative consumer sees "unknown"
                # rather than "cheap".
                from .price_view import PriceView
                level = PriceView(provider).compared_level()
                level = getattr(level, "value", level)  # PriceLevel enum → str
                if isinstance(level, str):
                    tariff_level = level
                else:
                    # (#994) …and when there is none, thread the SAME word
                    # the sensor publishes. Leaving it None made every
                    # verdict reason say "no prices to compare" beside a
                    # sensor reading `flat` — one situation, two stories.
                    # Neither word is in the cheap or expensive set, so no
                    # decision changes.
                    from .price_signal import absence_word
                    tariff_level = absence_word(provider)
        except Exception:
            tariff_level = None

        # #576 — the home battery's slot in the ONE priority list + whether
        # it's under an explicit command this cycle. The EV reclaim gate
        # (energy_reclaim.ev_reclaims_battery_charge) compares each charger's
        # ev_priority against battery_priority, and never reclaims while the
        # battery is commanded (force/scheduled/arbitrage — U6).
        battery_priority: Optional[int] = None
        # Known whenever there's a live battery reading (not the card's latched
        # flag — this must be right from cycle 1). When SOC is momentarily
        # unavailable → None → the EV yields (matches the pre-#576 default of
        # subtracting battery_charge when SOC reads as 0).
        reg = getattr(self, "_device_registry", None)
        if reg is not None and getattr(power, "battery_soc", None) is not None:
            try:
                battery_priority = reg.battery_surplus_priority()
            except Exception:
                battery_priority = None

        # (#747) the peak posture, read the same way the surplus update
        # reads it — ONE vocabulary for both engines.
        try:
            _peak_state = (
                self._load_manager.get_state() if self._load_manager else None
            )
        except Exception:  # noqa: BLE001 — no LM yet (early startup)
            _peak_state = None
        # Enum → its string value; absent → "normal" (fresh install / LM off).
        _peak_state = str(getattr(_peak_state, "value", _peak_state)
                          or "normal").lower()

        # (#891) The house as the inverter measures it, beside SEM's own
        # figure, and the difference. PUBLISHED ONLY — nothing below reads
        # these, and ``home_consumption_power`` is untouched. Two dashboards
        # showing the same house disagreed; that was the complaint.
        from .house_meter import house_gap_w, read_house_meter
        _meter = read_house_meter(
            self.hass, self.config.get("house_power_sensor"))
        self._house_meter_w = _meter
        # (#1047) against the figure SEM SHOWS — held through a dark input
        _shown = getattr(power, "home_shown_w", None)
        self._house_meter_gap_w = house_gap_w(
            float(getattr(power, "home_consumption_power", 0.0) or 0.0)
            if _shown is None else float(_shown), _meter)

        # (#864) The slot-budget allowance — the PREVENTIVE peak bound.
        self._compute_peak_slot_allowance(power)

        # (#980) A timed pause that has run out hands the charge mode back
        # BEFORE this cycle's charger decisions read it.
        try:
            self._resume_expired_pauses()
        except Exception:  # noqa: BLE001 — a pause must not end a cycle
            _LOGGER.warning("resuming an expired charge pause failed (#980)",
                            exc_info=True)

        # (arc #921) one verdict per sink, computed here and nowhere else. The
        # export price is read with the SAME tri-state the forecast sell uses:
        # unreadable is a state, never 0, and never a closed meter.
        from .sink_verdicts import sink_verdicts
        _xr, _xr_known = None, False
        _prov = getattr(self, "_tariff_provider", None)
        try:
            if _prov is not None and hasattr(_prov, "get_current_export_rate"):
                _xr = float(_prov.get_current_export_rate())
                _xr_known = True
        except Exception:  # noqa: BLE001 — unreadable is a state, not 0
            _xr, _xr_known = None, False
        try:
            _ups = (getattr(_prov.get_tariff_data(), "upcoming_prices", None)
                    if _prov is not None else None)
        except Exception:  # noqa: BLE001
            _ups = None
        # (#1090) the threshold, and the value per slot once there is a value
        # to read; with neither, the closed window follows the level as before
        # — one gate for every export-value behaviour (``value_rules_active``)
        from ..tariff.value_layer import DEFAULT_EXPORT_VALUE_THRESHOLD
        _x_active = self._active_export_threshold()
        _x_thr = (DEFAULT_EXPORT_VALUE_THRESHOLD if _x_active is None
                  else _x_active)
        _x_at = None if _x_active is None else self._export_rate_at()
        try:
            _verdicts = sink_verdicts(
                now=dt_util.now(), tariff_level=tariff_level, upcoming=_ups,
                export_rate=_xr, export_rate_known=_xr_known,
                export_threshold=_x_thr, export_at=_x_at,
                export_guard_enabled=bool(self.config.get("export_guard_enabled", False)),
                house_sink_enabled=bool(self.config.get("battery_house_sink_enabled", False)),
                morning_window_enabled=bool(self.config.get("ev_morning_window_enabled", False)),
                departure=self._ev_departure_dt(),
                morning_hours=float(self.config.get("ev_morning_window_hours", 2.0) or 2.0),
                forecast_refills_pack=self._forecast_refills_pack(),
                # (#970) keep the battery for the peak limit — own switch;
                # nothing is read for it while the switch is off
                **self._peak_hold_inputs(power),
                # (#1439) keep it full until the cheap hours end — own switch
                keep_full=_keep_full_now(self),
                # (#1362) a one-price day under a two-rate tariff: keep the
                # pack for the next dear hour while the coming sun fits
                **_dear_hold_of(self, power).verdict_inputs(),
                # (#1506) a pack too small for every hour until the sun
                # refills it waits in the hours below its cut price
                **_save_inputs(self, power),
            )
            self._note_peak_hold(_verdicts.get("house"))
        except Exception:  # noqa: BLE001 — a verdict bug must not kill a cycle
            _LOGGER.warning("sink verdicts FAILED this cycle — every sink reads "
                            "OPEN until it recovers (arc #921)", exc_info=True)
            _verdicts = {}
        self._sink_verdicts = _verdicts
        # (#955) The guard reads THIS cycle's grid verdict, so it ticks after
        # the verdicts exist — not beside `_compute_peak_slot_allowance`,
        # where symmetry with the peak guard would have fed it yesterday's
        # answer. Still only a tick: no decision, no write.
        self._compute_export_command(power)
        # (#1580) SEM's own current step the meter shows and the charger's
        # reading not yet — read by the slot guard and the house figures
        _own_step = _own_step_by_charger(self, power, time.monotonic())
        return FleetCycleState(
            power=power,
            config=self.config,
            peak_state=_peak_state,
            peak_slot_allowed_w=self._peak_slot_allowed_w,
            peak_slot_remaining_s=(
                getattr(self, "_peak_slot_remaining_s", None)
                if self._peak_slot_allowed_w is not None else None),
            peak_slot_aim_w=(
                getattr(self, "_peak_slot_aim_w", None)
                if self._peak_slot_allowed_w is not None else None),
            battery_forced_grid_w=self._battery_forced_grid_w(power),
            is_night=self.time_manager.is_night_mode(),
            tariff_level=tariff_level,
            # (#1417) a charger on its own tariff reads its own level
            charger_tariff_levels=_charger_tariff_levels(self),
            forecast_remaining_kwh=float(forecast_remaining),
            # (#778) Tonight's budget, computed a step earlier from measured
            # inputs. 0.0 until the evidence exists — never a guess.
            battery_spendable_kwh=float(
                (getattr(self, "_planning_evidence", None) or {})
                .get("battery_spendable_kwh") or 0.0),
            # (#878) The ceiling that rides beside that budget. Deliberately
            # NOT `or 0.0` like its neighbour: None means "no budget was
            # computed" and must fall back to the configured buffer, whereas
            # 0.0 would read as a floor of zero and license draining the pack
            # to empty. The sibling can safely coerce because 0 kWh spendable
            # is a real answer; here it is the dangerous one.
            dynamic_floor_pct=(
                (getattr(self, "_planning_evidence", None) or {})
                .get("battery_dynamic_floor_pct")),
            battery_priority=battery_priority,
            battery_commanded=self._battery_commanded(),
            curtailment_grant_w=self._absorb_grant_w(power),
            sink_verdicts=_verdicts,
            export_command=getattr(self, "_export_command", None),
            export_guard_enabled=bool(self.config.get("export_guard_enabled", False)),
            morning_window_open=bool(
                getattr(_verdicts.get("ev"), "state", "") == "open"
                and self.config.get("ev_morning_window_enabled", False)),
            # (#1025) the battery boost running this cycle, if any
            boost_charger_id=getattr(
                getattr(self, "_battery_boost", None), "charger_id", None),
            boost_floor_soc=getattr(
                getattr(self, "_battery_boost", None), "floor_soc", None),
            own_step_w=_own_step,
            house_own_step_w=_house_shift_w(
                _own_step, held=bool(getattr(self, "_home_hold_active", False)),
                clamped_w=float(getattr(power, "home_residual_clamped_w", 0.0) or 0.0)),
        )

    def _absorb_grant_w(self, power: PowerReadings) -> float:
        """(#1080) The closed-meter grant for the car, through the fleet
        state's one surplus seam. Only while the value rules
        are in force (``_active_export_threshold``): without them the meter
        closes on a negative price as before and nothing changes. Prices
        are read through the tariff provider, as the verdicts read them."""
        self._absorb_last = {"grant_w": 0.0}
        try:
            if not self.config.get("ev_absorb_grid_fill", False):
                return 0.0       # opt-in (#1080): off buys nothing from the grid
            if self._active_export_threshold() is None:
                return 0.0
            _gv = (getattr(self, "_sink_verdicts", None) or {}).get("grid_export")
            if getattr(_gv, "state", "open") != "closed":
                return 0.0
            from .curtailment import absorb_grant_w, solar_mode_floor
            from .ev_phases import running_phases
            prov = getattr(self, "_tariff_provider", None)
            wants_solar, floor_w = solar_mode_floor(   # (#1476) phases now
                self.hass, self.config,
                phases_for=lambda cid, cfg: running_phases(self, cid, cfg))
            # The import price must be READ, not guessed: a dead price entity
            # falls back to a cached average or the configured default, and
            # "could not ask" is not "worth it" (#925, review of #1080).
            _import = prov.get_current_import_rate()  # type: ignore[union-attr]  # a None raises and is caught below
            if getattr(prov, "_last_price_source", None) != "entity":
                _import = None
            grant = absorb_grant_w(
                closed=True,
                ev_connected=bool(power.ev_connected),
                wants_solar=wants_solar,
                solar_w=float(power.solar_power or 0.0),
                home_w=float(power.home_consumption_power or 0.0),
                battery_charge_w=float(power.battery_charge_power or 0.0),
                floor_w=floor_w,
                export_value=prov.get_current_export_rate(),  # type: ignore[union-attr]  # a None raises and is caught below
                import_price=_import)
            self._absorb_last = {"grant_w": round(grant),
                                 "floor_w": round(floor_w)}
            return grant
        except Exception:  # noqa: BLE001 — a grant must never break a cycle
            return 0.0

    def _battery_commanded(self) -> bool:
        """True iff the home battery is under an explicit charge/discharge
        command (force_charge / scheduled / arbitrage). A commanded battery is
        honored, never reclaimed (#576 U6).

        Read by TWO callers with DIFFERENT timing — both correct:
        - ``_build_fleet_cycle_state`` (Step 6, BEFORE the battery pipeline):
          reads the PREVIOUS cycle's decision — the committed hardware state
          going into this cycle. The EV must decide before the battery runs, so
          guarding on last cycle's command is right (the battery is still under
          it).
        - the surplus/loads block (Step 8, AFTER battery control at 7.5c+d):
          reads THIS cycle's decision.
        Reads ``_last_battery_decisions`` (intent stored as its ``.value``
        string). ``scheduled`` night charge emits ``force_charge`` — covered,
        no U6 leak. (#1569 review) A forced op the battery cannot take
        (``unsent``) still counts: the user asked for the charge, so its sun
        stays the battery's."""
        decisions = getattr(self, "_last_battery_decisions", None) or {}
        return any(
            d.get("intent") in ("force_charge", "force_discharge")
            for d in decisions.values()
        )

    #: (#1436) the battery session's number fields, as saved
    _BATTERY_SESSION_NUMBERS = ("duration_minutes", "energy_kwh", "avg_power_w")

    def _save_battery_session_state(self) -> None:
        """(#1436) Keep the battery session for a restart, as the car's
        (#282). Lost, a restart cut it to 0 mid-session and its average
        power started again."""
        if not self._storage:
            return
        bs = self._battery_session
        state = {name: getattr(bs, name) for name in self._BATTERY_SESSION_NUMBERS}
        state.update(active=bool(bs.active), session_type=bs.session_type,
                     start_time=bs.start_time,
                     saved_at=dt_util.utcnow().isoformat())
        self._storage.set_battery_session_state(state)

    def _restore_battery_session_state(self) -> None:
        """(#1436) The saved battery session, if it is whole. The idle and
        flip counts start again: a session idle across the restart ends
        after its idle cycles, as before.

        A session saved longer ago than those idle cycles comes back ended:
        SEM did not see the battery while it was down, so the session cannot
        go on, and its duration and average power would count the outage.
        Its figures stay for display; the next session starts anew.

        (#1522) A record from an older version also holds the session's
        solar share, cost and savings; they are not read."""
        if not self._storage:
            return
        saved = self._storage.get_battery_session_state()
        kind = saved.get("session_type")
        start = saved.get("start_time")
        if kind not in ("charge", "discharge", "idle") or not (
                start is None or isinstance(start, str)):
            return
        numbers = {}
        for name in self._BATTERY_SESSION_NUMBERS:
            value = saved.get(name, 0.0)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value):
                return
            numbers[name] = float(value)
        active = saved.get("active") is True
        if active:
            saved_at = saved.get("saved_at")
            at = dt_util.parse_datetime(saved_at) if isinstance(saved_at, str) else None
            interval = getattr(getattr(self, "update_interval", None),
                               "total_seconds", lambda: 10.0)()
            gap = BATTERY_SESSION_IDLE_CYCLES * max(float(interval), 1.0)
            if at is None or at.tzinfo is None or (
                    dt_util.utcnow() - at).total_seconds() > gap:
                active = False
        self._battery_session = BatterySessionData(
            active=active, session_type=kind, start_time=start, **numbers)
        self._battery_session_idle_count = 0
        self._battery_session_opposite_count = 0

    def _restore_ev_session_state(self) -> None:
        """Restore EV session state from storage on startup.

        Persists more than the session_active flag now (#282 follow-up): the
        whole SessionData record (energy, source split, start time, cost) gets
        round-tripped so an HA restart mid-session no longer wipes the meter
        and creates a phantom "new session" with 0 kWh. The previous code only
        persisted the active flag, so on restart _session_data was rebuilt
        empty and the next cycle started a brand-new SessionData — visible to
        the user as a session counter that resets to 0 mid-charge.
        """
        if not self._storage:
            return
        state = self._storage.get_ev_session_state()
        if not state:
            return
        # (#1538) at a restart no charger exists yet: keep the rows
        from .restart_hold import keep_saved_rows
        keep_saved_rows(self, state)

        from .types import SessionData

        def _restore_session_data(saved: dict[str, Any]) -> SessionData:
            return SessionData(
                active=saved.get("session_active", False),
                start_time=saved.get("start_time"),
                duration_minutes=saved.get("duration_minutes", 0.0),
                energy_kwh=saved.get("energy_kwh", 0.0),
                solar_energy_kwh=saved.get("solar_energy_kwh", 0.0),
                grid_energy_kwh=saved.get("grid_energy_kwh", 0.0),
                battery_energy_kwh=saved.get("battery_energy_kwh", 0.0),
                solar_share_pct=saved.get("solar_share_pct", 0.0),
                cost_chf=saved.get("cost_chf", 0.0),
                co2_kg=float(saved.get("co2_kg", 0.0) or 0.0),
                avg_power_w=saved.get("avg_power_w", 0.0),
                energy_source=saved.get("energy_source", "sem_estimate"),
                meter=dict(saved.get("meter") or {}),
            )

        # Multi-charger (#112): restore all chargers
        if self._ev_devices:
            per_charger = state.get("chargers", {})
            for cid, ev_dev in self._ev_devices.items():
                cstate = per_charger.get(cid, state if cid == next(iter(self._ev_devices)) else {})
                ev_dev._session_active = cstate.get("session_active", False)
                ev_dev._current_setpoint = cstate.get("current_setpoint", 0.0)
                # Restore the full SessionData (#282) — energy_kwh, source
                # split, start_time, cost. Without this the next cycle's
                # _update_session_tracking sees `not _session_data.active`
                # and starts a brand-new SessionData mid-charge.
                self._session_data_per_charger[cid] = _restore_session_data(cstate)
                _LOGGER.info(
                    "Restored EV session for %s: active=%s, setpoint=%.0fA, %.2fkWh",
                    ev_dev.name, ev_dev._session_active, ev_dev._current_setpoint,
                    self._session_data_per_charger[cid].energy_kwh,
                )
            # Seed the primary _session_data so legacy callers reading it
            # directly see the restored values too.
            primary_cid = next(iter(self._ev_devices))
            self._session_data = self._session_data_per_charger[primary_cid]
        elif self._ev_device:
            ev = self._ev_device
            ev._session_active = state.get("session_active", False)
            ev._current_setpoint = state.get("current_setpoint", 0.0)
            self._session_data = _restore_session_data(state)
            _LOGGER.info(
                "Restored EV session: active=%s, setpoint=%.0fA, %.2fkWh",
                ev._session_active, ev._current_setpoint, self._session_data.energy_kwh,
            )
        # #589 — restore stability timers so a deep-deficit countdown that was
        # in progress before the restart resumes from the correct elapsed time
        # rather than being reset to 0 (which would re-arm a full grace window
        # and allow the battery to drain for the full 45 s again).
        # The stability timers are at the top level of the blob (fleet-wide).
        # Be fully defensive: any error → skip, never raise.
        # (#1381) a guard stop SEM still owes a hand-back survives a restart
        try:
            from . import charger_owner as _owner_restore
            _owner_restore.from_store(self, state.get("guard_stops"))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("guard_stops restore failed, skipping", exc_info=True)
        try:
            stability_blob = state.get("stability_timers")
            if stability_blob is not None:
                self._charge_stability.restore_timers(stability_blob, time.monotonic())
        except Exception:  # noqa: BLE001
            _LOGGER.debug("restore_timers failed, skipping timer rebase", exc_info=True)
        self._ev_last_change_time = None

    async def _flush_guard_stops(self) -> None:
        """(2.3.0 review) A guard-stop record was made, changed or released:
        write it to disk NOW. ``_save_ev_session_state`` only sets it in
        memory and the disk write is throttled to 120 s, so a hard crash in
        that window left a yielded charger stopped with no record to undo.
        Only these changes pay for a write; every other session value keeps
        the throttle."""
        if not self._storage:
            return
        self._save_ev_session_state()
        try:
            await self._storage.async_save_daily()
        except Exception as e:  # noqa: BLE001 — a failed write never breaks the cycle
            _LOGGER.warning("Could not save the guard-stop record now: %s", e)

    def _save_ev_session_state(self) -> None:
        """Persist EV session state to storage."""
        if not self._storage:
            return

        # #589 — snapshot the charge-stability timers so that on restart
        # a deep-deficit countdown resumes from where it was rather than
        # re-arming a full fresh grace window (the battery-drain bug).
        # Stability timers are fleet-wide (one ChargeStability instance),
        # so they are stored at the top level of the blob, not per-charger.
        stability_snapshot = self._charge_stability.snapshot_timers(time.monotonic())
        from . import charger_owner as _owner_store

        # Multi-charger (#112): save all chargers
        if self._ev_devices:
            from .restart_hold import saved_fields as _wait_fields
            per_charger = {}
            for cid, ev_dev in self._ev_devices.items():
                sd = self._session_data_per_charger.get(cid)
                per_charger[cid] = self._serialize_session_state(
                    ev_dev._session_active, ev_dev._current_setpoint, sd,
                )
                per_charger[cid].update(_wait_fields(self, cid))    # (#1538)
            # Also save primary charger at top level for backward compat with
            # older releases that read the top-level keys without traversing
            # the "chargers" dict.
            primary_cid = next(iter(self._ev_devices))
            primary_dev = self._ev_devices[primary_cid]
            primary_sd = self._session_data_per_charger.get(primary_cid)
            self._storage.set_ev_session_state({
                **self._serialize_session_state(
                    primary_dev._session_active, primary_dev._current_setpoint, primary_sd,
                ),
                "chargers": per_charger,
                "stability_timers": stability_snapshot,
                "guard_stops": _owner_store.to_store(self),   # (#1381)
            })
        elif self._ev_device:
            ev = self._ev_device
            self._storage.set_ev_session_state({
                **self._serialize_session_state(
                    ev._session_active, ev._current_setpoint, self._session_data,
                ),
                "stability_timers": stability_snapshot,
                "guard_stops": _owner_store.to_store(self),   # (#1381)
            })

    def _serialize_session_state(
        self, session_active: bool, current_setpoint: float, sd: SessionData | None,
    ) -> dict[str, Any]:
        """Build a storage-safe dict for one charger's session state (#282).

        Persists more than session_active/current_setpoint now: the full
        SessionData record so an HA restart mid-charge doesn't reset the
        session meter to 0. ``sd`` may be None for chargers that have not
        had a session yet — emit only the always-on fields in that case.
        """
        payload = {
            "session_active": session_active,
            "current_setpoint": current_setpoint,
        }
        if sd is not None:
            payload.update(cast("dict[str, Any]", {
                "start_time": sd.start_time,
                "duration_minutes": sd.duration_minutes,
                "energy_kwh": sd.energy_kwh,
                "solar_energy_kwh": sd.solar_energy_kwh,
                "grid_energy_kwh": sd.grid_energy_kwh,
                "battery_energy_kwh": sd.battery_energy_kwh,
                "solar_share_pct": sd.solar_share_pct,
                "cost_chf": sd.cost_chf,
                "co2_kg": getattr(sd, "co2_kg", 0.0),
                "avg_power_w": sd.avg_power_w,
                "energy_source": getattr(sd, "energy_source", "sem_estimate"),
                "meter": dict(getattr(sd, "meter", None) or {}),
            }))
        return payload

    def _update_per_charger_detector_energy(
        self, cid: str, charger_power: float, interval_hours: float,
    ) -> None:
        """Feed the per-charger taper detector its own energy increment (#318).

        Mirrors what ``self._ev_taper_detector.update_energy(...)`` does
        for the primary detector — but per-charger, so each charger's
        ``_energy_since_full`` tracks its own session. Without this,
        every per-charger detector stays at 0 → ``get_virtual_soc()``
        returns the same default (100 %) for every charger → dashboard
        shows identical SOC across the fleet.

        Uses each charger's own ``ev_total_energy_sensor`` HW counter
        when configured (drift-free); falls back to incremental-only
        tracking when not (same behaviour the primary detector had for
        installs without a hardware counter).

        No-op when ``charger_power <= 0`` (idle) — matches the legacy
        per-charger ``update()`` gating at the call site.
        """
        if charger_power <= 0:
            return
        detector = self._ev_taper_detectors.get(cid)
        if detector is None:
            return
        per_charger_cfg: dict[str, Any]
        per_charger_cfg = next(
            (c for c in (self.config.get("ev_chargers") or [])
             if c.get("id") == cid), {}
        ) or {}
        per_increment = charger_power * interval_hours / 1000
        per_hw_total = None
        per_hw_entity = per_charger_cfg.get("ev_total_energy_sensor")
        # (#639) legacy configs carry only the TOP-LEVEL counter: it belongs
        # to the PRIMARY charger by the auto-fill convention (__init__), so
        # fall back for the primary only — never for siblings (that would be
        # the cross-contamination this fix removes).
        if not per_hw_entity:
            _primary = (self.config.get("ev_chargers") or [{}])[0].get("id")
            if cid == _primary:
                per_hw_entity = self.config.get("ev_total_energy_sensor")
        if per_hw_entity:
            hw_state = self.hass.states.get(per_hw_entity)
            if hw_state and hw_state.state not in ("unknown", "unavailable"):
                try:
                    per_hw_total = finite_float(hw_state.state)
                except (ValueError, TypeError):
                    pass
        detector.update_energy(per_increment, per_hw_total)

    def _charger_power_w(self, cid: str, power: PowerReadings | None, ev_dev: Any = None) -> float:
        """(#643) THIS charger's draw for coordinator-side consumers.

        Canonical read: the cycle's ``power.ev_power_per_charger[cid]`` —
        already median-of-3 smoothed and unit-normalized by the sensor
        reader (UDP-polled chargers blip to 0 for a cycle mid-charge; the
        raw entity is exactly the signal the rest of the system rejects
        as noise). Falls back to a raw entity read ONLY when the
        per-charger dict has no entry for this cid (legacy top-level-sensor
        configs never populate it — see sensor_reader misconfig note).

        Replaces three hand-rolled ``hass.states.get(power_entity_id)``
        blocks that each had their own kW rule and no blip filter (the
        class-3 sanctioned-accessor bypass, coordinator flavour of
        ``_this_charger_power``).
        """
        per = (getattr(power, "ev_power_per_charger", None) or {}) if power is not None else {}
        if cid in per:
            return float(per[cid] or 0.0)
        dev = ev_dev if ev_dev is not None else self._ev_devices.get(cid)
        eid = getattr(dev, "power_entity_id", None)
        if not eid:
            return 0.0
        pstate = self.hass.states.get(eid)
        if not pstate or pstate.state in ("unknown", "unavailable"):
            return 0.0
        # #641 — one shared rule. The non-numeric DEBUG line is kept: it is the
        # #259 diagnostic, and units.py returns the default silently.
        w = power_state_to_watts(pstate)
        if w is None:
            _LOGGER.debug(
                "Charger %s power not numeric: %r (#259)",
                cid, getattr(pstate, "state", None),
            )
            return 0.0
        return w

    # Guard against an absurd catch-up after a long outage. The decay itself
    # is already clamped at battery capacity (``apply_daily_decay`` caps
    # ``energy_since_full``), so this only bounds the loop and the log noise.
    MAX_DECAY_CATCHUP_DAYS = 7

    def _record_source_ledgers(
        self, now_time: Any, energy: Any, today_s: str, today: date, dark_min: float = 0.0,
    ) -> None:
        """(#822) Score every installed forecast source against reality.

        One ``ForecastLedger`` per source, settled from the same actual as the
        active one, so ``trust()`` answers "how good is THIS source on THIS
        roof" with the maths #778 already proved out. No new statistics, no
        normalisation, and nothing here re-points the reader — comparing a
        source must not change which one is in use.
        """
        from datetime import timedelta

        from .forecast_ledger import ForecastLedger

        reader = getattr(self, "_forecast_reader", None)
        if reader is None or not hasattr(reader, "peek_sources"):
            return

        ledgers = getattr(self, "_source_ledgers", None)
        if ledgers is None:
            raw = {}
            if self._storage is not None:
                try:
                    raw = self._storage.get_source_ledgers_state() or {}
                except Exception:  # noqa: BLE001
                    raw = {}
            ledgers = {name: ForecastLedger.from_dict(state or {})
                       for name, state in raw.items()}
            self._source_ledgers = ledgers

        actual = getattr(energy, "daily_solar", None)

        seen = reader.peek_sources()
        for name in seen:
            led = ledgers.get(name)
            if led is None:
                led = ledgers[name] = ForecastLedger()
            if actual is not None and led.settle_day(today_s, actual, dark_min):
                self._persist_source_ledgers(ledgers)

        # Record the horizons once a day, and only once SUCCESSFULLY — the
        # same rule the active ledger learned the hard way (#778): marking the
        # day done before anything was written burns it permanently.
        if getattr(self, "_source_ledger_day", None) == today_s:
            return
        recorded = 0
        for name, values in seen.items():
            led = ledgers[name]
            for horizon, key in ((0, "today_kwh"), (1, "tomorrow_kwh")):
                value = values.get(key)
                # 0.0 means "this source does not publish that far"; recording
                # it would teach the ledger a lie.
                if value:
                    led.record(str(today + timedelta(days=horizon)),
                               horizon, value)
                    recorded += 1
        if not recorded:
            return
        self._source_ledger_day = today_s
        if self._storage is not None:
            try:
                self._storage.set_source_ledgers_state(
                    {n: l.to_dict() for n, l in ledgers.items()})
            except (AttributeError, TypeError, ValueError) as err:
                _LOGGER.warning("source ledgers not persisted: %s", err)
        _LOGGER.info(
            "#822 source ledgers: recorded %d horizon(s) across %d source(s) "
            "for %s — %s",
            recorded, len(seen), today_s,
            {n: v.get("today_kwh") for n, v in seen.items()},
        )

    def _persist_source_ledgers(self, ledgers: dict[str, Any]) -> None:
        """(#1022) A dark mark must survive a restart (the reader's count
        does not), so it is written when set."""
        if self._storage is None:
            return
        try:
            self._storage.set_source_ledgers_state(
                {n: l.to_dict() for n, l in ledgers.items()})
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.warning("source ledgers not persisted: %s", err)

    def _persist_forecast_ledger(self, led: Any) -> None:
        """(#1022) Same, for the active ledger."""
        if self._storage is None:
            return
        try:
            self._storage.set_forecast_ledger_state(led.to_dict())
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.warning("forecast ledger not persisted: %s", err)

    def _solar_day_counts(self, power: PowerReadings) -> bool:
        """(#1022) Does today still count for the learners? Same rule as
        the ledgers: dark minutes over the limit, or a persisted dark mark
        from before a restart, and it does not.

        (#1569) The minutes and the mark are of ONE day: the reading's own
        date, the date the tracker files today under. SEM's day clock
        (#645) answers only for a reading that names no date; on the first
        cycle after midnight that clock still names yesterday."""
        from .forecast_ledger import DARK_DAY_MAX_MIN, dark_minutes_on

        led = getattr(self, "_forecast_ledger", None)
        _day = (getattr(power, "solar_downtime_day", None)
                or getattr(self, "_tracker_date", None))
        dark = dark_minutes_on(power, "" if _day is None else str(_day))
        marked = led is not None and _day is not None and led.is_dark(str(_day))
        return dark <= DARK_DAY_MAX_MIN and not marked

    def source_accuracy(self) -> dict[str, Any]:
        """(#822) Per-source trust, for the card and the diagnostics.

        ``None`` for a source with too few settled days — the ledger refuses
        to score on thin evidence and that refusal must reach the user rather
        than being rendered as a confident number.
        """
        out = {}
        for name, led in (getattr(self, "_source_ledgers", None) or {}).items():
            try:
                out[name] = {
                    "trust_today": led.trust(0),
                    "trust_tomorrow": led.trust(1),
                    "settled_days": len(getattr(led, "_days", {}) or {}),
                }
            except Exception:  # noqa: BLE001
                continue
        return out

    def source_recommendation(self) -> Optional[dict[str, Any]]:
        """(#822) The installed source closest for this roof, or None.

        Advice only: the user's pick stays the lever, so nothing here
        re-points the reader.
        """
        from .forecast_ledger import recommend_source

        reader = getattr(self, "_forecast_reader", None)
        current = getattr(reader, "source", None)
        ledgers = getattr(self, "_source_ledgers", None) or {}
        if not current or not ledgers:
            return None
        try:
            return recommend_source(
                # (#645) SEM's own day clock, not a second one
                ledgers, current, today=str(getattr(self, "_tracker_date", "") or "") or None)
        except Exception:  # noqa: BLE001
            return None

    def _record_completed_month(self, today: date) -> None:
        """(#867) Record the month that just ended, exactly once.

        ``PVPerformanceAnalyzer.record_monthly`` had thirteen call sites and
        every one of them was a test. Nothing in production had ever recorded
        a month, so ``_monthly_history`` was empty on every install, so
        ``_estimate_degradation`` returned 0.0 forever and the card showed
        "unknown" on systems with years of production. The unit tests passed
        throughout — they called the recorder themselves.

        Runs on the per-cycle path, so it must be idempotent: ``has_month``
        is what stops a month being appended once per cycle for a month, which
        would push the 36-entry window down to a single repeated month.

        A month with no recorded production is SKIPPED rather than stored as
        zero. Zero is indistinguishable from "the accumulator was swept before
        we looked", and a fabricated zero reads as total system failure when
        next year's same month is compared against it.
        """
        analyzer = getattr(self, "_pv_analyzer", None)
        calc = getattr(self, "_energy_calculator", None)
        if analyzer is None or calc is None:
            return
        try:
            last_month_end = today.replace(day=1) - timedelta(days=1)
            if analyzer.has_month(last_month_end.year, last_month_end.month):
                return
            total = float(calc.monthly_total_for("solar", last_month_end) or 0.0)
            if total <= 0:
                return
            analyzer.record_monthly(
                last_month_end.year, last_month_end.month, total)
            if self._storage is not None:
                self._storage.set_pv_performance_state(analyzer.export_state())
            _LOGGER.info(
                "PV degradation: recorded %s-%02d at %.1f kWh (%d month(s) of "
                "history; %d needed for a verdict)",
                last_month_end.year, last_month_end.month, total,
                len(analyzer.get_monthly_history()), 13,
            )
        except (AttributeError, TypeError, ValueError) as err:
            _LOGGER.debug("Monthly PV performance not recorded: %s", err)

    def _run_due_daily_decay(self, now_time: datetime, today_date: date, power: PowerReadings) -> None:
        """Run the virtual-SOC daily decay if it hasn't run yet today (#645).

        The decay used to be a side effect of the hour-bucket rollover, gated
        on ``_tracker_date``. That date is re-initialised to *today* in
        ``__init__`` on purpose — "so restarts don't re-apply daily decay" —
        and the trade-off was deliberate: never decay twice, at the cost of
        not decaying at all when a restart spans midnight. Only one of those
        two is actually required. Persisting the date the decay LAST RAN
        separates them:

        * restart later the same day → last-decay is today → no decay (the
          no-double-decay property the original comment was protecting);
        * restart spanning midnight → last-decay is yesterday → the decay
          fires once, where it used to be skipped;
        * fresh install / no persisted date → adopt today and don't decay
          (a brand-new detector has no ``last_full_timestamp`` anyway).

        A multi-day outage catches up one decay per missed day, bounded by
        ``MAX_DECAY_CATCHUP_DAYS``. Erring toward *more* decay is the safe
        direction: an under-decayed virtual SOC reads "still nearly full" and
        silently skips a night charge the car needed, while an over-decayed
        one at worst schedules a charge that tapers out early. Every catch-up
        day is charged the SAME predicted consumption (the predictor is asked
        about today, not about each missed weekday) — deliberately, since the
        alternative is inventing per-day history SEM never observed, and the
        result is clamped at battery capacity anyway.
        """
        if self._last_decay_date is None:
            # Nothing persisted (fresh install, or storage restore hasn't run
            # yet on the very first cycle). Adopt today without decaying.
            self._last_decay_date = today_date
            self._persist_last_decay_date()
            return

        if self._last_decay_date >= today_date:
            return

        missed = (today_date - self._last_decay_date).days
        runs = min(missed, self.MAX_DECAY_CATCHUP_DAYS)
        if missed > runs:
            _LOGGER.info(
                "Day rollover: %d days since the last virtual-SOC decay, "
                "applying %d (capped)", missed, runs,
            )
        for _ in range(runs):
            self._apply_daily_taper_decay(now_time, power)
        self._last_decay_date = today_date
        self._persist_last_decay_date()

    def _restore_last_decay_date(self) -> None:
        """Load ``_last_decay_date`` from storage at first refresh (#645).

        A method rather than three inline lines so the restore is testable
        on its own — the ordering pin (restore before the rollover check) is
        a source assertion, but "a stored date actually lands as a ``date``"
        has to be exercised, not read.
        """
        stored = self._storage.get_last_decay_date()  # type: ignore[union-attr]  # a None raises and is caught below
        if not stored:
            return
        try:
            self._last_decay_date = date.fromisoformat(stored)
        except ValueError:
            _LOGGER.debug("Ignoring malformed last_decay_date %r", stored)

    def _persist_last_decay_date(self) -> None:
        """Write ``_last_decay_date`` through to storage (#645).

        Writes through IMMEDIATELY rather than riding the batched save. The
        batched one uses ``async_delay_save``, which re-arms its timer on every
        call — under the continuous update loop that means it only ever fires
        at a clean shutdown (see ``async_save_daily_throttled``'s note). A
        value whose entire purpose is to survive a restart cannot be persisted
        by a mechanism that only runs at a graceful one. Cheap: at most one
        write per day. Live-caught on HA-TEST — the key was absent from the
        store ten minutes after deploy.
        """
        try:
            self._storage.set_last_decay_date(self._last_decay_date.isoformat())  # type: ignore[union-attr]  # a None raises and is caught below
            self.hass.async_create_task(self._storage.async_save_energy_now())  # type: ignore[union-attr]  # a None raises and is caught below
        except Exception as e:
            # Bookkeeping only — never take down the update cycle for it. The
            # cost of losing this write is one repeated decay after the next
            # restart, so WARNING (not DEBUG): it is rare, once-a-day, and
            # explains a virtual SOC that dropped twice.
            _LOGGER.warning("Could not persist last decay date: %s", e)

    def _apply_daily_taper_decay(self, now_time: Any, power: PowerReadings) -> None:
        """Day-rollover virtual-SOC decay, PER charger (#106, #648).

        While a car is away SEM can't see it being driven, so at each day
        rollover the taper detector's ``energy_since_full`` is advanced by the
        predicted daily consumption — that's what keeps the virtual SOC from
        reading "still full from Sunday" all week.

        It used to run through the ``_ev_taper_detector`` property, which
        resolves the PRIMARY detector only, gated on the FLEET
        ``power.ev_connected``. Two ways that goes wrong on a multi-charger
        install (ledger class 3, fleet-read-for-one):

        * **Secondary detectors never decayed at all.** Car 2 charges full on
          Sunday and drives all week; its detector still believes ~100 %. That
          is load-bearing, not cosmetic: ``_resolve_charger_soc`` falls back to
          the per-charger virtual SOC when the real SOC entity is offline, so
          ``build_night_target_map`` computes remaining ≈ 0 and silently skips
          a night charge that was needed.
        * **One plugged car suppressed decay for every other car.** The fleet
          gate is true while ANY charger is connected, so car 2 sitting plugged
          in overnight froze car 1's virtual SOC too.

        Each detector is now gated on its OWN
        ``_last_ev_connected_per_charger[cid]`` — the same per-charger
        connection state published as ``charger_<cid>_connected``.
        """
        detectors = dict(getattr(self, "_ev_taper_detectors", None) or {})
        if detectors:
            connected = getattr(self, "_last_ev_connected_per_charger", None) or {}
            targets = [
                (cid, det) for cid, det in detectors.items()
                if det is not None and not connected.get(cid, False)
            ]
        else:
            # Legacy / pre-first-loop: one default detector and no per-charger
            # connection state to consult, so the fleet flag IS this charger's.
            # FLEET-READ: single-detector install — no per-charger state exists.
            targets = (
                [] if power.ev_connected
                else [(None, self._ev_taper_detector)]
            )

        targets = [(cid, det) for cid, det in targets if det is not None
                   and det.last_full_timestamp]
        if not targets:
            return

        # (#1132) The fleet prediction learns the TOTAL of all chargers: it
        # is one car's use only when there is one car. With more, each car
        # drops by its own learned use (0 until it has days → its own
        # daily target below).
        fleet = self._predictor.predict_ev_consumption_tomorrow(now_time)
        configured = (getattr(self, "config", None) or {}).get("ev_chargers") or []
        one_car = max(len(detectors), len(configured)) <= 1
        temp_factor = EVTaperDetector.temperature_correction_factor(
            self._read_outdoor_temperature()
        )
        from ..consts.ev_charge_modes import at_least_kwh
        for cid, det in targets:
            if cid is not None:
                _LOGGER.debug("Day rollover: decaying virtual SOC for %s", cid)
            predicted = (
                fleet if one_car or cid is None
                else self._predictor.predict_car_ev_consumption_tomorrow(
                    now_time, cid)
            )
            # (#1127) each car falls back to its own daily target
            # (#1539: from the one reader of "At least")
            # An entry without an id is known by its place (#1127).
            own = next((c for i, c in enumerate(configured) if isinstance(c, dict)
                        and cid in (None, c.get("id") or f"ev_charger_{i}")), None)
            fallback = at_least_kwh(getattr(self, "config", None), own)
            det.apply_daily_decay(predicted, fallback, temp_factor)

    def _read_outdoor_temperature(self) -> float:
        """Read outdoor temperature from weather entity or configured sensor.

        Used for temperature-corrected EV consumption prediction (#106).
        Falls back to 15°C (spring-like) if no weather data available.
        """
        temp = self._outdoor_temperature_or_none()
        return 15.0 if temp is None else temp  # Safe default

    def _finish_fleet_session(self, power: PowerReadings) -> None:
        """Reset the primary detector on the fleet disconnect. (#1024) The
        session RECORD is not written here: ``ev_control.
        _update_session_tracking`` writes it where the session ends, per
        charger."""
        if self._last_ev_connected and not power.ev_connected:
            if self._session_data.energy_kwh > 0:
                # (#1405) the first charger's own car level ends its
                # detector's session, never another car's
                devices = getattr(self, "_ev_devices", None)
                primary = next(iter(devices)) if devices else None
                self._ev_taper_detector.on_session_end(
                    self._session_data.energy_kwh,
                    end_soc=self._own_vehicle_soc(primary),
                )
            self._ev_taper_detector.reset_session()

    #: (#1082) how often the crawler looks again for an outdoor sensor
    _OUTDOOR_TEMP_RESCAN_S = 600

    def _outdoor_temperature_or_none(self) -> Optional[float]:
        """(#1082) THE outdoor temperature, in °C, or None — the one source
        the car taper, the battery night record, the snow flag and the
        home-load forecast all read.

        Order: the user's pick (``outdoor_temperature_entity``, a sensor or
        a weather entity); else the crawler's outdoor thermometer (found by
        what it says about itself — never a brand); else the first real
        weather entity (``weather.forecast_*`` never). None when nothing
        reads: a made-up value is wrong for a snow flag, so callers that can
        live with a default choose it themselves. Publishes the source kind
        (never an entity id) for diagnostics."""
        from ..hardware_detection import (find_outdoor_temperature_sensors,
                                          temperature_c, weather_entities)
        hass = getattr(self, "hass", None)
        if hass is None:
            return None
        picked = (getattr(self, "config", None) or {}).get(CONF_OUTDOOR_TEMPERATURE_ENTITY) or None
        tried: list[Any] = []
        if picked:
            tried.append(("configured", picked))
        now = time.monotonic()
        found = getattr(self, "_outdoor_temp_found", None)
        if found is None or (not found and now - getattr(
                self, "_outdoor_temp_scanned_at", 0.0) > self._OUTDOOR_TEMP_RESCAN_S):
            try:
                found = find_outdoor_temperature_sensors(hass)
            except Exception:  # noqa: BLE001 — a crawl never costs a cycle
                found = []
            self._outdoor_temp_found = found
            self._outdoor_temp_scanned_at = now
        tried += [("detected", r["entity_id"]) for r in (found or [])[:3]]
        weather_states = {}
        try:
            weather_states = {str(w.entity_id): w for w in hass.states.async_all("weather")}
            tried += [("weather", w) for w in weather_entities(hass)]
        except Exception:  # noqa: BLE001
            pass
        for kind, eid in tried:
            if kind == "weather":
                st = weather_states.get(eid)
            else:
                try:
                    st = hass.states.get(eid)
                except Exception:  # noqa: BLE001
                    st = None
            if st is None and kind == "detected":
                self._outdoor_temp_found = []  # gone: look again on the next rescan
                continue
            temp = temperature_c(st, assume_celsius=(kind == "configured"))
            if temp is not None:
                self._outdoor_temp_status = {"source": kind, "celsius": round(temp, 1),
                                             "candidates": len(found or [])}
                # (#1081) how long ago the source last reported: the COP
                # learner tells a live thermometer from a stuck one by it
                try:
                    _rep = getattr(st, "last_reported", None) or st.last_updated  # type: ignore[union-attr]  # a None raises and is caught below
                    self._outdoor_temp_age_s = max(
                        0.0, (dt_util.utcnow() - _rep).total_seconds())
                except Exception:  # noqa: BLE001 — not known
                    self._outdoor_temp_age_s = None
                return temp
        self._outdoor_temp_status = {"source": "none", "celsius": None,
                                     "candidates": len(found or [])}
        self._outdoor_temp_age_s = None
        return None

    #: (#1082) temperature forecast refresh interval
    _TEMP_FORECAST_REFRESH_S = 1800

    def _forecast_weather_entity(self) -> Optional[str]:
        """The weather entity whose forecast SEM reads: the user's pick when
        it is a weather entity, else the first real one."""
        from ..hardware_detection import weather_entities
        picked = (self.config or {}).get(CONF_OUTDOOR_TEMPERATURE_ENTITY) or ""
        if str(picked).startswith("weather.") and not str(picked).startswith("weather.forecast_"):
            return picked
        try:
            ws = weather_entities(self.hass)
        except Exception:  # noqa: BLE001
            ws = []
        return ws[0] if ws else None

    def _maybe_refresh_temperature_forecast(self) -> None:
        """Ask for a fresh temperature forecast every half hour, in the
        background — a slow weather service never holds a cycle."""
        now = time.monotonic()
        if now - getattr(self, "_temp_forecast_at", -1e9) < self._TEMP_FORECAST_REFRESH_S:
            return
        if getattr(self, "_temp_forecast_task", None) is not None and not self._temp_forecast_task.done():
            return
        self._temp_forecast_at = now
        try:
            self._temp_forecast_task: Task[None] | None
            self._temp_forecast_task = self.hass.async_create_task(
                self._refresh_temperature_forecast())
        except Exception:  # noqa: BLE001 — no loop (a test double): no forecast
            self._temp_forecast_task = None

    async def _refresh_temperature_forecast(self) -> None:
        """(#1082) HA's standard ``weather.get_forecasts``: hourly when the
        integration offers it, else daily (the mean of high and low). Stored
        as [(start datetime, °C)]. Any failure keeps the last forecast."""
        weid = self._forecast_weather_entity()
        if not weid:
            self._temp_forecast = []
            return
        for kind in ("hourly", "daily"):
            try:
                resp: Any
                resp = await self.hass.services.async_call(
                    "weather", "get_forecasts", {"entity_id": weid, "type": kind},
                    blocking=True, return_response=True)
            except Exception:  # noqa: BLE001 — this kind is not offered
                continue
            rows = ((resp or {}).get(weid) or {}).get("forecast") or []
            st = self.hass.states.get(weid)
            unit = ((getattr(st, "attributes", {}) or {}).get("temperature_unit") or "°C")
            out = []
            r: Any
            for r in rows:
                try:
                    start = dt_util.parse_datetime(str(r.get("datetime")))
                    hi = r.get("temperature")
                    lo = r.get("templow")
                    t: float | None
                    t = float(hi) if lo is None or kind == "hourly" else (float(hi) + float(lo)) / 2
                    # (#1323) a day known by its high alone is marked: the
                    # hour lookup still uses it, the outlook does not
                    row_kind = ("daily_high" if kind == "daily" and lo is None
                                else kind)
                except (TypeError, ValueError):
                    continue
                if start is None:
                    continue
                # (#641) one converter for every temperature unit (°F, K, …)
                t = temperature_state_to_celsius(
                    SimpleNamespace(state=t, attributes={"unit_of_measurement": unit}))
                if t is None:
                    continue
                out.append((start, t, row_kind))
            if out:
                self._temp_forecast = sorted(out, key=lambda x: x[0])
                return

    def _temperature_at(self, when: datetime) -> Optional[float]:
        """(#1082) The temperature at ``when``: measured now for the current
        hour, else the forecast row that covers it (an hour; a whole day
        for a daily forecast). None beyond the forecast."""
        try:
            now = dt_util.now()
            if when <= now + timedelta(minutes=30):
                return self._outdoor_temperature_or_none()
            best = None
            for start, t, kind in getattr(self, "_temp_forecast", None) or []:
                span = timedelta(hours=1) if kind == "hourly" else timedelta(days=1)
                if start <= when < start + span:
                    best = t
            return best
        except Exception:  # noqa: BLE001
            return None

    def _pv_health_verdict(self, power: PowerReadings, forecast_data: Any, now_mono: Optional[float] = None) -> PvHealth:
        """(#1022) PV health from what SEM already keeps: the forecast
        ledger's settled days (today never counts — it is still settling),
        the reader's dark minutes, and a two-hour "dark under a bright
        forecast" clock for the snow flag. Never raises: a missing piece
        gives no verdict, not an error."""
        import time as _time

        from ..analytics.pv_health import (
            SNOW_EXPECT_W, SNOW_YIELD_SHARE, pv_health,
        )

        now_mono = _time.monotonic() if now_mono is None else float(now_mono)
        days: list[Any] = []
        led = getattr(self, "_forecast_ledger", None)
        if led is not None:
            try:
                # Today is still settling. The date is the coordinator's own
                # day clock (``_tracker_date``), not a second one (#645).
                tracker = getattr(self, "_tracker_date", None)
                all_days = [str(d) for d in led.days()]
                today_s = str(tracker) if tracker is not None else (
                    max(all_days) if all_days else "")
                for day in led.days():
                    if str(day) >= today_s:
                        continue
                    forecast = led.forecast_for(day, 0)
                    if forecast is None:
                        forecast = led.forecast_for(day, 1)
                    days.append((forecast, led.actual_for(day)))
            except Exception:  # noqa: BLE001 — a half-restored ledger is no verdict
                days = []

        expect_w = float(getattr(forecast_data, "forecast_power_now_w", 0.0) or 0.0)
        solar_w = float(getattr(power, "solar_power", 0.0) or 0.0)
        low_now = expect_w >= SNOW_EXPECT_W and solar_w < SNOW_YIELD_SHARE * expect_w
        low_since = getattr(self, "_pv_low_since_mono", None)
        if low_now:
            if low_since is None:
                low_since = now_mono
        else:
            low_since = None
        self._pv_low_since_mono = low_since
        low_for_s = None if low_since is None else now_mono - low_since

        try:
            temp = self._outdoor_temperature_or_none()
        except Exception:  # noqa: BLE001
            temp = None
        freezing = None if temp is None else temp <= 0.0

        return pv_health(
            days,
            float(getattr(power, "solar_downtime_min_today", 0.0) or 0.0),
            freezing, expect_w, solar_w, low_for_s,
        )

    # Solar charging state sets
    def _restore_per_charger_detectors(self, ev_intel_state: dict[str, Any]) -> None:
        """(#756/P3) Warm every stored per-charger taper detector at setup.

        The demand signature's fullness term and the collector's car-full
        gate both read ``_ev_taper_detectors`` — state that exists in
        storage at boot but used to materialize lazily, one EV cycle in.
        A signature computed from the cold registry is not the same night
        as one computed from the warm one, and the tick restamped a
        restored plan over exactly that difference. A detector that
        already exists (accrued live state) is never clobbered.
        """
        try:
            chargers = (ev_intel_state or {}).get("chargers") or {}
            if not isinstance(chargers, dict):
                return
            for cid, per_charger_state in chargers.items():
                if cid in self._ev_taper_detectors:
                    continue
                if not isinstance(per_charger_state, dict):
                    continue
                det = EVTaperDetector(self.config, charger_id=str(cid))  # (#1127)
                det.restore_state(per_charger_state)
                self._ev_taper_detectors[str(cid)] = det
        except Exception as e:  # noqa: BLE001 — a bad payload must not fail setup
            _LOGGER.warning(
                "#756: per-charger detector restore skipped (%s) — the "
                "fleet warms lazily as before", e,
            )

    def _restore_device_runtimes(self) -> None:
        """Restore device runtimes from storage onto empty devices.

        Safe to call repeatedly: only fills a device whose live accrued
        runtime is still 0 (a freshly-(re)built object), NEVER clobbering a
        value that already accrued this session. That idempotence is what lets
        the registry re-invoke this after EVERY ``async_refresh_devices``
        rebuild (#622), not just once at setup.

        Why re-invoking matters: an auto-discovered load (e.g. alexmc1510's
        pool pump) whose backing switch entity isn't ready during initial
        setup is only created by the 35 s delayed re-discovery — AFTER the
        one-shot setup restore already ran and found no device. That rebuild
        restores accrued runtime only from an in-memory snapshot
        (``_restore_accrued_runtimes``), which is empty for a device that was
        never populated from storage — so the "X/Y h on solar today" progress
        reset to 0 and the load re-ran its whole daily target on every restart.
        Re-running this from storage on each rebuild fills that late device.

        A restore that lands a stale ``meter_day`` (a restart spanning
        midnight fills yesterday's accrued onto a fresh device) self-corrects:
        the next ``update_daily_runtime(today)`` detects the rollover and
        resets accrued to 0 within one cycle — the same rebase #586 relies on.

        (P3, 13.08) Running at all is also a SIGNAL: ``_runtimes_restored``
        flips here and gates the energy plan tick — a demand signature
        computed before this ran reads zero accrued runtime (wrong
        deficits), and comparing that cold signature against a restored
        stamp's warm one restamped the night on every reboot. Set BEFORE
        the storage guard: an install with no storage has nothing to wait
        for, and a tick gated on a flag that never flips would never plan.
        """
        self._runtimes_restored = True
        if not self._storage:
            return
        runtimes = self._storage.get_device_runtimes()
        for device_id, data in runtimes.items():
            device = self._surplus_controller.get_device(device_id)
            if not device:
                continue
            # (#768) The day's ENERGY restores independently of the runtime,
            # under its own emptiness guard: a load with no runtime goal accrues
            # zero seconds forever, so the ``accumulated_sec > 0`` test below
            # would let this run re-fill a live value on every rebuild.
            # Class-qualified on purpose: the runtime-restore tests drive this
            # method with a duck-typed coordinator (#622), which has no bound
            # methods of its own.
            SEMCoordinator._restore_device_energy(device, data)
            # Never overwrite a live value — only fill a device that came back
            # empty (fresh object, nothing accrued yet). Mirrors the in-memory
            # _restore_accrued_runtimes contract so the two restore paths agree.
            if float(getattr(device, "_daily_runtime_accumulated_sec", 0.0) or 0.0) > 0.0:
                continue
            try:
                meter_day = date.fromisoformat(data["meter_day"])
                device._daily_runtime_accumulated_sec = data["accumulated_sec"]
                device._daily_runtime_meter_day = meter_day
                _LOGGER.debug(
                    "Restored runtime for %s: %.0fs (meter_day=%s)",
                    device_id, data["accumulated_sec"], meter_day,
                )
            except (KeyError, ValueError) as e:
                _LOGGER.debug("Failed to restore runtime for %s: %s", device_id, e)

    @staticmethod
    def _restore_device_energy(device: ControllableDevice, data: Dict[str, Any]) -> None:
        """(#768) Fill a fresh device's daily energy from storage.

        Only ever fills — a device that already booked energy this session
        keeps its live value, and a restored counter baseline is never pushed
        onto a device that has already read its counter. A stale meter day
        needs no guard here for the same reason the runtime doesn't: the next
        ``update_daily_runtime`` sees the rollover and zeroes both.
        """
        try:
            if float(getattr(device, "_daily_energy_kwh", 0.0) or 0.0) == 0.0:
                device._daily_energy_kwh = float(data.get("accumulated_kwh") or 0.0)
            if getattr(device, "_energy_counter_last_kwh", None) is None:
                baseline = data.get("counter_baseline_kwh")
                if baseline is not None:
                    device._energy_counter_last_kwh = float(baseline)
                    # (#1302) …and when SEM last saw it move up: where the
                    # next step begins. A store from before has none.
                    moved = data.get("counter_moved_at")
                    if isinstance(moved, str):
                        at = datetime.fromisoformat(moved)
                        if at.tzinfo is None:   # the device's own clock
                            device._energy_counter_moved_at = at
        except (AttributeError, TypeError, ValueError) as e:
            _LOGGER.debug("Failed to restore daily energy for %s: %s",
                          getattr(device, "device_id", "?"), e)

    def _file_device_energy(self, meter_day: date, power: PowerReadings) -> None:
        """(#769) File each device's just-booked kWh into the ledger.

        The device knows what it consumed (#768) and, where it has modes worth
        telling apart, which bucket to file it under; the ledger knows about
        periods. This is the seam, and it is deliberately thin: no decision, no
        estimate, no reinterpretation of the number on the way through.

        (#772) One lookup joined the seam: a comfort zone that names no
        bucket of its own gets one derived from its ``comfort:{did}`` plan
        gate — in-block or out — because the plan's placement is coordinator
        state the device cannot see. Still no decision about the NUMBER;
        only about which shelf it lands on.

        A device that booked nothing this cycle is not filed at all — a device
        with an unreadable meter must not be recorded as one that consumed
        zero (#755 contract 1).
        """
        calc = getattr(self, "_energy_calculator", None)
        if calc is None:
            return
        now = dt_util.now()
        devices = list(self._surplus_controller._devices.values())
        members = {id(d) for d in home_members(
            devices, chargers_outside_home(sem_ev_chargers(self), power))}
        for device in devices:
            increment = getattr(device, "last_cycle_energy_kwh", 0.0) or 0.0
            if not increment:
                continue
            split = getattr(device, "energy_split_label", None)
            if split is None:
                split = self._comfort_split_for(device, now)
            calc.accumulate_device_energy(
                device.device_id, increment, meter_day, split=split,
            )
            # (#773) The same increment, booked once more into the
            # midnight-keyed controlled-loads mirror the baseload
            # subtraction runs against. ``meter_day`` above is the
            # device's SUNRISE day; the mirror wants the calendar day —
            # the #703/#704 boundary lesson, applied at the seam.
            # (#1044) Home members only. A charger ``ev_power`` read keeps
            # its ledger row above, but ``home`` has already taken its kWh
            # out — booking it here took the car out twice.
            if id(device) not in members:
                continue
            calc.accumulate_controlled_load(
                increment, now.date(),
                estimated=not getattr(
                    device, "daily_energy_is_measured", False),
                device_id=str(device.device_id),
                unsure_kwh=_kwh_before_day(device, increment, now),
            )

    def _stage_device_tariffs(self) -> None:
        """(#812) Hand the calculator this cycle's own-tariff devices — their
        draw, their accepted meter step and their price — before it books
        the cycle's import. A device whose own price cannot be read (and has
        no fixed rate) is priced at the house rate, and that is said once."""
        calc = getattr(self, "_energy_calculator", None)
        tariffs = getattr(self._surplus_controller, "device_tariffs", None)
        if calc is None or tariffs is None:
            return
        devices = list(self._surplus_controller._devices.values())
        self._check_shared_meter_prices(tariffs, devices)
        entries = tariffs.cycle(devices, calc.device_meter_last, dt_util.now())
        names = {d.device_id: getattr(d, "name", d.device_id) for d in devices}
        for e in entries:
            log_on_change(
                _LOGGER, f"device_tariff_fallback:{e.device_id}",
                logging.INFO if e.price is None else logging.DEBUG,
                "%s: own price %s (#812)", names.get(e.device_id),
                "unreadable — its grid kWh are priced at the house rate"
                if e.price is None else "readable")
        # (#1293) every registered device: time before a device is
        # registered is not time off its own meter
        calc.set_device_tariff_cycle(
            entries, known=[str(getattr(d, "device_id", "") or "") for d in devices])

    def _check_price_repairs(self) -> None:
        """(#1487) Two Repairs about the price: SEM cannot read the price it
        was told to read, or SEM and HA's Energy Dashboard hold two different
        typed prices. Never costs the cycle."""
        try:
            import time as _time

            from .price_checks import PriceChecks
            checks = getattr(self, "_price_checks", None)
            if not isinstance(checks, PriceChecks):
                checks = self._price_checks = PriceChecks()
            # the last READ of the dashboard, not the last usable one: a
            # grid taken out of it must take its Repair along
            checks.run(
                self.hass, self._tariff_provider,
                getattr(self, "_ed_raw_config", None),
                currency=str(getattr(self.hass.config, "currency", "") or ""),
                now_mono=_time.monotonic(),
                dashboard_known=getattr(self, "_ed_answered", False) is True)
        except Exception as e:  # noqa: BLE001 — a Repair is never worth a cycle
            _LOGGER.debug("Price checks skipped: %s", e)

    def _check_shared_meter_prices(self, tariffs: Any, devices: list[ControllableDevice]) -> None:
        """(#1417) One meter, one price: a Repair names the devices when
        those sharing a meter carry different tariffs (the first device's
        price is used for all of them); cleared when they agree again."""
        from .device_tariff import tariff_of
        from .repair_issues import (
            clear_shared_meter_two_prices, raise_shared_meter_two_prices,
        )
        groups = tariffs.shared_groups(devices)
        was: set[str]
        was = getattr(self, "_shared_meter_mixed", set())
        now_mixed = set()
        for meter, group in groups.items():
            if not tariffs.mixed_prices(group):
                continue
            now_mixed.add(meter)
            if meter in was:
                continue
            first = tariff_of(group[0])
            raise_shared_meter_two_prices(
                self.hass, meter,
                devices=", ".join(str(getattr(d, "name", "") or d.device_id) for d in group),
                used=str(getattr(group[0], "name", "") or group[0].device_id)
                + (f" ({first.entity})" if first.entity else f" ({first.rate:g})"))
        for meter in was - now_mixed:
            clear_shared_meter_two_prices(self.hass, meter)
        self._shared_meter_mixed = now_mixed

    def _device_tariff_books(self) -> Dict[str, Any]:
        """(#812) Today's grid kWh and cost per own-tariff device, for its
        cost sensor; nothing for a device without its own tariff."""
        from .device_tariff import tariff_of
        calc = getattr(self, "_energy_calculator", None)
        tariffs = getattr(self._surplus_controller, "device_tariffs", None)
        if calc is None or tariffs is None:
            return {}
        # the day the calculator booked this cycle under — not a clock here
        day = getattr(calc, "booking_day", None)
        if day is None:
            return {}
        out: Dict[str, Any] = {}
        devices = list(self._surplus_controller._devices.values())
        for device in devices:
            if not tariff_of(device).configured:
                continue
            did = device.device_id
            # (#1417) the price its kWh are booked at: on a shared meter,
            # that meter's one price — not this device's own field
            price = tariffs.booked_price(device, devices)
            books = calc.get_device_tariff(did, day)
            out[f"daily_tariff_cost_{did}"] = books["daily_cost"]
            out[f"daily_tariff_grid_kwh_{did}"] = books["daily_grid_kwh"]
            out[f"tariff_price_{did}"] = (
                price if price is not None
                else float(getattr(calc, "_import_rate", 0.0) or 0.0))
            out[f"tariff_price_source_{did}"] = "own" if price is not None else "house"
            out[f"tariff_level_{did}"] = getattr(device, "_tariff_level", None)
            # (#1417) a meter shared with other devices: its kWh none drew
            meter = tariff_of(device).meter
            if meter and sum(1 for d in self._surplus_controller._devices.values()
                             if tariff_of(d).meter == meter) > 1:
                from .device_tariff import shared_meter_id
                out[f"tariff_meter_unassigned_kwh_{did}"] = calc.get_device_tariff(
                    shared_meter_id(meter), day)["daily_grid_kwh"]
        return out

    def _comfort_split_for(self, device: ControllableDevice, now: datetime) -> str | None:
        """(#772) The comfort bucket for this cycle's kWh, or None.

        Derived HERE, at filing time, from the same ``comfort:{did}`` gate
        the actuation layer consults — not from a stamp cached on the
        device, which would go stale the moment the plan clears or the
        kill-switch flips mid-day.

        Three deliberate edges:
        - A DISENGAGED band (no band, dead thermometer, misconfig) returns
          None: the zone cannot say what its band wanted, so it files no
          comfort claim at all (#755 contract 1) — and the gate is not
          consulted, so a band-less pool pump never shows up in the
          coverage log as a comfort demand.
        - An UNCOVERED gate is OUT-of-block, not None: a night the planner
          never banked is banking-not-working, and it must land in the
          ratio's denominator. Filing it unsplit would make an idle
          planner look like a perfect one.
        - The device's own label (the heat pump's SG state, #769) is
          senior — the caller only asks here when the device named no
          bucket itself.
        """
        try:
            if getattr(device, "comfort_state", "disengaged") == "disengaged":
                return None
            gate = self._energy_plan_gate(
                f"comfort:{device.device_id}", now
            )
        except Exception:  # noqa: BLE001 — a broken band files no claim
            return None
        from .energy_calculator import COMFORT_SPLIT_IN, COMFORT_SPLIT_OUT
        if getattr(gate, "covered", False) and getattr(gate, "in_block", False):
            return COMFORT_SPLIT_IN
        return COMFORT_SPLIT_OUT

    def _persist_device_runtimes(self) -> None:
        """Save device runtimes — and, for EVERY device, the day's energy.

        (#768) The runtime half is gated on the device having a runtime goal;
        the energy half is not, deliberately. The loads that silently vanish
        into ``home`` (#767) are precisely the auto-discovered ones nobody
        configured a target on.
        """
        if not self._storage:
            return
        for device in self._surplus_controller._devices.values():
            if not device._daily_runtime_meter_day:
                continue  # never ran a cycle — nothing to stamp it with
            # The row used to be written only for a device with a runtime goal
            # (#620: including a cap-ONLY one, so a restart can't lose the cap
            # it had already hit). Now every device gets one, and the accrued
            # seconds ride along for free.
            self._storage.set_device_runtime(
                device.device_id,
                device._daily_runtime_accumulated_sec,
                device._daily_runtime_meter_day.isoformat(),
                accumulated_kwh=getattr(device, "_daily_energy_kwh", 0.0),
                counter_baseline_kwh=getattr(device, "_energy_counter_last_kwh", None),
                counter_moved_at=_iso_or_none(
                    getattr(device, "_energy_counter_moved_at", None)),
            )

    def get_ed_config_detail(self) -> Optional[Dict[str, Any]]:
        """Full Energy Dashboard mapping (entity IDs + power source) per source.

        Exposed as attributes on the diag_ed_config sensor so the System card's
        Copy diagnostics can include the actual entity names — which makes a wrong
        mapping obvious, not just whether something is configured (#250). Returns
        None when SEM is not using the Energy Dashboard.
        """
        ed = self._energy_dashboard_config
        if ed is None:
            return None
        derived = getattr(ed, "derived_power", {}) or {}

        def _src(kind: str, entity_id: str | None) -> str:
            if kind in derived:
                return "derived"
            return "stat_rate" if entity_id else "none"

        return {
            "solar": {
                "power": ed.solar_power,
                "power_source": _src("solar", ed.solar_power),
                "energy": ed.solar_energy,
            },
            "grid": {
                "power": ed.grid_import_power,
                "power_source": _src("grid", ed.grid_import_power),
                "import_energy": ed.grid_import_energy,
                "export_energy": ed.grid_export_energy,
            },
            "battery": {
                "power": ed.battery_power,
                "power_source": _src("battery", ed.battery_power),
                "charge_energy": ed.battery_charge_energy,
                "discharge_energy": ed.battery_discharge_energy,
            },
        }

    def _build_ed_config_summary(self) -> str:
        """Summarize the Energy Dashboard mapping for the copy-diagnostics string.

        Shows, per source, whether power and energy are configured and where power
        came from (stat_rate / derived / none). Returns "legacy" when SEM is not
        using the Energy Dashboard. Kept compact (< 255 chars) for a sensor state.
        """
        ed = self._energy_dashboard_config
        if ed is None:
            return "legacy"

        derived = getattr(ed, "derived_power", {}) or {}

        def _pwr(kind: str, entity_id: str | None) -> str:
            if kind in derived:
                return "derived"
            return "stat_rate" if entity_id else "none"

        def _e(entity_id: str | None) -> str:
            return "ok" if entity_id else "MISSING"

        solar = f"solar:pwr={_pwr('solar', ed.solar_power)},energy={_e(ed.solar_energy)}"
        grid = (
            f"grid:pwr={_pwr('grid', ed.grid_import_power)},"
            f"imp={_e(ed.grid_import_energy)},exp={_e(ed.grid_export_energy)}"
        )
        batt = (
            f"batt:pwr={_pwr('battery', ed.battery_power)},"
            f"chg={_e(ed.battery_charge_energy)},dis={_e(ed.battery_discharge_energy)}"
        )
        return f"{solar} | {grid} | {batt}"

    def _build_system_status(self, power: PowerReadings, charging_state: str) -> SystemStatus:
        """Build system status from power readings."""
        status = SystemStatus()

        # (#1197) A status is built from a power, and a dark power reads
        # 0.0, which is also what an idle battery or a quiet meter reads. So
        # while every read of that power is dark, the status is None, as
        # ``to_dict`` publishes the power itself. The entity holds its last
        # word for the dark-read grace, on the power's clock (sensor.py
        # ``_HELD_TEXT_KEY``), then shows unavailable. (#1201) The on/off
        # flags are built the same way and held the same way
        # (binary_sensor.py ``HELD_FLAG_KEYS``). Each is built from the
        # power SEM shows (``shown_w``): a dark unit of two adds its last
        # read for the grace, so the word agrees with the number beside it.
        solar_dark = getattr(power, "solar_power_unavailable", False) is True
        grid_dark = getattr(power, "grid_power_unavailable", False) is True
        batt_dark = getattr(power, "battery_power_all_unavailable", False) is True
        solar_w = shown_w(power, "solar_power")
        import_w = shown_w(power, "grid_import_power")
        export_w = shown_w(power, "grid_export_power")
        charge_w = shown_w(power, "battery_charge_power")
        discharge_w = shown_w(power, "battery_discharge_power")

        # Grid status
        if grid_dark:
            status.grid_status = None
        elif import_w > 50:
            status.grid_status = "import"
        elif export_w > 50:
            status.grid_status = "export"
        else:
            status.grid_status = "idle"

        # Battery status. #523: when the scheduler is actively selling to
        # the grid (FORCE_DISCHARGE this cycle), surface a distinct
        # "selling" state so the Battery card can show it instead of a
        # generic "discharging".
        if batt_dark:
            status.battery_status = None
        elif getattr(self, "_battery_arbitrage_active", False) and discharge_w > 50:
            status.battery_status = "selling"
        elif charge_w > 50:
            status.battery_status = "charging"
        elif discharge_w > 50:
            status.battery_status = "discharging"
        else:
            status.battery_status = "idle"

        # Status flags
        status.solar_active = None if solar_dark else solar_w > 50
        status.ev_connected = power.ev_connected
        status.ev_charging = power.ev_charging
        status.battery_charging = None if batt_dark else charge_w > 50
        status.battery_discharging = None if batt_dark else discharge_w > 50
        status.grid_export_active = None if grid_dark else export_w > 50

        return status

    async def async_update_config(self, config_update: Dict[str, Any]) -> None:
        """Update coordinator configuration.

        Mutate ``self.config`` in place rather than rebinding. Multiple
        components (TimeManager, EnergyCalculator, ChargingStateMachine,
        BatteryChargeAdapter, …) hold a reference to the original config
        dict captured at construction. Rebinding leaves them pointing at
        the stale dict, so a slider change like ``night_latest_end`` would
        update ``self.config`` but never reach ``time_manager._config``
        until the next integration reload. Caught live by
        tests/live/test_overnight_window.sh — without this, the night-end
        sensor stayed pinned at the old value after the slider moved.
        """
        self.config.update(config_update)
        self._mirror_primary_charger_to_global()  # keep legacy global keys fresh (#255)
        self.refresh_runtime_config()  # #547: push construction-cached scalars live
        _LOGGER.info("Configuration updated: %s", list(config_update.keys()))

    def refresh_runtime_config(self) -> None:
        """Push construction-cached scalar knobs into live controllers (#547).

        ``async_update_config`` (and the ``persist_*`` no-reload writers)
        mutate ``self.config`` in place, so every knob read *per-cycle* off
        ``self.config`` already applies live. The handful of scalars CACHED
        into a controller object at construction — and never re-read — used
        to need a full integration reload to take effect (the "I changed the
        setting but nothing happened until I restarted SEM" surprise).

        This re-derives those cached scalars from the current ``self.config``
        and assigns them via attribute / existing setter. It is a **refresh**,
        not a rebuild: stateful objects (the legionella timer, cost
        accumulators, smoothing windows, price-curve caches) are preserved —
        only the tunable is updated. Full-resync (re-read every knob, not just
        the changed one) keeps it idempotent and lets every config-mutation
        path call it without plumbing a changed-keys set.

        Structural keys (entity ids, EV phase count, tariff *mode*) still need
        a reload — those rebuild objects, not just retune them.
        """
        cfg = self.config

        # ── SurplusController: regulation offset + export cap ───────────
        sc = getattr(self, "_surplus_controller", None)
        if sc is not None:
            try:
                sc.regulation_offset = float(cfg.get("regulation_offset", 50))
                sc.max_export_w = float(cfg.get("max_export_power", 0))
            except (TypeError, ValueError):
                pass

            # Heat pump (registered with the surplus controller)
            hp = sc.get_device("heat_pump")
            if hp is not None:
                try:
                    hp.boost_offset = float(cfg.get("heat_pump_boost_offset", 2.0))
                    hp.max_setpoint = float(cfg.get("heat_pump_max_setpoint", 55.0))
                    hp.force_on_threshold = float(
                        cfg.get("heat_pump_force_on_threshold", 5000)
                    )
                    hp.invert_sg_ready = bool(cfg.get("heat_pump_invert_sg_ready", False))
                    hp.cop = float(cfg.get("heat_pump_cop", 3.0) or 3.0)
                    # #602/#576 — priority is the DRAG-LIST position now (resolved
                    # by refresh_direct_device_overrides), NOT a standalone knob.
                    # (Previously clobbered here from heat_pump_priority every
                    # cycle, killing the drag position.)
                except (TypeError, ValueError):
                    pass

            # (#1323) Step down in a shortfall — EVERY heat pump reads its
            # own row here, the first one included: the same rows the setup
            # builds the controllers from, so no unit waits for a reload.
            # class-qualified: the refresh tests drive this with a duck-typed host
            SEMCoordinator._refresh_step_down(sc, cfg)

            # Hot water — push targets/interval only; the legionella timer
            # state (hours_since_legionella, _legionella_cycle_active) is
            # preserved because we never re-init the controller.
            hw = sc.get_device("hot_water")
            if hw is not None:
                try:
                    from ..devices.hot_water_controller import (
                        DEFAULT_LEGIONELLA_MIN_TEMP,
                    )
                    hw.min_temperature = float(
                        cfg.get("hot_water_minimum_temperature", 40.0)
                    )
                    hw.solar_target_temp = float(cfg.get("hot_water_solar_target", 50.0))
                    hw.legionella_target_temp = max(
                        float(cfg.get("hot_water_legionella_target", 65.0)),
                        DEFAULT_LEGIONELLA_MIN_TEMP,
                    )
                    hw.legionella_interval_hours = float(
                        cfg.get("hot_water_legionella_interval_hours", 168.0)
                    )
                    # #602/#576 — priority is the drag-list position now (see the
                    # heat-pump note above); was clobbered from hot_water_priority.
                except (TypeError, ValueError):
                    pass

        # ── EV chargers: per-charger surplus priority + min/max current on
        # the device; shed priority in the load manager. Per-charger writes
        # arm _skip_options_reload (no reload), so these device-cached
        # scalars are otherwise stuck until a real reload. Resolve each
        # charger's value with the same charger-override→global fallback the
        # construction path uses (__init__._cfg).
        ev_devices = getattr(self, "_ev_devices", None)
        if ev_devices:
            chargers_by_id = {
                c.get("id"): c
                for c in (cfg.get("ev_chargers") or [])
                if isinstance(c, dict)
            }

            from ..devices.base import resolve_max_current as _resolve_max_current

            def _cfg_charger(ccfg: dict[str, Any], key: str, default: int | None = None) -> Any | None:
                v = ccfg.get(key) if isinstance(ccfg, dict) else None
                if v is not None:
                    return v
                v = cfg.get(key)
                return v if v is not None else default

            lm = getattr(self, "_load_manager", None)
            for cid, dev in ev_devices.items():
                ccfg = chargers_by_id.get(cid, {})
                try:
                    # Match the construction resolution (__init__._cfg).
                    # #604: the legacy ``ev_load_priority`` alias is gone —
                    # the v14→v15 migration mapped it into
                    # ``ev_surplus_priority``.
                    surplus_prio = int(_cfg_charger(  # type: ignore[arg-type]  # a None raises and is caught below
                        ccfg, "ev_surplus_priority", dev.priority,
                    ))
                    # (#576 P2.1) the drag list is the single authoritative
                    # priority axis: a drag override wins over the config seed,
                    # so the per-charger loop walks the chargers in the order
                    # the one list gives. ev_surplus_priority is now the seed
                    # default.
                    seed_prio = max(1, min(10, surplus_prio))
                    reg = getattr(self, "_device_registry", None)
                    dev.priority = (
                        reg.priority_for(cid, seed=seed_prio) if reg is not None
                        else seed_prio
                    )
                    dev.min_current = float(_cfg_charger(ccfg, "ev_min_current", 6))  # type: ignore[arg-type]  # a None raises and is caught below
                    # (#746) the refresh-in-place twin of the construction
                    # site — same resolver, so dragging the Max Amps slider
                    # takes effect without a reload.
                    dev.max_current = _resolve_max_current(
                        lambda k, d=None, _c=ccfg: _cfg_charger(_c, k, d)
                    )
                    # Re-derive the surplus-activation gate (HIGH, review): the
                    # SurplusController activates this charger on
                    # ``remaining_surplus >= min_power_threshold``, NOT on
                    # min_current directly — so a min-current change that didn't
                    # also update this scalar applied to the commanded current
                    # but not to whether the charger turns on. Mirror
                    # base.py:682 using the LIVE phases (post phase-switch).
                    ph = int(getattr(dev, "phases", 3) or 3)
                    volt = float(getattr(dev, "voltage", 230) or 230)
                    dev.min_power_threshold = dev.min_current * ph * volt
                except (TypeError, ValueError):
                    surplus_prio = dev.priority
                # (#576) Shed order = the ONE list position (reverse of charge
                # order under the load manager's "higher number sheds first").
                # ``dev.priority`` is the drag-authoritative slot (resolved from
                # the priority store above), so the latest-to-charge charger
                # (highest list number) sheds first — the #470 default coupling,
                # now driven by the single list. The separate ``ev_shed_priority``
                # knob (config field / number entity / v15 config data) was
                # removed entirely. Lives in the load manager's device dict
                # (load_device_<id>).
                if lm is not None and isinstance(
                    getattr(lm, "_devices", None), dict
                ):
                    ld = lm._devices.get(f"load_device_{cid}")
                    if isinstance(ld, dict):
                        try:
                            ld["priority"] = int(dev.priority)
                        except (TypeError, ValueError):
                            pass

        # ── Tariff provider: rates + thresholds. The EnergyCalculator's
        # cost rates are refreshed from the provider every cycle (see the
        # get_tariff_data() push in _async_update_data), so updating the
        # provider here is enough — the cost accumulators follow next cycle.
        tp = getattr(self, "_tariff_provider", None)
        if tp is not None:
            try:
                tp.export_rate = float(cfg.get("electricity_export_rate", 0.075))
                if isinstance(tp, DynamicTariffProvider):
                    tp.cheap_threshold = float(cfg.get("cheap_price_threshold", 0.15))
                    tp.expensive_threshold = float(
                        cfg.get("expensive_price_threshold", 0.35)
                    )
                    tp.fallback_price = _cfg_rate(
                        cfg, "electricity_import_rate", default=0.30
                    )
                    # #710: cached at construction, so options updates must
                    # push this live like the thresholds above. An absent key
                    # (upgraded install) preserves the current/legacy value.
                    tp.grid_import_surcharge = (
                        DynamicTariffProvider.normalize_grid_import_surcharge(
                            cfg.get(
                                "grid_import_surcharge",
                                tp.grid_import_surcharge,
                            )
                        )
                    )
                else:
                    # Static / Calendar share peak/off-peak rate fields. An
                    # unsaved import rate keeps the provider's value; an
                    # unsaved off-peak rate follows the import rate (#1040),
                    # so a new import rate never opens a spread on its own.
                    tp.peak_rate, tp.off_peak_rate = _cfg_tariff_rates(
                        cfg, peak_default=tp.peak_rate)
                # (#1077) the value fields, pushed live like the rates
                tp.value_settings = value_settings_from_config(cfg)
            except (TypeError, ValueError):
                pass

    def sensors_ready(self) -> bool:
        """Check if required sensors are available."""
        return self._sensor_reader.sensors_ready()

    def _estimate_best_surplus_window(self, forecast: Any, power: PowerReadings, energy: Any, dampened_remaining: float | None = None) -> str:
        """Estimate the best time window for running large appliances.

        Uses peak_time_today from forecast (if available) to suggest a window
        centered on peak solar production. Falls back to a generic midday
        window if no peak time data.

        Args:
            dampened_remaining: Real-time dampened remaining forecast (kWh).
                Falls back to raw forecast.forecast_remaining_today_kwh if not provided.
        """
        if not forecast.available:
            return ""

        now = dt_util.now()

        # If peak time is known (Solcast), build a window around it
        if forecast.peak_time_today:
            try:
                peak_parts = forecast.peak_time_today.split(":")
                peak_hour = int(peak_parts[0])
                # 2-hour window centered on peak
                start_h = max(6, peak_hour - 1)
                end_h = min(20, peak_hour + 1)
                return f"{start_h:02d}:00–{end_h:02d}:00"
            except (ValueError, IndexError):
                pass

        # Fallback: estimate from remaining forecast (dampened if available)
        remaining = dampened_remaining if dampened_remaining is not None else forecast.forecast_remaining_today_kwh
        current_hour = now.hour

        if current_hour >= 17 or remaining < 1:
            # Evening or very little solar left
            if forecast.forecast_tomorrow_kwh > 5:
                from ..utils.translate import get_text
                tomorrow_word = get_text(self.hass, "tomorrow", "tomorrow")
                return f"{tomorrow_word} 10:00–14:00"
            return ""

        # Generic midday window if we have decent forecast
        if remaining > 3:
            start_h = max(current_hour, 10)
            end_h = min(start_h + 3, 16)
            return f"{start_h:02d}:00–{end_h:02d}:00"

        return ""

    def _build_load_management_data(self, power: PowerReadings) -> LoadManagementData:
        """Build load management data from load manager or defaults."""
        lm_data = LoadManagementData()

        # (#1055) The ceiling is a SETTING, not something the load manager
        # measures, so it is published whether or not one runs — from the
        # same reader the EV sizing uses. With load management off this
        # block used to be skipped and the 5.0 kW dataclass default went out
        # as the user's limit; margin and percentage are derived from it.
        # With no ceiling the import is 0 % of nothing: the saved number is
        # not in force, so it must not colour a card orange.
        current_import_kw = float(power.grid_import_power or 0.0) / 1000
        lm_data.target_peak_limit = self._target_peak_limit_kw()
        lm_data.peak_limit_unlimited = self._peak_limit_unlimited()
        lm_data.peak_margin = max(0, lm_data.target_peak_limit - current_import_kw)
        if lm_data.target_peak_limit > 0 and not lm_data.peak_limit_unlimited:
            lm_data.current_vs_peak_percentage = min(100, (current_import_kw / lm_data.target_peak_limit) * 100)

        if self._load_manager:
            try:
                lm_info = self._load_manager.get_load_management_data()

                lm_data.load_management_status = lm_info.get("state", "idle")
                lm_data.controllable_devices_count = lm_info.get("controllable_devices", 0)
                lm_data.available_load_reduction = lm_info.get("available_load_reduction", 0.0)

                # Devices shed info
                devices_shed = lm_info.get("devices_shed_list", [])
                if devices_shed:
                    lm_data.loads_currently_shed = ", ".join(devices_shed)
                else:
                    lm_data.loads_currently_shed = "none"

                # Get consecutive peak values (15min rolling average)
                lm_data.consecutive_peak_15min = lm_info.get("consecutive_peak_15min", current_import_kw)
                lm_data.monthly_consecutive_peak = lm_info.get("monthly_consecutive_peak", 0.0)

                # (#864) The preventive slot guard's live numbers — a guard
                # invisible in diagnostics is undiagnosable (the #819
                # inert-half lesson). None when no limit is configured.
                lm_data.peak_slot_allowed_w = getattr(
                    self, "_peak_slot_allowed_w", None)
                _tr = getattr(self, "_peak_slot_tracker", None)
                lm_data.peak_slot_used_kwh = (
                    round(_tr.imported_kwh, 3) if _tr is not None else None)

                # (#657) The device table itself. Every other field of
                # lm_info was copied across; this one wasn't, so the load
                # management card's device list read a key nothing wrote.
                # ``or {}`` on purpose: a LoadManager with no managed devices
                # may report ``{"devices": None}``, and the card iterates this.
                lm_data.devices = lm_info.get("devices") or {}

                # (#896) The load manager's telemetry — the #433 paths and
                # the shed verdict. Same hop as ``devices``: reported by the
                # load manager for releases, copied by nobody.
                for key in (
                    "state_decision_path", "process_path", "action_path",
                    "last_error", "shed_path", "shed_need_w",
                    "shed_sheddable_w", "shed_futile", "uncontrolled_w",
                    # (#1048) the phase guard's half
                    "phase_shed_path", "phase_held",
                ):
                    if key in lm_info:
                        setattr(lm_data, key, lm_info[key])

                # Tariff info
                lm_data.controlled_tariff_status = lm_info.get("controlled_tariff_status", "unknown")
                lm_data.tariff_type = lm_info.get("tariff_type", "unknown")

                # Recommendation based on state — translated via get_text()
                from ..utils.translate import get_text as _gt
                state = lm_info.get("state", "normal")
                if state == "emergency":
                    lm_data.load_management_recommendation = _gt(self.hass, "Reduce load immediately!", "Reduce load immediately!")
                elif state == "shedding":
                    lm_data.load_management_recommendation = _gt(self.hass, "Reducing non-critical loads", "Reducing non-critical loads")
                elif state == "warning":
                    lm_data.load_management_recommendation = _gt(self.hass, "Monitor - approaching peak limit", "Monitor - approaching peak limit")
                else:
                    lm_data.load_management_recommendation = _gt(self.hass, "Normal operation", "Normal operation")

                # Peak trend based on recent changes
                if current_import_kw > lm_data.target_peak_limit * 0.9:
                    lm_data.peak_trend = "rising"
                elif current_import_kw < lm_data.target_peak_limit * 0.5:
                    lm_data.peak_trend = "low"
                else:
                    lm_data.peak_trend = "stable"

                # Calculate demand charge from monthly peak
                demand_rate = self.config.get("demand_charge_rate", 0.0)
                lm_data.power_charge_cost = round(lm_data.monthly_consecutive_peak * demand_rate, 2)
                # (#1438) …and the month that peak belongs to, set with the
                # charge: its last_reset moves when the peak does, near
                # 00:15 on the 1st, not at midnight
                lm_data.power_charge_month_start = lm_info.get("monthly_peak_start")

            except Exception as e:
                _LOGGER.debug("Could not get load management data: %s", e)

        return lm_data


def _scheduler_night_facts(state: Any) -> Any:
    """(#1575 r2) The parts of the battery plan's saved night a restart must
    find at once: the window, the anchor, the job, and the verdict's kind
    and target (its evaluation time moves every re-plan, and rides the
    cycle's five-minute write)."""
    if not isinstance(state, dict):
        return None
    verdict = state.get("verdict")
    target = verdict.get("target_soc") if isinstance(verdict, dict) else None
    return (state.get("key"), state.get("anchor_soc"), state.get("anchor_at"),
            state.get("job_window"), state.get("job_day"),
            state.get("job_target"), verdict is not None, target)


def _keeps_full_by_charge(coord: Any, adapter: BatteryControlAdapter, cfg: Mapping[str, Any]) -> bool:
    """(#1439) This pack is kept full until the cheap hours end by its grid
    charge's settings: the rule applies now, SEM cannot cap it at 0 W, and
    its charge sets a target number. A pack SEM can cap keeps the #879
    hold (``LIMIT_DISCHARGE 0 W``); this one has no other way."""
    from .sink_verdicts import keeps_full_by_charge
    try:
        if not _keep_full_now(coord):
            return False
        gap_of = getattr(adapter, "discharge_limit_gap", None)
        gap = gap_of(0.0) if callable(gap_of) else None
        if not (isinstance(gap, str) and gap):
            return False
        return keeps_full_by_charge(adapter, cfg)
    except Exception:  # noqa: BLE001 — a control that cannot say is not kept
        return False


def _forced_charge_is_hold(adapter: BatteryControlAdapter) -> Optional[bool]:
    """(#1439 r3) ``actuate_battery``'s note: the forced charge in force is
    the keep-full hold (True), another charge (False), or not known."""
    v = getattr(adapter, "_charge_is_hold", None) if adapter is not None else None
    return v if isinstance(v, bool) else None


def _keep_full_floor(coord: Any, adapter: BatteryControlAdapter, cfg: Mapping[str, Any]) -> Optional[float]:
    """(#1439 r2) The battery's own reserve on the number the keep-full
    hold writes: the user's value, or the one SEM saved while it holds the
    number (``ChargeTargetHold.user_value``). Only on a select setup (the
    number is the pack's backup reserve there); on a switch setup the
    number is often an upper limit, so SEM's reserve stands. None when not
    known, and while the switch is off (nothing is read then). Reads
    only."""
    try:
        if not bool((getattr(coord, "config", None) or {}).get(
                "battery_keep_full_to_cheap_end", False)):
            return None
        from .battery_adapters.charge_select import select_setup
        if not select_setup(cast("dict[str, Any]", cfg or {})):
            return None
        entity = str((cfg or {}).get("battery_target_soc_entity") or "").strip()
        hold = getattr(getattr(adapter, "_charge_adapter", None),
                       "target_hold", None)
        user_value = getattr(hold, "user_value", None)
        if not entity or not callable(user_value):
            return None
        value = user_value(entity)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if math.isfinite(value) else None
    except Exception:  # noqa: BLE001 — not known: SEM's reserve stands in
        return None


def _plan_peak_hold(coord: Any, soc_kwh: float, cap_kwh: float) -> Optional[dict[str, Any]]:
    """(#970, #1460) The live peak hold's inputs for the plan's walk
    (``build_night_ledger(peak_hold=…)``), or ``None`` while the switch is
    off or the fleet cannot be held. The pack level is the walk's start; the
    quarter hour's import budget is a live-only check. A module function,
    like ``_keep_full_now``, so a hand-built coordinator reads ``None``."""
    from .sink_verdicts import plan_peak_hold
    try:
        if not plan_peak_hold(getattr(coord, "config", None),
                              getattr(coord, "_battery_adapters", None)):
            return None
        cap = float(cap_kwh or 0.0)
        return {
            "target_w": coord._peak_hold_target_w(),
            "pack_soc": (float(soc_kwh) / cap * 100.0) if cap > 0 else None,
            "release_soc": float(
                coord.config.get("battery_buffer_soc", DEFAULT_BATTERY_BUFFER_SOC)
                or DEFAULT_BATTERY_BUFFER_SOC),
            "sun_refills_pack": coord._sun_refills_whole_pack(),
            "released": coord._peak_hold_was_released(),
        }
    except Exception:  # noqa: BLE001 — a plan without the hold, as before
        _LOGGER.debug("peak hold for the plan failed", exc_info=True)
        return None


def _dear_hold_of(coord: Any, power: PowerReadings | None = None) -> DearHold:
    """(#1362) This cycle's ``DearHold``. With ``power`` the tracker runs
    (the cycle's one call, before the verdicts); without, the value it left
    is read (the plan). A stand-in without the tracker keeps nothing."""
    from .dear_hold import NOTHING, DearHold
    if power is not None:
        fn = getattr(coord, "_track_dear_hold", None)
        try:
            out = fn(power) if callable(fn) else NOTHING
        except Exception:  # noqa: BLE001 — no answer keeps nothing more
            out = NOTHING
    else:
        out = getattr(coord, "_dear_hold", None)
    return out if isinstance(out, DearHold) else NOTHING


def _save_for_dear_of(coord: Any, power: PowerReadings | None = None) -> SaveForDear:
    """(#1506) This cycle's ``SaveForDear``. With ``power`` the tracker runs
    (the cycle's one call, before the verdicts); without, the value it left
    is read (the plan). A stand-in without the tracker saves nothing."""
    from .save_for_dear import NOTHING, SaveForDear
    if power is not None:
        fn = getattr(coord, "_track_save_for_dear", None)
        try:
            out = fn(power) if callable(fn) else NOTHING
        except Exception:  # noqa: BLE001 — no answer saves nothing more
            out = NOTHING
    else:
        out = getattr(coord, "_save_for_dear", None)
    return out if isinstance(out, SaveForDear) else NOTHING


def _plan_save_for_dear(coord: Any) -> SaveForDear:
    """(#1506) The ``SaveForDear`` the plan walks with: the cycle's own,
    while every battery can be held the way the live hold holds it
    (``plan_house_sink``); else nothing, and the plan is as before."""
    from .save_for_dear import NOTHING
    from .sink_verdicts import plan_house_sink
    fact = _save_for_dear_of(coord)
    if fact.cut_price is None:
        return fact
    try:
        held = plan_house_sink(getattr(coord, "config", None) or {},
                               getattr(coord, "_battery_adapters", None))
    except Exception:  # noqa: BLE001 — a fleet that cannot say is planned as before
        held = False
    return fact if held else NOTHING


def _save_inputs(coord: Any, power: PowerReadings) -> dict[str, Any]:
    """(#1506) The house verdict's inputs for this hour: the cycle's
    ``SaveForDear`` asked with the price now. ``{}`` when nothing is saved
    or the price cannot be read."""
    fact = _save_for_dear_of(coord, power)
    if fact.cut_price is None:
        return {}
    try:
        from .day_ledger import tariff_price_at
        now = dt_util.now()
        return fact.verdict_inputs(
            tariff_price_at(getattr(coord, "_tariff_provider", None), now), now)
    except Exception:  # noqa: BLE001 — an unread price saves nothing
        return {}


def _keep_full_now(coord: Any) -> bool:
    """(#1439) ``coord._keep_full_tonight()``, or False on a stand-in that
    has none (tests build coordinators from a few bound methods)."""
    fn = getattr(coord, "_keep_full_tonight", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:  # noqa: BLE001 — no answer keeps nothing
        return False
