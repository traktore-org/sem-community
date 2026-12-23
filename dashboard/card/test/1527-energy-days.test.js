/**
 * (#1527) Insights is light on a phone: the recent hours first, the year only
 * when a figure of it shows, and every closed day worked out once and kept.
 * A made-up year in Home Assistant (hour rows, answered as the websocket
 * does) is read with and without kept days; the figures must be the same.
 */
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { HOUR, SEM_CAR, SEM_PRICE, DAY_SIZE, clearEnergyCache, EnergyFeed } from '../src/util/ha-energy.js';
import { STORE_ID, VERSION, MAX_AGE_MS, goodDay, readDays, writeDays } from '../src/util/energy-days.js';
import { zonedDate } from '../src/util/time-zone.js';

const TZ = 'Europe/Zurich';
const NOW = Date.parse('2026-12-22T18:30:00Z');
const T0 = Date.parse('2025-12-01T00:00:00Z');
const DAY = 24 * HOUR;
const PREFS = { energy_sources: [
    { type: 'grid', stat_energy_from: 'sensor.grid_in', stat_energy_to: 'sensor.grid_out', stat_cost: 'sensor.grid_cost', stat_compensation: 'sensor.grid_income' },
    { type: 'solar', stat_energy_from: 'sensor.pv' },
    { type: 'battery', stat_energy_from: 'sensor.batt_out', stat_energy_to: 'sensor.batt_in', capacity: 10 }],
device_consumption: [{ stat_consumption: 'sensor.boiler' }] };

/** kWh and price of the hour that starts at `t`: sun by day and season, a cheap night charge, a car twice a week. */
function hourOf(t, bump = {}) {
    const n = Math.round((t - T0) / HOUR), h = new Date(t + HOUR).getUTCHours(), day = Math.floor(n / 24);
    const wave = (k) => 0.5 + 0.5 * Math.sin(n * k);
    const pv = h > 7 && h < 18 ? (2 + 3 * Math.abs(Math.sin(day / 58))) * Math.sin(Math.PI * (h - 7) / 11) * wave(0.7) : 0;
    const house = 0.4 + wave(1.3), car = day % 3 === 0 && h >= 11 && h < 14 ? 3.1 : 0;
    let battIn = 0, battOut = 0, net = pv - house - car;
    if (net > 0) { battIn = Math.min(net, 1.2); net -= battIn; } else if (h >= 18 || h < 2) { battOut = Math.min(-net, 0.6); net += battOut; }
    if (day % 4 === 0 && h >= 3 && h < 5) { battIn += 1.5; net -= 1.5; }
    const price = h >= 6 && h < 21 ? 0.31 : 0.19;
    const out = { 'sensor.pv': pv, 'sensor.grid_in': Math.max(0, -net), 'sensor.grid_out': Math.max(0, net), 'sensor.batt_in': battIn, 'sensor.batt_out': battOut,
                  [SEM_CAR]: car, 'sensor.boiler': 0.1 };
    out['sensor.grid_in'] += bump[t] || 0;
    out['sensor.grid_cost'] = out['sensor.grid_in'] * price;
    out['sensor.grid_income'] = out['sensor.grid_out'] * 0.08;
    return { out, price };
}

/** Home Assistant with a year of statistics. o.bump: { hour start: kWh } a corrected import; o.until: the last hour written. */
function home(o = {}) {
    const stats = [], sent = { bytes: 0 };
    const until = o.until || Math.floor(NOW / HOUR) * HOUR;
    const states = { [SEM_PRICE]: { state: '0.31', attributes: { unit_of_measurement: 'CHF/kWh' } }, [SEM_CAR]: { state: '1', attributes: { unit_of_measurement: 'kWh' } } };
    const answer = (msg) => {
        const from = Date.parse(msg.start_time), to = Date.parse(msg.end_time), res = {};
        for (const id of msg.statistic_ids) {
            if (!id.startsWith('sensor.sem_tariff') && !(id in hourOf(T0).out)) continue;
            const rows = [];
            for (let t = Math.max(T0, Math.ceil(from / HOUR) * HOUR); t < Math.min(until, to); t += HOUR) {
                const { out, price } = hourOf(t, o.bump);
                const row = { start: t, end: t + HOUR };
                if (msg.types.includes('mean')) { if (id !== SEM_PRICE) break; row.mean = price; }
                if (msg.types.includes('change')) row.change = out[id];
                if (msg.types.includes('state')) row.state = 1000.123 + (t - T0) / HOUR;
                rows.push(row);
            }
            if (msg.period === 'month') {
                const months = new Map();
                for (const r of rows) {
                    const d = zonedDate(r.start, TZ), k = d.y * 12 + d.m;
                    if (!months.has(k)) months.set(k, { start: r.start, end: r.end, change: 0 });
                    const m = months.get(k); m.change += r.change; m.end = r.end;
                }
                res[id] = [...months.values()];
            } else res[id] = rows;
        }
        return res;
    };
    return {
        stats, sent, states, language: 'en', config: { time_zone: TZ, currency: 'CHF' },
        callWS: async (msg) => {
            if (msg.type === 'energy/get_prefs') return o.prefs || PREFS;
            if (msg.type === 'energy/info') return { cost_sensors: {} };
            stats.push(msg);
            if (o.refuse && o.refuse(msg)) throw new Error('refused');
            const res = answer(msg);
            sent.bytes += JSON.stringify(res).length;
            return res;
        },
    };
}

