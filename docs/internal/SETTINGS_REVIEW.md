# Settings review — tuning settings (internal note)

Internal note, not user documentation. Made on 22.12.2026 from branch `feature/1528-fewer-settings`. It is evidence for a later decision; nothing is changed by this list.

**2.5.0 (#1528):** the 16 rows of group C with "no surface" are gone from the code: SEM uses the default named here. `going_away.REMOVED_SETTINGS` names them. The rows stay as the record.

A tuning setting is a number or flag that changes how SEM decides: a delay, a threshold, a margin, a weight. Settings that name an entity, that say what the home wants (a mode, a target, a price, a time) or that state a hardware size are not in this list.

How to read the columns:

- default: the value the code uses when nothing is stored. Two values are given where two lines disagree.
- where set: `number.py` (number entity), `config_flow.py` (options flow and its step), `dashboard/card/src/util/next-settings.js` (card: settings row), `dashboard/card/src/util/battery-questions.js` (card: battery page).
- read by: the line where the value enters a decision. Line numbers are from the day of this note.

Left out on purpose, handled elsewhere: `initial_current`, `night_start_hour`, `night_end_hour`, `battery_cycle_cost_per_kwh`, `min_solar_power`, `super_charger_power`.

| group | keys |
|---|---|
| C. Nobody can know a better value than the default | 26 |
| B. A preference | 18 |
| A. Hardware differs between homes | 21 |
| Not sure | 3 |
| total | 68 |

## C. Nobody can know a better value than the default

Internal control numbers. A user has no way to find a better one.

| key | default | where set | what it changes | read by (file:line) | why this group |
|---|---|---|---|---|---|
| `battery_forecast_confidence` | 0.8 | no surface (only by hand through the set_option action) | How much of tomorrow's sun forecast the battery night plan trusts. | `coordinator/battery_charge_scheduler.py:831` | a factor on a forecast; no home can measure a better one |
| `battery_min_deficit_kwh` | 2.0 kWh | options flow: battery_scheduler; card: settings row | Smallest grid charge SEM starts (target less the live level, #1575); a started charge goes on to its target. | `coordinator/battery_charge_scheduler.py` `evaluate` | a lower limit against very small charges |
| `battery_pessimism_weight` | 0.3 | options flow: battery_scheduler; card: settings row | How far the night plan leans to a low sun forecast (0 = trust it, 1 = expect half). | `coordinator/battery_charge_scheduler.py:833` | a mix weight; same idea as `forecast_pessimism` and `battery_forecast_confidence` |
| `battery_planning_window_hours` | 9 h (kept between 1 and 24) | no surface (only by hand through the set_option action) | How many hours after its start time the night plan stays open. | `coordinator/battery_charge_scheduler.py:933` | follows from the start hour and the morning |
| `battery_precharge_trigger_minute` | 0 | no surface (only by hand through the set_option action) | The minute of the hour at which the night plan starts. | `coordinator/battery_charge_scheduler.py:922` | the hour is exact enough |
| `battery_replan_interval_min` | 30 min (never under 5) | options flow: battery_scheduler; card: settings row | How often SEM makes the night plan again. | `coordinator/battery_charge_scheduler.py:1010` | an internal timer |
| `battery_replan_on_ev_change` | True | no surface (only by hand through the set_option action) | Make the night plan again when a car is plugged in or out. | `coordinator/battery_charge_scheduler.py:896` | off would only leave an old plan in place |
| `battery_replan_soc_deviation` | 5.0 % | no surface (only by hand through the set_option action) | How far the battery level may be off the plan before SEM plans again. | `coordinator/battery_charge_scheduler.py:885` | an internal tolerance |
| `daily_home_consumption_estimate` | 18.0 kWh | no surface (only by hand through the set_option action) | Guess of the home's use per day. SEM uses it for the home's night draw only until it has measured the home. | `coordinator/ev_control.py:1125` | a first guess that measured data replaces |
| `deye_snapshot_max_age_s` | 300 s | no surface (only by hand through the set_option action) | How old SEM's saved copy of the inverter's own settings may be and still count as fresh. | `coordinator/battery_adapters/deye.py:994` | a safety limit inside one adapter |
| `ev_deep_deficit_grace_sec` | 45 s | no surface (only by hand through the set_option action) | How long a charge may go on when power is far too low, before SEM stops it early. | `coordinator/charge_stability.py:1133` | a short delay against stops on one bad reading |
| `ev_disable_delay_seconds` | 180 s (`consts/core.py:169`). The number entity showed 300 until this branch; it now shows the same 180 (`number.py`, `_get_default_value`) | number entity; card: settings row | How long the sun must be too weak before a running charge stops. | `coordinator/charge_stability.py:1135` | a delay against stop and start in passing clouds |
| `ev_enable_delay_seconds` | 60 s | number entity; card: settings row | How long there must be enough sun before a charge starts. | `coordinator/charge_stability.py:909` | a delay against stop and start in passing clouds |
| `ev_max_reenable_attempts` | 3 | no surface (only by hand through the set_option action) | How often SEM tries again to start a car that takes no power, before it gives up for that session. | `coordinator/ev_control.py:1481` | a retry count |
| `ev_min_block_minutes` | 15 min | no surface (only by hand through the set_option action) | Shortest charge block, and shortest break between blocks, that SEM plans for the car. | `coordinator/energy_plan_assembly.py:968`, `coordinator/thin_sun.py:320` | protects the charger's switch; a user cannot test other values safely |
| `ev_min_change_amps` | 2 A | no surface (only by hand through the set_option action) | Smallest change of the charge current that SEM sends to the charger. | `coordinator/charge_stability.py:1262` | an internal step size |
| `ev_min_change_interval_sec` | 30 s | no surface (only by hand through the set_option action) | Shortest time between two changes of the charge current. | `coordinator/charge_stability.py:1268` | an internal timer |
| `ev_ramp_rate_amps` | 2 A | no surface (only by hand through the set_option action) | Largest step by which the charge current changes at one time. | `coordinator/charge_stability.py:1259` | an internal step size |
| `ev_surplus_smooth_window` | 5 readings | no surface (only by hand through the set_option action) | How many readings SEM takes the middle value of before it sets the charge current. | `coordinator/charge_stability.py:683` | a filter length |
| `export_guard_engage_s` | 120 s | number entity; card: settings row | How long export must stay not worth it before SEM limits the inverter's export. | `coordinator/export_guard.py:221` | a hold time against switching back and forth |
| `export_guard_release_s` | 300 s | number entity; card: settings row | How long export must stay worth it again before SEM lifts that limit. | `coordinator/export_guard.py:269` | a hold time against switching back and forth |
| `forecast_pessimism` | 1.2; 1.0 once SEM has measured how far the forecast can be trusted (`coordinator/spendable_budget.py:180`) | no surface (only by hand through the set_option action) | Extra margin on tonight's need when SEM works out how much battery may be spent now. | `coordinator/spendable_budget.py:187` | SEM already replaces it with a measured value |
| `peak_hysteresis` | 0.2 kW | no surface (only by hand through the set_option action) | Margin under the peak limit that grid draw must reach before SEM gives loads and the car power back. | `features/load_management.py:1410`, `coordinator/decide.py:1726`, `coordinator/ev_control.py:1273` | a hysteresis |
| `phase_guard_recovery_cycles` | 3 | options flow: settings_phase_guard | How many readings in a row must be safe before the phase guard gives the current back. | `coordinator/active_phase_guard.py:236` | a count against switching back and forth |
| `phase_guard_recovery_margin_a` | 2.0 A | options flow: settings_phase_guard | How many amps under its limit a phase must be before a reading counts as safe. | `coordinator/active_phase_guard.py:231` | a hysteresis |
| `update_interval` | 10 s; two lines fall back to 30 (`coordinator/energy_calculator.py:1450` first cycle only, `coordinator/coordinator.py:11804` evening summary) | number entity; options flow: settings_tariff; card: settings row | How often SEM reads its sensors and decides. | `coordinator/coordinator.py:1760` | energy sums and all delays are tuned for 10 s |

## B. A preference

Two reasonable homes would want different values because they want different things.

| key | default | where set | what it changes | read by (file:line) | why this group |
|---|---|---|---|---|---|
| `battery_arbitrage_min_export_price` | 0.20 per kWh | no surface (only by hand through the set_option action) | Lowest export price at which the battery may sell to the grid. | `coordinator/battery_charge_scheduler.py:754` | a price the owner accepts |
| `battery_arbitrage_reserve_soc` | 50 % | no surface (only by hand through the set_option action) | Battery level SEM keeps when it sells to the grid. | `coordinator/battery_charge_scheduler.py:731` | how much battery to keep |
| `battery_assist_min_surplus` | 1200 W; the simulation falls back to 1000 (`analytics/simulation/ev_retime.py:85`) | number entity; options flow: settings; card: battery page | Spare sun needed before the battery may help charge the car (0 = at any time). | `coordinator/decide.py:379` | how freely the battery may go into the car |
| `battery_auto_start_soc` | 90 % | number entity; options flow: settings; card: battery page | Battery level above which the car may charge with battery help even with no spare sun. | `coordinator/decide.py:230` | how much battery to keep |
| `battery_buffer_soc` | 70 % | number entity; options flow: settings; card: battery page | Battery level below which the battery does not help the car. | `coordinator/decide.py:651` | how much battery to keep |
| `battery_max_target_soc` | 95 % | options flow: battery_scheduler; card: settings row | How full a night charge from the grid may fill the battery. | `coordinator/battery_charge_scheduler.py:607` | a full battery, or room left for morning sun |
| `battery_morning_drain_floor_soc` | 50 % | number entity; card: settings row | How low the battery may go when it feeds the car in the morning before leaving. | `coordinator/decide_battery.py:1135` | how much battery to keep |
| `battery_priority_soc` | 30 %; one forecast line falls back to 90 (`coordinator/analytics_cycle.py:145`) | number entity; options flow: settings; card: battery page | Battery level below which all sun goes to the battery and the car waits. | `coordinator/decide.py:230` | how much battery to keep |
| `ev_morning_window_hours` | 2.0 h | number entity; card: settings row | How many hours before leaving the battery may feed the car (only with the morning window on). | `coordinator/sink_verdicts.py:456` | depends on the day's routine |
| `export_value_threshold` | 0.0 per kWh | options flow: settings_tariff; card: settings row | Export value below which SEM tries not to feed the grid. | `tariff/value_layer.py:377` | how small a gain or loss the owner accepts |
| `heat_pump_boost_offset` | 2.0 °C | number entity; options flow: heat_pump, heat_pump_unit; card: settings row | How many degrees warmer the heat pump heats when there is spare sun. | `devices/base.py:5123`, `devices/heat_pump_controller.py:320` | more stored heat or less, a comfort choice |
| `night_latest_end` | 7.0 (07:00) | number entity; card: settings row | Latest time at which the night ends for night charging. | `utils/time_manager.py:221` | depends on the day's routine |
| `night_start_offset_min` | 30 min | number entity; card: settings row | Minutes after sunset at which the night starts. | `utils/time_manager.py:115` | depends on the day's routine |
| `regulation_offset` | 50 W | number entity; card: settings row | Small export SEM aims for, so the home does not buy power by mistake. | `coordinator/surplus_controller.py:2792` | a little export or a little import is for the owner to choose |
| `status_retention_days` | 0 = keep all (`coordinator/coordinator.py:8051`); the purge action uses 3 when called with no day count (`__init__.py:4692`) | card: settings row | How many days of SEM status history to keep. | `coordinator/retention.py:85` | less disk use or more history |
| `surplus_event_threshold` | 1500 W | number entity | Spare sun at which SEM tells the home's own automations that surplus is there. | `coordinator/surplus_availability.py:60` | depends on what the owner's automation switches on |
| `tariff_classification_mode` | "percentile" | options flow: settings_tariff; card: settings row | Whether cheap and expensive hours come from the day's own price range or from the two fixed prices. The card shows it for a dynamic tariff only. | `tariff/tariff_provider.py:1789` | two ways to read the same prices |
| `warning_peak_level` | 4.5 kW | options flow: load_management; card: settings row | Grid draw at which SEM starts to act before the peak limit. A value below the limit is kept and used; a value at or above it is replaced by 0.9 × the limit. | `features/load_management.py:1423`, `features/load_management.py:197` | how early to react |

## A. Hardware differs between homes

The right value depends on the installed hardware or the grid contract.

| key | default | where set | what it changes | read by (file:line) | why this group |
|---|---|---|---|---|---|
| `battery_arbitrage_max_export_w` | the grid export limit `max_export_power`; 0 = no cap | no surface (only by hand through the set_option action) | Most power the battery may sell to the grid. | `coordinator/battery_charge_scheduler.py:791` | set by the grid contract and the inverter |
| `battery_assist_max_power` | 4500 W; the install sets it from the battery's own rating when it finds one (`config_flow.py:678`) | number entity; options flow: settings; card: battery page | Most power the battery may give the car. | `coordinator/flow_calculator.py:418` | depends on what the battery and inverter can give |
| `battery_cycle_cost` | 0.0 when nothing is stored (`_half_cycle_cost` in `coordinator/battery_charge_scheduler.py`); the form and the card show 0.02 | options flow: battery_scheduler; card: settings row | Wear cost per kWh, each way; a grid charge must save more than twice this. | `SchedulerConfig.wear_per_kwh` in `coordinator/battery_charge_scheduler.py` | follows from the battery's price and cycle life |
| `battery_discharge_efficiency` | 0.95 (`coordinator/spendable_budget.py:62`); the audit said 1.0 | no surface (only by hand through the set_option action) | Share of stored energy that comes out of the battery, used for tonight's reserve. | `coordinator/spendable_budget.py:187` | a battery fact; near `battery_roundtrip_efficiency` |
| `battery_precharge_trigger_hour` | 21 | options flow: battery_scheduler; card: settings row | Hour at which SEM starts the night plan for charging the battery from the grid. | `coordinator/battery_charge_scheduler.py:921` | should sit where the tariff's cheap hours begin |
| `battery_roundtrip_efficiency` | 0.92 | options flow: battery_scheduler; card: settings row | Share of grid energy that comes back out of the battery; decides if a grid charge pays. | `coordinator/battery_charge_scheduler.py:580` | a battery fact |
| `cheap_price_threshold` | 0.15 per kWh | number entity; card: settings row | Price under which an hour counts as cheap. Used for price levels only when they are set to fixed prices; the default setting does not read it. | `tariff/tariff_provider.py:1859` | depends on the tariff and the currency |
| `deye_battery_voltage_max_age_s` | 30 s | options flow: deye | How old the battery voltage reading may be before SEM stops trusting it. | `coordinator/battery_adapters/deye.py:668` | depends on how often the inverter reports |
| `deye_readback_attempts` | 3 | no surface (only by hand through the set_option action) | How often SEM reads a written value back before it calls the write failed. | `coordinator/battery_adapters/deye.py:1123` | depends on how slow the link to the inverter is |
| `deye_readback_delay_s` | 2.0 s | no surface (only by hand through the set_option action) | Wait between those reads. | `coordinator/battery_adapters/deye.py:1127` | depends on how slow the link to the inverter is |
| `emergency_peak_level` | 6.0 kW | options flow: load_management; card: settings row | Grid draw at which SEM switches loads off at once. A value above the limit is kept and used; a value at or below it is replaced by 1.2 × the limit. | `features/load_management.py:1413`, `features/load_management.py:199` | the hard limit of the fuse or the contract |
| `ev_charger_efficiency` | 0.92 (the form shows percent) | options flow: ev_charger | Share of the charger's energy that reaches the car battery; used to work out the car's charge level. | `coordinator/ev_taper_detector.py:657` | differs by car and charger |
| `ev_voltage` | 230 V | no surface (only by hand through the set_option action) | Volts per phase, used to turn amps into watts for the car. | `coordinator/decide.py:608` | the grid voltage of the country |
| `expensive_price_threshold` | 0.35 per kWh | number entity; card: settings row | Price above which an hour counts as expensive. Used for price levels only when they are set to fixed prices; the default setting does not read it. | `tariff/tariff_provider.py:1863` | depends on the tariff and the currency |
| `heat_pump_cop` | 3.0 | number entity | Heat out per unit of power in. Used only for the shown cost of heat, and only when no curve is set or learned; it moves no load. | `coordinator/coordinator.py:10432` | a fact of the heat pump |
| `heat_pump_force_on_threshold` | 5000 W | options flow: heat_pump_unit | Power offered to the heat pump above which SEM sends its strongest run signal. | `devices/heat_pump_controller.py:345` | depends on the size of the heat pump |
| `hot_water_legionella_interval_hours` | 168 h used when nothing is stored (`__init__.py:3641`, `coordinator/coordinator.py:15005`); the number entity shows 72 (`number.py:765`) | number entity; card: settings row | Longest time between two hot cycles against legionella. | `devices/hot_water_controller.py:324` | depends on the tank and the local health rule |
| `hot_water_legionella_target` | 65 °C (never under 60) | number entity; card: settings row | Water temperature of that hot cycle. | `devices/hot_water_controller.py:466` | depends on the tank and the local health rule |
| `minimum_solar_power` | 1000 W | number entity; options flow: settings_ev; card: settings row | Solar power under which sun-only charging does not start. | `coordinator/decide.py:579` | depends on the size of the solar system and the charger's lowest power |
| `phase_guard_max_age_s` | 30 s | options flow: settings_phase_guard | How old a phase current reading may be before the phase guard stops trusting it. | `coordinator/dual_phase_guard.py:75` | depends on how often the meter reports |
| `prefer_hardware_energy` | True (the install stores True) | no surface (only by hand through the set_option action) | Use the inverter's and the meter's own energy counters for the daily totals. | `coordinator/energy_calculator.py:1956` | off only helps where a device's counter is wrong |

## Not sure

These keys are read from the settings, but I found no line that uses the value. I searched every `.py` file outside `tests/` and `scripts/` for the field name; the only hits are the field itself and the read. With no reader there is no group to give.

| key | default | where set | read at | hits for the field name in that file |
|---|---|---|---|---|
| `battery_forecast_fallback_soc` | 70.0 | no surface (only by hand through the set_option action) | `coordinator/battery_charge_scheduler.py:288` | 2 |
| `battery_min_soc` | 5.0 | no surface (only by hand through the set_option action) | `coordinator/battery_charge_scheduler.py:268` | 2 |
| `battery_prefer_consecutive_window` | True | options flow: battery_scheduler; card: settings row | `coordinator/battery_charge_scheduler.py:284` | 2 |

Group calls I am less sure of:

- `heat_pump_cop`: no control decision reads it. It only feeds the shown cost of heat (`coordinator/coordinator.py:10424`). The plan uses a curve or the learned values (`coordinator/coordinator.py:1387`) and never this number.
- `cheap_price_threshold`, `expensive_price_threshold`: the price level reads them only in the fixed-price setting (`tariff/tariff_provider.py:1851`). The default is the day's own range, so on most installs they change no level. The day-tag code also reads the cheap one (`coordinator/day_tag_store.py:425`).
- `prefer_hardware_energy`, `status_retention_days`, `surplus_event_threshold`: they change totals, history and an event for the owner's automations. No load is moved by them.
- `warning_peak_level` (B) and `emergency_peak_level` (A): both sit beside the peak limit. They could share one group; I split them because the upper one is where a fuse or a contract ends.
- `battery_precharge_trigger_hour` (A) and `battery_precharge_trigger_minute` (C): one start time in two keys. The hour follows the tariff; the minute has no way to be set and no reason to differ.
- `keba_steady_failsafe` (`__init__.py:3362`, default True, no surface): not in the tables. I read it as a fact about one charger model, not as tuning.

## Found while removing settings, and left as they are

These were candidates for removal or for one name. Each would change what some home gets, so nothing was changed. Line numbers are from the day of this note.

Settings in name only? No:

- `warning_peak_level`, `emergency_peak_level`: a saved value is used as long as it is on the right side of the peak limit. Only a value on the wrong side is replaced by 0.9 × or 1.2 × the limit (`features/load_management.py:174`, `repair_ladder`).

Two defaults for one setting:

- `battery_capacity_kwh`: with a battery in sight the plan uses the saved size, else the detected size, else 15 (`coordinator/coordinator.py:2963`), handed to the scheduler every cycle. The scheduler's own 10 (`coordinator/battery_charge_scheduler.py:262`) stays in force only while SEM sees no battery, and in the battery simulation (`analytics/simulation/battery_sim.py:181`). Making it 15 would change those two cases.

Two names, but the readers do not agree, so a move would change a decision:

| old name / new name | why a move is not exact |
|---|---|
| `solar_power_sensor` / `solar_production_sensor`, `grid_import_power_sensor` / `grid_power_sensor` | The first of each is what the Energy settings gave at install (`ha_energy_reader.py:278`, written by `config_flow.py:1213`). The second is the home's own pick, which the reader treats as an override (`coordinator/sensor_reader.py:974`). Only the manual install page writes both with one value. |
| `ev_power_sensor` / `ev_charging_power_sensor` | Same: the first comes from the Energy settings (`ha_energy_reader.py:282`) and wins over the charger's own sensor (`coordinator/sensor_reader.py:969`). |
| `battery_max_charge_power` / `battery_max_charge_power_w` | The battery adapters read only the first, which has no field, and fall back to 5000 (`coordinator/battery_adapters/generic.py:447`). A home that set the second to another number would get a new limit in the adapter. |
| `battery_soc_entity` / `battery_soc_sensor` | The force-charge adapters read only the first (`coordinator/battery_adapters/force_charge.py:658`); the sensor reader reads only the second. Two wirings, not one. |
| `super_charger_power` / `battery_assist_max_power` | The load side never read the old name (`coordinator/surplus_controller.py:685`). A home with only the old name would get a new cap for its loads. |
| `max_charging_current` / `ev_max_current` | The device limit reads both (`devices/base.py:147`); the charging decision reads only the new one with 32 as default (`coordinator/decide.py:878`). A home with only the old name would get a new planned maximum. |
| `ev_target_mode` / `ev_target_type` | Per charger all readers agree. For the whole install one reader takes the old name (`coordinator/coordinator.py:11895`) and one does not (`coordinator/ev_night_targets.py:32`). |
| `ev_plug_sensor` / `ev_connected_sensor` | The sensor reader takes both (`coordinator/sensor_reader.py:982`); the check for "is there a charger" takes only the new one (`__init__.py:575`). |
| `ev_charging_mode` | Removed from saved entries by migration v7. What is left is migration code and an unused branch in `select.py:434`. |

Read, default off, no field (a later decision): `temperature_load_forecast`, `intraday_forecast`, `co2_live_intensity`, `day_tags`.

Named only by old migration steps, nothing to remove: `ev_limit_surplus`, `ev_load_priority`, `ev_shed_priority`.
