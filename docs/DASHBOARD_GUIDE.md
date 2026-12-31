<p align="center">
  <img src="../brand/icon@2x.png" alt="SEM Logo" width="120">
</p>

# Dashboard Guide

The SEM dashboard has five screens: **Now**, **Plan**, **Devices**,
**Insights** and **System**. It is the only SEM dashboard. It shows only the
hardware you have. For daily use and settings, see the [User Guide](USER_GUIDE.md).

## Contents

1. [Open the dashboard](#open-the-dashboard)
2. [Now](#now)
3. [Plan](#plan)
4. [Devices](#devices)
5. [Insights](#insights)
6. [System](#system)
7. [Card reference](#card-reference)
8. [Themes](#themes)
9. [Phone](#phone)
10. [Required HACS Cards](#required-hacs-cards)
11. [Coming from the classic dashboard](#coming-from-the-classic-dashboard)
12. [Language](#language)
13. [Troubleshooting](#troubleshooting)

---

## Open the dashboard

- The dashboard is built on first install. It is called **SEM-dashboard** in the sidebar (older installs: **Solar Energy Management**).
- To build it again: **Developer tools > Actions**, run `solar_energy_management.generate_dashboard`,
  then hard-refresh the browser (Ctrl+Shift+R).
- Each screen has its own address, for example `/sem-next/now`. The links between screens work from any address.

---

## Now

![Now screen](images/sem_next_now.png)

What SEM is doing right now, and why.

- **Get SEM working**: the setup checklist, at the top until setup is done. See [sem-setup-checklist-card](#sem-setup-checklist-card).
- **Power now**: sources above, uses below. Tap the bar for the numbers. The panel that
  opens has **List** and **Flow**. The list names each source and today's kWh.
  The diagram is the illustrated flow: panels, house, battery, grid and car
  ([sem-system-diagram-card](#sem-system-diagram-card)). SEM keeps your choice in
  this browser.
- **So far today**: solar, house, car and grid in kWh, with a small chart, and the
  two shares **Self-use** and **Own supply**.
- **Coming up**: what the plan does next.
- **Your devices**: one chip per device. A tap opens **Devices**.
- **Why now**: one line per device, with its reason.
- **Money**: bought and saved, the price now, and the next cheap window.
- **Signals**: tip, best surplus window, peak, CO₂ and weather.

A sensor that is missing leaves its row out.

---

## Plan

![Plan screen](images/sem_next_plan.png)

The plan as one timeline. Pick **Today**, **Next 24 h** or **Tomorrow**.

- The price line shows cheap and dear hours, in 15-minute steps if your tariff
  has them. The scale starts just below the cheapest price, so small steps show.
  The labels give the real prices. Past and coming hours both include your
  taxes and fees.
- The sun forecast is a curve. Its label shows what your panels made today and
  the forecast, each with its own word.
- Each device has its own line. Blocks show planned runs. A dashed block is a first
  look at tomorrow and can still change. Tap a block for its reason.
- Past hours show what was measured, one bar per hour: battery charge, battery
  to the house, power bought from the grid, and each car. A taller bar is more
  kWh. An empty dashed block is what was planned for that time.
- **Why this plan**: one line per planned device.
- **Per device**: **Skip this run**, **Charge now** (full power until the plan's next
  block) and **Charge by** for a car, **Back to plan** while a change runs, and
  **Sell** for the battery.
- **Expected**: cost, savings, and the battery level at the end of the plan.
  **Plan drives devices** lets SEM follow the plan. **Replan** makes a new plan.
- **Decisions today**: the log with a device filter. Each charge start has its own
  row and time.

On a phone the timeline fits the width. It never scrolls sideways.

---

## Devices

![Devices screen](images/sem_next_devices.png)

Every charger, battery and load, in priority order.

- Each card shows rank, name, state, live kW and, for a load, a configure button.
- **Reorder** moves cards by drag or with the arrows. **Done** saves the order.
- Above the list: surplus, active devices, the 15-minute peak, the limit
  (**Peak limit** and **Peak limit level**), the month peak and what SEM can switch off.
- **Add a device** adds a load. Devices listed in Home Assistant's Energy settings
  under **Individual devices** appear by themselves.

When the app still runs a card from before an update, every screen shows
**SEM was updated. Reload this page to use the new version.** with a **Reload** button.

**Charger**: one mode control (Sun, Sun + tariff, Now, Off), the switch **May the
battery help the car?** (the only battery-help switch: with spare sun after the
house, above the battery's may-help level, tonight's house need kept; at night only
when the spare sun needed is 0), and for **Now** its end (the plan, a time, or until full).
Then the target bar (**At least**, **Up to**). It counts this charger's energy
today, the same number SEM uses for what is left, and says it in words: "6.8 of
at least 10 kWh · 3.2 kWh to go". The bar runs up to the **Up to** the card shows.
Then **Charge by**, **Pause**, sessions and lifetime. 
**Battery**: mode, what it does now and next, the three levels, and the help levels under "Used when a charger allows battery help."

**Load**: one mode control and **Boost for**. With **Off** or **Peak only**, SEM does not
use the goals you set, and the card says so. A load does nothing until you set
its mode; new loads start at **Off**. Until then its card reads **Not controlled —
turn on**. Security devices (camera, alarm, door lock, siren) are never listed or
offered.

**Heater**: the four questions. See
[A heater's four questions](USER_GUIDE.md#a-heaters-four-questions).
An air conditioner also has **Heats or cools**: Heat, Cool or By outdoor forecast.

Every card starts folded on a phone. The state label is the one-line summary.

---

## Insights

![Insights screen](images/sem_next_insights.png)

How it went.

- One period for every chart: **Today**, **Yesterday**, **Week**, **Month**, **Year**.
- Tabs: **Energy**, **Power**, **Battery**, **Car**, **Money** and **Forecast**. **Replay** shows when
  **Simulation tab** is on. It is off by default.
- Tap or move across a chart to read one bar.
- **Money** shows the average price paid, when the tariff gives it.
- **Forecast**: the solid line is the sun you got, the dotted line the sun expected.
  For **Today** the dotted line runs to the evening.
- **Car** lists the charging sessions. **Download .xlsx** names each charger as you
  named it. Its id is in the last column, `charger_id`.
- **Replay** runs the simulation. See the [User Guide](USER_GUIDE.md#replay-simulation).

### Where the numbers come from

SEM decides, Home Assistant measures. The screens read the energy numbers from
Home Assistant: the counters in **Settings → Dashboards → Energy** and their statistics.
SEM can steer without those settings. The screens cannot show these numbers without them.

| Number | Source |
|---|---|
| kWh of solar, grid import, grid export, battery in and out (today, month, year) | Home Assistant's counters. Today is live: the counter now less its value at midnight. The running hour is in it. Home Assistant's own Energy dashboard shows finished hours only, so it can read a little lower. |
| Bought and earned | Home Assistant's cost and compensation, when the Energy settings have a price. Else kWh × the price of the hour. |
| House use, energy by source, self-use, own supply, saved, CO2 | Worked out on the screen, hour by hour, from those counters. |
| The price of an hour | The price entity of the Energy settings. Else SEM's price sensor. Before those began: what Home Assistant booked per bought kWh. |
| Car kWh, car energy by source, charging sessions | SEM. Only SEM knows why the car charged when it did. |
| Lifetime savings, payback | SEM. The prices from before SEM ran are not in Home Assistant. |
| kg CO2 per kWh | SEM: the fixed value, or your live sensor. |
| Power in watts, the plan, reasons, modes | SEM. |

A counter that is missing in the Energy settings leaves its rows empty. The screen then
shows **Set up in System › Setup check**; the **Energy dashboard** block there adds it.
When a cost or a saving has no price at the start of a period, the screen says from which day it counts.
The first time, the year's figures take a moment. Your browser then keeps each closed day for up to 30 days.
The last seven days are always read again.
More than 100 kWh for each hour since the last reading, or a counter that falls, is a jump in Home Assistant's data. The screens leave that hour out and name the day.
Flows and savings are worked out per hour, so they can differ a little from older values.

---

## System

![System screen](images/sem_next_system.png)

Is everything connected, and where to change a setting.

- **Health**: a row for each source that needs a check, with its value and age. Tap
  **sources OK** to see the others.
  The **watch only** switch is here. **Copy diagnostics** and **Diagnose** are here too.
- **Setup check**: what is set up, what SEM reads right now in watts, and buttons to
  turn a wrong grid or battery direction around.
  Its **Energy dashboard** block lists what SEM knows that Home Assistant's Energy settings do not have yet.
  **Add** (admins only) shows what will be written and asks first. SEM only adds; it never changes or removes an entry.
- **Hardware**: tap it for **Detected hardware**: what SEM found, and what it could not map.
- **What SEM held back**. In watch only it is **What SEM would do**.
- Seven groups of settings. Each group is a short text and then rows. See the
  [User Guide](USER_GUIDE.md#settings).
- **All settings**, the switch at the top, shows the rest.
- Changes collect. **Apply** at the bottom saves them together.

---

## Card reference

Each card has its own section. The heading is the card's element tag, so the
help link in the card editor lands on it.

#### sem-next-now-card

The **Now** screen. See [Now](#now).

#### sem-next-plan-card

The **Plan** screen. See [Plan](#plan).

#### sem-next-devices-card

The **Devices** screen. See [Devices](#devices).

#### sem-next-insights-card

The **Insights** screen. See [Insights](#insights).

#### sem-next-system-card

The **System** screen. See [System](#system).

#### sem-setup-checklist-card

![Setup checklist](images/sem_checklist.png)

Top of **Now** until setup is done. In watch only it shows **Let SEM take
control**. That button asks first, then turns watch only off. **Hide** folds
the list in this browser.

#### sem-simulation-card

The Replay tab on **Insights**. See the [User Guide](USER_GUIDE.md#replay-simulation).
It appears when **Simulation tab** is on, under **System > Notifications and more**.

#### sem-system-diagram-card

The illustrated power flow: drawn solar panels, house, battery, grid pole and
car charger, with animated sparks along each path and a sun that moves with the
time of day. It sits in the **Power now** panel of **Now**: tap the bar, then
choose **Flow**. **List** stays the default and SEM keeps your choice in this
browser.

- A line moves only while power flows, toward where it goes.
- The car shows its charge beside its state ("Connected · 64 %"). With more than
  one charger it shows none, because no single car is "the" car. SEM models one
  car per charger, so if two cars share one charger the figure can belong to the
  other car (see [the limits for chargers](KNOWN_LIMITATIONS.md#chargers)).
  Set `show_ev_soc: false` to hide it.
- A sensor that is missing shows "—", never an error card.
- Tap a node for that sensor's history.

You can also place it on your own dashboard:

```yaml
type: custom:sem-system-diagram-card
entity_prefix: sensor.sem_
show_ev_soc: false
```

#### sem-retired-card

A card of the classic dashboard, placed on your own dashboard, shows one line:
"This SEM card was retired. Use the SEM dashboard." with a link. Remove the card to clear it.

---

## Themes

- The dashboard follows Home Assistant's theme, in light and dark.
- The energy colours are the same on every card and chart:

| Source | Colour |
|---|---|
| Solar | Orange `#ff9800` |
| Grid import | Blue `#488fc2` |
| Grid export | Purple `#8353d1` |
| Battery charge | Pink `#f06292` |
| Battery discharge | Teal `#4db6ac` |
| Home | Cyan `#5BC8D8` |
| Car | Green `#8DC892` |

---

## Phone

- Layout works at phone width with no sideways scrolling.
- Device cards start folded. The state label is the summary.
- The Plan timeline fits the screen width.
- Long choice lists become one chip. Tap it to open a picker.
- The Replay days sit in one row. Swipe them sideways.

![Now screen on a phone](images/sem_next_now_mobile.png)

---

## Required HACS Cards

**None.** Every card on the dashboard is bundled with the integration. No card install is needed.

---

## Coming from the classic dashboard

The classic dashboard had nine tabs. It is gone. On the first start after the
update, SEM looks at it once:

- **You never edited it**, and the SEM dashboard exists: it is removed.
- **You never edited it**, and there is no SEM dashboard yet: it is rewritten
  as the SEM dashboard, at the same address and in the sidebar.
- **You edited it**: it stays. Its SEM cards show a link to the SEM dashboard.
  A Repair, **Old SEM dashboard is still there**, offers to delete it.

SEM cannot see who edited a dashboard. It counts a dashboard as unedited only
when every view and card is a classic one, with nothing added. In doubt, SEM
keeps it.

The service `solar_energy_management.generate_dashboard` still takes
`template: classic`. It builds the SEM dashboard and logs a warning.

---

## Language

- SEM's own text follows the user's Home Assistant profile language.
- Section titles that are built once follow the system language. Build the
  dashboard again after you change the system language.
- SEM supports 16 languages. Simplified Chinese is `zh`. Norwegian is `nb`, as in Home Assistant.

---

## Troubleshooting

| Problem | What to do |
|---|---|
| Dashboard not in the sidebar | Run `solar_energy_management.generate_dashboard`, then hard-refresh |
| "Custom element doesn't exist" | Restart Home Assistant, then hard-refresh |
| A card says it was retired | Remove the card, or open the SEM dashboard from its link |
| Blank screen after an update | Hard-refresh (Ctrl+Shift+R). On the Companion app, clear its frontend cache |
| A kWh or money value is empty | Home Assistant's Energy settings lack it. Open **System > Setup check** |
| Entity not found | Wait for the first cycle (about 10 seconds after a restart), then refresh |
| Cards show old behaviour | Hard-refresh. SEM adds `?v={version}` to each card URL |
| Mixed languages | System language and profile language differ. Set both to the same language and build the dashboard again |
