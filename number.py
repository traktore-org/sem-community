"""SEM Solar Energy Management number entities for settings control."""

from __future__ import annotations

import logging

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er

from .entity_sweep import report_built_keys
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.const import (
    UnitOfPower,
    UnitOfEnergy,
    UnitOfElectricCurrent,
    UnitOfTemperature,
    UnitOfTime,
    PERCENTAGE,
)

from homeassistant.helpers.entity import EntityCategory

from .utils.device_names import charger_display_name  # (#1053)
from .const import DEFAULT_ELECTRICITY_IMPORT_RATE, DEFAULT_MAX_CHARGING_CURRENT
from .consts.core import DEFAULT_EV_BATTERY_CAPACITY_KWH, OWNER_VALUE_FACTORY
from .consts.bounds import BOUNDS      # (#870) one range per field
from .coordinator import SEMCoordinator
from .coordinator.install_modules import kept_descriptions, presence_of

type SEMConfigEntry = ConfigEntry[SEMCoordinator]

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0  # Coordinator handles all updates

# Entity keys that differ from the config/option key they persist to. Single
# source of truth for both the read (init) and write (async_set_native_value)
# paths — and asserted by tests/test_knob_wiring.py so every user-facing knob
# resolves to a key some decision actually reads (no more dead steppers).
CONFIG_KEY_MAP = {
    "battery_capacity": "battery_capacity_kwh",
    "ev_minimum_current": "ev_min_current",
    # The HotWaterController reads the hot_water_-prefixed config keys
    # (__init__.py); the sliders persisted the bare names, so the values never
    # reached the controller (#542 census). Map them so read+write use the
    # canonical key.
    "legionella_target_temp": "hot_water_legionella_target",
    "legionella_interval_hours": "hot_water_legionella_interval_hours",
}

