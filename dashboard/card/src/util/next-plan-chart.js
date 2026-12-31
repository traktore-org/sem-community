/**
 * (#1321) The Plan screen's chart: sun, price and plan on one clock.
 *
 * Pure: readings in, three lanes out, every time in ms. The card only maps
 * ms to x and draws. Nothing is invented: no forecast hours give no future
 * sun curve, an unknown price stays unknown, a block outside the window is
 * dropped. Times of day follow the home's time zone.
 */

import { planIdName, planIdParts } from './plan-ids.js';
import { battHouseRuns, houseSegments } from './plan-facts.js';
import { zoneOffsetMin, zonedDate, zonedDayStart } from './time-zone.js';

const HOUR = 3600e3;
const CELL = 15 * 60e3;

export const RANGES = ['today', 'next', 'tomorrow'];

/** Minutes the zone is ahead of UTC at `ms` (one copy, in time-zone.js since #1464). */
export { zoneOffsetMin };

/** The first moment of the home's day containing `ms`, plus `days`, as ms (one rule: time-zone.js, #1464). */
export function zonedMidnight(ms, tz, days = 0) {
    const t = zonedDate(ms, tz);
    return zonedDayStart(t.y, t.m, t.d + days, tz);
}

/** The hour of the day (0–23) at `ms` in the home's zone. */
export function zonedHour(ms, tz) {
    return Math.floor((((ms + zoneOffsetMin(ms, tz) * 60e3) % (24 * HOUR)) + 24 * HOUR) % (24 * HOUR) / HOUR);
}

/** The window for a range: today and tomorrow are 00–24, next is now−2 h → +22 h. */
export function chartWindow(nowMs, range, tz) {
    if (range === 'today') { const s = zonedMidnight(nowMs, tz); return { start: s, end: zonedMidnight(nowMs, tz, 1) }; }
    if (range === 'tomorrow') { return { start: zonedMidnight(nowMs, tz, 1), end: zonedMidnight(nowMs, tz, 2) }; }
    const s = Math.floor(nowMs / HOUR) * HOUR - 2 * HOUR;
    return { start: s, end: s + 24 * HOUR };
}

/** Ticks every `every` hours on the home clock; `day` marks a midnight inside the window. */
export function chartTicks(win, tz, every = 3) {
    const out = [];
    for (let t = Math.ceil(win.start / HOUR) * HOUR; t <= win.end; t += HOUR) {
        const h = zonedHour(t, tz);
        if (h % every !== 0) continue;
        out.push({ t, label: String(h).padStart(2, '0'), midnight: h === 0 && t > win.start && t < win.end });
    }
    return out;
}

const num = (v) => (v === null || v === undefined || v === '' ? NaN : Number(v));

/**
 * (#1478) An hour HA filled while it was off: on start it writes the last
 * reading into every missing hour, so min = max = mean. A real power reading
 * moves within an hour. A held 0 stays (a night without sun is real); an hour
 * sent without min and max is taken as measured.
 */
export function heldHour(a) {
    const w = num(a?.w), lo = num(a?.min), hi = num(a?.max);
    return Number.isFinite(lo) && Number.isFinite(hi) && lo === hi && w > 0;
}

/**
 * The sun lane. actual: [{ t: ms of the hour start, w: mean W }] from the
 * recorder's hourly statistics; forecast: { iso period start: Wh } from the
 * forecast command (a key holds until the next key). Past whole hours are
 * the actual; what comes after the last actual hour is the forecast.
 * → { points: [{ s, e, kw, kwh, actual }], totalKwh, peak, hasForecast }
 */
