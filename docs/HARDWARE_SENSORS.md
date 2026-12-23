# Sensors SEM needs

SEM decides, Home Assistant measures. SEM finds most sensors by itself: in Home
Assistant's Energy settings, and on the devices they belong to. This page helps
when a value reads 0, is unavailable, or looks wrong.

## How SEM finds a sensor

1. Your own pick on the **System** screen always comes first.
2. Then the power sensors in Home Assistant's Energy settings.
3. Then a sensor on the same device that fits by unit and name.

When several sensors fit the same role, for example one for each battery module,
SEM leaves the role empty. Pick the sensor for the whole battery or the whole
roof yourself.

## What SEM needs

| Value | Unit | How SEM shows the direction | Row on **System** |
|---|---|---|---|
| Solar power | W or kW | Never below 0 | What SEM reads: **Solar power sensor** |
| Grid power | W or kW | + export, − import | What SEM reads: **Grid power** |
| Grid, two sensors | W or kW | Two positive sensors. Set both. | What SEM reads: **Grid import sensor**, **Grid export sensor** |
| Battery power | W or kW | + charge, − discharge | What SEM reads: **Battery power sensor** |
| Battery level | % | 0 to 100 | Battery rules: **Battery charge level sensor** |
| Battery cycles | count | Optional. Without it SEM estimates the count. | Battery rules: **Battery cycles sensor** |
| Heat pump, hot water | W, or a kWh counter | Never below 0 | Heat pump and hot water: **Power sensor**, or the energy sensor |

Turn on **All settings** to see every row.

Your sensor may count the other way round. SEM turns it around. For a new sensor
it starts with the direction set in the Energy settings. If it is wrong, see
[The direction of a power sensor is in doubt](TROUBLESHOOTING.md#the-direction-of-a-power-sensor-is-in-doubt).

For its screens, SEM also reads the kWh counters and prices in the Energy
settings. See [Where the numbers come from](DASHBOARD_GUIDE.md#where-the-numbers-come-from).

## Notes per brand

- **Huawei (SUN2000, LUNA2000):** found by itself. The battery has no cycle
  counter, so SEM estimates the cycles.
- **Solar or battery with a kWh counter only:** SEM needs a power sensor too.
  Without one it reads that power as 0 W. Pick the power sensor in the table above.
- **Sonnenbatterie:** for the real cycle count, set **Battery cycles sensor** to
  the cycles sensor of the `ha_sonnenbatterie` integration.
- **Viessmann ViCare:** heat pump and hot water often have only a kWh counter. Set
  it as the energy sensor. SEM works out the power from how fast the counter
  moves, so the power is an average and changes in steps.

The status of each brand is in [Supported hardware](SUPPORTED_HARDWARE.md).

## If a sensor is still missing

1. Open **System › Health** and press **Diagnose**. It copies what SEM reads.
2. Open an issue on [GitHub](https://github.com/traktore-org/sem-community/issues)
   with the brand, the entity id you expect, and the copied text.
