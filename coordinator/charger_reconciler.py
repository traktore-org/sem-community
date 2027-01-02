"""Charger state reconciler — desired-vs-observed convergence (#392).

The per-cycle imperative actuator (``actuate.py``) re-issued a hardware
command EVERY coordinator cycle regardless of whether anything changed —
the root cause of the recurring KEBA 6 A reverts and the 391× repeated
``keba.disable`` seen on PROD 2026-06-21. This module replaces that with
a reconciliation loop: compute the desired state, read the observed
state, emit only the actions needed to converge, and emit nothing when
already converged.

Design: docs/superpowers/specs/2026-06-21-charger-reconciler-design.md
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, List, Optional, Tuple, Any

from ..utils.log_gate import log_on_change
from .charger_types import ChargerDecision, ChargerIntent, ChargerPower
from .units import finite_float

if TYPE_CHECKING:
    from .charger_adapters.base import ChargerAdapter

_LOGGER = logging.getLogger(__name__)


class DesiredState(Enum):
    """What SEM wants the charger to BE doing this cycle."""
    OFF = auto()     # user-explicit OFF (ChargerIntent.DISABLE)
    IDLE = auto()    # temporary pause (ChargerIntent.IDLE)
    CHARGE = auto()  # charging (CHARGE_AT_AMPS / CHARGE_MAX)
    RELEASED = auto()  # (#898) hands-off (ChargerIntent.RELEASE): SEM issues nothing


#: A real unplug persists; a UDP blip is one cycle (project_ev_flap_udp_blip).
#: Park only after the disconnect has held this many consecutive cycles.
PARK_ON_DISCONNECT_CYCLES: int = 2


class ActionKind(Enum):
    """Minimal hardware action the reconciler may emit."""
    NONE = auto()           # already converged — issue nothing
    DISABLE = auto()        # open the contactor (brand disable service)
    PARK_OFF = auto()       # car GONE — leave the box disabled+cold so the next plug-in can't auto-start
    WRITE_CURRENT = auto()  # set charging current (amps on the Action)
    START_AND_WRITE = auto()  # open a session + arm failsafe + write (amps)
    ENABLE = auto()         # re-assert the start/stop switch ON (#536 — Wallbox)
    REPORT_ENABLE_BLOCKED = auto()  # enable switch unavailable/locked — surface it (#536)
    REPORT_STOP_WAR = auto()        # box keeps re-starting against our stop — cease fire (#763)
    REPORT_STOP_UNENFORCEABLE = auto()  # no mechanism can open the contactor (#627)
    REPORT_FAILSAFE_SUSPECTED = auto()  # box re-enables on a CONSTANT interval after our stop (#823)
    CLEAR_FAILSAFE_SUSPECTED = auto()   # a stop finally HELD past the interval — the box was fixed (#823)


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    amps: int = 0
    # (#823) the learned stop→re-enable interval, on REPORT_FAILSAFE_SUSPECTED
    # only — the Repair cannot point at "Tmo FS: 600" without the number.
    interval_s: float = 0.0
    # (#1530) this WRITE_CURRENT is the keep-alive (row 7): the reconciler
    # decided it is due, and the device does not ask its own clock again.
    # Not part of equality: the action is the same write as before.
    refresh: bool = field(default=False, compare=False)


def refresh_due(last_write_at: float, now: float, interval_s: float) -> bool:
    """(#392, #1530) THE keep-alive rule: the same current is written again
    once ``interval_s`` has passed since the last write, so the charger's
    own timeout does not end the command.

    Decided here, once per cycle, for a charger the reconciler drives (row
    7). ``CurrentControlDevice._set_current`` asks: a write sent as the
    keep-alive goes out. It kept a second clock before (the time the write
    reached it), and skipped the keep-alive whenever this cycle reached it
    sooner than the last one had: twice the interval on the wire. A
    current load with no reconciler uses this same rule on its own clock.
    """
    return (now - last_write_at) >= interval_s


@dataclass(frozen=True)
class ObservedState:
    """What the charger is actually doing, read from the adapter."""
    charging: bool       # adapter.actual_charging(power) — power-based
    setpoint_a: int      # the value SEM last believes it set
    self_charging: bool  # adapter.is_self_charging(power)
    power_w: float
    # #536 — start/stop enable switch reconciliation (Wallbox & friends).
    enabled: Optional[bool] = None
    """The ACTUAL enable-switch state. None = charger has no readable
    start/stop switch (KEBA / service / button control) → enable
    reconciliation is N/A. True/False = switch on/off."""
    enable_controllable: bool = True
    """False when the charger HAS an enable switch but its state is
    unavailable/unknown (Wallbox locked / eco-smart) — SEM can't drive
    it, so charging is silently impossible until surfaced (#536)."""
    stop_controllable: bool = True
    connected: bool = True
    """Whether the car is plugged in. Disconnect is the one TRUE end of
    a stop war (#763) — the handshake partner left, so the war memory
    resets. Defaults True: a charger that cannot say keeps the old
    behavior."""
    """False when NO configured mechanism can open the contactor (#627):
    no stop service, no charge-mode select, no start/stop entity, no
    ``<domain>.disable``, and a current entity whose ``min`` is above 0 so
    the 0 A fallback is unwritable. Deliberately separate from
    ``enable_controllable`` — that one gates the CHARGE rows, and a charger
    SEM can start but not stop must keep charging normally while the
    un-stoppability is surfaced. Conflating them would turn a reporting
    gap into a total loss of surplus charging."""
    resume_pressable: bool = False
    """(#1399) The start surface is a button that HA would press now (the
    entity is there and not ``unavailable``) and a car is KNOWN to be
    plugged in. Defaults False: a charger that cannot say is never pressed
    outside its session start, as before."""
    contactor_surface: bool = False
    """(#940) True when SEM's own start/stop flips a relay (a start/stop
    switch, a charge-mode select, a brand start/stop or enable/disable
    service) rather than riding the current number — i.e. whether the
    anti-cycle floor applies at all. Defaults False: a charger that cannot
    say keeps today's behaviour, and the floor is opt-in on evidence."""
    draw_known: bool = True
    """(#1422) False when nothing says whether the charger draws: its own
    power sensor gave no number this cycle and the brand's status gives no
    answer. ``charging`` is then the dark read's 0 W, which is also what a
    stopped charger reads. Defaults True: a charger that cannot say keeps
    today's behaviour."""
    stop_held: Optional[bool] = None
    """(#1474) The charge-mode select SEM stops this charger with reads
    SEM's stop option (True) or another option it lists (False). None: no
    select stop, or no clear reading (``ChargerAdapter.stop_reads_held``).
    Defaults None: a charger that cannot say keeps today's behaviour."""

    @property
    def blind(self) -> bool:
        """(#1422) No reading says it draws, and none says it does not. A
        car known to be gone and a readable switch that reads off are
        answers: that box cannot draw. (#1515) So is a stop select that
        reads SEM's stop option: sending that option again changes nothing."""
        return (not self.draw_known
                and not (self.charging or self.self_charging)
                and self.connected
                and self.enabled is not False
                and self.stop_held is not True)


def desired_from_decision(decision: ChargerDecision) -> Tuple[DesiredState, int]:
    """Pure map: ChargerDecision → (DesiredState, amps).

    CHARGE_MAX returns amps=0 as a sentinel; the apply layer resolves
    the hardware max from the adapter (so this stays pure and the max
    isn't duplicated here)."""
    intent = decision.intent
    if intent is ChargerIntent.RELEASE:
        return DesiredState.RELEASED, 0
    if intent is ChargerIntent.DISABLE:
        return DesiredState.OFF, 0
    if intent is ChargerIntent.IDLE:
        return DesiredState.IDLE, 0
    if intent is ChargerIntent.CHARGE_MAX:
        return DesiredState.CHARGE, 0
    if intent is ChargerIntent.CHARGE_AT_AMPS:
        return DesiredState.CHARGE, int(decision.commanded_amps)
    # Defensive: unknown intent → safest is IDLE (no draw, no spam).
    _LOGGER.error("desired_from_decision: unknown intent %r → IDLE", intent)  # type: ignore[unreachable]  # every intent is answered above; this line is for a new one
    return DesiredState.IDLE, 0


# Consecutive IDLE cycles to hold the previous setpoint before
# converging to idle/disable — absorbs a solar-sensor flicker that
# would otherwise drive KEBA into "authorization rejected" (PROD
# 2026-06-02). Was ``ChargerAdapter.IDLE_DEBOUNCE_THRESHOLD`` until
# Task 11 moved idle ownership wholly into the reconciler.
DEFAULT_IDLE_DISABLE_THRESHOLD: int = 4

# #763 — stop-war ceasefire tuning. Rounds are settled→redraw edges; the
# backoff is deliberately LONG (one aborted handshake per half hour instead
# of six per minute), and a quiet spell means the box gave up on its own.
STOP_WAR_ROUNDS: int = 3
STOP_WAR_BACKOFF_S: float = 1800.0
# (#763 beta.7 recurrence) 3600, not 600: quiet is exactly what a
# slow-retrying car looks like BETWEEN retries. onkelfu's Mercedes came
# back every ~717 s — slower than the old 600 s reset — so every burst
# counted from zero and the ceasefire never engaged. A war ends on
# disconnect, on SEM wanting CHARGE, or on an HOUR of true quiet; not on
# a gap shorter than a car's retry period.
STOP_WAR_QUIET_RESET_S: float = 3600.0
# A war that survives its first ceasefire is persistent: each further
# ceasefire doubles the stand-down (capped), so the handshake-abort rate
# decays instead of settling at one abort per backoff forever.
STOP_WAR_BACKOFF_MAX_FACTOR: int = 8
# (#763 round 3, evcc parity) evcc floors every corrective contactor
# command at chargerSwitchDuration = 60 s — its syncCharger logs a
# self-start, re-syncs its own belief, and lets the NEXT control tick
# re-disable. We re-issued DISABLE every 10-s cycle while a burst
# lasted: redundant bridge writes, each a fresh chance to abort the
# car's handshake. One DISABLE per dwell; the war accounting (edges,
# ceasefire) is unaffected.
STOP_REASSERT_DWELL_S: float = 60.0

# (#940) THE CONTACTOR'S ANTI-CYCLE FLOOR.
#
# ``STOP_REASSERT_DWELL_S`` above paces the REPEAT of one command; it says
# nothing about the OPPOSITE command arriving on the next cycle. On
# alexmc1510's switch-controlled charger (09.09, 22:13-22:19) that read as
# a stop paced to once a minute and a relay toggling anyway: 60 s on, 20 s
# off, six times over — SEM's DISABLE opened the switch, the desired state
# flipped back to CHARGE two cycles later, and ``ensure_enabled`` closed it
# again with nothing in between to say no. Contactor wear and a car that
# aborts a repeatedly-interrupted session are the cost, and it is invisible
# from SEM's side: the card read CHARGING (6 A) while the box was off.
#
# The CLOSE floor is what bounds the cycle: once SEM has opened the relay
# it stays open for ``CONTACTOR_MIN_OFF_S``, so the full period can never
# be shorter than that however fast the decision flaps. Delaying a START is
# always safe, so this side needs no exemption and gets the longer number —
# 300 s, the same figure ``SwitchDevice`` gives every switch-actuated load
# (#688) and the same as the #536 enable-retry interval.
#
# The OPEN floor only stops SEM from opening a relay it JUST closed, and it
# is the expensive one: every second it holds is a second the car charges
# against SEM's own judgement — off the grid, or out of the house battery.
# 120 s, matching ``ev_phase_sequencer.MIN_SWITCH_GAP_S``, which is already
# this codebase's "minimum gap between contactor operations". Long enough
# to make a started session worth starting (the 4-cycle idle grace is 40 s
# and the reassert dwell 60 s, so it changes something); short enough that
# the worst case is ~0.05 kWh at 6 A and ~0.37 kWh at 11 kW.
#
# It applies to a DISCRETIONARY stop only — ``DesiredState.IDLE``, "SEM
# would rather not charge just now": no surplus, target reached, waiting
# for a cheaper hour. ``DesiredState.OFF`` never waits, and that is
# structural rather than a list somebody has to remember to extend: every
# producer of ``ChargerIntent.DISABLE`` in the tree is a demand, not a
# preference — the #804 phase switch (never switch under load), the active
# phase guard's conductor protection, a skipped plan block. Mode Off is
# ``RELEASE`` and bypasses on its own row. The one demand that arrives as
# an IDLE is the peak EMERGENCY shed, and it carries
# ``ChargerDecision.safety_stop``.
#
# Both apply ONLY to a charger with a discrete on/off surface
# (``CurrentControlDevice.contactor_surface``). A current-number charger
# stops by writing 0 A — a pilot-signal pause, not a relay cycle — and
# holding ITS restart for five minutes would cost surplus for no wear
# saved.
CONTACTOR_MIN_ON_S: float = 120.0
CONTACTOR_MIN_OFF_S: float = 300.0

# (#1399) THE RESUME PRESS — a charger started by a BUTTON.
#
# A charger paused by a "stop charging" command (its app, another
# controller, a schedule) can hold the pause until someone presses "resume
# charging". A higher current does not clear it. SEM pressed the button only
# inside ``start_session``, and only when its own ``_session_active`` flag was
# False — a flag about SEM's LAST press, read as "the box is running". Once
# set, a pause nobody told SEM about was never undone: SEM wrote 20 A into a
# paused box for the rest of the evening (@RVallen78).
#
# The box answers the question itself: the reporter's integration makes the
# resume button AVAILABLE only while the charger is paused, and HA skips a
# press on an unavailable entity without a word. So while SEM wants the car
# to charge, the car is plugged in and nothing flows, a pressable button is
# pressed. The gap covers the cloud's delay before the box reports the
# resume; the count bounds a button that is always pressable (a brand whose
# button does not follow the pause) to a few presses per stretch with no
# draw. A draw, a new car, or a pause from charging of at least
# ``RESUME_RESET_S`` starts the count again (a decision that flaps between
# charge and idle does not).
RESUME_PRESS_GAP_S: float = 120.0
RESUME_PRESS_MAX: int = 3
RESUME_RESET_S: float = 900.0

# (#1474) THE STOP A CHARGER KEEPS IN ITS OWN MEMORY.
#
# A charger SEM stops by a charge-mode select ("Don't charge") holds that
# stop in its own memory. A restart of the box can put the select back to
# its default ("Neutral"), and the next car plugged in then charges until
# SEM sees the draw (@lostcontrol: 3.5 kW for about 20 s). SEM issued
# nothing while nothing drew (row 2, the #552 spam fix), so it never saw the
# setting go. The select can be read, so while SEM wants the box stopped and
# nothing draws, a select that reads another option is set back to the
# stop. Only after the reading has stood for ``HELD_STOP_SETTLE_S`` on
# cycles that each reached this row, at most ``HELD_STOP_GAP_S`` apart.
# Every cycle that sends a stop or a park leaves by another row, so the
# count starts after it: a select read through a cloud shows SEM's own
# write late, and the late reading is not a box that changed (class 95). At
# most ``HELD_STOP_PER_DAY`` writes in any 24 h: a box that will not keep
# the setting is not written every minute.
HELD_STOP_SETTLE_S: float = 180.0
HELD_STOP_GAP_S: float = 60.0
HELD_STOP_PER_DAY: int = 6


class ChargerReconciler:
    """Per-charger convergence engine. One instance per charger, cached
    for the charger's lifetime (it holds transition state). Pure
    ``reconcile`` for decisions; effectful ``reconcile_and_apply`` (Task 3)
    executes them via the adapter.
    """

    def __init__(self, charger_id: str, heartbeat_s: float,
                 idle_disable_threshold: int = DEFAULT_IDLE_DISABLE_THRESHOLD,
                 max_enable_attempts: int = 5,
                 enable_retry_interval_s: float = 300.0) -> None:
        self.charger_id = charger_id
        self._heartbeat_s = float(heartbeat_s)
        # (#1084) set by ``actuate()``; None = record nothing
        self.decision_log: Any
        self.decision_log = None
        self._idle_disable_threshold = int(idle_disable_threshold)
        self._last_write_at: float = 0.0
        self._consecutive_idle_count: int = 0
        self._charging_intent_active: bool = False
        """True once we've issued the START for the current charge episode.
        Gates the START_AND_WRITE action on the *desired-state transition*
        into CHARGE, NOT on ``observed.charging`` — otherwise a charger
        that isn't drawing yet (ramp lag, a full-but-plugged car held in a
        deadline mode, a mock charger) would re-START + re-arm the failsafe
        every single cycle (the exact spam this whole change removes; caught
        live on HA-TEST 2026-06-21). Reset whenever desired leaves CHARGE."""
        # #536 enable backoff — a charger in an autonomous mode (Wallbox
        # Eco-Smart, app scheduling) keeps flipping its OWN enable switch
        # back off; re-asserting it every cycle is an infinite tug-of-war
        # (the start/stop oscillation). Try hard for ``max_enable_attempts``
        # cycles, then STOP fighting + surface the misconfig, probing once
        # per ``enable_retry_interval_s`` in case the user fixes it.
        self._max_enable_attempts: int = int(max_enable_attempts)
        self._enable_retry_interval_s: float = float(enable_retry_interval_s)
        self._enable_attempts: int = 0
        self._enable_gave_up_at: float = 0.0
        # (#1399) the resume presses in this stretch with no draw, and the
        # last one (-inf = never). See ``RESUME_PRESS_GAP_S``. The "would"
        # pair is the same count while nothing leaves (observer mode, a
        # yield, #1305): a withheld press must not spend a real one.
        self._resume_presses: int = 0
        self._resume_pressed_at: float = float("-inf")
        self._resume_would_presses: int = 0
        self._resume_would_at: float = float("-inf")
        self._resume_paused_since: Optional[float] = None
        # #548 actuation observability — record what the reconciler last DID
        # and whether the charger kept drawing against a stop, so the
        # ``diagnose`` service can show "SEM commanded stop N× but the box
        # is still drawing" without another triage round.
        self._last_desired: "str | None" = None
        self._last_actions: List[str] = []
        self._last_apply_at: float = 0.0
        self._stop_commanded_while_drawing: int = 0
        """Consecutive cycles SEM has issued DISABLE while the charger is
        still drawing — a non-zero value means the stop is not taking
        (charger ignoring the command / re-enabled externally)."""
        # #552 — idle-settled marker. The IDLE flicker-grace (N cycles before
        # DISABLE) exists ONLY to absorb actuator lag while a session SEM just
        # stopped winds down. Once idle has SETTLED (contactor observed open,
        # no draw), a newly-appearing draw is a rogue self-start (KEBA
        # auto-start at its stored setpoint, #315) — it gets DISABLE
        # immediately, same as the user-explicit OFF row. Without this every
        # box self-start earned a fresh grace window (~3 cycles × 4.9 kW from
        # the home battery, every car-retry, all night).
        # #553 — initialized True: at boot SEM has commanded NOTHING, so a
        # draw found while desired=IDLE is by definition not our wind-down —
        # policy says idle, disable immediately. The grace re-arms on every
        # genuine CHARGE→IDLE transition (the only wind-down there is).
        self._idle_settled: bool = True
        # (park-on-disconnect) An enabled KEBA auto-starts the NEXT plug-in
        # on its own — "not drawing" is NOT "off". SEM used to issue nothing
        # when a car left (the box stayed enabled), so the next plug-in
        # auto-charged ~1 kWh before the quota-hold caught it (PROD
        # 26.08). The pre-SEM automation disabled the box after every charge
        # for exactly this. So: ONE PARK_OFF on the settled disconnect edge.
        # ``_seen_connected`` gates it to a real "car LEFT" edge: only a
        # charger we have observed WITH a car, now gone, is parked on
        # departure (an empty box at boot has nothing to park). The
        # ``_disconnect_run`` debounce rides past a single-cycle UDP unplug
        # blip (project_ev_flap_udp_blip) that would otherwise kill a live
        # charge.
        self._seen_connected: bool = False
        self._parked_off: bool = False
        self._disconnect_run: int = 0
        # (#1474) The stop the box keeps in its own memory (see
        # ``HELD_STOP_SETTLE_S``): since when the select has read another
        # option than the stop (None = it reads the stop, or the last cycle
        # left by another row), the last cycle that saw it, the times SEM set
        # it back in the last 24 h, and whether the daily cap was said.
        self._stop_unheld_since: Optional[float] = None
        self._stop_unheld_seen_at: float = float("-inf")
        self._held_stop_writes: List[float] = []
        self._held_stop_cap_said: bool = False
        # #763 — the stop-war ceasefire, the #536 backoff's mirror. SEM's
        # stop WORKS (contactor opens) but the box re-closes on the car's
        # retry at its stored setpoint; every stop→redraw round-trip aborts
        # one handshake, and ~2 h of that latched a Mercedes' charging
        # fault (onkelfu, Modbus KEBA #763). After STOP_WAR_ROUNDS
        # round-trips SEM stands down for STOP_WAR_BACKOFF_S and reports —
        # a strobing contactor is worse for the car than a few kWh of
        # unplanned 6 A charge. A round is the settled→drawing EDGE; a
        # steady draw that never opens is the #627/#548 family, not this.
        self._stop_war_rounds: int = 0
        self._stop_war_last_round_at: float = 0.0
        self._stop_war_backoff_until: float = 0.0
        self._stop_war_draw_seen: bool = False
        self._stop_war_ceasefires: int = 0
        # (#944) Every ceasefire ever started (never reset) and the last one
        # announced. The warning and the charger notification are once per
        # CEASEFIRE. The old "re-arm on any other action" flag let a second
        # ceasefire entered straight from a pause go unannounced (no action
        # landed between the two), and a #823 clear inside one announce twice.
        self._stop_war_ceasefire_serial: int = 0
        self._stop_war_reported_serial: int = -1
        # (#944) How long THIS stand-down lasts. The doubling makes it 30,
        # 60, 120 or 240 min; the warning announced the first figure for all.
        self._stop_war_backoff_s: float = 0.0
        # (#944) The stand-down's surfaces — Repair, charger notification,
        # published state — are up while SEM holds fire AND the box draws.
        # None at boot: a reconciler rebuilt by an options reload cannot know
        # whether its predecessor left the Repair up, so its first cycle
        # without a stand-down clears once.
        self._stand_down_surfaced: Optional[bool] = None
        self._stand_down_power_w: float = 0.0
        self._stand_down_raised_w: float = 0.0   # the figure the Repair shows
        self._stand_down_raised_serial: int = 0  # …and the ceasefire it describes
        self._stand_down_quiet: int = 0          # non-drawing cycles in the window
        # (#823) stop→re-enable gap history. A failsafe timeout re-enables on
        # a CONSTANT interval after our DISABLE — a retrying car or a human
        # does not. Two matching gaps name it; the report never changes the
        # stop cadence (that war the box always wins, #763).
        self._failsafe_gaps: list[Any] = []
        self._failsafe_reported: bool = False
        self._failsafe_interval_s: float = 0.0
        # (#1009) the hands-off row's OWN stop anchor. ``_last_disable_issued_at``
        # is shared with the OFF/IDLE rows and survives an Off episode that
        # issued no stop (nothing was charging) — a gap measured from it
        # would be from some earlier row's stop. Set only by this row's one
        # stop, cleared when the mode leaves Off.
        self._released_stop_at: float = 0.0
        # (#1009) …and its OWN gap list. The OFF row's gaps come from stop-war
        # rounds any DISABLE producer can start (a phase switch, the phase
        # guard); mixing them with this row's would let a first Off episode
        # pair with an older gap and speak early. One Repair per charger
        # either way: the reported flag and interval stay shared.
        self._released_gaps: list[Any] = []
        # (#823) A gap only counts if the stop actually TOOK in between —
        # the box settled and then returned. Continuous drawing against a
        # stop is a DIFFERENT fault (stop-not-taking, #548) and produced
        # cycle-cadence "gaps" of 1-2 s that the tolerance floor happily
        # called constant. A failsafe that never lets the stop land is
        # indistinguishable from that case and is already reported by the
        # stop-war / stop-not-taking surfaces.
        self._failsafe_settled_since_disable: bool = False
        self._last_disable_issued_at: float = 0.0
        self._last_disable_at: float = float("-inf")
        # (#1305) Whether this cycle's commands LEAVE. Under observer mode
        # (and an external yield) the device's ``send`` withholds every
        # write, so a decided stop opened no relay and a decided start
        # closed none: the belief and the dwell clocks below record SEM's
        # own commands and must not learn from commands that never left.
        # The decision table still runs in full, so the observer surface
        # shows what SEM WOULD do; ``_would_closed`` keeps that answer.
        self._sending: bool = True
        self._would_closed: Optional[bool] = None
        # (#940) The contactor's anti-cycle clocks — when SEM last MOVED the
        # relay, closed and open. ``-inf`` = never, so a fresh reconciler
        # holds nothing (and a restart therefore costs one free operation;
        # unlike the #461 stability epochs these are not persisted).
        #
        # Armed on a believed TRANSITION, never on a re-assert. That is bug
        # class 73 and it is not hypothetical here: START_AND_WRITE is
        # re-emitted on every CHARGE cycle after an OFF cycle cleared
        # ``_charging_intent_active``, and DISABLE is re-emitted once per
        # reassert dwell while a stop is not taking. Stamping either would
        # refresh the floor from SEM's own idempotent repeats — under a
        # flapping decision the minimum ON would never expire and SEM would
        # lose the stop entirely, which is strictly worse than the bug.
        #
        # They track SEM's OWN commands: a box that closes its own contactor
        # (#315 KEBA auto-start) never earns a minimum ON, so the rogue-start
        # DISABLE still lands on the first cycle.
        self._contactor_closed_at: float = float("-inf")
        self._contactor_opened_at: float = float("-inf")
        self._contactor_closed: Optional[bool] = None
        """SEM's belief about the relay: True closed, False open, None at
        boot (SEM has commanded nothing). A readable enable switch
        overrides it in both directions — see the adoption in
        ``reconcile``."""
        self._contactor_surface: bool = False
        self._anticycle_hold_kind: str = ""
        self._anticycle_hold_until: float = 0.0
        self._anticycle_episodes: int = 0
        # (10.09.2026) Off issues ONE stop, then never again — see the
        # RELEASED row. Starts LATCHED on purpose: a reconciler that opens
        # its eyes already in Off cannot know whether the user chose Off just
        # now or an hour ago, and #898's case (a charge started at the box
        # while Off was already set) must survive a restart. Only the
        # TRANSITION into Off — a cycle that saw some other desired state
        # first — clears it and earns the one stop.
        self._released_stop_issued = True
        # (#1422) A stop that must go out (``_stop_is_a_demand``) to a
        # charger SEM cannot see goes out ONCE per blind spell: a repeat
        # cannot be checked, and every stop costs (a cloud's rate limit, a
        # brand's stop count, class 112). See the reset in ``reconcile``.
        # Set only by a stop SEM sends (not in observer mode or a yield).
        self._blind_stop_sent: bool = False
        # (#1612) SEM opened a session at the box (a START left) and no stop
        # has left since, nor has the car gone. ``_charging_intent_active``
        # is SEM's WISH and drops on any idle cycle; an idle for a car that
        # draws nothing sends the box nothing, so the session SEM opened is
        # still open there. A charge wanted again is then no new START: a
        # full car whose short draws flipped the decision got one START per
        # draw (PROD 02.01.2027: 9 in 23 min). False at boot: SEM
        # has opened nothing yet, so the first charge starts as before.
        self._box_session_open: bool = False

    def snapshot_war(self, now: float) -> dict[str, Any]:
        """(#763 beta.7) The war state for the diagnostics download.

        onkelfu's dump carried the charge-stability giveup fields (all
        empty — a different mechanism) and nothing from here, so the
        machinery that owns the stop war was invisible and looked
        disengaged. Read-only.
        """
        return {
            "rounds": self._stop_war_rounds,
            "ceasefires": self._stop_war_ceasefires,
            "backoff_remaining_s": round(
                max(0.0, self._stop_war_backoff_until - now), 1),
            "last_round_ago_s": round(
                now - self._stop_war_last_round_at, 1)
                if self._stop_war_last_round_at else None,
            "stop_commanded_while_drawing":
                self._stop_commanded_while_drawing,
            "last_desired": self._last_desired,
            "last_actions": list(self._last_actions),
            "anticycle": self.anticycle_snapshot(now),
            "stand_down": self.stand_down_snapshot(now),
            # (#1422) the one stop to a charger SEM cannot see went out
            "blind_stop_sent": self._blind_stop_sent,
        }

    def end_blind_spell(self) -> None:
        """(#1422) The next stop that must go out to a blind charger is
        owed again. For a cycle that does not run ``reconcile`` (a yielded
        charger: the other party may start it again)."""
        self._blind_stop_sent = False

    def stand_down_snapshot(self, now: float) -> dict[str, Any]:
        """(#944) SEM holding fire while the box draws, for the EV surface.

        The ceasefire (#763) is the right call for the car, and it was
        invisible: the tile passed for an ordinary charge while 3 kW ran out
        of the house battery for an hour. Counts only while the car draws AND
        the window is open, so a reconciler that stopped being called cannot
        leave a stale "standing down" behind.
        """
        active = (bool(self._stand_down_surfaced)
                  and now < self._stop_war_backoff_until)
        return {
            "standing_down": active,
            "remaining_s": round(max(0.0, self._stop_war_backoff_until - now), 1)
            if active else 0.0,
            "power_w": round(self._stand_down_power_w) if active else 0,
        }

    # ── #940 contactor anti-cycle ────────────────────────────────────
    def contactor_hold_s(self, *, closing: bool, now: float) -> float:
        """Seconds the anti-cycle floor still refuses this transition.

        ``closing`` asks about closing the relay (min OFF since SEM opened
        it); False asks about opening it (min ON since SEM closed it). 0.0
        on a charger with no discrete contactor surface — its stop is a 0 A
        write, which is not a relay cycle."""
        if not self._contactor_surface:
            return 0.0
        if closing:
            return max(0.0, CONTACTOR_MIN_OFF_S - (now - self._contactor_opened_at))
        return max(0.0, CONTACTOR_MIN_ON_S - (now - self._contactor_closed_at))

    def _note_contactor(self, closed: bool, now: float) -> None:
        """Arm the anti-cycle clock on a believed TRANSITION.

        A re-assert of a command already in force moved no relay, so it is
        not an event and must not re-arm the floor (bug class 73)."""
        if not self._sending:
            self._would_closed = closed           # (#1305) a would, not a fact
            return
        if self._contactor_closed is closed:
            return
        self._contactor_closed = closed
        if closed:
            self._contactor_closed_at = now
        else:
            self._contactor_opened_at = now

    def adopt_running(self) -> None:
        """(#1538) The charger draws after a start of SEM: its relay is
        closed, and SEM did not close it now. No clock is armed."""
        if self._contactor_closed is None:
            self._contactor_closed = True

    def _note_anticycle_hold(self, kind: str, hold: float, now: float) -> None:
        if not self._anticycle_hold_kind:
            # A new episode. ``log_on_change`` dedups on the digit-stripped
            # message, and the countdown is the only thing that varies — so
            # without an episode in the key this would log once per process
            # and then go quiet forever (#799: a refusal nobody can see is
            # not a surface).
            self._anticycle_episodes += 1
        self._anticycle_hold_kind = kind
        self._anticycle_hold_until = now + hold
        log_on_change(
            _LOGGER,
            f"anticycle:{self.charger_id}:{kind}:{self._anticycle_episodes}",
            logging.INFO,
            "reconcile(%s): anti-cycle — holding the contactor %s for "
            "another %.0f s (%s floor). A switch-controlled charger is a "
            "relay: SEM does not toggle it faster than this (#940).",
            self.charger_id, "OFF" if kind == "min_off" else "ON",
            hold, kind,
        )

    def _clear_anticycle_hold(self) -> None:
        self._anticycle_hold_kind = ""
        self._anticycle_hold_until = 0.0

    def anticycle_snapshot(self, now: float) -> dict[str, Any]:
        """(#940) The hold, for the diagnostics dump and the EV surface."""
        remaining = max(0.0, self._anticycle_hold_until - now)
        return {
            "surface": self._contactor_surface,
            "closed": self._contactor_closed,
            # (#1305) the last relay move observer mode WOULD have made
            "would_close": self._would_closed,
            "holding": self._anticycle_hold_kind or None,
            "remaining_s": round(remaining, 1),
            "min_on_s": CONTACTOR_MIN_ON_S,
            "min_off_s": CONTACTOR_MIN_OFF_S,
        }

    def _stamp_close(self, actions: List[Action], now: float) -> List[Action]:
        """Record the contactor CLOSE that ``actions`` is about to command.

        ENABLE and START_AND_WRITE are the only two actions that close a
        relay; stamping here rather than at each ``return`` is what keeps a
        future row from acquiring a close without a clock."""
        for a in actions:
            if a.kind in (ActionKind.ENABLE, ActionKind.START_AND_WRITE):
                self._note_contactor(True, now)
                break
        return actions

    def _resume_press_due(self, now: float) -> bool:
        """(#1399) Take one resume press if the gap and the count allow it.
        While nothing leaves, the "would" pair is spent instead."""
        if self._sending:
            presses, last = self._resume_presses, self._resume_pressed_at
        else:
            presses, last = self._resume_would_presses, self._resume_would_at
        if presses >= RESUME_PRESS_MAX or now - last < RESUME_PRESS_GAP_S:
            return False
        if self._sending:
            self._resume_presses += 1
            self._resume_pressed_at = now
        else:
            self._resume_would_presses += 1
            self._resume_would_at = now
        return True

    def _reset_resume_count(self) -> None:
        self._resume_presses = 0
        self._resume_would_presses = 0

    def _gated_disable(self, now: float, *,
                       bypass_anticycle: bool = False) -> List[Action]:
        """One DISABLE per STOP_REASSERT_DWELL_S (#763 round 3), and never
        inside the contactor's minimum ON (#940) unless the caller says the
        stop is a demand rather than a preference."""
        if not bypass_anticycle:
            hold = self.contactor_hold_s(closing=False, now=now)
            if hold > 0:
                self._note_anticycle_hold("min_on", hold, now)
                return [Action(ActionKind.NONE)]
        if now - self._last_disable_at < STOP_REASSERT_DWELL_S:
            return [Action(ActionKind.NONE)]
        self._clear_anticycle_hold()
        if self._sending:                           # (#1305) only a sent stop
            self._last_disable_at = now
            self._last_disable_issued_at = now      # (#823) gap anchor
        self._note_contactor(False, now)            # (#940) anti-cycle clock
        return [Action(ActionKind.DISABLE)]

    def _held_stop_row(self, observed: "ObservedState", now: float,
                       unheld_since: Optional[float]) -> List[Action]:
        """(#1474) Row 2's one write: the stop the box keeps is set back.

        Nothing draws and SEM wants the box stopped. Nothing is sent unless
        the stop select reads another option (``observed.stop_held`` False)
        and has done so for ``HELD_STOP_SETTLE_S`` (see there). Then one
        DISABLE, at most one per ``STOP_REASSERT_DWELL_S`` and
        ``HELD_STOP_PER_DAY`` in 24 h. Never while nothing leaves (observer
        mode, a yield, #1305): no write would reach the box. Never inside a
        stop-war stand-down (#763): SEM said it holds fire, and a write
        there is the handshake abort the stand-down exists to spare."""
        if (observed.stop_held is not False or not self._sending
                or now < self._stop_war_backoff_until):
            return [Action(ActionKind.NONE)]
        since = unheld_since
        if since is None or now - self._stop_unheld_seen_at > HELD_STOP_GAP_S:
            since = now           # a new streak: a cycle was skipped (a yield)
        self._stop_unheld_since = since
        self._stop_unheld_seen_at = now
        if now - since < HELD_STOP_SETTLE_S:
            return [Action(ActionKind.NONE)]
        self._held_stop_writes = [
            t for t in self._held_stop_writes if now - t < 86400.0]
        if len(self._held_stop_writes) >= HELD_STOP_PER_DAY:
            if not self._held_stop_cap_said:
                self._held_stop_cap_said = True
                _LOGGER.warning(
                    "reconcile(%s): the charger's stop setting keeps leaving "
                    "'stop' — SEM set it back %d times in 24 h and now waits. "
                    "A car plugged in may charge until SEM sees it draw. "
                    "Check what changes the setting on the box (#1474).",
                    self.charger_id, len(self._held_stop_writes))
            return [Action(ActionKind.NONE)]
        if now - self._last_disable_at < STOP_REASSERT_DWELL_S:
            return [Action(ActionKind.NONE)]
        # Nothing draws, so this write opens no relay under load: SEM's
        # belief is "open" from here, but the #940 clocks are not stamped,
        # and a start after it is not held for the minimum OFF. The minimum
        # ON needs no check: the settle above is longer.
        self._last_disable_at = now
        self._last_disable_issued_at = now          # (#823) gap anchor
        self._contactor_closed = False
        self._held_stop_writes.append(now)
        self._held_stop_cap_said = False
        self._stop_unheld_since = None
        _LOGGER.info(
            "reconcile(%s): the charger's stop setting was changed and no "
            "longer reads 'stop' — setting it back (#1474)", self.charger_id)
        return [Action(ActionKind.DISABLE)]

    def _failsafe_action(self, gaps: Optional[list[Any]] = None) -> List[Action]:
        """(#823) Name a constant-interval self-re-enable, once.

        Two gaps within 2% (or 5 s) of each other is the signature — a
        failsafe timeout is periodic TO THE SECOND, which is the whole
        discriminator. The tolerance is deliberately tight: onkelfu's
        Mercedes retried "every ~12 minutes", and a 10% band at that scale
        (72 s) would swallow a car timer's jitter and cry wolf (#611).
        The action only ever ACCOMPANIES the row's normal decision: naming
        the fault must not change the stop cadence."""
        gaps = self._failsafe_gaps if gaps is None else gaps
        if self._failsafe_reported or len(gaps) < 2:
            return []
        a, b = gaps[-2], gaps[-1]
        mean = (a + b) / 2.0
        if mean <= 0 or abs(a - b) > max(5.0, 0.02 * mean):
            return []
        self._failsafe_reported = True
        self._failsafe_interval_s = round(mean, 1)
        return [Action(ActionKind.REPORT_FAILSAFE_SUSPECTED,
                       interval_s=self._failsafe_interval_s)]

    def _observe_self_reenable(self, observed: "ObservedState", now: float) -> List[Action]:
        """(#1009) While hands-off: record a stop→return gap, and name it.

        Mirrors the OFF row's accounting (#823): a gap counts only when the
        stop actually took (a settle was seen since the disable) and is
        failsafe-scale (≥ 60 s). Recovery mirrors the other rows too: a stop
        that has held quiet for twice the learned interval retires the
        Repair. This row never answers with a DISABLE — hands-off holds.
        """
        anchor = self._released_stop_at
        if not anchor:
            return []                       # this episode issued no stop: nothing to measure
        if observed.blind:
            return []                       # (#1422) no reading: nothing to measure
        if not observed.charging:
            self._failsafe_settled_since_disable = True
            if (self._failsafe_reported and self._failsafe_interval_s
                    and now - anchor > 2.0 * self._failsafe_interval_s):
                self._failsafe_reported = False
                self._released_gaps.clear()
                self._failsafe_gaps.clear()
                self._failsafe_interval_s = 0.0
                return [Action(ActionKind.CLEAR_FAILSAFE_SUSPECTED)]
            return []
        if self._failsafe_settled_since_disable and now - anchor >= 60.0:
            self._released_gaps.append(now - anchor)
            del self._released_gaps[:-4]
            self._failsafe_settled_since_disable = False
            return self._failsafe_action(self._released_gaps)
        return []

    def _end_stop_war(self) -> None:
        self._stop_war_rounds = 0
        self._stop_war_backoff_until = 0.0
        self._stop_war_backoff_s = 0.0
        self._stop_war_draw_seen = False
        self._stop_war_ceasefires = 0

    def reconcile(self, desired: DesiredState, amps: int,
                  observed: ObservedState, now: float, *,
                  safety_stop: bool = False,
                  sending: bool = True,
                  guard_lower: bool = False) -> List[Action]:
        """The decision table (:meth:`_reconcile`), and (#1612) what its
        answer does to the session SEM holds open at the box: a stop that
        leaves, or the car leaving, closes it."""
        actions = self._reconcile(desired, amps, observed, now,
                                  safety_stop=safety_stop, sending=sending,
                                  guard_lower=guard_lower)
        if not observed.connected:
            self._box_session_open = False
        elif self._sending and any(
                a.kind in (ActionKind.DISABLE, ActionKind.PARK_OFF)
                for a in actions):
            self._box_session_open = False
        return actions

    def _reconcile(self, desired: DesiredState, amps: int,
                   observed: ObservedState, now: float, *,
                   safety_stop: bool = False,
                   sending: bool = True,
                   guard_lower: bool = False) -> List[Action]:
        """Pure decision table (spec rows 1-8, first match wins).

        ``safety_stop`` (#940) — this cycle's stop is a SAFETY stop (a peak
        emergency), so the contactor's minimum-ON floor
        yields to it. Defaults False: a caller that does not say is asking
        for an ordinary stop, and an ordinary stop waits.

        ``sending`` (#1305) — False when the device withholds every write
        (observer mode, external yield): the table still decides, the
        belief and the dwell clocks learn nothing."""
        self._sending = bool(sending)
        # (#1474) The "select reads another option" streak counts only cycles
        # that reach the at-rest stop row; any other row ends it.
        _unheld_since, self._stop_unheld_since = self._stop_unheld_since, None
        # (#1420) The phase guard's step-down on a charger another app runs:
        # one current write, nothing else. No session, no switch, no
        # failsafe, and SEM's own session belief is not touched — SEM does
        # not run this box; it only takes amps off a phase near its limit.
        if guard_lower:
            if desired is DesiredState.CHARGE and amps:
                return [Action(ActionKind.WRITE_CURRENT, amps)]
            return [Action(ActionKind.NONE)]
        # (#1422) The blind spell's one stop is owed again after a draw is
        # seen, a car is known gone, or a cycle asks for no stop that must
        # go out (the demand ended; the next one is a new instruction). A
        # reading that says "stopped" does not end it: a sensor that comes
        # and goes would get a stop each time it goes.
        if (observed.charging or observed.self_charging
                or not observed.connected
                or not (desired is DesiredState.OFF
                        or (desired is DesiredState.IDLE and safety_stop))):
            self._blind_stop_sent = False
        # (#1399) A pause from charging of RESUME_RESET_S ends a stretch of
        # resume presses; a decision that flaps between charge and idle does
        # not. The last press time always stays, so no flap presses twice
        # inside the gap.
        if desired is not DesiredState.CHARGE:
            if self._resume_paused_since is None:
                self._resume_paused_since = now
        else:
            if (self._resume_paused_since is not None
                    and now - self._resume_paused_since >= RESUME_RESET_S):
                self._reset_resume_count()
            self._resume_paused_since = None
        # (#940) The floor applies only to a relay surface; latched per
        # cycle so every row below (and ``_gated_disable``) reads one
        # answer from one place.
        self._contactor_surface = bool(observed.contactor_surface)
        # (#940) A readable enable switch IS the relay's answer, and SEM's
        # belief follows it in both directions: a box that let go on its own
        # leaves a minimum ON with nothing to protect, and a stop that did
        # NOT take leaves the relay closed — where holding the close side
        # would also hold the heartbeat current write that feeds a device
        # failsafe watchdog. No clock is stamped here: the floor measures
        # SEM's OWN operations, and a move SEM did not make earns neither
        # the protection nor the penalty. Unreadable (KEBA, service or
        # button control) → the belief stays SEM's command history.
        if (observed.enabled is not None
                and bool(observed.enabled) is not self._contactor_closed):
            self._contactor_closed = bool(observed.enabled)
        # (#898) Row 0 — RELEASED: hands-off, senior to every row below.
        # Charge mode Off used to be DISABLE, and the rogue-start guard
        # (#315/#552) re-asserted it on a session the USER started. Now:
        # leaving CHARGE for RELEASED ends SEM's OWN session with one
        # DISABLE (the user asked for Off, not for the car to finish); from
        # then on SEM issues nothing — no park-off on unplug, no failsafe
        # naming, no stop-war rounds. Whatever draws, draws.
        # (10.09.2026) The one closing stop was conditional on
        # ``_charging_intent_active``, which narrowed Off from "the car
        # stops" to "the car stops IF SEM believes it started the session".
        # The commit said as much: "whatever draws, draws". On a live install
        # that cost 80 minutes of unattended charging — the box auto-restarts
        # every ~10 min, SEM had stopped it seven times, then stood down from
        # the stop-war ceasefire (so intent was False), and the owner selected
        # Off to stop the car. Precisely the case where the session is not
        # SEM's, so this row answered NONE.
        #
        # #898 reported a DIFFERENT moment: "if the charger is now started
        # elsewhere in HA, SEM stops it soon after" — a session that begins
        # AFTER Off was chosen. One rule serves both:
        #   entering Off → ONE stop for whatever is charging, whoever started
        #                  it, because that is what the user just asked for;
        #   from then on → nothing, ever, so a charge the user starts at the
        #                  box afterwards is left alone (#898 stays fixed).
        # ``_released_stop_issued`` is that latch, cleared below when the mode
        # leaves Off so the NEXT Off is again an instruction to stop.
        if desired is DesiredState.RELEASED:
            self._end_stop_war()
            self._consecutive_idle_count = 0
            self._idle_settled = False
            if observed.connected:
                self._seen_connected = True
                self._disconnect_run = 0
            # (#1422) A charger SEM cannot see may be charging: the one
            # stop the user asked for goes out to it too.
            if not self._released_stop_issued and (
                    self._charging_intent_active or observed.charging
                    or observed.blind):
                self._charging_intent_active = False
                self._released_stop_issued = True
                self._enable_attempts = 0
                self._enable_gave_up_at = 0.0
                if self._sending:                   # (#1305) only a sent stop
                    self._last_disable_at = now
                    self._last_disable_issued_at = now
                    self._released_stop_at = now               # (#1009) gap anchor
                    self._failsafe_settled_since_disable = False
                self._note_contactor(False, now)     # (#940) anti-cycle clock
                return [Action(ActionKind.DISABLE)]
            self._released_stop_issued = True
            # (#1009) Observe-only, never a command: after OUR one stop, a
            # box that comes back by itself is still worth NAMING. The "no
            # failsafe naming" above was written believing the #740 dead-man
            # OFF holds the box; on a KEBA it cannot (the integration's
            # fallback floor is 6 A, the 0 A is refused without an error), so
            # the charging failsafe SEM armed at start (#546, 600 s) brings
            # the box back ~10 min after every Off or Pause (PROD 26.09.2026,
            # twice, to the second). Same #823 signature, tolerance and
            # Repair — one gap per Off episode, so it speaks on the second.
            return [Action(ActionKind.NONE)] + self._observe_self_reenable(observed, now)
        # Left Off: the next Off selection is a fresh instruction to stop.
        self._released_stop_issued = False
        self._released_stop_at = 0.0
        # (#823) Recovery: a reported failsafe whose LAST stop has now held
        # quiet for twice the learned interval means the user fixed the box —
        # retire the Repair and re-arm the recogniser, so a later relapse is
        # named again rather than silently absorbed by a spent flag.
        # (#1422) A blind cycle is no settle: a dark read is not "stopped".
        if (not observed.charging and not observed.blind
                and self._last_disable_issued_at):
            self._failsafe_settled_since_disable = True
        if (self._failsafe_reported and self._failsafe_interval_s
                and not observed.charging and not observed.blind
                and self._last_disable_issued_at
                and now - self._last_disable_issued_at
                > 2.0 * self._failsafe_interval_s):
            self._failsafe_reported = False
            self._failsafe_gaps.clear()
            self._failsafe_interval_s = 0.0
            return [Action(ActionKind.CLEAR_FAILSAFE_SUSPECTED)]
        # (#763) Unplugged = the war is over — its other party left.
        # (park-on-disconnect) …and the box must be left actively OFF, not
        # merely not-drawing: an enabled KEBA auto-starts the NEXT plug-in.
        # PARK_OFF fires only on a real "car LEFT" edge — a charger SEEN
        # connected, now gone. A box never observed with a car is not
        # "parked on departure"; nothing left.
        if observed.connected:
            self._seen_connected = True
            self._disconnect_run = 0
            self._parked_off = False
        else:
            self._end_stop_war()
            self._reset_resume_count()    # (#1399) the next car counts afresh
            self._disconnect_run += 1
            if (self._seen_connected
                    and self._disconnect_run >= PARK_ON_DISCONNECT_CYCLES
                    and not self._parked_off):
                self._parked_off = True
                self._note_contactor(False, now)     # (#940) anti-cycle clock
                return [Action(ActionKind.PARK_OFF)]

        # OFF / IDLE share the convergence target (contactor open). The
        # only difference is the flicker grace, which OFF never gets.
        if desired in (DesiredState.OFF, DesiredState.IDLE):
            # (#940) Which stops may the contactor's minimum ON delay? Only
            # the DISCRETIONARY ones. OFF is a demand by construction —
            # every producer of ChargerIntent.DISABLE in the tree is one
            # (the #804 phase switch: never switch under load; the active
            # phase guard: conductor protection; a skipped plan block) —
            # and it already gets no flicker grace on the same reasoning.
            # The single demand that arrives as an IDLE is the peak
            # EMERGENCY shed, which says so on the decision.
            _stop_is_a_demand = (desired is DesiredState.OFF) or safety_stop
            # Leaving CHARGE — the next CHARGE episode must START + re-arm,
            # and gets a fresh round of enable re-asserts (#536 backoff).
            # #552: a fresh CHARGE→IDLE transition begins a WIND-DOWN — the
            # flicker-grace below applies until idle settles.
            if self._charging_intent_active:
                self._idle_settled = False
            self._charging_intent_active = False
            self._enable_attempts = 0
            self._enable_gave_up_at = 0.0
            drawing = observed.charging or observed.self_charging
            if not drawing and observed.blind:
                # (#1422) Row 2b — blind: the power sensor is dark and no
                # status answers, so 0 W here is no reading. A stop that must
                # go out (the phase guard, a peak emergency, a phase switch)
                # goes out once per blind spell; a stop SEM only
                # prefers is not sent blind. The cycle learns nothing: no
                # settle, no stop-war edge.
                # The stop-war stand-down (#763) holds for a blind box too.
                if (_stop_is_a_demand and not self._blind_stop_sent
                        and observed.stop_controllable
                        and observed.enable_controllable
                        and now >= self._stop_war_backoff_until):
                    actions = self._gated_disable(now, bypass_anticycle=True)
                    if (self._sending and any(
                            a.kind is ActionKind.DISABLE for a in actions)):
                        self._blind_stop_sent = True
                    return actions
                return [Action(ActionKind.NONE)]
            if not drawing:
                # Row 2 — already converged. THE spam fix: issue nothing.
                self._consecutive_idle_count = 0
                self._idle_settled = True  # #552 — wind-down complete
                # #763 — the draw edge is over; a long quiet spell means
                # the box gave up on its own and the war is history.
                self._stop_war_draw_seen = False
                if (self._stop_war_rounds
                        and now - self._stop_war_last_round_at
                        > STOP_WAR_QUIET_RESET_S):
                    self._stop_war_rounds = 0
                    self._stop_war_ceasefires = 0
                # (#1474) …unless the stop the box keeps in its own memory
                # can be read and no longer reads "stop".
                return self._held_stop_row(observed, now, _unheld_since)
            if not observed.stop_controllable:
                # #627 — SEM has no mechanism that can open this contactor.
                # Still issue the DISABLE (it costs nothing and starts
                # working the moment a stop entity is configured), but say so
                # instead of counting failures into a log line nobody reads.
                # Applies to IDLE as well as OFF: the reporter's 4.1 kW came
                # out of the house batteries either way.
                # (#940) Deliberately NOT stamped: ``stop_controllable``
                # False means no configured mechanism can open this
                # contactor, so this DISABLE moves no relay. Arming the
                # close floor off it would lock the CHARGE rows — and with
                # them every current correction — out for five minutes at a
                # time while the car keeps drawing (#627's own symptom).
                return [Action(ActionKind.DISABLE),
                        Action(ActionKind.REPORT_STOP_UNENFORCEABLE)]
            # #763 — stop-war ceasefire, covering BOTH the OFF row and the
            # settled-rogue row below (same box, same car, same fault). A
            # war round is the settled→drawing EDGE: our stop landed, the
            # box came back. The wind-down flicker grace never counts —
            # that draw is our own session ending.
            if desired is DesiredState.OFF or self._idle_settled:
                if now < self._stop_war_backoff_until:
                    # Ceasefire holds: no DISABLE, the box may finish its
                    # 6 A session. Reported once per onset at apply.
                    return [Action(ActionKind.REPORT_STOP_WAR)]
                if not self._stop_war_draw_seen:
                    self._stop_war_draw_seen = True
                    if (self._stop_war_rounds
                            and now - self._stop_war_last_round_at
                            > STOP_WAR_QUIET_RESET_S):
                        self._stop_war_rounds = 0
                    self._stop_war_rounds += 1
                    self._stop_war_last_round_at = now
                    # (#823) the gap from OUR stop to the box's return —
                    # counted only when the stop actually took (a settle was
                    # observed since the disable) and the gap is failsafe-
                    # scale. No real controller timeout is under a minute;
                    # sub-minute returns are cars, humans, or cycle noise.
                    if (self._last_disable_issued_at
                            and self._failsafe_settled_since_disable
                            and now - self._last_disable_issued_at >= 60.0):
                        self._failsafe_gaps.append(
                            now - self._last_disable_issued_at)
                        del self._failsafe_gaps[:-4]
                    self._failsafe_settled_since_disable = False
                    if self._stop_war_rounds > STOP_WAR_ROUNDS:
                        self._stop_war_ceasefires += 1
                        self._stop_war_ceasefire_serial += 1  # (#944) onset identity
                        factor = min(
                            2 ** (self._stop_war_ceasefires - 1),
                            STOP_WAR_BACKOFF_MAX_FACTOR,
                        )
                        self._stop_war_backoff_s = STOP_WAR_BACKOFF_S * factor
                        self._stop_war_backoff_until = (
                            now + self._stop_war_backoff_s)
                        return [Action(ActionKind.REPORT_STOP_WAR)]

            if desired is DesiredState.OFF:
                fs = self._failsafe_action()
                if fs:
                    if not observed.enable_controllable and not observed.connected:
                        return fs
                    if not observed.enable_controllable:
                        return fs + [Action(ActionKind.REPORT_ENABLE_BLOCKED)]
                    return fs + self._gated_disable(now, bypass_anticycle=_stop_is_a_demand)
                if not observed.enable_controllable and not observed.connected:
                    return [Action(ActionKind.NONE)]
                if not observed.enable_controllable:
                    # #548 — the contactor is app/cloud-locked (Wallbox
                    # Eco-Smart / Scheduled / Power-Sharing): SEM cannot
                    # open it. Issuing DISABLE every cycle is futile and
                    # hides the real cause from the user. Surface it.
                    return [Action(ActionKind.REPORT_ENABLE_BLOCKED)]
                # Row 1 — user-explicit OFF: open immediately, no grace —
                # then re-assert at the dwell, not every cycle.
                return self._gated_disable(now, bypass_anticycle=_stop_is_a_demand)
            # #552 — draw appeared AFTER idle had settled: not our wind-down
            # but a rogue self-start (KEBA auto-start, #315). Open the
            # contactor immediately, re-asserted every cycle it persists —
            # parity with the OFF row. The grace below stays reserved for
            # winding down a session SEM itself just stopped.
            if self._idle_settled:
                return self._gated_disable(now, bypass_anticycle=_stop_is_a_demand)
            # IDLE + drawing — flicker hold then confirm (rows 3-4).
            self._consecutive_idle_count += 1
            self._consecutive_idle_count = min(self._consecutive_idle_count, self._idle_disable_threshold)
            if self._consecutive_idle_count < self._idle_disable_threshold:
                return [Action(ActionKind.NONE)]
            return self._gated_disable(now, bypass_anticycle=_stop_is_a_demand)

        # desired is CHARGE — reset idle grace, and end any stop war: SEM
        # wanting the box to charge dissolves the disagreement (#763).
        self._end_stop_war()

        # desired is CHARGE — reset idle grace.
        #
        # Note on self-resume (#346): unlike the legacy actuator, which
        # force-disabled before applying ANY intent if the box was drawing
        # against consent, we do NOT disable-before-charge here. When we
        # want CHARGE and the box is already drawing (self-resumed during a
        # prior idle), the desired outcome is already happening — opening
        # then reclosing the contactor would be pointless churn. The
        # correct setpoint is asserted by START_AND_WRITE / WRITE below.
        # ``observed.self_charging`` therefore only drives the OFF/IDLE
        # rows above (where drawing IS against intent). Pinned by
        # ``test_charge_self_charging_does_not_disable_first``.
        self._consecutive_idle_count = 0

        # (#940) ANTI-CYCLE, close side — evaluated BEFORE the #536 enable
        # block on purpose. A hold enforced further down (inside the
        # adapter, or at ``send``) would be a SWALLOWED command: the
        # reconciler would still spend an ``_enable_attempts`` slot per
        # cycle, give up after five, and raise the "enable switch
        # unavailable/locked" Repair on a charger whose switch is fine.
        # A refusal must be visible to the layer that would retry, so it
        # lives where the retry is decided.
        #
        # Keyed on the RELAY's believed state, not on ``_charging_intent_
        # active``: that flag is SEM's session belief and is cleared by any
        # OFF cycle, so a stop that did not take (box still drawing, relay
        # still closed) would have had its heartbeat WRITE_CURRENT — the one
        # that feeds a KEBA failsafe watchdog — and its drift correction held
        # for five minutes along with the close. A relay already closed keeps
        # taking amp writes; the floor is about the relay, not the current.
        # An uncontrollable enable switch is excluded so #536 still reports.
        closes = self._contactor_closed is not True
        if closes and observed.enable_controllable:
            _hold = self.contactor_hold_s(closing=True, now=now)
            if _hold > 0:
                self._note_anticycle_hold("min_off", _hold, now)
                return [Action(ActionKind.NONE)]
        self._clear_anticycle_hold()

        # #536 — enable-switch reconciliation (prepended to the current
        # action). Keyed on the ACTUAL switch state, NOT on power, so a
        # full-but-plugged car (switch on, drawing 0 W) does not churn.
        enable_actions: List[Action] = []
        if not observed.enable_controllable and not observed.connected:
            # (#1032) No car: a switch the device makes unavailable has
            # nothing to start, so there is nothing to report.
            return [Action(ActionKind.NONE)]
        if not observed.enable_controllable:
            # Switch present but unavailable/unknown (locked / eco-smart):
            # SEM cannot drive it → charging is silently impossible. Surface.
            enable_actions.append(Action(ActionKind.REPORT_ENABLE_BLOCKED))
        elif observed.enabled is False:
            # Switch is OFF while we want to charge. Re-assert it — but with
            # BACKOFF so we don't fight a self-pausing charger forever (#536
            # start/stop oscillation; common on the Pulsar's
            # Autostart/Eco-Smart mode). Try hard for the first
            # ``max_enable_attempts`` cycles; after that, stop fighting and
            # surface the misconfig, probing once per retry interval.
            if self._enable_attempts < self._max_enable_attempts:
                self._enable_attempts += 1
                if self._enable_attempts >= self._max_enable_attempts:
                    self._enable_gave_up_at = now
                enable_actions.append(Action(ActionKind.ENABLE))
            elif now - self._enable_gave_up_at >= self._enable_retry_interval_s:
                # Backed off, retry window elapsed → a single probe.
                self._enable_gave_up_at = now
                enable_actions.append(Action(ActionKind.ENABLE))
            else:
                # Backed off, within window → surface, don't fight.
                enable_actions.append(Action(ActionKind.REPORT_ENABLE_BLOCKED))
        else:
            # enabled True (it stuck) or None (no readable switch) — the
            # contactor is where we want it; reset the backoff so a future
            # drop starts a fresh round of hard re-asserts.
            self._enable_attempts = 0
            self._enable_gave_up_at = 0.0

        if enable_actions and enable_actions[0].kind is ActionKind.REPORT_ENABLE_BLOCKED:
            # Switch is uncontrollable (locked / eco-smart / unavailable) —
            # SEM cannot drive the contactor, so DON'T also issue charge
            # commands: a successful command_current would clear the repair
            # we just raised, flapping it every cycle. Surface only.
            return enable_actions

        # (#1399) A paused box that only a button can resume. See
        # ``RESUME_PRESS_GAP_S``. Prepended like the #536 ENABLE, so on the
        # first cycle of a charge the press comes first, ``ensure_enabled``
        # claims the session, and ``command_current`` does not press again.
        if observed.charging or observed.self_charging:
            self._reset_resume_count()
        elif observed.resume_pressable and self._resume_press_due(now):
            enable_actions.append(Action(ActionKind.ENABLE))

        if not self._charging_intent_active and self._box_session_open:
            # (#1612) Back to charge after an idle that sent the box nothing:
            # the session SEM opened is still open there, its charging
            # failsafe still armed (only a stop re-arms it as the dead-man
            # OFF). Not a new session — rows 6-8 write what differs.
            self._charging_intent_active = True
        if not self._charging_intent_active:
            # Row 5 — TRANSITION into charging: open a session, arm the
            # failsafe, write. Gated on the desired transition (not on
            # observed.charging) so a not-yet-drawing charger doesn't
            # re-START every cycle. Recovery from a mid-charge device reset
            # is handled by the heartbeat WRITE below (command_current
            # re-opens a dropped KEBA session and keeps the already-armed
            # failsafe fed) — no re-arm spam needed.
            self._charging_intent_active = True
            self._last_write_at = now
            if self._sending:                      # (#1612) only a sent start
                self._box_session_open = True
            return self._stamp_close(
                enable_actions + [Action(ActionKind.START_AND_WRITE, amps)], now)
        if amps and observed.setpoint_a != amps:
            # Row 6 — target change or drift (failsafe revert) correction.
            self._last_write_at = now
            return self._stamp_close(
                enable_actions + [Action(ActionKind.WRITE_CURRENT, amps)], now)
        if refresh_due(self._last_write_at, now, self._heartbeat_s):
            # Row 7 — refresh to feed the device failsafe watchdog.
            self._last_write_at = now
            return self._stamp_close(
                enable_actions
                + [Action(ActionKind.WRITE_CURRENT, amps, refresh=True)], now)
        # Row 8 — current converged; still re-assert the enable switch if
        # it drifted off (enable_actions is empty in the common case).
        return self._stamp_close(enable_actions or [Action(ActionKind.NONE)], now)

    async def reconcile_and_apply(self, decision: ChargerDecision,
                                 adapter: "ChargerAdapter",
                                 power: ChargerPower, now: float) -> None:
        """Compute desired+observed, reconcile, execute the actions."""
        desired, amps = desired_from_decision(decision)
        # (#1612, review) The device says its session ended (a stop sent
        # outside this table, e.g. a current below the minimum routed to an
        # idle): no session of SEM's is open there any more.
        if getattr(getattr(adapter, "_device", None),
                   "_session_active", None) is False:
            self._box_session_open = False
        if desired is DesiredState.CHARGE and amps == 0:
            # Resolve the CHARGE_MAX sentinel to the hardware max so the
            # adapter writes a real value and drift detection works.
            amps = int(getattr(adapter, "max_current_a", 0)) or amps
        observed = observe(adapter, power)
        # (#1420) the guard's step-down on a box another app runs: actuate
        # lets exactly this cycle's write past the yield gate
        _dev = getattr(adapter, "_device", None)
        guard_lower = bool(
            desired is DesiredState.CHARGE
            and getattr(_dev, "external_yield", False) is True
            and getattr(_dev, "phase_guard_override", False) is True)
        actions = self.reconcile(
            desired, amps, observed, now,
            # (#940) a peak emergency bypasses the min-ON floor
            safety_stop=bool(decision.safety_stop),
            sending=commands_leave(adapter),
            guard_lower=guard_lower,
        )

        # #548 actuation observability — record desired + actions + whether a
        # stop is failing to take (charger still drawing while we DISABLE).
        self._last_desired = desired.name
        self._last_actions = [a.kind.name for a in actions]
        self._last_apply_at = now
        _drawing = bool(observed.charging or observed.self_charging)
        # (#763 round 3) Counts cycles the stop INTENT holds against a
        # live draw — not emitted DISABLEs. With the reassert dwell, the
        # write lands once a minute; the box defying it is still one
        # defiance per cycle, and the "stop is not taking" warning must
        # keep its ~3-cycle timing.
        _stop_intent_held = (
            any(a.kind is ActionKind.DISABLE for a in actions)
            or (desired in (DesiredState.OFF, DesiredState.IDLE)
                and now - self._last_disable_at < STOP_REASSERT_DWELL_S)
        )
        if _stop_intent_held and _drawing:
            self._stop_commanded_while_drawing += 1
            if self._stop_commanded_while_drawing in (3, 12, 60):
                _dev = getattr(adapter, "_device", None)
                if getattr(_dev, "observer_mode", False) is True:
                    # observer mode sends nothing: the box defies no stop
                    _LOGGER.debug(
                        "reconcile(%s): would have commanded STOP %d× while the "
                        "charger draws %.0f W (observer mode, nothing sent)",
                        self.charger_id, self._stop_commanded_while_drawing,
                        float(getattr(power, "power_w", 0.0) or 0.0),
                    )
                else:
                    _LOGGER.warning(
                        "reconcile(%s): commanded STOP %d× but charger still drawing "
                        "%.0f W (status/power says charging) — the stop is not taking. "
                        "Check the charger's stop control (enable switch %s, status %s).",
                        self.charger_id, self._stop_commanded_while_drawing,
                        float(getattr(power, "power_w", 0.0) or 0.0),
                        getattr(_dev, "start_stop_entity", None),
                        getattr(_dev, "charging_status_entity", None),
                    )
        elif not _drawing and not observed.blind:
            # (#1422) a blind cycle says nothing: the count and the Repair
            # wait for a reading
            self._stop_commanded_while_drawing = 0
            # #627 — the contactor is open again (user unplugged, car
            # finished, or a stop entity got configured): retire the repair.
            self._clear_stop_unenforceable(adapter)

        # ── #546 OFFER-STEADINESS PROBE (observe-only, DEBUG) ────────────
        # Diagnostic that pinned the 6↔9 A KEBA flap (#546, now resolved by
        # the managed-neutralize failsafe + delta-guard). Kept as a DEBUG
        # tool — logs desired/believed/hardware side by side so a future
        # flap can be re-diagnosed; gated on DEBUG so it's silent (and does
        # no per-cycle sensor read) on a normal INFO PROD.
        #   desired  = what SEM wants (this decision)
        #   believed = what SEM thinks it set (drives drift detection)
        #   hardware = the ACTUAL KEBA max_current sensor (ground truth)
        # BLIND_DRIFT = hardware ≠ believed → the box reverted and SEM didn't
        # see it. MIND_CHANGE = believed ≠ desired → SEM moved the target.
        if desired is DesiredState.CHARGE and _LOGGER.isEnabledFor(logging.DEBUG):
            try:
                _dev = getattr(adapter, "_device", None)
                # LIVE offered current from the configured current sensor
                # (#546). ``_dev.max_current`` is the static CONFIG CAP (32), not
                # the live offer — never use it here. KEBA's only live source is
                # the external sensor entity; None when unconfigured ("?").
                _hw = None
                _sensor = getattr(_dev, "current_sensor_entity_id", "") or ""
                _hass = getattr(_dev, "hass", None)
                if _sensor and _hass is not None:
                    _st = _hass.states.get(_sensor)
                    if _st is not None and _st.state not in (
                        "unknown", "unavailable", None, "",
                    ):
                        try:
                            _hw = int(round(finite_float(_st.state)))
                        except (ValueError, TypeError):
                            _hw = None
                _tags = []
                if _hw is not None and int(_hw) != int(observed.setpoint_a):
                    _tags.append(f"BLIND_DRIFT(hw{int(_hw)}≠belief{observed.setpoint_a})")
                if int(observed.setpoint_a) != int(amps):
                    _tags.append(f"MIND_CHANGE(belief{observed.setpoint_a}≠desired{amps})")
                _LOGGER.debug(
                    "EV-OFFER-PROBE(%s): desired=%dA believed=%dA hardware=%sA "
                    "drawn=%.0fW charging=%s actions=%s %s",
                    self.charger_id, int(amps), int(observed.setpoint_a),
                    ("?" if _hw is None else int(_hw)),
                    float(getattr(power, "power_w", 0.0) or 0.0),
                    observed.charging,
                    [a.kind.name + (f"@{a.amps}" if a.amps else "") for a in actions],
                    " ".join(_tags),
                )
            except Exception:  # the probe must never break actuation
                pass

        await self._apply_actions(actions, adapter, decision, power, now=now,
                                  only_current=guard_lower)

    async def _apply_actions(self, actions: list[Action], adapter: ChargerAdapter, decision: ChargerDecision, power: ChargerPower,
                             now: Optional[float] = None, *,
                             only_current: bool = False) -> None:
        """Execute the reconcile actions. Extracted (#700) so the one-shot
        warning behaviour is testable against the real action loop.

        ``now`` (#944) dates the stand-down's surfaces; it defaults to the
        cycle ``reconcile_and_apply`` just stamped."""
        if now is None:
            # getattr, like the #700 flag below: this loop is driven on bare
            # instances by the tests it was extracted for.
            now = getattr(self, "_last_apply_at", 0.0)
        # (#945) The other half of the enable-block hold, keyed on this
        # cycle's ACTIONS rather than on ``observed.enable_controllable``. A
        # switch that is readable but stuck OFF is controllable AND blocked,
        # so retiring the hold on readability reset it every single cycle:
        # the window never elapsed, the #536 Repair could never stand, and
        # the retire deleted one a previous lifetime had raised. "Is SEM
        # asserting this switch and not getting it?" is the question the
        # hold is actually about, and it is answered here for both sub-cases
        # at once.
        #
        # (#945 round 2) ENABLE counts as asserting. The re-asserts ARE the
        # episode — five of them, one per cycle, and only then does the
        # backoff turn into a REPORT. Treating them as quiet cycles both
        # restarted the clock 50 s before the verdict (so the warm-up hold
        # covered the wrong half of a restart) and DELETED a standing Repair
        # once per switch drop, re-raising it five cycles later: the same
        # churn the write side was taught not to cause, one layer up.
        _asserting = any(
            a.kind in (ActionKind.ENABLE, ActionKind.REPORT_ENABLE_BLOCKED)
            for a in actions)
        _dev = getattr(adapter, "_device", None)
        if _asserting:
            _arm = getattr(_dev, "_note_enable_unasserted", None)
            if callable(_arm):
                try:
                    _arm(now)     # opens/advances the clock; never a verdict
                except Exception as exc:  # noqa: BLE001 — never cost a cycle
                    _LOGGER.debug("_note_enable_unasserted() failed: %s", exc)
        else:
            _note_ok = getattr(_dev, "_note_enable_unblocked", None)
            if callable(_note_ok):
                try:
                    _note_ok(now)
                except Exception as exc:  # noqa: BLE001 — never cost a cycle
                    _LOGGER.debug("_note_enable_unblocked() failed: %s", exc)
        for action in actions:
            if action.kind is ActionKind.NONE:
                continue
            self._log_write(action, adapter, decision)
            # (#700) any action other than the unenforceable-report means the
            # intent moved or a mechanism appeared — re-arm the one-shot
            # warning so the NEXT unenforceable episode warns again.
            if action.kind is not ActionKind.REPORT_STOP_UNENFORCEABLE:
                self._stop_unenforceable_warned = False
            if action.kind is ActionKind.ENABLE:
                # #536 — re-assert the start/stop switch (idempotent).
                _left = await adapter.ensure_enabled()
                _ent = str(getattr(_dev, "start_stop_entity", "") or "")
                if _ent.startswith("button."):
                    # (#1399) a button has no "off": this is a resume press
                    if _left is not False:
                        _LOGGER.info(
                            "reconcile(%s): pressed %s — the car is plugged "
                            "in, nothing flows and the button can be pressed "
                            "(a paused charger) — %s", self.charger_id, _ent,
                            decision.reason)
                else:
                    _LOGGER.info("reconcile(%s): ENABLE — enable switch was "
                                 "off, re-asserting — %s", self.charger_id,
                                 decision.reason)
            elif action.kind is ActionKind.REPORT_ENABLE_BLOCKED:
                # #536 — switch present but uncontrollable (locked/eco-smart).
                _LOGGER.warning(
                    "reconcile(%s): enable switch unavailable/locked — charging "
                    "cannot start until it's controllable (unlock the charger / "
                    "leave eco-smart mode) — %s", self.charger_id, decision.reason)
                report = getattr(adapter, "report_enable_blocked", None)
                if report is not None:
                    # One clock for the whole episode — the cycle stamp the
                    # arm above used, never a second read of the wall (#945).
                    await report(now)
            elif action.kind is ActionKind.REPORT_STOP_WAR:
                # #763 — once per ONSET (the #700 pattern): the ceasefire
                # holds for half an hour and re-warning every 10 s cycle
                # would be its own flood. (#944) The onset is the CEASEFIRE:
                # each new one — the doubled window after a probe, or one
                # entered straight from a pause — is announced exactly once.
                serial = getattr(self, "_stop_war_ceasefire_serial", 0)
                onset = serial != getattr(self, "_stop_war_reported_serial", -1)
                if onset:
                    self._stop_war_reported_serial = serial
                    _LOGGER.warning(
                        "reconcile(%s): stop war detected — the charger keeps "
                        "restarting itself against SEM's stop (%d stop→redraw "
                        "round-trips). Standing down for %.0f min so the car "
                        "is not strobed into a charging fault; it may charge "
                        "at the box's stored minimum meanwhile. Two causes "
                        "look IDENTICAL from here. (1) The wallbox's own "
                        "auto-start/authorization re-closes the contactor on "
                        "the car's retry — disable charger-side auto-start, or "
                        "give SEM a stop mechanism the box respects. (2) "
                        "ANOTHER controller is commanding this same charger — "
                        "a second SEM instance (a test rig sharing the "
                        "hardware, with observer mode off), an HA automation, "
                        "or a vendor app. Check that first if one could "
                        "exist: it is cheap to rule out, and a stop that "
                        "starts holding the moment the other writer is "
                        "silenced is the proof. — %s",
                        self.charger_id, self._stop_war_rounds,
                        (self._stop_war_backoff_s or STOP_WAR_BACKOFF_S) / 60.0,
                        decision.reason)
                else:
                    _LOGGER.debug(
                        "reconcile(%s): stop-war ceasefire holding (%d rounds)",
                        self.charger_id, self._stop_war_rounds)
                # (#944) …and not only in the log. The warning was the whole
                # surface, and "SEM has given up" looked exactly like "all is
                # well" while the car drew from the house battery.
                await self._surface_stand_down(adapter, power, now, notify=onset)
                continue
            elif action.kind is ActionKind.REPORT_FAILSAFE_SUSPECTED:
                # (#823) once, by construction (_failsafe_reported). SEM
                # cannot write failsafe registers on a generic charger and
                # must not guess register numbers — the fix is a one-time
                # change on the box, so the output is instruction, not war.
                _LOGGER.warning(
                    "reconcile(%s): the charger re-enabled itself %.0f s "
                    "after SEM's stop, twice, to the second — that is a "
                    "charger-side failsafe/controller-timeout fallback, not "
                    "a car retrying. SEM will not fight it (#763). Fix it on "
                    "the box: look for a failsafe/fallback current setting "
                    "(KEBA: 'Curr FS' / 'Tmo FS') and set the fallback "
                    "current to 0.", self.charger_id, action.interval_s)
                report = getattr(adapter, "report_failsafe_suspected", None)
                if report is not None:
                    await report(action.interval_s)
            elif action.kind is ActionKind.CLEAR_FAILSAFE_SUSPECTED:
                _LOGGER.info(
                    "reconcile(%s): a stop has held past the learned failsafe "
                    "interval — the box appears fixed; retiring the repair",
                    self.charger_id)
                clear = getattr(adapter, "clear_failsafe_suspected", None)
                if clear is not None:
                    await clear()
            elif action.kind is ActionKind.REPORT_STOP_UNENFORCEABLE:
                # #627 — the stop is structurally impossible on this config.
                # (#700) Once per ONSET, not per cycle: the condition persists
                # for as long as the config lacks a stop mechanism, and at a
                # 10 s cadence the repeat wiped out days of log history on a
                # real install (8000+ entries). The first occurrence carries
                # the full instruction at WARNING; repeats drop to debug; the
                # flag re-arms when any other action lands (the intent moved
                # or a mechanism appeared), so a NEW unenforceable episode
                # warns again.
                if not getattr(self, "_stop_unenforceable_warned", False):
                    self._stop_unenforceable_warned = True
                    _LOGGER.warning(
                        "reconcile(%s): STOP is unenforceable — no stop service, "
                        "no charge-mode select, no start/stop entity, no "
                        "<domain>.disable, and the current entity cannot express "
                        "0 A. The car keeps drawing %.0f W against SEM's intent "
                        "(and on a battery install that power comes out of the "
                        "house battery). Configure a start/stop switch for this "
                        "charger. (Logged once — repeats at debug level until "
                        "the condition clears.) — %s",
                        self.charger_id,
                        float(getattr(power, "power_w", 0.0) or 0.0),
                        decision.reason,
                    )
                else:
                    _LOGGER.debug(
                        "reconcile(%s): STOP still unenforceable (%.0f W) — %s",
                        self.charger_id,
                        float(getattr(power, "power_w", 0.0) or 0.0),
                        decision.reason,
                    )
                self._report_stop_unenforceable(adapter, power)
            elif action.kind is ActionKind.DISABLE:
                await adapter.command_disable()
                _LOGGER.info("reconcile(%s): DISABLE — %s",
                             self.charger_id, decision.reason)
            elif action.kind is ActionKind.PARK_OFF:
                await adapter.command_park_off()
                _LOGGER.info(
                    "reconcile(%s): PARK OFF — car disconnected, box left "
                    "disabled so the next plug-in cannot auto-start",
                    self.charger_id)
            elif action.kind is ActionKind.START_AND_WRITE:
                # arm_failsafe() is a no-op unless opted in (#546, evcc-style).
                await adapter.arm_failsafe()
                await adapter.command_current(action.amps)
                _LOGGER.info("reconcile(%s): START %dA — %s",
                             self.charger_id, action.amps, decision.reason)
            elif action.kind is ActionKind.WRITE_CURRENT:
                # (#1530) the keep-alive was decided above (row 7): say so
                # to the device for this one write, so it does not ask its
                # own clock again and skip it
                _kdev = getattr(adapter, "_device", None) if action.refresh else None
                _set_refresh(_kdev, True)
                try:
                    if only_current:
                        # (#1420) the current only, on a box another app runs
                        await adapter.command_current(action.amps, only_current=True)
                    else:
                        await adapter.command_current(action.amps)
                finally:
                    _set_refresh(_kdev, False)
                _LOGGER.debug("reconcile(%s): WRITE %dA — %s",
                              self.charger_id, action.amps, decision.reason)
        # (#944) The stand-down's surfaces follow the CONDITION, not the
        # warning: up while SEM holds fire against a live draw, down once it
        # stops being true. The war ending or the window closing takes them
        # down at once. The draw stopping inside the window takes them down
        # after the debounce a disconnect gets (a real stop persists; a UDP
        # blip, or a car tapering at the threshold, is one cycle) — else the
        # Repair, and the user's "ignore" with it, would be deleted and
        # re-created every other cycle.
        if any(a.kind is ActionKind.REPORT_STOP_WAR for a in actions):
            self._stand_down_quiet = 0
            return
        if (getattr(self, "_stand_down_surfaced", None) is True
                and now < self._stop_war_backoff_until):
            self._stand_down_quiet += 1
            if self._stand_down_quiet < PARK_ON_DISCONNECT_CYCLES:
                return
        self._retire_stand_down(adapter)

    def _log_write(self, action: Action, adapter: ChargerAdapter, decision: ChargerDecision) -> None:
        """(#1084) Hand a write that leaves for the box to the decision log.

        Only the writes that change what the charger does: a current, a
        start, a stop, a park. ENABLE re-asserts and the REPORT/CLEAR rows
        send no command. Under observer mode the device's ``send`` withholds
        the write; the row is the same, flagged ``observer``. The log keeps
        only changes, so a re-asserted DISABLE or a heartbeat write of the
        same amps makes no row. Recording only.
        """
        log = getattr(self, "decision_log", None)
        if log is None:
            return
        # (#1084 review) everything below is recording only: nothing in it
        # may raise into the write it describes
        try:
            kind = action.kind
            if kind is ActionKind.DISABLE:
                verb, value = "disable", None
            elif kind is ActionKind.PARK_OFF:
                verb, value = "park_off", None
            elif kind in (ActionKind.WRITE_CURRENT, ActionKind.START_AND_WRITE):
                amps = int(action.amps or 0)
                verb, value = ("charge", float(amps)) if amps > 0 else ("stop", None)
            else:
                return
            from .decision_log import record_charger
            dev = getattr(adapter, "_device", None)
            observer = getattr(dev, "observer_mode", False) is True
            # the charger's own name, so two chargers' rows tell apart
            name = getattr(dev, "name", None)
            record_charger(log, decision, verb=verb, value=value,
                           observer=observer,
                           name=name if isinstance(name, str) else "")
        except Exception as e:  # noqa: BLE001 — recording only, never the send
            _LOGGER.debug("decision log: charger row not written: %s", e)

    # ── #627 stop-unenforceable repair plumbing ──────────────────────────
    def _device_and_hass(self, adapter: ChargerAdapter) -> tuple[Any | None, Any | None]:
        dev = getattr(adapter, "_device", None)
        hass = getattr(dev, "hass", None)
        return dev, hass

    def _report_stop_unenforceable(self, adapter: ChargerAdapter, power: ChargerPower) -> None:
        dev, hass = self._device_and_hass(adapter)
        if dev is None or hass is None:
            return
        from .repair_issues import raise_charger_stop_unenforceable
        raise_charger_stop_unenforceable(
            hass, self.charger_id,
            name=str(getattr(dev, "name", self.charger_id)),
            power_w=float(getattr(power, "power_w", 0.0) or 0.0),
            entity=str(getattr(dev, "current_entity_id", "") or "—"),
        )

    def _clear_stop_unenforceable(self, adapter: ChargerAdapter) -> None:
        dev, hass = self._device_and_hass(adapter)
        if dev is None or hass is None:
            return
        from .repair_issues import clear_charger_stop_unenforceable
        clear_charger_stop_unenforceable(hass, self.charger_id)

    # ── #944 stop-war stand-down surfaces ────────────────────────────────
    async def _surface_stand_down(self, adapter: ChargerAdapter, power: ChargerPower, now: float, *,
                                  notify: bool) -> None:
        """Put the stand-down where the owner can see it (#944).

        The Repair is raised once when the stand-down meets a live draw and
        taken down by ``_retire_stand_down``. The charger notification is once
        per CEASEFIRE (``notify``, keyed on the ceasefire serial), so a car
        that pauses and resumes inside one ceasefire is not a second push."""
        power_w = float(getattr(power, "power_w", 0.0) or 0.0)
        self._stand_down_power_w = power_w
        dev, hass = self._device_and_hass(adapter)
        name = str(getattr(dev, "name", None) or self.charger_id)
        minutes = max(0.0, self._stop_war_backoff_until - now) / 60.0
        # Raised on the edge, and updated in place (same issue id, so an
        # "ignore" survives) when what it says went stale: a new ceasefire
        # began without the draw ever stopping (a longer window), or the
        # onset read no watts (a cloud-polled box says "charging" a cycle
        # before its power does).
        serial = self._stop_war_ceasefire_serial
        if (self._stand_down_surfaced is not True
                or self._stand_down_raised_serial != serial
                or self._stand_down_raised_w <= 0.0 < power_w):
            self._stand_down_surfaced = True
            self._stand_down_raised_w = power_w
            self._stand_down_raised_serial = serial
            if hass is not None:
                from .repair_issues import raise_charger_stop_war_stand_down
                raise_charger_stop_war_stand_down(
                    hass, self.charger_id,
                    name=name, power_w=power_w, minutes=minutes)
        if not notify or dev is None:
            return
        # An observer rig may share the physical box (#855): its display is
        # somebody else's, and "SEM stood down" there would be a lie told by
        # an instance that commands nothing.
        if getattr(dev, "observer_mode", False) is True:
            return
        nm = getattr(getattr(dev, "_coordinator", None),
                     "_notification_manager", None)
        send = getattr(nm, "notify_charger_stand_down", None)
        if send is None:
            return
        try:
            await send(charger_id=self.charger_id, charger_name=name,
                       power_w=power_w, minutes=minutes)
        except Exception as e:  # noqa: BLE001 — a notification never costs a cycle
            _LOGGER.debug("reconcile(%s): stand-down notification failed: %s",
                          self.charger_id, e)

    def _retire_stand_down(self, adapter: ChargerAdapter) -> None:
        """Take the stand-down's surfaces down (#944). Once per offset; from
        ``None`` (boot) it clears once, in case a predecessor rebuilt away by
        an options reload left the Repair up."""
        if getattr(self, "_stand_down_surfaced", None) is False:
            return
        self._stand_down_surfaced = False
        self._stand_down_power_w = 0.0
        dev, hass = self._device_and_hass(adapter)
        if hass is None:
            return
        from .repair_issues import clear_charger_stop_war_stand_down
        clear_charger_stop_war_stand_down(hass, self.charger_id)


# ─────────────────────────────────────────────────────────────────
# Task 3 — effectful layer
# ─────────────────────────────────────────────────────────────────

def commands_leave(adapter: ChargerAdapter) -> bool:
    """(#1305) False when the device's ``send`` withholds every write —
    observer mode or an external yield — so nothing the reconciler decides
    this cycle reaches the box."""
    dev = getattr(adapter, "_device", None)
    if getattr(dev, "observer_mode", False) is True:
        return False
    # (#1381) the phase guard's stop is the one write a yield lets through, so
    # the dwell, the ceasefire and the contactor record must run for it
    if getattr(dev, "phase_guard_override", False) is True:
        return True
    return getattr(dev, "external_yield", False) is not True


def _set_refresh(device: Any, decided: bool) -> None:
    """(#1530) Stamp "this write is the keep-alive" on the device."""
    if device is None:
        return
    try:
        device.refresh_decided = bool(decided)
    except AttributeError:  # a frozen test double
        pass


def observe(adapter: ChargerAdapter, power: ChargerPower) -> ObservedState:
    """Read the observed state from the adapter (brand-agnostic)."""
    setpoint = int(round(float(getattr(getattr(adapter, "_device", None), "_current_setpoint", 0) or 0)))
    # #536 — actual enable-switch state. enable_state() returns
    # (enabled, controllable); default (None, True) for chargers with no
    # readable start/stop switch (KEBA / service / button control).
    enabled, controllable = None, True
    _enable_state = getattr(adapter, "enable_state", None)
    if _enable_state is not None:
        try:
            enabled, controllable = _enable_state()
        except Exception as exc:  # noqa: BLE001 — never let observe() throw
            _LOGGER.debug("enable_state() failed: %s", exc)
    # #627 — can ANY configured mechanism open the contactor? Unknown
    # (no device / probe raised) defaults True: a false alarm here would
    # raise a repair on every working install.
    stop_ok = True
    _can_stop = getattr(getattr(adapter, "_device", None), "can_stop_charging", None)
    if callable(_can_stop):
        try:
            stop_ok = bool(_can_stop())
        except Exception as exc:  # noqa: BLE001 — never let observe() throw
            _LOGGER.debug("can_stop_charging() failed: %s", exc)
    # (#940) Does SEM's own start/stop flip a relay on this charger? Read
    # from the device, which owns the dispatch list ``stop_session`` and
    # ``ensure_enabled`` actually walk. Unreadable (no device / a mock) →
    # False: no floor rather than a floor on a charger that never asked.
    surface = False
    _surface = getattr(getattr(adapter, "_device", None), "contactor_surface", None)
    if isinstance(_surface, bool):
        surface = _surface
    # (#1399) A resume button HA would press now, beside a car that is KNOWN
    # to be plugged in. An unknown plug presses nothing: a press is a start.
    pressable = False
    _press = getattr(adapter, "resume_pressable", None)
    if callable(_press):
        try:
            pressable = _press() is True
        except Exception as exc:  # noqa: BLE001 — never let observe() throw
            _LOGGER.debug("resume_pressable() failed: %s", exc)
    # (#1474) The stop the box keeps in its own memory, where it can be read.
    stop_held = None
    _held = getattr(adapter, "stop_reads_held", None)
    if callable(_held):
        try:
            _answer = _held()
            stop_held = _answer if isinstance(_answer, bool) else None
        except Exception as exc:  # noqa: BLE001 — never let observe() throw
            _LOGGER.debug("stop_reads_held() failed: %s", exc)
    car_known = (getattr(power, "connected", False) is True
                 and getattr(power, "plug_known", True) is not False)
    # (#1515) A measured "no draw" beside a stop control that reads
    # "stopped" is kept for the dark spell after it (``stop_in_place``).
    _note = getattr(adapter, "note_power_reading", None)
    if callable(_note):
        try:
            _note(power)
        except Exception as exc:  # noqa: BLE001 — never let observe() throw
            _LOGGER.debug("note_power_reading() failed: %s", exc)
    # (#1422) A dark power read is no answer; a status that answers is,
    # and so is the brand's own charging flag when it says "charging".
    charging = adapter.actual_charging(power)
    power_known = getattr(power, "power_known", True) is not False
    draw_known = power_known
    said_charging = False      # (#1515) a status or the flag says "charging"
    if not draw_known:
        _status = getattr(adapter, "status_answer", None)
        if callable(_status):
            try:
                _answer = _status()
                draw_known = isinstance(_answer, bool)
                said_charging = _answer is True
            except Exception as exc:  # noqa: BLE001 — never let observe() throw
                _LOGGER.debug("status_answer() failed: %s", exc)
        if not draw_known and getattr(power, "charging", False) is True:
            charging = draw_known = said_charging = True
    # (#1515) The charger's stop control reads "stopped" and no draw is
    # measured: a status or flag that says "charging" does not overrule it.
    # With the power dark, that holds only while the "no draw" read after
    # the stop is kept (``stop_in_place``); else the status says it draws,
    # so a stop that did not act is sent again. Then only a switch or
    # select that reads "stopped" is an answer (``blind``); a current
    # number on 0 A leaves the charger blind, as a silent status would.
    if said_charging:
        _in_place = getattr(adapter, "stop_in_place", None)
        if callable(_in_place):
            try:
                if _in_place(power) is True:
                    charging = False
                    draw_known = enabled is False or stop_held is True
            except Exception as exc:  # noqa: BLE001 — never let observe() throw
                _LOGGER.debug("stop_in_place() failed: %s", exc)
    return ObservedState(
        charging=charging,
        setpoint_a=setpoint,
        self_charging=adapter.is_self_charging(power),
        power_w=float(getattr(power, "power_w", 0.0) or 0.0),
        # (#1153) A car that is not KNOWN to be gone is "a charger that
        # cannot say" — the default above. A charger with no plug sensor
        # reads not-connected whenever it stops drawing; parking it off on
        # that left it off for good.
        connected=(bool(getattr(power, "connected", True))
                   or not bool(getattr(power, "plug_known", True))),
        enabled=enabled,
        enable_controllable=controllable,
        stop_controllable=stop_ok,
        resume_pressable=pressable and car_known,
        contactor_surface=surface,
        draw_known=draw_known,
        stop_held=stop_held,
    )



def charger_draws(adapter: ChargerAdapter, power: ChargerPower, *,
                  plug_reading_known: bool = True) -> Optional[bool]:
    """(#1423) Does THIS charger draw, by the reconciler's own reading?

    True: it draws (a status that says charging, the brand's own flag, or
    the power; #1515: a status or flag only while the stop control does not
    read "stopped" with no draw measured; with the power dark, no draw
    measured since the stop). False: a reading says it does not, or it cannot (a car
    known gone, a readable switch that reads off, a stop select that
    reads SEM's stop option). None: no reading either
    way (``ObservedState.blind``). The phase switch asks it, so a dark 0 W
    is never taken as a charger at rest.

    ``plug_reading_known`` False: the plug sensor gives no answer right
    now, so its "no car" is no answer either (a whole integration that
    drops out darkens both sensors). If the adapter cannot be read, a dark
    power read counts as no reading: a switch that waits is safe, one under
    load is not."""
    try:
        o = observe(adapter, power)
    except Exception as exc:  # noqa: BLE001 — a reading, never fatal
        _LOGGER.debug("charger_draws() could not observe: %s", exc)
        return None if getattr(power, "power_known", True) is False else False
    if o.charging or o.self_charging:
        return True
    if o.blind:
        return None
    if (not o.draw_known and not o.connected and not plug_reading_known
            and o.enabled is not False and o.stop_held is not True):
        return None
    return False
