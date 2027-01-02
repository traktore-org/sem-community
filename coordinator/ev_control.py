"""EV control methods extracted from SEMCoordinator.

Mixin class providing all EV charging control logic:
- Night charging: dynamic peak-aware current every cycle
- Solar charging: hysteresis enable/disable delays with ramp limiting
- Min+PV mode: guaranteed minimum from grid + solar surplus
- Session cost tracking (per-session energy, cost, solar share)
- Self-healing via KEBA stall detection
- Solar EV budget calculation (grid export + forecast-aware battery redirect)
- Forecast-aware night target reduction
"""
from __future__ import annotations

from ..utils.device_names import charger_display_name  # (#1053)

import logging
import math
from datetime import datetime, timedelta
from typing import Any, Optional, TYPE_CHECKING, cast
from collections.abc import Sequence

from homeassistant.util import dt as dt_util

from ..const import (
    ChargingState,
    DEFAULT_EV_TARGET_TIME,
    DEFAULT_MAX_CHARGING_CURRENT,
    DEFAULT_PEAK_LIMIT_UNLIMITED,
    DEFAULT_PHASES,
    DEFAULT_TARGET_PEAK_LIMIT,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_VOLTAGE_PER_PHASE,
)
from . import reason_codes as RC  # (#1174)
from .types import MIN_MONTH_HOURS, PowerReadings, PowerFlows, SessionData
from .departure import departure_for, departure_hhmm, kwh_day_end
from .ev_tariff_planner import NightChargePlan, plan_night_charge
from .price_view import PriceView  # (#1372)
from .units import power_state_to_watts

if TYPE_CHECKING:
    from .charger_types import ChargerPower
    from .charger_adapters.base import ChargerAdapter
    from .coordinator_host import CoordinatorHost as _TypedHost
else:
    _TypedHost = object

_LOGGER = logging.getLogger(__name__)


def _calendar_next_for(host: Any, cid: str) -> Optional[datetime]:
    """(#1087) ``host._calendar_departure_for(cid)``, or ``None`` when
    ``host`` is a bare test double without it — same defensive shape as
    the ``_tariff_provider`` lookups nearby; a unit test building
    ``EVControlMixin`` on a plain ``SimpleNamespace`` must read as "no
    calendar", not crash. A ``MagicMock`` host answers ANY attribute,
    including this one, with another MagicMock — real, callable, but
    not a ``datetime`` — so the result is checked too."""
    fn = getattr(host, "_calendar_departure_for", None)
    result = fn(cid) if callable(fn) else None
    return result if isinstance(result, datetime) else None


def _wpa_table_or_none(host: Any, cfg: dict[str, Any], phases: int) -> Optional[dict[int, float]]:
    """(#1415) ``host._wpa_table_for(cid)``, the charger's measured
    ``{amps: W/A}`` table, or ``None`` for a test double without it. Same
    defensive shape as :func:`_calendar_next_for`: only a real dict
    counts. The primary charger without an id is ``ev_charger``, as at
    the overlay site.

    (review 3) Only a table measured on ``phases``, the count the plan
    runs on: the learner files it under its own phase belief, and with
    phase switching that can differ (SEM set one phase for thin sun; the
    grid charge runs on three). A one-phase table read against a
    three-phase nameplate sizes the floor about three times too high.
    Another count, or a belief in dispute: ``None``, the nameplate."""
    cid = str((cfg or {}).get("id") or "ev_charger")
    fn = getattr(host, "_wpa_table_for", None)
    belief = getattr(host, "_wpa_phases_for", None)
    if not callable(fn) or not callable(belief):
        return None
    try:
        learned, ok = belief(cid, cfg)
        if not ok or learned is None or int(learned) != int(phases):
            return None
        table = fn(cid)
    except (AttributeError, TypeError, ValueError, KeyError):
        return None
    return table if isinstance(table, dict) and table else None


def amps_from_headroom(
    headroom_w: float,
    watts_per_amp: float,
    min_amps: int,
    max_amps: int,
) -> int:
    """Convert available watts to a charger current, clamped to [min, max].

    The clamp happens BEFORE the round, which is the whole point (#716).
    An install with no grid ceiling reports ``math.inf`` headroom, and
    ``round(float('inf'))`` raises ``OverflowError`` — rounding first would
    crash the EV control loop on exactly the installs the unlimited flag
    exists to serve. Saturating first also costs nothing on the finite path:
    a headroom that already exceeds ``max_amps`` was going to be clamped down
    anyway.

    ``watts_per_amp`` is floored at 1.0 to keep a zero/absent voltage config
    from dividing by zero.
    """
    amps = headroom_w / max(1.0, watts_per_amp)
    if amps >= max_amps:
        return max_amps
    if amps <= min_amps:
        return min_amps
    return min(max_amps, max(min_amps, round(amps)))


# (#804) Completed switches the measurement contradicted before a manual
# target is declared not-taking and left alone (until it changes or the car
# is replugged). Bounds a stop/start cycle a non-switching box would cause.
#: (#1528) The guess of a home's use per day, for a home with no month of
#: its own readings yet. Fixed.
DAILY_HOME_GUESS_KWH = 18.0
#: (#1528) How often SEM starts a car again that takes no power. Fixed.
MAX_REENABLE_ATTEMPTS = 3
PHASE_NOT_TAKING_AFTER = 2

# (#1381 D29) A phase switch that did not go out is not re-sent every cycle.
# Withheld (observer mode, or a charger SEM yields to): listed once, then
# left until the target changes or the hold ends. Refused (the write raised):
# tried again after these waits, each try counted toward the daily bound of
# writes; after the last wait SEM gives up and raises a Repair.
PHASE_SWITCH_RETRY_S = (600.0, 1200.0, 2400.0)


def _raise_phase_switch_repair(host: Any, cid: str, target: int, tries: int) -> None:
    """(#1381 D29) One Repair when a phase switch was refused every time."""
    hass = getattr(host, "hass", None)
    if hass is None:
        return
    try:
        from homeassistant.helpers import issue_registry as ir
        from ..const import DOMAIN
        ir.async_create_issue(
            hass, domain=DOMAIN, issue_id=f"phase_switch_refused_{cid}",
            is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="phase_switch_refused",
            translation_placeholders={
                "charger": str(cid), "phases": str(target),
                "tries": str(tries)},
        )
    except Exception as e:  # noqa: BLE001 — a Repair is never fatal
        _LOGGER.debug("issue_registry.create (phase_switch_refused): %s", e)


def _clear_phase_switch_repair(host: Any, cid: str) -> None:
    hass = getattr(host, "hass", None)
    if hass is None:
        return
    try:
        from homeassistant.helpers import issue_registry as ir
        from ..const import DOMAIN
        ir.async_delete_issue(hass, DOMAIN, f"phase_switch_refused_{cid}")
    except Exception:  # noqa: BLE001
        pass


def _phase_state(host: Any, name: str) -> dict[str, Any]:
    """One of the tick's per-charger dicts on ``host``, made on first use."""
    state = getattr(host, name, None)
    if state is None:
        state = {}
        setattr(host, name, state)
    return state


def _phases_now(host: Any, charger_cfg: dict[str, Any], default: int) -> int:
    """(#1412) The phases a charger's GRID charge will run on, for the
    night's arithmetic (the plan's watts per amp, what the night can
    deliver, the packer's block size). ``default`` — the configured count,
    as the caller read it — for a charger that cannot switch and while
    nothing is known.

    Not always the phases it runs on this minute. A charger SEM itself set
    to one phase for thin sun — or one that reads as set to one phase in
    auto (#1475) — goes back to its configured count when the night starts
    (the tick's rule), so tonight is sized on that count; only
    a grid charge that is running on one phase right now is sized on one.
    The tick writes the answer each cycle (``_phase_grid_phases``); without
    one, the belief (``ev_phases.active_phases``). Read off the host with
    defaults, so a test double without the phase model answers ``default``.
    """
    from .ev_phases import active_phases
    cfg = charger_cfg if isinstance(charger_cfg, dict) else {}
    cid = cfg.get("id")
    capable = bool((getattr(host, "_phase_capable", None) or {}).get(cid, False))
    if not capable or not cfg.get("ev_phase_switching_enabled", False):
        return int(default)
    planned = (getattr(host, "_phase_grid_phases", None) or {}).get(cid)
    if planned in (1, 3):
        return int(planned)
    believed = (getattr(host, "_phase_believed", None) or {}).get(cid)
    return int(active_phases(cfg, believed, capable) or default)


def _grid_pays(decision: Any, source_code: str | None = None) -> bool:
    """(#1412) True for a charge the grid pays for: SEM commands amps, and
    the decision came from the night top-up or the deadline floor.

    Read from the decision's own SOURCE — the reason code ``decide`` gave
    it, before the stability layer, the peak clamp or the phase guard
    re-stamped it (``source_code``; the decision's own code when the caller
    has none). Never from a watt number: the stability layer bridges a
    cloud by holding the lowest current on the IDLE decision it was given,
    and that decision's budget is the thin sun — read as "the grid pays",
    a one-phase sun charge went up to three phases, 4.1 kW mostly bought.
    ``Always (max)`` is not here: it keeps the planner, whose offer is
    priced at three phases (#1008). The day's Min floor is the sun's charge
    with the grid's help, and stays on the phases the sun chose.
    """
    from .charger_types import ChargerIntent
    if decision.intent is not ChargerIntent.CHARGE_AT_AMPS:
        return False
    code = source_code if source_code is not None else decision.reason_code
    return code in (RC.CHARGER_TOP_UP, RC.CHARGER_DEADLINE)


def _plug_reading_known(host: Any, charger_cfg: dict[str, Any]) -> bool:
    """(#1412) True when this charger's plug sensor gives an answer right
    now. A sensor that is unavailable or unknown says nothing about the
    car, and a charger without one is asked through ``plug_known``. Where
    the sensor is comes from the one reader (``plug_sensor_entity``): the
    charger's own key, or the flat key of a single-charger install."""
    from .ev_availability import plug_sensor_entity
    cfg = charger_cfg if isinstance(charger_cfg, dict) else {}
    sensor = plug_sensor_entity(cfg, getattr(host, "config", None) or {})
    if not sensor:
        return True
    try:
        state = host.hass.states.get(sensor)
    except Exception:  # noqa: BLE001 — no state machine, no answer
        return False
    if state is None:
        return False
    return str(getattr(state, "state", "")).strip().lower() not in (
        "", "unavailable", "unknown", "none")


def _switch_setting(host: Any, entity: Any, value_1p: str | None, value_3p: str | None) -> Optional[int]:
    """(#1412, #1475) The phases the charger is SET to, by its phase switch
    entity's own state: 1 or 3, whoever set it. None when the switch cannot
    be read, or reads neither value (a charger's own "auto" option).

    A select's value is compared as the option it lists for that value
    (#1039): the same option a switch writes, so a value saved as a label
    reads as its option."""
    if not entity:
        return None
    try:
        state = host.hass.states.get(entity)
    except Exception:  # noqa: BLE001
        return None
    raw = getattr(state, "state", None)
    if raw is None or str(raw).strip().lower() in (
            "", "unavailable", "unknown", "none"):
        return None
    is_select = str(entity).split(".", 1)[0] in ("select", "input_select")

    def _same(a: str, b: str) -> bool:
        try:
            return float(a) == float(b)
        except (TypeError, ValueError):
            return str(a).strip().lower() == str(b).strip().lower()

    values: list[Any]
    values = []
    for value in (value_1p, value_3p):
        if value in (None, ""):
            values.append(None)
            continue
        if is_select:
            from ..utils.select_option import listed_option
            value = listed_option(host.hass, entity, str(value))
        values.append(value)
    v1, v3 = values
    if v1 is not None and v3 is not None and _same(v1, v3):
        return None         # one value for both: the reading says nothing
    for phases, value in ((1, v1), (3, v3)):
        if value is not None and _same(raw, value):
            return phases
    return None


def _one_phase_is_sems(mode_val: str, cfg_phases: int, believed: Any, sem_set: Any, set_to: int | None,
                       car_one_phase: bool = False) -> bool:
    """(#1412, #1475) True when a charger on one phase is on SEM's one
    phase — one SEM moves back to the configured three when the night needs
    it. Phase mode auto only, on a charger configured for three.

    SEM set it this plug-in (``sem_set``), or the charger reads that it is
    SET to one (``set_to``): SEM's own write from before a restart, or one
    made in the charger's app. In auto the phases are SEM's to choose,
    whoever set them — by day the planner already switched such a charger
    up, and only the night left it on one phase (#1475). Never a one-phase
    CAR: it draws on one phase while the charger is set to three."""
    return (str(mode_val) not in ("1", "3") and cfg_phases == 3
            and believed == 1 and not car_one_phase
            and (sem_set == 1 or set_to == 1))


def _set_to_for_return(contra: dict[str, Any], cfg_phases: int, set_to: int | None) -> int | None:
    """(#1475) The charger's own one-phase reading, as far as it may bring
    SEM's return to the configured count: not once a switch to that count
    failed this plug-in (the draw, or the box's report, said it did not
    take). The reading is then the charger's answer, as a one phase SEM set
    is once the draw drops ``set_by_sem``. Without this a slow report brought
    a second write, and "not taking" blocked the day's switch up too."""
    if (contra or {}).get("target") == cfg_phases and int(
            (contra or {}).get("count") or 0) > 0:
        return None
    return set_to


def _grid_energy_owed(host: Any, cid: str) -> bool:
    """(#1412) True when tonight owes this charger grid energy: the night
    plan the loop made this cycle has more than 0.1 kWh to deliver. The loop
    makes a plan only for a charger whose mode charges at night and whose
    target is not met, so no plan is "nothing to buy". The night return to
    the configured phases waits for a reason: a car plugged in for days was
    written twice a day on its installation with nothing to charge."""
    plan = (getattr(host, "_night_plan_per_charger", None) or {}).get(cid)
    if plan is None:
        return False
    try:
        return float(getattr(plan, "remaining_kwh", 0.0) or 0.0) > 0.1
    except (TypeError, ValueError):
        return False


def _forget_phases(host: Any, cid: str) -> None:
    """(#1412) Drop what SEM believes about this charger's phases: the
    count, whether SEM set it, and the night's count. The configured count
    is the answer again, as before any measurement."""
    for name in ("_phase_believed", "_phase_set_by_sem", "_phase_grid_phases",
                 "_phase_car_one_phase", "_phase_one_leg_cycles",
                 "_phase_belief_read"):
        (getattr(host, name, None) or {}).pop(cid, None)


