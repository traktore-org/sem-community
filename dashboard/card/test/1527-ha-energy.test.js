/**
 * (#1527) The cards' energy numbers come from Home Assistant's own data:
 * the Energy settings, the counters' hour statistics and their state now.
 * Every function of util/ha-energy.js with fixed inputs; the websocket is
 * a recorded answer.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
    HOUR, sourcesOf, counterIds, priceIds, toKwh, priceFactor, liveTail, splitHour, balanceKwh, splitDay, plausibleRows, missingOf, hourTable,
    sharesOf, periodView, lifetimeOf, co2Factor, co2InUnit, recentStart, daysBetween, DAY_SIZE, loadEnergy, clearEnergyCache, EnergyFeed,
    SEM_PRICE, SEM_EXPORT_PRICE, SEM_CAR, SEM_CO2, CO2_FALLBACK_KG, FLOWS,
} from '../src/util/ha-energy.js';

const TZ = 'Europe/Zurich';
const DAY0 = Date.parse('2026-12-21T23:00:00Z');   // 22.12.2026 00:00 in Zurich
const near = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) <= eps, `${a} is not ${b}`);

const PREFS = {
    energy_sources: [
        { type: 'grid', stat_energy_from: 'sensor.grid_in', stat_energy_to: 'sensor.grid_out', stat_cost: null, stat_compensation: 'sensor.sold',
          entity_energy_price: 'sensor.spot', number_energy_price: null, entity_energy_price_export: null, number_energy_price_export: 0.08 },
        { type: 'solar', stat_energy_from: 'sensor.pv' },
        { type: 'battery', stat_energy_from: 'sensor.batt_out', stat_energy_to: 'sensor.batt_in', capacity: 10 },
    ],
    device_consumption: [{ stat_consumption: 'sensor.boiler_kwh', name: 'Boiler' }],
};
const INFO = { cost_sensors: { 'sensor.grid_in': 'sensor.grid_in_cost' } };

test('the Energy settings give the counters, the money statistics, the prices and the devices', () => {
    const s = sourcesOf(PREFS, INFO);
    assert.deepEqual(s.solar, ['sensor.pv']);
    assert.deepEqual(s.gridIn, ['sensor.grid_in']);
    assert.deepEqual(s.gridOut, ['sensor.grid_out']);
    assert.deepEqual(s.battIn, ['sensor.batt_in']);
    assert.deepEqual(s.battOut, ['sensor.batt_out']);
    // no cost statistic named: the cost sensor Home Assistant made for the counter
    assert.deepEqual(s.costIn, ['sensor.grid_in_cost']);
    assert.deepEqual(s.incomeOut, ['sensor.sold']);
    assert.deepEqual(s.priceIn, { entity: 'sensor.spot', number: null });
    assert.deepEqual(s.priceOut, { entity: '', number: 0.08 });
    assert.equal(s.capacity, 10);
    assert.deepEqual(s.devices, [{ stat: 'sensor.boiler_kwh', name: 'Boiler', includedIn: '' }]);
    assert.deepEqual(counterIds(s, [SEM_CAR], true).sort(), ['sensor.batt_in', 'sensor.batt_out', 'sensor.boiler_kwh', 'sensor.grid_in',
        'sensor.grid_in_cost', 'sensor.grid_out', 'sensor.pv', 'sensor.sold', SEM_CAR].sort());
    assert.ok(!counterIds(s).includes('sensor.boiler_kwh'), 'a device only when asked for');
    assert.deepEqual(priceIds(s), ['sensor.spot', SEM_PRICE, SEM_EXPORT_PRICE]);
});

test('the older grid shape, the battery per-direction counters and empty settings are read', () => {
    const s = sourcesOf({ energy_sources: [
        { type: 'grid', flow_from: [{ stat_energy_from: 'sensor.a', stat_cost: 'sensor.a_cost' }, { stat_energy_from: 'sensor.b' }],
          flow_to: [{ stat_energy_to: 'sensor.c', number_energy_price: 0.1 }] },
        { type: 'battery', stat_energy_from_grid: 'sensor.fg', stat_energy_from_solar: 'sensor.fs', stat_energy_to_grid: 'sensor.tg' },
    ] }, null);
    assert.deepEqual(s.gridIn, ['sensor.a', 'sensor.b']);
    // one of two import counters has no cost: Home Assistant's money is not the whole cost
    assert.deepEqual(s.costIn, []);
    assert.deepEqual(s.gridOut, ['sensor.c']);
    assert.equal(s.priceOut.number, 0.1);
    assert.deepEqual([s.battFromGrid, s.battFromSolar, s.battToGrid], [['sensor.fg'], ['sensor.fs'], ['sensor.tg']]);
    const none = sourcesOf(null, null);
    assert.deepEqual([none.solar, none.gridIn, none.devices], [[], [], []]);
    assert.deepEqual(missingOf(none, { solar: true, battery: true }), ['grid', 'solar', 'battery']);
    assert.deepEqual(missingOf(sourcesOf(PREFS, INFO), { solar: true, battery: true }), []);
    assert.deepEqual(missingOf(s, { battery: true }), ['battery']);   // no counter of what the battery gave
});

test('units: a counter in Wh or MWh reads in kWh, a price per MWh reads per kWh', () => {
    assert.equal(toKwh('1500', 'Wh'), 1.5);
    assert.equal(toKwh(2, 'MWh'), 2000);
    assert.equal(toKwh('3.2', undefined), 3.2);
    assert.ok(Number.isNaN(toKwh('unavailable', 'kWh')));
    assert.equal(priceFactor('EUR/MWh'), 0.001);
    assert.equal(priceFactor('CHF/kWh'), 1);
    assert.equal(priceFactor('€/Wh'), 1000);
    assert.equal(priceFactor(''), 1);
});

test('the running hour is the state now less the last row; a reset reads what it counted since', () => {
    near(liveTail(12.5, 12.0), 0.5);
    assert.equal(liveTail(0.4, 12.0), 0.4);      // below nine tenths: a reset
    assert.equal(liveTail(11.9, 12.0), 0);       // a small fall is a correction
    assert.equal(liveTail(NaN, 12.0), 0);
    assert.equal(liveTail(3, NaN), 0);
});

test('house use is the balance without the car; what an hour is short goes off its neighbours of the day', () => {
    near(balanceKwh({ solar: 3, gridIn: 1, battOut: 0.5, car: 2, gridOut: 0.4, battIn: 0.6 }), 1.5);
    const day = [{ solar: 1 }, { solar: 1, gridOut: 1.6 }, { solar: 1 }, { gridOut: 0.7 }];   // +1, −0.6, +1, −0.7
    splitDay(day);
    // −0.6 off the next hour, −0.7 off the hours before
    [0.7, 0, 0, 0].forEach((v, i) => near(day[i].house, v));
    const out = (k) => day.reduce((a, h) => a + h[k], 0);
    near(out('solar_home'), 0.7); near(out('solar_grid'), 2.3);
    // a day that is short as a whole reads 0
    const short = [{ gridIn: 0.2, car: 1 }];
    splitDay(short);
    assert.equal(short[0].house, 0); near(short[0].grid_ev, 0.2);
});

test('one hour splits in SEM\'s order: the sun serves house, car, battery, grid; the grid fills what is left', () => {
    const f = splitHour({ solar: 5, battOut: 0, gridIn: 1, house: 1.5, car: 3, battIn: 1, gridOut: 0.5 });
    // the grid cannot feed the grid: the sun made the 0.5 of export, the grid took its place in the house
    near(f.solar_home, 1); near(f.solar_ev, 3); near(f.solar_battery, 0.5); near(f.solar_grid, 0.5);
    near(f.grid_battery, 0.5); near(f.grid_home, 0.5); near(f.grid_ev, 0);
    const g = splitHour({ solar: 0, battOut: 2, gridIn: 1, house: 1, car: 1.5, battIn: 0, gridOut: 0.5 });
    // import and export in one hour: the battery made the export, the grid took its place in the house
    near(g.battery_home, 0.5); near(g.battery_ev, 1); near(g.battery_grid, 0.5); near(g.grid_home, 0.5); near(g.grid_ev, 0.5);
    assert.deepEqual(Object.keys(f).sort(), [...FLOWS].sort());
    // the battery cannot charge itself and the grid cannot feed the grid
    const z = splitHour({ solar: 0, battOut: 1, gridIn: 1, house: 0, car: 0, battIn: 1, gridOut: 1 });
    near(z.battery_grid, 1); near(z.grid_battery, 1);
});

test('the battery\'s own per-direction counters are taken as measured before the order splits the rest', () => {
    // 1 kWh from the grid into the battery while the sun covers the house: the order alone would say sun → battery
    const f = splitHour({ solar: 2, battOut: 0, gridIn: 1, house: 1, car: 0, battIn: 1, gridOut: 1, fromGrid: 1, fromSolar: 0 });
    near(f.grid_battery, 1); near(f.solar_battery, 0); near(f.solar_home, 1); near(f.solar_grid, 1);
    const sold = splitHour({ solar: 1, battOut: 1, gridIn: 0, house: 1, car: 0, battIn: 0, gridOut: 1, toGrid: 1 });
    near(sold.battery_grid, 1); near(sold.solar_home, 1); near(sold.solar_grid, 0);
});

// ── a day of rows ──

const row = (h, c, s) => ({ t: DAY0 + h * HOUR, c, s });
/** 22.12.: night import, a sunny noon that fills the battery and the car, an evening on the battery. */
function dayData(o = {}) {
    const rows = {
        'sensor.grid_in': [{ t: DAY0 - HOUR, c: 0.3, s: 1000 }, row(0, 0.5, 1000.5), row(1, 0.5, 1001), row(12, 0, 1001), row(18, 0.2, 1001.2)],
        'sensor.grid_out': [row(11, 0.4, 50.4), row(12, 1.0, 51.4)],
        'sensor.pv': [row(11, 3.0, 503), row(12, 5.0, 508)],
        'sensor.batt_in': [row(11, 1.0, 201), row(12, 1.0, 202)],
        'sensor.batt_out': [row(18, 1.5, 301.5)],
        [SEM_CAR]: [row(12, 2.0, 2.0)],
        'sensor.grid_in_cost': [row(0, 0.10, 10.1), row(1, 0.10, 10.2), row(18, 0.08, 10.28)],
        'sensor.sold': [row(11, 0.032, 4.032), row(12, 0.08, 4.112)],
        'sensor.boiler_kwh': [row(12, 0.8, 90.8)],
    };
    const prices = { 'sensor.spot': [{ t: DAY0, m: 0.20 }, { t: DAY0 + 11 * HOUR, m: 0.30 }, { t: DAY0 + 18 * HOUR, m: 0.40 }] };
    return { sources: sourcesOf(o.prefs || PREFS, INFO), car: [SEM_CAR], rows, prices, life: o.life || null, startMs: DAY0, tz: TZ, at: DAY0 + 19 * HOUR };
}
const NOW = DAY0 + 19 * HOUR + 30 * 60e3;   // 19:30
const st = (state, unit, extra = {}) => ({ state: String(state), attributes: { unit_of_measurement: unit, ...extra } });
const STATES = {
    'sensor.grid_in': st(1001.5, 'kWh'), 'sensor.grid_out': st(51.4, 'kWh'), 'sensor.pv': st(508000, 'Wh'),
    'sensor.batt_in': st(202, 'kWh'), 'sensor.batt_out': st(302.0, 'kWh'), [SEM_CAR]: st(2.0, 'kWh'),
    'sensor.grid_in_cost': st(10.4, 'CHF'), 'sensor.sold': st(4.112, 'CHF'), 'sensor.boiler_kwh': st(91.0, 'kWh'),
    'sensor.spot': st(0.40, 'CHF/kWh'),
};

