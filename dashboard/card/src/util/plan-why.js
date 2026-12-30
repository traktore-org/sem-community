/**
 * (#1321) "Why this plan": one line per planned device — what, when, why.
 * Pure. Takes the engine's own `why` on each plan demand; a device without
 * one keeps its block's reason code; then the not-scheduled list. At most `max` lines, the earliest first.
 */

import { kwhOf } from './next-lead.js';
import { planRuns, isBatteryIn } from './plan-facts.js';
import { planEndMs } from './next-strip.js';

export { isBatteryIn };

export const WHY_LINES_MAX = 4;

const hasBlocksFor = (plan, id) => (Array.isArray(plan.blocks) ? plan.blocks : []).some((b) => b && b.reason && String(b.id) === String(id));

/**
 * The reasons of one id's blocks, the one with the most energy first:
 * [{reason, params}], each reason once.
 */
export function blockReasons(blocks, id) {
    const by = new Map();
    for (const b of blocks || []) {
        if (!b || !b.reason || String(b.id) !== String(id)) continue;
        const kwh = (Number(b.power_w) || 0) * Math.max(0, Date.parse(b.end) - Date.parse(b.start)) / 3.6e9;
        const cur = by.get(b.reason) || { reason: b.reason, params: b.reason_params || {}, kwh: 0 };
        cur.kwh += kwh;
        by.set(b.reason, cur);
    }
    return [...by.values()].sort((a, b) => b.kwh - a.kwh).map(({ reason, params }) => ({ reason, params }));
}

/** blockReasons, each with the runs (planRuns shape) of the blocks that carry it: one reason per block. */
export function reasonRuns(blocks, id, nowMs) {
    return blockReasons(blocks, id).map((r) => ({
        ...r,
        runs: planRuns({ blocks: (blocks || []).filter((b) => b && String(b.id) === String(id) && b.reason === r.reason) }, () => true, nowMs),
    }));
}

/**
 * (#1321) Did a demand's runs sit in the cheapest hours of the plan's window? The planner
 * names its pick "cheapest hours" even when another demand held the cheapest slots (its
 * headroom was full). The slots tell: the cheapest hours the same length are compared with
 * the average price the demand got. Null when the slots cannot answer.
 */
export function gotCheapest(plan, runs, price, nowMs, upcoming = []) {
    const p = Number(price);
    const hours = (runs || []).reduce((a, r) => a + (r.e - r.s) / 3.6e6, 0);
    if (!Number.isFinite(p) || price === null || price === '' || !(hours > 0)) return null;
    // (#1418) only the plan's window: the tariff's list runs into tomorrow
    // afternoon, hours no demand of this plan can take
    const end = planEndMs(plan);
    const slots = priceCells(plan, upcoming)
        .filter((x) => x.e > nowMs && (!Number.isFinite(end) || x.s < end))
        .sort((a, b) => a.price - b.price);
    if (!slots.length) return null;
    let need = hours, cost = 0;
    for (const x of slots) {
        const take = Math.min(need, x.h);
        cost += take * x.price; need -= take;
        if (need <= 1e-9) break;
    }
    if (need > 1e-9) return null;
    return p <= cost / hours + PRICE_EPS;
}

const num = (v) => (v === null || v === undefined || v === '' ? NaN : Number(v));
/**
 * The tariff's own prices as {h, price, e}: its upcoming list (the one the Now price
 * strip reads) first, the plan's slots when that is empty. The live plan sensor drops
 * its slots (timeline_omitted), so the tariff is the source that is always there.
 * (#1321) A cell lasts until the next timestamp (the provider's own interval, hourly or
 * quarter-hourly); the last one lasts the median gap.
 */
function priceCells(plan, upcoming) {
    const pts = (Array.isArray(upcoming) ? upcoming : []).map((u) => ({ s: Date.parse(u?.t), price: num(u?.price) }))
        .filter((x) => Number.isFinite(x.s) && Number.isFinite(x.price)).sort((a, b) => a.s - b.s);
    const gaps = pts.slice(1).map((x, i) => x.s - pts[i].s).filter((g) => g > 0).sort((a, b) => a - b);
    const median = gaps.length ? gaps[Math.floor(gaps.length / 2)] : 0;
    // a gap in the list (a missing hour) must not stretch one cell across it: cap at twice the median gap
    const cap = median ? median * 2 : Infinity;
    const ups = pts.map((x, i) => ({ ...x, e: x.s + (i + 1 < pts.length ? Math.min(pts[i + 1].s - x.s, cap) : median) }))
        .map((x) => ({ ...x, h: (x.e - x.s) / 3.6e6 }));
    const slots = (Array.isArray(plan?.slots) ? plan.slots : [])
        .map((x) => ({ s: Date.parse(x.start), e: Date.parse(x.end), price: num(x.price) }))
        .map((x) => ({ ...x, h: (x.e - x.s) / 3.6e6 }));
    const usable = (x) => x.h > 0 && Number.isFinite(x.price) && Number.isFinite(x.s);
    const own = ups.filter(usable);
    return own.length ? own : slots.filter(usable);
}
const PRICE_EPS = 0.002;