let kept;
beforeEach(() => {
    clearEnergyCache();
    kept = new Map();
    globalThis.localStorage = { getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => { kept.set(k, String(v)); } };
});
/** A page opened anew: the memory is gone, the browser's store is not. */
async function open(hass, o = {}) {
    clearEnergyCache();
    const paints = [];
    const feed = new EnergyFeed(() => { paints.push({ calls: hass.stats.length, bytes: hass.sent.bytes }); });
    const want = { span: 'month', year: 'all', expect: { solar: true, battery: true }, now: NOW, ...o };
    feed.want(hass, want);
    for (let i = 0; i < 400 && (feed.status === 'loading' || feed._more || !feed._done) && !feed._failAt; i++) await new Promise((r) => setTimeout(r, 2));
    return { feed, paints, want };
}
const PERIODS = ['day', 'yesterday', 'week', 'month', 'year'];
const figures = (feed, now = NOW) => Object.fromEntries(PERIODS.map((p) => {
    const v = feed.view(p, now);
    return [p, { total: v.total, series: v.series, shares: v.shares, co2: v.co2, avgPaid: v.avgPaid, avgHours: v.avgHours, pending: v.pending }];
}));
const hourDays = (hass) => hass.stats.filter((c) => c.period === 'hour' && !c.types.includes('mean')).map((c) => [Date.parse(c.start_time), Date.parse(c.end_time)]);

test('first picture: only the recent hours; the month comes next, then the year\'s month rows, then its hours', async () => {
    const hass = home();
    const { feed, paints } = await open(hass, { year: '' });
    const from = Date.parse('2026-11-27T23:00:00Z');   // two days before the Monday of the week with 1 December
    assert.ok(hourDays(hass).every(([a]) => a >= from), 'no hour of the year was asked for');
    assert.equal(paints[0].calls, 3);
    assert.equal(feed.view('month', NOW).pending, false);
    const y = feed.view('year', NOW);
    assert.equal(y.pending, true);
    assert.equal(y.total.solar, null);
    // a tab with only a counter's year: month rows, no hours
    const before = hass.stats.length;
    feed.want(hass, { span: 'month', year: 'sources', expect: { solar: true, battery: true }, now: NOW });
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(hass.stats.slice(before).map((c) => [c.period, c.types]), [['month', ['change']]]);
    const m = feed.view('year', NOW);
    assert.ok(m.total.solar > 500 && m.total.cost > 100 && m.total.car > 100);
    assert.equal(m.total.house, null); assert.equal(m.total.saved, null); assert.equal(m.co2, null); assert.equal(m.shares, null);
    assert.equal(feed.loading('year'), true);
    // now a figure that needs the hours
    feed.want(hass, { span: 'month', year: 'all', expect: { solar: true, battery: true }, now: NOW });
    for (let i = 0; i < 200 && feed.loading('year'); i++) await new Promise((r) => setTimeout(r, 2));
    const all = feed.view('year', NOW);
    assert.equal(all.pending, false);
    assert.ok(all.total.house > 1000 && all.co2 > 0);
    for (const k of ['solar', 'gridIn', 'gridOut', 'battIn', 'battOut', 'car', 'cost', 'income']) assert.ok(Math.abs(all.total[k] - m.total[k]) < 1e-6, k);
});

test('kept or not, the figures are the same, and a second open reads only the recent hours', async () => {
    const one = home();
    const first = figures((await open(one)).feed);
    assert.equal(first.year.pending, false);
    const two = home();
    const second = figures((await open(two)).feed);
    assert.deepEqual(second, first);
    assert.equal(two.stats.length, 3);
    assert.ok(hourDays(two).every(([a]) => a >= Date.parse('2026-12-11T23:00:00Z')));
    // a browser that keeps nothing
    globalThis.localStorage = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('full'); } };
    assert.deepEqual(figures((await open(home())).feed), first);
    // the year's days add up to what one read of all hours gives
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    let solar = 0;
    for (let t = Date.parse('2025-12-31T23:00:00Z'); t < Math.floor(NOW / HOUR) * HOUR; t += HOUR) solar += hourOf(t).out['sensor.pv'];
    near(first.year.total.solar, solar);
    // measured: the bytes of the statistics
    console.log(`# bytes: first open ${one.sent.bytes}, second open ${two.sent.bytes}, kept ${kept.get(STORE_ID)?.length}`);
    assert.ok(two.sent.bytes < one.sent.bytes / 8);
});

