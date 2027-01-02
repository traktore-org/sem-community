"""Diagnostics support for Solar Energy Management."""

from __future__ import annotations

import logging
from pathlib import Path
from datetime import datetime
from typing import Any, cast
from collections.abc import Callable

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .utils.redact import collect_values, own_id_maps, scrub_payload, scrub_text
from .coordinator import SEMCoordinator
from .coordinator.install_modules import presence_of, presence_summary
from .features.device_axes import has_control_handle, may_actuate, user_hands_off
from .coordinator.units import power_state_to_watts
from .ha_energy_reader import battery_units, unit_soc_sensor, unsourced_counters

_LOGGER = logging.getLogger(__name__)


def _load_manager_diagnostics(coordinator: Any) -> dict[str, Any]:
    """The load-manager block, one row per appliance, both axes named (#780).

    The pre-#780 row printed ``is_controllable`` alone. In #779 that line said
    ``true`` for a device the reporter had set to Mode: Off while SEM was
    switching it off — capability true, permission off, both correct, and
    indistinguishable from the bug we were chasing. It cost real diagnosis time
    on both sides. Now each row answers *can we?*, *may we?* and *would we?*
    side by side, so "why didn't SEM shed X" and "why did SEM start X" are each
    answerable from one line.
    """
    load_mgr = getattr(coordinator, "_load_manager", None)
    if not load_mgr:
        return {}
    devices = load_mgr.get_load_management_data().get("devices", {})
    return {
        "enabled": load_mgr.is_enabled(),
        "device_count": len(devices),
        "devices": {
            did: {
                "type": info.get("device_type"),
                # capability — is there anything to switch?
                "has_control_handle": has_control_handle(info),
                # permission — may we, and under which policy?
                "control_mode": info.get("control_mode"),
                "user_hands_off": user_hands_off(info),
                # the verdict both axes produce
                "may_actuate": may_actuate(info),
                "is_critical": info.get("is_critical"),
                "priority": info.get("priority"),
                "is_on": info.get("is_on"),
                "current_power": info.get("current_power", 0),
            }
            for did, info in devices.items()
        },
    }

# Recent-log surface (v1.6.11). When users report a bug via "Copy
# diagnostics", the dump now also includes the last few SEM-related
# log lines so we can see what was actually happening at the time
# without asking the reporter for a separate ``ha core logs`` dump.
#
# Defensive caps — the diagnostics dump is shown in the user's
# clipboard / a GitHub issue, so we don't want it to balloon and we
# don't want to crash on log files that have grown unbounded.
_LOG_TAIL_KB = 2048           # only read the last 2 MB of the log
_LOG_MAX_LINES = 80           # return up to 80 matching lines
_LOG_NEEDLE = "solar_energy_management"


def _home_meter(hass: HomeAssistant, coordinator: Any,
                data: dict[str, Any]) -> dict[str, Any] | None:
    """(#1518) The whole-home meter of the Energy settings beside SEM's own
    sum, to read only. SEM decides nothing on it: the meter counts the car
    and, by its wiring, the battery; SEM's house value leaves the car out."""
    meter = getattr(getattr(coordinator, "_ed_raw_config", None),
                    "home_meter_power", None)
    if not isinstance(meter, str) or not meter:
        return None
    home, ev = data.get("home_consumption_power"), data.get("ev_power")
    known = all(isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in (home, ev))
    return {
        "meter_sensor": meter,
        "meter_w": power_state_to_watts(hass.states.get(meter)),
        "sem_home_w": home,
        "sem_ev_w": ev,
        "sem_home_plus_ev_w": home + ev if known else None,   # type: ignore[operator]  # known says both are numbers
        "note": ("The meter counts the car and, depending on the wiring, the "
                 "battery's charge power. SEM's house value leaves the car out."),
    }


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    """(#967) A plain dict, or None — a MagicMock, a stale object, anything
    else reads as "not there" rather than as a serialisation error."""
    return dict(value) if isinstance(value, dict) else None


def _call_dict_or_none(fn: Any) -> dict[str, Any] | None:
    """(#967) ``fn()`` when it is callable and answers a dict; else None."""
    if not callable(fn):
        return None
    try:
        return _dict_or_none(fn())
    except Exception:  # noqa: BLE001 — diagnostics never fail on a surface
        return None


def _comfort_devices(coordinator: Any) -> dict[str, Any]:
    """(#1395) Each device with a comfort band: what the user set, what it
    reads, and why the plan got no ask from it. A heat pump report could not
    say whether "Yes, in cheap hours" was set at all — these were missing.
    Read-only and None-safe: one odd device never costs the download."""
    out: dict[str, Any] = {}
    ctl = getattr(coordinator, "_surplus_controller", None)
    try:
        devices = ctl.get_devices_sorted() if ctl else []
    except Exception:  # noqa: BLE001
        return out
    for dev in devices:
        if not hasattr(dev, "comfort_plan_blocker"):
            continue
        row: dict[str, Any] = {}
        for key, fn in (
                ("keep_at", lambda d: getattr(d, "comfort_target", None)),
                ("never_colder_than", lambda d: getattr(d, "comfort_limit", None)),
                ("extra", lambda d: getattr(d, "comfort_offset", None)),
                ("purchase_policy", lambda d: getattr(d, "top_up_policy", None)),
                ("battery_overnight", lambda d: getattr(d, "battery_eligible_overnight", None)),
                ("control_mode", lambda d: getattr(getattr(d, "control_mode", None), "value", None)),
                ("comfort_state", lambda d: d.comfort_state),
                ("reading_c", lambda d: d._comfort_reading()),
                ("start_gap_c", lambda d: d.comfort_goal_start_gap_c()),
                ("run_power_w", lambda d: d.comfort_run_power_w()),
                ("learned_cooling", lambda d: bool(getattr(d, "_comfort_off_samples", None))),
                ("no_ask_because", lambda d: d.comfort_plan_blocker()),
                # (#1396) a set target above what the unit accepts
                ("targets_above_unit_max", lambda d: {
                    k: f"{v['wanted']:g} > {v['unit_max']:g}"
                    for k, v in getattr(d, "sp_above_max", {}).items()} or None),
                ("setpoint_waiting", lambda d: getattr(d, "sp_refused", None))):
            try:
                value = fn(dev)
            except Exception:  # noqa: BLE001
                value = None
            row[key] = value if isinstance(value, (str, int, float, bool, type(None), dict)) else str(value)
        out[str(getattr(dev, "device_id", "?"))] = row
    return out


def _foreign_logs(hass: HomeAssistant) -> list[str]:
    """(#820) The buffer's FOREIGN lines; never raises."""
    from .utils.log_buffer import SEMLogBuffer
    buffer = hass.data.get(f"{DOMAIN}_log_buffer")
    if isinstance(buffer, SEMLogBuffer):
        try:
            return buffer.get_foreign_lines()
        except Exception:  # noqa: BLE001
            return []
    return []


_SCHEDULER_PLAN_KEYS = ("verdict", "night", "inputs", "last_evaluation",
                        "plan_gate", "last_command")


