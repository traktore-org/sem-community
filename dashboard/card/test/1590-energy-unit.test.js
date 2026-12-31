/**
 * #1590 — the cards read SEM's kWh sensors shown in Wh 1000 times too high.
 *
 * Home Assistant lets a user show an energy sensor in Wh or MWh. The cards
 * read SEM's own day, session, forecast and battery size sensors as kWh and
 * never looked at the unit, so a car that took 12.5 kWh today read
 * "12500 kWh" once the sensor was shown in Wh. Found while fixing #1584.
 *
 * Every card reader (`_num`, `_state`, `_val`) now goes through
 * `util/units.js::readValue`, which reads a sensor's energy in kWh by its
 * unit. Here every card is drawn with SEM's energy sensors in kWh, in Wh and
 * in MWh, and must print the same text each time.
 *
 * The real card code runs here (lit stubbed by the shared harness).
 * Run: `npm test` (from dashboard/card).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { S, mount, text } from './card-harness.js';
import { isEnergyUnit, readValue } from '../src/util/units.js';
import { batterySize } from '../src/util/battery-size.js';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const REPO = join(HERE, '..', '..', '..');
const CARDS_DIR = join(HERE, '..', 'src', 'cards');
const CARDS = readdirSync(CARDS_DIR).filter((f) => f.startsWith('sem-') && f.endsWith('.js')).map((f) => f.replace(/\.js$/, ''));
for (const c of CARDS) await import(`../src/cards/${c}.js`);
const { chargerBody } = await import('../src/util/next-devices-charger.js');

const words = (s) => s.replace(/<style[\s\S]*?<\/style>/g, ' ').replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

// ── SEM's energy sensors, read from sensor.py ──────────────────────────────

/** Every SensorEntityDescription in sensor.py with an energy class or a kWh unit → an id matcher. */
function energySensors() {
    const src = readFileSync(join(REPO, 'sensor.py'), 'utf8');
    const out = [];
    for (const chunk of src.split('SensorEntityDescription(').slice(1)) {
        const lines = [];
        for (const line of chunk.split('\n')) { if (/^\s*\),?\s*$/.test(line)) break; lines.push(line); }
        const body = lines.join('\n');
        const key = body.match(/\bkey=f?"([^"]+)"/);
        if (!key) continue;
        if (!/SensorDeviceClass\.ENERGY(_STORAGE)?\b|UnitOfEnergy\.KILO_WATT_HOUR|"kWh"/.test(body)) continue;
        const pattern = key[1].split(/\{[^}]+\}/).map((p) => p.replace(/[.*+?^$()|[\]\\]/g, '\\$&')).join('[^.]+');
        out.push({ key: key[1], re: new RegExp(`^sensor\\.sem_${pattern}$`), cls: /device_class=SensorDeviceClass\.ENERGY(_STORAGE)?\b/.test(body) });
    }
    // A description cut short would drop its class: every energy class in the file is in the list.
    const classes = (src.match(/device_class=SensorDeviceClass\.ENERGY(_STORAGE)?\b/g) || []).length;
    assert.equal(out.filter((e) => e.cls).length, classes, 'every energy sensor of sensor.py is read');
    return out;
}
const ENERGY = energySensors();
const isEnergyId = (id) => ENERGY.some((e) => e.re.test(id));

test('the energy sensor list is read from sensor.py, not empty', () => {
    const keys = ENERGY.map((e) => e.key);
    for (const k of ['daily_ev_energy', 'forecast_today_kwh', 'forecast_tomorrow_kwh', 'charger_{cid}_daily_energy',
        'charger_{cid}_session_energy', 'charger_{cid}_session_energy_external', 'lifetime_ev_energy',
        'battery_measured_capacity_kwh', 'pv_string_{slot}_daily_energy']) assert.ok(keys.includes(k), k);
    assert.ok(ENERGY.length >= 40, `${ENERGY.length} energy sensors`);
    assert.ok(isEnergyId('sensor.sem_charger_keba_daily_energy'));
    assert.ok(!isEnergyId('sensor.sem_charger_keba_power'));
    assert.ok(!isEnergyId('sensor.sem_daily_ev_energy_cost'), 'a whole id, not a part');
});

// ── The reader ─────────────────────────────────────────────────────────────