/** (#1321) A battery block named "cheapest hours" that did not get them says "cheap hours". */
const leftCheap = (plan, r, nowMs, upcoming) => (r.reason === 'cheapest_hours'
    && gotCheapest(plan, r.runs, r.params?.price, nowMs, upcoming) === false ? { ...r, reason: 'cheap_hours' } : r);

/**
 * [{id, start, end, reason, params, why, kwh, label}]: `reason`/`params` is
 * the block's reason code, `why` the not-scheduled code. Times are ISO.
 */
export function whyLines(plan, nowMs = Date.now(), max = WHY_LINES_MAX, upcoming = []) {
    if (!plan) return [];
    // The engine's own word first: each plan demand carries
    // `why: {code, params: {from, to, price?}}` (one line per device).
    const own = new Map();
    for (const d of (Array.isArray(plan.demands) ? plan.demands : [])) {
        const w = d && d.why;
        if (!d || !d.id || !w || !w.code) continue;
        // (#1321) the battery's reasons come from its blocks only: the chart names those
        if (isBatteryIn(d.id) && hasBlocksFor(plan, d.id)) continue;
        const p = w.params || {};
        // a window that has ended is history, not a plan
        const endMs = Date.parse(p.to);
        if (Number.isFinite(endMs) && endMs <= nowMs) continue;
        own.set(String(d.id), {
            id: String(d.id), start: p.from || '', end: p.to || '',
            reason: '', params: p, why: '', code: String(w.code),
            kwh: Number(d.planned_kwh) || 0, label: d.label || '',
        });
    }
    const blocks = (Array.isArray(plan.blocks) ? plan.blocks : [])
        .filter((b) => b && b.id && Number.isFinite(Date.parse(b.start)) && Date.parse(b.end) > nowMs);
    const byId = new Map();
    for (const b of blocks) {
        const id = String(b.id);
        if (id.startsWith('battery_out')) continue;   // the house's own draw is not a planned step
        const s = Date.parse(b.start), e = Date.parse(b.end);
        const cur = byId.get(id);
        if (!cur) byId.set(id, { id, s, e, reason: b.reason || '', params: b.reason_params || {} });
        else {
            if (s < cur.s) { cur.s = s; if (b.reason) { cur.reason = b.reason; cur.params = b.reason_params || {}; } }
            if (e > cur.e) cur.e = e;
        }
    }
    // a device the engine gave no why keeps the block's own reason
    const fromBlocks = [...byId.values()].filter((x) => !own.has(x.id)).map((x) => ({
        id: x.id, start: new Date(x.s).toISOString(), end: new Date(x.e).toISOString(),
        reason: String(x.reason), params: x.params, why: '', code: '', label: '',
        reasons: isBatteryIn(x.id) ? reasonRuns(blocks, x.id, nowMs).map((r) => leftCheap(plan, r, nowMs, upcoming)) : null,
        kwh: kwhOf(blocks, (i) => String(i) === x.id), s: x.s,
        runs: planRuns(plan, (i) => String(i) === x.id, nowMs),
    })).map((x) => ({ ...x, kwh: x.runs.length ? x.runs.reduce((a, r) => a + r.kwh, 0) : x.kwh }));
    // (#1321) every line names its own runs: a gap between two stays a gap, and the kWh is theirs
    const withRuns = (x) => {
        const runs = planRuns(plan, (i) => i === x.id, nowMs);
        // (#1321) the cheapest hours were not all free to this demand: say "left", never "the cheapest"
        const code = x.code === 'cheapest_hours' && gotCheapest(plan, runs, x.params?.price, nowMs, upcoming) === false ? 'cheapest_left' : x.code;
        return runs.length ? { ...x, code, runs, kwh: runs.reduce((a, r) => a + r.kwh, 0) } : x;
    };
    const planned = [...own.values()].map(withRuns).map((x) => ({ ...x, s: Date.parse(x.start) }))
        .concat(fromBlocks)
        .sort((a, b) => (Number.isFinite(a.s) ? a.s : Infinity) - (Number.isFinite(b.s) ? b.s : Infinity))
        .map(({ s: _s, ...rest }) => rest);
    const known = new Set(planned.map((x) => x.id));
    // (#1321) one line per device: a heater planned under Keep at run (comfort:x)
    // is not also "not scheduled" under its run time (load:x)
    const device = (id) => String(id).replace(/^(load|comfort):/, '');
    const plannedDevices = new Set(planned.filter((x) => /^(load|comfort):/.test(x.id)).map((x) => device(x.id)));
    const left = (Array.isArray(plan.not_scheduled) ? plan.not_scheduled : [])
        .filter((n) => n && n.id && !known.has(String(n.id))
            && !(/^(load|comfort):/.test(String(n.id)) && plannedDevices.has(device(n.id))))
        .map((n) => ({ id: String(n.id), start: '', end: '', reason: '', params: {}, why: String(n.why || n.reason || ''), code: '', kwh: 0, label: n.label || '' }));
    return [...planned, ...left].slice(0, max);
}