def _plan_gate_info(coordinator: Any) -> dict[str, Any] | None:
    """(#1575) The plan's verdict for the battery this cycle."""
    gate = coordinator._plan_gate_now("battery")
    nxt = getattr(gate, "next_block_start", None)
    why = getattr(gate, "reason", "")
    return {
        "covered": bool(gate.covered),
        "in_block": bool(gate.in_block),
        "block_power_w": float(gate.block_power_w),
        "next_block_start": (nxt.isoformat()
                             if isinstance(nxt, datetime) else None),
        "reason": why if isinstance(why, str) and why else None,
    }


def _last_battery_command(coordinator: Any) -> dict[str, Any] | None:
    """(#1575) The newest battery row of the decision log, without names."""
    rows = [r for r in coordinator.decision_log.records()
            if isinstance(r, dict) and r.get("device_kind") == "battery"]
    if not rows:
        return None
    r = rows[-1]
    return {k: r.get(k) for k in
            ("time", "old", "new", "reason_code", "params", "observer")}


def _scheduler_plan_info(coordinator: Any, sched: Any) -> dict[str, Any]:
    """(#1575) The night plan's own state for the download. Each part is
    read alone: a part that fails reads ``None`` and the rest stays."""
    out: dict[str, Any] = dict.fromkeys(_SCHEDULER_PLAN_KEYS)
    parts: dict[str, Any] = {
        "plan_gate": lambda: _plan_gate_info(coordinator),
        "last_command": lambda: _last_battery_command(coordinator),
    }
    try:
        snap = sched.diagnostics_snapshot()
        if isinstance(snap, dict):
            out.update({k: snap.get(k) for k in _SCHEDULER_PLAN_KEYS[:4]})
    except Exception:  # noqa: BLE001 — a dump never fails on a field
        pass
    for key, read in parts.items():
        try:
            out[key] = read()
        except Exception:  # noqa: BLE001 — a dump never fails on a field
            out[key] = None
    return out


def _decision_log_records(coordinator: Any, stand_ins: dict[str, Any] | None = None) -> list[Any]:
    """(#1084) The decision log's ring buffer; empty when there is none.

    Each record's ``name`` is the SAME box-name privacy class #1092
    already redacts for ``detection`` (``DecisionRecord.as_dict`` sets it
    from the charger/battery's own configured name) — reintroduced here
    because #1084 landed after #1092 and nothing wired this sibling path
    through it. ``redact_box_names`` only matches its own
    ``BOX_VALUE_FIELDS`` key names, so the field is renamed to
    ``device_name`` for the swap and back — the shipped key stays
    ``name``, only its value changes. ``stand_ins`` shared with
    ``detection`` so the same box gets the same stand-in everywhere."""
    from .coordinator.decision_log import DecisionLog
    log = getattr(coordinator, "decision_log", None)
    if not isinstance(log, DecisionLog):
        return []
    try:
        records = log.records()
    except Exception:  # noqa: BLE001 — a dump never fails on a field
        return []
    from .hardware_detection import redact_box_names

    def _to_device_name(r: dict[str, Any]) -> dict[str, Any]:
        if isinstance(r, dict) and "name" in r:
            out = {k: v for k, v in r.items() if k != "name"}
            out["device_name"] = r["name"]
            return out
        return r

    def _back_to_name(r: Any) -> Any:
        if isinstance(r, dict) and "device_name" in r:
            out = {k: v for k, v in r.items() if k != "device_name"}
            out["name"] = r["device_name"]
            return out
        return r

    redacted = redact_box_names([_to_device_name(r) for r in records], stand_ins=stand_ins)
    return [_back_to_name(r) for r in redacted]


