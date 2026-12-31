/**
 * (#1458) The Plan's sun bubble said today's forecast with the words "kWh today":
 * 10.0 kWh, while Now and Insights said 11.4 kWh made. "kWh today" is what the
 * panels made, on every screen; the forecast carries its own word.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { mount, S, text, giveEnergy } from './card-harness.js';

const WORDS = JSON.parse(fs.readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const EN = WORDS.en;
const HOUR = 3600e3;
// the report: 23:47 in Zurich, 11.4 kWh made, 10.0 kWh forecast, 9.9 kWh tomorrow
const AT = Date.parse('2026-12-02T23:47:00+01:00');
const DAY0 = Date.parse('2026-12-02T00:00:00+01:00');
const W = { unit_of_measurement: 'W' };
// (#1527) what the panels made today is Home Assistant's solar counter (util/ha-energy.js): MADE names it here
const MADE = 'made today';
const REPORT = {
    [MADE]: S(11.4), 'sensor.sem_forecast_today_kwh': S(10.0),
    'sensor.sem_forecast_tomorrow_kwh': S(9.9), 'sensor.sem_solar_power': S(0, W),
};

/** the card with the real words of one language (English by default) */
function card(tag, states, words = EN) {
    const { [MADE]: made, ...rest } = states;
    const el = mount(tag, rest);
    el._t = (k) => (k in words ? words[k] : (k in EN ? EN[k] : k));
    const kwh = made && Number.isFinite(Number(made.state)) ? Number(made.state) : null;
    return giveEnergy(el, { day: { total: { solar: kwh } } }, { ids: ['sensor.pv_total'] });
}

/** the measured hours of the reported day: 09:00–16:00, 11.4 kWh in all */
function madeHours() {
    const w = [400, 1300, 1500, 2100, 2000, 1800, 1500, 800];
    return w.map((x, i) => ({ t: DAY0 + (9 + i) * HOUR, w: x }));
}

const chips = (out) => [...out.matchAll(/font-weight="700" fill="[^"]*">([^<]*kWh[^<]*)<\/text>/g)].map((m) => m[1].trim());

test('the report: at 23:47 the Today chart says 11.4 kWh made today, the 10.0 is the forecast', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const el = card('sem-next-plan-card', REPORT);
    el._range = 'today';
    el._stats = madeHours();
    el._fc = {};
    const d = el._chartData(el._plan());
    assert.ok(d.sun.peak && d.sun.peak.actual, 'the peak is a measured hour');
    const out = text(el._chartSvg(d, el._plan()).svg);
    assert.deepEqual(chips(out), ['11.4 kWh today · forecast 10.0 kWh']);
    assert.doesNotMatch(out, /10\.0 kWh today/);
});

test('the morning: what was made so far today, and the forecast by its own word', () => {
    const el = card('sem-next-plan-card', { ...REPORT, [MADE]: S(0.8) });
    const now = Date.parse('2026-12-02T10:00:00+01:00');
    const noon = Date.parse('2026-12-02T12:00:00+01:00');
    const chip = el._sunChip({ now, sun: { totalKwh: 10.6 } }, { s: noon, e: noon + HOUR });
    assert.equal(chip, '0.8 kWh today · forecast 10.0 kWh');
});

test("tomorrow's peak has only a forecast: its day names it", () => {
    const el = card('sem-next-plan-card', REPORT);
    const noon = Date.parse('2026-12-03T12:00:00+01:00');
    assert.equal(el._sunChip({ now: AT, sun: { totalKwh: 8.0 } }, { s: noon, e: noon + HOUR }), '9.9 kWh tomorrow');
    // no tomorrow sensor: the lane's own hours, all forecast, still tomorrow's
    const bare = card('sem-next-plan-card', { [MADE]: S(11.4) });
    assert.equal(bare._sunChip({ now: AT, sun: { totalKwh: 8.0 } }, { s: noon, e: noon + HOUR }), '8.0 kWh tomorrow');
});

