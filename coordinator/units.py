"""One place where a Home Assistant sensor state becomes a number SEM trusts.

#641 — the "sensor state → watts" (and "→ kWh") normalization used to be a
copy-pasted inline block, and every copy had picked its own unit-match rule:
exact-case ``== "kW"``, lowercase ``== "kw"``, strip+lower with synonyms, or no
check at all. That meant the *same physical sensor* could be read at different
magnitudes by different subsystems in the same cycle — the fleet power reader
converting a ``"kw"``-unit charger sensor to 11000 W while the per-charger loop
read it as 11 W, or a kW heat-pump sensor teaching ``calibrate_rated_power`` a
3 W rated power with no error anywhere.

The rule here is the union of the strictest copies:

* strip + case-insensitive, so ``"kW "``, ``"kw"`` and ``"KW"`` all convert
  (template and MQTT sensors are the field reality that motivated #575);
* long-form spellings (``kilowatt``/``kilowatts``) accepted, from
  ``forecast_reader``'s rule;
* Wh **and** MWh on the energy side, from ``energy_calculator._energy_state_kwh``
  (built for #551 — Fronius Gen24 lifetime counters report Wh);
* an unknown or missing unit keeps the historical assume-the-base-unit
  behaviour (W for power, kWh for energy) rather than failing the read.

#727 — temperature joins the same rule. SEM republishes external temperatures
under its own ``°C``-native sensors (``sensor.sem_inverter_temperature`` /
``sensor.sem_battery_temperature``) and then lets HA convert to the user's
display unit. A source reporting ``°F`` (US installs, and mislabeled bridges
like SolarAssistant #727) was read as if it were already ``°C``, so the value
was wrong by the F↔C offset and HA compounded it (a 48 read stored as 48 °C
displays as 118 °F on a US install). :func:`temperature_state_to_celsius`
converts the source's unit to ``°C`` before republish; an unknown/missing unit
keeps the assume-``°C`` behaviour.

#1584 — HA lists ``mW``/``mWh`` (milli) beside ``MW``/``MWh`` (mega), and a
user may pick any HA unit as a sensor's display unit. Lower-cased, milli read
as mega (10^9 too high); ``TW``, ``BTU/h``, ``TWh``, joules, calories and
therms read as W or kWh. ``_EXACT_UNITS`` checks HA's milli spelling before
the lower-case tables, which now hold every HA power and energy unit;
``tests/test_1584_every_ha_unit.py`` walks HA's own lists against its
converters. The cards hold the same rule in ``dashboard/card/src/util/units.js``.

``tests/test_641_units.py`` fails CI on any new ``unit_of_measurement``
comparison against a power/energy/temperature literal outside this module, so a
fifth divergent copy can't be written.
"""
from __future__ import annotations

import math
from typing import Optional, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import State
    from types import SimpleNamespace

# state strings that are not a reading
_NOT_A_VALUE = (None, "", "unknown", "unavailable", "none")

#: (#1245) The units every recorder statistics query asks for. Left out
#: (``None``), the recorder hands each sensor's numbers in the unit its state
#: shows: a counter or a sensor shown in Wh reads 1000 times too high. Only
#: energy is named: power still comes back in the unit HA shows (SEM reads
#: no power history); % and money are never converted.
RECORDER_UNITS = {"energy": "kWh"}


def state_number(raw: Any) -> Optional[float]:
    """(#1202) A state as a finite number, or None when it gives none.

    Text ("none", "error"), "unknown", "unavailable" and the non-finite floats
    are no reading. ``float("nan")`` does not fail, so a parse alone let NaN
    into every sum; "inf" is no power either.
    """
    if isinstance(raw, str):
        raw = raw.strip()
    if raw is None or (isinstance(raw, str) and raw.lower() in _NOT_A_VALUE):
        return None
    try:
        value = float(raw)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


def finite_float(raw: Any) -> float:
    """(#1262) ``float()`` that refuses "nan" and "inf" like it refuses text.

    For a call site that already catches ``ValueError`` from ``float(state)``:
    NaN parses, is not None, and fails every compare, so it passed as a known
    reading.
    """
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {raw!r}")
    return value

# unit (stripped + lowercased) → multiplier to reach WATTS.
#
# Matching is case-INSENSITIVE: case-sensitivity is what let a ``"kw"``
# template sensor slip past four of the five inline copies. The one place
# where case carries meaning is ``_EXACT_UNITS`` below.
_POWER_TO_W = {
    "": 1.0,            # missing unit → assume the base unit (historical)
    "w": 1.0,
    "watt": 1.0,
    "watts": 1.0,
    "kw": 1000.0,
    "kilowatt": 1000.0,
    "kilowatts": 1000.0,
    "mw": 1_000_000.0,
    "megawatt": 1_000_000.0,
    "megawatts": 1_000_000.0,
    "gw": 1_000_000_000.0,
    "gigawatt": 1_000_000_000.0,
    "gigawatts": 1_000_000_000.0,
    "tw": 1_000_000_000_000.0,
    "btu/h": 0.29307107,  # HA's PowerConverter ratio
}

