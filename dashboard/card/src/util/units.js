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
 * lower-cased ("kW ", "KW", "kilowatt"). A unit SEM does not know keeps the
 * number as it is, like the backend.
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
});

/** A state's unit, trimmed and lower-cased; '' when it has none. */
export function unitOf(stateObj) {
    const u = stateObj && stateObj.attributes ? stateObj.attributes.unit_of_measurement : '';
    return String(u ?? '').trim().toLowerCase();
}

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
    const u = unitOf(stateObj);
    if (u === '') return v * bare;
    return v * (Object.prototype.hasOwnProperty.call(POWER_TO_W, u) ? POWER_TO_W[u] : 1);
}
