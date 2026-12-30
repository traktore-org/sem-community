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
import { focusBlock, planRows, chartWindow } from '../src/util/next-plan-chart.js';
import { mount, S, TZ } from './card-harness.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const EN = tr.en;
const en = (k) => (k in EN ? EN[k] : k);
const HELD = { 'sensor.sem_charging_state': S('idle', { sink_verdicts: { house: { sink: 'house', state: 'held', reason: 'kept for the peak limit' } } }) };
const OPEN = { 'sensor.sem_charging_state': S('idle', { sink_verdicts: { house: { sink: 'house', state: 'open', reason: 'expensive hour' } } }) };
const record = (...codes) => ({ 'sensor.sem_battery_status': S('discharging', {
    per_battery_last_decision: Object.fromEntries(codes.map((c, i) => ['b' + (i + 1), { reason_code: c, params: {} }])) }) });
// the battery is held this cycle, and its record says why
const batt = (...codes) => ({ ...HELD, ...record(...codes) });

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

test('review: a record that outlived the hold says nothing', () => {
    // the hold ended and the next command looked the same, so no new record was written
    assert.equal(keptNowReason({ ...OPEN, ...record('battery_peak_hold_cover') }, en), '');
    // no verdict this cycle is not a hold either
    assert.equal(keptNowReason(record('battery_peak_hold_cover'), en), '');
    assert.equal(keptNowReason({ 'sensor.sem_charging_state': S('idle', {}), ...record('battery_peak_hold') }, en), '');
    // held, but the battery does something else (a car charges): the old words
    assert.equal(keptNowReason({ ...HELD, ...record('battery_normal') }, en), '');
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

test('the Plan card: the plan of the report, through the chart, at 12:42', () => {
    // the house buys 12:26 – 14:00 and again from 20:00; the battery feeds it in between
    const now = Date.parse('2026-12-30T12:42:00+01:00');
    const slot = (from, to, w) => ({ start: '2026-12-30T' + from + ':00+01:00', end: '2026-12-30T' + to + ':00+01:00', home_grid_w: w });
    const plan = { computed_at: '2026-12-30T12:26:00+01:00', blocks: [], demands: [], slots: [
        slot('12:26', '13:00', 190), slot('13:00', '14:00', 190), slot('14:00', '20:00', 0), slot('20:00', '23:00', 1300)] };
    const rows = planRows({ win: chartWindow(now, 'today', TZ), nowMs: now, plan });
    const grid = rows.find((r) => r.kind === 'grid');
    assert.equal(grid.blocks.length, 2);
    const el = card(batt('battery_peak_hold_cover'));
    const running = focusBlock(rows, now, null);
    assert.equal(running.row.kind, 'grid');
    assert.equal(running.run, true, 'the chart marks the block over now');
    assert.equal(el._focusReason(running, plan), EN.why_reason_battery_peak_hold_cover);
    // the user picked the evening block: the live reason is not about that hour
    const picked = focusBlock(rows, now, 'grid:' + grid.blocks[1].s);
    assert.equal(picked.run, false);
    assert.equal(el._focusReason(picked, plan), EN.next_reason_house_grid);
    // an hour later the first block is over: nothing runs on the grid row
    const later = planRows({ win: chartWindow(now, 'today', TZ), nowMs: now + 2 * 3.6e6, plan });
    assert.ok(!later.find((r) => r.kind === 'grid').blocks.some((x) => x.run));
});

test('the Plan card: no kept reason, the old words', () => {
    assert.equal(card(batt('battery_normal'))._focusReason(block(true), {}), EN.next_reason_house_grid);
    assert.equal(card({ ...OPEN, ...record('battery_peak_hold_cover') })._focusReason(block(true), {}), EN.next_reason_house_grid);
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
