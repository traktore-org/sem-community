# Architecture

How Solar Energy Management (SEM) is built, for developers and contributors.

**SEM decides, Home Assistant measures.** SEM reads what Home Assistant and its integrations already know. It decides when the battery, the car and the other devices use power. Then it asks each device's own integration to do it.

- [What SEM is not](#what-sem-is-not)
- [The three layers](#the-three-layers)
- [The cycle](#the-cycle)
- [Management: what SEM knows](#management-what-sem-knows)
- [Process: what SEM decides](#process-what-sem-decides)
- [Execution: what SEM sends](#execution-what-sem-sends)
- [Coordinator Module Structure](#coordinator-module-structure)
- [Setup help and AI tools](#setup-help-and-ai-tools)
- [Dashboard and translations](#dashboard-and-translations)
- [Checks](#checks)

## What SEM is not

SEM is not a device integration. It works on top of integrations.

| SEM does | SEM does not |
|---|---|
| Read entities from Home Assistant | Talk Modbus, REST or a cloud API to a device |
| Write to `number`, `switch`, `select`, `climate` and `water_heater` entities, or call an integration's action | Ship a device protocol or a vendor library |
| Learn new device *roles* | Ship a driver for a brand |

Example: a heat pump with SG-Ready over Modbus. The heat pump's integration owns the register. The user makes two template switches that write it and picks them in SEM. SEM sees two switches, as it does with two relays.

If a device cannot do something through its integration, the fix belongs in that integration.

**What to ask before you build something:** Does Home Assistant already have it? Then use that. Is it a decision, or a figure a decision needs that Home Assistant lacks? Then it is SEM's.

## The three layers

Every device goes through the same three layers inside SEM, once per cycle.

| Layer | Question | Input | Output |
|---|---|---|---|
| **Management** | What should happen? | Readings, prices, forecast, the user's modes and goals | A frozen *view* per device |
| **Process** | What does SEM decide, and why? | The view and the plan | One *decision* per device, with a reason code |
| **Execution** | What does SEM send? | The decision and what the device shows now | The fewest commands that get there, through the device's integration |

```
Home Assistant (integrations, Energy settings, forecast, prices)
        │ reads
        ▼
MANAGEMENT   PowerReadings, config, NightLane → ChargerView / BatteryView / FleetContext
        │
        ▼
PROCESS      energy plan (WHEN)  →  decide() / decide_battery() / decide_export()
             compute_load_intent() → _desired_intents()
        │ one decision per device
        ▼
EXECUTION    actuate() → reconciler → adapter → ControllableDevice.send()
             actuate_battery() / actuate_export() → battery adapter
             reconcile_load() → device
        │ one service call
        ▼
The device's own integration
```

Rules that hold the layers apart:

- **The deciders are pure.** `decide`, `decide_battery`, `decide_export` and `compute_load_intent` call no service and hold no state. The same view gives the same decision.
- **The plan says when, the live rules say whether, the user says what is allowed.**
- **Only execution writes to a device.** If a change needs both a decision and a device call in the same place, it is in the wrong layer.
- **A command is done when the device does it.** Execution compares what SEM wants with what the device does, not with what its entity shows. A charger must draw the current; a battery that SEM gives back to the house must give power (`put_back_watch.py`).
- **Observer mode ("Watch only" on the screens) cuts at the write.** The first two layers run for real. SEM records the call it would have sent.

[SEM_TRACE.md](SEM_TRACE.md) shows how to read the three layers of a running home. The trace calls the third layer `integration`.

## The cycle

`SEMCoordinator` (`coordinator/coordinator.py`) is a `DataUpdateCoordinator`. The default step is `DEFAULT_UPDATE_INTERVAL` in `consts/core.py`. One cycle, in order:

1. `SensorReader.read_power()` reads the sensors into `PowerReadings`.
2. `FlowCalculator.calculate_power_flows()` splits the power. The energy counters, costs and rates follow.
3. The energy plan is made again if something changed.
4. Charging sessions, battery sessions and the car estimate are updated.
5. The charging context and the night lane are built (`_build_charging_context`, `_read_night_lane`).
6. Each charger, in priority order: view → `decide` → `charger_owner.resolve` → `actuate`.
7. The batteries: `_run_battery_pipeline`.
8. Phase and peak shedding, then the load engine (`SurplusController.update`).
9. The results go into `SEMData`. Checks, notifications and storage follow.

The order in step 6 matters. A charger sees what the chargers before it took from the sun, the peak slot and the battery.

`coordinator.py` holds the cycle. Four mixins hold parts that were moved out: `energy_plan_assembly.py`, `analytics_cycle.py`, `battery_cycle.py` and `charger_cycle.py`. They read each name of the coordinator module as `_c.<name>`. `tests/test_1463_coordinator_split_a.py` keeps it so. `coordinator/coordinator_host.pyi` tells the type checker what the mixins may use.

## Management: what SEM knows

### One value per device, totals from them

`PowerReadings` (`coordinator/types.py`) keeps a dict per kind of device: `ev_power_per_charger`, `inverters`, `batteries`, `solar_power_per_string`. The house totals `fleet_solar_w` and `fleet_battery_w` are worked out from the dicts. `ev_power` is a `FleetEvPower`: a total that may not be read for one charger (see [MULTI_CHARGER.md](MULTI_CHARGER.md)).

`calculate_derived()` works out the house:

```
home = max(0, solar + import + discharge − ev − export − charge)
```

It never reads `unknown`. The one formula is `types.balance_terms()`. The derive step, the grid-sign repair and the health check all use it.

### Direction of a sensor

Inside SEM, grid is + for export and − for import. Battery is + for charging and − for discharging. A sensor may count the other way. SEM finds the direction once per sensor, in `coordinator/sensor_reader.py`.

**What the user declared comes first (#1525).** Home Assistant's Energy settings say which way a power sensor counts. `ha_energy_reader.declared_sign()` maps the answer:

| Declared in Home Assistant | SEM |
|---|---|
| Inverted, two sensors, or per direction | Applies it. It does not learn against it. |
| Standard (the dialog's default) | A first guess. SEM goes on learning. |
| Nothing | Learns from the kWh counters. |

- A sensor that was in use before this rule keeps the direction it had. SEM follows a declaration for a new sensor, or when the user changes it.
- A learned direction, and a flip the user made, belong to one sensor. Another sensor in the same place is learned from the start. A renamed sensor is learned again.
- `grid_sign.py` says which grid rule wins: the `grid_sign_invert` option, a pair of sensors, a meter model with a known direction, then the saved direction. A followed declaration is written as the saved direction. The user's flip goes on top.
- **The counter checks only report.** `sign_audit.py` compares the direction with the kWh counters over hours. A contradiction gives a Repair (`raise_sign_direction`) and turns nothing.
- SEM corrects by itself only a **learned grid** direction, in two cases. The meter moves against the sun strongly and for long (`_accumulate_solar_sign`). Or the house balance stays far below zero for about three minutes (`_check_sign_flip`, one try, taken back if it did not help). A direction the user set, or one SEM follows from the Energy settings, is never turned.

`SIGN_FROM_WORDS` names where a direction comes from. The dashboard, diagnostics and AI tools show it.

### One reader per fact

The plan and the live rules must read the same fact in the same cycle.

| Fact | The one place |
|---|---|
| Solar forecast | `available_forecast()` in `coordinator/coordinator.py`; keeps the last good one for `stale_forecast_hours`, never one from an earlier day |
| Cheap hour | `coordinator/price_view.py` |
| Night charge on or off | `NightLane` in `coordinator/ev_night_targets.py` |
| Keep the battery for a dear hour | `sink_verdicts.keeps_for_dear_hour`, `dear_hold.sun_fits_pack` |
| Save a small battery for the dearest hours | `save_for_dear.SaveForDear.saves` |
| Peak hold | `sink_verdicts.peak_hold_keeps` |
| Spare sun before the battery helps | `charger_types.assist_min_surplus_w(config, role=)` |
| Battery help for the car, by charge level | `flow_calculator.battery_assist_potential_w` |
| May SEM act on this load? | `device_axes.may_actuate` |
| Is this a camera, alarm, siren or lock? | `load_device_discovery.is_security_control` |
| What this home has | `install_modules.py`: present, absent or unknown |

A sensor that cannot be read is not a zero and not "absent". A module is left out only after several reads over minutes have missed it.

### What Home Assistant counts, and what SEM counts

The kWh counters in Home Assistant's Energy settings, and their statistics, are the source of the energy numbers on the screens. The cards read them directly:

- `dashboard/card/src/util/ha-energy.js` reads the Energy settings and the statistics. It works out house use, flows, savings and CO2 hour by hour.
- `dashboard/card/src/util/energy-days.js` keeps each closed day in the browser, so a year does not load again.

SEM counts a figure itself only when a decision needs it, or when only SEM knows it:

| SEM counts | Why |
|---|---|
| The day's kWh: solar, house, grid, battery | The forecast correction, the day tags and the replay need the day as SEM saw it |
| Car kWh per charger, from sun, battery and grid; sessions | The charge target needs it. Only SEM knows why the car charged. |
| Where the energy in the battery came from, and what it cost | Home Assistant does not know it. A car charge from the battery and the savings are priced with it. |
| Export in the month and the year | A feed-in fee can rise with the year's export |
| Savings and payback over the lifetime | Prices from before are not in Home Assistant |

If a screen only shows a number, SEM does not count it. The card reads it from Home Assistant. Sensors that only repeated such numbers are gone. [TROUBLESHOOTING.md](TROUBLESHOOTING.md) lists them.

`going_away.py` holds the list of sensors, features and actions that will go in a later release. It is empty now. An entry there gives the user a Repair one release ahead, with the places that still use it.

### When a day starts

The house's daily counters start at midnight, as in Home Assistant's Energy dashboard. Two days start later, so that one night stays in one day:

- a car's day, at its *Charge by* time ([EV_CHARGING_LOGIC.md](EV_CHARGING_LOGIC.md#daily-energy-counters));
- a load's or heat pump's day, at sunrise.

### Finding chargers

`hardware_detection.py` is the one crawler. It reads what an integration offers and looks for roles: a start and stop pair, a charge-mode select, a phase select, a car's own charge control. The words are in `consts/role_lexicon.py`. `read_charger_roles` may name no integration, and a new function for one brand fails `tests/test_hw_wave_no_brand_branches.py`. Its list of older ones only shrinks.

A charger is stored as a reference to its Home Assistant device, with the roles the user set by hand (`charger_refs.py`). The crawler fills in the rest at each start. It only offers. Nothing is saved without the user.

`tests/integrations_rig/` replays the real output of integrations. [hardware_proof.md](hardware_proof.md) says what the crawler finds there.

## Process: what SEM decides

### The plan

One plan covers the rest of today and the night: `coordinator/energy_planner.py`, built by `energy_plan_assembly.py`. It puts the car, the loads, the comfort runs and the battery's grid charge into hours, under one peak limit and one price curve.

`energy_plan_actuation.py` hands it to the deciders. `plan_gate()` says for one demand: covered or not, in a block now or not, and at what power. A plan older than 24 hours, a plan of another night, or a need that does not fit covers nothing. Then the device's own live rules decide, in the safe direction for that kind of device:

| Demand not covered | SEM does |
|---|---|
| Car | Charges at the current its deadline needs |
| Battery grid charge, battery sale | Does not |
| Load | Uses its own rules for price, reserve and run times |
| Comfort run | Does not |

`tests/test_638_one_selector.py` keeps the choice of cheap hours in one place. [ENERGY_PLANNER.md](ENERGY_PLANNER.md) describes the plan for users.

### Chargers

```
FleetCycleState ─► build_charger_view() ─► ChargerView
                                              │
                                        decide(view)
                                              │
                                        ChargerDecision
                                              │
             charger_owner.resolve: plan override → stability or yield → phase guard → phase switch
                                              │
                                        actuate(...)
```

**Modes and strategies.** The user picks one of four modes and one switch. The pair is stored as one of six strategies (`consts/ev_charge_modes.py`), and each has a `ModeStrategy` class in `decide.py`.

| Mode | Battery help | Stored strategy |
|---|---|---|
| Sun | off | `solar_only` |
| Sun | on | `solar_plus_battery` |
| Sun + tariff | off | `solar_plus_cheap` |
| Sun + tariff | on | `min_plus_solar` |
| Now, until full | any | `always_max` |
| Now, until a time | any | the stored strategy, with a timed override (`force`) over it |
| Off | any | `off` |

Both ways to save a mode call `apply_user_mode_write`. The mode select's attributes carry `strategy`, `battery_help` and `now_until`.

**The night lane (#1530).** `NightLane` answers one question for the whole house, once per cycle: is the night charge on? It is open when it is night, a car is connected, some charger's mode charges at night, and a charger that charges tonight still needs energy for its own *At least* (`night_needs`: its mode charges at night and its plug does not say "no car"). The mode answer must hold for two cycles (`NightModeVote`). With one charger the need is the one the charging context holds.

- While it is open, each charger gets its night target (`build_night_target_map`) and its night plan.
- While it is closed, a charger's target is what is left of its own *At least*. It has no night plan. By day the lane is always closed; *finish by departure* makes its plan then.
- A charger that has its *At least* idles in the open lane. The last one reaching its target closes it (#1553; before, the first charger's target closed it for all).
- The fleet state name follows the lane. Its "waiting for a cheap hour" is still the first charger's plan; each charger's own state says what that charger does.
- `ChargingStateMachine` (`charging_control.py`) only **names** the state for the screens. Nothing decides from that name.

`tests/test_1530_one_deciding_path.py` pins this.

**One second path is left.** While the lane is open, a charger whose mode does not charge at night skips `decide`. `_police_opted_out_charger` (`ev_control.py`) sends it an idle or Off decision, so a box that starts by itself does not charge unseen. For a kWh target both paths ask `at_least_kwh` (`consts/ev_charge_modes.py`, #1539): the charger's own "At least", else the house's default, else 10. They still differ for a Sun charger whose % target was never set.

**After the mode's answer**, `decide` applies, in order:

1. `clamp_to_peak_slot`: the current that still fits this quarter hour's peak limit. The limit is one budget for the house, shared through `peak_committed_w`.
2. The peak emergency stop. It wins over every mode except Off.

**Watts per amp are measured (#846).** `watts_per_amp.py` learns, per charger and phase count, what the car really takes at each current. It learns only while the current is steady, the phase count is sure and SEM commands. A measured value can only lower what SEM thinks a current costs, never raise a limit. `sensor.sem_charging_state` shows the table in `ev_watts_per_amp`. After a restart a charger with no table learns once from SEM's own history (`wpa_replay.py`).

### SOC Zone Strategy

Four zones of battery charge level decide who gets the sun. The numbers are the defaults in `consts/core.py`.

| Zone | Level | Who gets what |
|---|---|---|
| 1 | below `battery_priority_soc` (30 %) | The battery fills first. The car waits. |
| 2 | up to `battery_buffer_soc` (70 %) | The car gets spare sun only. |
| 3 | up to `battery_auto_start_soc` (90 %) | The battery may help the car, from half of `battery_assist_max_power` up to all of it. |
| 4 | above | The battery may help fully. |

In zones 3 and 4 the battery helps only when spare sun reaches `battery_assist_min_surplus` (1200 W). SEM does not tell the battery to discharge for this. It offers the car more current, and the inverter takes the rest from the battery.

`battery_assist_potential_w` is the one curve. Its floor is the higher of the buffer level and tonight's computed floor:

- At the buffer level itself, half the power is offered. At a computed floor above it, nothing is.
- No computed floor means "use the buffer", never "floor 0". A wrong 0 here would drain the battery.

### EV Budget Calculation

`FlowCalculator.calculate_canonical_ev_budget()` works out one `EVBudget` per cycle. It is the figure for the screens: `sensor.sem_available_power` and `sensor.sem_calculated_current`. Each charger's command comes from `decide`, which uses the same helper functions.

| Strategy | Watts |
|---|---|
| `idle` | 0 |
| `self_consumption` | solar − house − battery charge |
| `solar_only` | the same, plus the battery charge that may go to the car (`battery_redirect_w`) |
| `battery_assist` | the same, plus battery help |
| `min_pv` | at least the charger's minimum; the grid fills the rest |
| `now` | the charger's maximum |

Amps are always rounded down, so the car never takes more than the budget, and end at the charger's own maximum.

`battery_redirect_w`: when the sun still to come today can fill the battery anyway, part of the battery's charge power goes to the car. Without a forecast this happens only from 80 %. A charge SEM commanded is never given away.

### Batteries

`decide_battery(view)` gives one `BatteryDecision` per battery: normal, limit discharge, force charge, force discharge, or stop one of the last two.

The battery's grid charge has two owners:

- `battery_charge_scheduler.py` says **what**: how much energy is missing for tomorrow, whether buying it pays, and up to which level. It is off by default.
- The plan says **when**. `decide_battery` charges only inside the plan's battery block, at the block's power.

A negative price skips the plan. With no fresh plan the battery is not charged from the grid. The level to charge to is counted from the first check of the night, so checking again does not add more. Four sensors show the result: `battery_scheduler_state`, `battery_scheduler_target_soc`, `battery_scheduler_deficit_kwh` and `battery_scheduler_reason`. User settings: [OPTIONS_REFERENCE.md](OPTIONS_REFERENCE.md).

The meter's export limit is a decision of its own, because a battery can need a limit in the same cycle: `ExportGuard` keeps the state, `decide_export(fleet)` decides, `actuate_export` writes. One battery adapter that can limit export is chosen (`_export_control_adapter`).

### Loads

Loads are switches, climate devices, water heaters, heat pumps and loads with a watt setpoint. The three layers are three functions in `coordinator/surplus_controller.py`:

| Layer | Function | Decides |
|---|---|---|
| Management | `compute_load_intent()` | For **one** device: on or off, power, source, reason. First matching rule wins. |
| Process | `_desired_intents()` | For **all**: walks the list by priority, books the sun each load takes, sheds for the peak, stops loads from the bottom up when the sun is short. |
| Execution | `reconcile_load()` | The only place that switches a load. Holds minimum on and off times. |

Where a change belongs:

| You add | Put it in |
|---|---|
| A new reason for a load to run or stop | `compute_load_intent()` |
| A new rule across several loads | `_desired_intents()` |
| A new kind of device | `reconcile_load()` and a device class |
| Observer mode for it | Nothing to do |

- A load acts only with a mode the user turned on. No mode means Off.
- A device whose mode ignores the goals the user set says so on its row (#1536).
- The sun to share is `solar − house − battery charge`, less a small export (`DEFAULT_REGULATION_OFFSET`). Prices can make it smaller (`price_damped_pool`), never larger.
- When everything that can be shed covers less than a quarter of the excess, nothing is shed.
- A hot water tank with a comfort band (Keep at) follows the band. Without one it follows the solar target. The Legionella run has its own target and cannot be turned off.

Two writes are outside `reconcile_load` on purpose: the teardown when SEM is removed, and the load manager's peak shed with its restore. Both use the same checks.

## Execution: what SEM sends

### Charger command owner (#1381)

Every command to a charger goes through one chain, `charger_owner.resolve`, and one write, `ControllableDevice.send`.

Each change of a decision names its source (`SRC_*`) and its class. A lower number wins:

| Class | Name | Examples |
|---|---|---|
| 1 | Safety | phase guard stop (goes out even when SEM yields), peak emergency |
| 2 | Hard limit | peak slot, the *Up to* ceiling, a phase switch in progress |
| 3 | User | Off, pause, skip tonight, Now |
| 4 | External | another party steers the charger ("SEM yields") |
| 5 | Plan | *At least*, deadline, departure, cheap hours |
| 6 | Sun | spare sun, battery help |
| 7 | Maintenance | resume press, phase return, keep-alive |

- **Record.** `send` notes each write, who asked, and what the entity showed before.
- **Hand back.** When the phase guard stops a charger that another party steers, SEM owes it back. `guard_hand_back.py` gives it back when the phase has room, one charger at a time. The record survives a restart. After three failed tries there is a Repair.
- **Timed claims.** Pause, skip or Now, battery boost and hand-backs each keep their own store. `charger_owner.timed_claims` shows them together in the diagnostics.

`tests/test_charger_writer_inventory.py` counts every place that can command a charger. `tests/test_charger_owner_s13_bypass_lint.py` checks the chain.

**The reconciler** (`charger_reconciler.py`, one per charger) compares what SEM wants with what the charger shows. It sends the fewest commands that get there, then nothing. It also stops a "stop war" with a box that starts itself again: it stands down for a while and raises a Repair.

**The fence.** `send` refuses a write to a camera, alarm, siren or lock from any device. It refuses a write from a load to anything a charger owns (`publish_charger_owned`, `load_write_refusal`).

### How long a charger command waits (#1530)

Three layers can hold a charger command back. Each guards its own thing:

| Layer | Guards | Applies to |
|---|---|---|
| `charge_stability.filter` | the DECISION against sun flicker: median over 5 cycles, 2 A steps at most every 30 s, start after 60 s of surplus, stop after 180 s of deficit (45 s when the sun is gone, or when a peak pause has no room left in its 15-minute slot) | the sun modes by day; a peak pause in every mode |
| `charger_reconciler.reconcile` | the COMMAND: 4 idle cycles before a stop, a stop said again at most every 60 s, a relay 120 s closed and 300 s open | every mode; the relay times only a charger with an on/off surface |
| `CurrentControlDevice._set_current` | the WRITE: the same value is not written twice inside the keep-alive time | every write; it never holds a new value |

The total from "the decision changes" to "the write leaves", at a 10 s cycle. `tests/test_1530_charger_timing_pin.py` drives all three layers on one clock and fails when a total moves:

| Case | Sun modes | Other modes | A relay adds |
|---|---|---|---|
| Start | 60 s, at the minimum current; after idle cycles the median comes first: 70 s after two, 80 s after three or more (see below) | at once | not before 300 s after SEM opened it (overlaps, not added) |
| Stop | 230 s for a passing cloud (20 s median + 180 s + 30 s); 100 s with the sun gone (20 s + 50 s + 30 s) | 30 s | not before 120 s after SEM closed it (overlaps) |
| Stop, a demand (`DISABLE`, a safety stop) | at once | at once | nothing |
| Step up | first 2 A after 20 s, then 2 A every 30 s | at once | nothing |
| Step down | the same; a peak limit lowers at once | at once | nothing |
| Phase switch | stop at once, the switch on the first cycle with no draw (given up after 180 s), charge commands held 60 s after it; then a start | the same | nothing |

Two phase switches are at least 120 s apart, automatic ones 1800 s, after 300 s (up) or 600 s (down) of steady reason.

**The keep-alive (#392, #1530).** A charger's own timeout ends a command that is not said again. So the same current is written again every `watchdog_refresh_interval_s`. One function decides when: `charger_reconciler.refresh_due`. A write sent as the keep-alive (`Action.refresh`) is never skipped by `_set_current`. A current load with no reconciler uses the same function.

**After a start (#1538, `restart_hold.py`).** A car SEM was already charging is left as it is until SEM can decide.

- It waits for what the decision reads: by day the power sensors and the battery level, in Sun + tariff also the plan and the price; at night the plan.
- The wait is `FORECAST_PLAN_WAIT_S` (600 s) on the wall clock. It is saved with the charger's session, so a second restart does not begin it again. It is free again once SEM, with everything read, decides to charge.
- SEM's own session: its current is written on (the box's own reading, never above SEM's last). A charge SEM did not start is not held.
- It ends at once on Off, a skip, another mode or target, full power, a reached target, no car, or a battery that feeds the car. A peak limit, the phase guard and a yield act as always.
- A saved session without the wait's fields (an older SEM) is not held.

**A start after idle cycles (#1596).** After idle cycles the median still reads "idle": for one cycle after two idle cycles, for two cycles after three or more. In those cycles the filter hands on a wait, not the returning charge decision. Then the 60 s start delay runs and the car starts at the minimum current. Before #1596 the decision went through as it came: a start at once, at the decided current. The timing test names it. Three cases are not a wait:

- A car that draws is not started. It is kept for that cycle at the minimum current (or the floor it showed, never above a limit's cap), so a charge that returns before the stop is written (the fourth idle cycle) keeps the car running. The keep does not make the session this filter's own: the next idle decision passes as idle. Once the median agrees, the current ramps up from the kept one (2 A a step: 16 A again after about 150 s). The same holds for a charge decision in the cycle or two after this filter's own stop, while the car still draws: the car is taken back at the minimum and ramped. By night the plan's current goes out as decided. Before #1596 the car got the decided current at once.
- A car that stopped drawing by itself while SEM's charge command stood was never stopped by SEM. A returning charge decision reaches it after the median alone (20 s), at the minimum current.
- Known: a charge decision in a cycle where a running car reads 0 W is a wait. If SEM's stop was on its way, the next idle cycle with a draw opens the box at once (`test_1596`, "known").

### Why a command changed: one record (#1530)

A command and its reason reach every screen through one call, `decision_log.note_command(device, command, reason code, text)`:

| Where it shows | Written | Read by |
|---|---|---|
| Decision log (200 rows, text cut at 120 characters) | when a command changes | `last_decision` attributes, diagnostics, AI tools, the websocket list, the logbook |
| `would_decisions` in observer mode | every cycle | the Watch only switch, simulations |

No other code writes either of them (`tests/test_1530_one_command_record.py`). The charger's log row is written where the write leaves, in the reconciler.

Other records answer other questions, so they stay apart:

- the cycle trace: what was decided each cycle;
- `withheld_commands` and `yielded_commands`: the exact service call a device did not send;
- `demand_outcome.py`: the kWh a demand asked for and got.

### Two contracts to hardware: which to use

**Chargers**

- `ChargerAdapter` (`coordinator/charger_adapters/base.py`) says **when** to call what: start, stop, park, release, and how to read "is it charging".
- `CurrentControlDevice` (`devices/base.py`) says **how**: which service or entity, the data, the failsafe, the one `send`.
- The reconciler talks to the adapter only. Nothing above the adapter calls the device's writes.
- A brand quirk about order or conditions goes in an adapter. One about the call itself goes in the device.
- A stop has one owner: the adapter decides, the device opens the contact.

**Batteries**

- `BatteryControlAdapter` (`battery_adapters/base.py`) is what the battery side calls: one method per decision. There is one for Huawei, GoodWe and Deye, and a generic one.
- `BatteryChargeAdapter` (`battery_adapters/force_charge.py`) is the older one, kept inside the first as its grid-charge part. Only the first may call it.
- A new way to start or stop a grid charge goes in `force_charge.py`. A discharge limit, an export limit or selling goes in `base.py` and the brand's file.

`actuate_battery` also spaces out writes, because an inverter register must not be written every cycle. It rounds the limit, waits before it raises or lowers it, and keeps the history of what was **sent**. Observer mode runs the same steps on its own copy of that history.

### Remember the old value, put it back (#1530)

These places keep what a device showed before SEM wrote to it. They share four rules: save before the first write, outlive a restart, put back only while the device still shows SEM's value, one value at a time.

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

They stay apart because they must behave differently:

1. **A failed save.** The charge target and the charge record refuse the write. The shed ledger sheds anyway: the fuse comes first.
2. **An old record.** Dropped after 48 h (setpoint), not acted on after 2 days (select), acted on with a warning after 24 h (shed), never old (charge target).
3. **A refused put-back.** Next cycle with no count, 3 tries, a rising wait, a rising wait and a Repair, or never again.
4. **What "still SEM's value" means.** One number, a list of numbers, an option, a switch state, a whole schedule, or nothing to read.

A new one copies the nearest row. `retired_charge_cap.py` puts back a charge limit that the removed charge pacing left on an inverter. It goes when no home needs it any more.

## Coordinator Module Structure

Every production module under `coordinator/`, `features/` and `devices/`, by layer. `tests/test_architecture_doc_lists_modules.py` fails when a module is missing here or a listed file no longer exists.

### The host

The cycle runs here. It wires the layers together.

| Module | Owns |
|---|---|
| `coordinator/coordinator.py` | `SEMCoordinator`: the cycle, its inputs, and the calls into every layer below |
| `coordinator/types.py` | Fleet dataclasses (`PowerReadings`, `SessionData`, `SEMData`) and the one house balance, `balance_terms()` |
| `coordinator/charger_types.py` | Per-device types (`ChargerPower`, `ChargerDecision`, `BatteryDecision`, …) and the battery-help minimum per role, `assist_min_surplus_w(config, role=)` |

### Management: read and derive

Reads Home Assistant and works out numbers. No decision, no write to a device.

| Module | Owns |
|---|---|
| `coordinator/sensor_reader.py` | Reads the sensors into `PowerReadings`; the one place a grid or battery direction is applied, learned and turned |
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
| `coordinator/battery_sensor_check.py` | Which battery sensors and controls SEM depends on, and their state (#1256) |
| `coordinator/battery_mode_watch.py` | Watches the inverter's operating policy; never writes it (#845) |
| `coordinator/battery_diag.py` | What each battery was told and what it did (#983) |
| `coordinator/battery_provenance.py` | Where the energy in the battery came from and what it cost (#770) |
| `coordinator/measured_capacity.py` | What one percent of this battery is worth, measured (#778) |
| `coordinator/home_battery_size.py` | The home battery's saved size in force: SEM's own, else the Energy settings' (#1518) |
| `coordinator/night_backfill.py` | Rebuilds the battery's night history from statistics (#815) |
| `coordinator/sign_audit.py` | Compares a direction with the kWh counters over hours; reports, never turns (#589, #1525) |
| `coordinator/cycle_trace.py` | The layered trace: cross-checks and health alarms |
| `coordinator/health_check.py` | Periodic checks that the numbers add up |
| `coordinator/watts_per_amp.py` | Measured watts per amp: SEM checks the result of its own command (#846) |
| `coordinator/wpa_replay.py` | A cold watts-per-amp learner replays SEM's own history (#846) |
| `coordinator/ev_taper_detector.py` | Taper detection, the car's estimated SOC and battery health |
| `coordinator/level_memory.py` | Is the car's level from before a restart still this plug-in's? (#1509) |
| `coordinator/cop_learner.py` | A heat pump's COP learned from its heat meter (#1081) |
| `coordinator/comfort_drift.py` | How fast a room or tank drifts, so comfort can be planned (#638) |
| `coordinator/drift_store.py` | Drift samples kept across a restart; record only (#1081) |
| `coordinator/demand_outcome.py` | Records what each planned demand really got (#755) |
| `coordinator/demand_learner.py` | Per-demand behaviour learned from that record (#755) |
| `coordinator/demand_review.py` | What the record has to say (#755) |
| `coordinator/self_consumption.py` | Self-consumption, predicted (#755) |

### Process: the plan

Decides when: one plan for the day and the night.

| Module | Owns |
|---|---|
| `coordinator/energy_planner.py` | Puts every need into the hours of the plan; `tariff_slot_price` is its one price rule (#638) |
| `coordinator/energy_plan_assembly.py` | `EnergyPlanAssemblyMixin`: builds the plan each cycle (`_shadow_energy_plan`, its demand signature, the plan tick, tomorrow's preview); moved out of `coordinator.py` (#1463) |
| `coordinator/energy_plan_actuation.py` | Says for one demand whether the plan covers it and whether its block is open (#638) |
| `coordinator/plan_verdict.py` | What the plan says to one device in one cycle |
| `coordinator/plan_override.py` | One-off overrides: Skip, Now (#1085) |
| `coordinator/today_plan.py` | Today's plan as the card shows it (#282) |
| `coordinator/day_ledger.py` | The day as hours of the plan (#638) |
| `coordinator/price_view.py` | One place decides what a cheap hour is (#1372) |
| `coordinator/price_signal.py` | A price level is a comparison of two prices (#994) |
| `coordinator/device_tariff.py` | A device on its own tariff and meter (#812, #1417) |
| `coordinator/price_checks.py` | Two Repairs: a price SEM cannot read, and a typed price that differs from the Energy Dashboard's (#1487) |
| `coordinator/heat_cost.py` | What a kWh of heat costs: price ÷ COP (#1081) |
| `coordinator/heat_cost_view.py` | Heat cost per slot for the Diagnose view (#1081) |
| `coordinator/thin_sun.py` | Thin sun plus grid: one rule for the plan and the live gate (#1411) |
| `coordinator/battery_charge_scheduler.py` | How much the battery charges from the grid and whether it pays, for the night and for cheap day hours; the plan says when (#6, #1362) |
| `coordinator/battery_night.py` | The battery's night, written down (#800) |
| `coordinator/charge_end.py` | Whether a reading is a pack's own end-of-charge level, and how far under it a stopped pack reads (#1166, #1600) |
| `coordinator/refill_estimate.py` | What tomorrow can put back after its own claims (#778) |
| `coordinator/spendable_budget.py` | How much of the battery is surplus tonight (#778) |
| `coordinator/planning_phase.py` | Which of three states the forecast budget is in (#778) |
| `coordinator/forecast_sell.py` | The spend trigger for a sunny tomorrow (#778) |
| `coordinator/arbitrage.py` | Says whether buying to sell would pay; advice only (#638) |
| `coordinator/budget_backtest.py` | Checks past nights against the budget (#778) |
| `coordinator/departure.py` | When a charger's car leaves: one answer (#1023) |
| `coordinator/ev_tariff_planner.py` | Night EV charge: deadline and tariff timing |
| `coordinator/ev_soc_need.py` | How many kWh to reach the car's SOC target (#708) |
| `coordinator/demand_labels.py` | The names a plan demand is shown under (#1053) |

### Process: the decisions

One decision per device per cycle. No write to a device.

| Module | Owns |
|---|---|
| `coordinator/decide.py` | `decide(view) → ChargerDecision`: the charger strategies |
| `coordinator/decide_battery.py` | `decide_battery(view) → BatteryDecision`: the one battery decision |
| `coordinator/decide_export.py` | `decide_export(fleet) → ExportDecision` (#955) |
| `coordinator/build_view.py` | Builds a charger's `ChargerView` from the cycle's data |
| `coordinator/sink_verdicts.py` | Is each place the sun can go (house, battery, car, grid) open, held or closed; `peak_hold_keeps` for plan and live (#921, #970) |
| `coordinator/energy_reclaim.py` | Battery-charge power that can be reclaimed for loads (#576) |
| `coordinator/battery_boost.py` | Battery boost: the house battery into the car for one charge (#1025) |
| `coordinator/charge_pause.py` | A timed pause of a charger (#980) |
| `coordinator/ev_availability.py` | Is this car available to charge? |
| `coordinator/ev_phases.py` | The phase model; pure (#804) |
| `coordinator/peak_guard.py` | The 15-minute peak slot budget (#864) |
| `coordinator/own_step.py` | SEM's own current step until the charger's reading shows it (#1580) |
| `coordinator/export_guard.py` | The export limit at the meter: hysteresis and refusal (#955) |
| `coordinator/dear_hold.py` | Tracks the facts for keeping the battery through a one-price day: cheap rate now, when it ends, the sun before then (#1362) |
| `coordinator/save_for_dear.py` | Tracks from which price a battery too small for every hour until the sun refills it is spent; cheaper hours are saved (#1506) |
| `coordinator/curtailment.py` | What a car may take while the meter is closed to export (#1080) |
| `coordinator/external_control.py` | A device another party steers: SEM yields (#1079) |
| `coordinator/shed_signal.py` | The grid operator's reduce-load signal (#1021) |
| `coordinator/surplus_availability.py` | The surplus signal for user automations (#559) |

### Execution: chargers

See [Charger command owner](#charger-command-owner-1381) and [MULTI_CHARGER.md](MULTI_CHARGER.md).

| Module | Owns |
|---|---|
| `coordinator/charger_owner.py` | The command owner: precedence (`SRC_*`, `CommandClass`), `resolve`, the ledger, timed claims (#1381) |
| `coordinator/per_charger_context.py` | `PerChargerContext`: per-charger state, no swap (#589) |
| `coordinator/ev_control.py` | Per-charger helpers: `_this_charger_power`, `_charger_config_for(dev)`, session tracking `_track_session` |
| `coordinator/charger_cycle.py` | `ChargerCycleMixin`: the charging context, per-charger intelligence and the per-charger session loop `_track_charger_sessions`, moved from `coordinator.py` (#1462, #1463) |
| `coordinator/restart_hold.py` | After a start, a car that already charges is left as it is until SEM can decide (#1538) |
| `coordinator/charge_stability.py` | Hysteresis and smoothing between decide and act (#610) |
| `coordinator/active_phase_guard.py` | The per-phase current guard: stop, or step down first (#1420) |
| `coordinator/dual_phase_guard.py` | Reads the current per phase of grid and inverter |
| `coordinator/guard_hand_back.py` | Hands a charger back after a guard stop or step-down (#1381) |
| `coordinator/ev_phase_sequencer.py` | The phase-switch sequencer and planner (#804) |
| `coordinator/charging_control.py` | The fleet charging state name shown in the UI, said from the charging context and the night lane; gates nothing (#1530) |
| `coordinator/ev_night_targets.py` | The night lane (`NightLane`, the two-cycle vote), each charger's night target, the per-charger night state names |
| `coordinator/actuate.py` | `actuate(decision, adapter, power, reconciler, yielded=)`: hands a decision to the reconciler |
| `coordinator/charger_reconciler.py` | Desired versus observed: the minimum commands to converge (#392) |
| `coordinator/charger_adapters/__init__.py` | Picks the adapter for a charger brand |
| `coordinator/charger_adapters/base.py` | The charger adapter contract: commands to entities, no decisions |
| `coordinator/charger_adapters/generic.py` | Every charger without an adapter of its own, by role |
| `coordinator/charger_adapters/keba.py` | KEBA P30 quirks |
| `coordinator/charger_adapters/wallbox.py` | Wallbox pause/resume switch (#357) |
| `coordinator/charger_adapters/status_enum.py` | Cross-brand charger status classifier (#548) |

### Execution: battery and export

| Module | Owns |
|---|---|
| `coordinator/actuate_battery.py` | Dispatches a `BatteryDecision`; dwell, pack-floor hold and charge calming on the send history; observer mode on its own copy |
| `coordinator/battery_cycle.py` | `BatteryCycleMixin`: the battery cycle around `decide_battery` and `actuate_battery` (pipeline, end of the manual modes, battery sessions), moved from `coordinator.py` (#1463) |
| `coordinator/retired_charge_cap.py` | Puts back a charge-power cap the removed charge pacing left on an inverter. It keeps trying until it is back and raises one Repair after an hour (#1529) |
| `coordinator/battery_shared_limit.py` | One discharge-limit entity, several batteries: one writer, live and in observer mode (#1178) |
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
| `coordinator/put_back_watch.py` | Execution: a setting SEM gave back is followed until the battery gives power again (#1362) |
| `coordinator/battery_adapters/limit_watch.py` | Whether the battery follows the discharge limit SEM wrote (#1544) |

### Loads: all three layers

See [Loads](#loads).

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
| `devices/base.py` | `ControllableDevice`; `send()` is the one way out to a device: observer, yield, ledger, security and the charger fence |
| `devices/heat_pump_controller.py` | Heat pump SG-Ready control |
| `devices/hot_water_controller.py` | Hot water: temperature, Keep at, Legionella |
| `devices/power_setpoint.py` | A load controlled by a watt setpoint (#880) |
| `devices/held_power.py` | The power a load holds, not one reading of it (#1067) |
| `devices/setpoint_memo.py` | A unit's setpoint before SEM moved it, and the way back (#1081) |
| `devices/tank_goal.py` | One goal object for a hot water tank; the screen shows its state (#1369) |
| `devices/temperature.py` | One owner for which temperature a device reads (#1380) |

### Storage, records and the user surface

| Module | Owns |
|---|---|
| `coordinator/storage.py` | Persistent state |
| `coordinator/day_tag_store.py` | Tags each finished day for the replay (#1083) |
| `coordinator/simulation_job.py` | The replay job behind Insights › Replay (#1083) |
| `coordinator/decision_log.py` | Why a device's command changed: `note_command`, the one record (#1084, #1530) |
| `coordinator/reason_codes.py` | Stable reason codes (#1174) |
| `coordinator/notifications.py` | Notifications (charger display, mobile, webhook) |
| `coordinator/repair_issues.py` | HA Repairs |
| `coordinator/old_mode_names.py` | Old charge-mode names in the user's automations (#1381) |
| `coordinator/publish_diag.py` | The System screen's diagnostics summary (#625) |
| `coordinator/retention.py` | Retention for SEM's own short-lived entities (#829) |
| `coordinator/distance_units.py` | Distance units for vehicle range |
| `features/dashboard_generator.py` | Builds the dashboard |

### Setup, records and other modules at the top level

| Module | Owns |
|---|---|
| `__init__.py` | Setup, unload and migration of the entry, and the actions |
| `config_flow.py` | The setup and options pages, and the entry's version |
| `consts/bounds.py` | Range, step and unit of every numeric setting |
| `hardware_detection.py`, `charger_refs.py`, `unit_ids.py` | The crawler, the stored charger references, and ids that are never used twice |
| `ha_energy_reader.py` | Reads Home Assistant's Energy settings, with the declared directions |
| `setup_status.py`, `setup_check.py`, `setup_assist.py`, `energy_setup.py` | Setup help, see below |
| `llm.py`, `assist_intents.py`, `issue_draft.py` | AI tools and voice, see below |
| `entity.py` | The base of every SEM entity: name, id, device |
| `utils/device_info.py` | Groups each entity onto its stable battery, charger, heat pump or inverter device. The Battery device holds what the battery reports and its own settings, from a fixed key list; SEM's battery strategy stays on the SEM device. A configured heat pump unit gets a device with its own name; no heat pump, no device |
| `entity_sweep.py`, `cleanup.py`, `going_away.py`, `utils/device_sweep.py` | Remove rows nothing builds, clean up after SEM is removed, remove devices with no live entities left, and say ahead what will go |
| `persisted_flags.py` | Reads the switches that must survive a restart before the first cycle |
| `diagnostics.py`, `utils/redact.py` | The diagnostics download, without private data |
| `decision_ws.py`, `simulation_ws.py`, `solar_forecast_ws.py`, `session_history.py` | Websocket reads for the cards |
| `tariff/` | Prices: fixed, calendar and dynamic, and what a kWh is worth after fees |
| `analytics/` | Learned house use, PV health and performance, day tags, tips, and the simulation model |

`dashboard_generator.py`, `device_registry.py`, `load_management.py` and `load_device_discovery.py` at the top level only forward to `features/`.

## Setup help and AI tools

SEM helps the user fill Home Assistant's Energy settings instead of keeping its own copy.

- `setup_status.py` is the one reading of how SEM is set up. The dashboard's checklist and the AI tools use it. `describe_checklist` has the words.
- `energy_setup.py` compares SEM's picks with the Energy settings. `async_energy_setup_gaps` lists what is missing. `async_apply_energy_setup` adds the named items after a yes. The `energy_setup` action does both; a user who calls it must be an admin. It never changes or removes an entry, and it offers no guess. A power sensor with no counter gets Home Assistant's own Integral helper.
- `setup_assist.py` gives the readings and the sensor candidates, and saves one pick.

`llm.py` gives these to every AI assistant in Home Assistant, and to its MCP server. [AI_ASSISTANTS.md](AI_ASSISTANTS.md) lists the tools for users. Who may do what:

| Tools | Offered to | Needs the Voice commands switch |
|---|---|---|
| Explain a decision, setup summary, bug report draft | everyone who has Assist | no |
| Setup checklist, readings, sensor candidates, Energy settings check | a signed-in user; each call checks for an admin | no |
| Add to the Energy settings, set one sensor | a signed-in user; each call checks for an admin | yes |
| Charge mode, targets, skip, charge now, peak limit | everyone who has Assist | yes |

- `write_intents_enabled()` is the one check of the switch. It is read again at each call.
- `SemSetSensor` works only in observer mode, and only with a sensor SEM's detection proposes for that part. It saves through the `set_option` action. If SEM does not start with the new sensor, the old one is put back.
- No tool turns a direction around.
- `SemWhyLoad` reads the Devices screen's device map (`get_devices_for_sensor`): each load's decision of this cycle. It decides nothing.
- Every name in an answer goes through `plain_text`, so a device name cannot carry instructions.

## Dashboard and translations

The SEM dashboard has five screens: Now, Plan, Devices, Insights and System.

| Part | Where |
|---|---|
| Template | `dashboard/sem_next_template.yaml` |
| Generator | `features/dashboard_generator.py`, called by the `generate_dashboard` action |
| Screens | `dashboard/card/src/cards/sem-next-*.js` on `dashboard/card/src/base/sem-next-base.js` |
| Energy numbers | `dashboard/card/src/util/ha-energy.js`, `energy-days.js` |
| Bundle | `dashboard/card/dist/sem-cards.js`, built by Rollup |

- After a change in `src/`, run `cd dashboard/card && npm run build` and commit the bundle.
- SEM registers the bundle as a dashboard resource at each start. Its URL carries the version and a hash, so a browser loads a new one.
- A hand-placed card of a removed type shows a short note (`sem-retired-card.js`).
- `dashboard_migration.py` handles the old nine-tab dashboard once: it removes or rewrites an unchanged one and keeps a changed one.
- How it should look: [UI_PATTERNS.md](UI_PATTERNS.md).

**Translations.** `dashboard/translations.json` is the one source of dashboard text, in 16 languages.

| Text | Language | When |
|---|---|---|
| Titles and labels in the template | Home Assistant's system language | when the dashboard is generated (`_translate_dashboard`) |
| Text in the cards | the user's profile language, else English | at each render (`semLocalize`) |

After a change, run `python3 scripts/regenerate_localize.py`. It writes the `sem-localize` files in `dashboard/card/`; never edit those. Entity names, setup pages and Repairs are in `strings.json` and `translations/`.

A new key needs all 16 languages. A new language needs a table in `dashboard/translations.json` and a file in `translations/`.

## Checks

| Check | What it guards |
|---|---|
| `tests/test_step8_invariants.py`, `tests/test_surplus_charging_scenarios.py` | The charger rules over many modes, sun levels and battery levels |
| `tests/test_hardware_compat.py`, `tests/test_split_grid_integration.py` | Inverter and charger brands, from sensor to service call |
| `scripts/check_strict_types.py` | Strict types in every module. No module is excused (`tests/test_1523_strict_types.py`). |
| `quality_scale.yaml` | SEM against Home Assistant's quality list, rule by rule. SEM claims no tier. |
| `tools/replay/` | A branch against `develop` on recorded days ([REPLAY.md](REPLAY.md)) |
| [BUG_CLASSES.md](BUG_CLASSES.md) | The kinds of faults seen so far, and the test that guards each |

How to run them: [CONTRIBUTING.md](../CONTRIBUTING.md). Decisions and their reasons: [adr/](adr/README.md).
