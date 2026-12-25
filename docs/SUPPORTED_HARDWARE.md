# Supported Hardware

> **Generated** from `consts/hardware_matrix.py` by `scripts/generate_hardware_doc.py` — edit the matrix, not this file. CI enforces it (#814, asked for in #806).

**What the status means:** ✅ *tested live* = confirmed on real hardware by a reporter or on the maintainers' own systems (the evidence column cites the source). 🧩 *implemented* = code and CI tests exist, or someone names the device without a confirmation we can point at — no live proof yet. 📥 *requested* = an open issue asks for it.

**Reading the evidence column:** `#NNN` is a GitHub issue, `disc. NNN` a Discussion, and the name in brackets is the person whose system it ran on — thank you, all of you. Everything marked ✅ traces back to one of those threads.

**Sign patterns** (grid × battery conventions) are the families verified in `tests/test_split_grid_integration.py`; `ED` rows are handled generically through the HA Energy Dashboard mapping with automatic sign detection.


## Solar inverters / battery systems

| Brand | Integration | Pattern | Discharge control | Status | Evidence |
|---|---|---|---|---|---|
| DEYE / Sunsynk | `ha-solarman` | ED | yes | ✅ tested live | #554/#573 (hrdilshan) Deye Cloud 5 kW; #749 / disc. 103 (praun) Sun12k over ESPHome Modbus; #807 Deye 12 kW |
| Enphase | `enphase_envoy` | B | yes | ✅ tested live | #352 (markmacseventynine) 3-phase Envoy grid polarity; #583 (nicoziptous) IQ 5P battery temperature |
| FENECON Home | `HA Energy Dashboard` | ED | — | ✅ tested live | #802 (HorizonKane) Home 11 read through the Energy Dashboard mapping — values reconciled, install confirmed |
| Fronius | `fronius` | B | declared, unconfirmed | ✅ tested live | #551-#613 (ebnerjoh) Verto 15.0 Plus + Fronius storage + Smart Meter TS 65A-3, a multi-issue live arc; discharge limit: core number `battery_discharge_power_limit` (declared upstream, unconfirmed live) |
| GoodWe | `goodwe` | C | yes | ✅ tested live | #174 (MRAK96) ESA + battery stack, SOC fix confirmed live; #68/#283 (Brkie) GoodWe + Easee install |
| Growatt | `growatt_server / grott` | E | yes | ✅ tested live | #378 / disc. 103 (RienduPre) MOD9000TL3-X + MIC2500TL-X; #732 (bjpo-abelco) Growatt grid+battery with SMA strings |
| Huawei Solar | `huawei_solar` | A | yes | ✅ tested live | SEM production system (SUN2000 + LUNA2000) daily; three independent installs: #529, #588, #597 |
| Sessy (battery) | `sessy` | ED | yes | ✅ tested live | #378/#523 (RienduPre) multi-battery and force-charge arcs; 2 x 5 kWh under SEM with a P1 dongle (disc. 103) |
| SMA | `sma / pysmaplus` | A | — | ✅ tested live | #761 (jappish84) 8 kW hybrid + Home Manager, cross-checked against the SMA app; #628 same install, pysmaplus |
| SolarEdge | `solaredge-modbus-multi` | B | yes | ✅ tested live | #691 (onkelfu) Modbus + two SolarEdge batteries — the discharge clamp was fixed and confirmed there; #763 same install, charge sessions on 2.0.0-beta.7 |
| SolaX | `solax-modbus` | D | yes | ✅ tested live | #274 cold-start fix confirmed by the reporter; disc. 103 (zlakes01) X3 G4 10 kW + 12 kWh battery |
| Sonnen | `sonnenbatterie` | C | — | ✅ tested live | #592/#593 (tlinnet) Sonnenbatterie 10 — cycle count reconciled with my.sonnen.de, confirmed live |
| Alpha ESS | `alphaess` | ED | — | 🧩 implemented | — |
| E3DC | `e3dc_rscp` | ED | — | 🧩 implemented | — |
| Fox ESS | `foxess` | ED | — | 🧩 implemented | — |
| GivEnergy | `givenergy_local` | ED | — | 🧩 implemented | — |
| Kostal Plenticore | `kostal_plenticore` | B | yes | 🧩 implemented | — |
| KSTAR | `ha-solarman (KSTAR YAML profiles)` | ED | declared, unconfirmed | 🧩 implemented | #1158 (Mikail701) KKT Kolbe HKW10NVP3, stock kstar_hybrid profile — the entity list, no live write yet |
| Marstek Venus | `marstek_modbus` | ED | declared, unconfirmed | 🧩 implemented | #1544 (ViperRNMC) Venus E on marstek_modbus: read and limited through the generic adapter; the hold over a night is not confirmed yet |
| RCT Power | `rct_power` | ED | — | 🧩 implemented | — |
| Senec | `senec` | ED | — | 🧩 implemented | — |
| Sofar | `ha-solarman` | ED | yes | 🧩 implemented | — |
| Solis | `ha-solarman` | ED | yes | 🧩 implemented | — |
| Sungrow | `sungrow` | A | yes | 🧩 implemented | — |
| Tesla Powerwall | `powerwall` | B | yes | 🧩 implemented | SEM reads SOC and power. A grid charge needs the 2.3 setup (SETUP_GUIDE, operating-mode section); #1377 (fburgod, open): the charge did not start |
| Victron | `victron / venus` | A | yes | 🧩 implemented | #621/#622 load-management fixes confirmed by a Victron GX owner, but no Victron entity ever traced; BESS ask in #809 |
| DESS Monitor / Daxtromon | `none yet` | - | — | 📥 requested | #1346 asks for it. Grid charge through a select shipped in 2.3 (fields fixed in #1362); no DESS install confirmed. SEM cannot set a discharge limit in watts, but it can hold the battery through the mode select (2.3) |
| EG4 / Flexboss | `eg4 (tbd)` | - | — | 📥 requested | #810 native EG4 Web Monitor; #689/#727 (Azlinon) a FlexBOSS 21 + 2 Wallmount pair already runs via Solar Assistant MQTT — its battery-temp misread was fixed live |
| Victron Multiplus II BESS | `victron (tbd)` | - | — | 📥 requested | #809 |

## EV chargers

| Brand | Integration | Control method | Status | Evidence |
|---|---|---|---|---|
| Easee | `easee` | service-based | ✅ tested live | #68/#283 (Brkie) with GoodWe; #415 (zlakes01) two boxes on one install; disc. 103 (praun) beside a Deye Sun12k |
| Fronius / go-e Wattpilot | `wattpilot` | number entity | ✅ tested live | #802 (HorizonKane, ha-wattpilot fork — confirmed working) |
| GARO | `garo_wallbox` | switch + number entity (6 A floor) | ✅ tested live | #700/#748 (jappish84) switch.garo_laddbox — its 6 A floor drove the fix, confirmed on v1.7.6-beta.14; brand-detected with the floor carried since #816 |
| JuiceBox 48 | `mqtt` | number entity (JuiceBoxProxy - MQTT) | ✅ tested live | #683/#698 (Azlinon) two JuiceBox 48 over JuiceBoxProxy/MQTT — SOC mix-up and double-detection fixed, confirmed live; brand-detected since #816 |
| KEBA P30/P40 | `keba` | service: keba.set_current | ✅ tested live | SEM production wallbox, daily; #616/#763 (onkelfu) two P30 C driven over plain Modbus, not the KEBA integration |
| Wallbox Pulsar | `wallbox` | number entity | ✅ tested live | #548 status-lag fix confirmed by the reporter; two Pulsar Plus charging under SEM (disc. 103, RienduPre) |
| ABL eMH1 | `ev_charger_modbus` | number entity + switch (matfroh/ABL_emh1_modbus, Modbus ASCII) | 🧩 implemented | #808 (janklostermann) found the integration; mapped from its source, nobody has the hardware on a bench yet |
| Alfen Eve | `alfen_wallbox` | number entity | 🧩 implemented | — |
| Blue Current | `blue_current` | number entity | 🧩 implemented | — |
| ChargePoint | `chargepoint` | number entity | 🧩 implemented | — |
| Generic / manual | — | any power+connected+charging sensors | 🧩 implemented | the documented manual-config path; #752 (praun) uses it to steer a Tesla's own BLE amp number behind an Easee |
| go-eCharger (HTTP) | `goecharger` | number entity | 🧩 implemented | — |
| go-eCharger (MQTT) | `goecharger_mqtt` / `goecharger_api2` | number entity | 🧩 implemented | — |
| Heidelberg Energy Control | `heidelberg_energy_control` | number entity | 🧩 implemented | — |
| NRGkick | `nrgkick` | number entity + switch | 🧩 implemented | #917 (aleho) named the control surface; mapped from core's own keys, no live confirm yet |
| OCPP-compatible (ABB Terra, Vestel, Grizzl-E, …) | `ocpp` | number entity | 🧩 implemented | — |
| Ohme | `ohme` | number entity | 🧩 implemented | — |
| OpenEVSE | `openevse` | number entity | 🧩 implemented | — |
| OpenWB 2.x | `openwb2mqtt` / `openwbmqtt` | number entity | 🧩 implemented | — |
| Peblar Rocksolid | `peblar` | number entity | 🧩 implemented | — |
| V2C Trydan | `v2c` | number entity | 🧩 implemented | — |
| Wallbox (MQTT bridge) | `mqtt` | number entity + switch (community MQTT bridge) | 🧩 implemented | #984/#985 (RienduPre) two Pulsar Plus behind the bridge; mapped from his entity lists, live confirm pending |
| Zaptec | `zaptec` | number entity (charger_max_current) | 🧩 implemented | #869 (coppe218): the Anker + Zaptec system partly works. #1376 (open): a saved site-limit service blocked the charger's own current number on a Go 2 |

## Vehicles

SEM does not talk to the car — it charges *towards* the car's state of charge. A row here means that vehicle's HA integration has been wired in as SEM's SOC/range source on a real install.

| Vehicle | SOC / range source | Status | Evidence |
|---|---|---|---|
| Audi e-tron / Q8 e-tron | audi connect | ✅ tested live | #461/#523 (RienduPre) SOC + range wired as SEM's vehicle source in a two-charger fleet |
| Chevrolet Blazer EV (2024) | OnStar - MQTT | ✅ tested live | #683/#708 (Azlinon) a real session stopped at 67 % against a 60 % target — the overshoot that fixed the SOC path |
| Mercedes EV | Mercedes me | ✅ tested live | #763/#779 (onkelfu) the charge-fault ceasefire traces were recorded with it plugged in |
| Mini Cooper SE | MINI connected | ✅ tested live | #523 / disc. 103 (RienduPre) the short-range half of that same two-car fleet |
| Renault Zoe | Renault (native HA integration) | ✅ tested live | SEM production EV — the #804 phase-switching sessions (20.08) were driven on it |
| Kia Ceed PHEV | kia_uvo | 🧩 implemented | #559 (alexmc1510) SOC read from the Kia integration, car on a plain 230 V socket; recipe given, no confirm |
| Tesla | tesla_ble (ESPHome) amps behind an Easee | 🧩 implemented | #752 (praun) SEM steers the car's own BLE amp number behind an Easee; the open ask there is amps below 6 A |

## Heat pumps, hot water, loads and meters

Everything else SEM reads or switches: the SG-Ready and hot-water path, metered loads, and the meter that supplies the grid signal when it does not come from the inverter.

| Device | Role | Integration | Status | Evidence |
|---|---|---|---|---|
| DSMR / P1 smart meter | grid meter | `dsmr` | ✅ tested live | #378/#461 (RienduPre) import/export counters; the split-grid pipeline test is modelled on it |
| Ecobee (geothermal) | heat pump | `homekit_controller` | ✅ tested live | #685 (Azlinon) two geothermal units on climate entities, one configured in SEM — the second is the open ask |
| HomeWizard Wi-Fi P1 | grid meter | `homewizard` | ✅ tested live | #628 (jappish84) sensor.p1_meter_effekt is that install's configured SEM grid sensor |
| NIBE heat pump | heat pump (SG-Ready) | `nibe_heatpump + SG relays` | ✅ tested live | #448/#570 (RienduPre) SEM drives the SG1/SG2 relays on a VVM 320 — 'It works'; entities in disc. 432 |
| Sessy P1 dongle | grid meter | `sessy` | ✅ tested live | #461 / disc. 103 (RienduPre) sensor.sessy_p1_power supplies grid power on a battery-only install |
| Shelly (EM / PM / Plug) | metered load, CT meter | `shelly` | ✅ tested live | #744 (Azlinon) small metered loads, #745 plug hardware state confirmed there; #685 an EM CT clamp meters a heat pump |
| SwitchBot relay | hot water | `switchbot` | ✅ tested live | #560 (covuser) the hot-water entity picker was fixed on that relay and confirmed |
| Tibber Pulse | grid meter + price feed | `tibber` | ✅ tested live | #120/#491 (RienduPre) the tibber_pulse price and consumption sensors on a running install |
| Anker Solix (generic adapter) | battery (Solarbank) | `generic adapter (HA Modbus)` | 🧩 implemented | #869 (coppe218): forced discharge detected, forced charge not; partly works |
| BYD (Battery-Box, behind another inverter) | battery pack | `generic patterns` | 🧩 implemented | #564 bmu_temp pattern in hardware_detection.py and the rated_capacity pattern in config_flow.py; no live report yet |
| Echelon meter | grid meter | `custom` | 🧩 implemented | #807 (ab-elco-clal) import/export entities appear in a live diagnostics dump; nothing confirmed about them |
| Viessmann Vitocal 250-A / 252-A | heat pump / hot water | `vicare` | 🧩 implemented | #600 / disc. 599 (tlinnet) ViCare sensors mapped into SEM's fields; no actuation confirmed yet |
| Zendure SolarFlow | battery pack | `generic sensor patterns` | 🧩 implemented | #1373 (BerndWilli60): second battery, a SolarFlow 2400 Pro, reads 0 % SOC with two batteries. Open. Signs: tests/test_1375_battery_signs.py |
| Buderus heat pump | heat pump (SG-Ready) | `ems-esp` | 📥 requested | #801 (HorizonKane) SG-Ready needs a command sent to EMS-ESP, not a relay flip |

## How SEM finds a charger it has no row for

SEM does not add code per brand. It reads what an integration offers and
looks for these roles:

- **Start and stop buttons** — a charger with a start and a stop button can
  be started and stopped.
- **A charge-mode select** — a select that can stop and can charge (for
  example Fast / Eco / Stopped) is the charge mode, whatever it is called.
- **A phase select** — a select with 1 and 3 is suggested as the phase switch.
- **A car's own charge control** — a car integration's charging-amps number
  and charge switch (Tesla Fleet, Teslemetry, Tessie).
- **A charger that only reports** — driven through the one car that has
  those controls (a Tesla Wall Connector with one Tesla).
  With no such car, the report shows it as a charger found with no control
  SEM can drive: SEM can read it but not start, stop or set its current.
  With two such cars SEM does not guess; you add it by hand with that car's
  controls.
- **A companion device** — an installation or site device next to a
  charger belongs to it and is not reported as unknown hardware.

What SEM finds shows in the hardware report (Diagnose). For now it is a
report only: nothing is set up by itself, and you add the charger by hand
with the entities the report names.


## Upgrading a row to *tested live*

Run SEM with your hardware and tell us what happened — an issue with your brand, the config-flow result and a note that the first cycles worked is enough. Every confirmation is cited here.

