"""#743 — the curtailment probe: harvesting solar an export-limited
inverter hides.

Some inverters set their export limit to 0 W when the selling price is
negative (the reporter's does it natively; Huawei exposes services for
it). Production then clamps to LOCAL consumption, so SEM's measured
surplus reads 0 while the array could deliver kilowatts more. No amount
of reading fixes that — raising consumption is the only instrument that
shows the hidden power. So the probe IS the measurement:

    idle ──(signature holds 60 s)──► probing ──(production follows)──► harvest
      ▲                                 │(no follow in the window)        │
      └────────────(15 min)──────── cooldown ◄────────────────────────────┘
                                                (export appears / car gone)

- The curtailment SIGNATURE (all must hold): a forecast far above what
  the array delivers, export pinned at ~0, and production ≈ local
  consumption. A merely cloudy day fails the forecast term; a mis-read
  meter fails the production≈consumption term.
- The PROBE grants a floor-sized surplus bonus; the normal decide()
  ladder starts the EV at minimum amps on it. Production must rise to
  follow within the window or the grant is revoked and re-probing
  blocked for the cooldown — a failed probe costs ~2 minutes of
  minimum-amps draw, and the whole feature is opt-in.
- In HARVEST the risen production makes the loop self-sustaining; a
  one-step bonus keeps the ladder climbing toward the forecast, and
  every step is itself a probe: production must follow the previous
  step or the bonus drops (retrying later as the sun climbs). No step
  is ever taken on faith, so a reached potential never drains the
  battery or imports grid beyond one step for one window.

Pure module: no hass, no clock — the coordinator feeds readings and a
monotonic ``now`` once per cycle and threads the returned grant into
``FleetCycleState.curtailment_grant_w`` (one seam, AST-linted).
"""
from __future__ import annotations

from dataclasses import dataclass

# The signature thresholds. Values are deliberately conservative: the
# probe should fire on the reporter's unambiguous shape (5 kW forecast,
# 1 kW delivered, 0 export) and stay silent on ordinary days.
EXPORT_EPS_W = 50.0          # "export pinned at ~0"
SHORTFALL_RATIO = 0.7        # production below 70 % of forecast
CONSUMPTION_TOL_RATIO = 0.20  # production ≈ local consumption, ±20 %
CONSUMPTION_TOL_W = 150.0    # …plus an absolute floor for small houses
SUSPECT_HOLD_S = 60.0        # signature must hold this long
PROBE_MARGIN_W = 200.0       # grant a little above the floor
PROBE_WINDOW_S = 120.0       # production must follow within this
FOLLOW_RATIO = 0.6           # "followed" = ≥60 % of the granted draw
COOLDOWN_S = 900.0           # failed probe blocks re-probing 15 min
# The probe may overdraw the hidden room by this fraction of the charger
# floor (#743 follow-up): the room test was a cost guard applied in the
# one scenario where the cost sign is inverted — importing ~140 W to
# unlock 4 kW of otherwise-curtailed solar is the right trade whenever
# curtailment is real (negative prices, or a zero-feed-in install at any
# price). Bounded: worst case ≈ floor × this × import rate ≈ 4 ct/h.
# Deliberately NOT a mode or a knob — the probe's opt-in is the consent.
SHORTFALL_FRACTION = 0.10
STEP_BONUS_W = 690.0         # one ladder step (1 A × 3 × 230 V)
STEP_WINDOW_S = 90.0         # a step must be followed within this
STEP_RETRY_S = 600.0         # plateau: retry a step this often


@dataclass
class ProbeInputs:
    """One cycle's readings, all in watts."""
    enabled: bool
    expected_w: float        # dampened forecast "power now"
    production_w: float      # measured solar production
    export_w: float          # measured grid export (≥ 0)
    home_w: float            # home consumption (excl. EV)
    battery_charge_w: float  # battery charging draw (≥ 0)
    ev_draw_w: float         # this fleet's EV draw
    ev_connected: bool
    ev_wants_solar: bool     # a connected charger in a solar-using mode
    probe_floor_w: float     # the charger's minimum start power
    # Brand sharpening (#743, autodetected export-limit entity):
    # True = the inverter says a ~0 export limit is ACTIVE (skip the
    # noisy production≈consumption term), False = it says no limit is
    # active (never probe — low production is the sky's fault), None =
    # no entity found → the brand-agnostic physics signature decides.
    export_limited: "bool | None" = None


