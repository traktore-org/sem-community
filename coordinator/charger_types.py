"""Per-device primary types (arch/multi-charger-primary, v1.7.0).

Naming note: the module is called ``charger_types`` for historical
reasons (it started as EV-only). With v1.7.0's
arch/multi-inverter-battery-primary work it also houses
``InverterPower`` and ``BatteryPower``. Future rename to
``per_device_types`` is a cleanup task.



The multi-charger architecture migration moves SEM's data model from
``fleet-primary + per_charger shadow dicts`` (the v1.4.0 → v1.6.16
pattern) to ``per-charger-primary + fleet computed view`` (this file).

Every type here is **frozen** — immutable for the lifetime of a
control cycle. The cycle pipeline is:

    sensors  →  Dict[charger_id, ChargerPower]
                                |
                                v
    for each charger:  ChargerView = build_view(...)        ← pure
                       ChargerDecision = decide(view)        ← pure
                       actuate(adapter, decision)            ← side-effect

    FleetView is computed from the per-charger dict as a @property.

No field on these types is mutated after construction. Replace via
``dataclasses.replace(view, foo=bar)`` if you need an evolution.

These types do not yet replace ``PowerReadings.ev_power`` or any of
the fleet shadow dicts in :mod:`coordinator.types` — that swap happens
in Step 6 of the architecture migration. For now they coexist; the
adapter / decide / actuate steps (2, 3, 4) build against these types
and the legacy types simultaneously.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Mapping, Optional, Dict

from .plan_verdict import PlanVerdict
from .thin_sun import NOT_EVALUATED as THIN_SUN_NOT_EVALUATED, ThinSun

if TYPE_CHECKING:
    # Annotation-only — importing it for real would be circular (#786).
    from .types import PowerReadings


# ─────────────────────────────────────────────────────────────────
# Intent enum — what the decide step says the actuator must do
# ─────────────────────────────────────────────────────────────────

class ChargerIntent(Enum):
    """The actuator's command target, derived from ``ChargerDecision``.

    Intent is what we want the charger to BE doing — orthogonal to
    mode (user choice) and state (state-machine label). One intent
    maps cleanly to one ``ChargerAdapter`` method call. The mapping:

        IDLE              → adapter.command_idle()
        CHARGE_AT_AMPS    → adapter.command_current(amps)
        CHARGE_MAX        → adapter.command_max()
        DISABLE           → adapter.command_disable()

    Pre-architecture this was implicit in 200+ lines of branching
    inside ``_execute_ev_control``. Making it a first-class enum
    surfaces all the cases and lets the adapter encapsulate brand
    quirks (KEBA's 6A min, KEBA's self-resume, etc.) without
    polluting the actuator.
    """

    IDLE = "idle"
    """No charging; contactor open. Distinct from DISABLE in that
    IDLE is a temporary state (waiting for surplus), DISABLE is a
    permanent user-explicit OFF intent."""

    RELEASE = "release"
    """(#898) Hands-off. Charge mode *Off* means SEM sends NOTHING to
    this charger: no stop, no park-on-disconnect, no failsafe, no
    stop-war. The one exception is the transition INTO Off while SEM's
    own session runs — one DISABLE ends that session, then silence. A
    session the user started elsewhere is never touched (DigitalOptics,
    Fronius: SEM stopped a manual charge within a cycle while "Off")."""

    CHARGE_AT_AMPS = "charge_at_amps"
    """Charge at a specific amperage. The amps value comes from
    ``ChargerDecision.commanded_amps``."""

    CHARGE_MAX = "charge_max"
    """Charge at the charger's max — ``always_max`` mode or NOW
    strategy. The adapter resolves max from device config."""

    DISABLE = "disable"
    """User-explicit OFF — ``charge_mode = off``. The adapter MUST
    invoke the brand-specific disable (e.g. ``keba.disable``) so
    the contactor opens. Self-resume must be re-asserted every
    cycle until power drops below the handshake threshold."""


# ─────────────────────────────────────────────────────────────────
# Per-charger instantaneous power
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChargerPower:
    """One charger's instantaneous draw + connection state.

    Replaces the per-cycle reads of
    ``power.ev_power_per_charger[cid]`` /
    ``power.ev_connected_per_charger[cid]`` /
    ``power.ev_charging_per_charger[cid]`` scattered across the
    coordinator. The fleet sum at ``PowerReadings.ev_power`` becomes
    a ``@property`` over the per-charger dict in Step 6 of the
    migration.

    Sign: power_w >= 0 always (chargers don't discharge in SEM's
    supported brands). 0 W is handshake idle (~110 W on KEBA at
    plug-in); 500 W is SEM's "actually charging" threshold (#315/
    #346/#353).
    """

    charger_id: str
    power_w: float = 0.0
    connected: bool = False
    charging: bool = False
    """``charging`` is the brand sensor's own boolean (e.g.
    ``binary_sensor.keba_p30_charging_state``). On KEBA it lags
    real draw by ~5 s (#289); consumers should prefer
    ``power_w > 500`` for the "actually charging" decision and
    treat ``charging`` as informational."""
    plug_known: bool = True
    """(#1153) Whether ``connected`` is an answer. False for a charger
    with no plug sensor of its own that is not drawing: it shows a car
    only through its draw, so "not connected" there means "not known",
    not "no car". Defaults True: every reader keeps today's meaning."""
    power_known: bool = True
    """(#1422) Whether ``power_w`` is a reading: False when this charger's
    own power sensor gave no number this cycle. Its ``power_w`` is then the
    reader's 0.0, which is also what a stopped charger reads. Defaults True:
    every reader keeps today's meaning."""
    power_raw_w: Optional[float] = None
    """(#1425) This cycle's raw read of the same sensor, before the median
    (``power_w`` is the median). A car that starts by itself shows here one
    cycle before it shows in ``power_w``. None: no raw read (dark, or a
    caller that does not say) — then ``power_w`` decides, as before."""
    own_step_w: float = 0.0
    """(#1580) Watts of SEM's own last current step that the grid meter
    already shows and ``power_w`` does not yet (the median, the charger's
    poll): positive after a raise, negative after a cut. ``power_w +
    own_step_w`` is the car's draw on the meter's clock. 0 = nothing in
    flight, as before (``coordinator/own_step.py``)."""

    @property
    def car_absent(self) -> bool:
        """(#1153) "No car" as an answer, never as a missing one —
        unknown is not gone."""
        return not self.connected and self.plug_known


# ─────────────────────────────────────────────────────────────────
# Per-inverter instantaneous reading (v1.7.0 arch follow-up)
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class InverterPower:
    """One inverter's instantaneous power reading.

    Inverters are SOURCES — SEM observes them, doesn't command them
    (the inverter brand integration handles its own modes). The
    per-inverter dict on :class:`PowerReadings` replaces what was a
    single fleet ``solar_power`` field summed in ``sensor_reader``
    (multi-inverter Pattern E in CLAUDE.md, ``solar_power_list``).

    Fleet sum invariant:
        ``PowerReadings.fleet_solar_w ==
         sum(i.power_w for i in PowerReadings.inverters.values())``

    Pinned in ``tests/test_step8_invariants.py`` (Step 8 follow-up).
    """

    inverter_id: str
    """Stable identifier — entity name when populated by sensor_reader,
    or test fixture id. Used as the dict key."""

    power_w: float = 0.0
    """Instantaneous AC output (W). ≥ 0 by SEM convention."""

    # (#771) ``daily_kwh`` used to sit here. ``sensor_reader`` builds this
    # snapshot from an instantaneous power read and has no per-inverter energy
    # counter to fill it from, so it was 0.0 on every install ever — a
    # measurement-shaped default, which is #755 contract 1. Per-inverter daily
    # energy needs a producer before it needs a field.

    name: str = ""
    """Human-readable label (e.g. "SUN2000-1") for dashboard display."""


# ─────────────────────────────────────────────────────────────────
# Per-battery instantaneous reading (v1.7.0 arch follow-up)
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class BatteryPower:
    """One home battery's instantaneous power + state.

    Like inverters, batteries are OBSERVED, not commanded by SEM
    (the battery brand integration owns its own control loop;
    SEM only requests battery_priority via the inverter side).

    Fleet sum invariant:
        ``PowerReadings.fleet_battery_w ==
         sum(b.power_w for b in PowerReadings.batteries.values())``

    Sign: positive = charging, negative = discharging — matches
    SEM convention (CLAUDE.md).
    """

    battery_id: str
    """Stable identifier — entity name when populated by sensor_reader."""

    power_w: float = 0.0
    """Instantaneous power (W). + = charge, − = discharge."""

    soc_pct: Optional[float] = None
    """State of charge (0-100), or ``None`` while this unit's SOC is
    unresolved — undetected sensor or a modbus source still warming
    after a restart (#694: publishing 0.0 there made a warming battery
    indistinguishable from an empty one). Fleet SOC is the
    capacity-weighted average over the RESOLVED units."""

    capacity_kwh: float = 0.0
    """Nameplate capacity for this unit. Used by the fleet SOC
    weighted average + battery_assist budget math."""

    # (#771) ``daily_charge_kwh`` / ``daily_discharge_kwh`` deleted — same
    # reason as ``InverterPower.daily_kwh``: nothing ever wrote them.

    name: str = ""

    power_read: bool = False
    """(#1167) True only when THIS unit's power sensor answered with a
    number this cycle (both sides for a two-sensor pair) and the number is
    one a battery can produce. ``power_w`` is 0.0 on a dark read, which is
    also what an idle pack reads. The fleet's flag cannot stand in for it:
    one dark unit would make every other unit's 0 W no reading too.
    (#1170) ``SEMData.to_dict`` publishes this unit's power and status as
    None while it is False, so its entity shows no 0 W."""

    soc_read: Optional[bool] = None
    """This unit's OWN SOC sensor: True when it gave a level this cycle,
    False when it is dark, None when the unit has no SOC sensor of its own
    (then only the fleet flag can say). ``soc_pct`` is None in both of the
    last two cases, so it cannot tell them apart. The coordinator read a
    ``soc_unavailable`` field that never existed here; only test fakes had
    it (a ruflo review, 03.12.2026)."""


# ─────────────────────────────────────────────────────────────────
# Per-device RUNTIME state (Group A + B of the arch follow-up)
# ─────────────────────────────────────────────────────────────────
#
# Runtime types are MUTABLE — they hold per-cycle state that evolves
# across the coordinator's lifetime: availability flags, last-known
# values used by smoothing fallbacks.
#
# Distinct from the FROZEN ``InverterPower`` / ``BatteryPower``
# types above — those are snapshots of the per-cycle SENSOR reading.
# The runtime is the persistent record across cycles.
#
# (#771) There is no ``InverterRuntime``. There was one — declared in the
# v1.7.0 arch follow-up alongside its per-inverter dict on ``EnergyTotals``,
# with a daily-kWh accumulator, an availability flag and a docstring claiming
# it drove a ``sensor.sem_inverter_<id>_available`` binary sensor. Nothing
# ever constructed one, on any path, so every field on it was dead and the
# binary sensor never existed. It is deleted rather than wired up: inverters
# are observed-only, and their fleet total is already reconciled against the
# per-string breakdown in ``HealthCheck.check_ledger_partitions``.

@dataclass
class BatteryRuntime:
    """Coordinator-level state for ONE home battery.

    Unlike inverters, batteries DO get the full decide/actuate
    treatment (Group B of this PR) — they have a real command
    surface (discharge limiting, forced charge). But the runtime
    dataclass itself is just the persistent state; the adapter
    holds the brand-specific service-call details.
    """

    battery_id: str
    # (#771) No ``daily_charge_kwh`` / ``daily_discharge_kwh`` /
    # ``daily_kwh_date`` — the coordinator builds this runtime from a power
    # reading (``_run_battery_pipeline``) and never had a per-battery energy
    # counter to fill them from. The fleet battery rows are the real ledger.
    last_known_soc: float = 0.0
    last_known_w: float = 0.0
    capacity_kwh: float = 0.0
    """Nameplate capacity of this unit. Used by the fleet
    capacity-weighted SOC and by the scheduler's deficit math."""
    available: bool = True
    name: str = ""
    #: (#1179) ``last_known_soc`` / ``last_known_w`` are this unit's own
    #: readings this cycle (not held, not the 0.0 of a sensor that never
    #: answered). ``False`` — a view built without them — reads nothing.
    soc_read: bool = False
    power_read: bool = False


# ─────────────────────────────────────────────────────────────────
# (#771) There are no per-inverter / per-battery flow slices
# ─────────────────────────────────────────────────────────────────
#
# ``InverterFlows`` and ``BatteryFlows`` were declared here as the
# per-inverter and per-battery mirrors of ``ChargerFlows``, above a
# comment asserting that
#   sum(flows.per_inverter[i].solar_to_X) == flows.solar_to_X
# "holds by construction". It did not hold by construction or any
# other way: ``PowerFlows`` has ``per_charger`` and nothing else, so
# there was no container for the slices, and ``flow_calculator``
# never built one. The invariant was a claim about an algorithm that
# does not exist, and the only tests were frozen-dataclass shape pins
# — theorems about ``@dataclass(frozen=True)``.
#
# That is #771's complaint in its purest form: a per-device row that
# READS as reconciled against the fleet identity while nothing
# computes it. Deleted rather than filled in, because filling it in
# means writing the attribution first and the type after.
#
# ``ChargerFlows`` stays and is real: ``flow_calculator`` fills
# ``PowerFlows.per_charger`` in priority order and integrates it into
# ``EnergyFlows.per_charger``, which is what
# ``HealthCheck.check_ledger_partitions`` reconciles.


# ─────────────────────────────────────────────────────────────────
# Battery decide/actuate types (Group B Steps 2-4)
# ─────────────────────────────────────────────────────────────────

class BatteryIntent(Enum):
    """What ``actuate_battery`` should ask the adapter to do.

    Mirrors :class:`ChargerIntent` for batteries. One intent maps to
    exactly one adapter method — the actuator doesn't branch on
    brand or anything else.
    """

    NORMAL = "normal"
    """Default discharge limit (the brand's hardware max).
    Adapter calls ``number.set_value(max_discharge_w)`` or
    equivalent. The "no protection active, no force charge" state."""

    LIMIT_DISCHARGE = "limit_discharge"
    """Reactive protection during night EV charging — hold
    discharge to a specific watts value (typically home consumption,
    1:1 limit). Formerly the ``BatteryProtectionMixin`` logic (#624)."""

    FORCE_CHARGE = "force_charge"
    """Proactive grid-to-battery charge with target SOC and power.
    Today's ``BatteryChargeScheduler`` SCHEDULED state."""

    STOP_FORCE_CHARGE = "stop_force_charge"
    """End a forced charge — target reached, window ended, or
    scheduler decided NOT_NEEDED. Different from ``NORMAL`` because
    the adapter may need a brand-specific stop service
    (``huawei_solar.stop_forcible_charge``) instead of just
    setting back to default."""

    FORCE_DISCHARGE = "force_discharge"
    """#523 Tier 3 — proactive battery → GRID discharge (arbitrage).
    Sell stored energy when the dynamic export price is high and the
    sale beats the cost of recharging later. Hardware-gated: only
    adapters with ``supports_forced_discharge`` actuate it."""

    STOP_FORCE_DISCHARGE = "stop_force_discharge"
    """End a forced discharge — export no longer profitable or SOC
    hit the reserve floor. Restores the brand default."""

    OFF = "off"
    """#523 (RienduPre) — SEM is fully hands-off this battery. On the
    transition INTO off the adapter does a one-time clean handoff (clear
    any SEM force command, release the strategy, un-limit the discharge)
    so the battery isn't stranded in a SEM-imposed state, then stays
    completely silent — no protection, no scheduler, no arbitrage. The
    inverter runs the battery on its own. Bypasses every other branch in
    ``decide_battery`` (highest precedence)."""


class ExportIntent(Enum):
    """(#955) What ``actuate_export`` should ask the inverter to do.

    A HOUSE axis, not a per-battery one: the meter is one meter, and no
    per-device decider owns net export — it is solar, battery, EV and loads
    together. That is why this is its own intent rather than a field on
    :class:`BatteryDecision`.
    """

    NONE = "none"
    """Nothing to write this cycle — the guard is idle, holding, or off."""

    LIMIT = "limit_export"
    """Cap grid feed-in at ``watts`` (0.0 for a closed meter)."""

    RELEASE = "release_export"
    """Put the feed-in limit back to what SEM found."""


@dataclass(frozen=True)
class ExportDecision:
    """One cycle's export intent — the output of ``decide_export(fleet)``."""

    intent: ExportIntent = ExportIntent.NONE
    watts: float = 0.0
    reason: str = ""
    #: (#1174) why, as a stable code and its numbers — recorded only
    reason_code: str = field(default="", compare=False)
    reason_params: Mapping[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class BatteryDecision:
    """The output of ``decide_battery(view)`` for ONE battery this
    cycle. Immutable; consumed by ``actuate_battery``.
    """

    battery_id: str
    intent: BatteryIntent
    discharge_limit_w: float = 0.0
    """Used iff intent == LIMIT_DISCHARGE."""
    target_soc: float = 0.0
    """Used iff intent == FORCE_CHARGE."""
    charge_power_w: float = 0.0
    duration_min: int = 0
    discharge_power_w: float = 0.0
    """Used iff intent == FORCE_DISCHARGE (#523) — battery→grid power."""
    floor_soc: float = 0.0
    """Used iff intent == FORCE_DISCHARGE (#523) — stop discharging at
    this reserve SOC."""
    reason: str = ""
    room_capped: bool = False
    """(#1069) FORCE_CHARGE / STOP_FORCE_CHARGE shaped by the room under the
    grid limit: actuation lowers it at once, raises it only after the room
    held, and restarts after a no-room stop only with clear room."""
    follows_load: bool = False
    """(#1173) LIMIT_DISCHARGE whose watts ARE the house load (the EV clamp,
    the grid-funded clamp): actuation raises it only to a level the house
    has held for a while. ``False`` — a target (the hold, a peak cover owed,
    the blind release, the cars' share) — rises at once. Lowering is the
    same for both."""
    # (#1174) The reason as a stable code and its sentence's numbers —
    # recorded only, left out of equality (see ChargerDecision).
    reason_code: str = field(default="", compare=False)
    reason_params: Mapping[str, Any] = field(
        default_factory=dict, compare=False)
    #: (#1179) What the pack showed this cycle (``decide_battery.pack_reading``),
    #: for the discharge limit's floor rule: its own SOC when it sent nothing
    #: while the home bought from the grid with no sun, else ``None``…
    pack_idle_soc: Optional[float] = field(default=None, compare=False)
    #: …and whether its own power moved more than 100 W either way.
    pack_moves: bool = field(default=False, compare=False)
    #: (#1362) what this pack gives the house this cycle (SEM's sign: below 0
    #: is discharge): its own power, counted only up to what all packs of
    #: the entry give together; ``None`` when it was not read — for the
    #: check that a hold made through a select is kept
    #: (``decide_battery.held_pack_w``).
    pack_w: Optional[float] = field(default=None, compare=False)


@dataclass(frozen=True)
class BatteryView:
    """All inputs needed to decide for ONE battery this cycle.

    Built once per battery at the top of the coordinator's per-
    battery loop. Pure ``decide_battery(view)`` reads only from
    this view — no coordinator state.
    """

    runtime: "BatteryRuntime"
    config: "Mapping[str, Any]"
    fleet: "FleetContext"
    charging_state: str
    """Current SEM ChargingState (string form). Drives the
    LIMIT_DISCHARGE gate (active iff NIGHT_CHARGING_ACTIVE)."""
    ev_charging: bool
    """Whether any charger in the fleet is currently *drawing* power.
    This flag flaps with bursty cars (e.g. a Renault Zoe that pulses
    on/off), so it is NOT used alone to gate the discharge protection
    — see ``ev_connected``."""
    home_consumption_w: float
    """Used as the discharge limit when LIMIT_DISCHARGE fires
    (the 1:1 protection)."""
    ev_connected: bool = False
    """Whether any charger in the fleet has a vehicle plugged in
    (cable connected), regardless of whether it is drawing right now.
    The discharge-protection gate keys off this so the clamp HOLDS
    steady through a bursty car's on/off pulses instead of flickering
    with ``ev_charging`` — which would let the battery drain between
    bursts and then feed the next pull. See decide_battery."""

    # (#778) The forecast budget and its dynamic floor, for the export
    # sink. Defaults keep every existing install untouched: no master
    # switch, no budget, and a dynamic floor of None contributes nothing
    # to the max() rather than being read as a floor of zero.
    ev_drew_recently: bool = True
    """(#1199) A car drew in the last 15 minutes. The discharge clamp holds
    for a plugged-in car only while this is true; an idle car is not fed."""
    ev_wants_pack: bool = False
    """(03.09) A CONNECTED charger in *Solar + battery* mode — the consent
    the charger side already acts on (``_battery_assist_split``), so the
    discharge clamp reads the same one instead of a separate master switch."""
    ev_pack_shared_w: Optional[float] = None
    """(#1130) With a connected car whose mode must not use the pack: the
    assist the cars that may use it were offered this cycle. The clamp
    then holds the pack at house + this. ``None`` = no such car."""
    battery_spendable_kwh: float = 0.0
    forecast_spending_enabled: bool = False
    dynamic_floor_pct: "Optional[float]" = None
    ev_help_allowed: bool = True
    #: (#1469) A connected car is driven by the "no cheaper hour" step: the
    #: pack stays at the house plus what helped cars were offered
    #: (``ev_pack_shared_w``), never the stepped car's draw. False = as before.
    ev_step_brake: bool = False
    """(#1381) May the pack feed the connected cars at all? True when no
    car is connected or at least one connected charger's own battery-help
    switch allows it. The one answer the battery side asks; the install-wide
    switch it used to read is gone."""
    battery_permissions: "Any" = None
    """(#778) The user's per-permission choices, tri-state: a key absent means
    UNSET and the legacy rule decides. ``None`` here is the same as an empty
    mapping — every existing install keeps today's behaviour. Carried on the
    view rather than read from config inside ``decide_battery`` because that
    function is pure: everything it decides on arrives through the view."""
    scheduler_decision: "Any" = None
    """The output of today's ``BatteryChargeScheduler.evaluate()``.
    Typed as ``Any`` so importing scheduler types in this module
    isn't load-bearing — the actual type is
    :class:`SchedulerDecision` from ``battery_charge_scheduler.py``."""
    grid_funded_load_w: float = 0.0
    """(#620) Total draw of loads currently running on the cheap-hours
    GRID top-up ("Finish overnight from: Grid"). The battery must not
    fund these — decide_battery subtracts this from the home-load
    discharge limit so the grid actually feeds them. Without it the
    inverter's self-consumption logic covers the load from the battery
    and the Battery/Grid picker choices behave identically
    (observed live, PROD 2026-07-22)."""
    plan_gate: "Any" = None
    """(#638 one-gate C4) The joint plan's trust-rule verdict for the
    ``battery`` demand this cycle (a ``PlanGate``, typed ``Any`` for the
    same import-lightness reason as ``scheduler_decision``). The
    scheduler says WHAT (deficit, target, power, economics); this says
    WHEN. ``None``/uncovered ⇒ no force-charge — pre-charge is
    optimization, not guarantee."""
    arbitrage_sell: "Any" = None
    """(#638 one-gate C6) The plan's WHEN for the arbitrage sell —
    ``(in_block, per_battery_power_w)`` from ``arbitrage_sell_gate``,
    already fleet-split by the pipeline. ``None``/closed ⇒ no sell this
    cycle regardless of the live economics verdict."""

    forecast_sell: "Any" = None
    #: (arc #921) the cycle's sink verdicts — {sink: SinkVerdict}; None/{} = every sink OPEN.
    #: (#1362) the own power of EVERY battery of the entry this cycle (SEM's
    #: sign; ``None`` for one that was not read). One hold select serves them
    #: all, so a pack's discharge counts only up to their sum: two packs on
    #: one inverter level out after a load ends, one giving what the other
    #: takes. Empty — a view built without it — means this pack only.
    packs_w: tuple[Any, ...] = ()
    sink_verdicts: "Any" = None
    #: (#892) the morning window is genuinely OPEN this cycle: the switch is on
    #: AND the verdict is open. decide_battery reads THIS, never the raw verdict —
    #: the disabled sentinel is also "open" (legacy rule) and must not lift the
    #: EV protection clamp (review of the first cut: it did, on every install).
    morning_window_open: bool = False
    """(#778) ``(in_block, per_battery_power_w)`` from ``forecast_sell_gate``
    — the SPEND twin of ``arbitrage_sell``, fleet-split by the pipeline.
    decide_battery consults THIS gate when the verdict carries
    ``from_forecast_spend``; arbitrage verdicts never read it."""
    #: (#1025) a battery boost runs: the pack may feed the car down to THIS
    #: floor, in percent. None without a boost.
    battery_boost_floor_soc: Optional[float] = None
    #: (#1439) This pack is kept full until the cheap hours end by its grid
    #: charge's own settings: the switch is on, little sun is coming, SEM
    #: cannot cap it, and its charge sets a target number. False = as before.
    keep_full_by_charge: bool = False
    #: (#1439 r2) The battery's own reserve on the number that hold writes
    #: (the user's value; SEM's saved one while SEM holds it), in percent.
    #: A level at or under it is no hold. None: not kept that way, or not
    #: known — SEM's reserve stands in.
    keep_full_floor_pct: Optional[float] = None
    #: (#1439 r3) The forced charge SEM runs on this pack is the keep-full
    #: hold (True) or another charge (False); None: none landed. From what
    #: landed (``actuate_battery``); after a restart (#1465) from the kind
    #: saved with SEM's record of the charge, False when none was saved.
    forced_charge_is_hold: Optional[bool] = None
    #: (#1066) What SEM knows about a forced charge / discharge on this
    #: battery, one per direction (:func:`decide_battery.forced_ops`):
    #: ``None`` — unknown (a fresh adapter; one from a prior instance may
    #: run), ``True`` — SEM started one and its stop has not landed,
    #: ``False`` — stopped. A scheduler stop verdict wins only while its
    #: direction is not ``False``; a ``True`` is stopped before any other
    #: command. ``None`` keeps a view built without an adapter on the old
    #: precedence.
    sem_forced_charge: Optional[bool] = None
    sem_forced_discharge: Optional[bool] = None
    #: (#1066) cycles in a row the stop of such an op has not landed
    #: (:func:`decide_battery.stop_misses`); 0 when nothing is pending.
    sem_stop_misses: int = 0
    #: (#1179) this cycle's ``(grid import W, sun W)`` when both are a
    #: measurement (:func:`decide_battery.sale_stall_site`), else ``None``.
    grid_and_sun: Optional[tuple[Any, ...]] = None


# ─────────────────────────────────────────────────────────────────
# Per-charger calendar-reset energy
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChargerEnergy:
    """One charger's calendar-reset energy counters.

    Single epoch — calendar midnight. The legacy sunrise-reset
    counter that bit autarky in #279 / #345 becomes a derived
    ``@property`` in Step 7 (``daily_kwh_since_sunrise =
    day_kwh - kwh_at_sunrise``), not a parallel accumulator on
    a different clock.
    """

    charger_id: str
    day_kwh: float = 0.0
    """kWh delivered today (calendar-reset, midnight)."""

    session_kwh: float = 0.0
    """kWh delivered this session (since last plug-in). Reset
    by the actuator when the charger reports a new session
    via the brand's session_energy sensor."""


# ─────────────────────────────────────────────────────────────────
# Per-charger decision (the output of decide())
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ChargerDecision:
    """The output of ``decide(view)`` — what one charger should do
    this cycle.

    Replaces the chain
    ``charging_strategy: str → ChargingState: str → _cycle_ev_budget:
    EVBudget → commanded_current: float`` that pre-architecture
    spread across ``_determine_charging_strategy`` +
    ``ChargingStateMachine.update_state`` + ``_execute_ev_control``.

    All fields are computed once in ``decide`` and consumed by
    ``actuate``. No re-derivation downstream. The post-cycle
    snapshot stored on the coordinator is the same ChargerDecision
    so dashboard sensors and notifications read a single
    consistent truth.
    """

    charger_id: str

    mode: str
    """The resolved per-charger charge mode (one of
    ``EV_CHARGE_MODES``). Resolved here so downstream consumers
    don't re-read ``effective_charge_mode_for``."""

    intent: ChargerIntent
    """What the actuator must do this cycle."""

    commanded_amps: int = 0
    """Used iff ``intent == CHARGE_AT_AMPS``. Always 0 for IDLE/
    DISABLE; ignored for CHARGE_MAX (the adapter resolves)."""

    budget_w: float = 0.0
    """Watts allocated to this charger this cycle. Carried on the
    decision so the dashboard sensor reads it without re-running
    the budget calculation."""

    reason: str = ""
    """Human-readable explanation — appears in the
    ``charging_strategy_reason`` sensor and in DEBUG logs.
    Examples: 'solar mode, surplus 4200W, ramp to 5A',
    'off mode — explicit user disable', 'night mode + min_plus_solar
    floor, deadline 06:00'."""

    capped_by_limit: bool = False
    """(#905) True when a LIMIT — the #864 slot guard, a peak shed — bounded
    ``commanded_amps`` below what the mode asked for. The stability layer
    lands a capped DOWNWARD move in the same cycle (no ramp, no debounce,
    never held above it by a blind-cycle hold): a limit is not a preference.
    PROD 02.09: the guard said 10 A, the wire carried 14→12 A for two more
    minutes and the slot set the month's peak."""
    peak_paused: bool = False
    """(#1069) An IDLE because the peak slot has no room for this charger's
    minimum current. Not a mode's verdict: the stability layer bridges it
    for the user's disable delay and restarts only after the enable delay —
    in EVERY mode, day or night, the same rule surplus charging uses. Before
    this the clamp floored at 6 A and the car flipped on/off every cycle
    against a limit near its minimum."""
    redirect_w: float = 0.0
    """(#899) Battery-charge watts this decision credited to the car
    ("redirect"). Carried so the loop can check it against the meter
    next cycle — sustained grid import with a redirect in the budget means
    the pack did not yield, and the redirect is dropped for the session.

    ALL of them, by whichever route: the forecast redirect and the #576
    position reclaim both spend the pack's charging watts on the same bet,
    and round 1 recorded only the first. The reclaim is the route a stock
    install takes (charger seeds at priority 3, pack at 100), so the check
    ran for a year on the rarer of the two and read zero on the common one.
    A route that adds pack watts here and does not say so is the bug."""
    bridgeable: bool = True
    """For an IDLE decision: is this a TRANSIENT dip worth holding the
    contactor through (a passing cloud while real surplus / battery
    assist exists) — or a STRUCTURAL stop (sun gone, battery below
    buffer with no real surplus, or a not-cheap tariff window) that the
    stability layer must NOT bridge by importing grid?

    Single source of truth (computed in ``decide`` where the SoC /
    surplus / tariff data already lives) so ``charge_stability`` does NOT
    re-derive it. ``True`` for CHARGE decisions and transient idles (the
    bridge holds for the full disable delay); ``False`` for structural
    idles (the bridge stops on the short grace). Honours the dataclass
    contract: 'All fields are computed once in decide … no re-derivation
    downstream.'"""

    assist_w: float = 0.0
    """(#885) The share of ``budget_w`` the home BATTERY is funding —
    the post-netting Zone 3/4 assist potential, 0.0 everywhere else.

    Carried here because the coordinator has to know what this charger
    took out of the one pack allowance, so the next charger and the
    load pass both see a budget net of it. It was briefly RE-DERIVED at
    the call site (commitment minus the solar this charger could see),
    which is exactly the second-implementation-drifts class ``#282``
    exists to prevent: ``decide`` already computed this number, so
    ``decide`` reports it. Honours the dataclass contract: 'All fields
    are computed once in decide … no re-derivation downstream.'"""

    safety_stop: bool = False
    """(#940) This stop is a SAFETY stop and must not wait.

    #940 gave a switch-controlled charger's contactor a minimum ON — once
    SEM closes the relay it stays closed for a few minutes, so a decision
    that flaps cannot toggle it every 20 s. A guarantee the house makes to
    itself must be senior to that comfort: the peak EMERGENCY shed sets
    this, and the reconciler opens the contactor on the cycle it asks.
    Everything else — a mode change, a cloud, a target
    reached — waits out the floor.

    Deliberately NOT derived from ``bridgeable``: that field answers "is
    this dip transient", which a max-SOC stop also answers False, and a
    full car is not an emergency. One flag, one meaning."""

    # (#1174) The reason as a stable code (``reason_codes``) and the few
    # numbers its plain sentence names. Recorded only — never read by a
    # decider, and left out of equality so no comparison moves.
    reason_code: str = field(default="", compare=False)
    reason_params: Mapping[str, Any] = field(
        default_factory=dict, compare=False)

    # (#1381, charger owner) WHO made this decision and at which precedence
    # (``charger_owner.CommandClass``; 0 = the plain mode decision, nobody
    # stamped it). Provenance only — left out of equality, like the reason
    # code, so no comparison moves.
    source: str = field(default="", compare=False)
    klass: int = field(default=0, compare=False)


def solar_commitment_w(
    decision: ChargerDecision,
    *,
    phases: int,
    voltage: float,
    max_current_a: float,
) -> float:
    """Solar this charger claims out of the cycle's shared surplus (#665).

    The coordinator's per-charger loop accumulates this into
    ``_solar_committed_w_per_cycle`` and threads the running total into
    the next (lower-priority) charger's ``ChargerView.fleet.solar_committed_w``,
    so the cascade hands each charger only the surplus its seniors left.

    This lives here, named and importable, for one reason: it is the
    arithmetic the scenario harness must run to have honest multi-charger
    coverage. Before #665 it was inline in ``_async_update_data``, so the
    harness could only re-implement it test-side — and a re-implementation
    that drifts asserts nothing. One function, one caller in production,
    one caller in the harness: the two cannot disagree.

    Only the two CHARGE intents commit. IDLE and DISABLE claim nothing —
    an off-mode or idling charger must not shrink the surplus its
    lower-priority siblings can see (the invariant
    ``test_351_umbrella_regression.py::TestM5`` pins from the other side).

    Args:
        decision: This charger's ``decide()`` output.
        phases: The charger's phase count.
        voltage: The charger's per-phase voltage.
        max_current_a: The charger's ceiling, used for ``CHARGE_MAX``
            where ``commanded_amps`` is not meaningful (the adapter
            resolves the actual current).

    Returns:
        Watts of solar this charger claims — 0.0 for non-charging intents.
    """
    if decision.intent is ChargerIntent.CHARGE_AT_AMPS:
        # Never credit more than the budget the decision was granted:
        # commanded_amps can be raised by a floor (deadline / Min) that
        # grid or battery funds, and grid-funded watts are not solar.
        return max(0.0, min(
            float(decision.budget_w),
            float(decision.commanded_amps) * float(phases) * float(voltage),
        ))
    if decision.intent is ChargerIntent.CHARGE_MAX:
        return max(0.0, float(max_current_a) * float(phases) * float(voltage))
    return 0.0


def commanded_power_w(
    decision: ChargerDecision,
    *,
    phases: int,
    voltage: float,
    max_current_a: float,
) -> float:
    """Watts this decision commands — the whole commitment, whoever funds it.

    :func:`solar_commitment_w` answers "how much of the shared SOLAR surplus
    does this charger claim", so it caps at ``budget_w``. This answers the
    other question: how much power will flow if the actuator applies the
    decision — grid-funded deadline amps and battery-funded floors included.

    Two callers, one number: the night peak budget's per-charger commitment
    (which normally reads the setpoint the actuator wrote — and under
    observer mode nothing writes one), and the WOULD payload that observer
    mode publishes. A charger that would pull 6.9 kW must say 6.9 kW in
    both, or a two-charger simulation hands the junior charger phantom
    headroom.

    A third caller asks the same arithmetic a COUNTERFACTUAL question:
    ``ev_control._power_on_offer_w`` passes ``phases=3`` to price what an
    Always (max) charger could draw IF it were on three phases, which is
    the question the #804 auto planner has to answer (#1008).
    """
    if decision.intent is ChargerIntent.CHARGE_AT_AMPS:
        return max(
            0.0,
            float(decision.commanded_amps) * float(phases) * float(voltage),
        )
    if decision.intent is ChargerIntent.CHARGE_MAX:
        return max(0.0, float(max_current_a) * float(phases) * float(voltage))
    return 0.0


# ─────────────────────────────────────────────────────────────────
# Per-charger view (the input to decide())
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ArbitrageSignals:
    """Battery→grid arbitrage market signals (#533), computed ONCE per cycle
    and carried on :class:`FleetContext` — the single source of truth, so the
    arbitrage decision no longer depends on ad-hoc tariff/power reads scattered
    in the coordinator. ``None`` on FleetContext = arbitrage not evaluated this
    cycle (the default; it stays dormant until v1.7.4)."""

    export_rate: float = 0.0
    """Signed current export price (/kWh) — provider.get_current_export_rate()."""

    import_forecast_min: Optional[float] = None
    """Cheapest upcoming import price (/kWh), corrected to the all-in floor
    (provider.effective_import_floor). None = no forecast → don't sell."""

    storable_surplus_w: float = 0.0
    """Solar above home load (W) the battery could still absorb."""

    storable: bool = False
    """True when there's meaningful storable surplus and the battery isn't
    full → charge-first, don't sell (#531)."""


@dataclass(frozen=True)
class FleetContext:
    """Shared fleet-level inputs a single charger's decide() needs.

    Solar surplus, battery SOC, time-of-day, peak budget — all
    things the charger does NOT own but that influence its decision.
    Computed once per cycle from the unchanged ``PowerReadings`` /
    ``EnergyTotals`` and passed verbatim to every charger's
    ``ChargerView`` so two chargers always see the same fleet state.
    """

    solar_w: float = 0.0
    """Solar production this cycle (W)."""

    inputs_degraded: bool = False
    #: (#992) the names behind that flag — see PowerReadings.dark_inputs.
    dark_inputs: tuple[Any, ...] = ()
    """#818 — one or more of the shared inputs above was UNAVAILABLE this
    cycle, so its number is ``_read_sensor``'s 0.0 fallback rather than a
    measurement. On PROD the Huawei modbus blips 8-15 % of the time, which
    fed ~50 "the sun stopped" cycles a day into the surplus maths.

    SEM does not invent a replacement number (the reader stays honest, and
    #741/#758/#774 all record what happens when a stale value is trusted
    like a measured one). The flag exists so the layers that WRITE can
    decline to move on a cycle they cannot see: ``ChargeStability.filter``
    holds the committed command. Display is a separate concern and is
    already handled card-side (``_readWithHold``, 60 s, #237/#444)."""

    curtailment_grant_w: float = 0.0
    """(#1080) Watts the closed-meter grant adds for the car while the
    grid sink is closed. Added to the surplus exactly like measured
    solar; 0.0 whenever nothing is granted."""

    sink_verdicts: Dict[str, Any] = field(default_factory=dict)
    """(arc #921) the cycle's sink verdicts — ``{sink: SinkVerdict}``. Empty
    until computed, and an empty dict reads as "every sink OPEN" everywhere."""

    export_command: Any = None
    """(#955) this cycle's ``ExportCommand`` from the tracker, or None. The
    house's meter limit is decided from THIS by ``decide_export(fleet)`` — no
    per-battery view owns net export."""

    export_guard_enabled: bool = False
    """(#955) the user's switch, carried beside the command so the decider
    needs nothing but the fleet."""

    ev_morning_window_open: bool = False
    """(#892) the ev sink verdict is OPEN this cycle — the pack may feed the
    car below the solar gate, down to the drain floor."""

    boost_charger_id: Optional[str] = None
    """(#1025) the charger a battery boost runs for this cycle, or None. For
    THAT charger the pack may feed the car below the solar gate, down to
    ``boost_floor_soc`` — like the morning window, on the user's one-off."""

    boost_floor_soc: Optional[float] = None
    """(#1025) the running boost's floor, in percent; None without one."""

    home_w: float = 0.0
    """Home consumption (W). Pre-priority-attribution this was
    the slack variable; post-#349 it's a first-class demand."""

    battery_charge_w: float = 0.0
    """How much the home battery is taking from solar/grid this
    cycle. Used by ``decide`` to know whether battery is
    competing for surplus."""

    battery_discharge_w: float = 0.0
    """How much the home battery is providing this cycle."""

    battery_soc: float = 0.0
    """0-100. Below ``priority_soc`` blocks Zone 1 / Zone 2
    surplus-only chargers; above ``auto_start_soc`` enables
    battery-assist."""

    battery_soc_known: bool = True
    """(#875) False while the SOC has never been read this process —
    the restart-to-first-report window. Then ``battery_soc`` is 0.0
    because nothing was measured, not because the pack is empty, and
    an UNKNOWN battery is neither a source nor a blocker: the charger
    charges the car on surplus (Zone 2), gets no assist, reclaims
    nothing, and the discharge clamp protects the pack. Carried the
    way ``BatteryRuntime.available`` carries the per-unit read."""

    @property
    def soc_label(self) -> str:
        """(#875) The SOC as a word for a reason string — ``"65%"``, or
        ``"unknown"`` while it was never read. Every reason that prints
        the SOC goes through here so none can quote the 0.0 that is not
        a measurement (the line #875 was reported from)."""
        if not self.battery_soc_known:
            return "unknown"
        return f"{float(self.battery_soc):.0f}%"

    battery_count: int = 1
    """How many batteries SEM controls. #531: a per-battery
    LIMIT_DISCHARGE must split the home-consumption budget across the
    fleet — otherwise each of N batteries is told to inject the FULL
    home load (N× over-injection, defeating EV-night protection)."""

    grid_import_w: float = 0.0
    grid_export_w: float = 0.0
    home_residual_clamped_w: float = 0.0
    """(#660/#1003) How much the energy balance had to clamp away to keep
    ``home_w`` at or above zero. Zero on a healthy house; anything else says
    the inputs do not add up — a stale sensor, or a sign the autodetect got
    wrong — and then ``home_w`` is not a measurement. The peak floor reads it
    for exactly that: a house figure that lost import is the one reading that
    would let a hold sit through a breach."""
    grid_import_known: bool = True
    """(#906) False when the grid sensor was unreadable this cycle — then
    ``grid_import_w`` is the reader's 0.0 fallback, not a measurement. The
    slot guard must not credit a house that "vanished": it charges the
    house's own draw against the allowance instead of reading it as 0."""

    is_night: bool = False
    """``time_manager.is_night_mode()``."""

    peak_slot_allowed_w: Optional[float] = None
    """(#864) The PREVENTIVE peak bound: average import (W) the rest of
    the current 15-minute billing slot may carry so the slot lands on the
    target. Computed once per cycle from ``coordinator/peak_guard.py``;
    ``None`` when no target peak limit is configured (absence of a
    ceiling is not a ceiling of zero). decide() bounds the EV offer with
    it BEFORE the wire — the reactive ``peak_state`` machinery stays
    untouched and senior."""

    peak_slot_remaining_s: Optional[float] = None
    """(#1568) Seconds left in that slot; ``None`` when not known. With the
    allowance it says how long a car can still draw its minimum."""

    peak_slot_aim_w: Optional[float] = None
    """(#1568) The average import the slot is to land on; ``None`` when not
    known. An allowance below it means the slot so far runs above it."""

    peak_budget_w: float = 5000.0
    """Total peak-import budget for the fleet (target_peak_limit).
    The multi-charger loop subtracts higher-priority chargers'
    commits before each charger's decide() runs."""

    #: (#864) Slot allowance already offered to HIGHER-PRIORITY chargers
    #: this cycle. One slot budget serves the whole house, so a second
    #: charger must see what the first took — mirrors the solar cascade's
    #: ``solar_committed_w``. Without it each charger claimed the entire
    #: allowance and two landed 69 % over target on review.
    #:
    #: (#885) DECLARED ONCE. This field was declared TWICE in this
    #: dataclass — the second silently won, and the first had captured the
    #: docstring belonging to ``peak_slot_allowed_w`` above, leaving that
    #: field undocumented and this one described as something it is not.
    peak_committed_w: float = 0.0
    """Watts already committed to higher-priority chargers in
    this cycle (the #274/H1 share-one-peak-budget invariant)."""
    battery_forced_grid_w: float = 0.0
    """(#1069) The grid watts of a forced battery charge SEM itself is
    running. They sit in ``grid_import_w``, but the battery yields them to
    the car next cycle (it sizes its charge from what the chargers were
    offered), so the peak clamp counts them as room, not as somebody
    else's draw — the car comes before the battery."""

    arbitrage: Optional["ArbitrageSignals"] = None
    """Battery→grid arbitrage market signals (#533), computed once per cycle.
    None = arbitrage not evaluated (default; dormant until v1.7.4)."""

    solar_committed_w: float = 0.0
    """Solar surplus already committed to higher-priority chargers
    in this cycle. Step 6 multi-charger correctness: when the
    per-charger loop walks chargers in priority order, each call
    to ``decide(view)`` sees a fleet context where
    ``solar_committed_w`` reflects what previous chargers in the
    cycle already grabbed. Prevents two solar_only chargers from
    each thinking they can have ALL the surplus."""

    # ─── SOC zones (Step 3) ────────────────────────────────────
    # The four-zone model from ``_zone_based_strategy``. Thresholds
    # are fleet config (one home battery), so they live here, not
    # on the per-charger view.

    auto_start_soc: float = 90.0
    buffer_soc: float = 70.0
    priority_soc: float = 30.0
    battery_capacity_kwh: float = 15.0

    battery_assist_max_power_w: float = 4500.0
    """User-configured discharge cap when the battery assists the EV
    (``battery_assist_max_power``). #501: the Zone 3/4 day budget in
    ``decide.battery_assist_budget_w`` is capped by this — pre-#501 it
    added the battery's TOTAL measured discharge (including the share
    serving the house), which both ignored this cap and created a
    positive-feedback ratchet (home-load spike → more discharge →
    bigger EV budget → higher commanded amps → more discharge)."""

    battery_assist_min_surplus_w: float = 1200.0
    # (#778) May the battery be spent on the car at all? Defaults True so an
    # install that has expressed no opinion behaves exactly as before; the
    # #537 surplus threshold above remains the separate 'when' question.
    battery_may_assist_ev: bool = True
    # (#778 phase 5) The forecast budget, and the master switch that lets it
    # spend anything at all. Default OFF: this is the first behaviour in the
    # arc that is not inert, and turning it on for someone is not ours to do.
    battery_spendable_kwh: float = 0.0
    #: (#878) The level tonight's own measured need says the pack
    #: must still hold at dawn. The budget unlocked the assist;
    #: this bounds HOW DEEP it may go. ``None`` = no budget was
    #: computed, and means "fall back to buffer_soc" — never a
    #: floor of zero, which would license draining to empty.
    dynamic_floor_pct: "Optional[float]" = None
    #: (#878) Assist watts already offered to HIGHER-PRIORITY chargers
    #: this cycle. ONE battery serves the whole fleet, so a second
    #: charger must see what the first took — mirrors
    #: ``solar_committed_w`` and ``peak_committed_w``. Without it every
    #: charger computed the same full potential from fleet-wide values
    #: and added it again: two chargers asked one 5000 W pack for
    #: 7727 W, and the floor that keeps the house covered was drained
    #: through twice as fast as its taper could respond.
    assist_committed_w: float = 0.0
    forecast_spending_enabled: bool = False
    """Solar-surplus gate for battery assist (``battery_assist_min_surplus``).
    Battery assist only SUPPLEMENTS real solar — below this much pure
    solar surplus the battery is off-limits to the EV, so a sunless
    evening/overnight ``min_plus_solar`` session never drains the home
    battery into the car. Enforced in ``decide.battery_assist_budget_w``
    and ``FlowCalculator.calculate_canonical_ev_budget`` (the two layers
    must agree — the #282 class)."""

    min_solar_w: float = 1000.0
    """Raw PV below this is treated as "no meaningful solar / sun not
    up" — the floor that gates solar_only entry and the deep-deficit
    darkness detector. Default matches DEFAULT_MIN_SOLAR_POWER (1000 W)
    so the dataclass default agrees with the seeded config default.
    Distinct from ``battery_assist_min_surplus_w`` (an export-surplus
    floor, solar − home); this one is raw production."""

    peak_state: str = "normal"
    """(#747) The load manager's peak posture this cycle (normal /
    warning / shedding / emergency). decide() applies a SENIOR clamp on
    shed levels — the EV throttles before anyone's freezer sheds. The
    actuation exclusion in load_management stays (#649: one writer per
    device); this is the other half of its premise, finally real."""

    forecast_remaining_kwh: float = 0.0
    """Solar forecast remaining today (kWh), dampened by the
    ``ForecastTracker``. The ``solar_only`` regime uses this to
    decide whether the battery can be charged later from solar — if
    so, divert some of the current ``battery_charge_w`` to the EV
    via the canonical redirect (see ``flow_calculator.battery_redirect_w``).

    Pre-arch (v1.6.x) the legacy ``_determine_charging_strategy``
    let the SOLAR_ONLY canonical budget compute the redirect, so
    ``decide()`` didn't need this field. Post-#358 the redirect
    has to live in the strategy decision too — otherwise a viable
    SOLAR_ONLY cycle collapses to IDLE because the bare surplus
    falls under the charger min."""

    # ─── Tariff (Step 3) ───────────────────────────────────────
    tariff_level: "Optional[str]" = None
    """``None`` when no dynamic tariff configured; otherwise one
    of ``"very_cheap"`` / ``"cheap"`` / ``"normal"`` / ``"expensive"`` /
    ``"very_expensive"`` (matches :class:`PriceLevel`). The
    ``solar_plus_cheap`` mode falls back to pure self-consumption
    during ``expensive`` / ``very_expensive`` windows."""

    # ─── #576 priority list ────────────────────────────────────
    battery_priority: "Optional[int]" = None
    """The home battery's slot in the ONE device-priority list
    (``registry.battery_surplus_priority()``). ``None`` when the install
    has no battery. An EV reclaims battery-charge power (charges before the
    battery) only when it sits ABOVE this slot — see
    ``energy_reclaim.ev_reclaims_battery_charge``."""

    battery_commanded: bool = False
    """The battery is under an explicit charge/discharge command this cycle
    (force_charge / scheduled / arbitrage). While commanded the EV never
    reclaims — the battery command is honored (#576 U6)."""


@dataclass(frozen=True)
class FleetCycleState:
    """The cycle's fleet inputs — built ONCE per cycle, consumed by
    every ``build_charger_view`` call in that same cycle.

    Single source of truth for fleet-level state. Both the primary
    view (constructed inside ``coordinator._build_charging_context``)
    and the multi-charger loop's per-charger views derive their
    ``FleetContext`` from THE SAME ``FleetCycleState`` object —
    eliminating the post-#358 plumbing-asymmetry class where some
    callers passed ``tariff_level`` / ``forecast_remaining_kwh`` /
    night-plan signals and others didn't.

    The shape contains every FLEET-level input that any charger's
    ``decide()`` could need:

      * ``power`` — raw sensor readings (solar, home, battery,
        grid, EV) with derived fields populated
      * ``config`` — global config dict (SOC thresholds, capacity,
        peak limit, etc.)
      * ``is_night`` — ``time_manager.is_night_mode()``
      * ``tariff_level`` — resolved from ``_tariff_provider``
      * ``forecast_remaining_kwh`` — dampened solar forecast

    PER-CHARGER overrides (``target_kwh``, ``deadline_amps``,
    ``tariff_wait``, ``solar_committed_w``) stay as direct kwargs to
    ``build_charger_view`` — they LEGITIMATELY vary across chargers
    in the same cycle.

    When a new fleet input is added: land it as a field here. The
    AST lint at ``tests/test_fleet_state_completeness.py`` fails CI
    if any ``build_charger_view`` call site bypasses this state and
    passes a fleet-level kwarg directly.

    See ``coordinator._build_fleet_cycle_state`` for the construction.
    """

    power: "PowerReadings"
    config: "Mapping[str, Any]"
    is_night: bool = False
    # (#778 phase 5) Tonight's forecast-derived spendable budget, in kWh.
    # 0.0 until the arc's master switch is on and the evidence exists.
    battery_spendable_kwh: float = 0.0
    #: (#878) rides beside the budget it bounds
    dynamic_floor_pct: "Optional[float]" = None
    tariff_level: "Optional[str]" = None
    #: (#1417) charger id → its own tariff's level; a charger not here reads
    #: ``tariff_level`` (the house), exactly as before.
    charger_tariff_levels: "Mapping[str, str]" = field(default_factory=dict)
    forecast_remaining_kwh: float = 0.0
    # (#747) the load manager's peak posture, resolved once per cycle.
    peak_state: str = "normal"
    # (#864) the slot-budget allowance, resolved once per cycle; None when
    # no target peak limit is configured.
    peak_slot_allowed_w: Optional[float] = None
    # (#1568) seconds left in that slot; None when not known.
    peak_slot_remaining_s: Optional[float] = None
    # (#1568) the average import the slot is to land on; None when not known.
    peak_slot_aim_w: Optional[float] = None
    # (#1069) grid watts of SEM's own forced battery charge (FleetContext).
    battery_forced_grid_w: float = 0.0
    # #576 — fleet-level priority-list inputs (one home battery). Threaded
    # here so every charger's view sees the same slot + command state.
    battery_priority: "Optional[int]" = None
    battery_commanded: bool = False
    # (#1080) the closed-meter grant for the car (W), which decide()
    # treats exactly like measured solar (see coordinator/curtailment.py).
    # 0.0 = nothing granted — the grant disappears from the math.
    curtailment_grant_w: float = 0.0
    #: (arc #921) the cycle's sink verdicts, computed once in
    #: ``_build_fleet_cycle_state`` and read by every consumer from here.
    sink_verdicts: Dict[str, Any] = field(default_factory=dict)
    #: (#955) this cycle's export command from ``ExportGuard`` — what the pure
    #: ``decide_export`` turns into an intent. ``None`` until the first tick.
    export_command: Any = None
    export_guard_enabled: bool = False
    #: (#892) the ev sink verdict is OPEN this cycle — a morning window the
    #: user opened; the charger side may offer the pack below the solar gate.
    morning_window_open: bool = False
    #: (#1025) the battery boost running this cycle, if any: which charger,
    #: and the floor it may draw the pack down to. Never persisted.
    boost_charger_id: Optional[str] = None
    boost_floor_soc: Optional[float] = None
    #: (#1580) charger id → watts of SEM's own last current step the meter
    #: shows and the charger's reading not yet (``ChargerPower.own_step_w``).
    #: A charger not here has nothing in flight.
    own_step_w: "Mapping[str, float]" = field(default_factory=dict)
    #: (#1580) watts of those steps sitting in this cycle's house figure
    #: (``own_step.house_shift_w``): 0 while that figure is a hold.
    house_own_step_w: float = 0.0


@dataclass(frozen=True)
class ChargerView:
    """Everything one charger's decide() needs.

    Built once per charger at the top of the per-charger loop.
    Immutable for the rest of the cycle. ``decide(view)`` is a pure
    function over this input.
    """

    power: ChargerPower
    energy: ChargerEnergy
    mode: str
    """Resolved per-charger charge mode (one of EV_CHARGE_MODES).
    Pre-resolved so decide() doesn't re-call ``effective_charge_mode_for``."""

    config: Mapping[str, Any]
    """The per-charger config dict (``ev_chargers[i]`` entry)."""

    fleet: FleetContext

    target_kwh: Optional[float] = None
    """Per-charger remaining-need to the Min/Max bound — computed
    upstream using ``_daily_ev_per_charger[cid]`` (NOT the fleet
    ``energy.daily_ev`` that bit #318). ``None`` when no kWh-based
    target applies (SOC-bound)."""

    target_soc: Optional[float] = None
    """Per-charger SOC target (#245). ``None`` when kWh-bound."""

    deadline_amps: int = 0
    top_up_amps: int = 0  # (#630) peak-managed plain night top-up rate
    # (#1308) ``deadline_amps`` is a departure floor made after the night
    # end: *Finish by departure* keeps the car charging by day.
    departure_floor: bool = False
    """The peak-aware required current to reach Min by the per-
    charger ``ev_target_time`` (#246). ``0`` when no deadline."""

    night_deliverable_kwh: float = float("inf")
    """How much energy tonight's window (night start → this charger's
    deadline) can deliver at the charger's max current (#501). The
    daytime ``min_plus_solar`` floor only engages when
    ``target_kwh > night_deliverable_kwh`` — i.e. when waiting for the
    night top-up would genuinely risk the Min-by-deadline guarantee.
    Default ``inf`` (floor never engages) so call sites that don't
    compute it get the self-consumption-maximizing behaviour rather
    than silent grid pull."""

    ev_priority: int = 999
    """This charger's slot in the ONE device-priority list
    (``registry.priority_for(cid)`` == the drag position). Compared against
    ``fleet.battery_priority``: this charger reclaims battery-charge power
    (charges before the battery) only when ``ev_priority <
    fleet.battery_priority`` AND SOC ≥ reserve floor (#576 P2.2). Defaults to
    999 (bottom) so a view built without it never spuriously reclaims."""

    wpa_table: Mapping[int, float] = field(default_factory=dict)
    """(#846) Measured watts-per-amp per commanded setpoint for the phase
    count SEM believes — ``{amps: W/A}``, empty until earned. Every
    watts→amps conversion in ``decide()`` reads it through
    ``predict_watts``/``amps_from_watts``: nameplate where the table is
    silent, the car's own response where it has spoken. A typed field, not
    a ``config`` key, for the same reason as ``plan`` below.

    (This docstring spent #899 round 1 orphaned below ``redirect_allowed``,
    which was inserted between the field and its own text.)"""

    redirect_allowed: bool = True
    """(#899) False once the meter has contradicted this session's battery
    credit (see ``PerChargerState.redirect_vetoed``). Until the car is
    unplugged the pack's charging watts are off the table for this charger
    by EVERY route: the forecast redirect, and the #576 position reclaim
    that ``_ev_reclaims`` gates — so the modes that delegate their day path
    to ``solar_only``, the Zone 3/4 budget, and the stability bridge's own
    surplus read all follow it."""

    thin_sun: ThinSun = THIN_SUN_NOT_EVALUATED
    """(#1411) The prices and the forecast the thin-sun rule asks about, for
    this charger this cycle (``coordinator/thin_sun.py``). Per charger: the
    cheapest later hour depends on its own deadline. The default answers
    every question with "unknown", so the rule stays off — a view built
    without it behaves exactly as before."""

    plan: PlanVerdict = field(default_factory=PlanVerdict)
    """(#638) What the PLANNING layer decided for this charger this cycle.

    A typed field rather than a key in ``config`` on purpose. Its
    predecessor travelled as ``config["_tariff_wait"]`` — invisible in
    this class, therefore invisible to a reader of ``decide()``, therefore
    consulted by exactly one of the three night-capable modes. On
    2026-08-06 the car charged an hour early and finished before its own
    planned window opened, because two modes could not see a signal that
    was not in the picture they were handed.

    Defaults to no opinion, which every consumer must treat as "no planner
    exists" — the fail-open contract. Day/night agnostic (see
    :mod:`.plan_verdict`): a daytime planner fills this same field."""

    soc_ceiling_reached: bool = False
    """The car has reached its configured MAX target (SOC % ceiling, or
    the max-kWh ceiling) — stop charging in EVERY mode, including solar
    surplus (#548). Computed upstream as ``_calculate_remaining_need(
    bound="max") <= 0.1``. This is the surplus-charging stop that used to
    live only in the retired ChargingStateMachine (``soc_limit_active →
    SOLAR_TARGET_REACHED``); that state was clobbered by the per-charger
    decision, so the EV charged past the max SOC. ``decide()`` now reads
    this directly. Default ``False`` (kWh-mode default max is effectively
    unlimited, so surplus charging stays 'free' for kWh users)."""


# ─────────────────────────────────────────────────────────────────
# Fleet view (computed from per-charger dict)
# ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FleetView:
    """Aggregate view over all chargers. Computed; never primary.

    Constructed via ``FleetView.from_per_charger(power_dict,
    energy_dict)``. Replaces the v1.6.16 ``FleetEvPower`` newtype's
    role as the fleet sum — that newtype was a stopgap for
    fleet-vs-per-charger reads inside the actuator. Post-migration
    the actuator does not read fleet at all; this type exists for
    legitimate fleet consumers (dashboard fleet sensors, balance
    equations, peak budgeting).
    """

    total_power_w: float = 0.0
    total_day_kwh: float = 0.0
    any_connected: bool = False
    any_charging: bool = False
    count: int = 0
    per_charger: Mapping[str, ChargerPower] = field(default_factory=dict)

    @classmethod
    def from_per_charger(
        cls,
        power: Mapping[str, ChargerPower],
        energy: Mapping[str, ChargerEnergy],
    ) -> "FleetView":
        """Build the fleet view from per-charger dicts. The only
        sanctioned way to obtain a fleet number — no separate fleet
        sensor read, no parallel accumulator."""
        return cls(
            total_power_w=sum(c.power_w for c in power.values()),
            total_day_kwh=sum(
                energy.get(cid, ChargerEnergy(cid)).day_kwh
                for cid in power
            ),
            any_connected=any(c.connected for c in power.values()),
            any_charging=any(c.charging for c in power.values()),
            count=len(power),
            per_charger=dict(power),
        )


def rewrite(decision: Any, *, reason_code: str,
            reason_params: Optional[Mapping[str, Any]] = None, **changes: Any) -> Any:
    """(#1174) The one way to change what a decision does — its intent, its
    current or power, its mode — after it was made. The caller names WHY in
    the same breath (``reason_code``), so a rewritten decision never keeps
    a code that describes the decision it replaced. ``reason_params=None``
    keeps the decision's own numbers; pass a mapping to replace them.
    ``tests/test_1174_plain_reasons.py`` fails on a bare ``replace`` that
    changes one of those fields."""
    params = (getattr(decision, "reason_params", None) if reason_params is None
              else reason_params)
    return replace(decision, reason_code=reason_code,
                   reason_params=dict(params or {}), **changes)


def unit_soc_dark(bp: "BatteryPower", fleet_dark: bool) -> bool:
    """(#1167, #932) Is this battery's level unknown this cycle? Its own SOC
    sensor answers when it has one, so one dark unit does not darken its
    neighbour. A unit with no SOC sensor of its own follows the fleet flag."""
    if bp.soc_read is None:
        return bool(fleet_dark)
    return not bp.soc_read


#: (arch audit) The battery-help minimum: spare sun the pack needs before it
#: may help a car or a load. ``0`` = always allow; missing or null = default.
ASSIST_MIN_SURPLUS_DEFAULT_W = 1200.0


def assist_min_surplus_w(config: dict[str, Any] | Mapping[str, Any], *, role: str) -> float:
    """(arch audit) THE read of ``battery_assist_min_surplus``. Four places
    read it by hand; a saved null crashed ``float()``.

    ``role`` keeps the two documented meanings of a saved 0 apart:
    ``"ev"`` — 0 means the car may take the pack at any surplus (the setting's
    help text); ``"load"`` — a "Solar + battery" load has always read 0 as the
    default, and keeps doing so, so no install's loads start draining the
    pack because of this refactor. Missing or unreadable = the default."""
    if role not in ("ev", "load"):
        raise ValueError(f"assist_min_surplus_w: unknown role {role!r}")
    raw = (config or {}).get("battery_assist_min_surplus")
    if raw is None or raw == "":
        return ASSIST_MIN_SURPLUS_DEFAULT_W
    try:
        value = max(0.0, float(raw))
    except (TypeError, ValueError):
        return ASSIST_MIN_SURPLUS_DEFAULT_W
    if role == "load" and value <= 0.0:
        return ASSIST_MIN_SURPLUS_DEFAULT_W
    return value


def assist_gate_open(surplus_w: float, gate_w: float) -> bool:
    """(arch audit) THE comparison: the pack may help at ``surplus >= gate``.
    Each caller passes the surplus it owns (charger budget, decide, battery
    clamp, load tier); the rule is written here once."""
    return float(surplus_w or 0.0) >= float(gate_w or 0.0)


class ExportNotNow(NotImplementedError):
    """(#1496) The export cut cannot be made in THIS cycle, and nothing was
    sent: the guard asks again next cycle. Not a refusal, which would hold
    for the whole negative-price window. A caller that does not know this
    type reads it as "never sent" (its parent), which is also true."""