async def _get_recent_sem_logs(hass: HomeAssistant) -> list[str]:
    """Return the most recent SEM-related lines from ``home-assistant.log``.

    Tails the file (up to ``_LOG_TAIL_KB``), filters for
    ``solar_energy_management`` mentions, and returns the last
    ``_LOG_MAX_LINES`` matches in order.

    Returns a one-line placeholder explaining why if the file isn't
    accessible — most commonly that's a Home Assistant Supervisor
    install where logs go to journald rather than a flat file (the
    user can still attach ``ha core logs`` output separately). Never
    raises: a failure here must not break the rest of the diagnostics
    dump.
    """
    # Preferred source: the in-memory ring buffer attached at setup
    # (utils/log_buffer.py). Works on EVERY install type — Supervisor
    # routes HA's log to journald, so there is no flat file to tail and
    # the whole #461/#462 triage ran blind on recent_logs. Type-guarded:
    # tests run with MagicMock hass objects whose ``data.get`` returns a
    # truthy mock.
    from .utils.log_buffer import SEMLogBuffer
    buffer = hass.data.get(f"{DOMAIN}_log_buffer")
    if isinstance(buffer, SEMLogBuffer):
        try:
            lines = buffer.get_lines(_LOG_MAX_LINES)
            if lines:
                return lines
            return ["<no SEM log records captured since startup>"]
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Log buffer read failed: %s", e)

    try:
        log_path = Path(hass.config.config_dir) / "home-assistant.log"
        if not log_path.exists():
            return [
                "<no flat log file at .storage parent — Supervisor "
                "installs use journald; please paste output of "
                "`ha core logs | grep solar_energy_management | tail -80`>"
            ]

        def _read_tail() -> list[str]:
            with open(log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                start = max(0, size - _LOG_TAIL_KB * 1024)
                f.seek(start)
                if start > 0:
                    f.readline()  # discard the partial first line
                payload = f.read().decode("utf-8", errors="replace")
            sem_lines = [
                line for line in payload.splitlines()
                if _LOG_NEEDLE in line
            ]
            return sem_lines[-_LOG_MAX_LINES:]

        return await hass.async_add_executor_job(_read_tail)
    except Exception as e:  # pragma: no cover - defensive only
        _LOGGER.debug("Failed to read recent SEM logs for diagnostics: %s", e)
        return [f"<failed to read logs: {e!r}>"]

type SEMConfigEntry = ConfigEntry[SEMCoordinator]


def _build_deye_diagnostics(adapters: dict[str, Any]) -> dict[str, Any] | None:
    """Return a read-only Deye diagnostics block for the first Deye adapter.

    Exposes the fail-closed capability gate (``available`` + ``reason``),
    the effective max charge current, the persisted unsafe latch, and the
    last recovery/actuation error. Pure read — it never writes to the
    adapter or store, and it never serialises the runtime snapshot store
    object. Returns ``None`` when no Deye adapter is present so installs
    that don't use Deye keep the dump compact.
    """
    deye_adapters = [
        ad for ad in adapters.values()
        if type(ad).__name__ == "DeyeBatteryAdapter"
    ]
    if not deye_adapters:
        return None

    ad = deye_adapters[0]
    try:
        capability = ad.capability()
    except Exception:  # noqa: BLE001 — diagnostics must never raise
        capability = None

    available = bool(
        getattr(capability, "available", False) if capability is not None else False
    )
    reason = str(
        getattr(capability, "reason", "") if capability is not None else ""
    )
    return {
        "available": available,
        "reason": reason,
        "max_charge_current_a": float(
            getattr(capability, "max_charge_current_a", 0.0)
            if capability is not None else 0.0
        ),
        "unsafe_latched": bool(getattr(ad, "unsafe_latched", False)),
        "recovery_error": getattr(ad, "_last_error", None) or None,
        "observer_mode": bool(getattr(ad, "_observer_mode", False)),
        "actuation_enabled": bool(getattr(ad, "_actuation_enabled", False)),
    }


# Config keys that could contain user-specific entity IDs (not secrets, but privacy)
REDACT_CONFIG_KEYS = {
    # (#1021) the grid operator's relay — an entity id, same class as below
    "shed_signal_entity",
    # (#1088) the user's grid CO2 sensor pick
    "grid_co2_entity",
    # (#1082) the user's outdoor temperature pick
    "outdoor_temperature_entity",
    "ev_connected_sensor",
    "ev_charging_sensor",
    "ev_charging_power_sensor",
    "ev_charger_service",
    "ev_charger_service_entity_id",
    # (#1097) the box's registry id the crawler now fills for device-keyed
    # services — same class as the service entity above
    "ev_service_device_id",
    "ev_daily_energy_sensor",
    "vehicle_soc_entity",
    "battery_discharge_control_entity",
    # (#1089) its per-battery mirror, now filled from the Config tab
    "battery_discharge_control_entities",
    # (#1166) the pack's own end-of-charge level, shared and per battery
    "battery_charge_end_soc_entity",
    "battery_charge_end_soc_entities",
    # (#1358) the inverter's own end-of-discharge level
    "battery_discharge_end_soc_entity",
    # (#915, 06.09 audit) the split pair the sources step now fills for any
    # split-meter brand — same privacy class as the keys above
    "grid_import_power_entity",
    "grid_export_power_entity",
    # (07.09 re-audit) The SAME entity ids appear again under the adapter
    # and charger runtime blocks with shorter names. Redacting the config
    # key while its mirror walks out of the next section is not privacy,
    # it is bookkeeping.
    "discharge_control_entity",
    "force_discharge_entity",
    "pause_switch_entity",
    # (#1017, 28.09 stable audit) A notify service id is usually
    # ``notify.mobile_app_<device name>`` and the Companion App names the
    # device after its owner — a person's name in every diagnostics file.
    "mobile_notification_service",
    # (#1375) the power sensors of the batteries the user turned over
    "battery_sign_user_flip_sensors",
}


# (#1270) Entity ids in the battery-sign block: same class as the config keys.
REDACT_BATTERY_SIGN_KEYS = {
    "battery_power_sensor", "sensor", "counters",
    "charge_counters", "discharge_counters",
    "user_flip_sensors",               # (#1375) the batteries the user flipped
    "user_flip_sensor",                # (#1520) the sensor the flip was set on
}

# (#1294) …and in the grid-sign block. ``grid_source_kind`` keeps the shape.
REDACT_GRID_SIGN_KEYS = {
    "grid_power_sensor", "grid_seed_sensor", "grid_source",
    "grid_read_source", "user_flip_source",
    "import_counters", "export_counters",
}


def _safe(fn: Callable[[], dict[str, dict[str, int]]] | Callable[[], list[dict[str, Any]]]) -> Any:
    """Evaluate a diagnostics accessor; a broken internal must never take
    the whole download down (the download IS the debugging tool)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return f"unavailable ({e})"


def _forecast_ledger_view(coordinator: Any) -> dict[str, Any]:
    """(#1569) Why the forecast's "N of 7 days" stands where it does.

    The last 7 days of the active forecast ledger, by date: the forecast
    kept for each horizon, the day's solar kWh, and whether the day was
    left out because the solar reading was missing in daylight. Beside
    them, the reader's dark minutes and the date they belong to. Dates
    and numbers only, no entity ids. Never raises: the download is the
    debugging tool.
    """
    try:
        return _ledger_view(coordinator)
    except Exception as e:  # noqa: BLE001
        return {"error": f"unavailable ({e})"}


def _ledger_view(coordinator: Any) -> dict[str, Any]:
    from homeassistant.util import dt as dt_util

    led = getattr(coordinator, "_forecast_ledger", None)
    days: list[dict[str, Any]] = []
    if led is not None:
        # the ledger also holds tomorrow and the day after (forecast only)
        today = dt_util.now().date().isoformat()
        for day in [d for d in led.days() if d <= today][-7:]:
            days.append({
                "date": day,
                "today_kwh": led.forecast_for(day, 0),
                "tomorrow_kwh": led.forecast_for(day, 1),
                "d2_kwh": led.forecast_for(day, 2),
                "actual_kwh": led.actual_for(day),
                "dark": led.is_dark(day),
            })
    reader = getattr(coordinator, "_sensor_reader", None)
    dark_s = getattr(reader, "_solar_dark_s_today", None)
    return {
        "days": days,
        "days_d1": None if led is None else led.settled_samples(1),
        "days_d2": None if led is None else led.settled_samples(2),
        "solar_dark_min_today": (None if dark_s is None
                                 else round(float(dark_s) / 60.0, 1)),
        "solar_dark_day": getattr(reader, "_solar_dark_day", None),
    }


#: (#1578) What a night record says about the battery's size
_SIZE_NIGHT_KEYS = (
    "date", "trainable", "soc_start", "soc_morning", "drain_kwh",
    "assist_kwh", "export_kwh", "charge_kwh", "moving_soc_pct",
    "moving_out_kwh", "moving_in_kwh", "gap_s", "bridged_kwh", "source",
)


def _battery_size_view(coordinator: Any) -> dict[str, Any]:
    """(#1578) Why the battery's measured size is what it is.

    The nights it is read from (the last 14, numbers and dates only) and
    how many of them count. Without them a size that read half took seven
    rounds of screenshots. Never raises: the download is the debugging tool.
    """
    try:
        from .coordinator.measured_capacity import (
            capacity_progress,
            measured_capacity,
        )

        tracker = getattr(coordinator, "_battery_night", None)
        if tracker is None:
            return {"nights": []}
        records = tracker.capacity_records()
        cap = measured_capacity(records)
        return {
            "measured_kwh": None if cap is None else cap.usable_kwh,
            "nights_counted": capacity_progress(records),
            "nights": [{k: r.get(k) for k in _SIZE_NIGHT_KEYS}
                       for r in records[-14:] if isinstance(r, dict)],
        }
    except Exception as e:  # noqa: BLE001
        return {"error": f"unavailable ({e})"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SEMConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: SEMCoordinator = entry.runtime_data
    data = coordinator.data if coordinator.data else {}

    # (#708) EV stop-decision internals — the taper latch, session peak,
    # SOC anchor (+ age via last_full_at) and the stability give-up
    # streak/backoff. Promised to @Azlinon: no more guessing from source.
    ev_stability: dict[str, Any] = {}
    try:
        dets = getattr(coordinator, "_ev_taper_detectors", None) or {}
        single = getattr(coordinator, "_ev_taper_detector", None)
        if not dets and single is not None:
            dets = {"primary": single}
        ev_stability["taper"] = {
            cid: det.diagnostics_view()
            for cid, det in dets.items()
            if hasattr(det, "diagnostics_view")
        }
        stab = getattr(coordinator, "_charge_stability", None)
        if stab is not None and hasattr(stab, "snapshot_timers"):
            import time as _time
            ev_stability["stability_timers"] = stab.snapshot_timers(
                _time.monotonic())
        # (#763 beta.7) The reconciler's stop-war state — the mechanism
        # that actually owns start/stop cycling. Its absence here sent
        # the reporter to the (empty) charge-stability giveup fields.
        recs = getattr(coordinator, "_charger_reconcilers", None) or {}
        if recs:
            import time as _time
            ev_stability["stop_war"] = {
                cid: rec.snapshot_war(_time.monotonic())
                for cid, rec in recs.items()
                if hasattr(rec, "snapshot_war")
            }
    except Exception:  # noqa: BLE001 — diagnostics must never fail the download
        ev_stability["error"] = "collection failed"

    # (#1381) the charger owner: who changed each decision, what holds for a time
    try:
        from .coordinator.charger_owner import diagnostics as _owner_diag
        ev_stability["charger_owner"] = _owner_diag(coordinator)
    except Exception:  # noqa: BLE001 — diagnostics must never fail the download
        ev_stability["charger_owner"] = "collection failed"

    # Load manager info
    load_info = _load_manager_diagnostics(coordinator)

    # Energy dashboard config
    ed_config = getattr(coordinator, "_energy_dashboard_config", None)
    ed_info = {}
    if ed_config:
        # Resolved power sensors + where each came from. "derived" means it was
        # recovered from the energy sensor's device because the Energy Dashboard
        # had no stat_rate power link (#250); "stat_rate" means HA had it; None
        # means no power sensor — that source reads 0. Makes "all values are 0"
        # reports diagnosable at a glance.
        derived = getattr(ed_config, "derived_power", {}) or {}

        def _power_source(kind: str, entity_id: str) -> str | None:
            if kind in derived:
                return "derived"
            return "stat_rate" if entity_id else None

        # Per-source sensor lists (#378 diagnostic gap). The cached single
        # ``solar_power`` / ``battery_power`` / ``grid_import_power`` field
        # is the PRIMARY entity SEM reads, but for multi-inverter /
        # multi-battery / multi-grid setups the ACTUAL aggregated value
        # comes from the ``*_list`` fields — each entity in the list is
        # read and summed. If a user reports "fleet sensor underreports",
        # the gap is almost always either:
        #   (a) the list is missing an entity (autodiscovery missed it,
        #       or HA Energy Dashboard config doesn't include it), or
        #   (b) one of the entities is unavailable / returns non-numeric.
        # Capturing the lists + each entity's current state makes the
        # triage one-shot from the diagnostics dump alone.
        def _read_state(eid: str) -> dict[str, Any] | None:
            if not eid:
                return None
            s = hass.states.get(eid)
            if s is None:
                return {"state": "missing"}
            return {"state": s.state, "unit": s.attributes.get("unit_of_measurement")}

        # (#1171) two-sensor batteries: (discharge, charge) per battery
        battery_pairs = [
            list(p) for p in (getattr(ed_config, "battery_power_pairs", []) or [])
            if isinstance(p, (list, tuple))]
        unit_counters = getattr(ed_config, "battery_unit_counters", None)
        derived_units = getattr(ed_config, "derived_units", None)
        per_source_lists: dict[str, Any]
        per_source_lists = {
            "solar_power_list": list(getattr(ed_config, "solar_power_list", []) or []),
            "battery_power_list": list(getattr(ed_config, "battery_power_list", []) or []),
            "battery_power_pairs": battery_pairs,
            # (#1193) each battery's own (charge, discharge) counters
            "battery_unit_counters": {
                unit: list(pair) for unit, pair in unit_counters.items()
                if isinstance(pair, (list, tuple))
            } if isinstance(unit_counters, dict) else {},
            "grid_power_list": list(getattr(ed_config, "grid_power_list", []) or []),
            # (#1226) each power sensor SEM found itself → the counter it
            # was found from, and the counters it found none for
            "derived_units": dict(derived_units)
            if isinstance(derived_units, dict) else {},
            "unsourced_counters": {
                kind: unsourced_counters(ed_config, kind)
                for kind in ("solar", "battery")},
            # (#1373) each battery's SOC sensor picked in HA's battery dialog
            "battery_unit_soc": {
                unit: unit_soc_sensor(ed_config, unit)
                for unit in battery_units(ed_config)
                if unit_soc_sensor(ed_config, unit)},
        }
        per_source_readings = {
            "solar": {eid: _read_state(eid) for eid in per_source_lists["solar_power_list"]},
            "battery": {eid: _read_state(eid) for eid in (
                per_source_lists["battery_power_list"]
                + [e for pair in battery_pairs for e in pair])},
            "grid": {eid: _read_state(eid) for eid in per_source_lists["grid_power_list"]},
        }
        # (#1373) the SOC sensor each battery is read from: the one picked in
        # HA, else the one SEM found on its device (None: none found yet)
        _found_soc = getattr(getattr(coordinator, "_sensor_reader", None),
                             "_soc_entity_by_power", None)
        _found_soc = _found_soc if isinstance(_found_soc, dict) else {}
        per_source_readings["battery_soc"] = {}
        for unit in battery_units(ed_config):
            picked = unit_soc_sensor(ed_config, unit)
            eid = picked or _found_soc.get(unit)
            per_source_readings["battery_soc"][unit] = {
                "entity": eid, "picked_in_ha": bool(picked),
                **(_read_state(eid) or {})}  # type: ignore[arg-type]  # no entity reads as no entity

        ed_info = {
            "has_solar": ed_config.has_solar,
            "has_grid": ed_config.has_grid,
            "has_battery": ed_config.has_battery,
            "has_ev": ed_config.has_ev,
            "device_count": len(ed_config.device_consumption),
            "power_sensors": {
                "solar": ed_config.solar_power,
                "grid": ed_config.grid_import_power,
                "battery": ed_config.battery_power,
            },
            "power_source": {
                "solar": _power_source("solar", ed_config.solar_power),
                "grid": _power_source("grid", ed_config.grid_import_power),
                "battery": _power_source("battery", ed_config.battery_power),
            },
            "per_source_lists": per_source_lists,
            "per_source_readings": per_source_readings,
            "energy_sensors": {
                "solar": ed_config.solar_energy,
                "grid_import": ed_config.grid_import_energy,
                "grid_export": ed_config.grid_export_energy,
                "battery_charge": ed_config.battery_charge_energy,
                "battery_discharge": ed_config.battery_discharge_energy,
            },
        }

    # #588 — battery sign detection state. (#1294) The grid's beside it: the
    # file had no grid sign at all, so a wrong saved lock could not be seen.
    battery_sign_info: dict[str, Any] = {}
    grid_sign_info: dict[str, Any] = {}
    reader_pre = getattr(coordinator, "_sensor_reader", None)
    if reader_pre is not None:
        try:
            battery_sign_info = reader_pre.battery_sign_diagnostics()
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            battery_sign_info = {"error": "diagnostics_failed"}
        try:
            grid_sign_info = reader_pre.grid_sign_diagnostics()
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            grid_sign_info = {"error": "diagnostics_failed"}

    # Split-grid discovery state (issue #166): surface which import/export
    # sensors auto-discovery picked and how confident it is. A "split-lowconf"
    # value means same-device filtering failed and re-discovery is still active.
    reader = getattr(coordinator, "_sensor_reader", None)
    disc = getattr(reader, "_split_grid_discovery", None) if reader else None
    split_grid_info = {}
    if disc:
        grid_device_resolved = None
        if reader and ed_config and getattr(ed_config, "grid_import_energy", None):
            try:
                grid_device_resolved = bool(
                    reader._get_device_for_entity(ed_config.grid_import_energy)
                )
            except Exception:
                grid_device_resolved = None
        # (#947) A name-only pick does not steer until the energy counters
        # corroborate it, so the PICK alone no longer answers "what is SEM
        # reading". The verdict and the window behind it belong here too —
        # the whole #947 triage was reconstructed from a log line because
        # this block named the sensors and not whether they were believed.
        proof = getattr(reader, "_split_grid_proof", None) or {}
        split_grid_info = {
            "import_sensor": disc.get("import"),
            "export_sensor": disc.get("export"),
            "confidence": disc.get("confidence"),
            # (#1241) the pairs of the other grid meters, and the counters
            # of a meter that has none (then the main pair is read alone)
            "other_meter_pairs": [list(p) for p in (disc.get("more") or [])],
            "meters_without_pair": list(disc.get("more_missing") or ()),
            "grid_energy_device_resolved": grid_device_resolved,
            # (#947 review) A field named "corroborated" reporting None for a
            # pick that is trusted WITHOUT corroboration is self-contradictory.
            # Say which it is.
            "corroborated": (
                "not-required" if disc.get("confidence") in ("declared", "same-device")
                else proof.get("verdict")),
            "contradictions": (proof.get("contradictions") or 0),
            "corroboration_window": {
                "import_kwh_seen": round(proof.get("import_wh") or 0.0, 4) / 1000.0,
                "export_kwh_seen": round(proof.get("export_wh") or 0.0, 4) / 1000.0,
                "pair_under_test": list(proof.get("pair") or ()) or None,
            },
        }

    # PV string discovery result (#379 triage support): see
    # ``pv_strings_diagnostics``.
    pv_strings_info = pv_strings_diagnostics(reader) if reader else {}

    # Per-charger adapter state (#357 triage support).
    # Surface the brand the adapter resolved to + the brand-specific
    # discovery state. For Wallbox: the ``pause_resume`` switch entity
    # the adapter found (or didn't). When @RienduPre's "charge_mode=off
    # but charger keeps charging" report drops in, this tells us at a
    # glance whether the adapter failed to discover the pause switch
    # (then ``command_disable`` silently no-ops on the pause action,
    # leaving the contactor closed).
    charger_adapter_info = {}
    ev_devices = getattr(coordinator, "_ev_devices", None) or {}
    if ev_devices:
        from .coordinator.ev_control import EVControlMixin  # noqa: F401
        # (#764) The cache the coordinator actually writes is
        # ``_charger_adapters`` (coordinator.py / ev_control.py). This read
        # said ``_ev_adapters`` — an attribute production has never had — so
        # ``adapter_class`` came back null on every dump ever taken and the
        # Wallbox discovery block below was unreachable live. Fall back to the
        # old name for anything that still sets it.
        adapters = (
            getattr(coordinator, "_charger_adapters", None)
            or getattr(coordinator, "_ev_adapters", None)
            or {}
        )
        for cid, dev in ev_devices.items():
            ad = adapters.get(cid)
            entry_info = {
                "device_name": getattr(dev, "name", None),
                "device_max_current": getattr(dev, "max_current", None),
                "device_min_current": getattr(dev, "min_current", None),
                "charger_service": getattr(dev, "charger_service", None),
                "adapter_class": type(ad).__name__ if ad else None,
            }
            # Brand-specific state — currently Wallbox is the only
            # one with non-trivial discovery state. KEBA / generic
            # don't have discovery, so this block stays small.
            if ad is not None and type(ad).__name__ == "WallboxAdapter":
                entry_info["wallbox"] = {
                    "pause_switch_searched": getattr(ad, "_pause_switch_searched", False),
                    "pause_switch_entity": getattr(ad, "_pause_switch_entity", None),
                    "pause_switch_discovered": getattr(ad, "_pause_switch_entity", None) is not None,
                }
            # (#967) What SEM believes one amp buys on THIS charger, and
            # what it measured. The learner's refusals are the only place a
            # wrong ``ev_phases`` is visible — and the download never carried
            # them, so #967's phase question had to be answered from a
            # screenshot and a multiplication instead of from the file.
            try:
                cfg = coordinator._ev_charger_cfg(str(cid))
                phases, belief_ok = coordinator._wpa_phases_for(str(cid), cfg)
                learner = getattr(coordinator, "_wpa_learner", None)
                entry_info["phases"] = {
                    "configured": cfg.get("ev_phases"),
                    "believed": phases,
                    "belief_undisputed": belief_ok,
                    "voltage": cfg.get("ev_voltage"),
                    "verdict": (learner.phase_verdict(str(cid), int(phases))
                                if learner is not None and phases else None),
                }
            except Exception:  # noqa: BLE001 — a dump never fails on a field
                entry_info["phases"] = None
            # (#899 round 2) Whether this charger has stopped being credited
            # the home battery's charging watts, and how close it is. The
            # veto latches until the car is unplugged and until now left no
            # trace anywhere: a user asking "why did my car stop in full
            # sun?" sent a dump that could not answer it.
            try:
                _st = (getattr(coordinator, "_pcc_store", None) or {}).get(str(cid))
                entry_info["battery_reclaim"] = {
                    "vetoed": bool(getattr(_st, "redirect_vetoed", False)),
                    "strikes": int(getattr(_st, "redirect_strikes", 0) or 0),
                } if _st is not None else None
            except Exception:  # noqa: BLE001 — a dump never fails on a field
                entry_info["battery_reclaim"] = None
            charger_adapter_info[cid] = entry_info

    # Battery control observability (#523) — the battery-side mirror of
    # ``charger_adapters``. Answers, in one payload: is the battery
    # controllable at ALL (the Sessy / AC-coupled question), what mode +
    # reserve it's in, and the last per-battery decision + reason — so
    # "is the EV draining the battery?" is a single readable line
    # (``LIMIT_DISCHARGE — ev_charging → 1200W``).
    battery_info: dict[str, Any] = {}
    try:
        full_cfg = {**(entry.data or cast("dict[str, Any]", {})), **(entry.options or cast("dict[str, Any]", {}))}
        sched = getattr(coordinator, "_battery_charge_scheduler", None)
        _adapters = getattr(coordinator, "_battery_adapters", None)
        _adapters = _adapters if isinstance(_adapters, dict) else {}
        _decisions = getattr(coordinator, "_last_battery_decisions", None)
        _decisions = _decisions if isinstance(_decisions, dict) else {}
        battery_info = {
            "adapters": {
                bid: {
                    "class": type(ad).__name__,
                    "supports_forced_charge": getattr(ad, "supports_forced_charge", None),
                    "supports_forced_discharge": getattr(ad, "supports_forced_discharge", None),
                    "force_discharge_entity": getattr(ad, "_force_discharge_entity", None) or None,
                    "discharge_control_entity": getattr(ad, "_discharge_control_entity", None) or None,
                    "inverter_device_id_set": bool(getattr(ad, "_inverter_device_id", "")),
                }
                for bid, ad in _adapters.items()
            },
            "last_decisions": _decisions,
            "config": {
                "battery_mode": full_cfg.get("battery_mode"),
                "battery_reserve_soc": full_cfg.get("battery_reserve_soc"),
                "battery_modes": full_cfg.get("battery_modes"),
                "battery_reserve_socs": full_cfg.get("battery_reserve_socs"),
                # (#1195) which battery each slot of those lists belongs to
                "battery_slot_units": full_cfg.get("battery_slot_units"),
                # (#1071) which of the two stores above drives the batteries
                "battery_control_slugs": (
                    list(coordinator.battery_control_slugs)  # type: ignore[arg-type]  # isinstance on the next line
                    if isinstance(getattr(coordinator, "battery_control_slugs", None), tuple)
                    else None),
                "battery_discharge_protection_enabled": full_cfg.get(
                    "battery_discharge_protection_enabled", True),
                "battery_grid_arbitrage_enabled": full_cfg.get(
                    "battery_grid_arbitrage_enabled", False),
                "inverter_device_id_set": bool(full_cfg.get("inverter_device_id")),
                "battery_charge_platform": full_cfg.get("battery_charge_platform"),
                # (#1346) a grid charge started by a select
                "battery_charge_select_entity": full_cfg.get(
                    "battery_charge_select_entity") or None,
                "battery_charge_select_option": full_cfg.get(
                    "battery_charge_select_option") or None,
                "battery_hold_select_entity": full_cfg.get(
                    "battery_hold_select_entity") or None,
                "battery_hold_select_option": full_cfg.get(
                    "battery_hold_select_option") or None,
                "battery_force_discharge_control_entity": full_cfg.get(
                    "battery_force_discharge_control_entity") or None,
                "battery_force_discharge_entities": full_cfg.get(
                    "battery_force_discharge_entities"),
                # (#809/#869) which way SEM's signed watts reach the wire
                "battery_setpoint_model": full_cfg.get(
                    "battery_setpoint_model") or "signed",
                "battery_power_direction_entity": full_cfg.get(
                    "battery_power_direction_entity") or None,
            },
            "scheduler": {
                "enabled": getattr(sched, "enabled", None),
                "state": str(getattr(getattr(sched, "state", None), "value", "")) or None,
                **_scheduler_plan_info(coordinator, sched),
            },
        }
        # (#1180) each charge-target number SEM wrote and has not put back
        from .coordinator.battery_adapters.charge_target import ChargeTargetHold
        _hold = getattr(coordinator, "_charge_target_hold_obj", None)
        if isinstance(_hold, ChargeTargetHold):
            battery_info["charge_target_held"] = _hold.snapshot()
        # (#1181) each switch or mode select SEM turned on and has not seen off
        from .coordinator.battery_adapters.charge_record import ForcedChargeRecord
        _rec = getattr(coordinator, "_forced_charge_record_obj", None)
        if isinstance(_rec, ForcedChargeRecord):
            battery_info["forced_charge_running"] = _rec.snapshot()
        # (#1362) each select SEM turned to a hold option and has not put back
        _held = getattr(coordinator, "_battery_hold_record_obj", None)
        if isinstance(_held, ForcedChargeRecord):
            battery_info["battery_hold_running"] = _held.snapshot()
            # (#1362) a put-back the select shows and the battery has not
            # confirmed, and the last writes with what followed
            battery_info["battery_put_back_watch"] = _held.watch_snapshot()
            battery_info["battery_hold_events"] = _held.events.snapshot()
        # #709 — Deye forced-grid-charge observability. Read-only. Keep the
        # generic payload unchanged when no Deye adapter exists.
        deye_info = _build_deye_diagnostics(_adapters)
        if deye_info is not None:
            battery_info["deye"] = deye_info
    except Exception as exc:  # noqa: BLE001 — diagnostics must never raise
        battery_info = {"error": str(exc)}

    # Surplus allocation snapshot — answers "why didn't the heat pump /
    # hot water turn on?" (distributable surplus + who won it). Combined
    # with heat_pump.registered + sg_ready_state below, it's the gate
    # reason: not enough surplus, lost priority to the EV, or not wired.
    surplus_info = {
        k: data.get(k) for k in (
            "surplus_total_w", "surplus_distributable_w", "surplus_allocated_w",
            "surplus_unallocated_w", "surplus_active_devices",
            "surplus_total_devices", "surplus_allocations",
        )
    }

    # v1.6.11: bundle the last ~80 SEM-related log lines into the
    # diagnostics dump so bug reports come pre-loaded with the
    # surrounding log context. See ``_get_recent_sem_logs`` for the
    # defensive caps and the Supervisor-install fallback.
    recent_logs = await _get_recent_sem_logs(hass)

    # (#915) The detection report reaches the Config card and a sensor
    # attribute, but never the diagnostics download — so a bug report about
    # detection arrived without the one artefact that explains it. A trimmed
    # slice: the census (what is installed, what SEM could not place, and
    # now what those unplaceable domains ARE), the chargers it did map, the
    # near-misses with their role proposals, and the prober disagreements.
    _report = data.get("detection_report") or {}
    detection = {k: _report.get(k) for k in
                 ("census", "chargers", "near_misses", "disagreements",
                  # (#887) cars found on a transport platform, named as cars
                  "vehicles",
                  # (#964) what the unit grouping could attribute to no box
                  "unattributed",
                  # (#1036) meters beside a charger, not offered as chargers
                  "meters",
                  # (#1092) each reported integration's services and their
                  # fields: the crawler reads roles from what a service
                  # takes, so a download without them cannot replay
                  "services")
                 if _report.get(k) is not None}
    # (#1092) A box name (go-e's ``charger_name``, a serial) is the name a
    # person gave their charger, and the integration builds its entity ids
    # from it. Every one becomes a stable stand-in — ``box_1`` — in the
    # service data AND inside the entity ids, the same everywhere in the
    # section, so the download names nobody's box and still replays.
    from .hardware_detection import redact_box_names
    # (#1092 sibling fix) the same stand-in table as decision_log below,
    # so one box reads as the same box_N in both sections.
    _box_stand_ins: dict[str, Any] = {}
    detection = redact_box_names(detection, in_ids=True, stand_ins=_box_stand_ins)

    payload = {
        "detection": detection,
        # (#923) the module verdict the platforms and the dashboard were built on
        "install_modules": presence_summary(presence_of(coordinator)),
        "config_entry": {
            "entry_id": entry.entry_id,
            "version": entry.version,
            # (#1017) no title: it is free text a user may have set to
            # anything, and nothing in the file needs it.
            "data": async_redact_data(dict(entry.data), REDACT_CONFIG_KEYS),
            "options": async_redact_data(dict(entry.options), REDACT_CONFIG_KEYS),
        },
        "coordinator": {
            "last_update_success": coordinator.last_update_success,
            "update_interval_s": coordinator.update_interval.total_seconds() if coordinator.update_interval else None,
            "observer_mode": getattr(coordinator, "_observer_mode", False),
            # (#967) The joint energy plan and everything a reporter's
            # screenshot of the EV strip is drawn from. #967's own diagnosis
            # asked for "the plan's verdict for ev:<id> and where its blocks
            # are" — and the download could not answer, because none of this
            # was in it. The shadow is stored user-shaped already (computed_at,
            # demands with status/note, blocks, slots); coverage is the
            # per-demand verdict the card's chip shows; per_charger_plans are
            # the strip rows themselves; night_targets the need each charger
            # was planned for. Every one is None-safe: a rig-shaped
            # coordinator without a plan reports "no plan", never a crash.
            "energy_plan": _dict_or_none(getattr(coordinator, "_energy_plan_shadow", None)),
            "plan_coverage": _call_dict_or_none(getattr(coordinator, "_plan_coverage_view", None)),
            "per_charger_plans": {
                k[len("charger_"):-len("_today_plan")]: v
                for k, v in data.items()
                if isinstance(k, str) and k.startswith("charger_") and k.endswith("_today_plan")
            },
            "night_targets": _dict_or_none(
                getattr(coordinator, "_night_target_per_charger_map", None)),
            "comfort_devices": _comfort_devices(coordinator),   # (#1395)
        },
        # (#1084) why each command changed — the last 200 changes, oldest
        # first. In memory only, so it starts empty after a restart.
        "decision_log": _decision_log_records(coordinator, stand_ins=_box_stand_ins),
        "power": {
            "solar_w": data.get("solar_power"),
            "grid_w": data.get("grid_power"),
            "grid_import_w": data.get("grid_import_power"),
            "grid_export_w": data.get("grid_export_power"),
            "battery_w": data.get("battery_power"),
            "battery_soc": data.get("battery_soc"),
            "home_w": data.get("home_consumption_power"),
            "ev_w": data.get("ev_power"),
        },
        "charging": {
            "state": str(data.get("charging_state")),
            "strategy": str(data.get("charging_strategy")),
            "reason": str(data.get("charging_strategy_reason")),
            "ev_connected": data.get("ev_connected"),
            "ev_charging": data.get("ev_charging"),
            "available_power_w": data.get("available_power"),
            "calculated_current_a": data.get("calculated_current"),
        },
        "energy_daily": {
            "solar_kwh": data.get("daily_solar_energy"),
            "home_kwh": data.get("daily_home_energy"),
            "ev_kwh": data.get("daily_ev_energy"),
            "grid_import_kwh": data.get("daily_grid_import_energy"),
            "grid_export_kwh": data.get("daily_grid_export_energy"),
            # (#1191) the part of the export the battery sold; the rest is
            # the solar export the self-consumption rate takes away
            "grid_export_battery_kwh": data.get("daily_grid_export_battery_kwh"),
            "battery_charge_kwh": data.get("daily_battery_charge_energy"),
            "battery_discharge_kwh": data.get("daily_battery_discharge_energy"),
            # (#628 visibility) per-category counter-backing today: how many
            # cycles reconciled against the hardware counters vs skipped on a
            # partial read. A category absent here has no counters configured
            # (integration IS the design); one with skipped >> backed names
            # the unreadable counter as the divergence mechanism in one look.
            "counter_backing": _safe(
                lambda: coordinator._energy_calculator.counter_backing_today()),
        },
        "energy_yearly": {
            "solar_kwh": data.get("yearly_solar_yield_energy"),
            "grid_import_kwh": data.get("yearly_grid_import_energy"),
            "grid_export_kwh": data.get("yearly_grid_export_energy"),
            "co2_avoided_kg": data.get("yearly_co2_avoided"),
            "trees_equivalent": data.get("yearly_trees_equivalent"),
        },
        "costs_daily": {
            "costs": data.get("daily_costs"),
            "savings": data.get("daily_savings"),
            "export_revenue": data.get("daily_export_revenue"),
            "net_cost": data.get("daily_net_cost"),
        },
        "performance": {
            "self_consumption_pct": data.get("self_consumption_rate"),
            "autarky_pct": data.get("autarky_rate"),
        },
        "peak_management": {
            "consecutive_peak_kw": data.get("consecutive_peak_15min"),
            "monthly_peak_kw": data.get("monthly_consecutive_peak"),
            "target_limit_kw": data.get("target_peak_limit"),
            "unlimited": data.get("peak_limit_unlimited"),
            "percentage": data.get("current_vs_peak_percentage"),
            "status": data.get("load_management_status"),
        },
        "battery_control": battery_info,
        "surplus": surplus_info,
        "load_management": load_info,
        "ev_stability": ev_stability,
        "external_control": _safe(
            lambda: coordinator._external_control.rows()) or [],
        "energy_dashboard": ed_info,
        "home_meter": _home_meter(hass, coordinator, data),   # (#1518)
        "grid_sign": async_redact_data(grid_sign_info, REDACT_GRID_SIGN_KEYS),
        "battery_sign": async_redact_data(
            battery_sign_info, REDACT_BATTERY_SIGN_KEYS),
        "battery_size": _battery_size_view(coordinator),   # (#1578)
        "split_grid_discovery": split_grid_info,
        "pv_strings_discovery": pv_strings_info,
        "charger_adapters": charger_adapter_info,
        # (#846/#967) fire → check → adjust, in the file: the measured W/A
        # table per (charger, phase count), the buckets still earning
        # confidence, and the refusals WITH their reasons. "SEM has no
        # measurement" and "SEM measured and refused it" are different
        # statements about an install, and the download used to carry
        # neither.
        "ev_watts_per_amp": data.get("ev_watts_per_amp"),
        "ev_watts_per_amp_replay": data.get("ev_watts_per_amp_replay"),
        # #432 — full heat-pump observability block. One-click dump for
        # users with non-standard SG-Ready wiring (ESP relays, Shellies,
        # Modbus-bridged template switches). Tells the maintainer in a
        # single payload whether the gate logic is wrong, the entity
        # wiring is broken, or the config is half-set.
        "heat_pump": {
            "registered": data.get("heat_pump_registered"),
            "registration_status": data.get("heat_pump_registration_status"),
            "mode": data.get("heat_pump_mode"),
            "sg_ready_state": data.get("heat_pump_sg_ready_state"),
            "solar_boost": data.get("heat_pump_solar_boost"),
            "config": {
                "relay1_entity": data.get("heat_pump_relay1_entity"),
                "relay2_entity": data.get("heat_pump_relay2_entity"),
                "climate_entity": data.get("heat_pump_climate_entity"),
                # (#801) A contact may be a text/number/select entity written
                # with a user-given value. Without these a "the pump never
                # boosts" export shows a perfectly-wired-looking contact and
                # no reason — which is exactly what this block exists to stop.
                "relay1_on_value": data.get("heat_pump_relay1_on_value"),
                "relay1_off_value": data.get("heat_pump_relay1_off_value"),
                "relay2_on_value": data.get("heat_pump_relay2_on_value"),
                "relay2_off_value": data.get("heat_pump_relay2_off_value"),
                "sg_ready_service": data.get("heat_pump_sg_ready_service"),
            },
            "live": {
                "relay1_state": data.get("heat_pump_relay1_state"),
                "relay2_state": data.get("heat_pump_relay2_state"),
                "climate_state": data.get("heat_pump_climate_state"),
                # (#421) the branch each write actually took — present in
                # coordinator.data all along and omitted from this block.
                "relay_path": data.get("heat_pump_relay_path"),
                "activation_path": data.get("heat_pump_activation_path"),
                "deactivation_path": data.get("heat_pump_deactivation_path"),
            },
        },
        "forecast": {
            "today_kwh": data.get("forecast_today_kwh"),
            "tomorrow_kwh": data.get("forecast_tomorrow_kwh"),
            "source": data.get("forecast_source"),
            "available": data.get("forecast_available"),
            # (#1068) the rest of the day as measured so far: the factor the
            # plan's day reads when the intraday flag is on, and its floor
            "remaining_today_kwh": data.get("forecast_remaining_today_kwh"),
            "dampening_factor": data.get("forecast_dampening_factor"),
            "dampening_path": data.get("forecast_dampening_path"),
            "corrected_factor": data.get("forecast_corrected_factor"),
            "corrected_floor": data.get("forecast_corrected_floor"),
            "intraday_forecast": bool((getattr(coordinator, "config", None) or {})
                                      .get("intraday_forecast", False)),
            # (#1569) the ledger behind "N of 7 days", day by day
            "ledger": _forecast_ledger_view(coordinator),
        },
        # (#1088) grid CO2 intensity for the CO2 books: where it comes from
        # (configured / detected / none — never the id), the value, whether
        # the fixed 0.128 kg/kWh is in force, whether a forecast exists, and
        # whether the live value counts (soak flag)
        "grid_co2": {
            **(getattr(coordinator, "_grid_co2_status", None) or {"source": "none"}),
            "configured": bool((getattr(coordinator, "config", None) or {})
                               .get("grid_co2_entity")),
            "co2_live_intensity": bool((getattr(coordinator, "config", None) or {})
                                       .get("co2_live_intensity", False)),
        },
        # (#1082) outdoor temperature: where it comes from (configured /
        # detected / weather / none — never the id), the value, how many
        # outdoor sensors the crawler found, and what the home-load forecast
        # learned from it (slope in W per degree) and whether plans use it
        "outdoor_temperature": {
            **(getattr(coordinator, "_outdoor_temp_status", None) or {"source": "none"}),
            "configured": bool((getattr(coordinator, "config", None) or {})
                               .get("outdoor_temperature_entity")),
            "forecast_rows": len(getattr(coordinator, "_temp_forecast", None) or []),
            **{k: v for k, v in ((getattr(getattr(coordinator, "_predictor", None),
                                          "get_diagnostics", lambda: {})() or {}).items())
               if k.startswith("temperature_")},
        },
        # (#1083) the last 7 day tags the replay tool selects on — dates
        # and tags only, no entity ids
        "day_tags": {
            "enabled": bool((getattr(coordinator, "config", None) or {})
                            .get("day_tags", False)),
            "last_7": [
                {"date": t.get("date"), "tags": t.get("tags"),
                 "gap_why": t.get("gap_why")}
                for t in ((getattr(getattr(coordinator, "_storage", None),
                                   "get_day_tags", lambda: [])() or [])[-7:])
                if isinstance(t, dict)
            ],
        },
        # (#1021) the grid operator's relay: whether one is set (never its
        # id), what it says now, the limit, since when, which loads it holds
        "shed_signal": {
            "configured": bool(data.get("shed_signal_entity")),
            "state": data.get("shed_signal_state"),
            "active": data.get("shed_signal_active"),
            "cap_kw": data.get("shed_signal_cap_kw"),
            "since": data.get("shed_signal_since"),
            "locked_devices": data.get("shed_signal_locked"),
        },
        "tariff": {
            "import_rate": data.get("tariff_current_import_rate"),
            "export_rate": data.get("tariff_current_export_rate"),
            "price_level": data.get("tariff_price_level"),
            "provider": data.get("tariff_provider"),
        },
        "recent_logs": recent_logs,
        # (#820) other integrations' warnings that name an entity SEM writes
        # to — a refused write is logged there, never by SEM
        "foreign_logs": _foreign_logs(hass),
    }
    # (#1442) One scrubber over the whole file — config, options and the log
    # lines alike. The ids the config section hides are hidden in the logs
    # too, and addresses, hosts, emails and tokens go wherever they sit.
    own_ids = collect_values(
        {"data": dict(entry.data), "options": dict(entry.options)},
        REDACT_CONFIG_KEYS)
    # The detection block carries the entity ids a replay needs to rebuild
    # the install (``diag_to_capture``), so the stand-in for the user's own
    # ids is applied to the log lines only, where nothing replays them.
    log_maps = own_id_maps(own_ids)
    for key in ("recent_logs", "foreign_logs"):
        payload[key] = [scrub_text(line, _maps=log_maps)
                        for line in payload[key]]
    return cast("dict[str, Any]", scrub_payload(payload))

def pv_strings_diagnostics(reader: Any) -> dict[str, Any]:
    """(#379) The discovered PV string sources, split by kind.

    ``SensorReader._pv_strings`` holds both kinds in one dict: a direct power
    sensor as a string, a voltage + current pair as a tuple. The diagnostics
    read a ``_pv_vi_pairs`` field that never existed (only a test fake had
    it), so the pairs always showed empty (a ruflo review, 03.12.2026).
    When a user reports "PV2 is empty in the dashboard", this tells whether
    discovery found nothing, found one entry, or found both."""
    direct: dict[str, Any] = {}
    pairs: dict[str, Any] = {}
    for slot, source in (getattr(reader, "_pv_strings", None) or {}).items():
        if isinstance(source, (tuple, list)):
            pairs[slot] = list(source)
        else:
            direct[slot] = source
    return {"discovered_direct": direct, "discovered_vi_pairs": pairs}
