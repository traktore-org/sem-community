# SEM Setup Guide

This guide covers each setup step, and where each setting lives after setup.
For the short version, see the [Quick Start](QUICK_START.md).
An AI assistant can walk you through this: see [AI assistants](AI_ASSISTANTS.md).

- [Dashboard screens and settings](DASHBOARD_GUIDE.md)
- [Multi-inverter and multi-charger setups](MULTI_DEVICE_GUIDE.md)
- [Troubleshooting](TROUBLESHOOTING.md)

---

## 1. Requirements

- **Home Assistant 2026.12.0** or newer. Check it in **Settings › System › About**.
- **HACS**, or Home Assistant's own **Settings › Marketplace**.
- **Solar and grid power sensors** in watts. Not daily totals.
- **Energy Dashboard: not needed to steer your devices.** If it is not set up, SEM asks you for the sensors. But SEM's screens read kWh, money and CO₂ from Home Assistant's Energy settings. Without them those numbers stay empty. SEM can add what it knows, see [the Energy settings](#the-energy-settings).
- Optional: a home battery, an EV charger that Home Assistant can control, a solar forecast, a dynamic price.
- Check [Supported hardware](SUPPORTED_HARDWARE.md) for your brand before you install.

**Solar forecasts (optional):** Solcast, Forecast.Solar, Open-Meteo or Helios. A forecast lets SEM plan around tomorrow's sun. SEM installs without one.

No extra dashboard cards are needed. SEM's cards are part of the integration.

## 2. Install

1. In HACS, search for **Solar Energy Management** and select **Download**. Or use **Settings › Marketplace**.
2. Restart Home Assistant. Wait 30–60 seconds.
3. Go to **Settings › Devices & services › Add integration** and continue with step 3 below.

To test beta versions, open SEM in HACS, select **Redownload**, and turn on **Show beta versions**.

## 3. Config flow

The setup flow asks for your sensors, then one final choice. Most homes see two screens.

### Step 1: SEM found your system

![Step 1: SEM found your system](screenshots/setup-flow/01-step1-energy-dashboard.png)

This screen shows what SEM reads from the Energy Dashboard, in watts: **Solar power**, **Grid power** and **Battery power** with its charge.

1. Check the three values against your inverter or energy app.
2. If they are right, press **Submit**.
3. If one is wrong, open **Choose sensors myself**, pick the right sensor and press **Submit**. Only the sensors you change are saved.

An empty line means SEM found several sensors that could fit, such as one per battery module. SEM does not guess. Pick the sensor for the whole battery, the whole solar array or the whole meter.

### When SEM asks one more question

SEM asks more only when it cannot tell the grid direction, or cannot find a grid sensor.

**The grid direction is unclear.** SEM asks: *What is your house doing right now?*

![One question: is your house buying or sending?](screenshots/setup-flow/01a-step1-one-question.png)

| Answer | Choose it when |
|---|---|
| **Buying from the grid** | Your house takes power from the grid. |
| **Sending to the grid** | Your house gives power to the grid. |
| **This is my grid meter** | The meter reads almost 0 W, so it cannot tell. |
| **Use the other meter** | Shown only when SEM found a second meter. |
| **I don't know** | You cannot tell. SEM learns the direction over the next days. |

**No grid power sensor was found.** Pick your grid power sensor. Use a sensor in W or kW, not a kWh counter. Or press **Submit** and set it later under [Sensor source overrides](#sensor-source-overrides).

![Pick your grid meter](screenshots/setup-flow/01b-step1-pick-grid.png)

### Without the Energy Dashboard

If the Energy Dashboard is empty or has no solar or grid sensor, SEM shows **Name your energy sensors**. SEM proposes the sensors your installed integrations offer. You confirm them.

| Field | Required | Notes |
|---|---|---|
| **Solar power** | Yes | Live production in watts. |
| **Grid power** | Yes, or the pair below | One signed sensor: SEM works out which way it runs. |
| **Grid import power (optional)** and **Grid export power (optional)** | Only if there is no grid power sensor | Two positive sensors. Fill both, or neither. |
| **Battery power (optional)** | No | Live charge and discharge in watts. |
| **Battery charge % (optional)** | No | State of charge. SEM's battery zones read it. |
| **Observer mode (watch only, command nothing)** | On by default | SEM sends no commands. |

### Hardware

The last screen has one option: **Generate the SEM dashboard now**, on by default. SEM creates the dashboard, then restarts Home Assistant once.

Press **Submit**. SEM starts. The EV charger is not part of the flow. Add it later, see [EV chargers](#7-ev-chargers).

### Watch-only mode

New installs start in **watch-only mode**. SEM reads your system, builds the dashboard and shows what it would do. It sends no commands to your hardware.

- While watch-only mode is on, SEM's own settings stay editable. Actions on devices are blocked.
- Turn it off when the decisions look right. Press **Let SEM take control** on the **Now** screen and confirm, or turn off **Watch only** on **System › Health**.

## 4. Check the setup

- **Now** screen: the top banner says whether SEM only watches. The checklist lists what is left.
- **System › Health**: **Setup check** and **Hardware** rows, and the sources. The first line says *All sources OK* or names what to check.
- **Developer tools › States**: search for `sem_`. Check `sensor.sem_solar_power` (zero at night, positive by day), `sensor.sem_grid_power` and `sensor.sem_battery_power`.
- **Developer tools › Actions**: search for `solar_energy_management`. If nothing appears, the integration did not load. Check the log under **Settings › System › Logs**.

### The Energy settings

SEM decides, Home Assistant measures. The kWh, the money and the CO₂ on SEM's screens come from the counters in **Settings › Dashboards › Energy**.

1. On the SEM dashboard, open **System › Setup check**. You need to be an admin.
2. The **Energy dashboard** block lists what SEM knows and the Energy settings do not have.
3. Press **Add** on one item, or **Add all**. SEM shows what it will write. Confirm it.

SEM only adds. It never changes or removes an entry. The [User Guide](USER_GUIDE.md#set-up-the-energy-dashboard) says what SEM can add and what it cannot.

### Sensor source overrides

<a id="sensor-source-overrides"></a>

![System screen: what SEM reads right now](screenshots/setup-flow/04-sensor-sources-check.png)

SEM takes solar, grid and battery power from the Energy Dashboard first. To change one:

1. Open **System › Setup check**. **Right now SEM reads** shows the live values in watts.
2. If a direction is wrong, press **Grid direction is wrong** or **Battery direction is wrong**. SEM asks first, then turns it around.
3. If a sensor is wrong, turn on **All settings** and pick another under **What SEM reads**. Pick the meter's own sensor, not one of SEM's `sensor.sem_…` entities.

For a new sensor, SEM starts with the direction set in the Energy settings (**Standard**, **Inverted** or two sensors). See [The direction of a power sensor is in doubt](TROUBLESHOOTING.md#the-direction-of-a-power-sensor-is-in-doubt).

If an override goes unavailable, SEM keeps reading it and shows a warning on that row. It does not fall back silently.

## 5. Settings: where they live

After setup, change settings on the dashboard, not in the integration's options.

- Open **System**. Settings are grouped by topic. Each row shows its value on the right.
- Tap a row to change it. A dialog opens.
- Switch rows change on the row itself.
- **All settings**, the switch at the top right, shows the rows you rarely need.
- On **System**, changes apply together when you press **Apply** at the bottom.
- On **Devices**, rows apply at once.
- SEM asks first before a change that alters behaviour, such as flipping a sign, pausing charging or selling battery energy.

| System group | What it holds |
|---|---|
| **Health** | Setup check, hardware, source freshness, watch-only switch. |
| **How I pay** | Tariff mode, buy and sell prices, price sensors, taxes and fees. |
| **What SEM may do** | Peak limit, load management, AC limit, export guard. |
| **Battery rules** | Battery levels (read only, change them on **Devices**), discharge limit, battery wiring, charge scheduler. |
| **Chargers** | Each charger's phases, current limits, target unit and sensors. Add or remove a charger. The charge mode is on **Devices**. |
| **Heat pump and hot water** | SG-Ready contacts, boiler control, temperatures. |
| **What SEM reads** | Sensors SEM uses for solar, grid, battery and the house. The solar forecast source. |
| **Notifications and more** | Notifications, vacation mode, update interval, other options. |

Option keys for the settings above, for automations and `set_option`. Three rows are entities, not options. Set those with `switch.turn_on` or `number.set_value`:

| Row | Option key or entity |
|---|---|
| Watch only | `observer_mode` |
| Update every | `update_interval` |
| Tariff mode | `tariff_mode` |
| Buy price | `electricity_import_rate` |
| Sell price | `electricity_export_rate` |
| Buy price sensor | `dynamic_tariff_entity` |
| Sell price sensor | `dynamic_feedin_entity` |
| Classification mode | `tariff_classification_mode` |
| What the buy price includes | `import_price_basis` |
| Fee you pay to sell | `feed_in_fee_model` |
| Stop selling below | `export_value_threshold` |
| Forecast (the solar forecast source) | `solar_forecast_source` |
| Below this the battery fills first | `battery_priority_soc` |
| From this the battery may help the car | `battery_buffer_soc` |
| From this it may help fully | `battery_auto_start_soc` |
| Spare sun the battery needs to help the car | `battery_assist_min_surplus` |
| May the battery sell to the grid? | `switch.sem_battery_may_export` |
| Min solar | `minimum_solar_power` |
| Legionella temperature | `number.sem_legionella_target_temp` |
| Legionella interval | `number.sem_legionella_interval_hours` |
| Hot water solar target | `hot_water_solar_target` |

## 6. Devices

Open **Devices** to see the battery, cars, heat pumps, tanks and other loads. Each row has its own settings.

**Mode** decides what SEM does with a load. With **Off** or **Peak only**, SEM does not use the goals and the step-down you set. The device says so.

| Mode | What SEM does |
|---|---|
| **Off** | Never touches the device. |
| **Peak only** | Pauses the device at a grid peak. Your own automation runs it. |
| **SEM runs it** | Starts and stops the device on solar surplus. |
| **SEM runs it, battery may help** | As above, and by day the house battery may help. |

A new device starts in **Off**. Drag rows to change the priority. Priority decides which device gets surplus first.

### Add a device

1. Open **Devices** and press **Add a device**.
2. Enter a **Name**.
3. Choose a **Switch SEM turns on and off**, or choose **Measured, without a switch** if SEM can only read its power.
4. Optional: add a **Power sensor** and the **Power when on, W**.
5. Press **Add**.

Devices that Home Assistant's Energy settings measure under **Individual devices** appear here by themselves. Every device starts at Mode **Off**: SEM controls it only after you turn it on.

A heat pump or hot water tank you added in SEM appears once, also when the Energy settings list the same Home Assistant device.

Security devices (with a camera, alarm, lock or siren) are never listed and never offered.

A device with its own meter and price has a **Device tariff** row.

## 7. EV chargers

The EV charger is not part of the setup flow. Add it after setup:

- **System › Chargers › Add charger**, or
- Press **Use it** on the **Now** checklist, when SEM found a charger.

SEM fills in what your charger's integration offers. Check each value. A field SEM cannot fill stays empty.

| Field | What it is |
|---|---|
| **Current control entity** | The number entity that sets the current in amps. |
| **Start/stop entity** | A switch or button that starts and stops the charge, if the charger needs one. |
| **Connected sensor** | Reports that the car is plugged in. |
| **Power sensor** | Charging power in watts. |
| **Car charge level sensor** | Optional. The car's own charge in percent. |

Some fields are set only in **Settings › Devices & services › Solar Energy Management › Configure**: `ev_charger_service`, `ev_charger_service_entity_id`, `ev_charging_sensor`, `ev_current_sensor`, `ev_total_energy_sensor` and `vehicle_range_entity`.

### Charge modes

Each charger has a **Charge mode**, and one switch: **May the battery help
the car?** The default is **Sun + tariff** with battery help on.

| Charge mode | What it does |
|---|---|
| **Sun** | Spare sun only. **At least** comes from the grid at night. With battery help, the house battery adds above its buffer. |
| **Sun + tariff** | Spare sun by day. Buys **At least** in the cheapest hours: at night, in a cheap hour, or with thin sun when that is cheaper. Pauses in peak hours. Set your import and export price. |
| **Now** | Full power until its end: the plan's next block, a time you pick, or when the car is full. |
| **Off** | SEM sends no commands to the charger. |

`select.select_option` takes only the four names. SEM's own `set_option`
service still takes the six older ones, and a Repair names any automation
that uses them. The [User guide](USER_GUIDE.md#pick-a-charge-mode) has the
table.

### Charge target

- **At least** is the amount SEM guarantees by the charge-by time.
- **Up to** is the most that solar may add.
- The target is kWh, or a percentage if the car reports its state of charge.
- **Charge by** is the time the car must be ready.

## 8. Battery

### Battery rules

On the battery card on **Devices**, set the levels. **System › Battery rules** shows them read only, with a link there.

| Row | What it does |
|---|---|
| **Below this the battery fills first** | Priority level (default 30 %). All spare sun goes to the battery. The car waits. |
| **From this the battery may help the car** | Buffer level (default 70 %). Below it the battery stays for the house. |
| **From this it may help fully** | Auto-start level (default 90 %). Still only with enough spare sun. |
| **Spare sun the battery needs to help the car** | Spare sun after the house before the battery helps (default 1200 W). 0 = it may also help at night. |

Set **May the battery sell to the grid?** on the same card. These levels are used when a charger allows battery help: that switch, **May the battery help the car?**, is on each charger.

Each battery has a mode: **Auto**, **Self-consumption only**, **Force charge**, **Force discharge**, or **Off (hands-off)**. With **Off**, the inverter manages the battery on its own.

### Battery charge scheduler

The scheduler charges the battery from the grid in cheap hours, before a day with little sun. It runs only when the price makes it pay: the charge must cost less than the power it replaces, after losses.

It is off by default. Turn it on under **System > Battery rules**: turn on **All settings**, then **Scheduler**. **Charge the battery in cheap day hours** needs it on too.

The same list has **Keep the battery full until cheap hours end** and **Keep the battery for the peak limit**. Both are off by default. See the [User Guide](USER_GUIDE.md#battery).

It needs price data and a battery that SEM can charge from the grid. Without a solar forecast, SEM counts solar as 0.

If the cheap hours tonight are too few to fill the battery, SEM charges only in them. It leaves out the rest, because it costs more than it saves. The plan says so.

### Battery charged by its operating mode or backup reserve

Some batteries have no single **charge from the grid** switch. For these, SEM sets up to three entities and puts the old values back when the charge stops.

SEM looks for the grid-charge select and the discharge-hold select by their options. When it finds one, **System > Hardware** offers it with **Use this**, and that saves the right option too.

| Field | What to set |
|---|---|
| **Grid-charge select** | The select that changes how the battery runs. |
| **Option that charges from the grid** | The option in that select that charges. |
| **Charge target level entity** | A number that holds the level to charge to, such as a backup reserve. |
| **Charge switch** | A switch that must be on for a grid charge, such as "allow grid charging". |

With the select and option set, SEM charges through them. Some inverters have only the select. The charge target and the charge switch show only with one battery, because two packs cannot share one stop.

Tesla Powerwall example: the select is the operating mode, the target is the backup reserve, and the switch is "allow grid charging". Each value is saved before SEM changes it. If Home Assistant stops during a charge, SEM puts the values back when it starts again.

### Battery held through a mode select

Some inverters have no number that limits discharge, only a mode select. One option stops the battery giving, and the house runs from the grid.

| Field | What to set |
|---|---|
| **Discharge-hold select** | The mode select. |
| **Option that stops discharge** | The option that keeps the battery, such as `Utility`. |

Turn on **House sink** under **System > Battery rules** (the switch **House as a battery sink**). SEM then keeps the battery in cheap hours for the dear hours that follow (a small battery also in mid-priced hours, for the dearest ones), and puts the select back after. A hand change is left alone. SEM writes the select at most 12 times a day for holds and checks that the hold works. A planned grid charge still runs after that.

Some inverters charge from the grid only in this mode. So a grid charge also sets the hold option, and the next normal cycle puts the mode back.

## 9. Heat pump and hot water

### What is SG-Ready?

SG-Ready is a German standard for heat pumps. Two relay contacts give the pump four states:

| State | Contact 1 | Contact 2 | What the heat pump does |
|---|---|---|---|
| 1 — Blocked | On | Off | Uses less power on a utility block. |
| 2 — Normal | Off | Off | Normal operation. |
| 3 — Boost | Off | On | Heats more now. |
| 4 — Force on | On | On | Uses as much power as it can. |

This is not a 2-bit count. State 1 is `1:0`, and state 2 is `0:0`. Do not read the states as binary numbers.

SEM sets Boost when there is moderate spare sun, and Force on when there is a lot. Force on is for spare sun only: on cheap grid power, on the battery or after **Run now**, SEM sets Boost. If the pump does the opposite, turn on **Invert contacts** under **System > Heat pump and hot water**. Do not swap the contacts.

### Contacts

- **SG-Ready contact 1** and **SG-Ready contact 2**: the switch, or another entity that holds a value (`text.`, `number.`, `select.`, or an `input_` helper).
- For a contact that holds a value, set **Contact 1 — ON value** and **Contact 1 — OFF value**. SEM writes these values as they are. Set the same for contact 2.
- Some pumps take a service call instead. Set the service and its JSON data. The data can use `{state}`, `{relay1}` and `{relay2}`. If you set a service, SEM does not touch the contacts.
- Optional: a **Climate entity**, to raise the setpoint when there is spare sun, and a **Power sensor**.

### Hot water boiler

Set up the boiler on **System › Heat pump and hot water**: the **Boiler control entity**, an optional **Temperature sensor**, and the **Hot water solar target**.

Then open the boiler's row on **Devices**. It asks four questions:

| Question | Row |
|---|---|
| Which temperature SEM keeps? | **Keep at** |
| Below which temperature SEM heats at once, at any price? | **Never colder than** |
| How hot may free sun heat it? | **With spare sun, heat up to** |
| May SEM buy power for it? | **May SEM buy power for it?** (No, sun only, or Yes, in cheap hours) |

For the legionella cycle, set **Legionella temperature**. Set **Legionella interval** to the most hours allowed between two cycles.

## 10. Tariff and prices

Open **How I pay** on **System**. Turn on **All settings** to see every row.

| Row | Choices or meaning |
|---|---|
| **Tariff mode** | **fixed**: one buy and one sell price. **dynamic**: an hourly price sensor. **by schedule**: a Schedule helper with peak hours. |
| **Buy price**, **Sell price** | Your prices per kWh. Used for costs and savings. |
| **Buy price sensor** | A sensor whose state is the current buy price per kWh. |
| **Sell price sensor** | A sensor with the sell price. Optional. |
| **Classification mode** | **by price range** (default): cheap and expensive are relative to today's prices. **fixed thresholds**: your own cheap and expensive limits. |
| **What the buy price includes** | **All-in (taxes included)**: the price already has taxes. **Spot price incl. VAT** or **Spot price (no taxes)**: SEM adds what is missing: markup, energy tax and VAT. |
| **Preset** (taxes and fees) | **None**, **Netherlands from 2027**, or **Custom**. |
| **Fee you pay to sell** | **None**, **Per kWh** or **Tiers by kWh per year**. |

Any price sensor works if its state is the current price per kWh. For a day-ahead curve, the sensor can also expose `raw_today` and `raw_tomorrow`. SEM reads them to find the cheap hours. A map of hour to price also works, such as `today_prices: {0: 0.52, 1: 0.48}` from Energy Hub Poland.

Tiered tariffs, such as Spain's 2.0TD or US time-of-use, are covered in [Tariff models](TARIFF_MODELS.md).

## 11. Solar forecast

Open **What SEM reads** on **System**, turn on **All settings** and set **Forecast**. In the Configure dialog this is **Solar forecast source**.

- **Auto-detect** uses the first one installed, in this order: Solcast, Forecast.Solar, Open-Meteo, Helios.
- Or pick one of the four. SEM then uses that one, and falls back to auto-detect only if it is no longer installed.

SEM reads these four forecast integrations only. A forecast integration that is not on this list is not supported yet.

## 12. Load management

**Load management** is a switch under **System › What SEM may do**, with **All settings** on. It is off by default. When it is on, SEM keeps the house under your grid peak limit. It pauses devices whose mode is not **Off**.

If your grid operator switches devices off by a signal, connect that signal as the **Operator relay** under **System › What SEM may do**. For a device that the operator's relay switches itself, turn on **Behind the grid operator's relay** in that device's settings. SEM then does not plan that device.

## 13. Language

SEM follows the language in each user's Home Assistant profile. SEM has 16 languages. To change yours, open your profile in the sidebar and select **Language**.

## 14. Problems and questions

**My sensors show unavailable.** Check that the inverter is online and that the sensors in **Settings › Dashboards › Energy** report values. Then check **System › Health**.

**A device turned off by itself.** Check its mode on **Devices**. A device in **Peak only** is paused at a grid peak. **Why now** on **Now** says what changed and why.

**SEM sent a command to a device you do not want it to control.** Set that device's mode to **Off**. SEM then sends it nothing.

**Two Home Assistant instances.** Turn on watch-only mode on the second instance. Then only one instance sends commands.

**My car is connected but not charging.** The **Now** screen and the **Plan** screen say why. For example, the battery may be below its priority level, or the car may already be at its target.

**A kWh or money value is empty.** Home Assistant's Energy settings lack a counter or a price. Open **System › Setup check**, block **Energy dashboard**.

**SEM uses too much CPU.** Raise **Update every** under **Notifications and more**. The default is 10 seconds.

**Debug logging.** Add this to `configuration.yaml`, restart, and look under **Settings › System › Logs**:

```yaml
logger:
  logs:
    custom_components.solar_energy_management: debug
```

## 15. Remove SEM

1. Go to **Settings › Devices & services › Solar Energy Management**.
2. Open the three-dot menu and select **Delete**.
3. Restart Home Assistant.
4. In HACS, open **Integrations**, find SEM and select **Remove**. If you installed it by hand, delete the `custom_components/solar_energy_management/` folder.

SEM's entities are removed. Your Energy settings and hardware sensors are not changed. The history and the SEM dashboard stay. To remove them too, see [Removing SEM](USER_GUIDE.md#removing-sem) before you start.
