/**
 * (#1354) A charger's settings with ONE name per thing, for both dashboards.
 * Pure: no DOM, no hass. The stored settings do not change.
 *
 * The daily target is a pair: "At least" (the floor SEM guarantees, from the
 * grid at night if needed) and "Up to" (where spare sun stops). It is one
 * pair whether it counts kWh or the car's SOC. The departure is "Charge by".
 */

import { strategyWords } from './next-strategy-reason.js';
import { targetModel } from './next-devices.js';
import { nextZonedClock } from './time-zone.js';

/** The text keys every card uses for the charger's settings. */
export const CHARGER_TEXT = {
    atLeast: 'at_least',
    upTo: 'up_to',
    target: 'charge_target',
    departure: 'ev_charge_by',
    mode: 'charge_mode',
};

/** (#1381) The four charge modes, in the order every card lists them.
 * The engine still stores one of six strategies; the select maps them. */
export const CHARGE_MODES = ['sun', 'sun_tariff', 'now', 'off'];

/** (#1381) The ends a Now can have: the plan's next block, a time, full. */
export const NOW_ENDS = ['block', 'time', 'full'];

/**
 * (#1381) Minutes from `now` to a "HH:MM" today or, if past, tomorrow.
 * (#1467) The time is on the home's clock (`tz`, hass.config.time_zone), as
 * the card shows it: a phone in another zone ends the charge at the home's
 * 07:00, not its own.
 */
export function minutesUntil(hhmm, now = Date.now(), tz) {
    const nowMs = now instanceof Date ? now.getTime() : Number(now);
    const at = nextZonedClock(hhmm, nowMs, tz);
    if (at === null) return null;
    // up, not to the nearest: at 21:30:40, 07:00 rounded is 06:59:40 and the card then says "until 06:59"
    return Math.max(1, Math.min(1440, Math.ceil((at - nowMs) / 60000)));
}

/** The text key of a charge mode's name. */
export function chargeModeKey(mode) {
    return 'charge_mode_' + String(mode || '');
}

/** The two target entities of a charger: kWh per day, or the car's SOC. */
export function targetEntities(cid, targetType) {
    return String(targetType) === 'soc'
        ? { atLeast: `number.sem_charger_${cid}_target_soc`, upTo: `number.sem_charger_${cid}_target_soc_max` }
        : { atLeast: `number.sem_charger_${cid}_daily_ev_target`, upTo: `number.sem_charger_${cid}_daily_ev_target_max` };
}

/**
 * What the charger does now and why, in the user's words: the mode's own
 * name and the engine's published reason (`sensor.sem_charging_strategy`
 * attributes reason_code + reason_params, through `plainReason`). Never the
 * engine's raw log text. ``{title, text}``; text is '' without a code.
 */
export function chargerSays(states, t, plainReason) {
    const strat = states ? states['sensor.sem_charging_strategy'] : null;
    if (!strat || !strat.state || strat.state === 'unavailable' || strat.state === 'unknown') return null;
    return strategyWords(strat, t, plainReason);
}

/**
 * (#1321) The fleet line, split by charger when it would contradict one.
 * The engine's fleet reason says "No car is plugged in" while any charger
 * may hold a car; then each connected charger speaks with its own last
 * decision's reason. Returns [{cid|null, title, text}].
 */
export function chargerSaysEach(states, chargerIds, t, plainReason) {
    const fleet = chargerSays(states, t, plainReason);
    if (!fleet) return [];
    const ids = Array.isArray(chargerIds) ? chargerIds : [];
    const on = ids.filter((cid) => states?.[`binary_sensor.sem_charger_${cid}_connected`]?.state === 'on');
    const code = states?.['sensor.sem_charging_strategy']?.attributes?.reason_code;
    if (code !== 'charger_no_car' || !on.length) return [{ cid: null, ...fleet }];
    const per = states?.['sensor.sem_charging_state']?.attributes?.per_charger_last_decision || {};
    return on.map((cid) => {
        const rec = per[cid] || per[`charger_${cid}`] || null;
        const own = rec && rec.reason_code !== 'charger_no_car';
        const text = own ? (plainReason({ reason_code: rec.reason_code, params: rec.params }, t) || '') : '';
        return { cid, title: fleet.title, text };
    });
}

