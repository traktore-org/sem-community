/**
 * (#1527) Insights is light on a phone: the recent hours first, the year only
 * when a figure of it shows, and every closed day worked out once and kept.
 * A made-up year in Home Assistant (hour rows, answered as the websocket
 * does) is read with and without kept days; the figures must be the same.
 */
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import { HOUR, HOUR_MAX_KWH, SEM_CAR, SEM_PRICE, DAY_SIZE, carRows, paidPrice, plausibleKwh, plausibleRows, balanceKwh, splitHour, hourTable, periodView, sourcesOf, clearEnergyCache, homeId, CALL_TIMEOUT_MS, EnergyFeed } from '../src/util/ha-energy.js';
import { STORE_ID, VERSION, MAX_AGE_MS, goodDay, readDays, writeDays } from '../src/util/energy-days.js';
import { zonedDate, zonedDayStart, zonedYmd } from '../src/util/time-zone.js';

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
    // (#1591) a second import counter with its own cost, for the settings that name two
    out['sensor.grid_in2'] = 0.2;
    out['sensor.grid_cost2'] = 0.2 * price;
    return { out, price };
}

/** What the car's counter reads at the end of the hour that starts at `t`. */
const _car = new Map();
function carSoFar(t) {
    if (_car.has(t)) return _car.get(t);
    let sum = 0;
    for (let h = t; zonedDate(h, TZ).d === zonedDate(t, TZ).d && h >= T0; h -= HOUR) sum += hourOf(h).out[SEM_CAR];
    _car.set(t, sum);
    return sum;
}
/** Home Assistant with a year of statistics. o.bump: { hour start: kWh } a corrected import; o.until: the last hour written; o.edit(id, row): what the statistics hold instead; o.skip(id, hour): no row. */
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
                if (o.skip && o.skip(id, t)) continue;
                const { out, price } = hourOf(t, o.bump);
                const row = { start: t, end: t + HOUR };
                if (msg.types.includes('mean')) { if (id !== SEM_PRICE) break; row.mean = price; }
                if (msg.types.includes('change')) row.change = out[id];
                // the car's counter starts again every day, the others only rise
                if (msg.types.includes('state')) row.state = id === SEM_CAR ? carSoFar(t) : 1000.123 + (t - T0) / HOUR;
                if (o.edit) o.edit(id, row);
                rows.push(row);
            }
            if (msg.period !== 'hour') {
                const parts = new Map();
                for (const r of rows) {
                    const k = zonedYmd(r.start, TZ).slice(0, msg.period === 'month' ? 7 : 10);
                    // Home Assistant's day and month rows start where the day and the month do
                    const d = zonedDate(r.start, TZ);
                    if (!parts.has(k)) parts.set(k, { start: zonedDayStart(d.y, d.m, msg.period === 'month' ? 1 : d.d, TZ), end: r.end, change: 0 });
                    const m = parts.get(k); m.change += r.change; m.end = r.end;
                }
                res[id] = [...parts.values()];
            } else res[id] = rows;
        }
        return res;
    };
    return {
        stats, sent, states, language: 'en', entities: { [SEM_PRICE]: { entity_id: SEM_PRICE, device_id: o.home === undefined ? 'home-1' : o.home } }, config: { time_zone: TZ, currency: 'CHF' },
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

test('first picture: only the recent hours; the month comes next, then the year\'s day rows, then its hours', async () => {
    const hass = home();
    const { feed, paints } = await open(hass, { year: '' });
    const from = Date.parse('2026-11-27T23:00:00Z');   // two days before the Monday of the week with 1 December
    assert.ok(hourDays(hass).every(([a]) => a >= from), 'no hour of the year was asked for');
    assert.equal(paints[0].calls, 4);
    assert.equal(feed.view('month', NOW).pending, false);
    const y = feed.view('year', NOW);
    assert.equal(y.pending, true);
    assert.equal(y.total.solar, null);
    // a tab with only a counter's year: day rows, no hours
    const before = hass.stats.length;
    feed.want(hass, { span: 'month', year: 'sources', expect: { solar: true, battery: true }, now: NOW });
    await new Promise((r) => setTimeout(r, 20));
    assert.deepEqual(hass.stats.slice(before).map((c) => [c.period, c.types]), [['day', ['change']]]);
    assert.ok(!hass.stats[before].statistic_ids.includes(SEM_CAR));
    const m = feed.view('year', NOW);
    assert.ok(m.total.solar > 500 && m.total.cost > 100);
    assert.equal(m.total.car, null, 'a counter that starts again every day needs its hours');
    assert.equal(m.total.house, null); assert.equal(m.total.saved, null); assert.equal(m.co2, null); assert.equal(m.shares, null);
    assert.equal(feed.loading('year'), false, 'this tab has all it asked for');
    // now a figure that needs the hours
    feed.want(hass, { span: 'month', year: 'all', expect: { solar: true, battery: true }, now: NOW });
    for (let i = 0; i < 400 && feed.view('year', NOW).pending; i++) await new Promise((r) => setTimeout(r, 2));
    const all = feed.view('year', NOW);
    assert.equal(all.pending, false);
    assert.ok(all.total.house > 1000 && all.co2 > 0);
    for (const k of ['solar', 'gridIn', 'gridOut', 'battIn', 'battOut', 'cost', 'income']) assert.ok(Math.abs(all.total[k] - m.total[k]) < 1e-6, k);
});

test('kept or not, the figures are the same, and a second open reads only the recent hours', async () => {
    const one = home();
    const first = figures((await open(one)).feed);
    assert.equal(first.year.pending, false);
    const two = home();
    const second = figures((await open(two)).feed);
    assert.deepEqual(second, first);
    assert.equal(two.stats.length, 4);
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
    assert.equal(hass.stats.filter((c) => c.period === 'hour' && !c.types.includes('mean')).length, 5);   // two for the recent hours and the car's, one of the running hours, two for the block
    // a device added in the settings changes no kept day
    const more = JSON.parse(JSON.stringify(PREFS));
    more.device_consumption.push({ stat_consumption: 'sensor.pump' });
    const same = home({ prefs: more });
    await open(same);
    assert.equal(same.stats.length, 4);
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

// ── jumps in the statistics ──

const at = (iso) => Date.parse(iso);
test('an hour no home can have is left out: the balance says nothing there, the rest of the year stands', async () => {
    const jumps = { 'sensor.batt_in': { [at('2026-02-26T09:00:00Z')]: 4723, [at('2026-03-06T10:00:00Z')]: 4800 }, 'sensor.batt_out': { [at('2026-03-06T10:00:00Z')]: 4859 } };
    const edit = (id, row) => { const x = jumps[id]?.[row.start]; if (x && 'change' in row) row.change += x; };
    const good = (await open(home())).feed.view('year', NOW);
    kept.clear();
    const hass = home({ edit });
    const { feed } = await open(hass);
    const y = feed.view('year', NOW);
    // what the counters say without those hours
    const less = (k, ts) => ts.reduce((a, t) => a + hourOf(t).out[k], 0);
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    near(y.total.battIn, good.total.battIn - less('sensor.batt_in', [at('2026-02-26T09:00:00Z'), at('2026-03-06T10:00:00Z')]));
    near(y.total.battOut, good.total.battOut - less('sensor.batt_out', [at('2026-03-06T10:00:00Z')]));
    near(y.total.solar, good.total.solar);                          // its own counter was fine
    assert.ok(good.total.house - y.total.house < 3 && good.total.house >= y.total.house);
    assert.ok(Math.abs(y.co2 - good.co2) < 1 && Math.abs(y.total.saved - good.total.saved) < 2);
    assert.deepEqual(y.leftOut, ['2026-02-26', '2026-03-06']);
    assert.deepEqual(feed.view('month', NOW).leftOut, []);
    // kept days carry it
    const again = (await open(home({ edit }))).feed.view('year', NOW);
    assert.deepEqual([again.total, again.leftOut], [y.total, y.leftOut]);
});

test('a counter that falls is no reading either, a rounding step back is 0', async () => {
    const t = Math.floor((NOW - 26 * HOUR) / HOUR) * HOUR;
    const v = (await open(home({ edit: (id, row) => { if (id === 'sensor.grid_in' && row.start === t && 'change' in row) row.change = -3; } }))).feed.view('yesterday', NOW);
    assert.deepEqual(v.leftOut, ['2026-12-21']);
    const i = v.series.gridIn.findIndex((x) => x === null);
    assert.ok(i >= 0 && v.series.house[i] === null && v.series.cost[i] === null && v.series.solar[i] !== null);
    const w = (await open(home({ edit: (id, row) => { if (id === 'sensor.grid_in' && row.start === t && 'change' in row) row.change = -0.02; } }))).feed.view('yesterday', NOW);
    assert.deepEqual(w.leftOut, []);
});

test('a month whose day holds a jump is not taken from its day rows: its hours are read, the other months are not', async () => {
    const t = at('2026-03-06T10:00:00Z');
    const hass = home({ edit: (id, row) => { if (id === 'sensor.pv' && row.start === t && 'change' in row) row.change = 4800; } });
    const { feed } = await open(hass, { year: 'sources' });
    const y = feed.view('year', NOW);
    let solar = 0;
    for (let h = at('2025-12-31T23:00:00Z'); h < Math.floor(NOW / HOUR) * HOUR; h += HOUR) if (h !== t) solar += hourOf(h).out['sensor.pv'];
    assert.ok(Math.abs(y.total.solar - solar) < 1e-6, `${y.total.solar} ${solar}`);
    const old = hourDays(hass).filter(([, b]) => b < NOW - 60 * DAY);
    assert.ok(old.length && old.every(([a, b]) => a > at('2026-02-01T00:00:00Z') && b < at('2026-04-02T00:00:00Z')));
});

test('the car: what it charged, whatever the statistic was told about the counter\'s day', () => {
    // a counter that starts again at 07:00; the recorder was told midnight until 23 March
    const rows = [];
    let read = 0;
    const t0 = at('2026-03-20T06:00:00Z');
    let real = 0;
    for (let i = 0; i < 24 * 12; i++) {
        const t = t0 + i * HOUR, d = zonedDate(t, TZ), h = Math.round((t - at(`${zonedYmd(t, TZ)}T00:00:00+01:00`)) / HOUR);
        const before = read;
        if (h === 7) read = 0;
        const kwh = h >= 22 || h < 3 ? 2.2 : 0;
        read += kwh; real += kwh;
        let change = read - before;
        if (h === 7 && d.d > 23) change = read;                       // the reset was told: a new period from 0
        if (h === 0 && d.d <= 23) change = read;                      // midnight told as the start: the evening counted again
        rows.push({ t, c: change, s: read });
    }
    const sum = (list, f) => list.reduce((a, r) => a + f(r), 0);
    assert.ok(sum(rows, (r) => Math.max(0, r.c)) > real + 10, 'the old way counted the evening twice');
    // two corrections typed into the statistic, one of them on a row the old way took for charging
    rows[30].c -= 875.7;
    rows[80].c += 243;
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} ${b}`);
    near(sum(carRows(rows), (r) => r.c), real);
    // a restart: the reading was 0 in one row and came back
    const k = rows.findIndex((r) => r.s > 6);
    const back = rows.map((r) => ({ ...r }));
    back[k].s = 0; back[k].c = -rows[k - 1].s; back[k + 1].c = back[k + 1].s;
    near(sum(carRows(back), (r) => r.c), real);
    // a restart at midnight alone moves nothing: the reading goes on
    const night = [{ t: 0, c: 4, s: 4 }, { t: HOUR, c: 6.2, s: 6.2 }, { t: 2 * HOUR, c: 2.2, s: 8.4 }];
    near(sum(carRows(night), (r) => r.c), 8.4);
    // a late reset, and a small correction of the reading
    near(sum(carRows([{ t: 0, c: 5, s: 5 }, { t: HOUR, c: 0, s: 5 }, { t: 2 * HOUR, c: -5, s: 0 }, { t: 3 * HOUR, c: 2, s: 2 }, { t: 4 * HOUR, c: -0.05, s: 1.95 }, { t: 5 * HOUR, c: 0.05, s: 2 }]), (r) => r.c), 7);
});

test('the bound: 100 kWh an hour, 24 times that a day', () => {
    assert.equal(plausibleKwh(HOUR_MAX_KWH), 100);
    assert.equal(plausibleKwh(100.1), null);
    assert.equal(plausibleKwh(100.1, 24), 100.1);
    assert.equal(plausibleKwh(2400.1, 24), null);
    assert.equal(plausibleKwh(-0.2), null);
    assert.equal(plausibleKwh(-0.05), 0);
    assert.equal(plausibleKwh(NaN), null);
});

test('the lifetime total adds a month with a jump up from its hours', async () => {
    const t = at('2026-03-06T10:00:00Z');
    const want = (await open(home(), { lifetime: true })).feed.lifetime();
    const got = (await open(home({ edit: (id, row) => { if (id === 'sensor.pv' && row.start === t && 'change' in row) row.change = 4800; } }), { lifetime: true })).feed.lifetime();
    assert.ok(Math.abs(want.solar - got.solar - hourOf(t).out['sensor.pv']) < 1e-6);
});

// ── counters that report minutes apart ──

/** A sunny summer day by the minute. A counter's row at the hour's end holds what it read `lag` minutes before; the lag differs from hour to hour. */
function summerDay(lag) {
    const start = at('2026-06-14T22:00:00Z'), sum = {}, seen = {}, rows = {};
    let soc = 2;
    for (const k of Object.keys(lag)) { sum[k] = 0; seen[k] = [0]; rows[k] = []; }
    const truth = { house: 0, own: 0, saved: 0 };
    for (let m = 0; m < 24 * 60; m++) {
        const h = m / 60, solar = h > 6 && h < 21 ? 8.5 * Math.sin(Math.PI * (h - 6) / 15) * (0.8 + 0.2 * Math.sin(m / 7)) : 0;
        const house = 0.35 + (h > 11.5 && h < 12.2 ? 2 : 0), car = h > 13 && h < 14.5 ? 6 : 0;
        const net = solar - house - car;
        const battIn = net > 0 && soc < 10 ? Math.min(net, 3) : 0, battOut = net < 0 && soc > 0.5 ? Math.min(-net, 3) : 0;
        soc += (battIn - battOut) / 60;
        const now = { solar, car, battIn, battOut, gridOut: Math.max(0, net - battIn), gridIn: Math.max(0, -net - battOut) };
        truth.house += house / 60;
        truth.saved += Math.min(solar, house + car) / 60;
        for (const k of Object.keys(lag)) {
            sum[k] += now[k] / 60;
            seen[k].push(sum[k]);
            if (m % 60 === 59) { const l = rows[k], s = seen[k][m + 1 - (m === 1439 ? 0 : lag[k][(m - 59) / 60 % lag[k].length])]; l.push({ t: start + (m - 59) * 60e3, c: s - (l.length ? l[l.length - 1].s : 0), s }); }
        }
    }
    return { start, rows, sum, truth };
}
const tableOf = (d) => hourTable({ sources: sourcesOf({ energy_sources: [
    { type: 'grid', stat_energy_from: 'gridIn', stat_energy_to: 'gridOut', number_energy_price: 0.3 },
    { type: 'solar', stat_energy_from: 'solar' }, { type: 'battery', stat_energy_from: 'battOut', stat_energy_to: 'battIn' }] }, null),
car: ['car'], rows: d.rows, prices: {}, startMs: d.start, tz: TZ, closed: true }, {}, d.start + DAY - 1, { solar: true, battery: true });

test('a summer day with the counters 3 to 10 minutes apart: the house is the day\'s balance, no hour is below 0, the flows add up', () => {
    const d = summerDay({ solar: [10, 3], gridOut: [3, 10], gridIn: [3], battIn: [5, 4], battOut: [4], car: [6] });
    const t = tableOf(d);
    const near = (a, b, e = 1e-9) => assert.ok(Math.abs(a - b) <= e, `${a} ${b}`);
    const sum = (f) => t.hours.reduce((a, h) => a + f(h), 0);
    assert.ok(t.hours.filter((h) => balanceKwh(h) < -0.05).length >= 3, t.hours.map((h) => balanceKwh(h).toFixed(2)).join(' '));
    const cut = sum((h) => Math.max(0, balanceKwh(h)));
    assert.ok(cut > d.truth.house + 1, 'cut by the hour it read too high');
    near(sum((h) => h.house), sum(balanceKwh));
    near(sum((h) => h.house), d.truth.house, 1e-6);
    assert.ok(t.hours.every((h) => h.house >= 0 && Object.keys(h).every((k) => !k.includes('_') || h[k] >= 0)));
    const parts = (list) => sum((h) => list.reduce((a, k) => a + h[k], 0));
    near(parts(['solar_home', 'solar_ev', 'solar_battery', 'solar_grid']), d.sum.solar, 1e-6);
    near(parts(['battery_home', 'battery_ev', 'battery_grid']), d.sum.battOut, 1e-6);
    near(parts(['grid_home', 'grid_ev', 'grid_battery']), d.sum.gridIn, 1e-6);
    near(parts(['solar_home', 'battery_home', 'grid_home']), d.truth.house, 1e-6);
    near(parts(['solar_ev', 'battery_ev', 'grid_ev']), d.sum.car, 1e-6);
    near(parts(['solar_battery', 'grid_battery']), d.sum.battIn, 1e-6);
    near(parts(['solar_grid', 'battery_grid']), d.sum.gridOut, 1e-6);
    // savings and shares follow those flows
    const v = periodView(t, { start: d.start, end: d.start + DAY }, d.start + DAY, { tz: TZ, co2: 0.128 });
    near(v.total.wouldCost, (d.truth.house + d.sum.car) * 0.3, 1e-6);
    near(v.co2, (d.sum.solar - d.sum.gridOut + v.total.battery_grid) * 0.128, 1e-6);
    const byHour = t.hours.reduce((a, h) => { const f = splitHour({ ...h, house: Math.max(0, balanceKwh(h)) }); return a + (f.solar_home + f.solar_ev) * 0.3; }, 0);
    near(v.total.saved, d.truth.saved * 0.3, 0.05 * v.total.saved);
    assert.ok(byHour > v.total.saved, 'the house read too high counted as saved');
    console.log(`# the day: house cut by the hour ${cut.toFixed(2)}, now ${v.total.house.toFixed(2)}, true ${d.truth.house.toFixed(2)}; saved by the hour ${byHour.toFixed(2)}, now ${v.total.saved.toFixed(2)}, true ${(d.truth.saved * 0.3).toFixed(2)}`);
});

test('after 6 hours without a row the catch-up counts, in its hour; a counter\'s whole reading does not', async () => {
    const last = at('2026-02-18T04:00:00Z');
    const gone = (t) => t > last && t < last + 6 * HOUR;
    const held = [1, 2, 3, 4, 5, 6].reduce((a, k) => a + hourOf(last + k * HOUR).out['sensor.grid_in'], 0);
    const outage = (kwh) => home({ skip: (id, t) => id === 'sensor.grid_in' && gone(t), edit: (id, row) => { if (id === 'sensor.grid_in' && row.start === last + 6 * HOUR && 'change' in row) row.change = kwh; } });
    const base = (await open(home())).feed.view('year', NOW).total.gridIn;
    kept.clear();
    const y = (await open(outage(180))).feed.view('year', NOW);
    assert.ok(Math.abs(y.total.gridIn - base - 180 + held) < 1e-6);
    assert.deepEqual(y.leftOut, []);
    kept.clear();
    assert.deepEqual((await open(outage(4800))).feed.view('year', NOW).leftOut, ['2026-02-18']);
    assert.deepEqual(plausibleRows([{ t: 0, c: 50 }, { t: HOUR, c: 180 }, { t: 3 * HOUR, c: 180 }], 0).map((x) => x.v), [50, null, 180]);
});

// ── hours without a recorded price ──

const PRICED = at('2026-03-20T12:00:00Z');
test('the price sensor began in March, the cost in January: the winter is saved at what was paid', async () => {
    const whole = (await open(home())).feed.view('year', NOW);
    kept.clear();
    const late = home({ skip: (id, t) => id === SEM_PRICE && t < PRICED });
    const { feed } = await open(late);
    const y = feed.view('year', NOW);
    // two rates: an hour that bought has its own rate, the others the day's mean, between the two
    for (const k of ['saved', 'wouldCost']) assert.ok(Math.abs(y.total[k] - whole.total[k]) < 0.05 * whole.total[k], `${k} ${y.total[k]} ${whole.total[k]}`);
    assert.ok(Math.abs(y.total.battSaved - whole.total.battSaved) < 0.1 * whole.total.wouldCost);
    assert.equal(y.savedFrom, '');
    assert.equal(late.stats.filter((c) => c.period === 'day' && c.statistic_ids.length === 2).length, 1, 'the day prices are read once');
    assert.ok(Math.abs(y.total.cost - whole.total.cost) < 1e-6);
    const again = home({ skip: (id, t) => id === SEM_PRICE && t < PRICED });
    assert.deepEqual((await open(again)).feed.view('year', NOW).total, y.total);
    assert.equal(again.stats.length, 4);
});

test('no cost at all: the savings count from the first priced day and say so; a fixed price fills the gap', async () => {
    const prefs = JSON.parse(JSON.stringify(PREFS));
    delete prefs.energy_sources[0].stat_cost;
    const skip = (id, t) => id === SEM_PRICE && t < PRICED;
    const { feed } = await open(home({ prefs, skip }));
    assert.equal(feed.view('year', NOW).savedFrom, '2026-03-20');
    assert.ok(feed.view('year', NOW).total.saved > 0);
    assert.equal(feed.view('month', NOW).savedFrom, '');
    prefs.energy_sources[0].number_energy_price = 0.25;
    const fixed = (await open(home({ prefs, skip }))).feed.view('year', NOW);
    assert.equal(fixed.savedFrom, '');
    assert.ok(fixed.total.saved > feed.view('year', NOW).total.saved);
});

test('the order: the hour, its day, the nearest day of the month, the fixed price', () => {
    const start = at('2026-01-09T23:00:00Z'), row = (h, c) => ({ t: start + h * HOUR, c, s: NaN });
    const make = (number, days) => hourTable({ sources: sourcesOf({ energy_sources: [
        { type: 'grid', stat_energy_from: 'in', stat_cost: 'cost', number_energy_price: number }, { type: 'solar', stat_energy_from: 'pv' }] }, null),
    car: [], rows: { in: [row(2, 1), row(8, 2), row(9, 0.04)], cost: [row(2, 0.19), row(8, 0.62), row(9, 0.5)], pv: [row(2, 1), row(8, 1), row(9, 1), row(12, 1)] },
    prices: {}, startMs: start, tz: TZ, closed: true, dayPrices: days && new Map(days) }, {}, start + DAY - 1, { solar: true });
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} ${b}`);
    // the table begins with the first row, two hours into the day
    const t = make(0.5, [['2026-01-10', 0.27], ['2026-01-09', 0.9]]);
    assert.equal(t.wantsDays, true);
    near(t.hours[2 - 2].saved, 0.19); near(t.hours[8 - 2].saved, 0.31);       // two rates, each hour its own
    near(t.hours[9 - 2].saved, 0.27); near(t.hours[12 - 2].saved, 0.27);      // too little bought, nothing bought: the day
    near(make(0.5, [['2026-01-07', 0.2], ['2026-01-14', 0.4]]).hours[12 - 2].saved, 0.2);
    near(make(0.5, [['2025-12-31', 0.2]]).hours[12 - 2].saved, 0.5);      // another month says nothing
    const none = make(null, []);
    assert.equal(none.hours[12 - 2].saved, null); assert.equal(none.hours[12 - 2].wouldCost, null); assert.equal(none.hours[12 - 2].unpriced, true);
});

// ── the review ──

const day = (hass) => hass.stats.filter((c) => c.period === 'hour' && Date.parse(c.end_time) < NOW - 60 * DAY);
test('the year of the counters alone: a jump inside a day\'s size is found by reading that day only; a real big day stays', async () => {
    const jump = at('2026-02-11T10:00:00Z'), big = at('2026-05-05T22:00:00Z');   // 12.2. … and all of 6.5.
    const edit = (id, row) => {
        if (id !== 'sensor.grid_in' && id !== 'sensor.grid_cost') return;
        if (!('change' in row)) return;
        const kwh = id === 'sensor.grid_in' ? 1 : 0.3;
        if (row.start === jump) row.change += 1500 * kwh;
        if (row.start >= big && row.start < big + DAY) row.change += 10 * kwh;
    };
    const good = (await open(home())).feed.view('year', NOW).total;
    kept.clear();
    const hass = home({ edit });
    const { feed, paints } = await open(hass, { year: 'sources' });
    const y = feed.view('year', NOW), h = hourOf(jump).out;
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    near(y.total.gridIn, good.gridIn - h['sensor.grid_in'] + 240);
    near(y.total.cost, good.cost - h['sensor.grid_cost'] + 72);
    near(y.total.solar, good.solar);
    assert.deepEqual(y.leftOut, ['2026-02-11']);
    assert.equal(feed.loading('year'), false);
    // two days were read, of this counter and its cost
    assert.deepEqual(day(hass).map((c) => (Date.parse(c.end_time) - Date.parse(c.start_time)) / HOUR), [24, 24]);
    assert.deepEqual(day(hass)[0].statistic_ids, ['sensor.grid_cost', 'sensor.grid_in']);
    assert.equal(paints[0].calls, 4, 'the first picture waits for none of it');
    // the same as the views by the hour
    kept.clear();
    const all = (await open(home({ edit }))).feed.view('year', NOW);
    near(all.total.gridIn, y.total.gridIn); near(all.total.cost, y.total.cost);
    assert.deepEqual(all.leftOut, y.leftOut);
});

test('the year of the counters alone: a catch-up after days without a row counts', async () => {
    const last = at('2026-02-10T20:00:00Z'), back = last + 40 * HOUR;
    const opts = { skip: (id, t) => id === 'sensor.grid_in' && t > last && t < back, edit: (id, row) => { if (id === 'sensor.grid_in' && row.start === back && 'change' in row) row.change = 900; } };
    const y = (await open(home(opts), { year: 'sources' })).feed.view('year', NOW);
    assert.deepEqual(y.leftOut, []);
    kept.clear();
    const all = (await open(home(opts))).feed.view('year', NOW);
    assert.ok(Math.abs(all.total.gridIn - y.total.gridIn) < 1e-6, `${all.total.gridIn} ${y.total.gridIn} ${all.leftOut}`);
});

test('no price before today: the week\'s cost says from which day it counts', async () => {
    const prefs = JSON.parse(JSON.stringify(PREFS));
    delete prefs.energy_sources[0].stat_cost;
    const today = at('2026-12-21T23:00:00Z');
    const { feed } = await open(home({ prefs, skip: (id, t) => id === SEM_PRICE && t < today }));
    const w = feed.view('week', NOW);
    assert.equal(w.costFrom, '2026-12-22');
    assert.equal(w.avgPaid, null, 'part of the cost over all of the kWh is no price');
    assert.equal(feed.view('day', NOW).costFrom, '');
    assert.equal(feed.view('year', NOW).costFrom, '2026-12-22');
    kept.clear();
    // a cost statistic that began in March, on both ways to the year
    const skip = (id, t) => id === 'sensor.grid_cost' && t < PRICED;
    for (const year of ['all', 'sources']) {
        kept.clear();
        assert.equal((await open(home({ skip }), { year })).feed.view('year', NOW).costFrom, '2026-03-20', year);
    }
});

test('kept days belong to one home; without its identity none are kept', async () => {
    await open(home());
    const mine = kept.get(STORE_ID);
    const other = home({ home: 'home-2' });
    await open(other);
    assert.ok(other.stats.length > 10, 'the other home reads its own days');
    assert.notEqual(JSON.parse(kept.get(STORE_ID)).key, JSON.parse(mine).key);
    // no identity: nothing read, nothing written
    kept.set(STORE_ID, mine);
    const none = home({ home: '' });
    assert.equal(homeId(none), '');
    assert.equal((await open(none)).feed.view('year', NOW).pending, false);
    assert.ok(none.stats.length > 10);
    assert.equal(kept.get(STORE_ID), mine);
});

test('a call that never answers is given up, and asked again later', async (t) => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const flush = async () => { for (let i = 0; i < 50; i++) await Promise.resolve(); };
    const good = home();
    let hang = true;
    const hass = { ...good, callWS: (msg) => (hang ? new Promise(() => {}) : good.callWS(msg)) };
    clearEnergyCache();
    const feed = new EnergyFeed();
    const want = { span: 'day', expect: { solar: true, battery: true } };
    feed.want(hass, { ...want, now: NOW });
    await flush();
    assert.equal(feed.status, 'loading');
    t.mock.timers.tick(CALL_TIMEOUT_MS + 1);
    await flush();
    assert.equal(feed.status, 'failed');
    hang = false;
    feed.want(hass, { ...want, now: NOW + 60e3 });
    await flush();
    assert.equal(feed.status, 'failed', 'not before the normal retry');
    feed.want(hass, { ...want, now: NOW + 5 * 60e3 + 1 });
    await flush();
    assert.equal(feed.status, 'ok');
});

test('a price of 0 is a price: such an hour takes no neighbour\'s', () => {
    assert.equal(paidPrice(0, 1), 0);
    assert.equal(paidPrice(undefined, 1), null);
    assert.equal(paidPrice(0.2, 0.04), null);
});

// ── (#1591) money that its kWh cannot have cost ──

test('(#1591) a cost step no price explains is left out of the year, by the hour and by the day rows alike', async () => {
    const t = at('2026-07-14T11:00:00Z');
    const edit = (id, row) => { if (id === 'sensor.grid_cost' && row.start === t && 'change' in row) row.change -= 1806.91; };
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    const good = (await open(home())).feed.view('year', NOW).total;
    kept.clear();
    const all = (await open(home({ edit }))).feed.view('year', NOW);
    near(all.total.cost, good.cost - hourOf(t).out['sensor.grid_cost']);
    near(all.total.gridIn, good.gridIn);
    assert.deepEqual(all.leftOut, ['2026-07-14']);
    // the counters alone: that day's hours are read, and only those
    kept.clear();
    const hass = home({ edit });
    const { feed } = await open(hass, { year: 'sources' });
    const y = feed.view('year', NOW);
    near(y.total.cost, all.total.cost);
    near(y.total.gridIn, all.total.gridIn);
    assert.deepEqual(y.leftOut, ['2026-07-14']);
    assert.equal(feed.loading('year'), false);
    assert.deepEqual(day(hass).map((c) => [(Date.parse(c.end_time) - Date.parse(c.start_time)) / HOUR, c.statistic_ids]), [[24, ['sensor.grid_cost', 'sensor.grid_in']]]);
});

test('(#1591) two import counters that jump in the same hour: that hour\'s money is taken out once', async () => {
    const prefs = { ...PREFS, energy_sources: [
        { type: 'grid', flow_from: [{ stat_energy_from: 'sensor.grid_in', stat_cost: 'sensor.grid_cost' }, { stat_energy_from: 'sensor.grid_in2', stat_cost: 'sensor.grid_cost2' }],
          flow_to: [{ stat_energy_to: 'sensor.grid_out', stat_compensation: 'sensor.grid_income' }] },
        ...PREFS.energy_sources.slice(1)] };
    const t = at('2026-02-11T10:00:00Z');
    const edit = (id, row) => {
        if (row.start !== t || !('change' in row)) return;
        if (id === 'sensor.grid_in' || id === 'sensor.grid_in2') row.change += 4800;
        if (id === 'sensor.grid_cost' || id === 'sensor.grid_cost2') row.change += 4800 * 0.31;
    };
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    const good = (await open(home({ prefs }))).feed.view('year', NOW).total;
    kept.clear();
    const all = (await open(home({ prefs, edit }))).feed.view('year', NOW);
    near(all.total.cost, good.cost - hourOf(t).out['sensor.grid_cost'] - hourOf(t).out['sensor.grid_cost2']);
    kept.clear();
    const y = (await open(home({ prefs, edit }), { year: 'sources' })).feed.view('year', NOW);
    near(y.total.cost, all.total.cost);
    assert.deepEqual([all.leftOut, y.leftOut], [['2026-02-11'], ['2026-02-11']]);
});

test('(#1591) a day whose cost no price explains gives no price to the hours that have none', async () => {
    // an hour that bought nothing takes its day's price: pick a sunny February noon
    let t = at('2026-02-01T11:00:00Z');
    while (!(hourOf(t).out['sensor.grid_in'] === 0 && hourOf(t).out['sensor.pv'] > 1)) t += DAY;
    const skip = (id, h) => id === SEM_PRICE && h < PRICED;
    const edit = (id, row) => { if (id === 'sensor.grid_cost' && row.start === t && 'change' in row) row.change -= 1806.91; };
    const base = (await open(home({ skip }))).feed.view('year', NOW).total;
    kept.clear();
    const y = (await open(home({ skip, edit }))).feed.view('year', NOW);
    assert.ok(Math.abs(y.total.cost - base.cost) < 1e-6, `${y.total.cost} ${base.cost}`);
    assert.ok(Math.abs(y.total.saved - base.saved) < 0.5, `${y.total.saved} ${base.saved}`);
    assert.ok(Math.abs(y.total.wouldCost - base.wouldCost) < 0.5, `${y.total.wouldCost} ${base.wouldCost}`);
    assert.deepEqual(y.leftOut, [zonedYmd(t, TZ)]);
});

test('(#1591) a smaller step inside a big day: the day rows and the hours agree, and the day gives no price', async () => {
    // a winter day that bought about 20 kWh, a step of 45 in an hour that bought under half a kWh
    let d0 = zonedDayStart(2026, 1, 1, TZ), small = null;
    for (;; d0 += DAY) {
        let kwh = 0; small = null;
        for (let h = d0; h < d0 + DAY; h += HOUR) { const o = hourOf(h).out; kwh += o['sensor.grid_in']; if (small === null && o['sensor.grid_in'] > 0.1 && o['sensor.grid_in'] < 0.5) small = h; }
        if (kwh > 18 && small !== null) break;
    }
    const edit = (id, row) => { if (id === 'sensor.grid_cost' && row.start === small && 'change' in row) row.change += 45; };
    const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} ${b}`);
    const good = (await open(home())).feed.view('year', NOW).total;
    kept.clear();
    const all = (await open(home({ edit }))).feed.view('year', NOW);
    near(all.total.cost, good.cost - hourOf(small).out['sensor.grid_cost']);
    kept.clear();
    const y = (await open(home({ edit }), { year: 'sources' })).feed.view('year', NOW);
    near(y.total.cost, all.total.cost);
    assert.deepEqual([all.leftOut, y.leftOut], [[zonedYmd(small, TZ)], [zonedYmd(small, TZ)]]);
    // hours without a stored price: that day's price does not carry the step
    kept.clear();
    const skip = (id, h) => id === SEM_PRICE && h < PRICED;
    const span = { start: d0, end: d0 + DAY };
    const base = (await open(home({ skip }))).feed.view(span, NOW).total;
    kept.clear();
    const priced = (await open(home({ skip, edit: (id, row) => { if (id === 'sensor.grid_cost' && row.start === small && 'change' in row) row.change -= 45; } }))).feed.view(span, NOW).total;
    assert.ok(Math.abs(priced.wouldCost - base.wouldCost) < 0.1 * base.wouldCost, `${priced.wouldCost} ${base.wouldCost}`);
    assert.ok(Math.abs(priced.saved - base.saved) < 0.1 * base.saved + 0.05, `${priced.saved} ${base.saved}`);
});