export function sunModel({ win, nowMs, actual = [], forecast = {}, liveW = null }) {
    const pts = [];
    let lastActualEnd = win.start;
    for (const a of actual) {
        const s = num(a.t), w = num(a.w);
        if (!Number.isFinite(s) || !Number.isFinite(w) || heldHour(a)) continue;
        const e = s + HOUR;
        if (e > nowMs || e <= win.start || s >= win.end) continue;
        pts.push({ s, e, kw: Math.max(0, w) / 1000, kwh: Math.max(0, w) / 1000, actual: true });
        lastActualEnd = Math.max(lastActualEnd, e);
    }
    const keys = Object.keys(forecast || {}).map((k) => [Date.parse(k), num(forecast[k])])
        .filter(([t, v]) => Number.isFinite(t) && Number.isFinite(v)).sort((p, q) => p[0] - q[0]);
    const gaps = keys.slice(1).map((k, i) => k[0] - keys[i][0]).filter((g) => g > 0).sort((p, q) => p - q);
    // the period length: the most common gap (an odd first key, e.g. at sunrise, is not the step;
    // a day jump between two keys is not a period either)
    const counts = new Map();
    for (const g of gaps) if (g <= HOUR) counts.set(g, (counts.get(g) || 0) + 1);
    const step = counts.size ? [...counts.entries()].sort((p, q) => q[1] - p[1] || p[0] - q[0])[0][0] : HOUR;
    let hasForecast = false;
    keys.forEach(([s, wh], i) => {
        const e = i + 1 < keys.length ? Math.min(keys[i + 1][0], s + 2 * step) : s + step;
        if (e <= s || e <= win.start || s >= win.end) return;
        if (e <= lastActualEnd) return;   // the measured hours win
        const h = (e - s) / HOUR;
        pts.push({ s, e, kw: Math.max(0, wh) / 1000 / h, kwh: Math.max(0, wh) / 1000, actual: false });
        hasForecast = true;
    });
    // the reading of this minute closes the measured line at now, not at the last whole hour (#1321)
    const live = num(liveW);
    if (liveW !== null && Number.isFinite(live) && nowMs > win.start && nowMs < win.end && nowMs > lastActualEnd) {
        pts.push({ s: nowMs - 1, e: nowMs, kw: Math.max(0, live) / 1000, kwh: 0, actual: true, live: true });
    }
    pts.sort((p, q) => p.s - q.s);
    const totalKwh = pts.reduce((a, p) => {
        const ov = Math.max(0, Math.min(p.e, win.end) - Math.max(p.s, win.start)) / (p.e - p.s);
        return a + p.kwh * ov;
    }, 0);
    const peak = pts.reduce((a, p) => (!a || p.kw > a.kw ? p : a), null);
    return { points: pts, totalKwh, peak: peak && peak.kw > 0 ? peak : null, hasForecast };
}

/**
 * The price lane. upcoming: the tariff's [{ t, price }], one point per market
 * step (`curveSpans`); rates: a schedule
 * or two-rate tariff's own [{ start, end, price }] for today and tomorrow
 * (#1390), null on a dynamic tariff; slots: the plan's [{ start, end, price }]
 * (a sun slot sends its grid price); schedule: [{ start 'HH:MM', end,
 * avg_price }] for today. The first source that covers a 15-minute cell wins.
 * → { flat, price, steps: [{ s, e, p }], gaps: [{ s, e }], min, max, avg }
 */
