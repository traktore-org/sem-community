# Multi-charger rules for developers

Read this before you change code that runs once per charger. To set up several chargers, see [MULTI_DEVICE_GUIDE.md](MULTI_DEVICE_GUIDE.md).

## The rule

> **Code that runs for one charger reads that charger's values, never the fleet's.**

SEM broke this rule four times between v1.6.0 and v1.6.6. Each time one charger's loop read a total or another charger's value. Now the types, the per-charger context and the tests below prevent it.

| To read | Use | Not |
|---|---|---|
| This charger's draw | `self._this_charger_power(ev, power)`, or `pcc.this_power_w` | `power.ev_power` |
| This charger's settings | `self._charger_config_for(dev)`, or `pcc.charger_cfg` | the first charger's settings |
| This charger's view in a decision | `ChargerView.power` | a fleet total |

`power.ev_power` is a `FleetEvPower`: the draw of all chargers. If you really need the total, say why:

```python
fleet_ev_w = power.ev_power.as_fleet_total("the house balance needs every charger")

# FLEET-READ: the house balance needs every charger
fleet_ev_w = power.ev_power
```

Any other read under `coordinator/` fails `tests/test_fleet_ev_power_reads_global.py`.

## One loop, one charger at a time

`_async_update_data` walks `_ev_devices` in priority order. One charger is a fleet of one; there is no second path for it.

```
for each charger:
    PerChargerContext → build_charger_view → decide → charger_owner.resolve → actuate
```