/**
 * (#1321) The charge plan in one line: "Ready by 07:00 · 20–100 kWh · Mon–Sun".
 * `runs` = weekday runs [{from, to, time}] (0 = Monday); `dayName(i)` names a day.
 * Returns {time, range, days}; each part is '' when unknown.
 */
export function chargePlanSummary({ chargeBy = '', min = null, max = null, unit = 'kWh', runs = [], dayName = (i) => String(i) } = {}) {
    const fmt = (v) => (unit === '%' ? String(Math.round(v)) : String(Math.round(v * 10) / 10));
    const hasMin = Number.isFinite(Number(min)) && min !== null, hasMax = Number.isFinite(Number(max)) && max !== null;
    const range = hasMin && hasMax ? `${fmt(Number(min))}–${fmt(Number(max))} ${unit}`
        : hasMin ? `${fmt(Number(min))} ${unit}` : '';
    const list = Array.isArray(runs) ? runs : [];
    const one = list.length === 1 ? list[0] : null;
    const time = one && one.time ? one.time : (chargeBy || '');
    const span = (r) => (r.from === r.to ? dayName(r.from) : `${dayName(r.from)}–${dayName(r.to)}`);
    const days = list.length ? list.map((r) => (one ? span(r) : `${span(r)} ${r.time}`)).join(', ') : '';
    return { time, range, days };
}

/**
 * (#1321) The car's battery size when the owner set it. The number entity
 * always holds a value; `set_by_user: false` says it is only the factory
 * default, which must read as unknown. A server that sends no flag is trusted.
 */
export function knownCapacity(value, attrs) {
    if (capacityUnset(attrs)) return null;
    return Number.isFinite(value) ? value : null;
}

/** (#1321) The server says the capacity is only the factory default: every screen reads that one flag. */
export const capacityUnset = (attrs) => !!attrs && attrs.set_by_user === false;

/**
 * (#1321) The "Up to" figure of a kWh target, never above the car's battery.
 * → { max, full }: `max` the number to show (null when the car is unknown and
 * the figure is only the setting's own ceiling), `full` true when the text
 * should say "full" instead of a number.
 */
export function upToShown({ max, capacity, bound, isSoc, unset = false }) {
    if (max === null || max === undefined) return { max: null, full: false };
    if (isSoc) return { max, full: false };
    // an unknown car: the figure is only the setting's own number, so it reads "full" (#1321)
    if (unset) return { max: null, full: true };
    if (Number.isFinite(capacity) && capacity > 0) return { max: Math.min(max, capacity), full: false };
    return { max, full: Number.isFinite(bound) && max >= bound };
}

/**
 * (#1381) The charger's target bar and its words, from one input: the
 * energy the decision counts for "remaining" (kWh: this charger's energy
 * today; SOC: the car's level). PROD 25.11 scaled the bar to the setting's
 * raw ceiling (200 kWh) while the card said "Up to 40 kWh", so 16.3 of
 * at least 10 kWh looked nearly empty. The scale is now the Up to the card
 * shows; for "full" the larger of At least and today.
 */
export function chargerTargetBar({ have, min, max, capacity, bound, isSoc, unset = false }) {
    const up = upToShown({ max, capacity, bound, isSoc, unset });
    const top = isSoc ? max : (up.full ? null : up.max);
    const tm = targetModel({ have, min, max: top, isSoc });
    const h = Number.isFinite(have) ? have : null;
    const lo = Number.isFinite(min) ? min : null;
    const left = h === null || lo === null ? null : Math.max(0, lo - h);
    return { ...tm, left, reached: left !== null && left <= 0.05 };
}

/**
 * (#1381) The mode buttons, from what the select offers: Off first, then the
 * known modes in their order, then anything this card does not know, by its
 * raw name. A card that hid unknown options drew a single "Off" button after
 * an update (25.11) — every option the select offers is a button.
 */
export function chargerModeItems(options, t) {
    const opts = Array.isArray(options) ? options.map(String) : [];
    const known = ['off', ...CHARGE_MODES.filter((m) => m !== 'off')].filter((m) => opts.includes(m));
    const rest = opts.filter((m) => !known.includes(m));
    const word = (m) => (CHARGE_MODES.includes(m) ? t(chargeModeKey(m)) : '') || m;
    return [...known, ...rest].map((m) => ({ key: m, label: word(m) }));
}