export function priceModel({ win, tz, nowMs, upcoming = [], slots = [], rates = null, schedule = [], past = [], isDynamic, level, todayAvg }) {
    const sources = [];
    // what the tariff sensor really read, hour by hour (recorder means): the past only
    for (const h of past || []) {
        const s = num(h?.t), p = num(h?.p);
        if (Number.isFinite(s) && Number.isFinite(p) && s < nowMs) sources.push([s, s + HOUR, p, 0.5]);
    }
    for (const [s, e, p] of curveSpans(upcoming)) sources.push([s, e, p, 0]);
    // (#1390) The plan's slots end in the morning and the schedule at
    // midnight: tomorrow's peak hours came from no source, and the night
    // hours alone read as one price. The tariff's own rates come before the
    // plan's slots: a slot is an hour long and priced at its start.
    for (const r of rates || []) {
        const s = Date.parse(r?.start), e = Date.parse(r?.end), p = num(r?.price);
        if (Number.isFinite(s) && Number.isFinite(e) && e > s && Number.isFinite(p)) sources.push([s, e, p, 0.75]);
    }
    for (const sl of slots || []) {
        const s = Date.parse(sl?.start), e = Date.parse(sl?.end), p = num(sl?.price);
        if (Number.isFinite(s) && Number.isFinite(e) && e > s && Number.isFinite(p)) sources.push([s, e, p, 1]);
    }
    const day0 = zonedMidnight(nowMs, tz);
    const clock = (hhmm) => { const m = /^(\d{1,2}):(\d{2})/.exec(String(hhmm || '')); return m ? day0 + (+m[1] * 60 + +m[2]) * 60e3 : NaN; };
    for (const sc of schedule || []) {
        const s = clock(sc?.start); let e = clock(sc?.end); const p = num(sc?.avg_price);
        if (String(sc?.end || '').startsWith('24')) e = day0 + 24 * HOUR;
        if (Number.isFinite(s) && Number.isFinite(e) && e > s && Number.isFinite(p)) sources.push([s, e, p, 2]);
    }
    sources.sort((p, q) => p[3] - q[3]);
    const cells = [];
    for (let t = win.start; t < win.end; t += CELL) {
        const mid = t + CELL / 2;
        const hit = sources.find(([s, e]) => s <= mid && mid < e);
        cells.push({ s: t, e: t + CELL, p: hit ? hit[2] : null });
    }
    const known = cells.filter((c) => c.p !== null).map((c) => c.p);
    const min = known.length ? Math.min(...known) : null;
    const max = known.length ? Math.max(...known) : null;
    const dynamic = isDynamic === true || (isDynamic !== false && level !== 'flat');
    // (#1385) A schedule or a two-rate tariff is not dynamic, but its hours
    // still hold two prices: they decide, not the mode name. Today's 'flat'
    // (a weekend at one rate) does not flatten Monday's peak in the window.
    // A dynamic tariff keeps its own word for a flat day.
    // (#1390) One that sends its own rates is drawn from them: an hour they
    // cannot price is a gap, never one price for the whole window.
    const ruled = !dynamic && Array.isArray(rates);
    // a past hour the recorder has not answered yet is no gap in the tariff
    const gapless = cells.every((c) => c.p !== null || c.e <= nowMs);
    const flat = known.length === 0 ? (!ruled && (!dynamic || level === 'flat'))
        : (samePrice(min, max) && (gapless || !ruled)) || (dynamic && level === 'flat');
    const avgNum = num(todayAvg);
    if (flat) {
        const price = known.length ? known[0] : (Number.isFinite(avgNum) ? avgNum : null);
        return { flat: true, price, steps: [], gaps: [], min: price, max: price, avg: price };
    }
    const steps = [], gaps = [];
    for (const c of cells) {
        if (c.p === null) {
            const g = gaps[gaps.length - 1];
            if (g && g.e === c.s) g.e = c.e; else gaps.push({ s: c.s, e: c.e });
            continue;
        }
        const st = steps[steps.length - 1];
        if (st && st.e === c.s && Math.abs(st.p - c.p) < 1e-9) st.e = c.e; else steps.push({ s: c.s, e: c.e, p: c.p });
    }
    const avg = known.length ? known.reduce((a, b) => a + b, 0) / known.length : null;
    return { flat: false, price: null, steps, gaps, min, max, avg };
}

/**
 * (#1418) The tariff curve as [start, end, price]. A price lasts until the
 * next point, at most one market step: the usual gap between two points
 * (the median), never over an hour. An hourly tariff sends one point an
 * hour; read as 15 minutes, three quarters of each hour were drawn as
 * unknown. A missing point stays a gap. One point alone lasts an hour, the
 * step the tariff reader takes when it cannot tell.
 */
export function curveSpans(upcoming) {
    const pts = (Array.isArray(upcoming) ? upcoming : []).map((u) => [Date.parse(u?.t), num(u?.price), u?.level])
        .filter(([s, p]) => Number.isFinite(s) && Number.isFinite(p)).sort((a, b) => a[0] - b[0]);
    const gaps = pts.slice(1).map((x, i) => x[0] - pts[i][0]).filter((g) => g > 0).sort((a, b) => a - b);
    const step = gaps.length ? Math.min(gaps[Math.floor(gaps.length / 2)], HOUR) : HOUR;
    // (#1501) the 4th item is the level SEM gave the point (the price strip's colour)
    return pts.map(([s, p, level], i) => {
        const next = i + 1 < pts.length ? pts[i + 1][0] : Infinity;
        return [s, s + Math.min(step, next > s ? next - s : step), p, level];
    });
}

/**
 * (#1390) For "one price": two prices that differ only past the 4th decimal
 * are the same. The curve and the schedule are sent rounded to 4 decimals;
 * the plan's slots, the rates and the recorder's means are not.
 */
function samePrice(a, b) {
    return Math.abs(a - b) <= 5e-5 + 1e-9;
}

/** The price at `ms`, or null. */
export function priceAt(pm, ms) {
    if (!pm) return null;
    if (pm.flat) return pm.price;
    const s = pm.steps.find((x) => x.s <= ms && ms < x.e);
    return s ? s.p : null;
}

