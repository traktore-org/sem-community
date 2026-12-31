<p align="center">
  <img src="https://raw.githubusercontent.com/traktore-org/sem-community/main/icon@2x.png" alt="SEM Logo" width="200">
</p>

# Solar Energy Management (SEM)

[![GitHub Release][releases-shield]][releases]
[![Tests](https://github.com/traktore-org/sem-community/actions/workflows/tests.yml/badge.svg)](https://github.com/traktore-org/sem-community/actions/workflows/tests.yml)
[![GitHub Activity][commits-shield]][commits]
[![License][license-shield]](LICENSE)
[![hacs][hacsbadge]][hacs]
[![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-ea4aaa?style=for-the-badge&logo=github-sponsors)](https://github.com/sponsors/traktore-org)

**Use more of your own solar.** SEM charges your car from surplus sun, runs the battery and heat pump in the cheapest hours, and plans the next 24 hours. It works inside Home Assistant with many inverters, batteries and chargers, and checks your power every 10 seconds. No cloud, no subscription: everything runs locally.

**SEM decides, Home Assistant measures.** SEM reads the sensors and counters Home Assistant already has. It decides when the car, battery, heat pump and loads run, and says why.

![SEM dashboard: the Now screen](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_now.png)

## What it does

- **Charges your car from surplus solar**, from 6 to 32 A. Four modes: **Sun**, **Sun + tariff**, **Now** and **Off**, and one switch for whether the home battery may help.
- **Plans the next 24 hours** with the solar forecast and your prices. The car, battery and heat pump run in the cheapest hours, and the plan says why.

  ![The Plan screen on a sunny day: sun, prices, and when the car, battery and heat pump run](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_plan_clip.gif)

- **Shares surplus by priority** between the car, heat pumps, hot water and any switch you add.
- **Starts in watch-only mode.** It shows what it would do and sends nothing until you turn it on.
- **One dashboard**: **Now**, **Plan**, **Devices**, **Insights** and **System**. It shows only the hardware you have, on a phone too.
- **Guards the grid peak** on demand tariffs, and pauses loads when the peak limit nears.
- **One place controls each charger**, so SEM never sends it two opposite commands. A charger SEM stopped for safety goes back on when there is room.
- **Loads act only when you turn them on.** A device SEM finds does nothing until you say so. Cameras, alarms and door locks are never loads.
- **Own tariff per device.** A heat pump or charger can have its own price and meter, and several can share one meter.
- **Listens to your voice and AI assistant.** Set the mode, charge until a time, set the peak limit, ask what solar saved. Turn on **Voice commands** on SEM's device page first.
- **Leaves nothing behind.** A removed charger, battery or load loses its entities. Removing SEM clears its notifications and labels.
- **Keeps charging sessions:** one list of the last 400 sessions for all chargers. Download it with **Download .xlsx** on **Insights**.
- **Guards each phase.** When a phase goes over its fuse limit, SEM stops the chargers until there is room. Off until you set it up in the **Configure** dialog.
- **About 240 entities** for your own automations in a home with a battery, one charger and a solar forecast. About 175 of them are sensors for power, prices, forecasts, the plan and devices. SEM creates only what your hardware needs: solar and a grid meter alone give about 110.
- **Works with many brands.** See [Supported hardware](#supported-hardware).

Choosing between SEM, evcc, EMHASS and openWB? See [the comparison](docs/COMPARISON.md).

## Install

**Requirements**

- **Home Assistant 2026.12.0** or newer
- HACS, or Home Assistant's own **Settings › Marketplace**
- A solar sensor and a grid sensor, both in watts. The Energy Dashboard is not required to steer your devices. But SEM's screens read kWh, money and CO₂ from **Settings › Dashboards › Energy**. SEM can add what it knows there, after your yes.
- Optional: a battery, an EV charger, a solar forecast, a dynamic tariff

**Steps**

1. In HACS, search for **Solar Energy Management** and select **Download**. Or use **Settings › Marketplace**.
2. Restart Home Assistant.
3. Go to **Settings › Devices & services › Add integration** and add **Solar Energy Management**.

[![Open your Home Assistant instance and open the SEM repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=traktore-org&repository=sem-community&category=integration)

**Beta versions.** In HACS, open SEM, select **Redownload**, and turn on **Show beta versions**. Beta releases may have rough edges. Report problems on [GitHub](https://github.com/traktore-org/sem-community/issues).

**Manual install.** Copy `custom_components/solar_energy_management/` into your Home Assistant `config/custom_components/` folder, then restart.

## Getting Started

Each step is explained in the [Quick Start](docs/QUICK_START.md).

1. **Install SEM** from HACS or from **Settings › Marketplace**.
2. **Restart Home Assistant.**
3. Go to **Settings › Devices & services › Add integration** and add **Solar Energy Management**.
4. **Confirm the sensors SEM found** (solar, grid and battery power, in watts). Choose your own if one is wrong.
5. Open **SEM-dashboard** (older installs: **Solar Energy Management**) in the sidebar. SEM made the dashboard for you.
6. **Add your EV charger** under **System › Chargers**. The wizard does not ask for it.
7. *Optional:* a **solar forecast** (Solcast, Forecast.Solar, Open-Meteo or Helios).
8. *Optional:* a **dynamic tariff** (Tibber, Nordpool, ENTSO-e or aWATTar).
9. **Turn watch-only off** when the dashboard looks right: press **Let SEM take control**, or turn off `switch.sem_observer_mode`. New installs start in watch-only mode, so **until you do this, SEM changes nothing**.
10. **Check Repairs** (**Settings › System › Repairs**) when SEM needs your attention.

The **Now** screen shows what SEM sees, what is left to set up, and one button to let SEM take control:

![First-run checklist](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_checklist.png)

---

## The dashboard

The dashboard has 5 screens, one per question.

| | |
|---|---|
| ![Now](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_now.png) | ![Plan](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_plan.png) |
| ![Devices](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_devices.png) | ![Insights](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_insights.png) |
| ![System](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_system.png) | ![On a phone](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_next_now_mobile.png) |

| Screen | What it shows |
|---|---|
| **Now** | What SEM does right now, and why. |
| **Plan** | The day as a timeline: sun, price and each planned block. |
| **Devices** | Battery, cars, heat pumps, tanks and loads. Each has its own settings. |
| **Insights** | History, charging sessions, costs and forecast accuracy. A replay of past days, when you turn it on. |
| **System** | Setup check, sources, watch-only switch, and settings as rows. |

A setting is a row. Tap a row to change it. The dashboard is in 16 languages, in each user's Home Assistant language. See [Settings: where they live](docs/SETUP_GUIDE.md#5-settings-where-they-live).

## Ask your AI assistant

Home Assistant's AI assistant can use SEM's tools. Nothing to install.

| | |
|---|---|
| ![What is SEM missing?](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_assist_missing.png) | ![Why is my car not charging?](https://raw.githubusercontent.com/traktore-org/sem-community/main/docs/images/sem_assist_car.png) |

- **Ask why:** why the battery, the car, the heat pump, hot water or another load does what it does, and whether now is a cheap hour.
- **Ask what is missing:** watch-only mode, chargers, battery, forecast, price and Repairs.
- **Set SEM up:** the assistant walks you through each step. See [AI assistants](docs/AI_ASSISTANTS.md).
- **Report a problem:** the assistant prepares a bug report with versions and recent warnings. You read it and post it yourself.
- **Change a plan** only after you turn on **Voice commands** in SEM.

Other AI apps, such as Claude Desktop or Claude Code, can use SEM through Home Assistant's **Model Context Protocol Server** integration. Connect the app to `http://<your-ha>:8123/api/mcp` with a long-lived token. The tools are named `solar_energy_management__SemWhyBattery` and so on.

## Supported hardware

The full list, with each brand's status, is in [Supported hardware](docs/SUPPORTED_HARDWARE.md). A brand marked *tested live* runs with SEM on real hardware.

**Solar inverters:** Huawei Solar, SolaX, DEYE/Sunsynk, Growatt, Sofar, Solis, Fronius, SMA, SolarEdge, Enphase, GoodWe, Tesla Powerwall, Kostal Plenticore, Sungrow, Victron, Sonnenbatterie, E3DC, GivEnergy, Fox ESS, Alpha ESS, Senec, RCT Power, KSTAR and FENECON Home. Any inverter with Home Assistant sensors can work. SEM detects the grid and battery sign conventions itself.

**Batteries:** Any battery behind a supported inverter integration, and standalone systems. Sessy (NL), Huawei LUNA2000 and Sonnen work automatically and are tested live. Tesla Powerwall reads automatically; its grid charge needs a setup step ([Setup Guide](docs/SETUP_GUIDE.md#battery-charged-by-its-operating-mode-or-backup-reserve)). SEM also finds a Marstek Venus through the Marstek Venus Modbus integration; this is new and not yet confirmed on real hardware. BYD and others: see the hardware list.

**Battery discharge control auto-detected for:** Huawei Solar, SolaX (solax-modbus), DEYE/Sunsynk (ha-solarman), Growatt, Sofar, Solis, GoodWe, SolarEdge (solaredge-modbus-multi), Enphase (IQ Battery), Tesla Powerwall, Victron, Kostal Plenticore, Sungrow

**EV chargers:** KEBA P30, Wallbox (Pulsar and others), go-eCharger (HTTP and MQTT), Fronius/go-e Wattpilot, Easee, Zaptec, ChargePoint, Heidelberg Energy Control, OpenWB 2.x, OCPP chargers (ABB Terra, Vestel, Grizzl-E and others), Ohme, Peblar Rocksolid, V2C Trydan, Alfen Eve, Blue Current, OpenEVSE, NRGkick, GARO, JuiceBox 48 and ABL eMH1. SEM also proposes a charger from its integration's own entities when the brand is not in this list.

**Heat pumps:** SG-Ready heat pumps, and pumps with a climate entity for setpoint boost. **Hot water:** water heaters and boilers exposed as a switch, climate or water heater entity. **Meters:** Shelly EM and PM, DSMR smart meters (NL and BE), HomeWizard P1, Tibber Pulse, and any Home Assistant meter with power sensors.

> **Note:** SMA and Sonnen offer no discharge limit that SEM can set. Fronius offers one as a number entity. SEM can use it, but it is not yet confirmed on real hardware.

> **Note:** KSTAR inverters work through [ha-solarman](https://github.com/davidrapan/ha-solarman) with KSTAR YAML profiles. Grid charging on KSTAR is not yet confirmed on real hardware.

## Documentation

| Guide | For |
|---|---|
| [Quick Start](docs/QUICK_START.md) | Set up SEM in about 10 minutes |
| [Setup Guide](docs/SETUP_GUIDE.md) | Each setup step, and where each setting lives |
| [Dashboard Guide](docs/DASHBOARD_GUIDE.md) | The five screens and their cards |
| [User Guide](docs/USER_GUIDE.md) | Every setting and every decision, explained |
| [Multi-Device Guide](docs/MULTI_DEVICE_GUIDE.md) | Several inverters, chargers or heaters |
| [Supported hardware](docs/SUPPORTED_HARDWARE.md) | Status of each brand |
| [AI assistants](docs/AI_ASSISTANTS.md) | Setup and questions with an AI assistant |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Symptoms, causes and fixes |
| [All guides](docs/README.md) | Tariffs, device order, PV strings and more |
| [Architecture](docs/ARCHITECTURE.md) | For developers and contributors |

## Community

- **Problems and ideas:** [GitHub issues](https://github.com/traktore-org/sem-community/issues).
- **Contributing:** read [CONTRIBUTING.md](CONTRIBUTING.md) first. Open pull requests against `develop`.
- **Dutch and Belgian readers:** articles on SEM and home energy are at [smart-energy-management.nl](https://smart-energy-management.nl).
- **Support SEM:** [![Sponsor on GitHub](https://img.shields.io/badge/Sponsor_on_GitHub-%E2%9D%A4-ea4aaa?style=for-the-badge&logo=github-sponsors)](https://github.com/sponsors/traktore-org)

## License

MIT License. See [LICENSE](LICENSE).

---

[releases-shield]: https://img.shields.io/github/release/traktore-org/sem-community.svg?style=for-the-badge
[releases]: https://github.com/traktore-org/sem-community/releases
[commits-shield]: https://img.shields.io/github/commit-activity/y/traktore-org/sem-community.svg?style=for-the-badge
[commits]: https://github.com/traktore-org/sem-community/commits/main
[license-shield]: https://img.shields.io/github/license/traktore-org/sem-community.svg?style=for-the-badge
[hacsbadge]: https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge
[hacs]: https://github.com/custom-components/hacs