test('every hour holds the counters, the house and the flows; the running hour is live', () => {
    const t = hourTable(dayData(), STATES, NOW, { solar: true, battery: true });
    assert.equal(t.t0, DAY0);
    assert.equal(t.hours.length, 20);
    assert.deepEqual(t.missing, []);
    const noon = t.hours[12];
    // 5 sun + 0 grid − 2 car − 1 export − 1 battery = 1 for the house
    near(noon.house, 1); near(noon.solar_home, 1); near(noon.solar_ev, 2); near(noon.solar_battery, 1); near(noon.solar_grid, 1);
    const eve = t.hours[18];
    near(eve.house, 1.7); near(eve.battery_home, 1.5); near(eve.grid_home, 0.2);
    // 19:00–19:30 has no row yet: the grid counter reads 1001.5 against 1001.2, the battery 302.0 against 301.5
    const live = t.hours[19];
    near(live.gridIn, 0.3); near(live.battOut, 0.5); near(live.house, 0.8);
    near(live.costHa, 0.12, 1e-9);
    near(t.devices['sensor.boiler_kwh'][19], 0.2);
    // the hour before the day is read for its last state only
    near(t.hours[0].gridIn, 0.5);
});

test('a day view sums the hours: kWh per source, house, flows, money, shares and CO2', () => {
    const t = hourTable(dayData(), STATES, NOW, { solar: true, battery: true });
    const v = periodView(t, 'day', NOW, { tz: TZ, co2: 0.128 });
    assert.equal(v.buckets.n, 24);
    near(v.total.solar, 8); near(v.total.gridIn, 1.5); near(v.total.gridOut, 1.4);
    near(v.total.battIn, 2); near(v.total.battOut, 2); near(v.total.car, 2);
    // 8 + 1.5 + 2 − 2 − 1.4 − 2
    near(v.total.house, 6.1);
    near(v.total.solar_home, 2.6); near(v.total.solar_ev, 2); near(v.total.solar_battery, 2); near(v.total.solar_grid, 1.4);
    near(v.total.battery_home, 2); near(v.total.grid_home, 1.5);
    // every source is spent and the house is served
    near(v.total.solar_home + v.total.battery_home + v.total.grid_home, v.total.house);
    // Home Assistant's own money: 0.10 + 0.10 + 0.08 and the live 0.12; sold 0.032 + 0.08
    near(v.total.cost, 0.40); near(v.total.income, 0.112);
    assert.deepEqual(v.moneyFromHa, { cost: true, income: true });
    // the sun saved 1.6 kWh at 0.30 (11:00), 3 kWh at 0.30 (12:00); the battery 1.5 and 0.5 kWh at 0.40
    near(v.total.saved, 4.6 * 0.30); near(v.total.battSaved, 2.0 * 0.40);
    // self-use (8 − 1.4) / 8, own supply (2.6 + 2 + 2) / 8.1
    assert.equal(v.shares.selfUse, 82.5);
    assert.equal(v.shares.ownSupply, 81.5);
    near(v.co2, 6.6 * 0.128);
    near(v.devices['sensor.boiler_kwh'], 1.0);
    near(v.avgPaid, 0.40 / 1.5);
    assert.equal(v.series.solar[12], 5);
    assert.equal(v.series.solar[20], null);        // an hour that has not come
    assert.equal(v.series.house[19] > 0, true);
});