NUMBER_TYPES = [
    # Delta Thresholds
    NumberEntityDescription(
        key="update_interval",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=10,
        native_max_value=60,
        native_step=5,
        mode=NumberMode.SLIDER,
    ),
    # power_delta / current_delta / soc_delta removed — dead knobs: the
    # values were never read by any control logic (current_delta was only
    # assigned to self.current_delta and never used).
    # Battery Management
    NumberEntityDescription(
        # 4-zone Zone 1 floor: below this, all solar → battery, EV blocked.
        # Range widened from 50–100 (legacy 3-zone meaning) to 5–60 to match
        # the 4-zone semantics documented in docs/ARCHITECTURE.md.
        key="battery_priority_soc",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=BOUNDS["battery_priority_soc"].min,   # (#870)
        native_max_value=BOUNDS["battery_priority_soc"].max,
        native_step=BOUNDS["battery_priority_soc"].step,
        mode=NumberMode.SLIDER,
    ),
    # SOC Zone Thresholds
    NumberEntityDescription(
        key="battery_buffer_soc",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=BOUNDS["battery_buffer_soc"].min,     # (#870)
        native_max_value=BOUNDS["battery_buffer_soc"].max,
        native_step=BOUNDS["battery_buffer_soc"].step,
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="battery_auto_start_soc",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=BOUNDS["battery_auto_start_soc"].min, # (#870)
        native_max_value=BOUNDS["battery_auto_start_soc"].max,
        native_step=BOUNDS["battery_auto_start_soc"].step,
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="battery_capacity",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        # (#1354) the ONE range of the one stored setting: a 5 kWh step
        # could not hold a 12.7 kWh pack the options flow accepts
        native_min_value=BOUNDS["battery_capacity_kwh"].min,
        native_max_value=BOUNDS["battery_capacity_kwh"].max,
        native_step=BOUNDS["battery_capacity_kwh"].step,
        mode=NumberMode.BOX,
    ),
    NumberEntityDescription(
        key="battery_max_discharge_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=500,
        # (#689) 25 kW, matching the charge-power ceiling: an EG4 Flexboss 21
        # discharges 12 kW from battery, parallel stacks more — a 10 kW cap
        # made real hardware inexpressible (the #680 range-bug class). The
        # adapters still clamp every command to the hardware's real limits.
        native_max_value=25000,
        native_step=500,
        mode=NumberMode.SLIDER,
    ),
    # Solar & Power
    NumberEntityDescription(
        key="minimum_solar_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=5000,
        native_step=100,
        mode=NumberMode.SLIDER,
    ),
    # EV charge-target / consumption settings (daily_ev_target[_max], ev_target_soc[_max],
    # ev_kwh_per_100km) are PER-CHARGER only (#255) — global duplicates removed; see the
    # per-charger descriptions in async_setup_entry. Stale registry entities are
    # auto-removed by the one entity sweep (#1428); values were seeded per-charger by the v3→v4
    # migration so nothing resets.
    NumberEntityDescription(
        key="battery_assist_max_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=1000,
        native_max_value=25000,   # (#689) match the discharge ceiling
        native_step=500,
        mode=NumberMode.SLIDER,
    ),
    # Solar gate for battery assist: minimum pure solar surplus before
    # the home battery may help charge the EV. 0 = battery supports the
    # EV everywhere (incl. overnight); higher = battery protected below
    # this surplus. Enforced in decide.battery_assist_budget_w +
    # FlowCalculator + decide_battery's unified discharge clamp.
    NumberEntityDescription(
        key="battery_assist_min_surplus",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=5000,
        native_step=100,
        mode=NumberMode.SLIDER,
    ),
    # (arc #921) the export guard's holds, the morning EV window and its floor
    NumberEntityDescription(
        key="export_guard_engage_s", native_unit_of_measurement="s",
        native_min_value=30, native_max_value=900, native_step=10,
        mode=NumberMode.BOX, entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="export_guard_release_s", native_unit_of_measurement="s",
        native_min_value=60, native_max_value=1800, native_step=10,
        mode=NumberMode.BOX, entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="ev_morning_window_hours", native_unit_of_measurement="h",
        native_min_value=0.5, native_max_value=6, native_step=0.5,
        mode=NumberMode.SLIDER, entity_category=EntityCategory.CONFIG,
    ),
    NumberEntityDescription(
        key="battery_morning_drain_floor_soc", native_unit_of_measurement="%",
        native_min_value=10, native_max_value=90, native_step=5,
        mode=NumberMode.SLIDER, entity_category=EntityCategory.CONFIG,
    ),
    # (#559 Phase 0) threshold for the surplus-availability signal
    # (binary_sensor.sem_surplus_available + the surplus event) that user
    # automations of self-managed (peak_only) devices subscribe to.
    NumberEntityDescription(
        key="surplus_event_threshold",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=100,
        native_max_value=20000,
        native_step=100,
        mode=NumberMode.SLIDER,
    ),
    # EV Charging Parameters — global night_initial_current + minimum_current
    # removed as per-charger duplicates (#255). ev_stall_cooldown removed
    # (dead: the entity value was never read; the stall detector uses a
    # hardcoded grace + ev_max_reenable_attempts).
    # Surplus stability delays (#461) — hysteresis enable/disable timers
    # enforced by coordinator/charge_stability.py. Global: contactor-wear
    # protection policy, not a per-charger hardware property.
    NumberEntityDescription(
        key="ev_enable_delay_seconds",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=0,
        native_max_value=600,
        native_step=10,
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="ev_disable_delay_seconds",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        native_min_value=0,
        native_max_value=1800,
        native_step=30,
        mode=NumberMode.SLIDER,
    ),
    # ev_phases is PER-CHARGER only (#255) — it's a charger hardware property. Global
    # entity removed (seeded per-charger by the v3→v4 migration; stale entity auto-removed).
    # Tariff rates (previously only in OptionsFlow)
    NumberEntityDescription(
        key="electricity_import_rate",
        native_unit_of_measurement="CHF/kWh",  # CHF replaced dynamically with HA currency
        native_min_value=0.0,
        # #549: max must fit ANY currency's per-kWh magnitude (e.g. LKR ~70,
        # VND/IDR ~2500), not just CHF/EUR decimals — a hardcoded 1.0 cap made
        # the entity unusable for high-denomination currencies. The fine step
        # is kept (decimal currencies unaffected; whole values like 22 already
        # divide evenly), so this is purely a wider ceiling. BOX = free entry.
        native_max_value=10000.0,
        native_step=0.01,
        mode=NumberMode.BOX,
    ),
    NumberEntityDescription(
        key="electricity_export_rate",
        native_unit_of_measurement="CHF/kWh",  # CHF replaced dynamically with HA currency
        native_min_value=0.0,
        native_max_value=10000.0,  # #549 — currency-agnostic ceiling
        native_step=0.005,
        mode=NumberMode.BOX,
    ),
    # Phase 0: Surplus controller
    NumberEntityDescription(
        key="regulation_offset",
        native_unit_of_measurement=UnitOfPower.WATT,
        native_min_value=0,
        native_max_value=500,
        native_step=10,
        mode=NumberMode.SLIDER,
    ),
    # Phase 1: Demand charge
    NumberEntityDescription(
        key="demand_charge_rate",
        native_unit_of_measurement="CHF/kW/Mt",
        native_min_value=0.0,
        native_max_value=100000.0,  # #549 — per kW/month can be large in high-denom currencies
        native_step=0.5,
        mode=NumberMode.BOX,
    ),
    # Phase 1: Price thresholds
    NumberEntityDescription(
        key="cheap_price_threshold",
        native_unit_of_measurement="CHF/kWh",
        native_min_value=0.0,
        native_max_value=10000.0,  # #549 — currency-agnostic ceiling
        native_step=0.01,
        mode=NumberMode.BOX,
    ),
    NumberEntityDescription(
        key="expensive_price_threshold",
        native_unit_of_measurement="CHF/kWh",
        native_min_value=0.0,
        native_max_value=10000.0,  # #549 — currency-agnostic ceiling
        native_step=0.01,
        mode=NumberMode.BOX,
    ),
    # Phase 2: Heat pump
    NumberEntityDescription(
        key="heat_pump_boost_offset",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=0,
        native_max_value=5,
        native_step=0.5,
        mode=NumberMode.SLIDER,
    ),
    # (#1081 Slice A) a flat seasonal-average COP, from the pump's own
    # datasheet, until Slice C's temperature-dependent curve exists.
    NumberEntityDescription(
        key="heat_pump_cop",
        native_min_value=1.0,
        native_max_value=8.0,
        native_step=0.1,
        mode=NumberMode.BOX,
    ),
    # Hot water solar boost + Legionella prevention (#92)
    NumberEntityDescription(
        key="hot_water_solar_target",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=40,
        native_max_value=80,
        native_step=1,   # (#1369) any whole degree, not only 50/55/60
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="legionella_target_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=60,
        native_max_value=80,
        native_step=5,
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="legionella_interval_hours",
        native_unit_of_measurement="h",
        native_min_value=24,
        native_max_value=168,
        native_step=24,
        mode=NumberMode.SLIDER,
    ),
    # Phase 5: PV system
    NumberEntityDescription(
        key="system_size_kwp",
        native_unit_of_measurement="kWp",
        native_min_value=1,
        native_max_value=100,
        native_step=0.5,
        mode=NumberMode.BOX,
    ),
    NumberEntityDescription(
        key="system_investment_cost",
        native_min_value=0,
        # #557 — currency-agnostic ceiling (same class as #549): a solar
        # system costs 1,000,000+ in LKR/IDR/VND; the old 200k cap made the
        # entity unusable there. BOX mode = direct typed entry.
        native_max_value=100000000,
        native_step=100,
        mode=NumberMode.BOX,
    ),
    # system_install_year removed — auto-detected from recorder statistics
    # Night charging schedule
    NumberEntityDescription(
        key="night_start_offset_min",
        native_unit_of_measurement="min",
        native_min_value=0,
        native_max_value=400,
        native_step=5,
        mode=NumberMode.SLIDER,
    ),
    NumberEntityDescription(
        key="night_latest_end",
        native_unit_of_measurement="h",
        # (#1320) from 03:00: an off-peak that ends at 04:00 could not be set
        native_min_value=3.0,
        native_max_value=9.0,
        native_step=0.5,
        mode=NumberMode.SLIDER,
    ),
]


