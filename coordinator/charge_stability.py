"""Surplus charge stability — hysteresis delays + setpoint smoothing.

The v1.7 ``decide() → actuate()`` pipeline replaced the legacy
``_execute_ev_control`` solar path and silently dropped its stability
layer (v1.7.1-beta.14). The ``ev_*`` stability config keys kept
existing but nothing read them on the new path — the only surviving
guard was the 2-cycle IDLE debounce in ``actuate``.

RienduPre's #461 logs show both consequences: the contactor cycling
every ~20 s as solar hovered around the 6 A minimum, and the commanded
current bouncing until the car declared the supply unreliable and
ended the session itself.

This module reintroduces the full layer as a stateful filter between
``decide()`` and ``actuate()``:

* **Layer 1 — median smoothing** (``ev_surplus_smooth_window``,
  default 5 cycles): the per-cycle target current stream is
  median-filtered BEFORE any start/stop logic, so a single-cycle
  inverter flicker (Huawei observed 8 kW → 0 W → 8 kW) never becomes
  a decision at all.
* **Layer 2 — delta guard** (``ev_min_change_amps``, default 2 A):
  sub-threshold changes keep the previous setpoint.
* **Layer 3 — time debounce** (``ev_min_change_interval_sec``,
  default 30 s): at most one setpoint CHANGE per window. (Layer 5,
  the heartbeat re-send, lives in ``devices.base._set_current`` #392.)
* **Ramp limit** (``ev_ramp_rate_amps``, default 2 A): mid-session
  adjustments move at most ±ramp per change; a session cold-starts at
  minimum current (the 2026-05-31 PROD grid-overshoot fix) and climbs.
* **Enable delay** (``ev_enable_delay_seconds``, default 60 s): a
  start needs the (smoothed) surplus to hold continuously first.
* **Disable delay** (``ev_disable_delay_seconds``, default 180 s — evcc
  disable.delay = 3 min): a (smoothed) deficit must persist before the
  stop; meanwhile the charger ramps down to and holds minimum current.

Timing semantics use separate pv enable/disable persistence timers.
The disable semantics deliberately *improve on* the legacy path, which
measured from session START (a minimum-run time): once a session was
older than the window, a single-cycle cloud dip stopped it instantly.
Here the stop is gated on **deficit persistence**, which protects the
contactor for the whole session.

Scope: daytime surplus modes only (``solar_only`` / ``min_plus_solar``
/ ``solar_plus_cheap``). Night floors, ``always_max``, OFF/DISABLE
and disconnected EVs pass through untouched — stopping for safety or
user intent must never be delayed or smoothed.
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Dict, List, Optional, TYPE_CHECKING, Any, cast

from ..const import (
    DEFAULT_EV_DISABLE_DELAY_SEC,
    DEFAULT_EV_ENABLE_DELAY_SEC,
    DEFAULT_MAX_CHARGING_CURRENT,
)
from . import reason_codes as RC
from .charger_types import ChargerDecision, ChargerIntent, ChargerView, rewrite
from .decide import effective_min_amps

if TYPE_CHECKING:  # pragma: no cover
    from .charger_adapters.base import ChargerAdapter

_LOGGER = logging.getLogger(__name__)

# Modes whose DAY decisions are surplus-driven and therefore flicker
# with the solar signal. Night decisions (floors, cheap windows) and
# always_max are deliberate, not flicker — they bypass the filter.
SURPLUS_DAY_MODES = frozenset({
        "solar_only", "solar_plus_battery", "min_plus_solar",
        "solar_plus_cheap",
    })

# (#1528) One definition: ``consts/core.py`` holds the numbers (60 s, 180 s).
DEFAULT_ENABLE_DELAY_S = DEFAULT_EV_ENABLE_DELAY_SEC   # evcc enable.delay = 1 min
DEFAULT_DISABLE_DELAY_S = DEFAULT_EV_DISABLE_DELAY_SEC  # evcc disable.delay = 3 min (was 300)
# Stability defaults — evcc-aligned (#546). evcc does NOT freeze the current;
# it TRACKS surplus each control cycle and only writes on a meaningful change
# (whole-amp rounding + a small tolerance), with 1-min start / 3-min stop
# delays. It doesn't flap because the box holds the offered current — so once
# SEM's failsafe is persisted (Phase A: the box no longer reverts to its 6 A
# floor), a steady-needing car (Zoe) charges THROUGH smooth changes, and the
# old long "freeze" is unnecessary. So: track on a ~30 s cadence, only for a
# ≥2 A move, over a 5-cycle median (rejects single-cycle spikes). The deadband
# + median are the anti-flap, not a multi-minute hold. Peak management still
# overrides and reduces promptly (15-min peak window leaves ample headroom).
DEFAULT_SMOOTH_WINDOW = 5
DEFAULT_MIN_CHANGE_AMPS = 2
DEFAULT_MIN_CHANGE_INTERVAL_S = 30  # evcc-style cadence (was 90)
DEFAULT_RAMP_AMPS = 2

# #461 part 2 — deep-deficit escape from the disable hold. The 300 s
# disable delay is designed to BRIDGE a transient dip — a passing cloud
# that drops solar from 8 kW to 3 kW for a minute while the EV wants 4 —
# by holding minimum current rather than cycling the contactor. But when
# solar is genuinely ~0 (dusk, heavy overcast, the is_night flag not yet
# flipped), there is nothing to bridge TO: that held minimum current is
# pulled entirely from the home battery and the grid. RienduPre's PROD
# logs caught exactly this — solar=0 W, the hold commanding 9 A, the car
# flapping 4.35 kW↔0.12 kW while the battery drained at 5 kW and the grid
# imported 1.7 kW, for the full five-minute window, every window.
#
# So we split the deficit: a TRANSIENT deficit (solar still meaningful,
# >= min_solar_w) keeps the full bridge; a DEEP deficit (solar below
# min_solar_w — the same "no meaningful solar" threshold solar_only's
# decide() idles on) gets only a short grace before a hard stop. The
# grace (not an instant stop) absorbs a single-cycle inverter flicker to
# 0 W (Huawei observed 8 kW → 0 W → 8 kW) so a momentary zero doesn't
# end a real daytime session — it must persist past the grace first.
DEFAULT_DEEP_DEFICIT_GRACE_S = 45

_CHARGE_INTENTS = (ChargerIntent.CHARGE_AT_AMPS, ChargerIntent.CHARGE_MAX)

#: (#1469) Day charges the GRID funds by decision: the "no cheaper hour"
#: step and the thin-sun top-up. A grid-funded charge has no solar deficit
#: to bridge — like a night verdict its amps are steady by construction, so
#: the median and the solar-deficit stop timer do not apply to it.
_GRID_FUNDED_CODES = frozenset({RC.CHARGER_NO_CHEAPER_HOUR,
                                RC.CHARGER_SUN_PLUS_GRID})

# Grace after the gentle min-current start before escalating to the
# ``initial_current`` start-kick when the car still isn't drawing. Some
# vehicles (e.g. a 3-phase EV that needs ~9 A to begin the handshake)
# never latch a 6 A offer; SEM starts gently to avoid the documented
# KEBA cold-start grid overshoot, then — only if no current flows —
# bumps to the higher start-amps to force the latch. Short enough to
# beat the stall detector's refusal (~90 s); long enough to let a
# slightly slow but normal car draw at the minimum first.
START_KICK_GRACE_S = 20.0

# Amps to raise the start offer by each grace when a car won't latch at the
# minimum. SEM climbs min → min+step → … until the car draws, then settles
# back to the target. Auto-discovers a fussy car's latch current, no knob.
START_KICK_STEP_A = 2

# Ceiling for the start escalation. Bounded WELL below the charger max so a
# car that suddenly accepts a high offer can't spike the grid, and a
# car that keeps declining is never held at 32 A. Known fussy cars latch
# under this (a Renault Zoe begins at ~9-10 A). The escalation actually climbs to
# ``max(target_current, START_KICK_MAX_A)`` so a high deadline target is
# still reachable.
START_KICK_MAX_A = 10

# After holding the escalation ceiling this long with the car still drawing
# nothing, conclude it won't latch (the car is declining, or needs more
# than we'll safely offer) and stop offering — let decide()/the stall detector own the
# refusal instead of holding a high current forever.
START_KICK_GIVEUP_S = 90.0

# #610 — declined-start offer backoff. A single give-up re-armed as soon
# as the surplus persisted again, which against a car that keeps declining
# produced continuous kick-ladder chatter all afternoon (PROD 2026-07-18:
# car at 100 %, kWh-target mode, no vehicle SOC sensor — UDP set_current
# noise against a BMS that kept declining). After this many CONSECUTIVE
# no-latch give-ups the offers stop for FULL_CAR_BACKOFF_S, ended early
# by a real draw (car accepts again, e.g. after preconditioning) or by
# an unplug / mode change / DISABLE. Per the #440 truth model the
# estimated SOC still never gates charging — this tunes the RETRY
# CADENCE only.
#
# (#983) The CONSTANT keeps #610's name; the SENTENCE no longer does.
# "Full" was never observable here — a car at its ceiling is stopped by
# #548 in ``decide`` and never reaches this ladder — so every give-up
# that got as far as printing it was guessing, and RienduPre's car was
# at 54 % against an 80 % target while SEM called it full.
FULL_CAR_GIVEUP_STREAK = 3
FULL_CAR_BACKOFF_S = 1200.0
# (#1011) The wait GROWS with the refusals: 20 → 40 → 80 min, capped. A
# fixed 20 min offered a full car a 2-minute ladder three times an hour
# all day (PROD 27.09.2026: 14 current writes an hour to the box, every
# hour from sunrise). Same doubling the stop-war ceasefire uses. Reset by
# a real draw, an unplug, a mode change or DISABLE — unchanged.
FULL_CAR_BACKOFF_MAX_FACTOR = 4

# Once a car has drawn, treat a low/zero power reading as a transient and
# HOLD the steady current for this long before concluding it really stopped.
# Bridges the brief 0 W blips that would otherwise trigger a re-start at a
# different current — the change that makes a Zoe drop the session. Longer
# than a couple of cycles, shorter than a real "car finished / unplugged".
LATCH_HOLD_S = 60.0

# (#975) The per-plug-in INTERRUPTION BUDGET. Every guard above bounds how
# FAST SEM may stop — the median, the deadband, the disable delay, the
# post-stop settle. None of them bounds how OFTEN, and some chargers count
# exactly that: @hoyte's Zaptec Go 2 locks itself out with an error after too
# many session interruptions, and a cloudy day's surplus flicker spends that
# budget in an afternoon (measured on SEM's own loop: 6-8 stops an hour,
# ~30 on a charger driven by a current number alone).
#
# So the hysteresis GROWS with the churn it has already caused: after this
# many stops in one plug-in, each further stop widens the enable delay and
# the TRANSIENT bridge by ``SESSION_CHURN_PER_STOP``, to a ceiling. A
# charger that flaps once or twice an hour never notices; one that is being
# interrupted every few minutes ends up bridging through the clouds instead,
# which is what @hoyte asked for ("allow a bit more slack ... and when
# turning off leave it off for a longer period").
#
# Deliberately NOT applied to the STRUCTURAL stop (#461): when the sun is
# genuinely gone there is nothing to bridge to, and stretching that hold
# would import grid to hold a contactor closed — the exact defect #461 fixed
# on @RienduPre's PROD. Slack is for flicker, never for nightfall.
SESSION_STOP_BUDGET = 4
SESSION_CHURN_PER_STOP = 0.5
SESSION_CHURN_MAX = 4.0


def _meanwhile(decision: ChargerDecision) -> str:
    """(#983) What a stand-down COSTS, on the surface that announces it.

    Class 82's sweep question — *for every place SEM decides to stop acting,
    what is still running while it holds back, and who can see it?* — was
    answered "nothing" for this give-up, because the car is not drawing. The
    other half of the answer is RienduPre's #983: the surplus SEM had already
    sized for that car keeps arriving and SEM stops offering it, for twenty
    minutes at a time, all afternoon. So the line that announces the hold
    carries the number the hold is about.

    It reports the OFFER and nothing about its funding — not "surplus", not
    "exported". ``budget_w`` is what ``decide`` sized for THIS car, and the
    reviewer's two counterexamples show why the word matters: at night under a
    peak clamp it is grid headroom (``decide.clamp_to_peak_slot``), and in
    Zone 3/4 it is solar PLUS the pack's assist share (``assist_w``). Calling
    either "surplus going to the grid" would be this very class, committed by
    its own fix. What SEM knows here is that it sized a number and is not
    offering it; where those watts go is another scope's reading.

    Rounded to 100 W like every other watt in a reason string (``decide._cw``),
    so a steady hold does not rewrite the sensor every cycle, and non-finite
    input is swallowed INSIDE the guard — a text helper must never raise into
    the control path it decorates.
    """
    try:
        watts = float(getattr(decision, "budget_w", 0.0) or 0.0)
        if watts <= 0.0:
            return ""
        rounded = int(round(watts / 100.0) * 100)
    except (TypeError, ValueError, OverflowError):
        return ""
    return f"; SEM is withholding the {rounded}W it had sized for this car"


def _dark_inputs_phrase(view: ChargerView) -> str:
    """Name the reads that actually went dark this cycle (#992, class 99).

    ``inputs_degraded`` is raised by three different gates: an entity that
    will not read, a battery power no battery could produce (#902), and a
    solar zero the energy balance refutes (#988). This verdict used to say
    "sensor unavailable" for all three — and two of them are sensors that
    answered perfectly well with a number SEM chose to disbelieve, so the
    reader went hunting for a broken entity that was fine. #988 added one
    of those two the week this was written.

    Falls back to the honest general phrase when the names did not travel,
    rather than to the specific claim that was wrong.
    """
    names = tuple(getattr(getattr(view, "fleet", None), "dark_inputs", ()) or ())
    if not names:
        return "a steering read came back dark"
    return f"{', '.join(names)} read dark"



def _wait_until_steady(decision: ChargerDecision) -> ChargerDecision:
    """(#1596) A charge decision for a car that does not draw, in the
    "charge not wanted" path: the wait the start rules would have given.
    The reason names the cause; the caller checked the two conditions."""
    return cast("ChargerDecision", rewrite(
        decision, intent=ChargerIntent.IDLE, commanded_amps=0,
        # CAUSE: the caller stands in the ``not charge_wanted`` path (the
        # smoothed offer is below the minimum), this cycle's decision is a
        # charge and the car does not draw: an offer that is not steady.
        reason=(f"stability: offer not steady yet — no start — "
                f"{decision.reason}"),
        reason_code=RC.CHARGER_WAIT_STEADY, reason_params={},
    ))


def _start_code(decision: ChargerDecision) -> str:
    """(#1472) The code a start (and its start-up kick) carries: the code of
    the decision that asked for the charge. The ladder only says HOW it
    starts (the text); WHY is the decision's. ``charger_start`` only for a
    decision that carries no code — the decisions list read "SEM starts
    charging the car." for a start that was really "no later hour is
    cheaper" (PROD 06.12)."""
    return str(getattr(decision, "reason_code", "") or "") or RC.CHARGER_START


def _start_params(decision: ChargerDecision) -> dict[str, Any]:
    """(#1472) The params that go with :func:`_start_code`: the asking
    decision's own, or none for the bare ``charger_start``."""
    if not getattr(decision, "reason_code", ""):
        return {}
    params = getattr(decision, "reason_params", None)
    return dict(params) if isinstance(params, dict) else {}


class ChargeStability:
    """Per-charger smoothing + enable/disable delay state.

    One instance lives on the coordinator; all state is keyed by
    charger id so multi-charger fleets get independent windows and
    timers (pinned by ``test_multi_charger_control`` for the legacy
    path — same contract here).
    """

    def __init__(self) -> None:
        self._surplus_since: Dict[str, float] = {}
        self._deficit_since: Dict[str, float] = {}
        self._deep_deficit_since: Dict[str, float] = {}
        self._amps_history: Dict[str, List[int]] = {}
        self._last_amps: Dict[str, int] = {}
        self._last_change_ts: Dict[str, float] = {}
        # When the current start step began (times the auto-escalation), and
        # the current start offer being climbed toward a latch.
        self._start_since: Dict[str, float] = {}
        self._start_offer: Dict[str, int] = {}
        # (#893) The car's DEMONSTRATED latch floor for this session. The
        # start ladder climbs until the car draws, then settles back to the
        # budget minimum — assuming a latched car keeps drawing there. A
        # fussy vehicle does not (live on .175, 01.09: latched and drew
        # 3.1 kW at 8 A, refused 6 A at 0.13 kW standby), so every settle
        # re-ran the whole cycle: ladder up, draw, settle, un-latch — a
        # contactor click every ~3 minutes for as long as the budget sat
        # under the car's floor. Un-latching after a settle to LOWER amps
        # teaches the floor (= the amps it was last drawing at); a draw at
        # lower amps decays it; a disconnect clears it (new car, new floor).
        self._car_floor_a: Dict[str, int] = {}
        self._draw_amps: Dict[str, int] = {}
        # Last time the car was observed drawing — latch hysteresis.
        self._latched: Dict[str, float] = {}
        # #610 — consecutive no-latch give-ups and the full-car backoff
        # deadline (monotonic). Deliberately NOT cleared by _reset(): the
        # give-up path itself calls _reset, and the whole point is that
        # the streak/backoff survive it. Cleared by a real draw, by the
        # out-of-scope branch (unplug / mode change / DISABLE), or expiry.
        # (#975) Stops SEM has commanded in THIS plug-in, per charger. Not
        # cleared by _reset() (a stop calls it) and not by a mode change —
        # the charger's own interruption counter does not reset for either.
        # Only a disconnect starts a fresh budget.
        self._session_stops: Dict[str, int] = {}
        self._giveup_streak: Dict[str, int] = {}
        self._giveup_backoff_until: Dict[str, float] = {}
        # Set when the disable-bridge STOPS. While present, an IDLE decision is
        # honoured as-is and the bridge does NOT re-engage even if the car is
        # still drawing (actuator lag) — closes the bounded re-engagement the
        # latch-clear alone leaves. Cleared on a genuine no-draw or a real
        # CHARGE (#461 / PROD 2026-06-27 re-engagement loop).
        self._stopped_at: Dict[str, float] = {}
        # #552 — session OWNERSHIP. Chargers whose current session was started
        # by THIS filter (every charge-commit passes through ``_commit_amps``).
        # The deficit-bridge/hold below only ever engages for owned sessions:
        # a draw SEM didn't command (KEBA auto-start at its stored setpoint,
        # #315) must NOT be adopted and held — that converted "police the
        # rogue draw" into "endorse it at min amps for the grace window",
        # draining the home battery in ~90 s bursts every car-retry (PROD
        # 2026-07-02, solar_only after sunset). Ownership is stability-local
        # on purpose: ``adapter.last_intent`` can go stale (a stability stop
        # that lands while the car happens to blip 0 W never reaches the
        # adapter, leaving last_intent=CHARGE forever).
        self._sem_session: set[str] = set()
        # (#1069) Chargers inside a PEAK pause: the slot guard had no room
        # for the minimum. Kept until the car runs again or the mode itself
        # says idle, so the restart waits the enable delay in ANY mode —
        # the one stability rule for surplus and peak.
        self._peak_wait: set[str] = set()
        # (#1596) Chargers whose running car was kept for a cycle by
        # ``_not_steady`` without becoming this filter's session: the kept
        # current is remembered so the way up is a ramp, and forgotten on
        # the next idle decision.
        self._kept: set[str] = set()
        # (#1612) Chargers whose last answer from this filter was not a
        # charge. ``adapter.last_intent`` is what the box was last TOLD, and
        # an idle for a car that draws nothing is never told: the reconciler
        # has nothing to stop. Read as "SEM still commands a charge", the
        # next cycle held a session this filter had just ended — the peak
        # pause held 8 A "before stop", the floor guard said idle, and every
        # flip was a new START (a full car, PROD 02.01.2027: 9 in 23 min).
        self._said_idle: set[str] = set()

    # ------------------------------------------------------------------ #
    # Restart-safe timer persistence (#589)                               #
    # ------------------------------------------------------------------ #

    def snapshot_timers(self, now_mono: float) -> dict[str, Any]:
        """Return elapsed-seconds for each per-charger timer dict.

        Encodes the ELAPSED time (``now_mono - stamp``) rather than the
        raw monotonic stamp so the snapshot is clock-independent — it
        survives an HA restart whose ``time.monotonic()`` begins near 0.

        Only finite, non-negative elapsed values are emitted; negative
        values (clock skew / future stamp) are silently dropped so a
        corrupt snapshot cannot mis-arm a stop on restore.

        The six timer dicts covered: ``deficit``, ``deep_deficit``,
        ``surplus``, ``start``, ``latched``, ``stopped_at``.
        """
        def _elapsed(d: Dict[str, float]) -> Dict[str, float]:
            out = {}
            for cid, stamp in d.items():
                elapsed = now_mono - stamp
                if 0.0 <= elapsed < float("inf"):
                    out[cid] = elapsed
            return out

        return {
            "deficit": _elapsed(self._deficit_since),
            "deep_deficit": _elapsed(self._deep_deficit_since),
            "surplus": _elapsed(self._surplus_since),
            "start": _elapsed(self._start_since),
            "latched": _elapsed(self._latched),
            "stopped_at": _elapsed(self._stopped_at),
            # #610 — the declined-start backoff survives a restart: the streak as-is,
            # the deadline as REMAINING seconds (it's a future deadline, not
            # an elapsed timer, so the _elapsed shape doesn't fit).
            # (#975) the plug-in's interruption budget — a restart is not a
            # new plug-in, and the charger's own counter did not reset either.
            "session_stops": dict(self._session_stops),
            "giveup_streak": dict(self._giveup_streak),
            "giveup_backoff_remaining": {
                cid: bu - now_mono
                for cid, bu in self._giveup_backoff_until.items()
                if bu - now_mono > 0.0
            },
        }

    def restore_timers(self, saved: Any, now_mono: float) -> None:
        """Rebase persisted elapsed-seconds back onto the current monotonic clock.

        The rebase formula is: ``stamp = now_mono - elapsed``, so that
        ``now_mono - stamp == elapsed`` — the countdown resumes from
        exactly where it was at snapshot time.  We deliberately do NOT
        add downtime (the HA restart gap) — a deep-deficit countdown
        that was 40 s old before restart is still 40 s old after, which
        means a charger that was about to be stopped will be stopped
        promptly rather than being granted a full fresh grace window that
        would drain the battery.

        Guards:
        * ``elapsed < 0`` — impossible (clock moved backward), skip.
        * ``elapsed > 86400`` (24 h) — stale blob or clock jump; skip to
          avoid mis-arming a stop that should have resolved long ago.
        * Malformed input (non-dict, missing keys, non-numeric values) —
          logged at DEBUG and silently ignored; never raises.
        """
        _MAX_ELAPSED_S = 86_400.0

        if not isinstance(saved, dict):
            _LOGGER.debug("restore_timers: saved is not a dict (%r), skipping", type(saved))
            return

        _map: dict[str, Dict[str, float]] = {
            "deficit": self._deficit_since,
            "deep_deficit": self._deep_deficit_since,
            "surplus": self._surplus_since,
            "start": self._start_since,
            "latched": self._latched,
            "stopped_at": self._stopped_at,
        }

        for key, target in _map.items():
            blob = saved.get(key)
            if not isinstance(blob, dict):
                continue
            for cid, elapsed in blob.items():
                try:
                    elapsed_f = float(elapsed)
                except (TypeError, ValueError):
                    _LOGGER.debug(
                        "restore_timers[%s][%s]: non-numeric elapsed %r, skipping",
                        key, cid, elapsed,
                    )
                    continue
                if elapsed_f < 0.0 or elapsed_f >= _MAX_ELAPSED_S:
                    _LOGGER.debug(
                        "restore_timers[%s][%s]: elapsed %.1f s outside valid range "
                        "[0, %.0f], skipping",
                        key, cid, elapsed_f, _MAX_ELAPSED_S,
                    )
                    continue
                target[cid] = now_mono - elapsed_f

        # #610 — declined-start backoff round-trip. Streak: plain ints. Deadline:
        # persisted as REMAINING seconds, rebased to now + remaining (same
        # no-downtime-credit philosophy as the elapsed timers — a backoff
        # with 10 min left before restart has 10 min left after). Bounds
        # guard against stale/corrupt blobs.
        # (#975) the plug-in's interruption budget, same shape. A restart is
        # not a new plug-in: the charger's own counter did not reset, so
        # neither does ours. Bounded against a stale blob.
        stops = saved.get("session_stops")
        if isinstance(stops, dict):
            for cid, n in stops.items():
                try:
                    n_i = int(n)
                except (TypeError, ValueError):
                    continue
                if 0 < n_i <= 1000:
                    self._session_stops[str(cid)] = n_i
        streaks = saved.get("giveup_streak")
        if isinstance(streaks, dict):
            for cid, n in streaks.items():
                try:
                    n_i = int(n)
                except (TypeError, ValueError):
                    continue
                if 0 < n_i <= 1000:
                    self._giveup_streak[str(cid)] = n_i
        remaining = saved.get("giveup_backoff_remaining")
        if isinstance(remaining, dict):
            for cid, rem in remaining.items():
                try:
                    rem_f = float(rem)
                except (TypeError, ValueError):
                    continue
                # (#1011) the wait can be up to the capped factor now; a
                # bound at the base value silently dropped a 40/80-minute
                # deadline on restart and the ladder fired at once.
                if 0.0 < rem_f <= FULL_CAR_BACKOFF_S * FULL_CAR_BACKOFF_MAX_FACTOR:
                    self._giveup_backoff_until[str(cid)] = now_mono + rem_f

    def _reset(self, cid: str) -> None:
        self._surplus_since.pop(cid, None)
        self._deficit_since.pop(cid, None)
        self._deep_deficit_since.pop(cid, None)
        self._stopped_at.pop(cid, None)
        self._amps_history.pop(cid, None)
        self._last_amps.pop(cid, None)
        self._last_change_ts.pop(cid, None)
        self._start_since.pop(cid, None)
        self._start_offer.pop(cid, None)
        self._latched.pop(cid, None)
        self._sem_session.discard(cid)
        self._kept.discard(cid)

    def restart_condition_timers(self, cid: str) -> None:
        """(#1479) Start the surplus, deficit and start-grace timers again.

        For cycles the layer did not watch: while a yielded charger's signal
        is not read yet. A timer restored at the start would keep ageing
        with nobody looking, and the first cycle SEM steers would read an
        old deficit as one held for the whole delay. The backoff, give-up
        streak and last stop stay: they are facts, not watched conditions.
        """
        self._surplus_since.pop(cid, None)
        self._deficit_since.pop(cid, None)
        self._deep_deficit_since.pop(cid, None)
        self._start_since.pop(cid, None)

    def adopt(self, cid: str, amps: int, now: float) -> None:
        """(#1538) Take a running session over after a restart, as if this
        layer had held ``amps`` all along: SEM ran it before, so its stop
        delay applies again once SEM decides."""
        self._surplus_since.pop(cid, None)
        self._deficit_since.pop(cid, None)
        self._deep_deficit_since.pop(cid, None)
        self._stopped_at.pop(cid, None)
        self._amps_history[cid] = [amps] * DEFAULT_SMOOTH_WINDOW
        self._latched[cid] = now
        self._commit_amps(cid, amps, now)

    def stand_aside(self, cid: str) -> None:
        """Forget this charger's start offers, as a mode change does.

        Also (#1391) every cycle that another party steers the charger and
        SEM yields: SEM sends nothing then, so a car that does not draw has
        declined nobody. A start ladder kept running would arm the #610
        backoff, and the hand-back would open with "the car did not start".
        The plug-in's interruption count (#975) stays: the box's own
        counter does not reset either.
        """
        self._reset(cid)
        self._peak_wait.discard(cid)
        self._giveup_streak.pop(cid, None)
        self._giveup_backoff_until.pop(cid, None)
        self._car_floor_a.pop(cid, None)   # (#893) new plug, new floor
        self._draw_amps.pop(cid, None)
        self._said_idle.discard(cid)       # (#1612) SEM steers it no more

    def _commanded(self, cid: str, adapter: "ChargerAdapter",
                   now: float) -> bool:
        """(#1612) Does SEM command a charge on this charger now?

        The box's last command was a charge AND this filter's last answer
        was one too. An idle this filter gave after that command is SEM's
        word, whether or not the reconciler had to send it. A car seen
        drawing inside the latch hold still counts (review): a night plan's
        one idle cycle is not sent either, and its running car must not be
        started again at the minimum. The floor guard and the give-up clear
        that latch with ``_reset``."""
        if getattr(adapter, "last_intent", None) not in _CHARGE_INTENTS:
            return False
        if cid not in self._said_idle:
            return True
        seen = self._latched.get(cid)
        return seen is not None and (now - seen) <= LATCH_HOLD_S

    def session_churn_factor(self, cid: str) -> float:
        """(#975) How much this session's own churn has widened the delays.

        1.0 until the budget is spent, then ``SESSION_CHURN_PER_STOP`` per
        further stop, capped at ``SESSION_CHURN_MAX``. Public so the observer
        surface and the tests can read the same number the filter applies.
        """
        over = max(0, int(self._session_stops.get(cid, 0)) - SESSION_STOP_BUDGET)
        return min(SESSION_CHURN_MAX, 1.0 + over * SESSION_CHURN_PER_STOP)

    def _median_amps(self, cid: str, raw_amps: int, window: int) -> int:
        """Layer 1 — rolling median of the raw target-amps stream.

        Median, not mean: a single-cycle flicker is dropped entirely
        rather than halved. For even-length windows the UPPER of the
        two centre values is used — biases toward the recent/higher
        sample, the safe direction for a charge controller (legacy
        ``_smooth_solar_budget`` contract).
        """
        window = max(1, int(window))
        hist = self._amps_history.setdefault(cid, [])
        hist.append(int(raw_amps))
        while len(hist) > window:
            hist.pop(0)
        ordered = sorted(hist)
        return ordered[len(ordered) // 2]

    def _commit_amps(self, cid: str, amps: int, now: float) -> None:
        if self._last_amps.get(cid) != amps:
            self._last_change_ts[cid] = now
        self._last_amps[cid] = amps
        self._kept.discard(cid)      # (#1596) the filter's own session now
        # #552 — every charge-commit flows through here (fresh start, start
        # kick, mid-session adjust, deficit hold), so this is the single
        # point where a session becomes SEM-owned.
        self._sem_session.add(cid)

    def filter(self, decision: ChargerDecision, view: ChargerView,
               adapter: "ChargerAdapter", **kwargs: Any) -> ChargerDecision:
        """Apply smoothing + enable/disable delays (see :meth:`_filter`).

        (#1612) Remembers whether its answer was a charge, so the next
        cycle knows what SEM last decided, not only what the box was last
        told (:meth:`_commanded`)."""
        out = self._filter(decision, view, adapter, **kwargs)
        if out.intent in _CHARGE_INTENTS:
            self._said_idle.discard(decision.charger_id)
        else:
            self._said_idle.add(decision.charger_id)
        return out

    def _filter(
        self,
        decision: ChargerDecision,
        view: ChargerView,
        adapter: "ChargerAdapter",
        *,
        enable_delay_s: float = DEFAULT_ENABLE_DELAY_S,
        disable_delay_s: float = DEFAULT_DISABLE_DELAY_S,
        smooth_window: int = DEFAULT_SMOOTH_WINDOW,
        min_change_amps: int = DEFAULT_MIN_CHANGE_AMPS,
        min_change_interval_s: float = DEFAULT_MIN_CHANGE_INTERVAL_S,
        ramp_amps: int = DEFAULT_RAMP_AMPS,
        deep_deficit_grace_s: float = DEFAULT_DEEP_DEFICIT_GRACE_S,
        now_ts: Optional[float] = None,
    ) -> ChargerDecision:
        """Apply smoothing + enable/disable delays to a surplus-mode
        day decision.

        Returns the decision unchanged when out of scope; otherwise a
        possibly-overridden decision whose reason names the active
        guard so the strategy sensor explains the hold (the #461
        "state says idle but EV draws 4.5 kW" confusion class).
        """
        cid = decision.charger_id
        now = now_ts if now_ts is not None else time.monotonic()
        # Day vs night differ ONLY in how the target current is decided
        # (solar surplus vs the night planner's deadline) and in the
        # day-only guards (surplus enable-delay, solar-deficit bridge).
        # The latch/hold/escalation below is SHARED — one charging
        # behaviour for both, so a fussy car (a Zoe that won't start at
        # 6 A) is handled identically day or night.
        # (#1069) A peak pause takes the same gate as a surplus deficit, in
        # every mode and by night too: stop after the user's disable delay,
        # restart after the enable delay. Outside the surplus modes nothing
        # else here changes — the case ends when the car runs again.
        if getattr(decision, "peak_paused", False):
            self._peak_wait.add(cid)
        elif decision.intent is ChargerIntent.IDLE:
            self._peak_wait.discard(cid)     # the mode's own idle, not ours
        peak = cid in self._peak_wait
        night = bool(view.fleet.is_night) and not peak
        if night:
            # (#1596) a day's keep is no ramp start for the night's plan
            self._forget_keep(cid)

        # (#975) This session's interruption budget widens the anti-flap
        # delays — the start delay and the TRANSIENT bridge only. The
        # structural grace below is untouched on purpose (#461).
        _churn = self.session_churn_factor(cid)
        enable_delay_s = float(enable_delay_s) * _churn
        disable_delay_s = float(disable_delay_s) * _churn

        # Out of scope → transparent. DISABLE (user off / self-resume
        # guard) and disconnects also clear all state: the next
        # session starts a fresh window with a cold history.
        # (#1153) An ABSENT car, not an unknown one: a charger with no plug
        # sensor reads "not connected" whenever it is not drawing, and
        # resetting on that would re-open a fresh start ladder every cycle.
        # Kept, the give-up streak and the #610 backoff bound the offers to
        # a possibly empty charger: a few short ladders, then one per
        # backoff period, ended at once by a real draw.
        car_absent = view.power.car_absent
        if (
            (view.mode not in SURPLUS_DAY_MODES and not peak)
            or car_absent
            or decision.intent is ChargerIntent.DISABLE
            or decision.intent is ChargerIntent.RELEASE   # (#898) hands-off
        ):
            # #610 — an unplug / mode change / DISABLE ends the full-car
            # backoff: a plug or user status change is exactly the signal
            # that should re-open start offers.
            self.stand_aside(cid)
            # (#975) A new PLUG-IN is a new interruption budget — and only a
            # plug-in. A mode change or a user OFF does not reset the
            # charger's own session counter, so it must not reset ours.
            if car_absent:
                self._session_stops.pop(cid, None)
            return decision

        cfg = view.config if isinstance(view.config, dict) else {}
        min_amps = max(
            effective_min_amps(cfg, 6),
            int(getattr(adapter, "min_current_a", 6) or 6),
        )
        # (#789) The old ``or 0`` here was never a default — it was the
        # sentinel for "config is silent, ask the hardware", which is what
        # the adapter branch is for. Spelled as a number it read like a
        # third opinion on the ceiling; spelled as a conditional the intent
        # is the code, and the only default left is the constant.
        _cfg_max = cfg.get("ev_max_current")
        max_amps = int(_cfg_max) if _cfg_max else int(
            getattr(adapter, "max_current_a", DEFAULT_MAX_CHARGING_CURRENT)
            or DEFAULT_MAX_CHARGING_CURRENT,
        )

        # Raw target this cycle: the decided amps for CHARGE, 0 for
        # IDLE. CHARGE_MAX (not produced by surplus modes, defensive)
        # maps to the ceiling.
        if decision.intent is ChargerIntent.CHARGE_MAX:
            raw_amps = max_amps
        elif decision.intent is ChargerIntent.CHARGE_AT_AMPS:
            raw_amps = int(decision.commanded_amps)
        else:
            raw_amps = 0

        # Layer 1 — the smoothed stream drives ALL start/stop logic,
        # exactly like the legacy path smoothed budget_w before the
        # threshold compare. A 1-cycle dip or spike never reaches the
        # timers below.
        med_amps = self._median_amps(cid, raw_amps, smooth_window)
        # (#905) A limit's cap is not a flicker for the median to out-vote:
        # one capped sample against a window of higher ones left "delta
        # guard — holding 14A" on the wire while the guard said 10 (PROD
        # 02.09 20:45:14). Take the capped value now and re-seat the window
        # on it, so the way back up starts from the cap, not from the past.
        if (getattr(decision, "capped_by_limit", False)
                and decision.intent is ChargerIntent.CHARGE_AT_AMPS
                and raw_amps < med_amps):
            med_amps = raw_amps
            hist = self._amps_history.get(cid)
            if hist:
                self._amps_history[cid] = [raw_amps] * len(hist)
        # (#907) At night the planner's verdict is steady by construction —
        # a deadline floor, a peak-managed rate, target reached. The median
        # exists for solar wobble; at night it only delays the planner's
        # own idle by half a window ("delta guard — holding 8A" on a
        # target-reached cycle, PROD 02.09 21:26). Honour the raw verdict.
        if night:
            med_amps = raw_amps
        # (#1469) a grid-funded day charge: its verdict is steady by
        # construction, as at night — no median, and no solar-deficit clock
        grid_funded = (decision.intent in _CHARGE_INTENTS
                       and decision.reason_code in _GRID_FUNDED_CODES)
        if grid_funded:
            med_amps = raw_amps
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
        charge_wanted = med_amps >= min_amps

        # "Charging" = the adapter last commanded a charge OR the EV is
        # measurably drawing (covers coordinator restarts mid-session,
        # where last_intent is None but power is real).
        # (#1612) …and only while this filter's own last answer was a charge:
        # its idle for a car that draws nothing never reaches the box.
        charging = (
            self._commanded(cid, adapter, now)
            or adapter.actual_charging(view.power)
        )
        drawing = adapter.actual_charging(view.power)
        if drawing:
            # #610 — the car accepted current again (e.g. after
            # preconditioning freed BMS headroom): end the backoff.
            self._giveup_streak.pop(cid, None)
            self._giveup_backoff_until.pop(cid, None)

        # (#818) A cycle that cannot SEE must not steer.
        #
        # When a shared input was unavailable, its number is the reader's
        # 0.0 fallback, so the surplus maths reads "no sun, no grid, no
        # battery" and would wind the car down — ~50 times a day on a
        # Huawei modbus install. SEM does not substitute a value for the
        # missing one (that is #741's frozen 8 A, #758's false measured
        # zero and #774's stale belief, all over again). It keeps doing
        # what it was already doing and waits for sight to return.
        #
        # Deliberately narrow:
        #   - only while actually CHARGING — starting needs positive
        #     evidence, and a blind cycle is not evidence;
        #   - only with a committed command to keep;
        #   - clamped to the live floor/ceiling first, because #741 is
        #     precisely a hold that preserved a floor-violating value;
        #   - DISABLE, disconnect and non-surplus modes never arrive here
        #     (returned above) — a stop must never wait for a sensor.
        # (#907) …and only by DAY. A night verdict — target reached, a
        # deadline floor, a planned wait — comes from the charger's own
        # counter and the planner; no blind modbus sensor can move it. Held
        # anyway, a night idle turned back into CHARGE on every dropout,
        # the reconciler's idle grace never completed, and the car drew
        # grid for minutes past its target (PROD 02.09). Same rule the
        # deficit bridge below already follows: the night planner owns
        # start/stop, honour whatever it decided.
        if view.fleet.inputs_degraded and charging and not night:
            held: float | None
            # (#1596) a car kept for one cycle is not a command to keep
            held = None if cid in self._kept else self._last_amps.get(cid)
            if held is not None:
                held = max(min_amps, min(max_amps, int(held)))
                # (#905) never above a limit's cap — a blind cycle may keep
                # a command, not overrule the peak guard that just lowered it.
                if (getattr(decision, "capped_by_limit", False)
                        and decision.intent is ChargerIntent.CHARGE_AT_AMPS
                        and int(decision.commanded_amps) < held):
                    held = max(min_amps, int(decision.commanded_amps))
                # Feed the smoothed stream too, so a dark stretch leaves no
                # hole for the median to snap through on recovery.
                self._median_amps(cid, held, smooth_window)
                self._commit_amps(cid, held, now)
                return cast("ChargerDecision", rewrite(
                    decision,
                    intent=ChargerIntent.CHARGE_AT_AMPS,
                    commanded_amps=held,
                    reason=(f"inputs degraded ({_dark_inputs_phrase(view)}) "
                            f"— holding {held}A"),
                    reason_code=RC.CHARGER_INPUTS_MISSING, reason_params={},
                ))

        # #610 — declined-start backoff gate. MUST sit ABOVE the ``charge_wanted``
        # split, not inside it. It has now moved twice, for two different
        # bypasses of the same shape (a guard on one branch, an unguarded
        # passthrough on the other):
        #   1. fresh-start-only → the ladder block bypassed it, because
        #      ``adapter.last_intent`` stays CHARGE_AT_AMPS across a give-up
        #      (the IDLE actuation is debounced), so the next cycle re-entered
        #      the ladder with freshly-reset state and climbed again.
        #      PROD 2026-07-19: armed 11:10:12, ladder restarted 11:10:42.
        #   2. inside ``charge_wanted`` → the NOT-wanted branch bypassed it.
        #      ``charge_wanted`` is the MEDIAN, which lags the raw decision by
        #      up to ``smooth_window - 1`` cycles: after two low-budget cycles
        #      the median reads below the floor while THIS cycle's decision is
        #      a real CHARGE, so control fell through to one of the three
        #      ``return decision`` passthroughs below (night / post-stop /
        #      #552 ownership) and the raw offer reached the charger unfiltered.
        #      PROD 2026-07-26, window armed 17:35:15-17:55:15: five decisions
        #      escaped (17:41:54 12A, 17:49:36 12A, 17:50:37 12A, 17:52:37 11A,
        #      17:52:47 11A) — recognisable in the log because their reason has
        #      NO ``stability:`` prefix. Trigger was the Huawei grid meter's
        #      single-sample dropouts oscillating the budget.
        # Gating on the RAW state (armed + not drawing) rather than on a
        # smoothed or branch-local one is what closes the class: there is no
        # longer a path from here to an actuation that skips it.
        # (#1596) That closed the passthroughs for the BACKOFF only. With no
        # backoff armed a charge still left through the three day exits —
        # every start after a few waiting cycles. They now go through
        # ``_not_steady``: a car that does not draw waits, a car that draws
        # is kept at the minimum. The night exit stays: by night the
        # smoothed value IS this cycle's, so the plan's own word passes.
        backoff_until = self._giveup_backoff_until.get(cid)
        if backoff_until is not None and not drawing:
            if now < backoff_until:
                return cast("ChargerDecision", rewrite(
                    decision,
                    intent=ChargerIntent.IDLE,
                    commanded_amps=0,
                    reason=(
                        f"stability: start backoff — car declined "
                        f"{self._giveup_streak.get(cid, 0)} start "
                        f"ladders; next offer in "
                        f"{max(0.0, backoff_until - now) / 60.0:.0f} min"
                        f"{_meanwhile(decision)} — {decision.reason}"
                    ),
                    reason_code=RC.CHARGER_CAR_DECLINED, reason_params={},
                ))
            self._giveup_backoff_until.pop(cid, None)

        if charge_wanted:
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
            self._stopped_at.pop(cid, None)  # a real charge ends the stop-settle
            target = max(min_amps, min(max_amps, med_amps))
            if getattr(decision, "peak_paused", False):
                # (#1568) The smoothed offer still reads the current of two
                # cycles ago, and this cycle's decision is a limit's pause:
                # no room for the minimum. Not a flicker to out-vote (#905):
                # the minimum now, through ``_adjust``'s limit clamp.
                target = min_amps
            if drawing:
                self._latched[cid] = now
                # (#893) remember the amps the car is ACTUALLY drawing at,
                # and let a draw at lower amps decay a learned floor.
                _drawn = int(self._last_amps.get(cid) or 0)
                if _drawn > 0:
                    self._draw_amps[cid] = _drawn
                    _f = self._car_floor_a.get(cid)
                    if _f is not None and _drawn < _f:
                        self._car_floor_a[cid] = _drawn
            else:
                # (#893) not drawing while the last recorded draw sat ABOVE
                # this cycle's target = the car told us its floor — both the
                # un-latch right after a settle to lower amps, and a stale
                # draw record from the previous same-plug session (each
                # give-up round used to re-poke 6 A and click the contactor;
                # re-flooring immediately keeps the whole night quiet).
                _ld = self._draw_amps.get(cid)
                if _ld and _ld > target:
                    self._car_floor_a[cid] = _ld
            _floor = self._car_floor_a.get(cid)
            if _floor and target < _floor and not drawing:
                # Offering sub-floor amps is a stop this car executes and a
                # click the contactor pays for; laddering back up just to
                # settle below the floor again is the churn. Hold off until
                # the budget clears the floor (or the night lane sizes it).
                # NEVER while the car is drawing: easing an active draw is
                # _adjust's job, and the ease-below-floor is the one probe
                # that lets the floor DECAY when the car's appetite changes.
                self._reset(cid)
                return cast("ChargerDecision", rewrite(
                    decision, intent=ChargerIntent.IDLE, commanded_amps=0,
                    # CAUSE: the guard above is `target < _floor and not
                    # drawing`, so both halves of this sentence — below the
                    # floor, and not currently drawing — are the branch's
                    # own condition.
                    reason=(
                        f"stability: budget {target}A is below this car's "
                        f"demonstrated {_floor}A latch floor — holding off "
                        f"instead of cycling the contactor (#893) — "
                        f"{decision.reason}"
                    ),
                    reason_code=RC.CHARGER_LOW_SUN, reason_params={},
                ))
            # Latch hysteresis: once a car has drawn, a single low/zero power
            # reading is almost always a transient (the car blips, a sensor
            # hiccup) — NOT a reason to re-start at a different current. Any
            # current change re-signals the pilot and many cars (Zoe) drop the
            # session on it, so a naive re-start oscillates forever. Hold the
            # steady current through dips up to LATCH_HOLD_S; only a sustained
            # outage past that falls through to a real re-start.
            held_recently = (
                cid in self._latched and (now - self._latched[cid]) <= LATCH_HOLD_S
            )
            if charging and (drawing or held_recently):
                self._surplus_since.pop(cid, None)
                if drawing:
                    self._peak_wait.discard(cid)   # (#1069) running again
                # First real draw of a SEM-initiated start → adopt the latch
                # current as the steady hold and anchor the debounce clock so
                # the existing ``ev_min_change_interval_sec`` holds it for a
                # full interval before ``_adjust`` eases toward the target.
                if cid in self._start_since:
                    self._start_since.pop(cid, None)
                    self._start_offer.pop(cid, None)
                    self._last_change_ts[cid] = now
                # ``_adjust`` ramp/delta/debounce keep changes rare and gentle.
                # During a dip (held_recently, not drawing) it re-sends the held
                # value — steady — because the target hasn't meaningfully moved.
                return self._adjust(
                    decision, cid, target, now,
                    min_change_amps=min_change_amps,
                    min_change_interval_s=min_change_interval_s,
                    ramp_amps=ramp_amps,
                )
            if not charging:
                # (#610 backoff is gated ABOVE, outside the charge_wanted
                # split — see the two-bypass note there.)
                # Fresh start (no prior charge command). Day waits for the
                # surplus to persist enable_delay_s (anti-flap); night starts
                # at once (the planner already decided). Begin gently at min;
                # the auto-escalation below climbs from here if no draw.
                since = self._surplus_since.setdefault(cid, now)
                held = now - since
                # (#1469) a grid-funded day start: the plan decided, as at
                # night — no surplus to wait for
                if night or grid_funded or held >= max(0.0, float(enable_delay_s)):
                    self._surplus_since.pop(cid, None)
                    self._peak_wait.discard(cid)   # (#1069) restart granted
                    # (#893) same as the ladder default: a known latch
                    # floor starts AT the floor, not at a min the car
                    # already refused. Guard above ensures target >= floor.
                    start_a = max(
                        min_amps,
                        min(max_amps, int(self._car_floor_a.get(cid, min_amps))),
                    )
                    self._start_since[cid] = now
                    self._start_offer[cid] = start_a
                    self._commit_amps(cid, start_a, now)
                    return cast("ChargerDecision", rewrite(
                        decision, intent=ChargerIntent.CHARGE_AT_AMPS,
                        commanded_amps=start_a,
                        reason=(f"stability: starting at {start_a}A "
                                f"(auto-raises if no draw) — {decision.reason}"),
                        reason_code=_start_code(decision),
                        reason_params=_start_params(decision),
                    ))
                return cast("ChargerDecision", rewrite(
                    decision, intent=ChargerIntent.IDLE, commanded_amps=0,
                    reason=(f"stability: surplus must hold {enable_delay_s:.0f}s "
                            f"before start ({held:.0f}s elapsed) — {decision.reason}"),
                    reason_code=RC.CHARGER_WAIT_STEADY, reason_params={},
                ))
            # Commanded a charge but the car is NOT drawing. Some
            # vehicles refuse a gentle 6 A handshake and need a brief
            # higher start-amps kick to latch ("Vehicle Start Amps" /
            # ``initial_current``). Hold the gentle current through a
            # short grace, then escalate to ``start_amps`` and keep it
            # until the car draws. A car that never draws is stopped by
            # the stall detector (ev_control), not here.
            # Commanded a charge but the car is NOT drawing. Most cars
            # draw at the minimum immediately; a fussy one (a Zoe needs
            # ~9-10 A to begin the handshake) won't. So if no current
            # flows after a short grace, automatically raise the offer one
            # step and wait again — climbing until the car latches, then
            # settling back to the minimum (the drawing branch above).
            # There is NO separate "start amps" knob: SEM discovers the
            # latch current itself, capped at the charger max. A car that
            # never draws is stopped by the stall detector (ev_control).
            # Bounded ceiling: never escalate past max(target, 10 A),
            # capped at the charger max. Protects the grid from a sudden
            # high-current latch and stops a refusing car being held at 32 A.
            kick_ceiling = min(max_amps, max(target, START_KICK_MAX_A))
            # (#893) A car that demonstrated a latch floor gets offered
            # that floor straight away — poking it at 6 A again is a
            # handshake we already know it refuses (one wasted grace
            # period per start, live on the 31.08 KEBA night). The floor
            # guard above guarantees target >= floor whenever we get here.
            _start_default = max(
                min_amps,
                min(kick_ceiling, int(self._car_floor_a.get(cid, min_amps))),
            )
            offer = int(self._start_offer.get(cid, _start_default))
            s0 = self._start_since.setdefault(cid, now)
            if offer < kick_ceiling and (now - s0) >= START_KICK_GRACE_S:
                offer = min(kick_ceiling, offer + START_KICK_STEP_A)
                self._start_offer[cid] = offer
                self._start_since[cid] = now  # restart the grace per step
            elif offer >= kick_ceiling and (now - s0) >= START_KICK_GIVEUP_S:
                # Held the ceiling, still no draw → the car won't latch.
                # Stop offering (don't sit at a high current); the stall
                # detector / planner own the refusal.
                self._reset(cid)
                # #610 — count consecutive give-ups; enough in a row means
                # the car keeps declining (why is its own to say, #983) →
                # long backoff before the next ladder (streak survives expiry, so a still-full
                # car re-arms after ONE further ladder, not three).
                streak = self._giveup_streak.get(cid, 0) + 1
                self._giveup_streak[cid] = streak
                backoff_note = ""
                if streak >= FULL_CAR_GIVEUP_STREAK:
                    factor = min(2 ** (streak - FULL_CAR_GIVEUP_STREAK),
                                 FULL_CAR_BACKOFF_MAX_FACTOR)         # (#1011)
                    backoff_s = FULL_CAR_BACKOFF_S * factor
                    self._giveup_backoff_until[cid] = now + backoff_s
                    backoff_note = (
                        f" — backing off {backoff_s / 60.0:.0f} min "
                        f"after {streak} declined ladders"
                    )
                return cast("ChargerDecision", rewrite(
                    decision,
                    intent=ChargerIntent.IDLE,
                    commanded_amps=0,
                    reason=(
                        # (#983) What SEM SAW, not what SEM guessed. "full/
                        # refusing" was a hypothesis printed as a finding —
                        # and one this branch can never have evidence for,
                        # because a car at its ceiling is stopped by #548
                        # in ``decide`` and never reaches the ladder at all.
                        # RienduPre read "full-car backoff" off a car his
                        # own dashboard showed at 54 % against an 80 %
                        # target (#983). The offer and the draw are the
                        # evidence; the cause is the car's to explain.
                        f"stability: no draw at {offer}A after escalation "
                        f"— the car did not accept the start (check its own "
                        f"charge limit / departure timer)"
                        f"{backoff_note}{_meanwhile(decision)} — "
                        f"{decision.reason}"
                    ),
                    reason_code=RC.CHARGER_CAR_DECLINED, reason_params={},
                ))
            self._commit_amps(cid, offer, now)
            if offer > min_amps:
                reason = (
                    f"stability: car not drawing — trying {offer}A to "
                    f"start (settles to {target}A) — {decision.reason}"
                )
            else:
                reason = (
                    f"stability: starting at {offer}A "
                    f"(auto-raises if no draw) — {decision.reason}"
                )
            return cast("ChargerDecision", rewrite(
                decision,
                intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=offer,
                reason=reason,
                reason_code=_start_code(decision),
                reason_params=_start_params(decision),
            ))

        # charge no longer wanted (smoothed target below the floor).
        self._surplus_since.pop(cid, None)
        self._start_since.pop(cid, None)
        self._start_offer.pop(cid, None)
        # NB: do NOT drop the draw latch here — the deficit-bridge below needs
        # it to survive a bursty car's blips (else the stop timer resets every
        # blip and never fires; PROD 2026-06-26). The bridge refreshes it on
        # each real draw and clears it on a genuine (no-draw) stop.
        if night:
            # Night: no solar-deficit bridge — the night planner owns the
            # start/stop decision (target reached, tariff wait, etc.). Honour
            # whatever it decided (IDLE here) without imposing the day's
            # deficit-persistence hold.
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
            return decision
        # Post-stop settle: once the bridge has STOPPED, honour the IDLE while
        # the car winds down. Without this, actuator lag (KEBA hasn't cut the
        # contactor yet, so the car still draws on the next cycle) re-stamps the
        # draw-latch and re-opens the hold — the bounded re-engagement the
        # latch-clear alone leaves (review finding, PROD 2026-06-27). When the
        # car has actually stopped drawing, finalize the genuine stop; a real
        # CHARGE clears this flag above so charging always resumes normally.
        if cid in self._stopped_at:
            if not adapter.actual_charging(view.power):
                self._stopped_at.pop(cid, None)
                self._latched.pop(cid, None)
                self._deficit_since.pop(cid, None)
                self._deep_deficit_since.pop(cid, None)
            return self._not_steady(
                decision, cid, drawing=drawing, min_amps=min_amps,
                max_amps=max_amps, now=now)   # (#1596)
        # #552 — OWNERSHIP GATE. The deficit-bridge below exists to protect a
        # session SEM STARTED from flapping on a transient dip. A draw SEM
        # never commanded (KEBA auto-starts at its stored setpoint when the
        # car retries, #315) is NOT a session to hold — bridging it rewrote
        # decide()'s correct IDLE into CHARGE_AT_AMPS min-amps, made the
        # reconciler formally START the rogue session (enable + failsafe-arm
        # + write), and drained the home battery into the car in ~90 s bursts
        # every ~10 min after sunset (PROD 2026-07-02, solar_only, SOC 99%).
        # Pass decide()'s IDLE through untouched: the reconciler's IDLE row
        # stops the un-owned draw. This also covers a coordinator restart
        # mid-deficit: an unknown session in deficit is stopped, not held —
        # policy (decide) says idle, and SEM cannot vouch for a session it
        # doesn't remember starting. (Restart mid-SURPLUS still adopts via
        # the charge_wanted branch above, unchanged.)
        # (#1069) A peak pause in a mode this filter does not own (always_max,
        # a night floor): the session is SEM's when SEM commanded the charge.
        # Without this the gate below passed the pause straight through and
        # the car stopped in one cycle — no disable delay at all.
        # (#1612) …while SEM still commands it: an idle this filter gave
        # last cycle (the latch floor, a give-up) ended that session.
        if peak and self._commanded(cid, adapter, now):
            self._sem_session.add(cid)
        if cid not in self._sem_session:
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
            self._latched.pop(cid, None)
            # (#1596) the waiting car's exit: a first offer came through
            # here as a charge, two cycles ahead of the start rules.
            return self._not_steady(
                decision, cid, drawing=drawing, min_amps=min_amps,
                max_amps=max_amps, now=now)
        # Smoothed deficit (day).
        # A bursty car (Zoe) blips ``charging`` False between pulses. Without
        # the latch, every blip reset the deficit timer (line below) so the
        # disable-bridge NEVER reached its threshold — the contactor stayed on
        # and the battery kept feeding the car below the buffer floor (PROD
        # 2026-06-26: timer cycled 170→99→20s, never 180s). Refresh the latch
        # whenever the car actually draws during the bridge (the charge-path
        # latch at line ~291 doesn't run here), then hold the deficit state
        # through a recent draw (LATCH_HOLD_S) so the bridge accumulates to its
        # stop instead of resetting on a transient blip. A car that genuinely
        # stops (no draw for LATCH_HOLD_S) still falls through to the reset.
        if adapter.actual_charging(view.power):
            self._latched[cid] = now
        held_recently = (
            cid in self._latched and (now - self._latched[cid]) <= LATCH_HOLD_S
        )
        if not charging and not held_recently:
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
            self._latched.pop(cid, None)  # genuine stop — drop the latch
            self._sem_session.discard(cid)  # #552 — session over
            return self._not_steady(
                decision, cid, drawing=drawing, min_amps=min_amps,
                max_amps=max_amps, now=now)   # (#1596)
        since = self._deficit_since.setdefault(cid, now)
        held = now - since

        # Transient dip vs structural stop is decided ONCE in decide()
        # (#461 single source of truth) and carried on ``decision.bridgeable``
        # — the bridge no longer re-derives solar / surplus / SoC / tariff
        # here (that duplication across engines was the bug class). A
        # STRUCTURAL idle (not bridgeable: sun gone, battery can't assist with
        # no real surplus, or a not-cheap tariff) gets only the short grace
        # (absorbs a single-cycle flicker) before a hard stop, so SEM doesn't
        # import grid. A TRANSIENT dip keeps the full disable-delay bridge so a
        # steady car (Zoe) doesn't flap. decide() already appended the
        # structural cause to ``decision.reason`` ("[structural: …]").
        short_grace = not decision.bridgeable
        if short_grace:
            deep_since = self._deep_deficit_since.setdefault(cid, now)
            deep_held = now - deep_since
        else:
            self._deep_deficit_since.pop(cid, None)
            deep_held = 0.0

        stop_for_short = short_grace and deep_held >= max(
            0.0, float(deep_deficit_grace_s),
        )
        if held >= max(0.0, float(disable_delay_s)) or stop_for_short:
            self._deficit_since.pop(cid, None)
            self._deep_deficit_since.pop(cid, None)
            self._amps_history.pop(cid, None)
            self._last_amps.pop(cid, None)
            self._last_change_ts.pop(cid, None)
            # DURABLE stop: drop the draw-latch too. Without this the bridge
            # re-engages in a loop (PROD 2026-06-27 history: hold → stop →
            # "holding 8A" again, forever). The car was still winding down
            # within LATCH_HOLD_S, so the next cycle saw held_recently=True,
            # skipped the genuine-stop return, re-entered the hold, and
            # re-offered min current — self-sustaining. The latch survives
            # blips DURING a hold; once we STOP it must clear.
            self._latched.pop(cid, None)
            # Arm the post-stop settle so actuator lag (car still drawing next
            # cycle) can't re-open the hold before KEBA cuts the contactor.
            self._stopped_at[cid] = now
            # (#975) …and spend one of this plug-in's interruptions. The count
            # is what widens the delays above on the next pass, so a charger
            # SEM keeps interrupting gets bridged instead of cycled.
            # (#1153) Not on a charger whose car is not known: a stop of an
            # offer nobody drew is no interruption of a session.
            if getattr(view.power, "plug_known", True):
                self._session_stops[cid] = self._session_stops.get(cid, 0) + 1
            # #552 — SEM ended this session; ownership ends WITH it. Without
            # this, a stability stop that lands while the car blips 0 W never
            # reaches the adapter (reconciler sees idle+no-draw → no-op), the
            # stale CHARGE last_intent kept ``charging`` True, and the bridge
            # re-entered from idle on the next cycle — the self-sustaining
            # burst loop.
            self._sem_session.discard(cid)
            if stop_for_short and peak:
                # (#1568) a peak pause the slot had no room to wait out: the
                # decision already says so, in the limit's own words
                return decision
            if stop_for_short:
                # Re-stamp so the strategy sensor shows SEM CHOSE to stop;
                # decision.reason already carries the structural cause.
                return cast("ChargerDecision", rewrite(
                    decision, intent=ChargerIntent.IDLE, commanded_amps=0,
                    # CAUSE: `stop_for_short` is this scope's own variable
                    # (short_grace and deep_held past the floor), so "not
                    # bridging" is the branch we are standing in. The
                    # STRUCTURAL half is not ours to assert — it is quoted
                    # verbatim from `decision.reason`, which is the layer
                    # that evaluated it.
                    reason=f"stability: structural idle — not bridging — "
                           f"{decision.reason}",
                    reason_code=RC.CHARGER_STOP_NOW,
                ))
            if decision.intent is ChargerIntent.IDLE:
                return decision
            return cast("ChargerDecision", rewrite(
                decision, intent=ChargerIntent.IDLE, commanded_amps=0,
                reason=f"stability: deficit persisted — {decision.reason}",
                reason_code=RC.CHARGER_DIP_STOP, reason_params={},
            ))
        # Hold the session: ramp down toward and hold minimum current
        # until the deficit outlives the disable window. (Transient dip,
        # or a deep deficit still inside its short grace.)
        last = self._last_amps.get(cid)
        hold = min_amps if last is None else max(min_amps, last - max(1, int(ramp_amps)))
        if peak and getattr(decision, "capped_by_limit", False):
            # (#1568, #905) a limit's pause is not a cloud to ease into: the
            # wait is held at the minimum from its first cycle. Every amp
            # above it is billed against a slot that has no room for six.
            hold = min_amps
        self._commit_amps(cid, hold, now)
        return cast("ChargerDecision", rewrite(
            decision,
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=hold,
            reason=(
                f"stability: deficit {held:.0f}s/{disable_delay_s:.0f}s — "
                f"holding {hold}A before stop — {decision.reason}"
            ),
            # (#1568) under a peak pause the cause is the house's limit, not
            # the sun: the car charges more slowly before it pauses
            reason_code=(RC.CHARGER_PEAK_SLOW if peak else RC.CHARGER_DIP_HOLD),
            reason_params={},
        ))

    def _forget_keep(self, cid: str) -> None:
        """(#1596) The keep was one cycle's word; nothing of it stays."""
        if cid in self._kept:
            self._kept.discard(cid)
            self._last_amps.pop(cid, None)
            self._last_change_ts.pop(cid, None)

    def _not_steady(
        self,
        decision: ChargerDecision,
        cid: str,
        *,
        drawing: bool,
        min_amps: int,
        max_amps: int,
        now: float,
    ) -> ChargerDecision:
        """(#1596) What a day exit of the "charge not wanted" path hands on.

        That path is taken on the SMOOTHED offer, which lags this cycle's
        decision by up to ``smooth_window - 1`` cycles. So the decision in
        hand can be a charge while the path says "not wanted". Handed on as
        it came, it reached the charger at once and at the offered current:
        no start delay, no lowest current, no ramp, no filter at all.

        An idle decision passes as it is. A charge decision is one of two:

        * the car does not draw: a START. It gets the wait the start rules
          would have given, and they start it once the offer is steady;
        * the car draws: not a start, it runs. A wait would be an idle the
          reconciler writes as a stop, and a start a minute later — a
          contactor cycle for a car that may stay on. It is kept for THIS
          cycle, at the current a start would give it (the minimum, or the
          floor this car showed, never above a limit's cap).

        The keep does NOT make the session this filter's own (#552): one
        good reading must not turn a draw SEM should stop into a session it
        holds for the stop delay, nor begin a pending stop's wait again.
        The next idle decision passes as idle, as before. Only when the
        smoothed offer agrees does the "charge wanted" path take the
        session, and it ramps from the kept current (``_kept``).
        """
        if decision.intent not in _CHARGE_INTENTS:
            self._forget_keep(cid)
            return decision
        if not drawing:
            return _wait_until_steady(decision)
        keep = max(min_amps,
                   min(max_amps, int(self._car_floor_a.get(cid, min_amps))))
        if (getattr(decision, "capped_by_limit", False)
                and decision.intent is ChargerIntent.CHARGE_AT_AMPS):
            # (#905) a limit's cap lands now, a learned floor or not
            keep = max(min_amps, min(keep, int(decision.commanded_amps)))
        if cid not in self._sem_session:
            # where the way up begins once the offer is steady: the ramp
            # starts here, not at the offered current
            self._kept.add(cid)
            self._last_amps[cid] = keep
            self._last_change_ts[cid] = now
        return cast("ChargerDecision", rewrite(
            decision, intent=ChargerIntent.CHARGE_AT_AMPS, commanded_amps=keep,
            # CAUSE: the guards above — this cycle's decision is a charge
            # and the car draws — and the caller's path: the smoothed offer
            # is below the minimum, so the offer is not steady yet.
            reason=(f"stability: offer not steady yet — keeping the running "
                    f"car at {keep}A — {decision.reason}"),
            reason_code=RC.CHARGER_HOLD_STEADY, reason_params={},
        ))

    def _adjust(
        self,
        decision: ChargerDecision,
        cid: str,
        target: int,
        now: float,
        *,
        min_change_amps: int,
        min_change_interval_s: float,
        ramp_amps: int,
    ) -> ChargerDecision:
        """Mid-session setpoint adjustment: ramp limit + delta guard +
        time debounce (Layers 2/3 + ramp). The returned decision is
        always CHARGE_AT_AMPS — re-sending an unchanged value is free
        (``_set_current`` dedups and heartbeats, #392)."""
        last = self._last_amps.get(cid)
        if last is None:
            # First filtered cycle of an already-running session
            # (restart / filter newly deployed): adopt the target.
            self._commit_amps(cid, target, now)
            if decision.intent is ChargerIntent.CHARGE_AT_AMPS \
                    and decision.commanded_amps == target:
                return decision
            return cast("ChargerDecision", rewrite(
                decision, intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=target,
                reason=f"stability: smoothed → {target}A — {decision.reason}",
                # (#1174) nothing ramps here: the target is adopted as is,
                # so the decision's own why stands
                reason_code=decision.reason_code,
            ))

        # (#905) A LIMIT lowering the current lands NOW. The ramp and the
        # debounce exist for the car's sake — steadiness on the way up and
        # on budget wobble. A slot-guard cap or a shed order is not a
        # preference: every cycle spent above it is billed. PROD 02.09: the
        # guard said 10 A at 20:45:14, the wire carried 14→12 A until
        # 20:47:44, and that slot set the month's peak.
        if getattr(decision, "capped_by_limit", False) and target < last:
            self._commit_amps(cid, target, now)
            if decision.commanded_amps == target \
                    and decision.intent is ChargerIntent.CHARGE_AT_AMPS:
                return replace(
                    decision,
                    reason=f"stability: limit clamp → {target}A — {decision.reason}",
                )
            return cast("ChargerDecision", rewrite(
                decision, intent=ChargerIntent.CHARGE_AT_AMPS,
                commanded_amps=target,
                reason=f"stability: limit clamp → {target}A — {decision.reason}",
                # (#1174) the limit's own code, set where capped_by_limit
                # was set (decide.py: the peak slot guard or the peak shed)
                reason_code=decision.reason_code,
            ))
        ramp = max(1, int(ramp_amps))
        ramped = max(last - ramp, min(last + ramp, target))
        suppressed = None
        if abs(ramped - last) < max(0, int(min_change_amps)):
            suppressed = "delta"
        else:
            last_change = self._last_change_ts.get(cid)
            if (
                last_change is not None
                and (now - last_change) < max(0.0, float(min_change_interval_s))
            ):
                suppressed = "debounce"
        amps = last if suppressed else ramped
        self._commit_amps(cid, amps, now)

        if amps == decision.commanded_amps \
                and decision.intent is ChargerIntent.CHARGE_AT_AMPS:
            return decision
        if suppressed:
            note = f"stability: {suppressed} guard — holding {amps}A"
        elif amps != target:
            note = f"stability: ramping {amps}A toward {target}A"
        else:
            note = f"stability: smoothed → {amps}A"
        return cast("ChargerDecision", rewrite(
            decision,
            intent=ChargerIntent.CHARGE_AT_AMPS,
            commanded_amps=amps,
            reason=f"{note} — {decision.reason}",
            reason_code=(RC.CHARGER_HOLD_STEADY if suppressed
                         else RC.CHARGER_RAMP),
        ))
