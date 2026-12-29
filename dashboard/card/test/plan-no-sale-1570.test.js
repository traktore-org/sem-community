/**
 * (#1570) With no battery that can sell, the plan carries no sale and no money,
 * and says why (`arbitrage.reason_code = 'no_sale_control'`). The Plan card shows that
 * reason in the user's language, never the advisor's English line or a profit.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { arbReason } from '../src/util/plan-why.js';
import { mount, S, text } from './card-harness.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const EN = tr.en;
const en = (k) => (k in EN ? EN[k] : k);
const NO_SALE = { enabled: true, opportunity: false, est_profit: 0, charge_kwh: 0,
    reason: 'no battery can sell: none has a Forcible-discharge power entity SEM can use',
    charge_blocks: [], discharge_blocks: [], reason_code: 'no_sale_control' };
const SALE = { enabled: true, opportunity: true, est_profit: 1.2, charge_kwh: 4,
    reason: 'buy 4.0 kWh @ ~0.10, deliver 3.7 kWh @ ~0.50 — est +1.20',
    charge_blocks: [], discharge_blocks: [], reason_code: null };

test('no battery can sell: the words that say so', () => {
    assert.equal(arbReason(NO_SALE, en), EN.why_reason_battery_no_sale);
    assert.match(arbReason(NO_SALE, en), /Forcible-discharge/);
});

test('twins: the advisor reason, an old plan with no code, nothing', () => {
    assert.equal(arbReason(SALE, en), SALE.reason);
    const { reason_code: code, ...old } = SALE;
    assert.equal(code, null);
    assert.equal(arbReason(old, en), SALE.reason);
    assert.equal(arbReason({ ...SALE, reason: '' }, en), '');
    assert.equal(arbReason(null, en), '');
    assert.equal(arbReason(undefined, en), '');
});

test('every language has the words', () => {
    assert.equal(Object.keys(tr).length, 16);
    for (const [lang, table] of Object.entries(tr)) {
        assert.ok(String(table.why_reason_battery_no_sale || '').length > 20, lang);
    }
});

function card(arb) {
    const el = mount('sem-next-plan-card', {
        'sensor.sem_energy_plan': S('ok', { computed_at: '2026-07-29T17:00:00+02:00', arbitrage: arb }),
    });
    el._t = en;
    return el;
}

test('the Plan card: no money, the reason, in the arbitrage row', () => {
    // the advisor's own line rides along: the card must not show it
    const el = card({ ...NO_SALE, reason: SALE.reason });
    const out = text(el._expectedSec(el._plan(), el._model()));
    assert.ok(out.includes(EN.next_arbitrage), 'the row is there: the user switched it on');
    assert.ok(out.includes(EN.why_reason_battery_no_sale));
    assert.ok(!out.includes('est +'), 'not the advisor line');
    // the twin shows its money: the check above can fail
    const twin = card(SALE);
    const got = text(twin._expectedSec(twin._plan(), twin._model()));
    assert.ok(got.includes('1.2') || got.includes('1,2'), got);
    assert.ok(!got.includes(EN.why_reason_battery_no_sale));
});

test('the shipped bundle carries the rule', () => {
    const dist = readFileSync(new URL('../dist/sem-cards.js', import.meta.url), 'utf8');
    assert.ok(dist.includes('no_sale_control'));
});
