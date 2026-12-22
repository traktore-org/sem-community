# AI assistants and SEM

An AI assistant can walk you through SEM's setup and do the safe steps for you. Nothing to install.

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
| `SemEnergySetupApply` | Adds the items you agree to. It only adds. | Changes |
| `SemSetSensor` | Sets the solar, grid or battery power sensor, or the battery charge level sensor. | Changes |
| `SemSetChargeMode` and six more | Charge mode, targets and the peak limit. | Changes |

## The one switch

The tools that change something work only while **Voice commands** is on. Find it under **Settings › Devices & services › SEM**. The two setup tools also need an admin.

The assistant tells you what will change and waits for your yes. It never turns a direction around: you do that in **System › What SEM reads**.

## Three questions for setup

- "Walk me through setting up SEM."
- "Is my battery charging right now? Check what SEM reads."
- "What do my Energy settings lack? Can you add it?"
