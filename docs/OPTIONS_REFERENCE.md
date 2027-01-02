# Settings in the Configure dialog

Every field of **Settings > Devices & services > Solar Energy Management >
Configure**, page by page. One line each.

- Most settings also have a row on the SEM dashboard (**Devices** and
  **System**). That is the easier place. See the [User Guide](USER_GUIDE.md#settings).
- The first column is the setting's name in SEM. The action
  `solar_energy_management.set_option` takes the same name.
- A field that is on several pages is listed once, on its first page.
- A field that holds one option of a select shows that select's own options as a
  list: the battery's Strategy values, the charger's mode and phase values, the
  SG-Ready contact values and the Deye work-mode names. A saved value the select
  no longer has stays and reads "not an option of this entity". With no list yet,
  type the value. On a Configure page the list shows once the select is saved.
- Some pages show only when they apply to your home.
- A few settings are not in this dialog. Set them on the dashboard: watch
  only, the hot water temperatures, and the two sensors of a grid meter
  that has one for import and one for export.

## EV charger (first charger)

| Setting | Name in the dialog | What it is |
|---|---|---|
| `ev_connected_sensor` | EV Connected Status | The sensor that says a car is plugged in. |
| `ev_charging_sensor` | EV Charging Status | The sensor that says the car is charging. |
| `ev_charging_power_sensor` | EV Charging Power | The charger's power in watts. |
| `ev_charger_service` | EV Charger Set-Current Service | The Home Assistant action that sets the charging current. Empty for a charger with a number entity. |
| `ev_charger_service_entity_id` | EV Charger Service Target Entity | The entity that action is sent to. |
| `ev_total_energy_sensor` | EV Total Energy Counter | The charger's lifetime kWh counter. |
| `vehicle_soc_entity` | Vehicle Battery SOC sensor | The car's own charge level in percent. |
| `ev_battery_capacity_kwh` | EV battery capacity (kWh) | The size of the car's battery. SEM uses it to estimate the level and the time to charge. |
| `ev_charger_efficiency` | Charger efficiency (%) | The share of the metered energy that reaches the car's battery. |
| `ev_target_soc` | Consider full at (%) | From this level SEM treats the car as full. |
| `daily_ev_target_max` | Never charge past (kWh) | Solar charging stops at this many kWh a day. |
| `ev_target_soc_max` | Never charge past (%) | Solar charging stops at this car level. |
| `vehicle_range_entity` | Vehicle range sensor | The car's range sensor. Without it SEM estimates the range. |
| `ev_kwh_per_100km` | Vehicle consumption (kWh/100km) | Used for the range estimate. |

## EV chargers: add, edit, remove

| Setting | Name in the dialog | What it is |
|---|---|---|
| `action` | Action | What to do next: go on, add, edit or remove. The heat pump list has the same field. |
| `charger_name` | Charger Name | The name shown on the dashboard. |
| `ev_current_control_entity` | Current Control Entity | The number entity that sets the charging current in amps. |
| `ev_start_stop_entity` | Start/Stop Entity | A switch or button that starts and stops charging, for a charger that does not stop at 0 A. |
| `ev_current_sensor` | Offered Current Sensor | The current the charger offers, in amps. SEM checks its commands against it. |
| `ev_charge_mode_entity` | Charge Mode Select | A select SEM sets to start and stop a charger that needs a mode change. |
| `ev_charge_mode_start` | Charge Mode — Start Value | The option of that select that starts charging. |
| `ev_charge_mode_stop` | Charge Mode — Stop Value | The option of that select that stops charging. |
| `ev_surplus_priority` | Surplus Priority | The order between several chargers. 1 is served first. |
| `ev_battery_may_assist` | Battery may assist this charger | On: the house battery may help charge this car. |
| `daily_ev_target` | Guarantee at least (kWh) | SEM charges from the grid at night so the car has at least this much by morning. |
| `departure_calendar_entity` | Departure calendar | A calendar whose next event gives the time the car leaves. |
| `ev_min_current` | Minimum charge current (A) | Below this current SEM pauses the charge. |
| `vehicle_min_current` | Vehicle minimum current (A) | The lowest current this car accepts. The higher of this and the charger's minimum counts. |
| `ev_phase_switch_entity` | Phase Switch Entity | The entity that switches the charger between 1 and 3 phases. |
| `ev_phase_switch_value_1p` | Phase Switch: 1-phase value | What SEM writes to it for 1 phase. |
| `ev_phase_switch_value_3p` | Phase Switch: 3-phase value | What SEM writes to it for 3 phases. |
| `ev_phase_switching_enabled` | Phase switching | On: SEM may switch between 1 and 3 phases. Off by default. |
| `finish_by_departure` | Finish by departure | On: SEM keeps charging after the night until the Charge by time. Off by default. |
| `charger_to_remove` | Charger to remove | The charger to take out of SEM. |

## Battery and levels

| Setting | Name in the dialog | What it is |
|---|---|---|
| `update_interval` | Update interval (seconds) | How often SEM reads the sensors and acts. 10 to 60 seconds. |
| `battery_priority_soc` | Below this the battery fills first (%) | Under this level all solar power goes to the battery and the car waits. |
| `battery_buffer_soc` | From this the battery may help the car (%) | Above this level the battery may help when the sun is short. |
| `battery_auto_start_soc` | From this the battery may help the car fully (%) | Above this level the battery may give the car its full help. |
| `battery_assist_max_power` | Battery assist maximum power (W) | The most power the battery gives to the car. |
| `battery_assist_min_surplus` | Battery assist minimum solar surplus (W) | The spare solar power needed before the battery helps the car. |
| `battery_capacity_kwh` | Home battery capacity (kWh) | The size of the house battery. Left at 15, SEM uses the size from Home Assistant's Energy settings. A real 15 kWh battery: set 15 there too. |
| `battery_discharge_protection_enabled` | Enable battery discharge protection at night | On: at night the battery feeds the house, not the car. |
| `battery_max_discharge_power` | Maximum battery discharge power (W) | The limit that protection sets. |
| `demand_charge_rate` | Demand charge rate | What you pay per kW of your monthly peak. 0 if your contract has none. |
| `battery_discharge_control_entity` | Battery discharge control entity | The number entity that limits the inverter's discharge power. |
| `grid_sign_invert` | Invert grid power sign | On only if your meter shows import as a positive number. |
| `battery_operating_mode_entity` | Battery operating-mode entity (watched) | The inverter's mode selector. SEM only reads it and warns when the mode does not fit. |
| `battery_charge_end_soc_entity` | Battery end-of-charge level | The level where the inverter itself stops charging. SEM only reads it. |
| `battery_discharge_end_soc_entity` | Battery end-of-discharge level | The level where the inverter itself stops discharging. SEM only reads it. |

With several batteries, the page **Battery — discharge limit** asks
`battery_discharge_control_entity` and `battery_charge_end_soc_entity` again
for each battery.

## EV charging and solar

| Setting | Name in the dialog | What it is |
|---|---|---|
| `minimum_solar_power` | Minimum solar power to start EV charging (W) | The spare solar power needed before solar charging starts. |
| `export_limit_entity` | Export-limit entity | Your inverter's export limit, a number entity. The export guard writes it. |

## Phase guard

| Setting | Name in the dialog | What it is |
|---|---|---|
| `phase_guard_topology` | Supply topology | Grid only, or grid plus a hybrid inverter that also feeds the house. |
| `phase_guard_phase_count` | Number of phases | 1 or 3. |
| `phase_guard_enforcement_enabled` | Stop EV charging when phase limits are exceeded | On: a phase over its limit, or an old reading, stops all chargers SEM runs. |
| `phase_guard_notifications_enabled` | Send phase-guard alerts | On: SEM tells you when the guard stops charging. |
| `phase_guard_recovery_margin_a` | Safety margin below each phase limit | Charging stays stopped until every phase is this many amps under its limit. |
| `phase_guard_recovery_cycles` | Safe readings before charging resumes | How many good readings in a row are needed before charging may start again. |
| `phase_guard_grid_limit_a` | Main-fuse limit per phase | The most current allowed on each grid phase. |
| `phase_guard_inverter_limit_a` | Inverter Load/EPS limit per phase | The most current allowed on each phase of the inverter's backup output. |
| `phase_guard_max_age_s` | Maximum sensor age | An older reading counts as unsafe. |
| `phase_guard_grid_l1_current_entity` | Direct Grid L1 RMS current | The grid current of phase L1 in amps. |
| `phase_guard_grid_l2_current_entity` | Direct Grid L2 RMS current | The grid current of phase L2 in amps. |
| `phase_guard_grid_l3_current_entity` | Direct Grid L3 RMS current | The grid current of phase L3 in amps. |
| `phase_guard_grid_l1_power_entity` | Grid L1 power sensor | The grid power of phase L1 in watts, used when there is no current sensor. |
| `phase_guard_grid_l2_power_entity` | Grid L2 power sensor | The grid power of phase L2 in watts. |
| `phase_guard_grid_l3_power_entity` | Grid L3 power sensor | The grid power of phase L3 in watts. |
| `phase_guard_grid_l1_voltage_entity` | Grid L1 voltage sensor | The voltage of phase L1. |
| `phase_guard_grid_l2_voltage_entity` | Grid L2 voltage sensor | The voltage of phase L2. |
| `phase_guard_grid_l3_voltage_entity` | Grid L3 voltage sensor | The voltage of phase L3. |
| `phase_guard_inverter_l1_current_entity` | Inverter Load/EPS L1 RMS current | The current of phase L1 on the inverter's backup output. |
| `phase_guard_inverter_l2_current_entity` | Inverter Load/EPS L2 RMS current | The current of phase L2 on the inverter's backup output. |
| `phase_guard_inverter_l3_current_entity` | Inverter Load/EPS L3 RMS current | The current of phase L3 on the inverter's backup output. |

## Tariff and advanced

| Setting | Name in the dialog | What it is |
|---|---|---|
| `tariff_mode` | Tariff mode | Static (fixed prices), Dynamic (a price sensor) or Calendar (a schedule). |
| `tariff_schedule_entity` | Peak-time schedule (Calendar mode) | A Schedule helper. Its blocks are the day-price hours. |
| `dynamic_tariff_entity` | Buy price sensor | The sensor with the price you pay now. Found by SEM if left empty. |
| `dynamic_forecast_entity` | Buy price forecast sensor | The sensor with the buy prices of the next hours. Not the solar forecast. |
| `dynamic_feedin_entity` | Sell price sensor | The sensor with the price you are paid now. |
| `electricity_import_rate` | Buy price | The price you pay for a kWh. In Calendar mode, the peak price. |
| `electricity_off_peak_rate` | Off-peak buy price | Your night price. The same as the buy price if you have one price. |
| `electricity_export_rate` | Sell price | What you are paid for a kWh you send to the grid. |
| `grid_import_surcharge` | Grid fee per kWh bought | A fee added to every kWh you buy. |
| `tariff_classification_mode` | Price classification mode | How SEM calls an hour cheap: against today's prices, or against fixed limits. |
| `solar_forecast_source` | Solar forecast source | Which forecast SEM reads. Auto picks one. |
| `grid_co2_entity` | Grid CO₂ intensity sensor | A sensor in g or kg CO₂ per kWh. Pick one only if SEM found the wrong one. |
| `outdoor_temperature_entity` | Outdoor temperature | An outdoor thermometer. Pick one only if SEM chose the wrong one. |
| `tariff_value_preset` | Taxes and fees preset | Fills the tax and fee fields for a country. |
| `import_price_basis` | What the buy price includes | All-in, spot with VAT, or spot without. It decides what SEM adds. |
| `import_markup` | Markup per kWh bought | What your supplier adds per kWh, without VAT. |
| `import_energy_tax` | Energy tax per kWh bought | The energy tax per kWh, without VAT. |
| `import_vat_percent` | VAT on the buy price | VAT on a bought kWh, in percent. |
| `feed_in_fee_model` | Fee you pay to sell | How your supplier charges for a kWh you send: per kWh, or in steps by the kWh sent this year. |
| `feed_in_fee` | Fee per kWh sold | The fee per kWh. |
| `feed_in_fee_tiers` | Fee tiers for kWh sold | The steps, as kWh sent this year and the fee from there, for example `0:0, 1000:0.02`. |
| `export_value_threshold` | Stop selling below | When a sold kWh is worth less than this, the battery and loads take the sun first. |

## Load management

| Setting | Name in the dialog | What it is |
|---|---|---|
| `load_management_enabled` | Enable Load Management | On: SEM switches loads off to stay under your grid limit. |
| `peak_limit_unlimited` | No grid limit | On: SEM uses no grid limit at all. |
| `target_peak_limit` | Target Peak Limit (kW) | The grid limit. Above it SEM starts to switch loads off. |
| `warning_peak_level` | Warning Peak Level (kW) | From this draw SEM warns. Below the grid limit. |
| `emergency_peak_level` | Emergency Peak Level (kW) | From this draw SEM switches loads off fast. Above the grid limit. |
| `shed_signal_entity` | Grid operator relay | The contact your grid operator switches. Empty if you have none. |
| `shed_signal_limit` | Grid limit while it is on (kW) | The grid limit while that contact is on. |

## Heat pump

| Setting | Name in the dialog | What it is |
|---|---|---|
| `name` | Name | The name of a further heat pump. |
| `heat_pump_relay1_entity` | SG-Ready contact 1 | The entity for SG-Ready contact 1. |
| `heat_pump_relay2_entity` | SG-Ready contact 2 | The entity for SG-Ready contact 2. |
| `heat_pump_invert_sg_ready` | Invert SG-Ready contacts | On only if the contacts are wired normally closed. |
| `heat_pump_step_down` | Step down when power is short | On: SEM turns the heat pump down in a costly hour or near the grid limit. |
| `heat_pump_climate_entity` | Climate entity for setpoint boost | The climate entity whose target SEM raises with spare solar power. |
| `heat_pump_power_sensor` | Power sensor | The heat pump's power in watts. |
| `heat_pump_energy_sensor` | Energy sensor | The heat pump's kWh counter. |
| `heat_pump_heat_energy_sensor` | Heat meter | The heat delivered, a kWh total. SEM learns the real efficiency from it. |
| `heat_pump_temperature_sensor` | Temperature sensor | The temperature SEM reads for this heat pump. |
| `heat_pump_rated_power` | Rated power | The heat pump's power when it runs, in watts. |
| `heat_pump_boost_offset` | Temperature boost offset (°C) | How many degrees SEM adds with spare solar power. |
| `heat_pump_max_setpoint` | Maximum temperature setpoint (°C) | The highest target SEM sets. |
| `heat_pump_force_on_threshold` | Force-on threshold | The spare solar power from which SEM sends the strong SG-Ready signal. |
| `heat_pump_priority` | Surplus priority | The heat pump's place in the order of loads. 1 is served first. |
| `heat_pump_sg_ready_service` | SG-Ready service | A Home Assistant action that sets the SG-Ready state, for a heat pump driven by commands. |
| `heat_pump_sg_ready_service_data` | SG-Ready service data | The data of that action, as JSON. |
| `heat_pump_sg_ready_state_entity` | SG-Ready state read-back entity | The entity that shows the state the heat pump took. |
| `heat_pump_relay1_on_value` | SG-Ready contact 1 — ON value | For a contact that is not a switch: the value that closes contact 1. |
| `heat_pump_relay1_off_value` | SG-Ready contact 1 — OFF value | The value that opens contact 1. |
| `heat_pump_relay2_on_value` | SG-Ready contact 2 — ON value | The value that closes contact 2. |
| `heat_pump_relay2_off_value` | SG-Ready contact 2 — OFF value | The value that opens contact 2. |
| `heat_pump_tariff_rate` | Own tariff: fixed rate | A fixed price for the heat pump's own meter. 0 means the house price. |
| `heat_pump_tariff_entity` | Own tariff: price entity | A sensor with the heat pump's own price. |
| `heat_pump_tariff_meter` | Own tariff: meter (kWh) | The kWh counter of the heat pump's own meter. |

## Battery charge scheduler

| Setting | Name in the dialog | What it is |
|---|---|---|
| `battery_charge_scheduler_enabled` | Enable Battery Charge Scheduler | On: SEM may charge the battery from the grid in cheap hours. |
| `battery_cycle_cost` | Battery Cycle Cost | Battery wear per kWh, each way. SEM counts it twice for a stored kWh. Battery price ÷ (size in kWh × 2 × cycles). |
| `battery_force_charge_negative_price` | Force Charge on Negative Price | On: SEM charges the battery when the price is below zero. |
| `battery_max_charge_power_w` | Max Charge Power | The most power the battery charges with, in watts. |
| `battery_max_target_soc` | Maximum Target SOC | The highest level SEM charges to from the grid. |
| `battery_min_deficit_kwh` | Minimum Deficit Threshold | SEM starts a grid charge only when it puts at least this many kWh into the battery. A charge that has started goes on to its target. |
| `battery_pessimism_weight` | Forecast Pessimism | How much SEM leans on the low end of the solar forecast. |
| `battery_precharge_trigger_hour` | Daily Evaluation Hour | The hour of the day SEM decides on the next charge. |
| `battery_roundtrip_efficiency` | Round-trip Efficiency | The share of stored energy you get back. |
| `battery_charge_platform` | Battery charge platform | Which inverter SEM commands for a grid charge. |
| `battery_replan_interval_min` | Replan interval (min) | How often SEM makes the charge plan again. |
| `battery_prefer_consecutive_window` | Prefer a consecutive charge window | On: one block of cheap hours. Off: the cheapest single hours. |
| `inverter_ac_limit_w` | Inverter AC output limit | The most AC power your inverter gives, in watts. 0 means not set. |

## Deye forced grid charge

This page shows when the battery charge platform is Deye.

| Setting | Name in the dialog | What it is |
|---|---|---|
| `deye_grid_charge_switch` | Grid-charge switch entity | The switch that allows charging from the grid. |
| `deye_charge_current_entity` | Charge-current number entity (A) | The number entity for the charge current. |
| `deye_battery_voltage_entity` | Battery-voltage sensor entity | The battery voltage sensor. |
| `deye_battery_voltage_max_age_s` | Battery-voltage max age (s) | An older voltage reading is not used. |
| `deye_max_charge_current_a` | Max charge current (A) | The most charge current SEM sets. |
| `deye_bms_max_charge_current_a` | BMS max charge current (A) | A lower limit from the battery itself. 0 means none. |
| `deye_max_discharge_power` | Max discharge power (W) | The most discharge power SEM sets. |
| `deye_program_control` | Control program time slots | On: SEM writes the inverter's six time slots. |
| `deye_observer_mode` | Deye dry run (log only) | On: SEM logs what it would write and writes nothing. |
| `deye_actuation_enabled` | Enable actuation (write to inverter) | Off: SEM never writes to the inverter. |
| `deye_work_mode_control` | Control work mode | On: SEM sets the inverter's work mode. |
| `deye_work_mode_entity` | Work-mode select entity | The select for the work mode. |
| `deye_work_mode_load_first_option` | Work-mode value for Load First | The option's name on your inverter. |
| `deye_work_mode_battery_first_option` | Work-mode value for Battery First | The option's name on your inverter. |
| `deye_force_charge_work_mode` | Work mode to use while force-charging | The work mode SEM sets for a grid charge. |
| `deye_program_1_time` | Program 1 — time-slot entity | The start time entity of slot 1. |
| `deye_program_1_soc` | Program 1 — target-SOC number entity | The target level entity of slot 1. |
| `deye_program_1_charge` | Program 1 — grid-charge select entity | The grid charge entity of slot 1. |
| `deye_program_2_time` | Program 2 — time-slot entity | The start time entity of slot 2. |
| `deye_program_2_soc` | Program 2 — target-SOC number entity | The target level entity of slot 2. |
| `deye_program_2_charge` | Program 2 — grid-charge select entity | The grid charge entity of slot 2. |
| `deye_program_3_time` | Program 3 — time-slot entity | The start time entity of slot 3. |
| `deye_program_3_soc` | Program 3 — target-SOC number entity | The target level entity of slot 3. |
| `deye_program_3_charge` | Program 3 — grid-charge select entity | The grid charge entity of slot 3. |
| `deye_program_4_time` | Program 4 — time-slot entity | The start time entity of slot 4. |
| `deye_program_4_soc` | Program 4 — target-SOC number entity | The target level entity of slot 4. |
| `deye_program_4_charge` | Program 4 — grid-charge select entity | The grid charge entity of slot 4. |
| `deye_program_5_time` | Program 5 — time-slot entity | The start time entity of slot 5. |
| `deye_program_5_soc` | Program 5 — target-SOC number entity | The target level entity of slot 5. |
| `deye_program_5_charge` | Program 5 — grid-charge select entity | The grid charge entity of slot 5. |
| `deye_program_6_time` | Program 6 — time-slot entity | The start time entity of slot 6. |
| `deye_program_6_soc` | Program 6 — target-SOC number entity | The target level entity of slot 6. |
| `deye_program_6_charge` | Program 6 — grid-charge select entity | The grid charge entity of slot 6. |
| `deye_system_work_mode_control` | Control Deye System Work Mode | On: SEM sets the export mode of the inverter. |
| `deye_system_work_mode_entity` | Deye System Work Mode entity | The select for the export mode. |
| `deye_system_work_mode_selling_option` | Label of the 'Selling First' option | The option's name on your inverter. |
| `deye_system_work_mode_zero_load_option` | Label of the 'Zero Export To Load' option | The option's name on your inverter. |
| `deye_system_work_mode_zero_ct_option` | Label of the 'Zero Export To CT' option | The option's name on your inverter. |

## PV string names

This page shows when SEM found two or more PV strings.

| Setting | Name in the dialog | What it is |
|---|---|---|
| `pv_name_pv1` | PV1 name | Your name for string 1, for example East. |
| `pv_name_pv2` | PV2 name | Your name for string 2. |
| `pv_name_pv3` | PV3 name | Your name for string 3. |
| `pv_name_pv4` | PV4 name | Your name for string 4. |
| `pv_name_pv5` | PV5 name | Your name for string 5. |
| `pv_name_pv6` | PV6 name | Your name for string 6. |

## Notifications

| Setting | Name in the dialog | What it is |
|---|---|---|
| `enable_charger_notifications` | Enable Charger Display Notifications | On: SEM shows its status on the charger's display, where the charger has one. |
| `enable_mobile_notifications` | Enable Mobile Notifications | On: SEM sends a push message to your phone. |
| `mobile_notification_service` | Mobile Notification Service | The notify action for your phone, for example `notify.mobile_app_your_phone`. |