test('without Home Assistant\'s cost statistics the hour\'s kWh at the hour\'s price is the cost', () => {
    const prefs = JSON.parse(JSON.stringify(PREFS));
    prefs.energy_sources[0].stat_compensation = null;
    const data = dayData({ prefs });
    data.sources = sourcesOf(prefs, null);
    const v = periodView(hourTable(data, STATES, NOW, { solar: true, battery: true }), 'day', NOW, { tz: TZ });
    assert.deepEqual(v.moneyFromHa, { cost: false, income: false });
    // 0.5 + 0.5 at 0.20, 0.2 at 0.40 and the live 0.3 at 0.40; the export at the fixed 0.08
    near(v.total.cost, 0.2 + 0.08 + 0.12); near(v.total.income, 1.4 * 0.08);
});

test('a source the Energy settings lack has no number, and the balance says nothing', () => {
    const prefs = { energy_sources: [PREFS.energy_sources[0]] };   // the grid only
    const data = dayData({ prefs });
    data.sources = sourcesOf(prefs, INFO);
    const t = hourTable(data, STATES, NOW, { solar: true, battery: true });
    assert.deepEqual(t.missing, ['solar', 'battery']);
    const v = periodView(t, 'day', NOW, { tz: TZ });
    assert.equal(v.total.solar, null); assert.equal(v.total.battIn, null);
    assert.equal(v.total.house, null); assert.equal(v.total.solar_home, null); assert.equal(v.total.saved, null);
    assert.equal(v.shares, null); assert.equal(v.co2, null);
    near(v.total.gridIn, 1.5); near(v.total.cost, 0.40);        // what Home Assistant has still shows
    // a home with no solar and no battery is whole with the grid alone
    const plain = periodView(hourTable(data, STATES, NOW, {}), 'day', NOW, { tz: TZ });
    // the day's balance: 1.5 in, 1.4 out and 2 for the car leave nothing for the house
    near(plain.total.house, 0);
    assert.equal(plain.shares.selfUse, 0);
    // no settings at all
    const none = dayData();
    none.sources = sourcesOf(null, null);
    const nv = periodView(hourTable(none, STATES, NOW, { solar: true }), 'day', NOW, { tz: TZ });
    assert.equal(nv.total.gridIn, null); assert.equal(nv.total.cost, null); assert.equal(nv.total.house, null);
    assert.deepEqual(nv.missing, ['grid', 'solar']);
});