test('readValue: a sensor in an energy unit reads in kWh', () => {
    const at = (state, unit) => readValue('sensor.sem_daily_ev_energy', S(state, unit === undefined ? {} : { unit_of_measurement: unit }));
    assert.equal(at('12500', 'Wh'), 12.5);
    assert.equal(at('12.5', 'kWh'), 12.5);
    assert.equal(at('0.0125', 'MWh'), 12.5);
    assert.equal(at('12500', ' wh '), 12.5, 'trimmed, any case');
    assert.equal(at('12500000', 'mWh'), 12.5, 'milli, not mega');
    assert.equal(at('12.5', undefined), 12.5, 'no unit: as it is');
    assert.equal(at('unavailable', 'Wh'), null);
    assert.equal(at('n/a', 'Wh'), null);
});

test('readValue: every other unit and every setting stays as given', () => {
    assert.equal(readValue('sensor.sem_solar_power', S('3.2', { unit_of_measurement: 'kW' })), 3.2, 'power goes through powerW');
    assert.equal(readValue('sensor.sem_battery_soc', S('55', { unit_of_measurement: '%' })), 55);
    assert.equal(readValue('sensor.sem_tariff_current_import_rate', S('0.3', { unit_of_measurement: 'CHF/kWh' })), 0.3);
    assert.equal(readValue('number.sem_charger_keba_ev_kwh_per_100km', S('18', { unit_of_measurement: 'kWh/100km' })), 18);
    // A setting is written back in its own unit: read in kWh, it would be saved 1000 times too low.
    assert.equal(readValue('number.my_battery_max_charge', S('5000', { unit_of_measurement: 'Wh' })), 5000);
    assert.equal(readValue('number.sem_charger_keba_daily_ev_target', S('20', { unit_of_measurement: 'kWh' })), 20);
});

test('isEnergyUnit: HA energy units only', () => {
    for (const u of ['Wh', 'kWh', 'MWh', 'mWh', 'GWh', 'J', 'kJ', 'MJ', ' kwh ']) assert.ok(isEnergyUnit(u), u);
    for (const u of ['', 'W', 'kW', 'MW', '%', 'CHF/kWh', 'kWh/100km', 'A', undefined, null]) assert.ok(!isEnergyUnit(u), String(u));
});

// ── The readers the issue named, through the real cards ───────────────────

const hassOf = (states) => ({ states, language: 'en', config: { currency: 'CHF', time_zone: 'UTC' }, callService: async () => {}, callWS: async () => ({}) });
const kwhIn = (kwh, unit) => {
    const f = { Wh: 1000, kWh: 1, MWh: 0.001 }[unit];
    return S(String(kwh * f), { unit_of_measurement: unit, device_class: 'energy' });
};

for (const unit of ['Wh', 'MWh']) {
    test(`Devices: the car's day and session read in kWh from a sensor shown in ${unit}`, () => {
        const el = mount('sem-next-devices-card', {
            'sensor.sem_charger_keba_power': S('0', { unit_of_measurement: 'W' }),
            'sensor.sem_charger_keba_daily_energy': kwhIn(12.5, unit),
            'sensor.sem_charger_keba_session_energy': kwhIn(7.5, unit),
        });
        el._chargers = ['keba'];
        const out = words(text(chargerBody(el, { cid: 'keba', type: 'charger' })));
        assert.match(out, /12\.5 kWh/, out);
        assert.match(out, /7\.5 kWh/, out);
        assert.doesNotMatch(out, /12500|7500|0\.0125|0\.0075/, out);
    });

    test(`Now: the car's kWh still to go reads today's kWh in kWh (${unit})`, () => {
        const el = mount('sem-next-now-card', {
            'sensor.sem_charger_keba_power': S('0', { unit_of_measurement: 'W' }),
            'select.sem_charger_keba_ev_target_type': S('kwh'),
            'number.sem_charger_keba_daily_ev_target': S('20', { unit_of_measurement: 'kWh' }),
            'sensor.sem_charger_keba_daily_energy': kwhIn(12.5, unit),
        });
        assert.equal(el._remainingKwh('keba'), 7.5);
    });

    test(`Plan: the sun forecast reads in kWh from a sensor shown in ${unit}`, () => {
        const el = mount('sem-next-plan-card', {
            'sensor.sem_forecast_today_kwh': kwhIn(22.5, unit),
            'sensor.sem_forecast_tomorrow_kwh': kwhIn(12.5, unit),
            'sensor.sem_forecast_remaining_today_kwh': kwhIn(5, unit),
        });
        assert.equal(el._num('sensor.sem_forecast_tomorrow_kwh'), 12.5);
        assert.equal(el._num('sensor.sem_forecast_today_kwh'), 22.5);
        assert.equal(el._num('sensor.sem_forecast_remaining_today_kwh'), 5);
    });

    test(`battery size: a measured size shown in ${unit} reads in kWh`, () => {
        const got = batterySize({
            'sensor.sem_diag_battery_capacity': S('15', { unit_of_measurement: 'kWh' }),
            'sensor.sem_battery_measured_capacity_kwh': { ...kwhIn(12.5, unit), attributes: { unit_of_measurement: unit, device_class: 'energy_storage' } },
        });
        assert.deepEqual(got, { nominal: 15, usable: 12.5 });
    });

    test(`flow picture: the day's kWh of a user's sensor in ${unit} prints in kWh`, () => {
        const el = new (customElements.get('sem-system-diagram-card'))();
        el.setConfig({ entities: { solar: { daily_energy: 'sensor.my_solar_today' }, ev: { daily_energy: 'sensor.my_car_today' } } });
        el._scheduleUpdate = () => {};
        el.hass = hassOf({ 'sensor.my_solar_today': kwhIn(12.5, unit), 'sensor.my_car_today': kwhIn(7.5, unit) });
        assert.equal(el._rawOrMissing('daily_solar_energy'), '12.5');
        assert.equal(el._rawOrMissing('daily_ev_energy'), '7.5');
        assert.equal(el._dayKwh('daily_solar_energy'), 12.5, 'entities mode reads the day through _val');
    });
}