class CurtailmentProbe:
    """The state machine. States: off / idle / suspect / probing /
    harvest / cooldown. ``tick`` returns the surplus grant in watts."""

    def __init__(self) -> None:
        self.state = "idle"
        self._suspect_since: float | None = None
        self._probe_started: float | None = None
        self._probe_baseline_w = 0.0
        self._step_baseline_w: float | None = None
        self._step_started: float | None = None
        self._step_plateau_until: float | None = None
        self._cooldown_until = 0.0

    # ── signature ────────────────────────────────────────────────

    @staticmethod
    def _signature(i: ProbeInputs) -> bool:
        if not (i.ev_connected and i.ev_wants_solar):
            return False
        if i.expected_w <= 0:
            return False  # no forecast basis — nothing to suspect
        if i.export_w > EXPORT_EPS_W:
            return False  # power is leaving the house — no limit active
        if i.production_w > SHORTFALL_RATIO * i.expected_w:
            return False  # the array delivers what the sky allows
        shortfall = SHORTFALL_FRACTION * i.probe_floor_w
        if i.expected_w - i.production_w < i.probe_floor_w - shortfall:
            return False  # not enough hidden room, even overdrawing a bit
        if i.export_limited is False:
            return False  # the inverter says no limit is active
        if i.export_limited is True:
            return True   # the inverter confirms the limit — that IS the
            # signature; production≈consumption is noisy with battery
            # dynamics and adds nothing the entity didn't already say.
        local = i.home_w + i.battery_charge_w + i.ev_draw_w
        tol = max(CONSUMPTION_TOL_W, CONSUMPTION_TOL_RATIO * i.production_w)
        if abs(i.production_w - local) > tol:
            return False  # curtailment clamps production TO consumption
        return True

    def _room_w(self, i: ProbeInputs) -> float:
        return max(0.0, i.expected_w - i.production_w)

    def _probe_grant(self, i: ProbeInputs) -> float:
        """The ignition grant. It must REACH the charger floor or
        ``decide()`` can never start the charger it was granted for —
        so the cap is room + the bounded shortfall, not room alone.
        Harvest steps stay room-bounded: climbing past the sky's own
        number is never right, and by then the risen production is
        real surplus."""
        shortfall = SHORTFALL_FRACTION * i.probe_floor_w
        return min(
            i.probe_floor_w + PROBE_MARGIN_W,
            self._room_w(i) + shortfall,
        )

    # ── tick ─────────────────────────────────────────────────────

    def tick(self, i: ProbeInputs, now: float) -> float:
        if not i.enabled:
            self.state = "off"
            self._suspect_since = None
            return 0.0
        if self.state == "off":
            self.state = "idle"

        if self.state == "cooldown":
            if now < self._cooldown_until:
                self._suspect_since = None
                return 0.0
            self.state = "idle"

        if self.state in ("idle", "suspect"):
            if self._signature(i):
                if self._suspect_since is None:
                    self._suspect_since = now
                    self.state = "suspect"
                elif now - self._suspect_since >= SUSPECT_HOLD_S:
                    self.state = "probing"
                    self._probe_started = now
                    self._probe_baseline_w = i.production_w
                    return self._probe_grant(i)
            else:
                self._suspect_since = None
                self.state = "idle"
            return 0.0

        if self.state == "probing":
            followed = (
                i.production_w - self._probe_baseline_w
                >= FOLLOW_RATIO * i.probe_floor_w
            )
            if followed:
                self.state = "harvest"
                self._step_baseline_w = None
                self._step_started = None
                self._step_plateau_until = None
                return self._harvest_grant(i, now)
            if now - (self._probe_started or now) >= PROBE_WINDOW_S:
                # The array never rose — the forecast lied. Revoke; the
                # normal loop stops the charger on the vanished surplus.
                self.state = "cooldown"
                self._cooldown_until = now + COOLDOWN_S
                self._suspect_since = None
                return 0.0
            return self._probe_grant(i)

        if self.state == "harvest":
            if i.export_w > EXPORT_EPS_W:
                # The limit lifted — measured surplus is real again.
                self.state = "idle"
                self._suspect_since = None
                return 0.0
            if not (i.ev_connected and i.ev_draw_w > 100.0):
                self.state = "idle"
                self._suspect_since = None
                return 0.0
            return self._harvest_grant(i, now)

        return 0.0

    def _harvest_grant(self, i: ProbeInputs, now: float) -> float:
        """One step of headroom, each step validated like a probe."""
        if self._step_plateau_until is not None:
            if now < self._step_plateau_until:
                return 0.0
            self._step_plateau_until = None
            self._step_baseline_w = None
            self._step_started = None
        if self._step_started is None:
            self._step_started = now
            self._step_baseline_w = i.production_w
            return min(STEP_BONUS_W, self._room_w(i))
        if (
            i.production_w - (self._step_baseline_w or 0.0)
            >= FOLLOW_RATIO * STEP_BONUS_W
        ):
            # Followed — begin the next step from the new baseline.
            self._step_started = now
            self._step_baseline_w = i.production_w
            return min(STEP_BONUS_W, self._room_w(i))
        if now - self._step_started >= STEP_WINDOW_S:
            # Plateau: the array's potential is reached (for now).
            self._step_plateau_until = now + STEP_RETRY_S
            return 0.0
        return min(STEP_BONUS_W, self._room_w(i))


