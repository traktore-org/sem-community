/**
 * (#1321) The one sentence about the battery and the car, for Plan, Now and
 * Decisions. The floor is tonight's need, so the sentence says the need:
 * when the need is more than the battery holds, all of it stays for the house;
 * otherwise the car may use what is above the floor.
 */

import { batterySize } from './battery-size.js';

const SPEND = 'sensor.sem_battery_spendable_kwh';
const RESERVE = 'number.sem_battery_reserve_soc';

/**
 * (#1510) Does the home have a charger? The cards find chargers by their power
 * sensor (`sensor.sem_charger_<id>_power`, not the flow ones). A home with none
 * gets the battery sentence without the car: there is no car to help.
 */
export function hasCharger(states) {
    return Object.keys(states || {}).some((eid) => !eid.includes('_flow_') && /^sensor\.sem_charger_.+_power$/.test(eid));
}

const numOf = (states, id) => {
    const v = states?.[id]?.state;
    return v === undefined || v === null || v === '' || !Number.isFinite(Number(v)) ? null : Number(v);
};

/** What the states hold: { phase, floor, need, soc } with null for what is unknown. */
export function batteryFactsFrom(states) {
    const a = states?.[SPEND]?.attributes || {};
    const need = Number(a.overnight_need_kwh);
    return {
        phase: String(a.phase || ''),
        need: Number.isFinite(need) && need > 0 ? need : null,
        floor: numOf(states, 'sensor.sem_battery_dynamic_floor_pct'),
        soc: numOf(states, 'sensor.sem_battery_soc'),
        avail: aboveReserve(states),
        now: aboveReserve(states, numOf(states, 'sensor.sem_battery_soc')),
        car: hasCharger(states),
    };
}

/**
 * kWh the battery can give above its reserve: the usable size (measured, else the
 * nameplate) times what is above the reserve. Same basis as the need, so the two compare.
 */
export function aboveReserve(states, soc = 100) {
    const { nominal, usable } = batterySize(states);
    const size = usable ?? nominal;
    const reserve = numOf(states, RESERVE);
    if (size === null || reserve === null || reserve < 0 || reserve > 100) return null;
    return soc === null ? null : size * Math.max(0, soc - reserve) / 100;
}

/** What the card knows: same facts as batteryFactsFrom, read the card's way. */
export function batteryFacts(card) {
    return batteryFactsFrom(card._hass?.states);
}

/** The shared sentence from the states and a plain `t`: one source for every screen. */
export function batterySentence(states, t) {
    const tf = (k, p) => String(t(k)).replace(/\{(\w+)\}/g, (m, n) => (p && p[n] !== undefined ? String(p[n]) : m));
    return batteryNeedText(tf, t, batteryFactsFrom(states));
}

/** All stays for the house. Names the full battery's share when even that is short, else what is above the reserve now. */
function allText(tf, t, f, need) {
    if (need === null) return t(f.car === false ? 'next_batt_holds_house_plain' : 'next_batt_holds_house');
    const avail = Number.isFinite(f.avail) ? f.avail : null;
    const one = (v) => (Math.round(v * 10) / 10).toFixed(1);
    // even a full battery is short: say what a full one gives, not what is in it now (#1321)
    if (avail !== null && f.need > avail) return tf('next_batt_need_all', { need, avail: one(avail) });
    const now = Number.isFinite(f.now) ? f.now : null;
    if (now !== null && avail !== null && now < avail - 0.05) return tf('next_batt_need_now', { need, now: one(now) });
    return tf('next_batt_need_hold', { need });
}

/**
 * batteryNeedText(tf, t, facts) → text or ''.
 * Holding, or a floor at 100 %: all of it stays for the house. Else the car
 * may use what is above the floor. Without the need only the floor is said.
 * (#1510) `f.car === false` (no charger): the same facts, no car named.
 */
export function batteryNeedText(tf, t, f) {
    const need = f.need === null ? null : (Math.round(f.need * 10) / 10).toFixed(1);
    const under = f.floor !== null && f.soc !== null && f.soc < f.floor;   // the floor is the need: under it, nothing is spare
    const all = f.phase === 'holding' || (f.floor !== null && f.floor >= 99.5) || (under && need !== null);
    if (all) return allText(tf, t, f, need);
    if (f.floor === null) return '';
    const floor = Math.round(f.floor);
    if (need === null) return tf('next_why_batt_floor_short', { floor });
    return f.car === false ? tf('next_batt_need_plain', { need }) : tf('next_batt_need_above', { need, floor });
}