/**
 * (#1570) The plan's arbitrage line: the advisor's reason, or, when no battery
 * can sell (`reason_code`), the words that say so in the user's language.
 * `t` reads a key.
 */
export function arbReason(arb, t) {
    if (!arb || typeof arb !== 'object') return '';
    if (arb.reason_code === 'no_sale_control') return t('why_reason_battery_no_sale');
    return arb.reason ? String(arb.reason) : '';
}

/**
 * (#1566) The battery reasons that mean "SEM keeps the battery, the house buys".
 * The last two also cover the part of the house that the peak limit does not let it buy.
 */
export const KEPT_CODES = ['battery_peak_hold', 'battery_house_held', 'battery_keep_full',
    'battery_kept_for_dear', 'battery_saved_for_dearer', 'battery_peak_hold_cover', 'battery_house_held_peak'];
const COVER_CODES = ['battery_peak_hold_cover', 'battery_house_held_peak'];

/**
 * (#1566) Why the battery is kept NOW, in the user's language: the sentence of the battery's
 * live reason (the battery status sensor's `per_battery_last_decision`) when that reason is
 * one of `KEPT_CODES` and this cycle's house verdict says the battery is held, else ''. A battery that helps under the peak limit is named first:
 * its power is what the user sees. `t` reads a key.
 */
export function keptNowReason(states, t) {
    // (review) the cycle's own house verdict first: a battery record is written when the command
    // changes, so its reason can outlive the hold while the next command looks the same
    const house = states?.['sensor.sem_charging_state']?.attributes?.sink_verdicts?.house;
    if (!house || house.state !== 'held') return '';
    const log = states?.['sensor.sem_battery_status']?.attributes?.per_battery_last_decision;
    const recs = Object.values(log && typeof log === 'object' ? log : {})
        .filter((r) => r && KEPT_CODES.includes(r.reason_code));
    const rec = recs.find((r) => COVER_CODES.includes(r.reason_code)) || recs[0];
    if (!rec) return '';
    const key = 'why_reason_' + rec.reason_code;
    const text = t(key);
    return text && text !== key ? String(text) : '';
}

/**
 * The battery the plan expects at its end: `{pct, kwh, at}` from the
 * engine's `battery_end`, or null. `pct` must be a real 0–100 number.
 */
export function batteryEnd(plan) {
    const b = plan && plan.battery_end;
    if (!b || typeof b !== 'object') return null;
    const v = b.pct;
    if (v === null || v === undefined || v === '') return null;
    const pct = Number(v);
    if (!Number.isFinite(pct) || pct < 0 || pct > 100) return null;
    const kwh = Number(b.kwh);
    return { pct, kwh: Number.isFinite(kwh) ? kwh : null, at: b.at || '' };
}

/**
 * (#1321) What a bought kWh cost against the hours' own average price, for an
 * Insights period. (#1527) Both from Home Assistant's data: `view` is the
 * period's view of util/ha-energy.js (its `avgPaid` is the import's cost over
 * its kWh, its `avgHours` the mean of the hours' prices). Only where the price
 * moves: on one fixed rate the two are the same number and say nothing.
 * `{paid, hours, entity}` or null; `entity` is the price sensor a tap opens.
 */
export const AVG_PRICE_PERIODS = ['day', 'month', 'year'];
export function avgPriceFor(states, period, view) {
    if (!AVG_PRICE_PERIODS.includes(period) || !view) return null;
    const entity = 'sensor.sem_tariff_current_import_rate';
    if (!(states?.[entity]?.attributes || {}).is_dynamic) return null;
    const paid = view.avgPaid, hours = view.avgHours;
    if (paid === null || paid === undefined || !Number.isFinite(paid)) return null;
    return { paid, hours: Number.isFinite(hours) ? hours : null, entity };
}
