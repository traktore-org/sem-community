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
import { POWER_TO_W, powerW, unitOf } from '../src/util/units.js';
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

// A power unit literal next to an equality: `=== 'kw'`, `'W' ===`, `== "mw"`.
const UNIT_COMPARE = /[=!]==?\s*(['"])[kmg]?w\1|(['"])[kmg]?w\2\s*[=!]==?/i;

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
    for (const bad of ["return unit === 'kw' ? v * 1000 : v;", "x = (u || '').toLowerCase() == \"kW\";", "if ('W' !== unit) {}", "u === 'mw'"]) {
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