def _one_phase_falls_short(host: Any, cid: str, charger_cfg: dict[str, Any],
                           voltage: float) -> bool:
    """(#1412) True when a running grid charge must leave SEM's own one
    phase: it cannot reach its need by the deadline there, even at the
    highest current — or there is no deadline to judge by.

    From this cycle's night plan (``remaining_kwh``, ``hours_to_deadline``).
    No plan, no deadline hours, or a deadline that has passed: a grid charge
    has no reason to run at a third of the power, so it runs on the
    configured phases (True). Only a plan that says nothing is owed answers
    False — then nothing should be charging for it.
    """
    from ..devices.base import resolve_max_current
    plan = (getattr(host, "_night_plan_per_charger", None) or {}).get(cid)
    if plan is None:
        return True
    try:
        need_kwh = float(getattr(plan, "remaining_kwh", 0.0) or 0.0)
        hours = getattr(plan, "hours_to_deadline", None)
        hours = None if hours is None else float(hours)
    except (TypeError, ValueError):
        return True
    if need_kwh <= 0.1:
        return False
    if hours is None or hours <= 0:
        return True
    config = getattr(host, "config", None) or {}

    def _get(key: str, default: Any = None) -> Any:
        for src in (charger_cfg, config):
            val = (src or {}).get(key)
            if val is not None:
                return val
        return default

    one_phase_kwh = float(resolve_max_current(_get)) * float(voltage) * hours / 1000.0
    return need_kwh > one_phase_kwh * 0.95


def _power_on_offer_w(decision: Any, charger_cfg: dict[str, Any], config: dict[str, Any],
                      voltage: float, peak_allowed_w: float | None = None) -> float:
    """(#1008) Watts this charger may draw — what the phase planner asks.

    ``budget_w`` answers a narrower question: how much SOLAR ``decide``
    sized for this car. Under ``CHARGE_MAX`` there is no such number —
    Always (max) is not budget-limited, so the field is 0.0 by
    construction. Read raw, the planner saw "no power at all": it never
    scaled a one-phase car up to three, and a three-phase car scaled
    DOWN ten minutes in. The charger may in fact draw its own ceiling,
    with the grid paying for whatever the sun does not.

    Three phases is the question, so the ceiling is priced at three —
    a charger whose maximum is the three-phase minimum then correctly
    shows no headroom to switch for. The ceiling itself comes from
    ``resolve_max_current``, the one place that key is read (#746).

    ``peak_allowed_w`` is what the meter may still buy for the rest of
    this quarter hour, and it caps the answer. ``clamp_to_peak_slot``
    prices its own clamp with the CONFIGURED phase count, so on a
    charger configured 1-phase it can leave ``CHARGE_MAX`` standing at
    an allowance that three phases would blow straight through. Never
    ask for three phases the meter cannot pay for.

    Every other reader of a decision's watts already asks the intent
    first (``solar_commitment_w``, ``commanded_power_w``, the per-phase
    guard). This is that same question, asked once, for this one.
    """
    from ..devices.base import resolve_max_current
    from .charger_types import ChargerIntent, commanded_power_w
    if decision.intent is not ChargerIntent.CHARGE_MAX:
        return float(decision.budget_w or 0.0)

    def _get(key: str, default: Any = None) -> Any:
        for src in (charger_cfg, config):
            val = (src or {}).get(key)
            if val is not None:
                return val
        return default

    offer = commanded_power_w(
        decision, phases=3, voltage=float(voltage),
        max_current_a=resolve_max_current(_get),
    )
    if peak_allowed_w is not None:
        try:
            offer = min(offer, max(0.0, float(peak_allowed_w)))
        except (TypeError, ValueError):
            pass
    return offer


def _session_charger_id(host: Any, dev: Any = None) -> Optional[str]:
    """(#1024) Which charger a session belongs to.

    ``dev`` is that charger's device, passed in by the per-charger loop
    (#1462: no swap, and no fallback to the host's active pointer). A
    legacy install with no per-charger devices has no id to give.
    """
    for cid, candidate in (getattr(host, "_ev_devices", None) or {}).items():
        if candidate is dev:
            return cast("Optional[str]", cid)
    return getattr(dev, "device_id", None)


def _charger_grid_rate(host: Any, dev: Any = None) -> Any:
    """(#1417) What THIS charger's grid kWh cost now, per kWh.

    A charger may buy on its own tariff (a Messkonzept 12 cascade: the car
    and the heat pump on a cheaper second meter). Its grid kWh then cost
    the price the import booking gives it (``DeviceTariffs.booked_price``):
    its own, or on a shared meter that meter's one price. Its session cost
    used the house rate, so the Money tab's car price showed the house's.
    No own tariff, or none readable: the house rate, read as before.
    """
    house = getattr(getattr(host, "_energy_calculator", None), "_import_rate", 0.0)
    # (#1462) the device it is given; none → the house rate, never the
    # host's active pointer
    controller = getattr(host, "_surplus_controller", None)
    tariffs = getattr(controller, "device_tariffs", None)
    if dev is None or tariffs is None:
        return house
    devices = getattr(controller, "_devices", None)
    try:
        price = tariffs.booked_price(
            dev, list(devices.values()) if isinstance(devices, dict) else [dev])
    except Exception:  # noqa: BLE001 — a bad tariff never costs a session
        return house
    # a negative spot price is a price, as the booking takes it
    if (isinstance(price, bool) or not isinstance(price, (int, float))
            or not math.isfinite(price)):
        return house
    return float(price)


def _charger_meter_entity(host: Any, key: str, dev: Any = None) -> Optional[str]:
    """(#1024) THIS charger's own meter entity for ``key``.

    Per-charger config first; the top-level keys belong to the primary
    charger only (the #639 convention), never to its siblings."""
    cfg = getattr(host, "config", None) or {}
    chargers = cfg.get("ev_chargers") or []
    cid = _session_charger_id(host, dev)
    per: dict[str, Any]
    per = next((c for c in chargers if c.get("id") == cid), {}) or {}
    is_primary = not chargers or (chargers[0].get("id") == cid)
    return per.get(key) or (cfg.get(key) if is_primary else None)


def _charger_meter_readings(host: Any, dev: Any = None) -> tuple[float | None, float | None]:
    """(#1024) THIS charger's own meters, in kWh, or None when unknown or
    unreadable this cycle: (session counter, lifetime counter)."""
    from .units import energy_state_to_kwh

    def _read(key: str) -> float | None:
        entity = _charger_meter_entity(host, key, dev)
        if not entity:
            return None
        hass = getattr(host, "hass", None)
        try:
            return energy_state_to_kwh(hass.states.get(entity), default=None)  # type: ignore[union-attr]  # a None raises and is caught below
        except Exception:  # noqa: BLE001 — an unreadable meter is "no reading"
            return None

    return _read("ev_session_energy_sensor"), _read("ev_total_energy_sensor")


def _finished_session_record(host: Any, session: Any = None, dev: Any = None) -> dict[str, Any]:
    """(#1024) The stored shape of a finished session — everything the
    EV card's session list and the CSV export show."""
    cid = _session_charger_id(host, dev)
    sd = session if session is not None else host._session_data
    dets = getattr(host, "_ev_taper_detectors", None) or {}
    det = dets.get(cid)
    # (#1462) the host's primary detector only for a host with no per-charger
    # detectors at all — never a sibling's answer for this charger
    if det is None and not dets:
        try:
            det = host._ev_taper_detector
        except Exception:  # noqa: BLE001 — a bare double has no detector
            det = None
    currency = getattr(getattr(getattr(host, "hass", None), "config", None),
                       "currency", None)
    return {
        "timestamp": sd.start_time,
        "end": dt_util.now().isoformat(),
        "charger_id": cid,
        "energy_kwh": round(sd.energy_kwh, 2),
        "solar_share_pct": round(sd.solar_share_pct, 1),
        "cost": round(float(sd.cost_chf or 0.0), 2),
        # (#1088) the session's grid CO2, kg
        "co2_kg": round(float(getattr(sd, "co2_kg", 0.0) or 0.0), 2),
        "currency": currency if isinstance(currency, str) else "",
        "duration_min": round(sd.duration_minutes, 1),
        "energy_source": getattr(sd, "energy_source", "sem_estimate"),
        "taper_detected": bool(getattr(det, "full_detected", False)),
    }


def _phase_by_current_ready(host: Any, cid: str, device: Any, now: float) -> bool:
    """(#1015) Can this charger's phases be set by one current per phase?

    The builder wires it when the service is there at start-up; an
    integration that loads after SEM is asked again here, at most once a
    minute, through the same one producer. Never true for a device that
    was not wired: no capability, no switching.
    """
    if device is None:
        return False
    if isinstance(getattr(device, "phase_service", None), str):
        return not _phase_circuit_shared(host, cid, device, now)
    asked = getattr(host, "_phase_wire_asked", None)
    if asked is None:
        asked = host._phase_wire_asked = {}
    last = asked.get(cid)
    if last is not None and now - last < 60.0:
        return False
    asked[cid] = now
    from ..hardware_detection import wire_phase_service
    try:
        wired = bool(wire_phase_service(host.hass, device, cid)) and \
            isinstance(getattr(device, "phase_service", None), str)
    except Exception:  # noqa: BLE001 — unknown is not a capability
        return False
    return wired and not _phase_circuit_shared(host, cid, device, now)


#: (#1015) the status a charger shows when its per-phase limit is shared
PHASE_STATE_SHARED_CIRCUIT = "shared_circuit"


def _phase_circuit_shared(host: Any, cid: str, device: Any, now: float) -> bool:
    """(#1015) Is this charger's per-phase limit shared with another SEM
    charger? Then it does not switch phases by current, and its status says
    so (``shared_circuit``). Asked once a minute; the answer is kept."""
    memo = getattr(host, "_phase_circuit_memo", None)
    if memo is None:
        memo = host._phase_circuit_memo = {}
    at, reason = memo.get(cid, (None, None))
    if at is None or now - at >= 60.0:
        from .. import hardware_detection as hd
        others = list((getattr(host, "_ev_devices", None) or {}).values())
        try:
            reason = hd.shared_phase_circuit(host.hass, device, others)
        except Exception:  # noqa: BLE001 — cannot tell: do not switch
            # CAUSE: this except — the registry/state read of the circuit raised
            reason = "the circuit could not be read"
        if reason and memo.get(cid, (None, None))[1] != reason:
            _LOGGER.warning(
                "#1015 %s: phase switching by current is off — %s", cid, reason)
        memo[cid] = (now, reason)
    states = getattr(host, "_phase_switch_states", None)
    if states is None:
        states = host._phase_switch_states = {}
    if reason:
        states[cid] = PHASE_STATE_SHARED_CIRCUIT
        return True
    if states.get(cid) == PHASE_STATE_SHARED_CIRCUIT:
        states.pop(cid, None)
    return False



def _track_session(host: Any, power: PowerReadings, power_flows: PowerFlows,
                   plug_known: bool, *, dev: Any, session: Any,
                   last_connected: bool, connected: bool) -> tuple[Any, bool]:
    """Track per-session energy, cost, and source attribution for ONE charger.

    Runs every cycle. Detects session start (this charger's power > 50 W),
    accumulates solar/grid/battery energy from power flows, calculates cost
    and solar share. Session ends when this charger's car disconnects (data
    kept for display). Returns ``(session, last_connected)``.

    Args:
        power: Current sensor readings.
        power_flows: Instantaneous power flow split for this charger.
        plug_known: (#1153) False for a charger with no plug sensor of
            its own: its "no car" only means its draw stopped, so the
            session is not ended on it.
        dev, session, last_connected, connected: THIS charger's device,
            session, plug state last cycle and confirmed plug state now.
    """
    update_interval = host.config.get("update_interval", DEFAULT_UPDATE_INTERVAL)
    hours = update_interval / 3600.0

    # Detect session end: EV was connected, now disconnected.
    # (#753 / #638) ``connected`` is already the CONFIRMED
    # answer — ``_confirm_ev_connection`` debounced it at the top of the
    # cycle (never inside the boot warm-up: PROD 2026-08-11, a restart's
    # warm-up 'unplug' finalized a 6 kWh session and restarted it at
    # 1.6 kWh; and only after three consecutive disconnected cycles,
    # absorbing the KEBA UDP blip family #35/#595). Debouncing again
    # here would cost a real unplug six cycles and split the cycle's one
    # answer back in two, which is the bug that moved it to the source.
    # (#1153) Unknown is not gone: a charger with no plug sensor reads
    # "no car" three cycles after its draw stops, which is a pause, not
    # an unplug. Its session is not ended on it.
    if last_connected and not connected and plug_known:
        # Session ended — update lifetime stats and keep data for display
        if session.active and session.energy_kwh > 0.1:
            if host._storage:
                host._storage.update_lifetime_ev_stats(
                    session_energy=session.energy_kwh,
                    solar_energy=session.solar_energy_kwh,
                    grid_energy=session.grid_energy_kwh,
                    battery_energy=session.battery_energy_kwh,
                    cost=session.cost_chf,
                )
                _LOGGER.info(
                    "Session ended: %.1fkWh (%.0f%% solar), lifetime: %s",
                    session.energy_kwh,
                    session.solar_share_pct,
                    host._storage.get_lifetime_ev_stats(),
                )
        # (#1024) The session record — ONE writer, here, where the
        # session ends with THIS charger's data passed in. It used to
        # be written from ``_update_ev_intelligence`` on the fleet-wide
        # disconnect with the primary's data, so a second charger's
        # sessions were never recorded.
        # Only a session that is still ACTIVE ends here. A finished
        # session's data is kept for display, so gating on energy alone
        # re-recorded it on every later plug + unplug without a charge —
        # the old writer's bug, every August session stored twice.
        if (session.active and session.energy_kwh > 0
                and host._storage):
            host._storage.add_session_to_history(
                _finished_session_record(host, session, dev))
        session.active = False
        last_connected = False
        return session, last_connected

    last_connected = connected

    # Detect session start: EV charging and no active session.
    # v1.6.8: per-charger power. The per-charger loop passes THIS
    # charger's device and session (#1462), so the start-detection
    # threshold keys off THIS charger's draw, not the fleet sum.
    this_power_w = host._this_charger_power(dev, power)
    if this_power_w > 50 and not session.active:
        session = SessionData(
            active=True,
            start_time=dt_util.now().isoformat(),
        )

    if not session.active:
        return session, last_connected

    # (#1024) The flows say how this cycle's draw SPLITS. They do not
    # say how much it was: on PROD they covered 69–90 % of KEBA's own
    # session meter. The total comes from the charger's meter
    # (session_energy.step); the split is scaled up to it.
    solar_increment = power_flows.solar_to_ev * hours / 1000.0
    grid_increment = power_flows.grid_to_ev * hours / 1000.0
    battery_increment = power_flows.battery_to_ev * hours / 1000.0

    # Cost: direct grid at the current import rate, battery-sourced at
    # what its stored energy cost to put in — the provenance pool's rate,
    # the same one the battery savings price from. (#793: this increment
    # was priced at ZERO, so a car charged off a grid-filled battery
    # looked free while the grid purchase sat in the import cost.)
    # (#1417) "The current import rate" is THIS charger's: its own
    # tariff when it has one, else the house's.
    import_rate = _charger_grid_rate(host, dev)
    cost_increment = (
        grid_increment * import_rate
        + battery_increment * host._energy_calculator.ev_battery_cost_rate()
    )

    from .session_energy import seed_from_legacy, step as _session_step
    sd = session
    if not isinstance(getattr(sd, "meter", None), dict):
        sd.meter = {}
    if not sd.meter and sd.energy_kwh > 0:
        seed_from_legacy(sd.meter, sd.energy_kwh, sd.solar_energy_kwh,
                         sd.grid_energy_kwh, sd.battery_energy_kwh, sd.cost_chf)
    session_kwh, lifetime_kwh = _charger_meter_readings(host, dev)
    # (#1101) …less a lifetime step this cycle that no box drew, and
    # without a rise the step check has not seen yet.
    lifetime_entity = _charger_meter_entity(host, "ev_total_energy_sensor", dev)
    not_drawn = getattr(host._energy_calculator,
                        "ev_counter_step_not_drawn", None)
    lifetime_skip = not_drawn(lifetime_entity) if not_drawn else None
    judged = getattr(host._energy_calculator, "ev_counter_judged_kwh", None)
    held = judged(lifetime_entity, lifetime_kwh) if judged else None
    if isinstance(held, (int, float)) and not isinstance(held, bool):
        lifetime_kwh = held
    totals = _session_step(
        sd.meter,
        solar_kwh=solar_increment, grid_kwh=grid_increment,
        battery_kwh=battery_increment, cost=cost_increment,
        power_w=this_power_w, hours=hours,
        session_meter_kwh=session_kwh, lifetime_meter_kwh=lifetime_kwh,
        import_rate=import_rate, lifetime_skip=lifetime_skip,
    )
    sd.energy_kwh = totals.energy_kwh
    sd.solar_energy_kwh = totals.solar_kwh
    sd.grid_energy_kwh = totals.grid_kwh
    sd.battery_energy_kwh = totals.battery_kwh
    sd.cost_chf = totals.cost
    sd.energy_source = totals.source
    # (#1088) CO2 of the car's grid energy: this cycle's grid kWh at the
    # grid's intensity now (the live reading when the CO2 soak flag is
    # on, else the fixed average — the same rule as the CO2-avoided
    # books). Energy-weighted: the session's grid kWh times the mean
    # intensity over the kWh it drew, so a meter-corrected total keeps
    # the right weight.
    try:
        kg_now = host._energy_calculator.grid_co2_kg_now()
        if grid_increment > 0:
            sd.meter["flow_co2_kg"] = sd.meter.get("flow_co2_kg", 0.0) + grid_increment * kg_now
            sd.meter["flow_co2_grid_kwh"] = sd.meter.get("flow_co2_grid_kwh", 0.0) + grid_increment
        g = sd.meter.get("flow_co2_grid_kwh", 0.0)
        mean_kg = (sd.meter.get("flow_co2_kg", 0.0) / g) if g > 0 else kg_now
        sd.co2_kg = round(max(0.0, float(sd.grid_energy_kwh or 0.0)) * mean_kg, 3)
    except Exception:  # noqa: BLE001 — CO2 is reporting; never costs a session
        pass

    # Solar share
    if session.energy_kwh > 0:
        session.solar_share_pct = round(
            session.solar_energy_kwh / session.energy_kwh * 100, 1
        )

    # Duration and average power
    try:
        from datetime import datetime
        start = datetime.fromisoformat(session.start_time)
        now = dt_util.now()
        session.duration_minutes = round(
            (now - start).total_seconds() / 60.0, 1
        )
    except (ValueError, TypeError):
        pass

    if session.duration_minutes > 0:
        session.avg_power_w = round(
            session.energy_kwh * 60000.0 / session.duration_minutes, 0
        )
    return session, last_connected


