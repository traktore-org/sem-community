/**
 * (#1464) Insights, year view: each month's bar holds that month's days.
 *
 * The bars took each day row into the month whose FIRST day was nearest, so
 * the 17th to the end of a month landed in the next month's bar: December
 * read 834 kWh while the month view read 220 (fburgod). A row now goes to
 * the bucket that holds it. The buckets are built on the home's calendar
 * (Home Assistant's zone), the same calendar the recorder uses for its day
 * rows, so a browser in another zone sees the same bars.
 *
 * The oracle never asks the code under test where a day starts: it steps
 * in quarter hours until Intl names the day (every zone offset is a whole
 * quarter hour).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { bucketsFor, bucketValues, fetchPeriodFor } from '../src/util/next-history.js';
import { startOfDayInHaTz } from '../src/util/time-zone.js';
import { chartWindow } from '../src/util/next-plan-chart.js';
import { mount, S } from './card-harness.js';

const FMT = new Map();
const ymdIn = (ms, tz) => {
    if (!FMT.has(tz)) FMT.set(tz, new Intl.DateTimeFormat('en-CA', { timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit' }));
    return FMT.get(tz).format(new Date(ms));
};
/** The first moment of y-m-d (m from 1; overflow rolls) in `tz`, found without the code under test. */
function midnight(y, m, d, tz) {
    const c = new Date(Date.UTC(y, m - 1, d));
    const want = c.toISOString().slice(0, 10);
    let t = c.getTime() - 15 * 3600e3;
    while (ymdIn(t, tz) !== want) t += 15 * 60e3;
    return t;
}
const daysIn = (y, m) => new Date(Date.UTC(y, m, 0)).getUTCDate();
const sum = (a) => a.reduce((s, v) => s + (v || 0), 0);

/** One recorder day row per day from..to (inclusive, [y, m, d]), state from `val`. */
function dayRows(from, to, tz, val) {
    const out = [];
    const t = new Date(Date.UTC(from[0], from[1] - 1, from[2]));
    const end = Date.UTC(to[0], to[1] - 1, to[2]);
    while (t.getTime() <= end) {
        const y = t.getUTCFullYear(), m = t.getUTCMonth() + 1, d = t.getUTCDate();
        out.push({ start: midnight(y, m, d, tz), state: val(y, m, d), y, m, d });
        t.setUTCDate(d + 1);
    }
    return out;
}

const ZONES = [undefined, 'Europe/Paris', 'America/Los_Angeles', 'Asia/Kolkata', 'Australia/Sydney'];
/** A home zone whose day starts at another time than the test runner's. */
const FAR = ['Asia/Kolkata', 'America/Los_Angeles'].find((z) => midnight(2026, 12, 1, z) !== midnight(2026, 12, 1, undefined));
/** The home's wall clock at `ms` as an ISO text with no offset, as session rows start. */
const localIso = (ms, tz) => new Date(ms).toLocaleString('sv-SE', { timeZone: tz, hourCycle: 'h23' }).replace(' ', 'T');

test('startOfDayInHaTz finds the day start on a clock-change day too', () => {
    // Sydney, 5 April 2026: clocks go back at 03:00, so midnight is still +11
    assert.equal(startOfDayInHaTz(new Date('2026-04-05T12:00:00Z'), 'Australia/Sydney').getTime(), midnight(2026, 4, 5, 'Australia/Sydney'));
    assert.equal(startOfDayInHaTz(new Date('2026-10-04T12:00:00Z'), 'Australia/Sydney').getTime(), midnight(2026, 10, 4, 'Australia/Sydney'));
    assert.equal(startOfDayInHaTz(new Date('2026-09-06T12:00:00Z'), 'America/Santiago').getTime(), midnight(2026, 9, 6, 'America/Santiago'));
});

test('the Plan chart\'s day starts by the same rule, also when midnight comes twice', () => {
    // Havana, 1 November 2026: clocks go back at 01:00 to 00:00; the day starts at the first 00:00
    for (const [tz, y, m, d] of [['America/Havana', 2026, 11, 1], ['Australia/Sydney', 2026, 4, 5], ['America/Santiago', 2026, 9, 6], ['Asia/Kolkata', 2026, 12, 4]]) {
        const at = midnight(y, m, d, tz) + 13 * 3600e3;
        assert.equal(chartWindow(at, 'today', tz).start, midnight(y, m, d, tz), `${tz} today`);
        assert.equal(chartWindow(at, 'tomorrow', tz).start, midnight(y, m, d + 1, tz), `${tz} tomorrow`);
    }
});

