"""Core configuration defaults for SEM Solar Energy Management integration."""
from typing import Final

DOMAIN: Final = "solar_energy_management"

# ============================================
# UPDATE & DELTA THRESHOLDS
# ============================================
DEFAULT_OBSERVER_MODE: Final = True  # A new install OBSERVES first — it
# shows what it WOULD do and waits for one deliberate switch before it
# commands anything. Was False until 29.08.2026, when a fresh install on
# a rig wired to a real KEBA became a second controller nobody chose and
# fed a car ~5 kWh in Off mode. An install default should never be the
# thing that starts touching someone's hardware.
DEFAULT_UPDATE_INTERVAL: Final = 10  # seconds - 10 seconds for highly accurate energy integration
# Missing legacy config must not silently require an inverter/load sensor lane.
# Grid-only remains fail-closed for the installation's upstream phase limit and
# matches the config flow's least-assumptive default.
DEFAULT_PHASE_GUARD_TOPOLOGY: Final = "grid_only"
# Cold-start recovery (#274): re-derive Energy Dashboard power sensors for this many
# update cycles while they're still unresolved (source integration not yet registered),
# then give up. ~40 cycles ≈ 7-20 min depending on update_interval.
ED_RESOLVE_MAX_ATTEMPTS: Final = 40

# Database protection levels
DATABASE_PROTECTION_MINIMAL: Final = 1   # All sensors enabled, normal updates
DATABASE_PROTECTION_BALANCED: Final = 2  # Reduced flow sensors, longer delays
DATABASE_PROTECTION_AGGRESSIVE: Final = 3  # Essential sensors only, max delays

# ============================================
# BATTERY MANAGEMENT DEFAULTS
# ============================================
DEFAULT_BATTERY_PRIORITY_SOC: Final = 30  # % - SOC zone floor: below this, all solar → battery, EV blocked
DEFAULT_BATTERY_SAFETY_SOC: Final = 60  # % - Safety threshold for discharge calculations
# 4-zone SOC strategy thresholds (see docs/ARCHITECTURE.md "SOC Zone Strategy")
DEFAULT_BATTERY_BUFFER_SOC: Final = 70  # % - Above: battery can discharge to help the EV (Zone 3 begins)
DEFAULT_BATTERY_AUTO_START_SOC: Final = 90  # % - Above: EV starts even without solar surplus (Zone 4)

# #576 — the home battery is a draggable device in the surplus priority list.
# Its position decides who reclaims its charge: loads ABOVE it (lower number)
# take the power that would charge the battery; loads BELOW it yield and the
# battery charges first. #576 default order is EV → battery → loads: the
# battery sits in the MIDDLE band (100), EV chargers above it (ev_surplus_
# priority, 1-10), and loads below it (LOAD_PRIORITY_BASE + ED position, 101+).
# So out of the box the EV charges before the battery and the battery charges
# before the loads — the user drags a load ABOVE the battery to make it reclaim.
# (The drag list renumbers everything 1..N, so the bands only seed the fresh,
# never-dragged order.) The synthetic device id.
DEFAULT_BATTERY_SURPLUS_PRIORITY: Final = 100
BATTERY_SURPLUS_DEVICE_ID: Final = "home_battery"

# #576 — loads seed below the battery band (100) by default so they yield to
# battery charging until dragged above it. Non-EV Energy-Dashboard devices seed
# at ``LOAD_PRIORITY_BASE + ED position``.
LOAD_PRIORITY_BASE: Final = 100

# #576 — default expected draw (W) for a surplus device with no power sensor to
# learn from (a plain relay). A saner floor than 0 W-at-discovery. When a power
# sensor IS present, ``calibrate_rated_power()`` learns the real draw from here.
DEFAULT_DEVICE_RATED_POWER: Final = 1000

