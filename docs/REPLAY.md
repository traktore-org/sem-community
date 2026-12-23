# Replay: test a change on real recorded days

Replay runs a branch's real code on recorded days of a real home and compares it with `develop` on the same days. It is the proof for a change in SEM's logic. What replay cannot see is tested on a live system.

## Run it

```
python3 scripts/sem_replay.py --branch <your worktree> --base <a develop worktree> \
    --corpus <folder with recorded days> --report replay.json
```

| Option | Meaning |
|---|---|
| `--branch` | The tree to test |
| `--base` | The tree to compare with |
| `--since 30` | Days back. The pinned days always run. |
| `--date` | One day; can be given several times |
| `--tags sunny`, `--tags grey,car` | Only days with these tags |
| `--include-gap` | Also days with missing data |
| `--report` | Write the result to a file |

Set `SEM_PY` to a Python that has Home Assistant installed. Exit code 0 is a pass, 1 is refused, 2 means no day matched, so nothing is proven.

A branch that changes `coordinator/`, `analytics/`, `features/` or `devices/` needs a replay before it merges. If you send a pull request without recorded days, the maintainers run it.

## The recorded days

- One file per local day. Days that once showed a bug are kept in `pinned/`.
- The files hold only SEM's own readings, each stored by its role (`solar_power`, `grid_power`, …). Everything else is dropped (`ROLES` in `tools/replay/recorded_day.py`).
- They are a home's data, so they are never in git. The tests use two short pieces of a real day, moved to another date (`tests/fixtures/replay/`).

Each day has tags, from one set of rules (`analytics/day_tags.py`): `sunny`, `mixed` or `grey`, `snow`, `car`, `negative` or `cheap`, `gap`. An install tags its own days after midnight when the Simulation tab or the `day_tags` option is on (`coordinator/day_tag_store.py`).

## What runs

The code of the tree under test runs with the inputs and the clock of the day (`tools/replay/engine.py`):

| Part | Code | How often |
|---|---|---|
| The house use shown | `SEMCoordinator._hold_shown_home` | every 10 s |
| The sun left today, for the plan | `ForecastTracker.update`, `corrected_remaining_kwh` | every 5 min |
| What SEM would command | `decide_battery(view)` and `decide(view)` | every 10 s |
| The hot water tank | `HotWaterController` through `compute_load_intent` | every 10 s |

The recorded days hold readings, not the home's settings. So the commands are worked out for a fixed home (`tools/replay/commands.py`): one battery of 10 kWh and one 3-phase car in `min_plus_solar`, plugged in while it draws more than 100 W. The tank has fixed settings too (`tools/replay/tank.py`). A day with no recorded tank temperature gets a simulated tank; the result says which.

Both trees get the same inputs, so the comparison is fair. It is not what the home did that day.

## Checks

| Check | Kind | Fails when |
|---|---|---|
| `forecast_overshoot` | exact | before noon, the corrected sun left is above what the forecast itself says |
| `home_spike` | relative | the branch shows a one-cycle jump in house use that the base does not |
| `no_writes` | exact | the branch would command the car or the battery differently, a decision raised an error, or the code made a real service call |
| `tank_commands` | exact | the branch would switch the tank differently |
| `tank_sanity` | relative | the tank stays on above its top, or off below its limit, for more than 20 minutes, and the base did not |
| `cost_identity` | modelled | the day priced by the simulation model is more than 0.01 off |

- `exact` and `relative` checks refuse a branch, but not on a day with missing data. `modelled` never does.
- An exact check that also fails on the base is reported as inherited, not blamed on the branch.
- A day on which neither tree would command anything proves nothing. The last line says on how many days commands were really compared.
- When a change is meant to command something else, `no_writes` fails. Read the first differing rows and say in the pull request why each one is right.

## The same model as the dashboard

Insights › Replay and this tool share `analytics/simulation/`. It ships with SEM. `tools/` imports it, never the other way. The dashboard reads 24 hourly rows per day from Home Assistant's statistics. `tools/replay/hourly.py` makes the same rows from a recorded day.

## Limits

- Replay shows what a branch **works out** from real inputs. If it decides differently, the house would have answered differently, and replay does not know how.
- Only the parts in the table above run. The car and the battery run with default settings and no tariff, so a change in tariff code shows no difference. Heat pumps and switched loads do not run.
- The tank check judges decisions, not heat. The Legionella run is left out.
- The forecast correction starts each day with no history, so its long-term factor is 1.
- Sunrise and sunset are the first and last real sun of the day. The files hold no location.

## What still needs a live system

Setup and options pages, entities and their names, restarts, real commands and charger wiring, Repairs, the dashboard and the cards. See [SIMULATION.md](SIMULATION.md) for how to test those without moving hardware.