/** The plan lane's row order, top to bottom. */
const ROW_ORDER = { ev: 0, battery_in: 1, battery_out: 2, grid: 3, load: 4 };

/**
 * The plan lane: one row per kind present in the window.
 * names: { charger(cid) → name, load(id) → name }.
 * → [{ key, kind, label, blocks: [{ s, e, kwh, past, run, provisional }] }]
 */
export function planRows({ win, nowMs, plan, names = {} }) {
    const a = plan && typeof plan === 'object' ? plan : {};
    const slots = Array.isArray(a.slots) ? a.slots : [];
    const rows = new Map();
    const row = (key, kind, label) => {
        if (!rows.has(key)) rows.set(key, { key, kind, label, blocks: [] });
        return rows.get(key);
    };
    const add = (r, s, e, kwh, provisional = false) => {
        if (!Number.isFinite(s) || !Number.isFinite(e) || e <= s || e <= win.start || s >= win.end) return;
        const last = r.blocks[r.blocks.length - 1];
        if (last && last.e === s && last.provisional === provisional) { last.e = e; last.kwh += kwh; }
        else r.blocks.push({ s, e, kwh, provisional });
    };
    const blockRow = (id) => {
        // (#1354) every row is named through the one plan-id reader, never by its id
        const name = planIdName(id, names);
        const { kind, key } = planIdParts(id);
        if (kind === 'ev') return row(id, 'ev', name);
        if (kind === 'load') return row(id, 'load', name);
        // (#1321) a heater's Keep at run: its own row, named after the device
        if (kind === 'comfort') {
            const r = row(id, 'load', name);
            r.keepOf = key;
            return r;
        }
        if (kind === 'battery') return row('battery_in', 'battery_in', '');
        return row(id, 'load', name);
    };
    const fromBlocks = (list, provisional) => {
        for (const b of list || []) {
            const s = Date.parse(b?.start), e = Date.parse(b?.end);
            const w = num(b?.power_w);
            add(blockRow(String(b?.id || '')), s, e, Number.isFinite(w) ? w * (e - s) / 3.6e9 : 0, provisional);
        }
    };
    fromBlocks(a.blocks, false);
    // (#1408) the slots when the plan sends them; else the times the size trim keeps
    for (const r of battHouseRuns(a)) {
        let kwh = 0;
        if (r.first !== null) for (let i = r.first; i <= r.last; i++) {
            const sl = slots[i]; const w = num(sl?.home_w);
            if (sl && Number.isFinite(w)) kwh += Math.max(0, w) * (Date.parse(sl.end) - Date.parse(sl.start)) / 3.6e9;
        }
        add(row('battery_out', 'battery_out', ''), r.s, r.e, kwh);
    }
    for (const sl of slots) {
        const w = num(sl?.home_grid_w);
        if (!(w > 0)) continue;
        const s = Date.parse(sl.start), e = Date.parse(sl.end);
        add(row('grid', 'grid', ''), s, e, w * (e - s) / 3.6e9);
    }
    if (!slots.length) for (const g of houseSegments(a)) add(row('grid', 'grid', ''), g.s, g.e, g.kwh);
    const tmw = a.tomorrow && typeof a.tomorrow === 'object' ? a.tomorrow : null;
    if (tmw && tmw.provisional && Array.isArray(tmw.provisional.blocks)) fromBlocks(tmw.provisional.blocks, true);
    const out = [...rows.values()].filter((r) => r.blocks.length);
    for (const r of out) for (const b of r.blocks) { b.past = b.e <= nowMs; b.run = b.s <= nowMs && nowMs < b.e; }
    return out.sort((p, q) => ROW_ORDER[p.kind] - ROW_ORDER[q.kind] || p.key.localeCompare(q.key));
}

/** (#1478) An hour that moved less than this is no bar: a few watts of standby are not news. */
export const MEASURED_MIN_KWH = 0.05;

/**
 * (#1478) What was measured in the past whole hours of the window, per row.
 * stats: { battery_in, battery_out, grid: [{ t: ms of the hour start, w: mean W }],
 * ev: { cid: [{ t, w }] } } — the recorder's hourly means of SEM's own power
 * sensors (charge, discharge, grid import, each charger). The hour still
 * running is left out, as on the sun row. An unknown or negative mean is no hour.
 * → [{ key, kind, cid?, hours: [{ s, e, kwh }] }]
 */
