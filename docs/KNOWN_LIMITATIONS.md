# Known limitations

What SEM does not do today, and the way around it. Problems with a fix
are in [TROUBLESHOOTING.md](TROUBLESHOOTING.md). EV charge rules are in
[EV_CHARGING_LOGIC.md](EV_CHARGING_LOGIC.md).

## Setup

| Limit | Way around |
|---|---|
| One SEM entry per Home Assistant instance. | Change settings on the one entry. |
| Without Home Assistant's Energy settings, SEM steers your devices, but its screens show no kWh, money or CO₂. | Open **System › Setup check**. SEM can add the sensors you set in SEM. |
| SEM cannot add everything to the Energy settings. Home Assistant needs one kWh counter for each direction, and SEM offers no battery level or size with two batteries. | Add the missing entry by hand. |
| A system with no recognised sensors gets plain entity pickers only. | Pick the entities by hand. |
| A recognised brand is a proposal. Nothing is bound until you confirm it. | Confirm it on **System › Hardware**. |
| A service SEM cannot fill in is listed, not offered. | Wire it by hand, as the note says. |
| Brands added from their source are "implemented", not "tested live". | See [SUPPORTED_HARDWARE.md](SUPPORTED_HARDWARE.md). |

## Chargers

| Limit | Way around |
|---|---|
| A charger with no current entity and no start/stop entity is monitored only. | Add the entities on System › Chargers. |
| Some chargers only report, such as the Tesla Wall Connector. SEM cannot start or stop them. | With one car integration that controls its own charging, SEM can drive the charger through the car. See [Supported hardware](SUPPORTED_HARDWARE.md#how-sem-finds-a-charger-it-has-no-row-for). |
| One car per charger. Two cars on one charger make % targets and the virtual SOC wrong. | Use a kWh target. Taper detection still stops a full car. |
| Without a car charge-level sensor, the % target uses an estimate. | Set the car charge-level sensor on the charger. |
| Now from **Charge now** ends at the plan's next block, after 8 hours at most. With no plan, it ends after 2 hours. | Pick a time or **until full** on the charger. |
| The Repair for old charge-mode names reads your automations, scripts and packages, also those Home Assistant did not load. It cannot see an option name built from pieces in a template. | Search your files for `select.sem_charger_` and check those by hand. |
| A charger another app controls ("yield" mode) gets only a stop from the phase guard, unless its **lower the current before the phase guard stops** switch is on. Then the guard lowers its current first, down to the charger's minimum, and gives it back when every phase has room. It needs a current number entity (most chargers have one). | Turn the switch on under **System › Chargers**, **All settings**. |
| The guard does not lower a charger again for 30 minutes after the app that runs it raised the current back. Over the limit it stops the charger as before. | Let one app own the current, or raise the phase limit. |
| Phase switching is off by default. | Turn on "Phase switching" for that charger on System › Chargers. |
| A plug sensor that says off while the charger draws power. SEM treats the car as connected and logs it. | Fix the plug sensor in the charger's integration. |
| KEBA can restart itself about 10 minutes after a stop, at its fallback current. | See [Your wallbox undoes SEM's stop](TROUBLESHOOTING.md#your-wallbox-undoes-sems-stop-on-a-timer). |
| KEBA can start by itself after plug-in. SEM stops it within one cycle (about 10 s). | Unplug the car when you do not want charging. |

## Battery and inverter

| Limit | Way around |
|---|---|
| Discharge limit needs a writable `number` entity. Without it SEM cannot cap discharge. | Pick the discharge entity on System › Battery rules. |
| Battery assist needs a surplus of 0 to 5000 W (default 1200 W). A large array cannot require more than 5000 W. | Set a lower value. |
| The battery can give the car energy that the grid then refills, for a few seconds while it ramps. | Normal. The daily total stays small. |
| Export guard refuses a fixed feed-in tariff. It works only with a dynamic feed-in price. | Pick a **Sell price sensor**. |
| Export guard needs a control. Deye uses its System Work Mode select. Other brands need a writable export-limit `number`. | Enable the control. A brand with neither is refused with a reason. |
| SEM does not follow grid events from an aggregator (VPP). | A Home Assistant automation can do it: set the battery mode and the charge mode when an event starts and ends. |
| Battery export arbitrage is off by default. It sells stored energy, which some contracts forbid. | Check your contract first. See [BATTERY_EXPORT_ARBITRAGE.md](BATTERY_EXPORT_ARBITRAGE.md). |
| With **May the battery sell to the grid?** off, `sensor.sem_flow_battery_to_grid_power` should stay near 0 W. | If it does not, check the battery mode. **Force discharge** sells. |
| Battery charge pacing was removed; an inverter's own charge limit can do this. | Set the charge limit on the inverter. |
| Keep the battery full until cheap hours end: with no solar forecast, SEM keeps the battery full in cheap hours. | Set up a forecast, or turn the switch off. |
| It keeps the battery at its level rounded down to 5 %, so a battery at 77 % is kept at 75 %. | Normal. |

## Forecast and spending

| Limit | Way around |
|---|---|
| Forecast features need a forecast source: Solcast, Forecast.Solar, Open-Meteo or Helios. | Install one. "Auto" uses the installed one. |
| After a restart, the battery, car and load plans wait up to 10 minutes for the solar forecast. The saved plan runs meanwhile. Homes with no forecast source do not wait. | None needed. |
| Forecast-led battery spending shows *Learning* until 5 nights of battery history exist. | Use *Rebuild from history* on the battery card. |
| Prices come from one tariff model: fixed, dynamic or by schedule. SEM does not read the tariff from the utility. | Type the rates, or the price entity. |
| Critical peak events and block tariffs are not modelled. | See [TARIFF_MODELS.md](TARIFF_MODELS.md#what-each-model-gets). |
| The simulation on Insights is an estimate. | Read it as a trend, not a bill. |
| The numbers on Insights are only as good as Home Assistant's counters. An hour with a jump in a counter is left out. | The screen names the day. Correct the counter in Home Assistant. |
| HA's Energy Dashboard counts a device with its own tariff at the house price. | Read that device's cost in SEM. |
| Thin sun plus grid (Sun + tariff) runs only when it costs less than tonight. You may rarely see it live. | Read the car card's reason; it says why the car waits. |
| A meter inside another own meter (nested meters) is not supported. A second meter must sit beside the main one. | Give each device its own meter, or share one meter as a whole. |

## Loads and peak

| Limit | Way around |
|---|---|
| Peak guard controls only the loads SEM controls. Other loads still draw. | Add the load as a device with a switch. |
| The peak guard stops at the charger's minimum current. A slot can overrun if the house alone is above the limit. | Set a higher grid limit on Devices. |
| A load nobody turned on is not controlled. It shows "Not controlled — turn on". | Turn it on in its Devices card. |
| A load that needs a switch is monitored only if it has none. | Add a switch, or use *Control it* on Devices. |
| A load runs on solar unless you allow more. On a dark day its daily target is missed. | Set **Finish overnight from** to Battery or Grid. Or use *Peak only* and your own automation with `binary_sensor.sem_surplus_available`. See [MULTI_DEVICE_GUIDE.md](MULTI_DEVICE_GUIDE.md#use-the-surplus-signal-in-your-own-automation). |
| SEM does not run an appliance before a deadline. | A Home Assistant automation can do it: start the appliance when `binary_sensor.sem_surplus_available` is on, or at a set time. |
| A camera, alarm panel, siren or lock is never a load. A service mapping with one of those domains is refused. | Use your own automation for it. |
| With Mode *Off* or *Peak only*, SEM does not use the goals and the step-down you set on a device. | Choose *SEM runs it*. |
| The grid operator's relay is the hard stop. SEM follows its limit, but only for loads it controls. | Mark a device *Behind the grid operator's relay*. |

## Energy counters

| Limit | Way around |
|---|---|
| A daily counter never steps back. If a meter reports late at the end of the day, the day can end up to about 0.1 kWh above the meter. The row's `yesterday_ended_above_meter_kwh` attribute shows by how much. | None needed; the next day starts from the meter again. |
| The live base load (`sensor.sem_true_baseload_power`) is a two-minute average, so it follows a real change about a minute late. | Use the daily base load for totals. |
| A counter drop over 0.1 kWh is shown as it is. It is a correction from the meter. | Nothing to do. |
| The net cost in the evening summary can be negative on a day with export. | Normal: the grid paid you more than you paid. |
| A hard crash, such as a power cut, can lose up to 5 minutes of counters. | They continue from the last save. |

## Battery charge in cheap day hours

The day charge counts the sun the dear hours AFTER the cheap day window get.
Sun that fills the battery BEFORE the window is not counted, so on a sunny
morning the charge can be a little larger than needed. It still buys only in
hours where a stored kWh pays. With no solar forecast, no sun is counted: the
charge may be larger than needed, and what is left lowers the night charge.
