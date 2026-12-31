/**
 * (#1584) One place where a power sensor's state becomes watts on the cards.
 *
 * The flow picture read a load's own power sensor as watts with no look at
 * its unit, so a heat pump at 1.0 kW showed "1 W" there while the devices
 * tab, which asked the unit, showed 1.0 kW. Four card copies each had their
 * own rule (lowercase "kw" only, no trim, no MW, or no check at all), the
 * same shape as the #641 copies SEM itself had. Every card read of a power
 * sensor now goes through `powerW`, and a test refuses a unit compare
 * anywhere else under `src/`.
 *
 * The table is the one in `coordinator/units.py` (`_POWER_TO_W`); a test
 * reads that file and fails when the two differ. Units are trimmed and
 * lower-cased ("kW ", "KW", "kilowatt"), except HA's milli units ("mW",
 * "mWh"), which lower-cased read as mega. A unit SEM does not know keeps the
 * number as it is, like the backend. The energy table (`energyFactor`) holds
 * every unit of HA's `UnitOfEnergy`; `ha-energy.js::toKwh` reads through it.
 *
 * (#1590) The cards read SEM's own kWh sensors (day, session, forecast,
 * battery size) as kWh and never looked at the unit, so one shown in Wh read
 * 1000 times too high. Every card reader (`_num`, `_state`, `_val`) now goes
 * through `readValue`, which reads a sensor's energy in kWh by its unit.
 */
import { readNumber } from './missing-value.js';

/** Unit (trimmed, lower case) → multiplier to watts. */
export const POWER_TO_W = Object.freeze({
    '': 1,
    w: 1,
    watt: 1,
    watts: 1,
    kw: 1e3,
    kilowatt: 1e3,
    kilowatts: 1e3,
    mw: 1e6,
    megawatt: 1e6,
    megawatts: 1e6,
    gw: 1e9,
    gigawatt: 1e9,
    gigawatts: 1e9,
    tw: 1e12,
    'btu/h': 0.29307107,
});

/**
 * Units whose case is their meaning, checked (trimmed, case kept) before the
 * lower-case tables: HA lists milli ("mW", "mWh") beside mega ("MW", "MWh").
 * Same as `_EXACT_UNITS` in `coordinator/units.py`. A hand-written "mw" stays mega.
 */
export const EXACT_POWER = Object.freeze({ mW: 0.001 });
export const EXACT_ENERGY = Object.freeze({ mWh: 1e-6 });

/**
 * Energy unit (trimmed, lower case) → multiplier to kWh: every unit of HA's
 * `UnitOfEnergy`, and the long spellings. Same as `_ENERGY_TO_KWH` in
 * `coordinator/units.py` (a test compares them); no unit means kWh.
 */
export const ENERGY_TO_KWH = Object.freeze({
    wh: 0.001,
    'watt-hour': 0.001,
    watt_hour: 0.001,
    kwh: 1,
    'kilowatt-hour': 1,
    kilowatt_hour: 1,
    mwh: 1000,
    'megawatt-hour': 1000,
    megawatt_hour: 1000,
    gwh: 1e6,
    twh: 1e9,
    j: 1 / 3.6e6,
    kj: 1 / 3600,
    mj: 1 / 3.6,
    gj: 1000 / 3.6,
    cal: 4.184 / 3.6e6,
    kcal: 4.184 / 3600,
    mcal: 4.184 / 3.6,
    gcal: 4184 / 3.6,
    thm: 1.054804e8 / 3.6e6,
});

const own = (table, key) => Object.prototype.hasOwnProperty.call(table, key);

/** What one unit of `unit` is in kWh; kWh when no unit is given, as is when SEM does not know it. */
export function energyFactor(unit) {
    const raw = String(unit ?? '').trim();
    if (own(EXACT_ENERGY, raw)) return EXACT_ENERGY[raw];
    const u = raw.toLowerCase() || 'kwh';
    return own(ENERGY_TO_KWH, u) ? ENERGY_TO_KWH[u] : 1;
}

/** (#1590) Is `unit` one Home Assistant counts energy in (Wh, kWh, MWh, J, …)? */
export function isEnergyUnit(unit) {
    const raw = String(unit ?? '').trim();
    return own(EXACT_ENERGY, raw) || own(ENERGY_TO_KWH, raw.toLowerCase());
}

/**
 * (#1590) The number a card reads from an entity. A sensor in an energy unit
 * is read in kWh by that unit: Home Assistant lets a user show SEM's kWh
 * sensors in Wh or MWh, and the cards count in kWh. Any other unit stays as
 * the sensor gives it (power goes through `powerW`). A setting (a number
 * entity) is read as it is, because it is written back in its own unit.
 * null when the entity gives no number.
 * @param {string} entityId
 * @param {object|undefined} stateObj  hass.states[entityId]
 * @returns {number|null}
 */
export function readValue(entityId, stateObj) {
    const v = readNumber(stateObj);
    if (v === null || !String(entityId ?? '').startsWith('sensor.')) return v;
    const u = rawUnit(stateObj);
    return isEnergyUnit(u) ? v * energyFactor(u) : v;
}

/** A state's unit, trimmed, case kept; '' when it has none. */
function rawUnit(stateObj) {
    const u = stateObj && stateObj.attributes ? stateObj.attributes.unit_of_measurement : '';
    return String(u ?? '').trim();
}

/** A state's unit, trimmed and lower-cased; '' when it has none. */
export function unitOf(stateObj) { return rawUnit(stateObj).toLowerCase(); }

/**
 * A power sensor's state in watts, or null when it gives no number.
 * @param {object|undefined} stateObj  hass.states[entity_id]
 * @param {number} bare  what a number with NO unit is worth in watts:
 *   1 for a sensor that publishes W (the default, as in the backend), 1000
 *   for one of SEM's own kW sensors.
 * @returns {number|null}
 */
export function powerW(stateObj, bare = 1) {
    const v = readNumber(stateObj);
    if (v === null) return null;
    const raw = rawUnit(stateObj);
    if (own(EXACT_POWER, raw)) return v * EXACT_POWER[raw];
    const u = raw.toLowerCase();
    if (u === '') return v * bare;
    return v * (own(POWER_TO_W, u) ? POWER_TO_W[u] : 1);
}