# unit (stripped + lowercased) → multiplier to reach kWh
_ENERGY_TO_KWH = {
    "": 1.0,            # missing unit → assume kWh (historical, #551)
    "wh": 0.001,
    "watt-hour": 0.001,
    "watt_hour": 0.001,
    "kwh": 1.0,
    "kilowatt-hour": 1.0,
    "kilowatt_hour": 1.0,
    "mwh": 1000.0,
    "megawatt-hour": 1000.0,
    "megawatt_hour": 1000.0,
    "gwh": 1_000_000.0,
    "twh": 1_000_000_000.0,
    # (#1584) the rest of HA's energy units (``UnitOfEnergy``), each at the
    # ratio of HA's ``EnergyConverter``; a user may pick any as display unit.
    # HA has no milli-joule or milli-calorie, so "mj"/"mcal" are mega.
    "j": 1 / 3_600_000,
    "kj": 1 / 3_600,
    "mj": 1 / 3.6,
    "gj": 1_000 / 3.6,
    "cal": 4.184 / 3_600_000,
    "kcal": 4.184 / 3_600,
    "mcal": 4.184 / 3.6,
    "gcal": 4_184 / 3.6,
    "thm": 1.054804e8 / 3_600_000,
}

# (#1584) Units whose case is their meaning, checked (stripped, case kept)
# BEFORE the lower-case tables. HA lists ``mW`` and ``mWh`` (milli) beside
# ``MW`` and ``MWh`` (mega), and a user may pick either as a sensor's display
# unit. Lower-cased, ``mW`` read as megawatts: 10^9 times too high. Only HA's
# own spelling is milli; a template sensor's "mw" stays mega, as before.
_EXACT_UNITS = {
    "power": {"mW": 0.001},
    "energy": {"mWh": 0.000001},
}

# (#1407) unit (stripped + lowercased) → multiplier to reach amperes
_CURRENT_TO_A = {
    "": 1.0,            # missing unit → assume A
    "a": 1.0,
    "ma": 0.001,
}

# Temperature is affine, not a simple multiplier, so it can't share ``_convert``.
# Units are matched after ``normalize_unit`` (stripped + lowercased), so "°C",
# "C" and "Celsius" all collapse to their entry. hardware_detection only ever
# confirms a temperature source on ``device_class == "temperature"`` or one of
# these units, so an unknown unit here means "no opinion → already °C".
_CELSIUS_UNITS = frozenset({"°c", "c", "celsius"})
_FAHRENHEIT_UNITS = frozenset({"°f", "f", "fahrenheit"})
_KELVIN_UNITS = frozenset({"k", "°k", "kelvin"})
_TEMPERATURE_UNITS = _CELSIUS_UNITS | _FAHRENHEIT_UNITS | _KELVIN_UNITS


def normalize_unit(state: State | SimpleNamespace | None) -> str:
    """The state's unit, stripped and lowercased. ``""`` when absent."""
    attrs = getattr(state, "attributes", None) or {}
    try:
        unit = attrs.get("unit_of_measurement")
    except (AttributeError, TypeError):
        return ""
    return str(unit or "").strip().lower()


def _scale(state: State | SimpleNamespace | None, table: dict[str, float], exact: dict[str, float]) -> float:
    """The multiplier for a state's unit: a case-exact unit first (#1584),
    then the lower-case table. An unrecognised unit is NOT an error — it is
    very often a correctly-typed sensor with a unit SEM has no opinion about —
    so it falls through at 1.0, which is what every inline copy did."""
    unit = normalize_unit(state)
    if exact:
        attrs = getattr(state, "attributes", None) or {}
        try:
            raw = str(attrs.get("unit_of_measurement") or "").strip()
        except (AttributeError, TypeError):
            raw = ""
        if raw in exact:
            return exact[raw]
    return table.get(unit, 1.0)


def _convert(
    state: State | None, table: dict[str, float], default: float | None,
    exact: dict[str, float] | None = None,
) -> float | None:
    """Shared body: parse the state, scale it by its unit."""
    value = state_number(getattr(state, "state", None))
    if value is None:
        return default
    return value * _scale(state, table, exact or {})


