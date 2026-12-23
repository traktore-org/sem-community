"""EV taper detection, virtual SOC estimation, and battery health tracking.

Detects the characteristic power staircase when an EV's BMS reduces
charging current as the battery approaches full (CC-CV transition).
Discriminates BMS-initiated power reductions from SEM setpoint changes
by tracking the charger's commanded current separately.

Real-world example (KEBA P30 + VW):
    13:46  6290W → 5580W → 4970W → 4340W → 3740W → 3120W → 2550W → 1960W → 0W
    Each step ~600W, 1-3 min hold, total taper ~17 min.

Virtual SOC estimation:
    Tracks cumulative energy between full-charge detections to estimate
    the car's state of charge without needing a vehicle API.

Battery health:
    Compares energy accepted during full-cycle charges against the
    configured capacity over months.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from ..consts.core import DEFAULT_MAX_CHARGING_CURRENT
from .level_memory import PlugFacts, SavedLevel, judge
from .types import EVTaperData

if TYPE_CHECKING:
    # Annotation-only (#786) — the module never touches hass at import time.
    from homeassistant.core import HomeAssistant
from .units import power_unit_scale
from .units import finite_float

_LOGGER = logging.getLogger(__name__)


def _sem_said_no_taper(records: list[dict[str, Any]] | None, start: Any, end: Any) -> bool:
    """(#1470) SEM's own session record for a plug-in that covers this charge
    says the live detector saw NO taper (``taper_detected: false``) — so the
    stop was not the car being full (often SEM's own "target reached"). The
    restart scan may not overrule what SEM watched live."""
    from datetime import datetime
    for rec in records or []:
        try:
            if rec.get("taper_detected") is not False:
                continue
            r0 = datetime.fromisoformat(str(rec["timestamp"]))
            r1 = datetime.fromisoformat(str(rec["end"]))
            if r0 <= end and start <= r1:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def _now_iso() -> str:
    """HA's clock, as the rest of the coordinator uses it (#1011). Imported
    lazily: the module never touches hass at import time (#786)."""
    try:
        from homeassistant.util import dt as dt_util
        return dt_util.now().isoformat()
    except Exception:  # noqa: BLE001 — a detector unit test without HA
        return datetime.now().astimezone().isoformat()

# Buffer and detection constants
BUFFER_SIZE = 120          # 120 samples × 10s = 20 minutes
MIN_SAMPLES = 12           # At least 2 min of BMS-only data for regression
SETTLING_CYCLES = 3        # Ignore 3 cycles (30s) after SEM setpoint change
TAPER_SLOPE_THRESHOLD = -5.0   # W/min — steeper than this = declining
FULL_POWER_THRESHOLD = 50      # W — below this after declining = car full
SESSION_PEAK_MIN = 500         # W — minimum peak to consider a real session
FULL_SESSION_ENERGY_MIN_KWH = 1.0  # #438 — upper bound of the session-energy
                                    # floor below which taper-to-full cannot
                                    # fire. We chose 1.0 over the 2.0 suggested
                                    # in the original test prose: 2.0 blocks
                                    # legitimate full-anchors on small-battery
                                    # cars (24 kWh LEAF arriving at 95 % only
                                    # needs ~1.2 kWh to top up). The PROD bug
                                    # was 0.19 kWh — well under 1.0 — so the
                                    # safety margin is comfortable. Used as a
                                    # CAP; the per-vehicle effective floor is
                                    # ``min(constant, capacity_kwh * 0.025)``
                                    # — see ``_session_energy_floor_kwh``.
FULL_SESSION_ENERGY_FRAC_OF_CAPACITY = 0.025  # 2.5 % of pack capacity. Below
                                              # this any "taper to zero" is
                                              # noise, not a completed charge.
TAPER_RATIO_NEARLY_FULL = 50   # % — below this = nearly full
TAPER_RATIO_DETECTED = 70     # % — below this + declining = taper confirmed
CHARGE_EFFICIENCY = 0.92       # #708 — AC-side delivered → DC-pack fraction.
                               # Default for the booked deficit (overridable via
                               # ``ev_charger_efficiency``) AND the fixed value
                               # for the stop ceiling (not overridable).
                               #
                               # #735 — why the ceiling refuses the override.
                               # It feeds ``max(sensor, ceiling)``, so a LOWER
                               # efficiency means a lower ceiling, more remaining
                               # need, and a LONGER charge. The two errors are not
                               # the same size: stopping early is recovered by the
                               # next sensor reading (need goes positive, charging
                               # resumes), while stopping late has already put the
                               # energy in the pack — that is the #708 report, a
                               # 30-min-stale reading at 11.5 kW running a 60 %
                               # target to 67 %. So the ceiling sits at the
                               # optimistic end of the realistic 0.85–0.95 band
                               # and stays there: dialling it down would ship the
                               # unrecoverable direction as a setting.
                               # Hard-coded by decision — no config knob.
MAX_ETA_MINUTES = 60           # Cap completion estimate
MAX_HEALTH_SAMPLES = 20        # Bounded battery health sample buffer

PLUGIN_EVIDENCE_MAX_AGE_S = 1800  # #1470 — a restart this short keeps the plug-in's own "full"/"declined"
ANCHOR_REFUTED_KWH = 0.1       # #774 — how far past its own estimate the pack
                               # may be filled before the reference is called
                               # stale. Same 0.1 kWh the detector already treats
                               # as "still at 100 %", read from the other side:
                               # below it is rounding and cell balancing, above
                               # it the car demonstrably had room we didn't know
                               # about.

CHARGE_EFFICIENCY_MIN = 0.5    # #735 — the accepted band for the override.
CHARGE_EFFICIENCY_MAX = 1.0    # The options dialog offers 50–100 %; anything
                               # outside is a typo, not a rough install.


def resolve_charge_efficiency(raw: Any) -> float:
    """Validate an ``ev_charger_efficiency`` value, or fall back to the default.

    Module-level on purpose: the config flow needs the same answer the
    detector will act on (#735). It converts the dialog's whole-percent
    figure into this fraction and renders the stored value back, so if it
    validated separately the two could disagree about which settings are
    real — a user's 45 % accepted by the form and silently ignored by the
    booking. One band, one bool rule, one caller-visible default.

    Anything outside the band means somebody typed a percentage, a sign, or
    a word: 3.0 would claim the pack absorbed three times what the meter
    measured, and 0.001 would stall the estimate near its starting value for
    a whole session while looking like it worked. The floor is 0.5 rather
    than a bare ``> 0`` because no EV onboard charger throws away half its
    input.

    ``bool`` is rejected before the float conversion — the values can arrive
    from ``.storage/core.config_entries``, which is JSON, so a hand-edited
    ``true`` becomes Python ``True`` and ``float(True)`` is a perfectly
    valid-looking 1.0.
    """
    if raw is None or isinstance(raw, bool):
        return CHARGE_EFFICIENCY
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return CHARGE_EFFICIENCY
    # NaN fails both comparisons, so this also screens it out.
    if not CHARGE_EFFICIENCY_MIN <= value <= CHARGE_EFFICIENCY_MAX:
        return CHARGE_EFFICIENCY
    return value


@dataclass
class PowerSample:
    """Single power reading with context for BMS/SEM discrimination."""
    timestamp: float         # monotonic seconds
    ev_power: float          # Measured EV power (W)
    current_setpoint: float  # SEM's commanded current (A)
    sem_changed: bool        # True if SEM changed setpoint recently


class EVTaperDetector:
    """Detects EV BMS taper and tracks virtual SOC.

    Called every coordinator cycle (~10s). Maintains a 20-minute power
    history buffer and detects when the car's BMS reduces charging power
    independently of SEM's setpoint changes.

    Attributes:
        estimated_soc: Current virtual SOC estimate (0-100%).
        last_full_timestamp: ISO timestamp of last detected full charge.
        energy_since_full: kWh consumed since last detected full charge.
        full_detected: True when a full charge was detected this session.
    """

    def __init__(self, config: Dict[str, Any], charger_id: Optional[str] = None) -> None:
        self._config = config
        # (#1127) The charger whose car this detector tracks. None is the
        # primary (ev_chargers[0]) — the default detector and a bare install.
        self._charger_id = charger_id
        self._buffer: deque[Any] = deque(maxlen=BUFFER_SIZE)

        # Session state
        self._session_peak_w: float = 0.0
        self._declining_phase: bool = False
        self._full_detected: bool = False
        self._last_setpoint: float = 0.0
        self._settling_counter: int = 0
        # #708 — has SEM offered current at any point this session? Gates
        # the taper-to-full anchor: see the withdrawal note in ``update``.
        self._sem_has_offered: bool = False
        # #438 — current-session energy accumulator, integrated from
        # the per-call (power, timestamp) tuples. The taper-to-full
        # gate requires this to exceed FULL_SESSION_ENERGY_MIN_KWH
        # before anchoring full — a tiny oscillation session can
        # satisfy the power-pattern check but cannot physically have
        # filled the battery. Reset by ``reset_session()`` on disconnect.
        self._current_session_energy_kwh: float = 0.0
        self._last_energy_timestamp: Optional[datetime] = None
        self._last_energy_power_w: float = 0.0

        # Persistent state (restored from storage)
        self._last_full_timestamp: Optional[str] = None
        self._energy_since_full: float = 0.0
        self._estimated_soc: float = 0.0
        self._battery_health_samples: List[Dict[str, Any]] = []
        self._battery_health_pct: float = 0.0
        # SOC anchor: set True after first reliable SOC reference point
        # (taper detection, car API calibration, or first session bootstrap)
        self._soc_anchored: bool = False
        # (#1011) WHICH reference set the estimate, and WHEN — so the sensor
        # can say "taper, 16:57" instead of a bare number and a wrong anchor
        # is visible on the card. Kinds: "sensor" (a vehicle SOC reading),
        # "taper" (a completed charge), "session" (energy delivered:
        # bootstrap or self-heal). Persisted with the estimate they explain.
        self._anchor_kind: Optional[str] = None
        self._anchor_at: Optional[str] = None
        # (#1011) A start the car did not take. Its own fact, never an
        # anchor: a stall says "declined", only a taper or a sensor says
        # "full" (#983). First and latest instant of this plug-in.
        self._start_declined_at: Optional[str] = None
        self._start_declined_last_at: Optional[str] = None
        # #774 — energy delivered in excess of the deficit the anchor claimed
        # was left. Session-scoped and NOT persisted: it is evidence about the
        # reference currently held, and a restart drops both together.
        self._energy_over_anchor_kwh: float = 0.0

        # SOC calibration: track real SOC for syncing virtual SOC
        self._last_real_soc: Optional[float] = None
        # Session SOC tracking for partial-charge health estimates
        self._session_start_soc: Optional[float] = None
        # #708 — energy-accounted SOC anchor: the last sensor VALUE and the
        # session-energy reading at the moment that value arrived. Between
        # sensor updates the pack can only be FULLER than the anchor by what
        # we measurably delivered — that bound is the overshoot guard for
        # slow/polled SOC sensors (OnStar: 30-min poll ⇒ 7 % overshoot at
        # 11.5 kW). Session-scoped: cleared on disconnect. (#1509) Saved with
        # what tells the plug-in apart; after a restart it counts again only
        # when the plug-in is the same one (``level_memory.judge``).
        self._soc_anchor_value: Optional[float] = None
        self._soc_anchor_session_kwh: Optional[float] = None
        # (#1509) The saved level, until it is known whose plug-in this is.
        self._saved_level: Optional[SavedLevel] = None
        # (#1509) The anchor above came from the store and no sensor has
        # spoken since: it is the measured ceiling's reference and nothing
        # else — no reading, no "full", no way into the virtual estimate.
        self._level_remembered: bool = False
        # (#1509) this cycle's facts on the plug-in, saved with the level
        self._plug_facts: Optional[PlugFacts] = None
        # (#1509) The plug's last real answer, and whether the store on disk
        # tells of a plug-in that is over (``level_write_due``).
        self._plug_answer: Optional[bool] = None
        self.level_write_due: bool = False
        # #708 — session latch: the estimate (not the sensor) ended a charge.
        # Read by the notification layer; cleared on resume or disconnect.
        # (#939) It holds WHICH bound ("min"/"max") the estimate stopped at,
        # not just that it did: the announcement evaluates both bounds, and a
        # bare flag set on one was released by the other on the next cycle —
        # see ``ev_soc_need.estimate_stop_step``.
        self._estimate_stop_bound: Optional[str] = None
        # Hardware counter tracking for drift-free energy accounting
        self._hw_total_at_full: Optional[float] = None  # Charger total kWh when SOC was 100%
        self._hw_total_last: Optional[float] = None  # Last known charger total kWh

    def car_setting(self, key: str, default: Any) -> Any:
        """(#1127) This car's own setting: its charger's entry, else the flat key.

        Battery size and targets are set per charger (one car per charger).
        The flat key holds the setup value or the primary's copy, so every
        detector that read it gave each car the first car's pack. Looked up
        on every call: a card write puts fresh dicts into ``ev_chargers``.
        A null value counts as unset at both levels. An entry without an id
        is matched by its place, as setup names it (``ev_charger_<idx>``).
        """
        chargers = self._config.get("ev_chargers") or []
        if self._charger_id is None:
            own = chargers[0] if chargers else None
        else:
            own = next((c for i, c in enumerate(chargers) if isinstance(c, dict)
                        and (c.get("id") or f"ev_charger_{i}") == self._charger_id),
                       None)
        if isinstance(own, dict) and own.get(key) is not None:
            return own[key]
        value = self._config.get(key)
        return default if value is None else value

    @property
    def capacity_kwh(self) -> float:
        """(#1127) This car's battery size in kWh."""
        return float(self.car_setting("ev_battery_capacity_kwh", 40))

    def _session_energy_floor_kwh(self) -> float:
        """Per-vehicle effective floor for the taper-to-full gate (#438).

        Returns ``min(FULL_SESSION_ENERGY_MIN_KWH, capacity * 0.025)``.
        The 1.0 kWh cap protects against handshake-floor oscillations
        (the PROD bug was 0.19 kWh). The 2.5 %-of-capacity scaling
        prevents false-negatives on small-battery cars: a 24 kWh LEAF
        arriving at 99 % only needs ~0.24 kWh to complete and would
        otherwise be locked out of the full-anchor by a fixed 1.0 kWh
        floor. For 40 kWh+ packs the cap binds; for smaller packs
        the proportional term binds.

        Returns:
            Minimum session-delivered energy (kWh) required before
            ``_full_detected`` can be anchored from a taper pattern.
        """
        capacity = self.capacity_kwh
        proportional = capacity * FULL_SESSION_ENERGY_FRAC_OF_CAPACITY
        return min(FULL_SESSION_ENERGY_MIN_KWH, proportional)

    # ------------------------------------------------------------------
    # Public API — called each coordinator cycle
    # ------------------------------------------------------------------

    def diagnostics_view(self) -> dict[str, Any]:
        """(#708) The stop-decision internals for the diagnostics download.

        Every report of the taper family needed someone reading the source
        to guess what should have happened — the give-up machinery lives in
        charge_stability, but the latch, the peak and the anchor live here.
        """
        return {
            "declining_phase": bool(self._declining_phase),
            "session_peak_w": float(self._session_peak_w),
            "soc_anchored": bool(self._soc_anchored),
            "soc_anchor_value": self._soc_anchor_value,
            "soc_anchor_session_kwh": self._soc_anchor_session_kwh,
            "level_remembered": self._level_remembered,          # (#1509)
            "saved_level_waiting": self._saved_level is not None,
            "last_full_at": self._last_full_timestamp,
            "estimated_soc": self._estimated_soc,
            "energy_since_full_kwh": round(
                float(self._energy_since_full or 0.0), 3),
        }

    def update(
        self,
        ev_power: float,
        current_setpoint: float,
        ev_connected: bool,
        timestamp: datetime,
        charger_offering: Optional[bool] = None,
    ) -> EVTaperData:
        """Record a power sample and analyze for taper.

        ``charger_offering`` (#1381): the CHARGER's own word on whether it is
        offering current — False when its enable switch reads off or its own
        current limit reads 0, None when SEM cannot tell. A stop the charger
        made (another controller, an app, a guard) is not the car ending its
        charge, and #708's withdrawal term cannot see it when SEM never
        offered (observer mode, an uncontrolled box).

        Args:
            ev_power: Current measured EV charging power (W).
            current_setpoint: SEM's commanded charging current (A).
            ev_connected: Whether the EV is plugged in.
            timestamp: Current datetime.

        Returns:
            EVTaperData with current taper analysis.
        """
        if not ev_connected:
            return EVTaperData()

        # #438 — integrate current-session energy from per-call dt
        # using the wall-clock timestamp the caller provides.
        # Trapezoidal: (prev_power + curr_power) / 2 × dt_hours.
        if self._last_energy_timestamp is not None:
            dt_s = (timestamp - self._last_energy_timestamp).total_seconds()
            if 0 < dt_s < 600:  # ignore stale gaps / restart jumps > 10 min
                avg_w = (self._last_energy_power_w + ev_power) / 2.0
                self._current_session_energy_kwh += avg_w * dt_s / 3_600_000.0
        self._last_energy_timestamp = timestamp
        self._last_energy_power_w = ev_power

        mono = time.monotonic()

        # Detect SEM setpoint changes
        prev_setpoint = self._last_setpoint
        sem_changed = False
        if abs(current_setpoint - self._last_setpoint) > 0.5:
            sem_changed = True
            self._settling_counter = SETTLING_CYCLES
        elif self._settling_counter > 0:
            sem_changed = True
            self._settling_counter -= 1
        self._last_setpoint = current_setpoint

        # #708 — SEM's own hand on the charge. Every stop path in
        # devices/base.py (deactivate, the session stop, the quota-hold
        # branch) zeroes ``_current_setpoint``, so a withdrawal is visible
        # right here. Once SEM has taken back an offer it made, the 0 W
        # that follows is SEM's doing and carries no information about the
        # pack — a car finishing and a charger SEM switched off read
        # identically at the meter.
        #
        # ABSENCE of an offer is not WITHDRAWAL of one. Observer mode
        # zeroes every setpoint (_zero_charger_setpoints) and an
        # uncontrolled box never had one; there SEM withdrew nothing, the
        # taper is the only evidence available, and it must still count.
        # That is why the term is a transition, not ``setpoint > 0``.
        if current_setpoint > 0:
            self._sem_has_offered = True
        sem_withdrew_offer = self._sem_has_offered and current_setpoint <= 0
        # (#1381) ...and a stop the charger itself reports. The decline that
        # led up to it belongs to whoever stepped the charger down, not to
        # the battery, so it is dropped: a later pause must earn its own.
        charger_stopped = charger_offering is False
        if charger_stopped:
            self._declining_phase = False
            self._full_confirm_count = 0
            # the samples of that decline would re-latch it in ``_analyze``
            self._buffer.clear()

        # (#939) ...and a fresh offer is a fresh charge. Withdrawal only
        # PAUSES the full-confirm: the decline latched before it, and the
        # samples that latched it, sat there untouched — so when SEM offered
        # again, the car's silence was scored against a decline that belonged
        # to the charge before. Live (Victron EVCS + Tesla): the box wound
        # down with the sun under a withdrawn offer, SEM re-offered 6 A when
        # the night window opened, the car did not answer for 70 minutes, and
        # 30 s after the offer the pack was "complete" at 71 %. The latch is
        # re-earned by the new charge's own samples; a car that never answers
        # never shows a decline, so it is never called full — the honest
        # reading (#774: drop the reference, don't invent one). Absence of an
        # offer is untouched: observer mode never crosses this edge.
        if current_setpoint > 0 and prev_setpoint <= 0:
            self._declining_phase = False
            self._full_confirm_count = 0
            self._buffer.clear()

        # Track session peak (only from sustained readings > threshold)
        if ev_power > self._session_peak_w and ev_power > SESSION_PEAK_MIN:
            self._session_peak_w = ev_power

        # #708 — the decline belongs to the charge that produced it.
        # ``_analyze`` latches ``_declining_phase`` on the first declining
        # five-minute window and nothing short of ``reset_session`` clears
        # it, so a car that dips and then comes back to full tilt is still
        # remembered as tapering — and the next pause it takes reads as
        # the end of the charge.
        #
        # The threshold is TAPER_RATIO_DETECTED read backwards: below 70 %
        # of session peak *plus* a declining trend is what confirms a
        # taper, so at or above 70 % the charge is by definition not in
        # one. A genuine taper passing back down through that band clears
        # the latch here and is re-latched by ``_analyze`` at the end of
        # this same cycle, while the trend is still declining.
        if (self._declining_phase
                and self._session_peak_w > 0
                and ev_power >= self._session_peak_w
                * TAPER_RATIO_DETECTED / 100.0):
            self._declining_phase = False

        # Append sample
        self._buffer.append(PowerSample(
            timestamp=mono,
            ev_power=ev_power,
            current_setpoint=current_setpoint,
            sem_changed=sem_changed,
        ))

        # Check for full charge (0W after declining from a real charging session)
        # Require peak > 3000W and 3 consecutive low-power samples (~30s)
        # to avoid false triggers from brief BMS power dips — and (#708)
        # that SEM has not just withdrawn the offer that was feeding it.
        if (self._declining_phase
                and ev_power < FULL_POWER_THRESHOLD
                and self._session_peak_w > 3000
                and not sem_withdrew_offer
                and not charger_stopped):
            self._full_confirm_count = getattr(self, '_full_confirm_count', 0) + 1
        else:
            self._full_confirm_count = 0

        # #438 / ADR 0010 — session-energy floor. A tiny session
        # (e.g. ~0.2 kWh of oscillation at a sub-handshake offer)
        # satisfies the "peak > 3 kW + 3 low samples" pattern but
        # cannot physically have filled the battery. Gate the full
        # anchor on a sane minimum session energy delivered — scaled
        # per-vehicle so small-battery cars at very high SOC don't
        # get false-negatives.
        if self._full_confirm_count >= 3 and not self._full_detected:
            floor_kwh = self._session_energy_floor_kwh()
            if self._current_session_energy_kwh >= floor_kwh:
                self._full_detected = True
                self._last_full_timestamp = timestamp.isoformat()
                self._energy_since_full = 0.0
                self._estimated_soc = 100.0
                self._soc_anchored = True
                self._anchor_kind = "taper"                       # (#1011)
                self._anchor_at = timestamp.isoformat()
                self._energy_over_anchor_kwh = 0.0  # fresh reference (#774)
                # Snapshot hardware counter at full for drift-free tracking
                if self._hw_total_last is not None:
                    self._hw_total_at_full = self._hw_total_last
                _LOGGER.info(
                    # (#708) report the OBSERVATION — "anchored at 100%"
                    # asserted something SEM cannot know.
                    "EV charge complete at %s (peak=%.0fW, session=%.2fkWh ≥ floor=%.2fkWh, hw_total=%.1f)",
                    self._last_full_timestamp, self._session_peak_w,
                    self._current_session_energy_kwh, floor_kwh,
                    self._hw_total_at_full if self._hw_total_at_full is not None else 0,
                )
            else:
                _LOGGER.debug(
                    "EV taper-to-full pattern met but session=%.2fkWh < %.2fkWh floor "
                    "(capacity=%.0fkWh) — not anchoring full (likely a "
                    "handshake-floor oscillation, not a real end-of-charge)",
                    self._current_session_energy_kwh, floor_kwh,
                    self.capacity_kwh,
                )

        return self._analyze(ev_power)

    def apply_daily_decay(
        self,
        predicted_daily_kwh: float,
        fallback_kwh: float,
        temp_correction: float = 1.0,
    ) -> None:
        """Decay virtual SOC by predicted daily consumption.

        Called once per day at rollover when the car is NOT connected.
        Simulates driving consumption during the blind period when SEM
        can't see actual energy use. Temperature-corrected for seasonal
        variation (winter heating, summer AC).

        Args:
            predicted_daily_kwh: EWMA-predicted consumption for today's weekday.
            fallback_kwh: Config daily_ev_target, used if predictor has no data.
            temp_correction: Temperature factor (1.0=baseline, 1.5=cold winter).
        """
        decay = predicted_daily_kwh if predicted_daily_kwh > 0 else fallback_kwh
        decay *= temp_correction
        self._energy_since_full += decay

        capacity = self.capacity_kwh
        # Cap at capacity
        self._energy_since_full = min(self._energy_since_full, capacity)
        if capacity > 0:
            self._estimated_soc = max(
                0.0, 100.0 - (self._energy_since_full / capacity * 100.0)
            )

        _LOGGER.info(
            "Virtual SOC decay: -%.1f kWh (predicted=%.1f, fallback=%.1f, "
            "temp_factor=%.2f) → SOC %.1f%%",
            decay, predicted_daily_kwh, fallback_kwh,
            temp_correction, self._estimated_soc,
        )

    @staticmethod
    def temperature_correction_factor(outdoor_temp_c: float) -> float:
        """Calculate temperature correction factor for EV consumption.

        Based on peer-reviewed fleet data (Recurrent Auto, 30k+ vehicles):
        - Optimal range 10-28°C: factor 1.0
        - Below 10°C: +0.048 per °C (≈+2.4 kWh/100km per 5°C drop)
        - Above 28°C: +0.046 per °C (≈+2.3 kWh/100km per 5°C rise)

        Examples: -5°C → 1.72, 0°C → 1.48, 20°C → 1.0, 35°C → 1.32
        """
        if outdoor_temp_c < 10:
            return 1.0 + (10 - outdoor_temp_c) * 0.048
        if outdoor_temp_c > 28:
            return 1.0 + (outdoor_temp_c - 28) * 0.046
        return 1.0

    def _charge_efficiency(self) -> float:
        """AC→DC fraction used when BOOKING delivered energy (#735).

        The single resolver for ``ev_charger_efficiency``. Two sites answer
        the same question about the same session — ``update_energy`` every
        cycle and ``on_session_end``'s bootstrap — and #708 is the standing
        reminder of what happens when two halves of one calculation drift.

        NOT used by ``energy_accounted_soc``: the stop ceiling deliberately
        stays on the constant. See the CHARGE_EFFICIENCY comment for why the
        override is refused there specifically.
        """
        return resolve_charge_efficiency(self._config.get("ev_charger_efficiency"))

    def update_energy(
        self,
        ev_energy_increment_kwh: float,
        hw_total_energy_kwh: Optional[float] = None,
    ) -> None:
        """Book delivered energy against the deficit below full.

        ``_energy_since_full`` is how many kWh the pack sits BELOW full:
        ``apply_daily_decay`` adds driving consumption to it, the sensor
        calibration sets it to ``(100 − soc)/100 × capacity``, the taper/stall
        anchor zeroes it at 100 %, and every display divides it out of 100.
        Charging therefore SUBTRACTS, and this is the ONLY path that books it:
        ``on_session_end`` used to subtract the session total again at
        disconnect, which was the other half of a cancelling pair (see there).

        This path used to add the delivered kWh instead, so a live charge
        walked the estimate down by exactly what went into the pack (#708).
        It stayed hidden because a session that reaches full resets the
        deficit to zero anyway; it takes a charge that stops short AND a
        vehicle-SOC sensor that goes quiet to leave the inverted value on
        screen. 11.5 kWh into a blinded 85 kWh pack read 24 % instead of 50 %.

        The hardware total-energy counter is still tracked (the taper anchor
        ``_hw_total_at_full`` needs it) but no longer books the deficit. It
        measures energy put back IN, never how far the car was driven — that
        mismatch IS the sign error. Its per-cycle delta is not a safe
        substitute either: a counter that goes unavailable for a stretch and
        then returns re-books the whole gap the integral already covered, and
        nothing normalizes its unit, so a charger publishing Wh delivers
        ~4 Wh cycles as the bare number 4.0 — under any plausible sanity
        bound, and enough to fill the pack in a handful of cycles.

        Args:
            ev_energy_increment_kwh: Power-integrated increment — the source.
            hw_total_energy_kwh: Current charger lifetime total, tracked only.
        """
        capacity = self.capacity_kwh

        # (#1011) Energy actually flowing ends a declined start: the car
        # accepted current again (preconditioning, its timer, a wake-up).
        if ev_energy_increment_kwh and ev_energy_increment_kwh > 0.005:
            self.clear_declined_start()

        # Always track hardware counter (even after full detection)
        if hw_total_energy_kwh is not None and hw_total_energy_kwh > 0:
            self._hw_total_last = hw_total_energy_kwh

        if self._full_detected:
            # Still update hw_total_at_full if car keeps charging after taper
            # (false taper: BMS briefly reduced then resumed)
            if self._hw_total_at_full is not None and hw_total_energy_kwh is not None:
                extra = hw_total_energy_kwh - self._hw_total_at_full
                if extra > 0.5:
                    # Car charged more after taper — update the anchor
                    self._hw_total_at_full = hw_total_energy_kwh
                    _LOGGER.info(
                        "Post-taper charging detected: +%.1f kWh — updating hw anchor to %.1f",
                        extra, hw_total_energy_kwh,
                    )
            return

        if capacity <= 0:
            return

        # #245: an unanchored detector has no reference to move. Booking into
        # it would write ``_estimated_soc = 100`` — and that field is
        # PERSISTED, so it would outlive the ``_soc_anchored`` display gate
        # that is currently the only thing hiding it. An install with no
        # vehicle-SOC sensor gets anchored by its first COMPLETED session
        # (``on_session_end``'s bootstrap), not mid-charge.
        if not self._soc_anchored:
            return

        if ev_energy_increment_kwh <= 0:
            return

        efficiency = self._charge_efficiency()
        delivered = ev_energy_increment_kwh * efficiency

        # #774 — the meter outranks the estimate. A pack that accepts energy
        # had room for it, so anything delivered beyond the deficit the anchor
        # claimed was left is proof the reference is stale. The PROD shape:
        # charge to full, unplug, drive, replug the SAME day. ``reset_session``
        # keeps ``_soc_anchored``/``_energy_since_full``, and the only path
        # that raises the deficit — ``apply_daily_decay`` — runs at rollover
        # WHILE DISCONNECTED, so it never saw the drive. The clamp below then
        # pins the deficit at zero for the whole next charge, and ``still_full``
        # reads True against 8.7 kW at the meter (#755 contract 1, inverted).
        #
        # The answer is to drop the reference, not to invent a replacement:
        # how far the car was actually driven is unknowable, only that it was
        # further than we thought. ``update_energy`` is deliberately inert
        # while unanchored (#245) and the display gate renders an unanchored
        # zero-deficit detector as unknown — the honest reading. The next real
        # reference (sensor, taper anchor, ``on_session_end`` bootstrap) re-arms
        # it. ``_full_detected`` returns above this line, so the taper anchor
        # is never overturned by its own post-full trickle.
        overdraw = delivered - self._energy_since_full
        if overdraw > 0:
            self._energy_over_anchor_kwh += overdraw
            if self._energy_over_anchor_kwh > ANCHOR_REFUTED_KWH:
                _LOGGER.info(
                    "EV SOC reference refuted: pack accepted %.2f kWh more than "
                    "the %.2f kWh it was believed to be missing — un-anchoring "
                    "until a real reading (#774)",
                    self._energy_over_anchor_kwh, self._energy_since_full,
                )
                self._soc_anchored = False
                self._energy_over_anchor_kwh = 0.0
                return

        self._energy_since_full = max(0.0, self._energy_since_full - delivered)
        self._estimated_soc = min(
            100.0, 100.0 - (self._energy_since_full / capacity * 100.0)
        )

    def get_virtual_soc(self, vehicle_soc: Optional[float] = None) -> float:
        """Get estimated SOC, preferring real vehicle SOC if available.

        When real SOC is available, calibrates internal state so the
        virtual SOC stays accurate when the car API goes offline.
        """
        capacity = self.capacity_kwh

        if vehicle_soc is not None:
            # (#1509) the sensor speaks: a level other than the saved one
            # ends it. The same number again is the old message once more
            # (a retained one, a restored state) as far as anyone can tell.
            if self._saved_level is not None and vehicle_soc != self._saved_level.level:
                self._saved_level = None
            heard_again = self._level_remembered and vehicle_soc == self._soc_anchor_value
            self._level_remembered = False
            # Calibrate: sync internal state to real SOC so virtual
            # continues accurately when car API goes offline
            # Real readings can advance in half-point (or smaller) steps.
            # Every changed value must correct the stop ceiling; repeated
            # identical polls must retain delivery since the last anchor.
            if self._last_real_soc is None or vehicle_soc != self._last_real_soc:
                self._estimated_soc = vehicle_soc
                if capacity > 0:
                    self._energy_since_full = (100.0 - vehicle_soc) / 100.0 * capacity
                _LOGGER.debug(
                    "SOC calibrated from vehicle: %.1f%% (energy_since_full=%.1f kWh)",
                    vehicle_soc, self._energy_since_full,
                )
                # #708 — every fresh sensor value re-anchors the
                # energy-accounted SOC; the sensor always wins.
                self._soc_anchor_value = vehicle_soc
                self._soc_anchor_session_kwh = self._current_session_energy_kwh
                # (#1011) stamped HERE, on a changed reading — not on every
                # cycle's re-read, which would move a timestamp attribute
                # each cycle and re-arm the #581 recorder churn.
                self._anchor_kind = "sensor"
                self._anchor_at = _now_iso()
            elif self._soc_anchor_value is None:
                # #708 — session-start bootstrap: after a disconnect cleared
                # the anchor, the first present reading anchors even without
                # a value change. While the car is not charging its SOC does
                # not move, so a reading that is minutes old is still the
                # truth at plug-in — without this, a session whose target
                # lies inside the sensor's first polling window would run
                # entirely unguarded.
                self._soc_anchor_value = vehicle_soc
                self._soc_anchor_session_kwh = self._current_session_energy_kwh
                self._anchor_kind = "sensor"                          # (#1011)
                self._anchor_at = _now_iso()
            if heard_again:
                self._set_deficit_from_measured()
            self._last_real_soc = vehicle_soc
            self._soc_anchored = True
            self._energy_over_anchor_kwh = 0.0  # fresh reference (#774)
            # Track session start SOC for health calculation
            if self._session_start_soc is None:
                self._session_start_soc = vehicle_soc
            return vehicle_soc

        if capacity <= 0:
            return 0.0

        # After a full charge anchor, treat < 0.1 kWh as still at 100%
        # (prevents noise/rounding from drifting SOC on restarts)
        if self._soc_anchored and self._energy_since_full < 0.1:
            self._estimated_soc = 100.0
            return 100.0

        self._estimated_soc = max(
            0.0,
            min(100.0, 100.0 - (self._energy_since_full / capacity * 100.0)),
        )
        return self._estimated_soc

    # ------------------------------------------------------------------
    # (#1509) the level of this plug-in over a restart
    # ------------------------------------------------------------------

    @property
    def level_remembered(self) -> bool:
        """(#1509) The level comes from before a restart; no sensor has said
        it since. Good for the measured ceiling only."""
        return self._level_remembered

    def note_plug_facts(self, facts: PlugFacts, now: datetime,
                        level_now: Optional[float] = None) -> None:
        """(#1509) Once per cycle, before anything reads the level: what
        this charger's own sensors say about the plug-in. Kept for the next
        save, and the answer to whether a saved level is this plug-in's."""
        self._plug_facts = facts
        if facts.connected is not None:
            if self._plug_answer not in (None, facts.connected):
                self.level_write_due = True       # an unplug or a plug-in
            self._plug_answer = facts.connected
        saved = self._saved_level
        if saved is None:
            return
        if level_now is not None and level_now != saved.level:
            self._saved_level = None          # a new reading wins at once
            self.level_write_due = True
            return
        verdict = judge(saved, facts, now, self._max_kw())
        if verdict.same is None:
            return
        self._saved_level = None
        if not verdict.same:
            self.level_write_due = True           # it must not come back
            _LOGGER.info("The car's level from before the restart is not used: %s",
                         verdict.why)
            return
        # The counter covers the whole time since the save, so it already
        # holds what SEM integrated since the restart: the larger of the two.
        since = saved.kwh_since + max(verdict.counted_kwh,
                                      self._current_session_energy_kwh)
        read_since = self._soc_anchor_value is not None   # the same number again
        self._soc_anchor_value = saved.level
        self._soc_anchor_session_kwh = self._current_session_energy_kwh - since
        self._last_real_soc = saved.level
        self._level_remembered = not read_since
        if read_since:
            self._set_deficit_from_measured()
        _LOGGER.info(
            "The car's level from before the restart counts on: %.1f%%, "
            "%.2f kWh charged since (%s)", saved.level, since, verdict.why)

    def _max_kw(self) -> float:
        """The most this charger can deliver, from its own settings."""
        try:
            kw = (float(self.car_setting(
                "ev_max_current", DEFAULT_MAX_CHARGING_CURRENT))
                  * float(self.car_setting("ev_phases", 3))
                  * float(self.car_setting("ev_voltage", 230)) / 1000.0)
        except (TypeError, ValueError):
            return 22.0
        return kw if kw > 0 else 22.0

    def _set_deficit_from_measured(self) -> None:
        """(#1509) A level heard again after a restart: the estimate stands
        on that level plus the measured kWh, not on what was restored."""
        soc = self.energy_accounted_soc()
        if soc is not None:
            self._estimated_soc = soc
            self._energy_since_full = (100.0 - soc) / 100.0 * self.capacity_kwh

    def _level_state(self) -> Optional[dict[str, Any]]:
        """(#1509) What the store keeps of this plug-in's level. Nothing
        when no plug sensor says a car is there. A level still waiting for
        its answer is saved as it was, with its own time."""
        if self._saved_level is not None:
            return self._saved_level.as_state()
        facts = self._plug_facts
        if (facts is None or not facts.connected
                or self._soc_anchor_value is None
                or self._soc_anchor_session_kwh is None):
            return None
        return SavedLevel(
            level=self._soc_anchor_value,
            kwh_since=max(0.0, self._current_session_energy_kwh
                          - self._soc_anchor_session_kwh),
            saved_at=datetime.fromisoformat(_now_iso()),
            session_kwh=facts.session_kwh, lifetime_kwh=facts.lifetime_kwh,
            sources=facts.sources,
        ).as_state()

    def energy_accounted_soc(self) -> Optional[float]:
        """The pack cannot be emptier than the last reading plus what we
        measurably delivered since — the #708 overshoot guard.

        ``anchor + delivered_since_anchor × CHARGE_EFFICIENCY / capacity``,
        capped at 100. Returns ``None`` when no anchor exists (no sensor
        reading this session, or capacity unconfigured) — callers fall back
        to pre-#708 behaviour. After a restart the anchor is the saved one
        when the plug-in is the same (#1509, ``note_plug_facts``).

        This is deliberately NOT the virtual SOC: ``get_virtual_soc``
        carries speculative terms (daily driving decay, temperature,
        self-heal) and is walled off from steering (#440/#446). This
        estimate contains only measured quantities from the current
        plugged session, which is what makes it safe to let it CAP —
        never replace — the sensor in the stop decision.
        """
        if self._soc_anchor_value is None or self._soc_anchor_session_kwh is None:
            return None
        capacity = self.capacity_kwh
        if capacity <= 0:
            return None
        delivered = max(
            0.0, self._current_session_energy_kwh - self._soc_anchor_session_kwh
        )
        return min(
            100.0,
            self._soc_anchor_value + delivered * CHARGE_EFFICIENCY / capacity * 100.0,
        )

    def on_session_end(self, session_energy_kwh: float, end_soc: Optional[float] = None) -> None:
        """Record completed session for battery health tracking.

        Supports two health estimation methods:
        1. Full-cycle: taper detected (end ≈ 100%), uses full session energy
        2. Partial-cycle: real SOC at start and end known, uses SOC delta

        Method 2 works for any charge (40%→80%), so nobody needs to
        drive to empty for health tracking.
        """
        if session_energy_kwh < 1.0 or self._session_peak_w < SESSION_PEAK_MIN:
            self._session_start_soc = None
            return

        capacity = self.capacity_kwh
        if capacity <= 0:
            self._session_start_soc = None
            return

        sample = None

        # Method 1: Full-cycle (taper detected → end SOC ≈ 100%)
        if self._full_detected:
            sample = {
                "method": "full_cycle",
                "energy_kwh": round(session_energy_kwh, 2),
                "capacity_estimate_kwh": round(session_energy_kwh, 2),
                "peak_w": round(self._session_peak_w, 0),
            }

        # Method 2: Partial-cycle (real SOC at start + end known)
        if (
            sample is None
            and self._session_start_soc is not None
            and end_soc is not None
        ):
            soc_delta = end_soc - self._session_start_soc
            if soc_delta > 5:  # Need at least 5% delta for meaningful estimate
                # capacity_estimate = energy / (delta% / 100)
                capacity_estimate = session_energy_kwh / (soc_delta / 100.0)
                # Sanity check: estimate should be within 50-150% of configured
                if 0.5 * capacity <= capacity_estimate <= 1.5 * capacity:
                    sample = {
                        "method": "partial_cycle",
                        "energy_kwh": round(session_energy_kwh, 2),
                        "soc_start": round(self._session_start_soc, 1),
                        "soc_end": round(end_soc, 1),
                        "capacity_estimate_kwh": round(capacity_estimate, 2),
                    }

        if sample:
            self._battery_health_samples.append(sample)
            if len(self._battery_health_samples) > MAX_HEALTH_SAMPLES:
                self._battery_health_samples = self._battery_health_samples[-MAX_HEALTH_SAMPLES:]
            self._calculate_battery_health()

        # Bootstrap: the first completed session anchors SOC when nothing
        # else can. This block used to ALSO subtract the session energy for
        # an already-anchored detector, and that was the other half of a
        # cancelling pair (#708): the live path added it (wrong sign), this
        # one took it away, so the value at disconnect landed near the truth
        # while the on-screen number stayed inverted for the whole charge.
        # With ``update_energy`` booking each cycle correctly, subtracting
        # the total again here is a straight double-count — 5 kWh into a
        # 40 kWh pack at 50 % would read 73 % instead of 61.5 %. The
        # bootstrap stays because ``update_energy`` is deliberately inert
        # while unanchored, which makes this the only path a sensorless
        # install ever gets a reference from.
        if not self._full_detected and not self._soc_anchored \
                and session_energy_kwh > 0 and capacity > 0:
            efficiency = self._charge_efficiency()
            energy_to_battery = session_energy_kwh * efficiency
            # Assume car arrived at target_soc minus what it accepted
            target = self.car_setting("ev_target_soc", 80)
            soc_added = energy_to_battery / capacity * 100.0
            pre_charge_soc = max(0, target - soc_added)
            self._estimated_soc = min(100.0, pre_charge_soc + soc_added)
            self._energy_since_full = (100.0 - self._estimated_soc) / 100.0 * capacity
            self._soc_anchored = True
            self._anchor_kind = "session"                             # (#1011)
            self._anchor_at = _now_iso()
            self._energy_over_anchor_kwh = 0.0  # fresh reference (#774)
            _LOGGER.info(
                "SOC bootstrapped from first session: %.1f kWh delivered "
                "(%.1f%% added) → estimated SOC %.1f%%",
                session_energy_kwh, soc_added, self._estimated_soc,
            )

        self._session_start_soc = None

    def reset_session(self) -> None:
        """Reset session-specific state (called when EV disconnects)."""
        self._buffer.clear()
        self._session_peak_w = 0.0
        self._declining_phase = False
        self._full_detected = False
        self._full_confirm_count = 0
        self.clear_declined_start()     # (#1011) a new plug-in, a new car
        self._settling_counter = 0
        self._last_setpoint = 0.0
        self._sem_has_offered = False  # #708 — withdrawal is session-scoped
        self._session_start_soc = None
        # #708 — the anchor is meaningless across sessions (unknown car,
        # unknown driving in between); the bootstrap in get_virtual_soc
        # re-arms it from the first reading of the next session.
        self._soc_anchor_value = None
        self._soc_anchor_session_kwh = None
        # (#1509) ...and so is one from before a restart; no sensor said it
        # in this lifetime, so it is no "last reading" either
        self._saved_level = None
        if self._level_remembered:
            self._level_remembered = False
            self._last_real_soc = None
        self._estimate_stop_bound = None
        # #438 — reset session-energy accumulator + integration state
        self._current_session_energy_kwh = 0.0
        self._last_energy_timestamp = None
        self._last_energy_power_w = 0.0
        # #774 — evidence against the anchor belongs to the session that
        # produced it; the anchor itself deliberately survives the disconnect.
        self._energy_over_anchor_kwh = 0.0


    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    #
    # (#440) ``calculate_nights_until_charge`` / ``record_skip`` /
    # ``reset_skips`` and the ``_consecutive_skips`` field were removed.
    # The charge mode is the sole authority on whether to charge — the
    # taper detector is display-only now (taper trend, estimated SOC,
    # battery health).

    # ------------------------------------------------------------------
    # (#1011) provenance of the estimate, and a refusal as its own fact
    # ------------------------------------------------------------------

    def set_anchor(self, kind: str, at: Optional[str]) -> None:
        """Name the reference the estimate now rests on (see ``_anchor_kind``)."""
        self._anchor_kind = kind
        self._anchor_at = at

    def note_declined_start(self, at: str) -> None:
        """The car did not draw at an offered current. Recorded as exactly
        that. Touches no anchor, no full-charge timestamp, no deficit: a
        refusal is not evidence of a full pack — a departure timer, a
        sleeping BMS and preconditioning refuse the same way, and #983's
        install was at 54 % against 80 % when the old rule called it full.
        On PROD 27.09.2026 that rule stamped a "full charge" on a day
        nothing charged. Only a taper or a sensor may say full."""
        if self._start_declined_at is None:
            self._start_declined_at = at
        self._start_declined_last_at = at

    def clear_declined_start(self) -> None:
        self._start_declined_at = None
        self._start_declined_last_at = None

    @property
    def declined_start(self) -> bool:
        """A start refused in this plug-in with nothing drawn since."""
        return self._start_declined_at is not None

    @property
    def anchor_kind(self) -> Optional[str]:
        return self._anchor_kind

    @property
    def anchor_at(self) -> Optional[str]:
        return self._anchor_at

    def get_state(self) -> Dict[str, Any]:
        """Export persistent state for storage."""
        return {
            # (#1011) the anchor's provenance persists with the estimate it
            # explains. (#1470) The DECLINE and a taper "full" persist only
            # for a short restart (PLUGIN_EVIDENCE_MAX_AGE_S): a stored one
            # could otherwise outlive an unplug that happened while HA was
            # down and brand a new car.
            "anchor_kind": self._anchor_kind,
            "anchor_at": self._anchor_at,
            "last_full_charge": self._last_full_timestamp,
            "energy_since_full": round(self._energy_since_full, 3),
            "estimated_soc": round(self._estimated_soc, 1),
            "battery_health_samples": self._battery_health_samples,
            "battery_health_pct": round(self._battery_health_pct, 1),
            "soc_anchored": self._soc_anchored,
            "hw_total_at_full": self._hw_total_at_full,
            # (#1470) this plug-in's own evidence survives a SHORT restart
            # (a deploy, ~1–2 min), so a car that tapered full or refused
            # current is not offered energy again after every restart. Kept
            # only when the restart is within PLUGIN_EVIDENCE_MAX_AGE_S of
            # this save; an unplug seen after the restart clears it as usual.
            "plugin_full_detected": bool(self._full_detected),
            "plugin_declined_at": self._start_declined_at,
            "plugin_saved_at": _now_iso(),
            # (#1509) an older SEM ignores this key; a store without it
            # reads as before
            "plugin_level": self._level_state(),
        }

    def restore_state(self, state: Dict[str, Any]) -> None:
        """Restore persistent state from storage. (#440) ``consecutive_skips``
        is silently ignored on restore — older payloads remain compatible
        but the field is no longer tracked."""
        self._anchor_kind = state.get("anchor_kind")                  # (#1011)
        self._anchor_at = state.get("anchor_at")
        self._last_full_timestamp = state.get("last_full_charge")
        self._energy_since_full = state.get("energy_since_full", 0.0)
        self._estimated_soc = state.get("estimated_soc", 0.0)
        self._battery_health_samples = state.get("battery_health_samples", [])
        self._battery_health_pct = state.get("battery_health_pct", 0.0)
        self._soc_anchored = state.get("soc_anchored", False)
        self._hw_total_at_full = state.get("hw_total_at_full")
        # (#1470) this plug-in's evidence, only across a short restart
        saved = state.get("plugin_saved_at")
        fresh = False
        if saved:
            try:
                age = (datetime.fromisoformat(_now_iso())
                       - datetime.fromisoformat(str(saved))).total_seconds()
                fresh = 0 <= age <= PLUGIN_EVIDENCE_MAX_AGE_S
            except (TypeError, ValueError):
                fresh = False
        if fresh:
            self._full_detected = bool(state.get("plugin_full_detected", False))
            declined = state.get("plugin_declined_at")
            if declined:
                self.note_declined_start(str(declined))
        # (#1509) not used before the plug-in has answered (``note_plug_facts``)
        self._saved_level = SavedLevel.from_state(state.get("plugin_level"))

    # ------------------------------------------------------------------
    # History seeding — bootstrap from recorder on startup
    # ------------------------------------------------------------------

    async def async_seed_from_history(
        self,
        hass: "HomeAssistant",
        ev_power_entity: Optional[str],
        days: int = 60,
        session_records: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Seed EV intelligence from recorder history on startup.

        Queries the last `days` of EV charging power to detect:
        1. Charge sessions (power > 0.5 kW for > 5 minutes)
        2. Last full charge (taper pattern: peak > 3 kW declining to 0)
        3. Energy since last full charge
        4. Daily consumption per weekday (for skip logic predictor)

        Only updates fields that improve on existing data — never overwrites
        a more recent last_full_charge with an older one from history.

        Returns dict with 'weekday_totals' for predictor seeding, or None
        if no useful history found.
        """
        if not ev_power_entity:
            return None

        from .recorder_history import read_states

        states = await read_states(hass, ev_power_entity, days)
        if states is None:
            # (HA Repairs, 2026-06-06) The recorder could not answer at all.
            # Surface a one-time Repair so the user knows EV / forecast
            # bootstrap won't work until the recorder is healthy. Idempotent.
            try:
                from . import repair_issues as _ri
                _ri.raise_no_recorder(hass)
            except Exception:  # noqa: BLE001
                pass
            return None
        if len(states) < 10:
            _LOGGER.debug("EV history: only %d entries, skipping seed", len(states))
            return None

        # Detect sensor unit to apply correct scale factor. Some EV power
        # sensors report in W (e.g. KEBA actual_power), others in kW. The
        # thresholds below are in kW, so this converts to kW.
        #
        # #641 — this was its own sixth match rule: ``== "w"``, with everything
        # else (including "kw", "KW", "kilowatt" AND an unlabelled sensor)
        # assumed to be kW. Two consequences it now stops having:
        #   * an MQTT/template sensor labelled "kw" was already kW and was left
        #     alone by luck, but a "W "-with-trailing-space sensor was read
        #     1000x too high;
        #   * an UNLABELLED sensor was assumed kW here while
        #     ``sensor_reader._read_sensor`` — reading the very same entity on
        #     the live path — assumes W. The history bootstrap and the live
        #     reader disagreed by 1000x about one sensor. Shared rule now, so
        #     unlabelled means W in both.
        entity = hass.states.get(ev_power_entity)
        w_per_unit = power_unit_scale(entity)

        # Parse into (timestamp, power_kw) pairs
        readings = []
        for state in states:
            try:
                val = finite_float(state.state) * w_per_unit / 1000.0
                readings.append((state.last_changed, val))
            except (ValueError, TypeError):
                continue

        if not readings:
            return None

        # Detect sessions: power > 0.5 kW sustained > 5 minutes
        sessions = []
        in_session = False
        session_start: Any
        session_start = None
        peak_kw = 0.0
        energy_kwh = 0.0
        prev_time = None
        prev_val = 0.0
        tail: list[Any] = []  # (#1470) this session's charging points, for the taper shape

        for ts, val in readings:
            if val > 0.5 and not in_session:
                in_session = True
                session_start = ts
                peak_kw = val
                energy_kwh = 0.0
                prev_time = ts
                prev_val = val
                tail = [(ts, val)]
            elif val > 0.5 and in_session:
                peak_kw = max(peak_kw, val)
                tail.append((ts, val))
                if prev_time:
                    dt_hours = (ts - prev_time).total_seconds() / 3600
                    if 0 < dt_hours < 1:  # Skip gaps > 1 hour
                        energy_kwh += (prev_val + val) / 2 * dt_hours
                prev_time = ts
                prev_val = val
            elif val <= 0.5 and in_session:
                in_session = False
                duration_min = (ts - session_start).total_seconds() / 60
                if duration_min > 5 and energy_kwh > 0.3:
                    # (#1470) Full only on a real taper: the live detector's
                    # curve rule over the last 5 minutes of charging. PROD
                    # 04.12: SEM stepped 10 A → 8 A, held 3.2 kW flat and
                    # stopped the charge itself ("target reached"); the old
                    # "any 30 % dip, then 0" test called that full, and the
                    # restart wrote SOC 100 % over a car that was driven to
                    # 15 % the next day.
                    t_end = tail[-1][0]
                    pts = [((t - t_end).total_seconds() / 60.0, v * 1000.0)
                           for t, v in tail
                           if (t_end - t).total_seconds() <= 1200]
                    is_full = (peak_kw > 3.0 and val < 0.1
                               and self.taper_curve(pts, peak_kw * 1000.0)
                               and not _sem_said_no_taper(session_records,
                                                          session_start, ts))
                    sessions.append({
                        "start": session_start,
                        "end": ts,
                        "energy_kwh": energy_kwh,
                        "peak_kw": peak_kw,
                        "weekday": session_start.weekday(),
                        "is_full": is_full,
                    })

        if not sessions:
            _LOGGER.debug("EV history: no charge sessions found in %d days", days)
            return None

        improved = False

        # Find last full charge from history
        full_sessions = [s for s in sessions if s["is_full"]]
        if full_sessions:
            latest_full = full_sessions[-1]
            latest_full_ts = latest_full["end"].isoformat()

            # Only update if we don't have a last_full_charge or history has a newer one
            if (not self._last_full_timestamp
                    or latest_full_ts > self._last_full_timestamp):
                self._last_full_timestamp = latest_full_ts
                # Sum energy from all sessions after this full charge
                energy_after = sum(
                    s["energy_kwh"] for s in sessions
                    if s["end"] > latest_full["end"]
                )
                capacity = self.capacity_kwh
                # Cold-start seed, NOT the deficit accumulator (#708). At boot
                # all recorder history offers is "the car took this much back
                # since it was last full"; how far it was driven in between is
                # unknowable, so this is a heuristic stand-in, not a measured
                # deficit. Do not "correct" it to subtract like update_energy
                # does — that yields SOC 100 % forever, the #245 failure. The
                # first real SOC reading or taper overwrites it either way.
                self._energy_since_full = energy_after
                self._estimated_soc = max(
                    0.0, 100.0 - (energy_after / capacity * 100.0)
                ) if capacity > 0 else 0.0
                self._soc_anchored = True
                improved = True
                _LOGGER.info(
                    "EV history seed: last full charge at %s (peak %.0fkW), "
                    "%.1f kWh since → SOC %.0f%%",
                    latest_full_ts[:16], latest_full["peak_kw"],
                    energy_after, self._estimated_soc,
                )

        # Seed daily consumption per weekday (EWMA-compatible averages)
        from collections import defaultdict
        weekday_energy: dict[int, list[float]] = defaultdict(list)
        # Group sessions by day, sum per day
        day_totals: dict[str, float] = defaultdict(float)
        day_weekdays: dict[str, int] = {}
        for s in sessions:
            day_key = s["start"].strftime("%Y-%m-%d")
            day_totals[day_key] += s["energy_kwh"]
            day_weekdays[day_key] = s["weekday"]

        for day_key, total in day_totals.items():
            weekday_energy[day_weekdays[day_key]].append(total)

        # Build weekday averages for predictor seeding
        weekday_averages: Dict[int, float] = {}
        for dow, values in weekday_energy.items():
            weekday_averages[dow] = round(sum(values) / len(values), 1)

        if weekday_averages:
            avg_daily = sum(weekday_averages.values()) / len(weekday_averages)
            _LOGGER.info(
                "EV history seed: avg daily consumption %.1f kWh across %d days "
                "(Mon=%.1f, Tue=%.1f, Wed=%.1f, Thu=%.1f, Fri=%.1f, Sat=%.1f, Sun=%.1f)",
                avg_daily, len(day_totals),
                weekday_averages.get(0, 0), weekday_averages.get(1, 0),
                weekday_averages.get(2, 0), weekday_averages.get(3, 0),
                weekday_averages.get(4, 0), weekday_averages.get(5, 0),
                weekday_averages.get(6, 0),
            )

        _LOGGER.info(
            "EV history seed complete: %d sessions found, %d full charges, "
            "%d weekdays with data",
            len(sessions), len(full_sessions), len(weekday_energy),
        )

        # (HA Repairs) Recorder is clearly healthy — clear any prior issue.
        try:
            from . import repair_issues as _ri
            _ri.clear_no_recorder(hass)
        except Exception:  # noqa: BLE001
            pass
        return {
            "improved": improved,
            "weekday_totals": weekday_averages,
            "session_count": len(sessions),
        }

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def last_full_timestamp(self) -> Optional[str]:
        """ISO timestamp of last detected full charge."""
        return self._last_full_timestamp

    @property
    def energy_since_full(self) -> float:
        """kWh consumed since last detected full charge."""
        return self._energy_since_full

    @property
    def estimated_soc(self) -> float:
        """Current virtual SOC estimate (0-100%)."""
        return self._estimated_soc

    @property
    def full_detected(self) -> bool:
        """Whether a full charge was detected this session."""
        return self._full_detected

    @property
    def _estimate_stop_active(self) -> bool:
        """(#708) Whether the estimate-stop latch is set — derived from the
        bound it holds (#939), so the two can never disagree."""
        return self._estimate_stop_bound is not None

    @property
    def still_full(self) -> bool:
        """Anchored at a completed charge with nothing drawn since (#756).

        The same predicate the SOC estimate pins itself to 100 % on
        (``_soc_anchored and _energy_since_full < 0.1``), published under
        one honest name so the night demand collector does not reach into
        privates. An unanchored detector has no completed-charge reference
        and therefore no opinion — it must never read as a full car.
        """
        # (#1470, owner's rule 05.12.2026: "we only have an estimate, therefore
        # it should not matter.") A decision may act only on evidence from
        # THIS plug-in: the car's own taper (``_full_detected``, cleared at
        # unplug) or a real SOC reading this plug-in (the sensor anchor).
        # A carried-over or restored anchor stays for the display and the
        # daily decay, but it is no longer "full". PROD 05.12: tapered
        # "full" (in truth SEM's own stop), plugged in past midnight, driven
        # to 15 %, plugged in again — the plan skipped the car all day and
        # nothing was offered, so the meter could never refute it.
        if self._full_detected:
            return True
        if not (self._soc_anchor_value is not None and self._anchor_kind == "sensor"):
            return False
        if self._level_remembered:      # (#1509) no reading in this lifetime
            return False
        return bool(self._soc_anchored) and float(self._energy_since_full) < 0.1

    @property
    def battery_health_pct(self) -> float:
        """Estimated EV battery health (%)."""
        return self._battery_health_pct

    # ------------------------------------------------------------------
    # Internal analysis
    # ------------------------------------------------------------------

    def _analyze(self, current_power: float) -> EVTaperData:
        """Run taper analysis on BMS-only samples."""
        if self._session_peak_w < SESSION_PEAK_MIN:
            return EVTaperData()

        taper_ratio = (current_power / self._session_peak_w * 100.0) if self._session_peak_w > 0 else 0.0

        # Filter to BMS-only samples (last 5 minutes)
        bms_samples = self._get_bms_samples(minutes=5)

        if len(bms_samples) < MIN_SAMPLES:
            return EVTaperData(
                trend="unknown",
                taper_ratio_pct=round(taper_ratio, 1),
                ev_full_detected=self._full_detected,
            )

        slope = self._linear_regression(bms_samples)
        trend = self._classify_trend(slope)

        if trend == "declining":
            self._declining_phase = True

        minutes_to_full = 0.0
        if trend == "declining" and slope < 0 and current_power > FULL_POWER_THRESHOLD:
            minutes_to_full = min(MAX_ETA_MINUTES, current_power / abs(slope))

        # NOTE: the "taper confirmed" verdict (declining AND ratio below
        # TAPER_RATIO_DETECTED) is applied in ``update``, where it clears the
        # ``_declining_phase`` latch. ``EVTaperData`` has no field to carry it,
        # so the copy that used to sit here had no sink at all.
        return EVTaperData(
            trend=trend,
            taper_ratio_pct=round(taper_ratio, 1),
            slope_w_per_min=round(slope, 1),
            minutes_to_full=round(minutes_to_full, 1),
            ev_full_detected=self._full_detected,
        )

    def _get_bms_samples(self, minutes: float = 5.0) -> List[Tuple[float, float]]:
        """Get BMS-only samples as (elapsed_minutes, power_w) tuples.

        Filters out samples where SEM changed the setpoint (settling window).
        Only returns samples from the last `minutes` of data.
        """
        if not self._buffer:
            return []

        cutoff = time.monotonic() - minutes * 60
        result = []
        ref_time = None

        for sample in self._buffer:
            if sample.timestamp < cutoff:
                continue
            if sample.sem_changed:
                continue
            if ref_time is None:
                ref_time = sample.timestamp
            elapsed_min = (sample.timestamp - ref_time) / 60.0
            result.append((elapsed_min, sample.ev_power))

        return result

    @staticmethod
    def _linear_regression(samples: List[Tuple[float, float]]) -> float:
        """OLS linear regression slope (W/min). Pure Python, no numpy.

        Args:
            samples: List of (elapsed_minutes, power_w) tuples.

        Returns:
            Slope in W/min (negative = power declining).
        """
        n = len(samples)
        if n < 2:
            return 0.0

        sum_t = sum(s[0] for s in samples)
        sum_p = sum(s[1] for s in samples)
        sum_tp = sum(s[0] * s[1] for s in samples)
        sum_t2 = sum(s[0] ** 2 for s in samples)

        denom = n * sum_t2 - sum_t ** 2
        if abs(denom) < 1e-10:
            return 0.0

        return (n * sum_tp - sum_t * sum_p) / denom

    @classmethod
    def taper_curve(cls, points: List[Tuple[float, float]], peak_w: float) -> bool:
        """(#1470) The taper shape in a recorded power trace (the restart
        history scan; the live detector has SEM's own setpoint changes to
        filter on and keeps its regression rule).

        A car tapers in several steps down on its own (a charger lowers in amp
        steps as the BMS asks for less); a step SEM commanded is ONE drop and
        then a flat line. So: at least three successive lower levels, never
        rising again in between, the last one below the taper share of the
        session peak. A flat tail after the last step is allowed — the car
        can sit at its floor for minutes before it stops. Fewer points than
        that show no curve: no opinion, so no "full".

        (#1470) DISPLAY ONLY. A power curve cannot tell a car's taper from
        SEM stepping the current down (a 16→12→8→6 A surplus ramp passes
        this too) without a car SOC — so what the restart scan anchors with
        it only sets the shown estimate. No decision reads it: ``still_full``
        and ``_resolve_charger_soc`` need this plug-in's own evidence.

        ``points`` are (elapsed_minutes, power_w), oldest first, for the last
        charging stretch (up to 20 minutes)."""
        if len(points) < 4 or peak_w <= 0:
            return False
        step = max(150.0, 0.03 * peak_w)
        level = points[0][1]
        declines = 0
        for _, w in points[1:]:
            if w < level - step:
                declines += 1
                level = w
            elif w > level + step:
                if declines:
                    return False      # it rose again: not a taper
                level = w             # still climbing to the peak
        return declines >= 3 and level < peak_w * TAPER_RATIO_DETECTED / 100.0

    @staticmethod
    def _classify_trend(slope_w_per_min: float) -> str:
        """Classify power trend from regression slope."""
        if slope_w_per_min < TAPER_SLOPE_THRESHOLD:
            return "declining"
        if slope_w_per_min > abs(TAPER_SLOPE_THRESHOLD):
            return "rising"
        return "stable"

    def _calculate_battery_health(self) -> None:
        """Estimate battery health from charge session data.

        Uses capacity estimates from both full-cycle and partial-cycle
        sessions. Health = average estimated capacity / rated capacity.
        """
        if len(self._battery_health_samples) < 3:
            return

        capacity = self.capacity_kwh
        if capacity <= 0:
            return

        # Use the last 10 samples — each has a capacity_estimate_kwh
        recent = self._battery_health_samples[-10:]
        estimates = [s["capacity_estimate_kwh"] for s in recent if "capacity_estimate_kwh" in s]

        if not estimates:
            return

        avg_capacity = sum(estimates) / len(estimates)
        self._battery_health_pct = min(100.0, round(avg_capacity / capacity * 100.0, 1))
