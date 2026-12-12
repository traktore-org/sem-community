import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { keptForDearUntil } from '../src/util/price-level.js';

// #1362 — a Saturday under a two-rate tariff holds one price. SEM now keeps
// the battery there for Monday's dear hours, and the Plan card said "One
// rate, so no waiting for cheap hours" beside a battery that was waiting.

const NOW = Date.parse('2026-12-12T02:00:00+01:00');
const MONDAY = '2026-12-14T06:00:00+01:00';
const states = (house) => ({ 'sensor.sem_charging_state': { attributes: { sink_verdicts: house ? { house } : {} } } });

test('a battery kept for the next dear hour names that hour', () => {
    assert.equal(keptForDearUntil(states({ state: 'held', until: MONDAY }), NOW), Date.parse(MONDAY));
});

test('a weekday cheap hour names no end, so the old sentence stays', () => {
    assert.ok(Number.isNaN(keptForDearUntil(states({ state: 'held', until: null }), NOW)));
});

test('an open house is not kept', () => {
    assert.ok(Number.isNaN(keptForDearUntil(states({ state: 'open', until: MONDAY }), NOW)));
});

test('an end already past, no verdict and no sensor are not kept', () => {
    assert.ok(Number.isNaN(keptForDearUntil(states({ state: 'held', until: '2026-12-11T06:00:00+01:00' }), NOW)));
    assert.ok(Number.isNaN(keptForDearUntil(states(null), NOW)));
    assert.ok(Number.isNaN(keptForDearUntil({}, NOW)));
    assert.ok(Number.isNaN(keptForDearUntil(undefined, NOW)));
});

test('the Plan card says it in place of "one rate, no waiting"', () => {
    const src = readFileSync(new URL('../src/cards/sem-next-plan-card.js', import.meta.url), 'utf8');
    assert.match(src, /keptForDearUntil\(this\._hass\?\.states\)/);
    assert.match(src, /next_kept_for_dear/);
});

test('every language has the sentence, with the hour in it', () => {
    const all = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, table] of Object.entries(all)) {
        assert.ok(String(table.next_kept_for_dear || '').includes('{until}'), lang);
    }
});