def power_unit_scale(state: State | None) -> float:
    """The multiplier :func:`power_state_to_watts` would apply. ``1.0`` for W,
    a missing unit, or an unrecognised one.

    Exposed so a caller can tell "converted" from "passed through" without
    comparing before/after values — ``0.0 kW`` and ``0.0 W`` are both ``0.0``,
    which is exactly the dawn/dusk reading #575 was about.
    """
    return _scale(state, _POWER_TO_W, _EXACT_UNITS["power"])


def power_state_to_watts(state: State | None, default: Optional[float] = None) -> Optional[float]:
    """A power sensor's state in WATTS, or ``default`` if it isn't readable.

    Accepts an HA ``State`` (or anything with ``.state`` / ``.attributes``).
    ``None`` and the unavailable/unknown sentinels return ``default`` — callers
    that historically returned ``0.0`` should pass ``default=0.0`` so their
    behaviour is unchanged.
    """
    return _convert(state, _POWER_TO_W, default, _EXACT_UNITS["power"])


def current_state_to_amps(state: State | None, default: Optional[float] = None) -> Optional[float]:
    """(#1407) A current sensor's state in AMPERES, or ``default`` if it
    isn't readable. ``mA`` is scaled; a missing unit is taken as A."""
    return _convert(state, _CURRENT_TO_A, default)


def energy_state_to_kwh(state: State | None, default: Optional[float] = None) -> Optional[float]:
    """An energy counter's state in kWh, or ``default`` if it isn't readable.

    Wh and MWh counters are real hardware (#551), so an unmarked value is only
    assumed to be kWh when the sensor carries no unit at all.
    """
    return _convert(state, _ENERGY_TO_KWH, default, _EXACT_UNITS["energy"])


def temperature_state_to_celsius(
    state: State | SimpleNamespace, default: Optional[float] = None,
) -> Optional[float]:
    """A temperature sensor's state in °C, or ``default`` if it isn't readable.

    SEM's own temperature sensors are ``°C``-native and HA converts them to the
    user's display unit, so a source that already reports ``°F`` or ``K`` must be
    converted to ``°C`` here — otherwise the number is wrong by the affine offset
    and HA's display conversion compounds it (#727). A missing or unrecognised
    unit is assumed to already be ``°C`` (the historical behaviour, and what every
    metric install relies on).
    """
    value = state_number(getattr(state, "state", None))
    if value is None:
        return default
    unit = normalize_unit(state)
    if unit in _FAHRENHEIT_UNITS:
        return (value - 32.0) * 5.0 / 9.0
    if unit in _KELVIN_UNITS:
        return value - 273.15
    return value


def _unit_of(state_or_unit: State | str) -> str:
    if isinstance(state_or_unit, str):
        return state_or_unit.strip().lower()
    return normalize_unit(state_or_unit)


def is_energy_unit(state_or_unit: State) -> bool:
    """True when the unit names an ENERGY counter (Wh/kWh/MWh/GWh).

    Used by config validation to catch an energy counter configured where a
    power sensor belongs (#461) — one of the two places that ask about a unit
    without converting a value. A MISSING unit is not claimed either way: the
    assume-the-base-unit fallback is a conversion convenience, not evidence.
    """
    unit = _unit_of(state_or_unit)
    return bool(unit) and unit in _ENERGY_TO_KWH


def is_power_unit(state_or_unit: State | str) -> bool:
    """True when the unit names a POWER sensor (W/kW/MW/GW).

    Used by entity auto-detection to decide whether a candidate *looks* like a
    live power sensor (``ha_energy_reader``'s derive-power scan). Same
    missing-unit rule as :func:`is_energy_unit`.
    """
    unit = _unit_of(state_or_unit)
    return bool(unit) and unit in _POWER_TO_W


def is_temperature_unit(state_or_unit: State) -> bool:
    """True when the unit names a TEMPERATURE sensor (°C/°F/K).

    Used by ``hardware_detection`` to confirm a bare ``*temperature`` sibling is
    really a temperature sensor before adopting it (#564/#727) — the third place
    that asks about a unit without converting a value. Same missing-unit rule as
    the power/energy predicates: an unlabelled sensor is not claimed either way.
    """
    unit = _unit_of(state_or_unit)
    return bool(unit) and unit in _TEMPERATURE_UNITS


def is_battery_control_power_unit(state_or_unit: State) -> bool:
    """True for units safe for a battery power setpoint (W or kW only).

    MW/GW are valid power *sensor* units but implausible control scales for the
    residential inverter APIs supported by SEM. Keeping this policy beside the
    canonical unit tables prevents another inline normalization copy (#641).
    """
    unit = _unit_of(state_or_unit)
    return unit in {
        "w", "watt", "watts",
        "kw", "kilowatt", "kilowatts",
    }
