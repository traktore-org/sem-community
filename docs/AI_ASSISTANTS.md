# AI assistants and SEM

An AI assistant can walk you through SEM's setup. It can do some steps for you, after your yes. Nothing to install.

## Turn it on

- **In Home Assistant:** open **Settings › Voice assistants**. Pick an assistant that uses an AI agent, and let it control Home Assistant (**Assist**).
- **Another AI app:** add Home Assistant's **Model Context Protocol Server** integration. Connect the app to `http://<your-ha>:8123/api/mcp` with a long-lived token.

## What it can do

Each tool name starts with `solar_energy_management__`.

| Tool | What it does | Reads or changes |
|---|---|---|
| `SemSetupChecklist` | The setup checklist, with the next step for each open item. | Reads |
| `SemReadings` | What SEM reads now: watts, direction, sensor and age. | Reads |
| `SemSensorCandidates` | The sensors SEM proposes for a missing part. | Reads |
| `SemEnergySetupCheck` | What Home Assistant's Energy settings lack. | Reads |
| `SemSetupStatus` | A short summary of the setup. | Reads |
| `SemDraftIssue` | Prepares a bug report. You post it. | Reads |
| `SemWhyBattery`, `SemWhyCharger`, `SemTonightCost`, `SemGoodToChargeNow`, `SemSolarSavings` | Explain decisions, costs and savings. | Reads |
| `SemWhyLoad` | Why a heat pump, hot water or another load is on or off. Name one, or ask for all. | Reads |
| `SemEnergySetupApply` | Adds the items you agree to. It only adds. | Changes |
| `SemSetSensor` | Sets the solar, grid or battery power sensor, or the battery charge level sensor. | Changes |
| `SemSetChargeMode` and six more | Charge mode, targets and the peak limit. | Changes |

## Who can do what

- **The setup tools need an admin.** These are the first four tools in the table, `SemEnergySetupApply` and `SemSetSensor`. A voice device with no signed-in user gets no answer from them.
- **Tools that change something work only while Voice commands is on.** The switch is on SEM's device page: **Settings › Devices & services › SEM**. Any user who can open that page can turn it on. A setup change also needs an admin at the moment of the call.
- **With the switch on, the older change tools work for any user of an assistant, also by voice.** They are: charge now, skip tonight, set a target, clear an override, set a charge mode, set the peak limit. Charge now can start the car.
- **`SemSetSensor` works only in watch-only mode**, and only with a sensor SEM proposes. If SEM does not start with the new sensor, the old one is put back.

The assistant tells you what will change and waits for your yes. It never turns a direction around: you do that in **System › What SEM reads**.

## Three questions for setup

- "Walk me through setting up SEM."
- "Is my battery charging right now? Check what SEM reads."
- "What do my Energy settings lack? Can you add it?"