test('the report: December\'s year bar is the month view\'s 220 kWh, not 17 November to 4 December', () => {
    const tz = 'Europe/Paris';
    const now = new Date('2026-12-04T13:23:30Z');                 // 14:23 in Paris
    // November: 350 kWh in all; December 1 to 4: 220 kWh
    const rows = dayRows([2026, 11, 1], [2026, 12, 4], tz, (y, m, d) => (m === 11 ? (d <= 20 ? 12 : 11) : 55));
    const year = bucketsFor('year', now, { tz });
    assert.equal(fetchPeriodFor(year, 'total'), 'day');
    const bars = bucketValues(rows, year, 'total');
    assert.equal(bars[10], 350);
    assert.equal(bars[11], 220);
    assert.equal(bars[9], null);                                   // nothing written in October
    const month = bucketsFor('month', now, { tz });
    assert.equal(sum(bucketValues(rows, month, 'total')), bars[11]);
    assert.equal(sum(bars), 570);
});

test('every month\'s bar is the sum of its month view, in zones near and far from the browser', () => {
    for (const tz of ZONES) {
        const rows = dayRows([2026, 1, 1], [2026, 12, 31], tz, (y, m, d) => m * 100 + d);
        const year = bucketsFor('year', new Date(midnight(2026, 6, 15, tz) + 9 * 3600e3), { tz });
        const bars = bucketValues(rows, year, 'total');
        for (let m = 1; m <= 12; m++) {
            const want = sum(rows.filter((r) => r.m === m).map((r) => r.state));
            assert.equal(bars[m - 1], want, `${tz} month ${m}`);
            const month = bucketsFor('month', new Date(midnight(2026, m, 15, tz) + 9 * 3600e3), { tz });
            assert.equal(sum(bucketValues(rows, month, 'total')), want, `${tz} month view ${m}`);
        }
        assert.equal(sum(bars), sum(rows.map((r) => r.state)), `${tz} year`);
    }
});