test('a new day: yesterday and the days before are read again, the days that left the window come from the store', async () => {
    await open(home());
    const later = NOW + 9 * DAY;   // 31.12.: the window starts on the 21st
    const hass = home({ until: Math.floor(later / HOUR) * HOUR });
    const { feed } = await open(hass, { now: later });
    const asked = hourDays(hass);
    // the days closed since then that are not kept (22.12. to 20.12. lies in the window) need no old block
    assert.ok(asked.every(([a]) => a >= Date.parse('2026-12-18T23:00:00Z')), JSON.stringify(asked.map(([a]) => new Date(a).toISOString())));
    const with_ = figures(feed, later);
    kept.clear();
    assert.deepEqual(figures((await open(home({ until: Math.floor(later / HOUR) * HOUR }), { now: later })).feed, later), with_);
});

test('a correction of the last seven days is seen at the next open, an older one after 30 days', async () => {
    const before = figures((await open(home())).feed);
    const recent = Math.floor((NOW - 6 * DAY) / HOUR) * HOUR, old = Date.parse('2026-06-10T10:00:00Z');
    const fixed = figures((await open(home({ bump: { [recent]: 5, [old]: 7 } }))).feed);
    assert.ok(Math.abs(fixed.month.total.gridIn - before.month.total.gridIn - 5) < 1e-6);
    assert.ok(Math.abs(fixed.year.total.gridIn - before.year.total.gridIn - 5) < 1e-6, 'the old one is not seen yet');
    const box = JSON.parse(kept.get(STORE_ID));
    kept.set(STORE_ID, JSON.stringify({ ...box, made: NOW - MAX_AGE_MS - 1 }));
    const all = figures((await open(home({ bump: { [recent]: 5, [old]: 7 } }))).feed);
    assert.ok(Math.abs(all.year.total.gridIn - before.year.total.gridIn - 12) < 1e-6);
});

test('changed Energy settings, another version and damaged days are read again', async () => {
    await open(home());
    const good = kept.get(STORE_ID);
    const prefs = JSON.parse(JSON.stringify(PREFS));
    prefs.energy_sources[2].capacity = 5;
    const other = home({ prefs });
    await open(other);
    assert.ok(other.stats.length > 10, 'every day again');
    const box = JSON.parse(good);
    for (const bad of [{ ...box, v: VERSION + 1 }, { ...box, days: null }]) {
        kept.set(STORE_ID, JSON.stringify(bad));
        const hass = home();
        assert.equal((await open(hass)).feed.view('year', NOW).pending, false);
        assert.ok(hass.stats.length > 10);
    }
    kept.set(STORE_ID, '{not json');
    const want = figures((await open(home())).feed);
    // two days that are no days: only their block is read
    box.days['2026-06-10'] = ['x']; delete box.days['2026-06-12'];
    kept.set(STORE_ID, JSON.stringify(box));
    const hass = home();
    assert.deepEqual(figures((await open(hass)).feed), want);
    assert.equal(hass.stats.filter((c) => c.period === 'hour' && !c.types.includes('mean')).length, 3);
    // a device added in the settings changes no kept day
    const more = JSON.parse(JSON.stringify(PREFS));
    more.device_consumption.push({ stat_consumption: 'sensor.pump' });
    const same = home({ prefs: more });
    await open(same);
    assert.equal(same.stats.length, 3);
});

test('a day is kept only when its last hour is there', async () => {
    const until = Date.parse('2026-12-21T21:00:00Z');   // the statistics stop at 22:00 on the 21st
    await open(home({ until }));
    const days = JSON.parse(kept.get(STORE_ID)).days;
    assert.ok(days['2026-12-20']);
    assert.equal(days['2026-12-21'], undefined);
    assert.equal(days['2026-12-22'], undefined);
    assert.ok(Object.values(days).every((d) => goodDay(d, DAY_SIZE)));
});

test('a refused block leaves today and the month standing; what was read is kept for the next open', async () => {
    let n = 0;
    const hass = home({ refuse: (m) => m.period === 'hour' && Date.parse(m.end_time) < NOW - 60 * DAY && ++n > 2 });
    const { feed } = await open(hass);
    assert.equal(feed.status, 'ok');
    assert.equal(feed.loading('year'), false, 'not "loading" for ever');
    assert.ok(feed.view('day', NOW).total.solar > 0);
    assert.equal(feed.view('month', NOW).pending, false);
    assert.equal(feed.view('year', NOW).total.house, null);
    const some = Object.keys(JSON.parse(kept.get(STORE_ID)).days).length;
    assert.ok(some > 40 && some < 300);
});

test('the store itself: a round trip, a clock that went back, a wrong length', () => {
    const days = new Map([['2026-01-01', [1, null, 0.1 + 0.2]]]);
    writeDays('k', 100, days);
    assert.deepEqual([...readDays('k', 200, 3).days], [...days]);
    assert.equal(readDays('other', 200, 3).days.size, 0);
    assert.equal(readDays('k', 50, 3).days.size, 0);
    assert.equal(readDays('k', 200, 4).days.size, 0);
    assert.equal(goodDay([1, NaN], 2), false);
});