test('the price: the settings\' entity, SEM\'s own sensor behind it, the fixed number last; a gap keeps the hour before', () => {
    const data = dayData();
    const t = hourTable(data, STATES, NOW, {});
    assert.equal(t.hours[5].price, 0.20);     // carried from 00:00
    assert.equal(t.hours[12].price, 0.30);
    assert.equal(t.hours[19].price, 0.40);
    assert.equal(t.hours[3].priceOut, 0.08);  // the fixed export price
    // an entity without statistics: SEM's price sensor, per MWh here
    data.prices = { [SEM_PRICE]: [{ t: DAY0, m: 250 }] };
    const t2 = hourTable(data, { ...STATES, [SEM_PRICE]: st(300, 'CHF/MWh') }, NOW, {});
    near(t2.hours[4].price, 0.25); near(t2.hours[19].price, 0.30);
    // no recorded price: Home Assistant's cost still is there
    data.prices = {};
    const src = (cost) => sourcesOf({ energy_sources: [{ type: 'grid', stat_energy_from: 'sensor.grid_in', stat_cost: cost }] }, null);
    const t3 = hourTable({ ...data, sources: src('sensor.grid_in_cost') }, { 'sensor.grid_in': st(1001.5, 'kWh') }, NOW, {});
    const v3 = periodView(t3, 'day', NOW, { tz: TZ });
    assert.equal(v3.total.income, null);
    near(v3.total.cost, 0.28);
    // no cost either: nothing is known
    const v4 = periodView(hourTable({ ...data, sources: src(null) }, {}, NOW, {}), 'day', NOW, { tz: TZ });
    assert.deepEqual([v4.total.saved, v4.total.battSaved, v4.total.wouldCost, v4.total.cost], [null, null, null, null]);
});