# #1067 — a load's rating is the power it HOLDS, not one reading. A
# compressor or motor start reads several times the running draw for a
# few seconds (a 200 W dehumidifier read ~1.4 kW once), and the rating
# only ever goes up, so one start pinned it for life. Live and from
# history, a level counts only once the sensor stayed at or above it
# for this long. A gap between live readings longer than
# ``RATED_POWER_SAMPLE_GAP_S`` starts the hold again; it must stay above
# the longest update interval the options allow (60 s).
RATED_POWER_HOLD_S: Final = 120.0
# (#1409) A set power the load exceeds by this much is worth a notice: the
# held level is at least 1.5x the setting AND 300 W above it.
SET_POWER_EXCEEDED_RATIO: Final = 1.5
SET_POWER_EXCEEDED_MIN_W: Final = 300.0
RATED_POWER_SAMPLE_GAP_S: Final = 90.0
# The rule a saved rating was learned under. A store without it (or with
# an older one) holds ratings learned from single readings: each is
# checked once more against the recorder before it is trusted (#1067).
RATED_POWER_RULE: Final = 2
# A start reads at most this many times what the load then holds. The
# re-check lowers a saved rating only to a level at least this share of
# it: a load left on but idle (a boiler at 4 W under a 2.5 kW rating) is
# not a start peak, and must not take the place of its rating. Generous
# on purpose: a rating set too low heals after one hold, a kept peak never.
RATED_POWER_START_PEAK_RATIO: Final = 20.0

# Battery Discharge Protection
DEFAULT_BATTERY_DISCHARGE_PROTECTION_ENABLED: Final = True  # Enable discharge protection during night charging
DEFAULT_BATTERY_MAX_DISCHARGE_POWER: Final = 5000  # Watts - Maximum allowed discharge (caps 1:1 home consumption matching)
DEFAULT_DISCHARGE_LIMIT_UPDATE_INTERVAL: Final = 60  # Seconds - How often to update discharge limits
DEFAULT_BATTERY_DISCHARGE_CONTROL_ENTITY: Final = ""
# (#902) Plausibility gates on battery INGESTION. A modbus source coming back
# from a dropout can publish one garbage sample (HA-PROD 02.09.2026: SOC 0 %
# and 22 806 824 W out of a 93 %, 5 kW LUNA, for one cycle). A value no
# battery can produce is treated exactly like a sensor that did not answer —
# the existing dark-read path — instead of steering a cycle.
BATTERY_SOC_MAX_STEP_PCT: Final = 25.0   # pp between two reads; a LUNA moves single digits per MINUTE
BATTERY_SOC_STEP_CONFIRM_READS: Final = 3  # a rejected level that persists this many reads IS the truth
# (#996) A runtime capability miss (no forecast integration, no export-limit
# entity) is remembered across restarts only once it has held: this many
# reads in a row AND at least CAPABILITY_MISS_HOLD_S. Same confirm-streak
# shape as the SOC step above — a Solcast forecast that is unavailable for
# one cycle must not drop the forecast rows at the next restart. A hit is
# remembered at once.
CAPABILITY_MISS_CONFIRM_READS: Final = 6
CAPABILITY_MISS_HOLD_S: Final = 600.0
BATTERY_POWER_PLAUSIBLE_MAX_W: Final = 100_000.0  # no home battery; 22.8 MW was 2 000x the hardware

# Sanity ceiling for one day of a metered category (#628). Solar, battery and
# EV have physical bounds to check against (kWp × 16 h, 3 × the battery size,
# chargers × amps × 24 h — see ``EnergyCalculator._daily_ceiling``); grid does
# not, so this is a pure unit-error trap — a Wh register read as kWh is 1000×
# out. No residential install imports or exports 1 MWh in a day. (#1295) The
# store's bound on a year's row is 366 days of it.
MAX_PLAUSIBLE_DAILY_KWH: Final = 1000.0