export function measuredHours({ win, nowMs, stats }) {
    const st = stats && typeof stats === 'object' ? stats : {};
    const hours = (list) => {
        const out = [];
        for (const a of Array.isArray(list) ? list : []) {
            const s = num(a?.t), w = num(a?.w);
            if (!Number.isFinite(s) || !Number.isFinite(w) || heldHour(a)) continue;
            const e = s + HOUR;
            if (e > nowMs || s < win.start || e > win.end) continue;
            const kwh = w / 1000;
            if (kwh >= MEASURED_MIN_KWH) out.push({ s, e, kwh });
        }
        return out.sort((p, q) => p.s - q.s);
    };
    const out = [];
    for (const kind of ['battery_in', 'battery_out', 'grid']) {
        const h = hours(st[kind]);
        if (h.length) out.push({ key: kind, kind, hours: h });
    }
    const ev = st.ev && typeof st.ev === 'object' ? st.ev : {};
    for (const cid of Object.keys(ev).sort()) {
        const h = hours(ev[cid]);
        if (h.length) out.push({ key: 'ev:' + cid, kind: 'ev', cid, hours: h });
    }
    return out;
}

/**
 * (#1478) The plan rows with what was measured: each row gets `measured`
 * (its hours, [] when none); a kind measured but not planned gets its own
 * row, named as a plan row would be. The plan order holds.
 */
export function withMeasured(rows, measured, names = {}) {
    const out = (rows || []).map((r) => ({ ...r, measured: [] }));
    for (const m of measured || []) {
        let r = out.find((x) => x.key === m.key);
        if (!r) {
            const label = m.kind === 'ev' ? planIdName(m.key, names) : '';
            r = { key: m.key, kind: m.kind, label, blocks: [], measured: [] };
            out.push(r);
        }
        r.measured = m.hours;
    }
    return out.sort((p, q) => ROW_ORDER[p.kind] - ROW_ORDER[q.kind] || p.key.localeCompare(q.key));
}

/** (#1478) The measured hour at `ms` per row: [{ row, s, e, kwh }]. */
export function measuredAt(rows, ms) {
    const out = [];
    for (const r of rows || []) {
        const h = (r.measured || []).find((x) => x.s <= ms && ms < x.e);
        if (h) out.push({ row: r, ...h });
    }
    return out;
}

/** The block to name below the chart: the picked one, the running one, else the next. */
export function focusBlock(rows, nowMs, pickedKey) {
    const all = rows.flatMap((r) => r.blocks.map((b) => ({ ...b, row: r, key: r.key + ':' + b.s })));
    return all.find((b) => b.key === pickedKey) || all.find((b) => b.run)
        || all.filter((b) => b.s > nowMs).sort((p, q) => p.s - q.s)[0] || null;
}

/** What runs at `ms`: the rows with a block over it. */
export function runningAt(rows, ms) {
    return rows.filter((r) => r.blocks.some((b) => b.s <= ms && ms < b.e));
}

/**
 * (#1321) The sun lane's curves: runs of touching periods, each a smooth curve through the
 * period midpoints. A curve falls to the base only where the sun really sets or rises: the
 * newest measured run stops at its last reading, and the forecast that follows it starts
 * from there, so no fake 0 appears at "now". `X` maps time to x, `SY` kW to y.
 * → [{ actual, xy: [[x, y]], open: { start, end } }]; the card draws them.
 */
export function sunRuns(points, X, SY) {
    const out = [];
    const lastActual = (points || []).filter((p) => p.actual).reduce((a, p) => Math.max(a, p.e), -Infinity);
    for (const actual of [true, false]) {
        const pts = (points || []).filter((p) => p.actual === actual);
        const runs = [];
        for (const p of pts) {
            const last = runs[runs.length - 1];
            if (last && (p.live || p.s - last[last.length - 1].e < 40 * 60e3)) last.push(p); else runs.push([p]);
        }
        runs.forEach((run, i) => {
            const first = run[0], end = run[run.length - 1];
            const openEnd = actual && i === runs.length - 1;
            const openStart = !actual && i === 0 && Number.isFinite(lastActual) && first.s - lastActual < 40 * 60e3;
            const mid = run.map((p) => [X((p.s + p.e) / 2), SY(p.kw)]);
            const xy = [...(openStart ? [] : [[X(first.s), SY(0)]]), ...mid, ...(openEnd ? [] : [[X(end.e), SY(0)]])];
            out.push({ actual, xy, open: { start: openStart, end: openEnd } });
        });
    }
    return out;
}