test('flow picture: a kWh sensor still prints as the sensor gives it', () => {
    const el = new (customElements.get('sem-system-diagram-card'))();
    el.setConfig({ entity_prefix: 'sensor.sem_' });
    el._scheduleUpdate = () => {};
    el.hass = hassOf({ 'sensor.sem_daily_ev_energy': S('7.50', { unit_of_measurement: 'kWh' }) });
    assert.equal(el._rawOrMissing('daily_ev_energy'), '7.50');
});

// ── Every card: the same text in kWh, Wh and MWh ───────────────────────────

const FIXED = Date.parse('2026-12-31T10:15:00Z');
const KWH = 12.5;
const FACTOR = { kWh: 1, Wh: 1000, MWh: 0.001 };
const DISCOVERY = ['sensor.sem_charger_keba_power', 'sensor.sem_battery_b1_power', 'sensor.sem_battery_power',
    'sensor.sem_solar_power', 'sensor.sem_ev_power', 'sensor.sem_grid_power', 'sensor.sem_home_consumption_power'];

/** Every SEM sensor reads 1234; SEM's energy sensors read `kwh` kWh, shown in `unit`. */
function hassIn(unit, kwh = KWH) {
    const sensor = (id) => (isEnergyId(id)
        ? { entity_id: id, state: String(kwh * FACTOR[unit]), attributes: { unit_of_measurement: unit } }
        : { entity_id: id, state: '1234', attributes: {} });
    const base = Object.fromEntries(DISCOVERY.map((id) => [id, sensor(id)]));
    // Settings are not converted (they are written back in their own unit): the same in every draw.
    const SETTINGS = {
        'number.sem_charger_keba_daily_ev_target': S('20', { unit_of_measurement: 'kWh', min: 0, max: 100, step: 1 }),
        'number.sem_charger_keba_ev_battery_capacity_kwh': S('60', { unit_of_measurement: 'kWh', min: 10, max: 120, step: 1, set_by_user: true }),
        'number.sem_charger_keba_target_soc': S('80', { unit_of_measurement: '%', min: 0, max: 100, step: 1 }),
        'select.sem_charger_keba_ev_target_type': S('kwh', { options: ['kwh', 'soc'] }),
        'number.sem_battery_capacity': S('15', { unit_of_measurement: 'kWh', min: 1, max: 100, step: 0.5 }),
    };
    const states = new Proxy(base, {
        get(t, k) {
            if (typeof k !== 'string') return undefined;
            if (k in t) return t[k];
            if (k in SETTINGS) return SETTINGS[k];
            return k.startsWith('sensor.') ? sensor(k) : undefined;
        },
    });
    return {
        states, language: 'en', locale: { language: 'en' },
        config: { currency: 'EUR', unit_system: { temperature: '°C' }, time_zone: 'UTC' },
        callWS: async () => ({}), callService: async () => ({}),
        connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
    };
}
// Home Assistant's own counters come as kWh from the recorder (#1245): the same in every draw.
const NAMES = ['solar', 'gridIn', 'gridOut', 'battIn', 'battOut', 'car', 'house', 'cost', 'income', 'saved', 'battSaved'];
const FEED = { status: 'ok', span: 'day', data: { sources: {} }, want() {}, ids: () => [], missing: () => [], lifetime: () => null,
    loading: () => false, view: () => ({ total: Object.fromEntries(NAMES.map((k) => [k, 3])), series: {}, shares: null, co2: null, devices: {} }) };