# (#988) How much energy must be leaving the house with no source other than
# the sun before a solar reading of 0 W is refused as a measurement. The
# Huawei feed on the reference install drops ~273 times a day and only some
# of those arrive as `unavailable`; 102 arrive as a hard 0 W, which is also
# what night looks like. Physics tells the two apart — a battery charging
# 1 267 W with no import and no discharge (PROD, 19.09 08:24) cannot be
# happening in the dark — and this is the margin that keeps ordinary
# rounding and meter skew out of it.
SOLAR_ZERO_REFUTED_W: Final = 200.0
# A SEM measurement entity keeps its last good value this long while its
# source is dark, marked ``stale_s``, before it goes unavailable. PROD's
# Huawei modbus blinks ~137x/day (p50 29 s, p99 114 s; 238 s the longest
# seen 03.09) — since #818/#875 every blink blanked the dashboard. The
# coordinator's own honesty (inputs_degraded, *_unavailable) is untouched;
# this is the SURFACE holding, and saying so. (03.09: "it was very
# stable before.")
SENSOR_DARK_READ_GRACE_S: Final = 180

# (#910) A one-report charger power blink (KEBA: 0.13 kW at 10 A while the
# box's own status still said charging) is a dark read, not a measurement —
# copied into ev_power it becomes a phantom 5 kW house spike for every
# consumer of the balance. The reader holds the last accepted value while the
# charger's status says charging and the read drops below RATIO of it, for at
# most HOLD_CYCLES cycles: two, because the median-of-3 lags one cycle behind
# a two-read blink. A real stop flips the status and ends the hold at once;
# the hold lives on the status, never on the clock. MIN_W keeps the start
# ladder (a car negotiating at 6 A) out of it.
EV_POWER_BLINK_RATIO: Final = 0.05
EV_POWER_BLINK_MIN_W: Final = 1000.0
EV_POWER_BLINK_HOLD_CYCLES: Final = 2
  # Entity ID for battery discharge control (e.g., number.batteries_maximale_entladeleistung)

# EV Charger Control Configuration
DEFAULT_EV_CHARGER_SERVICE: Final = ""  # Service for EV charger current control (e.g., "keba.set_current" for KEBA chargers without number entity)
DEFAULT_EV_CHARGER_SERVICE_ENTITY_ID: Final = ""  # Entity ID to use for service targeting (e.g., "binary_sensor.keba_p30_plug")

# EV Charging Parameters
DEFAULT_EV_RAMP_RATE_AMPS: Final = 2  # Max ±2A per 10s cycle during solar/night charging
DEFAULT_EV_CHARGING_MODE: Final = "auto"  # "auto" (forecast-aware), "pv" (solar+battery), "self_consumption" (true surplus only), "minpv" (min+PV), "now" (max), "off" (disabled)
# DEFAULT_EV_INITIAL_CURRENT removed (#553): "Vehicle Start Amps" retired —
# the start-kick (charge_stability) discovers the latch current itself.
DEFAULT_EV_MIN_CURRENT: Final = 6  # Amps - IEC 61851 minimum (increase for sensitive cars)

# Solar-path EV current-stability guards. The per-cycle set_current churn
# guards (median smooth, delta, debounce, enable/disable delays) live in
# coordinator/charge_stability.py with their own defaults. The
# v1.7.1-beta.14 ev_control.py copy and its
# DEFAULT_EV_MIN_CHANGE_AMPS / _MIN_CHANGE_INTERVAL_SEC /
# _SURPLUS_SMOOTH_WINDOW / _STATE_REFRESH_SEC constants were orphaned by
# the v1.7 arch rewrite (#461) and have been removed. Two config KEYS are
# still honoured (ev_enable_delay_seconds, ev_disable_delay_seconds) —
# read in coordinator._charge_stability_kwargs() and passed to
# ChargeStability.filter(). (#1528) The other five are fixed at the
# defaults in charge_stability.py.
#: (#1528) The shortest charge block and the shortest break between two
#: blocks, in seconds. Fixed.
EV_MIN_BLOCK_S: Final = 900
DEFAULT_EV_ENABLE_DELAY_SEC: Final = 60   # Seconds surplus must persist before a charge starts (evcc enable.delay = 1 min)
DEFAULT_EV_DISABLE_DELAY_SEC: Final = 180  # Seconds deficit must persist before a charge stops (evcc disable.delay = 3 min; was 300)
DEFAULT_EV_CHARGER_NEEDS_CYCLE: Final = False  # True = disable/enable cycle for session start (sensitive cars)
DEFAULT_EV_BATTERY_CAPACITY_KWH: Final = 40  # kWh — usable EV battery capacity
# (#1321/#1455) A per-charger value the card must tell from what every setup
# form writes: unset only while SEM uses this value and no `<key>_by_owner`
# flag says the owner confirmed it. number.py and config_flow.py read this one map.
OWNER_VALUE_FACTORY: Final = {"ev_battery_capacity_kwh": DEFAULT_EV_BATTERY_CAPACITY_KWH}
DEFAULT_EV_TARGET_SOC: Final = 80  # % — target SOC for night charging

