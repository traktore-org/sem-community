/**
 * (#1510) A home with no car read "Battery · auto → stops powering the car"
 * while cheap grid power let the pack keep its charge. The limit's words
 * name no cause; the reason sentence says why.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { changeLabel, commandLabel, wouldVerb } from '../src/util/why-rows.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const tOf = (lang) => (k) => tr[lang][k] || tr.en[k] || k;
const CAR = { en: /\bcars?\b/i, sv: /\bbil(en|ar|arna)?\b/i, de: /\bautos?\b/i };

// the two rows from the report: the hold starts, and ends again
const held = { device_kind: 'battery', device_id: 'b1', old: 'normal', new: 'limit_discharge', reason_code: 'battery_house_held' };
const back = { device_kind: 'battery', device_id: 'b1', old: 'limit_discharge', new: 'normal', reason_code: 'battery_normal' };

for (const lang of Object.keys(CAR)) {
    test(`${lang}: the hold and its end name no car`, () => {
        const t = tOf(lang);
        for (const rec of [held, back]) {
            const label = changeLabel(rec, t);
            assert.ok(label.includes(t('why_verb_limit_discharge')), label);
            // German spells the mode name "auto" like its word for car: check the limit's side
            const limitSide = label.split(' → ').filter((w) => w !== t('why_verb_normal')).join(' → ');
            assert.equal(limitSide, t('why_verb_limit_discharge'));
            assert.doesNotMatch(limitSide, CAR[lang], label);
        }
        assert.doesNotMatch(commandLabel('limit_discharge 1500 W', t), CAR[lang]);
        assert.doesNotMatch(commandLabel('no_limit', t), CAR[lang]);
        assert.doesNotMatch(wouldVerb({ kind: 'battery', action: 'limit_discharge' }, t), CAR[lang]);
        assert.doesNotMatch(wouldVerb({ kind: 'battery', action: 'no_limit' }, t), CAR[lang]);
    });
}

test('the reporter\'s Swedish row reads the new words', () => {
    assert.equal(changeLabel(held, tOf('sv')), 'auto → urladdning begränsad');
});