test('a grid charge is bought energy: it is taken off the battery\'s savings and off the own supply', () => {
    const rows = {
        'sensor.grid_in': [{ t: DAY0 - HOUR, c: 0, s: 0 }, row(2, 2.0, 2.0), row(18, 0.0, 2.0)],
        'sensor.batt_in': [row(2, 2.0, 2.0)],
        'sensor.batt_out': [row(18, 1.0, 1.0)],
    };
    const src = sourcesOf({ energy_sources: [
        { type: 'grid', stat_energy_from: 'sensor.grid_in', number_energy_price: null, entity_energy_price: 'sensor.spot' },
        { type: 'battery', stat_energy_from: 'sensor.batt_out', stat_energy_to: 'sensor.batt_in' }] }, null);
    const data = { sources: src, car: [], rows, prices: { 'sensor.spot': [{ t: DAY0, m: 0.10 }, { t: DAY0 + 18 * HOUR, m: 0.40 }] }, startMs: DAY0, at: NOW };
    const v = periodView(hourTable(data, {}, NOW, { battery: true }), 'day', NOW, { tz: TZ });
    near(v.total.grid_battery, 2); near(v.total.battery_home, 1); near(v.total.batteryBought, 1);
    // 1 kWh at 0.40 less the 2 kWh bought at 0.10
    near(v.total.battSaved, 0.2);
    assert.equal(v.shares.ownSupply, 0);
    near(v.total.wouldCost - v.total.cost, v.total.saved + v.total.battSaved);
});

