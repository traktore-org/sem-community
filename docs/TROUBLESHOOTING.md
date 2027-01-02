# Troubleshooting

Find what you see, then check the steps in order.

Screens: **Now**, **Plan**, **Devices**, **Insights**, **System**. A setting is a row: tap it to change it. If you do not see a row, turn on **All settings** (top right).

Paths below read like `System › Battery rules`, or name the card on **Devices**.

![The Now screen](images/sem_next_now.png)

## First checks

1. **Watch only.** If the **Watch only** chip shows on **Now**, SEM sends no commands to your devices. Turn it off in `System › Health › Watch only`.
2. **Repairs.** Open `Settings › System › Repairs`. A notice names the problem. The [Repairs](#repairs) list says what each one means.
3. **Copy diagnostics.** If you ask for help, include the copied text. See [Copy diagnostics and Diagnose](#copy-diagnostics-and-diagnose).

## Contents

- [Dashboard](#dashboard)
- [Setup and sensors](#setup-and-sensors)
- [Values look wrong](#values-look-wrong)
- [Car charging](#car-charging)
- [Battery and loads](#battery-and-loads)
- [Hot water and heat pump](#hot-water-and-heat-pump)
- [Watch only and two controllers](#watch-only-and-two-controllers)
- [Settings](#settings)
- [Repairs](#repairs)
- [Copy diagnostics and Diagnose](#copy-diagnostics-and-diagnose)

## Dashboard

### The dashboard shows a red card or "Configuration Error"

**Check:** Is Home Assistant in YAML mode for dashboards? SEM cannot add its cards there.

**Fix:**
1. Go to `Settings › Dashboards`. Use ⋮ › **Take control** on the SEM dashboard.
2. Restart Home Assistant.
3. Hard-refresh the browser (Ctrl+Shift+R).
4. In YAML mode, add the card files by hand. See [Lovelace is in YAML mode](#lovelace-is-in-yaml-mode).

### A card is blank or says "Custom element doesn't exist"

**Check:** The browser may still hold old files.

**Fix:**
1. Hard-refresh the browser (Ctrl+Shift+R). On the phone app, clear the app cache.
2. If the card is blank with no error, check `System › Health`. It lists the sources that are unavailable.
3. A card you placed by hand from the old dashboard shows a **retired** note with a link to the new screen. Replace it with the new screen.

### "SEM was updated. Reload this page"

The app still runs the card from before an update. An old card can show
wrong buttons, for example only "Off" for the charge mode. Reload the page.
In the phone app, close the app fully and open it again. If the banner
stays: App settings → Companion app → Debugging → Reset frontend cache.

### The SEM dashboard is missing

**Fix:**
1. Go to `Developer tools › Actions` and run **Generate SEM Dashboard** (`solar_energy_management.generate_dashboard`).
2. Hard-refresh the browser.

### Lovelace is in YAML mode

**Symptom:** The Repair **Lovelace is in YAML mode** appears. The SEM dashboard is blank or shows red cards.

**Fix:** Add the two card files under `lovelace: resources:` in `configuration.yaml`. Use `type: module` for each:

```yaml
lovelace:
  mode: yaml
  resources:
    - url: /local/custom_components/solar_energy_management/dashboard/card/dist/sem-cards.js
      type: module
    - url: /local/custom_components/solar_energy_management/dashboard/card/sem-localize.js
      type: module
```

Restart Home Assistant. Then hard-refresh the browser.

## Setup and sensors

### HACS offers no new SEM version

**Cause:** SEM 2.4 needs Home Assistant 2026.12 or newer. On an older Home Assistant you keep the SEM you have.

**Fix:** Update Home Assistant, then update SEM.

### A configured sensor is unavailable

**Check:** `System › Health` lists the source. Open the sensor in `Developer tools › States`.

**Fix:**
1. Fix the sensor at its source: the inverter integration, the cloud service or the network.
2. The Repair clears when the sensor reports a value again.

### A sensor stopped updating (stale)

**Check:** The sensor shows a number but the value does not change.

**Fix:** Check the integration that feeds it. The Repair clears when the sensor updates again.

### A kWh or money value on the screens is empty

**Cause:** SEM decides, Home Assistant measures. The screens read kWh, money and CO₂ from the counters in Home Assistant's Energy settings. A counter or a price is missing there. SEM still steers your devices.

**Fix:**
1. Open `System › Setup check`. The **Energy dashboard** block lists what is missing.
2. Press **Add** and confirm. You need to be an admin. SEM only adds.
3. For an item without **Add**, open `Settings › Dashboards › Energy` and add the kWh counter there.

A counter that is new has no history. Its numbers start on the day you add it.

### SEM found no power sensor

**Symptom:** The Repair **No power sensor for …** appears. A solar or battery energy counter has no power sensor, so SEM reads that power as 0 W.

**Fix:**
1. Add a power sensor (W or kW) to that entry in `Settings › Dashboards › Energy`.
2. Or set it in `System › What SEM reads`: **Grid power**, **Solar power sensor** or **Battery power sensor**.
3. If the device has no power sensor at all, ignore the Repair.

### SEM does not see your grid export

**Cause:** Only **Grid import sensor** is set. SEM reads export as 0 W.

**Fix:**
1. In `System › What SEM reads`, set **Grid export sensor**.
2. Or clear **Grid import sensor**. SEM then looks for the import and export pair.

### SEM does not see all your solar or battery power

**Cause:** Two inverters or batteries, and the power sensor covers only one. SEM does not take a second power sensor from a device it already reads.

**Fix:** Add a power sensor for the other entry in `Settings › Dashboards › Energy`.

### No solar forecast integration found

**Fix:** Install Solcast, Forecast.Solar, Open-Meteo or Helios. Forecast features stay off until you do.

### The recorder is not available

**Cause:** SEM could not read its history from the recorder. This is usually a one-off.

**Fix:** Check that the recorder is on. The Repair clears on the next good read.

### Files from a previous SEM install

**Fix:** SEM removed its own old files. Your history and old dashboard are still there. To delete them too, run **Remove leftovers** (`Developer tools › Actions`). Otherwise ignore the Repair.

### A SEM sensor is switched off

On a new install, these 8 sensors start switched off. No SEM screen uses them. If your install had them, you keep them as they were.

Observer Mode, Energy Tip Category, EV Taper Trend, Export guard, Grid Active Power, Predicted Surplus Window, Predictor Model Accuracy, Predictor Training Status.

**Fix:** Open **Settings › Devices & services › Entities** and pick the sensor. Turn on **Enabled**.

<a id="a-sensor-you-use-will-be-removed"></a>
<a id="a-feature-you-use-will-be-removed"></a>
<a id="an-action-you-use-will-be-removed"></a>

### SEM tells you before it removes something you use

SEM removes sensors, features, actions and settings that nothing in SEM needs. One release before, a Repair lists each one you still use and where.

**Fix:** When a Repair comes, change each place it lists: use another sensor, switch the feature off, or take the action call out. The Repair goes away when nothing uses the listed things any more. If you still need one, tell us in an issue on GitHub before that release.

SEM does not see a template sensor written in YAML, or an automation Home Assistant has not loaded. Check those by hand.

**Changed in 2.4.** Chargers, battery, inverter and heat pump each have their own device. Entity ids stay. Shown names lost the "SEM" prefix, so a voice command or a card that used an old name must change.

**Removed in 2.5.** 16 settings that no screen showed. Only the `set_option` action could change one. SEM now uses its own value for each, and the action refuses them. A value you had saved is taken out when you update. The log names it once, with your value.

| Setting | SEM uses |
|---|---|
| `battery_forecast_confidence` | 0.8 |
| `battery_planning_window_hours` | 9 |
| `battery_precharge_trigger_minute` | 0 |
| `battery_replan_on_ev_change` | on |
| `battery_replan_soc_deviation` | 5 % |
| `daily_home_consumption_estimate` | 18 kWh |
| `deye_snapshot_max_age_s` | 300 s |
| `ev_deep_deficit_grace_sec` | 45 s |
| `ev_max_reenable_attempts` | 3 |
| `ev_min_block_minutes` | 15 min |
| `ev_min_change_amps` | 2 A |
| `ev_min_change_interval_sec` | 30 s |
| `ev_ramp_rate_amps` | 2 A |
| `ev_surplus_smooth_window` | 5 readings |
| `forecast_pessimism` | 1.0 or 1.2, worked out |
| `peak_hysteresis` | 0.2 kW |

**Removed in 2.4.** An automation, a script or a dashboard of yours that used one of these must change.

| Feature | Use instead |
|---|---|
| Battery charge pacing | The charge limit on your inverter. SEM puts back the limit it had set. |
| VPP dispatch (grid events from an aggregator) | An automation that sets the battery mode and the charge mode when an event starts and ends. |
| Curtailment probe | Nothing. |
| Hints | Nothing. |
| **Fee you pay to sell** (was Feed-in fee): **Fixed per month** | Nothing. SEM counted it nowhere. A saved one reads as no fee. |
| The **Start current** field on the charger pages | Nothing. SEM had stopped reading it. Charging starts as before. |

| Action | Use instead |
|---|---|
| `schedule_appliance`, `cancel_appliance_schedule` | An automation that starts the appliance when `binary_sensor.sem_surplus_available` is on, or at a set time. |
| `sync_priorities_from_dashboard` | Drag the devices into order on the **Devices** screen, or call `update_device_priorities`. |
| `backfill_forecast_ledger` | Nothing. SEM learns from the days it sees. |

These sensors are gone too. No SEM screen used them. For what the grid cost and earned, use the Energy dashboard of Home Assistant.

| Sensor | Entity |
|---|---|
| Exported while price negative | `sensor.sem_daily_grid_export_negative_kwh` |
| Cost of exporting at a negative price | `sensor.sem_daily_grid_export_negative_cost` |
| Today Grid Charge Cost | `sensor.sem_daily_battery_grid_cost` |
| Stored Energy from Grid | `sensor.sem_battery_stored_grid_share` |
| Self-consumption value today | `sensor.sem_daily_self_consumption_value` |
| Self-consumption value this year | `sensor.sem_yearly_self_consumption_value` |
| Export value today | `sensor.sem_daily_export_value` |
| Export value this year | `sensor.sem_yearly_export_value` |
| Feed-in fees today | `sensor.sem_daily_feed_in_fees` |
| Feed-in fees this year | `sensor.sem_yearly_feed_in_fees` |
| Net Cost Daily | `sensor.sem_daily_net_cost` |
| Net Cost Monthly | `sensor.sem_monthly_net_cost` |
| Yearly Net Cost | `sensor.sem_yearly_net_cost` |
| Lifetime Grid Cost | `sensor.sem_lifetime_grid_cost` |
| ROI Annual Savings | `sensor.sem_roi_annual_savings` |
| Battery Session Type | `sensor.sem_battery_session_type` |
| Battery Session Energy | `sensor.sem_battery_session_energy` |
| Battery Session Solar Share | `sensor.sem_battery_session_solar_share` |
| Battery Session Cost | `sensor.sem_battery_session_cost` |
| Battery Session Savings | `sensor.sem_battery_session_savings` |
| Battery Session Duration | `sensor.sem_battery_session_duration` |

These sensors are gone as well. SEM's screens now read these numbers from Home Assistant.
A counter in the Energy dashboard has its history there. For one figure per day, month or year in an automation, make a
**Utility meter** helper from that counter.

| Sensor | Entity | Use instead |
|---|---|---|
| Monthly Solar | `sensor.sem_monthly_solar_yield_energy` | Your solar counter in the Energy dashboard |
| Monthly Import | `sensor.sem_monthly_grid_import_energy` | Your grid import counter in the Energy dashboard |
| Monthly Charge | `sensor.sem_monthly_battery_charge_energy` | Your battery counters in the Energy dashboard |
| Monthly Discharge | `sensor.sem_monthly_battery_discharge_energy` | Your battery counters in the Energy dashboard |
| Monthly Home | `sensor.sem_monthly_home_consumption_energy` | **Insights**, or the Energy dashboard (it counts the car too) |
| Monthly EV | `sensor.sem_monthly_ev_consumption_energy` | The charger's counter in the Energy dashboard |
| Yearly Solar | `sensor.sem_yearly_solar_yield_energy` | Your solar counter in the Energy dashboard |
| Yearly Grid Import | `sensor.sem_yearly_grid_import_energy` | Your grid import counter in the Energy dashboard |
| Yearly Battery Charge | `sensor.sem_yearly_battery_charge_energy` | Your battery counters in the Energy dashboard |
| Yearly Battery Discharge | `sensor.sem_yearly_battery_discharge_energy` | Your battery counters in the Energy dashboard |
| Yearly Home Consumption | `sensor.sem_yearly_home_consumption_energy` | **Insights**, or the Energy dashboard (it counts the car too) |
| Yearly EV Energy | `sensor.sem_yearly_ev_energy` | The charger's counter in the Energy dashboard |
| Solar to Home Energy | `sensor.sem_flow_solar_to_home_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Solar to Battery Energy | `sensor.sem_flow_solar_to_battery_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Solar to Grid Energy | `sensor.sem_flow_solar_to_grid_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Grid to Home Energy | `sensor.sem_flow_grid_to_home_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Grid to Battery Energy | `sensor.sem_flow_grid_to_battery_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Battery to Home Energy | `sensor.sem_flow_battery_to_home_energy` | **Insights › Energy**. The same flow in watts stays: `…_power` |
| Costs Daily | `sensor.sem_daily_costs` | The cost in the Energy dashboard |
| Costs Monthly | `sensor.sem_monthly_costs` | The cost in the Energy dashboard |
| Yearly Costs | `sensor.sem_yearly_costs` | The cost in the Energy dashboard |
| Export Revenue Daily | `sensor.sem_daily_export_revenue` | The compensation in the Energy dashboard |
| Export Revenue Monthly | `sensor.sem_monthly_export_revenue` | The compensation in the Energy dashboard |
| Yearly Export Revenue | `sensor.sem_yearly_export_revenue` | The compensation in the Energy dashboard |
| CO2 Avoided This Year | `sensor.sem_yearly_co2_avoided` | **Insights › Energy**. `sensor.sem_daily_co2_avoided` stays |
| Trees Equivalent This Year | `sensor.sem_yearly_trees_equivalent` | **Insights › Energy**. `sensor.sem_daily_co2_avoided` stays |
| Lifetime CO2 Avoided | `sensor.sem_lifetime_co2_avoided` | **Insights › Energy**. `sensor.sem_daily_co2_avoided` stays |
| Lifetime Trees Equivalent | `sensor.sem_lifetime_trees_equivalent` | **Insights › Energy**. `sensor.sem_daily_co2_avoided` stays |

## Values look wrong

### Grid import and export are swapped

**Check:** The Energy settings have both the grid import and the grid export counters.

**Fix:**
1. Go to `System › What SEM reads`. Tap **Grid sign**. SEM asks first, then swaps import and export.
2. If SEM learned the direction wrong earlier, turn on **All settings** and tap **Reset sign detection**. SEM learns it again.

### The direction of a power sensor is in doubt

SEM shows a Repair when it cannot be sure which way a grid or battery power sensor counts.

**How SEM knows the direction:**
- On a new install, for a sensor you pick later, and when you change the entry: SEM follows **Inverted**, two sensors and per direction from Home Assistant's Energy settings. **Standard** is where it starts; the kWh counters confirm or change it.
- An existing home keeps the direction SEM already used for its sensors.
- You turned the direction in SEM: SEM follows that for this sensor.

SEM never turns a direction it uses because the counters disagree. When they disagree for hours, it tells you.

**The Repair says one of these:**
1. SEM reads the sensor as the Energy settings say, and the kWh counters show the opposite.
2. SEM reads it as the kWh counters show, and the Energy settings say the opposite.
3. A battery set up per direction has its two power sensors swapped.
4. The Energy settings set the direction, and you also turned it in SEM.
5. The kWh counters show the opposite of the direction SEM learned.
6. You turned the direction in SEM, and the kWh counters show the opposite of what SEM reads since.

**Fix:**
1. Open **Settings → Dashboards → Energy** and edit the grid or battery entry.
2. Check the two kWh counters are not swapped. Check the direction: Standard is + when power comes from the grid or the battery.
3. If SEM still shows the power the wrong way round, go to `System › What SEM reads` and tap **Grid sign** or **Battery sign**.

The Repair goes away when the sensor and its counters have agreed for a few hours.

### SEM guessed your grid power meters

**Symptom:** A Repair names two sensors that SEM picked by name. Grid values do not match your meter.

**Fix:** Pick your meter yourself in `System › What SEM reads`:
- One signed sensor for the grid: **Grid power**.
- One sensor for import and one for export: **Grid import sensor** and **Grid export sensor**.

### SEM could not find your grid power meters

**Symptom:** The Repair names two sensors and says they are not your meters. SEM reports no grid power.

**Fix:** Set **Grid power**, or the import and export sensors, as above. If your meter publishes no fast power at all (some cloud services), leave them empty. SEM then reports no grid power.

### Battery charge and discharge are swapped

**Check:** The Energy settings have both the battery charge and the discharge counters.

**Fix:** Go to `System › What SEM reads`, tap **Battery sign** and confirm.

### Home is lower than the Energy Dashboard's Home

This is usually correct. The two numbers answer different questions.

| Entity | Includes the car? |
|---|---|
| `sensor.sem_daily_home_energy` | No. The house only. |
| `sensor.sem_daily_total_consumption` | Yes. House and car. Compare this one with the Energy Dashboard. |

If the total matches the Energy Dashboard, nothing is wrong.

### Daily totals do not match your meter

**Check:** Solar, grid and battery counters are in `Settings › Dashboards › Energy`. The screens read them, and work out the house use from them.

**Fix:** Add the missing counter. The screens also count the running hour. The Energy Dashboard shows finished hours only, so it can read a little lower.

### The year differs from the Energy Dashboard

**Cause:** The kWh on **Insights** are Home Assistant's own counters, so they match. House use, flows and savings are worked out hour by hour. An hour with a jump in the data is left out, and the screen names the day.

Money can differ when the Energy settings have no price. **Insights** then counts with SEM's price. See [Where the numbers come from](DASHBOARD_GUIDE.md#where-the-numbers-come-from).

**Fix:** Set a price in the Energy settings. See [the User Guide](USER_GUIDE.md#the-same-price-in-has-energy-dashboard).

### The energy flow shows no grid lines

**Cause:** The grid entry in the Energy Dashboard has no power sensor. SEM reads 0 W from the grid. The totals still come from the meter's kWh counters.

**Fix:** Add the meter's power sensor to the grid entry, or set **Grid power** in `System › What SEM reads`. The lines start from then on.

## Car charging

### A charger control entity is broken

**Fix:** Check the entity in `Developer tools › States`. If it is missing or unavailable, fix it at the source. If it is gone for good, pick another under `System › Chargers`.

### The car does not charge

**Check, in order:**
1. **Devices › your charger.** The row says why. For example: "No car is plugged in."
2. **Charge mode.** Off never charges. **Sun** charges only from spare sun. Spare sun must reach the charger's minimum: about 1380 W for a 1-phase charger at 6 A, about 4140 W for a 3-phase charger at 6 A.
3. **Repairs.** **EV charger not accepting commands** means the charger refuses SEM's commands. **EV charger cannot be stopped** means SEM has no way to stop it.
4. **System › Chargers.** Check the charger's current control: **current control** (an entity) or **via action** (a service).

### The car charges when it should not

**Check:** The **Logbook** in the sidebar has a line for each command with its reason. A line ending in *(observer: not sent)* was not sent.

**Fix:**
- Charge mode **Off**: the charger may restart on its own. Look for [the wallbox undoes SEM's stop](#your-wallbox-undoes-sems-stop-on-a-timer).
- The car charged overnight: **Sun** and **Sun + tariff** both buy **At least** at night. An **At least** you never set is 10 kWh. To charge from solar only, set **Sun** and set **At least** to 0.
- The battery charges the car: on **Devices**, open the charger and turn off **May the battery help the car?**.

### An automation can no longer set the charge mode

- The charge mode select has four options now: `sun`, `sun_tariff`, `now`,
  `off`. Home Assistant refuses an old name such as `solar_only` in
  `select.select_option`, and a trigger on an old name no longer fires.
- The Repair "Automations use old charge mode names" lists each automation
  or script and the new name. Change them, then reload automations; the
  Repair clears itself.
- `solar_energy_management.set_option` still takes the old names.

### Your wallbox undoes SEM's stop on a timer

**Cause:** The wallbox switches itself on again a fixed time after SEM stops it. It uses its own fallback current.

**Fix:** On the wallbox, set the fallback current to 0. SEM does not fight the wallbox.

### SEM stood down while the charger kept charging

**Cause:** The charger restarts each time SEM stops it. Another controller may also be sending commands.

**Fix:** Turn off the wallbox's auto-start, or stop the other controller. SEM does not stop the charger again for a while. It takes control again when the car stops.

### The charger draws on a different number of phases than SEM believes

**Fix:** Set the charger's **Phases** to the number the Repair names. The Repair clears when they match.

### Another party writes to a device

**Symptom:** A setting keeps changing back. A Repair says another party writes to the device.

**Fix:** If the other party should win, turn on **All settings**. For a charger, set **Controlled by another system** under `System › Chargers` to **Yes, SEM yields**. For a battery, set **Steered by another party** under `System › Battery rules`. Then pick the **Steering indicator**: the entity that shows when the other party is in control. Leave it empty and SEM always yields. If the other party should not control it, stop its program.

After a restart, SEM sends that device nothing until it can read the entity you picked. If the entity stays unavailable, for example after a rename, SEM keeps waiting and the log warns after 5 minutes. Pick the entity again.

### A charger was left off after the phase guard

**Symptom:** A Repair says SEM left a charger off after the phase guard. The charger is steered by another party.

**Fix:** The phase went over its limit each time SEM switched the charger back on. Switch it on yourself, or in the app that steers it, when the house uses less power. Check the phase limit and which big loads share that phase. The Repair goes away when the charger is on again or the car leaves.

### The Plan screen shows nothing

**Check:**
- **No plan yet. SEM makes one when the night window opens.** Wait for the night window.
- **Nothing planned from the grid.** No car or load needs grid power. This is correct when the sun covers the day.

## Battery and loads

### A battery control write is not taken

**Symptom:** SEM sets a battery entity, and the device keeps the old value.

**Fix:** Pick another entity for that role in `System › Battery rules`. If the device holds the value by hand but not for SEM, check the entity's brand.

### A battery setting does not fit

**Symptom:** A Repair says a battery select has no such option, SEM cannot hold the battery, or the battery ignores the discharge limit.

**Fix:** In `System › Battery rules`, pick an option the select lists, a hold option that stops the discharge, and as discharge limit the entity for the **largest** discharge power, not the power of a forced discharge.

### SEM shows another battery size than the 15 kWh you set

**Fix:** 15 kWh is the size every home starts with, so SEM takes the size from Home Assistant's Energy settings when there is one. Set 15 kWh there too (`Settings › Dashboards › Energy`, the battery), or remove the size there.

### Your battery SOC zones are out of order

**Fix:** On the battery card on **Devices**, set **Below this the battery fills first**, **From this the battery may help the car** and **From this it may help fully** to rise in that order. Any values work, as long as they rise.

### Battery gives power under the reserve

**Symptom:** The log says `Health check violation: The battery gives … W at …%, under the …% reserve set in SEM`. The plan shows the battery empty while it still feeds the house.

**Why:** SEM does not hold the reserve. It plans as if the inverter stops there. This battery went on below it, so the inverter stops lower. SEM warns after about 30 readings in a row, at least 5 % under the reserve and 200 W.

**Fix:** On the battery card on **Devices**, set **SEM sells down to no lower than** to the level your inverter stops at. With two batteries, the warning checks each one against the lowest reserve you set.

### One meter shows two prices

**Symptom:** A Repair says devices on one meter have different prices.

**Fix:** Devices that name the same own meter (for example a heat pump and a car charger behind one second meter) need the same price. Until then SEM uses the first device's price for all of them. Give every device on that meter the same **Device tariff**.

### SEM cannot read your price

**Symptom:** A Repair says SEM cannot read your electricity price or your export price. SEM's price sensor shows no value.

**Cause:** The price sensor you chose under **System > How I pay** has had no value for 15 minutes, it no longer exists, or SEM found none.

**Fix:** Check that the sensor has a value in Home Assistant, or pick another one. Until then SEM counts with the average of the last prices it knows, or with your fixed price. If the Energy Dashboard uses SEM's price sensor, it waits and counts with the next real price.

### The Energy Dashboard uses another price

**Symptom:** A Repair says the Energy Dashboard uses another price, or another export price.

**Cause:** You typed one price in SEM and another in Home Assistant's Energy Dashboard. Their money cannot match.

**Fix:** Type the same price in both: in SEM under **System > How I pay**, in Home Assistant in the grid settings of the Energy Dashboard. See [the User Guide](USER_GUIDE.md#the-same-price-in-has-energy-dashboard). The Repair goes away by itself.

### Holding the battery would charge it from the grid

**Symptom:** A Repair says SEM did not hold the battery, because the charge source would let the inverter charge from the grid.

**Why:** Some inverters hold the battery with a mode such as "Utility". In that mode they also charge the battery from the grid when the charge source allows it, for example "Solar and mains". During a hold SEM sets the charge source to the option without the grid, such as "Only solar", and puts it back after. If the select has no such option, SEM cannot be sure, so it does not hold.

**Fix:** Set the charge source to an option that never charges from the grid, or turn off **House as a battery sink**.

### The battery is still held after a hold

**Symptom:** The cheap hours are over, but the house still runs from the grid and the battery gives nothing. A Repair says the battery is still held.

**Why:** SEM holds the battery with a mode of the inverter, such as "Utility", and puts the old mode back after. Some inverters take the change through a cloud. The cloud can accept the change and show it without passing it on to the inverter. SEM checks the battery itself: if it gives the house nothing for five minutes while the house buys from the grid, SEM sends the old mode again, up to four times. Then it raises the Repair and tries once an hour for a day.

**Fix:** Set the mode select to the old option by hand. If that does not help, set it in the inverter's own app. The Repair clears when the battery gives power again or you change the select.

SEM sends the old mode only while the house buys from the grid and the battery gives nothing. If you set the hold mode yourself on purpose, you can ignore the Repair. SEM stops after a day.

### The battery platform is pinned to generic

**Symptom:** A brand battery is loaded, but its controls act crudely. A Repair says the platform is Generic.

**Fix:** In **Settings › Devices & services › Solar Energy Management › Configure › Battery Charge Scheduler**, set **Battery charge platform** to **Auto-detect**. Keep **Generic** only if the battery has its own control entities.

### A home without a battery makes no night plan

**Symptom:** No battery, but **Sun + tariff** charges at once.

**Fix:** Update SEM. A battery platform of **Generic** alone no longer counts as a battery.

### The battery card says SEM cannot sell

**Symptom:** The battery card or the Plan says "SEM cannot sell", and no sale is planned.

**Fix:** Set **How SEM sends the power value** in `System › Battery rules` to the option the card names. If no entity is set, pick the **Forcible-discharge power entity** first.

### The inverter refuses forced discharge

**Fix:** Check that the battery power setpoint entity is the right one. Read the error in the Repair. Restart SEM to try again.

### The battery power setpoint keeps going unavailable

**Fix:** Keep the battery online. Check that the entity has a numeric state and a W or kW unit. Restart SEM to try again.

### The battery's charge limit was not put back

**Cause:** SEM used to slow battery charging through the day. That feature is removed. It had lowered the charge limit on your inverter, and SEM could not put the limit back in an hour: the entity cannot be read, or it did not take the value.

**Fix:** Set the entity named in the Repair by hand, to the value in the Repair or to the one you want. SEM keeps trying until then. The Repair clears when the limit is back.

### The battery is in a mode SEM does not expect

**Symptom:** The inverter's operating mode is not the one SEM plans with.

**Fix:** Set the inverter back to the expected mode. If the other mode is deliberate, dismiss the Repair. SEM does not fight your choice.

### Deye System Work Mode setup cannot be used

**Fix:** In `System › Battery rules`, check the **System Work Mode select**. Its three option labels are in **Settings › Devices & services › Solar Energy Management › Configure**.

### SEM cannot rebuild your battery-night history

**Cause:** A sensor that SEM needs is missing.

**Fix:** Add the missing sensor. Then go to **Devices** and press **Rebuild from history**.

### Rebuilt nights cannot see what the grid contributed

**Fix:** Add the grid counters to the Energy Dashboard. Then press **Rebuild from history** again.

### The grid charge select is still on

**Symptom:** A select stays on a grid charge option. SEM cannot put it back because the old option is gone.

**Fix:** Set the select back by hand. Until you do, the battery may keep charging from the grid.

### A load is set to current control but its entity is in watts

**Fix:** Pick the ampere entity for current control. For a variable load (an AC heater or heat rod), use an on/off switch entity instead.

### The grid peak is driven by a load SEM does not control

**Cause:** Even with every switchable load off, the grid stays above the peak limit.

**Fix:** Lower that load's limit, give SEM the load, or raise **Peak limit level** in `System › What SEM may do`.

### SEM leaves security devices alone

**Cause:** A device has a camera, an alarm panel, a siren or a lock in Home Assistant. SEM never lists or switches such a device. A lock that Home Assistant marks as a setting (a child lock) does not count.

**Fix:** Nothing for a camera, alarm or door lock. Its energy still counts in the home total. If the device is an appliance with a lock, add it with **Add a device**.

### SEM no longer uses old automatically found devices

**Cause:** Older versions found switches by their name and used them as loads. You could not see or set these devices, and the peak limit could switch them off. SEM no longer uses them.

**Fix:** Nothing, if you did not want SEM to control them. To let SEM control one, add it with **Add a device** on **Devices**. It starts at Mode **Off**; turn it on there.

## Hot water and heat pump

### Hot water does not heat

**Check:**
1. `System › Heat pump and hot water` names the hot water entity. It must exist in `Developer tools › States`.
2. On **Devices**, the hot water row is in **SEM runs it** or **SEM runs it, battery may help**. **Off** and **Peak only** do not heat from surplus.
3. The surplus covers the heater's minimum power.
4. The temperature sensor reports a real number.

### The hot water tank draws power but does not warm

**Fix:** Check the heating element and the tank's own thermostat or safety cut-out. Check that the temperature sensor sits in the tank. The Repair clears when a later run warms the tank.

### A load draws more than its set power

**Cause:** The power sensor of a heat pump, hot water device or registered load held much more than the power you set for it. SEM uses the power you set and does not change it.

**Fix:** SEM starts the load when that much sun is spare and buys the rest from the grid. Raise the power under `System › Heat pump and hot water` if you do not want that. Ignore the Repair if the sensor also measures something else, such as hot water or an electric heater.

### Legionella cycle not running

**Cause:** The cycle runs when the interval has passed since the water last reached the target.

**Fix:**
1. Check **Stop when** on the boiler. If it is below the Legionella target, SEM skips the run. Raise **Stop when** or lower the target.
2. A Repair says the tank cannot reach the target: the tank accepts less than the Legionella target. SEM heats to the tank's maximum. Lower the target, or check the tank's own maximum.
3. Check the interval under `System › Heat pump and hot water`.
4. Check that the boiler entity is available.

### Heat pump SG-Ready relay unavailable

**Fix:** Fix the relay at its source. The relay can be a switch, a relay board or a template. The Repair clears when the relay reports on or off.

### Heat pump: only one SG-Ready relay

**Fix:** Set the second relay. Or set a climate entity and use the climate-only path.

With only contact 1, SEM keeps it at normal. It never sends "blocked" by mistake, but it cannot boost the pump either.

### Heat pump SG-Ready contact values

**Fix:** Under `System › Heat pump and hot water`, fill both the ON value and the OFF value of the contact. Or use a switch entity instead.

### Hot water switch unavailable

**Fix:** Check the boiler's relay or integration. The Repair clears when the entity recovers.

### Hot water temperature sensor unavailable

**Fix:** Check the sensor's integration. Until the temperature returns, SEM does not heat past its target.

## Watch only and two controllers

### Two Home Assistant instances control the same hardware

**Cause:** A test instance and a production instance both send commands to the same charger, inverter or switches.

**Fix:** Turn on **Watch only** on the test instance: `System › Health › Watch only`, then **Yes**. SEM reads everything and sends nothing.

A new install starts in **Watch only**. Turn it off when you are ready.

### A setting has no effect

**Check, in order:**
1. **Watch only** on **Now**. In Watch only, SEM saves your settings but blocks device actions.
2. The setting's own row. On **System**, changes apply only when you press **Apply** at the bottom.
3. **Mode** of the device. With **Off** or **Peak only**, SEM does not use the goals or the step-down you set. The device says so. Choose **SEM runs it** to use them.
4. **Repairs**. A Repair may block the device.
5. The **Logbook**. A line ending in *(observer: not sent)* means the command was not sent.

## Settings

### The options flow shows "An unexpected error occurred"

**Fix:** Try again. If it stays, reload the integration. Then copy the diagnostics and report the error.

## Repairs

Each Repair is a notice in `Settings › System › Repairs`. The key names the Repair in the code and in bug reports. Most clear on their own when the cause is gone.

**Sensors and energy**

| Repair | What it means and what to do |
|---|---|
| `sensor_unavailable` | A sensor is unavailable. Fix it at the source. See [A configured sensor is unavailable](#a-configured-sensor-is-unavailable). |
| `sensor_stale` | A sensor stopped updating. Check its integration. See [A sensor stopped updating](#a-sensor-stopped-updating-stale). |
| `no_forecast_integration` | No forecast integration. Install one. See [No solar forecast](#no-solar-forecast-integration-found). |
| `no_recorder` | The recorder history cannot be read. Check the recorder. See [The recorder](#the-recorder-is-not-available). |
| `power_sensor_not_found` | An energy counter has no power sensor. Add one. See [SEM found no power sensor](#sem-found-no-power-sensor). |
| `power_sensor_not_found_unit` | One of two entries has no power sensor. Add it in the Energy settings. See [SEM found no power sensor](#sem-found-no-power-sensor). |
| `power_sensor_not_found_fixable` | A battery sensor SEM uses is gone. Open the Repair and pick its replacement. See [SEM found no power sensor](#sem-found-no-power-sensor). |
| `unseen_power_row` | SEM does not see all solar or battery power. See [SEM does not see all your solar or battery power](#sem-does-not-see-all-your-solar-or-battery-power). |
| `previous_install_leftovers` | Files from an older install were found. Ignore, or run **Remove leftovers**. See [Files from a previous SEM install](#files-from-a-previous-sem-install). |
| `lovelace_yaml_mode` | Dashboards are in YAML mode. Add the card files. See [Lovelace is in YAML mode](#lovelace-is-in-yaml-mode). |
| `classic_dashboard_kept` | The old dashboard was changed, so SEM kept it. Delete it from this Repair, or keep it. |
| `sensors_going_away`, `sensors_going_away_more`, `features_going_away`, `actions_going_away`, `settings_going_away` | A sensor, a feature, an action or a setting you use will be removed in the release the Repair names. Change each place it lists. See [SEM tells you before it removes something you use](#sem-tells-you-before-it-removes-something-you-use). |

**Grid**

| Repair | What it means and what to do |
|---|---|
| `split_grid_guessed` | SEM picked two grid meters by name. Pick yours. See [SEM guessed your grid power meters](#sem-guessed-your-grid-power-meters). |
| `split_grid_rejected` | The guessed meters are not the grid. Pick yours. See [SEM could not find your grid power meters](#sem-could-not-find-your-grid-power-meters). |
| `half_grid_pair` | Only grid import is set, so export reads 0 W. See [SEM does not see your grid export](#sem-does-not-see-your-grid-export). |

**Direction of a grid or battery sensor**

| Repair | What it means and what to do |
|---|---|
| `sign_declared_disagrees` | The Energy settings say one direction, the kWh counters show the opposite. See [The direction of a power sensor is in doubt](#the-direction-of-a-power-sensor-is-in-doubt). |
| `sign_counters_win` | SEM reads the sensor right. The Energy settings have the wrong direction. Correct it there. |
| `sign_sensors_swapped` | The two power sensors of a battery are swapped in the Energy settings. Swap them there. |
| `sign_declared_turned` | The direction is set in the Energy settings and also turned in SEM. Keep one of the two. |
| `sign_learned_unsure` | The kWh counters disagree with the direction SEM learned. Check that the two counters are not swapped. |
| `sign_flip_disagrees` | You turned the direction with **flip sign**, and the kWh counters disagree since. Tap **flip sign** again to turn it off, or check that the two counters are not swapped. |

**Price**

| Repair | What it means and what to do |
|---|---|
| `shared_meter_two_prices` | Devices on one meter have different prices. See [One meter shows two prices](#one-meter-shows-two-prices). |
| `import_price_not_read`, `export_price_not_read`, `import_price_no_sensor` | SEM cannot read the price sensor you chose, or found none. See [SEM cannot read your price](#sem-cannot-read-your-price). |
| `energy_dashboard_import_price_differs`, `energy_dashboard_export_price_differs` | SEM and the Energy Dashboard hold two different typed prices. See [The Energy Dashboard uses another price](#the-energy-dashboard-uses-another-price). |

**Battery**

| Repair | What it means and what to do |
|---|---|
| `battery_hold_would_charge` | Holding the battery would charge it from the grid. See [Holding the battery would charge it from the grid](#holding-the-battery-would-charge-it-from-the-grid). |
| `battery_put_back_not_done` | The inverter stayed in the hold mode after SEM put it back. Set the mode by hand. See [The battery is still held after a hold](#the-battery-is-still-held-after-a-hold). |
| `battery_platform_pinned_generic` | The battery platform is Generic on a brand install. See [The battery platform is pinned to generic](#the-battery-platform-is-pinned-to-generic). |
| `soc_zones_out_of_order` | The battery zones do not rise. See [Your battery SOC zones are out of order](#your-battery-soc-zones-are-out-of-order). |
| `battery_charge_limit_not_put_back`, `battery_charge_limit_not_put_back_unread` | SEM could not put back a charge limit it had lowered. Set the entity by hand. See [The battery's charge limit was not put back](#the-batterys-charge-limit-was-not-put-back). |
| `battery_control_write_not_taken` | The device does not take a value SEM wrote. See [A battery control write is not taken](#a-battery-control-write-is-not-taken). |
| `battery_option_not_listed`, `battery_hold_option_wrong`, `battery_limit_not_followed` | A battery entity or option you picked does not do what SEM needs. See [A battery setting does not fit](#a-battery-setting-does-not-fit). |
| `battery_force_discharge_unsupported` | The inverter refuses the power setpoint. See [The inverter refuses forced discharge](#the-inverter-refuses-forced-discharge). |
| `battery_force_discharge_entity_unstable` | The power setpoint keeps going unavailable. See [The battery power setpoint keeps going unavailable](#the-battery-power-setpoint-keeps-going-unavailable). |
| `battery_operating_mode_unexpected` | The battery is in a mode SEM does not expect. See [The battery is in a mode SEM does not expect](#the-battery-is-in-a-mode-sem-does-not-expect). |
| `deye_system_work_mode_invalid` | The Deye export select cannot be used. See [Deye System Work Mode setup cannot be used](#deye-system-work-mode-setup-cannot-be-used). |
| `battery_night_backfill_blocked` | Battery-night history cannot be rebuilt. See [SEM cannot rebuild your battery-night history](#sem-cannot-rebuild-your-battery-night-history). |
| `battery_night_backfill_incomplete` | Rebuilt nights miss the grid's share. See [Rebuilt nights cannot see what the grid contributed](#rebuilt-nights-cannot-see-what-the-grid-contributed). |
| `charge_select_stuck` | The grid charge select is on a missing option. See [The grid charge select is still on](#the-grid-charge-select-is-still-on). |

**Chargers**

| Repair | What it means and what to do |
|---|---|
| `charger_actuation_failed` | The charger refuses SEM's commands. Check its control entity and integration. See [The car does not charge](#the-car-does-not-charge). |
| `charger_stop_unenforceable` | SEM has no way to stop the charger. Give it a stop. See [The car does not charge](#the-car-does-not-charge). |
| `soc_cap_unenforceable` | SEM cannot hold the car's charge limit. Give the charger a stop or the car a state-of-charge sensor. See [The car does not charge](#the-car-does-not-charge). |
| `charger_control_entity_broken` | The charger's control entity does not work. See [A charger control entity is broken](#a-charger-control-entity-is-broken). |
| `charger_failsafe_suspected` | The wallbox restarts after SEM stops it. Set its fallback current to 0. See [The wallbox undoes SEM's stop](#your-wallbox-undoes-sems-stop-on-a-timer). |
| `charger_stop_war_stand_down` | SEM stepped back because the car kept charging. See [SEM stood down](#sem-stood-down-while-the-charger-kept-charging). |
| `charger_phase_count_mismatch` | The phase count does not match the measured draw. See [The charger draws on a different number of phases](#the-charger-draws-on-a-different-number-of-phases-than-sem-believes). |
| `keba_failsafe_active` | The KEBA failsafe is on and cuts the current. Turn it off on the KEBA. See [KEBA failsafe](KEBA_FAILSAFE.md). |
| `phase_switch_refused` | The charger refused to switch between 1 and 3 phases. Check the phase switch entity and its two values. |
| `guard_left_off` | A charger stayed off after a phase was over its limit. See [A charger was left off after the phase guard](#a-charger-was-left-off-after-the-phase-guard). |
| `old_charge_mode_names` | An automation or script uses an old charge mode name. See [An automation can no longer set the charge mode](#an-automation-can-no-longer-set-the-charge-mode). |
| `unmanaged_charger_found` | SEM found a charger it does not manage. Add it under `System › Chargers`, or ignore it if it is not a car charger. |
| `charger_device_gone` | The device behind a charger is gone. Remove the charger, or add the device back. |
| `charger_role_missing` | A charger has no entity for one role. Pick it in the charger settings. |
| `charger_role_entity_gone` | A charger's entity is gone or disabled. Pick another in the charger settings. |
| `external_write_seen` | Another party writes to a device. See [Another party writes to a device](#another-party-writes-to-a-device). |

**Loads**

| Repair | What it means and what to do |
|---|---|
| `load_current_control_wrong_unit` | A load uses current control on a watt entity. See [A load is set to current control](#a-load-is-set-to-current-control-but-its-entity-is-in-watts). |
| `load_shed_futile` | A load SEM does not control drives the peak. See [The grid peak is driven by a load](#the-grid-peak-is-driven-by-a-load-sem-does-not-control). |
| `security_devices_not_used` | A device SEM knew is a security device and left alone now. See [SEM leaves security devices alone](#sem-leaves-security-devices-alone). |
| `old_found_loads_removed` | Old automatically found devices are no longer used. See [SEM no longer uses old automatically found devices](#sem-no-longer-uses-old-automatically-found-devices). |

**Heat pump and hot water**

| Repair | What it means and what to do |
|---|---|
| `heat_pump_relay_unavailable` | An SG-Ready relay is unavailable. See [Heat pump SG-Ready relay unavailable](#heat-pump-sg-ready-relay-unavailable). |
| `heat_pump_partial_sg_ready` | Only one SG-Ready relay is set. See [Heat pump: only one SG-Ready relay](#heat-pump-only-one-sg-ready-relay). |
| `heat_pump_contact_values_missing` | An SG-Ready contact has no ON or OFF value. See [Heat pump SG-Ready contact values](#heat-pump-sg-ready-contact-values). |
| `hot_water_entity_unavailable` | The hot water control is unavailable. See [Hot water switch unavailable](#hot-water-switch-unavailable). |
| `hot_water_temperature_sensor_unavailable` | The hot water sensor is unavailable. See [Hot water temperature sensor unavailable](#hot-water-temperature-sensor-unavailable). |
| `heater_no_rise` | The tank draws power but does not warm. See [The hot water tank draws power but does not warm](#the-hot-water-tank-draws-power-but-does-not-warm). |
| `set_power_exceeded` | A load draws much more than the power you set. See [A load draws more than its set power](#a-load-draws-more-than-its-set-power). |
| `legionella_below_stop` | The Legionella target is above **Stop when**. See [Legionella cycle not running](#legionella-cycle-not-running). |
| `legionella_above_unit_max` | The tank accepts less than the Legionella target. See [Legionella cycle not running](#legionella-cycle-not-running). |

## Copy diagnostics and Diagnose

Use these when you report a problem. Both copy text to the clipboard. They change nothing.

- **Copy diagnostics:** `System › Health › Copy diagnostics`. SEM copies a short summary of its state.
- **Copy by hand:** if the browser blocks copying, a window **Copy by hand** opens with the text selected. Copy it, then paste it in your report.
- **Diagnose:** each System group has a stethoscope button, and so does **Health**. The button copies the group's data as JSON. **Health** copies all areas.
- **Home Assistant:** `Settings › Devices & services › Solar Energy Management › ⋮ › Download diagnostics` saves the same data as a file. It also holds the battery's night plan: target, reason, start level, and whether a charge is open.
