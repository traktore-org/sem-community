import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { keptForDear } from '../src/util/price-level.js';

// #1362 — a Saturday under a two-rate tariff holds one price. SEM now keeps
// the battery there for Monday's dear hours, and the Plan card said "One
// rate, so no waiting for cheap hours" beside a battery that was waiting.

const NOW = Date.parse('2026-12-12T02:00:00+01:00');
const MONDAY = '2026-12-14T06:00:00+01:00';
const CODE = 'battery_kept_for_dear';
const states = (house) => ({ 'sensor.sem_charging_state': { attributes: { sink_verdicts: house ? { house } : {} } } });

test('a battery kept for the next dear hour names that hour', () => {
    assert.deepEqual(keptForDear(states({ state: 'held', until: MONDAY, code: CODE }), NOW), { kept: true, until: Date.parse(MONDAY) });
});

test('a tariff that cannot name the hour is still kept, with no hour', () => {
    const got = keptForDear(states({ state: 'held', until: null, code: CODE }), NOW);
    assert.equal(got.kept, true);
    assert.ok(Number.isNaN(got.until));
});

test('kept full through the weekend names the hour too', () => {
    assert.equal(keptForDear(states({ state: 'held', until: MONDAY, code: 'battery_keep_full' }), NOW).kept, true);
});

test('a weekday cheap hour names no end and has no such code, so the old sentence stays', () => {
    assert.equal(keptForDear(states({ state: 'held', until: null }), NOW).kept, false);
    assert.equal(keptForDear(states({ state: 'held', until: null, code: 'battery_keep_full' }), NOW).kept, false);
});

test('an open house is not kept', () => {
    assert.equal(keptForDear(states({ state: 'open', until: MONDAY, code: CODE }), NOW).kept, false);
});

test('an end already past, no verdict and no sensor are not kept', () => {
    assert.equal(keptForDear(states({ state: 'held', until: '2026-12-11T06:00:00+01:00' }), NOW).kept, false);
    assert.equal(keptForDear(states(null), NOW).kept, false);
    assert.equal(keptForDear({}, NOW).kept, false);
    assert.equal(keptForDear(undefined, NOW).kept, false);
});

test('the Plan card says it in place of "one rate, no waiting"', () => {
    const src = readFileSync(new URL('../src/cards/sem-next-plan-card.js', import.meta.url), 'utf8');
    assert.match(src, /keptForDear\(this\._hass\?\.states\)/);
    assert.match(src, /next_kept_for_dear'/);
    assert.match(src, /next_kept_for_dear_open/);
});

test('every language has both sentences, the hour in one and not in the other', () => {
    const all = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    for (const [lang, table] of Object.entries(all)) {
        assert.equal(String(table.next_kept_for_dear || '').split('{until}').length, 2, lang);
        assert.ok(String(table.next_kept_for_dear_open || '').length > 10, lang);
        assert.ok(!String(table.next_kept_for_dear_open).includes('{'), lang);
    }
});