// Each card's tabs and folds, so the readers behind them are drawn too.
const VIEWS = {
    'sem-next-insights-card': ['power', 'battery', 'car', 'money', 'forecast'].map((tab) => ({ _tab: tab })),
    'sem-next-now-card': [{ _io: true, _house: true, _view: 'list' }, { _io: true, _view: 'flow' }],
    'sem-next-plan-card': ['today', 'tomorrow'].map((range) => ({ _range: range })),
};

function draw(tag, unit, kwh, view = {}) {
    const RealDate = globalThis.Date;
    class FixedDate extends RealDate {
        constructor(...a) { super(...(a.length ? a : [FIXED])); }
        static now() { return FIXED; }
    }
    globalThis.Date = FixedDate;
    try {
        const el = new (customElements.get(tag))();
        el.setConfig({ type: `custom:${tag}` });
        el._scheduleUpdate = () => {};
        el.hass = hassIn(unit, kwh);
        if ('_feed' in el) { el._feed = FEED; if ('_lastDiagKey' in el) { el._lastDiagKey = ''; el.hass = el._hass; } }
        Object.assign(el, view);
        // (Devices) chargers and batteries start open, so their rows are in the page
        return words(text(el.render()));
    } finally {
        globalThis.Date = RealDate;
    }
}

const DRAWN = CARDS.filter((t) => typeof customElements.get(t) === 'function');
// The cards that print one of SEM's energy sensors in this draw; the others print none of them.
const PRINTS_ENERGY = ['sem-next-devices-card', 'sem-next-insights-card', 'sem-next-now-card', 'sem-next-plan-card',
    'sem-next-system-card', 'sem-system-diagram-card'];

// A number printed with its own unit is right in any unit: "12500 Wh" is 12.5 kWh.
// A number in Wh printed as kWh is not touched here, so it still differs.
const asKwh = (s) => s.replace(/(\d+(?:\.\d+)?) (Wh|MWh)\b/g, (_m, n, u) => `${Number(n) / FACTOR[u]} kWh`);

for (const tag of DRAWN) {
    test(`${tag}: SEM's energy sensors in Wh or MWh print what they print in kWh`, () => {
        for (const view of [{}, ...(VIEWS[tag] || [])]) {
            const kwh = draw(tag, 'kWh', KWH, view);
            const at = JSON.stringify(view);
            assert.equal(asKwh(draw(tag, 'Wh', KWH, view)), kwh, `Wh ${at}`);
            assert.equal(asKwh(draw(tag, 'MWh', KWH, view)), kwh, `MWh ${at}`);
        }
    });
}

test('each tab drawn shows something of its own', () => {
    for (const [tag, views] of Object.entries(VIEWS)) {
        const seen = new Set([draw(tag, 'kWh', KWH)]);
        for (const view of views) {
            const out = draw(tag, 'kWh', KWH, view);
            assert.ok(!seen.has(out), `${tag} ${JSON.stringify(view)} draws a page already drawn`);
            seen.add(out);
        }
    }
});

test('the draw is not empty: these cards print the energy sensors, so a raw read would show', () => {
    const moved = DRAWN.filter((tag) => draw(tag, 'kWh', KWH) !== draw(tag, 'kWh', 37.5));
    assert.deepEqual(moved.sort(), [...PRINTS_ENERGY].sort());
});

test('the compare is not blind: a Wh number printed as kWh still differs', () => {
    assert.equal(asKwh('12500 Wh · 0.0125 MWh'), '12.5 kWh · 12.5 kWh');
    assert.notEqual(asKwh('12500 kWh'), '12.5 kWh');
});
