/**
 * (#1527) The screens show Home Assistant's numbers: kWh, money, shares and
 * CO2 come from util/ha-energy.js, not from a counted SEM sensor. While the
 * data loads a row shows what it showed for "no value yet"; when the Energy
 * settings lack a counter, one line per screen says where to set it up.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { mount, S, text, giveEnergy } from './card-harness.js';

const W = { unit_of_measurement: 'W' };
const STATES = {
    'sensor.sem_solar_power': S(1200, W), 'sensor.sem_grid_power': S(-300, W), 'sensor.sem_battery_power': S(400, W),
    'sensor.sem_home_consumption_power': S(900, W), 'sensor.sem_battery_soc': S(60),
    'sensor.sem_forecast_today_kwh': S(10), 'sensor.sem_daily_ev_energy': S(3.3),
    'sensor.sem_daily_co2_avoided': S(9.9, { unit_of_measurement: 'kg', co2_kg_per_kwh_today: 0.128 }),
    // counted SEM sensors of an older version: no screen may read them
    'sensor.sem_daily_solar_energy': S(77.1), 'sensor.sem_daily_home_energy': S(77.2), 'sensor.sem_daily_costs': S(77.3),
    'sensor.sem_daily_savings': S(77.4), 'sensor.sem_self_consumption_rate': S(77.5), 'sensor.sem_autarky_rate': S(77.6),
    'sensor.sem_daily_grid_import_energy': S(77.7), 'sensor.sem_monthly_costs': S(77.8), 'sensor.sem_yearly_savings': S(77.9),
    'sensor.sem_daily_battery_charge_energy': S(77.1), 'sensor.sem_lifetime_co2_avoided': S(7700),
};
const DAY = { total: { solar: 8.4, gridIn: 1.5, gridOut: 1.4, battIn: 2.1, battOut: 1.9, house: 6.2, cost: 0.41, income: 0.11, saved: 1.38, battSaved: 0.8,
                       solar_home: 2.6, battery_home: 2.0, grid_home: 1.6, solar_battery: 2.1, grid_battery: 0, solar_grid: 1.4, battery_grid: 0 },
              shares: { selfUse: 82.5, ownSupply: 81.5 }, co2: 0.845,
              series: { solar_home: [2.6], battery_home: [2.0], grid_home: [1.6], cost: [0.41], saved: [1.38], battSaved: [0.8], solar: [8.4] } };
const MONTH = { total: { solar: 120.4, cost: 59.27, saved: 14.29, battSaved: 8.43 } };
const YEAR = { total: { solar: 4321, saved: 800, battSaved: 200 }, co2: 400 };
const VIEWS = { day: DAY, month: MONTH, year: YEAR };
const LIFE = { solarUsed: 10000 };

test('Now: the day list, the tiles, the money and the CO2 row read Home Assistant\'s numbers', () => {
    const el = giveEnergy(mount('sem-next-now-card', STATES), VIEWS, { span: 'month', lifetime: LIFE });
    const out = [el._ioList(), el._todayTiles(), el._moneySec(), el._signals()].map(text).join('\n');
    assert.doesNotMatch(out, /77[.,]\d|7700/, 'a counted SEM sensor is still read');
    for (const n of ['8.4', '6.2', '1.5', '0.41', '0.11', '2.6', '59.27']) assert.ok(out.includes(n), n);
    assert.match(text(el._moneySec()), /2\.18/);            // saved: 1.38 from the sun + 0.80 from the battery
    assert.match(text(el._signals()), /0\.8 kg/);           // 0.845 kg, one decimal
    assert.deepEqual([el._co2().life, Math.round(el._co2().trees)], [1280, 58]);   // 10 000 kWh × 0.128; 22 kg a tree
    // the car is SEM's own
    assert.ok(text(el._todayTiles()).includes('3.3'));
    assert.equal(el._energyNeeds().span, 'month');
});

test('Insights: period totals, the house by source, both shares, the solar tiles and the year\'s savings', () => {
    const el = giveEnergy(mount('sem-next-insights-card', STATES), VIEWS, { lifetime: LIFE });
    assert.equal(el._pt('house'), 6.2);
    assert.equal(el._pt('cost'), 0.41);
    assert.equal(el._pt('car'), 3.3);                       // today: SEM's own car day
    assert.equal(el._flowValue('solar', 'home'), 2.6);
    assert.equal(el._flowValue('solar', 'ev'), null);       // the car by source is SEM's sensor, absent here
    const out = [el._energyTab(), el._moneyTab()].map(text).join('\n');
    assert.doesNotMatch(out, /77[.,]\d|7700/);
    for (const n of [/8\.4/, /120/, /4.?321/, /1.?000/]) assert.match(out, n);   // solar today, month, year; saved this year
    el._period = 'month';
    assert.equal(el._pt('cost'), 59.27);
    // the year is asked for only while one of its figures shows
    assert.deepEqual(el._energyNeeds(), { span: 'month', lifetime: true, year: 'all' });
    el._tab = 'forecast';
    assert.equal(el._energyNeeds().year, '');
    el._period = 'year';
    assert.equal(el._energyNeeds().year, 'sources');
    el._tab = 'power';
    assert.equal(el._energyNeeds().year, 'sources', 'the lead says what the year cost');
});

test('Plan, Devices and the diagram read the same day', () => {
    const plan = giveEnergy(mount('sem-next-plan-card', STATES), VIEWS);
    plan._tf = (k, p) => k + '|' + p.kwh;
    const noon = Date.now();
    assert.match(plan._sunChip({ now: noon, sun: { totalKwh: 9 } }, { s: noon - 1, e: noon + 1 }), /^next_kwh_today\|8\.4/);
    const dev = giveEnergy(mount('sem-next-devices-card', STATES), VIEWS);
    assert.deepEqual([dev._et('battIn'), dev._et('battOut')], [2.1, 1.9]);
    const dia = new (customElements.get('sem-system-diagram-card'))();
    dia.setConfig({ type: 'custom:sem-system-diagram-card' });
    dia._hass = { states: STATES };
    giveEnergy(dia, VIEWS);
    assert.equal(dia._dayKwh('daily_home_energy'), 6.2);
    assert.equal(dia._dayKwh('daily_grid_import_energy'), 1.5);
});

test('while the data loads, and after a refused call, a row shows no value and no hint', () => {
    for (const status of ['loading', 'failed']) {
        const el = giveEnergy(mount('sem-next-now-card', STATES), {}, { status });
        const out = [el._ioList(), el._todayTiles(), el._moneySec(), el._signals()].map(text).join('\n');
        assert.doesNotMatch(out, /NaN|undefined|null|77[.,]\d/, status);
        assert.doesNotMatch(out, /next_energy_setup_hint/, status);
        assert.equal(el._et('solar'), null);
    }
});

test('a counter the Energy settings lack: the row has no number, one line says where to set it up', () => {
    const view = { total: { gridIn: 1.5, cost: 0.41, solar: null, house: null, saved: null }, shares: null, co2: null };
    const now = giveEnergy(mount('sem-next-now-card', STATES), { day: view, month: view }, { span: 'month', missing: ['solar'] });
    const out = [now._ioList(), now._todayTiles(), now._moneySec()].map(text).join('\n');
    assert.equal(out.split('next_energy_setup_hint').length - 1, 1, 'once on the screen');
    assert.ok(out.includes('1.5'));
    assert.doesNotMatch(out, /NaN|undefined|null/);
    const ins = giveEnergy(mount('sem-next-insights-card', STATES), { day: view }, { missing: ['solar'] });
    assert.equal(text(ins._energyTab()).split('next_energy_setup_hint').length - 1, 1);
    const dev = giveEnergy(mount('sem-next-devices-card', STATES), { day: view }, { missing: ['battery'] });
    assert.match(text(dev._energyHint()), /next_energy_setup_hint/);
    // complete settings: no line
    assert.equal(text(giveEnergy(mount('sem-next-now-card', STATES), VIEWS)._energyHint()), '');
});

test('the hint has a text in every language', () => {
    const words = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, t] of Object.entries(words)) assert.ok(t.next_energy_setup_hint && t.next_energy_setup_hint.includes('›'), lang);
});

test('no screen names a counted sensor that Home Assistant\'s data replaces', () => {
    const gone = /sem_(daily|monthly|yearly)_(costs|savings|battery_savings|export_revenue)|sem_(self_consumption|autarky)_rate|sem_(yearly|lifetime)_(co2_avoided|trees_equivalent)|(monthly|yearly)_[a-z_]*_energy'/;
    const dir = new URL('../src/', import.meta.url);
    for (const sub of ['cards/', 'util/', 'base/']) {
        for (const f of fs.readdirSync(new URL(sub, dir))) {
            const src = fs.readFileSync(new URL(sub + f, dir), 'utf8');
            assert.doesNotMatch(src, gone, f);
        }
    }
});

test('the optional sankey chart gets the day from Home Assistant\'s numbers, the car from SEM', () => {
    const flows = { ...DAY.total };
    const el = giveEnergy(mount('sem-next-insights-card', { ...STATES, 'sensor.sem_flow_solar_to_ev_energy': S(1.2) }), { ...VIEWS, day: { ...DAY, total: flows } });
    const states = el._sankeyStates();
    assert.equal(states['sensor.sem_flow_solar_to_home_energy'].state, '2.6');
    assert.equal(states['sensor.sem_daily_solar_energy'].state, '8.4');      // not the 77.1 of the sensor
    const cfg = el._sankeyConfig(states);
    const ids = cfg.sections.flatMap((x) => x.entities.map((e) => e.entity_id));
    assert.ok(ids.includes('sensor.sem_flow_battery_to_home_energy') && ids.includes('sensor.sem_flow_solar_to_ev_energy'));
    for (const id of ids) assert.ok(states[id], id);                          // no node without a state
    // a source the settings lack has no node
    const none = giveEnergy(mount('sem-next-insights-card', STATES), { day: { total: { solar: null } } });
    assert.equal(none._sankeyStates()['sensor.sem_daily_solar_energy'], undefined);
});

test('while the year is on its way its figures say so, and today and the month stand', () => {
    const el = giveEnergy(mount('sem-next-insights-card', STATES), { day: DAY, month: MONTH }, { loading: ['year'] });
    const out = [el._solarCard(), el._sharesCard(), el._moneyCard()].map(text).join('\n');
    for (const n of [/8\.4/, /120/, /kWh · …/, /… next_this_year/]) assert.match(out, n);
    assert.match(text(el._moneyCard()), /next_saved_year[^]*…/);
    assert.doesNotMatch(out, /NaN|undefined|null/);
    el._period = 'year';
    assert.match(text(el._energyTab()), /next_loading/);
    assert.equal(el._lead(), 'next_loading');
});

test('a jump that was left out is said once, with its date, at most two', () => {
    const jump = (leftOut) => ({ day: DAY, month: { ...MONTH, leftOut }, year: YEAR });
    const said = (el, part) => { const seen = []; const tf = el._tf.bind(el); el._tf = (k, p) => { if (k === 'next_energy_jump_hint') seen.push(p.dates); return tf(k, p); }; text(part(el)); return seen; };
    const now = (days) => said(giveEnergy(mount('sem-next-now-card', STATES), jump(days)), (el) => [el._ioList(), el._todayTiles(), el._moneySec(), el._signals()]);
    assert.deepEqual(now(['2026-03-06']), ['March 6']);
    assert.deepEqual(now(['2026-02-26', '2026-03-06', '2026-03-09']), ['March 6, March 9']);
    assert.deepEqual(now([]), []);
    const ins = giveEnergy(mount('sem-next-insights-card', STATES), jump(['2026-03-06']));
    assert.deepEqual(said(ins, (el) => el._energyTab()), [], 'not a day of the period shown');
    ins._period = 'month';
    for (const tab of ['_energyTab', '_moneyTab', '_batteryTab', '_forecastTab']) assert.equal(said(giveEnergy(ins, jump(['2026-03-06'])), (el) => el[tab]()).length <= 1, true, tab);
    const words = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, t] of Object.entries(words)) assert.ok(t.next_energy_jump_hint?.includes('{dates}'), lang);
});

test('savings without a price at the start say from which day they count, once', () => {
    const late = { ...VIEWS, month: { ...MONTH, savedFrom: '2026-03-20' }, year: { ...YEAR, savedFrom: '2026-03-20' } };
    const ins = giveEnergy(mount('sem-next-insights-card', STATES), late);
    const count = (part) => text(part).split('next_saved_from_hint').length - 1;
    assert.equal(count(ins._moneyTab()), 1);
    ins._period = 'year';
    assert.equal(count(ins._moneyTab()), 1);
    assert.equal(count(giveEnergy(mount('sem-next-now-card', STATES), late)._moneySec()), 1);
    assert.equal(count(giveEnergy(mount('sem-next-now-card', STATES), VIEWS)._moneySec()), 0);
    const words = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, t] of Object.entries(words)) assert.ok(t.next_saved_from_hint?.includes('{date}'), lang);
});

test('a cost without a price at the start says from which day it counts, once on Now and on every tab of Insights', () => {
    const late = { day: DAY, month: { ...MONTH, costFrom: '2026-12-22' }, year: YEAR };
    const count = (part) => text(part).split('next_cost_from_hint').length - 1;
    const now = giveEnergy(mount('sem-next-now-card', STATES), late);
    assert.equal(count([now._ioList(), now._todayTiles(), now._moneySec(), now._signals()]), 1);
    const ins = giveEnergy(mount('sem-next-insights-card', STATES), late);
    assert.equal(count(ins._energyTab()), 0, 'today has its price');
    ins._period = 'month';
    for (const tab of ['_energyTab', '_powerTab', '_moneyTab', '_forecastTab']) assert.equal(count(ins[tab]()), 1, tab);
    assert.equal(count(giveEnergy(mount('sem-next-devices-card', STATES), { day: { ...DAY, costFrom: '2026-12-22' } })._energyHint()), 0, 'no cost on Devices');
    const words = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, t] of Object.entries(words)) assert.ok(t.next_cost_from_hint?.includes('{date}'), lang);
});

test('the year on a tab of counters alone: the lead says what was bought, not "saved 0"', () => {
    const el = giveEnergy(mount('sem-next-insights-card', STATES), { day: DAY, month: MONTH, year: { total: { cost: 1200, solar: 4321 }, pending: true } });
    el._period = 'year'; el._tab = 'battery';
    assert.match(el._lead(), /1.?200[.,]00 CHF next_bought/);
});
