import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { keptForDear, savedForDearer } from '../src/util/price-level.js';

// #1506 — a 2 kWh battery under hourly prices was empty at 08:00 (3 SEK),
// before the dearest hour at 17:00 (5 SEK). SEM now saves it in the mid-priced
// hours, and the Plan card says so with the hour the battery waits for.

const NOW = Date.parse('2026-12-23T08:00:00+01:00');
const FIVE = '2026-12-23T17:00:00+01:00';
const CODE = 'battery_saved_for_dearer';
const states = (house) => ({ 'sensor.sem_charging_state': { attributes: { sink_verdicts: house ? { house } : {} } } });

test('a battery saved for dearer hours names the hour they start', () => {
    assert.deepEqual(savedForDearer(states({ state: 'held', until: FIVE, code: CODE }), NOW), { saved: true, until: Date.parse(FIVE) });
});

test('no hour, or one already past, is still saved, with no hour', () => {
    for (const until of [null, '2026-12-23T07:00:00+01:00']) {
        const got = savedForDearer(states({ state: 'held', until, code: CODE }), NOW);
        assert.equal(got.saved, true);
        assert.ok(Number.isNaN(got.until));
    }
});

test('another hold, an open house, no verdict and no sensor are not saved', () => {
    assert.equal(savedForDearer(states({ state: 'held', until: FIVE, code: 'battery_kept_for_dear' }), NOW).saved, false);
    assert.equal(savedForDearer(states({ state: 'held', until: null }), NOW).saved, false);
    assert.equal(savedForDearer(states({ state: 'open', until: FIVE, code: CODE }), NOW).saved, false);
    assert.equal(savedForDearer(states(null), NOW).saved, false);
    assert.equal(savedForDearer({}, NOW).saved, false);
    assert.equal(savedForDearer(undefined, NOW).saved, false);
});

test('it is not read as the cheap-rate hold, which has other words', () => {
    assert.equal(keptForDear(states({ state: 'held', until: FIVE, code: CODE }), NOW).kept, false);
});

test('the Plan card says it under the plan', () => {
    const src = readFileSync(new URL('../src/cards/sem-next-plan-card.js', import.meta.url), 'utf8');
    assert.match(src, /savedForDearer\(this\._hass\?\.states\)/);
    assert.match(src, /next_saved_for_dearer'/);
    assert.match(src, /next_saved_for_dearer_open/);
});

test('every language has the three sentences, the hour in one only', () => {
    const all = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
    assert.equal(Object.keys(all).length, 16);
    for (const [lang, table] of Object.entries(all)) {
        assert.equal(String(table.next_saved_for_dearer || '').split('{until}').length, 2, lang);
        assert.ok(String(table.next_saved_for_dearer_open || '').length > 8, lang);
        assert.ok(!String(table.next_saved_for_dearer_open).includes('{'), lang);
        assert.ok(String(table.why_reason_battery_saved_for_dearer || '').length > 20, lang);
        assert.ok(!String(table.why_reason_battery_saved_for_dearer).includes('{'), lang);
        if (lang !== 'en') assert.notEqual(table.next_saved_for_dearer_open, all.en.next_saved_for_dearer_open, lang);
    }
});
