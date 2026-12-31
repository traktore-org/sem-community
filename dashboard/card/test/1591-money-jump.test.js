/**
 * (#1591) Money that its kWh cannot have cost is no reading.
 *
 * The Money tab's year showed July "bought −1,806.91 PLN" on about 190 kWh,
 * and the year "5.57 PLN paid". Home Assistant's own July grid cost was below
 * 0 too: its cost statistic held a step no price explains, in hours whose kWh
 * looked normal. The card took every money step as it came, while it left out
 * every kWh step no home can have. Now an hour whose money is more than its
 * kWh can cost at 100 times the statistic's usual price is left out the same
 * way, and its day is named.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { HOUR, MONEY_MAX_TIMES, dayMoneyFits, hourTable, moneyFits, periodView, sourcesOf, usualPrice } from '../src/util/ha-energy.js';
import { zonedDayStart } from '../src/util/time-zone.js';

const TZ = 'Europe/Warsaw';
const JULY = zonedDayStart(2026, 6, 1, TZ), AUGUST = zonedDayStart(2026, 7, 1, TZ);
const near = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} ${b}`);
const hourOfDay = (t) => Math.round((t - zonedDayStart(2026, 6, 1, TZ)) / HOUR) % 24;
/** The hour that starts at `t`: imports at night, little by day, a cheap grid charge at noon at a price below 0. */
function hourOf(t) {
    const h = hourOfDay(t);
    const night = h < 6 || h >= 20, noon = h === 12 || h === 13, sun = h >= 8 && h < 18;
    const gridIn = night ? 0.3 : (noon ? 0.5 : 0.2);
    const price = night ? 0.6 : (noon ? -0.2 : 0.05);
    const pv = sun ? 3 : 0, gridOut = sun && !noon ? 2 : 0;
    return { 'sensor.grid_in': gridIn, 'sensor.grid_cost': gridIn * price, 'sensor.pv': pv, 'sensor.grid_out': gridOut, 'sensor.grid_income': gridOut * 0.3 };
}
const PREFS = { energy_sources: [
    { type: 'grid', stat_energy_from: 'sensor.grid_in', stat_cost: 'sensor.grid_cost', stat_energy_to: 'sensor.grid_out', stat_compensation: 'sensor.grid_income', number_energy_price: 0.4 },
    { type: 'solar', stat_energy_from: 'sensor.pv' }] };
const JUMP = zonedDayStart(2026, 6, 14, TZ) + 13 * HOUR;
/** July's hours as Home Assistant's statistics hold them; `edit(id, t, change)` gives what a row holds instead. */
function july(edit = (_id, _t, c) => c) {
    const rows = {};
    for (let t = JULY; t < AUGUST; t += HOUR) {
        for (const [id, c] of Object.entries(hourOf(t))) (rows[id] = rows[id] || []).push({ t, c: edit(id, t, c), s: NaN });
    }
    return { sources: sourcesOf(PREFS, null), car: [], rows, prices: {}, startMs: JULY, endMs: AUGUST - 1, tz: TZ, closed: true };
}
const table = (data) => hourTable(data, {}, AUGUST - 1, { solar: true });
const month = (t) => periodView(t, { start: JULY, end: AUGUST }, AUGUST - 1, { tz: TZ });
const sum = (id, skip = []) => { let s = 0; for (let t = JULY; t < AUGUST; t += HOUR) if (!skip.includes(t)) s += hourOf(t)[id]; return s; };

test('the usual price: money per kWh over the rows that moved money and at least 0.1 kWh, without the steps that do not fit, however many', () => {
    near(usualPrice([[0.6, 1], [0.1, 0.5], [-0.4, 2], [5, 0.05], [0, 3]]), 1.1 / 3.5);   // the small row and the row with no money say nothing
    near(usualPrice([[1, 1], [2, 1], [3, 1], [40, 1]]), 46 / 4);                          // 40 fits at 11.5
    // a broken step does not lift the price it is judged by: 0.3 per kWh, not 18
    const rows = Array.from({ length: 100 }, () => [0.3, 1]);
    near(usualPrice([...rows, [-1806.91, 0.5]]), 0.3);
    // nor do two in a small table hide each other
    near(usualPrice([...rows.slice(0, 30), [-1806.91, 0.5], [-1806.91, 0.5]]), 0.3);
    assert.equal(usualPrice([[1, 1], [2, 1]]), null);                                      // too few to tell
    assert.equal(usualPrice([]), null);
});

test('money fits when its kWh, at least one, can have cost it at 100 times the usual price', () => {
    assert.equal(moneyFits(-1806.91, 0.5, 0.33), false);
    assert.equal(moneyFits(32.9, 0.2, 0.33), true);                   // up to 100 times on one kWh
    assert.equal(moneyFits(33.1, 0.2, 0.33), false);
    assert.equal(moneyFits(-1806.91, 0.5, null), true);               // no usual price: nothing is judged
    assert.equal(MONEY_MAX_TIMES, 100);
    // a day row is believed within one hour's bound of its kWh at the usual price
    assert.equal(dayMoneyFits(30 * 0.33 + 32, 30, 0.33), true);
    assert.equal(dayMoneyFits(30 * 0.33 + 34, 30, 0.33), false);
    assert.equal(dayMoneyFits(30 * 0.33 - 34, 30, 0.33), false);
    assert.equal(dayMoneyFits(-1806.91, 6, null), true);
});