# ============================================
# EFFICIENCY CORRECTION FACTORS
# ============================================
# Based on Huawei Solar approach - accounts for real-world conversion losses

# Solar Inverter Efficiency (load-dependent, from datasheet curves)
DEFAULT_INVERTER_EFFICIENCY_LOW: Final = 0.90   # <10% load - startup inefficiencies
DEFAULT_INVERTER_EFFICIENCY_MED: Final = 0.95   # 10-20% load - medium efficiency
DEFAULT_INVERTER_EFFICIENCY_HIGH: Final = 0.98  # >20% load - optimal efficiency
DEFAULT_INVERTER_LOAD_THRESHOLD_LOW: Final = 10  # % load threshold for low efficiency
DEFAULT_INVERTER_LOAD_THRESHOLD_MED: Final = 20  # % load threshold for medium efficiency

# Battery Round-Trip Efficiency (typical Li-ion losses)
DEFAULT_BATTERY_CHARGE_EFFICIENCY: Final = 0.95   # Charging efficiency (5% heat loss)
DEFAULT_BATTERY_DISCHARGE_EFFICIENCY: Final = 1.0 # Discharge uses raw value (loss in charge)

# EV Charger Efficiency (AC to DC conversion)
DEFAULT_EV_CHARGER_EFFICIENCY: Final = 0.92  # Typical for KEBA/Wallbox chargers (8% loss)

# Grid Import/Export (minimal losses for direct metering)
DEFAULT_GRID_EFFICIENCY: Final = 1.0  # Grid meter measures after all losses

# Energy Source Configuration
DEFAULT_ENERGY_SOURCE_PRIORITY: Final = "auto"  # auto, hardware, riemann, manual
DEFAULT_RIEMANN_INTEGRATION_ENABLED: Final = True  # Enable Riemann fallback sensors
DEFAULT_AUTO_CREATE_MISSING_ENERGY: Final = True  # Auto-create missing energy sensors

# Energy Source Types
ENERGY_SOURCE_HARDWARE: Final = "hardware"
ENERGY_SOURCE_RIEMANN: Final = "riemann"
ENERGY_SOURCE_MANUAL: Final = "manual"
ENERGY_SOURCE_NONE: Final = "none"

DEFAULT_PREFER_HARDWARE_ENERGY: Final = True  # Prefer hardware energy sensors over calculated
DEFAULT_ENERGY_SOURCE_AUTO: Final = True  # Auto-select best available energy source

