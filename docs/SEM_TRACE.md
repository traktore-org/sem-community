# Reading a SEM trace

SEM keeps a trace: per cycle, what each layer did for the chargers (`ev`), the `battery`, the `loads`, each load (`load:<name>`) and the `heat_pump`. It answers "what is SEM doing, and why?" in one look.

## The three layers

| Layer | Answers | Example |
|---|---|---|
| **management** | *What should happen?* The inputs and the user's choices | `soc=100 connected=true night=false` |
| **process** | *What did SEM decide, and why?* | `ok · "min_plus_solar Zone 4 → 16A" · budget_amps=16` |
| **integration** (execution) | *What did it command, and what happened?* | `degraded · commanded 16A · observed 0W · match=false` |

Each layer has a **status**: `ok` (acting), `idle` (not acting, on purpose), `blocked` (cannot act; `detail` says why), `degraded` (acting on old or partial input) or `error`.

The layers are the ones in [ARCHITECTURE.md](ARCHITECTURE.md#the-three-layers).

## How to pull it

Call the `solar_energy_management.diagnose` service with `section: trace`
(Developer Tools → Actions):

```yaml
action: solar_energy_management.diagnose
data:
  section: trace
```

The response's `payload.trace` has:
- **`health`**: `{ok: true}`, or `{ok: false, subsystem, cycles}` when a command and what the device shows have differed for 3 cycles in a row. `binary_sensor.sem_layer_mismatch` shows the same.
- **`mismatch`**: the difference right now, if there is one.
- **`recent`**: the last 30 cycles, newest last.

**From the dashboard:** the **Diagnose** buttons on the System screen give this too. Each one has a short `trace_health`. The one on the **Chargers** group has the full `trace`.

## Reading a mismatch

```
seq 4412  ev
  management  ok        soc=100 connected=true night=false
  process     ok        "min_plus_solar Zone 4 → 16A"   budget_amps=16
  integration degraded  commanded 16A  observed 0W  match=FALSE   ← the fault
```

SEM decided on 16 A and sent it, but the car drew 0 W. So the fault is at the charger or its reading, not in the decision. If the next cycle shows `process: idle`, look at the inputs: the sun or the budget went down.

**`match`** says whether the device did what SEM sent: `true`, `false`, or `null` when there is nothing to check (idle, no car).

| Subsystem | `match` is False when… | `null` (not checked) when… |
|---|---|---|
| **EV** | commanded amps > 0 but the car draws less than 30 % of it. Each charger is checked with its own phases, voltage and draw (#961) | not charging / car unplugged |
| **battery** | `force_charge` but not charging (or `force_discharge` but not discharging) | no explicit command (normal / idle) |
| **heat pump** | boost commanded but the SG-Ready relay didn't reach BOOST/FORCE_ON | not boosting |
| **load** (`load:<name>`) | SEM turned it on but the **relay** is still off | SEM isn't driving it, or it's unobservable |

A load is checked by its switch or mode, not by its power: a heater that has reached its temperature is on at 0 W. A battery needs a cycle or two to start, so one `false` means nothing. Three in a row do.

## Is the input right?

`cross_checks` compares the direction of the grid and battery power with the kWh counters. `agree: false` means SEM may read that sensor the wrong way round. The three layers cannot see this fault: they all work with the same wrong number. A third check looks at sensor pairs, such as import and export: both may not run at once. The checks report and turn nothing. The matching Repair says what to do.

## Several chargers

The `ev` record holds three numbers that are not the same:

| Field | What it is |
|---|---|
| `budget_amps` | How much there was to give, for the whole house. It follows the sun, so it moves. |
| `commanded_amps` | What SEM asked the chargers for, as in `sensor.sem_charger_<id>_commanded_current`. |
| `per_charger_amps` | The same per charger, only with several chargers. `fleet_charger_ids` lists them all, so a missing one shows. |

In observer mode ("Watch only") `commanded_amps` is 0, because SEM sends nothing. `budget_amps` still shows the figure.

## Guarantees

- **Read only.** The trace copies values SEM has already worked out. It cannot change a decision.
- **Not in the database.** It lives in memory and is gone after a restart.

To see why a command *changed*, use the decision log instead: **Decisions today** on the dashboard, the logbook, or the diagnostics.