test('the buckets follow the home\'s calendar, not the browser\'s', () => {
    for (const tz of ZONES) {
        const now = new Date(midnight(2026, 12, 4, tz) + 14 * 3600e3);    // Friday 4 December, 14:00 at home
        const y = bucketsFor('year', now, { tz, lang: 'en' });
        assert.deepEqual(y.starts, Array.from({ length: 12 }, (_, i) => midnight(2026, i + 1, 1, tz)), `${tz} year`);
        assert.equal(y.spanEnd.getTime(), midnight(2027, 1, 1, tz));
        assert.equal(y.labels[0], 'Jan', tz);
        assert.equal(y.labels[11], 'Dec', tz);
        assert.equal(y.highlightIndex, 11);
        const mo = bucketsFor('month', now, { tz });
        assert.equal(mo.n, 31);
        assert.deepEqual(mo.starts, Array.from({ length: 31 }, (_, i) => midnight(2026, 12, i + 1, tz)), `${tz} month`);
        assert.equal(mo.spanEnd.getTime(), midnight(2027, 1, 1, tz));
        assert.equal(mo.highlightIndex, 3);
        const w = bucketsFor('week', now, { tz, lang: 'en' });
        assert.deepEqual(w.starts, Array.from({ length: 7 }, (_, i) => midnight(2026, 11, 30 + i, tz)), `${tz} week`);
        assert.deepEqual(w.labels, ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'], tz);
        assert.equal(w.highlightIndex, 4);
        const yd = bucketsFor('yesterday', now, { tz });
        assert.equal(yd.start.getTime(), midnight(2026, 12, 3, tz));
        assert.equal(yd.spanEnd.getTime(), midnight(2026, 12, 4, tz));
        const td = bucketsFor('day', now, { tz });
        assert.equal(td.start.getTime(), midnight(2026, 12, 4, tz));
        assert.equal(td.highlightIndex, 14);
    }
});

test('a month across a clock change still has one bucket per day', () => {
    for (const tz of ['Europe/Paris', 'America/Los_Angeles', 'Australia/Sydney']) {
        for (const [m, d] of [[3, 15], [4, 15], [10, 15], [11, 15]]) {
            const mo = bucketsFor('month', new Date(midnight(2026, m, d, tz) + 12 * 3600e3), { tz });
            assert.equal(mo.n, daysIn(2026, m), `${tz} ${m}`);
            assert.deepEqual(mo.starts, Array.from({ length: mo.n }, (_, i) => midnight(2026, m, i + 1, tz)), `${tz} ${m}`);
        }
    }
});

test('a row before the window or at its end is left out; the last day of a month stays in it', () => {
    const tz = 'Europe/Paris';
    const year = bucketsFor('year', new Date('2026-12-04T13:23:30Z'), { tz });
    const rows = [
        { start: midnight(2025, 12, 31, tz), state: 7 },
        { start: midnight(2026, 1, 31, tz), state: 5 },
        { start: midnight(2026, 2, 1, tz), state: 3 },
        { start: midnight(2027, 1, 1, tz), state: 9 },
    ];
    const bars = bucketValues(rows, year, 'total');
    assert.equal(bars[0], 5);
    assert.equal(bars[1], 3);
    assert.equal(sum(bars), 8);
});

test('month rows of a mean land in their own month', () => {
    const tz = 'Asia/Kolkata';
    const now = new Date(midnight(2026, 12, 4, tz) + 14 * 3600e3);
    const year = bucketsFor('year', now, { tz });
    assert.equal(fetchPeriodFor(year, 'mean'), 'month');
    const months = [1, 2, 3, 11, 12].map((m) => ({ start: midnight(2026, m, 1, tz), mean: m * 10 }));
    const v = bucketValues(months, year, 'mean');
    assert.deepEqual([v[0], v[1], v[2], v[3], v[10], v[11]], [10, 20, 30, null, 110, 120]);
});

test('hour rows start on UTC hours: in :30 and :45 zones every row counts once and no hour is skipped', () => {
    // the recorder's hour rows start on whole UTC hours; the fetch asks from the home's midnight
    for (const [tz, full] of [['Europe/Paris', true], ['Asia/Kolkata', true], ['Australia/Adelaide', true], ['Asia/Kathmandu', false]]) {
        const now = new Date(midnight(2026, 12, 4, tz) + 2 * 3600e3);
        const day = bucketsFor('yesterday', now, { tz });
        assert.equal(fetchPeriodFor(day, 'daysum'), 'hour');
        const rows = [];
        for (let t = Math.ceil(day.start.getTime() / 3600e3) * 3600e3; t < day.end.getTime(); t += 3600e3) rows.push({ start: t, mean: 1 });
        const v = bucketValues(rows, day, 'daysum');
        assert.equal(sum(v), rows.length, `${tz}: a row lost or counted twice`);
        if (full) assert.deepEqual(v, new Array(24).fill(1), tz);
        const m = bucketValues(rows.map((r, i) => ({ start: r.start, mean: i })), day, 'mean');
        if (full) assert.equal(m.filter((x) => x === null).length, 0, `${tz}: an hour left empty`);
    }
});

test('a counter\'s hour rows: yesterday never takes energy counted after its midnight', () => {
    // a daily counter that resets at the home's midnight; each hour row's state is read at its end
    for (const tz of ['Europe/Paris', 'Asia/Kolkata', 'Australia/Adelaide', 'Asia/Kathmandu']) {
        const now = new Date(midnight(2026, 12, 4, tz) + 2 * 3600e3);
        const day = bucketsFor('yesterday', now, { tz });
        const d0 = day.start.getTime(), d1 = day.end.getTime();
        const rows = [];
        for (let t = Math.ceil(d0 / 3600e3) * 3600e3; t < d1; t += 3600e3) rows.push({ start: t, end: t + 3600e3 });
        // 1 kW all of yesterday, then a car at 11 kW from midnight
        const kwh = (end) => (end <= d1 ? (end - d0) / 3600e3 : 11 * (end - d1) / 3600e3);
        const v = bucketValues(rows.map((r) => ({ start: r.start, state: kwh(r.end) })), day, 'total');
        const lastEnd = Math.max(...rows.map((r) => r.end).filter((e) => e <= d1));
        assert.ok(Math.abs(sum(v) - (lastEnd - d0) / 3600e3) < 1e-9, `${tz}: yesterday ${sum(v)} kWh`);
        // an idle day: nothing, whatever the car does after midnight
        const idle = bucketValues(rows.map((r) => ({ start: r.start, state: r.end <= d1 ? 0 : kwh(r.end) })), day, 'total');
        assert.equal(sum(idle), 0, tz);
    }
});

test('the Insights card names the home\'s day on hover and picks sessions by the home\'s dates', () => {
    const tz = FAR;
    const el = mount('sem-next-insights-card', { 'switch.sem_observer_mode': S('off') });
    el.hass = { ...el.hass, config: { ...el.hass.config, time_zone: tz } };
    const now = new Date(midnight(2026, 12, 4, tz) + 14 * 3600e3);
    const b = bucketsFor('month', now, { tz });
    el._hover = 0;
    assert.equal(el._hoverLabel(b), '1');
    el._hover = 1;
    assert.equal(el._hoverLabel(b), '2');
    el._chargers = ['1'];
    const dec1 = midnight(2026, 12, 1, tz), jan1 = midnight(2027, 1, 1, tz);
    el._sess = { 1: { rows: [
        { timestamp: localIso(dec1 - 30 * 60e3, tz), energy_kwh: 1 },
        { timestamp: localIso(dec1 + 10 * 60e3, tz), energy_kwh: 2 },
        { timestamp: localIso(jan1 - 10 * 60e3, tz), energy_kwh: 3 },
        { timestamp: localIso(jan1 + 5 * 60e3, tz), energy_kwh: 4 },
    ] } };
    assert.equal(el._sess[1].rows[1].timestamp.slice(0, 10), '2026-12-01');
    assert.deepEqual(el._sessionsIn(b).map((r) => r.energy_kwh), [2, 3]);
});

test('the Now card\'s sparklines start at the home\'s midnight', async () => {
    const tz = FAR;
    const el = mount('sem-next-now-card', { 'sensor.sem_solar_power': S(1200) });
    const asked = [];
    el.hass = { ...el.hass, config: { ...el.hass.config, time_zone: tz }, callWS: async (m) => { asked.push(m); return {}; } };
    el._histAt = 0;
    await el._fetchHist();
    assert.equal(asked.length, 1);
    const now = Date.now();
    const today = ymdIn(now, tz);
    const [y, m, d] = today.split('-').map(Number);
    assert.equal(Date.parse(asked[0].start_time), midnight(y, m, d, tz));
});

// A day, week, month or year built on the browser's calendar is the browser's,
// not the home's. The history code builds them only through time-zone.js.
const BROWSER_CAL = /\.(?:set|get)(?:Date|Month|FullYear|Day)\(/;
const BROWSER_MIDNIGHT = /\.setHours\(\s*0\s*,\s*0\s*,\s*0\s*,\s*0\s*\)/;

test('no history code builds a day on the browser\'s calendar', () => {
    const src = new URL('../src/', import.meta.url);
    const hist = readFileSync(new URL('util/next-history.js', src), 'utf8');
    assert.ok(hist.includes('bucketValues'), 'the scan reads the history module');
    assert.equal(BROWSER_CAL.test(hist), false, 'next-history.js uses the browser calendar');
    const files = [...readdirSync(new URL('cards/', src)).map((f) => 'cards/' + f), ...readdirSync(new URL('util/', src)).map((f) => 'util/' + f)]
        .filter((f) => f.endsWith('.js'));
    assert.ok(files.length > 50, 'the scan reads the cards');
    const bad = files.filter((f) => BROWSER_MIDNIGHT.test(readFileSync(new URL(f, src), 'utf8')));
    assert.deepEqual(bad, []);
    // the scan sees the shapes it is for
    assert.ok(BROWSER_MIDNIGHT.test('const start = new Date(); start.setHours(0, 0, 0, 0);'));
    assert.ok(BROWSER_CAL.test('start.setDate(1);') && BROWSER_CAL.test('d.setMonth(m);'));
});