# ============================================
# SOLAR & POWER DEFAULTS
# ============================================
DEFAULT_MIN_SOLAR_POWER: Final = 1000  # Watts
DEFAULT_MIN_EXCESS_POWER: Final = 500  # Watts
DEFAULT_BATTERY_ASSIST_MAX_POWER: Final = 4500  # Watts — max battery discharge for EV assist
DEFAULT_BATTERY_ASSIST_MIN_SURPLUS: Final = 1200  # Watts — solar surplus required before battery assists the EV (below this, battery is off-limits to the car)
# (arc #921) the export guard's two holds, the morning EV window and its drain floor
DEFAULT_EXPORT_GUARD_ENGAGE_S: Final = 120      # seconds a NEGATIVE level must hold before the cut
DEFAULT_EXPORT_GUARD_RELEASE_S: Final = 300     # seconds an OPEN meter must hold before the release
DEFAULT_EV_MORNING_WINDOW_HOURS: Final = 2.0    # hours before departure the pack may feed the car
DEFAULT_BATTERY_MORNING_DRAIN_FLOOR_SOC: Final = 50  # % the morning window may drain the pack to
DEFAULT_BATTERY_CAPACITY_KWH: Final = 15  # kWh — total usable battery capacity

# ============================================
# CHARGING CURRENT DEFAULTS
# ============================================
DEFAULT_MIN_CHARGING_CURRENT: Final = 6  # Amps
DEFAULT_MAX_CHARGING_CURRENT: Final = 32  # Amps (KEBA P30 supports 6-32A range)
DEFAULT_VOLTAGE_PER_PHASE: Final = 230  # Volts
DEFAULT_PHASES: Final = 3
DEFAULT_POWER_FACTOR: Final = 0.8  # For power calculations

# ============================================
# DAILY TARGETS & LIMITS
# ============================================
DEFAULT_DAILY_EV_TARGET: Final = 10  # kWh
DEFAULT_SESSION_LIMIT: Final = 10  # kWh per session during hysteresis

# ============================================
# TIME SCHEDULES
# ============================================
DEFAULT_NIGHT_START_OFFSET_MIN: Final = 30  # minutes after sunset the night window opens (0..400)
DEFAULT_NIGHT_LATEST_END: Final = 7.0      # 07:00 — ceiling: night mode always ends by this (hours as float)
DEFAULT_DAILY_RESET: Final = "00:00"
DEFAULT_DAILY_ENERGY_OFFSET: Final = "07:00"  # Daily energy reset time (handles night charging across midnight)

# EV charge-target deadline (#246, Phase 2) — per-charger "reach Min by HH:MM".
# Defaults to the night window's latest end (07:00) so behaviour is unchanged
# until a user sets an earlier deadline.
DEFAULT_EV_TARGET_TIME: Final = "07:00"
# How close (hours) to the deadline before night current is scaled up to hit it.
# Outside this window the gentle ramp / cheap-hour logic still runs.
EV_DEADLINE_LOOKAHEAD_HOURS: Final = 12.0

# ============================================
# KEBA SERVICES
# Services: keba.start, keba.stop, keba.set_curr, keba.set_energy, keba.authorize
# Documentation: https://www.home-assistant.io/integrations/keba/
# ============================================
KEBA_DOMAIN: Final = "keba"
KEBA_SERVICE_START: Final = "enable"             # Enable/start charging
KEBA_SERVICE_STOP: Final = "disable"             # Disable/stop charging
KEBA_SERVICE_SET_CURRENT: Final = "set_current"  # Set max current in Ampere
KEBA_SERVICE_SET_ENERGY: Final = "set_energy"    # Set session target energy in kWh
# #553 — box-level idle-guard, armed by stop_session() and released by every
# SEM start. 1 kWh is the MINIMUM the keba-kecontact library accepts
# (set_energy rejects 0 < energy < 1 — live-verified on a real P30: 0.001 was
# a silent no-op, 1.0 stores and clears). At 1 kWh this is a RUNAWAY CAP, not
# a per-retry stop: while SEM is alive its policing (#552) kills a rogue
# auto-start within a cycle anyway; the guard bounds the damage when SEM is
# down/restarting (a rogue session then ends at the box after 1 kWh instead
# of charging unbounded). Eliminating the per-retry drain entirely would need
# deauthorize-on-idle — deliberately NOT used (keba.authorize put the box in
# an auth-rejected state on PROD 2026-06-02; needs a supervised experiment).
KEBA_IDLE_GUARD_KWH: Final = 1.0
KEBA_SERVICE_AUTHORIZE: Final = "authorize"      # Authorize with RFID tag
KEBA_COMMAND_DELAY: Final = 2  # seconds between commands