test('the shares follow SEM\'s rules: a battery sale is not the sun\'s export', () => {
    const s = sharesOf({ solar: 10, gridOut: 4, battery_grid: 1, solar_home: 5, solar_ev: 1, battery_home: 2, battery_ev: 0, grid_home: 2, grid_ev: 0, batteryBought: 0.5 });
    assert.equal(s.selfUse, 70);
    assert.equal(s.ownSupply, 75);
    near(s.solarUsed, 7);
    assert.deepEqual(sharesOf({ solar: 0, gridOut: 0 }), { selfUse: 0, ownSupply: 0, solarUsed: 0 });
});

test('month and year views are slices of the same hours, bucketed by day and by month', () => {
    const data = dayData();
    data.startMs = Date.parse('2025-12-31T23:00:00Z');
    data.rows['sensor.pv'] = [{ t: Date.parse('2026-06-15T10:00:00Z'), c: 40, s: 300 }, { t: Date.parse('2026-12-05T11:00:00Z'), c: 6, s: 500 }, ...data.rows['sensor.pv']];
    const t = hourTable(data, STATES, NOW, { solar: true, battery: true });
    const month = periodView(t, 'month', NOW, { tz: TZ });
    assert.equal(month.buckets.n, 31);
    near(month.series.solar[4], 6); near(month.series.solar[21], 8); near(month.total.solar, 14);
    const year = periodView(t, 'year', NOW, { tz: TZ });
    assert.equal(year.buckets.n, 12);
    near(year.series.solar[5], 40); near(year.series.solar[11], 14); near(year.total.solar, 54);
    const span = periodView(t, { start: DAY0 + 11 * HOUR, end: DAY0 + 13 * HOUR }, NOW, { tz: TZ });
    near(span.total.solar, 8); near(span.total.gridOut, 1.4);
    // the days always read again: from the Monday seven days back or earlier (22.12.2026 is a Tuesday)
    assert.equal(recentStart(NOW, TZ), Date.parse('2026-12-13T23:00:00Z'));
    assert.equal(recentStart(Date.parse('2027-01-02T12:00:00Z'), TZ), Date.parse('2026-12-20T23:00:00Z'));
    // a clock change does not shift a day
    const change = daysBetween(Date.parse('2026-10-23T22:00:00Z'), Date.parse('2026-10-26T23:00:00Z'), TZ);
    assert.deepEqual(change.map((d) => [d.ymd, (d.end - d.start) / HOUR]), [['2026-10-24', 24], ['2026-10-25', 25], ['2026-10-26', 24]]);
});

