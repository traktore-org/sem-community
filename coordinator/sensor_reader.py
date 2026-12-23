"""Sensor reading module for SEM coordinator."""
from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from collections.abc import Mapping
from typing import Any, Dict, Optional, Tuple
from dataclasses import dataclass, replace

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import repair_issues as _ri
from .battery_sensor_check import battery_problems as _battery_problems
from ..const import BATTERY_FLIP_SENSORS_KEY, DOMAIN

from .types import FleetEvPower, PowerReadings
from .charger_adapters.status_enum import (
    classify_charger_status,
    is_cable_present,
)
from .grid_sign import (
    GridSignDecision, GridSignEvidence, grid_sign_decision, lock_base,
)
from .sign_audit import CounterCorrelationAudit, SplitSensorExclusivityAudit
from .units import (
    energy_state_to_kwh,
    finite_float,
    is_energy_unit,
    normalize_unit,
    power_state_to_watts,
    temperature_state_to_celsius,
)

from ..ha_energy_reader import (
    DECLARED_NONE, DECLARED_STANDARD,
    battery_declared_kind, battery_units, declared_sign, energy_counters,
    grid_declared_kind, left_alone_counters, one_battery_soc,
    other_battery_socs, unit_energy_counters, unit_soc_sensor,
    unpowered_battery_socs, unsourced_counters,
)
from ..utils.log_gate import log_on_change
from ..utils.own_entity import is_sem_entity
from ..utils.device_fields import device_only_field
from ..consts.role_lexicon import role_for
from ..consts.core import (
    EV_POWER_BLINK_HOLD_CYCLES,
    EV_POWER_BLINK_MIN_W,
    EV_POWER_BLINK_RATIO,
    BATTERY_POWER_PLAUSIBLE_MAX_W,
    BATTERY_SOC_MAX_STEP_PCT,
    BATTERY_SOC_STEP_CONFIRM_READS,
    SOLAR_ZERO_REFUTED_W,
    SENSOR_DARK_READ_GRACE_S,
)

_LOGGER = logging.getLogger(__name__)

# #593 — battery lifetime-cycle sensor autodetect keywords (EN + DE + common
# integration names). Extend this list as new hardware is reported — that is how
# the supported-hardware autodetect is maintained (see the manual override in
# the coordinator as the last-resort fallback).
_CYCLE_KEYWORDS = (
    "cycles", "cycle_count", "charge_cycles", "battery_cycles",
    "zyklen", "ladezyklen", "lade_zyklen",   # Sonnenbatterie / Huawei (DE)
    "full_cycles", "equivalent_full_cycles",
)
_CYCLES_UNSET = object()  # cache sentinel distinct from a None result

# What a battery SOC sensor is called. Shared by detection
# (``_auto_detect_battery_soc``) and by the existence probe
# (``_soc_candidate_exists``) — the two must agree on what counts as a
# candidate, or "no readable candidate" and "no candidate" stop being
# comparable answers (#638 finding #3).
_SOC_NAME_KEYWORDS = ("soc", "state_of_charge", "batterieladung",
                      "battery_level", "charge_level")


def _soc_shaped(device_class: Any, unit: Optional[str]) -> bool:
    """(#1373) Can a sensor whose NAME holds a SOC word be a level? Only in
    % (or as a battery level). A name holds letters, not a quantity:
    ``soc_status`` and ``soc_limit`` are codes, 0 while all is well, and
    were read as an empty battery."""
    return (unit or "").strip() == "%" or device_class == "battery"


# (#1373) Words of a SOC setting, not of the level: ``min_soc``,
# ``soc_set``, ``target_soc``, ``end_of_discharge_soc``, ``state_of_health``.
# Matched as whole words of the id (``reset`` holds no ``set``).
_SOC_SETTING_WORDS = frozenset((
    "min", "max", "minimum", "maximum", "target", "set", "setpoint",
    "limit", "soclimit", "reserve", "cutoff", "cut", "end", "eod", "backup",
    "floor", "health", "soh", "lower", "upper", "hold", "low", "shutdown",
    "restart",
))


def _soc_setting(entity_id: str, beside: str = "") -> bool:
    """(#1373) Does the id name a SOC setting rather than the level?

    A word the battery's power sensor id holds too is the device's name
    (an inverter model ``max``), not a setting."""
    words = set(entity_id.split(".", 1)[-1].lower().split("_"))
    words -= set(beside.split(".", 1)[-1].lower().split("_"))
    return bool(words & _SOC_SETTING_WORDS)


# (#1375) Words of a code, not a level: ``soc_status`` is 0 while all is well.
_SOC_CODE_WORDS = frozenset((
    "status", "code", "mode", "flag", "error", "alarm", "warning", "fault",
    "state", "type",
))


def _soc_unitless_level(entity_id: str, device_class: Any,
                        unit: Optional[str], beside: str = "") -> bool:
    """(#1375) A sensor with a SOC word in its name but no unit and no class,
    on a home with one battery: the last candidate, below every %-shaped
    one. The SOC word must be a whole word of the id (``plug_socket_temp``
    holds ``soc`` and is no level). Not a setting (``soc_limit``) and not a
    code (``soc_status``, ``soc_state``, ``soc_type``): those stay out, as
    #1373 has it."""
    if (unit or "").strip() or device_class:
        return False
    obj = "_" + entity_id.split(".", 1)[-1].lower() + "_"
    if not any(f"_{kw}_" in obj for kw in _SOC_NAME_KEYWORDS):
        return False
    # ``state_of_charge`` holds the code word ``state`` and is a level word
    words = set(obj.replace("_state_of_charge_", "_").strip("_").split("_"))
    return not (words & _SOC_CODE_WORDS) and not _soc_setting(entity_id, beside)


def _picked_soc_present(hass: Any, pick: str) -> bool:
    """(#1373) Is the SOC sensor picked in HA's battery dialog there: a
    state, or a registry entry not disabled? A sensor still coming up is
    there; a renamed or removed one is not, and a fleet that counted it
    would wait for it for ever. Until HA has started, a sensor with no
    registry entry (YAML, no unique_id) may still come: it counts."""
    if hass.states.get(pick) is not None:
        return True
    try:
        entry = er.async_get(hass).async_get(pick)
    except Exception:  # noqa: BLE001 — no usable registry (stub hass)
        entry = None
    if entry is not None:
        return not entry.disabled_by
    return getattr(hass, "state", CoreState.running) is not CoreState.running


def _own_stems(ed_config: Any, battery_power_entity: str) -> list:
    """(#1373) The name stems the SOC search tries for this battery,
    longest first. In a fleet, a stem another battery's name starts with
    too is not this battery's, and nor is any shorter one: ``home_battery``
    is the stem of ``home_battery_power`` and of ``home_battery_2_power``,
    and b2 found b1's ``home_battery_soc`` through it while its own level
    was not up yet. A shared stem stays with the one battery whose name
    adds the fewest words to it (``home_battery`` + ``power`` is b1's);
    a tie gives it to none, and that battery is left to its device
    (strategy 2)."""
    parts = battery_power_entity.split(".", 1)[1].split("_")
    units = battery_units(ed_config)
    others = ([u.split(".", 1)[1].split("_") for u in units
               if u != battery_power_entity and "." in u]
              if battery_power_entity in units else [])
    stems = []
    for k in range(len(parts), 1, -1):
        mine = len(parts) - k
        if any(o[:k] == parts[:k] and len(o) - k <= mine for o in others):
            break           # a shorter stem is shared the same way
        stems.append("_".join(parts[:k]))
    return stems

#: (#1306) words that make a "capacity" sensor something other than a size
_NOT_A_SIZE_WORDS = ("remaining", "available", "left", "today", "daily",
                     "percent", "state_of", "verbleib", "restkapaz")
_CAPACITY_KEYWORDS = (
    "akkukapazit", "rated_capacity", "battery_capacity",
    "rated_energy", "nennkapazit", "usable_capacity",
)


def _capacity_kwh_of_state(state) -> Optional[float]:
    """A battery's nameplate kWh read off one sensor state, or None when the
    state is dark, a SOC percentage, or outside 1-200 kWh (#84, #250, #641)."""
    if state is None or state.state in ("unknown", "unavailable", None):
        return None
    unit = normalize_unit(state)
    dc = state.attributes.get("device_class")
    # "Battery Capacity" on SolaX (and others) is the SOC percentage, not
    # rated energy: an 80 % SOC read as 80 kWh (#250).
    if dc == "battery" or unit in ("%", "percent"):
        return None
    try:
        value = finite_float(state.state)
    except (ValueError, TypeError):
        return None
    if value <= 0:
        return None
    # #641 — the unit half goes through units.py (an MWh-labelled counter
    # converts too). The > 500 magnitude rule is ONLY for an UNLABELLED
    # value; after a unit conversion it would halve a 600 kWh bank twice.
    value = energy_state_to_kwh(state, default=value)
    if not unit and value > 500:
        value /= 1000  # unlabelled Wh → kWh
    return value if 1 <= value <= 200 else None


# #743 — export-limit entity autodetection. Curated per-brand keyword
# list, same maintenance story as the battery-cycles autodetect (#593): a
# new brand's entity name goes here, tests in
# test_743_export_limit_autodetect.py.
# (#996) How often a missing export-limit entity is looked for again. The
# scan reads one device's registry entries (an indexed lookup).
EXPORT_LIMIT_RESCAN_S = 300.0

EXPORT_LIMIT_KEYWORDS = (
    "export_limit",            # generic / GoodWe (grid_export_limit)
    "export_limitation",       # SolarEdge modbus packs
    "export_control",          # SolaX (export_control_user_limit)
    "feed_in_limit",           # generic feed-in naming
    "maximum_feed_in",         # Victron ESS
    "max_feed_in",             # Victron ESS (short form)
    "active_power_control",    # Huawei (wlcrs/huawei_solar)
    "einspeiselimit",          # DE-named templates
    "einspeisebegrenzung",     # DE-named templates
    "zero_export",             # zero-export toggles
)


# #739 — the one "actually charging" power floor, shared by the published
# charging badge and the plug-sensor physics inference. Matches the
# adapters' own convention (``keba.py: handshake_power_w = 500``;
# ``charger_types.py``: "prefer power_w > 500 … treat ``charging`` as
# informational"). KEBA idles at ~110–140 W; a real ≥6 A charge is
# ≥1.38 kW single-phase — 500 W separates the two with margin on both
# sides. The previous 100 W sat BELOW the standby draw, so an idle box
# inferred a phantom connection (#739, live on PROD 08.08.2026).
EV_ACTIVE_CHARGE_FLOOR_W = 500.0

# Known patterns for split grid power sensors — the LAST tier, and the weakest.
# GRID_TRIGGER_HINTS is derived from these and used in __init__.py to
# pre-filter new sensor events. Adding a new brand here automatically
# updates the trigger filter — no second file to keep in sync.
#
# (#947) These match ENTITY IDS — a guess about one house — where the #915
# roster matches an integration's own DECLARED keys. ``_declared_split_grid_power``
# runs first for exactly that reason, and whatever these still pick has to
# corroborate against the grid energy counters before SEM steers on it.
#
# The trailing comments used to be claims; they are now evidence, from an audit
# of every cached upstream vocabulary (#947). Read "declared by" as: integrations
# whose own repository declares a key containing this string.
#   * ``power_production`` is declared by forecast_solar
#     (``power_production_next_12hours``) and enphase_envoy
#     (``current_power_production``) — SOLAR production. It is the string that
#     made SEM read a solar forecast as the reporter's grid export meter. It is
#     kept because it IS a real older-DSMR entity_id, and entity_ids are the
#     namespace these match in; it is now harmless because a guess no longer
#     steers unproven.
#   * ``power_consumption`` is likewise declared by blebox, connectlife and a
#     Daikin COMPRESSOR.
#   * (#1222) Two grid meter integrations DO declare these words for their
#     pair. The lexicon takes the words for those two only (``brand_any`` in
#     ``consts/role_lexicon.py``), so the declared tier finds them in any
#     language.
#   * ``from_grid_power`` and ``consumption_from_grid`` matched NOTHING in any
#     cached vocabulary. They are kept rather than deleted because absence from
#     the declared corpus is not proof of absence from a user's entity_ids, and
#     the corroboration gate makes an idle pattern cost nothing.
# Real DSMR declares ``current_power_usage``/``current_power_return``
# (dsmr_reader) and ``current_electricity_usage``/``current_electricity_delivery``
# (core dsmr, #1189); both pairs live in the lexicon, which is where a name
# becomes evidence. Core dsmr's entity_ids follow the user's language:
# ``power_consumption`` is its English name only, and a Dutch or German meter
# (``energieverbruik``, ``stromverbrauch``) is found by its key alone.
IMPORT_PATTERNS: tuple[str, ...] = (
    "import_from_grid",       # growatt_server (declared)
    "pac_to_user",            # growatt_server TLX (declared)
    "grid_import",            # anker_solix, eg4_web_monitor, abb (declared)
    "from_grid_power",        # no declared match found
    "power_consumption",      # a grid meter in one integration (brand_any)
    "consumption_from_grid",  # no declared match found
    "import_power",           # eg4_web_monitor (declared); also easee, a CHARGER
    "grid_imported_power",    # senec (declared)
)
EXPORT_PATTERNS: tuple[str, ...] = (
    "export_to_grid",         # growatt_server (declared)
    "pac_to_grid",            # growatt_server TLX (declared)
    "grid_export",            # anker_solix, eg4_web_monitor, abb (declared)
    "to_grid_power",          # anker_solix sub-flows only (battery_to_grid_power)
    "power_production",       # SOLAR, except two meters (brand_any)
    "export_power",           # eg4_web_monitor (declared); also easee, a CHARGER
    "grid_exported_power",    # senec (declared)
)
# (#1225) ESPHome's dsmr component — the SlimmeLezer and the P1 readers built
# on it — names the pair "Power Consumed" / "Power Produced". The names come
# from the device's firmware, so there is no integration key to declare. The
# same words name other things: Sinapsi Alfa's "Power Produced" is its SOLAR
# output, Silla Prism has "Power produced by PV", P1 Monitor has "Power
# consumed phase L1", and an ESPHome CT monitor may say "Solar Power
# Produced". So they are asked on that one platform, and only as the WHOLE
# name the firmware gave the sensor: the registry's ``original_name``, or the
# object id at the end of ESPHome's unique_id (``<mac>-sensor-power_consumed``).
# Both stay the same when the user renames the entity_id.
# platform → (import name, export name), as object ids.
PLATFORM_SPLIT_GRID_NAMES: dict[str, tuple[str, str]] = {
    "esphome": ("power_consumed", "power_produced"),
}
GRID_TRIGGER_HINTS: tuple[str, ...] = tuple(set(
    IMPORT_PATTERNS + EXPORT_PATTERNS
    + tuple(w for pair in PLATFORM_SPLIT_GRID_NAMES.values() for w in pair)))

# (#1225) A phase row is part of the meter, never all of it. A whole-meter
# row on the same tier wins over it, and a phase row that is still picked
# (a home with phase rows only) is checked against the counters like a guess.
_PHASE_ROW = re.compile(r"(?:^|_)(?:phase_?(?:l?[1-3]|[a-c])|l[1-3])(?:_|$)")

# #461 brand-lookup tier: deterministic grid-sign convention per
# integration. The grid-power sensor's own ``platform`` (HA integration
# domain) tells us the sign convention with certainty for well-tested
# brands — far stronger than inferring it. Value = ``needs_negate``:
#   False → meter reports +=export already (SEM convention, no negation)
#   True  → meter reports +=import (HA convention, negate to SEM)
# Mirrors the pipeline patterns in tests/test_split_grid_integration.py
# and the CLAUDE.md sign table. Only HIGH-CONFIDENCE entries belong here:
# an unknown/mismatched platform simply falls through to the solar /
# counter detectors, but a WRONG entry here would mis-seed a real user
# (the 00e449c lesson) — so when in doubt, leave a brand out. The seed is
# still overridable by the solar detector (ground truth) and the manual
# flip, so it is a strong default, not an immutable verdict.
PLATFORM_GRID_SIGN_INVERT: dict[str, bool] = {
    # Pattern A — grid +=export (SEM), no negation
    "huawei_solar": False,
    "sma": False,
    # Pattern B — grid +=import (HA), negate
    "fronius": True,
    "enphase_envoy": True,
    "powerwall": True,
    "solaredge": True,
    "kostal_plenticore": True,
    # (#1172) HomeWizard: ``active_power_w`` is +=import. HA's own
    # integration defines the meter's production sensor as that value × −1,
    # "positive while producing". P1 meters only — see the table below.
    "homewizard": True,
    # Pattern C — grid +=export, no negation
    "goodwe": False,
    # Pattern D — grid +=import, negate
    "solax": True,
    # Deye via hass-deyecloud (#554): totalgridpower reports +=import /
    # −=export — live-verified from the reporter's diagnostics + observed
    # behavior (−4.9 kW while exporting, SEM read it as import until the
    # manual flip). HIGH-CONFIDENCE: platform string from his diagnostics.
    "deyecloud": True,
    # EG4 Web Monitor (#810): ``grid_power`` is power_to_user − power_to_grid
    # in the integration's own code, so +=import. Read off its source and
    # run against its Modbus path in a simulator; no EG4 diagnostics yet.
    "eg4_web_monitor": True,
}

# (#1172) An integration whose sign holds for some of its devices only: the
# seed applies when the meter's device model_id is listed. A HomeWizard P1
# reads the utility meter, so its direction is fixed. A HomeWizard kWh meter
# reads the way it was wired, so the counters decide, as they always did.
# (#1294) A listed model's sign is fixed, not a first guess: the read applies
# it on every cycle, over any lock (``SensorReader.grid_sign_fixed``).
PLATFORM_GRID_SIGN_MODELS: dict[str, tuple[str, ...]] = {
    "homewizard": ("HWE-P1",),
}

# #588 battery-sign brand-lookup tier — same semantics as PLATFORM_GRID_SIGN_INVERT
# but for the battery power sensor. Value = ``needs_negate``:
#   False → battery +=charge (SEM convention, no negation)
#   True  → battery +=discharge (opposite convention, negate to SEM)
# Only HIGH-CONFIDENCE entries belong here — same lesson as grid: a wrong
# entry here mis-seeds a real user, so when in doubt leave a brand out.
# The seed is overridable by the counter detector and the manual user flip.
PLATFORM_BATTERY_SIGN_INVERT: dict[str, bool] = {
    # SEM convention (+=charge): no negation
    "huawei_solar": False,
    "sma": False,
    # Opposite convention (+=discharge): negate
    "goodwe": True,
    "powerwall": True,
    "enphase_envoy": True,
    "solax": True,
}


# ── (#947) Corroborating a name-matched grid meter ──────────────────────
#
# When the Energy Dashboard hands SEM grid COUNTERS but no grid power entity,
# SEM scans every sensor in the house and matches import/export meters by a
# SUBSTRING of the entity_id (IMPORT_PATTERNS / EXPORT_PATTERNS above). Those
# patterns are brand names — ``power_production`` is the DSMR/P1 feed-in
# meter — and a substring is not evidence: on the #947 reporter's install it
# matched ``sensor.power_production_now``, a SOLAR FORECAST entity, which SEM
# then read as its grid export meter and steered the whole optimiser on.
#
# #911 answered that instance by EXCLUDING forecasts. A blacklist over every
# sensor in a house can never be complete — the import patterns alone reach
# ``power_consumption``, which names a heat pump, an appliance monitor and a
# UPS as readily as a meter. The root cause is not which names collide; it is
# that a pick made on NAME evidence is stored indistinguishably from one the
# user configured, and is trusted forever after.
#
# So a name-only pick is a CANDIDATE. It becomes a meter when it agrees with
# the thing SEM already has and did not guess at: the grid energy counter.
# Integrate the candidate over a window, compare against the counter's own
# delta over the SAME window, and let the house answer the question. A real
# meter tracks its counter; a forecast, a heat pump or a charger does not.
# Until the answer arrives SEM reports NO grid power and says so — "I could
# not tell" is a third value, never folded into a confident number.
#
# A pick with DEVICE evidence (a power sensor on the grid counter's own
# device — Growatt, DSMR, E3DC, Senec, every brand these patterns were
# written for) is not a guess and never enters this path.

#: Minimum energy on either side before a window may return a verdict. Below
#: this the comparison is noise against noise — a quiet night says nothing
#: about whether the candidate is the meter.
GRID_PROOF_MIN_KWH: float = 0.05
#: Minimum window length. Cloud counters (FusionSolar northbound, which is
#: what #947 runs) publish every few minutes; a window shorter than this
#: compares a 10 s integral against a counter that has not been written yet.
GRID_PROOF_MIN_S: float = 900.0
#: How far the integrated candidate may sit from the counter and still be the
#: same meter. Generous on purpose: the question is "is this the grid meter or
#: something else in the house", not "is it calibrated". A sub-load or an
#: unrelated sensor misses by far more than half.
GRID_PROOF_TOLERANCE: float = 0.5
#: A real meter cannot read nothing while its OWN counter advances. A sub-load
#: can and constantly does — a heat pump stops, the house keeps importing. Each
#: time a counter moves, the candidate must account for at least this fraction
#: of that move; one failure disqualifies the pair for the window. This is the
#: discriminator the energy tolerance cannot be: a sub-load that runs at 87 %
#: of house import passes any tolerance loose enough for a real meter's
#: sampling error, and is caught here the first time it switches off.
GRID_PROOF_MIN_SHARE: float = 0.2
#: A window cannot run forever waiting for MIN_KWH — a house that neither
#: imports nor exports for hours would leave the candidate unjudged and SEM
#: blind. At this age the window restarts with fresh baselines instead.
GRID_PROOF_MAX_S: float = 7200.0


#: Sentinel for "carry the previous verdict", so None (still asking) is
#: a value a caller can pass deliberately rather than a missing argument.
_UNSET = object()

#: (#1192) The source a "Fix grid sign" tap is bound to when SEM read no
#: grid meter. It applies to no meter, so never to one SEM finds later. A
#: flip with no source saved at all is from before the binding (#971).
NO_GRID_SOURCE = "none"


def _bid_place(bid) -> Optional[int]:
    """(#1205) The place a combined battery's id ``b<N>`` names (N - 1), or
    None for any other key (``__fleet__``, a damaged one)."""
    if not (isinstance(bid, str) and bid[:1] == "b" and bid[1:].isascii()
            and bid[1:].isdigit()):
        return None
    n = int(bid[1:])
    return n - 1 if n > 0 and bid == f"b{n}" else None


def _fresh_grid_proof() -> dict:
    """A corroboration window with nothing in it yet."""
    return {
        "pair": None,        # the (import, export) pick this window judges
        "verdict": None,     # None = still asking, True = agrees, False = does not
        "started": None,     # monotonic seconds
        "last_sample": None,
        "import_wh": 0.0,    # integral of the candidate import power
        "export_wh": 0.0,
        "import_base": None,  # counter reading at window start
        "export_base": None,
        "step_import": None,  # counter + integral at the last counter MOVE
        "step_export": None,
        "step_wh_import": 0.0,
        "step_wh_export": 0.0,
        "contradictions": 0,  # counter advanced while the candidate read ~nothing
        "reported": None,    # last verdict pushed to the log/Repair
    }


def _note_read(reader, entity_id: str) -> None:
    """(#1140) ``entity_id`` is one this reader reads — or would read if it
    answered — so its sensor Repairs are not orphans. A plain function so a
    probe called on a stand-in reader notes it too."""
    seen = getattr(reader, "_entities_read", None)
    if seen is None:
        seen = reader._entities_read = set()
    seen.add(entity_id)


@dataclass
class SensorConfig:
    """Configuration for sensor reading."""
    # Power sensors
    solar_power_sensor: Optional[str] = None
    grid_power_sensor: Optional[str] = None
    battery_power_sensor: Optional[str] = None
    ev_power_sensor: Optional[str] = None

    # Energy sensors (hardware counters)
    ev_daily_energy_sensor: Optional[str] = None

    # State sensors
    battery_soc_sensor: Optional[str] = None
    battery_temperature_sensor: Optional[str] = None
    inverter_temperature_sensor: Optional[str] = None

    # Binary sensors
    ev_plug_sensor: Optional[str] = None
    ev_charging_sensor: Optional[str] = None


# (#818) ``_read_sensor`` names its caller; these three are the power
# inputs whose 0.0 fallback is indistinguishable from a real reading
# and which the surplus maths steers on.
# (#925 audit, REFUTED once) The split halves of a grid meter are steering
# inputs too. ``_all_dark_any("grid", "grid_import", "grid_export")`` was
# added so a split-grid install could report a dark meter — and it could
# not, because THIS set gates whether ``_read_sensor`` records a read into
# the dark/reads tallies at all, and the split names were never in it. The
# fix summed two counters that were never written; its test hand-filled
# the dicts and proved the arithmetic, not the product. A ruflo reviewer
# caught it before PROD. Membership here is the whole fix.
_DEGRADABLE_POWER_INPUTS = frozenset(
    {"solar", "grid", "grid_import", "grid_export", "battery"})
#: (#1186) the input a power read's label is a unit of
_UNIT_INPUT = {"solar": "solar", "grid": "grid", "grid_import": "grid",
               "grid_export": "grid", "battery": "battery"}


class SensorReader:
    """Reads power and state values from Home Assistant sensors."""

    # (#934) Overridable clock for the SOC hold's age — the same seam the
    # entity layer's dark-read grace uses (``SEMSolarSensor._now_monotonic``).
    _now_monotonic = staticmethod(time.monotonic)

    def __init__(self, hass: HomeAssistant, config: Dict[str, Any]):
        """Initialize sensor reader."""
        self.hass = hass
        self.config = self._parse_config(config)
        self._raw_config = config
        self._energy_dashboard_config = None
        # (#564) autodetected battery temperature sibling (cached) + probe throttle
        self._battery_temp_entity: Optional[str] = None
        self._battery_temp_probe_mono: float = -1e9
        # (#564) same for the inverter temperature sibling
        self._inverter_temp_entity: Optional[str] = None
        self._inverter_temp_probe_mono: float = -1e9
        # (#638 finding #3) fleet-SOC coverage: how many battery units the
        # published average actually covers. ``expected`` counts the units
        # whose SOC sensor is KNOWN — a unit with no findable SOC sensor is a
        # configuration limit, not a warm-up gap, and is reported separately
        # so it can never look like "still coming up".
        self._soc_units_configured: int = 0
        self._soc_units_expected: int = 0
        self._soc_units_read: int = 0
        self._soc_partial_logged: bool = False
        self._soc_undetected_logged: bool = False
        # Which SOC sensor belongs to which battery power sensor, remembered
        # once resolved. Detection rejects any candidate that is currently
        # unavailable, so WITHOUT this map a momentary blip doesn't read as
        # "battery 1's SOC is unreadable" — it reads as "battery 1 has no SOC
        # sensor", and the fleet average silently becomes battery 2's SOC
        # (live-caught on TEST, #638 finding #3). Identity must not depend on
        # readability. Also spares a full state scan every cycle.
        self._soc_entity_by_power: Dict[str, str] = {}
        # (#1306) A pack's own capacity sensor, found once on the device of
        # its power sensor; ``None`` is remembered too, like the fleet detect.
        self._capacity_entity_by_power: Dict[str, Optional[str]] = {}
        # v1.7.0 / #312: per-PV-string sensors discovered at config-
        # flow time. Empty dict in single-string setups (no discovery
        # hit), populated by ``set_pv_strings`` from
        # ``hardware_detection.discover_pv_strings_from_registry``.
        self._pv_strings: Dict[str, str] = {}
        self._pv_string_names: Dict[str, str] = {}  # (#566) slot -> custom name
        self._grid_sign_inverted = False
        self._grid_sign_detected = False  # True once sign is reliably determined
        #: (#971) Which branch produced this cycle's grid_power — the key a
        #: one-tap user flip is bound to. ``None`` until the first read.
        self._grid_source_key = None
        #: (#1192) The source this cycle read with a live value, or None: what
        #: a "Fix grid sign" tap is bound to. A tap while the grid reads 0 W
        #: because nothing (or only a dark meter) was read flips no meter.
        self._grid_read_source = None
        #: (#1103) The source a restored grid lock was learned on; checked
        #: once, on the first read. ``_UNSET``: nothing to check (no lock,
        #: or a store from before the lock carried its source).
        self._restored_grid_source = _UNSET
        #: (#1215) This cycle's battery is one two-sensor pair (no lock
        #: applies); and the log line that a lock does not apply to a pair,
        #: said once per reader for the grid and the battery.
        self._battery_read_is_pair = False
        #: (#1210) The battery ids whose sign lock the last read applied
        #: (``_battery_lock_bids``); None before the first read.
        self._battery_read_locks: Optional[frozenset] = None
        self._pair_lock_said = False
        #: (#1294) the log lines that a meter's model sets the grid sign, and
        #: that a flip tapped against an old lock on it is not applied
        self._fixed_sign_said = False
        self._stale_flip_said = False
        self._battery_pair_lock_said = False
        #: (#1194) A restored fleet battery lock from a store written while
        #: the one-battery read still flipped an "Inverted" sensor. Moved
        #: once, on the first read that can tell (#1208).
        self._battery_lock_on_flipped = False
        #: (#1208) Whether the last Energy Dashboard read got an answer
        #: (``set_dashboard_answered``). A read without a dashboard settles
        #: the move only then: a dashboard SEM could not read may be the one
        #: an older build read.
        self._dashboard_answered = False
        #: (#1193) Restored battery locks, by bid, learned while each battery
        #: was judged by entry N of the counter lists and not checked yet.
        #: Each is checked once, on an Energy Dashboard read that uses it.
        self._battery_locks_to_check: set = set()
        #: (#1375) the old flag was cleared in memory; the coordinator saves it
        self.legacy_flip_cleared = False
        #: (#1193) Bids whose lock was judged again: their sign is a kept
        #: start value until the sign check locks again. Saved, so a restart
        #: in between keeps it.
        self._battery_sign_kept: set = set()
        #: (#1205) The sensor each battery id's sign is about: ``b<N>`` the
        #: combined battery at place N, ``__fleet__`` the sensor the one
        #: battery is read from. Saved, so a sign follows its battery when
        #: the batteries move (``_signs_follow_their_battery``).
        self._battery_lock_sensors: Dict[str, str] = {}
        #: (#1525) The sensor the one battery is read from this cycle, or
        #: None (each battery on its own, a pair, no dashboard read).
        self._battery_alone_from: Optional[str] = None
        #: (#1520) The sensor the one-battery "Fix battery sign" was set on.
        #: Read from another sensor, the flip says nothing: it is not
        #: applied, and the coordinator turns it off (``legacy_flip_cleared``).
        self._battery_flip_sensor: Optional[str] = None
        self._battery_flip_void = False
        #: (#1525) A store saved before a declared direction was final: its
        #: flips are checked once (``_settle_flips_on_declared``). And the
        #: named batteries whose flip that check found spent.
        self._flips_predate_declared = False
        self._battery_flips_spent: set = set()
        #: (#1525) The same store's grid sign, checked on the first grid read
        #: (``_follow_grid_declaration``): a home may have no battery.
        self._grid_predates_declared = False
        #: (#1525) Sensors read by the sign SEM had learned before this
        #: version, against a direction the Energy settings fix, until the
        #: counters decide. Battery sensor or ``grid:<source>`` → have the
        #: counters confirmed the learned sign? (``_declared_or_held``)
        self._declared_held: Dict[str, bool] = {}
        #: (#1525) What was declared for each sensor at the last read, by
        #: the same keys: a change is the user's act and wins at once.
        self._declared_seen: Dict[str, str] = {}
        #: (#1525) battery sensors whose flip was set on a final direction
        self._flips_on_declared: set = set()
        #: (#1525) What the one battery read under a flip set on another
        #: sensor, in a store from before the flip had a sensor.
        self._void_flip_start: Optional[bool] = None
        #: (#1525) The grid source whose flip only undid a learned sign the
        #: declared direction replaced: not applied (``_flip_on_an_old_lock``).
        self._grid_flip_spent: Optional[str] = None
        #: (#1525) batteries whose first guess came from a "Standard"
        #: declaration, for the diagnostics
        self._battery_sign_guessed: set = set()
        #: (#1520) When the counter audit last dropped a learned lock, by
        #: ``grid`` or the battery's power sensor (wall clock, saved): a
        #: second contradiction within a day raises a Repair, no second turn.
        self._sign_relearned_at: Dict[str, float] = {}
        #: (#1525) The sign Repairs this reader holds: unit → (story,
        #: sensor, counter); and whether it has looked for a predecessor's.
        self._sign_repairs: Dict[str, tuple] = {}
        self._sign_repairs_reconciled = False
        #: (#1520) The one-sensor source the grid lock was learned on, kept
        #: while SEM runs (the restore check asks once per start).
        self._grid_lock_on: Optional[str] = None
        #: (#1525) the first guess of a grid sensor declared "Standard"
        self._grid_guess_done = False
        self._grid_sign_guessed = False
        self._grid_audit_repair: Optional[tuple] = None
        self._flip_ignored_logged = False
        # #461: accumulated sign-of-correlation evidence. The old ±1 vote
        # locked after three *consecutive* instantaneous matches — and a
        # contradicting sample only reset the run counter to ±1, never the
        # body of evidence. So a meter that was 55/45 inconsistent (come-up
        # counter replay, battery-flip transients) could still lock the
        # WRONG sign on any 3-in-a-row run. Replaced with a magnitude-
        # weighted accumulator scored by CONFIDENCE over ALL samples:
        #   +weight → SEM convention (no negate),  −weight → HA (negate),
        #   weight = |grid_power|.
        # Lock only when (a) at least MIN_SAMPLES directional cycles have
        # contributed AND (b) the dominant direction holds >= MIN_CONFIDENCE
        # of all accumulated magnitude. A consistent install (every sample
        # agrees → confidence 1.0) still locks in 3 cycles exactly as
        # before; an inconsistent one stays in passthrough indefinitely and
        # surfaces via diag rather than locking a wrong sign. (A genuinely
        # swapped/net-only meter reads consistently wrong and is undecidable
        # from software — that is what the one-tap flip override is for.)
        self._grid_sign_evidence: float = 0.0
        self._grid_sign_total_mag: float = 0.0
        self._grid_sign_samples: int = 0
        # Direction witnesses — diagnostics only (NOT a lock gate; a single-
        # direction install, e.g. import-only overnight, must still lock).
        self._grid_sign_seen_import: bool = False
        self._grid_sign_seen_export: bool = False
        self._GRID_SIGN_MIN_SAMPLES: int = 3
        self._GRID_SIGN_MIN_CONFIDENCE: float = 0.75
        # #461: solar-anchored grid-sign detection — the AUTHORITATIVE
        # primary for solar installs. Solar production has no sign
        # ambiguity, so the co-movement of the RAW grid reading with solar
        # reveals the grid convention directly and INDEPENDENTLY of the
        # Energy-Dashboard counters (which can be mis-mapped — the root
        # cause of RienduPre's #461 Sessy-P1 wrong lock):
        #   grid rises with solar      → +export meter (SEM) → no negate
        #   grid falls as solar rises  → +import meter (HA)  → negate
        # Only large solar swings vote, so home-load jitter can't flip the
        # correlation. This locks BEFORE the counter path for solar
        # installs and can OVERRIDE a wrong counter-derived lock once it is
        # highly confident and sustained (hard-gated self-heal). A
        # correctly-signed install computes the SAME sign as its current
        # lock → agreement → never flipped (the 00e449c safety lesson).
        self._grid_sign_solar_evidence: float = 0.0
        self._grid_sign_solar_mag: float = 0.0
        self._grid_sign_solar_samples: int = 0
        self._prev_solar_w: Optional[float] = None
        self._prev_grid_raw_w: Optional[float] = None
        self._SOLAR_SWING_MIN_W: float = 500.0
        # (#889) A vote is an OBSERVATION of the grid answering solar. A
        # cycle in which the meter moved less than this share of the solar
        # swing did not show that answer — the register is stale (polled
        # Huawei modbus lands the inverter and meter reads in different
        # cycles) or the swing went somewhere the voter cannot see — and
        # casts nothing. ``(d_grid * d_solar) < 0`` is False at d_grid == 0,
        # so without this every stale-meter cycle was a full-weight
        # "normal" vote: four of them locked SEM convention on an
        # HA-convention meter at confidence 1.00.
        self._SOLAR_GRID_ANSWER_MIN_RATIO: float = 0.25
        self._SOLAR_SIGN_MIN_SAMPLES: int = 4
        self._SOLAR_SIGN_MIN_CONFIDENCE: float = 0.80
        # Battery-quiet filter: a charging/discharging battery intercepts
        # the solar swing before it reaches the grid, so only cycles where
        # the battery is near-idle (both ends of the delta) cast a vote.
        # ``None`` battery (no battery install) is treated as quiet.
        self._SOLAR_BATTERY_QUIET_W: float = 400.0
        self._prev_batt_w: Optional[float] = None
        # Overriding an EXISTING lock is gated harder than an initial lock.
        self._SOLAR_OVERRIDE_MIN_SAMPLES: int = 20
        self._SOLAR_OVERRIDE_MIN_CONFIDENCE: float = 0.90
        # #461 brand-lookup tier — attempt the deterministic platform seed
        # exactly once (the grid sensor / registry is stable for a session).
        self._brand_seed_done: bool = False
        # (#1300) monotonic time of a seed's first could-not-ask, by "grid"
        # or battery bid: the seed asks again until the dark grace has passed.
        self._seed_first_miss: Dict[str, float] = {}
        self._grid_import_baseline: Optional[float] = None
        self._grid_export_baseline: Optional[float] = None
        # #487 follow-up (live PROD flip 2026-06-11): during HA's
        # come-up window counter states replay in bursts while power
        # sensors are already live — 3 quick wrong votes locked
        # grid_sign_inverted=True on a Huawei install whose convention
        # needs NO correction (RAM-only state, #476 item 5/6 gap).
        # Sign votes are ignored for the first cycles after
        # construction (~2 min at the 10 s interval).
        self._sign_vote_warmup: int = 12
        # Battery sign autodetect — #404: per-battery state.
        # Multi-battery installs (≥ 2 ``battery_power_list`` entries) run
        # the detection independently per battery using each one's own
        # counters (``unit_energy_counters``, #1193 — not entry i of the
        # counter lists), so a dual-brand fleet (e.g., Sessy + Huawei) with
        # opposite sign conventions ends up canonical for both. Each
        # dict is keyed by the stable per-battery slug (``b1``, ``b2`` …)
        # assigned in the read-power loop below.
        #
        # Single-battery / combined-sensor installs fall back to the
        # legacy fleet-level detection using the one battery's own counters,
        # else the ``ed.battery_*_energy`` (singular) ones. Both code paths share the same voting +
        # threshold heuristic — only the input scope differs.
        self._battery_sign_inverted: Dict[str, bool] = {}
        self._battery_sign_detected: Dict[str, bool] = {}
        # #588: per-bid magnitude-weighted accumulator — mirrors the grid
        # voter introduced in #461. Replaces the old ±1 consecutive-run
        # counter (_battery_sign_votes) with a confidence-gated approach:
        #   +weight → SEM convention (+=charge, no negate)
        #   −weight → opposite (+=discharge, negate)
        #   weight = |power_w|
        # Lock only when samples >= MIN_SAMPLES AND confidence >= MIN_CONFIDENCE.
        self._battery_sign_evidence: Dict[str, float] = {}
        self._battery_sign_total_mag: Dict[str, float] = {}
        self._battery_sign_samples: Dict[str, int] = {}
        # Keep legacy _battery_sign_votes so older serialised storage blobs
        # from pre-#588 builds don't crash on restore (the field is just unused).
        self._battery_sign_votes: Dict[str, int] = {}
        self._battery_charge_baseline: Dict[str, Optional[float]] = {}
        self._battery_discharge_baseline: Dict[str, Optional[float]] = {}
        # #588: per-bid brand-seed flag — attempt the deterministic platform
        # seed exactly once per bid (the battery sensor/registry is stable).
        self._battery_brand_seed_done: Dict[str, bool] = {}
        self._BATTERY_SIGN_MIN_SAMPLES: int = 3
        self._BATTERY_SIGN_MIN_CONFIDENCE: float = 0.75
        # Sentinel key for the legacy single-battery / fleet-sensor path.
        # Keeps the per-battery and fleet paths in one data model
        # without spreading two parallel sets of state across the class.
        self._FLEET_BID = "__fleet__"
        # Track sensor availability transitions (#5: robustness)
        self._sensor_unavailable: set[str] = set()
        # (#758) Did ANY battery power read come back unavailable this cycle?
        # Every path that produces ``readings.battery_power`` — Energy
        # Dashboard combined, two-sensor pair, per-battery list, the SEM
        # override, legacy config — reads through ``_read_sensor(..., "battery")``,
        # so the flag is raised at that one door and published once per cycle.
        self._battery_power_missing: bool = False
        # (#818) Per-cycle tally of the POWER inputs, split two ways
        # because two different questions are being asked:
        #   ANY read dark  -> the DECISION cannot see; do not steer.
        #   ALL reads dark -> the ENTITY has nothing true to publish.
        # The split matters on a multi-inverter install: one dark
        # inverter out of three degrades the decision but must not
        # blank a total that is mostly real.
        self._input_reads: dict[str, int] = {}
        self._input_dark: dict[str, int] = {}
        # (#1186) Each unit of a total read from two or more sensors: its
        # last live watts and when (monotonic), by unit key. This cycle's
        # units by input — (key, live watts or None, watts in the sum) —
        # and the sign each input's raw sum took after the read.
        self._unit_last_live: dict[str, tuple[float, float]] = {}
        self._unit_terms: dict[str, list] = {}
        self._unit_sign: dict[str, float] = {}
        # (HA Repairs, 2026-06-06) per-entity timestamp when sensor
        # first went unavailable in the current outage. Used to delay
        # the Repair issue past a transient flap window
        # (``repair_issues.UNAVAILABLE_REPAIR_THRESHOLD_S``). Cleared
        # on recovery.
        self._sensor_unavailable_since: dict[str, float] = {}
        # (#1022) Solar downtime today: seconds every solar read was dark,
        # accrued cycle to cycle, reset at midnight. Published as minutes.
        self._last_cycle_mono: Optional[float] = None
        self._last_solar_dark: bool = False
        self._solar_dark_s_today: float = 0.0
        # Per-entity flag — was the Repair already raised this outage?
        # Avoids re-raising every cycle past the threshold.
        self._sensor_repair_raised: set[str] = set()
        # (#933) Entities whose unavailable-Repair this reader has already
        # reconciled once. The Repair is persistent and the two sets above
        # are not, so one raised before a restart — or before the reload
        # that fixing the sensor caused — was never cleared: the recovery
        # branch only runs for an outage THIS reader saw.
        self._sensor_repair_reconciled: set[str] = set()
        # W3 — frozen (available-but-not-updating) fast-power-sensor detector.
        # A Huawei modbus stall / Growatt cloud freeze keeps the entity
        # "available" with a stale value that silently poisons the energy
        # balance + sign detection (the #461/#462 triage had no log visibility
        # into this). Observe-only: warn ONCE per freeze; the reading is
        # unchanged. Only the fast power sensors (which update every few
        # seconds) are checked, with a generous threshold, so a legitimately
        # slow sensor never false-positives.
        self._frozen_sensors: set[str] = set()
        # (#1065) entity → the report stamp judged "asleep at night". The same
        # report stays asleep until a NEW one arrives: at sunrise, before the
        # inverter wakes, its last report from dusk is not production.
        self._asleep_reports: Dict[str, Any] = {}
        # (#933) Same gap for the stale-Repair: ``_frozen_sensors`` is per
        # lifetime, the Repair is not. A predecessor's Repair is cleared
        # once this reader has SEEN the entity report — its report stamp
        # moving past the one it first saw. Mere freshness is not enough:
        # after a restart a frozen sensor's restored state looks fresh for
        # ten minutes.
        self._stale_first_report: dict[str, Any] = {}
        self._stale_reconciled: set[str] = set()
        # (#1140) Every entity ``_read_sensor`` was asked for, and the
        # ``read_power`` cycles that covers, since the coordinator last asked
        # (``entities_read``). Only those can own a sensor Repair: one filed
        # for anything else has nobody left to clear it.
        self._entities_read: set[str] = set()
        self._read_cycles = 0
        self._FAST_POWER_NAMES = frozenset(
            {"solar", "grid", "grid_import", "grid_export", "battery"}
        )
        self._STALE_THRESHOLD_S = 600  # 10 min: a fast power sensor stale this long is frozen
        # (#912) per config entry: (monotonic stamp, any sibling reported within
        # the threshold). A flat entity from a LIVE integration is honest —
        # integrations that skip identical writes (foxess_modbus) never advance
        # ``last_reported`` on a flat value, at any hour, in any domain.
        self._entry_alive_cache: Dict[str, tuple[float, bool]] = {}
        self._ENTRY_ALIVE_CACHE_S = 5.0
        # (#912) warn-once latch for a core with no entity source map
        self._source_map_unavailable_logged = False
        # Cache last valid SOC to avoid 0% during sensor gaps. (#875) None
        # until the first successful read: a hold needs something to hold,
        # and 0.0 before the first report was published as an empty pack.
        self._last_valid_soc: Optional[float] = None
        # (#902) a SOC level rejected as an impossible step, and how many
        # consecutive reads have repeated it — see _accept_battery_soc.
        self._soc_step_candidate: Optional[float] = None
        self._soc_step_streak: int = 0
        # (#1285) the same step test for each battery's own level, by SOC entity
        self._unit_soc_last: Dict[str, float] = {}
        self._unit_soc_candidate: Dict[str, tuple[float, int]] = {}
        self._unit_soc_cycle: Dict[str, float] = {}   # per-cycle
        self._unit_soc_confirmed = False              # per-cycle
        self._unit_soc_held = False                   # per-cycle
        # (#1284) reads that gave a number while no level was taken yet
        self._soc_first_wait_reads: int = 0
        self._battery_power_implausible: bool = False
        #: (#988) is the current solar zero refuted by the balance?
        self._solar_zero_refuted = False
        #: (#988) when solar was last a positive number (monotonic)
        self._last_solar_seen_mono = None
        # EV flap fix (2026-07-10): the KEBA charging-power sensor polls over
        # UDP and blips to ~0 for a cycle while the car is really drawing 10 kW.
        # ``ev_power`` feeds the home energy balance (``home = solar + grid −
        # ev − …``), so a 0-blip while the grid meter (fast) still shows the
        # import spikes ``home`` → crashes the EV surplus below the
        # battery-assist gate → the budget collapses to 0 → IDLE → the
        # contactor drops → the ~15 s flap seen on PROD. A median-of-3 kills
        # the single-cycle blip at the source (a real start/stop is 2+ cycles
        # and follows within one). Warm-up passes the raw value. Keyed per
        # charger (plus a "_fleet" key) so the multi-charger per-charger dict
        # stays consistent with the smoothed fleet sum.
        self._ev_power_hist: Dict[str, deque] = {}
        # (#910) last accepted EV power per key + how many cycles it has
        # been held over a blink (status charging, read collapsed).
        self._ev_power_last: Dict[str, float] = {}
        self._ev_power_hold: Dict[str, int] = {}
        # Split grid power sensors (Growatt, DSMR, etc.) — discovered on first read.
        # confidence: "same-device" picks are permanently cached; "any-device" picks
        # are re-evaluated each cycle so a late-loading DSMR meter wins once it shows
        # up. See issue #166 startup race.
        # (#1296) A declared grid row HA has only RESTORED is could-not-ask
        # while its integration may still load: the declared tier asks again
        # every cycle until SENSOR_DARK_READ_GRACE_S has passed since the
        # first such row, and the 30-cycle rescan clock does not run meanwhile.
        self._declared_rows_waiting: bool = False
        self._declared_wait_since: Optional[float] = None
        self._split_grid_discovery: dict[str, Any] = {
            "import": None,
            "export": None,
            "confidence": None,  # "same-device" | "any-device" | None
            "warned": False,
        }
        # (#947) Corroboration state for a NAME-ONLY pick — see
        # ``_corroborate_split_grid``. A pick with device evidence skips it.
        self._split_grid_proof: dict[str, Any] = _fresh_grid_proof()
        #: Last (import, export, state) said about an unproven pair — the
        #: warn-once guard for ``_report_unproven_grid``.
        self._split_grid_unproven_said: Optional[tuple] = None
        #: (#933) once per reader lifetime: the first PROVEN grid read clears a
        #: guess Repair a previous lifetime left, whatever tier proved it.
        self._split_proof_reconciled: bool = False
        #: (#1236) Per kind ("solar" / "battery"): the proof that kWh of a
        #: counter SEM set aside does not show up in the power it reads.
        self._unseen_watch: dict[str, dict] = {}
        self._uses_split_grid: bool = False
        #: (#1188) This cycle's sources the Energy Dashboard counts in kWh and
        #: SEM reads from no power sensor: source → its kWh counter. None when
        #: the dashboard path did not run this cycle — no answer, not "found".
        self._unsourced_power: Optional[dict[str, str]] = None
        #: (#1226) This cycle's sources of those whose other units read.
        self._unsourced_beside: set[str] = set()
        #: (#1188) When each source was first seen with no sensor, once HA runs.
        self._unsourced_since: dict[str, float] = {}
        #: (#1188) The counter each raised Repair names (#1226: and whether
        #: other units of the source read — its text says so).
        self._unsourced_raised: dict[str, tuple] = {}
        #: (#1188, class 84) The sources this reader has found once. Each
        #: source's first "found" clears what an options reload left: the
        #: Repair outlives the reader.
        self._unsourced_reconciled: set[str] = set()
        # Warn-once guard for the discovery-*exception* path (#259); distinct from the
        # dict "warned" key (which guards "no sensor found"). Reset on cache invalidate.
        self._split_grid_discovery_warned: bool = False
        # Last (import, export, confidence) discovery result that was
        # logged at INFO — unchanged re-scans drop to debug (#485 H3).
        self._last_split_grid_log: Optional[tuple] = None
        # Manual grid override audit (#461 follow-up). When the user sets
        # grid_import_power_entity / grid_export_power_entity explicitly,
        # ALL sign auto-detection is bypassed — a swapped, single-sided or
        # wrong-kind (energy counter as power) configuration produces a
        # statically inverted grid with zero feedback. The audit compares
        # the manual-computed sign against the Energy Dashboard counters
        # in observe-only mode and warns loudly on sustained contradiction.
        self._manual_grid_config_warned: set[str] = set()
        # Three CounterCorrelationAudit instances replace the 15 scattered
        # fields (_*_baseline, _*_votes, _*_contradiction, _*_warned).
        # Logging is handled by the adapter methods that call .update() and
        # inspect the returned sentinel ("warn" / "clear" / None).
        self._manual_grid_audit = CounterCorrelationAudit()
        # #589 — post-lock contradiction audit for the auto-detected grid sign.
        # Uses separate baselines so the voter's own baselines are never disturbed.
        self._grid_sign_audit = CounterCorrelationAudit()
        # #589 — observe-only battery sign contradiction audit (post-lock).
        # Separate baselines keep the voter's _battery_charge/discharge_baseline clean.
        #
        # #647 — ONE audit PER battery id, not one for the fleet. On a
        # multi-battery install the fleet audit was doubly blind: it gated on
        # the ``__fleet__`` lock (which per-battery mode never sets) and, even
        # had it run, it compared SUMMED counters against the SUMMED power, so
        # one battery signed wrong and one signed right cancel to ≈0 W and land
        # under the 100 W skip. Each unit is now audited against its own
        # charge/discharge counters. ``__fleet__`` stays the key for the
        # single/combined-battery path.
        self._battery_sign_audits: Dict[str, CounterCorrelationAudit] = {}
        # #661 — split-pair exclusivity, audited at the NETTING site because
        # that is the last moment both raw readings exist. One audit per pair
        # id ("grid" for whichever grid path is active, "b1"/"b2"/… per battery
        # pair), created on first use by ``_audit_split_pair``.
        self._split_pair_audits: Dict[str, SplitSensorExclusivityAudit] = {}
        # Pair ids audited during the current cycle. The Energy-Dashboard config
        # can change under a live reader (the user edits HA's energy settings
        # without reloading SEM), and a battery that goes away would otherwise
        # leave a permanently-flagged ``b2`` in the perception trace — a fault
        # reported for hardware that no longer exists. Pruned each cycle.
        self._split_pair_seen: set = set()

    def _parse_config(self, config: Dict[str, Any]) -> SensorConfig:
        """Parse configuration into SensorConfig."""
        # Layer 1: config_flow saves as ev_charging_power_sensor, legacy uses ev_power_sensor
        ev_power = config.get("ev_power_sensor") or config.get("ev_charging_power_sensor")

        ev_daily_energy = config.get("ev_daily_energy_sensor")

        return SensorConfig(
            solar_power_sensor=config.get("solar_production_sensor"),
            grid_power_sensor=config.get("grid_power_sensor"),
            battery_power_sensor=config.get("battery_power_sensor"),
            ev_power_sensor=ev_power,
            ev_daily_energy_sensor=ev_daily_energy,
            battery_soc_sensor=config.get("battery_soc_sensor"),
            battery_temperature_sensor=config.get("battery_temperature_sensor"),
            inverter_temperature_sensor=config.get("inverter_temperature_sensor"),
            ev_plug_sensor=config.get("ev_connected_sensor") or config.get("ev_plug_sensor", ""),
            ev_charging_sensor=config.get("ev_charging_sensor", ""),
        )

    def _read_solar_power(self, entity_id: Optional[str], *,
                          allow_none: bool = False) -> "float | None":
        """(#1065) Read one solar power sensor — the ONE door for every
        fleet/per-inverter solar read (a structural test pins it).

        An inverter asleep at night reads 0 W, not the last value its
        integration sent before it went quiet. RienduPre's Growatt (Grott over
        MQTT) froze at 8.1 W at dusk and SEM published 8 W of solar all
        night, though #851 had already called that exact reading asleep —
        for the warning only. See ``_asleep_at_night``.

        (#1186) ``allow_none``: None when it gave no number, for a unit the
        total holds on its own.

        (#1316) …and an inverter that goes unavailable at night reads 0 W
        too, not dark. See ``_no_number_asleep``.
        """
        if self._no_number_asleep(entity_id, "solar"):
            return 0.0
        value = self._read_sensor(entity_id, "solar", allow_none=allow_none)
        if value and self._asleep_at_night((entity_id,), value):
            return 0.0
        return value

    def _read_pv_string_source(self, slot: str, source) -> float | None:
        """Read one per-PV-string source (v1.7.0 / #312).

        Handles both registered source shapes:

        - ``str`` → direct power entity. Read the value, return W.
        - ``tuple(V_entity, I_entity)`` → V+I synthesis. Read both,
          return ``V × I`` (W). Used for inverter integrations that
          publish voltage + current per string but no power sensor
          (Huawei Solar Modbus is the motivating case — confirmed
          on HA-PROD 2026-06-01: ``inverter_pv_1_spannung`` and
          ``..._strom`` exist but no ``..._power``).

        (#1196) Returns None on a dark read (unavailable, unknown or not a
        number; for a V+I pair, either half): ``_read_pv_strings`` books
        0.0 for the sums and marks the string not read, so its entity
        shows no 0 W. The synthesised power is then surfaced
        through the same ``solar_power_per_string`` dict as a
        directly-read value; downstream consumers don't need to
        know the source shape.

        (#1065) The ONE door for every per-string read: a string whose
        inverter is asleep at night reads 0 W, the same rule as the total
        (``_read_solar_power``) — so when the strings ARE the Energy-Dashboard
        sources, string and total say the same. A V+I pair is asleep only
        when BOTH halves have gone quiet.

        (#1316) A string, or one half of a pair, that gives no number at
        night reads 0 W, the same rule as the total (``_no_number_asleep``).
        """
        if isinstance(source, tuple):
            v_entity, i_entity = source
            v_asleep = self._no_number_asleep(v_entity, f"pv_{slot}_voltage")
            i_asleep = self._no_number_asleep(i_entity, f"pv_{slot}_current")
            v = None if v_asleep else self._read_sensor(
                v_entity, f"pv_{slot}_voltage", allow_none=True)
            i = None if i_asleep else self._read_sensor(
                i_entity, f"pv_{slot}_current", allow_none=True)
            if v_asleep or i_asleep:
                return 0.0               # not 0 V × −0.1 A = −0.0
            if v is None or i is None:
                return None              # half a pair is no number
            watts = float(v) * float(i)
            entities = (v_entity, i_entity)
        else:
            # Direct power entity — keep the legacy fast path.
            if self._no_number_asleep(source, f"pv_{slot}"):
                return 0.0
            watts = self._read_sensor(source, f"pv_{slot}", allow_none=True)
            if watts is None:
                return None
            entities = (source,)
        if watts and self._asleep_at_night(entities, watts):
            return 0.0
        return watts

    def _read_pv_strings(self, readings: PowerReadings) -> None:
        """(#1196) Read every registered string into ``readings``: its watts
        (0.0 when dark, for the sums) and whether its own sensor was read.
        Gated on len ≥ 2 — single-string setups get nothing here and
        downstream readers fall back to ``readings.solar_power``."""
        if len(self._pv_strings) < 2:
            return
        now = float(self._now_monotonic())
        for slot, source in self._pv_strings.items():
            watts = self._read_pv_string_source(slot, source)
            readings.solar_power_per_string[slot] = (
                float(watts) if watts is not None else 0.0)
            readings.solar_power_per_string_read[slot] = watts is not None
            # (#1203) a dark string's last live watts, for its daily energy
            held = self._held_unit_w(f"pv:{slot}", watts, now)
            if watts is None and held is not None:
                readings.solar_power_per_string_held[slot] = held

    def set_pv_strings(
        self,
        pv_strings_map: Dict[str, str],
        pv_vi_pairs_map: Optional[Dict[str, "Tuple[str, str]"]] = None,
    ) -> None:
        """Register the discovered per-PV-string sources (v1.7.0 / #312).

        Two sources supported, both feed the same ``_pv_strings`` dict:

        - ``pv_strings_map``: result of
          ``hardware_detection.discover_pv_strings_from_registry`` —
          direct power sensors (``{"pv1_power": "sensor.inverter_pv1_power"}``).
        - ``pv_vi_pairs_map`` (v1.7.0): result of
          ``hardware_detection.discover_pv_string_vi_pairs`` —
          V+I sibling pairs for inverters that publish only voltage
          and current per string (Huawei Solar Modbus, generic
          Modbus drivers). At read time SEM multiplies V × I to
          synthesise the per-string watts. Keys are stripped slot
          labels ``"pv1"`` / ``"pv2"`` / …; values are tuples
          ``(voltage_entity, current_entity)``.

        When the same slot appears in BOTH maps, the direct power
        sensor wins — it's a real measurement rather than a
        computed product, slightly more accurate (the inverter's
        own internal computation accounts for MPPT efficiency etc.).

        Single-string installs pass empty dicts; sensor reads stay
        identical to today.

        Called once from ``SEMCoordinator.async_initialize_energy_dashboard``
        after Energy Dashboard config is read — discovery is a config-
        flow operation, not something to repeat every cycle.
        """
        # Internal shape: ``{slot: str | (V_entity, I_entity)}``. Stored
        # as ``Any`` because the union type is awkward to express in
        # a single dataclass field; the per-cycle read loop tags by
        # ``isinstance(value, tuple)``.
        self._pv_strings: Dict[str, "Any"] = {}

        for slot_key, entity_id in (pv_strings_map or {}).items():
            # Slot keys arrive as ``pv1_power``, ``mppt1_power`` etc.
            # Normalise to ``pv1`` for stable downstream labelling.
            label = slot_key.replace("_power", "").replace("mppt", "pv")
            if entity_id:
                self._pv_strings[label] = entity_id

        for slot_label, vi_pair in (pv_vi_pairs_map or {}).items():
            # Don't override a direct power entry from a parallel
            # V+I match — see contract above.
            if slot_label in self._pv_strings:
                continue
            if vi_pair and len(vi_pair) == 2 and all(vi_pair):
                self._pv_strings[slot_label] = tuple(vi_pair)

    def set_pv_string_names(self, names: "Optional[Dict[str, str]]") -> None:
        """(#566) User-chosen display names per PV-string slot, e.g.
        ``{"pv1": "East", "pv2": "West"}`` from the options flow. Blank/absent
        slots fall back to the compact default (see ``pv_string_display_name``).
        """
        self._pv_string_names = {
            str(k): str(v).strip()
            for k, v in (names or {}).items()
            if v and str(v).strip()
        }

    def pv_string_display_name(self, slot: str) -> str:
        """(#566) Display name for a slot: the user's custom name, else the
        compact default ``PV1`` / ``PV2`` / …"""
        custom = getattr(self, "_pv_string_names", {}).get(slot)
        return custom or f"PV{slot.replace('pv', '')}"

    def forget_unread(self, read) -> None:
        """(#1140) The orphan sweep has just cleared the sensor Repairs of
        every entity outside ``read``: drop this reader's outage memos for
        them too, so a read that comes back while the entity is still down
        files a fresh Repair instead of trusting one that is gone."""
        for memo in (self._sensor_repair_raised, self._frozen_sensors):
            memo.difference_update([e for e in memo if e not in read])
        for eid in [e for e in self._sensor_unavailable_since if e not in read]:
            self._sensor_unavailable_since.pop(eid, None)

    def entities_read(self) -> "tuple[frozenset, int]":
        """(#1140) The entities ``_read_sensor`` was asked for since the last
        call, and how many ``read_power`` cycles that covers. Both start
        again, so each call answers for its own window."""
        ids = frozenset(getattr(self, "_entities_read", None) or ())
        cycles = int(getattr(self, "_read_cycles", 0) or 0)
        self._entities_read = set()
        self._read_cycles = 0
        return ids, cycles

    def set_dashboard_answered(self, answered: bool) -> None:
        """(#1208) Whether the coordinator's Energy Dashboard read got an
        answer (``read_energy_dashboard_config_outcome``), also "none"."""
        self._dashboard_answered = bool(answered)

    def set_energy_dashboard_config(self, ed_config) -> None:
        """Set energy dashboard configuration for alternative sensor reading."""
        # (#1373) A SOC sensor guessed while the home had other batteries is
        # no answer once they change: ``home_battery_soc`` found for
        # ``home_battery_2_power`` alone is b1's once b1 is added.
        old_units = battery_units(getattr(self, "_energy_dashboard_config", None))
        if battery_units(ed_config) != old_units:
            getattr(self, "_soc_entity_by_power", {}).clear()
        self._energy_dashboard_config = ed_config
        # #647 — drop per-battery audits for units that no longer exist. A
        # flagged ``b2`` whose battery has since been removed from the Energy
        # Dashboard would otherwise keep the perception fault lit forever: no
        # cycle can ever feed it the agreement that clears it. PRUNE, not
        # clear — this setter also runs on the cold-start re-derivation retry
        # (#274), and clearing there would reset the vote count every cycle
        # and the audit could never reach its 5-vote threshold.
        #
        # Defensive throughout: this runs on every coordinator cycle during the
        # cold-start retry, and an exception here would take the whole power
        # read down. An unreadable config prunes nothing rather than raising.
        per_bid = [b for b in self._battery_sign_audits if b != self._FLEET_BID]
        if not per_bid:
            return
        try:
            listed = list(getattr(ed_config, "battery_power_list", None) or [])
        except TypeError:           # not a sequence — can't tell, keep them all
            return
        record = getattr(self, "_battery_lock_sensors", None) or {}
        for bid in per_bid:
            if bid in record:
                # (#1205) an audit is about a sensor, and the next read moves
                # it with that sensor; only a sensor that is gone is stale
                stale = record[bid] not in listed
            else:
                n = _bid_place(bid)
                if n is None:       # not a b<N> key — leave it alone
                    continue
                stale = n >= len(listed)
            if stale:
                del self._battery_sign_audits[bid]

    def read_power(self) -> PowerReadings:
        """Read all power values from sensors."""
        readings = PowerReadings()

        # Sign-vote warm-up ticks once per cycle (#487 follow-up) —
        # decremented here so it expires even on installs where one
        # voter early-returns before its own check.
        if self._sign_vote_warmup > 0:
            self._sign_vote_warmup -= 1

        self._read_cycles = getattr(self, "_read_cycles", 0) + 1   # (#1140)
        # Try Energy Dashboard config first, then legacy config
        self._split_pair_seen = set()
        self._battery_power_missing = False   # (#758) per-cycle
        self._battery_read_is_pair = False    # (#1215) per-cycle
        self._battery_alone_from = None       # (#1525) per-cycle
        self._input_reads = {}                # (#818) per-cycle
        self._input_dark = {}                 # (#818) per-cycle
        self._unit_soc_cycle = {}             # (#1285) per-cycle
        self._unit_soc_confirmed = False
        self._unit_soc_held = False
        self._unit_terms = {}                 # (#1186) per-cycle
        self._unit_sign = {"grid": 1.0, "battery": 1.0}
        self._unsourced_power = None          # (#1188) per-cycle
        # (#1022) the previous cycle's dark solar verdict has just ended
        self._accrue_solar_downtime(time.monotonic())
        # (#1192) Which source THIS cycle read: each branch that reads the
        # grid names it. When none does, the last name is kept for the saved
        # lock (#1103), as before; a tap is bound to this cycle's read only.
        last_source = self._grid_source_key
        self._grid_source_key = None
        self._grid_read_source = None
        try:
            if self._energy_dashboard_config:
                readings = self._read_from_energy_dashboard()
            else:
                readings = self._read_from_legacy_config()
            self._grid_read_source = self._grid_source_key
        finally:
            if self._grid_source_key is None:
                self._grid_source_key = last_source
        self._check_restored_grid_lock()
        self._follow_grid_declaration()             # (#1525)
        # (#902) A value no battery can produce is a dark read, not a number.
        self._gate_battery_power(readings)
        # (#758) An unreadable battery power sensor reads as 0.0 W, which is
        # also what an idle battery reads. Say which one this is, once, here.
        readings.battery_power_unavailable = self._battery_power_missing
        # (#1164) …and whether there was a reading at all: no sensor (SOC
        # only) reads 0.0 with nothing dark.
        readings.battery_power_read = (
            self._input_reads.get("battery", 0) > 0
            and not self._battery_power_missing)
        # (#818) Two questions, two answers. ``inputs_degraded`` gates
        # WRITING (any dark read means this cycle cannot be steered on);
        # the per-input flags gate PUBLISHING (only a total with nothing
        # real left in it should read unavailable).
        readings.inputs_degraded = any(self._input_dark.values())
        readings.dark_inputs = tuple(sorted(
            n for n, c in self._input_dark.items() if c))
        readings.solar_power_unavailable = self._all_dark("solar")
        # (#1335) no solar sensor reads 0.0 with nothing dark
        readings.solar_power_read = self._input_reads.get("solar", 0) > 0
        # (#1022) this cycle's verdict feeds the next accrual; publish the
        # minutes so far today.
        self._last_solar_dark = bool(readings.solar_power_unavailable)
        readings.solar_downtime_min_today = round(
            getattr(self, "_solar_dark_s_today", 0.0) / 60.0, 1)
        # (#925 audit) BOTH shapes of grid meter — a combined sensor tags
        # "grid", a split pair tags "grid_import"/"grid_export" and never
        # "grid", so asking about one category answered False forever for
        # every split-grid install.
        readings.grid_power_unavailable = self._all_dark_any(
            "grid", "grid_import", "grid_export")
        if readings.grid_power_unavailable:
            self._grid_read_source = None   # (#1192) a dark meter read nothing
        readings.battery_power_all_unavailable = self._all_dark("battery")

        # #661 — forget audits for pairs that are no longer being netted, so a
        # removed battery can't leave a stale fault in the trace.
        for gone in set(self._split_pair_audits) - self._split_pair_seen:
            del self._split_pair_audits[gone]

        # Calculate derived values
        readings.calculate_derived()

        # Manual grid-sign override (#352): when the user sets
        # ``grid_sign_invert: True`` the auto-detect path is bypassed
        # entirely and the raw read is negated. Required for Enphase /
        # other installs where the energy-counter heuristic can't
        # stabilise.
        # (#1303) ONE decision: ``grid_sign_decision`` in ``grid_sign.py``
        # says which rule wins, in a written order. The detectors only learn.
        manual_grid_invert = bool(self._raw_config.get("grid_sign_invert", False))
        if not manual_grid_invert:
            # Auto-detect grid sign convention using Energy Dashboard counters.
            # SEM convention: negative = import, positive = export.
            # Compares power sensor sign against import/export energy counter
            # changes to determine if negation is needed.
            self._detect_grid_sign(readings)
        decision = self.grid_sign_decision()
        if decision.base_negate:
            self._negate_total(readings, "grid")
            readings.calculate_derived()
        if not manual_grid_invert:

            # #589 — observe-only post-lock contradiction check for the
            # auto/counter/solar/restored lock.  Runs only when the lock is
            # set AND we are on the combined/split auto path (manual entity
            # overrides use _audit_manual_grid_sign in _read_from_energy_dashboard).
            # (#1224) The pair read THIS cycle, not the saved keys: half a
            # pair beside the dashboard's own answer is set aside, and the
            # dashboard's sign is the one to check.
            _manual_ent = str(self._grid_read_source or "").startswith("manual:")
            _ed_for_audit = self._energy_dashboard_config
            # (#1525) …and a direction set in the Energy settings: the
            # counters are asked the same way, and a clear "no" is a Repair.
            if ((self._grid_sign_detected
                 or self.grid_sign_declared() is not None
                 or self._grid_sign_audit.flagged)
                    and not _manual_ent
                    and _ed_for_audit is not None):
                self._audit_autodetect_grid_sign(
                    readings.grid_power, _ed_for_audit, flipped=decision.flip)

        # #461: one-tap user sign flip from the Control-tab button. Sits on
        # TOP of whatever the manual-override / auto-detect path decided, so
        # a wrongly-locked sign (import/export inverted) can be corrected in
        # one tap regardless of how it was derived — without touching the
        # ``grid_sign_invert`` semantics that Enphase/Powerwall installs rely
        # on. Persisted as a config option, so it survives restart.
        # (#971) …but bound to the grid SOURCE it was tapped against. A tap
        # that corrected the combined meter's auto-lock must not follow the
        # install onto a declared import/export pair, whose convention is
        # fixed by declaration and has no lock to correct: on .175 exactly
        # that inverted a synthetic pair (export 2000 → −2000) under a flip
        # tapped months earlier against `sensor.power_meter_wirkleistung`.
        if decision.flip:
            self._negate_total(readings, "grid")
            readings.calculate_derived()

        # Auto-detect battery sign convention using Energy Dashboard counters.
        # SEM convention: positive = charge, negative = discharge.
        #
        # #404: when the install has ≥ 2 per-battery power sensors AND
        # the matching per-battery energy counters, run the detection
        # independently per battery and rebuild the fleet sum from the
        # corrected per-battery values — this guarantees fleet ↔ per-
        # battery consistency by construction AND handles dual-brand
        # fleets (e.g., Sessy + Huawei) that need different per-battery
        # flip decisions.
        #
        # Single-battery / combined-sensor installs fall back to the
        # legacy fleet-level path.
        ed = self._energy_dashboard_config
        # #553 — units = combined entities + two-sensor pairs (#551). Pairs
        # are convention-authoritative (the user declared charge/discharge
        # directions in HA), so only combined units go through sign detect.
        per_battery_mode = self._reads_per_battery(ed, readings)
        # (#1210) the locks this read applies, for the diagnostics sensor
        self._battery_read_locks = self._battery_lock_bids(ed, per_battery_mode)

        if per_battery_mode:
            from dataclasses import replace
            corrected_total = 0.0
            for idx, entity in enumerate(ed.battery_power_list):
                bid = f"b{idx + 1}"
                bp = readings.batteries.get(bid)
                if bp is None:
                    continue
                # (#1193) this battery's own counters, never entry idx of the
                # counter lists: those hold the two-sensor batteries too.
                charge_entity, discharge_entity = (
                    unit_energy_counters(ed, entity) or (None, None))
                # (#1525) a direction the user set in the Energy settings is
                # applied as it is: nothing is learned or seeded against it
                needs_negate = self.battery_sign_declared(entity)
                if needs_negate is None:
                    needs_negate = self._detect_battery_sign_for(
                        bid, bp.power_w, charge_entity, discharge_entity,
                        power_entity=entity,
                        declared=battery_declared_kind(ed, entity),
                        flipped=entity in self._flipped_units(ed),
                    )
                if needs_negate:
                    bp = replace(bp, power_w=-bp.power_w)
                    readings.batteries[bid] = bp
                corrected_total += bp.power_w
            # #553 — pair units join the total as-is (never sign-flipped:
            # net = declared charge − declared discharge is already SEM
            # convention by construction).
            for k in range(len(ed.battery_power_pairs)):
                bid = f"b{len(ed.battery_power_list) + k + 1}"
                bp = readings.batteries.get(bid)
                if bp is not None:
                    corrected_total += bp.power_w
            readings.battery_power = corrected_total
            readings.calculate_derived()
            # #588 B1 — one-tap user battery sign flip, per battery (#1375):
            # only the batteries the user named, applied AFTER the auto-detect
            # loop so it corrects the corrected value. Negates the battery's
            # own ``power_w`` (the actuator reads that, not the total, H-1)
            # and the total is summed again. A two-sensor battery is
            # never flipped: its direction is declared, not guessed.
            flipped = self._flipped_units(ed)
            if flipped:
                for idx, entity in enumerate(ed.battery_power_list):
                    bp = readings.batteries.get(f"b{idx + 1}")
                    if entity in flipped and bp is not None:
                        readings.batteries[f"b{idx + 1}"] = replace(
                            bp, power_w=-bp.power_w)
                readings.battery_power = sum(
                    b.power_w for b in readings.batteries.values())
                readings.calculate_derived()
        else:
            from dataclasses import replace
            # #589 — keep the per-battery dict in lockstep with the fleet scalar
            # on EVERY negate below. The actuator sources BatteryRuntime.last_known_w
            # from readings.batteries[bid].power_w, not the fleet scalar. This
            # branch is reached when per_battery_mode is off (single/combined
            # battery, ed is None) — usually readings.batteries is empty so this
            # is a no-op, but a single per-battery meter (_n_units == 1) DOES
            # populate it, and flipping only the scalar would desync the
            # arbitrage/force-discharge direction. Mirrors #588 H-1.
            def _negate_per_battery():
                for bid, bp in list(readings.batteries.items()):
                    readings.batteries[bid] = replace(bp, power_w=-bp.power_w)

            battery_needs_negate = self._detect_battery_sign(readings)
            if battery_needs_negate:
                self._negate_total(readings, "battery")
                _negate_per_battery()
                readings.calculate_derived()
            # #588 B1 — one-tap user battery sign flip, same as per_battery_mode
            # branch. Sits on top of the auto-detect / manual-invert path.
            # (#1375) several batteries not all read this cycle: no flip, the
            # named ones cannot be told apart in a total
            n_batt = len(battery_units(ed)) if ed is not None else 1
            if n_batt < 2 and self._battery_flip_on(n_batt, ed):
                self._negate_total(readings, "battery")
                _negate_per_battery()
                readings.calculate_derived()

        # #589 — observe-only post-lock battery sign contradiction audit.
        # Runs here so the readings are final (all corrections applied, incl.
        # the #588 user flip). #647 — ``readings`` is passed so per-battery
        # mode can audit each unit against its own counters; the fleet path
        # still no-ops until the __fleet__ sign is locked.
        if ed is not None:
            self._audit_battery_sign_lock(readings.battery_power, ed, readings)
        # (#1525) one Repair per sensor whose direction is in doubt
        self._sync_sign_repairs(ed, readings)

        # (#988) A solar ZERO the balance refutes is a dark read — LAST, after
        # every sign correction above. The first cut ran it beside the battery
        # gate at the top and the merge-gate challenge refuted it: at that
        # point ``grid_power`` and ``battery_power`` are still in the SENSOR's
        # convention, not SEM's. On a ``grid_sign_invert`` install, or any
        # Pattern-B combined meter (SolarEdge, Fronius, Enphase, Powerwall,
        # Kostal — negated a few lines above), a 2.5 kW night IMPORT read as
        # export, and the gate would have marked solar dark every night cycle.
        # The terms only mean what they say down here.
        self._gate_solar_power(readings)
        # …and the two flags it can move are computed from the dark map, so
        # they are re-derived now rather than upstream of their own input.
        readings.inputs_degraded = any(self._input_dark.values())
        readings.dark_inputs = tuple(sorted(
            n for n, c in self._input_dark.items() if c))
        readings.solar_power_unavailable = self._all_dark("solar")
        # (#1335) no solar sensor reads 0.0 with nothing dark
        readings.solar_power_read = self._input_reads.get("solar", 0) > 0
        # (#1186) …and what each dark unit adds back to the shown total —
        # last, when every unit's watts and every input's sign are final.
        self._hold_dark_units(readings)

        return readings

    #: (#1375) the batteries the one-tap fix turned over, by power sensor
    BATTERY_FLIP_SENSORS_KEY = BATTERY_FLIP_SENSORS_KEY

    def _battery_flip_on(self, n_batteries: int, ed=None) -> bool:
        """(#1375) Is a user flip set for this home's batteries?

        The tap names a battery on a home with several, saved as a list of
        its power sensors. Only names still in the dashboard count: a renamed
        sensor flips nothing and must not hold the counter check. On a home
        of one battery the old single flag applies, and so does a named
        battery that is the one left (the other was removed). An old flag on
        a home of several names none (``_migrate_legacy_battery_flip``).
        """
        raw = getattr(self, "_raw_config", None) or {}
        named = raw.get(self.BATTERY_FLIP_SENSORS_KEY)
        named = list(named) if isinstance(named, (list, tuple)) else []
        if ed is not None:
            own = getattr(ed, "battery_power_list", None) or []
            spent = getattr(self, "_battery_flips_spent", None) or ()
            named = [e for e in named if e in own and e not in spent]
        if n_batteries < 2:
            # (#1520) not one set on another sensor (``_bind_battery_flip``)
            return (bool(raw.get("battery_sign_user_flip", False))
                    and not getattr(self, "_battery_flip_void", False)) or (
                ed is not None and bool(named))
        return bool(named)

    #: (#1520) After the counter audit dropped a learned lock, a second clear
    #: contradiction within this time raises a Repair in place of a second turn.
    SIGN_RELEARN_HOLD_S = 86400.0
    #: The wall clock, kept on the class so a test can set it.
    _now_wall = staticmethod(time.time)

    def battery_sign_declared(self, entity) -> Optional[bool]:
        """(#1525) ``needs_negate`` when the Energy settings fix the
        direction of this battery power sensor (Inverted, or the sensor Home
        Assistant builds for a battery measured per direction), else None.
        A "Standard" sensor is not fixed: it is the dialog's default."""
        return self._declared_or_held(entity, battery_declared_kind(
            getattr(self, "_energy_dashboard_config", None), entity))

    def _declared_or_held(self, key, kind: str) -> Optional[bool]:
        """(#1525) ``needs_negate`` of a final declaration, or None.

        An update never turns a working reading over by itself. A sensor
        that read, before this version, by a learned sign the declaration
        contradicts keeps that sign (``_declared_held``): the declaration
        may be the wrong one, and nobody saw it until now. The counters
        decide. If they confirm the learned sign, it stays and a Repair says
        what to change; if they confirm the declaration, it is final."""
        negate, final = declared_sign(kind)
        if not final or key in (getattr(self, "_declared_held", None) or {}):
            return None
        return negate

    def _declaration_changed(self, key: str, kind: str) -> bool:
        """(#1525) Did the user change what they declare for this sensor
        since the last read? "Nothing declared" is no answer either way: a
        dialog saved again writes "Standard" with nothing picked."""
        if kind == DECLARED_NONE:
            return False
        seen = self._declared_seen.get(key)
        self._declared_seen[key] = kind
        if seen is None or seen == kind:
            return False
        self._declared_held.pop(key, None)
        return True

    def _counters_judge_held(self, key: str, audit, learned: bool,
                             kind: str, flipped: bool, samples: int,
                             confidence: float) -> None:
        """(#1525) The counters agree with a held sign as clearly as a lock
        needs: remember it (the Repair), or, when the sign has since become
        the declared one, let the declaration stand. Their "no" is read in
        ``_act_on_battery_contradiction`` and its grid twin."""
        if (key not in self._declared_held or flipped
                or not audit.agreement_is_clear(samples, confidence)):
            return
        if learned == declared_sign(kind)[0]:
            del self._declared_held[key]
        elif not self._declared_held[key]:
            self._declared_held[key] = True
            _LOGGER.warning(
                "The kWh counters confirm the direction SEM learned for %s, "
                "and the Energy settings say the opposite. SEM reads it by "
                "its counters. Correct the direction in Home Assistant's "
                "Energy settings. (#1525)", key)

    def _bind_battery_flip(self, alone_from, record: dict, has_sign: bool) -> None:
        """(#1520) "Fix battery sign" on a home of one battery belongs to
        the sensor it was set on, as the grid's does (#971).

        The option is one flag and names no sensor, so the reader keeps the
        sensor beside its signs. A flag from before that was set against
        what the saved sign read: it is that sign's sensor, else the sensor
        read now. Read from another sensor, the flip says nothing about it.
        It is not applied, and the coordinator turns the option off, so the
        new sensor's direction is learned with nothing turning it over.
        """
        raw = getattr(self, "_raw_config", None) or {}
        if not raw.get("battery_sign_user_flip"):
            self._battery_flip_sensor = None
            self._battery_flip_void = False
            return
        if not alone_from or getattr(self, "_battery_flip_void", False):
            return
        bound = getattr(self, "_battery_flip_sensor", None)
        if bound is None:
            was = record.get(self._FLEET_BID)
            bound = was if (was and has_sign) else alone_from
            self._battery_flip_sensor = bound
        if bound == alone_from:
            return
        self._battery_flip_void = True
        self.legacy_flip_cleared = True
        if getattr(self, "_flips_predate_declared", False) and has_sign:
            # (#1525) the old build read the new sensor by the old sign and
            # the flip: that reading is where learning starts
            self._void_flip_start = not self._battery_sign_inverted.get(
                self._FLEET_BID, False)
        _LOGGER.warning(
            "Battery sign: Fix battery sign was set on %s. The battery is now "
            "read from %s, so it is turned off and the direction of the new "
            "sensor is learned. Tap it again if the battery still reads the "
            "wrong way. (#1520)", bound, alone_from)

    def _flipped_units(self, ed) -> frozenset:
        """(#1375) The combined batteries of a several-battery read that the
        user turned over: the named power sensors, never a two-sensor one."""
        named = (getattr(self, "_raw_config", None) or {}).get(
            self.BATTERY_FLIP_SENSORS_KEY)
        if not isinstance(named, (list, tuple)):
            return frozenset()
        own = getattr(ed, "battery_power_list", None) or []
        # (#1525) not a flip that only undid a sign the declaration replaced
        spent = getattr(self, "_battery_flips_spent", None)
        if spent:
            spent.intersection_update(named)    # tapped off: forgotten
        return frozenset(e for e in named if e in own and e not in (spent or ()))

    def _negate_total(self, readings: PowerReadings, name: str) -> None:
        """(#1186) Turn the grid or battery total over, and with it the sign
        its held units are added in (they are kept as read)."""
        field_name = f"{name}_power"
        setattr(readings, field_name, -getattr(readings, field_name))
        self._unit_sign[name] = -self._unit_sign.get(name, 1.0)

    def _unit(self, name: str, key: str, watts: "float | None",
              coef: float = 1.0) -> float:
        """(#1186) One unit of a total read from several sensors: noted for
        the hold, and its watts for the sum (0.0 when it gave no number).
        ``coef`` is how the sum takes it (−1 for an import or discharge
        side); ``name`` is the input ("solar", "grid", "battery")."""
        terms = getattr(self, "_unit_terms", None)
        if terms is None:
            terms = self._unit_terms = {}
        live = None if watts is None else coef * float(watts)
        terms.setdefault(name, []).append((key, live, live or 0.0))
        return 0.0 if watts is None else float(watts)

    def _held_unit_w(self, key: str, watts: "float | None",
                     now: float) -> "float | None":
        """(#1186) A unit's watts for the SHOWN figure. A number is stamped
        and returned. With none, its last live read while that is no older
        than ``SENSOR_DARK_READ_GRACE_S`` (the age its own entity holds a
        value for; it counts from the read, so a dark cycle never renews
        it), else None: past the grace, what it reads is not known.
        (#1203 review) Only a finite number is stamped: "nan" or "inf" is no
        last read to hold."""
        store = getattr(self, "_unit_last_live", None)
        if store is None:
            store = self._unit_last_live = {}
        if watts is not None:
            if math.isfinite(float(watts)):
                store[key] = (float(watts), now)
            return float(watts)
        last = store.get(key)
        if last is not None and 0.0 <= now - last[1] <= SENSOR_DARK_READ_GRACE_S:
            return last[0]
        return None

    def _hold_dark_units(self, readings: PowerReadings) -> None:
        """(#1186) Each unit of a total keeps its own last live read.

        A total read from two or more sensors — two inverters, two
        batteries, the import and export sides of a grid meter — was held
        only when EVERY read was dark (``*_unavailable``, #818/#1177). With
        one dark unit, its part was 0 W in the total SEM shows and in the
        daily rows, while that unit's own entity held its value. Now each
        unit is held on its own clock; ``readings.held_w`` says what the
        held units add to the input, in SEM's sign. The input itself keeps
        the reader's 0 W, because steering never takes a held value (#988,
        #1047). An input with every read dark is left to its flag. Each
        battery of a fleet is taken as it stands after its own sign check;
        every other unit as read, turned with its total (``_negate_total``).
        """
        now = float(self._now_monotonic())
        terms = dict(getattr(self, "_unit_terms", None) or {})
        sign = dict(getattr(self, "_unit_sign", None) or {})
        if len(readings.batteries) >= 2:
            terms["battery"] = [
                (f"battery:{bp.name or bid}",
                 float(bp.power_w) if getattr(bp, "power_read", False) is True
                 else None,
                 float(bp.power_w or 0.0))
                for bid, bp in readings.batteries.items()]
            sign["battery"] = 1.0
        all_dark = {
            "solar": readings.solar_power_unavailable,
            "grid": readings.grid_power_unavailable,
            "battery": readings.battery_power_all_unavailable,
        }
        held_w: dict[str, float] = {}
        for name, units in terms.items():
            if len(units) < 2:
                continue                  # one sensor: its flag holds it
            if all_dark.get(name, False):
                # (#1203 review) its flag holds it — and a read a gate threw
                # out (#902, #988) is not a last read: it is never stamped
                continue
            add, holding = 0.0, False
            for key, live, in_sum in units:
                w = self._held_unit_w(key, live, now)
                if live is None and w is not None:
                    add += w - in_sum     # its last read, not what the sum took
                    holding = True
            # (#1203 review) a held unit that adds nothing holds nothing: the
            # shown home would freeze for it (#1047) with no figure to keep
            if holding and abs(add) >= 1.0:
                held_w[name] = sign.get(name, 1.0) * add
        readings.held_w = held_w

    # ── Sign-state persistence (#476 item 5) ─────────────────────────
    #
    # The autodetect locks (`_grid_sign_detected` / per-battery dicts)
    # were RAM-only: every reload/restart re-learned the sign from
    # possibly ambiguous low-power samples — three bad votes right
    # after a reboot could lock the WRONG sign until the next reload
    # (the 2026-06-11 PROD flip). The coordinator persists this state
    # via SEMStorage and restores it at setup, so a lock survives
    # restarts and the warmup/vote machinery only ever runs once per
    # install (or after the user clears storage). A manual
    # ``grid_sign_invert`` config still short-circuits before the
    # autodetect, so restored state can never fight a manual override.

    @property
    def grid_sign_user_override(self) -> bool:
        """True when the grid sign is an explicit USER decision (#690).

        Either layer counts: ``grid_sign_invert`` (#352, short-circuits the
        autodetect entirely) or the one-tap ``grid_sign_user_flip`` (#461,
        applied on top). The coordinator's balance-based self-heal reads this
        and stands down — the balance test can't tell WHICH sensor is wrong,
        it always blames the grid, so left unguarded it silently undid the
        user's setting every ~3 min (@hrdilshan: "it automatically changes
        back").

        (#1192) Only a flip that applies to the meter read now counts: one
        tapped against no meter, or another meter (#971), decided nothing
        about this one.
        """
        return bool(self._raw_config.get("grid_sign_invert", False)
                    or self.user_flip_applies())

    def grid_sign_evidence(self) -> GridSignEvidence:
        """(#1303) The snapshot ``grid_sign_decision`` decides from. The two
        flip reads keep their one-time log lines."""
        return GridSignEvidence(
            option_invert=bool(self._raw_config.get("grid_sign_invert", False)),
            read_is_pair=self.grid_read_is_pair(),
            model_fixed=self.grid_sign_fixed(),
            lock_detected=bool(self._grid_sign_detected),
            lock_inverted=bool(self._grid_sign_inverted),
            flip_bound_here=self._flip_bound_here(),
            flip_on_old_lock=self._flip_on_an_old_lock(),
            declared_fixed=self.grid_sign_declared(),
        )

    def grid_sign_decision(self) -> GridSignDecision:
        """(#1303) What the read applies this cycle, and why. The one place."""
        return grid_sign_decision(self.grid_sign_evidence())

    #: (#1525) Where a sign comes from, in plain words (diagnostics, the AI
    #: readings tool).
    SIGN_FROM_WORDS = {
        "declared": "declared in Home Assistant",
        "learned": "learned from the kWh counters",
        "turned": "turned by you",
        "no_counters": "no counters to learn from",
        "known": "fixed by the meter or by two sensors",
        "option": "set by you (grid_sign_invert)",
        "not_learned_yet": "not learned yet",
    }

    def grid_sign_from(self) -> str:
        """(#1525) Where this cycle's grid sign comes from: a key of
        ``SIGN_FROM_WORDS``."""
        decision = self.grid_sign_decision()
        if decision.flip:
            return "turned"
        if decision.source in ("pair", "model"):
            return "known"
        if decision.source in ("option", "declared"):
            return decision.source
        if decision.source == "lock":
            return "learned"
        ed = self._energy_dashboard_config
        counted = ed is not None and all(
            getattr(ed, f"grid_{side}_energy_list", None)
            or getattr(ed, f"grid_{side}_energy", None)
            for side in ("import", "export"))
        return "not_learned_yet" if counted else "no_counters"

    def battery_sign_from(self, bid: Optional[str] = None) -> str:
        """(#1525) Where a battery's sign comes from: a key of
        ``SIGN_FROM_WORDS``. ``bid``: ``b<N>``, or None for the one battery."""
        fleet = self._FLEET_BID
        bid = bid or fleet
        ed = self._energy_dashboard_config
        if bid == fleet:
            if self._battery_read_is_pair:
                return "known"
            sensor = getattr(self, "_battery_alone_from", None)
            flipped = self._battery_flip_on(
                len(battery_units(ed)) if ed is not None else 1, ed)
            counters = (None if ed is None else
                        self._one_battery_own_counters(ed)
                        or (ed.battery_charge_energy, ed.battery_discharge_energy))
        else:
            place = _bid_place(bid)
            listed = list(getattr(ed, "battery_power_list", None) or [])
            if place is None or place >= len(listed):
                return "known"          # a two-sensor battery's id
            sensor = listed[place]
            flipped = sensor in self._flipped_units(ed)
            counters = unit_energy_counters(ed, sensor)
        if flipped:
            return "turned"
        if self.battery_sign_declared(sensor) is not None:
            return "declared"
        if self._battery_sign_detected.get(bid):
            return "learned"
        if not counters or not counters[0] or not counters[1]:
            return "no_counters"
        return "not_learned_yet"

    def _lock_base_negate(self) -> bool:
        """(#1303) The detectors' answer with the option left aside: what
        ``_detect_grid_sign`` returns once it has learned."""
        return lock_base(self.grid_sign_evidence())[0]

    def grid_sign_diagnostics(self) -> dict:
        """Build a #461 grid-sign support payload.

        Returns everything a maintainer needs to judge a wrong-sign
        report without a 5 MB diagnostics dump: the raw meter reading,
        the configured Energy-Dashboard import/export counters, the
        manual/auto/user-flip override state, and the live correlation
        evidence. Surfaced by the ``flip_grid_sign`` service so the
        Control-tab button can copy it straight into a GitHub issue.
        """
        ed = self._energy_dashboard_config

        def _entities(singular, list_name):
            lst = getattr(ed, list_name, None) if ed else None
            if isinstance(lst, (list, tuple)) and lst:
                return list(lst)
            single = getattr(ed, singular, None) if ed else None
            return [single] if single else []

        grid_entity = self.config.grid_power_sensor
        # (#1172) the sensor the brand seed asks — the pick, or the split or
        # derived meter SEM chose — so a seeded sign is told from a voted one
        seed_entity = None
        raw_state = None
        grid_platform = None
        brand_seeded = False
        try:
            seed_entity = self._grid_seed_entity()
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            seed_entity = None
        if grid_entity and self.hass is not None:
            st = self.hass.states.get(grid_entity)
            if st is not None:
                raw_state = st.state
        if seed_entity and self.hass is not None:
            try:
                # (#912, class 87) via _entity_owner, not the registry alone:
                # this is the triage payload a reporter pastes into an issue,
                # and reporting null for a YAML-declared sensor is how three
                # betas went by without anyone seeing it was a template.
                grid_platform, negate = self._grid_brand_seed(seed_entity)
                brand_seeded = negate is not None
            except Exception:  # noqa: BLE001 — diagnostics must never raise
                grid_platform = None

        confidence = (
            abs(self._grid_sign_evidence) / self._grid_sign_total_mag
            if self._grid_sign_total_mag > 0 else 0.0
        )
        return {
            "grid_power_sensor": grid_entity,
            "grid_power_raw_state": raw_state,
            "grid_seed_sensor": seed_entity,
            "grid_platform": grid_platform,
            "brand_seeded": brand_seeded,
            "manual_grid_sign_invert": bool(
                self._raw_config.get("grid_sign_invert", False)
            ),
            "user_flip": bool(self._raw_config.get("grid_sign_user_flip", False)),
            # (#971) the tap is bound to a source; both halves are shown so a
            # flip that no longer applies is visible, never silent.
            # (#1192) as it is read: NO_GRID_SOURCE for a tap with no meter,
            # None for a flip from before the binding
            "user_flip_source": (
                self._user_flip_source()
                if self._raw_config.get("grid_sign_user_flip", False) else None),
            "grid_source": self._grid_source_key,
            # (#1294) the source's kind alone, kept when the file redacts ids
            "grid_source_kind": (self._grid_source_key or "").partition(":")[0]
            or None,
            # (#1192) what a tap now is bound to: none while the meter is dark
            "grid_read_source": self._grid_read_source,
            "user_flip_applies": self.user_flip_applies(),
            "auto_detected": self._grid_sign_detected,
            "auto_inverted": self._grid_sign_inverted,
            # (#1215) a pair takes no lock: auto_inverted is then not applied
            "grid_read_is_pair": self.grid_read_is_pair(),
            # (#1294) the meter's model sets the sign: no lock or heal moves it
            "grid_sign_fixed": self._fixed_for_diag(),
            # (#1525) what the Energy settings declare for the sensor read,
            # and where the sign applied this cycle comes from
            "declared": self._declared_for_diag(),
            **self._sign_from_for_diag(self.grid_sign_from),
            "first_guess_from_declaration": bool(
                getattr(self, "_grid_sign_guessed", False)),
            "relearned_at": (getattr(self, "_sign_relearned_at", None)
                             or {}).get("grid"),
            "grid_read_model_id": self._read_model_for_diag(),
            "user_flip_on_fixed": bool(
                self._raw_config.get("grid_sign_user_flip_on_fixed", False)),
            "evidence": round(self._grid_sign_evidence, 1),
            "total_magnitude": round(self._grid_sign_total_mag, 1),
            "samples": self._grid_sign_samples,
            "confidence": round(confidence, 3),
            "solar_evidence": round(self._grid_sign_solar_evidence, 1),
            "solar_samples": self._grid_sign_solar_samples,
            "solar_confidence": round(
                abs(self._grid_sign_solar_evidence) / self._grid_sign_solar_mag
                if self._grid_sign_solar_mag > 0 else 0.0, 3
            ),
            "seen_import": self._grid_sign_seen_import,
            "seen_export": self._grid_sign_seen_export,
            "import_counters": _entities(
                "grid_import_energy", "grid_import_energy_list"
            ),
            "export_counters": _entities(
                "grid_export_energy", "grid_export_energy_list"
            ),
        }

    def _declared_for_diag(self) -> str:
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        if kind in ("ed_pair",):
            entity_id = entity_id.partition("|")[0]
        return grid_declared_kind(
            getattr(self, "_energy_dashboard_config", None), entity_id)

    def _sign_from_for_diag(self, ask, *args) -> dict:
        try:
            key = ask(*args)
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            return {"sign_from": None, "sign_from_words": None}
        return {"sign_from": key, "sign_from_words": self.SIGN_FROM_WORDS.get(key)}

    def _fixed_for_diag(self) -> Optional[bool]:
        try:
            return self.grid_sign_fixed()
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            return None

    def _read_model_for_diag(self) -> Optional[str]:
        """(#1294) The device model of the one meter read, so support sees
        why its sign is or is not fixed."""
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        if kind != "combined" or not entity_id:
            return None
        try:
            return self._device_model_id(entity_id)
        except Exception:  # noqa: BLE001 — diagnostics must never raise
            return None

    def battery_sign_diagnostics(self) -> dict:
        """#588 battery-sign support payload, mirroring grid_sign_diagnostics.

        Returns everything a maintainer needs to judge a wrong-sign
        battery report: per-bid sign state, accumulator evidence, the
        battery power sensor entity, its platform (for brand-seed audit),
        and the user-flip state. Surfaced by the ``flip_battery_sign``
        service so the Config-tab button can copy it into a GitHub issue.
        """
        ed = self._energy_dashboard_config
        battery_entity = self.config.battery_power_sensor
        # In ED mode, the primary battery power entity is the first in the list
        if not battery_entity and ed is not None:
            lst = getattr(ed, "battery_power_list", None) or []
            battery_entity = lst[0] if lst else getattr(ed, "battery_power", None)

        raw_state = None
        battery_platform = None
        if battery_entity and self.hass is not None:
            st = self.hass.states.get(battery_entity)
            if st is not None:
                raw_state = st.state
            try:
                # (#912, class 87) same as the grid payload above.
                pf = self._entity_owner(battery_entity)[0]
                battery_platform = pf if isinstance(pf, str) else None
            except Exception:  # noqa: BLE001 — diagnostics must never raise
                battery_platform = None

        # (#1193) the counters each battery is judged by
        units = battery_units(ed) if ed is not None else []
        per_bid = {}
        for bid in set(self._battery_sign_inverted) | set(self._battery_sign_detected):
            mag = self._battery_sign_total_mag.get(bid, 0.0)
            ev = self._battery_sign_evidence.get(bid, 0.0)
            place = _bid_place(bid)
            read_now = (getattr(self, "_battery_alone_from", None)
                        if bid == self._FLEET_BID else
                        units[place] if place is not None and place < len(units)
                        else None)
            if ed is None:
                counters = None
            elif bid == self._FLEET_BID:
                counters = (self._one_battery_own_counters(ed)
                            or (ed.battery_charge_energy, ed.battery_discharge_energy))
            else:
                n = _bid_place(bid)              # (#1205) strict
                counters = (unit_energy_counters(ed, units[n])
                            if n is not None and n < len(units) else None)
            per_bid[bid] = {
                "detected": self._battery_sign_detected.get(bid, False),
                "inverted": self._battery_sign_inverted.get(bid, False),
                "evidence": round(ev, 1),
                "total_magnitude": round(mag, 1),
                "samples": self._battery_sign_samples.get(bid, 0),
                "confidence": round(abs(ev) / mag if mag > 0 else 0.0, 3),
                "brand_seed_done": self._battery_brand_seed_done.get(bid, False),
                "counters": list(counters) if counters else None,
                # (#1205) the sensor this sign is about
                "sensor": (getattr(self, "_battery_lock_sensors", None)
                           or {}).get(bid),
                # (#1525) where the sign this battery is read with comes from
                **self._sign_from_for_diag(self.battery_sign_from, bid),
                "first_guess_from_declaration": bid in (
                    getattr(self, "_battery_sign_guessed", None) or ()),
                # what the Energy settings declare for the sensor read now,
                # and when the counter audit last dropped its lock (#1520)
                "declared": battery_declared_kind(ed, read_now),
                "relearned_at": (getattr(self, "_sign_relearned_at", None)
                                 or {}).get(read_now or ""),
            }

        return {
            "battery_power_sensor": battery_entity,
            "battery_power_raw_state": raw_state,
            "battery_platform": battery_platform,
            "brand_seeded": battery_platform in PLATFORM_BATTERY_SIGN_INVERT
            if battery_platform else False,
            "user_flip": bool(self._raw_config.get("battery_sign_user_flip", False)),
            # (#1375) the batteries a several-battery home turned over
            "user_flip_sensors": list(self._flipped_units(ed)) if ed is not None
            else [],
            # (#1520) the sensor the one-battery flip was set on; a flip set
            # on another sensor is not applied
            "user_flip_sensor": getattr(self, "_battery_flip_sensor", None),
            "user_flip_applies": not getattr(self, "_battery_flip_void", False),
            **self._sign_from_for_diag(self.battery_sign_from),
            "per_bid": per_bid,
            "charge_counters": (
                [ed.battery_charge_energy] if ed and ed.battery_charge_energy
                else list(getattr(ed, "battery_charge_energy_list", None) or [])
                if ed else []
            ),
            "discharge_counters": (
                [ed.battery_discharge_energy] if ed and ed.battery_discharge_energy
                else list(getattr(ed, "battery_discharge_energy_list", None) or [])
                if ed else []
            ),
        }

    # ------------------------------------------------------------------
    # Backward-compat properties for the CounterCorrelationAudit fields
    # ------------------------------------------------------------------
    # coordinator.py and tests access these as plain attributes on the
    # reader instance.  Surfacing them via @property keeps the external
    # interface identical while the state now lives on the audit objects.

    # ---- manual grid mismatch ----------------------------------------

    @property
    def _manual_grid_import_baseline(self) -> Optional[float]:
        return self._manual_grid_audit.baseline_a

    @_manual_grid_import_baseline.setter
    def _manual_grid_import_baseline(self, v: Optional[float]) -> None:
        self._manual_grid_audit.baseline_a = v

    @property
    def _manual_grid_export_baseline(self) -> Optional[float]:
        return self._manual_grid_audit.baseline_b

    @_manual_grid_export_baseline.setter
    def _manual_grid_export_baseline(self, v: Optional[float]) -> None:
        self._manual_grid_audit.baseline_b = v

    @property
    def _manual_grid_mismatch_votes(self) -> int:
        return self._manual_grid_audit.votes

    @property
    def _manual_grid_mismatch(self) -> bool:
        return self._manual_grid_audit.flagged

    @property
    def _manual_grid_mismatch_warned(self) -> bool:
        return self._manual_grid_audit.warned

    # ---- grid sign lock contradiction --------------------------------

    @property
    def _grid_audit_import_baseline(self) -> Optional[float]:
        return self._grid_sign_audit.baseline_a

    @_grid_audit_import_baseline.setter
    def _grid_audit_import_baseline(self, v: Optional[float]) -> None:
        self._grid_sign_audit.baseline_a = v

    @property
    def _grid_audit_export_baseline(self) -> Optional[float]:
        return self._grid_sign_audit.baseline_b

    @_grid_audit_export_baseline.setter
    def _grid_audit_export_baseline(self, v: Optional[float]) -> None:
        self._grid_sign_audit.baseline_b = v

    @property
    def _grid_sign_lock_contradiction_votes(self) -> int:
        return self._grid_sign_audit.votes

    @property
    def _grid_sign_lock_contradiction(self) -> bool:
        return self._grid_sign_audit.flagged

    @property
    def _grid_sign_lock_contradiction_warned(self) -> bool:
        return self._grid_sign_audit.warned

    # ---- battery sign contradiction ----------------------------------

    def _battery_audit_for(self, bid: str) -> CounterCorrelationAudit:
        """The audit instance for one battery id, created on first use (#647)."""
        audit = self._battery_sign_audits.get(bid)
        if audit is None:
            audit = CounterCorrelationAudit()
            self._battery_sign_audits[bid] = audit
        return audit

    @property
    def _battery_sign_audit(self) -> CounterCorrelationAudit:
        """The fleet audit — what the single/combined-battery path uses.

        Kept as the target of the four legacy shims below so the #589 audit
        contract (and its test suite) is unchanged for single-battery installs.
        """
        return self._battery_audit_for(self._FLEET_BID)

    @property
    def battery_sign_contradiction_bids(self) -> "list[str]":
        """Which batteries currently contradict their own counters (#647).

        ``['__fleet__']`` on a single/combined install; ``['b2']`` when unit 2
        of a multi-battery install is the one signed wrong — the detail that
        makes the perception fault actionable instead of just "somewhere".
        """
        return sorted(
            bid for bid, audit in self._battery_sign_audits.items() if audit.flagged
        )

    @property
    def _battery_audit_charge_baseline(self) -> Optional[float]:
        return self._battery_sign_audit.baseline_a

    @_battery_audit_charge_baseline.setter
    def _battery_audit_charge_baseline(self, v: Optional[float]) -> None:
        self._battery_sign_audit.baseline_a = v

    @property
    def _battery_audit_discharge_baseline(self) -> Optional[float]:
        return self._battery_sign_audit.baseline_b

    @_battery_audit_discharge_baseline.setter
    def _battery_audit_discharge_baseline(self, v: Optional[float]) -> None:
        self._battery_sign_audit.baseline_b = v

    # The three flags below aggregate across every battery (#647). With one
    # audit (the fleet) they are exactly the #589 values; with several, a
    # contradiction on ANY unit must reach the perception health surface —
    # reporting only the fleet instance would report "OK" for the one install
    # shape where the fleet instance never runs at all.
    @property
    def _battery_sign_contradiction_votes(self) -> int:
        return max(
            (a.votes for a in self._battery_sign_audits.values()), default=0
        )

    @property
    def _battery_sign_contradiction(self) -> bool:
        return any(a.flagged for a in self._battery_sign_audits.values())

    @property
    def _battery_sign_contradiction_warned(self) -> bool:
        return any(a.warned for a in self._battery_sign_audits.values())

    def export_sign_state(self) -> dict:
        """Snapshot the LOCKED sign-detection state for persistence."""
        return {
            "grid_detected": self._grid_sign_detected,
            "grid_inverted": self._grid_sign_inverted,
            # (#1103) which source the lock is about — see restore. Before
            # this run's first source is known, keep the one restored.
            "grid_source": (self._lock_source()
                            if self._lock_source() is not None
                            or self._restored_grid_source is _UNSET
                            else self._restored_grid_source),
            # (#1525) a sign in use that is no lock (a first guess, or one
            # being learned again): a flip tapped now is set against it, so
            # the start after the tap must begin from the same sign
            **({"grid_sign_kept": bool(self._grid_sign_inverted)}
               if not self._grid_sign_detected and (
                   self._grid_sign_inverted or self._relearned_lately("grid"))
               else {}),
            **({"battery_guessed": guessed} if (guessed := sorted(
                b for b in (getattr(self, "_battery_sign_guessed", None) or ())
                if not self._battery_sign_detected.get(b))) else {}),
            "battery_detected": dict(self._battery_sign_detected),
            "battery_inverted": dict(self._battery_sign_inverted),
            # (#1194) the battery locks judge each sensor as it reads. Left
            # out while a lock from an older store waits to be moved, so a
            # restart before the first read still moves it.
            **({} if getattr(self, "_battery_lock_on_flipped", False)
               else {"battery_basis": "sensor"}),
            # (#1193) each lock judged by its own battery's counters, but for
            # the restored ones not checked yet (a restart keeps them waiting).
            "battery_counters": "own",
            **({"battery_counters_pending": sorted(self._battery_locks_to_check)}
               if getattr(self, "_battery_locks_to_check", None) else {}),
            **({"battery_sign_kept": kept} if (kept := {
                b: self._battery_sign_inverted.get(b, False)
                for b in sorted(getattr(self, "_battery_sign_kept", ()))
                if not self._battery_sign_detected.get(b)}) else {}),
            # (#1375) the old one-for-all flag was already turned into these
            # signs: saved WITH them, so a restart before the options write
            # landed cannot turn them over a second time
            **({"legacy_flip_migrated": True}
               if getattr(self, "_legacy_flip_migrated", False) else {}),
            # (#1205) the sensor each saved sign was learned on
            "battery_learned_on": {
                b: s for b, s in sorted(
                    (getattr(self, "_battery_lock_sensors", None) or {}).items())
                if self._battery_sign_detected.get(b)
                or b in (getattr(self, "_battery_sign_kept", None) or ())},
            # (#1525) flips are set against a declared direction from here
            # on. Left out until the flips of an older store were checked.
            **({} if getattr(self, "_flips_predate_declared", False)
               else {"declared_rule": "final"}),
            **({} if getattr(self, "_grid_predates_declared", False)
               else {"grid_declared_rule": "final"}),
            # (#1525) signs still read against the declaration, and what was
            # declared at the last read
            **({"declared_held": dict(sorted(held_signs.items()))} if (
                held_signs := getattr(self, "_declared_held", None)) else {}),
            **({"declared_seen": dict(sorted(seen.items()))} if (
                seen := getattr(self, "_declared_seen", None)) else {}),
            **({"battery_flips_spent": sorted(spent)} if (
                spent := getattr(self, "_battery_flips_spent", None)) else {}),
            **({"grid_flip_spent": grid_spent} if (
                grid_spent := getattr(self, "_grid_flip_spent", None)) else {}),
            # (#1520) …and that it is no longer applied, until the option
            # is off (a restart before that write must not apply it again)
            **({"battery_flip_void": True}
               if getattr(self, "_battery_flip_void", False) else {}),
            # (#1520) the sensor the one-battery flip was set on
            **({"battery_flip_sensor": flip_on}
               if (flip_on := getattr(self, "_battery_flip_sensor", None))
               else {}),
            # (#1520) when the counter audit last dropped a learned lock
            **({"sign_relearned_at": dict(sorted(relearned.items()))}
               if (relearned := getattr(self, "_sign_relearned_at", None))
               else {}),
        }

    def export_battery_basis(self) -> Optional[dict]:
        """(#1208) What the #1194 move would change, as this build saves it:
        the fleet lock and the user's flip. Saved beside ``sign_state``, not
        in it: an older build writes ``sign_state`` again from the keys it
        knows, but keeps the store's other keys. None while a lock from an
        older store still waits to be moved: it is not this build's yet."""
        if getattr(self, "_battery_lock_on_flipped", False):
            return None
        on_final = self._flips_on_declared_now()
        return {**self._battery_basis_now(),
                **({"flips_on_declared": on_final} if on_final else {})}

    def _battery_basis_now(self) -> dict:
        fleet = self._FLEET_BID
        locked = bool(self._battery_sign_detected.get(fleet))
        return {
            "fleet_locked": locked,
            "fleet_inverted": locked and bool(
                self._battery_sign_inverted.get(fleet, False)),
            "user_flip": bool((getattr(self, "_raw_config", None) or {}).get(
                "battery_sign_user_flip", False)),
        }

    def _flips_on_declared_now(self) -> list:
        """(#1525) The batteries turned by hand against a final direction."""
        ed = getattr(self, "_energy_dashboard_config", None)
        if ed is None:
            return sorted(self._flips_on_declared)
        alone = getattr(self, "_battery_alone_from", None)
        turned = set(self._flipped_units(ed))
        if alone and self._battery_flip_on(len(battery_units(ed)), ed):
            turned.add(alone)
        return sorted(e for e in turned
                      if self.battery_sign_declared(e) is not None)

    def restore_sign_state(self, state, basis=None) -> None:
        """Re-seed locked sign state from storage (setup time).

        Only LOCKED entries restore (detected must be True with a bool
        inversion) — votes, warmup counters and unlocked guesses never
        persist, so a half-learned state can't be resurrected. Garbage
        / legacy shapes are ignored wholesale. ``basis`` is the record
        saved beside it (``export_battery_basis``).
        """
        if not isinstance(state, dict):
            return
        if state.get("grid_detected") is True and isinstance(
            state.get("grid_inverted"), bool
        ):
            self._grid_sign_detected = True
            self._grid_sign_inverted = state["grid_inverted"]
            if "grid_source" in state:
                self._restored_grid_source = state["grid_source"]
            _LOGGER.info(
                "Restored grid sign from storage: %s",
                "negating (HA convention)" if self._grid_sign_inverted
                else "no correction (SEM convention)",
            )
        elif isinstance(state.get("grid_sign_kept"), bool):   # (#1525)
            self._grid_sign_inverted = state["grid_sign_kept"]
            self._brand_seed_done = True
            self._grid_guess_done = True
            if "grid_source" in state:          # dropped on another meter
                self._restored_grid_source = state["grid_source"]
        guessed = state.get("battery_guessed")
        self._battery_sign_guessed = {
            b for b in (guessed if isinstance(guessed, list) else [])
            if isinstance(b, str)}
        if state.get("legacy_flip_migrated") is True:        # (#1375)
            self._legacy_flip_migrated = True
        bd = state.get("battery_detected")
        bi = state.get("battery_inverted")
        if isinstance(bd, dict) and isinstance(bi, dict):
            for bid, det in bd.items():
                if det is True and isinstance(bi.get(bid), bool):
                    self._battery_sign_detected[bid] = True
                    self._battery_sign_inverted[bid] = bi[bid]
                    _LOGGER.info(
                        "Restored battery '%s' sign from storage: %s",
                        bid,
                        "negating" if bi[bid] else "no correction",
                    )
        # (#1194) A store without ``battery_basis`` was written while the
        # one-battery read still flipped an "Inverted" sensor, so its fleet
        # lock, or the user's flip, may judge the flipped value
        # (``_move_lock_learned_on_flip``). ``{}`` is no store (or a reset).
        # (#1208) An older build run after this one writes the store again
        # without the mark. If the fleet lock and the flip are still what
        # this build saved beside it, that build changed nothing to move.
        now = self._battery_basis_now()
        self._battery_lock_on_flipped = (
            bool(state) and "battery_basis" not in state
            and not (isinstance(basis, dict)
                     and {k: basis.get(k) for k in now} == now))
        # (#1193) A store without ``battery_counters`` judged each battery by
        # entry N of the counter lists: every lock it holds is checked
        # (``_drop_locks_on_other_counters``). A newer store names the ones
        # still waiting for their check.
        locked = {b for b, det in self._battery_sign_detected.items() if det}
        if "battery_counters" not in state:
            self._battery_locks_to_check = locked
        else:
            pending = state.get("battery_counters_pending")
            self._battery_locks_to_check = locked & {
                b for b in (pending if isinstance(pending, list) else [])
                if isinstance(b, str)}
        # (#1193) a lock judged again keeps its sign as the start value
        kept = state.get("battery_sign_kept")
        for bid, inverted in (kept.items() if isinstance(kept, dict) else ()):
            if (isinstance(bid, str) and isinstance(inverted, bool)
                    and not self._battery_sign_detected.get(bid)):
                self._battery_sign_inverted[bid] = inverted
                self._battery_brand_seed_done[bid] = True
                self._battery_sign_kept.add(bid)
        # (#1205) which sensor each was learned on. None from an older build:
        # each sign is then taken where it stands, as before.
        sensors = state.get("battery_learned_on")
        self._battery_lock_sensors = {
            b: s for b, s in sensors.items()
            if isinstance(b, str) and isinstance(s, str) and s
        } if isinstance(sensors, dict) else {}
        # (#1525) a store with signs saved before declared directions were
        # final; ``{}`` is no store (or a reset): nothing to check
        self._flips_predate_declared = bool(state) and "declared_rule" not in state
        self._grid_predates_declared = (
            bool(state) and "grid_declared_rule" not in state)
        held_signs, seen = state.get("declared_held"), state.get("declared_seen")
        self._declared_held = {
            k: v for k, v in held_signs.items()
            if isinstance(k, str) and isinstance(v, bool)
        } if isinstance(held_signs, dict) else {}
        self._declared_seen = {
            k: v for k, v in seen.items()
            if isinstance(k, str) and isinstance(v, str)
        } if isinstance(seen, dict) else {}
        # kept in the record an older build leaves alone (#1208): a flip set
        # on a final direction is still that after going back and forward
        on_final = basis.get("flips_on_declared") if isinstance(basis, dict) else None
        self._flips_on_declared = {
            e for e in (on_final if isinstance(on_final, list) else [])
            if isinstance(e, str)}
        spent = state.get("battery_flips_spent")
        self._battery_flips_spent = {
            e for e in (spent if isinstance(spent, list) else [])
            if isinstance(e, str)}
        grid_spent = state.get("grid_flip_spent")
        self._grid_flip_spent = (
            grid_spent if isinstance(grid_spent, str) and grid_spent else None)
        flip_on = state.get("battery_flip_sensor")
        self._battery_flip_sensor = (
            flip_on if isinstance(flip_on, str) and flip_on else None)
        self._battery_flip_void = state.get("battery_flip_void") is True
        relearned = state.get("sign_relearned_at")
        self._sign_relearned_at = {
            k: float(v) for k, v in relearned.items()
            if isinstance(k, str) and isinstance(v, (int, float))
            and not isinstance(v, bool)
        } if isinstance(relearned, dict) else {}

    #: (#1205) Every record SEM keeps per battery id while it learns a sign.
    _BID_STATE = (
        "_battery_sign_detected", "_battery_sign_inverted",
        "_battery_sign_evidence", "_battery_sign_total_mag",
        "_battery_sign_samples", "_battery_sign_votes",
        "_battery_charge_baseline", "_battery_discharge_baseline",
        "_battery_brand_seed_done", "_battery_sign_audits",
        "_battery_locks_to_check", "_battery_sign_kept",
        "_seed_first_miss",                     # (#1300) a seed's first miss
        "_battery_sign_guessed",                # (#1525) a "Standard" guess
    )

    def _signs_follow_their_battery(self, ed, alone_from: Optional[str]) -> None:
        """(#1205) Keep each battery's sign with the battery it was learned on.

        A combined battery's sign is kept by its id ``b<N>``, which is its
        place in ``battery_power_list``, not the battery. When a battery is
        removed from the Energy Dashboard, or one is added in front, the
        batteries after it move. Each read moves every sign to the place of
        the sensor it was learned on (``_battery_lock_sensors``), and drops
        the sign of a sensor that is gone. A sign with no sensor saved (a
        store from an older build) is taken where it stands, as before. A
        read with no combined battery, or with a gap, is no answer.

        The one-battery sign is about the sensor the one battery is read
        from (``alone_from``). Read from another sensor now, the sign is
        learned again, as the grid's is (#1103). While no sensor is read
        alone (each battery on its own, a two-sensor battery) it waits.
        """
        record = getattr(self, "_battery_lock_sensors", None) or {}
        fleet = self._FLEET_BID
        stores = [s for s in (getattr(self, n, None) for n in self._BID_STATE)
                  if s is not None]
        detected = getattr(self, "_battery_sign_detected", None) or {}
        kept = getattr(self, "_battery_sign_kept", None) or set()
        # "Fix battery sign" was set against what the saved signs read, and it
        # is not bound to a sensor: a sign learned again under it would be
        # turned over. While it is on, a saved sign whose sensor SEM no longer
        # finds stays where it stands, as the #1193 check waits.
        # (#1520) …but on a home of one battery the flip belongs to the
        # sensor it was set on: read from another, it is void, and the sign
        # of the new sensor is learned again like any other.
        self._bind_battery_flip(
            alone_from, record, bool(detected.get(fleet) or fleet in kept))
        flip = self._battery_flip_on(
            len(battery_units(ed)) if ed is not None else 1, ed)
        waiting = {}
        combined = getattr(ed, "battery_power_list", None)
        units = list(combined) if isinstance(combined, (list, tuple)) else []
        if units and all(isinstance(u, str) and u for u in units):
            place = _bid_place
            olds = sorted({b for s in stores for b in s
                           if place(b) is not None}, key=place)
            free = list(range(len(units)))
            new_place = {}
            for old in olds:                 # a saved sensor claims its place
                if old in record:
                    j = next((k for k in free if units[k] == record[old]), None)
                    if j is not None:
                        free.remove(j)
                    new_place[old] = j
            for old in olds:                 # none saved: where it stands
                wait = (flip and old in record and new_place[old] is None
                        and (detected.get(old) or old in kept))
                if old not in record or wait:
                    j = place(old)
                    new_place[old] = j if j in free else None
                    if j in free:
                        free.remove(j)
                        if wait:
                            waiting[old] = record[old]
            moves = {old: (f"b{j + 1}" if j is not None else None)
                     for old, j in new_place.items()}
            if any(new != old for old, new in moves.items()):
                for old, new in moves.items():
                    if new != old and (detected.get(old) or old in kept):
                        _LOGGER.info(
                            "Battery sign: the batteries in the Energy "
                            "Dashboard changed. The saved sign of %s %s. "
                            "(#1205)", record.get(old, old),
                            f"moves from {old} to {new}" if new
                            else f"({old}) is dropped: the battery is gone")
                for s in stores:
                    if isinstance(s, dict):
                        held = {b: s.pop(b) for b in moves if b in s}
                        s.update({moves[b]: v for b, v in held.items()
                                  if moves[b]})
                    else:
                        held = {b for b in moves if b in s}
                        s.difference_update(held)
                        s.update(moves[b] for b in held if moves[b])
            record = {b: s for b, s in record.items() if place(b) is None}
            record.update({f"b{k + 1}": u for k, u in enumerate(units)})
            # a waiting sign keeps its sensor: with the flip off it is learned
            # again on the next read
            record.update(waiting)
        self._battery_lock_sensors = record
        was = record.get(fleet) if alone_from else None
        if (was is not None and was != alone_from and flip
                and (detected.get(fleet) or fleet in kept)):
            waiting[fleet] = was
        if waiting and not getattr(self, "_sign_wait_said", False):
            self._sign_wait_said = True
            _LOGGER.info(
                "Battery sign: the saved sign of %s was learned on a sensor "
                "SEM no longer reads (%s). Fix battery sign is on, so SEM "
                "keeps it until that is turned off (#1205)",
                ", ".join(sorted(waiting)), ", ".join(
                    waiting[b] for b in sorted(waiting)))
        if not alone_from or fleet in waiting:
            return
        record[fleet] = alone_from
        if was is None or was == alone_from:
            return
        if detected.get(fleet) or fleet in kept:
            _LOGGER.info(
                "Battery sign: the saved sign was learned on %s, the battery "
                "is now read from %s — learning the sign again (#1205)",
                was, alone_from)
        for s in stores:
            if isinstance(s, dict):
                s.pop(fleet, None)
            else:
                s.discard(fleet)

    def _manual_grid_pair(self):
        """(#1103) The manual import/export pair, minus SEM's own sensors.
        If either half is SEM's own, the pair is no pair: the other half
        alone would read as a meter that only exports (review M1 — the old
        guess Repair's own pair turned Envoy solar into grid export)."""
        raw_i = self._raw_config.get("grid_import_power_entity")
        raw_e = self._raw_config.get("grid_export_power_entity")
        imp, exp = self._not_own_pick(raw_i), self._not_own_pick(raw_e)
        if (raw_i and not imp) or (raw_e and not exp):
            return None, None
        return imp, exp

    def _not_own_pick(self, entity_id):
        """(#1103) A grid pick that is one of SEM's own sensors is no pick.
        ``sensor.sem_grid_power`` is worked out from the grid meter; read as
        the meter, it would read SEM's last answer back for ever. The
        pickers list SEM's sensors too, so this is said once and ignored."""
        if not entity_id or not is_sem_entity(self.hass, entity_id):
            return entity_id
        said = getattr(self, "_own_pick_said", None)
        if said is None:
            said = self._own_pick_said = set()
        if entity_id not in said:
            said.add(entity_id)
            _LOGGER.warning(
                "%s is one of SEM's own sensors, so it cannot be the grid "
                "meter — ignored. Pick the meter's own sensor. (#1103)",
                entity_id)
        return None

    def _lock_source(self) -> Optional[str]:
        """The source a grid lock is saved with and checked against: the
        meter the grid is read from, with or without an Energy Dashboard
        (#1246)."""
        return self._grid_source_key

    @staticmethod
    def _same_grid_source(recorded, current) -> bool:
        """(#1525) Is what was saved about the source read now? A sum of
        meters was saved by its number of meters (``sum:2``) before it was
        saved by their names. Such a record does not say which meters: with
        as many read now it is kept (nothing turns at the update) and the
        counters decide, as for any learned sign."""
        if recorded == current:
            return True
        kind, _, count = str(recorded or "").partition(":")
        now, _, meters = str(current or "").partition(":")
        return (kind == now == "sum" and count.isdigit()
                and int(count) == len(meters.split("+")))

    def _check_restored_grid_lock(self) -> None:
        """(#1103) A restored grid sign lock is about ONE source. If the grid
        is now read from another — the Grid power pick that the reload just
        applied, a pair removed, a new dashboard sensor — the lock says
        nothing about it, and kept, it skipped every detector: a pick in HA
        convention read import as export. Drop it then, once, so the new
        source is judged. Same binding as the one-tap flip (#971)."""
        current = self._lock_source()
        recorded = self._restored_grid_source
        if recorded is _UNSET or current is None:
            # nothing to check, or nothing read yet
            self._grid_lock_follows_its_source(current)
            return
        self._restored_grid_source = _UNSET
        if not self.grid_read_is_pair():
            self._grid_lock_on = current
        if self._same_grid_source(recorded, self._grid_source_key):
            return
        if recorded is None and not self._energy_dashboard_config:
            # (#1246) a store from before the read without a dashboard named
            # its meter: nothing says which one it was, so keep the lock
            # and name the meter from now on
            return
        if self.grid_read_is_pair():
            # A pair (manual, dashboard pair, discovered) has its sign BY
            # DECLARATION: export minus import, and its read path sets the
            # lock itself. Unlocking it would let the brand seed negate a
            # pair (review N1). (#1215) The read never applies a lock to a
            # pair, so the lock is left as it is: it is about the meter it
            # was learned on, and a move back to that meter needs it.
            self._brand_seed_done = True
            # (#1520) …and only to that meter: remember which it was
            self._grid_seen_pair = True
            if (isinstance(recorded, str) and recorded.partition(":")[0]
                    not in self._PAIR_GRID_SOURCES):
                self._grid_lock_on = recorded
            return
        _LOGGER.info(
            "grid sign: the saved lock was learned on %s, the grid is now "
            "read from %s — learning the sign again (#1103)",
            recorded, self._grid_source_key)
        self._forget_grid_lock()

    def _forget_grid_lock(self) -> None:
        """Drop the grid lock so the source read now is judged from the
        start: seed, first guess, solar and counters."""
        self._grid_sign_detected = False
        self._grid_sign_inverted = False
        self._grid_sign_evidence = 0.0
        self._grid_sign_total_mag = 0.0
        self._grid_sign_samples = 0
        self._grid_sign_solar_evidence = 0.0
        self._grid_sign_solar_mag = 0.0
        self._grid_sign_solar_samples = 0
        self._grid_import_baseline = None
        self._grid_export_baseline = None
        self._brand_seed_done = False
        self._grid_guess_done = False
        self._grid_sign_guessed = False
        self._seed_first_miss.pop("grid", None)
        self._seed_first_miss.pop("grid_guess", None)
        self._grid_sign_audit = CounterCorrelationAudit()
        self._grid_audit_repair = None

    def _grid_lock_follows_its_source(self, current: Optional[str]) -> None:
        """(#1520) The same check while SEM runs. The restore check asks
        once per start, so a lock learned on one meter stayed when the grid
        was read from another without a restart (the Energy settings edited,
        a pair that came or went). A pair takes no lock and writes none
        (#1215): the meter the lock was learned on is remembered across it,
        so meter → pair → the same meter keeps the lock."""
        if current is None:
            return
        if self.grid_read_is_pair():
            self._grid_seen_pair = True
            return
        was = getattr(self, "_grid_lock_on", None)
        self._grid_lock_on = current
        if was == current:
            return
        if was is None and not (getattr(self, "_grid_seen_pair", False)
                                and self._grid_sign_detected):
            # the first one-sensor read of this start. Only a "lock" that a
            # pair read left behind (it marks the sign as known, and learned
            # nothing) is dropped: it says nothing about this meter.
            return
        if self._grid_sign_detected or self._grid_sign_inverted:
            _LOGGER.info(
                "grid sign: the lock was learned on %s, the grid is now "
                "read from %s — learning the sign again (#1520)", was, current)
        self._forget_grid_lock()

    def flip_learned_grid_sign(self) -> bool:
        """(#690, arch audit) Flip the learned grid sign for the balance heal.

        Returns the lock it had before, so a heal that does not fix the
        balance can put it back with :meth:`revert_learned_grid_sign`. The
        sign stays the reader's: nothing outside it writes these fields."""
        before = bool(self._grid_sign_detected)
        self._grid_sign_inverted = not self._grid_sign_inverted
        self._grid_sign_detected = True
        return before

    def revert_learned_grid_sign(self, detected_before: bool) -> None:
        """(#690) Undo :meth:`flip_learned_grid_sign`, lock included."""
        self._grid_sign_inverted = not self._grid_sign_inverted
        self._grid_sign_detected = bool(detected_before)

    @property
    def grid_sign_negated(self) -> bool:
        """The learned grid sign: True when the reader negates the meter."""
        return bool(self._grid_sign_inverted)

    def reset_sign_state(self) -> None:
        """Forget all sign-detection locks and re-learn from scratch.

        #476 item 5 escape hatch: with persistence a WRONG lock would
        otherwise survive restarts forever (pre-persistence, a restart
        cleared it). Exposed via the ``reset_sign_detection`` service.
        Re-arms the startup warmup so the re-learn doesn't vote on the
        first ambiguous samples either.
        """
        self._legacy_flip_migrated = False      # (#1375) the signs are gone
        self._grid_sign_inverted = False
        self._grid_sign_detected = False
        self._grid_sign_evidence = 0.0
        self._grid_sign_total_mag = 0.0
        self._grid_sign_samples = 0
        self._grid_sign_seen_import = False
        self._grid_sign_seen_export = False
        self._grid_sign_solar_evidence = 0.0
        self._grid_sign_solar_mag = 0.0
        self._grid_sign_solar_samples = 0
        self._prev_solar_w = None
        self._prev_grid_raw_w = None
        self._prev_batt_w = None
        # Re-arm the brand seed so a known-brand install re-locks its
        # deterministic sign on the next cycle after a reset.
        self._brand_seed_done = False
        self._seed_first_miss.clear()
        self._grid_import_baseline = None
        self._grid_export_baseline = None
        self._battery_sign_inverted.clear()
        self._battery_sign_detected.clear()
        self._battery_lock_on_flipped = False   # (#1194) nothing left to move
        self._battery_locks_to_check = set()   # (#1193) nothing left to check
        self._battery_sign_kept = set()
        self._battery_lock_sensors = {}         # (#1205) learned again
        self._battery_sign_guessed = set()
        self._flips_predate_declared = False    # (#1525) nothing to check
        self._grid_predates_declared = False
        self._declared_held = {}
        self._declared_seen = {}
        self._flips_on_declared = set()
        self._void_flip_start = None
        self._battery_flip_sensor = None
        self._battery_flip_void = False
        self._battery_flips_spent = set()
        self._grid_flip_spent = None
        self._sign_relearned_at = {}            # (#1520) the user's own reset
        self._grid_lock_on = None
        self._grid_guess_done = False
        self._grid_sign_guessed = False
        self._grid_sign_audit = CounterCorrelationAudit()
        self._grid_audit_repair = None
        self._battery_sign_evidence.clear()
        self._battery_sign_total_mag.clear()
        self._battery_sign_samples.clear()
        self._battery_sign_votes.clear()
        self._battery_charge_baseline.clear()
        self._battery_discharge_baseline.clear()
        self._battery_brand_seed_done.clear()
        # #647 — drop the audits too. The user pressing "Reset sign detection"
        # is usually acting ON the contradiction warning; leaving the flag
        # raised would keep the perception fault lit through the re-learn,
        # since the audit can only clear itself once a lock exists again.
        self._battery_sign_audits.clear()
        self._sign_vote_warmup = 12
        _LOGGER.info(
            "Sign-detection state reset — grid and battery signs will be "
            "re-learned from Energy Dashboard counters"
        )

    def _grid_seed_entity(self) -> Optional[str]:
        """The grid sensor whose integration the brand seed asks: the Config
        card pick, else the split-grid import pick, else (#1172) the meter
        SEM found on the grid counter's own device because the Energy
        Dashboard named no power sensor. Like the split pick, that one is
        SEM's choice, not a sign the user declared, and without a seed a P1
        meter's import read as export until the counters had voted."""
        entity_id = self.config.grid_power_sensor
        if not entity_id:
            entity_id = (self._split_grid_discovery or {}).get("import")
        if not entity_id:
            derived = getattr(self._energy_dashboard_config, "derived_power", None)
            if isinstance(derived, dict):
                entity_id = derived.get("grid")
        return entity_id or None

    def _grid_brand_seed(self, entity_id: str) -> tuple[Optional[str], Optional[bool]]:
        """``(platform, needs_negate)`` for ``entity_id``; ``needs_negate`` is
        None when its integration (or, for #1172, its device model) has no
        known sign. The seed and the sign diagnostics share this answer."""
        try:
            # (#912, class 87) the brand is the entity's OWNER, and the entity
            # registry lists only entities that carry a unique_id — a
            # YAML-declared brand sensor got no seed at all, for no better
            # reason than that. _entity_owner reads the same fact from HA's
            # source map when the registry cannot see the entity.
            platform = self._entity_owner(entity_id)[0]
        except Exception as e:  # noqa: BLE001 — belt and braces: _entity_owner
            # contains its own registry/source-map failures and answers None.
            _LOGGER.debug("Grid-sign brand lookup failed for %s: %s", entity_id, e)
            return None, None
        if not isinstance(platform, str) or platform not in PLATFORM_GRID_SIGN_INVERT:
            return (platform if isinstance(platform, str) else None), None
        models = PLATFORM_GRID_SIGN_MODELS.get(platform)
        if models and self._device_model_id(entity_id) not in models:
            return platform, None
        return platform, PLATFORM_GRID_SIGN_INVERT[platform]

    def _device_model_id(self, entity_id: str) -> Optional[str]:
        """(#1172) The model_id of the device that owns ``entity_id``."""
        try:
            entry = er.async_get(self.hass).async_get(entity_id)
            if entry is None or not entry.device_id:
                return None
            device = dr.async_get(self.hass).async_get(entry.device_id)
        except Exception:  # noqa: BLE001 — no device, no model: no seed
            return None
        model_id = device_only_field(device, "model_id")
        return model_id if isinstance(model_id, str) else None

    def _seed_grid_sign_from_platform(self) -> None:
        """Deterministic grid-sign seed from the meter's integration (#461).

        The grid-power sensor's own ``platform`` (HA integration domain)
        tells us the sign convention with certainty for well-tested brands
        — no inference needed. Runs once: if the platform is a known brand
        AND nothing has locked the sign yet (no restored lock, no manual
        override), it seeds + locks the sign immediately, so a fresh
        install of a known brand is correct from the first cycle instead of
        waiting for solar swings or counter deltas.

        Precedence: this seed is still OVERRIDABLE by the solar detector
        (physical ground truth) and the manual flip, so a wrong brand
        mapping self-heals rather than sticking. An unknown platform (e.g.
        a separate P1/CT meter) simply falls through to the statistical
        detectors.
        """
        if self._brand_seed_done or self._grid_sign_detected:
            self._brand_seed_done = True
            return

        entity_id = self._grid_seed_entity()
        if not entity_id:
            return                      # nothing picked yet: ask next cycle
        platform, needs_negate = self._grid_brand_seed(entity_id)
        if platform is None and self._seed_still_asking("grid"):
            return
        # Answered: a known brand (yes), an unknown one or a model the
        # table does not fix (no), or no owner after the grace (gave up).
        self._brand_seed_done = True
        self._seed_first_miss.pop("grid", None)
        if needs_negate is None:
            return

        self._grid_sign_inverted = needs_negate
        self._grid_sign_detected = True
        _LOGGER.info(
            "Grid sign seeded from integration '%s' (%s): %s — "
            "deterministic brand lookup; solar co-movement can still "
            "override if it disagrees",
            platform, entity_id,
            "negating (HA convention)" if self._grid_sign_inverted
            else "no correction (SEM convention)",
        )

    def _seed_battery_sign_from_platform(self, bid: str, power_entity: Optional[str]) -> None:
        """#588: deterministic battery-sign SOFT seed from the battery power
        sensor's integration, mirroring ``_seed_grid_sign_from_platform``.

        Runs once per bid: if the platform is a known brand AND the sign is
        not already locked for this bid, seeds a good STARTING default so a
        fresh install of a known brand is correct from the first cycle instead
        of waiting for counter deltas. Precedence: user_flip > manual > this
        seed > counter-vote.

        SOFT seed (H-2): unlike a hard lock, this sets the sign hint but leaves
        ``detected=False`` so the counter-correlation voter still runs and can
        CONFIRM or OVERRIDE the seed. This is the battery's analogue to the
        grid's solar override: a brand-deviant install (e.g. a Huawei battery
        whose Energy-Dashboard mapping happens to be reversed — the #588
        reporter's case) self-heals from the counters instead of being pinned
        to the wrong brand default and forced to use the manual flip. The
        magnitude-weighted voter (>=3 samples, >=0.75 confidence) guards
        against a bad override. The user flip / reset is still the ultimate
        backstop for a swapped-counter install where the counters themselves
        lie.

        An unknown platform simply falls through to the statistical detector.

        (#1525) Returns True in the one cycle it finds that no brand table
        knows the sensor: the caller may then start from what the Energy
        settings declare.
        """
        if self._battery_brand_seed_done.get(bid) or self._battery_sign_detected.get(bid):
            self._battery_brand_seed_done[bid] = True
            return False

        platform = self._battery_brand(bid, power_entity)
        if (platform is None and power_entity
                and self._owner_platform(power_entity) is None
                and self._seed_still_asking(bid)):
            return False
        self._battery_brand_seed_done[bid] = True
        self._seed_first_miss.pop(bid, None)
        if platform is None:
            return True

        # SOFT default only — do NOT set detected=True, so the counter voter
        # remains free to confirm or override this hint.
        self._battery_sign_inverted[bid] = PLATFORM_BATTERY_SIGN_INVERT[platform]
        _LOGGER.info(
            "Battery sign seeded from integration '%s' (%s, bid=%s): %s — "
            "soft brand default; the counter voter can still confirm/override, "
            "and a user flip / reset is the final backstop",
            platform, power_entity, bid,
            "negating (opposite convention)" if self._battery_sign_inverted[bid]
            else "no correction (SEM convention)",
        )
        return False

    def _owner_platform(self, entity_id: str) -> Optional[str]:
        """The integration that owns ``entity_id``, or None when no platform
        has added it yet (registry and source map both silent)."""
        try:
            platform = self._entity_owner(entity_id)[0]
        except Exception:  # noqa: BLE001 — _entity_owner guards itself
            return None
        return platform if isinstance(platform, str) else None

    def _seed_still_asking(self, key: str) -> bool:
        """(#1300, #925) No owner for the sensor is could-not-ask, not an
        answer: the seed asks again next cycle until SENSOR_DARK_READ_GRACE_S
        has passed since its first miss. True while it keeps asking."""
        now = self._now_monotonic()
        first = self._seed_first_miss.setdefault(key, now)
        if now - first <= SENSOR_DARK_READ_GRACE_S:
            return True
        _LOGGER.debug(
            "%s sign seed: no integration owns the sensor after %d s — "
            "left to the detectors", key, SENSOR_DARK_READ_GRACE_S)
        return False

    def _battery_brand(self, bid: str, power_entity: Optional[str]) -> Optional[str]:
        """(#588) The integration of a battery power sensor when the brand
        table knows it, else None. Also asked by the #1194 lock move."""
        if not power_entity:
            return None
        try:
            # (#912, class 87) same owner lookup as the grid seed above.
            platform = self._entity_owner(power_entity)[0]
        except Exception as e:  # noqa: BLE001 — belt and braces: _entity_owner
            # contains its own registry/source-map failures and answers None.
            _LOGGER.debug("Battery-sign brand lookup failed for %s (%s): %s", bid, power_entity, e)
            return None
        if not isinstance(platform, str) or platform not in PLATFORM_BATTERY_SIGN_INVERT:
            return None
        return platform

    def _accumulate_solar_sign(self, readings: PowerReadings) -> None:
        """Solar-anchored grid-sign detection (#461, authoritative primary).

        Solar production has no sign ambiguity, so the co-movement of the
        RAW grid reading with solar reveals the grid convention directly
        and independently of the (possibly mis-mapped) Energy-Dashboard
        counters:

          * grid rises with solar      → +export meter (SEM) → no negate
          * grid falls as solar rises  → +import meter (HA)  → negate

        Only large solar swings (``_SOLAR_SWING_MIN_W``) vote, so the
        solar-driven component of Δgrid dominates home-load jitter — and
        only cycles in which the meter ANSWERED the swing (#889): a dark
        steering input or a grid delta below ``_SOLAR_GRID_ANSWER_MIN_RATIO``
        of the solar delta is not an observation and casts nothing. Locks
        the sign before the counter path for solar installs, and can
        OVERRIDE a wrong counter-derived lock once it is highly confident
        and sustained — a correctly-signed install computes the same sign
        as its current lock, so agreement means it is never flipped.

        No-op for non-solar installs (no usable ``solar_power``), which
        fall through to the counter-correlation path.
        """
        solar = getattr(readings, "solar_power", None)
        grid_raw = getattr(readings, "grid_power", None)
        if not isinstance(solar, (int, float)) or isinstance(solar, bool):
            return
        if not isinstance(grid_raw, (int, float)) or isinstance(grid_raw, bool):
            return

        # (#889) A dark steering input this cycle reads as 0.0 W (#818), so
        # this cycle is neither a sample nor a baseline: the delta INTO it
        # and the delta OUT of it are both artefacts (a solar dropout looks
        # like a ±4 kW swing; a dark battery looks quiet while it absorbs
        # the swing). Drop the baseline; the next clean cycle re-arms it.
        if any(self._input_dark.values()):
            self._prev_solar_w = None
            self._prev_grid_raw_w = None
            self._prev_batt_w = None
            return

        batt = getattr(readings, "battery_power", None)
        batt_q = (
            abs(float(batt))
            if isinstance(batt, (int, float)) and not isinstance(batt, bool)
            else 0.0  # no battery / unreadable → treat as quiet
        )
        prev_solar = self._prev_solar_w
        prev_grid = self._prev_grid_raw_w
        prev_batt_q = self._prev_batt_w
        self._prev_solar_w = float(solar)
        self._prev_grid_raw_w = float(grid_raw)
        self._prev_batt_w = batt_q
        if prev_solar is None or prev_grid is None:
            return

        d_solar = float(solar) - prev_solar
        d_grid = float(grid_raw) - prev_grid
        if abs(d_solar) < self._SOLAR_SWING_MIN_W:
            return  # swing too small to dominate load jitter
        # Both ends of the delta must be battery-quiet, else the swing was
        # (partly) absorbed by the battery rather than passed to the grid,
        # and Δgrid no longer tracks Δsolar (the battery-install confound).
        if batt_q >= self._SOLAR_BATTERY_QUIET_W or (
            prev_batt_q is not None and prev_batt_q >= self._SOLAR_BATTERY_QUIET_W
        ):
            return
        # (#889) The grid must have ANSWERED the swing. A meter that did not
        # move (a stale polled register) or moved only marginally has shown
        # nothing about its sign; the skewed-poll cycle that carries the
        # answer arrives with Δsolar = 0 and abstains on the swing gate.
        # No vote is the right verdict — the counter voter is not gated on
        # a lock that was never made.
        if abs(d_grid) < self._SOLAR_GRID_ANSWER_MIN_RATIO * abs(d_solar):
            return

        # product > 0 → grid co-moves with solar → SEM (no negate);
        # product < 0 → grid moves against solar → HA (negate).
        detected_negate = (d_grid * d_solar) < 0
        weight = abs(d_solar)
        self._grid_sign_solar_evidence += -weight if detected_negate else weight
        self._grid_sign_solar_mag += weight
        self._grid_sign_solar_samples += 1

        confidence = (
            abs(self._grid_sign_solar_evidence) / self._grid_sign_solar_mag
            if self._grid_sign_solar_mag > 0 else 0.0
        )
        implied_inverted = self._grid_sign_solar_evidence < 0

        if not self._grid_sign_detected:
            if (
                self._grid_sign_solar_samples >= self._SOLAR_SIGN_MIN_SAMPLES
                and confidence >= self._SOLAR_SIGN_MIN_CONFIDENCE
            ):
                self._grid_sign_inverted = implied_inverted
                self._grid_sign_detected = True
                _LOGGER.info(
                    "Grid sign locked from SOLAR co-movement: %s "
                    "(confidence=%.2f, samples=%d, evidence=%.0f) — "
                    "counter-independent, immune to mis-mapped Energy "
                    "Dashboard counters",
                    "negating (HA convention)" if implied_inverted
                    else "no correction (SEM convention)",
                    confidence, self._grid_sign_solar_samples,
                    self._grid_sign_solar_evidence,
                )
        elif (
            implied_inverted != self._grid_sign_inverted
            and self._grid_sign_solar_samples >= self._SOLAR_OVERRIDE_MIN_SAMPLES
            and confidence >= self._SOLAR_OVERRIDE_MIN_CONFIDENCE
        ):
            # Hard-gated self-heal: a sustained, high-confidence solar
            # verdict that DISAGREES with the current lock flips it. Only
            # ever triggers on a wrongly-signed install (a correct one
            # agrees), so it cannot disturb a working install (#461).
            _LOGGER.warning(
                "Grid sign OVERRIDDEN by solar co-movement: %s -> %s "
                "(confidence=%.2f, samples=%d) — the prior lock disagreed "
                "with the unambiguous solar signal, auto-healing",
                "negating" if self._grid_sign_inverted else "no correction",
                "negating" if implied_inverted else "no correction",
                confidence, self._grid_sign_solar_samples,
            )
            self._grid_sign_inverted = implied_inverted

    #: Grid sources a one-tap flip from before #971 (no source saved) applies
    #: to: the auto-found ones. A declared pair (manual or the Energy
    #: Dashboard's from/to) never takes such a flip. Not the sources a lock
    #: applies to: no lock applies to a found pair either (#1215).
    _AUTO_GRID_SOURCES = ("combined", "sum", "discovered")

    #: (#1215) Grid sources read as a pair: export minus import, both sides
    #: positive, so the pair sets the sign. No learned lock applies to them.
    #: The other sources (combined, sum) take the lock.
    _PAIR_GRID_SOURCES = ("manual", "ed_pair", "discovered")

    def grid_read_is_pair(self) -> bool:
        """(#1215) Is the grid read from a pair? Then there is no sign to
        learn or flip: the read never applies the lock, whoever wrote it
        (the balance self-heal, a saved store, the solar override, the brand
        seed before a found pair is proven), and the self-heal stands down.
        The lock itself is left as it is: it is about the source it was
        learned on, and a home that goes back to that source needs it. The
        user's own flip and ``grid_sign_invert`` still apply."""
        kind = (self._grid_source_key or "").split(":", 1)[0]
        return kind in self._PAIR_GRID_SOURCES

    def grid_sign_fixed(self) -> Optional[bool]:
        """(#1294) ``needs_negate`` when the grid is read from one meter whose
        model fixes its sign (``PLATFORM_GRID_SIGN_MODELS``: a HomeWizard P1
        reads the utility meter, + while importing), else None.

        Such a sign is known, not learned. The read applies it over any lock,
        and the balance self-heal stands down, as on a pair (#1215): a heal
        that blamed this meter for a fault elsewhere saved import as export.
        The user's flip and ``grid_sign_invert`` still apply (a user choice).
        """
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        if kind != "combined" or not entity_id:
            return None
        platform, negate = self._grid_brand_seed(entity_id)
        if negate is None or platform not in PLATFORM_GRID_SIGN_MODELS:
            return None
        return negate

    def grid_sign_declared(self) -> Optional[bool]:
        """(#1525) ``needs_negate`` when the grid is read from one sensor
        whose direction the user set in Home Assistant's Energy settings
        ("Inverted": + while exporting, which is SEM's direction), else None.

        Such a direction is the user's choice, not something to learn: the
        read applies it over any lock, no detector runs and the balance
        self-heal stands down. "Standard" is the dialog's default, so it is
        only where learning starts. A pair is covered by
        ``grid_read_is_pair``; a sum of meters keeps one learned sign. The
        user's flip and ``grid_sign_invert`` still apply (their choice too).
        """
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        if kind != "combined" or not entity_id:
            return None
        return self._declared_or_held(
            f"grid:{self._grid_source_key}", grid_declared_kind(
                getattr(self, "_energy_dashboard_config", None), entity_id))

    def _guess_grid_sign_from_declaration(self) -> None:
        """(#1525) The first guess of a grid sensor declared "Standard".

        Home Assistant's own direction is + while taking from the grid, so
        SEM negates. Only where nothing better is known: no lock, no brand
        table entry for the sensor read, and once. It locks nothing: solar
        and the counters confirm or change it as before."""
        if getattr(self, "_grid_guess_done", False):
            return
        if self._grid_sign_detected:
            self._grid_guess_done = True
            return
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        ed = getattr(self, "_energy_dashboard_config", None)
        if (kind != "combined" or not entity_id
                or grid_declared_kind(ed, entity_id) != DECLARED_STANDARD):
            self._grid_guess_done = True
            return
        if not all(getattr(ed, f"grid_{side}_energy_list", None)
                   or getattr(ed, f"grid_{side}_energy", None)
                   for side in ("import", "export")):
            # no two counters: nothing could correct a wrong guess soon, so
            # the meter keeps reading as it does today
            self._grid_guess_done = True
            return
        if self._flip_bound_here():
            # the user turned what this meter read with no guess
            self._grid_guess_done = True
            return
        platform, negate = self._grid_brand_seed(entity_id)
        if platform is None and self._seed_still_asking("grid_guess"):
            return              # the sensor's integration is not up yet
        self._grid_guess_done = True
        self._seed_first_miss.pop("grid_guess", None)
        if negate is not None or self._grid_sign_inverted:
            return              # a known brand, or a sign kept from before
        self._grid_sign_inverted = True
        self._grid_sign_guessed = True
        _LOGGER.info(
            "Grid sign: the Energy settings say %s is Standard (+ while "
            "taking from the grid), so SEM starts from that; solar and the "
            "kWh counters confirm or change it (#1525)", entity_id)

    def user_flip_applies(self) -> bool:
        """(#971) Does the persisted one-tap flip apply to THIS cycle's source?

        A flip recorded with a source key applies only while the grid is read
        from that same source. A flip from before the key existed (no source
        recorded) applies to the auto-derived sources it was designed for, and
        never to a declared pair — that is the case found live on .175. When a
        flip is present but does not apply, it is said once in the log and
        always in the diagnostics (``user_flip_applies``).

        (#1192) A flip tapped while SEM read no grid meter is bound to
        ``NO_GRID_SOURCE`` and applies to no meter. Builds since #971 saved
        such a tap with a None source, which read as a flip from before the
        binding and flipped the next meter SEM found; a None that is SAVED is
        that tap, only a missing key is a flip from before.

        (#1294) …and not one tapped against an old lock on a meter whose
        model now sets the sign (``_flip_on_an_old_lock``).
        """
        applies = self._flip_bound_here()
        if applies and not self.grid_sign_decision().flip:
            if not self._stale_flip_said:
                self._stale_flip_said = True
                _LOGGER.warning(
                    "grid sign: the one-tap user flip on %s was tapped against a "
                    "learned lock; the meter's model or the Energy settings now "
                    "set the sign, so the flip would turn it around — not "
                    "applying it (#1294, #1525). Tap "
                    "'Fix grid sign' again if the grid still reads the wrong way.",
                    self._grid_source_key)
            return False
        return applies

    def _flip_bound_here(self) -> bool:
        """(#971/#1192) Is the saved flip bound to the source read now?"""
        if not bool(self._raw_config.get("grid_sign_user_flip", False)):
            return False
        recorded = self._user_flip_source()
        current = self._grid_source_key
        if recorded is None:
            # (#1192) …on the dashboard read only: the read without one named
            # no source, so it has not applied such a flip since #971, and a
            # flip off for weeks must not come back on its own.
            kind = (current or "").split(":", 1)[0]
            applies = (bool(self._energy_dashboard_config)
                       and kind in self._AUTO_GRID_SOURCES)
        else:
            applies = (current is not None
                       and self._same_grid_source(recorded, current))
        if not applies and current is not None and not self._flip_ignored_logged:
            self._flip_ignored_logged = True
            _LOGGER.warning(
                "grid sign: the one-tap user flip is bound to %s and the grid is "
                "now read from %s — not applying it (#971). Tap 'Fix grid sign' "
                "again on the new source if it is inverted, or reset_sign_detection.",
                ("no grid sensor" if recorded == NO_GRID_SOURCE
                 else recorded or "an auto-detected source"),
                current,
            )
        return applies

    def _flip_on_an_old_lock(self) -> bool:
        """(#1294) A saved flip on a meter whose model sets the sign, tapped
        before the read kept that sign (no ``grid_sign_user_flip_on_fixed``).
        It undid a learned lock that read the meter the wrong way; the read
        has no such lock now, so the flip would turn a right sign around.
        Not with ``grid_sign_invert``: that read takes no lock, and a flip on
        it was the user's own choice."""
        if (self._raw_config.get("grid_sign_invert", False)
                or self._raw_config.get("grid_sign_user_flip_on_fixed")):
            return False
        # (#1525) …or on a sensor whose direction the Energy settings now
        # set, when the flip only undid a learned sign that disagreed with it
        return (self.grid_sign_fixed() is not None
                or (self.grid_sign_declared() is not None
                    and getattr(self, "_grid_flip_spent", None)
                    == self._grid_source_key))

    def _follow_grid_declaration(self) -> None:
        """(#1525) The grid's twin of what ``_settle_flips_on_declared``
        does first: a changed declaration wins at once over a learned sign,
        and on the first read after the update a learned sign that
        contradicts a final declaration stays in use, held."""
        kind, _, entity_id = (self._grid_source_key or "").partition(":")
        if self.grid_read_is_pair():
            self._grid_predates_declared = False    # no learned sign to keep
            return
        if kind != "combined" or not entity_id:
            return
        key = f"grid:{self._grid_source_key}"
        for other in [k for k in self._declared_held
                      if k.startswith("grid:") and k != key]:
            del self._declared_held[other]      # another meter's
        declared = grid_declared_kind(self._energy_dashboard_config, entity_id)
        if self._declaration_changed(key, declared) and (
                bool(self._grid_sign_inverted) != declared_sign(declared)[0]):
            self._forget_grid_lock()
            self._sign_relearned_at.pop("grid", None)
            _LOGGER.info(
                "Grid sign: the direction of %s was changed in the Energy "
                "settings; the sign SEM had learned is dropped (#1525)", entity_id)
        if self._energy_dashboard_config is None:
            return
        if not self._grid_predates_declared:
            fixed = self.grid_sign_declared()
            if (fixed is not None and self._grid_sign_detected
                    and bool(self._grid_sign_inverted) != fixed):
                self._forget_grid_lock()        # overruled, as a battery's
            return
        self._grid_predates_declared = False
        fixed = self.grid_sign_declared()
        if (fixed is not None and self._grid_sign_detected
                and bool(self._grid_sign_inverted) != fixed
                and not self._flip_bound_here()):
            self._declared_held[key] = False

    def _settle_grid_flip_on_declared(self) -> None:
        """(#1525) The grid's twin of ``_settle_flips_on_declared``. A flip
        tapped before the declared direction was applied turned what SEM had
        learned. Where that learned sign disagreed with the declaration, the
        flip made the reading the declared one: applied on top of the
        declaration it would turn a right direction over, so it is spent.
        A flip tapped since carries ``grid_sign_user_flip_on_fixed``."""
        declared = self.grid_sign_declared()
        if (declared is None or not self._flip_bound_here()
                or self._raw_config.get("grid_sign_invert", False)
                or self._raw_config.get("grid_sign_user_flip_on_fixed")
                or self._grid_flip_spent == self._grid_source_key):
            return
        if bool(self._grid_sign_inverted) == declared:
            return                  # the flip turns the declared direction
        self._grid_flip_spent = self._grid_source_key

    def user_flip_on_for_tap(self) -> bool:
        """(#1192) Is the saved flip on for what a tap now would flip? Yes
        when it applies to this meter, or when it is bound to just what a tap
        now would bind (a tap with no meter, tapped again with no meter), so
        a second tap turns it off. A flip about another meter is off here:
        the tap flips this meter, as the log line asks."""
        if not bool(self._raw_config.get("grid_sign_user_flip", False)):
            return False
        if self._flip_bound_here() and self._flip_on_an_old_lock():
            # (#1294) off as read, so the tap turns it on, against this sign
            return False
        return (self.user_flip_applies()
                or self._same_grid_source(
                    self._user_flip_source(), self._tap_source()))

    def _tap_source(self) -> str:
        """(#1192) The source a tap now is bound to."""
        return self._grid_read_source or NO_GRID_SOURCE

    def _user_flip_source(self) -> Optional[str]:
        """(#1192) The source the saved flip is bound to: a source key,
        ``NO_GRID_SOURCE``, or None for a flip from before the binding
        (#971), whose store has no source key at all."""
        if "grid_sign_user_flip_source" not in self._raw_config:
            return None
        return self._raw_config.get("grid_sign_user_flip_source") or NO_GRID_SOURCE

    def user_flip_options(self, options: dict, new_flip: bool) -> dict:
        """(#971) The options dict the flip service persists: the flip, and —
        when turning it ON — the grid source it was tapped against (#1192:
        ``NO_GRID_SOURCE`` when SEM read none). Turning it off drops the
        binding. The ONE production caller is the service."""
        out = {**(options or {}), "grid_sign_user_flip": bool(new_flip)}
        out["grid_sign_user_flip_source"] = self._tap_source() if new_flip else None
        # (#1294) tapped against a sign the meter's model sets: the read
        # applies this flip (one tapped against a learned lock it does not)
        # (#1525) the same for a direction the Energy settings set
        if new_flip and (self.grid_sign_fixed() is not None
                         or self.grid_sign_declared() is not None):
            out["grid_sign_user_flip_on_fixed"] = True
        else:
            out.pop("grid_sign_user_flip_on_fixed", None)
        return out

    def _detect_grid_sign(self, readings: PowerReadings) -> bool:
        """Detect if grid power needs negation using Energy Dashboard counters.

        Compares the power sensor's sign against which energy counter
        (import or export) is increasing. This is reliable because the
        Energy Dashboard's flow_from/flow_to are always correct.

        Returns True if grid_power should be negated.
        """
        # (#1215) A pair has its sign by setup: nothing to detect, and a lock
        # is never applied to it. Kept here, at the read, because several
        # paths write the lock; the restore check alone (#1103) let the
        # balance self-heal negate a pair and save it. The lock is not
        # written (review): it is about another source.
        if self.grid_read_is_pair():
            if self._grid_sign_inverted and not self._pair_lock_said:
                self._pair_lock_said = True
                _LOGGER.info(
                    "grid sign: %s is a pair (export minus import) — the "
                    "learned negation does not apply to it (#1215)",
                    self._grid_source_key)
            return self._lock_base_negate()

        # (#1294) A meter whose model fixes its sign (a P1 meter) takes it on
        # every read. The seed below ran only while nothing was locked, so a
        # saved lock that read its import as export kept it out for good. The
        # lock is this meter's, so it is set to the meter's sign.
        fixed = self.grid_sign_fixed()
        if fixed is not None:
            if not self._fixed_sign_said:
                self._fixed_sign_said = True
                replaced = (self._grid_sign_detected
                            and self._grid_sign_inverted != fixed)
                (_LOGGER.warning if replaced else _LOGGER.info)(
                    "grid sign: %s is a meter whose model sets the sign: %s%s "
                    "(#1294)",
                    self._grid_source_key,
                    "negating (HA convention)" if fixed
                    else "no correction (SEM convention)",
                    " — the saved lock said the opposite and is replaced"
                    if replaced else "",
                )
            self._grid_sign_inverted = fixed
            self._grid_sign_detected = True
            return self._lock_base_negate()

        # (#1525) A direction the user set in the Energy settings: applied
        # by ``grid_sign_decision``, and nothing below learns, seeds or
        # turns against it. The lock is left as it is, as on a pair.
        if self.grid_sign_declared() is not None:
            self._settle_grid_flip_on_declared()
            return self._lock_base_negate()

        # Deterministic brand seed first (#461): a known meter integration
        # locks the sign immediately. Solar can still override it below.
        self._seed_grid_sign_from_platform()
        # (#1525) …then what the Energy settings say, as a first guess
        self._guess_grid_sign_from_declaration()

        # (#1520) The user turned this meter by hand. The tap was set
        # against what SEM read then, so nothing learns while it applies: a
        # lock made under it would turn the reading over again.
        if self._flip_bound_here() and not self._flip_on_an_old_lock():
            return self._lock_base_negate()

        # Solar-anchored detection runs next and independently of the
        # Energy-Dashboard counters (#461). It is authoritative for solar
        # installs — it can set/override the lock here, and the counter
        # path below is gated on ``not self._grid_sign_detected``.
        self._accumulate_solar_sign(readings)

        ed = self._energy_dashboard_config
        if not ed:
            # No Energy Dashboard → trust the sensor. #476 item 5: a
            # restored/locked sign still applies (constructor default
            # False keeps the no-lock behaviour unchanged).
            return self._lock_base_negate()

        # Sum across the counter LISTS when present (#485 H4): Dutch
        # dual-tariff DSMR meters split each direction into tarief 1 +
        # tarief 2 counters that move in different hours. Reading only
        # the first counter left the auto sign vote blind whenever the
        # untracked tariff was the active one — the beta.8 fix gave
        # only the manual-audit path this treatment.
        import_list = getattr(ed, "grid_import_energy_list", None)
        export_list = getattr(ed, "grid_export_energy_list", None)
        import_entities = (
            list(import_list) if isinstance(import_list, (list, tuple)) and import_list
            else ([ed.grid_import_energy] if ed.grid_import_energy else [])
        )
        export_entities = (
            list(export_list) if isinstance(export_list, (list, tuple)) and export_list
            else ([ed.grid_export_energy] if ed.grid_export_energy else [])
        )

        if not import_entities or not export_entities:
            # #476 item 5: a restored/locked sign must survive the
            # counters disappearing (e.g. Energy Dashboard reconfigured
            # after the lock was learned). Constructor default is False,
            # so the no-lock behaviour is unchanged.
            return self._lock_base_negate()

        # Startup warm-up (#487 follow-up): no votes while HA's
        # recorder is still replaying counter states — keep baselines
        # fresh but cast nothing.
        if self._sign_vote_warmup > 0:
            iv = self._sum_counter_states(import_entities)
            ev = self._sum_counter_states(export_entities)
            if iv is not None and ev is not None:
                self._grid_import_baseline = iv
                self._grid_export_baseline = ev
            return self._lock_base_negate()

        # Need meaningful power to detect (ignore noise)
        power = readings.grid_power
        if abs(power) < 100:
            return self._lock_base_negate()  # Keep last known state

        import_val = self._sum_counter_states(import_entities)
        export_val = self._sum_counter_states(export_entities)
        if import_val is None or export_val is None:
            return self._lock_base_negate()

        # First call: store baselines, don't correct yet
        if self._grid_import_baseline is None:
            self._grid_import_baseline = import_val
            self._grid_export_baseline = export_val
            # #476 item 5: honour a restored lock even on the very
            # first baseline call (counters can sit unknown for the
            # whole warmup). Default False = pre-#476 behaviour.
            return self._lock_base_negate()

        deltas = self._counter_deltas(
            self._grid_import_baseline, self._grid_export_baseline,
            import_val, export_val,
        )

        # Update baselines for next cycle
        self._grid_import_baseline = import_val
        self._grid_export_baseline = export_val

        if deltas is None:
            # Counter reset (#476) — re-baselined above, sit this cycle out.
            _LOGGER.debug(
                "Grid energy counter reset detected — re-baselined, "
                "skipping sign vote",
            )
            return self._lock_base_negate()
        import_delta, export_delta = deltas

        # Determine convention from correlation:
        # power > 0 + import growing → HA convention (+ = import) → negate
        # power > 0 + export growing → SEM convention (+ = export) → no negate
        # power < 0 + import growing → SEM convention (- = import) → no negate
        # power < 0 + export growing → HA convention (- = export) → negate
        detected = None
        if import_delta > 0.001 and export_delta < 0.001:
            # Import counter increasing
            detected = power > 0  # If power positive during import → negate
        elif export_delta > 0.001 and import_delta < 0.001:
            # Export counter increasing
            detected = power < 0  # If power negative during export → negate

        if detected is None:
            return self._lock_base_negate()

        # Accumulate magnitude-weighted sign-of-correlation evidence
        # (#461). Each clear single-direction cycle adds |power| toward
        # SEM (+) or HA (−). Lock only when enough directional cycles have
        # contributed AND the dominant direction holds a strong majority of
        # ALL accumulated magnitude (confidence) — so a mixed/transient
        # burst that the old 3-consecutive vote could lock through now
        # stays diluted and never locks.
        if not self._grid_sign_detected:
            weight = abs(power)
            self._grid_sign_evidence += -weight if detected else weight
            self._grid_sign_total_mag += weight
            self._grid_sign_samples += 1
            if import_delta > 0.001:
                self._grid_sign_seen_import = True
            if export_delta > 0.001:
                self._grid_sign_seen_export = True

            confidence = (
                abs(self._grid_sign_evidence) / self._grid_sign_total_mag
                if self._grid_sign_total_mag > 0 else 0.0
            )
            if (
                self._grid_sign_samples >= self._GRID_SIGN_MIN_SAMPLES
                and confidence >= self._GRID_SIGN_MIN_CONFIDENCE
            ):
                self._grid_sign_inverted = self._grid_sign_evidence < 0
                self._grid_sign_detected = True
                # Name the evidence (#487 follow-up): a wrong lock is
                # otherwise undiagnosable after the fact — the 2026-06-11
                # PROD flip left only 'diag_grid_sign: negated' with no
                # trail of WHICH counters voted.
                _LOGGER.info(
                    "Grid sign detected from Energy Dashboard counters: %s "
                    "(confidence=%.2f, evidence=%.0f, total_mag=%.0f, "
                    "samples=%d, seen_import=%s, seen_export=%s, "
                    "last power=%.0fW, import_delta=%.3f, export_delta=%.3f, "
                    "import_counters=%s, export_counters=%s)",
                    "negating (HA convention)" if self._grid_sign_inverted
                    else "no correction (SEM convention)",
                    confidence, self._grid_sign_evidence,
                    self._grid_sign_total_mag, self._grid_sign_samples,
                    self._grid_sign_seen_import, self._grid_sign_seen_export,
                    power, import_delta, export_delta,
                    import_entities, export_entities,
                )

        return self._lock_base_negate()

    def _detect_battery_sign(self, readings: PowerReadings) -> bool:
        """Detect if battery power needs negation using Energy Dashboard counters.

        Compares the power sensor's sign against which energy counter
        (charge or discharge) is increasing. SEM convention: positive = charge,
        negative = discharge.

        This enables automatic support for inverters with opposite battery
        sign conventions (Enphase, GoodWe, Tesla Powerwall, Sunsynk/DEYE).

        Returns True if battery_power should be negated.
        """
        # (#1215) One battery read as a two-sensor pair: charge minus
        # discharge, its sign set by the pair, as for each pair of a fleet
        # (#553) and the grid's pairs. A lock (a saved one, the brand seed on
        # its counter's integration) is never applied to it, nor written: a
        # saved lock is about the one-sensor battery it was learned on.
        if self._battery_read_is_pair:
            if (self._battery_sign_inverted.get(self._FLEET_BID)
                    and not self._battery_pair_lock_said):
                self._battery_pair_lock_said = True
                _LOGGER.info(
                    "battery sign: the battery is a two-sensor pair (charge "
                    "minus discharge) — the learned negation does not apply "
                    "to it (#1215)")
            return False
        ed = self._energy_dashboard_config
        if not ed:
            # #476 item 5: honour a restored fleet lock when the Energy
            # Dashboard disappears after the lock was learned — mirrors
            # the grid-path fix. Default False = pre-#476 behaviour.
            # (#1520) …but not one learned on another sensor than the pick
            # read here. It is left saved, for the sensor it is about.
            learned_on = (getattr(self, "_battery_lock_sensors", None)
                          or {}).get(self._FLEET_BID)
            pick = getattr(self.config, "battery_power_sensor", None)
            if learned_on and pick and learned_on != pick:
                return False
            return self._battery_sign_inverted.get(self._FLEET_BID, False)

        # (#1525) A direction the user set in the Energy settings for the
        # sensor read is applied as it is: no seed, no lock and no vote
        # stands against it. The saved lock is left alone, as on a pair.
        alone_from = getattr(self, "_battery_alone_from", None)
        declared = self.battery_sign_declared(alone_from)
        if declared is not None:
            return declared

        charge_entity, discharge_entity = (
            self._one_battery_own_counters(ed)
            or (ed.battery_charge_energy, ed.battery_discharge_energy))
        return self._detect_battery_sign_for(
            self._FLEET_BID,
            readings.battery_power,
            charge_entity,
            discharge_entity,
            # (#1520) the brand of the sensor that is read: a pick's own
            # integration, not that of the sensor the dashboard lists
            power_entity=alone_from or getattr(ed, "battery_power", None),
            declared=battery_declared_kind(ed, alone_from),
            flipped=self._battery_flip_on(len(battery_units(ed)), ed),
        )

    def _one_battery_own_counters(
        self, ed,
    ) -> Optional[Tuple[Optional[str], Optional[str]]]:
        """(#1193) The counters of the one battery the fleet read comes from.

        The fleet value is SEM's battery power pick, else the one battery's
        sensor, so it is judged by that battery's own counters. The first
        counters in the dashboard can be those of a battery with no power
        sensor. ``None`` when the fleet value is no battery the dashboard
        knows: a pick it does not list, no battery sensor, or several.
        """
        units = battery_units(ed)
        if len(units) > 1:
            return None          # the fleet value is the sum of the batteries
        pick = getattr(self.config, "battery_power_sensor", None)
        if pick:
            # Setup saves the dashboard's own sensor as this pick, so a pick
            # the dashboard knows is that battery (#1193 review).
            return unit_energy_counters(ed, pick)
        return unit_energy_counters(ed, units[0]) if units else None

    def _detect_battery_sign_for(
        self,
        bid: str,
        power: float,
        charge_entity: Optional[str],
        discharge_entity: Optional[str],
        power_entity: Optional[str] = None,
        declared: str = DECLARED_NONE,
        flipped: bool = False,
    ) -> bool:
        """Run the sign-autodetect correlation against one (battery_id,
        power, charge_counter, discharge_counter) tuple.

        Used both by the legacy fleet path (``bid = _FLEET_BID``) and by
        the per-battery loop introduced in #404. Each ``bid`` gets its
        own voting accumulator + baselines, so dual-brand multi-battery
        installs end up with each battery independently corrected.

        #588 — voter upgraded to magnitude-weighted accumulator (mirrors
        the grid path from #461): old ±1 consecutive-run voter could lock
        the wrong sign on any 3-in-a-row run (jitter / come-up burst).
        New accumulator locks only when ALL of:
          * samples >= BATTERY_SIGN_MIN_SAMPLES (3)
          * confidence (|evidence| / total_mag) >= BATTERY_SIGN_MIN_CONFIDENCE (0.75)

        (#1525) ``declared`` is what the Energy settings say about this
        sensor. Only "Standard" gets here (the others are final and never
        reach the vote): it is the first guess of a sensor no brand table
        knows, and the counters confirm or change it as before.

        (#1520) ``flipped``: the user turned this battery by hand ("Fix
        battery sign"). The tap was set against what SEM read then, so the
        vote is held while it is on: a lock learned under it would turn the
        reading over again. The brand default is the same after every start,
        so it still applies, and so does a first guess the tap was set
        against (saved as ``battery_guessed``).

        Returns True if ``power`` should be negated for this ``bid``.
        """
        # ``setdefault`` keeps the existing per-bid state stable across
        # cycles while letting new bids appear lazily (e.g., a second
        # battery added mid-session).
        self._battery_sign_inverted.setdefault(bid, False)
        self._battery_sign_detected.setdefault(bid, False)
        self._battery_sign_evidence.setdefault(bid, 0.0)
        self._battery_sign_total_mag.setdefault(bid, 0.0)
        self._battery_sign_samples.setdefault(bid, 0)
        self._battery_charge_baseline.setdefault(bid, None)
        self._battery_discharge_baseline.setdefault(bid, None)

        if not charge_entity or not discharge_entity:
            return self._battery_sign_inverted[bid]

        # #588 H2/B-1 — brand seed: attempt once per bid before the
        # statistical inference; seeds the pre-lock default for known brands.
        # Prefer the battery POWER sensor for the platform lookup (mirrors the
        # grid seed's use of ``grid_power_sensor``): its integration is always
        # the inverter brand, whereas the Energy-Dashboard charge/discharge
        # counters are frequently helper-derived (utility_meter / Riemann sum)
        # and would resolve to the wrong platform. Fall back to the charge
        # counter only when no power entity is known.
        no_brand = self._seed_battery_sign_from_platform(
            bid, power_entity or charge_entity)
        # Not under a flip the user set while SEM started from no guess (a
        # store from before #1525): the guess would turn their reading over.
        if (no_brand and declared == DECLARED_STANDARD
                and (not flipped or bid in self._battery_sign_guessed)):
            # (#1525) Home Assistant's own direction is + while discharging:
            # negate. A guess, not a lock: the vote below still decides.
            self._battery_sign_inverted[bid] = True
            self._battery_sign_guessed.add(bid)
            _LOGGER.info(
                "Battery sign for '%s' (%s): the Energy settings say "
                "Standard (+ while discharging), so SEM starts from that; "
                "the kWh counters confirm or change it (#1525)",
                bid, power_entity)
        if flipped:
            return self._battery_sign_inverted[bid]

        # Startup warm-up (#487 follow-up / #588 H1) — same restart-window
        # protection as the grid voter; also REFRESH the baselines here so
        # the first post-warmup delta is fresh (mirror grid warmup ~line 921).
        if self._sign_vote_warmup > 0:
            charge_state = self.hass.states.get(charge_entity)
            discharge_state = self.hass.states.get(discharge_entity)
            if charge_state and charge_state.state not in ("unknown", "unavailable"):
                try:
                    self._battery_charge_baseline[bid] = finite_float(charge_state.state)
                except (ValueError, TypeError):
                    pass
            if discharge_state and discharge_state.state not in ("unknown", "unavailable"):
                try:
                    self._battery_discharge_baseline[bid] = finite_float(discharge_state.state)
                except (ValueError, TypeError):
                    pass
            return self._battery_sign_inverted[bid]

        # Need meaningful power to detect (ignore noise)
        if abs(power) < 100:
            return self._battery_sign_inverted[bid]  # Keep last known state

        # Read energy counter values
        charge_state = self.hass.states.get(charge_entity)
        discharge_state = self.hass.states.get(discharge_entity)

        if not charge_state or charge_state.state in ("unknown", "unavailable"):
            return self._battery_sign_inverted[bid]
        if not discharge_state or discharge_state.state in ("unknown", "unavailable"):
            return self._battery_sign_inverted[bid]

        try:
            charge_val = finite_float(charge_state.state)
            discharge_val = finite_float(discharge_state.state)
        except (ValueError, TypeError):
            return self._battery_sign_inverted[bid]

        # First call: store baselines, don't correct yet.
        # #476 item 5: honour a restored lock even here (counters can
        # sit unknown for the whole warmup). Default False unchanged.
        if self._battery_charge_baseline[bid] is None:
            self._battery_charge_baseline[bid] = charge_val
            self._battery_discharge_baseline[bid] = discharge_val
            return self._battery_sign_inverted[bid]

        deltas = self._counter_deltas(
            self._battery_charge_baseline[bid],
            self._battery_discharge_baseline[bid],
            charge_val, discharge_val,
        )

        # Update baselines for next cycle
        self._battery_charge_baseline[bid] = charge_val
        self._battery_discharge_baseline[bid] = discharge_val

        if deltas is None:
            # Counter reset (#476) — re-baselined above, sit this cycle out.
            _LOGGER.debug(
                "Battery '%s' energy counter reset detected — re-baselined, "
                "skipping sign vote",
                bid,
            )
            return self._battery_sign_inverted[bid]
        charge_delta, discharge_delta = deltas

        # Determine convention from correlation:
        # power > 0 + charge growing → SEM convention (+ = charge) → no negate
        # power > 0 + discharge growing → opposite convention (+ = discharge) → negate
        # power < 0 + charge growing → opposite convention (- = charge) → negate
        # power < 0 + discharge growing → SEM convention (- = discharge) → no negate
        detected = None
        if charge_delta > 0.001 and discharge_delta < 0.001:
            # Charge counter increasing
            detected = power < 0  # If power negative during charge → negate
        elif discharge_delta > 0.001 and charge_delta < 0.001:
            # Discharge counter increasing
            detected = power > 0  # If power positive during discharge → negate

        if detected is None:
            return self._battery_sign_inverted[bid]

        # #588 B2 — magnitude-weighted accumulator (mirrors grid path from #461).
        # Each clear single-direction cycle adds |power| toward SEM (+) or
        # opposite (−). Lock only when enough directional cycles have contributed
        # AND the dominant direction holds a strong majority of ALL accumulated
        # magnitude — so a mixed/transient burst that the old 3-consecutive vote
        # could lock through now stays diluted and never locks.
        if not self._battery_sign_detected[bid]:
            # Sign encoding (M-3): evidence accumulates NEGATIVE when the cycle
            # says "needs negate" (detected=True) and POSITIVE for SEM
            # convention. So a net-negative evidence → lock inverted=True below.
            weight = abs(power)
            self._battery_sign_evidence[bid] += -weight if detected else weight
            self._battery_sign_total_mag[bid] += weight
            self._battery_sign_samples[bid] += 1

            confidence = (
                abs(self._battery_sign_evidence[bid]) / self._battery_sign_total_mag[bid]
                if self._battery_sign_total_mag[bid] > 0 else 0.0
            )
            if (
                self._battery_sign_samples[bid] >= self._BATTERY_SIGN_MIN_SAMPLES
                and confidence >= self._BATTERY_SIGN_MIN_CONFIDENCE
            ):
                self._battery_sign_inverted[bid] = self._battery_sign_evidence[bid] < 0
                self._battery_sign_detected[bid] = True
                self._battery_sign_guessed.discard(bid)
                # #N1 — include counter entity IDs in the lock log so a wrong
                # lock is diagnosable from the log alone (mirrors grid lock log).
                _LOGGER.info(
                    "Battery sign detected for '%s' from Energy Dashboard counters: %s "
                    "(confidence=%.2f, evidence=%.0f, total_mag=%.0f, samples=%d, "
                    "power=%.0fW, charge_delta=%.3f, discharge_delta=%.3f, "
                    "charge_counter=%s, discharge_counter=%s)",
                    bid,
                    "negating (opposite convention)"
                    if self._battery_sign_inverted[bid]
                    else "no correction (SEM convention)",
                    confidence,
                    self._battery_sign_evidence[bid],
                    self._battery_sign_total_mag[bid],
                    self._battery_sign_samples[bid],
                    power, charge_delta, discharge_delta,
                    charge_entity, discharge_entity,
                )

        return self._battery_sign_inverted[bid]

    def _accrue_solar_downtime(self, now_mono: float) -> None:
        """(#1022) Add the time since the last cycle to today's solar
        downtime when that cycle's solar reads were ALL dark. The day is
        the coordinator's clock: it calls ``reset_solar_downtime`` when its
        date rolls. Tolerates a reader built without ``__init__``."""
        last = getattr(self, "_last_cycle_mono", None)
        self._last_cycle_mono = now_mono
        self._solar_dark_s_today = getattr(self, "_solar_dark_s_today", 0.0)
        if last is not None and getattr(self, "_last_solar_dark", False):
            self._solar_dark_s_today = (
                getattr(self, "_solar_dark_s_today", 0.0) + max(0.0, now_mono - last))

    def reset_solar_downtime(self) -> None:
        """(#1022) A new day starts from zero."""
        self._solar_dark_s_today = 0.0

    def _all_dark_any(self, *names: str) -> bool:
        """(#925 audit) ``_all_dark`` across SEVERAL contributing categories.

        The grid reading has two shapes. A combined meter tags its reads
        ``"grid"``; a SPLIT pair — Growatt, Anker, Senec, DSMR, and every
        manual import+export pair, including the new one #915 added — tags
        them ``"grid_import"`` and ``"grid_export"`` and never ``"grid"``
        at all. So ``_all_dark("grid")`` asked about a category those
        installs never write, found no reads, and answered False. Not "the
        meter is fine" — *structurally always* False, on every cycle, for
        that entire hardware class.

        What that silently disabled, for split-grid installs only: #906's
        peak-guard gate, ``grid_import_known`` in the charger view, the
        #925 surplus-controller clamp — every protection built against a
        blind meter — plus it booked a fabricated 0 W into HA's long-term
        statistics as though it were a reading.

        Union semantics, same rule: dark if something was read across
        these categories and every one of those reads came back dark.
        """
        dark = sum(self._input_dark.get(n, 0) for n in names)
        reads = sum(self._input_reads.get(n, 0) for n in names)
        return bool(dark) and reads == 0

    def _all_dark(self, name: str) -> bool:
        """(#818) Was EVERY contributing read of this input unavailable?

        The entity-facing question. One dark inverter among three leaves
        a total that is mostly real and must still be published; a total
        with nothing real left in it has no honest number to show, and
        0 W is not one — that is the fabricated zero this issue is about.
        """
        dark = self._input_dark.get(name, 0)
        return bool(dark) and self._input_reads.get(name, 0) == 0

    def _read_sensors_sum(self, entity_ids: list, name: str) -> float:
        """Sum values from multiple sensors of the same type.

        (#1186) Each sensor of a power input is a unit of the total, held
        on its own (``_hold_dark_units``)."""
        unit = _UNIT_INPUT.get(name)
        if unit is None:
            return sum(self._read_sensor(eid, name) for eid in entity_ids)
        return sum(self._unit(unit, eid, self._read_sensor(
            eid, name, allow_none=True)) for eid in entity_ids)

    def _read_from_energy_dashboard(self) -> PowerReadings:
        """Read power values from Energy Dashboard configured sensors."""
        ed = self._energy_dashboard_config
        readings = PowerReadings()
        # (#1188) Each source the dashboard counts but SEM reads from nothing.
        unsourced: dict[str, str] = {}
        self._unsourced_power = unsourced
        # (#1226) …of those, the ones whose other units read
        self._unsourced_beside = beside = set()

        # Solar power — sum all inverters if multiple configured.
        # v1.7.0 arch/multi-inverter-battery-primary: also populate
        # the per-inverter dict so downstream consumers can attribute
        # by inverter (multi-inverter installs only — single-inverter
        # leaves the dict empty and falls back to readings.solar_power).
        from .charger_types import InverterPower
        # Per-inverter breakdown is DECOUPLED from fleet-scalar selection: the
        # ``readings.inverters`` dict is populated whenever the Energy Dashboard
        # exposes ≥2 inverters — INDEPENDENTLY of which sensor supplies the fleet
        # scalar — so a higher-precedence fleet override can never suppress the
        # per-unit surface (#623, sibling of the battery path below). The
        # per-inverter sum then owns the fleet scalar, keeping the
        # ``solar_power == fleet_solar_w`` pin (types.py) true by construction.
        per_inverter_total = None
        if len(ed.solar_power_list) > 1:
            per_inverter_total = 0.0
            for entity in ed.solar_power_list:
                # (#1186) each inverter is a unit of the total, held on its own
                w = self._unit("solar", entity, self._read_solar_power(
                    entity, allow_none=True))
                per_inverter_total += w
                readings.inverters[entity] = InverterPower(
                    inverter_id=entity, power_w=w, name=entity,
                )
        if per_inverter_total is not None:
            readings.solar_power = per_inverter_total
        elif self.config.solar_power_sensor:
            # #592 — explicit SEM solar power override. Applies only when there
            # is no ≥2 per-inverter breakdown to sum: on energy-only installs the
            # Energy Dashboard exposes solar ENERGY only, so ``ed.solar_power`` is
            # None and the Home balance read solar=0 (→ Home clamped to 0); the
            # override lets the user supply a real solar power sensor. Sibling of
            # the #597 battery override.
            readings.solar_power = self._read_solar_power(
                self.config.solar_power_sensor
            )
        elif ed.solar_power:
            readings.solar_power = self._read_solar_power(ed.solar_power)
        elif ed.solar_energy:
            unsourced["solar"] = ed.solar_energy
        # (#1226) An inverter the derive found no power sensor for reads 0 W
        # in the sum of the others. The Config card pick stands for all of
        # solar only when no per-inverter sum is read, and only when it is
        # not one inverter's own sensor: setup saves the dashboard's first.
        missing = unsourced_counters(ed, "solar")
        pick = self.config.solar_power_sensor
        if missing and (per_inverter_total is not None or not pick
                        or pick in ed.solar_power_list):
            unsourced["solar"] = ", ".join(missing)
            if ed.solar_power_list:
                beside.add("solar")

        # v1.7.0 / #312: per-PV-string power. Gated on len ≥ 2 — single-
        # string setups get nothing here and downstream readers fall
        # back to ``readings.solar_power``. The discovery already
        # capped the slot count at 4, so the loop is O(≤4). Sources
        # may be either a direct power entity (str) or a V+I sibling
        # pair (tuple) — the per-cycle helper handles both.
        self._read_pv_strings(readings)

        # Grid power from Energy Dashboard.
        # Three modes:
        # 0. Manual override: user sets grid_import/export_power_entity in config
        # 1. Combined sensor (Huawei, SolarEdge, Fronius): single stat_rate sensor
        #    SEM convention: negative = import, positive = export
        #    read_power() auto-detects and corrects the sign after calculate_derived()
        # 2. Split sensors (Growatt, DSMR/P1): separate import + export power sensors
        #    Both always positive — SEM calculates: grid_power = export - import
        manual_import, manual_export = self._manual_grid_pair()
        # (#1103) The Config card's "Grid power" pick: one signed sensor,
        # its sign found the same way as a dashboard one. It was read on the
        # legacy path only, so on a home WITH an Energy Dashboard the pick
        # changed nothing and the name guess ran on. It stands above all the
        # dashboard gives, as the card says; a whole manual pair stands
        # above it.
        grid_override = self._not_own_pick(self.config.grid_power_sensor)
        combined = grid_override or ed.grid_import_power
        if grid_override and not getattr(self, "_grid_override_said", False):
            self._grid_override_said = True
            replaced = ed.grid_import_power or (
                f"{ed.grid_power_from} / {ed.grid_power_to}"
                if ed.grid_power_from and ed.grid_power_to else None)
            if replaced and replaced != grid_override:
                _LOGGER.warning(
                    "Grid power is read from %s (Configuration → Sensor "
                    "sources), not from the Energy Dashboard's %s. Clear the "
                    "pick to use the dashboard again. (#1103)",
                    grid_override, replaced)
        guessing = False                # (#933) set by the discovery branch only
        # (#1224) The dashboard's own two-sensor pair is a whole answer too.
        ed_pair = (f"{ed.grid_power_from} / {ed.grid_power_to}"
                   if ed.grid_power_from and ed.grid_power_to else None)
        if bool(manual_import) != bool(manual_export) and (combined or ed_pair):
            # (07.09 re-audit) HALF a manual pair, and the dashboard (or the
            # Grid power pick) measures both directions: read that instead.
            # Reading the import half alone says "export − import" with
            # export pinned at 0.0 — a house that exports then reads as one
            # that never does, permanently, with only a one-time log line.
            # Same resolution as the legacy path. The half is set aside and
            # the steps below read as if it were not saved, so the
            # dashboard's pair and its meter sum keep their rank (#1224: one
            # click on the Config card saved half a pair, and it outranked
            # the dashboard's own pair). A house with NO whole answer keeps
            # today's behaviour: for a zero-export install the import half
            # IS the whole story, which is what
            # tests/test_split_grid_integration.py pins.
            if not getattr(self, "_half_pair_ed_warned", False):
                self._half_pair_ed_warned = True
                used = (grid_override or ed_pair
                        or (" + ".join(ed.grid_power_list)
                            if len(ed.grid_power_list) > 1 else combined))
                _LOGGER.warning(
                    "Only one of grid_import_power_entity / "
                    "grid_export_power_entity is set (%s / %s) — using the "
                    "grid sensor %s instead, so both directions are "
                    "measured rather than one assumed 0",
                    manual_import, manual_export, used)
            manual_import = manual_export = None
        if manual_import or manual_export:
            # Manual override — user explicitly set grid power sensors.
            # NO auto-detection runs on this path, so misconfiguration
            # (swapped roles, one side missing, energy counter instead of
            # power sensor) yields a statically wrong grid sign with zero
            # feedback (#461, RienduPre). Validate + audit below.
            self._validate_manual_grid_config(ed, manual_import, manual_export)
            # (#1186) each side is a unit of the grid, held on its own
            import_w = self._unit("grid", manual_import, self._read_sensor(
                manual_import, "grid_import", allow_none=True), -1.0) if manual_import else 0.0
            export_w = self._unit("grid", manual_export, self._read_sensor(
                manual_export, "grid_export", allow_none=True)) if manual_export else 0.0
            readings.grid_power = export_w - import_w
            self._grid_sign_detected = True
            self._grid_source_key = f"manual:{manual_import}|{manual_export}"
            self._audit_manual_grid_sign(readings.grid_power, ed)
            if manual_import and manual_export:
                self._audit_split_pair(
                    "grid", "Grid (manual import/export override)",
                    import_w, manual_import, export_w, manual_export,
                )
        elif grid_override:
            readings.grid_power = self._read_sensor(grid_override, "grid")
            self._grid_source_key = f"combined:{grid_override}"
        elif ed.grid_power_from and ed.grid_power_to:
            # #553 — declared two-sensor pair from HA's grid dialog
            # (power_config.stat_rate_from/to). Same semantics as the manual
            # override above: grid_power = export − import, both sensors
            # always positive; the convention is fixed BY DECLARATION so no
            # sign auto-detection runs (nothing to detect).
            import_w = self._unit("grid", ed.grid_power_from, self._read_sensor(
                ed.grid_power_from, "grid_import", allow_none=True), -1.0)
            export_w = self._unit("grid", ed.grid_power_to, self._read_sensor(
                ed.grid_power_to, "grid_export", allow_none=True))
            readings.grid_power = export_w - import_w
            self._grid_sign_detected = True
            self._grid_source_key = f"ed_pair:{ed.grid_power_from}|{ed.grid_power_to}"
            # (#911) an explicit pair ends any guess — and its Repair.
            if self._split_grid_discovery.get("guess_reported"):
                # (#1140) the declared pair is often the meters it guessed:
                # those are still read, and keep their Repairs
                self._forget_split_grid_picks(
                    self._split_grid_discovery,
                    keep=(ed.grid_power_from, ed.grid_power_to))
                self._split_grid_discovery["guess_reported"] = None
                _ri.clear_split_grid_guessed(self.hass)
            self._audit_split_pair(
                "grid", "Grid (declared two-sensor pair)",
                import_w, ed.grid_power_from, export_w, ed.grid_power_to,
            )
        elif len(ed.grid_power_list) > 1:
            # Multiple grid power sensors — sum all (e.g. multi-meter setups)
            readings.grid_power = self._read_sensors_sum(ed.grid_power_list, "grid")
            # (#1525) named by its meters, not their number: one meter
            # swapped for another is another source
            self._grid_source_key = f"sum:{'+'.join(sorted(ed.grid_power_list))}"
        elif ed.grid_import_power:
            readings.grid_power = self._read_sensor(ed.grid_import_power, "grid")
            self._grid_source_key = f"combined:{ed.grid_import_power}"
        elif not ed.grid_import_power and ed.grid_import_energy:
            # No combined power sensor — try to find split import/export power sensors
            # from the same device as the energy sensors.
            # Re-run discovery unless we've already locked in a same-device match;
            # any-device matches stay re-evaluated so a late-loading DSMR meter
            # (issue #166) takes over within one update interval.
            self._uses_split_grid = True
            guessing = True
            disc = self._split_grid_discovery
            # The same-device lock only holds for a COMPLETE pair
            # (#485 H2): an import-only same-device pick used to stop
            # re-discovery entirely, so a later-loading export sensor
            # was never adopted until restart.
            locked = (
                disc["confidence"] in ("declared", "same-device")
                and disc["import"] and disc["export"]
            )
            if not locked and self._split_grid_scan_due(disc):
                # Re-discovery runs while we don't hold a same-device lock,
                # but new ANY-DEVICE picks are only ADOPTED when (a) we have
                # no working picks yet, (b) the new match is a same-device
                # upgrade (deterministic), or (c) a current pick has gone
                # unavailable. Unconditional adoption let a flicker in HA's
                # state-list iteration order swap which sensor plays import
                # vs export, flipping the computed grid_power sign — the
                # root cause for #461 (Growatt sign inversion that
                # "sometimes works, sometimes inverted"). The late-loading
                # DSMR case (#166) still works: until a pick exists, every
                # cycle re-discovers; once a pick dies, re-adoption is
                # allowed again. With healthy two-sided picks held the
                # full sensor scan only runs periodically for the
                # same-device upgrade case (#485 H3 — the result was
                # otherwise computed and discarded every cycle).
                _prev_imp = disc["import"]
                _prev_exp = disc["export"]
                imp, exp, conf = self._discover_split_grid_power(ed)
                if self._should_adopt_split_grid_picks(disc, conf):
                    self._forget_split_grid_picks(disc, keep=(imp, exp))
                    disc["import"] = imp
                    disc["export"] = exp
                    disc["confidence"] = conf
                    disc["more"] = None      # the other meters, asked again (#1241)
                    self._report_split_grid_confidence(disc)
                    if (_prev_imp is not None or _prev_exp is not None) and (
                        _prev_imp != imp or _prev_exp != exp
                    ):
                        _LOGGER.warning(
                            "Split-grid sensor picks changed mid-run "
                            "(confidence=%s) — import: %s → %s, export: %s → %s. "
                            "This flips the computed grid_power sign if the new "
                            "picks identify the meters in the opposite role. "
                            "Set grid_import_power_entity / "
                            "grid_export_power_entity explicitly in the "
                            "config to lock the picks. (#461)",
                            conf, _prev_imp, imp, _prev_exp, exp,
                        )
                elif exp and disc["import"] and not disc["export"]:
                    # #485 H2: a late-loading export sensor completes a
                    # one-sided pick. The held import stays locked — only
                    # the MISSING side is filled (wholesale adoption here
                    # could re-roll the import side from an arbitrary
                    # any-device scan). The import-missing mirror case is
                    # covered by the gate (no import pick → adopt all).
                    disc["export"] = exp
                    _LOGGER.info(
                        "Split-grid export sensor appeared after the "
                        "import-only adoption — completing the pair: "
                        "import=%s (held), export=%s",
                        disc["import"], exp,
                    )
                    # (#1225) The held import's device evidence says nothing
                    # about the new half. An export from another device, or a
                    # phase row, is checked against the counters like a guess.
                    if disc["confidence"] == "same-device" and conf != "same-device":
                        disc["confidence"] = "any-device"
                        self._report_split_grid_confidence(disc)
            if not disc["import"] and not disc["export"]:
                # (#1188) Nothing at all. Half a pair or a name guess has its
                # own Repair (split_grid_rejected / split_grid_guessed).
                unsourced["grid"] = ed.grid_import_energy
            if disc["import"]:
                raw_import = self._read_sensor(
                    disc["import"], "grid_import", allow_none=True)
                raw_export = self._read_sensor(
                    disc["export"], "grid_export", allow_none=True) if disc["export"] else None
                import_w = 0.0 if raw_import is None else float(raw_import)
                export_w = 0.0 if raw_export is None else float(raw_export)
                # (#947) A pick with DEVICE evidence is a meter. A name-only
                # pick has to earn it against the energy counters first, and
                # steers nothing while the answer is still "I cannot tell".
                if disc["confidence"] in ("declared", "same-device"):
                    proven = True          # device evidence; nothing to prove
                else:
                    proven = self._corroborate_split_grid(
                        disc, ed, import_w, export_w)
                if proven:
                    # (#933) A fresh reader's FIRST healthy verdict clears what
                    # a previous lifetime left, once. Without this the clear is
                    # gated on a per-lifetime memo: a pick that IMPROVES across
                    # a restart — a name guess that becomes `declared` because
                    # the roster learned the brand — never runs the corroborator
                    # at all, so the old Repair would outlive the problem
                    # forever. The Repair is persistent; the memo is not.
                    if not self._split_proof_reconciled:
                        self._split_proof_reconciled = True
                        _ri.clear_split_grid_guessed(self.hass)
                    # SEM convention: negative = import, positive = export
                    readings.grid_power = export_w - import_w
                    self._grid_sign_detected = True  # No sign correction needed
                    self._grid_source_key = f"discovered:{disc['import']}|{disc['export']}"
                    # (#1241) One pair per grid meter, summed. Only from a
                    # main pair that is trusted on its meter's own unit.
                    if disc["confidence"] in ("declared", "same-device"):
                        for n, (m_imp, m_exp) in enumerate(
                                self._more_grid_pairs(ed, disc), 2):
                            m_in = self._unit("grid", m_imp, self._read_sensor(
                                m_imp, "grid_import", allow_none=True), -1.0) if m_imp else 0.0
                            m_out = self._unit("grid", m_exp, self._read_sensor(
                                m_exp, "grid_export", allow_none=True)) if m_exp else 0.0
                            readings.grid_power += m_out - m_in
                            self._grid_source_key += f"+{m_imp}|{m_exp}"
                            if m_imp and m_exp:
                                self._audit_split_pair(
                                    f"grid#{n}", f"Grid meter {n} (auto-discovered split pair)",
                                    m_in, m_imp, m_out, m_exp,
                                )
                    # (#1186) a grid read from the pair: each side a unit
                    self._unit("grid", disc["import"], raw_import, -1.0)
                    if disc["export"]:
                        self._unit("grid", disc["export"], raw_export)
                        self._audit_split_pair(
                            "grid", "Grid (auto-discovered split pair)",
                            import_w, disc["import"], export_w, disc["export"],
                        )
                else:
                    self._report_unproven_grid(disc, proven)
            elif not disc["warned"]:
                disc["warned"] = True
                # (#947) Say which of the two silences this is. An export-only
                # discovery is NOT "nothing found" — SEM has half a pair and
                # declines to read "export minus zero" as the grid, because a
                # house that imports would then read as one that never does.
                if disc["export"]:
                    _LOGGER.warning(
                        "Only a grid EXPORT power sensor was found (%s) and no "
                        "import half. SEM will not read export-minus-zero as the "
                        "grid — grid power stays 0. Set grid_import_power_entity "
                        "/ grid_export_power_entity to name both meters.",
                        disc["export"],
                    )
                else:
                    _LOGGER.warning(
                        "No grid power sensor found (no combined and no split import/export). "
                        "Grid power will be 0. Check Energy Dashboard grid configuration."
                    )
        elif ed.grid_export_energy:
            # (#1188) An export counter alone: no branch reads the grid.
            unsourced["grid"] = ed.grid_export_energy

        # (#1238) The saved import half read ALONE: does the export counter
        # show what it cannot see?
        self._watch_half_grid_pair(
            ed, manual_import if (manual_import and not manual_export) else None,
            readings.grid_power)

        # (#933) The grid was read by an explicit path — SEM's own pair (the
        # guess Repair's own remedy, which reloads the entry), a declared
        # pair, a combined sensor — so nothing is guessed, and a guess Repair
        # the reader before the reload left goes, once per reader. The
        # discovery branch reports its own verdict every scan; the startup
        # sweep in invalidate_split_grid_cache() hangs off
        # EVENT_HOMEASSISTANT_STARTED, which a reload never fires.
        if not guessing and not getattr(self, "_split_guess_reconciled", False):
            self._split_guess_reconciled = True
            _ri.clear_split_grid_guessed(self.hass)

        # Battery power — sum all battery units if multiple configured.
        # v1.7.0 arch: also populate the per-battery dict so multi-
        # battery installs can be attributed per-unit. Single-battery
        # leaves the dict empty and downstream consumers fall back to
        # readings.battery_power.
        # Sign auto-detection (in read_power → _detect_battery_sign)
        # uses the primary sensor and assumes all units share the same
        # sign convention.
        from .charger_types import BatteryPower
        # #553 — a battery "unit" is either a combined power entity OR a
        # two-sensor pair (#551). Multi-battery handling counts both, and
        # so does everything that builds a unit's sensors and controls (#1171).
        n_units = len(battery_units(ed))
        # Per-battery breakdown is DECOUPLED from fleet-scalar selection: the
        # ``readings.batteries`` surface (which feeds the per-battery
        # ``sensor.sem_battery_b*`` entities AND the actuator's
        # ``BatteryRuntime.last_known_w``) is populated whenever the Energy
        # Dashboard exposes ≥2 battery units — INDEPENDENTLY of which sensor
        # supplies the fleet scalar. #597 inserted the ``battery_power_sensor``
        # override ABOVE this loop, which silently suppressed every per-battery
        # sensor for any multi-battery install that ALSO set the combined
        # override (#623: RienduPre's 2×Sessy fleet lost all individual battery
        # info). Mirrors the per-battery SOC path below and the per-inverter /
        # per-PV-string surfaces, which are already decoupled.
        per_battery_total = None
        if n_units > 1:
            per_battery_total = 0.0
            # Phase A of per-battery card mirror: assign short stable
            # slugs (``b1``, ``b2`` …) keyed by the Energy Dashboard
            # battery_power_list order so the SEM-side sensor IDs are
            # predictable at setup time (``sensor.sem_battery_b1_power``
            # rather than echoing the source entity). The full source
            # entity stays in ``name`` for display + as the friendly
            # name override the card uses.
            for idx, entity in enumerate(ed.battery_power_list):
                bid = f"b{idx + 1}"
                # (#1167) None is this unit's dark (or not-a-number) read:
                # 0.0 for the sums, and no reading on its own flag.
                raw_w = self._read_sensor(entity, "battery", allow_none=True)
                w = float(raw_w) if raw_w is not None else 0.0
                per_battery_total += w
                # Per-battery SOC via the same auto-detect heuristic
                # the fleet average uses. Stays ``None`` when no matching
                # SOC sensor is discoverable OR the sensor is not reading
                # yet (#694: b1's modbus SOC takes ~2m43s after a restart —
                # fabricating 0.0 there published "empty battery" for a
                # full one). The entity shows unknown, the card ``—``.
                soc_entity = self._auto_detect_battery_soc(entity)
                soc_val = None
                if soc_entity:
                    s = self._accept_unit_soc(soc_entity, self._read_sensor(
                        soc_entity, "battery_soc", allow_none=True,
                    ))
                    if s is not None and s >= 0:
                        soc_val = s
                readings.batteries[bid] = BatteryPower(
                    battery_id=bid, power_w=w, soc_pct=soc_val, name=entity,
                    power_read=raw_w is not None,
                    soc_read=(soc_val is not None) if soc_entity else None,
                    capacity_kwh=self._unit_size_kwh(entity, idx),  # (#1306, #1373)
                )
            # #553 — two-sensor pair units, bids continue after the combined
            # ones. net = charge(to) − discharge(from); the user-declared
            # pair IS the sign convention, so these are never sign-flipped.
            for k, (p_from, p_to) in enumerate(ed.battery_power_pairs):
                bid = f"b{len(ed.battery_power_list) + k + 1}"
                raw_to = self._read_sensor(p_to, "battery", allow_none=True)
                raw_from = self._read_sensor(p_from, "battery", allow_none=True)
                charge_w = float(raw_to) if raw_to is not None else 0.0
                discharge_w = float(raw_from) if raw_from is not None else 0.0
                w = charge_w - discharge_w
                # #661 — same shape as the split grid pair: netting is about to
                # make "charging AND discharging" unrepresentable, so judge it
                # while both raw sides are still here.
                self._audit_split_pair(
                    bid, f"Battery {bid} (declared two-sensor pair)",
                    discharge_w, p_from, charge_w, p_to,
                )
                per_battery_total += w
                soc_val = None                       # unresolved ≠ 0% (#694)
                soc_entity = self._auto_detect_battery_soc(p_to)
                if soc_entity:
                    s = self._accept_unit_soc(soc_entity, self._read_sensor(
                        soc_entity, "battery_soc", allow_none=True,
                    ))
                    if s is not None and s >= 0:
                        soc_val = s
                readings.batteries[bid] = BatteryPower(
                    battery_id=bid, power_w=w, soc_pct=soc_val, name=p_to,
                    soc_read=(soc_val is not None) if soc_entity else None,
                    # (#1167) one dark side is half a number
                    power_read=raw_to is not None and raw_from is not None,
                    capacity_kwh=self._unit_size_kwh(
                        p_to, len(ed.battery_power_list) + k),           # (#1306, #1373)
                )

        # Fleet scalar precedence: a real ≥2 per-battery breakdown owns the fleet
        # total (rebuilt sign-corrected in ``read_power``'s per_battery_mode →
        # #404/#589 consistency-by-construction). The explicit SEM
        # ``battery_power_sensor`` override (#597) applies only when there is no
        # such breakdown to sum — e.g. a Huawei install whose ED exposes battery
        # ENERGY only (``batt:pwr=none``). Read via ``_read_sensor(..., "battery")``
        # (same call the ED combined path uses). Every battery power sensor is
        # read as it is, and the battery-sign detector learns its sign (#1194);
        # the manual flip service is the escape hatch. Mirrors the SOC override
        # precedence below.
        read_alone = False
        alone_from = None       # (#1205) the sensor the one battery is read from
        if per_battery_total is not None:
            readings.battery_power = per_battery_total
        elif self.config.battery_power_sensor:
            alone_from = self.config.battery_power_sensor
            readings.battery_power = self._read_sensor(
                self.config.battery_power_sensor, "battery"
            )
        elif ed.battery_power:
            alone_from = ed.battery_power
            # (#1194) As it is, like each battery of a fleet and like the grid.
            # HA's battery sign is + while discharging; a sensor the user
            # marked "Inverted" in HA's battery dialog reads + while charging,
            # which is SEM's sign already. #551 flipped it here, the wrong way.
            readings.battery_power = self._read_sensor(ed.battery_power, "battery")
            read_alone = True
        elif ed.battery_power_from and ed.battery_power_to:
            # #551 — "Two sensors" battery power_config (e.g. Fronius Verto):
            # separate charge/discharge sensors, NO combined entity exists.
            # net = charge − discharge (SEM convention: positive = charging).
            # (#1186) each side is a unit of the battery, held on its own
            charge_w = self._unit("battery", ed.battery_power_to, self._read_sensor(
                ed.battery_power_to, "battery", allow_none=True))
            discharge_w = self._unit("battery", ed.battery_power_from, self._read_sensor(
                ed.battery_power_from, "battery", allow_none=True), -1.0)
            # #661 — the single-battery twin of the pairs loop above. This is
            # the branch a one-battery Fronius Verto takes (n_units == 1, so
            # the loop never ran), and it nets exactly the same way, so it
            # needs the same audit before the evidence is gone.
            self._audit_split_pair(
                "b1", "Battery (declared two-sensor pair)",
                discharge_w, ed.battery_power_from,
                charge_w, ed.battery_power_to,
            )
            readings.battery_power = charge_w - discharge_w
            self._battery_read_is_pair = True   # (#1215) no lock applies
        elif ed.battery_charge_energy or ed.battery_discharge_energy:
            unsourced["battery"] = (ed.battery_charge_energy
                                    or ed.battery_discharge_energy)
        # (#1236) Counters the derive set aside: is their kWh inside the power
        # read above? Looks only; no reading is changed.
        self._watch_unseen_row("solar", ed, readings.solar_power)
        # two units moving opposite ways net to ~0 W, yet the counters add
        # both: judge the sum of each unit's own size
        _units = getattr(readings, "batteries", None) or {}
        _gross = sum(abs(b.power_w) for b in _units.values()
                     if isinstance(getattr(b, "power_w", None), (int, float)))
        self._watch_unseen_row(
            "battery", ed, _gross if _units else readings.battery_power)
        # (#1226) …and a battery the derive found nothing for, beside others
        missing = unsourced_counters(ed, "battery")
        pick = self.config.battery_power_sensor
        own = battery_units(ed) + [
            e for pair in (ed.battery_power_pairs or []) for e in pair]
        if missing and (per_battery_total is not None or not pick
                        or pick in own):
            unsourced["battery"] = ", ".join(missing)
            if own:
                beside.add("battery")
        # (#1205) first each sign to its battery's place, then the moves below
        self._signs_follow_their_battery(ed, alone_from)
        self._move_lock_learned_on_flip(ed, read_alone,
                                        per_battery=per_battery_total is not None)
        self._migrate_legacy_battery_flip(
            ed, per_battery=per_battery_total is not None)
        self._drop_locks_on_other_counters(
            ed, per_battery=per_battery_total is not None)
        # (#1525) last: a flip from before a declared direction was final
        self._settle_flips_on_declared(
            ed, alone_from, per_battery=per_battery_total is not None)
        self._battery_alone_from = alone_from       # (#1525) for the sign check

        # Battery SOC — precedence (#551): SEM's own explicit override
        # (battery_soc_sensor option) > multi-battery average (the fleet SOC
        # must not be dominated by ONE source's stat_soc) > the entity the
        # user configured in HA's Energy Dashboard battery dialog (stat_soc —
        # deterministic, no guessing) > device-registry auto-detect.
        # Use allow_none so 0% SOC is distinguishable from "unavailable"
        soc_val = None
        # (#1373) the one battery read: its own pick, never another
        # source's (the first source may be a battery with no power sensor)
        ed_soc = one_battery_soc(ed)
        unpowered = unpowered_battery_socs(ed)
        if self.config.battery_soc_sensor:
            soc_val = self._read_sensor(
                self.config.battery_soc_sensor, "battery_soc", allow_none=True,
            )
        elif n_units > 1:
            # Multi-battery installs keep the per-battery average (a single
            # stat_soc from one source must not masquerade as the fleet SOC).
            # #553 — pair units contribute via their charge-power entity's
            # device (same auto-detect heuristic).
            # (#1169) None is "no unit read"; a fleet at 0 % is a reading
            soc_val = self._read_battery_soc_average(battery_units(ed))
            # Coverage, in three numbers because there are three states and
            # they call for different reactions: units CONFIGURED, units whose
            # SOC sensor is KNOWN, units that actually READ this cycle.
            # known < configured is a config gap (waiting never fixes it);
            # read < known is a warm-up/outage gap (waiting usually does).
            readings.battery_soc_units_configured = self._soc_units_configured
            readings.battery_soc_units_expected = self._soc_units_expected
            readings.battery_soc_units_read = self._soc_units_read
            readings.battery_soc_partial = bool(
                soc_val is not None
                and 0 < self._soc_units_read < self._soc_units_expected)
        elif len(unpowered) > 1:
            # (#1373) Batteries with no power read and a pick each: their
            # average, once every pick that is there reads. One down is a
            # wait, not the other battery's level.
            # Each pick is checked as a fleet unit is (#1202, #1284).
            # (#1373) No battery slot to hold a size here: the plain average.
            picked = [e for e in unpowered if _picked_soc_present(self.hass, e)]
            levels = [self._accept_unit_soc(e, self._read_sensor(
                          e, "battery_soc", allow_none=True)) for e in picked]
            if levels and all(v is not None and v >= 0 for v in levels):
                soc_val = self._soc_by_size(levels, [0.0] * len(levels))
        elif ed_soc:
            soc_val = self._read_sensor(ed_soc, "battery_soc", allow_none=True)
        elif ed.battery_power:
            soc_entity = self._auto_detect_battery_soc(ed.battery_power)
            if soc_entity:
                soc_val = self._read_sensor(soc_entity, "battery_soc", allow_none=True)
            else:
                # (#1140) detection reads only a sensor that answers; one
                # that is there but down is still ours — and so its Repair
                self._soc_candidate_exists(ed.battery_power)

        self._accept_battery_soc(readings, soc_val)

        # EV power — sum all chargers if multi-charger (#193), else single sensor.
        # v1.6.9 also populates ``ev_power_per_charger`` so the flow calculator
        # can produce per-charger flow attribution (closes #316 family).
        #
        # Note: chargers without a configured ``ev_charging_power_sensor``
        # (misconfig) are excluded from both ``ev_power_per_charger``
        # AND the fleet sum. Downstream consumers that iterate
        # ``config['ev_chargers']`` and look up the dict must guard
        # ``.get(cid)`` rather than ``[cid]`` — a charger that's
        # configured but has no power sensor will be silently absent.
        ev_chargers = self._raw_config.get("ev_chargers", [])
        # Sum the per-charger power sensors whenever ANY charger carries a
        # nested ``ev_charging_power_sensor`` — including a SINGLE charger
        # defined through the modern config-flow ``ev_chargers`` list (its
        # sensor lives inside the list entry, not at top level). The old
        # ``len > 1`` guard skipped the single-charger-in-list case, so its
        # fleet ``ev_power`` fell through to the (empty) legacy top-level
        # sensor and read 0 — the EV's own draw then masqueraded as a home
        # consumption spike and the surplus budget oscillated (flap). Falls
        # through to ED / top-level only when NO charger has a nested sensor,
        # so legacy single-charger configs keep working.
        if self._read_ev_fleet_power(readings, ev_chargers):
            pass  # nested per-charger sensors handled the read (#642 helper)
        elif ed.ev_power:
            readings.ev_power = FleetEvPower(
                self._smoothed_fleet_ev_sensor(readings, ed.ev_power))
            readings.ev_power_fleet_entity = ed.ev_power   # (#1044)
        elif self.config.ev_power_sensor:
            readings.ev_power = FleetEvPower(
                self._smoothed_fleet_ev_sensor(
                    readings, self.config.ev_power_sensor))
            readings.ev_power_fleet_entity = self.config.ev_power_sensor

        # EV connection status — per-charger OR'd for global (#193), plus
        # per-charger maps so ``build_charger_view`` can gate each charger's
        # ``decide()`` on ITS OWN plug state (#584). Without the per-charger
        # maps, build_view falls back to the fleet OR — so a car on ONE
        # charger made SEM command a solar charge (and fire a "charging
        # started" push) on every OTHER car-less charger in the fleet.
        # ``ev_chargers`` is already in scope from the EV-power block above.
        self._read_ev_connection_status(readings, ev_chargers)

        # Physics-based defence against upstream plug-sensor quirks.
        # Reported 2026-05-29 on PROD: across an HA restart with a car
        # actively charging, ``binary_sensor.keba_p30_plug`` reported
        # "off" for 67 minutes while ``binary_sensor.keba_p30_charging_state``
        # cycled on/off through 15 transitions and the charging-power
        # sensor peaked at 8 kW. SEM correctly read the lying plug
        # sensor, returned "EV disconnected", and stopped supervising.
        # The KEBA kept its last commanded current and the car drew
        # ~6 kWh past the Max ceiling because SEM wasn't even watching.
        #
        # Current cannot flow without a connection. If we see active
        # charging power (the 500 W floor rules out KEBA's own standby
        # draw, #739) or the gated charging badge is on, infer
        # connection — the plug sensor is wrong.
        self._infer_fleet_connection_from_physics(readings)

        # #584 follow-up: mirror the physics defence into the per-charger
        # map. build_charger_view now reads that map FIRST, so a fleet-only
        # correction wouldn't reach the specific charger whose plug sensor
        # lies — re-exposing #285+1 for multi-charger installs.
        self._infer_per_charger_connection_from_physics(readings)

        # Battery temperature (#564: configured sensor, else device sibling)
        self._read_battery_temperature(readings)
        # Inverter temperature (#564: configured sensor, else device sibling)
        self._read_inverter_temperature(readings)

        return readings

    def _judge_battery_sign_again(self, bid: str) -> None:
        """(#1193, #1375) Drop one battery's lock so its own counters judge it
        again. Its sign stays the start value, so nothing reads differently
        before new evidence; a brand seed must not move it."""
        self._battery_sign_detected[bid] = False
        self._battery_sign_evidence[bid] = 0.0
        self._battery_sign_total_mag[bid] = 0.0
        self._battery_sign_samples[bid] = 0
        self._battery_charge_baseline[bid] = None
        self._battery_discharge_baseline[bid] = None
        self._battery_brand_seed_done[bid] = True
        self._battery_sign_kept.add(bid)
        self._battery_sign_audits.pop(bid, None)

    def _forget_battery_sign(self, bid: str, sensor: str) -> None:
        """(#1525) Drop all SEM learned about this battery's sign."""
        for store in (getattr(self, n, None) for n in self._BID_STATE):
            if isinstance(store, dict):
                store.pop(bid, None)
            elif store is not None:
                store.discard(bid)
        self._sign_relearned_at.pop(sensor, None)

    def _settle_flips_on_declared(self, ed, alone_from, per_battery: bool) -> None:
        """(#1525) Keep a battery reading as it did before a direction set
        in the Energy settings became final, once.

        Until #1525 a sensor marked "Inverted" (or the one Home Assistant
        builds per direction) was learned like any other, and "Fix battery
        sign" turned what SEM had learned. Now the declared direction is
        applied in place of the learned one. A flip that only undid a
        learned sign which disagreed with the declaration would turn the
        right direction over: it is spent, and no longer applied (the grid
        has the same rule for a meter whose model sets its sign, #1294).
        A flip that turned a reading which already was the declared one is
        the user's own word against the Energy settings, and stays.

        Checked on the first Energy Dashboard read of a store saved before
        #1525, for the batteries that read takes; after that every flip was
        set against the declared direction. The one-battery flag is turned
        off by the coordinator; a named battery's is kept in
        ``_battery_flips_spent`` until the user taps it off.
        """
        if per_battery:
            units = [(f"b{i + 1}", e, e in self._flipped_units(ed))
                     for i, e in enumerate(
                         getattr(ed, "battery_power_list", None) or [])]
        elif alone_from:
            units = [(self._FLEET_BID, alone_from, self._battery_flip_on(
                len(battery_units(ed)), ed))]
        else:
            # a pair has no learned sign to keep; no battery: asked later
            if self._battery_read_is_pair:
                self._flips_predate_declared = False
            return
        for bid, sensor, _flipped in units:
            kind = battery_declared_kind(ed, sensor)
            if self._declaration_changed(sensor, kind) and (
                    bool(self._battery_sign_inverted.get(bid))
                    != declared_sign(kind)[0]):
                self._forget_battery_sign(bid, sensor)
                _LOGGER.info(
                    "Battery sign: the direction of %s was changed in the "
                    "Energy settings; the sign SEM had learned is dropped "
                    "(#1525)", sensor)
        # a sign held on a battery that is gone is about nothing
        for key in [k for k in self._declared_held
                    if not k.startswith("grid:")
                    and k not in {sensor for _, sensor, _ in units}]:
            del self._declared_held[key]
        if not getattr(self, "_flips_predate_declared", False):
            # a learned sign a final direction overrules is of no use, and
            # an older version would read by it again
            for bid, sensor, _flipped in units:
                declared = self.battery_sign_declared(sensor)
                if (declared is not None and self._battery_sign_detected.get(bid)
                        and bool(self._battery_sign_inverted.get(bid)) != declared):
                    self._forget_battery_sign(bid, sensor)
            return
        self._flips_predate_declared = False
        start, self._void_flip_start = self._void_flip_start, None
        if start is not None and not per_battery:
            self._judge_battery_sign_again(self._FLEET_BID)
            self._battery_sign_inverted[self._FLEET_BID] = start
        for bid, sensor, flipped in units:
            declared = self.battery_sign_declared(sensor)
            if declared is None:
                continue
            if not flipped:
                # an update never turns a working reading over: a sign SEM
                # had learned (or was judging again) stays in use
                if ((self._battery_sign_detected.get(bid)
                     or bid in self._battery_sign_kept)
                        and bool(self._battery_sign_inverted.get(bid)) != declared):
                    self._declared_held[sensor] = False
                continue
            if sensor in self._flips_on_declared:
                continue            # set on this direction by a newer build
            base = self._battery_sign_inverted.get(bid)
            if base is None:
                # never learned: the brand default the old read started from
                platform = self._battery_brand(bid, sensor)
                base = bool(platform and PLATFORM_BATTERY_SIGN_INVERT[platform])
            if base == declared:
                continue            # the flip turns the declared direction
            if bid == self._FLEET_BID and (getattr(self, "_raw_config", None)
                                           or {}).get("battery_sign_user_flip"):
                self._battery_flip_void = True
                self.legacy_flip_cleared = True
            else:
                self._battery_flips_spent.add(sensor)
            _LOGGER.warning(
                "Battery sign: Fix battery sign on %s turned a sign SEM had "
                "learned. The Energy settings now set its direction, which "
                "reads the same, so the flip is no longer applied. Tap it "
                "again if the battery reads the wrong way. (#1525)", sensor)

    def _migrate_legacy_battery_flip(self, ed, per_battery: bool) -> None:
        """(#1375) The old one-for-all flag on a home of several batteries.

        It names no battery now. Each combined battery starts from the sign it
        READ with the flag (the lock turned over), so no battery reads
        differently in any cycle; its own counters then judge it again and
        confirm or change that sign. An idle battery keeps what it read. A
        two-sensor battery has no lock: it reads its declared direction at
        once, which is the fix. The flag itself is cleared by the coordinator
        once saved (``legacy_flip_cleared``); this runs once per start.
        (Counters judge it in about 4 cycles of 100 W or more.)
        """
        raw = getattr(self, "_raw_config", None) or {}
        if not (per_battery and ed is not None
                and not getattr(self, "_legacy_flip_migrated", False)
                and raw.get("battery_sign_user_flip")
                and self.BATTERY_FLIP_SENSORS_KEY not in raw):
            return
        self._legacy_flip_migrated = True
        bids = [f"b{i + 1}" for i in range(len(
            getattr(ed, "battery_power_list", None) or []))]
        for bid in bids:
            self._battery_sign_inverted[bid] = not self._battery_sign_inverted.get(
                bid, False)
            if self._battery_sign_detected.get(bid):
                kept = self._battery_sign_inverted[bid]
                self._judge_battery_sign_again(bid)
                self._battery_sign_inverted[bid] = kept
            else:
                self._battery_brand_seed_done[bid] = True   # no seed over it
        self.legacy_flip_cleared = True
        _LOGGER.info(
            "Battery sign: Fix battery sign was set when the home had one "
            "battery and now names none. Each battery (%s) keeps the sign it "
            "read and is judged again by its own counters; a two-sensor "
            "battery reads its declared direction. Tap the button of the "
            "battery that reads wrong to flip it. (#1375)",
            ", ".join(bids))

    def _drop_locks_on_other_counters(self, ed, per_battery: bool) -> None:
        """(#1193) Judge again a saved battery lock learned on another battery.

        Until #1193 battery bN was judged by entry N of the counter lists, and
        the one-battery read by the first counters in the dashboard. Those
        lists hold every battery with a counter, in dashboard order, so on a
        home with a two-sensor battery, or a battery with no power sensor,
        listed first, a lock could be learned on another battery's counters.

        Each restored lock is checked once, on the first Energy Dashboard read
        that uses it (``b<N>`` while the home reads per battery, the fleet
        lock while it reads one battery; the other kind waits, as the #1194
        move does). A lock whose old counters were the battery's own stays.
        Any other is no longer a lock: the sign check judges it again on the
        battery's own counters. Its sign stays the start value, so nothing
        reads differently before new evidence, also across a restart
        (``battery_sign_kept``); most of these locks were right, since
        batteries of one home mostly charge together. Runs after the #1194
        move, so a value that move turns over is the one kept. While "Fix
        battery sign" is on, the locks wait: the user set that against what
        SEM showed, and a new lock under it could undo it.
        """
        pending = getattr(self, "_battery_locks_to_check", None)
        if not pending:
            return
        if self._battery_flip_on(
                len(battery_units(ed)) if ed is not None else 1, ed):
            return          # checked on the first read with the flip off
        if per_battery:
            charge_list = list(getattr(ed, "battery_charge_energy_list", None) or [])
            discharge_list = list(
                getattr(ed, "battery_discharge_energy_list", None) or [])
            checks = [
                (f"b{idx + 1}", entity,
                 (charge_list[idx] if idx < len(charge_list) else None,
                  discharge_list[idx] if idx < len(discharge_list) else None),
                 unit_energy_counters(ed, entity) or (None, None))
                for idx, entity in enumerate(
                    getattr(ed, "battery_power_list", None) or [])]
        else:
            first = (ed.battery_charge_energy, ed.battery_discharge_energy)
            checks = [(self._FLEET_BID,
                       getattr(self.config, "battery_power_sensor", None)
                       or ed.battery_power or ed.battery_power_to, first,
                       self._one_battery_own_counters(ed) or first)]
        for bid, entity, old, now in checks:
            if bid not in pending:
                continue
            pending.discard(bid)
            if not self._battery_sign_detected.get(bid) or old == now:
                continue
            self._judge_battery_sign_again(bid)
            _LOGGER.info(
                "Battery sign: the saved sign of %s was learned on the energy "
                "counters %s / %s, which are not its own (%s / %s). SEM keeps "
                "it for now and judges it again on its own counters. (#1193)",
                entity, old[0], old[1], now[0], now[1],
            )

    def _move_lock_learned_on_flip(self, ed, read_alone: bool,
                                   per_battery: bool = False) -> None:
        """(#1194) Keep a one-battery home reading as it did before #1194, once.

        Until #1194 the one-battery read flipped a sensor marked "Inverted".
        Now it reads it as it is, so what was saved against the flipped value
        is changed to match, on the first Energy Dashboard read of an older
        store. Each battery of a fleet, SEM's own battery power pick and a
        two-sensor battery were always read as they are; their locks stay.

        * A fleet lock judged the flipped value: it is turned over.
        * No lock, but the user's one-tap flip is on: the flip corrected the
          flipped read. The sign that read had (the brand seed, else none) is
          locked on the sensor as it is, so the user sees what they saw.
        * No lock and no flip: nothing to keep. The battery now reads right
          from the start.

        A fleet lock waits while the home reads per battery (that read does
        not use it), so it is still moved if the home goes back to one.

        (#1208) A read without a dashboard was never flipped: with no fleet
        lock it settles the move with nothing to change (``ed`` None,
        ``read_alone`` False), so a dashboard added later keeps the flip.
        """
        if not getattr(self, "_battery_lock_on_flipped", False):
            return
        locked = bool(self._battery_sign_detected.get(self._FLEET_BID))
        if per_battery and locked:
            return
        self._battery_lock_on_flipped = False
        if not (read_alone and ed.battery_power_inverted is True):
            return
        fleet = self._FLEET_BID
        if locked:
            was = self._battery_sign_inverted.get(fleet, False)
            self._battery_sign_inverted[fleet] = not was
            _LOGGER.info(
                "Battery sign: %s is marked Inverted in the Energy Dashboard "
                "and is now read as it is; the saved sign was learned on the "
                "flipped value, so it is now %s. The battery reads as before. "
                "(#1194)",
                ed.battery_power, "no correction" if was else "negating",
            )
            return
        if not bool((getattr(self, "_raw_config", None) or {}).get(
                "battery_sign_user_flip", False)):
            return
        # The old read's sign before any lock: the brand seed, which the old
        # sign check only asked with both energy counters set.
        seeded = False
        if ed.battery_charge_energy and ed.battery_discharge_energy:
            platform = self._battery_brand(fleet, ed.battery_power)
            seeded = bool(platform and PLATFORM_BATTERY_SIGN_INVERT[platform])
        self._battery_sign_inverted[fleet] = not seeded
        self._battery_sign_detected[fleet] = True
        self._battery_brand_seed_done[fleet] = True
        _LOGGER.info(
            "Battery sign: %s is marked Inverted in the Energy Dashboard and "
            "is now read as it is. Fix battery sign is on and was set against "
            "the flipped value, so SEM keeps that reading: the sign is now "
            "locked to %s. The battery reads as before. (#1194)",
            ed.battery_power, "no correction" if seeded else "negating",
        )

    def _accept_unit_soc(self, soc_entity: str,
                         raw: Optional[float]) -> Optional[float]:
        """(#1285) One battery's level, held when it jumps no pack can.

        The fleet test in ``_accept_battery_soc`` sees an average: one pack
        sending a false 0 % beside a 40 % pack moves it 20 points, under the
        step limit, so it took the false read. Each battery's own level has
        the same rule: a step over ``BATTERY_SOC_MAX_STEP_PCT`` keeps the last
        level, until the new one has repeated for
        ``BATTERY_SOC_STEP_CONFIRM_READS`` reads. A dark or negative read is
        passed back as it is. The unit's first level is taken as read. One
        verdict per entity and cycle: the fleet average and the unit list
        both ask.
        """
        if raw is None or raw < 0:
            return raw
        decided = self._unit_soc_cycle.get(soc_entity)
        if decided is not None:
            return decided
        last = self._unit_soc_last.get(soc_entity)
        out = raw
        if self._last_valid_soc is None:
            # (#1284) no level is accepted yet: the fleet test waits for the
            # first level to repeat, and the units take their baseline from it
            self._unit_soc_cycle[soc_entity] = raw
            return raw
        if last is not None and abs(raw - last) > BATTERY_SOC_MAX_STEP_PCT:
            cand, streak = self._unit_soc_candidate.get(soc_entity, (None, 0))
            if cand is not None and abs(raw - cand) <= BATTERY_SOC_MAX_STEP_PCT:
                streak += 1
            else:
                cand, streak = raw, 1
            if streak < BATTERY_SOC_STEP_CONFIRM_READS:
                self._unit_soc_candidate[soc_entity] = (cand, streak)
                log_on_change(
                    _LOGGER, f"implausible:soc:{soc_entity}", logging.WARNING,
                    "Battery %s level %.0f%% -> %.0f%% in one read is not a "
                    "measurement — holding %.0f%% (#1285; accepted if the "
                    "level persists for %d reads)",
                    soc_entity, last, raw, last, BATTERY_SOC_STEP_CONFIRM_READS,
                )
                out = last
                self._unit_soc_held = True
            else:
                # the unit's own count is done; the fleet need not count again
                self._unit_soc_confirmed = True
        if out == raw:
            self._unit_soc_candidate.pop(soc_entity, None)
            self._unit_soc_last[soc_entity] = raw
        self._unit_soc_cycle[soc_entity] = out
        return out

    def _accept_battery_soc(self, readings: PowerReadings,
                            soc_val: Optional[float]) -> None:
        """Take a SOC read into the readings — or refuse it.

        (#902) A read is not a measurement just because the sensor answered.
        Out of a modbus dropout the Huawei published ``0.0`` for one cycle
        from a 93 % pack, and the fleet was steered as EMPTY for that cycle
        (Zone 1: car idled, discharge clamped) — the #875 symptom through a
        different door. A step no battery can make between two reads is
        treated exactly like a dark read: the last valid value is held.

        But a level that PERSISTS is the truth — the sensor may have been
        dark for hours while the pack really did drain — so a rejected level
        is accepted once it has repeated for ``BATTERY_SOC_STEP_CONFIRM_READS``
        consecutive reads. Garbage does not repeat itself; a real level does.

        (#1284) The first read after a start has no last level to compare
        with, and the false 0 % comes when the pack's link comes back, which
        a restart is. So the first level is taken the same way: once it has
        repeated. Until then the SOC is never read, as before the first read.
        The wait has an end: a fleet whose units read far apart, one of them
        dark every other read, gives two averages that never repeat. After
        twice the confirm count of reads the current read is taken, and the
        step check then works from it.
        """
        # (#1169) A level below 0 % is no reading — the rule the fleet
        # average and each battery's own SOC already use.
        if soc_val is not None and soc_val < 0:
            soc_val = None
        if soc_val is None or self._unit_soc_held:
            # (#1285) a unit held by its own step test holds the fleet too
            self._hold_battery_soc(readings)
            return
        last = self._last_valid_soc
        if last is None or (abs(soc_val - last) > BATTERY_SOC_MAX_STEP_PCT
                            and not self._unit_soc_confirmed):
            cand = self._soc_step_candidate
            if cand is not None and abs(soc_val - cand) <= BATTERY_SOC_MAX_STEP_PCT:
                self._soc_step_streak += 1
            else:
                self._soc_step_candidate = soc_val
                self._soc_step_streak = 1
            if last is None:
                self._soc_first_wait_reads += 1
            waited_out = (last is None and self._soc_first_wait_reads
                          >= 2 * BATTERY_SOC_STEP_CONFIRM_READS)
            if (self._soc_step_streak < BATTERY_SOC_STEP_CONFIRM_READS
                    and not waited_out):
                if last is None:
                    log_on_change(
                        _LOGGER, "implausible:soc", logging.DEBUG,
                        "First battery SOC %.0f%% since the start — taken "
                        "once it has repeated for %d reads (#1284)",
                        soc_val, BATTERY_SOC_STEP_CONFIRM_READS,
                    )
                else:
                    log_on_change(
                        _LOGGER, "implausible:soc", logging.WARNING,
                        "Battery SOC %.0f%% -> %.0f%% in one read is not a "
                        "measurement — holding %.0f%% (#902; accepted if the "
                        "level persists for %d reads)",
                        last, soc_val, last, BATTERY_SOC_STEP_CONFIRM_READS,
                    )
                self._hold_battery_soc(readings)
                return
            if self._soc_step_streak < BATTERY_SOC_STEP_CONFIRM_READS:
                log_on_change(
                    _LOGGER, "implausible:soc", logging.WARNING,
                    "No battery SOC repeated in the first %d reads since the "
                    "start — taking %.0f%% (#1284)",
                    self._soc_first_wait_reads, soc_val,
                )
            elif last is not None:
                log_on_change(
                    _LOGGER, "implausible:soc", logging.INFO,
                    "Battery SOC level %.0f%% held for %d reads — accepting "
                    "(#902)", soc_val, self._soc_step_streak,
                )
        self._soc_step_candidate = None
        self._soc_step_streak = 0
        if last is None:
            self._unit_soc_last.update(self._unit_soc_cycle)
        readings.battery_soc = soc_val
        self._last_valid_soc = soc_val

    def _gate_battery_power(self, readings: PowerReadings) -> None:
        """(#902) A battery power no home battery can produce is a dark read.

        22 806 824 W arrived from a 5 kW LUNA on the cycle its modbus link
        came back. Published, it lands in a ``state_class: measurement``
        entity and in every consumer of the balance. Treated here exactly as
        an unreadable sensor: 0.0 with the unavailable flags set, counted as
        dark for #818 (the cycle must not steer) and NOT as a read (so the
        entity says unavailable rather than 0 W). Per-unit entries are
        zeroed the same way, and (#1167) are no reading on their own flag.
        """
        bad = abs(float(readings.battery_power or 0.0)) > BATTERY_POWER_PLAUSIBLE_MAX_W
        for bid, bp in list(readings.batteries.items()):
            if abs(float(getattr(bp, "power_w", 0.0) or 0.0)) > BATTERY_POWER_PLAUSIBLE_MAX_W:
                readings.batteries[bid] = replace(bp, power_w=0.0,
                                                  power_read=False)
                bad = True
        if not bad:
            if self._battery_power_implausible:
                self._battery_power_implausible = False
                log_on_change(
                    _LOGGER, "implausible:battery_power", logging.DEBUG,
                    "Battery power reading plausible again (#902)",
                )
            return
        log_on_change(
            _LOGGER, "implausible:battery_power", logging.WARNING,
            "Battery power %.0f W is not a measurement (bound %.0f W) — "
            "treated as a dark read (#902)",
            float(readings.battery_power or 0.0), BATTERY_POWER_PLAUSIBLE_MAX_W,
        )
        self._battery_power_implausible = True
        readings.battery_power = 0.0
        self._battery_power_missing = True
        self._input_dark["battery"] = self._input_dark.get("battery", 0) + 1
        # (#1186) Only a unit still read keeps the battery read: one
        # impossible value with no such unit is no reading at all — both
        # sides of a two-sensor battery, not one. A fleet rebuilds its total
        # from the units it still reads.
        still_read = any(getattr(bp, "power_read", False) is True
                         for bp in readings.batteries.values())
        self._input_reads["battery"] = (
            max(0, self._input_reads.get("battery", 0) - 1)
            if still_read else 0)

    def _gate_solar_power(self, readings: PowerReadings) -> None:
        """(#988) A solar zero the rest of the balance refutes is a dark read.

        A dropping inverter surfaces in two shapes. ``unavailable`` is
        bridged already — the reference install spent 151 min in it over
        24 h and SEM's own ``solar_power`` lost only 2 — but the same
        dropout also arrives as a hard **0 W**, and 0 W is what night looks
        like, so the grace that catches the first shape never sees the
        second. The zero is then spent: PROD, 19.09 08:24, ``solar=0W
        grid_import=0W battery_discharge=0W | battery_charge=1267W``. A
        house does not charge its battery from nothing; SEM repaired the
        symptom by clamping the residual and kept the false zero in the
        inputs every decision is built on.

        The test is physics, not a threshold on the sensor: what LEAVES the
        house (battery charge + export) minus what enters it other than
        solar (import + battery discharge) is energy only the sun can have
        supplied. Past ``SOLAR_ZERO_REFUTED_W`` of it, the zero is not a
        measurement — counted dark exactly as an unavailable read is
        (#902), so this cycle does not steer (#818) and the entity says
        unavailable rather than publishing a zero it cannot stand behind.

        Deliberately one-directional: it can only refuse a zero, never
        invent a number. What solar WAS during the gap is not knowable
        here, and a held value would be a second producer of it.
        """
        now_mono = float(self._now_monotonic())
        if float(readings.solar_power or 0.0) > 0.0:
            self._last_solar_seen_mono = now_mono
            if self._solar_zero_refuted:
                self._solar_zero_refuted = False
                log_on_change(
                    _LOGGER, "implausible:solar_zero", logging.DEBUG,
                    "Solar reading is a number again (#988)",
                )
            return
        # Only a reading that WAS a number can have stopped being one. Without
        # this, a house with a producer SEM cannot see — a second array, a
        # generator, an AC-coupled battery fed behind its own meter — has its
        # honest zero refuted every time that producer charges the pack. The
        # window is the dark-read grace: the same "how long may a reading be
        # missing" this file already answers everywhere else.
        seen = getattr(self, "_last_solar_seen_mono", None)
        if seen is None or (now_mono - seen) > SENSOR_DARK_READ_GRACE_S:
            return
        battery_w = float(readings.battery_power or 0.0)
        grid_w = float(readings.grid_power or 0.0)
        charge_w, discharge_w = max(0.0, battery_w), max(0.0, -battery_w)
        export_w, import_w = max(0.0, grid_w), max(0.0, -grid_w)
        unexplained_w = (charge_w + export_w) - (import_w + discharge_w)
        if unexplained_w <= SOLAR_ZERO_REFUTED_W:
            return                      # a real zero: night, or fully explained
        log_on_change(
            _LOGGER, "implausible:solar_zero", logging.WARNING,
            "Solar reads 0 W while %.0f W leaves the house with no other "
            "source (battery charge %.0f W + export %.0f W − import %.0f W "
            "− discharge %.0f W) — treated as a dark read, not a "
            "measurement (#988)",
            unexplained_w, charge_w, export_w, import_w, discharge_w,
        )
        self._solar_zero_refuted = True
        self._input_dark["solar"] = self._input_dark.get("solar", 0) + 1
        # (#1186) The refuted zero is the TOTAL, so every solar read is no
        # reading: with two inverters at 0 W, taking one read away left the
        # other, and the total was published as 0 W.
        self._input_reads["solar"] = 0

    def _hold_battery_soc(self, readings: PowerReadings) -> None:
        """The SOC sensor is dark this cycle: hold the last value read so the
        charging logic never sees 0 % during a sensor gap.

        (#875) Before the first successful read there is nothing to hold.
        The field stays 0.0 for the callers that need a number, and
        ``battery_soc_known`` says it is not a measurement — the charger
        path then treats the pack as UNKNOWN (neither a source nor a
        blocker) instead of as empty, which is what a held 0.0 used to
        say for up to a few minutes after every restart."""
        readings.battery_soc_unavailable = True
        if self._last_valid_soc is None:
            readings.battery_soc_known = False
            return
        readings.battery_soc = self._last_valid_soc

    def _read_battery_temperature(self, readings) -> None:
        """(#564) Fill battery_temperature honestly.

        Priority: the configured sensor, else a temperature-class sibling
        on the same device as the battery SOC/power sensor (Fronius & co.
        expose a cell temperature there). NO source → stays None and the
        entity shows *unknown* — the old fabricated 25.0 °C default was
        displayed as a real reading.
        """
        entity = (
            self.config.battery_temperature_sensor
            or self._autodetect_battery_temperature()
        )
        if not entity:
            return
        state = self.hass.states.get(entity)
        if not state or state.state in ("unknown", "unavailable", None):
            return
        # #727 — honour the SOURCE unit. SEM's sensor is °C-native and HA converts
        # it to the user's display unit; a °F source read as °C is wrong by the
        # F→C offset and HA compounds it. None means unreadable → leave unknown.
        celsius = temperature_state_to_celsius(state)
        if celsius is not None:
            readings.battery_temperature = celsius

    def _autodetect_battery_temperature(self) -> Optional[str]:
        """Find a temperature sensor on the battery's own device.

        Cached once found; a miss retries every 5 minutes (source
        integrations load late at boot).
        """
        if self._battery_temp_entity:
            return self._battery_temp_entity
        import time as _time
        now = _time.monotonic()
        if now - self._battery_temp_probe_mono < 300:
            return None
        self._battery_temp_probe_mono = now

        # Reuse the battle-tested hardware detection the dashboard's K-Flow
        # card already relies on (brand-aware battery_temp1 regexes) —
        # ONE source of truth instead of a parallel scan.
        ed = getattr(self, "_energy_dashboard_config", None)
        if ed is None:
            return None
        try:
            from ..hardware_detection import discover_battery_details_from_registry
            details = discover_battery_details_from_registry(self.hass, ed)
        except Exception as e:  # noqa: BLE001 — registry absent in tests
            _LOGGER.debug("Battery temperature autodetect skipped: %s", e)
            return None
        entity = details.get("battery_temp1")
        if entity:
            self._battery_temp_entity = entity
            _LOGGER.info("Battery temperature autodetected: %s", entity)
        return entity

    def _read_inverter_temperature(self, readings) -> None:
        """(#564) Fill inverter_temperature honestly.

        Priority: the configured sensor, else the ``inv_temp`` sibling on the
        inverter's device (brand-aware detection). NO source → stays None and
        the entity shows *unknown*. Previously the system diagram showed the
        BATTERY temperature in the inverter slot (a fabricated ~25 °C).
        """
        entity = (
            self.config.inverter_temperature_sensor
            or self._autodetect_inverter_temperature()
        )
        if not entity:
            return
        state = self.hass.states.get(entity)
        if not state or state.state in ("unknown", "unavailable", None):
            return
        # #727 — honour the SOURCE unit (see _read_battery_temperature). A °F
        # source (US install, or a mislabeled SolarAssistant bridge) read as °C
        # showed a 48 °F reading as 118 °C in the Home view's inverter node.
        celsius = temperature_state_to_celsius(state)
        if celsius is not None:
            readings.inverter_temperature = celsius

    def _autodetect_inverter_temperature(self) -> Optional[str]:
        """Find the inverter temperature sensor via hardware detection.

        Cached once found; a miss retries every 5 minutes (source
        integrations load late at boot). Shares the ``inv_temp`` result from
        the same detection the battery temperature uses.
        """
        if self._inverter_temp_entity:
            return self._inverter_temp_entity
        import time as _time
        now = _time.monotonic()
        if now - self._inverter_temp_probe_mono < 300:
            return None
        self._inverter_temp_probe_mono = now

        ed = getattr(self, "_energy_dashboard_config", None)
        if ed is None:
            return None
        try:
            from ..hardware_detection import discover_battery_details_from_registry
            details = discover_battery_details_from_registry(self.hass, ed)
        except Exception as e:  # noqa: BLE001 — registry absent in tests
            _LOGGER.debug("Inverter temperature autodetect skipped: %s", e)
            return None
        entity = details.get("inv_temp")
        if entity:
            self._inverter_temp_entity = entity
            _LOGGER.info("Inverter temperature autodetected: %s", entity)
        return entity

    def _validate_manual_grid_config(
        self, ed, manual_import: Optional[str], manual_export: Optional[str],
    ) -> None:
        """One-shot sanity checks on explicitly configured grid entities (#461).

        Each finding warns once per install run (keyed per entity / shape):

        * Entity is an ENERGY counter (kWh device-class/unit) — the manual
          fields take POWER sensors; a counter reads as a huge pseudo-watt
          value and swamps ``grid_power = export - import``.
        * Only one side is configured while the Energy Dashboard has BOTH
          flow counters — the missing side reads a hard 0 W, so the grid
          can never show that direction ("always exporting" / "always
          importing").
        """
        for role, eid in (("import", manual_import), ("export", manual_export)):
            if not eid or eid in self._manual_grid_config_warned:
                continue
            state = self.hass.states.get(eid)
            if state is None:
                continue  # unavailability is handled by _read_sensor/Repairs
            unit = normalize_unit(state)
            device_class = state.attributes.get("device_class")
            # #641 — GWh joins the list for free by asking units.py instead of
            # re-listing the suffixes here.
            if device_class == "energy" or is_energy_unit(state):
                self._manual_grid_config_warned.add(eid)
                _LOGGER.warning(
                    "grid_%s_power_entity is set to %s, which is an ENERGY "
                    "counter (%s) — this field takes a POWER sensor (W/kW). "
                    "The computed grid power will be wrong until this is "
                    "fixed in the SEM config. (#461)",
                    role, eid, unit or device_class,
                )
        one_sided = bool(manual_import) != bool(manual_export)
        if (
            one_sided
            and "__one_sided__" not in self._manual_grid_config_warned
            and getattr(ed, "grid_import_energy", None)
            and getattr(ed, "grid_export_energy", None)
        ):
            self._manual_grid_config_warned.add("__one_sided__")
            missing = "grid_export_power_entity" if manual_import else "grid_import_power_entity"
            _LOGGER.warning(
                "Only one manual grid power entity is configured (%s is "
                "missing) while the Energy Dashboard tracks BOTH import and "
                "export. The missing side always reads 0 W, so SEM can never "
                "see that flow direction — the energy flow will look stuck "
                "on one side. Configure both entities (or neither). (#461)",
                missing,
            )

    @staticmethod
    def _counter_deltas(
        prev_a: Optional[float], prev_b: Optional[float],
        new_a: float, new_b: float,
    ) -> Optional[tuple]:
        """Delta pair for a counter couple, with the reset guard (#476).

        Single home for the counter-reset threshold (#485 K4 — the
        grid voter, the per-battery voter, and the manual-grid audit
        each hand-rolled this with the same magic number). Some
        inverters (Growatt) reset daily counters at midnight, and the
        two counters can reset in DIFFERENT cycles — a negative delta
        on either side means BOTH deltas are garbage this cycle (the
        surviving side could still cast a wrong vote). Returns ``None``
        on a reset; the caller re-baselines and sits the cycle out.
        """
        if prev_a is None or prev_b is None:
            return None
        delta_a = new_a - prev_a
        delta_b = new_b - prev_b
        if delta_a < -0.001 or delta_b < -0.001:
            return None
        return delta_a, delta_b

    def _sum_counter_states(self, entity_ids: list) -> Optional[float]:
        """Sum energy-counter states IN kWh; ``None`` when any is unreadable.

        Partial sums are worse than no judgement — one missing tariff
        counter mid-cycle would look like a counter reset.

        (#947 review) The unit conversion is not cosmetic. This used to sum
        ``float(state.state)`` raw while the POWER side was normalised to watts
        by ``_read_sensor``, so a Wh counter (real hardware — #551) put the two
        sides 1000x apart. For the sign voter that only compares DIRECTIONS,
        scale never mattered; the #947 corroborator compares MAGNITUDES, and a
        Wh install would have failed every window forever and been left
        reporting no grid power — a regression on an install that worked.
        """
        total = 0.0
        for eid in entity_ids:
            state = self.hass.states.get(eid)
            if not state or state.state in ("unknown", "unavailable"):
                return None
            kwh = energy_state_to_kwh(state, default=None)
            if kwh is None:
                return None
            total += kwh
        return total

    def _audit_split_pair(
        self, pair_id: str, label: str,
        a_w: float, a_entity, b_w: float, b_entity,
    ) -> None:
        """Observe-only exclusivity check on a split sensor pair (#661).

        Called at each netting site with the two RAW, always-positive sides.
        Argument order is the netting order: ``a_w`` is the side SUBTRACTED and
        ``b_w`` the side added, so ``b_w - a_w`` in the log is the exact scalar
        the caller is about to store (import→export for grid,
        discharge→charge for battery — both SEM convention).

        One meter cannot import and export at the same instant; one battery
        cannot charge and discharge at the same instant. Sustained
        both-sides-active means swapped roles, a stale sensor, or two sensors
        pointed at different hardware — and the netted result (≈0 W) is
        indistinguishable from a genuinely balanced house, which is why this
        has to be judged here rather than downstream.

        Observe-only: SEM does not re-net or re-role anything on the strength
        of it. It raises a flag (surfaced in the perception trace) and logs one
        WARNING naming both entities; recovery and any later episode are
        reported at INFO so an intermittent pair doesn't go dark.
        """
        self._split_pair_seen.add(pair_id)
        audit = self._split_pair_audits.get(pair_id)
        # (#1205) an id is a place (``b<N>``); another pair at it starts anew
        sensors = getattr(self, "_split_pair_sensors", None)
        if sensors is None:
            sensors = self._split_pair_sensors = {}
        if sensors.get(pair_id) != (a_entity, b_entity):
            sensors[pair_id] = (a_entity, b_entity)
            audit = None
        if audit is None:
            audit = SplitSensorExclusivityAudit()
            self._split_pair_audits[pair_id] = audit

        verdict = audit.update(a_w, b_w)
        if verdict == "warn":
            _LOGGER.warning(
                "%s: both sides of the split pair are reporting power at once "
                "(%s=%.0fW, %s=%.0fW) for %d consecutive cycles. One meter "
                "cannot do both — check that the two sensors are not swapped, "
                "stale, or pointed at different hardware. SEM nets them to "
                "%.0fW, which is indistinguishable from a genuinely quiet "
                "one (#661).",
                label, a_entity, a_w, b_entity, b_w, audit.votes, b_w - a_w,
            )
        elif verdict == "reflag":
            # Already warned once this lifetime. Still say something — a pair
            # that keeps coming back is the case a warn-once detector would
            # otherwise go dark on (#661).
            _LOGGER.info(
                "%s: split pair is contradicting again (%s=%.0fW, %s=%.0fW) — "
                "episode %d (#661).",
                label, a_entity, a_w, b_entity, b_w, audit.episodes,
            )
        elif verdict == "clear":
            _LOGGER.info(
                "%s: split pair is exclusive again (%s=%.0fW, %s=%.0fW) (#661).",
                label, a_entity, a_w, b_entity, b_w,
            )

    def _audit_manual_grid_sign(self, grid_power: float, ed) -> None:
        """Observe-only cross-check of the manual grid sign (#461).

        The Energy Dashboard's import/export counters are ground truth for
        flow DIRECTION. Under SEM convention (negative = import), the
        import counter growing while the manual-computed ``grid_power`` is
        positive (or export growing while it's negative) means the manual
        entities are assigned in swapped roles — or the wrong sensors
        entirely. Five consecutive contradictions set
        ``_manual_grid_mismatch`` (surfaced as ``diag_grid_manual_mismatch``)
        and log one WARNING naming the configured entities.

        Observe-only by design: manual config is explicit user intent, so
        SEM never silently re-flips it — it makes the misconfiguration loud
        instead.

        Delegates to ``_manual_grid_audit`` (CounterCorrelationAudit).
        Counter-A = import (rising ↔ grid_power < 0 under SEM convention,
        i.e. ``positive_power_means_a=False`` since positive = export).
        """
        # Sum across the counter LISTS when present — Dutch dual-tariff
        # DSMR meters split each direction into tarief 1 + tarief 2
        # counters; judging from one tariff's counter alone leaves the
        # audit blind during the other tariff's hours.
        import_entities = (
            list(getattr(ed, "grid_import_energy_list", None) or [])
            or ([ed.grid_import_energy] if getattr(ed, "grid_import_energy", None) else [])
        )
        export_entities = (
            list(getattr(ed, "grid_export_energy_list", None) or [])
            or ([ed.grid_export_energy] if getattr(ed, "grid_export_energy", None) else [])
        )
        if not import_entities or not export_entities:
            return
        if abs(grid_power) < 100:
            return  # too little flow to judge direction
        import_val = self._sum_counter_states(import_entities)
        export_val = self._sum_counter_states(export_entities)
        if import_val is None or export_val is None:
            return

        # counter-A = import, counter-B = export.
        # positive_power_means_a=False: grid_power > 0 means export (B rising).
        signal = self._manual_grid_audit.update(
            import_val, export_val,
            positive_power_means_a=False,
            power_positive=grid_power > 0,
            counter_deltas_fn=self._counter_deltas,
        )
        if signal == "clear":
            _LOGGER.info(
                "Manual grid entities agree with the Energy Dashboard "
                "counters again — clearing the mismatch flag."
            )
        elif signal == "warn":
            # Reconstruct the human-readable context for the warning.
            manual_says_export = grid_power > 0
            # Which counter was rising at the moment the threshold was crossed?
            # We can infer from the current baselines vs prior: the audit has
            # already updated the baselines, so we re-derive the direction from
            # the last delta pair.  Instead, derive from the power sign to avoid
            # re-computing: if manual_says_export but audit fired, the import
            # counter must have been rising.
            _LOGGER.warning(
                "Manual grid power entities CONTRADICT the Energy "
                "Dashboard counters for 5+ cycles: SEM computes %s "
                "(grid_power=%.0f W) while the %s counter is the one "
                "increasing. grid_import_power_entity=%s / "
                "grid_export_power_entity=%s are most likely SWAPPED "
                "(or point at the wrong meters). SEM does not override "
                "manual config — fix the two fields in the SEM config. "
                "(#461)",
                "EXPORT" if manual_says_export else "IMPORT",
                grid_power,
                "import" if manual_says_export else "export",
                self._raw_config.get("grid_import_power_entity"),
                self._raw_config.get("grid_export_power_entity"),
            )

    def _audit_autodetect_grid_sign(self, grid_power: float, ed,
                                    flipped: bool = False) -> None:
        """Observe-only post-lock contradiction check for the auto-detected grid sign (#589).

        Mirrors ``_audit_manual_grid_sign`` exactly but targets the auto/
        counter/solar/restored lock path (i.e. NOT the manual entity override).
        Five consecutive contradictions set ``_grid_sign_lock_contradiction``
        (surfaced as ``diag_grid_sign_contradiction``) and log one WARNING.

        Observe-only by design: never re-flips the sign — makes a wrong
        lock loud instead.

        Delegates to ``_grid_sign_audit`` (CounterCorrelationAudit).
        Counter-A = import; positive_power_means_a=False (positive = export).
        """
        import_entities = (
            list(getattr(ed, "grid_import_energy_list", None) or [])
            or ([ed.grid_import_energy] if getattr(ed, "grid_import_energy", None) else [])
        )
        export_entities = (
            list(getattr(ed, "grid_export_energy_list", None) or [])
            or ([ed.grid_export_energy] if getattr(ed, "grid_export_energy", None) else [])
        )
        if not import_entities or not export_entities:
            return
        if abs(grid_power) < 100:
            return
        import_val = self._sum_counter_states(import_entities)
        export_val = self._sum_counter_states(export_entities)
        if import_val is None or export_val is None:
            return

        audit = self._grid_sign_audit
        signal = audit.update(
            import_val, export_val,
            positive_power_means_a=False,
            power_positive=grid_power > 0,
            counter_deltas_fn=self._counter_deltas,
            # (#1525) counters replay in bursts right after a start (#487):
            # nothing is dropped or confirmed on those samples
            weight=0.0 if self._sign_vote_warmup > 0 else abs(grid_power),
        )
        grid_sensor = (self._grid_source_key or "").partition(":")[2]
        self._counters_judge_held(
            f"grid:{self._grid_source_key}", audit, bool(self._grid_sign_inverted),
            grid_declared_kind(ed, grid_sensor),
            flipped or bool(self._raw_config.get("grid_sign_invert")),
            self._GRID_SIGN_MIN_SAMPLES, self._GRID_SIGN_MIN_CONFIDENCE)
        if not audit.flagged:
            self._grid_audit_repair = None      # (#1525) the two agree again
        elif audit.contradiction_is_clear(
                self._GRID_SIGN_MIN_SAMPLES, self._GRID_SIGN_MIN_CONFIDENCE):
            self._act_on_grid_contradiction(
                (import_entities if grid_power > 0 else export_entities)[0],
                flipped)
        if signal == "clear":
            _LOGGER.info(
                "Auto-detected grid sign now agrees with the Energy Dashboard "
                "counters again — clearing the grid sign contradiction flag. (#589)"
            )
        elif signal == "warn":
            lock_says_export = grid_power > 0
            _LOGGER.warning(
                "Auto-detected grid sign CONTRADICTS the Energy Dashboard "
                "counters for 5+ cycles: SEM computes %s (grid_power=%.0f W) "
                "while the %s counter is the one increasing. The locked "
                "grid sign convention may be wrong. Use the 'Fix grid sign' "
                "button in the SEM Config tab to correct it. (#589)",
                "EXPORT" if lock_says_export else "IMPORT",
                grid_power,
                "import" if lock_says_export else "export",
            )

    def _reads_per_battery(self, ed, readings) -> bool:
        """(#1210) Whether this read signs each battery on its own (#404).

        One rule for the read and its audit: two or more batteries, each read
        this cycle. The audit asked which lock was saved instead, so a home
        that added a second battery kept the one-battery check of its old lock.
        """
        if ed is None or readings is None:
            return False
        n_units = len(battery_units(ed))
        return n_units >= 2 and len(readings.batteries) == n_units

    def _battery_lock_bids(self, ed, per_battery: bool) -> frozenset:
        """(#1210) The battery ids whose sign lock a read applies.

        Each combined battery's own (``b1`` …) when the read signs each
        battery, else the one-battery lock. A two-sensor battery's id has
        none: it is never sign-flipped (#553).
        """
        if not per_battery:
            return frozenset({self._FLEET_BID})
        return frozenset(f"b{idx + 1}" for idx in range(
            len(getattr(ed, "battery_power_list", None) or [])))

    def _audit_battery_sign_lock(self, battery_power: float, ed, readings=None) -> None:
        """Observe-only post-lock contradiction check for the battery sign (#589, #647).

        Compares the sign-corrected battery power against which Energy
        Dashboard energy counter (charge vs discharge) is rising.

        SEM convention (from types.py):
          battery_power > 0  → charging    → charge counter should be rising
          battery_power < 0  → discharging → discharge counter should be rising

        Two install shapes, one check each — picked by how this cycle READ
        the battery (``_reads_per_battery``, the read's own rule), so the
        locks checked are the ones the read applies. Picking by which lock
        is saved checked an old one-battery lock on a home that had added a
        second battery, and never its b1/b2 locks (#1210):

        * **single / combined battery** — the ``__fleet__`` lock, when set:
          the summed counters are audited against the summed power, as in
          #589. With one battery read from its own sensor, its own counters
          (#1193). A battery read as a two-sensor pair takes no lock (#1215),
          so it has none to audit.
        * **per-battery mode** — each combined unit locks its OWN ``b<N>``
          sign. So each unit is audited against its own counters
          (``unit_energy_counters``, #1193). Entry idx of the counter lists
          can be another battery's: they hold the two-sensor batteries too,
          in dashboard order.
          Summing here would have been worse than useless: one unit signed
          wrong and one signed right cancel to ≈0 W and get skipped as "idle".

        Two-sensor pair units (#553) are never sign-flipped — their direction
        is declared by the user in the Energy Dashboard — so they have no lock
        to contradict and are not audited.

        An audit this read does not run is dropped (#1210): nothing feeds it
        again, so a flag it raised would stay on. The lock itself stays saved.

        Observe-only by design: never re-flips the sign. Uses its own baselines
        so the voter's ``_battery_charge_baseline`` is never disturbed.
        """
        per_battery = self._reads_per_battery(ed, readings)
        run = self._battery_lock_bids(ed, per_battery)
        if not per_battery and self._battery_read_is_pair:
            run = frozenset()          # (#1215) a pair read takes no lock
        for bid in set(self._battery_sign_audits) - run:
            del self._battery_sign_audits[bid]

        if not per_battery:
            alone_from = getattr(self, "_battery_alone_from", None)
            # (#1525) a direction set in the Energy settings is checked too
            # (#1520) …and a sign under doubt (its flag raised, its lock
            # dropped to be learned again): agreement must be able to clear it
            if not run or not (
                    self._battery_sign_detected.get(self._FLEET_BID)
                    or self.battery_sign_declared(alone_from) is not None
                    or getattr(self._battery_sign_audits.get(self._FLEET_BID),
                               "flagged", False)):
                return
            own = self._one_battery_own_counters(ed)       # (#1193)
            if own is not None:
                charge_entities = [own[0]] if own[0] else []
                discharge_entities = [own[1]] if own[1] else []
            else:
                charge_entities = (
                    list(getattr(ed, "battery_charge_energy_list", None) or [])
                    or ([ed.battery_charge_energy] if getattr(ed, "battery_charge_energy", None) else [])
                )
                discharge_entities = (
                    list(getattr(ed, "battery_discharge_energy_list", None) or [])
                    or ([ed.battery_discharge_energy] if getattr(ed, "battery_discharge_energy", None) else [])
                )
            self._run_battery_sign_audit(
                self._FLEET_BID, battery_power, charge_entities, discharge_entities,
                sensor=alone_from or getattr(ed, "battery_power", None),
                flipped=self._battery_flip_on(len(battery_units(ed)), ed),
            )
            return

        # Per-battery mode: audit each combined unit against its own counters.
        for idx, entity in enumerate(getattr(ed, "battery_power_list", None) or []):
            bid = f"b{idx + 1}"
            if not (self._battery_sign_detected.get(bid)
                    or self.battery_sign_declared(entity) is not None
                    or getattr(self._battery_sign_audits.get(bid),
                               "flagged", False)):
                continue
            bp = readings.batteries.get(bid)
            if bp is None:
                continue
            # (#1193) its own counters, as the sign check above used
            charge, discharge = unit_energy_counters(ed, entity) or (None, None)
            if not charge or not discharge:
                continue
            self._run_battery_sign_audit(
                bid, bp.power_w, [charge], [discharge], sensor=entity,
                flipped=entity in self._flipped_units(ed))

    def _run_battery_sign_audit(
        self, bid: str, power_w: float, charge_entities: list, discharge_entities: list,
        sensor: Optional[str] = None, flipped: bool = False,
    ) -> None:
        """One cycle of the battery counter-correlation audit for one bid (#647).

        Counter-A = charge; ``positive_power_means_a=True`` (positive = charging).
        Five consecutive contradictions raise this bid's flag (surfaced through
        the perception health surface) and log one WARNING.

        (#1520) It no longer only watches. When the contradiction is as clear
        as a lock needs (``contradiction_is_clear``), ``_act_on_battery_
        contradiction`` drops a learned lock once, or raises the Repair.
        """
        if abs(power_w) < 100:
            return
        if not charge_entities or not discharge_entities:
            return

        charge_val = self._sum_counter_states(charge_entities)
        discharge_val = self._sum_counter_states(discharge_entities)
        if charge_val is None or discharge_val is None:
            return

        label = "" if bid == self._FLEET_BID else f" [{bid}]"
        audit = self._battery_audit_for(bid)
        signal = audit.update(
            charge_val, discharge_val,
            positive_power_means_a=True,
            power_positive=power_w > 0,
            counter_deltas_fn=self._counter_deltas,
            # (#1525) not on the counter bursts right after a start (#487)
            weight=0.0 if self._sign_vote_warmup > 0 else abs(power_w),
        )
        self._counters_judge_held(
            sensor or "", audit, bool(self._battery_sign_inverted.get(bid)),
            battery_declared_kind(self._energy_dashboard_config, sensor), flipped,
            self._BATTERY_SIGN_MIN_SAMPLES, self._BATTERY_SIGN_MIN_CONFIDENCE)
        if not audit.flagged:
            audit.repair = None         # (#1525) the two agree again
        elif audit.contradiction_is_clear(
                self._BATTERY_SIGN_MIN_SAMPLES, self._BATTERY_SIGN_MIN_CONFIDENCE):
            self._act_on_battery_contradiction(
                bid, audit, sensor,
                (discharge_entities if power_w > 0 else charge_entities)[0],
                flipped)
        if signal == "clear":
            _LOGGER.info(
                "Battery sign%s now agrees with the Energy Dashboard "
                "counters again — clearing the battery sign contradiction flag. (#589)",
                label,
            )
        elif signal == "warn":
            power_says_charging = power_w > 0
            _LOGGER.warning(
                "Battery sign%s CONTRADICTS the Energy Dashboard counters "
                "for 5+ cycles: SEM computes battery_power=%.0f W (%s) "
                "while the %s counter (%s / %s) is the one increasing. "
                "The locked battery sign convention may be wrong. Use "
                "'Reset sign detection' in the SEM Config tab to clear "
                "the lock and re-learn it. (#589)",
                label,
                power_w,
                "CHARGING" if power_says_charging else "DISCHARGING",
                "discharge" if power_says_charging else "charge",
                charge_entities[0],
                discharge_entities[0],
            )

    def _act_on_grid_contradiction(self, counter: str, flipped: bool) -> bool:
        """(#1520, #1525) The counters clearly contradict the grid sign: the
        grid's twin of ``_act_on_battery_contradiction``. True when the
        learned lock was dropped.

        Nothing is done where the sign is not learned: the user's flip, a
        meter whose model sets it (#1294). The lock's sign stays the start value while solar and the
        counters judge it again; the brand default is not asked again (it
        is what the counters just contradicted)."""
        if flipped or getattr(self, "_grid_audit_repair", None):
            return False
        kind, _, sensor = (self._grid_source_key or "").partition(":")
        if self.grid_sign_declared() is not None:
            self._grid_audit_repair = (_ri.SIGN_DECLARED_DISAGREES, sensor, counter)
            _LOGGER.warning(
                "Grid sign: the Energy settings set the direction of %s, and "
                "the kWh counters show the opposite (%s is the one going up). "
                "SEM follows the Energy settings and changes nothing. (#1525)",
                sensor, counter)
            return False
        if (kind not in ("combined", "sum") or not self._grid_sign_detected
                or self.grid_sign_fixed() is not None):
            return False
        sensor = sensor.replace("+", ", ")
        if self._declared_held.pop(f"grid:{self._grid_source_key}", None) is not None:
            _LOGGER.warning(
                "Grid sign: the kWh counters confirm the direction the Energy "
                "settings set for %s. SEM drops the opposite sign it had "
                "learned and follows the settings. (#1525)", sensor)
            self._forget_grid_lock()
            return True
        if self._relearned_lately("grid"):
            self._grid_audit_repair = (_ri.SIGN_LEARNED_UNSURE, sensor, counter)
            _LOGGER.warning(
                "Grid sign: the kWh counters contradict the sign of %s again "
                "within a day of learning it again. SEM does not turn it a "
                "second time. (#1520)", sensor)
            return False
        self._sign_relearned_at["grid"] = float(self._now_wall())
        _LOGGER.warning(
            "Grid sign: the kWh counters clearly contradict the learned sign "
            "of %s (%s is the one going up). SEM drops the learned sign and "
            "learns it again, once. (#1520)", sensor, counter)
        kept, audit = self._grid_sign_inverted, self._grid_sign_audit
        self._forget_grid_lock()
        self._grid_sign_inverted = kept
        self._brand_seed_done = True
        self._grid_guess_done = True
        # the flag stays raised until the sign learned again agrees
        audit.recent.clear()
        self._grid_sign_audit = audit
        return True

    def _relearned_lately(self, key: Optional[str]) -> bool:
        """(#1520) Did the counter audit drop this sensor's lock within the
        last day? The time is saved, so a restart does not start the day
        again (each sensor swap of #1520 was a restart)."""
        at = (getattr(self, "_sign_relearned_at", None) or {}).get(key or "")
        if at is None:
            return False
        age = float(self._now_wall()) - at
        return 0 <= age < self.SIGN_RELEARN_HOLD_S

    def _act_on_battery_contradiction(
            self, bid: str, audit, sensor: Optional[str], counter: str,
            flipped: bool) -> None:
        """(#1520, #1525) The counters clearly contradict this battery's sign.

        * The user turned it by hand: nothing automatic touches it. If the
          Energy settings fix the direction too, the Repair says the two
          disagree (``_sync_sign_repairs`` raises it from the settings alone).
        * The Energy settings fix the direction: SEM follows them and says
          so in a Repair. It does not turn the sign.
        * SEM learned it: the lock is dropped and learned again, once. Its
          sign stays the start value, so nothing reads differently before
          the counters have voted again. A second contradiction within a
          day raises the Repair instead: no second turn.
        """
        if flipped or getattr(audit, "repair", None):
            return
        if self.battery_sign_declared(sensor) is not None:
            audit.repair = (_ri.SIGN_DECLARED_DISAGREES, sensor, counter)
            _LOGGER.warning(
                "Battery sign: the Energy settings set the direction of %s, "
                "and its kWh counters show the opposite (%s is the one going "
                "up). SEM follows the Energy settings and changes nothing. "
                "(#1525)", sensor, counter)
            return
        if not self._battery_sign_detected.get(bid):
            return
        if self._declared_held.pop(sensor or "", None) is not None:
            _LOGGER.warning(
                "Battery sign: the kWh counters confirm the direction the "
                "Energy settings set for %s. SEM drops the opposite sign it "
                "had learned and follows the settings. (#1525)", sensor)
            self._forget_battery_sign(bid, sensor)
            return
        if self._relearned_lately(sensor):
            audit.repair = (_ri.SIGN_LEARNED_UNSURE, sensor, counter)
            _LOGGER.warning(
                "Battery sign: the kWh counters contradict the sign of %s "
                "again within a day of learning it again. SEM does not turn "
                "it a second time. (#1520)", sensor)
            return
        if sensor:
            self._sign_relearned_at[sensor] = float(self._now_wall())
        _LOGGER.warning(
            "Battery sign: the kWh counters clearly contradict the learned "
            "sign of %s (%s is the one going up). SEM drops the learned sign "
            "and learns it again from the counters, once. (#1520)",
            sensor or bid, counter)
        self._judge_battery_sign_again(bid)
        # The flag stays raised until the sign learned again agrees with the
        # counters: the doubt is not over yet. Its evidence starts again.
        audit.recent.clear()
        self._battery_sign_audits[bid] = audit

    def _sync_sign_repairs(self, ed, readings=None) -> None:
        """(#1525) Raise and clear the sign Repairs: one per sensor whose
        direction is in doubt, cleared when the doubt ends.

        Two sources. A counter audit that acted leaves its story on itself
        (``repair``), and loses it when the two agree again or the audit
        goes. And a direction set in the Energy settings that the user also
        turned in SEM is said from those two settings alone. A reader's first
        look clears what the reader before it left (class 84).
        """
        fleet = self._FLEET_BID
        want: Dict[str, tuple] = {}
        try:
            per_battery = self._reads_per_battery(ed, readings)
            if per_battery:
                units = [(f"b{i + 1}", e, e in self._flipped_units(ed))
                         for i, e in enumerate(
                             getattr(ed, "battery_power_list", None) or [])]
            else:
                alone = getattr(self, "_battery_alone_from", None)
                units = [(fleet, alone, self._battery_flip_on(
                    len(battery_units(ed)), ed))] if alone else []
            for bid, sensor, flipped in units:
                unit = "battery" if bid == fleet else f"battery_{bid}"
                story = getattr(self._battery_sign_audits.get(bid), "repair", None)
                if flipped and self.battery_sign_declared(sensor) is not None:
                    story = (_ri.SIGN_DECLARED_TURNED, sensor, None)
                if self._declared_held.get(sensor) and not flipped:
                    story = (_ri.SIGN_COUNTERS_WIN, sensor, None)
                if story:
                    want[unit] = story
            story = getattr(self, "_grid_audit_repair", None)
            grid_sensor = (self._grid_source_key or "").partition(":")[2]
            if (self.grid_sign_declared() is not None
                    and self.grid_sign_decision().flip):
                story = (_ri.SIGN_DECLARED_TURNED, grid_sensor, None)
            if (self._declared_held.get(f"grid:{self._grid_source_key}")
                    and self.grid_sign_decision().source == "lock"
                    and not self.grid_sign_decision().flip):
                story = (_ri.SIGN_COUNTERS_WIN, grid_sensor, None)
            if story:
                want["grid"] = story
        except Exception:  # noqa: BLE001 — a Repair never costs a power read
            _LOGGER.debug("sign Repair sync failed", exc_info=True)
            return
        held = getattr(self, "_sign_repairs", None)
        if held is None:
            held = self._sign_repairs = {}
        if not getattr(self, "_sign_repairs_reconciled", False):
            self._sign_repairs_reconciled = True
            _ri.clear_other_sign_directions(self.hass, want)
        for unit in [u for u in held if u not in want]:
            del held[unit]
            _ri.clear_sign_direction(self.hass, unit)
        for unit, story in want.items():
            if held.get(unit) != story:
                held[unit] = story
                _ri.raise_sign_direction(
                    self.hass, unit, story[0], sensor=story[1], counter=story[2])

    # With healthy two-sided any-device picks held, re-scan only every
    # N cycles for the same-device upgrade case (#485 H3). At the
    # default ~10s update interval this is one scan per ~5 minutes.
    _SPLIT_GRID_UPGRADE_SCAN_CYCLES = 30

    def _split_grid_scan_due(self, disc: dict) -> bool:
        """Whether the full split-grid sensor scan is worth running (#485 H3).

        The scan iterates every sensor state + does registry lookups;
        running it per cycle just to discard the result (the adopt gate
        refuses healthy held picks) wasted the work on every update.
        Scan every cycle while a side is missing or a held pick is
        unavailable (the adoption / recovery paths), otherwise only
        periodically for the same-device upgrade chance.
        """
        if not disc.get("import") and not disc.get("export"):
            return True  # nothing held → scan every cycle (#166)
        if self._declared_rows_waiting:
            return True  # (#1296) a declared row may still be loading
        if not disc.get("import") or not disc.get("export"):
            # One side held, other missing (#485 H2): keep looking for
            # the late-loading side, but at ~1-min cadence — systems
            # that genuinely lack one sensor would otherwise pay the
            # full scan every cycle forever.
            countdown = disc.get("one_sided_scan_countdown", 0) - 1
            if countdown <= 0:
                disc["one_sided_scan_countdown"] = 6
                return True
            disc["one_sided_scan_countdown"] = countdown
            return False
        for side in ("import", "export"):
            state = self.hass.states.get(disc[side])
            if state is None or state.state in ("unavailable", "unknown"):
                return True  # recovery path — re-discover now
        countdown = disc.get("upgrade_scan_countdown", 0) - 1
        if countdown <= 0:
            disc["upgrade_scan_countdown"] = self._SPLIT_GRID_UPGRADE_SCAN_CYCLES
            return True
        disc["upgrade_scan_countdown"] = countdown
        return False

    def _should_adopt_split_grid_picks(self, disc: dict, new_confidence) -> bool:
        """Gate adopting freshly discovered split-grid picks (#461).

        Any-device discovery pattern-matches over ``hass.states.async_all``,
        whose iteration order isn't contractual — re-running it every cycle
        and adopting the result unconditionally let the import/export
        assignment swap mid-run, inverting the computed grid sign. Adopt
        only when:

        * we hold no import pick yet (initial discovery / late-loading
          DSMR meter, #166), or
        * the new match is ``same-device`` (deterministic — locks
          permanently at the call site), or
        * a currently held pick has gone unavailable (sensor renamed or
          integration reloaded — re-discovery is the recovery path).

        Otherwise the held picks win: stability over freshness.
        """
        if not disc.get("import"):
            return True
        # (#1189 review) A pair its integration declares on the counters' own
        # device is as certain as a same-device name match — and the only
        # answer a Dutch or German DSMR meter gives once it appears late.
        if new_confidence in ("same-device", "declared"):
            return True
        for side in ("import", "export"):
            eid = disc.get(side)
            if not eid:
                continue
            state = self.hass.states.get(eid)
            if state is None or state.state in ("unavailable", "unknown"):
                return True
        return False

    def _declared_split_grid_power(
        self, ed, counter: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """(#947) The grid meters this install's integrations DECLARE.

        The #915 roster reads each integration's OWN repository and records
        what it calls things — ``growatt_modbus`` declares
        ``grid_import_power``/``grid_export_power``, ``senec`` declares
        ``grid_imported_power``/``grid_exported_power``. That is evidence of a
        different kind from a substring of an entity_id: it is the integration
        author's semantic label, matched on ``translation_key`` (or a
        ``unique_id`` segment), never on the entity_id the user renamed.

        A forecast integration declares no grid role at all, so the #947
        collision — ``power_production`` matching a solar forecast's
        ``power_production_now`` — cannot arise on this tier. It is a narrow
        tier on purpose: only a minority of roster rows carry vocabulary, and
        everything it does not answer falls through to the name patterns,
        which must still earn their place against the counters.

        Returns ``(import_entity, export_entity, on_grid_device)``. The third
        value is the DEVICE question, kept separate from the naming one:
        declaring a grid meter says the entity measures a grid, not that it
        measures THIS install's grid connection. A Senec battery retrofitted
        behind an existing DSMR meter declares both halves and sits on another
        device from the Energy Dashboard's counters, and its grid-tie point is
        not the utility meter's. So a declared pick that cannot show device
        affinity is still a strong CANDIDATE and still goes through the
        corroboration window (#947 review — it was trusted unconditionally,
        which reopened the very risk this issue closed, one tier up).
        """
        try:
            from ..hardware_detection import (
                roster_role_vocab as _vocab,
                _entry_matches_declared as _matches,
                registry_unit as _unit_of,
            )
            registry = er.async_get(self.hass)
        except Exception as e:  # noqa: BLE001 — no roster, no verdict
            _LOGGER.debug("Declared grid-meter lookup unavailable: %s (#947)", e)
            return None, None

        wanted = {"grid_import_power": None, "grid_export_power": None}
        self._declared_rows_waiting = False
        # (#1240) The counters' UNIT, not only their device: DSMR Reader's
        # sensors have no device, and its pair and counters come from one
        # config entry. ``registry_unit`` is the card's answer too.
        # (#1241) ``counter`` names the meter asked about; the first by default.
        grid_device_id = self._get_unit_for_entity(
            counter or getattr(ed, "grid_import_energy", None))
        # Deterministic order (#485 H6): the registry's iteration order is not
        # contractual, and first-match-wins over an unsorted scan could swap
        # which sensor plays import vs export between restarts.
        entries = sorted(
            (e for e in registry.entities.values()
             if str(getattr(e, "entity_id", "")).startswith("sensor.")),
            key=lambda e: e.entity_id,
        )
        best: dict[str, tuple] = {}
        for entry in entries:
            platform = str(getattr(entry, "platform", "") or "")
            if not platform:
                continue
            for role in wanted:
                body = _vocab(platform, role)
                if not body["keys"]:
                    continue
                if _matches(entry, body["keys"], body["exact_only"]) is None:
                    continue
                if not self._declared_row_readable(entry):
                    if self._restored_row_still_loading(entry):
                        self._declared_rows_waiting = True
                    continue
                # A declared entity on the grid counter's own device outranks
                # a declared entity elsewhere — same brand, two inverters.
                same_device = bool(
                    grid_device_id and _unit_of(entry) == grid_device_id)
                rank = (1 if same_device else 0,)
                if role not in best or rank > best[role][0]:
                    best[role] = (rank, entry.entity_id)
        imp = best.get("grid_import_power")
        exp = best.get("grid_export_power")
        # Affinity is claimed only when EVERY side SEM resolved sits on the
        # grid counter's device — a mixed pair is not evidence about the pair.
        sides = [x for x in (imp, exp) if x]
        on_grid_device = bool(sides) and all(x[0][0] == 1 for x in sides)
        return (imp[1] if imp else None,
                exp[1] if exp else None,
                on_grid_device)

    def _restored_row_still_loading(self, entry) -> bool:
        """(#1296, #925) A row HA restored at start is could-not-ask, not a
        dead row, until SENSOR_DARK_READ_GRACE_S has passed since the first
        such row was seen. True while the declared tier should ask again."""
        if getattr(entry, "disabled_by", None) is not None:
            return False
        attrs = getattr(self.hass.states.get(entry.entity_id), "attributes", None)
        if not (isinstance(attrs, Mapping) and attrs.get("restored") is True):
            return False
        now = float(self._now_monotonic())
        if self._declared_wait_since is None:
            self._declared_wait_since = now
        if now - self._declared_wait_since <= SENSOR_DARK_READ_GRACE_S:
            return True
        _LOGGER.debug(
            "Declared grid row %s is still restored after %d s — treated as "
            "a dead row (#1296)", entry.entity_id, SENSOR_DARK_READ_GRACE_S)
        return False

    def _declared_row_readable(self, entry) -> bool:
        """(#1189 review) A row SEM can never read is not a meter: a disabled
        entity, or one HA only RESTORED because its integration did not set
        it up (a disabled or failing config entry). Taken as declared, it
        ends the search before the name tier can find the meter that works.
        A row with no state yet still counts — at a cold start the registry
        answers before the meter has loaded."""
        if getattr(entry, "disabled_by", None) is not None:
            return False
        live = self.hass.states.get(entry.entity_id)
        attrs = getattr(live, "attributes", None)
        return not (isinstance(attrs, Mapping) and attrs.get("restored") is True)

    def _discover_split_grid_power(
        self, ed, counter: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Discover separate import/export power sensors for setups without combined grid power.

        Supported naming patterns:
        - Growatt: *_import_from_grid / *_export_to_grid
        - Growatt TLX: *_pac_to_user* / *_pac_to_grid*
        - DSMR/P1 (NL/BE): *_power_consumption / *_power_production
          (English names; tier 1 finds core dsmr in any language, #1189,
          and two more meters, #1222)
        - E3DC: *_consumption_from_grid / *_export_to_grid
        - GivEnergy: *_import_power / *_export_power
        - Senec: *_grid_imported_power / *_grid_exported_power
        - SlimmeLezer (ESPHome dsmr): *_power_consumed / *_power_produced
          (``esphome`` only, end of the id, #1225)
        - Generic: *_grid_import / *_grid_export

        Prefers sensors on the same device as the grid energy sensors to avoid
        false positives (e.g. heat pump power_consumption vs meter power_consumption).

        Returns (import_entity, export_entity, confidence) where confidence is
        "same-device" if either side came from a device matching the grid energy
        sensor, "any-device" if matched by pattern only, or None if nothing matched.

        (#1241) ``counter`` asks about ANOTHER meter: the one that counter
        belongs to. That ask leaves the shared log memo alone.
        """
        # (#947) TIER 1 — what the install's own integrations DECLARE. This
        # runs before any name matching, because a declared role is evidence
        # and a substring is not. A declared pair needs no corroboration.
        declared_import, declared_export, on_grid_device = (
            self._declared_split_grid_power(ed, counter))
        if declared_import or declared_export:
            # "declared" is the trusted tier; "declared-elsewhere" names the
            # same evidence WITHOUT device affinity, and corroborates.
            conf = "declared" if on_grid_device else "declared-elsewhere"
            result_key = (declared_import, declared_export, conf)
            if counter is None and result_key != self._last_split_grid_log:
                self._last_split_grid_log = result_key
                _LOGGER.info(
                    "Grid power meters DECLARED by their integrations "
                    "(%s): import=%s, export=%s (#947)",
                    conf, declared_import, declared_export,
                )
            return declared_import, declared_export, conf

        import_patterns = IMPORT_PATTERNS
        export_patterns = EXPORT_PATTERNS

        try:
            # Get device_id of grid energy sensor for same-device preference
            grid_device_id = self._get_device_for_entity(
                counter or ed.grid_import_energy)
            try:
                registry = er.async_get(self.hass)
            except Exception:  # noqa: BLE001 — the predicate asks again
                registry = None

            # Two-pass: same-device matches are preferred over any-device matches
            same_device = {"import": None, "export": None}
            any_device = {"import": None, "export": None}
            # (#1225) phase rows, asked only where no whole-meter row matched
            same_phase = {"import": None, "export": None}
            any_phase = {"import": None, "export": None}

            # Deterministic candidate order (#485 H6): async_all's
            # iteration order isn't contractual, and any-device picks
            # are first-match-wins — an unsorted scan could re-roll
            # which sensor plays import vs export across restarts,
            # silently swapping the grid sign (the first-adoption case
            # the mid-run swap WARNING can't see).
            for state in sorted(
                self.hass.states.async_all("sensor"),
                key=lambda s: s.entity_id,
            ):
                eid = state.entity_id.lower()
                attrs = state.attributes
                # Must be a power sensor
                if attrs.get("device_class") != "power" and attrs.get("unit_of_measurement") not in ("W", "kW"):
                    continue
                # (#911) …and a MEASUREMENT. A forecast or estimate carries
                # ``device_class: power`` and a unit but no ``state_class`` —
                # verified on the reporter's install, where forecast_solar's
                # "+12 h production" was adopted as the grid export meter on
                # the substring ``power_production``. A meter always says
                # ``measurement``.
                if attrs.get("state_class") != "measurement":
                    continue
                if self._looks_like_a_forecast(state.entity_id):
                    continue
                # (#1103) SEM's own grid sensors match these names too —
                # ``sem_grid_import_power`` is SEM's result, not a meter.
                if is_sem_entity(self.hass, state.entity_id, registry):
                    continue

                is_import = any(p in eid for p in import_patterns)
                is_export = any(p in eid for p in export_patterns)
                if not is_import and not is_export:
                    is_import, is_export = self._platform_split_grid_name(
                        state.entity_id, registry)
                if not is_import and not is_export:
                    continue

                # Check if sensor is on the same device as grid energy
                on_same_device = False
                if grid_device_id:
                    sensor_device_id = self._get_device_for_entity(state.entity_id)
                    on_same_device = sensor_device_id == grid_device_id

                phase = bool(_PHASE_ROW.search(eid.split(".", 1)[-1]))
                same = same_phase if phase else same_device
                anyd = any_phase if phase else any_device
                for side, hit in (("import", is_import), ("export", is_export)):
                    if not hit:
                        continue
                    if on_same_device:
                        same[side] = state.entity_id
                    elif not anyd[side]:
                        anyd[side] = state.entity_id

            # Prefer same-device matches, fall back to any match. (#1225) A
            # phase row is asked only where no whole-meter row matched.
            import_power = (same_device["import"] or same_phase["import"]
                            or any_device["import"] or any_phase["import"])
            export_power = (same_device["export"] or same_phase["export"]
                            or any_device["export"] or any_phase["export"])

            # "same-device" only if every resolved side came from the grid device.
            # A mix (one same-device, one any-device) stays "any-device" so
            # re-discovery can upgrade the any-device side later. A phase row
            # is not the whole meter, so it never counts as same-device.
            import_is_same = (import_power is None or import_power == same_device["import"])
            export_is_same = (export_power is None or export_power == same_device["export"])
            if import_power or export_power:
                confidence = "same-device" if (import_is_same and export_is_same) else "any-device"
                # Log at INFO only when the result CHANGED (#485 H3) —
                # the periodic upgrade scan re-finding the same pair
                # wrote one INFO line per scan into the log + the
                # diagnose ring buffer.
                result_key = (import_power, export_power, confidence)
                if counter is not None:
                    pass                      # another meter's ask (#1241)
                elif result_key != self._last_split_grid_log:
                    self._last_split_grid_log = result_key
                    _LOGGER.info(
                        "Discovered split grid power sensors (%s): import=%s, export=%s",
                        confidence, import_power, export_power,
                    )
                else:
                    _LOGGER.debug(
                        "Split grid power re-scan unchanged (%s): import=%s, export=%s",
                        confidence, import_power, export_power,
                    )
            else:
                confidence = None
                _LOGGER.debug("No split grid power sensors found")

        except Exception as e:
            # Surface once at warning (#259): a discovery failure leaves split-meter
            # setups (Growatt, P1/DSMR) reading 0 grid power with no signal. Warn on
            # the first failure, then drop to debug so we don't spam every cycle.
            if not self._split_grid_discovery_warned:
                _LOGGER.warning("Split grid power discovery failed: %s", e)
                self._split_grid_discovery_warned = True
            else:
                _LOGGER.debug("Split grid power discovery failed: %s", e)
            import_power = None
            export_power = None
            confidence = None

        return import_power, export_power, confidence

    def invalidate_split_grid_cache(self) -> None:
        """Reset split-grid discovery so the next read_power() rediscovers.

        Called from __init__.py when a new sensor appears or after HA has fully
        started. Same-device locks are wiped along with any-device picks.
        """
        # (#911) A dropped pick takes its ``sensor_stale`` Repair with it,
        # and a guess that is being redone is no longer a guess to report.
        self._forget_split_grid_picks(self._split_grid_discovery,
                                      keep=(None, None), outage=False)
        _ri.clear_split_grid_guessed(self.hass)
        self._declared_wait_since = None       # (#1296) a fresh start asks again
        self._split_grid_discovery = {
            "import": None,
            "export": None,
            "confidence": None,
            "warned": self._split_grid_discovery.get("warned", False),
            # a restart is not news: the gap is said once per lifetime (#1241)
            "more_said": self._split_grid_discovery.get("more_said"),
        }
        # (#947) A rediscovery invalidates the proof with the picks it judged.
        self._split_grid_proof = _fresh_grid_proof()
        self._split_grid_unproven_said = None
        # Re-allow the discovery-exception warning after a rediscovery (#259) — circumstances
        # have changed (e.g. a new sensor appeared), so a fresh failure is worth surfacing.
        self._split_grid_discovery_warned = False
        self._last_split_grid_log = None  # next discovery logs at INFO again

    @staticmethod
    def _platform_split_grid_name(entity_id: str, registry) -> tuple[bool, bool]:
        """(#1225) ``(is_import, is_export)`` by the whole name one platform
        gives its meter (``PLATFORM_SPLIT_GRID_NAMES``): the registry's
        ``original_name`` or the last part of its unique_id."""
        if registry is None:
            return False, False
        try:
            entry = registry.async_get(entity_id)
        except Exception:  # noqa: BLE001 — no registry, no platform evidence
            return False, False
        names = PLATFORM_SPLIT_GRID_NAMES.get(
            str(getattr(entry, "platform", "") or "")) if entry else None
        if not names:
            return False, False
        given = set()
        original = getattr(entry, "original_name", None)
        if isinstance(original, str):
            given.add(re.sub(r"[^a-z0-9]+", "_", original.lower()).strip("_"))
        # ``<mac>-<domain>-<object id>``: the MAC has colons and the domain
        # no "-", but an object id keeps one ("PV-Power Produced" is
        # ``pv-power_produced``), so it is everything after the second "-".
        # Newer HA adds ``@<device id>`` for an ESPHome sub-device.
        unique_id = getattr(entry, "unique_id", None)
        parts = unique_id.split("-", 2) if isinstance(unique_id, str) else []
        if len(parts) == 3:
            given.add(parts[2].split("@", 1)[0].lower())
        return names[0] in given, names[1] in given

    _FORECAST_PLATFORMS = frozenset({
        "forecast_solar", "open_meteo_solar_forecast", "solcast_solar",
        "helios_forecast",
    })
    _FORECAST_NAME_MARKERS = ("forecast", "_next_", "estimate", "predict")

    def _looks_like_a_forecast(self, entity_id: str) -> bool:
        """(#911) A forecast/estimate entity is never a grid meter — by
        registry platform where the registry answers, by name otherwise."""
        eid = (entity_id or "").lower()
        if any(m in eid for m in self._FORECAST_NAME_MARKERS):
            return True
        try:
            entry = er.async_get(self.hass).async_get(entity_id)
            platform = getattr(entry, "platform", None) if entry else None
            return isinstance(platform, str) and platform in self._FORECAST_PLATFORMS
        except Exception:  # noqa: BLE001 — no registry, no verdict
            return False

    def _grid_counter_entities(self, ed) -> "tuple[list, list]":
        """The grid import / export counter entity lists, tariff splits and
        all (#485 H4). Same resolution the sign voter uses."""
        def _lst(single, plural):
            v = getattr(ed, plural, None)
            if isinstance(v, (list, tuple)) and v:
                return list(v)
            one = getattr(ed, single, None)
            return [one] if one else []
        return (_lst("grid_import_energy", "grid_import_energy_list"),
                _lst("grid_export_energy", "grid_export_energy_list"))

    def _grid_meters(self, ed) -> "Optional[list[tuple[Any, list, list]]]":
        """(#1241) The grid METERS the Energy Dashboard's counters belong to:
        ``[(unit, import counters, export counters)]`` in counter order.

        A meter is the unit (device, else config entry) its import counters
        sit on; tariff counters of one meter are one meter. Export counters
        join the meter they share a unit with. ``[]`` for one meter. ``None``
        when an import counter has no unit YET: the lookup could not answer,
        which is not "one meter" and must be asked again. Bug class 90 (an
        optional identity used as a grouping key: None is not an identity)."""
        imports, exports = self._grid_counter_entities(ed)
        if len(imports) < 2:
            return []
        meters: list = []
        for eid in imports:
            unit = self._get_unit_for_entity(eid)
            if unit is None:
                return None
            for meter in meters:
                if meter[0] == unit:
                    meter[1].append(eid)
                    break
            else:
                meters.append((unit, [eid], []))
        for eid in exports:
            unit = self._get_unit_for_entity(eid)
            for meter in meters:
                if unit is not None and meter[0] == unit:
                    meter[2].append(eid)
                    break
        # the first meter is the one the main pick answers for
        first = self._get_unit_for_entity(getattr(ed, "grid_import_energy", None))
        if len(meters) < 2 or meters[0][0] != first:
            return []
        return meters

    def _more_grid_pairs(self, ed, disc: dict) -> "list[tuple]":
        """(#1241) The pairs of the OTHER grid meters, one per meter.

        Each is searched on its own meter's unit and must be trusted there
        (declared, or a name match on that device) and be a whole read: an
        import pick when the meter has import counters, an export pick when
        it has export counters, and no sensor already used. All other meters
        covered or none: a sum over some of the meters would be taken for the
        whole grid, so the main pair alone is read, as before, and the gap is
        said once. Held in ``disc["more"]``; looked for again every ~minute
        while a meter has none, at once when a held sensor goes dark and then
        every 6th cycle while it stays dark; a unit lookup that could not
        answer is asked again every 6th cycle, never kept as "one meter"."""
        held = disc.get("more")
        if held is not None:
            if disc.get("more_unasked"):
                countdown = disc["more_unasked"] - 1
                if countdown > 0:
                    disc["more_unasked"] = countdown
                    return held
                disc.pop("more_unasked")
            elif disc.get("more_missing"):
                countdown = disc.get("more_countdown", 0) - 1
                if countdown > 0:
                    disc["more_countdown"] = countdown
                    return held
                disc["more_countdown"] = 6
            elif all(
                (st := self.hass.states.get(eid)) is not None
                and st.state not in ("unavailable", "unknown")
                for pair in held for eid in pair if eid
            ):
                disc.pop("more_dark", None)
                return held
            else:
                dark = disc.get("more_dark")
                if dark is not None:
                    dark -= 1
                    if dark > 0:
                        disc["more_dark"] = dark
                        return held
                disc["more_dark"] = 6
        meters = self._grid_meters(ed)
        if meters is None:
            disc["more"] = held if held is not None else []
            disc["more_missing"] = ()
            disc["more_unasked"] = 6
            return disc["more"]
        pairs: list = []
        missing: list = []
        taken = {disc.get("import"), disc.get("export")} - {None}
        for _unit_key, imps, exps in meters[1:]:
            imp, exp, conf = self._discover_split_grid_power(
                ed, counter=(imps or exps)[0])
            whole = (
                conf in ("declared", "same-device")
                and (bool(imp) or not imps) and (bool(exp) or not exps)
                and not ({imp, exp} - {None}) & taken
            )
            if whole:
                pairs.append((imp, exp))
                taken |= {imp, exp} - {None}
            else:
                missing.extend(imps)
        if missing:
            pairs = []
            if disc.get("more_said") != tuple(missing):
                disc["more_said"] = tuple(missing)
                _LOGGER.warning(
                    "The Energy Dashboard names %d grid meters but SEM found "
                    "a trusted import/export power pair for only the first "
                    "(%s / %s). No pair for the counters %s, so grid power "
                    "covers one meter, not all. Set grid_import_power_entity "
                    "/ grid_export_power_entity, or one grid power sensor "
                    "per meter in the Energy Dashboard. (#1241)",
                    len(meters), disc.get("import"), disc.get("export"),
                    ", ".join(missing),
                )
        disc["more"] = pairs
        disc["more_missing"] = tuple(missing)
        return pairs

    #: (#1238) Export the counter must show, in kWh, within ONE day before a
    #: saved import half is said to hide it. Under this it is noise.
    _HALF_PAIR_PROOF_KWH = 0.2

    def _watch_half_grid_pair(self, ed, half_import: Optional[str],
                              grid_w: Optional[float]) -> None:
        """(#1238) A grid import sensor saved ALONE reads export as 0 W. A
        home that never exports may do that on purpose, so the half is not
        wrong by itself: the export COUNTER decides. When it gains more than
        ``_HALF_PAIR_PROOF_KWH`` while the grid never read as export, power
        went to the grid that SEM could not see. Then the Repair says so, and
        names the way out. It does not change the pick: that is the user's.

        ``half_import`` is the saved half when it was read alone, else None
        (whole pair, other source, or the dashboard's own answer), which
        starts over and takes the Repair away. Bug class 84: the proof is
        kept for this lifetime only; the Repair is not persistent, so a
        restart asks again rather than keeping an old answer.
        """
        watch = getattr(self, "_half_pair_watch", None)
        if watch is None:
            watch = self._half_pair_watch = {
                "last": None, "gain": 0.0, "raised": False, "half": None,
                "saw_export": False, "day": None}
            # a new reader knows nothing: a Repair an older one raised (the
            # entry was reloaded) is proven again or goes
            _ri.clear_half_grid_pair(self.hass)
        exports = self._grid_counter_entities(ed)[1] if half_import else []
        if not half_import or not exports:
            if watch["raised"]:
                _ri.clear_half_grid_pair(self.hass)
            watch.update(last=None, gain=0.0, raised=False, half=None,
                         saw_export=False, day=None)
            return
        if watch["half"] != half_import:      # another half: a new question
            watch.update(last=None, gain=0.0, half=half_import,
                         saw_export=False)
        if isinstance(grid_w, (int, float)) and grid_w > 0:
            watch["saw_export"] = True        # the half DOES show export
        total = self._sum_counter_states(exports)
        if total is None:
            return
        prev, watch["last"] = watch["last"], total
        deltas = self._counter_deltas(prev, 0.0, total, 0.0)
        if deltas is None:                    # first look, or a counter reset
            return
        from homeassistant.util import dt as dt_util
        today = dt_util.now().date()
        if watch["day"] != today:             # tiny gains must not add up for weeks
            watch["day"] = today
            watch["gain"] = 0.0
        watch["gain"] += max(0.0, deltas[0])
        if (watch["gain"] >= self._HALF_PAIR_PROOF_KWH
                and not watch["saw_export"] and not watch["raised"]):
            watch["raised"] = True
            _LOGGER.warning(
                "Only the grid import power sensor (%s) is set, so SEM reads "
                "grid export as 0 W, but the export counter %s gained %.2f "
                "kWh: power went to the grid that SEM did not see. Set the "
                "grid export sensor too, or clear the import one. (#1238)",
                half_import, exports[0], watch["gain"])
            _ri.raise_half_grid_pair(
                self.hass, import_entity=half_import, export_entity=exports[0])

    #: (#1236) Smallest gain, in kWh, of a set-aside counter within ONE day
    #: before the power SEM reads is checked against it, and the least time
    #: SEM must have watched. Under this it is counter noise.
    _UNSEEN_PROOF_KWH = 0.5
    _UNSEEN_MIN_WINDOW_S = 600.0
    #: A look further back than this is a gap, not a step: the window
    #: restarts rather than counting power SEM did not read.
    _UNSEEN_MAX_STEP_S = 300.0

    def _watch_unseen_row(self, kind: str, ed, seen_w) -> None:
        """(#1236) A second inverter or battery whose counter sits on a
        device SEM already reads, or beside a link SEM cannot place, gets no
        power sensor (a second one could count the same watts twice). Its
        kWh counter still shows whether the power SEM reads holds it: over
        the same time, the kWh of ALL counters of ``kind`` is set against the
        power SEM read, summed up. If the set-aside counters gained and that
        power explains less than half of their gain, power flowed that SEM
        did not see. Then a Repair says so, naming the counters. A link that
        already holds both rows leaves no gap, so nothing is said.

        Nothing is added to any reading. Bug class 84: the proof is kept for
        this reader lifetime only; the Repair is not persistent.
        """
        watch = self._unseen_watch.get(kind)
        if watch is None:
            watch = self._unseen_watch[kind] = self._fresh_unseen_watch()
            # a new reader knows nothing: a Repair an older one raised (the
            # entry was reloaded) is proven again or goes
            _ri.clear_unseen_power_row(self.hass, kind)
        left = left_alone_counters(ed, kind)
        if not left:
            if watch["raised"]:
                _ri.clear_unseen_power_row(self.hass, kind)
            self._unseen_watch[kind] = self._fresh_unseen_watch()
            return
        if kind == "solar":
            counters = energy_counters(ed, "solar")
        else:
            counters = (energy_counters(ed, "battery_charge")
                        + energy_counters(ed, "battery_discharge"))
        counters = list(dict.fromkeys(counters + left))
        total = self._sum_counter_states(counters)
        gone = self._sum_counter_states(left)
        now = time.monotonic()
        power = abs(seen_w) if isinstance(seen_w, (int, float)) else None
        prev = watch.copy()
        watch.update(all=total, left=gone, t=now, w=power)
        if (total is None or gone is None or power is None
                or prev["all"] is None or prev["left"] is None
                or prev["w"] is None or prev["t"] is None):
            return
        step = now - prev["t"]
        d_all = self._counter_deltas(prev["all"], prev["left"], total, gone)
        if d_all is None or not 0 < step <= self._UNSEEN_MAX_STEP_S:
            return                       # a reset, or a gap: sit this one out
        from homeassistant.util import dt as dt_util
        today = dt_util.now().date()
        if watch["day"] != today:        # tiny gains must not add up for weeks
            watch.update(day=today, gain_all=0.0, gain_left=0.0,
                         seen_kwh=0.0, window_s=0.0)
        watch["gain_all"] += max(0.0, d_all[0])
        watch["gain_left"] += max(0.0, d_all[1])
        watch["seen_kwh"] += (prev["w"] + power) / 2.0 * step / 3_600_000.0
        watch["window_s"] += step
        gap = watch["gain_all"] - watch["seen_kwh"]
        if (not watch["raised"]
                and watch["window_s"] >= self._UNSEEN_MIN_WINDOW_S
                and watch["gain_left"] >= self._UNSEEN_PROOF_KWH
                and gap >= 0.5 * watch["gain_left"]
                and gap >= 0.1 * watch["gain_all"]):
            watch["raised"] = True
            seen = (list(ed.solar_power_list) if kind == "solar"
                    else battery_units(ed))
            _LOGGER.warning(
                "The %s counter(s) %s gained %.2f kWh, but the %s power SEM "
                "reads (%s) accounts for %.2f kWh of the %.2f kWh all %s "
                "counters gained: power flowed that SEM did not see. SEM "
                "takes no second power sensor from a device it reads, or "
                "beside a link it cannot place, because it could count the "
                "same power twice. (#1236)",
                kind, ", ".join(left), watch["gain_left"], kind,
                ", ".join(seen) or "none", watch["seen_kwh"],
                watch["gain_all"], kind)
            _ri.raise_unseen_power_row(
                self.hass, kind, energy_entity=", ".join(left),
                power_entity=", ".join(seen))

    @staticmethod
    def _fresh_unseen_watch() -> dict:
        return {"all": None, "left": None, "t": None, "w": None,
                "gain_all": 0.0, "gain_left": 0.0, "seen_kwh": 0.0,
                "window_s": 0.0, "day": None, "raised": False}

    def _corroborate_split_grid(self, disc: dict, ed, import_w, export_w) -> Optional[bool]:
        """(#947) Does this NAME-MATCHED pair actually measure the grid?

        Integrates the candidate power over a window and compares it against
        the grid energy counters' own movement over the same window. Returns
        ``True`` (agrees — it is the meter), ``False`` (it is not) or ``None``
        (not enough has happened yet to say). ``None`` is a verdict of its
        own: the caller declines to steer rather than guessing.

        The window restarts whenever the picks change, on a counter reset, and
        once it ages past ``GRID_PROOF_MAX_S`` without meeting the energy
        floor — so a quiet day never strands the pair unjudged.
        """
        proof = self._split_grid_proof
        pair = (disc.get("import"), disc.get("export"))
        if proof.get("pair") != pair:
            self._split_grid_proof = proof = _fresh_grid_proof()
            proof["pair"] = pair

        imports, exports = self._grid_counter_entities(ed)
        if not imports and not exports:
            return None                      # nothing to corroborate against
        now = time.monotonic()
        import_val = self._sum_counter_states(imports) if imports else 0.0
        export_val = self._sum_counter_states(exports) if exports else 0.0
        if import_val is None or export_val is None:
            return proof["verdict"]          # a counter is unreadable this cycle

        if self._sign_vote_warmup > 0:
            # (#947 review, open item closed) While HA's recorder is still
            # replaying, counter states arrive in bursts that are not elapsed
            # time. The sign voter already sits those cycles out and keeps its
            # baselines fresh; the corroborator compares MAGNITUDES, so a
            # replayed jump against a real-time integral would convict a good
            # meter. Same gate, same reason: keep the baseline current, score
            # nothing.
            proof["started"] = None
            proof["import_base"] = import_val
            proof["export_base"] = export_val
            proof["step_import"] = None
            proof["step_export"] = None
            return proof["verdict"]

        if proof["started"] is None:
            proof["started"] = now
            proof["last_sample"] = now
            proof["import_base"] = import_val
            proof["export_base"] = export_val
            # The verdict a previous window reached carries into this one —
            # opening a fresh window must not un-steer a proven meter for a
            # cycle, nor re-trust a rejected one.
            return proof["verdict"]

        # Integrate the candidates over the real elapsed time, not the nominal
        # cycle — a slow or skipped cycle must not shrink the integral.
        dt_s = max(0.0, now - (proof["last_sample"] or now))
        proof["last_sample"] = now
        proof["import_wh"] += max(0.0, float(import_w or 0.0)) * dt_s / 3600.0
        proof["export_wh"] += max(0.0, float(export_w or 0.0)) * dt_s / 3600.0

        # (#947 review) Judge each COUNTER MOVE as it happens. Two reasons:
        # the sub-load discriminator needs the per-move share, and aligning the
        # comparison to counter movements removes the edge error that forced a
        # loose tolerance — a cloud counter several minutes stale at an
        # arbitrary window end makes the integral and the delta cover different
        # intervals, which is not the candidate's fault and must not count
        # against it.
        self._score_counter_move(proof, import_val, export_val)

        deltas = self._counter_deltas(
            proof["import_base"], proof["export_base"], import_val, export_val)
        if deltas is None:
            # Counter reset mid-window (#476) — the comparison is garbage.
            self._restart_grid_proof(pair, proof)
            return proof["verdict"]
        counter_import_kwh, counter_export_kwh = deltas

        age = now - proof["started"]
        observed = max(proof["import_wh"], proof["export_wh"]) / 1000.0
        counted = max(counter_import_kwh, counter_export_kwh)
        if max(observed, counted) < GRID_PROOF_MIN_KWH:
            if age >= GRID_PROOF_MAX_S:
                # Nothing has flowed for two hours. Re-baseline rather than
                # judge a pair on noise, and keep any verdict already reached.
                self._restart_grid_proof(pair, proof)
            return proof["verdict"]
        if age < GRID_PROOF_MIN_S:
            return proof["verdict"]

        agrees = (
            proof["contradictions"] == 0
            and self._sides_agree(
                proof["import_wh"] / 1000.0, counter_import_kwh, disc.get("import"))
            and self._sides_agree(
                proof["export_wh"] / 1000.0, counter_export_kwh, disc.get("export"))
        )
        self._report_grid_proof(disc, proof, agrees, counter_import_kwh,
                                counter_export_kwh)
        # Next window starts clean: a meter that agreed once must keep
        # agreeing, and one that did not gets another chance on new evidence.
        self._restart_grid_proof(pair, proof, verdict=agrees)
        return agrees

    def _restart_grid_proof(self, pair, prev: dict, *, verdict=_UNSET) -> None:
        """Open a fresh window for pair, carrying what must survive one.

        The VERDICT carries so a new window never un-steers a proven meter
        for a cycle, and reported carries so the verdict is said once and
        not re-logged every quarter of an hour. Forgetting the second was a
        bug in the first draft: the reporter's warn-once guard lived on the
        object that was thrown away right after it was set.
        """
        fresh = _fresh_grid_proof()
        fresh["pair"] = pair
        fresh["verdict"] = prev.get("verdict") if verdict is _UNSET else verdict
        fresh["reported"] = prev.get("reported")
        self._split_grid_proof = fresh

    def _score_counter_move(self, proof: dict, import_val: float, export_val: float) -> None:
        """Score the candidate against each COUNTER MOVE, as it happens.

        A move is the only moment at which the counter and the integral are
        known to cover the same interval. When one happens, the candidate must
        account for at least ``GRID_PROOF_MIN_SHARE`` of it — a real meter
        always does, because it is measuring the same electricity. A sub-load
        does not: it switches off while the house keeps importing, and that
        single moment disqualifies it however well the totals happen to line up.
        """
        for side, val in (("import", import_val), ("export", export_val)):
            step = proof[f"step_{side}"]
            wh_now = proof[f"{side}_wh"]
            if step is None:
                proof[f"step_{side}"] = val
                proof[f"step_wh_{side}"] = wh_now
                continue
            moved = val - step
            if moved < 0:
                # A reset; the caller re-baselines the whole window.
                proof[f"step_{side}"] = val
                proof[f"step_wh_{side}"] = wh_now
                continue
            if moved < GRID_PROOF_MIN_KWH:
                continue          # not a move worth judging yet
            seen_kwh = (wh_now - proof[f"step_wh_{side}"]) / 1000.0
            if seen_kwh < GRID_PROOF_MIN_SHARE * moved:
                proof["contradictions"] += 1
                _LOGGER.debug(
                    "Split-grid candidate accounted for only %.3f of the "
                    "%.3f kWh the %s counter moved — not this meter (#947)",
                    seen_kwh, moved, side,
                )
            proof[f"step_{side}"] = val
            proof[f"step_wh_{side}"] = wh_now

    @staticmethod
    def _sides_agree(observed_kwh: float, counted_kwh: float, entity) -> bool:
        """One side of the pair: does the integrated candidate match what its
        counter counted? A side with NO pick is vacuously fine — its zero is
        an absence, not a contradicted measurement."""
        if entity is None:
            return True
        scale = max(observed_kwh, counted_kwh)
        if scale < GRID_PROOF_MIN_KWH:
            return True                      # neither side moved: no dispute
        return abs(observed_kwh - counted_kwh) <= GRID_PROOF_TOLERANCE * scale

    def _report_grid_proof(self, disc, proof, agrees, counted_import, counted_export) -> None:
        """Say what the counters answered — once per verdict change.

        A rejection is the interesting line and it names the numbers, because
        the alternative (#947 as filed) was a square wave of phantom import
        that looked exactly like a measurement in the history graph.
        """
        if proof.get("reported") is agrees:
            return
        proof["reported"] = agrees
        if agrees:
            _LOGGER.info(
                "Split-grid meters CORROBORATED by the energy counters "
                "(import=%s, export=%s) — SEM will steer on them (#947)",
                disc.get("import"), disc.get("export"),
            )
            _ri.clear_split_grid_guessed(self.hass)
            return
        _LOGGER.warning(
            "Split-grid meters REJECTED: the name-matched sensors do not "
            "track the grid energy counters. import=%s measured %.3f kWh "
            "while the import counter moved %.3f kWh; export=%s measured "
            "%.3f kWh while the export counter moved %.3f kWh. SEM reports NO "
            "grid power rather than a wrong one — set "
            "grid_import_power_entity / grid_export_power_entity to name the "
            "real meters. (#947)",
            disc.get("import"), proof["import_wh"] / 1000.0, counted_import,
            disc.get("export"), proof["export_wh"] / 1000.0, counted_export,
        )
        _ri.raise_split_grid_rejected(
            self.hass, import_entity=disc.get("import"),
            export_entity=disc.get("export"),
        )

    def _report_unproven_grid(self, disc: dict, verdict) -> None:
        """(#947) SEM has candidate grid meters it has not proven. Say so
        ONCE per state, and leave ``grid_power`` at 0.

        The distinction matters to the reader of the log: ``None`` is "still
        watching", ``False`` is "asked and answered, these are not the
        meters". Reporting them as one line would fold the failure to answer
        into the negative — the exact confusion #925 was about.
        """
        state = "rejected" if verdict is False else "unproven"
        if self._split_grid_unproven_said == (disc.get("import"), disc.get("export"), state):
            return
        self._split_grid_unproven_said = (disc.get("import"), disc.get("export"), state)
        if verdict is False:
            return          # _report_grid_proof already said it, with numbers
        _LOGGER.info(
            "Split-grid meters matched by NAME only (import=%s, export=%s) — "
            "SEM reads 0 grid power until they agree with the grid energy "
            "counters. (#947)",
            disc.get("import"), disc.get("export"),
        )

    def _battery_repair_rows(self, counter: str, beside: bool) -> list:
        """(#1256) Every battery entity that is gone, for the Repair. The
        battery's other sensors and controls are named with its power."""
        try:
            entries = self.hass.config_entries.async_entries(DOMAIN)
            if not isinstance(entries, list) or not entries:
                return []
            entry = entries[0]
            merged = {**dict(entry.data), **dict(entry.options)}
            return _battery_problems(
                self.hass, merged, self._energy_dashboard_config,
                unsourced=counter, beside=beside)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Battery Repair rows not read: %s", err)
            return []

    def report_unsourced_power(self, *, waiting: bool) -> None:
        """(#1188) A source the Energy Dashboard counts in kWh that SEM reads
        from no power sensor reads 0 W. The flows, the Sankey and the surplus
        then go wrong, and one log line was all that said why.

        Called once per cycle, after the read. A source with no sensor gets
        a Repair once HA runs, the dashboard's own retry is over
        (``waiting``) and ``UNAVAILABLE_REPAIR_THRESHOLD_S`` has passed — a
        meter that loads late is not missing (class 86). The Repair clears
        the cycle a sensor is found or the dashboard stops counting the
        source. A cycle the dashboard path did not run changes nothing.
        """
        unsourced = self._unsourced_power
        if unsourced is None:
            return
        beside = getattr(self, "_unsourced_beside", None) or set()
        running = getattr(self.hass, "state", None) is CoreState.running
        now = time.monotonic()
        for source in _ri.POWER_SOURCES:
            counter = unsourced.get(source)
            if counter is None:
                self._unsourced_since.pop(source, None)
                # Each source's first "found" of this reader clears once — a
                # source still missing on the first cycle may be found later.
                if (self._unsourced_raised.pop(source, None) is not None
                        or source not in self._unsourced_reconciled):
                    self._unsourced_reconciled.add(source)
                    _ri.clear_power_sensor_not_found(self.hass, source)
                continue
            if not running or waiting:
                self._unsourced_since.pop(source, None)   # not ready: wait again
                continue
            since = self._unsourced_since.setdefault(source, now)
            if now - since < _ri.UNAVAILABLE_REPAIR_THRESHOLD_S:
                continue
            rows = (self._battery_repair_rows(counter, source in beside)
                    if source == "battery" else None)
            told = (counter, source in beside,
                    tuple(r["entity"] or r["label"] for r in rows or ()))
            if (self._unsourced_raised.get(source) != told
                    and _ri.raise_power_sensor_not_found(
                        self.hass, source, energy_entity=counter,
                        beside=source in beside, rows=rows)):
                self._unsourced_raised[source] = told
                _LOGGER.warning(
                    "No %s power sensor: the Energy Dashboard counts %s in kWh, "
                    "but SEM found no power sensor for it, so SEM reads it as "
                    "0 W. Add one in the Energy Dashboard%s. (#1188, #1226)",
                    source, counter,
                    "" if source in beside else " or in SEM's Sensor sources")

    def _report_split_grid_confidence(self, disc: dict) -> None:
        """(#911) An ``any-device`` adoption is a GUESS — pattern-matched
        entity names with no device evidence — and a guess presented as a
        measurement is worse than no number: the reporter's install read
        10 W of import while the house drew 1466 W, for weeks, and the pick
        appeared only in the diagnostics download. Say it once per pair, on
        the log and as a persistent Repair with the next step; a same-device
        pair retires it."""
        pair = (disc.get("import"), disc.get("export"))
        # (#1103) An export pick with no import half is never read (export
        # minus zero would hide every import), so nothing is being checked.
        # Saying "SEM is checking" showed a Repair that waited for ever.
        half = bool(pair[1]) and not pair[0]
        if half or (disc.get("confidence") == "any-device" and any(pair)):
            if disc.get("guess_reported") != pair:
                disc["guess_reported"] = pair
                if half:
                    # The read path's "Only a grid EXPORT power sensor was
                    # found" warning says it in the log; this is the Repair.
                    _ri.raise_split_grid_rejected(
                        self.hass, import_entity=None, export_entity=pair[1],
                    )
                    return
                _LOGGER.warning(
                    "Split-grid meters GUESSED by name (any-device, no device "
                    "evidence): import=%s, export=%s. If these are not your grid "
                    "meters, SEM is steering on a wrong number — set "
                    "grid_import_power_entity / grid_export_power_entity to lock "
                    "the real pair. (#911)",
                    pair[0], pair[1],
                )
                _ri.raise_split_grid_guessed(
                    self.hass, import_entity=pair[0], export_entity=pair[1],
                )
        elif disc.get("guess_reported"):
            disc["guess_reported"] = None
            _ri.clear_split_grid_guessed(self.hass)
        elif disc.get("confidence") == "same-device":
            _ri.clear_split_grid_guessed(self.hass)

    def _forget_split_grid_picks(self, disc: dict, *, keep,
                                 outage: bool = True) -> None:
        """(#911) Clear the ``sensor_stale`` Repair of any pick that is
        being dropped. The freshness check only runs for entities SEM still
        reads, so a Repair filed against a dropped pick used to live in the
        issue registry forever. (#1140) The ``sensor_unavailable`` one too:
        a pick is dropped exactly when it went unavailable, so that is the
        Repair it most likely carries. ``outage=False`` — a rediscovery,
        which mostly picks the same meters again — leaves that one and its
        clock alone; the orphan sweep takes it if the pick is not read."""
        for old in (disc.get("import"), disc.get("export")):
            if old and old not in keep:
                _ri.clear_sensor_stale(self.hass, old)
                if outage:
                    _ri.clear_sensor_unavailable(self.hass, old)
                    self._sensor_repair_raised.discard(old)
                    self._sensor_unavailable_since.pop(old, None)

    def _get_unit_for_entity(self, entity_id: str) -> Any:
        """(#1240) The entity's device, else its config entry (a tuple).

        The device answer is ``_get_device_for_entity``'s, unchanged. An
        entity with no device belongs to its config entry, as in the Config
        card (``hardware_detection.registry_unit``); ``None`` when it has
        neither. Trust is given to a declared meter that shares this unit
        with the grid counters, so a sensor on neither is still checked."""
        if not entity_id:
            return None
        device = self._get_device_for_entity(entity_id)
        if device:
            return device
        try:
            from ..hardware_detection import registry_unit
            entry = er.async_get(self.hass).async_get(entity_id)
            unit = registry_unit(entry) if entry else None
        except Exception as e:  # noqa: BLE001 — no registry, no verdict
            _LOGGER.debug("Unit lookup failed for %s: %s (#1240)", entity_id, e)
            return None
        # only the config-entry kind: a device is the device lookup's to give
        return unit if isinstance(unit, tuple) else None

    def _get_device_for_entity(self, entity_id: str) -> Optional[str]:
        """Get device_id for an entity from the entity registry."""
        if not entity_id:
            return None
        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(entity_id)
            return entry.device_id if entry else None
        except Exception as e:
            _LOGGER.debug("Device lookup failed for %s: %s (#259)", entity_id, e)
            return None

    def _unit_size_kwh(self, power_entity: str, slot: int) -> float:
        """(#1373, #1306) ONE answer for a pack's size, read by the total
        level and the scheduler (``BatteryPower.capacity_kwh``): the user's
        own per-battery setting (slot N of ``battery_capacity_kwhs`` is
        battery bN's), else a size sensor on the pack's own device, else 0.0
        (unknown → the plain average, and the scheduler's share of the
        global ``battery_capacity_kwh``).

        The device scan skips "remaining"/"available" sensors and finds
        nothing when one device holds two size sensors (a review found both
        cases taken as sizes)."""
        lst = (getattr(self, "_raw_config", None) or {}).get(
            "battery_capacity_kwhs")
        if isinstance(lst, list) and slot < len(lst):
            try:
                if float(lst[slot]) > 0:
                    return float(lst[slot])
            except (TypeError, ValueError):
                pass
        return self._unit_size_sensor_kwh(power_entity)

    def _soc_by_size(self, levels: list, sizes: list) -> float:
        """(#1373) The home's level of several batteries: each level counts
        by its battery's kWh, so a small pack at 17 % does not pull a large
        one at 38 % to the middle. One size unknown is no weight at all: the
        plain average, said once."""
        if len(levels) > 1 and all(c > 0 for c in sizes):
            self._soc_plain_logged = False
            total = sum(sizes)
            return sum(v * c for v, c in zip(levels, sizes, strict=True)) / total
        if len(levels) > 1 and not getattr(self, "_soc_plain_logged", False):
            _LOGGER.info(
                "Total battery level is the plain average: not every battery "
                "has a known size in kWh (#1373)")
            self._soc_plain_logged = True
        return sum(levels) / len(levels)

    def _read_battery_soc_average(
        self, battery_power_entities: list,
    ) -> Optional[float]:
        """Average SOC across multiple battery units.

        Auto-detects the SOC sensor for each battery power sensor and
        returns the simple average of all valid readings — or None when no
        unit gave one. (#1169) 0.0 is a reading: two empty packs are 0 %,
        not a dark fleet.

        Records how much of the fleet that average actually covers in
        ``_soc_units_expected`` / ``_soc_units_read`` (#638 finding #3): a
        subset average is NOT the fleet SOC, and a caller that must not act
        on a half-resolved fleet needs to be able to tell the difference.

        ``_soc_units_expected`` counts the units whose SOC sensor EXISTS (by
        the sticky map, by detection, or by ``_soc_candidate_exists`` for one
        that is present but not yet talking), not the configured units. The
        two failure modes are not the same and must not share a signal: a
        sensor that exists and reads ``unavailable`` is a warm-up gap that
        resolves in seconds, while a unit whose SOC sensor was never findable
        never resolves. Counting the latter as "expected" would leave the
        fleet permanently partial and starve any consumer that waits for a
        whole fleet — a worse failure than the skewed average this coverage
        signal exists to catch.
        """
        soc_values = []
        sizes = []
        known = 0
        for batt_power in battery_power_entities:
            soc_entity = self._auto_detect_battery_soc(batt_power)
            if not soc_entity:
                # Nothing READABLE for this unit. Gap or warm-up? Detection
                # can't say — it needs a value before it will name a sensor,
                # and at boot there isn't one yet. Existence can: a SOC sensor
                # that is present but silent means this unit is known and
                # unread (wait for it), while no sensor at all is a config gap
                # (never wait). Without the split, a boot blip read as "this
                # install has no SOC sensor for unit 2" and the night plan was
                # stamped on one battery of two (live, TEST 2026-07-29).
                if self._soc_candidate_exists(batt_power):
                    known += 1
                continue
            known += 1
            # (#1202) a unit that gives no number is not a 0 % unit
            val = self._accept_unit_soc(soc_entity, self._read_sensor(
                soc_entity, "battery_soc", allow_none=True))
            if val is not None and val >= 0:
                soc_values.append(val)
                # (#1373) a reader without sizes (a stand-in) knows none
                size_of = getattr(self, "_unit_size_kwh", None)
                sizes.append(size_of(batt_power, battery_power_entities.index(batt_power))
                             if callable(size_of) else 0.0)
        self._soc_units_configured = len(battery_power_entities)
        self._soc_units_expected = known
        self._soc_units_read = len(soc_values)
        if known < len(battery_power_entities):
            # A configuration gap, reported in its own words: no amount of
            # waiting fixes it, so it must not be phrased as "still warming".
            if not self._soc_undetected_logged:
                _LOGGER.warning(
                    "No SOC sensor could be found for %d of %d configured "
                    "battery units — the fleet SOC is the average of the "
                    "other %d. Set the battery SOC sensor explicitly to "
                    "include them.",
                    len(battery_power_entities) - known,
                    len(battery_power_entities), known,
                )
                self._soc_undetected_logged = True
        else:
            self._soc_undetected_logged = False
        if soc_values:
            if len(soc_values) < known:
                # Loud once per gap, not once per cycle: this silently skews
                # every SOC consumer (reserve gates, plans) while it lasts.
                if not self._soc_partial_logged:
                    _LOGGER.warning(
                        "Fleet SOC covers only %d of %d battery units — "
                        "reporting %.1f%% from the units that could be read "
                        "(the rest are unavailable or still warming)",
                        len(soc_values), known,
                        sum(soc_values) / len(soc_values),
                    )
                    self._soc_partial_logged = True
            else:
                self._soc_partial_logged = False
            by_size = getattr(self, "_soc_by_size", None)
            return (by_size(soc_values, sizes) if callable(by_size)
                    else sum(soc_values) / len(soc_values))
        # Nothing readable at all is the SOC-None shape, not a partial one —
        # clear the one-shot so a later re-entry into partial is heard again.
        self._soc_partial_logged = False
        return None

    def _read_from_legacy_config(self) -> PowerReadings:
        """Read power values from legacy configuration."""
        readings = PowerReadings()

        # Solar power
        if self.config.solar_power_sensor:
            readings.solar_power = self._read_solar_power(
                self.config.solar_power_sensor
            )

        # v1.7.0 / #312: per-PV-string power on the legacy path too.
        # Same len ≥ 2 gate as the Energy Dashboard path. (#1065) Through
        # the same per-string door, so a string asleep at night reads 0 W
        # here too (and a V+I pair is multiplied, not read as an entity id).
        self._read_pv_strings(readings)

        # Grid power (hardware convention: negative=import, positive=export)
        #
        # (#915) The SPLIT PAIR first. Some brands cannot give any other
        # answer — Growatt (pattern E), Anker's official integration and
        # Senec publish import and export as separate positive magnitudes
        # and no combined sensor at all. The Energy-Dashboard reader has
        # honoured these two keys since #461; this path did not, so an
        # install that never had a dashboard could be offered them by the
        # config flow and the Detected-hardware card and then read a flat
        # 0 W grid forever. Same semantics as there: grid = export − import,
        # both sides positive, and the convention is fixed BY DECLARATION so
        # no sign detection runs and no lock applies (#1215).
        #
        # (#1192) Each branch names its source, as on the dashboard path: the
        # "Fix grid sign" tap is bound to it (#971), and with no name every tap
        # here was a tap with no meter and was never applied.
        manual_import, manual_export = self._manual_grid_pair()
        grid_override = self._not_own_pick(self.config.grid_power_sensor)
        if manual_import and manual_export:
            # (#1186) each side is a unit of the grid, held on its own
            import_w = self._unit("grid", manual_import, self._read_sensor(
                manual_import, "grid_import", allow_none=True), -1.0)
            export_w = self._unit("grid", manual_export, self._read_sensor(
                manual_export, "grid_export", allow_none=True))
            readings.grid_power = export_w - import_w
            self._grid_source_key = f"manual:{manual_import}|{manual_export}"
            self._grid_sign_detected = True
            self._audit_split_pair(
                "grid", "Grid (manual import/export override)",
                import_w, manual_import, export_w, manual_export,
            )
        elif manual_import or manual_export:
            # (06.09 audit) HALF a pair is a meter that only ever imports (or
            # exports): reading it as the whole grid is a silent, permanent
            # sign error. Say so once and fall through to the combined sensor.
            if not getattr(self, "_half_pair_warned", False):
                self._half_pair_warned = True
                _LOGGER.warning(
                    "Only one of grid_import_power_entity / "
                    "grid_export_power_entity is set (%s / %s) — a split pair "
                    "needs both; ignoring it and using the combined grid sensor",
                    manual_import, manual_export)
            if grid_override:
                readings.grid_power = self._read_sensor(grid_override, "grid")
                self._grid_source_key = f"combined:{grid_override}"
        elif grid_override:
            readings.grid_power = self._read_sensor(grid_override, "grid")
            self._grid_source_key = f"combined:{grid_override}"

        # Battery power
        if self.config.battery_power_sensor:
            readings.battery_power = self._read_sensor(
                self.config.battery_power_sensor, "battery"
            )
        # (#1208) No build flipped a battery read without a dashboard, so a
        # saved flip judged the sensor as it is: settle the move. Only on an
        # answer (a dashboard SEM could not read may be the one an older
        # build read), and not over a fleet lock: no build learns one here,
        # so it came from a dashboard read and waits for the next one.
        if (getattr(self, "_dashboard_answered", False)
                and not self._battery_sign_detected.get(self._FLEET_BID)):
            self._move_lock_learned_on_flip(None, read_alone=False)

        # Battery SOC — use allow_none to distinguish 0% from unavailable.
        # (#875) No sensor configured is the same "nothing measured" as a
        # dark one — the Energy-Dashboard path already says so; this path
        # published 0.0 as a measurement.
        soc_val = None
        if self.config.battery_soc_sensor:
            soc_val = self._read_sensor(
                self.config.battery_soc_sensor, "battery_soc", allow_none=True,
            )
        self._accept_battery_soc(readings, soc_val)

        # Battery temperature (#564: configured sensor, else device sibling)
        self._read_battery_temperature(readings)
        # Inverter temperature (#564: configured sensor, else device sibling)
        self._read_inverter_temperature(readings)

        # EV power — sum the per-charger sensors whenever ANY charger has a
        # nested one (incl. a single config-flow charger); see the primary
        # block above for why ``len > 1`` was wrong (single-charger-in-list
        # read ev_power=0 → false home spike → surplus-budget flap).
        ev_chargers = self._raw_config.get("ev_chargers", [])
        if self._read_ev_fleet_power(readings, ev_chargers):
            pass  # nested per-charger sensors handled the read (#642 helper)
        elif self.config.ev_power_sensor:
            readings.ev_power = FleetEvPower(
                self._smoothed_fleet_ev_sensor(
                    readings, self.config.ev_power_sensor))
            readings.ev_power_fleet_entity = self.config.ev_power_sensor  # (#1044)

        # EV connection status — per-charger OR'd for global (#193), plus
        # per-charger maps so build_charger_view gates each charger on its
        # OWN plug state (#584). Mirror of the energy-dashboard path above.
        # ``ev_chargers`` is still in scope from the EV-power block above.
        self._read_ev_connection_status(readings, ev_chargers)

        # Physics-based defence against upstream plug-sensor quirks.
        # Same logic as the energy-dashboard path — see the helper for
        # the full PROD repro (#285+1) and the #739 floor.
        self._infer_fleet_connection_from_physics(readings)

        # #584 follow-up — see the energy-dashboard path for the rationale.
        self._infer_per_charger_connection_from_physics(readings)

        return readings

    def _read_ev_fleet_power(self, readings, ev_chargers) -> bool:
        """(#642) ONE fleet + per-charger EV power read, shared by BOTH read
        paths (energy-dashboard and legacy) — the ``_read_ev_connection_status``
        precedent (#616), applied to the ev_power sibling.

        The two hand-maintained copies had already drifted: the legacy path
        smoothed the fleet SUM (one median over the sum half-passes a single
        charger's UDP 0-blip) and never populated ``ev_power_per_charger`` —
        so on a legacy-path multi-charger install ``build_charger_view``'s
        fleet fallback fed every charger the whole fleet draw (the
        #556/#616 per-charger-reads-fleet-sum class, again).

        Returns True when ANY charger carries a nested
        ``ev_charging_power_sensor`` (the read is then complete, per-charger
        smoothed, dict populated); False lets the caller run its own
        fallback chain (ED sensor / legacy top-level sensor).

        Chargers without a nested power sensor (misconfig) are excluded from
        both the dict AND the fleet sum — consumers must ``.get(cid)``.
        """
        if not any(c.get("ev_charging_power_sensor") for c in ev_chargers):
            return False
        total_ev = 0.0
        summed = set()
        for charger_cfg in ev_chargers:
            cid = charger_cfg.get("id")
            cps = charger_cfg.get("ev_charging_power_sensor")
            if cps:
                summed.add(cps)
                # Smooth per charger so the per-charger dict stays
                # consistent with the fleet sum (both blip-filtered).
                chrg = charger_cfg.get("ev_charging_sensor")
                # (#1422) A dark sensor still feeds the median its 0.0, as
                # before; the answer "no number" is kept beside the watts.
                raw = self._read_sensor(cps, "ev", allow_none=True)
                cw = self._smooth_ev_power(
                    0.0 if raw is None else raw, key=cid or cps,
                    charging=(self._read_binary_sensor(chrg, "ev_charging")
                              if chrg else None),
                    readings=readings, live=raw is not None,
                )
                total_ev += cw
                if cid:
                    # Per-charger draw in watts, exposed for
                    # ``flow_calculator`` per-charger split and
                    # ``build_charger_view``'s this-charger read.
                    readings.ev_power_per_charger[cid] = cw
                    # (#1423) …and not while the median stands on dark fills
                    readings.ev_power_per_charger_read[cid] = (
                        self._ev_power_known(cid or cps, raw))
                    # (#1425) …and the raw read the median has not caught up with
                    readings.ev_power_per_charger_raw[cid] = raw
        # total_ev is already the sum of smoothed per-charger values.
        readings.ev_power = FleetEvPower(total_ev)
        # (#1044) The sensors in that sum — a charger whose own sensor is
        # not among them (none nested, so it fell back to a global one) is
        # still inside ``home``.
        readings.ev_power_entities = frozenset(summed)
        return True

    def _smoothed_fleet_ev_sensor(self, readings, entity_id: str) -> float:
        """(#1422) The one fleet EV power sensor, in watts, smoothed; a dark
        read is 0.0 for the sums, as before, and says so on the readings.
        (#1423) So does a median that stands on those dark 0.0 fills."""
        raw = self._read_sensor(entity_id, "ev", allow_none=True)
        value = self._smooth_ev_power(
            0.0 if raw is None else raw,
            charging=self._fleet_charging_status(), readings=readings,
            live=raw is not None)
        readings.ev_power_fleet_read = self._ev_power_known("_fleet", raw)
        readings.ev_power_fleet_raw = raw   # (#1425) before the median
        return value

    def _fleet_charging_status(self) -> Optional[bool]:
        """(#910) The fleet-level charging status for the blink hold, or
        None when no status sensor is configured (then the hold never
        engages — the median alone stands, exactly as before)."""
        ent = self.config.ev_charging_sensor
        if not ent:
            return None
        return self._read_binary_sensor(ent, "ev_charging")

    def _smooth_ev_power(
        self, raw: float, key: str = "_fleet", *,
        charging: Optional[bool] = None,
        readings: Optional[PowerReadings] = None,
        live: bool = True,
    ) -> float:
        """Median-of-3 filter for EV power (2026-07-10 flap fix), plus the
        #910 blink hold on top of it.

        UDP-polled chargers (KEBA P30) blip to ~0 for a single cycle while
        the car is really drawing. Left raw, that blip corrupts the home
        energy balance and collapses the EV surplus/budget (see
        ``__init__``). The median of the last three readings passes a
        single-cycle blip through unchanged (``[10450, 0, 10450] → 10450``)
        while still tracking a genuine start/stop within one cycle
        (``[10450, 0, 0] → 0``). Warm-up (< 3 samples) returns raw.

        ``key`` scopes the history: a per-charger id keeps each charger's
        own median so the ``ev_power_per_charger`` dict stays consistent
        with the smoothed fleet sum; the default ``"_fleet"`` key smooths a
        single fleet-level sensor.

        ``live`` (#1423): False when ``raw`` is the 0.0 put in for a dark
        read. The median then may stand on those fills: after two dark
        reads, ``[0, 0, 11040]`` gives 0 W on the first live read, and a
        charger that draws 11 kW looked at rest. ``_ev_power_backed[key]``
        says whether live reads in the window gave the median's value: one
        when every read in it is live, two when a dark fill is in it.
        """
        hist = self._ev_power_hist.get(key)
        if hist is None:
            hist = self._ev_power_hist[key] = deque(maxlen=3)
        flags_by_key = getattr(self, "_ev_power_live", None)
        if flags_by_key is None:
            flags_by_key = self._ev_power_live = {}
        flags = flags_by_key.get(key)
        if flags is None or len(flags) != len(hist):
            # a history made elsewhere: what it holds counts as read
            flags = flags_by_key[key] = deque(
                [True] * len(hist), maxlen=hist.maxlen)
        hist.append(float(raw))
        flags.append(bool(live))
        if len(hist) < 3:
            med, backed = float(raw), bool(live)
        else:
            med = sorted(hist)[1]
            # With a dark fill in the window, one live read is not enough:
            # ``[0, 0, 0]`` with one live 0 W blip (the blip the median is
            # for, #910) would read as a stop while the box draws.
            agree = sum(1 for v, f in zip(hist, flags, strict=True)
                        if f and v == med)
            backed = agree >= (1 if all(flags) else 2)
        backed_by_key = getattr(self, "_ev_power_backed", None)
        if backed_by_key is None:
            backed_by_key = self._ev_power_backed = {}
        backed_by_key[key] = backed
        return self._hold_ev_blink(med, key, charging, readings)

    def _ev_power_known(self, key: str, raw) -> bool:
        """(#1423) Is the smoothed EV power for ``key`` a reading? Not when
        this cycle's read was dark (#1422), and not while the median stands
        on the 0.0 put in for dark reads (``_smooth_ev_power``)."""
        if raw is None:
            return False
        return (getattr(self, "_ev_power_backed", None) or {}).get(key, True)

    def _hold_ev_blink(
        self, value: float, key: str, charging: Optional[bool],
        readings: Optional[PowerReadings],
    ) -> float:
        """(#910) A read that collapses below ``EV_POWER_BLINK_RATIO`` of
        the last accepted value while the charger's own status still says
        charging is a dark read, not a measurement (PROD 03.09: the KEBA
        reported 0.13 kW at 10 A for one report cycle, status ``on``, and
        the median-of-3 let it through because the blink spanned two SEM
        reads). Hold the accepted value for at most
        ``EV_POWER_BLINK_HOLD_CYCLES`` cycles and mark the cycle on the
        readings. The hold lives on the STATUS: a real stop flips it off and
        the very next read passes unheld; no status sensor → no hold.
        """
        prev = self._ev_power_last.get(key)
        held = self._ev_power_hold.get(key, 0)
        if (
            charging is True
            and prev is not None
            and prev >= EV_POWER_BLINK_MIN_W
            and value < prev * EV_POWER_BLINK_RATIO
            and held < EV_POWER_BLINK_HOLD_CYCLES
        ):
            self._ev_power_hold[key] = held + 1
            if readings is not None:
                readings.ev_power_held = True
            _LOGGER.debug(
                "EV power %s: read %.0f W while the charger says charging "
                "— blink, holding %.0f W (cycle %d/%d) (#910)",
                key, value, prev, held + 1, EV_POWER_BLINK_HOLD_CYCLES,
            )
            return prev
        self._ev_power_hold[key] = 0
        self._ev_power_last[key] = value
        return value

    def _read_sensor(
        self, entity_id: Optional[str], name: str, *, allow_none: bool = False,
    ) -> float | None:
        """Read a numeric sensor value.

        Args:
            entity_id: HA entity ID to read.
            name: Human label for logging.
            allow_none: If True, return None when the sensor gives no
                        number instead of 0.0.  Use for sensors where 0 is
                        a valid reading (e.g. battery_soc: 0% vs unavailable).
        """
        if not entity_id:
            return None if allow_none else 0.0
        _note_read(self, entity_id)      # (#1140) its sensor Repairs have an owner

        state = self.hass.states.get(entity_id)
        # (#1202) Dark is "gives no number", not two words. A state that is
        # text ("none") or no finite number ("nan", "inf") took a 0.0 here
        # with no dark mark: SEM steered on it and showed 0 W and Idle.
        # (#641) The unit rule is the shared one in units.py.
        value = None if state is None else power_state_to_watts(state)
        if value is None:
            raw = None if state is None else state.state
            # (#762) edge-logged: one line when it goes silent, one when it
            # comes back (below) — not 359 repeats per outage day.
            log_on_change(_LOGGER, f"avail:{entity_id}", logging.DEBUG,
                          f"Sensor {entity_id} ({name}) unavailable"
                          if raw in (None, "unknown", "unavailable") else
                          f"Sensor {entity_id} ({name}) gives no number: {raw!r}")
            # Track unavailability for transition detection
            self._sensor_unavailable.add(entity_id)
            # (#758) Battery POWER is the one reading whose 0.0 fallback is a
            # plausible real value, so the recorder must be told it is a
            # fallback. ``name`` is the discriminator every battery power
            # call site already passes.
            if name == "battery":
                self._battery_power_missing = True
            # (#818) The steering inputs, same rule, no new number.
            if name in _DEGRADABLE_POWER_INPUTS:
                self._input_dark[name] = self._input_dark.get(name, 0) + 1
            # (HA Repairs) Stamp the outage start AND escalate to a
            # Repair issue once we cross the threshold. Quiet for
            # transient flaps; user-visible for real outages.
            import time as _time
            now_mono = _time.monotonic()
            if entity_id not in self._sensor_unavailable_since:
                self._sensor_unavailable_since[entity_id] = now_mono
            elif entity_id not in self._sensor_repair_raised:
                from . import repair_issues as _ri
                outage_s = now_mono - self._sensor_unavailable_since[entity_id]
                if outage_s >= _ri.UNAVAILABLE_REPAIR_THRESHOLD_S:
                    friendly = None
                    if state is not None:
                        friendly = state.attributes.get("friendly_name")
                    _ri.raise_sensor_unavailable(
                        self.hass, entity_id,
                        friendly_name=friendly,
                        minutes_unavailable=int(outage_s // 60),
                    )
                    self._sensor_repair_raised.add(entity_id)
            return None if allow_none else 0.0

        if name in _DEGRADABLE_POWER_INPUTS:
            # (#818) The denominator for ``_all_dark``: this read reached
            # a live state. Counted here, after the dark branch has
            # returned, so the two tallies can never double-count — and
            # (#1164 review, #1202) only for a number: "none" or "nan" is
            # no reading.
            self._input_reads[name] = self._input_reads.get(name, 0) + 1

        # Detect transition from unavailable → available. Demoted
        # to DEBUG so a flapping upstream sensor (e.g. Huawei
        # modbus over WiFi, common to bounce every 10-30 s) does
        # not spam INFO for every sensor on every recovery cycle.
        # Symmetric with the DEBUG unavailability log a few lines
        # above — recovery isn't user-actionable. Quality-scale
        # feedback 2026-06-06: "should handle unavailability
        # gracefully instead of spamming".
        if entity_id in self._sensor_unavailable:
            self._sensor_unavailable.discard(entity_id)
            # (#762) SAME gate key as the outage line: the alternation
            # resets the gate, so the NEXT outage logs again instead of
            # being suppressed as "unchanged".
            log_on_change(
                _LOGGER, f"avail:{entity_id}", logging.DEBUG,
                "Sensor %s (%s) recovered — now reading %.1f",
                entity_id, name, value,
            )
            # (HA Repairs) Reset the outage clock.
            self._sensor_unavailable_since.pop(entity_id, None)
        self._clear_unavailable_repair(entity_id)

        # W3 — observe-only frozen-sensor detection (does NOT alter value).
        # Wrapped so the audit can NEVER break the read.
        try:
            self._audit_sensor_freshness(entity_id, name, state, value)
        except Exception:  # noqa: BLE001 — freshness must never break a read
            pass
        return value

    def _clear_unavailable_repair(self, entity_id: str) -> None:
        """(HA Repairs) Clear the Repair we filed for this outage — or (#933)
        one a predecessor filed: the Repair is persistent and our sets are
        not, so the first read of this reader's life clears it once, as a
        recovery does. (#1316) A read is a live number or an inverter asleep
        at night (``_no_number_asleep``)."""
        if (entity_id in self._sensor_repair_raised
                or entity_id not in self._sensor_repair_reconciled):
            self._sensor_repair_raised.discard(entity_id)
            self._sensor_repair_reconciled.add(entity_id)
            from . import repair_issues as _ri
            _ri.clear_sensor_unavailable(self.hass, entity_id)

    # (#851) A solar reading at or below this (W) counts as "producing
    # nothing". Generous enough for an inverter idling on standby draw,
    # far below anything that could be mistaken for real production.
    _SOLAR_ASLEEP_W = 25.0

    def _stillness_is_expected(self, name: str, value: float | None) -> bool:
        """True when the sensor's own domain explains why it stopped reporting.

        #851: RienduPre's Growatt raised the W3 freeze warning + a Repair for
        three PV sensors every single night. The detector is right that they
        stopped reporting — a cloud/inverter integration that powers down at
        dusk does not poll — but at night that is the correct behaviour, and a
        warning that fires every night for a healthy system trains the user to
        ignore the one that matters.

        This is deliberately a PREDICATE and not a user-facing exclusion list:
        SEM already knows it is night, so it should decide this for itself
        rather than ask. It stays narrow on purpose — all three conditions
        must hold, so everything the check exists to catch still warns:

        * a NON-solar sensor (the meter and battery keep reporting at night);
        * solar frozen in daylight (the real modbus/cloud stall);
        * solar frozen at a non-zero value (a stuck reading, not an inverter
          asleep — an inverter that is off reads 0, not 4 kW).

        Unknown sun state is never treated as night: missing information must
        not silence a warning.
        """
        if name != "solar":
            return False
        return self._near_zero_at_night(value)

    def _near_zero_at_night(self, value: float | None) -> bool:
        """(#851/#1065) A solar figure at or below ``_SOLAR_ASLEEP_W`` with the
        sun below the horizon — what an inverter asleep at night shows.

        The ONE rule both sides ask: the frozen-sensor warning
        (``_stillness_is_expected``) and the value (``_asleep_at_night``). Two
        copies could drift apart, and the warning would again call a reading
        asleep while the balance spends it as production.
        """
        if value is None or abs(float(value)) > self._SOLAR_ASLEEP_W:
            return False
        return self._sun_down()

    def _sun_down(self) -> bool:
        """(#851/#1065/#1316) The one night rule of the solar reads: ``sun.sun``
        says below the horizon. No sun entity is never night."""
        try:
            sun = self.hass.states.get("sun.sun")
        except Exception:  # noqa: BLE001 — never break a read over the sun
            return False
        return sun is not None and getattr(sun, "state", None) == "below_horizon"

    def _no_number_asleep(self, entity_id, name: str) -> bool:
        """(#1316) A solar entity that gives no number at night is an inverter
        asleep: the caller reads 0 W, and this books it as a read.

        RienduPre's inverter (over MQTT) now goes ``unavailable`` at dusk
        instead of freezing on its last value (#1065). Each night it was a
        dark read: ``inputs_degraded`` was True from dusk to dawn, so the
        battery's car clamp and its release were held all night (#818), and
        the night was booked as solar downtime (#1022). At night SEM knows
        what solar is: nothing. So the read is 0 W and not dark. It is a read
        for the Repairs too: no outage clock, not counted as an unavailable
        sensor, and a Repair filed before dusk is cleared. If the inverter
        is still dark after sunrise, the clock starts then.

        Only with the sun down, and only for an entity HA has (a missing
        entity is a setup fault, not sleep). In daylight a dark read stays
        dark: what solar is then is not known. A real dark read just after
        dusk still shows: #988 calls a 0 W dark when the balance says solar
        was there. Never raises.
        """
        try:
            if not entity_id:
                return False
            state = self.hass.states.get(entity_id)
            if state is None or power_state_to_watts(state) is not None:
                return False
            if not self._sun_down():
                return False
        except Exception:  # noqa: BLE001 — never break a read over this
            return False
        _note_read(self, entity_id)      # (#1140) its Repairs have an owner
        if name in _DEGRADABLE_POWER_INPUTS:
            self._input_reads[name] = self._input_reads.get(name, 0) + 1
        self._sensor_unavailable.discard(entity_id)
        self._sensor_unavailable_since.pop(entity_id, None)
        self._clear_unavailable_repair(entity_id)
        log_on_change(_LOGGER, f"avail:{entity_id}", logging.DEBUG,
                      f"Sensor {entity_id} ({name}) gives no number with the "
                      f"sun down — inverter asleep, reads 0 W (#1316)")
        return True

    def _asleep_at_night(self, entity_ids, watts: float | None) -> bool:
        """(#1065) Is this solar reading an inverter asleep at night? Then its
        honest value is 0 W, not the last one its integration sent.

        #851 found this exact shape — a solar sensor that stopped reporting,
        ≤ 25 W, sun down — and used it to silence the frozen-sensor warning.
        Only the warning: the read returned the held value unchanged, so
        RienduPre's Growatt (asleep from 19:23, frozen at 8.1 W) put 8 W of
        solar into the balance, the flow sensors and the per-string sensor
        all night.

        Asleep = EVERY entity behind the reading has stopped reporting for the
        frozen-sensor threshold AND ``_near_zero_at_night`` holds. Everything
        else keeps its value: a fresh reading (an inverter still reporting a
        few watts after sunset is measuring them), a V+I pair with one half
        still live, a stall above 25 W or one first seen in daylight (what
        solar WAS there is not knowable — the W3 warning flags it instead),
        an unknown sun. It only ever lowers a figure of 25 W or less to zero;
        it never invents production. Never raises: a read must not break
        over this.

        The verdict belongs to the REPORT, not to the hour: a report judged
        asleep stays asleep until the entity's state is written again.
        Sunrise brings no new data — without this, the dusk report came back
        as 8 W of production every morning until the inverter woke. An
        integration that skips identical writes (MQTT by default) can hide a
        woken inverter's first reading if it equals the dusk value exactly;
        that costs at most 25 W until the value first changes.

        It does not ask ``_source_is_alive`` (#912), on purpose. Grott and
        every other MQTT device share ONE config entry, the broker's, so a
        live thermostat on the same broker would vouch for a sleeping
        inverter. The hold lives in memory: after a restart a restored state
        looks fresh, so the held value shows for one threshold at night — and
        until the inverter wakes, if the restart falls between sunrise and
        that.
        """
        try:
            if not entity_ids or watts is None:
                return False
            if abs(float(watts)) > self._SOLAR_ASLEEP_W:
                return False        # a daytime read pays nothing more
            stamps = []
            for eid in entity_ids:
                state = self.hass.states.get(eid) if eid else None
                seen = self._last_report(state) if state is not None else None
                if seen is None:
                    return False
                stamps.append((eid, seen))
            if all(self._asleep_reports.get(eid) == seen[0]
                   for eid, seen in stamps):
                return True     # the same report, still asleep
            if not self._near_zero_at_night(watts):
                return False
            if any(seen[1] < self._STALE_THRESHOLD_S for _eid, seen in stamps):
                return False
            for eid, seen in stamps:
                self._asleep_reports[eid] = seen[0]
            return True
        except Exception:  # noqa: BLE001 — never break a read over this
            return False

    @staticmethod
    def _last_report(state) -> Optional[tuple]:
        """``(last_seen, age_s)`` of a state's last report, or None.

        Freshness = time since the entity last *reported* its state, NOT since
        its value last *changed*. HA only advances ``last_updated`` when the
        state/attributes actually change; ``last_reported`` advances on every
        write to the state machine, even when the value is identical. A fast
        power sensor legitimately holds a constant value for long stretches —
        a split discharge-power sensor sits at 0 W while the battery charges
        (Fronius exposes separate charge + discharge sensors), grid_export is
        0 while importing, solar is 0 overnight — and would look "frozen" for
        >10 min on ``last_updated`` though it is reporting fine every poll
        (#611). Only a genuine upstream stall (modbus/cloud) freezes
        ``last_reported`` too. Fall back to ``last_updated`` when
        ``last_reported`` is absent (pre-2024.4 HA / a test mock).
        """
        last_seen = getattr(state, "last_reported", None)
        if last_seen is None:
            last_seen = getattr(state, "last_updated", None)
        if last_seen is None:
            return None
        try:
            import homeassistant.util.dt as _dt
            age_s = (_dt.utcnow() - last_seen).total_seconds()
        except Exception:  # noqa: BLE001 — never break a read over freshness
            return None
        # Guard a non-datetime last_updated (test MagicMock / naive dt): a
        # non-numeric age must never reach ``int(age_s//60)`` in the audit,
        # whose TypeError would be swallowed by _read_sensor's except → a
        # wrong 0.0.
        if not isinstance(age_s, (int, float)) or isinstance(age_s, bool):
            return None
        return last_seen, age_s

    def _audit_sensor_freshness(
        self, entity_id: str, name: str, state, value: float | None = None,
    ) -> None:
        """W3 — warn ONCE when a FAST power sensor is available but frozen.

        Only ``solar``/``grid``/``battery`` power sensors are checked (they
        update every few seconds, so a >10 min gap means the upstream
        integration stalled — Huawei modbus, Growatt cloud). Observe-only: the
        value is returned unchanged; this makes the freeze VISIBLE in the log
        (the #461/#462 triage blind spot) so a silently-stale reading poisoning
        the balance + sign detection is diagnosable. The generous threshold +
        fast-power-only scoping means a legitimately slow sensor never trips.
        """
        if name not in self._FAST_POWER_NAMES:
            return
        # Freshness keys off ``last_reported``, not ``last_updated`` (#611) —
        # see ``_last_report``, shared with the #1065 asleep rule.
        seen = self._last_report(state)
        if seen is None:
            return
        last_seen, age_s = seen
        # (#933) the report stamp this reader saw first, for the reconcile below
        first_report = self._stale_first_report.setdefault(entity_id, last_seen)
        rescued = False                 # (#933) set by the #912 live-source rule
        stale = age_s >= self._STALE_THRESHOLD_S
        if stale and self._stillness_is_expected(name, value):
            # (#851) A stall the sensor's own domain explains is not a fault.
            return
        if stale and self._source_is_alive(entity_id):
            # (#912) The reading's SOURCE is still alive — so this entity is
            # FLAT, not frozen. For a directly-polled sensor that means a
            # sibling of its own config entry reported within the threshold
            # (foxess_modbus and any integration that skips identical writes
            # never advances ``last_reported`` while a value holds still, and
            # grid_export sits at 0 all afternoon while the house imports).
            # For a DERIVED sensor (bekovan's template negating a Shelly plug,
            # 2026-09-06) it means a SOURCE entity it draws from is alive: a
            # template writes only when its value changes and is the sole
            # entity of its helper config entry, so it has no sibling to vouch
            # and its liveness is its source's. Falls through to the recovery
            # branch so a Repair raised during a real stall clears once the
            # source reports again.
            stale = False
            rescued = True
        if stale:
            if entity_id not in self._frozen_sensors:
                self._frozen_sensors.add(entity_id)
                mins = int(age_s // 60)
                _LOGGER.warning(
                    "Sensor %s (%s) is FROZEN — last reported %d min ago but still "
                    "'available'; its stale value is feeding the energy balance "
                    "and sign detection. Check the upstream integration "
                    "(modbus/cloud stall). (W3)",
                    entity_id, name, mins,
                )
                # (HA Repairs) surface it in the UI, not just the log.
                from . import repair_issues as _ri
                _ri.raise_sensor_stale(
                    self.hass, entity_id,
                    friendly_name=state.attributes.get("friendly_name"),
                    minutes_stale=mins,
                )
        elif entity_id in self._frozen_sensors:
            # Fresh again — re-arm the warn-once, clear the Repair, note recovery.
            self._frozen_sensors.discard(entity_id)
            self._stale_reconciled.add(entity_id)
            from . import repair_issues as _ri
            _ri.clear_sensor_stale(self.hass, entity_id)
            _LOGGER.info(
                "Sensor %s (%s) is updating again (was frozen).", entity_id, name,
            )
        elif (entity_id not in self._stale_reconciled
              and (rescued or last_seen > first_report)):
            # (#933) A Repair a predecessor raised: this reader has now SEEN
            # the entity report — or its source report while it holds still
            # (#912) — so the stall it named is over. Once.
            self._stale_reconciled.add(entity_id)
            from . import repair_issues as _ri
            _ri.clear_sensor_stale(self.hass, entity_id)

    # (#912) Helper/derived platforms whose entities write only when their
    # rendered value changes — a Template inverting a Shelly plug, a
    # utility_meter, a Riemann integral, a min/max group. They have no poll
    # loop, so a flat ``last_reported`` is expected and is NEVER a stall; and a
    # UI helper is the ONLY entity of its config entry, so the sibling rule can
    # never vouch for it. Their liveness is their SOURCE's liveness. Over-
    # inclusion is safe (a genuine derived sensor is always followed to its
    # source, never fail-closed on its own flat value); under-inclusion only
    # leaves a false positive, so the set is generous.
    _DERIVED_PLATFORMS = frozenset({
        "template", "utility_meter", "integration", "derivative",
        "min_max", "group", "filter", "statistics", "threshold",
        "trend", "history_stats", "compensation", "mold_indicator",
        "average", "combine",
    })
    # Quoted / function-call form: ``states('sensor.x')``, a ``source`` key.
    _ENTITY_ID_RE = re.compile(r"\b[a-z_][a-z0-9_]*\.[a-z0-9_]+\b")
    # Object form: ``states.sensor.x.state`` — the plain regex would split this
    # into ``states.sensor`` + ``x.state`` and resolve neither; capture the real
    # ``sensor.x`` from the middle two segments (a very common template style).
    _STATES_OBJ_RE = re.compile(r"\bstates\.([a-z_][a-z0-9_]*)\.([a-z0-9_]+)")
    # (#912) The attribute keys under which HA's own helpers publish what they
    # derive from: ``filter``/``group`` → ``entity_id``,
    # ``derivative``/``integration``/``compensation`` → ``source``, ``min_max``
    # → the winning entity (only for min/max/last; a mean publishes none).
    # KEYS, not a scan of every attribute value: a Template's attributes are
    # written by the USER, so an attribute that merely NAMES another entity
    # ("mirrors sensor.nordpool_…") would be adopted as the thing that feeds
    # it and the sensor declared frozen when that entity goes quiet — #912's
    # own false positive, one layer down. Template is excluded outright for
    # the same reason: it publishes prose, never a source.
    _SOURCE_ATTR_KEYS = ("entity_id", "entity_ids", "source",
                         "source_entity_id", "min_entity_id",
                         "max_entity_id", "last_entity_id")

    def _source_is_alive(self, entity_id: str) -> bool:
        """(#912) True when whatever FEEDS ``entity_id`` is still live.

        Completes bug class 63 for DERIVED inputs. The sibling rule below
        answers "is the source alive?" for a directly-polled sensor: its source
        is its own poll loop, so a live sibling of the same config entry
        vouches. But bekovan's ``sensor.inverted_power_plugin_solar``
        (2026-09-06) is a Template helper that negates a Shelly plug — and it
        still false-warned on beta.7. A template writes only when its rendered
        value changes, so a flat ``last_reported`` is expected, AND a UI helper
        is the sole entity of its config entry, so no sibling can ever vouch.
        The sibling rule cannot clear it; its liveness is its SOURCE's.

        1. its own config-entry siblings vouch (the directly-polled case), else
        2. if it is a derived/helper platform, follow the source entities it
           derives from — honest if any source reported within the threshold or
           any source's own integration is alive; the source is read from the
           helper's config entry, else from the source attribute the helper
           publishes, and if it publishes neither, a flat derived value is
           still not stall evidence → honest;
        3. otherwise (a real polled sensor with no live sibling) → frozen.

        Round 3 (bekovan again, 2026-09-12, still warning on beta.17): WHICH
        platform an entity belongs to is asked of ``_entity_owner``, not of
        the entity registry alone — the same template declared in
        ``configuration.yaml`` has no ``unique_id``, is in no registry, and
        was falling through step 2 to the polled-sensor verdict.
        """
        if self._integration_is_reporting(entity_id):
            return True
        platform, cid = self._entity_owner(entity_id)
        if platform not in self._DERIVED_PLATFORMS:
            # A directly-polled sensor whose whole entry has gone quiet is the
            # real stall the check exists for. Fail closed (missing information
            # must not silence a warning) — unchanged from the shipped rule.
            return False
        sources = self._resolve_source_entities(entity_id, platform, cid)
        if not sources:
            # A helper that publishes no source anywhere — no config entry to
            # read, no source attribute (a Template, a statistics mean): its
            # ``last_reported`` is a change signal, not a poll signal, so a
            # flat value is honest, not frozen.
            return True
        for src in sources:
            if self._entity_reported_recently(src) or self._integration_is_reporting(src):
                return True
        return False

    def _entity_reported_recently(self, entity_id: str) -> bool:
        """True when ``entity_id`` reported within the freshness threshold."""
        try:
            st = self.hass.states.get(entity_id)
        except Exception:  # noqa: BLE001 — never break a read over a source read
            return False
        if st is None:
            return False
        seen = getattr(st, "last_reported", None)
        if seen is None:
            seen = getattr(st, "last_updated", None)
        if seen is None:
            return False
        try:
            import homeassistant.util.dt as _dt
            age = (_dt.utcnow() - seen).total_seconds()
        except Exception:  # noqa: BLE001 — a mock / naive dt source
            return False
        return (
            isinstance(age, (int, float)) and not isinstance(age, bool)
            and age < self._STALE_THRESHOLD_S
        )

    def _entity_source_info(self, entity_id: str) -> Optional[dict]:
        """(#912) HA's own record of which integration added ``entity_id``.

        ``entity_sources()`` is written for EVERY entity an entity platform
        adds — ``{"domain": "template", "custom_component": ..., optionally
        "config_entry": ...}`` — registered or not. Anything that is not a
        plain mapping (an older core, a test double) is "no answer".
        """
        try:
            from homeassistant.helpers.entity import entity_sources
            info = entity_sources(self.hass).get(entity_id)
        except Exception as e:  # noqa: BLE001 — never break a read over the source map
            # Logged ONCE, because silence here means falling back to the
            # registry alone — exactly the blind spot this round fixed, and a
            # round 4 should see it in a log dump instead of re-deriving it.
            if not self._source_map_unavailable_logged:
                self._source_map_unavailable_logged = True
                _LOGGER.debug(
                    "#912 entity source map unavailable (first time, for %s): %s",
                    entity_id, e,
                )
            return None
        return info if isinstance(info, dict) else None

    def _entity_owner(self, entity_id: str) -> tuple[Optional[str], Optional[str]]:
        """(#912 round 3) Which integration owns ``entity_id``, and under which
        config entry — the entity registry first, then HA's per-entity source
        map for what the registry cannot see.

        The registry is a register of entities that have a ``unique_id``.
        bekovan's ``sensor.inverted_power_plugin_solar`` (2026-09-12, still
        false-warning on beta.17) is a Template sensor declared in
        ``configuration.yaml``, so it has no ``unique_id`` and the registry has
        NOTHING to say about it. Round 2 read that silence as an answer — no
        platform, therefore not derived, therefore a polled sensor whose entry
        has gone quiet — and raised the Repair for the third beta running. The
        registry's silence about an ENTITY is not evidence about its
        INTEGRATION; ``entity_sources()`` is where HA keeps that fact for
        every entity it adds. Still ``(None, None)`` for an entity no platform
        owns at all (a raw ``states.set``) — that is genuinely missing
        information, and the caller stays fail-closed on it.
        """
        platform = cid = None
        try:
            entry = er.async_get(self.hass).async_get(entity_id)
        except Exception:  # noqa: BLE001 — never break a read over the registry
            entry = None
        if entry is not None:
            platform = getattr(entry, "platform", None)
            cid = getattr(entry, "config_entry_id", None)
        if platform and cid:
            return platform, cid
        info = self._entity_source_info(entity_id)
        if info is not None:
            if not platform:
                dom = info.get("domain")
                platform = dom if isinstance(dom, str) else None
            if not cid:
                ce = info.get("config_entry")
                cid = ce if isinstance(ce, str) else None
        return platform, cid

    def _entry_entity_ids(self, cid: str, reg) -> list[str]:
        """(#912) The registry's members of config entry ``cid`` — the
        index-backed answer, and the complete one for every integration whose
        entities carry a ``unique_id``."""
        try:
            return [e.entity_id for e in er.async_entries_for_config_entry(reg, cid)]
        except Exception:  # noqa: BLE001 — never break a read over the registry
            return []

    def _unregistered_entry_entity_ids(self, cid: str) -> list[str]:
        """(#912) The members of config entry ``cid`` the registry never
        listed — the ones their integration added without a ``unique_id``.
        Same unit (one config entry = one connection), just the rest of the
        membership. Scanned only when no registered sibling already answered,
        because this one walks the whole source map."""
        try:
            from homeassistant.helpers.entity import entity_sources
            srcs = entity_sources(self.hass)
        except Exception:  # noqa: BLE001 — never break a read over the source map
            return []
        if not isinstance(srcs, dict):
            return []
        return [eid for eid, info in srcs.items()
                if isinstance(info, dict) and info.get("config_entry") == cid]

    def _any_reported_recently(self, entity_ids, skip: str, now) -> bool:
        """True when any of ``entity_ids`` (excluding ``skip``) reported within
        the freshness threshold."""
        for eid in entity_ids:
            if eid == skip:
                continue
            try:
                st = self.hass.states.get(eid)
            except Exception:  # noqa: BLE001 — never break a read over a sibling
                continue
            if st is None:
                continue
            seen = getattr(st, "last_reported", None)
            if seen is None:
                seen = getattr(st, "last_updated", None)
            if seen is None:
                continue
            try:
                age = (now - seen).total_seconds()
            except Exception:  # noqa: BLE001 — a mock / naive dt sibling
                continue
            if isinstance(age, (int, float)) and not isinstance(age, bool) \
                    and age < self._STALE_THRESHOLD_S:
                return True
        return False

    def _resolve_source_entities(self, entity_id: str, platform: Optional[str],
                                 cid: Optional[str]) -> list[str]:
        """(#912) The entity ids a derived sensor draws from, read from its
        helper config entry's options/data.

        A Template stores its source inside the template string
        (``states('sensor.shelly_plug_power')``); utility_meter / derivative /
        integration store it under ``source``; min_max / group under
        ``entity_ids``; threshold / statistics under ``entity_id``. Rather than
        special-case each helper's key, scan every string in options+data for
        entity-id-shaped tokens and keep the ones that resolve to a real state
        — one rule for every helper, present and future.

        A YAML-declared helper has NO config entry to read, and simply calling
        it untraceable would hand every such wrapper the honest verdict with
        no evidence at all — a legacy ``filter`` smoothing a modbus meter would
        never report the stall it exists to pass through. So when the config
        entry says nothing, ask the entity itself: helpers publish what they
        derive from in their own attributes, under the keys in
        ``_SOURCE_ATTR_KEYS`` — read by key, never by scanning every attribute
        value, and never at all for a Template (see that constant).

        What stays untraceable, and therefore honest: a Template; a
        ``statistics`` or a ``min_max`` mean, which publish no source; any
        helper that keeps its source to itself. That is the standing
        trade-off of this rule — a flat derived value is a change signal, not
        a poll stall, and accusing it is the bug this issue is about.
        """
        found: set[str] = set()
        if cid:
            try:
                ce = self.hass.config_entries.async_get_entry(cid)
            except Exception:  # noqa: BLE001 — never break a read over config entries
                ce = None
            if ce is not None:
                for blob in (getattr(ce, "options", None), getattr(ce, "data", None)):
                    self._collect_entity_ids(blob, found)
        if not found and platform != "template":
            # Fallback only: a UI helper's options are the authoritative
            # source list, so attributes are never allowed to add a second
            # opinion to it — they answer only where it is silent.
            try:
                attrs = getattr(self.hass.states.get(entity_id), "attributes", None)
            except Exception:  # noqa: BLE001 — never break a read over a state
                attrs = None
            if isinstance(attrs, dict):
                for key in self._SOURCE_ATTR_KEYS:
                    if key in attrs:
                        self._collect_entity_ids(attrs[key], found)
        found.discard(entity_id)
        return list(found)

    def _collect_entity_ids(self, blob, out: set, _depth: int = 0) -> None:
        """Walk a config-entry options/data blob and add every entity-id-shaped
        token that resolves to a real state. Validating against the state
        machine drops false hits (``template_type: sensor`` has no dot; a stray
        ``foo.bar`` that is not an entity is skipped). The depth cap is a
        belt-and-braces guard — a config-entry blob is acyclic JSON — so a
        pathological/self-referential mock can never spin."""
        if _depth > 6:
            return
        if isinstance(blob, str):
            cands = {m.group(0) for m in self._ENTITY_ID_RE.finditer(blob)}
            cands |= {f"{m.group(1)}.{m.group(2)}"
                      for m in self._STATES_OBJ_RE.finditer(blob)}
            for cand in cands:
                try:
                    if self.hass.states.get(cand) is not None:
                        out.add(cand)
                except Exception:  # noqa: BLE001 — never break a read over a candidate
                    continue
        elif isinstance(blob, dict):
            for v in blob.values():
                self._collect_entity_ids(v, out, _depth + 1)
        elif isinstance(blob, (list, tuple, set)):
            for v in blob:
                self._collect_entity_ids(v, out, _depth + 1)

    def _integration_is_reporting(self, entity_id: str) -> bool:
        """(#912) True when ANY sibling entity of ``entity_id``'s config entry
        reported within the freshness threshold — the integration is alive.

        One rule instead of a predicate per domain (#851 added solar+night;
        the next would have been export+importing, then battery+idle, …): a
        sensor is frozen only if its own integration has gone quiet. A
        genuinely stalled modbus/cloud connection silences every entity of
        the entry, so no sibling corroborates and the warning stands. Cached
        per entry for a few seconds so the three fast-power reads of one
        cycle scan the entry once. The entry comes from ``_entity_owner`` and
        its membership from ``_entry_entity_ids`` plus (only when no
        registered sibling answered) ``_unregistered_entry_entity_ids``, so an
        entity the registry never saw — as a subject OR as a vouching sibling
        — still has an owner and still has siblings. No owning config entry at all → False: missing information
        must not silence a warning.
        """
        try:
            reg = er.async_get(self.hass)
        except Exception:  # noqa: BLE001 — never break a read over the registry
            return False
        cid = self._entity_owner(entity_id)[1]
        if not cid:
            return False
        now_mono = time.monotonic()
        cached = self._entry_alive_cache.get(cid)
        if cached is not None and now_mono - cached[0] < self._ENTRY_ALIVE_CACHE_S:
            return cached[1]
        alive = False
        try:
            import homeassistant.util.dt as _dt
            now = _dt.utcnow()
            alive = self._any_reported_recently(
                self._entry_entity_ids(cid, reg), entity_id, now)
            if not alive:
                # Only now pay for the source-map walk: the registered members
                # answered "nobody", and an unregistered one may still vouch.
                alive = self._any_reported_recently(
                    self._unregistered_entry_entity_ids(cid), entity_id, now)
        except Exception:  # noqa: BLE001 — never break a read over the registry
            alive = False
        self._entry_alive_cache[cid] = (now_mono, alive)
        return alive

    def _read_binary_sensor(self, entity_id: Optional[str], name: str) -> bool:
        """Read a binary sensor or status sensor value.

        Supports both binary_sensor (on/off) and regular sensor entities
        used by chargers like Easee that expose status as a sensor (#68).
        """
        if not entity_id:
            return False

        state = self.hass.states.get(entity_id)
        if not state:
            _LOGGER.debug("Sensor %s (%s) not found", entity_id, name)
            return False

        s = state.state.lower()
        if s == "on":
            return True
        if s in ("off", "unknown", "unavailable"):
            return False
        # Regular sensor status values (Easee, Wallbox, OCPP, Ohme, Alfen, …).
        # #833: these used to be two hardcoded tuples here, which drifted from
        # the cross-brand vocabulary in ``status_enum.py`` — the plug tuple
        # lost "paused" and "locked", so a Wallbox sitting idle-but-plugged
        # read as "no car" and no session ever started (discussion #821). Both
        # readers now delegate, so one place answers per brand and the lists
        # cannot disagree again. Unrecognised → fall through to the numeric
        # heuristic below, exactly as before.
        if name == "ev_plug":
            present = is_cable_present(s)
            if present is not None:
                return present
        elif name == "ev_charging":
            status = classify_charger_status(s)
            if status != "unknown":
                return status == "charging"
        # Numeric: treat > 0 as True (e.g. power sensor as charging indicator)
        try:
            return float(s) > 0
        except (ValueError, TypeError):
            pass
        return False

    def _read_ev_connection_status(
        self, readings: PowerReadings, ev_chargers: list,
    ) -> None:
        """Fill ``ev_connected`` / ``ev_charging`` + the per-charger maps.

        Per-charger sensors win whenever ANY charger in the list defines one
        — including a SINGLE config-flow charger whose plug/charging sensors
        live in ``ev_chargers[0]`` rather than the flat top-level keys (#616).
        The old ``len(ev_chargers) > 1`` guard treated a lone charger as
        "no fleet" and fell back to the legacy top-level ``ev_plug_sensor``,
        which is empty when the charger's config lives only in the list — so
        the fleet ``ev_connected`` stayed False while ``charger_<id>_connected``
        (read straight off the charger's own sensor in the coordinator's
        per-charger session loop) was True. ``build_charger_view`` then saw an
        empty per-charger map, fell back to the False fleet OR, and the EV
        policy reported "min_plus_solar but EV disconnected" → commanded 0 A
        forever. This mirrors the ``ev_power`` block, already fixed for the
        exact same single-charger-in-list reason (see the ``any(...)`` guard
        there). Shared by both read paths so the guard can't drift again.

        A signal that NO charger defines still falls back to the legacy
        top-level sensor, so a mixed config (nested plug sensor but a flat
        charging sensor, or vice-versa) isn't silently zeroed.
        """
        has_pc_connected = any(c.get("ev_connected_sensor") for c in ev_chargers)
        has_pc_charging = any(c.get("ev_charging_sensor") for c in ev_chargers)
        if not (has_pc_connected or has_pc_charging):
            readings.ev_connected = self._read_binary_sensor(
                self.config.ev_plug_sensor, "ev_plug"
            )
            readings.ev_charging = self._read_binary_sensor(
                self.config.ev_charging_sensor, "ev_charging"
            )
            self._gate_ev_charging_on_power(readings, ev_chargers)
            return

        any_connected = False
        any_charging = False
        for charger_cfg in ev_chargers:
            cid = charger_cfg.get("id")
            conn_sensor = charger_cfg.get("ev_connected_sensor")
            chrg_sensor = charger_cfg.get("ev_charging_sensor")
            # Read each sensor exactly once (avoid double side-effects / log
            # spam), then feed both the fleet OR and the per-charger map from
            # the same value.
            pc_connected = bool(
                conn_sensor and self._read_binary_sensor(conn_sensor, "ev_plug")
            )
            pc_charging = bool(
                chrg_sensor and self._read_binary_sensor(chrg_sensor, "ev_charging")
            )
            if pc_connected:
                any_connected = True
            if pc_charging:
                any_charging = True
            # Only populate the map when a per-charger sensor is configured —
            # an absent sensor means we can't know THIS charger's individual
            # state, so leave it unset and let build_view keep the documented
            # fleet-OR fallback.
            if cid and conn_sensor:
                readings.ev_connected_per_charger[cid] = pc_connected
            if cid and chrg_sensor:
                readings.ev_charging_per_charger[cid] = pc_charging
        # Per-signal legacy fallback: if NO charger defines a given sensor,
        # read the flat top-level key so a mixed config (nested plug sensor
        # but a flat charging sensor, or vice-versa) isn't silently zeroed.
        # Restricted to the single/legacy case (``len <= 1``): for a genuine
        # multi-charger fleet the flat keys are just charger[0]'s mirror and
        # were NEVER OR'd in separately by the old ``len > 1`` branch — keep
        # ``any_*`` alone there so this refactor is byte-for-byte behaviour on
        # multi-charger installs.
        single_or_legacy = len(ev_chargers) <= 1
        readings.ev_connected = (
            any_connected if has_pc_connected or not single_or_legacy
            else self._read_binary_sensor(self.config.ev_plug_sensor, "ev_plug")
        )
        readings.ev_charging = (
            any_charging if has_pc_charging or not single_or_legacy
            else self._read_binary_sensor(self.config.ev_charging_sensor, "ev_charging")
        )
        self._gate_ev_charging_on_power(readings, ev_chargers)

    def _gate_ev_charging_on_power(
        self, readings: PowerReadings, ev_chargers: list,
    ) -> None:
        """#739 — the published charging badge honors the 500 W floor.

        ``readings.ev_charging`` was the raw brand charging boolean — the
        signal the codebase itself documents to distrust (KEBA's lags
        ~5 s (#289); numeric state codes read truthy at idle through the
        ``float(s) > 0`` fallback). At 140 W standby the badge said
        "Charging" with the charger disabled. Whenever a power source is
        configured, the badge now requires actual draw above
        ``EV_ACTIVE_CHARGE_FLOOR_W`` — the same rule every adapter's
        ``actual_charging`` already applies. Installs with only a
        charging boolean keep the raw signal (nothing better exists).

        Per-charger entries are judged on their OWN power reading; the
        fleet flag is re-OR'd from the gated map so the two can't
        disagree.
        """
        # Per-charger: gate each entry that has its own power reading.
        gated_any = False
        for cid, was_charging in list(
            readings.ev_charging_per_charger.items()
        ):
            if not was_charging:
                continue
            pc_power = readings.ev_power_per_charger.get(cid)
            if pc_power is None:
                continue  # no power source for THIS charger — keep raw
            if float(pc_power) <= EV_ACTIVE_CHARGE_FLOOR_W:
                readings.ev_charging_per_charger[cid] = False
                gated_any = True
        if gated_any:
            readings.ev_charging = any(
                readings.ev_charging_per_charger.values()
            )

        # Fleet: gate only when a power source exists (flat/legacy key or
        # any nested per-charger power sensor — the fleet sum is real).
        power_available = bool(
            getattr(self.config, "ev_power_sensor", None)
            or any(
                c.get("ev_charging_power_sensor") for c in ev_chargers
            )
        )
        if (
            power_available
            and readings.ev_charging
            and float(readings.ev_power or 0.0) <= EV_ACTIVE_CHARGE_FLOOR_W
        ):
            readings.ev_charging = False

    def _infer_fleet_connection_from_physics(
        self, readings: PowerReadings,
    ) -> None:
        """Physics defence against a lying plug sensor (#285+1), shared
        by the energy-dashboard and legacy read paths.

        Current cannot flow without a connection: if actual charging
        power flows (above ``EV_ACTIVE_CHARGE_FLOOR_W`` — #739 raised
        this from 100 W, which sat below KEBA's own standby draw) or the
        gated charging badge is on, the plug sensor is wrong.
        """
        if not readings.ev_connected and (
            readings.ev_charging
            or readings.ev_power > EV_ACTIVE_CHARGE_FLOOR_W
        ):
            # (#1017) Once per episode, not once per cycle: a plug sensor
            # that lies for a whole session used to write this line every
            # 30 s. The DEBUG transition below re-arms it for the next one.
            log_on_change(
                _LOGGER, "ev_connected:physics", logging.WARNING,
                "ev_connected inferred from physics: plug sensor reported off "
                "but ev_power=%.0fW / ev_charging=%s. Treating as connected. "
                "(Upstream charger-integration bug protection — see #285+1 "
                "in CHANGELOG.)",
                readings.ev_power, readings.ev_charging,
            )
            readings.ev_connected = True
        else:
            log_on_change(
                _LOGGER, "ev_connected:physics", logging.DEBUG,
                "ev_connected: plug sensor and power agree (#285+1)",
            )

    def _infer_per_charger_connection_from_physics(
        self, readings: PowerReadings,
    ) -> None:
        """Mirror the fleet-level physics defence into the per-charger map (#584).

        The fleet ``ev_connected`` correction (a lying plug sensor that
        reports "off" while current flows — #285+1) must also reach the
        per-charger map, because ``build_charger_view`` now gates each
        charger on ITS OWN entry first. Without this, a charger whose plug
        sensor lies during an HA restart would stop being supervised on
        multi-charger fleets — the exact bug #285+1 fixed.

        Attribution is per-charger: only flip a charger whose own power
        sensor shows draw (the 500 W floor rules out standby, #739) or
        whose own charging sensor reads on. The legacy reader path
        doesn't populate ``ev_power_per_charger``, so there it relies on
        the charging map.
        """
        for cid, connected in list(readings.ev_connected_per_charger.items()):
            if connected:
                continue
            pc_power = readings.ev_power_per_charger.get(cid, 0.0) or 0.0
            pc_charging = readings.ev_charging_per_charger.get(cid, False)
            if pc_power > EV_ACTIVE_CHARGE_FLOOR_W or pc_charging:
                log_on_change(
                    _LOGGER, f"ev_connected:physics:{cid}", logging.WARNING,
                    "ev_connected_per_charger[%s] inferred from physics: plug "
                    "sensor reported off but power=%.0fW / charging=%s. Treating "
                    "as connected. (#285+1 multi-charger protection.)",
                    cid, pc_power, pc_charging,
                )
                readings.ev_connected_per_charger[cid] = True
            else:
                log_on_change(
                    _LOGGER, f"ev_connected:physics:{cid}", logging.DEBUG,
                    "ev_connected_per_charger[%s]: plug sensor and power agree",
                    cid,
                )

    def detect_battery_cycles_sensor(self, battery_anchor_entity: Optional[str]) -> Optional[str]:
        """#593 — autodetect a battery lifetime-cycle sensor on the SAME device
        as the battery power/SOC sensor (keyword scan), so Sonnen/Huawei/etc.
        users get the manufacturer's real cycle count without configuring
        anything. The manual ``battery_cycles_sensor`` override wins over this
        (resolved in the coordinator); this is the primary autodetect path.
        Cached per reader instance. Returns a numeric-validated sensor id or None.
        """
        if getattr(self, "_cycles_sensor_cache", _CYCLES_UNSET) is not _CYCLES_UNSET:
            return self._cycles_sensor_cache
        result = None
        if battery_anchor_entity and "." in battery_anchor_entity:
            try:
                registry = er.async_get(self.hass)
                anchor = registry.async_get(battery_anchor_entity)
                if anchor and anchor.device_id:
                    for entry in er.async_entries_for_device(registry, anchor.device_id):
                        if entry.domain != "sensor":
                            continue
                        eid = entry.entity_id
                        if not any(kw in eid.lower() for kw in _CYCLE_KEYWORDS):
                            continue
                        st = self.hass.states.get(eid)
                        if st is not None and st.state not in ("unknown", "unavailable", None):
                            try:
                                if finite_float(st.state) >= 0:
                                    _LOGGER.info(
                                        "Auto-detected battery cycles sensor: %s = %s (#593)",
                                        eid, st.state,
                                    )
                                    result = eid
                                    break
                            except (ValueError, TypeError):
                                continue
            except Exception as e:  # noqa: BLE001 — best-effort autodetect
                _LOGGER.debug("Battery cycles autodetect failed: %s", e)
        self._cycles_sensor_cache = result
        return result

    def _resolve_solar_anchor(
        self, solar_anchor_entity: Optional[str],
    ) -> Optional[str]:
        """Which entity names the inverter device (#743).

        The configured ``solar_production_sensor`` when there is one —
        but most installs (HA-PROD included) leave it empty and let SEM
        take solar from the Energy Dashboard, so the ED-resolved solar
        entity is the anchor of record. Power first; if solar power is
        derived rather than read (``stat_rate``), the lifetime-yield
        counter sits on the same device and anchors just as well.
        """
        if solar_anchor_entity:
            return solar_anchor_entity
        ed = getattr(self, "_energy_dashboard_config", None)
        if ed is None:
            return None
        return getattr(ed, "solar_power", None) or getattr(
            ed, "solar_energy", None,
        ) or None

    def detect_export_limit_entity(
        self, solar_anchor_entity: Optional[str],
    ) -> Optional[str]:
        """#743 — autodetect the inverter's export-limit entity on the
        same device as the solar power sensor (the #593 keyword-scan
        pattern). Brands covered by ``EXPORT_LIMIT_KEYWORDS``; the
        manual ``export_limit_entity`` config override wins upstream.
        Cached per reader instance; returns an entity id or None.
        """
        if getattr(self, "_export_limit_cache", _CYCLES_UNSET) is not _CYCLES_UNSET:
            return self._export_limit_cache
        result = None
        solar_anchor_entity = self._resolve_solar_anchor(solar_anchor_entity)
        if not solar_anchor_entity:
            # The Energy-Dashboard config can arrive after the first
            # cycle — no anchor yet is "ask again", not "none exists".
            return None
        if solar_anchor_entity and "." in solar_anchor_entity:
            try:
                registry = er.async_get(self.hass)
                anchor = registry.async_get(solar_anchor_entity)
                if anchor and anchor.device_id:
                    for entry in er.async_entries_for_device(
                        registry, anchor.device_id,
                    ):
                        if entry.domain not in ("number", "sensor", "select"):
                            continue
                        name = entry.entity_id.split(".", 1)[1]
                        if any(k in name for k in EXPORT_LIMIT_KEYWORDS):
                            _LOGGER.info(
                                "Auto-detected export-limit entity: %s (#743)",
                                entry.entity_id,
                            )
                            result = entry.entity_id
                            break
            except Exception as e:  # noqa: BLE001 — best-effort autodetect
                _LOGGER.debug("Export-limit autodetect failed: %s", e)
        self._export_limit_cache = result
        # (#996) a miss from a scan before HA finished starting is not a "no"
        self._export_limit_read_running = (
            getattr(self.hass, "state", None) is CoreState.running)
        return result

    def invalidate_export_limit_cache(self) -> None:
        """(#996) Scan again on the next ask — an inverter entity appeared."""
        self._export_limit_cache = _CYCLES_UNSET

    def export_limit_answer(self, solar_anchor_entity: Optional[str]) -> Optional[bool]:
        """(#996) Did the registry scan find an export-limit entity? True /
        False after it ran; None when there was no solar anchor to scan
        from — "could not ask" is UNKNOWN to the install-modules oracle,
        never ABSENT (#925)."""
        import time as _time
        running = getattr(self.hass, "state", None) is CoreState.running
        cached = getattr(self, "_export_limit_cache", _CYCLES_UNSET)
        now = _time.monotonic()
        if cached is None and running and (
                not getattr(self, "_export_limit_read_running", False)
                or now - getattr(self, "_export_limit_scanned_at", 0.0)
                >= EXPORT_LIMIT_RESCAN_S):
            # A miss is looked at again: once HA is running, then at most
            # every EXPORT_LIMIT_RESCAN_S — an entity may be renamed to an
            # export-limit word, or enabled, on the inverter's device.
            self.invalidate_export_limit_cache()
            self._export_limit_scanned_at = now
        self.detect_export_limit_entity(solar_anchor_entity)
        cached = getattr(self, "_export_limit_cache", _CYCLES_UNSET)
        if isinstance(cached, str):
            # The capability is "the entity exists and is enabled on the
            # inverter" — a registry fact. A found entity that has since
            # been removed is looked for again; a disabled one counts as
            # missing (SEM cannot write it).
            try:
                entry = er.async_get(self.hass).async_get(cached)
            except Exception:  # noqa: BLE001 — no registry, no answer
                return None
            if entry is None:
                self.invalidate_export_limit_cache()
                self.detect_export_limit_entity(solar_anchor_entity)
                cached = getattr(self, "_export_limit_cache", _CYCLES_UNSET)
            elif entry.disabled_by is not None:
                return False if running else None
        if cached is _CYCLES_UNSET:
            return None
        if cached is None and not getattr(self, "_export_limit_read_running", False):
            return None
        return cached is not None

    def _auto_detect_battery_soc(self, battery_power_entity: str) -> Optional[str]:
        """Auto-detect battery SOC sensor from the same device as the power sensor.

        Strategy:
        1. Try prefix-based matching (fast, works for Huawei/generic)
        2. If that fails, look up the device via entity registry and search
           all sensor entities on the same device for SOC keywords (#174)

        Common patterns:
        - Huawei: sensor.battery_1_batterieladung (from battery_1_lade_entladeleistung)
        - GoodWe: sensor.goodwe_battery_soc (from sensor.goodwe_pbattery1)
        - Generic: sensor.battery_1_soc, sensor.battery_1_state_of_charge

        The answer STICKS (#638 finding #3). Every strategy below rejects a
        candidate that is currently ``unavailable`` — sound when choosing
        between candidates, wrong as a permanent verdict, because it makes a
        unit's SOC sensor IDENTITY depend on whether it happens to be
        reporting this cycle. On TEST that turned a blip on battery 1 into
        "battery 1 has no SOC sensor", and the two-battery fleet average
        became battery 2's SOC alone — 65% instead of 78.5%, with nothing
        downstream able to tell. Once resolved, the mapping is remembered and
        a later unavailable state is what it actually is: a read failure of a
        known sensor.

        (#1373) A battery the user gave a SOC sensor in HA's battery dialog
        (``stat_soc``) reads that sensor, readable or not. Nothing is
        guessed for it: the guess read a status code on its device as 0 %.
        """
        if not battery_power_entity or "." not in battery_power_entity:
            return None

        own = unit_soc_sensor(
            getattr(self, "_energy_dashboard_config", None), battery_power_entity)
        if own:
            # A pick that names no sensor (renamed, removed) is a config
            # gap: no SOC for this battery, and still no guess.
            return own if _picked_soc_present(self.hass, own) else None

        # (#1373) another battery's pick is never this one's guess
        taken = other_battery_socs(
            getattr(self, "_energy_dashboard_config", None), battery_power_entity)
        cached = self._soc_entity_by_power.get(battery_power_entity)
        if cached in taken:
            self._soc_entity_by_power.pop(battery_power_entity, None)
            cached = None
        if cached:
            # Still a real entity? Then it is ours, readable or not. Only a
            # vanished entity (renamed, integration removed) earns a re-detect.
            if self.hass.states.get(cached) is not None:
                return cached
            self._soc_entity_by_power.pop(battery_power_entity, None)
            _LOGGER.debug(
                "Battery SOC sensor %s for %s disappeared — re-detecting",
                cached, battery_power_entity)

        soc_keywords = list(_SOC_NAME_KEYWORDS)

        # Strategy 1: Prefix-based matching (fast path). Try progressively
        # SHORTER stems, longest first, so an indexed device like
        # ``test_battery_2_power`` matches ``sensor.test_battery_2_soc``
        # (stem ``test_battery_2``) before falling back to the 2-part
        # ``battery_1`` prefix that finds Huawei's
        # ``sensor.battery_1_batterieladung``. The 2-part-only heuristic
        # missed any ``<vendor>_<name>_<index>_power`` battery (#523 —
        # per-battery tiles showed 0% SOC on multi-battery installs).
        # (#1373) In a fleet, only the stems no other battery's name shares.
        for prefix in _own_stems(
                getattr(self, "_energy_dashboard_config", None),
                battery_power_entity):
            result = self._try_soc_candidates(prefix, [
                kw for kw in soc_keywords
                if f"sensor.{prefix}_{kw}" not in taken])
            if result:
                self._soc_entity_by_power[battery_power_entity] = result
                return result

        # Strategy 2: Device registry lookup — find all entities on the same
        # device and check for SOC keywords. This handles integrations where
        # battery power and SOC have different name prefixes (e.g., GoodWe:
        # sensor.goodwe_pbattery1 vs sensor.goodwe_battery_soc)
        try:
            registry = er.async_get(self.hass)
            power_entry = registry.async_get(battery_power_entity)
            if power_entry and power_entry.device_id:
                device_entities = er.async_entries_for_device(
                    registry, power_entry.device_id
                )
                # (#1373) Ranked, not first in registry order: a sensor HA
                # declares a battery level (device class battery, %) beats
                # one found by its name, and a name match counts only in %.
                # Rank 0: both; 1: declared only; 2: name in % only;
                # 3: a setting (``min_soc``, ``soc_set``), declared or not;
                # 4 (#1375): a name with no unit, one battery only.
                one_battery = len(battery_units(
                    getattr(self, "_energy_dashboard_config", None))) < 2
                best: Optional[tuple[int, str, float]] = None
                for entity_entry in device_entities:
                    if entity_entry.domain != "sensor":
                        continue
                    eid = entity_entry.entity_id
                    if eid in taken:                       # (#1373)
                        continue
                    eid_lower = eid.lower()
                    state = self.hass.states.get(eid)
                    # Accept by name keyword OR by the canonical SOC signature:
                    # device_class "battery" + unit "%". The latter catches
                    # integrations that name SOC unconventionally — e.g. SolaX
                    # solax-modbus calls it "Battery Capacity"
                    # (sensor.*_battery_capacity), which no SOC keyword matches (#250).
                    if state is None or state.state in ("unknown", "unavailable", None):
                        continue
                    dc = state.attributes.get("device_class")
                    unit = (state.attributes.get("unit_of_measurement") or "").strip()
                    by_signature = dc == "battery" and unit == "%"
                    # (#1373) "soc" in a name is a level only in %: a
                    # ``soc_status`` / ``soc_limit`` code (no unit, 0 = normal)
                    # was taken first and read as 0 %.
                    by_name = any(kw in eid_lower for kw in soc_keywords)
                    by_keyword = by_name and _soc_shaped(dc, unit)
                    # (#1375) one battery: a name with no unit, last of all
                    by_bare = (by_name and not by_keyword and one_battery
                               and _soc_unitless_level(
                                   eid, dc, unit, battery_power_entity))
                    if not (by_keyword or by_signature or by_bare):
                        continue
                    rank = (3 if _soc_setting(eid, battery_power_entity)
                            else 0 if by_keyword and by_signature
                            else 1 if by_signature
                            else 2 if by_keyword else 4)
                    if best is not None and best[0] <= rank:
                        continue
                    try:
                        val = finite_float(state.state)
                    except (ValueError, TypeError):
                        _LOGGER.debug("Battery SOC candidate %s not numeric: %r (#259)", eid, state.state)
                        continue
                    if 0 <= val <= 100:
                        best = (rank, eid, val)
                if best is not None:
                    _rank, eid, val = best
                    if not getattr(self, '_battery_soc_logged', False):
                        _LOGGER.info(
                            "Auto-detected battery SOC via device registry: %s = %.0f%%",
                            eid, val,
                        )
                        self._battery_soc_logged = True
                    self._soc_entity_by_power[battery_power_entity] = eid
                    return eid
        except Exception as e:
            _LOGGER.debug("Device registry SOC lookup failed: %s", e)

        # Strategy 3: guarded global last-resort scan (#529). Some installs
        # expose the battery SOC on a DIFFERENT device than the power sensor
        # (or as a standalone template helper) — e.g. Huawei users with a
        # generic ``sensor.battery_state_of_charge`` that the HA Energy
        # Dashboard reads fine but neither the name-prefix nor the same-device
        # scan above can reach. Fall back to a whole-system scan, but only
        # commit when EXACTLY ONE sensor is an unambiguous HOME-battery SOC —
        # a name SOC-keyword AND a ``%`` unit, excluding EV/vehicle/phone
        # batteries. Zero or multiple matches → return None (never guess).
        # (#1373) Never for one battery of a fleet: the one SOC sensor in the
        # house cannot be the level of two batteries. b2, its own level not
        # up yet, took b1's and kept it.
        if len(battery_units(getattr(self, "_energy_dashboard_config", None))) > 1:
            return None
        try:
            # "charger"/"wallbox" (#695): an EV charger that exposes the
            # CAR's SOC (Easee, Zaptec, OpenWB — and the rig's
            # ``mock_charger_2_soc``) is a vehicle battery, not the house
            # battery, but carries none of the vehicle keywords.
            _EXCLUDE = ("ev", "car", "vehicle", "charger", "wallbox",
                        "phone", "iphone", "laptop",
                        "tablet", "watch", "device_tracker")
            candidates: list[str] = []
            try:
                registry = er.async_get(self.hass)
            except Exception:  # noqa: BLE001 — the predicate asks again
                registry = None
            for state in self.hass.states.async_all("sensor"):
                eid = state.entity_id
                eid_lower = eid.lower()
                if any(x in eid_lower for x in _EXCLUDE):
                    continue
                unit = (state.attributes.get("unit_of_measurement") or "").strip()
                if unit != "%":
                    continue
                # (#1103) ``sensor.sem_battery_soc`` is SEM's copy of the SOC
                # this scan is looking for. Counted, it made every house with
                # a real SOC sensor two candidates, and so none.
                if is_sem_entity(self.hass, eid, registry):
                    continue
                if eid in taken:            # (#1373) another battery's pick
                    continue
                # Accept by SOC-keyword name OR by the canonical battery SOC
                # signature (device_class=battery + %). The signature path is
                # what catches a localized name with no English keyword — e.g.
                # the Dutch ``sensor.*_batterijpercentage`` (#529, DavidVM1982).
                by_keyword = any(kw in eid_lower for kw in soc_keywords)
                by_signature = state.attributes.get("device_class") == "battery"
                if not (by_keyword or by_signature):
                    continue
                if state.state in ("unknown", "unavailable", None):
                    continue
                try:
                    val = finite_float(state.state)
                except (ValueError, TypeError):
                    continue
                if 0 <= val <= 100:
                    candidates.append(eid)
            if len(candidates) == 1:
                if not getattr(self, "_battery_soc_logged", False):
                    _LOGGER.info(
                        "Auto-detected battery SOC via global scan (#529): %s",
                        candidates[0],
                    )
                    self._battery_soc_logged = True
                self._soc_entity_by_power[battery_power_entity] = candidates[0]
                return candidates[0]
            if len(candidates) > 1:
                _LOGGER.debug(
                    "Battery SOC global scan ambiguous (%d candidates: %s) — "
                    "set battery_soc_sensor explicitly (#529)",
                    len(candidates), candidates,
                )
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Battery SOC global scan failed: %s", e)

        return None

    def _soc_candidate_exists(self, battery_power_entity: str) -> bool:
        """Does a SOC sensor for this unit EXIST — readable or not?

        Detection only commits to a candidate it can read a value from, and
        it should stay that way: the value is how it picks between candidates.
        But that makes two very different worlds give the same answer — a
        sensor still coming up, and no sensor at all. Only one of them ever
        resolves, so waiting is right for one and pointless for the other, and
        the caller has to be able to tell which it is. The sticky map can't
        answer that on the first pass (nothing has been read yet, which is
        exactly the boot case that stamped a night plan on half a fleet on
        TEST), so existence is asked here WITHOUT looking at any value.

        (#1140) The sensor it finds is noted as read: SEM would read it if
        it answered, so a Repair filed for it is not an orphan.

        Deliberately no counterpart to detection's strategy 3 (the global
        last-resort scan): that one only commits when exactly one sensor in
        the whole system is unambiguous, which is a guess, not the identity of
        THIS unit's sensor. Nothing to wait for there.
        """
        if not battery_power_entity or "." not in battery_power_entity:
            return False

        try:
            registry = er.async_get(self.hass)
            # A registry we cannot QUERY is no registry, and only a query
            # proves it: with a stubbed hass, ``async_get`` above happily
            # returns a half-built EntityRegistry that then raises
            # AttributeError on first lookup. Settle it once here rather than
            # at every candidate below. (Load-bearing — dropping this line
            # breaks the mock-hass battery tests in
            # tests/test_multi_device_aggregation.py.)
            registry.async_get(battery_power_entity)
        except Exception:  # noqa: BLE001 — no usable registry (stub hass)
            registry = None

        def _present(eid: str) -> bool:
            if self.hass.states.get(eid) is not None:
                return True
            if registry is None:
                return False
            entry = registry.async_get(eid)
            return bool(entry and not entry.disabled_by)

        # (#1373) A battery's own pick is its SOC sensor: it is there, or
        # there is nothing to wait for. No name is asked for it.
        own = unit_soc_sensor(
            getattr(self, "_energy_dashboard_config", None), battery_power_entity)
        if own:
            return _picked_soc_present(self.hass, own)
        taken = other_battery_socs(
            getattr(self, "_energy_dashboard_config", None), battery_power_entity)

        # Same longest-stem-first walk as detection's strategy 1.
        for prefix in _own_stems(
                getattr(self, "_energy_dashboard_config", None),
                battery_power_entity):
            for keyword in _SOC_NAME_KEYWORDS:
                if f"sensor.{prefix}_{keyword}" in taken:
                    continue
                if _present(f"sensor.{prefix}_{keyword}"):
                    _note_read(self, f"sensor.{prefix}_{keyword}")  # (#1140)
                    return True

        one_battery = len(battery_units(
            getattr(self, "_energy_dashboard_config", None))) < 2   # (#1375)
        # Same-device scan, registry-only: an entity that has not published a
        # first state yet still carries its device class and unit here.
        try:
            if registry is not None:
                power_entry = registry.async_get(battery_power_entity)
                if power_entry and power_entry.device_id:
                    for entry in er.async_entries_for_device(
                            registry, power_entry.device_id):
                        if entry.domain != "sensor" or entry.disabled_by:
                            continue
                        if entry.entity_id in taken:       # (#1373)
                            continue
                        eid_lower = entry.entity_id.lower()
                        # (#1373) the same rule as detection: a name that
                        # holds "soc" counts only in %. Its unit is the
                        # state's, else the registry's; with neither, it
                        # may still come up as a level, so it counts.
                        if any(kw in eid_lower for kw in _SOC_NAME_KEYWORDS):
                            st = self.hass.states.get(entry.entity_id)
                            attrs = st.attributes if st is not None else {}
                            st_unit = (attrs.get("unit_of_measurement")
                                       or entry.unit_of_measurement)
                            st_dc = (attrs.get("device_class")
                                     or getattr(entry, "device_class", None)
                                     or entry.original_device_class)
                            if ((st is None and st_unit is None)
                                    or _soc_shaped(st_dc, st_unit)
                                    or (one_battery and _soc_unitless_level(
                                        entry.entity_id, st_dc, st_unit,
                                        battery_power_entity))):
                                _note_read(self, entry.entity_id)  # (#1140)
                                return True
                        # Looser than detection's signature check on purpose:
                        # the registry may carry no unit for an entity that
                        # has never been added, and this probe only decides
                        # whether waiting is worthwhile — not which sensor to
                        # read. A battery device class is enough for that.
                        unit = (entry.unit_of_measurement or "").strip()
                        if (entry.original_device_class == "battery"
                                and unit in ("", "%")):
                            _note_read(self, entry.entity_id)   # (#1140)
                            return True
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("Battery SOC existence probe failed: %s", e)

        return False

    def _try_soc_candidates(self, prefix: str, soc_keywords: list) -> Optional[str]:
        """Try prefix + keyword combinations to find SOC entity."""
        for keyword in soc_keywords:
            candidate = f"sensor.{prefix}_{keyword}"
            state = self.hass.states.get(candidate)
            if state and state.state not in ("unknown", "unavailable", None):
                try:
                    val = finite_float(state.state)
                    if 0 <= val <= 100:
                        if not getattr(self, '_battery_soc_logged', False):
                            _LOGGER.info("Auto-detected battery SOC: %s = %.0f%%", candidate, val)
                            self._battery_soc_logged = True
                        return candidate
                except (ValueError, TypeError):
                    _LOGGER.debug("Battery SOC candidate %s not numeric: %r (#259)", candidate, state.state)
        return None

    def auto_detect_battery_capacity_kwh(self) -> Optional[float]:
        """Auto-detect battery rated capacity from inverter sensors (#84).

        Searches for a capacity/rated sensor on the same device as the
        battery power sensor. Returns kWh or None if not found.

        Known patterns:
        - Huawei: sensor.batterien_akkukapazitat (Wh)
        - GoodWe: sensor.goodwe_*_capacity (Wh)
        - SolarEdge: sensor.*_rated_energy (Wh)
        """
        # Try Energy Dashboard battery sensor first, then config
        ed = self._energy_dashboard_config
        battery_entity = None
        if ed:
            battery_entity = ed.battery_power or ed.battery_charge_energy
        if not battery_entity:
            battery_entity = self.config.battery_power_sensor

        if not battery_entity:
            return None

        capacity_keywords = _CAPACITY_KEYWORDS
        try:
            registry = er.async_get(self.hass)
        except Exception:  # noqa: BLE001 — the predicate asks again
            registry = None
        for state in self.hass.states.async_all("sensor"):
            eid = state.entity_id
            name = (state.attributes.get("friendly_name") or "").lower()
            if not any(kw in eid.lower() or kw in name for kw in capacity_keywords):
                continue
            if state.state in ("unknown", "unavailable", None):
                continue
            # (#1103) ``sensor.sem_diag_battery_capacity`` shows the SAVED
            # size. Read here, a saved size came back as a found battery.
            if is_sem_entity(self.hass, eid, registry):
                continue
            value = _capacity_kwh_of_state(state)
            if value is not None:
                _LOGGER.info(
                    "Auto-detected battery capacity: %s = %.1f kWh",
                    eid, value,
                )
                return value

        return None

    def _auto_detect_unit_capacity(self, power_entity: str) -> Optional[str]:
        """(#1306) The capacity sensor on the same device as one pack's
        power sensor, or None. The fleet detect above takes the first
        capacity-looking sensor in the whole house, which for two packs is
        one pack's size. The answer sticks, found or not, like the fleet's.
        """
        if not power_entity or "." not in power_entity:
            return None
        if power_entity in self._capacity_entity_by_power:
            return self._capacity_entity_by_power[power_entity]
        found = None
        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(power_entity)
            if entry is not None and entry.device_id:
                hits = []
                for e in er.async_entries_for_device(registry, entry.device_id):
                    if e.domain != "sensor":
                        continue
                    key = e.translation_key or e.entity_id.split(".", 1)[1]
                    # (#1306, #1373 review) a name match alone took
                    # "remaining capacity" (kWh that fall with the level) as
                    # the pack's size; the role's own exclusions apply to it.
                    oid = e.entity_id.split(".", 1)[1].lower()
                    named = (any(kw in oid for kw in _CAPACITY_KEYWORDS)
                             and not any(w in key.lower() for w in _NOT_A_SIZE_WORDS))
                    if role_for("sensor", key) != "battery_capacity_spec" and not named:
                        continue
                    hits.append(e.entity_id)
                # two size sensors on one device (two packs behind one
                # inverter): which is this pack's cannot be told — none.
                # Counted BEFORE reading them: one still unavailable at a
                # cold start must not make the other pack's size this one's.
                if len(hits) == 1:
                    if _capacity_kwh_of_state(self.hass.states.get(hits[0])) is None:
                        return None          # not reading yet: ask again, no cache
                    found = hits[0]
        except Exception:  # noqa: BLE001 — no registry is "none found"
            found = None
        self._capacity_entity_by_power[power_entity] = found
        return found

    def _unit_size_sensor_kwh(self, power_entity: str) -> float:
        """(#1306) One pack's own size SENSOR in kWh, 0.0 when it has none.
        Only ``_unit_size_kwh`` calls this (the setting comes first there);
        everyone else reads ``BatteryPower.capacity_kwh``. Not the
        coordinator's ``_pack_share_kwh`` (a split of the global setting)."""
        eid = self._auto_detect_unit_capacity(power_entity)
        if not eid:
            return 0.0
        return _capacity_kwh_of_state(self.hass.states.get(eid)) or 0.0

    def sensors_ready(self) -> bool:
        """Check if required sensors are available.

        (#1202) Available is "gives a number", the rule ``_read_sensor`` uses:
        a state that is text or "nan" is no reading."""
        if self._energy_dashboard_config:
            ed = self._energy_dashboard_config
            entities = (ed.solar_power, ed.grid_power)
        else:
            entities = (self.config.solar_power_sensor,
                        self.config.grid_power_sensor)
        for entity in entities:
            if entity and power_state_to_watts(
                    self.hass.states.get(entity)) is not None:
                return True
        return False