- `decide(view)` is pure. One `ChargerDecision` per charger per cycle.
- The order is the share. Each charger sees what the chargers before it took: `solar_committed_w`, `peak_committed_w` and `assist_committed_w` on its `FleetContext`. There is no other split of the sun. A load above the charger in the device list reserves its share first.
- The energy split per charger follows the same priority. A charger that runs on sun does not get grid energy booked that another one took.
- The night charge is one answer for the fleet: `NightLane` (`ev_night_targets.py`). It is open while any charger that charges tonight still needs its own *At least* (`night_needs`); no charger is first there. See [ARCHITECTURE.md](ARCHITECTURE.md#chargers).
- While the lane is open, a charger whose mode does not charge at night leaves the loop. `_police_opted_out_charger` keeps it stopped.

Each charger has its own reconciler and adapter. The reconciler compares what SEM wants with what the charger shows and sends the fewest commands. It treats the on/off switch as something it observes, and switches it on again with a growing wait.

## Where per-charger state lives

`coordinator/per_charger_context.py`:

1. **State that lasts:** `PerChargerState`, one per charger, in `coord._pcc_store[cid]`. The context holds it by reference, so there is nothing to write back.
2. **State of this cycle:** fields on `PerChargerContext`, such as `vehicle_soc`, `this_power_w`, `effective_state`, `offered_amps`.

The old names on the coordinator (`self._ev_stalled_since`, `self._cycle_vehicle_soc`, `self._ev_device`) are properties. Inside the loop they give this charger's value, through `coord._current_pcc`. Outside it they give the first charger's.

Session tracking gets everything passed in: `_track_charger_sessions` hands `ev_control._track_session` this charger's device, session and plug, and stores what comes back.

**To add a field:**

1. Does it last over cycles? Add it to `PerChargerState`. If old code reads it as `self._ev_<x>`, add a property like `_ev_stalled_since`.
2. Is it for this cycle only? Add it to `PerChargerContext`, like `vehicle_soc`.
3. Add a test with two chargers and two different values. Neither may show the other's.

Never save and restore values (`saved = {...}`), never assign `coord._ev_*` in `__enter__` or `__exit__`, never add a second dict per charger. `tests/test_589_percharger_astguard.py` fails on all three.

## Is it charging? The status beats the power reading

The reconciler asks `adapter.actual_charging(power)`. For a charger read through a cloud, the power lags by 20 seconds to 10 minutes. A lagging 0 W looks like "stopped" while the car still charges.

So SEM reads the charger's status first. The user sets it as `ev_charging_sensor`. `coordinator/charger_adapters/status_enum.py` maps the status text to a class (`classify_charger_status`), and `GenericAdapter` uses it for `actual_charging` and `enable_state`.

| Class | Meaning |
|---|---|
| `charging` | It charges, also at a lagging 0 W |
| `not_charging` | It does not, also at a lagging high reading |
| `locked` | An app, a schedule or a login holds it. SEM reports it (`REPORT_ENABLE_BLOCKED`) and does not fight it |
| unknown | The power reading decides |

- The whole text must match, in lower case. Several brands have an idle state with "charging" in it, such as go-e's "charging finished, vehicle still connected".
- One text may not be in two classes.
- KEBA uses its power, because its charging sensor lags more. KEBA and Wallbox have adapters of their own for how they stop.

### Per brand

Read from the source of each integration.

| Brand | Integration | Lag | Current control | Stop mechanism | Status entity / key | Notes |
|---|---|---|---|---|---|---|
| KEBA | core `keba` | low | `keba.set_current` (`current`) | `keba.disable` | binary `charging_state` (power-based) | dedicated adapter; 6 A minimum, starts by itself, draws about 110 W when idle (charging counts from 500 W) |
| Wallbox | core `wallbox` | ~90 s cloud | `number.*_max_charging_current` | pause switch `switch.*_charging_enable` | `sensor.*_status` | dedicated adapter (pause switch); set-current-0 ≠ stop |
| Easee | HACS `nordicopen/easee_hass` | ~60 s cloud | `easee.set_charger_dynamic_limit` (`current`, **device_id**) | `easee.action_command` `pause`/`stop` | `sensor.*_status` | **set-current-0 ≠ stop**; smart-charge/auth = locked; power in **kW** |
| Zaptec | HACS `custom-components/zaptec` | 60–600 s cloud | `number.*_charger_max_current` (never the installation's `available_current`, #1141) | `button.*_resume_charging` / `button.*_stop_charging`; SEM presses Resume when the charger is paused | `sensor.*_charger_mode` | takes a command only in some states; power in W |
| go-eCharger | HACS `cathiele/...goecharger` | ~20 s local | `goecharger.set_max_current` (`max_current`, 6–32) | `switch.*_allow_charging` (`alw`) | `sensor.*_car_status` | **set-current-0 ≠ stop** (clamps ≥6 A); power in **kW** |
| Ohme | core `ohme` | ~30 s cloud | **none — no amp control** | `select.*_charge_mode` (`paused`) | `sensor.*_status` | **on/off only, cannot amp-modulate**; force `max_charge`; `pending_approval` lock |
| OCPP | HACS `lbbrhzn/ocpp` | ~60 s local | `number.*_maximum_current` (needs SmartCharging profile) | `switch.*_charge_control` | `sensor.*_status_connector` | optimistic slider; power unit W **or** kW (auto-detect) |
| Alfen | HACS `leeyuentuen/alfen_wallbox` | low local | `alfen.set_current_limit` / `number.*_max_station_current` | `select.*_operation_mode` = In-operative | `sensor.*_status_code_socket_1` | max license-gated (16/40 A); power in W |
| Heidelberg | HACS `Schrolli91/heidelberg_energy_control` (modbus) | low local | `number.*_virtual_current` (6–16 A) | `switch.*_virtual_enable` (writes 0 A) | `sensor.*_charging_state` (letters A–F) | register 261 is lost at a restart; 0 A = pause (allowed) |

**What the user must know:**

- **Easee, Zaptec, go-e:** a current of 0 does **not** stop the charge. SEM needs a stop service, switch or button (`ev_stop_service`, `ev_start_stop_entity`).
- **Ohme:** no current control. SEM can only charge at full power (`max_charge`) or pause, through the charge-mode select. It cannot follow the sun.
- **Heidelberg:** the current register goes back to 0 A when the charger restarts. SEM's keep-alive writes it again.
- **A stop by charge-mode select** (go-e "Don't charge"): a restart can put the select back to its default. SEM sets the stop again while no car draws power, at most six times a day.

## Commands: the owner and the record

Every command goes through `charger_owner.resolve` and `ControllableDevice.send` ([ARCHITECTURE.md](ARCHITECTURE.md#charger-command-owner-1381)). Per charger:

- `send` records each write with what the entity showed before and who asked (`ChargerDecision.source`, `klass`).
- When the phase guard stops a charger that another party steers, SEM owes it back. It gives chargers back one at a time, at least two minutes apart, the higher priority first.
- The hand-back record is written to disk at once and survives a restart. Unplugging ends it.
- A charger another party steers gets no command from SEM, with three exceptions: the phase guard's stop, its hand-back, and setting the failsafe. The failsafe does not steer. It keeps the box's own safety net (`tests/test_1079_external_control.py`).
- With `phase_guard_lower_first` on, the phase guard first **lowers** the current of such a charger and stops it only below its minimum. It never raises it. If the other app sets the current again, SEM does not lower that charger for 30 minutes (`LOWER_FIGHT_HOLD_S`). Off by default.
- A load can never write to a charger's entity or service (`load_write_refusal`).

## Tests

| Test | What it pins |
|---|---|
| `tests/test_fleet_ev_power_reads_global.py`, `tests/test_ev_control_fleet_reads.py` | Every read of the fleet total says why |
| `tests/test_589_percharger_astguard.py` | No save and restore, no host field assigned in a charger loop |
| `tests/test_per_charger_context.py` | The context itself |
| `tests/test_1462_two_charger_sessions.py` | Two real chargers: each session reads its own |
| `tests/test_status_enum_brands.py` | Each brand's status texts |
| `tests/test_548_mode_parity.py`, `tests/test_charger_brand_coverage.py` | Every mode and every way to control a charger |
| `tests/scenarios/2026-05-29_multi_charger_split.yaml` | A recorded home with two chargers |
| `tests/test_step8_invariants.py`, `tests/test_surplus_charging_scenarios.py` | The charger rules over many situations |

## See also

- [ARCHITECTURE.md](ARCHITECTURE.md): the whole design
- [EV_CHARGING_LOGIC.md](EV_CHARGING_LOGIC.md): the charge modes
- [adr/0001-per-charger-context.md](adr/0001-per-charger-context.md) and [adr/0008-fleet-ev-power-newtype.md](adr/0008-fleet-ev-power-newtype.md): why it is built so