def marks_day_curtailed(state) -> bool:
    """(#743, 1.8 half) Whether this probe state proves the day curtailed.

    Only ``harvest`` counts — production FOLLOWED the probe, so the export
    limit was real and today's measured solar is clamped-to-consumption,
    not the sky's answer. A failed probe (plain clouds) or any unconfirmed
    state keeps teaching the forecast tracker as normal: the poisoned-
    sample skip must never widen into "any suspicious day learns nothing".
    """
    return state == "harvest"


def absorb_grant_w(*, closed: bool, ev_connected: bool, wants_solar: bool,
                   solar_w: float, home_w: float, battery_charge_w: float,
                   floor_w: float, export_value, import_price) -> float:
    """(#1080) Watts to add to the car's surplus while the meter is closed.

    The grid sink is CLOSED (export value below the threshold), so every
    kWh the house sends out costs money. The pack has already taken its
    share (``battery_charge_w`` comes off the surplus), and the loads take
    what is left through the closed-meter rule. The car is the one load
    that cannot start below its floor, so the grant fills the gap up to
    the floor from the grid, for as long as that is cheaper than the sun
    it absorbs: ``gap x import price < sun x export loss``.

    Measured on the solar side (not on the export meter), so the grant
    does not vanish when the car starts and the export drops to zero.
    Unknown prices, an unplugged car or a mode that does not use the sun
    grant nothing (#925): "could not ask" is not "worth it".
    """
    if not (closed and ev_connected and wants_solar) or floor_w <= 0:
        return 0.0
    try:
        value = float(export_value)
        price = float(import_price)
    except (TypeError, ValueError):
        return 0.0
    loss = -value
    if loss <= 0.0 or price < 0.0:
        return 0.0
    sun = float(solar_w) - float(home_w) - float(battery_charge_w)
    if sun <= 0.0:
        return 0.0
    gap = float(floor_w) - sun
    if gap <= 0.0:
        return 0.0                      # the sun already reaches the floor
    return gap if gap * price < sun * loss else 0.0


def solar_mode_floor(hass, config, phases_for=None) -> "tuple[bool, float]":
    """(#743, #1080) Does any charger charge from the sun, and what is the
    smallest start power of that charger? One reader for the curtailment
    probe and the closed-meter grant.

    ``phases_for(charger_id, cfg)``: the phases that charger runs on now
    (``ev_phases.running_phases``, #1476). The configured count asked a
    charger switched to one phase for three phases' start power: the probe
    waited for 4140 W of hidden sun, and the grant bought the grid's share
    of 4140 W to start a 1380 W charge."""
    from ..consts.ev_charge_modes import effective_charge_mode_for
    solar_modes = ("solar_only", "solar_plus_battery",
                   "min_plus_solar", "solar_plus_cheap")
    chargers = [c for c in (config.get("ev_chargers") or [])
                if isinstance(c, dict)] or [{}]
    for cfg in chargers:
        try:
            mode = effective_charge_mode_for(hass, config, cfg)
        except Exception:  # noqa: BLE001
            mode = None
        if mode in solar_modes:
            phases = None
            if callable(phases_for):
                try:
                    phases = phases_for(cfg.get("id") or "ev_charger", cfg)
                except Exception:  # noqa: BLE001 — a reading, never fatal
                    phases = None
            return True, (
                float(cfg.get("ev_min_current")
                      or config.get("ev_min_current") or 6)
                * float(cfg.get("ev_voltage")
                        or config.get("ev_voltage") or 230)
                * float(phases or cfg.get("ev_phases")
                        or config.get("ev_phases") or 3))
    return False, 4140.0
