# What SEM finds without an owner's test

Many devices in [SUPPORTED_HARDWARE.md](SUPPORTED_HARDWARE.md) are *implemented*: SEM has code for them, but no owner has confirmed them on real hardware. For some of them the output of the integration is known. That output is replayed into a test Home Assistant, and SEM's crawler runs on it.

This page says what the crawler finds there. It does not change a device's status: only an owner's test makes it *tested live*.

- The recorded outputs and where they come from: `tests/integrations_rig/PINS.md`.
- What the crawler finds, in full: `tests/integrations_rig/crawler/<name>.json`. `tests/test_integrations_rig.py` fails when it changes. This page is a summary of those files.

**Result**

- **Found**: SEM recognises the charger and fills in the fields.
- **Offered**: SEM reads the roles and fills the setup form. The user checks it and saves.
- **Partly**: something needed is missing.

## Chargers

| Charger | Integration | Result | What SEM finds |
|---|---|---|---|
| Ohme | `ohme` | Found | Charge-mode select (`max_charge`, `paused`), power, status |
| Peblar | `peblar` | Found | Charge limit, charge switch, total power, state, session and total energy |
| Zaptec | `zaptec` | Found | The charger's own maximum current, resume button, power, mode, energy. Never the limit of the whole site (#1141). |
| Easee | `easee` | Found | Limit, pause and resume through actions; power, status. The Equalizer beside it is a meter, not a charger. |
| KEBA | `keba` | Found | Current through an action, plug, charging state, power, energy |
| V2C Trydan | `v2c` | Partly | Current, charge power and energy. The recorded output shows no plug and no start or stop. |
| NRGkick | `nrgkick` | Offered | Charging current, charging switch, total power, status, energy, phase count |
| OpenEVSE | `openevse` | Offered | Charge rate, power, plug, energy |
| go-eCharger (HTTP) | `goecharger` | Offered | Current through an action, allow-charging switch, power, car status, energy |
| myenergi zappi | `myenergi` | Offered | Charge mode (Fast, Stopped), phase select, power |
| Tesla Wall Connector | `tesla_wall_connector` | Partly | Power, plug, energy. It has no control; SEM can drive the one car instead. |
| Blue Current | `blue_current` | Not judged | The recorded output holds only three buttons |

Not recorded, because the integration gives no test data or the names are the user's own: go-eCharger over MQTT, Wallbox over MQTT, ABL eMH1, ChargePoint, Heidelberg, openWB, OCPP, Alfen.

## Cars

| Car | Integration | Result | What SEM finds |
|---|---|---|---|
| Tesla | `tesla_fleet`, `teslemetry`, `tessie` | Offered | The car's own charge current and charge switch, power, cable |

## Inverters and batteries

The recorded outputs cover chargers and cars. Inverters and batteries are tested by their direction and their controls in `tests/test_split_grid_integration.py` and `tests/test_hardware_compat.py`.

## Add one

Do you own a device that is not confirmed? Send your diagnostics download in an issue. It shows what SEM saw, and it can become a recorded output.