test('lifetime: what the statistics hold, or the reading of a counter that only rises when that is more', () => {
    const data = dayData({ life: { 'sensor.pv': 900, 'sensor.grid_out': 300 } });
    const life = lifetimeOf(data, { 'sensor.pv': st(12000, 'kWh', { state_class: 'total_increasing' }), 'sensor.grid_out': st(20, 'kWh', { state_class: 'total' }) });
    near(life.solar, 12000); near(life.gridOut, 300); near(life.solarUsed, 11700);
    assert.equal(lifetimeOf(dayData(), STATES), null);
});

test('CO2: the kg per kWh SEM shows today, the fixed average without it, in the unit the sensor shows', () => {
    assert.equal(co2Factor({}), CO2_FALLBACK_KG);
    // a month or a year never takes today's grid mix
    assert.equal(co2Factor({ [SEM_CO2]: st(1, 'kg', { co2_kg_per_kwh_today: 0.05, co2_kg_per_kwh: 0.07, co2_fallback_kg_per_kwh: 0.13 }) }, false), 0.13);
    assert.equal(co2Factor({ [SEM_CO2]: st(1, 'kg', { co2_kg_per_kwh_today: 0.05 }) }, false), CO2_FALLBACK_KG);
    assert.equal(co2Factor({ [SEM_CO2]: st(1, 'kg', { co2_kg_per_kwh_today: 0.2, co2_kg_per_kwh: 0.3 }) }), 0.2);
    assert.equal(co2Factor({ [SEM_CO2]: st(1, 'kg', { co2_kg_per_kwh_today: null, co2_kg_per_kwh: 0.3 }) }), 0.3);
    assert.equal(co2InUnit(2, 'g'), 2000);
    assert.equal(co2InUnit(2, 'kg'), 2);
    assert.equal(co2InUnit(null, 'kg'), null);
});

// ── the one fetch ──

function fakeHass(o = {}) {
    const calls = [];
    const hass = {
        states: STATES, language: 'en', config: { time_zone: TZ, currency: 'CHF' }, calls,
        callWS: async (msg) => {
            calls.push(msg);
            if (o.fail) throw new Error('refused');
            if (msg.type === 'energy/get_prefs') { if (o.noPrefs) { const e = new Error('No prefs'); e.code = 'not_found'; throw e; } return PREFS; }
            if (msg.type === 'energy/info') return INFO;
            const d = dayData();
            const out = {};
            const from = Date.parse(msg.start_time);
            for (const id of msg.statistic_ids) {
                const list = msg.types.includes('mean') ? (d.prices[id] || []).map((r) => ({ start: r.t, mean: r.m }))
                    : (d.rows[id] || []).map((r) => ({ start: r.t, change: r.c, state: r.s }));
                out[id] = list.filter((r) => r.start >= from);
            }
            return out;
        },
    };
    return hass;
}

