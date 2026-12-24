/**
 * (#1458) The reporter's wish: on today's sun row, what was made so far at the left and the
 * day's total (made + the forecast for the rest of today) at the end of the day.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { mount, S, text, giveEnergy } from './card-harness.js';

const EN = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8')).en;
const HOUR = 3600e3;
const DAY0 = Date.parse('2026-12-02T00:00:00+01:00');
const AT = Date.parse('2026-12-02T12:30:00+01:00');   // midday: sun made, sun still to come
const W = { unit_of_measurement: 'W' };
// (#1527) what the panels made today is Home Assistant's solar counter (util/ha-energy.js): MADE names it here
const MADE = 'made today';
const BASE = {
    [MADE]: S(4.2), 'sensor.sem_forecast_today_kwh': S(10.0),
    'sensor.sem_forecast_remaining_today_kwh': S(5.8), 'sensor.sem_forecast_tomorrow_kwh': S(9.9),
    'sensor.sem_solar_power': S(2000, W),
};

function card(states, w = 720) {
    const { [MADE]: made, ...rest } = states;
    const el = giveEnergy(mount('sem-next-plan-card', rest), { day: { total: { solar: made ? Number(made.state) : null } } });
    el._t = (k) => (k in EN ? EN[k] : k);
    el._w = w;
    el._range = 'today';
    el._stats = [8, 9, 10, 11].map((h, i) => ({ t: DAY0 + h * HOUR, w: [400, 900, 1400, 1800][i] }));
    const fc = {};
    [13, 14, 15, 16].forEach((h, i) => { fc[new Date(DAY0 + h * HOUR).toISOString()] = [2100, 1700, 1200, 500][i]; });
    el._fc = fc;
    return el;
}

/** the sun chips: [text, x of the chip's left edge] */
function chipsAt(el) {
    const d = el._chartData(el._plan());
    const out = text(el._chartSvg(d, el._plan()).svg);
    const rects = [...out.matchAll(/<rect x="([\d.]+)" y="22" width="([\d.]+)" height="18" rx="9"[^>]*><\/rect>\s*<text[^>]*font-weight="700"[^>]*>([^<]*kWh[^<]*)<\/text>/g)];
    return rects.map((m) => [m[3].trim(), Number(m[1]), Number(m[2])]);
}

test('midday: made so far on the left, the day total at the end', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const c = chipsAt(card(BASE));
    assert.deepEqual(c.map((x) => x[0]), ['4.2 kWh today', '10.0 kWh by evening']);
    assert.ok(c[0][1] < c[1][1], 'made is left of the total');
    assert.ok(c[0][1] + c[0][2] <= c[1][1], 'the two chips do not overlap');
});

test('no forecast for the rest of today: only the made figure, never a guessed total', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const states = { ...BASE };
    delete states['sensor.sem_forecast_remaining_today_kwh'];
    assert.deepEqual(chipsAt(card(states)).map((x) => x[0]), ['4.2 kWh today']);
    assert.deepEqual(chipsAt(card({ ...BASE, 'sensor.sem_forecast_remaining_today_kwh': S('unavailable') })).map((x) => x[0]), ['4.2 kWh today']);
});

test('nothing made known: the peak chip as before (the forecast by its own word)', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const states = { ...BASE };
    delete states[MADE];
    assert.deepEqual(chipsAt(card(states)).map((x) => x[0]), ['forecast 10.0 kWh']);
});

test('the sun is done for today: one chip, the day figure, as before', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-02T18:00:00+01:00') });
    const c = chipsAt(card({ ...BASE, [MADE]: S(10.3), 'sensor.sem_forecast_remaining_today_kwh': S(0) }));
    assert.deepEqual(c.map((x) => x[0]), ['10.3 kWh today · forecast 10.0 kWh']);
});

test('a phone lane too narrow for two chips: one chip at the peak, the made half kept first', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const c = chipsAt(card(BASE, 200));
    assert.equal(c.length, 1);
    assert.match(c[0][0], /^4\.2 kWh today/);
});

test('the card watches the remaining-today forecast, so the total moves with it', () => {
    assert.ok(card(BASE)._watchIds().includes('sensor.sem_forecast_remaining_today_kwh'));
});

test('on a phone both chips stay inside the plot, with the same margin on both sides', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    for (const w of [320, 390]) {
        const el = card(BASE, w);
        const d = el._chartData(el._plan());
        const { lay } = el._chartSvg(d, el._plan());
        const c = chipsAt(el);
        assert.ok(c.length >= 1, `${w}: a chip is drawn`);
        for (const [txt, x, cw] of c) {
            assert.ok(x >= 8 - 0.01, `${w}: "${txt}" starts ${x}, inside the left margin`);
            assert.ok(x + cw <= lay.W - 8 + 0.01, `${w}: "${txt}" ends ${x + cw}, past the right margin of ${lay.W}`);
        }
    }
});