test('a missing reading never moves the other figure under its word', () => {
    const noon = Date.parse('2026-12-02T12:00:00+01:00');
    const peak = { s: noon, e: noon + HOUR };
    // no measured day: the forecast alone, with the forecast word
    const noMade = card('sem-next-plan-card', { 'sensor.sem_forecast_today_kwh': S(10.0) });
    assert.equal(noMade._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, peak), 'forecast 10.0 kWh');
    const dark = card('sem-next-plan-card', { [MADE]: S('unavailable'), 'sensor.sem_forecast_today_kwh': S(10.0) });
    assert.equal(dark._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, peak), 'forecast 10.0 kWh');
    // no forecast: what was made, with the today word
    const noFc = card('sem-next-plan-card', { [MADE]: S(11.4) });
    assert.equal(noFc._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, peak), '11.4 kWh today');
    // neither: the lane's sum mixes measured and forecast hours, so it names no kind
    const none = card('sem-next-plan-card', {});
    assert.equal(none._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, peak), '11.2 kWh');
});

test('one label, one number: every "kWh today" for the sun on Now and Plan is the made figure', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const now = card('sem-next-now-card', REPORT);
    const io = text(now._ioList());
    const plan = card('sem-next-plan-card', REPORT);
    plan._range = 'today';
    plan._stats = madeHours();
    plan._fc = {};
    const d = plan._chartData(plan._plan());
    const chart = text(plan._chartSvg(d, plan._plan()).svg);
    const today = [...`${io}\n${chart}`.matchAll(/(\d+\.\d) kWh today/g)].map((m) => m[1]);
    assert.ok(today.length >= 2, `both screens say the day: ${today}`);
    assert.deepEqual([...new Set(today)], ['11.4']);
});

test('the Plan card draws again when the made figure moves', () => {
    const el = card('sem-next-plan-card', REPORT);
    // the counter Home Assistant's Energy settings name for the sun
    assert.ok(el._watchIds().includes('sensor.pv_total'));
});

test('in every language the made half reads as the Now screen writes it', (t) => {
    t.mock.timers.enable({ apis: ['Date'], now: AT });
    const noon = Date.parse('2026-12-02T12:00:00+01:00');
    for (const [lang, words] of Object.entries(WORDS)) {
        const now = card('sem-next-now-card', REPORT, words);
        const plan = card('sem-next-plan-card', REPORT, words);
        const made = plan._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, { s: noon, e: noon + HOUR }).split(' · ')[0];
        assert.ok(made.includes('11.4'), `${lang}: ${made}`);
        assert.ok(text(now._ioList()).includes(made), `${lang}: Now does not say "${made}"`);
    }
});

test('a narrow lane keeps the made half; the forecast half needs room', () => {
    const el = card('sem-next-plan-card', REPORT);
    const noon = Date.parse('2026-12-02T12:00:00+01:00');
    const pk = { s: noon, e: noon + HOUR };
    assert.equal(el._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, pk, 120), '11.4 kWh today');
    assert.equal(el._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, pk, 400), '11.4 kWh today · forecast 10.0 kWh');
    // the forecast alone is never cut away
    const noMade = card('sem-next-plan-card', { 'sensor.sem_forecast_today_kwh': S(10.0) });
    assert.equal(noMade._sunChip({ now: AT, sun: { totalKwh: 11.2 } }, pk, 60), 'forecast 10.0 kWh');
    // drawn on a phone: the lane passes its own limit
    const phone = card('sem-next-plan-card', REPORT);
    phone._w = 300;
    phone._range = 'today';
    phone._stats = madeHours();
    phone._fc = {};
    const prev = Date.now;
    Date.now = () => AT;
    try {
        const d = phone._chartData(phone._plan());
        assert.deepEqual(chips(text(phone._chartSvg(d, phone._plan()).svg)), ['11.4 kWh today']);
    } finally { Date.now = prev; }
});