# ============================================
# CALCULATION FORMULAS
# ============================================
FORMULAS: Final = {
    # Available power calculation
    "available_power": """
        solar_power - home_consumption + battery_discharge - battery_charge
        + (grid_import_allowed if grid_allowed else 0)
    """,

    # Charging current from power
    "power_to_current": """
        power / (phases * voltage * power_factor)
    """,

    # Safe discharge power based on SOC
    "safe_discharge": """
        if soc >= battery_buffer_soc:
            battery_assist_max_power (proportional by zone)
        elif soc > safety_threshold:
            (soc - safety_threshold) * 50  # 50W per % above safety
        else:
            0
    """,
}

# ============================================
# LOAD MANAGEMENT & TARGET PEAK CONTROL
# ============================================
# Target peak limits and thresholds
DEFAULT_TARGET_PEAK_LIMIT: Final = 5.0  # kW - Main target to never exceed
DEFAULT_WARNING_PEAK_LEVEL: Final = 4.5  # kW - Early warning level
DEFAULT_EMERGENCY_PEAK_LEVEL: Final = 6.0  # kW - Hard emergency limit
DEFAULT_PEAK_HYSTERESIS: Final = 0.2  # kW - Prevent rapid cycling; (#1528) fixed, no setting

# (#717) The peak levels are a RATIO of the target, not fixed kilowatts.
# The install flow asks only for the target, and a flat 4.5/6.0 pair is only
# sensible next to a 5.0 kW target: on a North-American 200 A service (38 kW)
# it would put the house into EMERGENCY shedding at 6 kW — an oven plus a
# dryer. These ratios reproduce the two constants above exactly at the 5.0
# default (5.0 x 0.9 = 4.5, 5.0 x 1.2 = 6.0), so a default install is
# byte-identical to what it was before.
WARNING_PEAK_RATIO: Final = 0.9  # warning fires just below the target
EMERGENCY_PEAK_RATIO: Final = 1.2  # emergency is the hard limit above it

# Grid service sizes vary far more than a European fuse box suggests: a US
# 400 A split-phase service carries ~77-80 kW continuous, and a 3x100 A
# European connection ~69 kW. The ceiling is a UI bound, not a
# recommendation, so it is set to cover every residential service rather
# than the common case (#717 — was 15 kW, which no US install could use).
MIN_PEAK_LIMIT_KW: Final = 1.0
MAX_PEAK_LIMIT_KW: Final = 80.0
PEAK_LIMIT_STEP_KW: Final = 0.1

# (#716/#717) "My grid connection is not the constraint — stop rationing
# against it." Deliberately a BOOLEAN and not ``target_peak_limit == 0``:
# the 0-as-unlimited sentinel is exactly what bit the energy planner
# (#638 finding #5), where a config key nothing ever wrote read as 0, was
# taken to mean "no limit", and offered a 10 kW EV slot on a 5 kW house.
# A missing key must fail CLOSED — absent means "respect the limit".
DEFAULT_PEAK_LIMIT_UNLIMITED: Final = False

# Load management settings
# (#897) OFF on a fresh install. The shedder switches off house circuits; a
# first run must not arm it unasked (forum #30 — a Span panel shed circuit
# by circuit at a 5 kW ceiling nobody chose). Existing installs carry their
# own value: the install flow has seeded the key since v1.0.0.
DEFAULT_LOAD_MANAGEMENT_ENABLED: Final = False
DEFAULT_LOAD_SHEDDING_DELAY: Final = 5  # seconds - Delay before shedding
DEFAULT_LOAD_RESTORE_DELAY: Final = 30  # seconds - Delay before restoring
DEFAULT_MIN_ON_DURATION: Final = 300  # seconds - Minimum time device stays on (anti-flicker)
DEFAULT_MIN_OFF_DURATION: Final = 60  # seconds - Minimum time device stays off (anti-flicker)
PEAK_SAFETY_MARGIN: Final = 0.5  # kW - Safety margin when limiting EV charging for peak

