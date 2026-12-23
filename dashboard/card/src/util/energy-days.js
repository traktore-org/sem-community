/**
 * (#1527) Closed days, worked out once and kept in this browser.
 *
 * A closed day's figures do not change, so util/ha-energy.js works them out
 * once from the day's hours and keeps one short list of numbers per day here,
 * never the hours. A convenience only: a store that is full, blocked, wrong or
 * gone means the day is fetched again.
 *
 * `key` holds everything the figures depend on (which home, the Energy
 * settings, the units, the time zone) and VERSION the formulas: when either changes, the
 * kept days are dropped. All of them are dropped after 30 days, so a value
 * corrected late in Home Assistant is not shown wrong for ever.
 */
export const STORE_ID = 'sem-energy-days';
/** Raise it with every change to a formula in util/ha-energy.js. */
export const VERSION = 5;
export const MAX_AGE_MS = 30 * 24 * 3600e3;

const store = () => { try { return globalThis.localStorage || null; } catch (_e) { return null; } };

/** One day's list: `size` entries, each a finite number or null. */
export function goodDay(day, size) {
    return Array.isArray(day) && day.length === size && day.every((v) => v === null || (typeof v === 'number' && Number.isFinite(v)));
}

/** { made, days: Map('YYYY-MM-DD' → list) }; empty when nothing usable is kept. */
export function readDays(key, nowMs, size) {
    const fresh = { made: nowMs, days: new Map() };
    try {
        const kept = JSON.parse(store()?.getItem(STORE_ID) || 'null');
        if (!kept || kept.v !== VERSION || kept.key !== key || !(nowMs >= kept.made) || nowMs - kept.made > MAX_AGE_MS) return fresh;
        const days = new Map();
        for (const [ymd, day] of Object.entries(kept.days || {})) if (/^\d{4}-\d\d-\d\d$/.test(ymd) && goodDay(day, size)) days.set(ymd, day);
        return { made: kept.made, days };
    } catch (_e) { return fresh; }
}

/** Keep the days; a store that refuses changes nothing. */
export function writeDays(key, made, days) {
    try { store()?.setItem(STORE_ID, JSON.stringify({ v: VERSION, key, made, days: Object.fromEntries(days) })); } catch (_e) { /* this page only */ }
}