test('one load: the settings, the hours and the prices; states only from yesterday on; a second load inside five minutes asks nothing', async () => {
    clearEnergyCache();
    const hass = fakeHass();
    const data = await loadEnergy(hass, { span: 'month', car: [SEM_CAR], now: NOW });
    // the hours before the price sensor began ask once for what was paid per day
    const days = hass.calls.filter((c) => c.period === 'day');
    assert.deepEqual(days.map((c) => c.statistic_ids), [['sensor.grid_in', 'sensor.grid_in_cost']]);
    const stats = hass.calls.filter((c) => c.period === 'hour');
    assert.deepEqual(hass.calls.slice(0, 2).map((c) => c.type), ['energy/get_prefs', 'energy/info']);
    assert.deepEqual(stats.map((c) => c.types), [['change'], ['change', 'state'], ['change', 'state'], ['mean']]);
    assert.deepEqual(stats[1].statistic_ids, [SEM_CAR]);   // the car's hours need its reading
    assert.ok(stats.every((c) => c.period === 'hour' && c.units.energy === 'kWh'));
    const monday = Date.parse('2026-12-13T23:00:00Z'), yesterday = DAY0 - 24 * HOUR;
    assert.deepEqual(stats.map((c) => Date.parse(c.start_time)), [monday - 48 * HOUR, monday - 48 * HOUR, yesterday, monday - 48 * HOUR]);
    assert.equal(Date.parse(stats[0].end_time), yesterday);
    assert.equal(data.rows['sensor.pv'].length, 2);
    const n = hass.calls.length;
    await loadEnergy(hass, { span: 'month', car: [SEM_CAR], now: NOW + 60e3 });
    // a screen that shows only today takes what is there
    await loadEnergy(hass, { span: 'day', car: [SEM_CAR], now: NOW + 60e3 });
    assert.equal(hass.calls.length, n);
    // after five minutes: only the hours since the last row
    const again = await loadEnergy(hass, { span: 'month', car: [SEM_CAR], now: NOW + 6 * 60e3 });
    const later = hass.calls.slice(n).filter((c) => c.type.startsWith('recorder/'));
    assert.deepEqual(later.map((c) => Date.parse(c.start_time)), [DAY0 + 18 * HOUR, DAY0 + 18 * HOUR]);
    assert.equal(again.rows['sensor.grid_in'].length, 5);          // merged, no row twice
    // the plan and the devices screen alone: yesterday and today
    clearEnergyCache();
    const small = fakeHass();
    await loadEnergy(small, { span: 'day', car: [SEM_CAR], now: NOW });
    assert.ok(small.calls.filter((c) => c.period === 'hour').every((c) => Date.parse(c.start_time) >= yesterday));
});

test('a card\'s feed: one load however often hass is set, a view when it came, "failed" when Home Assistant refuses', async () => {
    clearEnergyCache();
    const hass = fakeHass();
    let changed = 0;
    const feed = new EnergyFeed(() => { changed += 1; });
    assert.equal(feed.view('day'), null);
    for (let i = 0; i < 5; i++) feed.want(hass, { span: 'day', now: NOW, expect: { solar: true, battery: true } });
    assert.equal(feed.status, 'loading');
    await new Promise((r) => setTimeout(r, 5));
    assert.equal(changed, 1);
    assert.equal(feed.status, 'ok');
    const n = hass.calls.length;
    for (let i = 0; i < 5; i++) feed.want(hass, { span: 'day', now: NOW + 1000, expect: { solar: true, battery: true } });
    assert.equal(hass.calls.length, n);
    const v = feed.view('day', NOW);
    near(v.total.solar, 8);
    assert.equal(feed.view('day', NOW), v);                         // worked out once
    assert.ok(feed.ids().includes('sensor.pv'));
    // a counter moved: the running hour follows, with no fetch
    hass.states = { ...STATES, 'sensor.grid_in': st(1002.5, 'kWh') };
    feed.want(hass, { span: 'day', now: NOW + 2000, expect: { solar: true, battery: true } });
    near(feed.view('day', NOW).total.gridIn, 2.5);
    assert.equal(hass.calls.length, n);
    assert.deepEqual(feed.missing(), []);

    clearEnergyCache();
    const bad = new EnergyFeed();
    bad.want(fakeHass({ fail: true }), { span: 'day', now: NOW });
    await new Promise((r) => setTimeout(r, 5));
    assert.equal(bad.status, 'failed');
    assert.equal(bad.view('day', NOW), null);

    // no Energy settings is an answer, not a failure
    clearEnergyCache();
    const empty = new EnergyFeed();
    empty.want(fakeHass({ noPrefs: true }), { span: 'day', now: NOW, expect: { solar: true } });
    await new Promise((r) => setTimeout(r, 5));
    assert.equal(empty.status, 'ok');
    assert.deepEqual(empty.missing(), ['grid', 'solar']);
    assert.equal(empty.view('day', NOW).total.house, null);
});
