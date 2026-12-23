# Architecture

This document covers the internal architecture of Solar Energy Management (SEM) for developers and contributors.

> **v2.0 — one gate** (see [CHANGELOG](../CHANGELOG.md) `[2.0.0]` and
> [ENERGY_PLANNER.md](ENERGY_PLANNER.md)). The structural change of
> this release is that scheduled energy use has **one decision-maker**:
> - **The plan owns WHEN, the reactive layer owns WHETHER, the user owns MAY.**
>   The EV's private cheap-window pick and the battery scheduler's own window
>   pick are deleted; both now read the joint plan's blocks. An AST ratchet
>   (`tests/test_638_one_selector.py`) keeps `find_cheapest_hours` to its one
>   home in `tariff/tariff_provider.py`.
> - **`coordinator/energy_plan_actuation.py`** is the gate: one trust rule
>   (stamp freshness) feeding per-demand verdicts for EV, loads, comfort,
>   battery and arbitrage.
> - **Fail-open direction is per family and deliberate** — EV uncovered
>   charges at its floor, battery uncovered does not force-charge, and every
>   verdict change is logged once (`#638 coverage:`) and rendered as a
>   translated reason on the card.
> - **The plan is measured against reality** (#755): a per-demand outcome
>   recorder writes what each demand actually did, split inside/outside the
>   planned block, with a `measured` flag that refuses to let an estimate be
>   recorded as a measurement.
> - **The energy ledger closes** (#767–#776): every kWh SEM moves has a row,
>   including exported battery energy.

> **2.0 additions** (see [CHANGELOG](../CHANGELOG.md) `[2.0.0]`) — the 2.0
> line is about making existing behaviour *believable* rather than adding
> capability: the recorder footprint fell from 25 % to 6.1 % of HA's state
> rows, every numeric setting is declared once in `consts/bounds.py`, one
> plan gate owns WHEN, hardware detection matches registry `unique_id`s
> rather than entity names, and the stop-war ceasefire stops SEM fighting a
> charger it cannot win against. Repairs now carry a next step. The
> architecture below is unchanged in shape.
>
> **v1.7.3 additions** (see [CHANGELOG](../CHANGELOG.md) `[1.7.3]`):
> - **EV charger state reconciler** — `coordinator/charger_reconciler.py` is now the
>   sole actuation path. A pure desired-vs-observed decision table (DesiredState
>   OFF/IDLE/CHARGE → ActionKind) drives an observe/apply layer that issues the
>   minimum commands to converge, then leaves the charger alone (idempotent idle,
>   heartbeat re-writes, failsafe armed once, enable-switch reconciliation + backoff
>   #392/#536). It replaces the legacy per-cycle imperative `actuate()` *body* (the wrapper function remains as a thin delegation).
> - **Pure battery decision** — `coordinator/decide_battery.py`
>   (`decide_battery(view) → BatteryDecision`, precedence FORCE_CHARGE →
>   STOP_FORCE_CHARGE → LIMIT_DISCHARGE → NORMAL). The LIMIT_DISCHARGE clamp now
>   fires on a unified **spare-sun check** ("Spare sun before the battery helps"): `ev_charging AND max(0, solar−home) <
>   battery_assist_min_surplus_w` → clamp discharge to `home / battery_count`. This
>   replaces the old night-only / `hold_solar` triggers (#537).
> - **Spare-sun budget path** — `decide.battery_assist_budget_w` +
>   `flow_calculator.calculate_canonical_ev_budget` gate battery-assist on real solar
>   surplus. The config key `battery_assist_min_surplus` (default 1200 W) is read in
>   one place, `charger_types.assist_min_surplus_w(config, role=)` (#1461): a saved 0
>   means "any sun" for the car (`role="ev"`) and the 1200 W default for loads
>   (`role="load"`).
> - Hysteresis stability (`coordinator/charge_stability.py`) sits between `decide()`
>   and the reconciler; per-battery views/decisions feed the canonical EV budget.

---

## Architectural principle — SEM is not an integration

**SEM is an energy-management layer that sits on top of Home Assistant integrations. It is NOT itself a device integration.**

What SEM does | What SEM does NOT do
---|---
Read sensor entities from `hass.states` | Talk Modbus / REST / cloud APIs to hardware
Write to `number` / `switch` / `select` / `climate` entities | Implement device protocols (KEBA, Nibe, Huawei, …)
Call services like `switch.turn_on`, `number.set_value`, `climate.set_temperature` | Bundle protocol libraries (pymodbus, paho-mqtt, vendor SDKs)
Express its logic in terms of HA entities | Replace HA's `nibe`, `keba`, `huawei_solar`, `wallbox`, etc. integrations
Add OptionsFlow fields like `heat_pump_relay1_entity` (entity pickers) | Add OptionsFlow fields like `nibe_modbus_host` / `keba_ip`

**Why this matters:** some HEMS tools ship built-in device drivers for specific brands (e.g. a Modbus template that talks directly to a Nibe S-Series heat pump). SEM intentionally takes a different shape — it stays in HA's entity-and-services world. The user runs HA's `nibe` / `modbus` / `keba` integration (which owns the protocol), then plugs the resulting entities into SEM via entity pickers.

**Practical consequence for Nibe-with-Modbus-SG-Ready:**
1. User installs HA's `nibe` integration → it exposes the heat pump's Modbus registers as entities.
2. User creates two HA `template switch` entities that write to the SG-Ready Modbus register bits when toggled.
3. User configures those template switches in SEM as `heat_pump_relay1_entity` / `heat_pump_relay2_entity`.
4. SEM never knows it's Modbus. It just sees two switches. Same code path as ESP relays, Shellies, or any other SG-Ready wiring.

**What this rules out** (each is a legitimate idea — just not for SEM):
- A "native Modbus SG-Ready path for Nibe S-Series" inside `HeatPumpController`. Belongs in HA's `nibe` integration or as a custom integration alongside SEM.
- KEBA / Wallbox / Huawei brand-specific drivers inside SEM. Belongs in HA's brand integrations.
- A SEM "cloud bridge" for any specific vendor. Same answer.

---

## v1.7.0 — Per-device primary pattern

Every multi-device data point in SEM flows through one shape:
**`Dict[str, X]` is the source of truth; fleet aggregates are
`@property` views**. The pattern applies uniformly to chargers,
inverters, batteries, and PV strings.

```python
class PowerReadings:
    # PRIMARY per-device dicts
    ev_power_per_charger: Dict[str, float]    # multi-charger
    inverters: Dict[str, InverterPower]       # multi-inverter
    batteries: Dict[str, BatteryPower]        # multi-battery
    solar_power_per_string: Dict[str, float]  # per-PV-string

    # COMPUTED fleet views (cannot drift from the dicts)
    @property
    def fleet_ev_w(self) -> FleetEvPower: ...
    @property
    def fleet_solar_w(self) -> float: ...
    @property
    def fleet_battery_w(self) -> float: ...

class SEMCoordinator:
    _per_charger: Dict[str, ChargerRuntime]   # consolidates ~8 legacy dicts
    _per_inverter: Dict[str, InverterRuntime] # multi-inverter installs
    _per_battery: Dict[str, BatteryRuntime]   # multi-battery installs
    _charger_adapters: Dict[str, ChargerAdapter]
    _battery_adapter: BatteryControlAdapter
```

### Decide → actuate → adapter (EV side)

```
PowerReadings + config
       │
       ▼
build_charger_view(charger_id) ──► ChargerView (frozen, pure input)
                                          │
                                          ▼
                                   decide(view)         ← pure function
                                          │
                                          ▼
                                  ChargerDecision (frozen, pure output)
                                          │
                                          ▼
                             actuate(decision, adapter, power, reconciler)
                                          │
                                          ▼
                          reconciler.reconcile_and_apply() → adapter.command_X()  ← brand-aware
                                          │
                                          ▼
                                    HA service call
```

- **`decide(view)`** is pure. No `self`, no HA calls, no clock reads.
  Each of the 6 stored strategies (`off`, `solar_only`, `solar_plus_battery`,
  `min_plus_solar`, `always_max`, `solar_plus_cheap`) has its own
  `ModeStrategy` class. The user sees four modes over them (see
  [Charge modes](#charge-modes)).
- **`ChargerAdapter`** encapsulates every brand-specific quirk.
  `KebaAdapter` knows about the 6 A IEC 61851 minimum, that
  `set_current(0)` is silently rejected (requires `keba.disable`),
  self-resume detection, and the ~5 s `charging_state` sensor lag.
  `GenericAdapter` covers brands whose firmware handles 0 A as stop
  (Wallbox, Easee, go-eCharger, OCPP).
- **`actuate(decision, adapter, power, reconciler)`** is a thin delegation:
  it hands the `ChargerDecision` to the **`ChargerReconciler`**, which owns
  convergence (desired-vs-observed) and is the sole actuation path (v1.7.3).
  The reconciler dispatches by intent — one adapter call per `ChargerIntent` —
  and the self-resume guard (#315/#346/#353) is one `adapter.is_self_charging()`
  check before applying the new intent.

**What reaches `decide` at night: the night lane (#1530).** One fleet
input, `NightLane` (`coordinator/ev_night_targets.py`), is read once per
cycle by `_read_night_lane`, right after the charging context. It is open
at night, with a car on any charger, while some charger's mode charges at
night (a vote held for two cycles, #290) and the first charger still has
"At least" to charge. While it is open the loop gives each charger its
night target (`build_night_target_map`) and its night plan, and leaves a
charger whose mode does not charge at night out of the loop. While it is
closed a charger's target is its own remaining "At least" and it has no
night plan. The loop used to ask the fleet state name for this; the name is
now said from the lane and gates nothing
(`tests/test_1530_one_deciding_path.py`).

**One second path is left: the night pass for a charger left out**
(`ev_control._police_opted_out_charger`, #740). While the lane is open, a
charger in Off, or in Sun with no "At least" of its own, does not go
through `decide`: the pass builds an Off release or an idle and calls
`actuate` itself, without the plan override, the stability layer, the phase
guard or the phase sequencer. It was not folded into the loop because the
two paths do not give the same command for a Sun charger: with the lane
closed the same charger goes through `decide`, which charges it from the
grid up to the house-wide "At least". The pass also reads the saved charge
mode, not the one a schedule sets. Which of the two is right is an open
decision (#1530).

**Two clamps run after the mode strategy, in this order (2.1):**

1. **`clamp_to_peak_slot(result, view)`** (#864) — the *preventive* peak
   bound. Demand tariffs bill the average import of each fixed 15-minute clock
   slot, so a defence that waits for the rolling average to cross the target
   acts after the billed peak is already set. This tightens the offer so the
   slot still lands on target, floors at `effective_min_amps` (never a
   proactive idle — stopping on a transient is the flapping the project spent
   months removing), and speaks in the reason string only when it actually
   bites.

   It is **fleet-wide**. The slot allowance is one budget for the whole house,
   so `FleetContext.peak_committed_w` accumulates what higher-priority chargers
   have already been offered this cycle — exactly as `solar_committed_w`
   already does for the solar cascade. Without it each charger computed the
   full headroom and took it: two idle 3-phase chargers under a 6000 W target
   landed a combined 10160 W.

2. **#747's peak shed** — the reactive EMERGENCY guarantee, senior to every
   mode including `always_max`. It runs after the clamp and wins.

The same slot allowance bounds the battery's cheap-hours grid charging and
defers cheap-hours load starts that cannot fit, because the limit lives at the
**power meter** — this is a layer above the devices, not an EV feature.

**Observer mode cuts at the adapter, not above it** (#855). The observation
surface used to report the *decision* ("would charge at 13 A") but never the
service calls, because the cut sat above the brand adapter — so nothing was
ever built for the seam to withhold. Observer now runs the whole brand path
and refuses at the single hardware seam, `ControllableDevice.send()`,
recording exactly what it refused (`keba.set_current {current: 10}`). Every
commandable device carries the flag, not only chargers.

### How long a charger command waits (#1530)

Three layers can hold a charger command back. Each guards its own thing,
so they stay three:

| Layer | Guards | Applies to |
|---|---|---|
| `charge_stability.filter` | the DECISION against sun flicker: median over 5 cycles, 2 A steps at most every 30 s, start after 60 s of surplus, stop after 180 s of deficit (45 s when the sun is gone) | the sun modes by day; a peak pause in every mode |
| `charger_reconciler.reconcile` | the COMMAND: 4 idle cycles before a stop, a stop said again at most every 60 s, a relay 120 s closed and 300 s open | every mode; the relay times only a charger with an on/off surface |
| `CurrentControlDevice._set_current` | the WRITE: the same value is not written twice inside the keep-alive time | every write; it never holds a new value |

The total from "the decision changes" to "the write leaves", at a 10 s
cycle (`tests/test_1530_charger_timing_pin.py` drives all three layers on
one clock and fails when a total moves):

| Case | Sun modes | Other modes | A relay adds |
|---|---|---|---|
| Start | 60 s, at the minimum current; at once after an idle of two cycles or more (see below) | at once | not before 300 s after SEM opened it (overlaps, not added) |
| Stop | 230 s for a passing cloud (20 s median + 180 s + 30 s); 100 s with the sun gone (20 s + 50 s + 30 s) | 30 s | not before 120 s after SEM closed it (overlaps) |
| Stop, a demand (`DISABLE`, a safety stop) | at once | at once | nothing |
| Step up | first 2 A after 20 s, then 2 A every 30 s | at once | nothing |
| Step down | the same; a peak limit lowers at once | at once | nothing |
| Phase switch | stop at once, the switch on the first cycle with no draw (given up after 180 s), charge commands held 60 s after it; then a start | the same | nothing |

Two phase switches are at least 120 s apart, automatic ones 1800 s, after
300 s (up) or 600 s (down) of steady reason.

**The keep-alive (#392, #1530).** A charger's own timeout ends a command
that is not said again, so the same current is written again every
`watchdog_refresh_interval_s`. One place decides when: the reconciler
(`refresh_due`, its row 7). The device asks: a write sent as the keep-alive
(`Action.refresh`) is never skipped by `_set_current`. Before, the device
kept a second clock and skipped the write whenever this cycle reached it
sooner than the last one had; twice the interval passed on the wire. A
current load with no reconciler uses the same rule on its own clock.

**After a start (#1538, `restart_hold.py`).** A charger SEM has a saved
session row for, and that draws when SEM first reads it, keeps its current
until the inputs its decision reads are there: by day the power sensors and
the battery level, in Sun + tariff also the plan and the price; at night the
plan. It is the wait of the plan itself (`FORECAST_PLAN_WAIT_S`, 600 s of
uptime). The keep-alive writes go on. Off, a skip, a changed mode, full
power, a reached target, no car, the peak limits, the phase guard and a yield
are not held.

**Found while pinning, not changed:** after two or more idle cycles the
median still reads "idle" and the filter hands a returning charge decision
through as it is, so the 60 s start delay is skipped and the car starts at
the decided current. The pin test names it.

### One assist formula, two floors (#501, #878)

`battery_assist_potential_w` is the single SOC→power curve for the
battery→EV assist. It exists so the strategy decision (`decide.py`) and the
canonical budget (`FlowCalculator._calculate_battery_assist_w`) **cannot
disagree** — that divergence is the #282 class, so both callers change
together or not at all, pinned by an oracle test rather than two separate
assertions.

Since #878 it takes two floors and binds on the deeper:

```
floor = max(buffer_soc, dynamic_floor_pct)

  SOC <  floor                 → 0        (battery off-limits)
  SOC == floor and floor > buffer → 0     (the computed floor is a HARD stop)
  SOC >= auto_start            → full cap
  floor <= SOC < auto_start    → ramp 0.5 → 1.0 × cap across the band
```

Three details that are not obvious and each cost a test to find:

* **The floor is evaluated before the Zone-4 branch.** A demanding night can
  compute a floor *above* `auto_start`; checking `auto_start` first would
  hand out the entire cap below the level the house needs.
* **The taper runs from the effective floor**, not the buffer. A curve
  measured from a level the pack may never reach keeps offering power right
  down to it.
* **At the floor exactly, the two floors differ.** The configured buffer
  keeps its historical half-cap edge — harmless, and changing it would alter
  behaviour on every existing install. The *computed* floor means "this much
  must still be in the pack at dawn", so anything offered at that level
  breaches the promise the number was calculated to keep; it is a hard stop.

**Fail-closed, and this is the dangerous direction.** The change only bites
when the computed floor sits *above* the buffer — so a sign error or a bad
default does not under-spend, it permits a **deeper** drain than before, on a
real battery, silently. Hence: `None` means fall back to the buffer and never
a floor of zero; a lower computed floor never lowers the buffer; NaN and
unparseable values are ignored rather than obeyed; and the value is carried
**un-coerced** from `_planning_evidence` through `FleetCycleState` →
`build_charger_view` → `FleetContext`. An `or 0.0` anywhere on that path
would turn "no budget computed" into "drain to empty" — its neighbour
`battery_spendable_kwh` can safely coerce, because 0 kWh spendable is a real
answer; here 0 is the catastrophic one.

Measured on a rig publishing `dynamic_floor_pct = 79.0` against a 70 % buffer:
between 72 % and 79 % SOC the assist previously offered **2475–3262 W** into
the car out of a pack that needed that energy for the house hours later.

### Fire → check → adjust — SEM measures the result of its own commands (#846)

The amps SEM offers a charger are SEM's **choice**, so nothing outside SEM
corrects the arithmetic behind them. Nameplate says 16 A on three phases is
16 × 3 × 230 = 11.04 kW; the car on PROD takes 10.02 kW at 16 A and only
3.32 kW at 8 A. A model that never checks its own result is wrong by up to
40 % on the one decision it re-issues every cycle — and the error feeds the
surplus→amps math, the night packer's block sizing and the peak guard alike.

So SEM keeps a **measured watts-per-amp table** per charger, per phase
count, per commanded setpoint (`coordinator/watts_per_amp.py`):

- **fire** — the reconciler writes the setpoint;
- **check** — the per-charger publication loop offers (setpoint, this
  charger's draw) to the learner every cycle — only while the setpoint has
  been steady for two cycles, the phase belief is undisputed, no phase
  switch is in flight and the car is not tapering. Observer mode never
  learns: SEM is not commanding, so there is nothing to check;
- **adjust** — `_ev_watts_for_amps` / the adapter conversions answer "what
  will X A buy" from the table. Between two measured setpoints the draw is
  bridged linearly in watts (a bridge, replaced by a measurement the first
  time SEM stands on that setpoint); outside the measured range it is
  nameplate. A measurement may only ever LOWER what SEM believes it bought —
  freeing headroom — never license exceeding a configured cap.

Three properties hold the design honest:

1. **The phase belief anchors the learner, never the reverse.** Without
   phase switching the configured count is the belief; with it, the
   sequencer's. A sample that fits a different phase count is refused and
   named `phase_belief` in the diagnostic — the first serious phase bug must
   stay visible, not be smoothed into a plausible constant.
2. **No measurement says why.** `sensor.sem_charging_state` →
   `ev_watts_per_amp` lists the table, the samples still earning
   confidence, and every refusal with its reason. "SEM has no measurement"
   and "SEM measured and refused" are different statements.
3. **Learned state survives a restart, and a cold start replays itself.**
   The table persists in SEM's storage; a charger the learner has never
   been fed for is replayed once at boot from SEM's own recorded series —
   `sensor.sem_charger_<id>_commanded_current` against
   `sensor.sem_charger_<id>_power` (`coordinator/wpa_replay.py`). The
   report is published as `ev_watts_per_amp_replay`.

The same principle is the standing rule for every actuator SEM owns: a
command is a hypothesis about the world, and the next reading is its test.

### Decide → actuate → adapter (battery side)

Symmetric to the EV side. Batteries have observed-only and commanded
axes — `BatteryControlAdapter` unifies both:

```python
class BatteryControlAdapter(ABC):
    @abstractmethod async def command_normal(self): ...
    @abstractmethod async def command_limit_discharge(self, watts: float): ...
    @abstractmethod async def command_force_charge(
        self, target_soc, charge_power_w, duration_min): ...
    @abstractmethod async def command_stop_force_charge(self): ...
```

Three brand implementations: `HuaweiBatteryAdapter` (wraps the
existing `huawei_solar.forcible_charge_soc` service for force
charge + `number.set_value` for discharge limiting),
`GoodWeBatteryAdapter` (Eco Charge mode toggle), and
`GenericBatteryAdapter` (switch + number target).

`decide_battery(view) → BatteryDecision` produces one of four
intents (`NORMAL`, `LIMIT_DISCHARGE`, `FORCE_CHARGE`,
`STOP_FORCE_CHARGE`). The pure `BatteryChargeScheduler.evaluate()`
that pre-v1.7.0 lived alongside is preserved verbatim — it
produces the `SchedulerDecision` that feeds `BatteryView.scheduler_decision`.

`actuate_battery` sends the verdict and damps the WRITES, nothing else — the
battery's twin of the load side's min_on / min_off: the discharge limit's
quantising, its lower and follow dwells and the pack-floor hold (#900,
#1066, #1173, #1179), and the capped charge's raise / restart dwell (#1069,
#1439). Each is about how often a register is written (#538), not about
what the battery should do; they need the history of what was SENT, which
only this layer has. Watch-only runs the same steps on its own copy of
that history (the would-history, `_would_view`) and withholds only the
write, so its WOULD row is the command live would send, cycle by cycle; a
live cycle drops the copy (a yielded one too), so a switch never carries
it into live. A row that sends nothing shows the command in force with its
own reason. Two batteries on one limit entity get the same one-writer
election in watch-only as live (`_would_batteries`). One
write sits outside the adapters on purpose:
`restore_discharge_limit_on_startup` lifts a stale limit after a restart,
also for a battery SEM no longer runs (no adapter left); it checks
watch-only and the yield before it writes, like the seam.

### Decide → actuate → adapter (export side, #955)

The house's grid tie is its own control axis, not a battery intent. A
battery can need `LIMIT_DISCHARGE` *and* an export cut in the same cycle —
one intent per battery per cycle cannot carry both — so the meter limit gets
its own decision, its own seam and its own observer key, and the batteries
carry one axis again.

```
   PowerReadings + the cycle's grid verdict (arc #921)
         │
   ┌─────▼──────────────────────────────────┐
   │ 0. TRACK   ExportGuard.update()         │  stateful — hysteresis, "last not
   │    _compute_export_command(power)       │  first", refusal as a state. Leaves
   │    → FleetCycleState.export_command     │  a VALUE on the cycle, never a write.
   └─────┬──────────────────────────────────┘
   ┌─────▼──────────────────────────────────┐
   │ 1. DECIDE  decide_export(fleet)         │  pure — no hass, no adapter, no clock
   │    → ExportDecision(LIMIT|RELEASE|NONE) │  Takes the FLEET: the meter is a house
   └─────┬──────────────────────────────────┘  quantity and no battery owns it.
   ┌─────▼──────────────────────────────────┐
   │ 2. SEAM    actuate_export(decision,     │  ONE write. Observer cuts HERE and
   │            adapter, standing=...)       │  publishes under OBSERVER_KEY =
   │    → the refusal text, or None          │  "export_guard" — its own key.
   └─────┬──────────────────────────────────┘
   ┌─────▼──────────────────────────────────┐
   │ 3. ADAPTER command_limit_export(w) /    │  brand dialect: Huawei's
   │            command_release_export()     │  set_zero_power_grid_connection,
   │    _export_control_adapter() picks it   │  Deye's register, Generic's number.
   └─────────────────────────────────────────┘
```

Three things worth knowing:

- **The tick runs after the sink verdicts**, not beside `_compute_peak_slot_allowance`.
  Symmetry with the peak guard would put it 60 lines before `self._sink_verdicts`
  is assigned, and the guard would key on the previous cycle's verdict.
- **One adapter, chosen by capability.** `_export_control_adapter()` prefers the
  adapter already holding SEM's cut (you release what you cut), then any brand
  that overrides the base's refusing verb, then the primary — so on a #531 mixed
  fleet the cut reaches the inverter that owns the grid tie rather than whichever
  adapter was inserted first.
- **The observer surface is a ROSTER, so a held cut keeps saying so.**
  `retire_unpublished_observer_decisions` sweeps every cycle: whoever published
  stays, everyone else is dropped. The seam therefore publishes the COMMAND on
  the cycle one fires and the STANDING state (`_publish_standing`) on the quiet
  cycles in between — exactly one publisher per cycle, both under the seam's own
  key. Without the second, a cut shows for one cycle and vanishes while SEM is
  still holding the meter shut (.175, twice).
- **`holds_export_cut()`, not `export_release_recipe()`.** "How would I undo a cut"
  and "am I holding one" are different questions. Huawei can always answer the
  first (the integration owns the reset), so the hand-back paths ask the second —
  otherwise a teardown resets a feed-in limit the owner set and SEM never touched
  (#908/#936).

- **The fleet the dispatch reads must carry the axis.** There are TWO
  `FleetContext` producers — `build_view.build_charger_view` for the chargers
  and `_run_battery_pipeline`'s own for the batteries — and the export dispatch
  is handed the second. Until 17.09 that one carried neither `export_command`
  nor `export_guard_enabled`, so `decide_export` read "guard off" on every
  cycle and the guard *never wrote*, on any rig, while the tracker said
  "engaged" and the observer surface showed the standing row (bug classes 93
  and 94). Both producers now read Step 6's `_cycle_fleet_state`; an AST pin
  asks the sibling question — every `FleetContext` producer passes the axis —
  and a cycle-level test runs the real pipeline and asserts the adapter was
  awaited.
- **The observer rig can read what would hit the wire.** In observer mode the
  seam appends the adapter's `export_dry_run(intent, watts)` to the cycle's
  withheld list under `withheld_commands.export_guard`: the exact service +
  payload (`huawei_solar.set_zero_power_grid_connection` on the INVERTER
  device; the captured prior's restore) or the refusal in the verb's own words.
  Each row says `standing: true|false` — a command this cycle, or the roster's
  re-publish of a held cut — because the two were indistinguishable and that
  is how a guard that had never written looked proven for two days.
- **The Huawei adapter's three measured facts** (17.09, the reference
  SUN2000): the mode readback is three-state — `unavailable` is *unread*, not
  "free", and the cut refuses on it; the prior is captured once and KEPT across
  a release, because the integration's readback lags a write by 8–15 min and a
  cut → release → cut inside that window would otherwise adopt SEM's own
  `Zero Power` as the baseline and latch the meter shut; and the last-resort
  hand-back is `set_maximum_feed_grid_power_percent 100`, never
  `reset_maximum_feed_grid_power` — mode 0 (`Unlimited`) does not land on this
  inverter, 100 % of nominal is the same intent and does.

Structurally pinned by `tests/test_921_one_track.py`,
`tests/test_955_dispatch_reads_the_fleet.py` and `tests/test_955_export_dry_run.py`;
the shapes they prevent are bug classes 92–96.

### Load permission and security devices (#1419, #1381)

- One permission check: `features/device_axes.py may_actuate`. A load row
  acts only with a Mode the user turned on (`surplus`, `peak_only`); a row
  with no Mode is off. Charger rows are governed by the charge mode.
- The old pattern discovery is gone. Its stored `load_device_*` rows (not a
  charger's) are not loaded; one Repair (`old_found_loads_removed`) names them.
- `load_device_discovery.is_security_control` is the one security rule
  (#1443, #1460): an entity whose HA device carries a `camera`,
  `alarm_control_panel`, `lock` or `siren` entity, or a service in one of
  those domains. `devices/base.py` `send()`, the load manager's `_send` and
  the shed ledger's restore all ask it. A lock service is refused for every
  device, chargers included.
- The charger fence (#1445, #1460): setup builds the set of every entity and
  service a charger owns (`publish_charger_owned`, from the charger settings
  before load management starts, then from the built devices) and drops it on
  unload. `send()`, `_send` and the shed ledger refuse a load write to it,
  with load management on or off (`load_write_refusal`). The registry skips such devices, control auto-pairing never
  picks their switches, and `register_surplus_device` /
  `set_device_control_mapping` refuse them. The card's pickers mirror it.
- `_shed_plan` holds (`held:too_small`) when everything sheddable covers less
  than `SHED_MIN_COVER_SHARE` (25 %) of the need, and brings back loads shed
  for that excess (`restore:too_small`), also while the state stays SHEDDING.

### Compute intent → reconcile (load side)

Surplus loads (switches, climate, heat pump, hot water) follow the **same
decide → actuate shape**, expressed as three clean layers. This is the arc
every load feature docks onto — get the layer right and observer mode, the
tests, and the anti-cycle all come for free.

```
   sensors + config
         │
   ┌─────▼──────────────────────────────────┐
   │ 1. MANAGEMENT   compute_load_intent()   │  pure — decide policy for ONE device
   │    per device → LoadIntent(on, power_w, │  (never touches hardware or the clock)
   │                 source, reason)         │
   └─────┬──────────────────────────────────┘
   ┌─────▼──────────────────────────────────┐
   │ 2. DECISION     _desired_intents()      │  pure — the whole-set priority walk:
   │    surplus accounting, reclaim handoff, │  surplus/reclaim/peak-shed → one intent
   │    peak-shed set → {device_id: intent}  │  per device (no hardware, no clock)
   └─────┬──────────────────────────────────┘
   ┌─────▼──────────────────────────────────┐
   │ 3. EXECUTION    reconcile_load(intent)  │  THE ONLY place a load is actuated.
   │    activate / deactivate / adjust_power │  Anti-cycle (min_on/min_off) lives here.
   │    ── observer? → LOG "WOULD …", return │  ← the single trigger, cut in one branch
   └─────────────────────────────────────────┘
```

- **Layers 1 + 2 never touch hardware** — they read the live sensors and emit
  intents. Every install switches its loads with these three layers (#1335:
  the seven imperative passes they replaced are gone). On HA-TEST (shared
  real hardware, observer mode) they run *for real* against live data.
- **Layer 1 writes no device state.** A release (Mode Off on an adopted load)
  rides the intent (`release=True`); the force markers and the comfort-floor
  memory are derived from the intent by layer 3. Layer 2 keeps only the
  Tier-1 battery bookkeeping (#885); the cycle's price reaches layer 1 as
  an input (`price_tag`, `price_now`), not as a field on the device.
- **Layer 1 also decides when a stop beats the minimum run** (the user's
  Off, a heater at its stop or target, a Keep at run that reached Keep at:
  `stop_beats_min_run`). The intent carries the answer (`beats_min_run`);
  layer 2 re-stamps every intent it replaced (`stamp_intent`), and layer 3
  only obeys it — it keeps the min_on / min_off clocks, not the rule.
- **Layer 2 owns the whole-set rules:** the priority walk (each load books
  what it is expected to draw — a watt setpoint what it is sent, a running
  load its measured draw; a paid or own run only the sun that is left), the
  reclaim hand-back, peak and phase sheds, and the deficit stop — once the
  walk is more than 100 W short, sun loads stop from the lowest priority up,
  with what requires them.
- **A device never switches itself.** The Legionella check only keeps the
  run's state; layer 1 starts it (`runs_without_surplus`) and stops it
  (`own_run_ending`). Vacation, a tank at its target and a dead temperature
  sensor are layer-1 reasons. `activate()` keeps them only as a guard
  behind layer 1, and a refusal there goes through `_refuse_start`, which
  logs it — never in silence. Picking FORCE_ON or BOOST from the commanded
  watts is translation, like an adapter's, not a decision.
- **Layer 3 is the single seam.** `reconcile_load(device, intent, observer=)`
  is the *only* function that flips a load. Observer mode is one branch inside
  it: log the command it would send (`WOULD ACTIVATE …`), actuate nothing. The
  WOULD line follows the live seam's own holds (a minimum run that keeps the
  load on, a start refused this cycle; the activation delay is left out, its
  clock runs on the live path only). There
  is **no separate `observe_only` path** — a clean layer cut makes observation a
  one-flag branch, so HA-TEST gets the full real decision trace with zero
  hardware risk. (The existence of a parallel "observe" implementation was the
  smell that the layers weren't cut; removed in the desired-state arc.)
- `compute_load_intent`'s `source` (`solar` / `tier1_battery` / `tier2_battery`
  / `cheap_grid` / `None`) is the whole vocabulary — it drives the anti-cycle
  markers (`_batt_overnight_forced`, `_offpeak_forced`) and the "not-SEM-driven"
  guard (`source is None` ⇒ never re-tune a load SEM isn't driving).

**Where the next extension docks** — attach at the layer that matches the change,
never spread across them:

| You are adding… | Dock at | Do NOT |
|---|---|---|
| a new reason a load turns on/off (deadline, price, comfort) | **layer 1** — a new precedence branch + `source` in `compute_load_intent` | add an `if` next to an `activate()` call |
| a new whole-set rule (a new shed policy, a fairness split) | **layer 2** — `_desired_intents` walk | mutate device state mid-walk |
| a new actuation target (a new device kind, a dimmer) | **layer 3** — one new branch in `reconcile_load` | add a second actuation site |
| observer/dry-run behaviour for the above | nothing — it's already free at the seam | re-add a parallel read-only path |

Two writes sit outside `reconcile_load`, both on purpose and both behind the
same seam: the teardown (`deactivate_devices` — it must work with no
controller left, reads the same ownership rule `sem_started`), and the load
manager's shed/restore of peak-only and unregistered loads (one `_send` that
withholds for observer mode and a yield, like `ControllableDevice.send()`).
A restore — the shed list's or the ledger's after a restart — asks the same
opt-in as every write (`may_actuate`): a load the user set to Off while it
was shed stays off and its record is dropped.
Every device write — the heat pump's SG-Ready contacts included — goes through
`send()`, so observer mode holds whatever the caller.

Rule of thumb: **if a change needs to touch both a decision and an `activate()`
call, it's docking at the wrong layer.** Decisions produce intents; only
`reconcile_load` acts. This is what keeps the "gate blocks activation but doesn't
stop a running device" bug class (BUG_CLASSES #17) structurally impossible — the
stop path *is* the intent, not a separate branch someone can forget.

### One reader per fact (#1461, #1460)

Plan and live must read the same fact in the same cycle. Each of these is
read in one place:

- **Sun forecast:** `coordinator.available_forecast()`. It uses the last good
  forecast for at most `stale_forecast_hours` (default 6 h) and never one read
  on an earlier day. An AST test fails on any other read of the forecast data.
- **Grid sign:** learned and flipped only in `SensorReader`
  (`flip_learned_grid_sign`, `revert_learned_grid_sign`).
- **House balance:** `types.balance_terms()`, used by the derive step, the
  heal and the health check. The clamp stays: the house never reads `unknown`.
- **Battery kept through a one-price day** (a weekend under a two-rate
  tariff): `dear_hold.DearHoldTracker` tracks the facts once per cycle
  (`DearHold`). The house verdict and the plan's battery walk both ask
  `sink_verdicts.keeps_for_dear_hour` and `dear_hold.sun_fits_pack`.
- **Battery-help minimum:** `charger_types.assist_min_surplus_w(config, role=)`.
- **Battery wear cost:** the scheduler's `wear_per_kwh`; the arbitrage advice
  keeps its own minimum margin (0.05 per kWh).
- **Peak hold (#970):** `sink_verdicts.peak_hold_keeps`, for the plan and the
  live hold.

### Invariant suite — the safety net

`tests/test_step8_invariants.py` pins 233 architectural contracts
parametrised across the operating envelope (mode × solar × SOC ×
home × is_night × num_chargers). Each invariant guarantees one
property the architecture is supposed to enforce by construction.
A breaking change fails CI immediately; no need to wait for HA-TEST.

`tests/test_surplus_charging_scenarios.py` adds 93 behavioural
scenarios that walk specific operating points (e.g. dawn → noon
→ dusk for solar_only mode) and verify the right intent comes out
at each step.

This replaces the pre-v1.7.0 verification cycle, which depended on
deploying to HA-TEST and watching log lines for the rare combination
that triggered a bug. The deterministic CI scenarios run in under a
second.

### Delivered during the v1.7.x line

- Per-inverter / per-battery dashboard sensors + flow attribution (#623,
  v1.7.2–v1.7.5) and the `sensor_reader` per-unit population
- `BatteryProtectionMixin` / `BatteryChargeAdapter` shells deleted (#624);
  `BatteryControlAdapter` is the only battery control surface
- Unit-safe, fail-closed battery power writes centralized in
  `power_control.py` (#702)

Still deferred: per-string-to-destination attribution (#312).

---

## Coordinator Module Structure

Every production module under `coordinator/`, `features/` and `devices/`, by
the layer it belongs to: sense → plan → decide → act → adapter. A module
reads or writes only what its layer allows. `tests/test_architecture_doc_lists_modules.py`
fails when a module is missing here or a listed file no longer exists.

### The host

The cycle runs here. It wires the layers together.

| Module | Owns |
|---|---|
| `coordinator/coordinator.py` | `SEMCoordinator`: the 10 s cycle, setup of the per-cycle inputs, and the calls into every layer below |
| `coordinator/types.py` | Fleet dataclasses (`PowerReadings`, `SessionData`, `SEMData`) and the one house balance, `balance_terms()` |
| `coordinator/charger_types.py` | Per-device types (`ChargerPower`, `ChargerDecision`, `BatteryDecision`, …) and the battery-help minimum per role, `assist_min_surplus_w(config, role=)` |

### Sense: read and derive

Reads Home Assistant and derives numbers. No decision, no write.

| Module | Owns |
|---|---|
| `coordinator/sensor_reader.py` | Reads the HA sensors into `PowerReadings`; the one place a grid sign is learned and flipped (`flip_learned_grid_sign`) |
| `coordinator/grid_sign.py` | Which grid-sign rule wins (#1303) |
| `coordinator/units.py` | Turns an HA state into a number SEM trusts (`finite_float`, units) |
| `coordinator/energy_rate_deriver.py` | A live power signal from an energy counter (#600) |
| `coordinator/phase_current_discovery.py` | Finds direct per-phase grid current sensors |
| `coordinator/house_meter.py` | The house as the inverter measures it; shown, not used (#891) |
| `coordinator/recorder_history.py` | The one place SEM reads HA's recorder |
| `coordinator/energy_calculator.py` | Power to energy: the day, month and year counters, costs and the counter holds |
| `coordinator/flow_calculator.py` | Power and energy flows between solar, grid, battery, house and each charger |
| `coordinator/flow_invariant.py` | Conservation of energy as an evidence check (#778) |
| `coordinator/baseload_window.py` | The live base load as a short mean (#1394) |
| `coordinator/session_energy.py` | How much a charging session delivered and from where (#1024) |
| `coordinator/forecast_reader.py` | Reads the solar forecast (Solcast, Forecast.Solar, Open-Meteo); every reader goes through `available_forecast()` |
| `coordinator/forecast_tracker.py` | Forecast accuracy and the correction factor |
| `coordinator/forecast_ledger.py` | The forecast record with a horizon, so day 2 can be judged (#778) |
| `coordinator/analytics_cycle.py` | `AnalyticsCycleMixin`: the analytics phases of each cycle and the forecast-horizon records; moved out of `coordinator.py` (#1463) |
| `coordinator/ledger_backfill.py` | Reads HA statistics for the battery-night backfill (#778, #815) |
| `coordinator/install_modules.py` | What this install has: one answer, three states (#923) |
| `coordinator/control_entity.py` | Is the entity SEM is about to command actually there? (#824) |
| `coordinator/battery_controls.py` | Which battery mode and reserve controls an install has (#523, #1071) |
| `coordinator/battery_cycle.py` | `BatteryCycleMixin`: the battery cycle around `decide_battery` and `actuate_battery` (pipeline, end of the manual modes, battery sessions), moved from `coordinator.py` (#1463) |
| `coordinator/battery_sensor_check.py` | Which battery sensors and controls SEM depends on, and their state (#1256) |
| `coordinator/battery_mode_watch.py` | Watches the inverter's operating policy; never writes it (#845) |
| `coordinator/battery_diag.py` | The battery half of the actuation truth (#983) |
| `coordinator/battery_provenance.py` | Where the energy in the battery came from and what it cost (#770) |
| `coordinator/measured_capacity.py` | What one percent of this battery is worth, measured (#778) |
| `coordinator/night_backfill.py` | Rebuilds the battery's night history from statistics (#815) |
| `coordinator/sign_audit.py` | Sensor-contradiction audits (#589, #661) |
| `coordinator/cycle_trace.py` | The layered trace: cross-checks and health alarms |
| `coordinator/health_check.py` | Periodic checks that the numbers add up |
| `coordinator/watts_per_amp.py` | Measured watts per amp: SEM checks the result of its own command (#846) |
| `coordinator/wpa_replay.py` | A cold watts-per-amp learner replays SEM's own history (#846) |
| `coordinator/ev_taper_detector.py` | Taper detection, the car's estimated SOC and battery health |
| `coordinator/cop_learner.py` | A heat pump's COP learned from its heat meter (#1081) |
| `coordinator/comfort_drift.py` | How fast a room or tank drifts, so comfort can be planned (#638) |
| `coordinator/drift_store.py` | Drift samples kept across a restart; record only (#1081) |
| `coordinator/demand_outcome.py` | Records what each planned demand really got (#755) |
| `coordinator/demand_learner.py` | Per-demand behaviour learned from that record (#755) |
| `coordinator/demand_review.py` | What the record has to say (#755) |
| `coordinator/self_consumption.py` | Self-consumption, predicted (#755) |

### Plan: one packer

Decides WHEN: one plan for the night and the day, shared with the live gates.

| Module | Owns |
|---|---|
| `coordinator/energy_planner.py` | The Night Ledger and the joint energy packer; `tariff_slot_price` is its one price rule (#638) |
| `coordinator/energy_plan_assembly.py` | `EnergyPlanAssemblyMixin`: builds the plan each cycle (`_shadow_energy_plan`, its demand signature, the plan tick, tomorrow's preview); moved out of `coordinator.py` (#1463) |
| `coordinator/energy_plan_actuation.py` | Feeds the stamped plan into the existing live signals (#638) |
| `coordinator/plan_verdict.py` | The plan's verdict for one device and one cycle |
| `coordinator/plan_override.py` | One-off overrides: Skip, Now (#1085) |
| `coordinator/today_plan.py` | Today's plan as the card shows it (#282) |
| `coordinator/day_ledger.py` | The day as ledger slots (#638) |
| `coordinator/price_view.py` | One place decides what a cheap hour is (#1372) |
| `coordinator/price_signal.py` | A price level is a comparison of two prices (#994) |
| `coordinator/device_tariff.py` | A device on its own tariff and meter (#812, #1417) |
| `coordinator/price_checks.py` | Two Repairs: a price SEM cannot read, and a typed price that differs from the Energy Dashboard's (#1487) |
| `coordinator/heat_cost.py` | What a kWh of heat costs: price ÷ COP (#1081) |
| `coordinator/heat_cost_view.py` | Heat cost per slot for the Diagnose view (#1081) |
| `coordinator/thin_sun.py` | Thin sun plus grid: one rule for the plan and the live gate (#1411) |
| `coordinator/battery_charge_scheduler.py` | When and how much the battery charges from the grid, night and cheap day hours (#6, #1362) |
| `coordinator/battery_night.py` | The battery's night, written down (#800) |
| `coordinator/retired_charge_cap.py` | Puts back a charge-power cap the removed charge pacing left on an inverter. It keeps trying until it is back and raises one Repair after an hour (#1529) |
| `coordinator/refill_estimate.py` | What tomorrow can put back after its own claims (#778) |
| `coordinator/spendable_budget.py` | How much of the battery is surplus tonight (#778) |
| `coordinator/planning_phase.py` | Which of three states the forecast budget is in (#778) |
| `coordinator/forecast_sell.py` | The spend trigger for a sunny tomorrow (#778) |
| `coordinator/arbitrage.py` | The shadow arbitrage advisor; advice only (#638) |
| `coordinator/budget_backtest.py` | Replays past nights through the budget (#778) |
| `coordinator/departure.py` | When a charger's car leaves: one answer (#1023) |
| `coordinator/ev_tariff_planner.py` | Night EV charge: deadline and tariff timing |
| `coordinator/ev_night_targets.py` | Night targets and the solar budget for the cars (#629) |
| `coordinator/ev_soc_need.py` | How many kWh to reach the car's SOC target (#708) |
| `coordinator/demand_labels.py` | The names a plan demand is shown under (#1053) |

### Decide: pure verdicts

One verdict per device per cycle. No hardware, no clock writes.

| Module | Owns |
|---|---|
| `coordinator/decide.py` | `decide(view) → ChargerDecision`: the charger strategies |
| `coordinator/decide_battery.py` | `decide_battery(view) → BatteryDecision`: the one battery verdict |
| `coordinator/decide_export.py` | `decide_export(fleet) → ExportDecision` (#955) |
| `coordinator/build_view.py` | Builds a charger's `ChargerView` from the cycle's data |
| `coordinator/sink_verdicts.py` | One OPEN/HELD/CLOSED verdict per sink; `peak_hold_keeps` is the peak hold's one predicate for plan and live (#921, #970) |
| `coordinator/energy_reclaim.py` | Battery-charge power that can be reclaimed for loads (#576) |
| `coordinator/battery_boost.py` | Battery boost: the house battery into the car for one charge (#1025) |
| `coordinator/charge_pause.py` | A timed pause of a charger (#980) |
| `coordinator/ev_availability.py` | Is this car available to charge? |
| `coordinator/ev_phases.py` | The phase model; pure (#804) |
| `coordinator/peak_guard.py` | The 15-minute peak slot budget (#864) |
| `coordinator/export_guard.py` | The export limit at the meter: hysteresis and refusal (#955) |
| `coordinator/dear_hold.py` | Tracks the facts for keeping the battery through a one-price day: cheap rate now, when it ends, the sun before then (#1362) |
| `coordinator/curtailment.py` | The closed-meter grant for the car (#1080) |
| `coordinator/external_control.py` | A device another party steers: SEM yields (#1079) |
| `coordinator/shed_signal.py` | The grid operator's reduce-load signal (#1021) |
| `coordinator/surplus_availability.py` | The surplus signal for user automations (#559) |

### Chargers: owner, per-charger state, act, adapters

Every charger command goes through the owner and `send()`; see *Charger command owner* and `docs/MULTI_CHARGER.md`.

| Module | Owns |
|---|---|
| `coordinator/charger_owner.py` | The command owner: precedence (`SRC_*`, `CommandClass`), `resolve`, the ledger, timed claims (#1381) |
| `coordinator/per_charger_context.py` | `PerChargerContext`: per-charger state, no swap (#589) |
| `coordinator/ev_control.py` | Per-charger helpers: `_this_charger_power`, `_charger_config_for(dev)`, session tracking `_track_session` |
| `coordinator/charger_cycle.py` | `ChargerCycleMixin`: the charging context, per-charger intelligence and the per-charger session loop `_track_charger_sessions`, moved from `coordinator.py` (#1462, #1463) |
| `coordinator/restart_hold.py` | After a start, a car that already charges is left as it is until SEM can decide (#1538) |
| `coordinator/charge_stability.py` | Hysteresis and smoothing between decide and act (#610) |
| `coordinator/active_phase_guard.py` | The per-phase current guard: stop, or step down first (#1420) |
| `coordinator/dual_phase_guard.py` | Observer for the grid and inverter phase lanes |
| `coordinator/guard_hand_back.py` | Hands a charger back after a guard stop or step-down (#1381) |
| `coordinator/ev_phase_sequencer.py` | The phase-switch sequencer and planner (#804) |
| `coordinator/charging_control.py` | The fleet charging state name shown in the UI, said from the charging context and the night lane; gates nothing (#1530) |
| `coordinator/ev_night_targets.py` | The night lane (`NightLane`, the two-cycle vote), each charger's night target, the per-charger night state names |
| `coordinator/actuate.py` | `actuate(decision, adapter, power, reconciler, yielded=)`: hands a decision to the reconciler |
| `coordinator/charger_reconciler.py` | Desired versus observed: the minimum commands to converge (#392) |
| `coordinator/charger_adapters/__init__.py` | Picks the adapter for a charger brand |
| `coordinator/charger_adapters/base.py` | The charger adapter contract: commands to entities, no decisions |
| `coordinator/charger_adapters/generic.py` | Wallbox, Easee, go-e, OCPP and the rest by role |
| `coordinator/charger_adapters/keba.py` | KEBA P30 quirks |
| `coordinator/charger_adapters/wallbox.py` | Wallbox pause/resume switch (#357) |
| `coordinator/charger_adapters/status_enum.py` | Cross-brand charger status classifier (#548) |

### Battery and export: act and adapters

Execute the verdict. Write damping needs the send history, so it lives here; watch-only runs the same steps on its own copy.

| Module | Owns |
|---|---|
| `coordinator/actuate_battery.py` | Dispatches a `BatteryDecision`; dwell, pack-floor hold and charge calming on the send history; watch-only on the would-history |
| `coordinator/battery_shared_limit.py` | One discharge-limit entity, several batteries: one writer, live and watch-only (#1178) |
| `coordinator/power_control.py` | Unit-safe battery power writes (#702) |
| `coordinator/actuate_export.py` | The export limit at the meter: one write, honours the yield (#955, #1460) |
| `coordinator/battery_adapters/__init__.py` | Picks the battery adapter |
| `coordinator/battery_adapters/base.py` | The battery adapter contract |
| `coordinator/battery_adapters/generic.py` | Brand-agnostic battery adapter |
| `coordinator/battery_adapters/huawei.py` | Huawei SUN2000 + LUNA2000 |
| `coordinator/battery_adapters/deye.py` | Deye hybrid inverters |
| `coordinator/battery_adapters/deye_schedule.py` | Compiles Deye's six-slot time-of-use schedule |
| `coordinator/battery_adapters/deye_snapshot_store.py` | Keeps Deye's schedule snapshot across a restart (#709) |
| `coordinator/battery_adapters/goodwe.py` | GoodWe inverters |
| `coordinator/battery_adapters/force_charge.py` | Forced grid charge per brand (#624) |
| `coordinator/battery_adapters/charge_record.py` | The forced charges SEM started, kept across a restart (#1181) |
| `coordinator/battery_adapters/charge_select.py` | A grid charge started by a select (#1346) |
| `coordinator/battery_adapters/charge_target.py` | The pack's charge-target number, put back after a charge (#1180) |
| `coordinator/battery_adapters/hold_select.py` | A battery held by a select (#1362) |

### Loads: the three layers

See *Compute intent → reconcile (load side)*.

| Module | Owns |
|---|---|
| `coordinator/surplus_controller.py` | Layer 1 `compute_load_intent`, layer 2 `_desired_intents`, layer 3 `reconcile_load` |
| `coordinator/device_reconciler.py` | Desired versus observed for generic surplus devices |
| `features/load_management.py` | Peak and phase shedding and restore; `_send`, `load_write_refusal` and the charger fence (`publish_charger_owned`, built in setup) |
| `features/load_device_discovery.py` | Finds loads; `is_security_control` is the one security rule (entity and service domain) |
| `features/device_registry.py` | The unified device registry |
| `features/device_axes.py` | The two axes of a device row; `may_actuate` is the one permission check (#780, #1419) |
| `features/phase_shed.py` | A phase over its limit sheds loads too (#1048) |
| `features/shed_ledger.py` | What SEM switched off, kept on disk and put back through the same refusal rule (#896) |
| `features/host_guard.py` | Does a switch power the network or HA itself? (#896) |
| `devices/base.py` | `ControllableDevice`; `send()` is the one write seam: observer, yield, ledger, security and the charger fence |
| `devices/heat_pump_controller.py` | Heat pump SG-Ready control |
| `devices/hot_water_controller.py` | Hot water: temperature, Keep at, Legionella |
| `devices/power_setpoint.py` | A load controlled by a watt setpoint (#880) |
| `devices/held_power.py` | The power a load holds, not one reading of it (#1067) |
| `devices/setpoint_memo.py` | A unit's setpoint before SEM moved it, and the way back (#1081) |
| `devices/tank_goal.py` | One goal object for a hot water tank (#1369) |
| `devices/temperature.py` | One owner for which temperature a device reads (#1380) |

### Storage, records and the user surface

| Module | Owns |
|---|---|
| `coordinator/storage.py` | Persistent state |
| `coordinator/day_tag_store.py` | Tags each finished day for the replay (#1083) |
| `coordinator/simulation_job.py` | The Simulation tab's replay job (#1083) |
| `coordinator/decision_log.py` | Why a device's command changed (#1084) |
| `coordinator/reason_codes.py` | Stable reason codes (#1174) |
| `coordinator/notifications.py` | Notifications (charger display, mobile, webhook) |
| `coordinator/repair_issues.py` | HA Repairs |
| `coordinator/old_mode_names.py` | Old charge-mode names in the user's automations (#1381) |
| `coordinator/publish_diag.py` | The System tab's diagnostics summary (#625) |
| `coordinator/retention.py` | Retention for SEM's own short-lived entities (#829) |
| `coordinator/distance_units.py` | Distance units for vehicle range |
| `features/dashboard_generator.py` | Builds the dashboard |

### Why a command changed — one record (#1530)

A command and its reason reach every surface through one call,
`decision_log.note_command(device, command, reason code, text)`:

| Surface | Fed by | Read by |
|---|---|---|
| Decision log row (on change, 200 rows, text cut at 120) | `note_command` | `last_decision` attributes, diagnostics, the AI tools, the websocket list, the logbook event |
| Watch-only roster `would_decisions` (every cycle, full text) | `note_command` | the watch-only switch, simulations |

No other code calls the log's `record` or the roster's
`publish_observer_decision` (a test reads the syntax tree). The charger and
the battery call it twice for one command, from the same decision object:
the charger's log row is written where the write leaves (the reconciler).

Four other records look alike and answer other questions, so they stay
apart: the cycle trace and `_last_battery_decisions` say what was DECIDED
each cycle (a command may be held back); `withheld_commands` and
`yielded_commands` name the service call a device did not send; the
reconciler's `last_actions` name its steps; the night record
(`demand_outcome.py`) counts kWh asked against kWh delivered.

### Two contracts to hardware, two battery families — which to use (#1530)

Not merged (too wide for one change). Until they are:

1. `ChargerAdapter` (`coordinator/charger_adapters/base.py`) says WHEN to call what: start, stop, park, release, how to read "is it charging".
2. `CurrentControlDevice` (`devices/base.py`) says HOW: which service or entity, the payload, the failsafe, the one `send`.
3. The reconciler talks to the adapter only. Nothing above the adapter calls the device's writes.
4. A new brand quirk about ORDER or CONDITIONS goes in an adapter; one about the CALL itself goes in the device.
5. A stop must have exactly one owner: the adapter decides, the device opens the contact. Two layers once each left it to the other.
6. `BatteryControlAdapter` (`battery_adapters/base.py`) is the one the battery side calls: one method per decision.
7. `BatteryChargeAdapter` (`battery_adapters/force_charge.py`) is the older one, kept inside the first as its grid-charge part.
8. New code calls `BatteryControlAdapter`. Only it may call a `BatteryChargeAdapter`.
9. A new way to START or STOP a grid charge goes in `force_charge.py`; a discharge limit, an export limit or selling goes in `base.py` and its brand file.
10. Each brand has one class in each family; change both when a brand's entities change.

### Remember the old value, put it back — the map (#1530)

Twelve places keep what a device showed before SEM wrote to it. They share
four rules: save before the first write; outlive a restart; put back only
while the device still shows SEM's value; one value at a time.

| Mechanism | Remembers | Kept in | Put back when | A refused put-back | SEM's own value is told by |
|---|---|---|---|---|---|
| `devices/setpoint_memo.py` (climate, heat pump boost, hot water: one mixin) | the unit's setpoint | memory; the coordinator's store (`step_down_state`) | the run ends; an orphan on a later idle cycle | the caller tries again next cycle; no count, no Repair | one value, within half a step; dropped after 48 h |
| heat pump step-down (`step_down_memo`) | the setpoint before the lowering | the same store | the step-down ends | next cycle | one value; it is the boost's hint too |
| `battery_adapters/charge_target.py` | the charge-target number | own store, saved BEFORE the write (no record, no write) | the stop; then checked by a read | 3 tries, 300 s apart, then a log line | every value sent since the save; kept 15 min after it read back |
| `battery_adapters/charge_record.py` | the switch or select SEM turned on, the option before | own store, saved before the start (a save that raises: no start) | the stop, in any lifetime | the stop's own retries | the entity reads on / the saved option; not acted on after 2 days |
| `battery_adapters/hold_select.py` | the mode select's option | a second `ForcedChargeRecord` file | the hold ends; 30 min minimum hold; 12 writes a day | a wait that doubles per try, up to a cap | the option string; a cloud read may lag |
| `battery_adapters/deye_snapshot_store.py` | the whole schedule (a brand snapshot) | two stores per battery: snapshot and an "unsafe" latch | `command_normal` | latched unsafe: never replayed | a snapshot, not a value |
| generic export limit (`_export_prior`) | the limit number | the adapter; the coordinator saves the recipe | the release | raises; the guard asks again | the first read of a cut |
| inverter feed-in mode (`_capture_export_prior`) | mode and its numbers | the adapter; the coordinator saves the recipe | the release | the guard asks again | a read that echoes SEM's cut is not kept |
| `actuate_export.SavedCutRelease` | a cut whose battery is gone | the coordinator's store | the release; at start | stays saved, named in the refusal | not read: the saved call is sent as saved |
| `features/shed_ledger.py` | a load switched off for the peak | own store; a failed save does NOT stop the shed | the peak clears; at start; every 30 s for orphans | waits for a readable entity | the entity still shows the shed value; acted on after 24 h too, with a log line |
| `guard_hand_back.py` + the device's command ledger | each write of the guard's stop | with the car session state | the phase has room again | waits 10, 20, 40 min, then a Repair | a state that moves away after the write was seen |
| park record (`_write_park_record`) | that SEM parked the box | the park store | the car is back; removal | best effort | a flag, no value |

They do not merge into one helper without a choice between two behaviours:

1. **A failed save.** The charge target and the charge record refuse the
   write. The shed ledger sheds anyway: the fuse comes first.
2. **An old record.** Dropped after 48 h (setpoint), not acted on after
   2 days (select), acted on with a warning after 24 h (shed), never old
   (charge target).
3. **A refused put-back.** Next cycle with no count; 3 tries; a rising
   wait; a rising wait and a Repair; never again (the latch).
4. **What "still SEM's value" means.** One number, a list of numbers, an
   option string, a switch state, a whole schedule, or nothing to read.

The first three are choices the incidents behind each file made on purpose
(`docs/BUG_CLASSES.md`), and the fourth is the device's shape. A new
mechanism copies the nearest row; a helper for all would have to change
at least one of them.

### What still lives in `coordinator.py`

`coordinator/coordinator.py` has 15,381 lines and 323 methods (03.12.2026,
was 20,734). Plan assembly moved to `energy_plan_assembly.py`, the
analytics bookkeeping to `analytics_cycle.py`, the battery cycle to
`battery_cycle.py` and the charger work to `charger_cycle.py`, as mixins. The moved code
reads every coordinator-module name as `_c.<name>`, so lookups still go
through `coordinator.py` at call time (`tests/test_1463_coordinator_split_a.py`
keeps it that way). What still belongs in a module of its own:

- `_async_update_data` (2,888 lines): the whole cycle in one method.
- Moved out (#1463): the battery cycle (`_run_battery_pipeline`,
  `_finish_manual_battery_modes`, `_update_battery_session_tracking`) is
  `battery_cycle.py`; the charger work (`_build_charging_context`,
  `_update_ev_intelligence`, `_build_per_charger_intelligence`,
  `_track_charger_sessions`) is `charger_cycle.py`. Both are mixins of
  `SEMCoordinator`, moved unchanged (same `_c.<name>` rule);
  `tests/test_1463_coordinator_split_a.py` keeps them out of
  `coordinator.py`.
- `_send_notifications` (171): a call into `notifications.py` that still
  builds its own data.
- The per-charger loop inside `_async_update_data`: night target, night
  plan, view, `decide`, the owner's chain, `actuate`, the state name. It
  asks the night lane (`night_lane.open`), never the fleet state name
  (#1530). The night pass for a charger left out of the loop is still a
  second, shorter path (see *Decide → actuate → adapter (EV side)*).

### The cycle

The `SEMCoordinator` is a Home Assistant `DataUpdateCoordinator` that runs a 10-second update loop. Each cycle:

1. Reads sensors (`SensorReader`)
2. Calculates energy integration (`EnergyCalculator`)
3. Calculates costs & performance
4. Calculates power flows (`FlowCalculator`)
5. Updates session tracking, one charger at a time (`_track_charger_sessions`)
6. Calculates energy flows (daily Sankey totals)
7. Builds the charging context, reads the night lane (`_read_night_lane`)
   and names the fleet charging state from both
8. Controls each charger: view → `decide` → the owner's chain → `actuate`
9. Applies battery discharge protection
10. Runs load management
11. Reads forecast, tariff, surplus, PV analytics, energy assistant, utility signals
12. Builds `SEMData`, sends notifications, persists to storage

---

## Device Hierarchy

```
ControllableDevice (abstract base)
├── SwitchDevice           — on/off (hot water, smart plugs)
├── CurrentControlDevice   — variable current (EV chargers)
└── SetpointDevice         — numerical target (heat pump temp boost)
    └── HeatPumpController — SG-Ready 4-state control
```

---

## Hot Water Control

SEM acts as a solar boost layer for hot water — it supplements your existing heating system (boiler, heat pump) rather than replacing it. Your existing system continues its normal heating schedule. SEM only activates when solar surplus is available, heating the water further to store energy that would otherwise be exported.

Legionella prevention complies with DVGW W 551 (Germany), SIA 385/1 (Switzerland), and ÖNORM B 5019 (Austria).

### Supported Entity Types

Hot water devices are controlled through one of three HA entity types:

| Entity type | How SEM controls it |
|---|---|
| `water_heater` | Sets target temperature via `water_heater.set_temperature` |
| `climate` | Sets target temperature via `climate.set_temperature` |
| `switch` | Simple on/off — used for resistive heating elements |

### Temperature Logic

The `solar_target_temp` (Solar Boost Target) is the cutoff temperature for solar surplus heating. When the water reaches this temperature, SEM stops heating and releases surplus for other devices. There is no separate "max temperature" — the solar boost target is the ceiling for SEM-controlled heating, **unless the tank has a comfort band** (#1369): then `normal_target_temp()` is the band's top (Keep at + Extra) and the band decides alone, as on the my-PV and evcc controllers. A band with a silent thermometer is disengaged and the solar boost target applies again. Legionella and the vacation dump keep their own targets.

If the solar boost target is set at or above 60°C, the Legionella requirement is naturally satisfied during sunny days without a forced cycle.

### Legionella Prevention Cycle

SEM tracks the number of hours since the water last reached the Legionella target temperature (60°C+). When the configured interval is exceeded, SEM forces a heating cycle regardless of solar surplus availability:

1. **Normal operation** — during solar surplus, SEM heats water to the solar boost target (e.g., 50-65°C)
2. **Legionella countdown** — a counter tracks hours since the last time the water temperature reached the Legionella target
3. **Forced disinfection** — when the interval expires (default 72 hours), SEM forces heating to the Legionella target temperature, using grid power if necessary
4. **Hold duration** — the system holds the disinfection temperature for a duration that auto-adjusts based on the actual temperature reached (shorter hold at higher temperatures, since thermal kill rate increases exponentially)

### Configuration Parameters

| Parameter | Range | Default | Where configured | Description |
|---|---|---|---|---|
| Solar Boost Target | 40-80°C | — | Dashboard slider | Solar surplus heating cutoff |
| Legionella Target | 60-80°C | 65°C | Dashboard slider | Forced heating temperature (legal minimum 60°C) |
| Disinfection interval | 24-168 h | 72 h | Options flow | Maximum hours between disinfection cycles (not on dashboard) |

---

## Surplus Distribution Algorithm

1. Read available surplus (solar - home - battery charge)
2. Subtract regulation offset (default 50W export buffer)
3. Iterate devices by priority (1=highest, 10=lowest)
4. Activate if surplus >= device minimum power threshold
5. Variable-power devices get proportional current allocation
6. When surplus drops: LIFO deactivation (lowest priority first)

The surplus controller is always-on and runs every coordinator update (~10s). Price-responsive mode is automatic when `tariff_mode == "dynamic"`; it may only DAMP the distributable pool (`price_damped_pool`, #953) — it used to add a virtual +3 kW / +10 kW *after* the coordinator had bounded the pool by the sun (#620/#938), which is how a "Solar only" load came to run from the grid. The two remaining terms that still join the pool carry their own physics: the feed-in-limit add-back is derived from the already-bounded surplus, and the #576 battery reclaim is bounded by `solar_bounded_reclaim` before it is handed to `update()`. The first term is signed since #1102: the import (the mean of two minutes; while a car may charge — three minutes after a plug-in or out, a moving offer or a falling draw, or while it draws over 500 W — the lowest of two minutes, against the car's highest draw of the same two minutes: `sustained_import`, `sustained_car_draw`; none on a dark meter) comes off before the loads' own draw is added back — less the share the chargers' draw explains (a charger leaves a running load above it its sun, #885) and a 100 W deadband for zero-export inverters. The reclaim then takes off only the import the first term could not (`import_absorbed_by_loads_w`), so the two terms are `draw + export + charge − import` whether a load runs or not. Only loads the walk debits are added back (not mode Off, not relay-locked); only Surplus-mode loads are steered. A load on a paid source (cheap-hours grid, Tier-2 battery) takes only the sun that is left in the walk. The deficit pass keeps its order (lowest first, the next one up when the lowest cannot stop) and gives back exactly what the walk took from each, and the battery's slot keeps a deficit made above it (`reclaim_handed_back`).

---

## SOC Zone Strategy

SEM uses a four-zone SOC model to decide how the battery and EV share solar energy:

```
SOC 100% ─────────────────────────────
         │  Zone 4: FULL ASSIST       │  Battery assist always on
SOC 90%  ─── battery_auto_start_soc ──
         │  Zone 3: DISCHARGE ASSIST  │  Proportional battery assist
SOC 70%  ─── battery_buffer_soc ──────
         │  Zone 2: SURPLUS ONLY      │  EV gets pure solar surplus only
SOC 30%  ─── battery_priority_soc ────
         │  Zone 1: BATTERY PRIORITY  │  All solar → battery, EV blocked
SOC  0%  ─────────────────────────────
```

**Zone 1 — Battery Priority** (SOC < 30%): All solar goes to battery. EV blocked.

**Zone 2 — Surplus Only** (SOC 30-70%): EV gets only pure solar surplus (power that would be exported). Battery is not discharged.

**Zone 3 — Discharge Assist** (SOC 70-90%): Battery supplements solar for EV. The assist **potential** ramps from 50% at SOC 70% to 100% at SOC 90%.

**Zone 4 — Full Assist** (SOC >= 90%): Full battery assist (default 4500W), still only with spare sun past "Spare sun before the battery helps" (`battery_assist_min_surplus`).

**Assist offered (#545 — "max out till self-consumption"):** in the assist band (Zone 3/4, with real surplus past "Spare sun before the battery helps") SEM offers the **full** potential — it raises the offered amps so the inverter discharges the battery **into the car down to the buffer SoC** (the self-consumption reserve floor), emptying a near-full battery into the car rather than leaving it idle. The potential ramp (above) self-tapers the discharge toward the buffer. This supersedes the older #501 cap that only topped the car up to the charger minimum. SEM commands no battery directly — it's pure offered amps; the inverter's self-consumption does the discharge.

**Assist floor**: Battery assist is off-limits below `battery_buffer_soc` (default 70%) — the buffer is the single assist floor and the discharge-into-car stops here. (A separate `battery_assist_floor_soc` knob was redundant — assist potential is already 0 below the buffer — and has been removed.)

### SOC Zone Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `battery_priority_soc` | 30% | Below: all solar to battery, EV blocked |
| `battery_buffer_soc` | 70% | Above: battery can discharge for EV (assist floor) |
| `battery_auto_start_soc` | 90% | Above: start EV without surplus |
| `battery_assist_max_power` | 4500W | Max battery discharge for EV |

---

## EV Charging Target (#215)

SEM calculates remaining EV charging need from a single unified helper (`_calculate_remaining_need()`), called from both `_build_charging_context()` and `_determine_charging_strategy()`:

The target is a **Min/Max range** (#245). `_calculate_remaining_need(bound=...)` resolves
either bound via `_resolve_target()`:
```
floor (Min, bound="min")  = ev_target_soc / daily_ev_target          (the guaranteed target)
ceiling (Max, bound="max") = ev_target_soc_max / daily_ev_target_max  (defaults to full=100; clamped >= Min)

if vehicle_soc is available:
    remaining = max(0, (target - vehicle_soc) / 100 × ev_battery_capacity_kwh)
else:
    remaining = max(0, target - daily_ev_energy)
```

- **Night/grid charging** tops up to the **floor (Min)** — `night_target_kwh = remaining(bound="min")`.
- **Surplus (solar) charging** stops at the **ceiling (Max)** — `soc_limit_active = remaining(bound="max") <= 0.1`.
  Max defaults to full, so by default surplus charges freely to car-full.

The old `ev_limit_surplus` switch (#235) was folded into Max (Max < full == limit on); a
setup-time migration sets Max = the prior target for users who had the switch on. All settings
(`ev_target_soc`, `*_max`, `ev_battery_capacity_kwh`) are per-charger; the multi-charger loop
patches `ChargingContext.soc_limit_active` / `night_target_kwh` per charger before calling
`_execute_ev_control()`.

---

## Battery Charge Scheduler (#6)

Forecast-aware grid-to-battery charging during cheap night hours. **Disabled by default** — enable via config flow.

### Decision Pipeline (rolling horizon)

The first evaluation of the night runs when the planning window opens
(trigger hour, default 21:00); the scheduler then re-evaluates every
`battery_replan_interval_min` (default 30 min) until the window closes
(`battery_planning_window_hours` later, default 06:00), picking up price
updates, forecast refreshes and SOC drift MPC-style.

1. **Forecast resolve** — 3-tier fallback: fresh Solcast → stale (doubled pessimism) → offline (conservative)
2. **Deficit calculation** — `expected_consumption - corrected_forecast × confidence × (1 - pessimism)`
3. **Negative tariff override** — force-charge to max SOC during negative prices regardless of forecast
4. **Threshold check** — skip if deficit < `min_deficit_kwh` (default 2 kWh)
5. **Break-even check** — `(off_peak_rate / efficiency) + (2 × cycle_cost) < peak_rate` — includes battery degradation
6. **Target SOC** — `anchor_soc + (deficit / usable_capacity × 100)`, capped at `max_target_soc`.
   The anchor is the SOC at the **first** evaluation of the night's window (#485):
   re-evaluations recompute the plan against fresh prices/forecasts but never stack
   the deficit on top of charging progress — anchoring on the live SOC would ratchet
   the target toward `max_target_soc` every profitable night.
The pipeline stops there. Steps 7–8 used to be the scheduler's own
time-slotted allocation and its own `find_cheapest_hours` pick; **v2.0
deleted both** (#638).

### Where the window comes from (v2.0)

The scheduler says **WHAT** — the deficit, the break-even verdict, the
anchored target SOC, the charge power. The joint energy planner says
**WHEN**: the battery enters the night ledger as a `battery` demand and the
packer places it against the EV, the deferrable loads and the comfort
bands under one shared peak and one price curve.

```
battery_charge_scheduler   →  WHAT   (deficit, economics, target SOC, power)
energy plan (#638)      →  WHEN   (the battery block, peak-aware, priced)
decide_battery             →  gate   (force-charge only inside the block)
```

Consequences worth knowing:

- `decide_battery` force-charges only while the plan's battery block is
  open, at `min(charge_power_w, block_power_w)`, and stops when it closes.
- An **uncovered** battery (no fresh plan) does **not** force-charge — a
  deliberate fail-closed with a named reason on the card, because
  pre-charging is an optimization, not a guarantee.
- The **negative-price override stays reactive** and bypasses the gate
  entirely (`price_forced`) — a paid-to-charge hour is not a planning
  question.
- The `battery_scheduler_schedule` entity is *derived* from the plan's
  battery blocks and keeps its old dict shape, so nothing downstream
  broke.
- The SCHEDULED verdict is persisted beside the plan (`battery_verdict`),
  so a reboot mid-block resumes instead of waiting for the next planning
  window.
- `find_cheapest_hours` now has exactly one home, `tariff/tariff_provider.py`,
  and an AST ratchet (`tests/test_638_one_selector.py`) fails CI on any new
  caller anywhere in the tree.

A mid-charge re-evaluation that lands on NOT_NEEDED / NOT_PROFITABLE stops the
active forced charge instead of leaving the inverter charging unsupervised.

Full walkthrough: [The joint energy planner](ENERGY_PLANNER.md).

### Re-plan Triggers

- Day-ahead price series updated (`price_series_fingerprint` changed) — fires
  **once per series update** (#485); the next evaluation runs when the planning
  window is open
- SOC deviation > 5% from evaluation time
- EV connects/disconnects

### Inverter Adapters

| Platform | Adapter | Control Method |
|----------|---------|---------------|
| Huawei SUN2000 | `HuaweiChargeAdapter` | `huawei_solar.forcible_charge_soc` service |
| GoodWe | `GoodWeChargeAdapter` | Work mode select + SOC target number |
| Generic | `GenericChargeAdapter` | Force-charge switch + SOC target number |
| Auto | Factory detection | Checks `hass.config.components` |

### Configuration

| Parameter | Default | Description |
|-----------|---------|-------------|
| `battery_charge_scheduler_enabled` | `false` | Feature toggle |
| `battery_capacity_kwh` | 10.0 | Usable battery capacity |
| `battery_max_charge_power_w` | 5000 | Inverter max charge rate |
| `battery_roundtrip_efficiency` | 0.92 | Round-trip efficiency |
| `battery_cycle_cost` | 0.0 | Degradation cost per kWh throughput (0 = check disabled; the config form suggests 0.02 for new setups) |
| `battery_precharge_trigger_hour` | 21 | Planning window opens (first evaluation) |
| `battery_replan_interval_min` | 30 | Rolling re-evaluation cadence inside the window |
| `battery_planning_window_hours` | 9 | Window length (21:00 → 06:00 by default) |
| `battery_prefer_consecutive_window` | `true` | Charge in one contiguous block vs scattered cheapest slots |
| `battery_max_target_soc` | 95% | Never plan above this |
| `battery_min_deficit_kwh` | 2.0 | Minimum deficit to bother charging |
| `battery_pessimism_weight` | 0.3 | Forecast pessimism (0=trust, 1=worst case) |
| `battery_force_charge_negative_price` | `true` | Charge during negative prices |
| `target_peak_limit` | 5.0 kW | House peak limit the night schedule respects (shared with load management, #693) |
| `battery_max_grid_import_w` | 0 | Max grid draw during charging |

### Sensors

| Sensor | Type | Description |
|--------|------|-------------|
| `battery_scheduler_state` | Diagnostic | idle/scheduled/charging/target_reached/not_needed/not_profitable |
| `battery_scheduler_target_soc` | % | Planned target SOC for tonight |
| `battery_scheduler_deficit_kwh` | kWh | Calculated energy deficit |
| `battery_scheduler_reason` | Diagnostic | Human-readable decision explanation |

The `battery_scheduler_state` sensor has a `schedule` attribute containing the full time-slotted plan (serialized via `NightChargeSchedule.as_dict()`).

---

## EV Control Flow

The coordinator owns all EV control (`ev.managed_externally = True`). The EV is never managed by the SurplusController due to unique requirements (session lifecycle, minimum 4140W cliff, charger-specific service calls).

### Modes the user sees, strategies the engine runs (#1381 S9)

The user picks one of four modes and one switch; the pair maps onto exactly
one of six stored strategies (`consts/ev_charge_modes.py`), so the stored
value never changed and every replayed day runs the same strategy:

| Mode | Battery help | Stored strategy |
|---|---|---|
| Sun | off | `solar_only` |
| Sun | on | `solar_plus_battery` |
| Sun + tariff | off | `solar_plus_cheap` |
| Sun + tariff | on | `min_plus_solar` |
| Now (until full) | — | `always_max` |
| Now (until a time or the plan's next block) | — | the plan override `force` (a timed claim, S8) over the stored strategy |
| Off | — | `off` |

Both config writers (the per-charger entity path and `set_option`'s merge)
call `apply_user_mode_write`, which reads the charger's state before the
write. The old names stay valid input. Now and Off remember the switch
(`ev_battery_help`). The select shows the user mode, and its attributes carry
`strategy` (the card's hints speak it), `battery_help` and `now_until`.

### Night Charging
- Starts at 10A when night mode activates (sunset + the user's night start offset, default 30 min; #1318)
- Dynamic peak-managed current each cycle (+-2A ramp, min 8A floor)
- W/A ratio calculated from actual readings (fallback 475 W/A)
- Stall detection with 120s cooldown re-enables charger
- Stops when daily EV target reached (sunrise-based tracking)

### Solar Charging
- Sets current with ramp limiting (+-2A/cycle)
- Hysteresis enable/disable delays (persistence timers)
- Budget from `FlowCalculator.calculate_ev_budget()` + optional battery assist

### Min+PV Mode
- By day: solar only, unless the remaining Min exceeds what tonight's
  window can deliver (#501); only then is the budget floored to
  `ev.min_power_threshold` and the grid backfills
- At night: the grid tops up to Min

### Solar + tariff Mode (`solar_plus_cheap`)
- By day: solar only; a cheap-level hour tops the Min up from the grid
  (#856); an expensive hour pauses every grid top-up
- By day, thin sun (#1411): surplus below the charger's minimum plus the
  grid for the rest, for the Min only, when
  `thin_sun.thin_sun_pays` says the blended price is 10 % below the
  cheapest dark hour before the deadline. `ChargerView.thin_sun` carries
  the live prices, the stamped plan's reference hours (`ThinSunRefs`),
  whether a thin-sun block of the plan is open, and the session's age; the
  planner's `_sun_grid` asks the same functions, and the charger acts only
  inside the plan's block
- At night: the plan's blocks, as every night-capable mode

### Pause States
- Zero current, keep session alive (no stop/start cycling)

### Charger Abstraction

SEM abstracts charger-specific differences through per-integration service profiles:

- **Service profiles** — each supported charger integration has a `service_param_name` (e.g., `current` for KEBA, `charging_current` for Wallbox) and `service_device_id` mapping, so the coordinator can call the correct HA service with the right parameters.
- **Start/stop abstraction** — chargers that require explicit start/stop commands use `start_stop_entity`, `charge_mode_entity`, and `start_service` to manage session lifecycle. Chargers that only need current=0 to pause do not use these.
- **Supported chargers (auto-detected):** KEBA, Easee, Wallbox, go-eCharger (HTTP + MQTT), Zaptec, ChargePoint, Heidelberg, OpenWB 2.x, OCPP-compatible, Ohme, Peblar, V2C Trydan, Alfen Eve, Blue Current, OpenEVSE
- **Manual config:** Any charger exposing power/connected/charging sensors in HA can be configured manually via the integration options.

---

## Charger command owner (#1381)

Every command to a charger goes out through ONE seam,
`ControllableDevice.send` (#855). The owner adds what the seam did not
have: one order of precedence and one record of what SEM changed.

- **Provenance.** Each rewrite of a charger decision names its `source`
  and its precedence `klass` (`coordinator/charger_owner.py`,
  `CommandClass`). The phase guard's yield override keys on the source,
  not on a reason text.
- **One chain.** `charger_owner.resolve` runs decide → plan
  override → stability/yield → phase guard → phase sequencer in that order
  and keeps a trail of which step changed the decision.
- **Ledger.** `send` records every write that reaches hardware with the
  entity's state just before and who asked. The phase guard's stop of a
  charger another party steers is marked *owed*.
- **Undo.** `charger_owner.after_charger_cycle` turns owed writes into a
  record per charger; `fleet_step` hands one charger back per cycle once
  the guard is armed and the phase has room (`guard_hand_back`: back-off
  10/20/40 min, a Repair after 3 failed tries). The record survives a
  restart (EV session state, `guard_stops`).
- **Guard.** `tests/test_charger_writer_inventory.py` counts every call
  site that can command a charger; a new one fails until it goes behind
  the owner or is declared. `tests/test_charger_owner_s13_bypass_lint.py`
  requires every `resolve` step to name an owner `SRC_*` source and a
  `CommandClass`, lets nothing that can strengthen a charge run after the
  safety gate, and keeps relabelling inside the owner. (#1462) The four
  steps that stamp a decision outside the owner (phase guard, peak
  emergency, plan skip, actuate's guard stop) name it with the
  owner's `SRC_*` and `CommandClass`; a bare string or number fails the
  lint. There is one charger pipeline: a single charger runs the fleet loop. The load manager
  refuses any write to an entity or service a charger owns (S7).
- **Phase switch.** Goes through `device.send` (S6), so observer mode,
  the yield gate and the ledger cover it like any other write.
- **Timed claims.** Pause, plan override (Skip / Now), battery boost and
  hand-back records are one read-only view (`charger_owner.timed_claims`,
  in diagnostics); each keeps its own persisted store.
- **Modes.** The user's four modes feed the decision as one stored
  strategy; see *Modes the user sees, strategies the engine runs*.

| Class | Name | Examples | Wins over |
|---|---|---|---|
| 1 | Safety | phase guard stop, peak emergency | all; passes a yield, leaves an undo |
| 2 | Hard limit | peak-slot clamp, max-SOC ceiling, phase-sequencer hold | 3–7 |
| 3 | User | mode Off, pause, Skip tonight, Now (Charge now) | 4–7 |
| 4 | External | another party steers ("SEM yields") | 5–7 |
| 5 | Plan | night At-least, deadline, departure, tariff block | 6, 7 |
| 6 | Sun | surplus charging, battery help | 7 |
| 7 | Maintenance | resume press, phase start / return, heartbeat | — |

## EV Budget Calculation

### One canonical value, six strategies

Since **v1.6.0**, all "how many watts can the EV draw right now" decisions
read from a single canonical `EVBudget` value computed once per coordinator
cycle by `FlowCalculator.calculate_canonical_ev_budget()`.

Before v1.6.0, three separate paths each computed their own budget
independently (`coordinator.py:898` for the published sensors,
`coordinator.py:2589` for the state machine's input,
`ev_control.py:440-452` for the actuator). Under certain conditions they
disagreed — the symptom most users could see was the dashboard reporting
*"Charging active"* while the car drew 0 W (issue #282). v1.6.0 collapses
all three into one source of truth; the disagreement is now impossible by
construction.

### The dataclass

```python
@dataclass
class EVBudget:
    strategy: str           # one of EVBudgetStrategy.*
    solar_surplus: float    # max(0, solar − home − batt_charge)
    battery_redirect: float # forecast/SOC-aware battery-charge diversion
    battery_assist: float   # active battery discharge attributed to EV
    net_w: float            # solar_surplus + redirect + assist (or override)
    current_a: int          # floor(net_w / (voltage × phases)), clamped [0,16]
```

The decomposition exists so the dashboard can publish each component
as its own diagnostic — answering "where did this watt come from"
without re-deriving anything.

`current_a` always uses `math.floor` (not round-to-nearest) — round-
to-nearest could push the actuator 0.5 A over the surplus floor and
silently leak grid into the EV at the boundary. Locked in by the
591956f / `tests/scenarios/2026-05-28_surplus_leak.yaml` regression.

### The six strategies and their formulas

```python
class EVBudgetStrategy:
    IDLE             = "idle"             # 0
    SELF_CONSUMPTION = "self_consumption" # Zone 2: raw_surplus only,
                                          # NO redirect (battery has priority)
    SOLAR_ONLY       = "solar_only"       # Zone 3: raw_surplus + battery_redirect
    BATTERY_ASSIST   = "battery_assist"   # Zone 4: raw_surplus + redirect + assist
    MIN_PV           = "min_pv"           # max(min_power_floor, surplus+redirect)
                                          # — grid backfill accepted
    NOW              = "now"              # override_max_w (charger nameplate)
```

The dispatcher raises `ValueError` on any unknown strategy — silent
fallthrough was exactly the pre-1.6.0 disagreement root, so the
unifier is loud.

### Strategy selection (post-arch Step 7)

`_determine_charging_strategy` / `_canonical_strategy_from_legacy` and
the zone helpers (`_raw_zone`, `_get_zone`, `_debounce_zone`) were
removed in PR #358 (arch Step 7). Every per-charger strategy decision
now flows through `coordinator/decide.py:decide(view)` — a pure
function over a `ChargerView` snapshot. The old code returned
`"solar_only"` for both Zone-3 solar_only AND Zone-2 self_consumption,
distinguished only by substring matching on `charging_strategy_reason`
(brittle, root cause of #282); `decide()` selects strategies directly
from the charger's mode and the fleet state.

### Per-strategy details

**`SELF_CONSUMPTION`** — Zone 2 surplus-only. When `battery_soc ≥
auto_start_soc` (default 90 %), the battery doesn't need its share, so
the formula skips the `batt_charge` subtraction (`Z4-redirect`
sub-mode). Otherwise: `max(0, solar − home − batt_charge)`. No
battery_redirect — the battery keeps the charge it's receiving.

**`SOLAR_ONLY`** — Zone 3. Solar surplus PLUS the forecast-aware
`battery_redirect` from `_calculate_battery_redirect()`. When forecast
remaining exceeds the battery's remaining capacity-to-100 %, the
redirect proportionally diverts battery-charge power to the EV; without
a forecast, falls back to a SOC threshold (redirect-all at
`SOC ≥ 80 %`). The Phase C scenarios pin both branches.

**`BATTERY_ASSIST`** — Zone 4. Surplus + redirect + active battery
discharge. The assist component uses the measured discharge if the
battery is already discharging ≥ 100 W, otherwise estimates a
proportional ramp `(battery_soc − battery_buffer_soc) / (auto_start_soc
− battery_buffer_soc) × battery_assist_max_power_w` scaled to 50–100 %
of max. Below `battery_buffer_soc` (default 70 %) the assist is
zero. **Note**: proportional flow attribution may transiently show a
small `flow_grid_to_ev_power` during the battery's discharge ramp-up
window (LFP BMSes take seconds to ramp). That's the physics of the
proportional split, not SEM commanding grid — see
`KNOWN_LIMITATIONS.md`.

**`MIN_PV`** — User-asked guaranteed minimum. `max(min_power_floor_w,
surplus + redirect)`. Grid backfill is intentional in this mode; the
sentinel test `tests/live/test_solar_only_no_grid.sh` correctly skips
non-`solar_only` strategies because MIN_PV's whole purpose is to allow
grid.

**`NOW`** — User-asked maximum. Bypasses the surplus math entirely
and uses `override_max_w` (typically the charger's nameplate power).
The decomposition fields (`solar_surplus`, `redirect`, `assist`) stay
zero — they're honest about "this isn't from solar."

### How the consumers wire up

```
        ┌──────────────────────────────────────────────────────┐
        │ calculate_canonical_ev_budget(power, strategy, ...)  │
        │   → EVBudget(strategy, surplus, redirect, assist,    │
        │              net_w, current_a)                       │
        └────────────────┬─────────────────────────────────────┘
                         │ cached as self._cycle_ev_budget
                         │
       ┌─────────────────┼─────────────────────────────────────┐
       │                 │                                     │
       ▼                 ▼                                     ▼
   ChargingContext   SEMData publish              _execute_ev_control
   .available_power  .available_power             (single-charger)
   .calculated_      .calculated_current             budget_w =
   current               ↓                              cycle_budget.net_w
       ↓             sensor.sem_available_power
   state_machine     sensor.sem_calculated_       _surplus_controller.
   decision            current                    distribute_ev_budget
                                                  (multi-charger, Phase B.5)
                                                     total_budget =
                                                       cycle_budget.net_w
                                                     → per-charger split
                                                       by priority
```

### The forever sentinel

`tests/live/test_budget_agreement.sh` asserts the canonical relationship
`floor(sensor.sem_available_power / (230 × 3)) == sensor.sem_calculated_current`
on the live system. If a future refactor accidentally re-introduces a
second budget path that publishes a different number, the sentinel
fires. It runs in seconds against any HA instance and is the
operational guarantee that the unification holds.

### `_calculate_battery_redirect` — the forecast-aware diversion

When the home battery is charging and SOC is below the buffer, the
default behaviour is "all surplus to battery first." But if the
forecast says there's enough remaining solar today to fill the
battery anyway, some of that battery-bound power can be redirected
to the EV without slowing the battery's actual fill. The math:

```python
battery_need_kwh = max(0, (100 − battery_soc) / 100 × battery_capacity_kwh)

if forecast_remaining_kwh >= battery_need_kwh:
    ratio = max(0.05, 1 − battery_need_kwh / forecast_remaining_kwh)
    redirect = battery_charge_w × ratio
elif battery_need_kwh <= 0.5:  # battery nearly full
    redirect = battery_charge_w  # redirect all
else:
    redirect = 0  # forecast can't cover; keep battery filling
```

Without a forecast, the SOC threshold fallback gives `redirect =
battery_charge_w` when `SOC ≥ 80 %`, else `0`.

### Legacy methods (deprecated)

`FlowCalculator.calculate_ev_budget()`, `.calculate_available_power()`
and `.calculate_charging_current()` are kept callable in v1.6.0 for
backward compatibility (one fallback site in `ev_control.py` for
partial-init paths), but are no longer the source of truth. Phase D.2
removes them in v1.7.0 after additional soak.

---

## Energy Tracking — Sunrise-Based Meter Day

`EnergyCalculator` uses sunrise-based daily buckets, not midnight. Before sunrise = still "yesterday". This keeps night charging sessions (22:00-06:00) in a single bucket.

---

## Key Defaults

| Constant | Value | Location |
|----------|-------|----------|
| `DEFAULT_DAILY_EV_TARGET` | 10 kWh | `const.py` |
| `DEFAULT_EV_RAMP_RATE_AMPS` | 2 | config |
| `DEFAULT_EV_CHARGING_MODE` | `"auto"` | config |
| `battery_capacity_kwh` | auto-detected from inverter, fallback to config | coordinator |
| Update interval | 10s | coordinator |
| Regulation offset | 50W | surplus controller |
| Peak limit | 6 kW | load management |

---

## Hardware Compatibility Testing

SEM includes a comprehensive hardware compatibility test suite (v1.2.3) that verifies every supported inverter + charger combination works correctly end-to-end.

### Test Structure

The suite runs 110 end-to-end tests, each executing a 10-step verification sequence per hardware combination:

1. **Sensor discovery** — auto-detect inverter and charger entities
2. **Sign convention detection** — verify grid and battery sign auto-detection
3. **Power reading** — read solar, grid, battery, and EV power sensors
4. **Energy integration** — validate energy accumulation from power readings
5. **Flow calculation** — verify power flow distribution (solar-to-home, solar-to-EV, etc.)
6. **Charging control** — test EV charging state machine transitions
7. **Battery zone logic** — validate SOC zone strategy decisions
8. **Surplus distribution** — verify multi-device surplus allocation
9. **Service calls** — confirm charger service calls use correct parameters
10. **Round-trip validation** — end-to-end cycle from sensor read to hardware command

### Tested Combinations (11)

| Inverter | Charger |
|----------|---------|
| Huawei SUN2000 | KEBA P30 |
| Huawei SUN2000 | Wallbox Pulsar |
| Huawei SUN2000 | go-eCharger |
| SolarEdge | KEBA P30 |
| SolarEdge | Easee |
| Fronius | KEBA P30 |
| Fronius | go-eCharger |
| Growatt | Wallbox Pulsar |
| SolaX | go-eCharger |
| DEYE/Sunsynk | Zaptec |
| GoodWe | ChargePoint |

All 11 combinations are run in CI on every pull request and release. If your inverter and charger are in this list, SEM has been automatically verified against that exact pairing.

---

## EV Intelligence

The `EVTaperDetector` (coordinator/ev_taper_detector.py, ~590 lines) provides six capabilities integrated into the coordinator's 10-second update loop via `_update_ev_intelligence()`:

### Data Flow

```
SEMCoordinator._update_ev_intelligence()
  ├── EVTaperDetector.update_power_buffer(ev_power, setpoint)
  ├── EVTaperDetector.detect_taper() → EVTaperData
  ├── EVTaperDetector.update_virtual_soc(energy, vehicle_soc) → float
  ├── ConsumptionPredictor.update() / predict() → float
  ├── EVTaperDetector.should_skip_night_charge(...) → (bool, str)
  └── EVTaperDetector.update_battery_health(session) → float
```

### Key Dataclasses (coordinator/types.py)

```python
@dataclass
class EVTaperData:
    trend: str              # "declining", "stable", "rising", "unknown"
    taper_ratio_pct: float  # Current power / session peak × 100
    slope_w_per_min: float  # Linear regression slope
    minutes_to_full: float  # ETA to completion
    ev_full_detected: bool  # Taper reached 0W

@dataclass
class EVIntelligenceData:
    # Display/diagnostic fields only (#440: skip-decision fields removed)
    taper: EVTaperData
    estimated_soc_pct: float
    last_full_charge: Optional[str]       # ISO timestamp
    energy_since_full_kwh: float
    predicted_daily_ev_kwh: float
    ev_battery_health_pct: float
```

The fields `nights_until_charge`, `charge_needed`, and `charge_skip_reason` were removed in #440. Charge mode (`select.sem_charger_<id>_charge_mode`) is the sole authority on whether to charge — the skip-decision signals are diagnostic only and do not override the user's stated mode.

### Taper Detection

Uses a 20-minute circular power buffer. Linear regression on the buffer detects a declining trend. BMS-initiated reductions are discriminated from SEM setpoint changes via a settling window (samples after a SEM command are excluded). When power reaches 0W during a declining trend, `ev_full_detected` is set.

### Virtual SOC

Tracks cumulative energy since last known full charge. Calibrates from:
1. Taper detection (resets to 100%)
2. Vehicle SOC entity (proportional calibration)
3. Session bootstrapping (initial estimate from first session)

### Skip Logic

```
required_soc = predicted_daily_kwh × temp_correction × 1.3 (safety margin)
available_soc = estimated_soc - daily_decay
solar_credit  = forecast_tomorrow × 0.3
charge_needed = (available_soc - solar_credit) < required_soc
```

Consecutive skip counter enforces a 3-skip safety net.

### State Persistence

EV intelligence state (SOC estimate, last full charge, consumption history, skip counter) is persisted via `SEMStorage.set/get_ev_intelligence_state()` and restored on HA restart.

---

## Multi-Device Aggregation

SEM reads **all** energy sources from the HA Energy Dashboard instead of only the first entry. This is handled in `ha_energy_reader.py` and `coordinator/sensor_reader.py`.

### Energy Dashboard Config Fields

```python
# List fields (new in v1.3.0)
solar_power_list: list[str]              # Multiple inverter power sensors
solar_energy_list: list[str]             # Multiple inverter energy sensors
battery_power_list: list[str]            # Multiple battery power sensors
battery_charge_energy_list: list[str]    # Multiple battery charge sensors
battery_discharge_energy_list: list[str] # Multiple battery discharge sensors
grid_import_energy_list: list[str]       # Multiple grid import tariffs
grid_export_energy_list: list[str]       # Multiple grid export tariffs
grid_power_list: list[str]              # Multiple grid power sensors
```

### Aggregation Logic

- `SensorReader._read_sensors_sum(entity_list)` — sums numeric values from multiple sensors; skips unavailable/unknown
- `SensorReader._read_battery_soc_average()` — averages SOC across multiple battery units
- Primary (single) fields are set from the first source for backward compatibility

### Backward Compatibility

Single-device setups are unaffected. The list fields contain exactly one entry, and the primary field points to the same sensor. No configuration changes needed.

---

## Multi-EV Charger Control

v1.4.0 adds active control of multiple EV chargers via `coordinator._ev_devices: Dict[str, CurrentControlDevice]`.

### Architecture Pattern: PerChargerContext (#589, v1.7.5)

The coordinator iterates chargers in priority order using `PerChargerContext` as a context manager. The snapshot/restore "context swap" was retired in #589 — there is no `saved = {...}` dict and nothing to restore.

Durable per-charger state (stall timer, enable-delay timer, etc.) lives on `PerChargerState` objects stored in `coord._pcc_store[cid]` and held **by reference** on the context's `.state` field. The coordinator's `_ev_*` / `_ev_device` / `_cycle_vehicle_soc` names are **properties** that dispatch on `coord._current_pcc` — so a forgotten write-back (the #284/#315/#318 leak class) is structurally unrepresentable.

```python
for cid, ev_dev in sorted_chargers:
    with PerChargerContext.for_charger(coord, cid, ev_dev, power=power) as pcc:
        if night_lane.open and coord._night_gate_skips(cid, cfg, now):
            continue      # after the #740 pass that keeps it stopped
        view = build_charger_view(coord, cid, ev_dev, pcc, power)
        decision = decide(view)
        await actuate(decision, adapter, view.power, ...)
```

Cycle-scoped state (e.g. `vehicle_soc`) lives on the context object and dies with it — no write-back needed.

### Surplus Distribution

`SurplusController.distribute_ev_budget()` implements priority-based cascade:
1. Sort chargers by priority (lower = higher)
2. Highest-priority charger: `min(budget, max_power)`
3. Remainder cascades if ≥ `min_power_threshold` (4140W 3-phase / 1380W 1-phase)
4. 60s hysteresis between reallocations

### Config Migration

Config entry v2→v3: flat `ev_*` keys wrapped into `ev_chargers` list automatically. The `__init__.py` registration loop creates `CurrentControlDevice` per charger.

Config entry v3→v4 (#255): **per-charger is the source of truth for all EV settings**; the duplicate GLOBAL EV setting entities (`daily_ev_target[_max]`, `ev_target_soc[_max]`, `ev_min_current`, `ev_night_initial_current`, `ev_kwh_per_100km`, `ev_target_type`, `ev_charging_mode`, `ev_phases`, the `night_charging` / `smart_night_charging` switches) were removed. The migration seeds each charger's per-charger value from the matching global so nothing resets. Globals remain only as **read-only summary sensors**. The night-charging gate is now "any charger enabled" (`ev_night_targets.any_mode_charges_at_night`, held for two cycles by `NightModeVote`); a one-time reconciliation forces per-charger night switches OFF if the removed global switch was last OFF (so a globally-disabled user isn't silently re-enabled). A few global-context consumers read the primary charger's values via `SEMCoordinator._mirror_primary_charger_to_global()` (exact for single-charger). `ev_stall_cooldown` stays global (tuning constant).

### Per-Charger State

Each charger has independent:
- `SessionData` (energy, cost, solar share)
- Stall detection timer
- Enable/disable delay timers
- `EVTaperDetector` instance (taper detection, virtual SOC)
- Its own mode, decision and state name. Shared: the night lane (one per fleet, built from the first charger) and the fleet state name `ChargingStateMachine` says for a fleet of several

---

## Other Key Modules

```
tariff/tariff_provider.py       — StaticTariffProvider, DynamicTariffProvider
coordinator/price_view.py       — the one place that decides what a cheap hour is (cheap / dear / one price / unknown); two questions: the hour, and now (#1372)
analytics/pv_performance.py     — PVPerformanceAnalyzer
analytics/energy_assistant.py   — EnergyAssistant (tips, optimization score)
utils/time_manager.py           — TimeManager (sunrise, night mode/end, meter day)
utils/helpers.py                — safe_float, safe_format, convert_power_to_watts
ha_energy_reader.py             — Read HA Energy Dashboard config
load_management.py              — LoadManagementCoordinator (peak tracking)
hardware_detection.py           — Auto-discover inverter/battery/charger
```

### Replay and day tags (#1083)

`analytics/day_tags.py` tags a finished day (sunny / mixed / grey, snow,
car, negative / cheap, gap); `coordinator/day_tag_store.py` writes the
tags nightly behind the `day_tags` soak flag. `tools/replay/` (never
shipped) replays recorded PROD days through a tree's real code and
compares a branch with develop — the proof step for logic changes.
Details and limits: `docs/REPLAY.md`.

### Simulation model (#1083)

`analytics/simulation/` is pure and ships: `hourly_day.HourlyDay` (24
hours of kWh, mean SOC and prices), `battery_sim.simulate_day` (SEM's real
`decide_battery` and night plan, hour by hour), `balance` (SEM's energy
balance and cost rule) and `summary` (per day and day type, always
`modelled: true`). `coordinator/simulation_job.py` feeds it hourly
statistics, one day at a time, behind the `simulation_tab` switch (off by
default). `tools/replay/hourly.py` feeds it the replay corpus; `tools/`
imports `analytics/`, never the reverse. User limits:
`docs/KNOWN_LIMITATIONS.md`.

---

## 2.2 — what the house can use, and one crawler

### Capabilities (#996)

`coordinator/install_modules.py` — the `Module` enum that already carried the
four hardware modules gained five **capabilities**: `DYNAMIC_TARIFF`,
`EXPORT_LIMIT`, `SOLAR_FORECAST`, `PV_SIZE`, `INVESTMENT`. Same three states
(present / absent / unknown), same consumers: `kept_descriptions` skips the
entities, `absent_entity_ids` names the missing ones.

- Tariff, plant size and investment are read from SEM's own options and are
  never unknown.
- Export limit and forecast are **entity-registry facts**: an enabled entity
  of a forecast integration exists, or the export-limit entity exists on the
  inverter's device. A live reading that is unavailable is not a miss, so an
  outage can never remove a control.
- A miss is stored only after six reads over ten minutes while Home
  Assistant is running. A read before that falls back to the stored answer,
  or unknown. The coordinator compares the live answer with what it built
  every cycle and reloads once when a capability appears. A turn to absent
  takes effect at the next setup.

### Charger roles — one crawler (#1032)

`hardware_detection.py` is the one crawler. The roles live in it
(`read_charger_roles`, `_roles_offer`, `_roles_pass`), the words in
`consts/role_lexicon.py`, services with their fields through `_services_of`.
No NEW brand code: a lint test refuses a new `_wire_<brand>` or
`_discover_<brand>`, and the role reader may name no integration. A
shrinking list of older per-brand functions is still being folded into
roles, each on its own branch, proven on the rig first
(`tests/test_hw_wave_no_brand_branches.py`'s `BRAND_PATHS_TODAY`).

| Role | What it reads |
|---|---|
| companion device | a device with no charger role, next to a charger of the same integration, joins it |
| start/stop pair | a start button plus a stop button or switch |
| the car's own charge control | a car's charging-amps number and its charge switch |
| a charger that only reports | wired to the one car with that control; with two cars SEM asks |
| a select read by its options | a stop and a charge option → charge mode; 1 / 3 / auto → phases |
| services by their fields | per-phase current fields → a phase-capable current control |

What the roles find goes where the near-miss offers already go: the setup
wizard and the add-charger step pre-fill from them, from one reader. A field
the roles cannot fill stays empty. Nothing is saved without the user; a
charger that is configured, or already driven through its services, gets no
offer. Brands are test fixtures: `tests/integrations_rig/` replays real
integration output (core test data at the pinned Home Assistant, HACS
integrations vendored at a pinned commit). `docs/hardware_proof.md` is what
the crawler found for every unconfirmed matrix row.

### Session energy from the charger's meter (#1024)

`ev_control._track_session` is the one writer of a session record. The
coordinator calls it once per charger (`_track_charger_sessions`) with that
charger's device and session (#1462).
The total is the charger's session counter, else the rise of its lifetime
counter, else this charger's own measured power. The power flows give only
the split into solar, grid and battery, scaled to that total, and the cost
follows the split. `session_history.py` serves the list (websocket
`solar_energy_management/session_history`) and the CSV (service
`export_session_history`). The record carries `energy_source`.

### PV health (#1022)

`analytics/pv_health.py` is pure. The coordinator feeds it the forecast
ledger's settled days, the sensor reader's dark seconds for the solar input,
and the outdoor temperature when a source exists (`_outdoor_temperature_or_none`;
the 15 °C fallback never claims snow). One colour on `sensor.sem_pv_health`.

### External control (#1079)

`coordinator/external_control.py` is pure logic: `ExternalControlBook`
tracks, per charger or for the battery, whether another party (an
aggregator, a grid operator) currently steers it, from a user-picked
indicator entity. Three modes: `none` (today's behaviour), `yield` (SEM
writes nothing to the device while the indicator is active — it never
stops or starts it, and the device's measured draw still counts in the
home's accounting), `observe` (SEM keeps control; a Repair fires when it
sees a write it did not make). The coordinator calls `update()` once a
cycle and reads `book.yielding(key)` wherever a device's actuator decides
whether to write — every write path, not only the main decide/actuate
pass: a startup restore (`actuate_battery.restore_discharge_limit_on_startup`)
checks it too, found missing in review the same day the feature shipped. Until the indicator has been
read once since the start, a `yield` holds: an indicator whose integration
is still loading is not "nobody steers" (#1479). The first reading decides
at once, and a first "off" needs no hold. After that an unreadable
indicator changes nothing, and a flickering
indicator holds active for `HOLD_S` (300 s) past its last true reading.
In `yield` mode an empty indicator field means "steered all the time"
(#1391). A yielded charger skips the stability layer and gets
`yielded_charger_decision` (IDLE, 0 A, reason code `charger_yielded`), so
the card and the start ladder do not describe an act SEM never makes; the
phase guard can still turn that IDLE into its stop (#1381). Off keeps its
RELEASE. The fleet loop counts the yielded charger's measured draw in the
sun and night budgets of the next charger, and skips its phase-switch tick.

---

## Dashboard and cards

The SEM dashboard has five screens: Now, Plan, Devices, Insights and System.

| Part | Where |
|---|---|
| Template (screens and cards) | `dashboard/sem_next_template.yaml` |
| Generator | `features/dashboard_generator.py`, `DashboardGenerator.generate_dashboard()`, called by the `generate_dashboard` service |
| Card sources | `dashboard/card/src/cards/sem-next-*.js`, `sem-setup-checklist-card.js`, `sem-simulation-card.js`, `sem-retired-card.js` |
| Bundle | `dashboard/card/dist/sem-cards.js`, built by Rollup |

- The generator has one template. Passing `classic` logs a warning and builds the same dashboard.
- The cards are LitElement. After any change in `src/`, run `cd dashboard/card && npm run build`. A deploy only copies files.
- The bundle loads as a Lovelace module on every start. Its URL carries the version, so a restart loads a new bundle.
- A hand-placed card of a removed type shows `sem-retired-card.js`, a short note with a link.
- Guide for users: `docs/DASHBOARD_GUIDE.md`.

## Translation / i18n Architecture

SEM has two language settings. Each one covers different text.

### The Two Language Settings

| Setting | Where configured | Scope | Affects |
|---------|-----------------|-------|---------|
| **System language** | Settings → General → Language | One per HA instance | Config flow, entity names, dashboard screen text |
| **User language** | User profile → Language | Per user | SEM card text |

A household may set the system to German and one user's profile to English. Then the screen titles are German, and the SEM cards are English for that user.

### Layer 1: Server-Side Translation (System Language)

**When:** Dashboard generation (`generate_dashboard` service call)
**Source:** `hass.config.language` (system language)
**File:** `features/dashboard_generator.py` → `_translate_dashboard()`
**Translates:** Plain text in the template: `title`, `subtitle`, `primary`, `secondary`, `name`, `label`, `content`

**How it works:**
1. Loads `dashboard/translations.json` (16 languages)
2. Builds a reverse lookup: English text → translated text
3. Walks the dashboard YAML tree
4. Replaces exact-match English strings in the fields above
5. For Jinja-templated fields (containing `{{ }}` or `{% %}`): translates only the literal text between the Jinja blocks
6. Writes the translated dashboard to Lovelace storage

**What this means for users:**
- Template text is translated **once**, at generation time
- All users see the same language for it (the system language)
- To change it: update the system language, then call `generate_dashboard`

### Layer 2: Runtime Per-User Translation (User Language)

**When:** Every render in the browser
**Source:** `hass.language` (user profile language)
**File:** `dashboard/card/sem-localize.js` → `window.semLocalize(key, lang)`
**Translates:** All SEM card text

**How it works:**
1. `sem-localize.js` is generated from `translations.json`. It holds English inline as the fallback. It loads the viewer's language file, `sem-localize.<lang>.js`, from the same folder.
2. Only the loader is a Lovelace resource. The per-language files are fetched by the loader. Do not register them as resources, or every language loads on every page.
3. Fires `sem-localize-ready` when loaded, and again when a language table arrives, so cards re-render.
4. SEM cards extend `SEMLitBase` (`src/base/sem-lit-base.js`). Its `_t(key)` calls `semLocalize(key, hass.language)`.

**Fallback chain:** user language → English → raw key

**What this means for users:**
- Each user sees SEM card text in their own profile language
- A language change takes effect at once. No regeneration needed.

### Which Layer Shows What

| Text | Layer | Language source |
|------|-------|----------------|
| Screen titles and template labels (Now, Plan, Devices, Insights, System) | 1 | System language |
| Text inside the screen cards, setup check and simulation | 2 | User profile |

### Single Source of Truth

Both layers read the same file: **`dashboard/translations.json`**

```
dashboard/translations.json          ← single source (16 languages)
    │
    ├──→ dashboard_generator.py      reads at generation time (server-side)
    │
    └──→ dashboard/card/sem-localize*.js   generated for the browser (runtime)
```

**Important:** Run `python3 scripts/regenerate_localize.py` after every change to `translations.json`. The generator is `dashboard/card/build_localize.py`. Never edit the generated files.

### Supported Languages

Czech (cs), Danish (da), German (de), English (en), Spanish (es), Finnish (fi), French (fr), Hungarian (hu), Italian (it), Dutch (nl), Norwegian (no), Polish (pl), Portuguese (pt), Romanian (ro), Swedish (sv), Chinese (zh)

### Adding a New Language

1. Add the language code and all keys to `dashboard/translations.json`
2. Create `translations/{lang}.json` with config flow and entity translations (mirror `strings.json` structure)
3. Run `python3 scripts/regenerate_localize.py`
4. Deploy, then call `generate_dashboard`

### Adding a New Translation Key

1. Add the key to **all 16 languages** in `translations.json`
2. Run `python3 scripts/regenerate_localize.py`
3. Use `_t('key_name')` in card JS, or the English text in the template YAML (server-side translation handles the lookup)

## AI assistant tools (#1086)

`llm.py` is a Home Assistant LLM platform: `async_get_tools(hass, llm_context, api_id)` returns SEM's tools for the Assist tool set, so any AI agent allowed to control Home Assistant — and HA's MCP Server — sees them. It wraps the intent handlers in `assist_intents.py` (four explain, four write) and adds two read-only tools: `SemSetupStatus` and `SemDraftIssue` (`issue_draft.py`, a redacted bug-report draft that the user posts). Every tool name starts with `solar_energy_management__`, carries `integration`, a title and annotations, and returns a `ToolResult` (#1389). Write tools exist only while the Voice commands switch is on; `write_intents_enabled()` is the one check, read again at call time.

(#1535) Setup tools. Four read: `SemSetupChecklist` (`setup_status.describe_checklist`, the one place for the checklist's words), `SemReadings` and `SemSensorCandidates` (`setup_assist.py`), `SemEnergySetupCheck` (`energy_setup.py`). Two change: `SemEnergySetupApply` and `SemSetSensor`. All six answer only to an admin, because they name sensors and live watts beyond Assist's exposed-entity list: the tool list offers them to a known user, and each call asks Home Assistant whether that user is an admin (`_SetupTool`). The two that change also need the Voice commands switch (`_closed_gate`). `SemSetSensor` works only in watch-only mode, takes only a sensor SEM's detection proposes for that part (`setup_assist.proposed_sensors`), refuses the grid when it is read as a pair and a sensor another part reads, and writes through the `set_option` action. It answers "Saved" only when SEM runs again with the new pick; otherwise it puts the old pick back the same way. Every name or reason a tool hands to an assistant goes through `setup_status.plain_text` (one line, about 80 characters). Users read [AI_ASSISTANTS.md](AI_ASSISTANTS.md).