class EVControlMixin(_TypedHost):
    """EV control methods for SEMCoordinator.

    Expects the coordinator to have these attributes:
    - _ev_device, _ev_stalled_since, _ev_enable_surplus_since
    - _ev_charge_started_at, _ev_last_change_time
    - _flow_calculator, _forecast_reader, _load_manager
    - _energy_calculator, _session_data, _last_ev_connected
    - config, hass
    """

    def _get_active_charger_config(self) -> dict[str, Any]:
        """Get config dict for the currently active charger (#193).

        Returns the per-charger config from ev_chargers[] if available,
        otherwise an empty dict (caller falls back to global config).
        """
        return self._charger_config_for(getattr(self, '_ev_device', None))

    def _charger_config_for(self, ev_device: Any) -> dict[str, Any]:
        """(#1462) The ev_chargers[] row of THIS device, else ``{}``.

        Keyed on the device it is given, never on the host's active
        pointer, so a loop over the chargers reads each one's own row."""
        if ev_device is None:
            return {}
        device_id = getattr(ev_device, 'device_id', None)
        if device_id is None:
            return {}
        ev_chargers = self.config.get("ev_chargers", [])
        for cfg in ev_chargers:
            if cfg.get("id") == device_id:
                return cast("dict[str, Any]", cfg)
        return {}

    def _tariff_optimized_for(self, charger_cfg: dict[str, Any]) -> bool:
        """True when this charger's mode defers to cheap tariff windows.

        Post-#277 Phase C: derived from the named ``charge_mode``
        (only ``solar_plus_cheap`` defers — every other mode either
        always charges, never charges, or follows zone/surplus rules
        without tariff awareness). The legacy
        ``switch.sem_charger_{id}_tariff_optimized`` was removed in
        Phase C; this helper kept the same name so the existing
        callers (``ev_control`` planner, today_plan composer, EV card
        attributes) didn't have to change.

        Returns False on missing config or hass — defensive only;
        every supported install has ``charge_mode`` set post-v5
        migration so the resolver always answers.
        """
        hass = getattr(self, "hass", None)
        if hass is None or not isinstance(charger_cfg, dict):
            return False
        from ..consts.ev_charge_modes import (
            MODE_USES_TARIFF,
            effective_charge_mode_for,
        )
        return effective_charge_mode_for(
            hass, self.config, charger_cfg,
        ) in MODE_USES_TARIFF

    def _charger_target_time(self, charger_cfg: dict[str, Any]) -> str:
        """Per-charger ``HH:MM`` charge-by deadline (#246), or global / default
        — the one resolver's answer (#1023)."""
        return departure_hhmm(charger_cfg, self.config)

    def _departure_gap_for(self, charger_cfg: dict[str, Any], now: Optional[datetime] = None) -> bool:
        """(#1308) In the hours after the night end and before this charger's
        departure, with *Finish by departure* on: the one time a plan is made
        by day. Shut at night (the night path owns it), for a mode that never
        grids, and when another night opens before the car leaves."""
        cfg = charger_cfg or {}
        if not cfg.get("finish_by_departure"):
            return False
        try:
            if self.time_manager.is_night_mode():
                return False
        except (AttributeError, ValueError, TypeError):
            return False
        if not self._mode_allows_night_charging(cfg):
            return False
        now = now or dt_util.now()
        departure = departure_for(
            cfg, now, self.config,
            calendar_next=_calendar_next_for(self, str(cfg.get("id") or "")))
        if departure is None or departure <= now:
            return False
        try:
            night_start = self.time_manager.get_night_window()[0]
        except (ValueError, AttributeError, TypeError, IndexError):
            night_start = None
        from .ev_tariff_planner import resolve_deadline
        next_open = resolve_deadline(now, night_start) if night_start else None
        # No window to compare with: shut. A grid charge at day price needs
        # the proof that no night comes first.
        return next_open is not None and departure <= next_open

    def _compute_night_plan(
        self, charger_cfg: dict[str, Any], remaining_to_min_kwh: float, energy: Any = None,
        *, night_over: bool = False,
    ) -> NightChargePlan:
        """Build the per-charger night charge plan (deadline + tariff) (#246/#247).

        Gathers the inputs (deadline, charger current limits, tariff price
        window) and delegates the decision to the pure ``plan_night_charge``.
        Safe to call every cycle — degrades to a plain "charge now" plan when no
        deadline / tariff data is available.
        """
        cfg = charger_cfg or {}

        def _pc(key: str, default: int) -> Any:
            v = cfg.get(key)
            return v if v is not None else self.config.get(key, default)

        # (#440 ADR 0010 #3) effective min = max(loadpoint_min, vehicle_min).
        # Fall through to the global ``ev_min_current`` when neither
        # per-charger value is set.
        from .decide import effective_min_amps
        _effective_cfg = {
            "ev_min_current": _pc("ev_min_current", 6),
            "vehicle_min_current": cfg.get("vehicle_min_current"),
        }
        min_amps = effective_min_amps(_effective_cfg, 6)
        # Hardware limits resolve per-charger-then-fleet, same as everything
        # else here (#716). Reading ``ev_max_current`` off the fleet plans a
        # 16 A box as if it were the 32 A one; the device's own rating still
        # gets the last word below, because config can out-claim the box.
        max_amps = int(_pc("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT))
        ev = getattr(self, "_ev_device", None)
        if ev is not None:
            max_amps = int(getattr(ev, "max_current", max_amps))
        phases = _phases_now(self, cfg, int(_pc("ev_phases", 3)))   # (#1412)
        # ``ev_voltage`` is read by every other watts-per-amp conversion in
        # the codebase — decide.py, the energy calculator, and
        # ``_night_deliverable_kwh`` in this very file. This one alone
        # hardcoded 230, so a 240 V install was planned 4% short (#716).
        #
        # A non-positive or unparseable value falls back to the default
        # rather than through to ``amps_from_headroom``'s 1.0 W/A floor:
        # that floor would not crash, it would saturate the charger to max
        # current on a junk config value — the same fails-open shape the
        # peak limit was hardened against in this issue.
        try:
            voltage = float(_pc("ev_voltage", DEFAULT_VOLTAGE_PER_PHASE))
        except (TypeError, ValueError):
            voltage = float(DEFAULT_VOLTAGE_PER_PHASE)
        if voltage <= 0:
            voltage = float(DEFAULT_VOLTAGE_PER_PHASE)
        watts_per_amp = phases * voltage

        tariff_optimized = self._tariff_optimized_for(cfg)
        target_time = self._charger_target_time(cfg)
        # Split try blocks (#281/D4): a single try around both would let a
        # later failure overwrite an earlier successful read.
        try:
            night_end = self.time_manager.get_night_end_time()
        except (ValueError, AttributeError):
            night_end = DEFAULT_EV_TARGET_TIME
        # (#1308) Where the next night opens: a departure before it is
        # charged for until tonight's end only.
        try:
            night_start = self.time_manager.get_night_window()[0]
        except (ValueError, AttributeError, TypeError, IndexError):
            night_start = None
        try:
            window_h = self.time_manager.get_night_window_hours()
        except (ValueError, AttributeError):
            window_h = 8.0

        # Realistic peak-managed rate (#274/C1): night charging is sized from the
        # house load to keep grid import <= the peak limit, so the rate the car
        # actually sustains is (peak_limit - expected home consumption) / W-per-A,
        # NOT the charger max. Using the learned overnight consumption pattern (or
        # the rolling monthly average) here is what stops the planner waiting for a
        # cheap window it can't fill at the peak-limited rate and then missing Min.
        peak_limit_w = self._planning_peak_w()
        expected_home_w = self._expected_night_home_w(energy, window_h)
        # Subtract draw already committed to higher-priority chargers this cycle
        # so the fleet shares one peak budget (#274/H1).
        committed_w = getattr(self, "_night_committed_w", 0.0)
        # (#630) running cheap-hours loads keep their power — the EV's
        # headroom is what's left AFTER them (device-priority agreement:
        # a load already on is never squeezed by the EV's top-up rate).
        _sc = getattr(self, "_surplus_controller", None)
        if _sc is not None:
            try:
                committed_w += float(_sc.grid_funded_draw_w() or 0.0)
            except (TypeError, ValueError, AttributeError):
                pass  # no controller / mock host — no load draw to reserve
        peak_managed_amps = amps_from_headroom(
            peak_limit_w - expected_home_w - committed_w,
            watts_per_amp,
            min_amps,
            max_amps,
        )

        # Cheapest contiguous window covering the remaining need (block-wise) (#247).
        # (#638 one-gate C3) The private cheap-window selection is RETIRED.
        # The joint plan's blocks are the only WHEN for the night — the
        # overlay (both coordinator sites) is the sole writer of
        # ``should_wait_for_cheap``/``next_cheap_start``, so an uncovered
        # night fails open to CHARGING at the deadline/top-up floor. The
        # dwell hysteresis died with the selector: it damped the selector's
        # own price flapping, and plan blocks do not flap — the packer's
        # min_run/min_gap quantization protects the contactor instead.
        now = dt_util.now()
        _deadline_at = departure_for(
            cfg, now, self.config,
            calendar_next=_calendar_next_for(self, str(cfg.get("id") or "")))
        # (#1456) where the tariff changes inside an hour, up to the later
        # of the departure and a day and a half: the hold-through-dear-hours
        # rule reads each part, not the hour's start. Only that rule reads
        # them, and only in a cheap-hours mode.
        _level_edges: Sequence[Any]
        _level_edges = ()
        if tariff_optimized:
            from .day_ledger import tariff_edges
            _horizon = now + timedelta(hours=36)
            if isinstance(_deadline_at, datetime) and _deadline_at > _horizon:
                _horizon = _deadline_at
            _level_edges = tariff_edges(
                getattr(self, "_tariff_provider", None), now, _horizon)
        plan = plan_night_charge(
            now=now,
            remaining_to_min_kwh=remaining_to_min_kwh,
            min_amps=min_amps,
            max_amps=max_amps,
            watts_per_amp=watts_per_amp,
            target_time=target_time,
            night_end=night_end,
            night_start=night_start,
            tariff_optimized=tariff_optimized,
            peak_managed_amps=peak_managed_amps,
            # (#967) the tariff's own classification, so an UNCOVERED night in
            # a cheap-hours mode holds through an expensive hour instead of
            # starting at the window open. The overlay still wins when the
            # joint plan covers the car.
            level_at=PriceView(
                getattr(self, "_tariff_provider", None)).hold_level_at_fn(),  # (#1372, #1387)
            # (#1023) The next departure as a moment: a weekday's time may
            # be more than a day away.
            deadline_at=_deadline_at,
            level_edges=_level_edges,
            # (#1308) the charger's own switch; ``night_over`` says the
            # caller is in the gap after the night end.
            finish_by_departure=bool(cfg.get("finish_by_departure", False)),
            night_over=bool(night_over),
            # (#1609) a kWh need's hours end where the car's day rolls
            need_end=kwh_day_end(cfg, now, self.config),
            # (#1415) the departure floor's amps by this charger's measured
            # draw, not the nameplate.
            wpa_table=_wpa_table_or_none(self, cfg, phases),
        )
        return plan

    def _night_deliverable_kwh(self, charger_cfg: dict[str, Any]) -> float:
        """Energy tonight's window can deliver to this charger (#501).

        Hours from the night-window start to the charger's ``Charge by``
        deadline (clamped to the window) × max current. Feeds the
        daytime ``min_plus_solar`` floor gate in ``decide.py`` — the
        floor only engages when the remaining Min exceeds this, i.e.
        when deferring to the night top-up would risk the guarantee.

        Uses max current (the rate a forcing deadline can ramp to),
        not the peak-managed rate: the night planner's own reachability
        check + "can't reach Min in time" notification remain the
        backstop for peak-constrained nights. Errs toward
        self-consumption (``inf`` on any parse failure = floor stays
        off), matching the mode's documented daytime behaviour.
        """
        try:
            night_start, _ = self.time_manager.get_night_window()
            window_h = self.time_manager.get_night_window_hours()
            cfg = charger_cfg if isinstance(charger_cfg, dict) else {}
            # (#1023) The departure the card shows, not the window's end —
            # the next one, so tonight's window ends at tomorrow's weekday
            # time.
            _now_ndk = dt_util.now()
            _cal_ndk = _calendar_next_for(self, str(cfg.get("id") or ""))
            # (#1087) this call degrades the deadline to "%H:%M" + mod-24h
            # arithmetic below — correct for "today or tomorrow" (the
            # weekday table's own shape) but wrong for a calendar event
            # days out, which would wrap back to looking like tomorrow.
            # A deadline that far away carries no urgency for THIS
            # window's hours anyway, so it is left out here only; the
            # other 4 call sites still get the real calendar datetime.
            if _cal_ndk is not None and (_cal_ndk - _now_ndk) > timedelta(hours=36):
                _cal_ndk = None
            deadline = departure_for(
                cfg, _now_ndk, self.config, calendar_next=_cal_ndk,
            ).strftime("%H:%M")
            sh, sm = night_start.split(":")[:2]
            dh, dm = deadline.split(":")[:2]
            start_min = int(sh) * 60 + int(sm)
            deadline_min = int(dh) * 60 + int(dm)
            hours = ((deadline_min - start_min) % (24 * 60)) / 60.0
            hours = min(hours, window_h)
            # (#789) The same three constants the ceiling above is planned
            # from. Nothing writes ``ev_max_current`` — there is no config
            # field for it (#746) — so this fallback IS the normal path, and
            # it used to read 16 while ``_compute_night_plan`` forty lines up
            # read 32. On a 32 A charger the night looked half as deliverable
            # as it is, so SEM started earlier and booked more cheap slots
            # than the night needed. Same shape as #716, which fixed the
            # hardcoded 230 in the plan and left its twin here.
            max_a = float(
                cfg.get("ev_max_current")
                or self.config.get("ev_max_current", DEFAULT_MAX_CHARGING_CURRENT)
            )
            phases = _phases_now(self, cfg, int(      # (#1412)
                cfg.get("ev_phases") or self.config.get("ev_phases", DEFAULT_PHASES)
            ))
            voltage = float(
                cfg.get("ev_voltage")
                or self.config.get("ev_voltage", DEFAULT_VOLTAGE_PER_PHASE)
            )
            return hours * max_a * phases * voltage / 1000.0
        except (ValueError, TypeError, AttributeError):
            return float("inf")

    def _expected_night_home_w(self, energy: Any, window_hours: float = 8.0) -> float:
        """Expected average home consumption (W) over the upcoming night window.

        Reuses the learned hourly consumption pattern (ConsumptionPredictor) when
        it's trained — averaging the first ``window_hours`` of its 24h forecast,
        which are the night hours — then falls back to this month's home kWh
        over the hours SEM booked them in, then the config estimate. Pulled
        out so the peak-aware night plan (#274/C1) sizes the charge rate from
        real data.

        (#1508) The month's kWh were divided by the days since the 1st. On a
        month SEM began late they cover far fewer: 25 hours of a 2 kW house
        read 120 W on the 18th. A day of hours is the least that averages a
        night with a day.
        """
        now = dt_util.now()
        predictor = getattr(self, "_predictor", None)
        if predictor is not None:
            try:
                hourly = predictor.predict_consumption_24h(now)  # W per hour
                n = max(1, min(len(hourly), int(round(window_hours)) or 1))
                window = [v for v in hourly[:n] if v is not None]
                if window:
                    return max(0.0, sum(window) / len(window))
            except Exception:
                pass
        hours = getattr(energy, "monthly_hours", 0.0) if energy is not None else 0.0
        if hours >= MIN_MONTH_HOURS and getattr(energy, "monthly_home", 0) > 0:
            return max(0.0, energy.monthly_home / hours * 1000.0)
        return DAILY_HOME_GUESS_KWH / 24.0 * 1000.0

    async def _maybe_warn_unreachable_deadline(
        self, cid: str, charger_cfg: dict[str, Any], plan: NightChargePlan,
    ) -> None:
        """Notify (once) when a charge target can't be met by its deadline (#246).

        Clears the warning flag the moment the deadline becomes reachable again,
        so a forecast that flips reachable/unreachable doesn't spam.
        """
        nm = getattr(self, "_notification_manager", None)
        if nm is None or plan.deadline_dt is None:
            return
        name = charger_display_name(getattr(self, "hass", None), charger_cfg)  # (#1053)
        flag_key = cid or (charger_cfg or {}).get("id") or name  # dedup by id (#274/M3)
        # Only warn when the user opted into deadline/tariff behaviour (#274/C1) —
        # plan.should_warn_unreachable already encodes (not reachable) AND
        # (forcing OR tariff). Otherwise clear any prior warning.
        if not plan.should_warn_unreachable:
            nm.clear_deadline_warning(charger_name=name, flag_key=flag_key)
            return
        try:
            await nm.notify_ev_deadline_unreachable(
                remaining_kwh=plan.remaining_kwh,
                hours_left=plan.hours_to_deadline or 0.0,
                # (#1308) when charging stops, the moment the hours count to
                deadline=(plan.charge_end_dt or plan.deadline_dt).strftime("%H:%M"),
                charger_name=name,
                flag_key=flag_key,
            )
        except Exception as e:  # notifications must never break the control loop
            _LOGGER.debug("Deadline-unreachable notify failed: %s", e)

    SOLAR_CHARGING_STATES = {
        ChargingState.SOLAR_CHARGING_ACTIVE,
        ChargingState.SOLAR_SUPER_CHARGING,
        ChargingState.SOLAR_FULL_POWER,     # (#1403)
        ChargingState.SOLAR_CHARGING_ALLOWED,
        ChargingState.SOLAR_MIN_PV,
    }

    SOLAR_PAUSE_STATES = {
        ChargingState.SOLAR_PAUSE_LOW_BATTERY,
        ChargingState.SOLAR_WAITING_BATTERY_PRIORITY,
    }

    def _get_peak_limit_w(self) -> float:
        """Get peak limit in watts from load manager or config.

        Returns ``math.inf`` when the install declared it has no grid ceiling
        (#716, ``peak_limit_unlimited``). Callers must size against this via
        :func:`amps_from_headroom`, which saturates before rounding —
        ``round(float('inf'))`` raises ``OverflowError``.

        Note what does NOT make this unlimited: ``load_management_enabled =
        False``. That switch governs whether SEM *sheds* to defend the ceiling;
        the ceiling itself still constrains anything SEM *sizes*. Unlimited is
        an explicit boolean and never inferred — a limit that fails open is how
        a 5 kW house got handed a 10 kW EV slot (#638 finding #5).
        """
        # (#1021) The grid operator's limit lowers the user's while its
        # relay is on — and holds even when the user has none of their own.
        cap = self._operator_cap_kw()
        saved_w = (math.inf if self._peak_limit_unlimited()
                   else self._target_peak_limit_kw() * 1000)
        if cap is None:
            return saved_w
        return min(saved_w, cap * 1000)

    def _operator_cap_kw(self) -> Optional[float]:
        """(#1021) The grid operator's limit while its relay is on, or None.

        Read from the relay the coordinator reads once per cycle. Never
        saved anywhere: the user's own limit stays underneath it."""
        sig = getattr(self, "_shed_signal", None)
        if sig is None or not getattr(sig, "active", False):
            return None
        try:
            cap = float(getattr(sig, "cap_kw", None))  # type: ignore[arg-type]  # a None raises and is caught below
        except (TypeError, ValueError):
            return None
        return cap if cap > 0 else None

    def _target_peak_limit_kw(self) -> float:
        """The saved grid ceiling in kW — always the number, never infinity.

        (#1055) ONE reader for the EV sizing above AND the published
        ``target_peak_limit`` sensor. The live LoadManagementCoordinator wins
        (the slider writes through it without a reload); with load
        management off there is none, and the saved option is the truth. The
        sensor used to read the load manager only, so with it off the Control
        tab showed the 5.0 kW dataclass default whatever the user saved —
        while this method sized the car against the real value.
        """
        if self._load_manager:
            try:
                lm_info = self._load_manager.get_load_management_data()
                return float(lm_info.get(
                    "target_peak_limit", DEFAULT_TARGET_PEAK_LIMIT))
            except Exception:
                pass
        try:
            return float(self.config.get(
                "target_peak_limit", DEFAULT_TARGET_PEAK_LIMIT))
        except (TypeError, ValueError):
            # A saved value that is not a number keeps the default limit —
            # never "no limit" — and must not stop the update cycle that
            # publishes it.
            return float(DEFAULT_TARGET_PEAK_LIMIT)

    def _planning_peak_w(self) -> float:
        """The peak level PLANNING may size against — cap minus hysteresis.

        The limit is a SHED THRESHOLD, not a target to sit on (#638 finding
        #6): LoadManager goes SHEDDING at ``peak >= target`` on the 15-minute
        rolling average, then sheds down to ``target - hysteresis``. An
        allocation booked AT the cap is exactly the one execution kills, so
        everything forward-looking — the night ledger's headroom AND the EV's
        peak-managed rate — sizes against this ONE number. Two copies of the
        subtraction is how the plan and the EV drifted a hysteresis band
        apart (one-gate build, 2026-08-11). (#1559) The live slot allowance
        now takes the same subtraction, from ``peak_guard.below_shed_trigger_w``.

        Semantics carried over from the ledger's inline block:
        ``math.inf`` (unlimited) passes through; 0 stays 0 (the packer's
        "no limit configured" sentinel); a cap smaller than the hysteresis
        clamps at 1 W, never 0 — collapsing to the sentinel would flip a
        TIGHT house into an unlimited one.
        """
        from ..consts.core import DEFAULT_PEAK_HYSTERESIS
        try:
            peak_w = float(self._get_peak_limit_w())
        except Exception:  # noqa: BLE001 — no load manager yet (early startup)
            # An unreadable authority must still cap (test_638_shadow_mode),
            # so this stays broad. (#1021 review) The saved
            # option alone dropped the operator's cap from the plan on the
            # very cycle the live read failed — the cap still applies here.
            try:
                peak_w = float(
                    self.config.get("target_peak_limit", 0.0) or 0.0) * 1000.0
            except (TypeError, ValueError):
                peak_w = 0.0
            cap = self._operator_cap_kw()
            if cap is not None:
                peak_w = (cap * 1000.0 if peak_w <= 0.0
                          else min(peak_w, cap * 1000.0))
        # (#1559) the one subtraction, shared with the live slot allowance
        from .peak_guard import below_shed_trigger_w
        return below_shed_trigger_w(peak_w, float(DEFAULT_PEAK_HYSTERESIS))

    def _peak_limit_unlimited(self) -> bool:
        """True when this install declared it has no grid ceiling (#716).

        Prefers the live ``LoadManagementCoordinator`` value over
        ``self.config`` — same reason ``_get_peak_limit_w()`` prefers it for
        ``target_peak_limit`` three lines above: the Control-tab slider
        writes through ``update_target_peak_limit()`` and deliberately skips
        the config-entry reload (to avoid a full coordinator rebuild on
        every drag), so ``self.config`` can sit stale — in either direction —
        until the next restart. Reading ``self.config`` only here let the EV
        controller miss a live "Uncapped" flip, and worse, keep charging
        past a limit the user had just restored.
        """
        if self._load_manager:
            try:
                lm_info = self._load_manager.get_load_management_data()
                return bool(
                    lm_info.get("peak_limit_unlimited", DEFAULT_PEAK_LIMIT_UNLIMITED)
                )
            except Exception:
                pass
        return bool(
            self.config.get("peak_limit_unlimited", DEFAULT_PEAK_LIMIT_UNLIMITED)
        )

    def _ev_rate_capped(self) -> bool:
        """(#1415 review 4) Can something besides the car cap a charger's
        rate, hour by hour? A peak limit (the user's or the grid
        operator's) or a phase guard that enforces. Both leave the car
        what the house leaves free, and that changes by the hour.

        The *Finish by departure* wait counts the hours from the next
        block to the departure at the car's measured draw. With a cap, a
        busy hour gives less, so the wait is not proven: the floor
        charges at once, as before. Unknown counts as capped.

        (review 5) Two more: a grid operator's relay that is set up, even
        while it is off (it can switch on during the blocks), and a
        second charger (two cars may share a site limit SEM cannot see,
        and the plan puts both in the same cheapest hours)."""
        from ..consts.core import CONF_SHED_SIGNAL_ENTITY
        try:
            if math.isfinite(float(self._get_peak_limit_w())):
                return True
        except Exception:  # noqa: BLE001 — an unreadable limit still caps
            return True
        cfg = getattr(self, "config", None) or {}
        if cfg.get(CONF_SHED_SIGNAL_ENTITY):
            return True
        if len(cfg.get("ev_chargers") or []) > 1:
            return True
        return bool(cfg.get("phase_guard_enabled", False)
                    and cfg.get("phase_guard_enforcement_enabled", False))

    def _get_peak_15min_w(self) -> Optional[float]:
        """Read the rolling 15-min consecutive peak (#288), in watts.

        Returns ``None`` when the load manager hasn't been initialized or
        hasn't accumulated enough samples yet — the caller should fall back
        to the legacy ``home_consumption_power`` formula in that case.

        Why this metric: most demand-charge tariffs bill on a 15-min rolling
        average of grid import. Sizing EV current against this same metric
        means the per-cycle throttle decision agrees with the billing
        decision and naturally tolerates short stepovers (a one-cycle
        spike barely moves the rolling average). It also sidesteps the
        sensor-lag class of bugs in the derived ``home_consumption_power``
        — the rolling already smooths out individual sensor glitches.
        """
        if not self._load_manager:
            return None
        try:
            lm_info = self._load_manager.get_load_management_data()
            kw = lm_info.get("consecutive_peak_15min")
            if kw is None or kw < 0:
                return None
            return float(kw) * 1000.0
        except Exception:
            return None

    # Dead in the cycle: superseded by the planner's top_up_amps path (#630).
    # Kept for reference until the #629 arc's final sweep; do not wire it back
    # without removing the grid_funded double-count noted in the #630 review.
    def _night_peak_managed_amps(
        self,
        power: PowerReadings,
        watts_per_amp: float,
        min_amps: int,
        max_amps: int,
    ) -> int:
        """Charging current that keeps grid import <= the peak limit at night.

        Sizing uses the **rolling 15-min consecutive grid-import peak**
        (#288) when available — the same metric most demand-charge
        tariffs bill on. This makes the per-cycle throttle decision
        agree with the billing decision, naturally tolerates short
        stepovers (a one-cycle spike barely moves a 15-min rolling
        average), and sidesteps the sensor-lag bugs in the derived
        ``home_consumption_power`` (observed on PROD 2026-05-29: brief
        7.9 kW grid spike during EV ramp-up because the EV-power sensor
        lagged by 5 kW for several seconds, deflating
        ``home_consumption_power`` toward 0 and giving the EV the full
        peak_limit as headroom).

        Self-balancing semantics: the rolling already INCLUDES the EV's
        current draw, so as EV ramps the rolling rises and the headroom
        shrinks — EV settles at the equilibrium where rolling ≈ peak
        limit. That's exactly what the user wants when paying on
        15-min demand charges.

        Fallback: when the load manager hasn't accumulated samples yet
        (first ~15 minutes after a restart), uses the legacy formula
        ``peak_limit - home_consumption_power - committed_w`` so we
        never end up with no peak protection at all.

        Multi-charger (#274/H1): also subtract the draw already
        committed to higher-priority chargers this cycle
        (``_night_committed_w``), so a fleet of chargers shares one
        peak budget instead of each independently sizing to the full
        headroom and summing past the limit.

        Residual limitation: if the inverter autonomously charges the
        battery from the grid during the night window (e.g. a
        dynamic-tariff or timed grid-charge SEM does not command),
        ``grid = peak + net_batt_charge`` and the peak may still be
        exceeded by that charge. SEM cannot size around
        inverter-managed charging it doesn't control.
        """
        committed_w = getattr(self, "_night_committed_w", 0.0)
        # (#630) running cheap-hours loads keep their power — the EV's
        # headroom is what's left AFTER them (device-priority agreement:
        # a load already on is never squeezed by the EV's top-up rate).
        _sc = getattr(self, "_surplus_controller", None)
        if _sc is not None:
            try:
                committed_w += float(_sc.grid_funded_draw_w() or 0.0)
            except (TypeError, ValueError, AttributeError):
                pass  # no controller / mock host — no load draw to reserve
        peak_15min_w = self._get_peak_15min_w()
        if peak_15min_w is not None:
            # Production path: bill-aligned 15-min rolling. Self-balancing —
            # rolling already includes EV's current draw.
            headroom_w = self._get_peak_limit_w() - peak_15min_w - committed_w
        else:
            # Fallback: legacy home_consumption_power formula. Pre-#288 the
            # only path. Kept for the cold-start window where rolling has
            # no samples yet, so we never end up entirely without a peak
            # protection.
            headroom_w = (
                self._get_peak_limit_w() - power.home_consumption_power - committed_w
            )
        return amps_from_headroom(headroom_w, watts_per_amp, min_amps, max_amps)

    # ``_calculate_solar_ev_budget`` removed in Phase D.2 (#282).
    # Was the legacy actuator-side budget formula that ran alongside the
    # state machine's own ``calculate_ev_budget`` — exactly the kind of
    # duplication that produced the original #282 disagreement bugs.
    # Replaced by the canonical ``EVBudgetStrategy.{SOLAR_ONLY,
    # BATTERY_ASSIST,...}`` dispatch in ``FlowCalculator.calculate_canonical_ev_budget``,
    # whose output lives at ``self._cycle_ev_budget`` and is the single
    # source of truth for every consumer (publish path, state machine,
    # actuator, multi-charger distribution). Removed Phase D.2 once
    # v1.6.0/1.6.1 confirmed the canonical path holds through both
    # daytime battery_assist and nighttime MIN_PV cycles on real
    # hardware. The corresponding ``flow_calculator.calculate_ev_budget``
    # primitive went away in the same pass.

    def _should_reenable_charger(self, power: PowerReadings) -> bool:
        """Detect if EV charger was externally disabled and needs re-enabling.

        Works with any charger (KEBA, Wallbox, Easee, etc.) — if SEM set
        a current >= min but the charger reports no power, it may have been
        externally disabled or stalled. Re-enable after cooldown.

        False-stall guard (#243): a car left plugged in at ~100% SOC never
        draws power despite an offered current, which would otherwise re-enable
        (and log a warning) on every cycle forever. After a few failed
        re-enables we conclude the car is not accepting charge — (#983) NOT
        that it is full: the evidence here is a setpoint and a zero, the same
        evidence ``charge_stability``'s give-up has, and neither can see a
        BMS. Latch ``_ev_charge_refused``, log once, and go quiet. The latch clears
        the moment the car actually draws power (>=50 W), is unplugged, or SEM
        stops offering current — so genuine stalls still self-heal within the
        first few attempts and a re-plug starts fresh. Charger-agnostic; does
        not depend on SOC estimation.
        """
        ev: Any
        ev = self._ev_device
        if not ev._session_active:
            return False
        # v1.6.8: per-charger power (not fleet sum). See ``docs/MULTI_CHARGER.md``.
        this_power_w = self._this_charger_power(ev, power)
        # SEM set current >= min but charger reports no power → stalled
        if (ev._current_setpoint >= ev.min_current
                and this_power_w < 50
                and power.ev_connected):
            # Car already deemed not-accepting this session — stay quiet
            if getattr(self, "_ev_charge_refused", False):
                return False
            if self._ev_stalled_since is None:
                self._ev_stalled_since: float | None
                self._ev_stalled_since = dt_util.now().timestamp()
                return False
            if dt_util.now().timestamp() - self._ev_stalled_since > 30:
                self._ev_stalled_since = None
                max_attempts = MAX_REENABLE_ATTEMPTS
                self._ev_reenable_attempts: int
                self._ev_reenable_attempts = getattr(self, "_ev_reenable_attempts", 0) + 1
                if self._ev_reenable_attempts > max_attempts:
                    # (#983) Car keeps declining. Why is the car's to say —
                    # report the offer and the draw. Stop re-enabling.
                    self._ev_charge_refused = True
                    _LOGGER.info(
                        "EV not accepting charge after %d re-enable attempts "
                        "(setpoint=%.0fA, power=%.0fW) — check the car's own "
                        "charge limit / departure timer; "
                        "pausing re-enable until power resumes or car unplugged",
                        max_attempts, ev._current_setpoint, this_power_w,
                    )
                    return False
                _LOGGER.warning(
                    "EV charger stalled (setpoint=%.0fA, power=%.0fW) — "
                    "re-enabling (attempt %d/%d)",
                    ev._current_setpoint, this_power_w,
                    self._ev_reenable_attempts, max_attempts,
                )
                return True
        else:
            # Healthy: car drawing power, disconnected, or no current offered.
            self._ev_stalled_since = None
            self._ev_reenable_attempts = 0
            self._ev_charge_refused = False
        return False

    async def _police_opted_out_charger(
        self, cid: str, ev_dev: Any, charger_cfg: dict[str, Any], power: PowerReadings,
    ) -> None:
        """Police a charger the #193 night gate is about to skip (#740).

        In NIGHT_CHARGING_ACTIVE / TARIFF_WAITING_FOR_CHEAP an ``off`` /
        ``solar_only`` charger is ``continue``d out of the per-charger
        loop — before its adapter, reconciler, decide() or actuate()
        run. "Skip" must mean "no night budget", NOT "no supervision":
        a box that auto-starts masterless at night (the #740 war) would
        otherwise draw unpoliced until a day state returns — the
        gate-blocks-activation-but-doesn't-stop-the-running-device
        class again.

        This is the minimal reconcile pass: OFF for ``off`` (immediate
        DISABLE while drawing), IDLE for ``solar_only`` (the #552
        idle-settled row gives a rogue self-start the same immediate
        DISABLE). Converged emits nothing — no churn against the
        quota-hold, which deliberately leaves the box enabled but
        suspended.
        """
        from .actuate import actuate
        from .charger_reconciler import (
            DEFAULT_IDLE_DISABLE_THRESHOLD,
            ChargerReconciler,
        )
        from .charger_types import ChargerDecision, ChargerIntent, ChargerPower

        # This charger's draw — build_view's own resolution: the
        # per-charger reading when sensor_reader has one, else the
        # fleet sum (single-charger setups: the sum IS this charger).
        per = getattr(power, "ev_power_per_charger", None) or {}
        if cid in per:
            this_w = float(per[cid] or 0.0)
        else:
            # FLEET-READ: single-charger fallback, same contract as
            # build_view.py:95-100 — multi-charger always has a
            # per-charger entry above.
            this_w = float(getattr(power, "ev_power", 0.0) or 0.0)

        adapter_cache = getattr(self, "_charger_adapters", None)
        if adapter_cache is None:
            adapter_cache = {}
            self._charger_adapters = adapter_cache
        adapter = adapter_cache.get(cid)
        if adapter is None or adapter._device is not ev_dev:
            from .charger_adapters import adapter_for
            adapter = adapter_for(ev_dev)
            adapter_cache[cid] = adapter

        rec_cache = getattr(self, "_charger_reconcilers", None)
        if rec_cache is None:
            rec_cache = {}
            self._charger_reconcilers = rec_cache
        reconciler = rec_cache.get(cid)
        if reconciler is None:
            reconciler = ChargerReconciler(
                charger_id=cid,
                heartbeat_s=float(
                    getattr(ev_dev, "watchdog_refresh_interval_s", 5.0),
                ),
                idle_disable_threshold=DEFAULT_IDLE_DISABLE_THRESHOLD,
            )
            rec_cache[cid] = reconciler

        mode = str(charger_cfg.get("charge_mode", "off"))
        # (#898) Off is hands-off here too: the night gate polices only the
        # solar_only charger (a rogue self-start gets IDLE's immediate
        # DISABLE); an off charger is released — nothing is sent.
        intent = (
            ChargerIntent.RELEASE if mode == "off" else ChargerIntent.IDLE
        )
        decision = ChargerDecision(
            charger_id=cid,
            mode=mode,
            intent=intent,
            reason=f"night gate — {mode} opts out of night charging; "
                   "policing only (#740)",
            reason_code=(RC.CHARGER_OFF if mode == "off"
                         else RC.CHARGER_NO_NIGHT),
            bridgeable=False,
        )
        # (#1150) build_view's resolution for the car too: in a fleet, a
        # charger with no sensor of its own never takes the fleet OR.
        # (#1153) …and an unknown plug is not a departure the reconciler
        # parks on.
        from .ev_availability import (
            charger_power_known, charger_power_raw_w, charger_state,
            has_plug_sensor,
        )
        _config = getattr(self, "config", {}) or {}
        _connected = charger_state(cid, power, _config, "connected")
        cp = ChargerPower(
            charger_id=cid,
            power_w=this_w,
            connected=_connected,
            charging=charger_state(cid, power, _config, "charging"),
            plug_known=_connected or has_plug_sensor(charger_cfg, _config),
            power_known=charger_power_known(cid, power),     # (#1422)
            # (#1425) a start shows in the raw read first; (#1515) a "no
            # draw" is kept for the dark spell only with this cycle's read
            power_raw_w=charger_power_raw_w(cid, power),
        )
        # (#1460) The yield goes in like on the main path: actuate() stamps
        # it on the device every call, so a call without it erased the yield
        # and the stop below went out to a charger another party steers.
        _yields = getattr(self, "external_yielding", None)
        await actuate(
            decision, adapter, cp, reconciler,
            observer=self._observer_mode,
            controller=self._surplus_controller,
            yielded=bool(callable(_yields) and _yields(f"charger:{cid}")),
        )

    async def _phase_switch_tick(self, cid: str, charger_cfg: dict[str, Any],
                                 decision: Any, cp: ChargerPower, now: float,
                                 setpoint_a: int = 0,
                                 peak_allowed_w: Any = None,
                                 device: Any = None,
                                 is_night: bool = False,
                                 source_code: str | None = None,
                                 leg_phases: int | None = None,
                                 adapter: ChargerAdapter | None = None) -> Any:
        """(#804 Phase B/C) One cycle of the phase model for this charger.

        ``adapter`` (#1423): this charger's adapter, asked whether it draws
        by the reconciler's own reading (``charger_draws``). A dark power
        sensor with no status answer is no reading: its 0 W is never taken
        as at rest. Without an adapter, the power and the flag decide.

        Returns the decision, replaced with IDLE while the sequencer holds
        (stop→switch→settle — never switch under load). The capability is
        the entity the user NAMED; without it this is a pass-through and
        no per-charger state is even created. The one service call a
        switch turns into runs behind the same observer seam as every
        actuation: observer mode logs the WOULD and touches nothing.
        """
        entity: Any
        entity = charger_cfg.get("ev_phase_switch_entity")
        # (#1015) No entity to name, but the charger takes one current per
        # phase through a service: the same verb, written by the device.
        # Asked only once the switch below is on — off means untouched.
        by_current = False
        if not entity:
            if not charger_cfg.get("ev_phase_switching_enabled", False):
                return decision
            by_current = _phase_by_current_ready(self, cid, device, now)
            if not by_current:
                return decision
        # (#804, 25.08) DORMANT in 2.0 unless explicitly woken. Real testing
        # found the shipped model harmful on two of the three brands that
        # tried it: a Wattpilot latches into a paused force-state that a
        # current write cannot clear (every switch pauses charging and
        # nothing resumes it), and a Zaptec has no phase command at all — it
        # switches implicitly on a current threshold — so the sequence
        # stopped the charger, switched nothing, and retried forever.
        # Making it safe is the 2.1 arc: a per-brand resume surface, the
        # threshold model, stop-eagerness on latching hardware, and the
        # per-phase current guard (switching down lands the whole load on
        # one phase, invisible to a kW peak limit). Until that arc lands,
        # the entity alone must not activate the path — that is exactly how
        # both reporters walked into it. select.py gates the phase-mode
        # knob on the same key, because a selector that switches while the
        # actuation is dormant is the #462 lie.
        if not charger_cfg.get("ev_phase_switching_enabled", False):
            return decision

        from .charger_types import ChargerIntent, rewrite
        from .ev_phase_sequencer import (
            BLIND_DROPS_MAX, BLIND_RETRY_S, SETTLE_S, STOP_WAIT_S,
            PhaseAutoPlanner, PhaseSwitchSequencer,
        )
        from .ev_phases import (
            ONE_PHASE_CAR_CYCLES,
            PHASE_BELIEF_ABSENCE_S, PHASE_REST_SWITCHES_PER_DAY,
            PHASE_BELIEF_UNPLUG_S, PHASE_LEG_FLOW_W, PHASE_VALUES_STRIKES,
            active_phases, entity_bounds, estimate_active_phases,
            phase_switch_command, resolve_switch_values,
            select_values_problem, switch_values_problem,
            validate_phase_switch_entity,
        )

        _, valid = validate_phase_switch_entity(
            entity, lambda e: self.hass.states.get(e) is not None)
        v1, v3, values_ready = resolve_switch_values(entity, charger_cfg)
        # (#1412) A value the entity cannot take is no capability: the write
        # would be refused, and the stop before it would be for nothing.
        # Said only for a REAL range (``entity_bounds``) and a misfit that
        # stands for several cycles: an entity answers a placeholder range
        # until its first poll, and one such cycle must neither raise a
        # Repair nor drop a switch that is settling. Not for a charger that
        # sets its phases by current: SEM writes no value to an entity there.
        _bounds = (entity_bounds(self.hass.states.get(entity))
                   if entity and not by_current else None)
        _misfit = (switch_values_problem(entity, v1, v3, _bounds)
                   if _bounds else None)
        # (#1610) a select: both values must be options it lists, judged as
        # a pair, or a switch down lands and the switch back is refused
        _sel_asked, _sel_misfit = (
            select_values_problem(self.hass, entity, v1, v3)
            if entity and not by_current else (False, None))
        _misfit = _misfit or _sel_misfit
        _strikes = _phase_state(self, "_phase_values_strikes")
        _strikes[cid] = (_strikes.get(cid, 0) + 1) if _misfit else 0
        values_problem = (
            _misfit if _strikes[cid] >= PHASE_VALUES_STRIKES else None)
        _phase_state(self, "_phase_values_problem")[cid] = values_problem
        # True: a real range and both values fit; False: a steady misfit;
        # None: could not ask, or not steady yet.
        _phase_state(self, "_phase_values_ok")[cid] = (
            False if values_problem
            else True if ((_bounds or _sel_asked) and not _misfit) else None)
        ready = by_current or (
            bool(valid) and values_ready and not values_problem
            and not _sel_misfit)    # (#1610) a listed pair is no placeholder
        # (#1412) What the view was built on this cycle, then this cycle's
        # answer for the next: a charger whose switch is not there cannot
        # switch, and reads its configured phases.
        _capable = _phase_state(self, "_phase_capable")
        capable_before = bool(_capable.get(cid, False))
        _capable[cid] = bool(ready)

        if getattr(self, "_phase_sequencers", None) is None:
            self._phase_sequencers: dict[str, Any]
            self._phase_sequencers = {}
            self._phase_planners: dict[str, Any]
            self._phase_planners = {}
            self._phase_believed: dict[str, Any]
            self._phase_believed = {}
            self._phase_conn_memo: dict[str, Any]
            self._phase_conn_memo = {}
            self._phase_switch_states = {}
        set_by_sem = _phase_state(self, "_phase_set_by_sem")
        grid_phases = _phase_state(self, "_phase_grid_phases")
        # (#1475) a belief taken from the charger's own reading, not from a
        # draw or a switch SEM made: it follows the reading
        belief_read = _phase_state(self, "_phase_belief_read")

        # (#1412) The belief belongs to one plug-in and to a tick that looks
        # every cycle. It was never cleared: a one-phase car left, a
        # three-phase car came, and the first start was sized for one phase
        # — 6 A, 4.1 kW. Unplugged for half a minute (a blink of the plug
        # sensor is shorter), or not looked at for an hour (the charger was
        # away, another system drove it): forgotten, the configured count
        # is the answer again.
        _seen = _phase_state(self, "_phase_seen_at")
        _last_seen = _seen.get(cid)
        _seen[cid] = now
        if _last_seen is not None and now - _last_seen > PHASE_BELIEF_ABSENCE_S:
            _forget_phases(self, cid)
        # (#1412) A draw the charging flag misses is still a draw: a cloud
        # charger's flag can lag its meter. EVERY switch waits for both.
        drawing = bool(cp.charging) or (
            abs(float(cp.power_w or 0.0)) > PHASE_LEG_FLOW_W)
        # (#1425) The median needs two reads to follow a car that starts by
        # itself: its first cycle reads 0 W while the raw read already shows
        # the draw. At rest means BOTH say nothing flows.
        _raw_w = getattr(cp, "power_raw_w", None)
        if _raw_w is not None and abs(float(_raw_w)) > PHASE_LEG_FLOW_W:
            drawing = True
        # (#1423) A dark power sensor reads 0 W, and a charger with no
        # status sensor then looked at rest: the switch went out with no
        # stop first, maybe under load. The reconciler's own reading says
        # whether it draws, and no reading is ``blind``. While the power is
        # dark, a status that says charging is a draw (the reader's 500 W
        # floor turned the flag off on the dark 0 W); a live power reading
        # keeps deciding as before. ``at_rest`` is a reading that says
        # nothing flows; a draw seen wins over ``blind``.
        draws: bool | None
        draws = False
        if adapter is not None:
            from .charger_reconciler import charger_draws
            draws = charger_draws(
                adapter, cp,
                plug_reading_known=_plug_reading_known(self, charger_cfg))
        if draws is True and getattr(cp, "power_known", True) is False:
            drawing = True
        blind = draws is None and not drawing
        # (#1425) For the PHASE SWITCH a dark power sensor is no answer, even
        # when the start/stop switch reads off: a box whose switch does not
        # open its contactor still draws. It waits until a reading returns
        # (the sequencer's blind wait). Only a car KNOWN gone is at rest. The
        # phase guard's stop keeps ``charger_draws`` as it is: stopping is
        # safe without a reading, switching phases is not.
        if (getattr(cp, "power_known", True) is False and not drawing
                and not (not cp.connected and getattr(cp, "plug_known", True)
                         and _plug_reading_known(self, charger_cfg))):
            blind = True
        at_rest = not drawing and not blind

        voltage = float(charger_cfg.get("ev_voltage")
                        or getattr(self, "config", {}).get("ev_voltage")
                        or 230)
        seq = self._phase_sequencers.setdefault(cid, PhaseSwitchSequencer())
        planner = self._phase_planners.setdefault(
            cid, PhaseAutoPlanner(
                min_current_a=int(charger_cfg.get("ev_min_current") or 6),
                voltage=voltage,
            ))

        # (#1412) Forgotten only on a KNOWN unplug: the charger has a plug
        # sensor, that sensor answers now, and it says no car — for half a
        # minute, with nothing drawing. ``connected`` False alone is no
        # answer: a charger without a plug sensor reads it whenever it is not
        # drawing (also during the stop SEM sends for a switch), and a plug
        # sensor that dropped out reads it too. A one-phase charge at 1.5 kW
        # lost its belief that way, was sized at 4140 W, went idle, and
        # nothing measured it again. Never while SEM's own switch is in
        # flight: the stop is SEM's, and the settle sets the belief.
        _unplugged = _phase_state(self, "_phase_unplugged_at")
        if (not cp.connected and getattr(cp, "plug_known", True)
                and not drawing and not seq.in_flight
                and _plug_reading_known(self, charger_cfg)):
            if now - _unplugged.setdefault(cid, now) >= PHASE_BELIEF_UNPLUG_S:
                _forget_phases(self, cid)
                seq.forgive_blind()         # (#1423) a new car: count again
        else:
            _unplugged.pop(cid, None)

        # A replug is a new car (or a new mood) — fresh auto-switch budget,
        # and a fresh chance for a target the box did not take.
        if cp.connected and not self._phase_conn_memo.get(cid, False):
            planner.new_session()
            _phase_state(self, "_phase_car_one_phase").pop(cid, None)
            _phase_state(self, "_phase_one_leg_cycles").pop(cid, None)
            if getattr(self, "_phase_contradictions", None):
                self._phase_contradictions.pop(cid, None)
        self._phase_conn_memo[cid] = cp.connected

        # (#1494) The current the charger ran on last cycle: an estimate
        # needs the draw read at the amps it is divided by (below).
        _offers = _phase_state(self, "_phase_offer_seen")
        offer_before = _offers.get(cid)
        _offers[cid] = int(setpoint_a or 0)

        # (#1407) Off sends nothing (#898), and a phase switch is a command
        # too: in Auto the 0 W an Off charger is offered asked for one phase,
        # and the switch went out while another system ran the box. With no
        # target the sequencer cannot fire: a switch still waiting for the
        # car to stop is dropped, and one already sent settles and keeps its
        # belief (dropped, the old count stayed and a second switch followed
        # Off). The planner's clocks start again when SEM drives the charger
        # again — a window from before Off says nothing about the time after.
        if decision.intent is ChargerIntent.RELEASE:
            r = seq.tick(now=now, desired_phases=None,
                         believed_phases=self._phase_believed.get(cid),
                         charging=drawing, capability_ready=ready,
                         blind=blind)
            self._phase_switch_states[cid] = r.state
            if r.believed_phases is not None:
                self._phase_believed[cid] = r.believed_phases
                set_by_sem[cid] = r.believed_phases
                belief_read.pop(cid, None)
                if getattr(self, "_phase_contradictions", None) is None:
                    self._phase_contradictions: dict[str, Any]
                    self._phase_contradictions = {}
                held = self._phase_contradictions.setdefault(
                    cid, {"target": None, "count": 0, "last_asserted": None})
                held["last_asserted"] = r.believed_phases
                held["asserted_at"] = now
            planner.desired(now, None, 0.0)
            grid_phases.pop(cid, None)
            return decision

        # (#1412) The phases this cycle's decision was priced on — the belief
        # as the cycle began (``_active_phases_for``), read before the draw
        # or a settled switch changes it below.
        _cfg_phases = int(charger_cfg.get("ev_phases")
                          or (getattr(self, "config", {}) or {}).get("ev_phases")
                          or 3)
        priced_on = (active_phases(charger_cfg, self._phase_believed.get(cid),
                                   capable_before)
                     or _cfg_phases)
        # …and what SEM itself had set, before this cycle's draw is read
        set_at_start = set_by_sem.get(cid)

        # Belief: the #716 W/A estimate. Under an amps command the decision
        # carries the offer; under CHARGE_MAX the adapter's actual setpoint
        # is the offer (found live on PROD: always_max charged 9.9 kW at a
        # 16 A setpoint and the belief never learned the exact 3 the emit
        # already showed).
        amps_for_estimate = None
        if decision.intent is ChargerIntent.CHARGE_AT_AMPS:
            amps_for_estimate = decision.commanded_amps
        elif decision.intent is ChargerIntent.CHARGE_MAX and setpoint_a:
            amps_for_estimate = setpoint_a
        # No measurement while a switch is in flight: the wind-down ramp
        # (stopping) and the post-switch settle both produce transitional
        # readings — live on PROD the belief drifted to 2 during the stop
        # ramp. The plan's settle-window rule applies to stopping too.
        seq_idle = getattr(self._phase_sequencers.get(cid), "_state", "idle") == "idle"
        # (#1015) The box's own answer, where it has one: 1 or 3 it took,
        # None when that cannot be read (then the measured draw decides).
        readback = device.phase_readback() if by_current else None
        # (#1475) What the charger is SET to, by its own reading: the
        # switch's value, or the per-phase limit it reports (#1015).
        set_to = readback if by_current else _switch_setting(
            self, entity, v1, v3)
        if set_to not in (1, 3):
            set_to = None
        # (#1494) The draw is divided by the amps it was drawn at. The
        # power is a median of the last three reads, so after SEM changes
        # the current it still shows the old one for two cycles: 2300 W
        # read against a new 6 A said two phases on a box set to one, and
        # 16 A down to 6 A said three. So the draw is divided by the
        # setpoint the charger runs on, once it stood the cycle before too
        # — not by this cycle's command, which a device may also clamp (an
        # entity's range, a hardware maximum). A setpoint that just moved
        # waits. A charger that reports no setpoint (always 0) is read
        # against the command, as before; a 0 just after a setpoint is
        # SEM's own stop, and waits like a change. (A reading that lags one
        # more cycle is still misread; the tolerance and the rest rule below
        # catch its end.)
        _setpoint = int(setpoint_a or 0)
        amps_moving = False
        if amps_for_estimate:
            amps_moving = offer_before not in (None, _setpoint)
            if _setpoint and not amps_moving:
                amps_for_estimate = _setpoint
        if amps_moving:
            amps_for_estimate = None
        # (#1494) SEM's own switch the charger has not shown yet: its
        # setting reads the old count (a cloud report, a select that lags)
        # and says nothing about the phases now.
        _pending = ((getattr(self, "_phase_contradictions", None) or {})
                    .get(cid) or {}).get("last_asserted")
        set_to_now = set_to if _pending in (None, set_to) else None
        est = None
        if amps_for_estimate and seq_idle:
            # (#1412, #1494) The belief sizes the amps, so an ambiguous 2
            # costs a charge: it reads from 5 % over nameplate, and one
            # phase on a 245 V grid draws more than that. A charge known to
            # run on one phase stays there while its draw fits one phase
            # with tolerance — SEM believes one, or the charger's own
            # setting reads one. Before, only SEM's belief counted: after a
            # restart, or once a 2 was held, a box set to one phase read 2
            # on every draw.
            est = estimate_active_phases(
                cp.power_w, int(amps_for_estimate), voltage,
                one_phase=(self._phase_believed.get(cid) == 1
                           or set_to_now == 1))
            if est is not None:
                self._phase_believed[cid] = est
                # (#1475) a draw that says another count than the reading
                # ends a belief read from it; one that agrees keeps it read,
                # so a later change in the charger's app is still followed
                if est != set_to:
                    belief_read.pop(cid, None)
                # The draw says another count than SEM set: the count is the
                # car's (or the charger's own), no longer SEM's choice.
                if set_by_sem.get(cid) not in (None, est):
                    set_by_sem.pop(cid, None)
        believed = self._phase_believed.get(cid)

        # (#804) Contradiction cap — live on PROD a manual "1" on a box whose
        # switch entity does not actually switch re-triggered the whole
        # stop→switch→settle→resume cycle every 2 minutes, forever: the
        # measurement said 3, the target said 1, nothing bounded the retry.
        # After two completed switches that measurement contradicted, the
        # target is marked not-taking and left alone until it changes or
        # the car is replugged; the card shows it.
        if getattr(self, "_phase_contradictions", None) is None:
            self._phase_contradictions = {}
        contra = self._phase_contradictions.setdefault(
            cid, {"target": None, "count": 0, "last_asserted": None})
        # (#1475) Nothing known — after a restart, an unplug, an hour unseen
        # — took the configured count, not what the charger is set to. A
        # one phase SEM wrote before a restart stayed on the box, SEM priced
        # three, and the night charge ran at a third of the plan. So a
        # charger set to another count than configured is believed on that
        # count. One set to the configured count changes nothing: it stays
        # unknown, and the planner's idle start (#1412) keeps its rule.
        # A belief read this way follows the reading until a draw or a
        # switch SEM made says more: set back to the configured count in the
        # charger's app, it is unknown again (priced on one phase, three
        # would draw three times the plan). An unclear reading keeps it.
        # Never while a switch is in flight: its settle says what SEM set.
        # The reading is no check of a switch SEM made before the belief
        # was dropped.
        # (#1494) …and a 2 a draw left behind gives way to a charger set to
        # one phase once the car rests. 2 is the draw's lower bound ("more
        # than one"), no count a charger is set to: it priced the configured
        # three, the phase guard read three, and the night return (it needs
        # one phase) never came. A box set to one carries one; the next draw
        # is measured again. A 3 stays: a box that did not take its setting.
        if (seq_idle and set_to is not None
                and (believed is None or belief_read.get(cid)
                     or (believed == 2 and set_to_now == 1 and at_rest))):
            read = None if set_to == _cfg_phases else set_to
            if read is None and believed is not None:
                self._phase_believed.pop(cid, None)
                belief_read.pop(cid, None)
                # the box now reads the configured count: a switch to it
                # that a late report called "not switched" did take
                if contra.get("target") == _cfg_phases:
                    contra["count"] = 0
            elif read is not None and read != believed:
                self._phase_believed[cid] = read
                belief_read[cid] = True
                contra["last_asserted"] = None
            believed = read
        if contra["last_asserted"] is not None and believed is not None \
                and seq_idle and believed != contra["last_asserted"]:
            # a switch completed asserting X, measurement now says != X
            contra["count"] += 1
            contra["last_asserted"] = None
        elif contra["last_asserted"] is not None and readback is not None \
                and seq_idle and readback != contra["last_asserted"]:
            # (#1015) The box reports another phase count than SEM set. Its
            # report comes through a cloud and lags the command, so it gets
            # the sequencer's settle time once more before it may say "not
            # switched" — until then an unchanged reading is "could not read
            # yet". And the measured draw overrules it: a car drawing on the
            # phases SEM set proves the switch, whatever a stale sensor shows.
            waited = now - float(contra.get("asserted_at") or now)
            # (#1494) a cycle whose draw waits for steady amps measured
            # nothing: "could not read yet", never "no proof"
            if (amps_moving or est == contra["last_asserted"]
                    or waited < SETTLE_S):
                pass
            else:
                _LOGGER.info(
                    "#1015 %s: set to %sp, the charger still reports %sp "
                    "%.0f s later — not switched",
                    cid, contra["last_asserted"], readback, waited)
                contra["count"] += 1
                contra["last_asserted"] = None
                if est is None:
                    self._phase_believed[cid] = readback
                    believed = readback
                    set_by_sem.pop(cid, None)
                    # (#1475) a belief from the box's report: it follows the
                    # report, so a late one that catches up is not missed
                    belief_read[cid] = True
        mode_val = str(charger_cfg.get("phase_mode") or "auto")
        # (#1412) One phase by SEM's own choice (``_one_phase_is_sems``).
        # A one-phase car is ruled out below.
        own_one_phase = _one_phase_is_sems(
            mode_val, _cfg_phases, believed, set_by_sem.get(cid),
            _set_to_for_return(contra, _cfg_phases, set_to))
        grid_pays = _grid_pays(decision, source_code)
        # (#1412) A car that charges on one phase only. SEM switched up, the
        # draw said one, and it tried once more — two writes for nothing,
        # every plug-in. The charger's own current on each phase (#1407)
        # says it: one phase carries the charge while the charger is SET to
        # three (its switch reads the 3-phase value, or SEM set three this
        # plug-in) — for ``ONE_PHASE_CAR_CYCLES`` drawing cycles in a row,
        # each with a reading. One cycle is one stale leg sensor, and a
        # three-phase car so flagged lost its scale-down and its idle start
        # until the unplug. Remembered until the unplug; auto then leaves
        # the phases alone. Three live legs later take the word back. One
        # phase at the 1-phase setting says nothing about the car.
        car_one_phase = _phase_state(self, "_phase_car_one_phase")
        one_leg_cycles = _phase_state(self, "_phase_one_leg_cycles")
        _set_to_three = set_at_start == 3 or set_to == 3
        if drawing and seq_idle and leg_phases == 3:
            one_leg_cycles[cid] = 0
            if car_one_phase.pop(cid, None):
                _LOGGER.info(
                    "#1412 %s: three phases carry the charge after all — "
                    "phase switching is back for this plug-in", cid)
        elif (leg_phases == 1 and drawing and seq_idle and _cfg_phases == 3
              and (_set_to_three or one_leg_cycles.get(cid))):
            # the count started at the three-phase setting; the draw itself
            # then moves SEM's belief to one, which is no new setting
            one_leg_cycles[cid] = one_leg_cycles.get(cid, 0) + 1
        elif not car_one_phase.get(cid):
            one_leg_cycles[cid] = 0
        if (one_leg_cycles.get(cid, 0) >= ONE_PHASE_CAR_CYCLES
                and not car_one_phase.get(cid)):
            _LOGGER.info(
                "#1412 %s: the car draws on one phase while the charger "
                "is set to three — no phase switching for this plug-in",
                cid)
            car_one_phase[cid] = True
        if car_one_phase.get(cid):
            set_by_sem.pop(cid, None)
            own_one_phase = False
        if mode_val in ("1", "3"):
            desired: int | None
            desired = int(mode_val)
            if contra["target"] != desired:
                contra["target"], contra["count"] = desired, 0
            if contra["count"] >= PHASE_NOT_TAKING_AFTER:
                desired = None          # give up on this target
        elif not cp.connected:
            # (#1008) No car, no power question. The planner steers on the
            # watts a decision offers, and an IDLE "EV disconnected" offers
            # none — so a parked 3-phase charger was scaled back down to 1
            # ten minutes after every unplug, and the next session started
            # on one phase and had to earn its way back up.
            desired = None
        elif car_one_phase.get(cid):
            # (#1412) the car's own one phase: nothing to switch for
            planner.rest()
            desired = None
        elif ((is_night and decision.intent is not ChargerIntent.CHARGE_MAX)
              or grid_pays):
            # (#1412) No sun to judge by: the night, or a charge the grid
            # pays for (the night top-up, the deadline floor — by the
            # decision's source, never by a watt number). The
            # planner steers on spare sun, and its clocks read "none" as
            # starvation: a three-phase night charge was set to one phase
            # ten minutes in, and a charger SEM had set to one phase for
            # thin sun stayed there all night at a third of the power. So
            # the clocks rest, and the one question here is whether SEM's
            # OWN one phase must go:
            #  * the night has begun, or a grid charge is commanded, and the
            #    charger is at rest — back to the configured count, before
            #    the block draws;
            #  * a grid charge runs on one phase and cannot reach its need
            #    by the deadline there, or has no deadline to judge by — up,
            #    through stop → switch → settle, once.
            # A one-phase CAR is not SEM's choice (the draw said so) and is
            # left alone. ``CHARGE_MAX`` keeps the planner: its offer is
            # priced at three phases (#1008).
            planner.rest()
            desired = None
            if own_one_phase:
                if at_rest and seq_idle and (
                        grid_pays or _grid_energy_owed(self, cid)):
                    # back before the block draws — but only when there IS
                    # a block: a charge commanded for the grid, or energy
                    # owed tonight. Otherwise stay: the return was written
                    # every evening, nothing to buy
                    desired = _cfg_phases
                elif (drawing
                      and decision.intent is ChargerIntent.CHARGE_AT_AMPS
                      and _one_phase_falls_short(
                          self, cid, charger_cfg, voltage)):
                    desired = _cfg_phases
                elif seq.pending == _cfg_phases:
                    # the car is stopping for this very switch: keep asking,
                    # or the sequencer drops it the moment the draw ends
                    desired = _cfg_phases
            if desired is not None:
                if contra["target"] != desired:
                    contra["target"], contra["count"] = desired, 0
                if contra["count"] >= PHASE_NOT_TAKING_AFTER:
                    desired = None
        else:
            # auto (Phase C): the planner answers from the power THIS
            # charger may draw — sustained starvation scales down,
            # sustained headroom scales up, caps protect the contactor.
            # (#1412) ``idle``: SEM itself asks for no charge (the sun is
            # below the minimum) and the car draws nothing — by the charger's
            # own word AND by its power, so a draw the charging flag misses
            # is still a draw. Only then may the planner answer without a
            # belief: a charge SEM has asked for, or one that runs, gives the
            # belief by its draw.
            desired = planner.desired(
                now, believed, _power_on_offer_w(
                    decision, charger_cfg,
                    getattr(self, "config", {}) or {}, voltage,
                    peak_allowed_w=peak_allowed_w),
                idle=(decision.intent is ChargerIntent.IDLE
                      and at_rest and seq_idle),
            )
            # (#1008) …and the same give-up the manual target gets. Under
            # CHARGE_MAX the offer is a constant that always clears the
            # threshold, so a box that does not actually switch would be
            # stopped and retried for every switch the session cap allows.
            if desired is not None:
                if contra["target"] != desired:
                    contra["target"], contra["count"] = desired, 0
                if contra["count"] >= PHASE_NOT_TAKING_AFTER:
                    desired = None

        # (#1412) The daily bound on writes at rest. Those do not count
        # toward the session cap (they open no contactor under load), so a
        # charger that takes the write and does not switch, or a plan that
        # flips, is stopped here. Auto only: a manual phase is the owner's.
        _rest_times = _phase_state(self, "_phase_rest_switch_times")
        _recent = [x for x in _rest_times.get(cid, []) if now - x < 86400.0]
        _rest_times[cid] = _recent
        if (desired is not None and mode_val not in ("1", "3")
                and at_rest and seq_idle
                and len(_recent) >= PHASE_REST_SWITCHES_PER_DAY):
            desired = None
        # (#1412) No switch is ASKED FOR with a value the entity's range
        # refuses this cycle — the steady verdict above only decides what is
        # said, and whether a switch already sent may finish settling.
        if _misfit:
            desired = None
        # (#1381 D29) a switch that did not go out waits: withheld until the
        # hold ends or the target changes, refused until its back-off is over
        _tries = _phase_state(self, "_phase_switch_tries")
        _try = _tries.get(cid)
        if _try is not None:
            _held = bool(self._observer_mode) or bool(
                getattr(device, "external_yield", False))
            if _try.get("withheld") and not _held:
                _tries.pop(cid, None)
                _try = None
            elif desired is not None and _try.get("target") != desired:
                _tries.pop(cid, None)
                _try = None
        if desired is not None and _try is not None:
            if (_try.get("withheld") or _try.get("gave_up")
                    or now < float(_try.get("next_try") or 0.0)):
                desired = None
        # (#1381 D36) ``withheld_commands`` is a roster swept every cycle:
        # a switch still held is put back on it every cycle, silently (the
        # seam logged it once when it was first withheld)
        if (_try is not None and _try.get("withheld")
                and isinstance(_try.get("entry"), dict) and device is not None):
            _roster = getattr(device, "withheld_commands", None)
            if isinstance(_roster, list) and _try["entry"] not in _roster:
                _roster.append(dict(_try["entry"]))
        r = seq.tick(now=now, desired_phases=desired,
                     believed_phases=believed, charging=drawing,
                     capability_ready=ready, blind=blind)
        self._phase_switch_states[cid] = r.state
        if r.blind_drop and self._observer_mode:
            # (#1423) Observer mode sends no stop: the wait proved nothing
            # about the sensor, so the drop does not count toward the cap.
            seq.forgive_blind()
            _LOGGER.info(
                "OBSERVER · #1423 %s: WOULD-switch to %sp dropped — the "
                "charger's power could not be read", cid, desired)
        elif r.blind_drop:
            # (#1423) Not "gave up": no reading said the box drew, so the
            # target is not marked as one the charger does not take.
            if seq.blind_capped:
                _LOGGER.warning(
                    "#1423 %s: phase switching waits — the charger's power "
                    "could not be read while it was to stop, %d times in a "
                    "row. Check its power sensor. A switch that needs a stop "
                    "is asked for again on a new target or a new car.",
                    cid, BLIND_DROPS_MAX)
            else:
                _LOGGER.info(
                    "#1423 %s: switch to %sp dropped — the charger's power "
                    "could not be read for %.0f s while it was to stop, so "
                    "SEM cannot tell whether it stopped. A switch that needs "
                    "a stop waits %.0f min.", cid, desired, STOP_WAIT_S,
                    BLIND_RETRY_S / 60.0)

        # (#804) The box kept drawing through the stop. That is not a slow
        # cycle, it is a charger SEM cannot open, and asking again every few
        # minutes holds every charge command hostage for the session. Mark
        # the target not-taking now — a new target or a replug clears it.
        # Never in observer mode: there SEM sends no stop at all, so a box
        # that keeps drawing is SEM's own doing and blaming it would be a lie.
        if r.gave_up and desired is not None and not self._observer_mode:
            _LOGGER.warning(
                "#804 %s: gave up switching to %sp — the charger still drew "
                "(%s) %.0f s after SEM stopped it. Phase switching needs a "
                "stop SEM can actually make (start/stop switch, charge-mode "
                "stop option, or a current entity that accepts 0 A).",
                cid, desired,
                (f"{float(cp.power_w or 0.0):.0f} W"
                 if abs(float(cp.power_w or 0.0)) > PHASE_LEG_FLOW_W
                 else "its status says charging"),
                STOP_WAIT_S)
            contra["target"] = desired
            contra["count"] = PHASE_NOT_TAKING_AFTER

        _sent = False
        _refused = None
        if r.issue_switch is not None and r.at_rest:
            _rest_times[cid] = _recent + [now]
        if r.issue_switch is not None and by_current:
            # (#1015) The device's own write: its one seam withholds and
            # records in observer mode, so nothing is called from here.
            try:
                sent = await device.switch_phases(r.issue_switch)
            except Exception as e:  # noqa: BLE001 — surfaced, never fatal
                sent, _refused = False, str(e) or type(e).__name__
            # (#1381 D25) booked only when it really went out: a withheld
            # (observer) or refused switch is no switch
            if sent:
                planner.note_switched(now, at_rest=r.at_rest)
            _sent = bool(sent)
            _LOGGER.info(
                "#1015 %s: %s to %sp by one current per phase via %s",
                cid, "switching" if sent else "WOULD switch (withheld)",
                r.issue_switch, device.phase_service)
        elif r.issue_switch is not None:
            value: Any
            value = v1 if r.issue_switch == 1 else v3
            cmd = phase_switch_command(entity, value, self.hass)
            if cmd is not None:
                domain, service, data = cmd
                _seam = getattr(device, "send", None)
                if callable(_seam):
                    # (#1381, charger owner S6) the one hardware seam: it
                    # withholds under observer mode (and lists it), holds
                    # back a yielded charger's write, and books it in the
                    # command ledger
                    _LOGGER.info(
                        "#804 %s: switching to %sp via %s.%s %s",
                        cid, r.issue_switch, domain, service, data)
                    try:
                        sent = await _seam(domain, service, data,
                                           why=f"#804 phase switch to {r.issue_switch}p")
                        # (#1381 D25) booked only when it really went out
                        if sent:
                            planner.note_switched(now, at_rest=r.at_rest)
                        _sent = bool(sent)
                    except Exception as e:  # noqa: BLE001 — surfaced, never fatal
                        _refused = str(e) or type(e).__name__
                elif self._observer_mode:
                    _LOGGER.info(
                        "OBSERVER · WOULD switch %s to %sp via %s.%s %s "
                        "(#804)", cid, r.issue_switch, domain, service, data)
                else:
                    # (#1462) No seam, no write. Every charger device carries
                    # ``send`` (the one hardware seam: observer, yield gate,
                    # ledger); a raw service call here would skip the yield
                    # gate and the ledger. A device without it is refused,
                    # never written to.
                    _refused = "no command seam"

        if (r.issue_switch is not None and not _sent and _refused is None
                and not (bool(self._observer_mode)
                         or bool(getattr(device, "external_yield", False)))):
            # (#1381 D36) the seam said "not sent" with neither observer
            # mode nor a yield behind it: a refusal like any other
            _refused = "not sent"
        if r.issue_switch is not None:
            if _sent:
                # the first switch that goes out in each lifetime clears
                # once too: a Repair an older lifetime raised (an options
                # reload keeps it) is not left behind (#933)
                _once = _phase_state(self, "_phase_refused_cleared_once")
                if cid in _tries or not _once.get(cid):
                    _tries.pop(cid, None)
                    _clear_phase_switch_repair(self, cid)
                    _once[cid] = True
            elif _refused is not None:
                prev = _tries.get(cid) or {}
                fails = int(prev.get("fails") or 0) + 1
                if not r.at_rest:
                    # a refused try is a write attempt: it counts
                    _rest_times[cid] = _rest_times.get(cid, []) + [now]
                rec = {"target": r.issue_switch, "fails": fails}
                if fails > len(PHASE_SWITCH_RETRY_S):
                    rec["gave_up"] = True
                    _LOGGER.warning(
                        "#804 %s: gave up switching to %sp — the write was "
                        "refused %d times (%s). SEM leaves the phases as "
                        "they are; see Repairs.", cid, r.issue_switch,
                        fails, _refused)
                    _raise_phase_switch_repair(
                        self, cid, r.issue_switch, fails)
                else:
                    rec["next_try"] = now + PHASE_SWITCH_RETRY_S[fails - 1]
                    _LOGGER.info(
                        "#804 %s: switch to %sp refused (%s) — next try in "
                        "%d min", cid, r.issue_switch, _refused,
                        int(PHASE_SWITCH_RETRY_S[fails - 1] // 60))
                _tries[cid] = rec
            else:
                # withheld: observer mode or a charger SEM yields to —
                # listed by the seam; kept on the roster every cycle while
                # it holds (D36), never re-issued
                _roster = (getattr(device, "withheld_commands", None)
                           if self._observer_mode
                           else getattr(device, "yielded_commands", None))
                _entry = (dict(_roster[-1]) if isinstance(_roster, list)
                          and _roster else None)
                _tries[cid] = {"target": r.issue_switch, "withheld": True,
                               "entry": _entry if self._observer_mode else None}
            if not _sent:
                # nothing changed on the charger: no settle, no belief
                seq.cancel()
                self._phase_switch_states[cid] = "idle"
        if (r.believed_phases is not None and r.issue_switch is not None
                and r.believed_phases == r.issue_switch and not _sent):
            pass    # (#1381 D25) a withheld switch changes no belief
        elif r.believed_phases is not None:
            self._phase_believed[cid] = r.believed_phases
            set_by_sem[cid] = r.believed_phases
            belief_read.pop(cid, None)
            contra["last_asserted"] = r.believed_phases
            contra["asserted_at"] = now
        # (#1412) The phases tonight's grid charge will run on, for the plan
        # (``_phases_now``): SEM's own one phase goes back to the configured
        # count when the night starts, so the night is sized on that — unless
        # a grid charge is running on one phase right now, which is sized on
        # what it has.
        _b = self._phase_believed.get(cid)
        # (#1475) Not when the return was refused for good: nothing will
        # switch, so the night is sized on what the charger has. And while
        # SEM's own return is in flight, the night is the configured count
        # (the box may read three before the settle sets the belief).
        _try_now = _tries.get(cid) or {}
        _return_refused = (
            (bool(_try_now.get("gave_up"))
             and _try_now.get("target") == _cfg_phases)
            or (contra.get("target") == _cfg_phases
                and int(contra.get("count") or 0) >= PHASE_NOT_TAKING_AFTER))
        _own_now = not _return_refused and (
            _one_phase_is_sems(
                mode_val, _cfg_phases, _b, set_by_sem.get(cid),
                _set_to_for_return(contra, _cfg_phases, set_to),
                car_one_phase=bool(car_one_phase.get(cid)))
            or (mode_val not in ("1", "3")
                and seq.pending == _cfg_phases))
        _grid_charge_now = (
            drawing and decision.intent is ChargerIntent.CHARGE_AT_AMPS
            and (is_night or grid_pays))
        if _own_now and not _grid_charge_now and _grid_energy_owed(self, cid):
            grid_phases[cid] = _cfg_phases
        else:
            grid_phases.pop(cid, None)
        if car_one_phase.get(cid) and mode_val not in ("1", "3"):
            self._phase_switch_states[cid] = "one_phase_car"
        if (seq.blind_capped and desired is not None
                and self._phase_switch_states.get(cid) == "idle"):
            # (#1423) a switch is wanted, and waits for a power reading
            self._phase_switch_states[cid] = "no_reading"
        if (contra["count"] >= PHASE_NOT_TAKING_AFTER
                and contra["target"] is not None):
            self._phase_switch_states[cid] = "not_taking"
        if values_problem:
            # (#1412) said on the charger's phase state; the Repair is the
            # coordinator's (``_check_phase_switch_values``)
            self._phase_switch_states[cid] = "bad_values"

        # Only ever WEAKEN a charge into IDLE — an emergency stop from the
        # safety gate (DISABLE) must pass through untouched, which is also
        # why this tick runs after that gate in the loop.
        # A phase switch is a DELIBERATE stop, not a transient dip: hold as
        # DISABLE so the reconciler opens the contactor now. Live on PROD the
        # IDLE hold inherited the #552 flicker grace and the real stop came
        # ~5 minutes after the command.
        if r.hold_charging and decision.intent in (
                ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX):
            return rewrite(
                decision, intent=ChargerIntent.DISABLE, commanded_amps=0,
                reason=f"phase switch: {r.state} (#804)", bridgeable=False,
                reason_code=RC.CHARGER_PHASE_SWITCH, reason_params={})
        # (#1412) The decision's amps follow the phases SEM believes. When
        # the belief rose during this tick — a switch up settled, or the
        # draw shows more phases than SEM set — these amps were priced for
        # fewer phases than carry them: 8 A for one phase is 5.5 kW on
        # three. Stop this one cycle; the next decision is priced on what
        # is known now. A belief that fell needs no stop: those amps draw
        # less than they were sized for. ``CHARGE_MAX`` is not priced.
        runs_on = (active_phases(charger_cfg, self._phase_believed.get(cid),
                                 bool(ready))
                   or _cfg_phases)
        if (decision.intent is ChargerIntent.CHARGE_AT_AMPS
                and runs_on > priced_on):
            return rewrite(
                decision, intent=ChargerIntent.DISABLE, commanded_amps=0,
                reason=(f"phase switch: amps sized for {priced_on} phase(s), "
                        f"the charger runs on {runs_on} (#1412)"),
                bridgeable=False,
                reason_code=RC.CHARGER_PHASE_SWITCH, reason_params={})
        return decision

    def _this_charger_power(self, ev: Any, power: PowerReadings) -> float:
        """Return the per-charger power reading in watts (#315 multi-charger fix).

        ``power.ev_power`` is the global SUM across all chargers in
        multi-charger setups (see ``sensor_reader.py:426-434``). Using it
        directly would falsely trigger the off-mode stop on charger[0]
        whenever charger[1] is actively charging. Read the THIS-charger
        ``ev_charging_power_sensor`` directly from HA state instead.

        **Unit-aware**: KEBA's native ``sensor.keba_p30_charging_power``
        reports in kW. Other charger integrations may report in W. Read
        the sensor's ``unit_of_measurement`` attribute and convert to W
        when needed. The first cut of this helper compared a raw 4.14
        (kW) to a 500 W threshold and silently failed every cycle —
        confirmed on PROD 2026-05-31, KEBA self-resumed at 15:26 and
        the v1.6.5 fix did not trigger for ~2 minutes until corrected.

        Single-charger setups: ``power.ev_power`` is already the single
        sensor reading (normalized to W by ``sensor_reader``), so the
        fallback path matches what the original code path was doing.

        v1.6.14: when called from inside a ``PerChargerContext`` for
        the same ``ev``, returns the cached value
        ``self._current_pcc.this_power_w`` computed once at
        ``__enter__``. Outside the loop (single-charger path, post-loop
        helpers) the direct-compute branch below runs. The lint enforces
        that no callsite reads ``power.ev_power`` directly — they all
        funnel through here.
        """
        pcc = getattr(self, "_current_pcc", None)
        if (pcc is not None and pcc.ev_dev is ev
                and pcc.this_power_w is not None):
            return cast(float, pcc.this_power_w)
        try:
            # (#1462) THIS device's row, not the host's active pointer: the
            # session loop runs outside a PerChargerContext and passes each
            # charger in turn.
            charger_cfg = self._charger_config_for(ev)
            cps = charger_cfg.get("ev_charging_power_sensor") if charger_cfg else None
            if cps and self.hass is not None:
                # #641 — was an exact-case ``== "kW"``, so a template/MQTT
                # charger sensor emitting ``"kw"`` read 11 W here while
                # ``sensor_reader`` (lowercase rule) read the same sensor as
                # 11000 W. One shared rule now.
                value = power_state_to_watts(self.hass.states.get(cps))
                if value is not None:
                    return value
        except (AttributeError, ValueError, TypeError):
            pass
        devices = getattr(self, "_ev_devices", None) or {}
        if len(devices) <= 1:
            # Fallback: ``power.ev_power`` is already in watts (normalized
            # by sensor_reader). With one charger it IS this charger's draw.
            # FLEET-READ: one charger — the fleet sum is this charger's draw.
            return float(getattr(power, "ev_power", 0.0) or 0.0)
        # (#1462) Several chargers and no row sensor for this one (a renamed
        # or removed id, a row without the key): the fleet sum is a
        # sibling's draw, never this charger's. Its own reading, else 0.
        return self._own_power_or_zero(ev, power)

    def _own_power_or_zero(self, ev: Any, power: PowerReadings) -> float:
        """(#1462) A fleet member's draw without a row sensor: the reader's
        per-charger value for its id, else its device's own power entity,
        else 0 W — logged once per charger, never the fleet sum."""
        cid = getattr(ev, "device_id", None)
        per = getattr(power, "ev_power_per_charger", None) or {}
        if cid in per:
            return float(per[cid] or 0.0)
        eid = getattr(ev, "power_entity_id", None)
        if eid and self.hass is not None:
            try:
                value = power_state_to_watts(self.hass.states.get(eid))
            except (AttributeError, ValueError, TypeError):
                value = None
            if value is not None:
                return value
        logged = self.__dict__.setdefault("_charger_power_fallback_logged", set())
        if cid not in logged:
            logged.add(cid)
            _LOGGER.warning(
                "Charger %s has no power reading of its own (no settings row "
                "or sensor); its draw reads 0 W, not the fleet total", cid)
        return 0.0

    def _confirm_ev_connection(self, power: PowerReadings) -> None:
        """(#638) Answer the plug question ONCE, for the whole cycle.

        Filters ``power`` in place the cycle it is read: every consumer
        downstream — the state machine, ``build_charger_view`` → ``decide``,
        the plan layer, the notification gate, the entities — then reads one
        answer. Before this, the debounce lived in
        ``_update_session_tracking`` and its result on
        ``_last_ev_connected_per_charger``, so only the consumers that read
        THAT map were protected; everything reading ``power.ev_connected``
        got the raw sensor. On .175 (15.08) that split showed as
        ``sensor.sem_charging_state`` flapping to "System ready" — the
        car-away face, and on real hardware a ``stop_session()`` — while
        the per-charger connected entity stayed on.

        Per charger, plus the flat fleet flag for installs without a
        per-charger sensor. The fleet answer is the OR of both: a fleet
        whose chargers blip in turn never reads "no car".
        """
        from .ev_availability import confirm_connection

        if not hasattr(self, "_ev_conn_confirmed"):
            self._ev_conn_confirmed: dict[str, Any]
            self._ev_conn_confirmed = {}
            self._ev_conn_streak: dict[str, Any]
            self._ev_conn_streak = {}
        import time as _time
        _boot = getattr(self, "_boot_monotonic", None)
        in_warmup = (_boot is not None and _time.monotonic() - _boot < 120.0)

        def _one(key: str, raw: bool) -> bool:
            confirmed, streak = confirm_connection(
                bool(self._ev_conn_confirmed.get(key, False)), bool(raw),
                int(self._ev_conn_streak.get(key, 0)), in_warmup,
            )
            self._ev_conn_confirmed[key] = confirmed
            self._ev_conn_streak[key] = streak
            if confirmed and not raw:
                _LOGGER.debug(
                    "Plug %s: missed poll %d/3 — holding connected (#638)",
                    key or "fleet", streak,
                )
            return confirmed

        raw_map = getattr(power, "ev_connected_per_charger", None) or {}
        confirmed_map = {cid: _one(str(cid), raw) for cid, raw in raw_map.items()}
        fleet = _one("", bool(getattr(power, "ev_connected", False)))
        if raw_map:
            power.ev_connected_per_charger = confirmed_map
        power.ev_connected = fleet or any(confirmed_map.values())

    def _update_session_tracking(self, power: PowerReadings, power_flows: PowerFlows,
                                 plug_known: bool = True, *, dev: Any = None,
                                 session: Any = None, last_connected: Any = None,
                                 connected: Any = None) -> tuple[Any, Any]:
        """Track one charger's session: see ``_track_session``.

        (#1462) The per-charger loop passes THIS charger's device, session,
        last plug state and plug answer, and stores what comes back — no
        swap of the host's fields or of the shared ``power`` flags. Called
        without them (a single legacy charger, the tests' doubles), it uses
        and writes back the host's own fields, as before.
        """
        explicit = session is not None
        if dev is None:
            dev = getattr(self, "_ev_device", None)
        if session is None:
            session = self._session_data
        if last_connected is None:
            last_connected = self._last_ev_connected
        if connected is None:
            connected = power.ev_connected
        session, last_connected = _track_session(
            self, power, power_flows, plug_known,
            dev=dev, session=session, last_connected=last_connected,
            connected=bool(connected))
        if not explicit:
            self._session_data = session
            self._last_ev_connected = last_connected
        return session, last_connected
