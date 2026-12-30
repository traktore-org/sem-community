/**
 * (#1566) The Plan card said "The battery is empty or held, so the house buys
 * from the grid" while the battery gave 747 W: it was kept for the peak limit
 * and covered what the house may not buy. The running "From grid" block now
 * says the battery's live reason, and the sentence for that cover is true
 * below the limit too (4.8 kW under a 5 kW limit).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { keptNowReason, KEPT_CODES } from '../src/util/plan-why.js';
import { mount, S } from './card-harness.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const EN = tr.en;
const en = (k) => (k in EN ? EN[k] : k);
const batt = (...codes) => ({ 'sensor.sem_battery_status': S('discharging', {
    per_battery_last_decision: Object.fromEntries(codes.map((c, i) => ['b' + (i + 1), { reason_code: c, params: {} }])) }) });

test('the report: kept for the peak limit, the battery helps — the card says that', () => {
    assert.equal(keptNowReason(batt('battery_peak_hold_cover'), en), EN.why_reason_battery_peak_hold_cover);
    assert.match(EN.why_reason_battery_peak_hold_cover, /kept for the peak limit/);
    assert.match(EN.why_reason_battery_peak_hold_cover, /battery helps/);
    // 4.8 kW under a 5 kW limit is not "more than the limit allows"
    assert.doesNotMatch(EN.why_reason_battery_peak_hold_cover, /more than/);
});

test('every kept reason has its sentence; any other reason gives nothing', () => {
    for (const code of KEPT_CODES) {
        assert.equal(keptNowReason(batt(code), en), EN['why_reason_' + code], code);
        assert.ok(String(EN['why_reason_' + code] || '').length > 20, code);
    }
    // twins: a battery that feeds the house, no record, no sensor, a code with no sentence
    assert.equal(keptNowReason(batt('battery_normal'), en), '');
    assert.equal(keptNowReason(batt(), en), '');
    assert.equal(keptNowReason({}, en), '');
    assert.equal(keptNowReason(undefined, en), '');
    assert.equal(keptNowReason(batt('battery_peak_hold'), (k) => k), '');
});

test('two batteries: the one that helps is named first', () => {
    assert.equal(keptNowReason(batt('battery_peak_hold', 'battery_peak_hold_cover'), en), EN.why_reason_battery_peak_hold_cover);
    assert.equal(keptNowReason(batt('battery_normal', 'battery_house_held'), en), EN.why_reason_battery_house_held);
});

function card(states) {
    const el = mount('sem-next-plan-card', { 'sensor.sem_energy_plan': S('ok', { computed_at: '2026-12-30T12:26:00+01:00' }), ...states });
    el._t = en;
    return el;
}
const block = (run) => ({ run, provisional: false, s: 0, e: 3.6e6, kwh: 0.3, row: { kind: 'grid', key: 'grid' } });

test('the Plan card: the running "From grid" block says the live reason', () => {
    const el = card(batt('battery_peak_hold_cover'));
    assert.equal(el._focusReason(block(true), el._plan()), EN.why_reason_battery_peak_hold_cover);
    // a block that is not running keeps the plan's own words: the live reason is about now
    assert.equal(el._focusReason(block(false), el._plan()), EN.next_reason_house_grid);
});

test('the Plan card: no kept reason, the old words', () => {
    assert.equal(card(batt('battery_normal'))._focusReason(block(true), {}), EN.next_reason_house_grid);
    assert.equal(card({})._focusReason(block(true), {}), EN.next_reason_house_grid);
});

test('every language has the new sentence, and no two share it', () => {
    assert.equal(Object.keys(tr).length, 16);
    const seen = new Set();
    for (const [lang, table] of Object.entries(tr)) {
        const s = String(table.why_reason_battery_peak_hold_cover || '');
        assert.ok(s.length > 15, lang);
        assert.ok(!seen.has(s), lang + ' repeats another language');
        seen.add(s);
        // two sentences: kept for the limit, then why it helps
        assert.ok(/[.。]\s*\S/.test(s), lang + ': ' + s);
    }
});

test('the shipped bundle carries the rule', () => {
    const dist = readFileSync(new URL('../dist/sem-cards.js', import.meta.url), 'utf8');
    assert.ok(dist.includes('battery_saved_for_dearer') && dist.includes('battery_peak_hold_cover'));
    // the sentences ship in the language files next to the bundle
    const words = readFileSync(new URL('../sem-localize.js', import.meta.url), 'utf8');
    assert.ok(words.includes(EN.why_reason_battery_peak_hold_cover));
});
