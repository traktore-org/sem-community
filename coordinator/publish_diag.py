"""Diagnostics-summary assembly for the System tab (#625 phase 3).

Extracted from the coordinator's update cycle: pure READ-ONLY assembly of
the ``diag_*`` / ``layer_mismatch`` keys published on ``coordinator.data``.
Nothing here actuates or mutates — it summarises state the cycle already
computed, so it is unit-testable with a mocked coordinator.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .home_battery_size import saved_home_size

_LOGGER = logging.getLogger(__name__)


def format_battery_sign_diag(inverted: dict[str, Any], detected: dict[str, Any]) -> str:
    """Serialise the per-bid battery-sign state to a SCALAR string for the
    ``diag_battery_sign`` sensor (#588 M-2).

    HA sensor state must be a scalar — a raw dict is an invalid state and
    renders as ``[object Object]`` in the config card. Mirrors the plain-string
    ``diag_grid_sign``. Single battery → bare value; multi-battery →
    ``"b1: negated, b2: normal (learning)"``.
    """
    if not inverted:
        return "learning"

    def _fmt(bid: str) -> str:
        return ("negated" if inverted.get(bid) else "normal") + (
            "" if detected.get(bid) else " (learning)"
        )

    if len(inverted) == 1:
        return _fmt(next(iter(inverted)))
    return ", ".join(f"{bid}: {_fmt(bid)}" for bid in sorted(inverted))


def build_diagnostics(coord: Any) -> Dict[str, Any]:
    """The System-tab diagnostics summary (#625, extracted).

    Reads (never writes) the coordinator's cycle state:
    grid mode/sign (#461), battery sign (#588), the layered-trace health
    signal (#590), charger count/control method, ED config summary (#250).
    """
    out: Dict[str, Any] = {}
    reader = coord._sensor_reader
    out["diag_version"] = coord._get_version()

    _disc = getattr(reader, "_split_grid_discovery", None) or {}
    # (#1224) half a saved pair the reader set aside is not the grid's mode
    _read = getattr(reader, "_grid_source_key", None)
    _aside = isinstance(_read, str) and not _read.startswith("manual:")
    if (coord.config.get("grid_import_power_entity")
            or coord.config.get("grid_export_power_entity")) and not _aside:
        out["diag_grid_mode"] = "manual"
        # #461 follow-up: observe-only audit verdict — True when the manual
        # import/export assignment has contradicted the Energy Dashboard
        # counters for 5+ cycles (swapped fields).
        out["diag_grid_manual_mismatch"] = bool(
            getattr(reader, "_manual_grid_mismatch", False)
        )
    elif _disc.get("import"):
        # (#947) Four tiers, not two. A DECLARED pick is the strongest — the
        # integration's own vocabulary plus device affinity — and reporting it
        # as "lowconf" beside an unproven name guess is exactly the collapse
        # of three states into two this issue is about.
        _conf = _disc.get("confidence")
        out["diag_grid_mode"] = {
            "declared": "split-declared",
            "same-device": "split",
            "declared-elsewhere": "split-declared-unverified",
        }.get(_conf, "split-lowconf")  # type: ignore[arg-type]  # a None key gives the default
    else:
        out["diag_grid_mode"] = "combined"
    # (#1215) what the learned lock does to this read: none on a pair.
    # (#1578) The read's own decision, so the user's flip and the option
    # count too: the Grid sign row said "Normal" under a flip. Only a real
    # True says negated (a test double answers anything).
    try:
        _grid_negates = getattr(reader.grid_sign_decision(), "negate", False) is True
    except Exception:  # noqa: BLE001 — a diagnostics row never costs a cycle
        _grid_negates = False
    out["diag_grid_sign"] = "negated" if _grid_negates else "normal"

    # #588 — battery sign summary per bid (mirrors diag_grid_sign).
    # (#1215) …and a one-battery pair takes no lock: its sign is known, as
    # for the grid
    _bat_inverted = dict(getattr(reader, "_battery_sign_inverted", {}))
    _bat_detected = dict(getattr(reader, "_battery_sign_detected", {}))
    _fleet = getattr(reader, "_FLEET_BID", "__fleet__")
    # (#1210) …and only the locks the last read applied: the one-battery
    # lock while it reads one battery, each combined battery's while it reads
    # each. Any other saved lock stays saved but does nothing.
    _applied = getattr(reader, "_battery_read_locks", None)
    if isinstance(_applied, frozenset):
        for _locks in (_bat_inverted, _bat_detected):
            for _bid in [b for b in _locks if b not in _applied]:
                del _locks[_bid]
    if getattr(reader, "_battery_read_is_pair", False) is True:
        _bat_inverted[_fleet] = False
        _bat_detected[_fleet] = True
    # (#1578) …and the user's flip on top, where the last read applied it.
    # The Battery sign row said "Normal" while "flip sign" turned every
    # reading over, so the user could not see that it was on.
    # The flip is the user's word, not something still being learned.
    _flips = getattr(reader, "_battery_read_flips", None)
    if isinstance(_flips, frozenset):
        for _bid in _flips:
            _bat_inverted[_bid] = not _bat_inverted.get(_bid, False)
            _bat_detected[_bid] = True
    out["diag_battery_sign"] = format_battery_sign_diag(
        _bat_inverted, _bat_detected)

    # #590 — the layered-trace health signal, surfaced as ONE queryable
    # binary sensor (binary_sensor.sem_layer_mismatch). ON when a control OR
    # perception layer-boundary fault has PERSISTED; the ``perception:<signal>``
    # subsystem tag names a sign contradiction.
    _health = coord.trace_health()
    out["layer_mismatch"] = not bool(_health.get("ok", True))
    out["layer_mismatch_subsystem"] = _health.get("subsystem")
    out["layer_mismatch_cycles"] = int(_health.get("cycles", 0) or 0)

    out["diag_charger_count"] = len(coord._ev_devices)
    out["diag_charger_control"] = "number" if any(
        getattr(d, "current_entity_id", None) for d in coord._ev_devices.values()
    ) else "service" if coord._ev_devices else "none"
    # (#1518) the saved size in force; the sensor's ``source`` attribute
    # says when it is Home Assistant's
    out["diag_battery_capacity"] = saved_home_size(coord.config, 0)
    out["diag_update_interval"] = coord.update_interval.total_seconds()
    out["diag_observer_mode"] = coord._observer_mode
    # (#814) detection evidence — built at setup / late discovery, published
    # every cycle so diagnostics and the Config tab read one truth.
    out["detection_report"] = getattr(coord, "_detection_report", None)

    # Read-only per-phase guard diagnostics for grid-only and hybrid topologies.
    # Keep the output keys literal: the repository's sensor contract test scans
    # coordinator/features source for concrete producers rather than evaluating
    # dynamically constructed f-strings.
    # Per-phase current + margin only. Per-phase "safe" is margin > 0 by
    # definition, and the actionable state lives on the guard-level scalars
    # (diag_phase_guard_safe / diag_phase_guard_stop_reason) — publishing six
    # more keys would create coordinator.data entries with no matching
    # SensorEntityDescription in sensor.py.
    phase_guard_sensor_keys = {
        "grid": {
            "l1": ("diag_grid_l1_current_a", "diag_grid_l1_margin_a"),
            "l2": ("diag_grid_l2_current_a", "diag_grid_l2_margin_a"),
            "l3": ("diag_grid_l3_current_a", "diag_grid_l3_margin_a"),
        },
        "inverter": {
            "l1": ("diag_inverter_l1_current_a", "diag_inverter_l1_margin_a"),
            "l2": ("diag_inverter_l2_current_a", "diag_inverter_l2_margin_a"),
            "l3": ("diag_inverter_l3_current_a", "diag_inverter_l3_margin_a"),
        },
    }
    # The evaluator never calls HA services or charger APIs. Publish both the
    # structured snapshot and scalar fields for coordinator and entity users.
    if coord.config.get("phase_guard_enabled", False):
        # The active write gate evaluates once before EV actuation and caches
        # that exact runtime snapshot.  Reuse it so diagnostics cannot disagree
        # with the decision that reached the charger.  Direct unit callers that
        # have not run a coordinator cycle retain the read-only evaluator.
        guard = getattr(coord, "_phase_guard_snapshot", None)
        if not isinstance(guard, dict):
            from .dual_phase_guard import evaluate_dual_phase_guard
            guard = evaluate_dual_phase_guard(coord.hass.states, coord.config)
        out["diag_phase_guard"] = guard
        out["diag_phase_guard_mode"] = guard["mode"]
        out["diag_phase_guard_safe"] = guard["safe"]
        out["diag_phase_guard_data_fresh"] = guard["data_fresh"]
        out["diag_phase_guard_stop_reason"] = guard["stop_reason"] or "none"
        for lane, phases in phase_guard_sensor_keys.items():
            lane_data = guard.get(lane, {})
            if not isinstance(lane_data, dict):
                continue
            for phase, (current_key, margin_key) in phases.items():
                phase_data = lane_data.get(phase)
                if phase_data is None:
                    continue
                out[current_key] = phase_data["current_a"]
                out[margin_key] = phase_data["margin_a"]

    out["diag_sensors_unavailable"] = sum(
        1 for _ in reader._sensor_unavailable
    )

    # (#818, published 30.08) Whether THIS cycle could be steered on, and
    # which inputs went dark. The flag already gated every write — a degraded
    # cycle holds the committed command instead of steering on the reader's
    # 0.0 fallback — but it was computed, threaded and consumed without ever
    # being published, so an owner of a flaky feed could only discover SEM was
    # protecting them by catching a reason string inside a 60-second window.
    # On the install that prompted this, solar went unavailable 28 times in
    # half an hour and the charge held through every one.
    try:
        _dark = getattr(reader, "_input_dark", {}) or {}
        out["diag_inputs_dark"] = sorted(k for k, v in _dark.items() if v)
        out["diag_inputs_degraded"] = bool(out["diag_inputs_dark"])
    except Exception:  # noqa: BLE001 — diagnostics never break a cycle
        out["diag_inputs_dark"] = []
        out["diag_inputs_degraded"] = False
    out["diag_health_violations"] = coord._health_check.total_violations

    # Energy Dashboard config summary — surfaces whether power AND energy are
    # configured per source, and where power came from (#250 self-diagnosis).
    out["diag_ed_config"] = coord._build_ed_config_summary()
    return out