# ============================================
# SURPLUS CONTROLLER (Phase 0)
# ============================================
DEFAULT_REGULATION_OFFSET: Final = 50  # Watts - always keep small export to grid
DEFAULT_SURPLUS_CONTROL_ENABLED: Final = True

# ============================================
# TARIFF SETTINGS (Phase 1)
# ============================================
DEFAULT_TARIFF_MODE: Final = "static"  # static, dynamic
DEFAULT_CHEAP_PRICE_THRESHOLD: Final = 0.15  # CHF/kWh
DEFAULT_EXPENSIVE_PRICE_THRESHOLD: Final = 0.35  # CHF/kWh
DEFAULT_ELECTRICITY_IMPORT_RATE: Final = 0.3387  # CHF/kWh daytime (HT) incl. VAT
# (#1040) No off-peak default: an unsaved off-peak rate IS the import rate
# (coordinator._cfg_tariff_rates). DEFAULT_ELECTRICITY_NT_RATE had no reader.
DEFAULT_DEMAND_CHARGE_RATE: Final = 4.32  # CHF/kW/month incl. VAT (default residential base tariff)

# ============================================
# HEAT PUMP SETTINGS (Phase 2)
# ============================================
DEFAULT_HEAT_PUMP_ENABLED: Final = False
DEFAULT_HEAT_PUMP_PRIORITY: Final = 4
DEFAULT_HEAT_PUMP_MIN_POWER: Final = 2000  # Watts
DEFAULT_HEAT_PUMP_BOOST_OFFSET: Final = 2.0  # Degrees
DEFAULT_HEAT_PUMP_FORCE_ON_THRESHOLD: Final = 5000  # Watts
# (#1081) A typical air-source heat pump's seasonal average; a flat
# number until a user enters their own — a real curve is a later part.
DEFAULT_HEAT_PUMP_COP: Final = 3.0

# Hot water settings
DEFAULT_HOT_WATER_ENABLED: Final = False
DEFAULT_HOT_WATER_PRIORITY: Final = 6
DEFAULT_HOT_WATER_POWER: Final = 2000  # Watts

# ============================================
# PV PERFORMANCE (Phase 5)
# ============================================
DEFAULT_SYSTEM_SIZE_KWP: Final = 10.0
DEFAULT_INVERTER_MAX_POWER_W: Final = 10000

# ============================================
# ENTITY ID REFERENCES
# ============================================
# Used for internal state lookups — avoids magic strings scattered across modules.
# Full entity_ids — match the ids the entities force in their __init__
# (``switch.sem_<key>`` / ``sensor.sem_<key>``). These are looked up verbatim
# via ``hass.states.get(...)`` — do NOT prepend a platform prefix at the call
# site (that produced a dead three-segment id and silently broke the lookup).
ENTITY_OBSERVER_MODE_SWITCH: Final = "switch.sem_observer_mode"
# #594 — SEM's own vacation-mode switch (one of the two activation sources;
# the other is the optional external ``vacation_mode_entity`` config key).
ENTITY_VACATION_MODE_SWITCH: Final = "switch.sem_vacation_mode"
ENTITY_SOLAR_POWER: Final = "sensor.sem_solar_power"

# HA state constants (avoid magic strings)
STATE_UNKNOWN: Final = "unknown"
STATE_UNAVAILABLE: Final = "unavailable"