def _first_set(*values):
    """(#1455) The first value that is not None: a key saved as null is unset,
    as SEM's readers take it (``car_setting``), not a value."""
    return next((v for v in values if v is not None), None)


async def async_setup_entry(
    hass: HomeAssistant, entry: SEMConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up EMS Solar Optimizer number entities."""
    coordinator: SEMCoordinator = entry.runtime_data

    # (#923) Only the numbers of modules this install has — UNKNOWN keeps.
    static_descriptions = kept_descriptions(
        "number", NUMBER_TYPES, presence_of(coordinator))
    entities = [
        SEMNumberEntity(coordinator, description, entry)
        for description in static_descriptions
    ]

    # Per-charger number entities (#193)
    full_config = {**entry.data, **entry.options}
    ev_chargers = full_config.get("ev_chargers", [])
    per_charger_descriptions = []
    if len(ev_chargers) >= 1:
        for _cidx, charger_cfg in enumerate(ev_chargers):
            cid = charger_cfg.get("id", "ev_charger")
            cname = charger_display_name(hass, charger_cfg, _cidx)  # (#1053)
            for base_desc, config_key, default_val in [
                (NumberEntityDescription(
                    key=f"charger_{cid}_daily_ev_target",
                    name=f"{cname} Guarantee at least (kWh)",
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    # #355: max raised 100 → 200 so the slider has drag room
                    # when the user (or default) has Solar Max sitting at the
                    # rail. Pre-fix a range slider with Min + Max both at 100
                    # had zero space between the handles and could not be
                    # dragged. Covers any practical EV battery size.
                    native_min_value=0, native_max_value=200, native_step=0.5,
                    mode=NumberMode.SLIDER,
                ), "daily_ev_target", full_config.get("daily_ev_target", 10)),
                # #553 — "Vehicle Start Amps" (``initial_current``, ex
                # ``night_initial_current`` #441) RETIRED: since the
                # auto-discovering start-kick (beta.57, charge_stability)
                # no decision code reads it — the filter climbs from Min
                # Amps until the car latches. The entity was a silent
                # no-op (#542 class), so it is removed rather than left
                # as a dead knob. The stale registry entry is purged by
                # the orphan-entity cleanup on setup.
                (NumberEntityDescription(
                    key=f"charger_{cid}_minimum_current",
                    name=f"{cname} Min Amps",
                    native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
                    native_min_value=6, native_max_value=16, native_step=1,
                    mode=NumberMode.SLIDER,
                ), "ev_min_current", full_config.get("ev_min_current", 6)),
                # (#746) The counterpart Min Amps never had. Until now the
                # ceiling came from ``max_charging_current`` — a key no config
                # step and no entity wrote, minted only by the dashboard's
                # add-charger skeleton as a literal 32 — so every EVSE on every
                # install was capped at 32 A with no way to raise it
                # (@Azlinon's box is 48 A). This writes ``ev_max_current``, the
                # key the decision layer already reads; the seed falls back
                # through the legacy key so an upgrade moves nobody's ceiling.
                # 80 A is the continuous rating of an EVSE on a 100 A feed —
                # above the clamp the adapter applies anyway, so a higher
                # slider would only invite a number no wallbox can honour.
                (NumberEntityDescription(
                    key=f"charger_{cid}_maximum_current",
                    name=f"{cname} Max Amps",
                    native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
                    native_min_value=6, native_max_value=80, native_step=1,
                    mode=NumberMode.SLIDER,
                    icon="mdi:speedometer",
                ), "ev_max_current",
                    charger_cfg.get(
                        "max_charging_current",
                        full_config.get("ev_max_current",
                                        full_config.get("max_charging_current",
                                                        DEFAULT_MAX_CHARGING_CURRENT)),
                    )),
                # (#440 ADR 0010 #3) per-vehicle handshake-floor minimum.
                # Effective floor = max(ev_min_current, vehicle_min_current).
                # Default seeds to the charger's ev_min_current so the
                # entity is never empty in the UI; users with cars that
                # need > 6 A (e.g. Renault Zoe handshake) bump this.
                (NumberEntityDescription(
                    key=f"charger_{cid}_vehicle_min_current",
                    name=f"{cname} Vehicle Min Amps",
                    native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
                    native_min_value=6, native_max_value=32, native_step=1,
                    mode=NumberMode.SLIDER,
                    icon="mdi:car-electric",
                ), "vehicle_min_current",
                    charger_cfg.get("vehicle_min_current") or
                    full_config.get("ev_min_current", 6)),
                (NumberEntityDescription(
                    key=f"charger_{cid}_target_soc",
                    name=f"{cname} Consider full at (%)",
                    native_unit_of_measurement=PERCENTAGE,
                    # 0 = no overnight floor → never grid-charges at night (#680,
                    # onkelfu #627). The "At least" floor is the single night-charge
                    # intent signal; a slider that cannot reach 0 (was min=50) could
                    # not express "no night charge". The Max ceiling matches (0–100).
                    native_min_value=0, native_max_value=100, native_step=5,
                    mode=NumberMode.SLIDER,
                    icon="mdi:battery-charging-80",
                ), "ev_target_soc", full_config.get("ev_target_soc", 80)),
                # Solar ceiling (Max) = the Max handle of the EV-card range slider;
                # defaults to full (charge freely from sun) until the user caps it (#245).
                (NumberEntityDescription(
                    key=f"charger_{cid}_daily_ev_target_max",
                    name=f"{cname} Never charge past (kWh)",
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    # #355: max raised 100 → 200 — same reason as the Min slider
                    # above. With both defaulting to 100 (full charge intent),
                    # the range slider had zero drag room.
                    native_min_value=0, native_max_value=200, native_step=0.5,
                    mode=NumberMode.SLIDER,
                    icon="mdi:solar-power-variant",
                ), "daily_ev_target_max",
                    charger_cfg.get("daily_ev_target_max", 100)),
                (NumberEntityDescription(
                    key=f"charger_{cid}_target_soc_max",
                    name=f"{cname} Never charge past (%)",
                    native_unit_of_measurement=PERCENTAGE,
                    # 0–100 on both handles, matching the kWh target (#680). The
                    # runtime clamps the effective ceiling to >= floor
                    # (_resolve_target), so a Max below the Min is harmless.
                    native_min_value=0, native_max_value=100, native_step=5,
                    mode=NumberMode.SLIDER,
                    icon="mdi:battery-charging-high",
                ), "ev_target_soc_max",
                    charger_cfg.get("ev_target_soc_max", 100)),
                # Car battery capacity (kWh) — feeds the SOC/range math; editable
                # from the EV card so users don't have to open the options flow (#245).
                (NumberEntityDescription(
                    key=f"charger_{cid}_ev_battery_capacity_kwh",
                    name=f"{cname} Battery Capacity",
                    native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    native_min_value=10, native_max_value=120, native_step=1,
                    mode=NumberMode.BOX,
                    icon="mdi:car-battery",
                    entity_category=EntityCategory.CONFIG,
                ), "ev_battery_capacity_kwh",
                    # (#1455) what SEM falls back to (car_setting): the flat
                    # size, else the factory size; a stored null is unset
                    _first_set(full_config.get("ev_battery_capacity_kwh"),
                               DEFAULT_EV_BATTERY_CAPACITY_KWH)),
                # Per-car consumption (kWh/100km) — feeds the driving-range estimate.
                # Individual per car, hence per charger (one car per charger). (#245)
                (NumberEntityDescription(
                    key=f"charger_{cid}_ev_kwh_per_100km",
                    name=f"{cname} Consumption",
                    native_unit_of_measurement="kWh/100km",
                    native_min_value=8, native_max_value=50, native_step=0.5,
                    mode=NumberMode.BOX,
                    icon="mdi:map-marker-distance",
                    entity_category=EntityCategory.CONFIG,
                ), "ev_kwh_per_100km",
                    _first_set(full_config.get("ev_kwh_per_100km"), 18)),
                # Per-charger phase count (#255) — a charger hardware property (1 or 3).
                (NumberEntityDescription(
                    key=f"charger_{cid}_ev_phases",
                    name=f"{cname} Phases",
                    native_min_value=1, native_max_value=3, native_step=1,
                    mode=NumberMode.SLIDER,
                    entity_category=EntityCategory.CONFIG,
                ), "ev_phases",
                    _first_set(full_config.get("ev_phases"), 3)),
                # (#576) The per-charger Surplus/Shed priority steppers were
                # retired — the drag-orderable device-priority list is now the
                # single editor (surplus order = list position, shed order = the
                # reverse walk). The ``ev_surplus_priority`` CONFIG value is kept
                # as the seed read at boot; ``ev_shed_priority`` is gone entirely
                # (#604: config keys purged by the v15→v16 migration).
            ]:
                per_charger_descriptions.append(base_desc)
                # (#1455) the factory value, never this charger's own or the
                # flat one: compared with itself, a saved size read "not set"
                entities.append(SEMPerChargerNumber(
                    coordinator, base_desc, entry, cid, config_key,
                    _first_set(charger_cfg.get(config_key), default_val), cname,
                    default=OWNER_VALUE_FACTORY.get(config_key),
                ))

    if per_charger_descriptions:
        _LOGGER.info(
            "Created %d per-charger number entities for %d charger(s)",
            len(per_charger_descriptions), len(ev_chargers),
        )

    # Per-battery reserve-SOC numbers (#523). Multi-battery installs get
    # one ``number.sem_battery_<bid>_reserve_soc`` each — the floor the
    # battery never sells below in force/allow arbitrage discharge.
    from .consts.battery_modes import DEFAULT_BATTERY_RESERVE_SOC
    from .select import _battery_slugs, _has_battery  # shared discovery
    batt_slugs = _battery_slugs(coordinator)
    reserve_cfg = full_config.get("battery_reserve_socs") or []
    per_battery_descriptions = []

    def _reserve_desc(key):
        return NumberEntityDescription(
            key=key,
            native_min_value=0,
            native_max_value=100,
            native_step=5,
            native_unit_of_measurement=PERCENTAGE,
            entity_category=EntityCategory.CONFIG,
            mode=NumberMode.SLIDER,
        )

    for idx, bid in enumerate(batt_slugs):
        cur = (
            reserve_cfg[idx]
            if idx < len(reserve_cfg) and reserve_cfg[idx] not in (None, "")
            else DEFAULT_BATTERY_RESERVE_SOC
        )
        desc = _reserve_desc(f"battery_{bid}_reserve_soc")
        per_battery_descriptions.append(desc)
        entities.append(SEMPerBatteryNumber(
            coordinator, desc, entry, idx, len(batt_slugs), float(cur),
        ))

    # (#1373) Each battery's size, beside its reserve: weights the total
    # charge level. One battery keeps the global ``battery_capacity``.
    size_cfg = full_config.get("battery_capacity_kwhs") or []
    for idx, bid in enumerate(batt_slugs):
        cur = size_cfg[idx] if idx < len(size_cfg) else None
        desc = NumberEntityDescription(
            key=f"battery_{bid}_capacity_kwh",
            native_min_value=0.5,
            native_max_value=100,
            native_step=0.1,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            entity_category=EntityCategory.CONFIG,
            mode=NumberMode.BOX,
        )
        per_battery_descriptions.append(desc)
        entities.append(SEMPerBatteryNumber(
            coordinator, desc, entry, idx, len(batt_slugs),
            float(cur) if cur not in (None, "") else None,
            slot_list="battery_capacity_kwhs",
            translation="battery_unit_capacity", name="Capacity",
        ))

    # SINGLE-battery install (#523): global ``number.sem_battery_reserve_soc``.
    if not batt_slugs and _has_battery(coordinator):
        desc = _reserve_desc("battery_reserve_soc")
        per_battery_descriptions.append(desc)
        cur = full_config.get("battery_reserve_soc")
        entities.append(SEMPerBatteryNumber(
            coordinator, desc, entry, None, 1,
            float(cur if cur not in (None, "") else DEFAULT_BATTERY_RESERVE_SOC),
        ))

    async_add_entities(entities)

    # Fix entity_ids from pre-translation installs and clean up stale entities.
    # per_battery_descriptions MUST be included so the stale-key sweep doesn't
    # immediately remove the reserve-SOC numbers it just created (#523).
    all_descriptions = list(static_descriptions) + per_charger_descriptions + per_battery_descriptions
    _fix_entity_ids(hass, entry, all_descriptions, "number")
    # (#1428) report what was built (the unique_id key: one legacy key maps
    # battery_capacity to battery_capacity_kwh); ONE sweep after setup removes the rest
    report_built_keys(hass, entry, "number",
                      ({"battery_capacity": "battery_capacity_kwh"}.get(d.key, d.key)
                       for d in all_descriptions))


def _fix_entity_ids(hass, entry, descriptions, platform):
    """Fix entity_ids from pre-translation installs."""
    try:
        registry = er.async_get(hass)
        expected = {}
        for desc in descriptions:
            # Numbers use {entry_id}_{key} unique_id, with legacy map
            _LEGACY = {"battery_capacity": "battery_capacity_kwh"}
            uid_key = _LEGACY.get(desc.key, desc.key)
            uid = f"{entry.entry_id}_{uid_key}"
            expected[uid] = f"{platform}.sem_{desc.key}"

        for entity_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity_entry.domain != platform:
                continue
            uid = entity_entry.unique_id or ""
            if uid in expected:
                correct_eid = expected[uid]
                if entity_entry.entity_id != correct_eid:
                    existing = registry.async_get(correct_eid)
                    if existing is None:
                        registry.async_update_entity(
                            entity_entry.entity_id, new_entity_id=correct_eid,
                        )
                        _LOGGER.info("Fixed entity_id: %s → %s", entity_entry.entity_id, correct_eid)
    except Exception as e:
        _LOGGER.debug("Entity ID fix skipped: %s", e)


class SEMNumberEntity(CoordinatorEntity, NumberEntity):
    """EMS Solar Optimizer number entity."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    # Solar-ceiling (Max) entities are enabled: they are the Max handle of the
    # dual-handle range slider on the EV card (#245), and default to full
    # (100% / 100 kWh) = "charge freely from sun" until the user caps surplus.
    DISABLED_BY_DEFAULT: set = set()

    def __init__(
        self,
        coordinator: SEMCoordinator,
        description: NumberEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self.entity_description = description
        # Backward-compatible unique_id: old versions used the config key
        # (e.g. battery_capacity_kwh), not the description key (battery_capacity).
        _LEGACY_UID_MAP = {
            "battery_capacity": "battery_capacity_kwh",
        }
        uid_key = _LEGACY_UID_MAP.get(description.key, description.key)
        self._attr_unique_id = f"{entry.entry_id}_{uid_key}"
        self._attr_translation_key = description.key
        self._attr_suggested_object_id = f"sem_{description.key}"
        # Force stable entity ID regardless of HA language
        self.entity_id = f"number.sem_{description.key}"
        self._entry = entry

        if description.key in self.DISABLED_BY_DEFAULT:
            self._attr_entity_registry_enabled_default = False

        # Use HA configured currency for monetary number entities
        uom = description.native_unit_of_measurement or ""
        if "CHF" in uom:
            currency = coordinator.hass.config.currency
            self._attr_native_unit_of_measurement = uom.replace("CHF", currency)

        # Set initial value from config.
        # Some entity keys differ from config keys for dashboard compatibility.
        config = {**entry.data, **entry.options}
        config_key = CONFIG_KEY_MAP.get(description.key, description.key)
        # Null-safe: config may store None explicitly, which makes the
        # entity unavailable.  Fall through to the default in that case.
        # Note: don't use `or` — 0 is a valid value (e.g. minimum_solar_power=0).
        value = config.get(config_key)
        if value is None:
            value = config.get(description.key)
        if value is None:
            value = self._get_default_value(description.key)
        self._attr_native_value = value
        # (#606) surface the FACTORY default so the dashboard Config card can
        # show "Default: X" in each setting's help — single source of truth
        # (the same lookup the entity itself falls back to), no card-side map.
        self._attr_extra_state_attributes = {
            "sem_default": self._get_default_value(description.key),
        }

    def _get_default_value(self, key: str) -> float:
        """Get default value for a setting."""
        from .const import (
            DEFAULT_UPDATE_INTERVAL,
            DEFAULT_BATTERY_PRIORITY_SOC,
            DEFAULT_MIN_SOLAR_POWER,
            DEFAULT_DAILY_EV_TARGET,
            DEFAULT_BATTERY_ASSIST_MAX_POWER,
            DEFAULT_BATTERY_ASSIST_MIN_SURPLUS,
            DEFAULT_EXPORT_GUARD_ENGAGE_S,
            DEFAULT_EXPORT_GUARD_RELEASE_S,
            DEFAULT_EV_MORNING_WINDOW_HOURS,
            DEFAULT_BATTERY_MORNING_DRAIN_FLOOR_SOC,
            DEFAULT_REGULATION_OFFSET,
            DEFAULT_DEMAND_CHARGE_RATE,
            DEFAULT_CHEAP_PRICE_THRESHOLD,
            DEFAULT_EXPENSIVE_PRICE_THRESHOLD,
            DEFAULT_HEAT_PUMP_BOOST_OFFSET,
            DEFAULT_HEAT_PUMP_COP,
            DEFAULT_SYSTEM_SIZE_KWP,
            DEFAULT_EV_MIN_CURRENT,
            DEFAULT_BATTERY_CAPACITY_KWH,
            DEFAULT_EV_ENABLE_DELAY_SEC,
            DEFAULT_EV_DISABLE_DELAY_SEC,
        )

        defaults = {
            "update_interval": DEFAULT_UPDATE_INTERVAL,
            "battery_priority_soc": DEFAULT_BATTERY_PRIORITY_SOC,
            "minimum_solar_power": DEFAULT_MIN_SOLAR_POWER,
            "daily_ev_target": DEFAULT_DAILY_EV_TARGET,
            # Ceiling defaults to full (charge freely from sun until capped) (#245)
            "daily_ev_target_max": 100,
            "ev_target_soc_max": 100,
            "battery_assist_max_power": DEFAULT_BATTERY_ASSIST_MAX_POWER,
            "battery_assist_min_surplus": DEFAULT_BATTERY_ASSIST_MIN_SURPLUS,
            "export_guard_engage_s": DEFAULT_EXPORT_GUARD_ENGAGE_S,
            "export_guard_release_s": DEFAULT_EXPORT_GUARD_RELEASE_S,
            "ev_morning_window_hours": DEFAULT_EV_MORNING_WINDOW_HOURS,
            "battery_morning_drain_floor_soc": DEFAULT_BATTERY_MORNING_DRAIN_FLOOR_SOC,
            "surplus_event_threshold": 1500,
            "regulation_offset": DEFAULT_REGULATION_OFFSET,
            "demand_charge_rate": DEFAULT_DEMAND_CHARGE_RATE,
            "cheap_price_threshold": DEFAULT_CHEAP_PRICE_THRESHOLD,
            "expensive_price_threshold": DEFAULT_EXPENSIVE_PRICE_THRESHOLD,
            "heat_pump_boost_offset": DEFAULT_HEAT_PUMP_BOOST_OFFSET,
            "heat_pump_cop": DEFAULT_HEAT_PUMP_COP,
            "hot_water_solar_target": 50.0,
            "legionella_target_temp": 65.0,
            "legionella_interval_hours": 72,
            "system_size_kwp": DEFAULT_SYSTEM_SIZE_KWP,
            "ev_minimum_current": DEFAULT_EV_MIN_CURRENT,
            "ev_enable_delay_seconds": DEFAULT_EV_ENABLE_DELAY_SEC,
            # (#1528) 180, the value the charging decision uses when the
            # setting was never saved; this entity showed 300.
            "ev_disable_delay_seconds": DEFAULT_EV_DISABLE_DELAY_SEC,
            "ev_phases": 3,
            "ev_kwh_per_100km": 18,
            "electricity_import_rate": DEFAULT_ELECTRICITY_IMPORT_RATE,
            "electricity_export_rate": 0.075,
            "battery_buffer_soc": 70,
            "battery_auto_start_soc": 90,
            "battery_capacity": DEFAULT_BATTERY_CAPACITY_KWH,
            "night_start_offset_min": 30,
            "night_latest_end": 7.0,
            "battery_max_discharge_power": 5000,
        }

        return defaults.get(key, 0)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def device_info(self):
        """Return device information."""
        return self.coordinator.device_info

    @property
    def native_value(self):
        """(#1354) The battery size is ONE stored setting
        (``battery_capacity_kwh``); this entity and the options flow both
        write it. Unset, the entity showed its own default (15) while SEM
        planned with the size it detected — so it shows that size: the one
        ``coordinator.battery_capacity_kwh`` answers."""
        if self.entity_description.key == "battery_capacity":
            stored = (getattr(self.coordinator, "config", None) or {}).get("battery_capacity_kwh")
            try:
                stored = float(stored) if stored not in (None, "") else None
            except (TypeError, ValueError):
                stored = None
            if stored is None or stored <= 0:
                try:
                    used = float(getattr(self.coordinator, "battery_capacity_kwh", 0) or 0)
                except (TypeError, ValueError):
                    used = 0.0
                if used > 0:
                    return used
        return self._attr_native_value

    async def async_set_native_value(self, value: float) -> None:
        """Update the setting value."""
        self._attr_native_value = value

        # Map entity key back to config key if they differ (single source of
        # truth at module level).
        config_key = CONFIG_KEY_MAP.get(self.entity_description.key, self.entity_description.key)

        # Update coordinator config (immediate, in-memory)
        await self.coordinator.async_update_config({config_key: value})

        # Persist to config entry options WITHOUT triggering integration reload.
        # async_update_entry fires the update listener which normally calls
        # async_reload — destroying all 255 entities for ~1s and causing card
        # flashes. The _skip_options_reload flag tells the listener to skip.
        new_options = {**self._entry.options}
        new_options[config_key] = value
        # Skip reload only for THIS exact payload (snapshot) — see async_update_options.
        self.coordinator._skip_options_reload = new_options
        self.hass.config_entries.async_update_entry(
            self._entry,
            options=new_options
        )

        # Publish state immediately — no full coordinator refresh needed.
        # The entity already has the correct value via _attr_native_value.
        # Derived recalculations (charging strategy) happen on the next 10s cycle.
        self.async_write_ha_state()

        _LOGGER.info(f"Updated {self.entity_description.key} to {value}")


class SEMPerChargerNumber(CoordinatorEntity, NumberEntity):
    """Per-charger number entity that stores its value in the charger's config dict (#193).

    The translation key is the **bare** ``config_key``, not ``description.key``.
    The description key carries the charger id (``charger_keba_target_soc``),
    so it can never be declared in ``strings.json`` — HA looked it up, missed,
    and silently fell back to ``entity_description.name``, which was a hardcoded
    English f-string. Nine per-charger sliders therefore read English on every
    install regardless of language (#677). The charger discriminator moved into
    a ``{charger}`` placeholder in the translated name instead, which keeps both
    properties at once.

    ``entity_id`` and ``unique_id`` still derive from ``description.key`` and
    are unchanged — this renames nothing on an existing install, it only makes
    the friendly name translatable.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SEMCoordinator,
        description: NumberEntityDescription,
        entry: ConfigEntry,
        charger_id: str,
        config_key: str,
        initial_value: float,
        charger_name: str = "EV Charger",
        default: float | None = None,
    ) -> None:
        """Initialize per-charger number entity."""
        super().__init__(coordinator)
        self._factory_default = default
        self._set_here = False
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_translation_key = config_key
        self._attr_translation_placeholders = {"charger": charger_name}
        self._attr_suggested_object_id = f"sem_{description.key}"
        self.entity_id = f"number.sem_{description.key}"
        self._entry = entry
        self._charger_id = charger_id
        self._config_key = config_key
        self._attr_native_value = initial_value

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success

    @property
    def device_info(self):
        """Return device information."""
        return self.coordinator.device_info

    @property
    def extra_state_attributes(self) -> dict[str, bool] | None:
        """(#1321) Whether the value is the owner's own: one SEM uses that is
        not the factory value, or one written here. The card shows an unset
        default as unknown ("Up to full"), not as a measured size. (#1455) A
        number with no factory value (``OWNER_VALUE_FACTORY``) makes no claim."""
        if self._factory_default is None:
            return None
        return {"set_by_user": self._set_here or self._stored_as_owner()}

    def _stored_as_owner(self) -> bool:
        """(#1321) The owner wrote it (a stored flag, set with the value), or
        the value SEM uses differs from the factory value. The factory value
        alone is what the setup form writes for everyone, so it stays unknown.

        (#1455) The value SEM uses is the one ``car_setting`` reads: this
        charger's own, else the flat key. It is compared with the factory
        value, never with a default built from the stored value itself (that
        compare always said "same", so a saved 81 kWh read "not set")."""
        config = getattr(self.coordinator, "config", None) or {}
        chargers = config.get("ev_chargers") or []
        # the entry this entity was built from: the build names an id-less one "ev_charger"
        mine = next((c for c in chargers
                     if isinstance(c, dict) and c.get("id", "ev_charger") == self._charger_id), {})
        if mine.get(f"{self._config_key}_by_owner"):
            return True
        used = _first_set(mine.get(self._config_key), config.get(self._config_key))
        if used is None:
            return False
        try:
            return float(used) != float(self._factory_default)
        except (TypeError, ValueError):
            return False

    async def async_set_native_value(self, value: float) -> None:
        """Update the per-charger setting value."""
        self._attr_native_value = value
        self._set_here = True

        # Shared per-charger write path (#485 K2) — owns the data-side
        # fallback, missing-charger recovery (#462/#464), coordinator
        # mirror and reload-skip arming. Do NOT inline a copy here; the
        # copy-paste class already produced one missed writer (#469).
        from . import persist_per_charger_option
        persist_per_charger_option(
            self.hass, self._entry, self.coordinator,
            self._charger_id, self._config_key, value, by_owner=True,
        )

        self.async_write_ha_state()
        _LOGGER.info(
            "Updated per-charger %s.%s to %s",
            self._charger_id, self._config_key, value,
        )


class SEMPerBatteryNumber(CoordinatorEntity, NumberEntity):
    """Per-battery reserve-SOC NUMBER (#523), persisted positionally into
    the ``battery_reserve_socs`` list key (idx-aligned to
    ``battery_power_list``).

    The battery-side mirror of :class:`SEMPerChargerNumber`, but positional
    — writes through :func:`persist_per_battery_option` (no reload).
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SEMCoordinator,
        description: NumberEntityDescription,
        entry: ConfigEntry,
        idx: int,
        count: int,
        initial_value: float | None,
        *,
        slot_list: str = "battery_reserve_socs",
        translation: str = "battery_reserve_soc",
        name: str = "Reserve SOC",
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._list_key = slot_list
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_translation_key = translation
        self._attr_name = name
        self._attr_suggested_object_id = f"sem_{description.key}"
        self.entity_id = f"number.sem_{description.key}"
        self._entry = entry
        self._idx = idx
        self._count = count
        self._attr_native_value = initial_value

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @property
    def device_info(self):
        return self.coordinator.device_info

    async def async_set_native_value(self, value: float) -> None:
        """Persist the reserve SOC (no reload). ``idx is None`` is the
        SINGLE-battery install → scalar ``battery_reserve_soc`` key."""
        if self._idx is None:
            from . import persist_global_option
            persist_global_option(
                self.hass, self._entry, self.coordinator,
                "battery_reserve_soc", value,
            )
            _LOGGER.info("Updated battery reserve SOC to %s", value)
        else:
            # (#1204) refused when this battery is gone (reload due)
            from . import persist_per_battery_option
            persist_per_battery_option(
                self.hass, self._entry, self.coordinator,
                self._idx, self._list_key, value, self._count,
                read_units=getattr(self.coordinator, "battery_control_units", None),
            )
            _LOGGER.info("Updated battery %d %s to %s", self._idx, self._list_key, value)
        self._attr_native_value = value
        self.async_write_ha_state()