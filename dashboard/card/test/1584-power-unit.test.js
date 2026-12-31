/**
 * #1584 — a load whose power sensor reports kW showed "1 W" in the flow picture.
 *
 * @luebbe's heat pump drew 1.0 kW. The devices tab said 1.0 kW; the flow
 * picture on the Now tab said "Wärmepumpe 1 W" and sorted it below a 12 W
 * pump. The picture read the load's own sensor as watts and never looked at
 * its unit. Every card read of a power sensor now goes through
 * `util/units.js::powerW`, whose table is the backend's (`coordinator/units.py`).
 *
 * The real card code runs here (lit stubbed by the shared harness).
 * Run: `npm test` (from dashboard/card).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { S, text, mount } from './card-harness.js';
import { ENERGY_TO_KWH, EXACT_ENERGY, EXACT_POWER, POWER_TO_W, energyFactor, powerW, unitOf } from '../src/util/units.js';
import { toKwh, priceFactor } from '../src/util/ha-energy.js';
import { peakLimitText } from '../src/util/peak-slot.js';
import { semDiscoverPVStrings } from '../src/base/sem-shared.js';
import { sourceCheckRows } from '../src/util/source-check.js';
import { batteryUnits } from '../src/util/battery-questions.js';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const SRC = join(HERE, '..', 'src');
const REPO = join(HERE, '..', '..', '..');

const words = (s) => s.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

// The reporter's three loads: a heat pump in kW, a pump and a washer in W.
function loads(hpState = '1.0', hpUnit = 'kW') {
    return {
        'sensor.sem_controllable_devices_count': S(3, {
            devices: {
                pumpe: { name: 'Pumpe', device_type: 'switch', power_entity: 'sensor.pumpe_power', is_on: true },
                waermepumpe: { name: 'Wärmepumpe', device_type: 'switch', power_entity: 'sensor.wp_power', is_on: true },
                waschmaschine: { name: 'Waschmaschine', device_type: 'switch', power_entity: 'sensor.wm_power', is_on: false },
            },
        }),
        'sensor.pumpe_power': S(12, { unit_of_measurement: 'W' }),
        'sensor.wp_power': S(hpState, { unit_of_measurement: hpUnit }),
        'sensor.wm_power': S(0, { unit_of_measurement: 'W' }),
    };
}

function hassOf(states) {
    return {
        states, language: 'en', locale: { language: 'en' },
        config: { unit_system: { temperature: '°C' }, time_zone: 'UTC', currency: 'EUR' },
        callWS: async () => ({}), callService: async () => ({}),
        connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
    };
}

function diagram(states, config = { entity_prefix: 'sensor.sem_' }) {
    const el = new (customElements.get('sem-system-diagram-card'))();
    el.setConfig(config);
    el._scheduleUpdate = () => {};
    el.hass = hassOf(states);
    return el;
}

test('the flow picture reads a kW load as kW: 1.0 kW is 1000 W, not 1 W', () => {
    const el = diagram(loads());
    const devs = el._collectDevices();
    assert.deepEqual(devs.map((d) => [d.id, d.power]), [['waermepumpe', 1000], ['pumpe', 12], ['waschmaschine', 0]],
        'heaviest draw first, so the heat pump leads');
});

test('the desktop strip and the phone chips both print 1.0 kW', () => {
    const el = diagram(loads());
    const strip = words(text(el._renderDeviceStrip({ cx: 300, cy: 200, r: 50 })));
    assert.match(strip, /Wärmepumpe 1\.0 kW/, strip);
    assert.doesNotMatch(strip, /Wärmepumpe 1 W/, strip);
    const chips = words(text(el._renderDeviceChips()));
    assert.match(chips, /Wärmepumpe 1\.0 kW/, chips);
});

test('the flow picture and the devices tab give the same watts for one sensor', () => {
    const states = loads('2.05', 'kW');
    const el = diagram(states);
    const next = mount('sem-next-devices-card', states);
    const flow = el._collectDevices().find((d) => d.id === 'waermepumpe').power;
    assert.equal(flow, 2050);
    assert.equal(next._powerW('sensor.wp_power'), flow);
});

test('a W load, a load with no unit and an out load read as before', () => {
    const el = diagram(loads('850', 'W'));
    assert.equal(el._collectDevices().find((d) => d.id === 'waermepumpe').power, 850);
    const bare = diagram(loads('850', ''));
    assert.equal(bare._collectDevices().find((d) => d.id === 'waermepumpe').power, 850);
    const out = diagram(loads('unavailable', 'kW'));
    assert.equal(out._collectDevices().find((d) => d.id === 'waermepumpe').power, null, 'an out sensor prints "— W", not 0');
});

test('entities mode: the user\'s own kW sensors draw in watts on every node', () => {
    const states = {
        'sensor.my_solar': S('3.2', { unit_of_measurement: 'kW' }),
        'sensor.my_grid': S('-0.5', { unit_of_measurement: 'kW' }),
        'sensor.my_batt': S('1.1', { unit_of_measurement: 'kW' }),
        'sensor.my_soc': S(60, { unit_of_measurement: '%' }),
        'sensor.my_ev': S('1.6', { unit_of_measurement: 'kW' }),
        'sensor.my_home': S('0.4', { unit_of_measurement: 'kW' }),
    };
    const el = diagram(states, {
        entities: {
            solar: { entity: 'sensor.my_solar' },
            grid: { entity: 'sensor.my_grid' },
            battery: { entity: 'sensor.my_batt', state_of_charge: 'sensor.my_soc' },
            ev: { entity: 'sensor.my_ev' },
            home: { entity: 'sensor.my_home' },
        },
    });
    assert.equal(el._flowSolar(), 3200);
    assert.deepEqual(el._flowGridPair(), { gridImport: 0, gridExport: 500 });
    assert.equal(el._flowBattery(), 1100);
    assert.equal(el._flowEv(), 1600);
    assert.equal(el._flowHome(0, 0, 0, 0, 0, 0), 400);
    assert.equal(el._readWithHold('battery_power', 'this._lastBattPowerT', 60000, true).value, 1100,
        'the battery figure (held read) is in watts too');
    assert.equal(el._readWithHold('battery_soc', 'this._lastSocT', 60000).value, 60, 'a SOC is not scaled');
});

test('entities mode: split battery and split grid sensors in kW', () => {
    const states = {
        'sensor.chg': S('2', { unit_of_measurement: 'kW' }),
        'sensor.dis': S('0', { unit_of_measurement: 'kW' }),
        'sensor.imp': S('0.75', { unit_of_measurement: 'kW' }),
        'sensor.exp': S('0', { unit_of_measurement: 'kW' }),
    };
    const el = diagram(states, {
        entities: {
            battery: { charge: 'sensor.chg', discharge: 'sensor.dis' },
            grid: { consumption: 'sensor.imp', production: 'sensor.exp' },
        },
    });
    assert.equal(el._flowBattery(), 2000);
    assert.deepEqual(el._flowGridPair(), { gridImport: 750, gridExport: 0 });
});

test('prefix mode: a SEM sensor the user shows in kW still draws in watts', () => {
    // Home Assistant lets a user show a W sensor in kW; with no snapshot the
    // picture reads the sensors one by one.
    const el = diagram({
        'sensor.sem_solar_power': S('1.2', { unit_of_measurement: 'kW' }),
        'sensor.sem_ev_power': S('0', { unit_of_measurement: 'kW' }),
        'sensor.sem_grid_import_power': S('0.278', { unit_of_measurement: 'kW' }),
        'sensor.sem_grid_export_power': S('0', { unit_of_measurement: 'kW' }),
        'sensor.sem_battery_power': S('0.006', { unit_of_measurement: 'kW' }),
        'sensor.sem_battery_soc': S(8, { unit_of_measurement: '%' }),
        'sensor.sem_home_consumption_power': S('1.5', { unit_of_measurement: 'kW' }),
    });
    assert.equal(el._targets.solar, 1200);
    assert.equal(el._targets.home, 1500);
    assert.equal(el._targets.grid, 278);
    assert.equal(Math.round(el._targets.batt), 6);
});

test('powerW: the unit rule, trimmed and case-free, unknown units as is', () => {
    const P = (state, unit) => powerW(S(state, unit === undefined ? {} : { unit_of_measurement: unit }));
    assert.equal(P('1.5', 'kW'), 1500);
    assert.equal(P('1.5', 'kw'), 1500);
    assert.equal(P('1.5', ' KW '), 1500);
    assert.equal(P('1.5', 'kilowatt'), 1500);
    assert.equal(P('0.002', 'MW'), 2000);
    assert.equal(P('1.5', 'W'), 1.5);
    assert.equal(P('1.5'), 1.5, 'no unit: watts');
    assert.equal(P('1.5', 'VA'), 1.5, 'a unit SEM does not know: as is');
    assert.equal(P('1.5', 'constructor'), 1.5, 'no inherited key is a unit');
    assert.equal(powerW(S('7.4', {}), 1000), 7400, 'a bare number of a kW sensor');
    assert.equal(powerW(S('7400', { unit_of_measurement: 'W' }), 1000), 7400, 'its unit wins over the bare scale');
    for (const out of ['unavailable', 'unknown', '', 'n/a']) assert.equal(P(out, 'kW'), null, out);
    assert.equal(powerW(undefined), null);
    assert.equal(unitOf(S(1, { unit_of_measurement: ' kW ' })), 'kw');
});

test('the card table is the backend table (coordinator/units.py _POWER_TO_W)', () => {
    const py = readFileSync(join(REPO, 'coordinator', 'units.py'), 'utf8');
    const body = py.match(/_POWER_TO_W = \{([\s\S]*?)\n\}/);
    assert.ok(body, 'found _POWER_TO_W in coordinator/units.py');
    const table = {};
    for (const m of body[1].matchAll(/"([^"]*)":\s*([\d_.]+)/g)) table[m[1]] = Number(m[2].replace(/_/g, ''));
    assert.ok(Object.keys(table).length >= 10, JSON.stringify(table));
    assert.deepEqual({ ...POWER_TO_W }, table);
    // the case-exact units (milli beside mega) are the backend's too
    const exact = py.match(/_EXACT_UNITS = \{([\s\S]*?)\n\}/);
    assert.ok(exact, 'found _EXACT_UNITS');
    const pick = (kind) => Object.fromEntries([...exact[1].matchAll(new RegExp(`"${kind}": \\{([^}]*)\\}`, 'g'))]
        .flatMap((m) => [...m[1].matchAll(/"([^"]+)":\s*([\d_.e-]+)/g)].map((x) => [x[1], Number(x[2].replace(/_/g, ''))])));
    assert.deepEqual({ ...EXACT_POWER }, pick('power'));
    assert.deepEqual({ ...EXACT_ENERGY }, pick('energy'));
});

test('milli is not mega: 5000 mW is 5 W; a hand-written "mw" stays mega', () => {
    const P = (state, unit) => powerW(S(state, { unit_of_measurement: unit }));
    assert.equal(P('5000', 'mW'), 5);
    assert.equal(P('5000', ' mW '), 5);
    assert.equal(P('1.5', 'MW'), 1.5e6);
    assert.equal(P('1.5', 'mw'), 1.5e6);
    assert.ok(Math.abs(P('3412.14', 'BTU/h') - 1000) < 0.01, 'a heat pump shown in BTU/h');
    assert.equal(P('0.000001', 'TW'), 1e6);
    // the flow picture with a load shown in mW: 5 W, not 5 GW at the top
    const el = diagram(loads('5000', 'mW'));
    assert.deepEqual(el._collectDevices().map((d) => [d.id, d.power]), [['pumpe', 12], ['waermepumpe', 5], ['waschmaschine', 0]]);
});

test('the card energy table is the backend table (coordinator/units.py _ENERGY_TO_KWH)', () => {
    const py = readFileSync(join(REPO, 'coordinator', 'units.py'), 'utf8');
    const body = py.match(/_ENERGY_TO_KWH = \{([\s\S]*?)\n\}/);
    assert.ok(body, 'found _ENERGY_TO_KWH');
    const table = {};
    for (const m of body[1].matchAll(/^\s*"([^"]*)":\s*([^,#\n]+),/gm)) {
        const expr = m[2].trim().replace(/_/g, '');
        assert.match(expr, /^[\d.e\s/*+-]+$/, `${m[1]}: plain arithmetic only`);
        table[m[1]] = Function(`"use strict"; return (${expr});`)();
    }
    assert.ok(Object.keys(table).length >= 20, JSON.stringify(table));
    const { '': bare, ...units } = table;
    assert.equal(bare, 1, 'no unit is kWh on both sides');
    const close = (a, b) => Math.abs(a / b - 1) < 1e-12;
    for (const [u, f] of Object.entries(units)) assert.ok(close(energyFactor(u), f), `${u}: card ${energyFactor(u)} vs backend ${f}`);
    assert.deepEqual(Object.keys(ENERGY_TO_KWH).sort(), Object.keys(units).sort());
});

test('every Home Assistant energy unit reads at its ratio on the cards', () => {
    // HA's EnergyConverter (homeassistant/util/unit_conversion.py), kWh per unit
    const HA = {
        J: 1 / 3.6e6, kJ: 1 / 3600, MJ: 1 / 3.6, GJ: 1000 / 3.6,
        mWh: 1e-6, Wh: 1e-3, kWh: 1, MWh: 1e3, GWh: 1e6, TWh: 1e9,
        cal: 4.184 / 3.6e6, kcal: 4.184 / 3600, Mcal: 4.184 / 3.6, Gcal: 4184 / 3.6,
        thm: 1.054804e8 / 3.6e6,
    };
    for (const [unit, f] of Object.entries(HA)) {
        assert.ok(Math.abs(energyFactor(unit) / f - 1) < 1e-12, `${unit}: ${energyFactor(unit)} vs ${f}`);
        assert.ok(Math.abs(toKwh('7', unit) / (7 * f) - 1) < 1e-12, unit);
    }
    assert.equal(toKwh('7', ''), 7, 'no unit: kWh');
    assert.equal(toKwh('7', 'mwh'), 7000, 'a hand-written "mwh" stays mega');
    assert.equal(priceFactor('EUR/MWh'), 0.001);
    assert.equal(priceFactor('EUR/kWh'), 1);
    assert.equal(priceFactor('EUR/constructor'), 1);
});

test('the other card readers use the same rule: setup check and battery rows', () => {
    const st = {
        solar_power: S('1.2', { unit_of_measurement: 'kW ' }),
        grid_import_power: S('0.0003', { unit_of_measurement: 'MW' }),
        grid_export_power: S('0', { unit_of_measurement: 'kW' }),
    };
    const rows = sourceCheckRows((k) => st[k]);
    assert.equal(rows.find((r) => r.key === 'solar').w, 1200);
    assert.equal(rows.find((r) => r.key === 'grid').w, 300);
    const units = batteryUnits({
        'sensor.sem_battery_b1_soc': S(50),
        'sensor.sem_battery_b1_power': S('2.5', { unit_of_measurement: ' KW' }),
    }, ['b1']);
    assert.equal(units[0].powerW, 2500);
});

// ── siblings: SEM's own sensors shown in another unit ──

test('Now tab: the peak and its limit read in kW by their unit, as the devices tab reads them', () => {
    // A user who shows the 15-minute peak in W saw "4200.0 kW of 5.0 kW", 84000 %.
    const states = {
        'sensor.sem_grid_power': S(-300, { unit_of_measurement: 'W' }),
        'sensor.sem_consecutive_peak_15min': S(4200, { unit_of_measurement: 'W' }),
        'sensor.sem_target_peak_limit': S(5000, { unit_of_measurement: 'W' }),
    };
    const now = mount('sem-next-now-card', states);
    const T = { next_of_limit: '{kw} of {limit}', next_pct_margin: '{pct} % · {kw} kW left', next_why_peak: 'peak {kw} kW of {limit} kW' };
    const t0 = now._t.bind(now);
    now._t = (k) => T[k] || t0(k);
    const sig = words(text(now._signals()));
    assert.match(sig, /4\.2 of 5\.0 kW/, sig);
    assert.match(sig, /84 % · 0\.8 kW left/, sig);
    assert.doesNotMatch(sig, /4200|84000/, sig);
    const why = words(text(now._why()));
    assert.match(why, /peak 4\.2 kW of 5\.0 kW/, why);
    const dev = mount('sem-next-devices-card', states);
    assert.equal(now._powerKw('sensor.sem_consecutive_peak_15min') * 1000, dev._kwSensorW('sensor.sem_consecutive_peak_15min'));
    assert.equal(now._powerKw('sensor.sem_target_peak_limit'), 5);
    // the month peak on Insights, shown in W
    const ins = mount('sem-next-insights-card', { 'sensor.sem_monthly_consecutive_peak': S(6300, { unit_of_measurement: 'W' }) });
    const money = words(text(ins._moneyCard()));
    assert.match(money, /6\.3 kW/, money);
    assert.doesNotMatch(money, /6300/, money);
    assert.equal(peakLimitText(S(8500, { unit_of_measurement: 'W' }), 'Uncapped'), '8.5 kW');
    assert.equal(peakLimitText(S('8.5', {}), 'Uncapped'), '8.5 kW', 'no unit: the sensor\'s own kW');
});

test('Devices tab: the spare-sun tile reads a surplus sensor shown in kW as watts', () => {
    const states = {
        'sensor.sem_surplus_total_w': S('1.2', { unit_of_measurement: 'kW' }),
        'sensor.sem_surplus_allocated_w': S('0', { unit_of_measurement: 'kW' }),
        'sensor.sem_surplus_unallocated_w': S('1.2', { unit_of_measurement: 'kW' }),
        'sensor.sem_home_consumption_power': S(800, { unit_of_measurement: 'W' }),
    };
    const dev = mount('sem-next-devices-card', states);
    const T = { next_given_free: '{given} given, {free} free' };
    const t0 = dev._t.bind(dev);
    dev._t = (k) => T[k] || t0(k);
    const out = words(text(dev._surplus([])));
    assert.match(out, /1\.2/, out);
    assert.match(out, /0\.0 given, 1\.2 free/, out);
});

test('System tab: the grid row reads a grid sensor shown in kW as watts', () => {
    const sys = mount('sem-next-system-card', { 'sensor.sem_grid_power': S('-0.278', { unit_of_measurement: 'kW' }) });
    const { value } = sys._freshLine({ key: 'next_src_grid', entity: 'sensor.sem_grid_power', state: 'ok', age: 5 });
    assert.match(value, /278/, value);
});

test('PV strings: the power in W and the day in kWh, each by its unit', () => {
    const hass = { states: {
        'sensor.sem_pv_string_pv1_power': S('1.25', { unit_of_measurement: 'kW' }),
        'sensor.sem_pv_string_pv1_daily_energy': S('3400', { unit_of_measurement: 'Wh' }),
        'sensor.sem_pv_string_pv2_power': S(800, { unit_of_measurement: 'W' }),
        'sensor.sem_pv_string_pv2_daily_energy': S('2.1', { unit_of_measurement: 'kWh' }),
    } };
    const strings = semDiscoverPVStrings(hass, 'sensor.sem_');
    assert.deepEqual(strings.map((x) => [x.slot, x.watts, x.energyKwh]), [['pv1', 1250, 3.4], ['pv2', 800, 2.1]]);
});

// ── guard: one rule, no copies ──

function jsFiles(dir) {
    const out = [];
    for (const name of readdirSync(dir)) {
        const p = join(dir, name);
        if (statSync(p).isDirectory()) out.push(...jsFiles(p));
        else if (name.endsWith('.js')) out.push(p);
    }
    return out;
}

// A power unit literal next to an equality or a case: `=== 'kw'`, `'W' ===`, `== "mw"`, `case 'kw':`.
const UNIT_COMPARE = /[=!]==?\s*(['"])[kmgt]?w\1|(['"])[kmgt]?w\2\s*[=!]==?|\bcase\s+(['"])[kmgt]?w\3\s*:/i;

function unitCompares() {
    const hits = [];
    for (const f of jsFiles(SRC)) {
        const rel = relative(SRC, f);
        if (rel === join('util', 'units.js')) continue;
        readFileSync(f, 'utf8').split('\n').forEach((line, i) => {
            // `slot.unit` is a setting row's own display unit, not a sensor's
            if (UNIT_COMPARE.test(line) && !/\bslot\.unit\b/.test(line)) hits.push(`${rel}:${i + 1}: ${line.trim()}`);
        });
    }
    return hits;
}

test('no card compares a power unit outside util/units.js', () => {
    assert.deepEqual(unitCompares(), [], 'route the read through powerW');
});

test('the unit lint sees a copy (vacuity twin)', () => {
    for (const bad of ["return unit === 'kw' ? v * 1000 : v;", "x = (u || '').toLowerCase() == \"kW\";", "if ('W' !== unit) {}", "u === 'mw'", "case 'kw': return v * 1000;"]) {
        assert.ok(UNIT_COMPARE.test(bad), bad);
    }
    for (const fine of ["unit: 'kW'", "+ ' kW'", "t === 'kwh'", "type === 'wallbox'"]) {
        assert.ok(!UNIT_COMPARE.test(fine), fine);
    }
});

test('the flow picture reads no power sensor raw', () => {
    // Every power read of the diagram goes through _valW / _stateW / powerW.
    const src = readFileSync(join(SRC, 'cards', 'sem-system-diagram-card.js'), 'utf8');
    const raw = src.split('\n').map((l, i) => [i + 1, l]).filter(([, l]) =>
        /_val\('\w*_power'/.test(l) || /readNumber\(\s*powerEntity/.test(l)
        || /_state\(\s*e\.grid\.entity/.test(l) || /let h = this\._state\(/.test(l)
        || /_readWithHold\('\w*_power', '[^']*', \d+\)/.test(l));
    assert.deepEqual(raw, []);
});