test('July with a cost step no price explains: that hour has no cost, the rest of the month stands, its day is named', () => {
    const t = table(july((id, at, c) => (id === 'sensor.grid_cost' && at === JUMP ? c - 1806.91 : c)));
    const j = t.hours[Math.round((JUMP - t.t0) / HOUR)];
    assert.equal(j.cost, null);
    assert.ok(j.jump.has('cost'));
    // the hour's kWh, house and flows are not touched
    near(j.gridIn, 0.5); assert.equal(typeof j.house, 'number'); assert.equal(typeof j.solar_home, 'number');
    // its savings are not priced at −3,600 per kWh: the hour takes the fixed price
    near(j.saved, (j.solar_home + j.solar_ev) * 0.4);
    const v = month(t);
    near(v.total.cost, sum('sensor.grid_cost', [JUMP]));
    assert.ok(v.total.cost > 0, `${v.total.cost}`);
    assert.deepEqual(v.leftOut, ['2026-07-14']);
    near(v.total.income, sum('sensor.grid_income'));
    near(v.total.gridIn, sum('sensor.grid_in'));
    // the price paid per kWh: that hour's money and its kWh both stay out
    near(v.avgPaid, sum('sensor.grid_cost', [JUMP]) / (sum('sensor.grid_in') - 0.5));
});

test('the same for what the export earned', () => {
    const v = month(table(july((id, at, c) => (id === 'sensor.grid_income' && at === JUMP - 2 * HOUR ? c + 2000 : c))));
    near(v.total.income, sum('sensor.grid_income', [JUMP - 2 * HOUR]));
    near(v.total.cost, sum('sensor.grid_cost'));
    assert.deepEqual(v.leftOut, ['2026-07-14']);
});

test('real money stays: prices below 0, a spike, a cost sensor that books once a day', () => {
    const plain = month(table(july()));
    near(plain.total.cost, sum('sensor.grid_cost'));
    assert.deepEqual(plain.leftOut, []);
    // one night hour at 30 per kWh, an EV night at 10 per kWh for 11 kWh
    const spike = july((id, at, c) => {
        if (at === JUMP - 13 * HOUR + 2 * HOUR) return id === 'sensor.grid_cost' ? 0.3 * 30 : c;
        if (at === JUMP + 9 * HOUR) return id === 'sensor.grid_in' ? 11 : (id === 'sensor.grid_cost' ? 110 : c);
        return c;
    });
    const s = month(table(spike));
    assert.deepEqual(s.leftOut, []);
    near(s.total.cost, sum('sensor.grid_cost', [JUMP - 11 * HOUR, JUMP + 9 * HOUR]) + 9 + 110);
    // all of a day's money in its last hour
    const daily = july();
    const byDay = new Map();
    for (const r of daily.rows['sensor.grid_cost']) { const d = Math.floor((r.t - JULY) / (24 * HOUR)); byDay.set(d, (byDay.get(d) || 0) + r.c); }
    daily.rows['sensor.grid_cost'] = daily.rows['sensor.grid_cost'].map((r) => {
        const d = Math.floor((r.t - JULY) / (24 * HOUR));
        return { ...r, c: hourOfDay(r.t) === 23 ? byDay.get(d) : 0 };
    });
    const once = month(table(daily));
    assert.deepEqual(once.leftOut, []);
    near(once.total.cost, sum('sensor.grid_cost'));
});

test('a counter that jumps still takes its hour\'s money with it', () => {
    const v = month(table(july((id, at, c) => (id === 'sensor.grid_in' && at === JUMP ? c + 4800 : c))));
    near(v.total.cost, sum('sensor.grid_cost', [JUMP]));
    assert.deepEqual(v.leftOut, ['2026-07-14']);
});

test('a spot tariff on windy weeks: dear hours that are rare stay', () => {
    // most hours a few hundredths of a cent, two dear hours every third day at 150 times that
    const rows = { 'sensor.grid_in': [], 'sensor.grid_cost': [], 'sensor.pv': [], 'sensor.grid_out': [], 'sensor.grid_income': [] };
    let real = 0;
    for (let t = JULY; t < AUGUST; t += HOUR) {
        const h = hourOfDay(t), day = Math.floor((t - JULY) / (24 * HOUR));
        let price = (h * 7 + day * 3) % 5 === 0 ? -0.0004 : 0.0006 + 0.0002 * ((h + day) % 4);
        if ((h === 8 || h === 18) && day % 3 === 0) price = 0.12;
        real += 1.2 * price;
        rows['sensor.grid_in'].push({ t, c: 1.2, s: NaN }); rows['sensor.grid_cost'].push({ t, c: 1.2 * price, s: NaN });
        for (const id of ['sensor.pv', 'sensor.grid_out', 'sensor.grid_income']) rows[id].push({ t, c: 0, s: NaN });
    }
    const v = month(table({ ...july(), rows }));
    near(v.total.cost, real);
    assert.deepEqual(v.leftOut, []);
});