# (#979) Home Assistant's recorder refuses an entity whose attributes exceed
# this — ``homeassistant.components.recorder.db_schema.MAX_STATE_ATTRS_BYTES``.
# It is all-or-nothing: ONE oversize attribute means the entity's whole
# attribute set is never stored, so its history is empty forever and the log
# carries "State attributes for X exceed maximum size of 16384 bytes" every
# cycle. RienduPre (#979, 2.1.0-beta.29) hit it on ``diag_charger_control``,
# which hung the full #814 detection report — a payload that grows with the
# install — on a channel with a hard cap nothing in SEM ever checked.
RECORDER_MAX_STATE_ATTRS_BYTES: Final = 16384
# HA lays its own attributes over ``extra_state_attributes`` before the
# recorder measures the set — ``friendly_name``, ``unit_of_measurement``,
# ``device_class``, ``state_class``, ``icon`` — and excludes only
# ``attribution``/``restored``/``supported_features``. The budget SEM
# measures against is the cap minus room for those: 15 000 bytes, the
# figure the energy-plan sensor has used since #581 (the challenge record
# refuted a 90 % rule that had moved it by 255 bytes).
RECORDER_ATTR_HEADROOM_BYTES: Final = 1384
RECORDER_ATTR_BUDGET_BYTES: Final = RECORDER_MAX_STATE_ATTRS_BYTES - RECORDER_ATTR_HEADROOM_BYTES

# (#1068) Soak flag, not a setting: the plan's day follows measured yield.
# Off until the PROD soak proves it; then the default flips and the key
# retires. Set with the set_option service, never a GUI control.
CONF_INTRADAY_FORECAST: Final = "intraday_forecast"
DEFAULT_INTRADAY_FORECAST: Final = False

# (#1088) Grid CO2 intensity: an optional pick when the crawler's unit-based
# find is not the source the user means. Unset = the crawler's first find.
CONF_GRID_CO2_ENTITY: Final = "grid_co2_entity"
# (#1088) Soak flag, not a setting: CO2 avoided counts each kWh at the
# grid's live intensity instead of the fixed Swiss average. Off until the
# PROD soak; then the default flips and the key retires (set_option only).
CONF_CO2_LIVE_INTENSITY: Final = "co2_live_intensity"
DEFAULT_CO2_LIVE_INTENSITY: Final = False

# (#1082) Outdoor temperature: an optional pick (a sensor or a weather
# entity) when the crawler's find is not the thermometer the user means.
# Unset = the crawler's outdoor sensor, else the HA weather entity. The key
# is the one SEM always read; it now has a picker in the GUI.
CONF_OUTDOOR_TEMPERATURE_ENTITY: Final = "outdoor_temperature_entity"
# (#1082) Soak flag, not a setting: the home-load forecast adds what the
# temperature explains (degree hours). It LEARNS from day one either way;
# the flag only lets the plans use it. Off until the PROD soak.
CONF_TEMPERATURE_LOAD_FORECAST: Final = "temperature_load_forecast"
DEFAULT_TEMPERATURE_LOAD_FORECAST: Final = False

# (#1083) Soak flag, not a setting: tag each finished day (sunny / grey /
# car / cheap / data gap) for the replay tool. It only records. Off until the
# PROD soak; set with the set_option service, never a GUI control.
CONF_DAY_TAGS: Final = "day_tags"
DEFAULT_DAY_TAGS: Final = False

# (#1083) The Simulation tab switch: shows the tab, turns day tagging on and
# backfills 90 days of tags. A person's choice — persisted like the other
# switch flags (``persisted_flags``).
CONF_SIMULATION_TAB: Final = "simulation_tab"

# (#1021) The grid operator's reduce-load relay (§14a EnWG, ripple control).
# Unset = inert. Any binary_sensor / input_boolean the user picks.
CONF_SHED_SIGNAL_ENTITY: Final = "shed_signal_entity"
# kW cap while the relay is on, or a sensor entity publishing it (EEBus LPC
# through an integration). Unreadable → 4.2 kW, the legal floor.
CONF_SHED_SIGNAL_LIMIT: Final = "shed_signal_limit"
DEFAULT_SHED_SIGNAL_LIMIT: Final = 4.2
# Per device: this load sits behind the operator's relay (CH ripple control).
CONF_BEHIND_OPERATOR_RELAY: Final = "behind_operator_relay"
