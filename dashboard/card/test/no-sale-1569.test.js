/**
 * (#1569) A battery with no Forcible-discharge power entity: Discharge said
 * "sells to the grid" and "Selling to grid" while SEM sent nothing. The mode
 * hint says SEM cannot sell; the Why? row says "cannot sell"; "It sells to
 * the grid now" waits for the status to say selling.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { commandLabel, plainReason, wouldVerb, WHY_VERBS, setsLimit } from '../src/util/why-rows.js';
import { batterySays, modeCannotKey } from '../src/util/battery-questions.js';
import { mount, S, text } from './card-harness.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const en = (k) => tr.en[k] || k;

const noSale = { device_kind: 'battery', device_id: 'b1', old: 'normal', new: 'no_sale', reason_code: 'battery_no_sale' };
const sale = { device_kind: 'battery', device_id: 'b1', old: 'normal', new: 'force_discharge 5000 W', reason_code: 'battery_manual_sell' };
const noCharge = { device_kind: 'battery', device_id: 'b1', old: 'normal', new: 'no_charge', reason_code: 'battery_no_charge' };

test('the mode hint says SEM cannot sell when no battery can', () => {
    assert.equal(modeCannotKey('force_discharge', { b1: noSale }), 'why_reason_battery_no_sale');
    assert.equal(modeCannotKey('force_charge', { b1: noCharge }), 'why_reason_battery_no_charge');
    // the live fallback (an old row) carries the verb, not the code
    assert.equal(modeCannotKey('force_discharge', { b1: { new: 'no_sale', reason_code: '', live: true } }), 'why_reason_battery_no_sale');
});

test('twins: a battery that sells, another mode, no record', () => {
    assert.equal(modeCannotKey('force_discharge', { b1: sale }), '');
    assert.equal(modeCannotKey('force_discharge', { b1: noSale, b2: sale }), '', 'one battery sells: the hint is true');
    assert.equal(modeCannotKey('auto', { b1: noSale }), '');
    assert.equal(modeCannotKey('force_charge', { b1: noSale }), '', 'a sale gap says nothing about a charge');
    assert.equal(modeCannotKey('force_discharge', undefined), '');
    assert.equal(modeCannotKey('force_discharge', {}), '');
});

test('the Why? row says SEM cannot, never that it sells', () => {
    for (const verb of ['no_sale', 'no_charge']) {
        assert.ok(WHY_VERBS.includes(verb), verb);
        assert.equal(commandLabel(verb, en), en(`why_verb_${verb}`));
        assert.equal(wouldVerb({ action: verb }, en), en(`next_act_${verb}`));
        assert.equal(setsLimit({ action: verb }), false);
    }
    assert.notEqual(en('next_act_no_sale'), en('next_act_force_discharge'));
    assert.equal(plainReason(noSale, en), en('why_reason_battery_no_sale'));
    assert.equal(plainReason(noCharge, en), en('why_reason_battery_no_charge'));
    assert.match(en('why_reason_battery_no_sale'), new RegExp(en('config_force_discharge_entity')), 'it names the field to set');
});

test('every language has the words and names its own field', () => {
    const keys = ['why_verb_no_sale', 'next_act_no_sale', 'why_reason_battery_no_sale',
        'why_verb_no_charge', 'next_act_no_charge', 'why_reason_battery_no_charge'];
    for (const [lang, table] of Object.entries(tr)) {
        for (const key of keys) {
            assert.ok(table[key], `${lang} ${key}`);
            if (lang !== 'en') assert.notEqual(table[key], tr.en[key], `${lang} ${key} is English`);
        }
        assert.ok(table.why_reason_battery_no_sale.includes(table.config_force_discharge_entity), lang);
    }
});

test('"It sells to the grid now" only while the battery status says selling', () => {
    assert.equal(batterySays({ powerW: -300, schedulerState: 'discharging_arbitrage', status: 'Selling' }).next.key, 'bq_next_selling');
    for (const status of ['Discharging', 'Idle', undefined]) {
        const next = batterySays({ powerW: -300, schedulerState: 'discharging_arbitrage', status }).next;
        assert.notEqual(next && next.key, 'bq_next_selling', String(status));
    }
});

// loaded after the harness, so it gets the harness's lit
const { batteryBody } = await import('../src/util/next-devices-battery.js');

test('Devices: Discharge on a battery SEM cannot sell from says so', () => {
    const states = (rec, status) => ({
        'select.sem_battery_mode': S('force_discharge', { options: ['auto', 'force_charge', 'force_discharge'] }),
        'sensor.sem_battery_soc': S(70), 'sensor.sem_battery_power': S(-300),
        'sensor.sem_battery_status': S(status, rec ? { per_battery_last_decision: { b1: rec } } : {}),
    });
    // the harness prints keys, and a hint with no text is not drawn: give the card English
    const body = (rec, status) => {
        const el = mount('sem-next-devices-card', states(rec, status));
        el._t = en;
        return text(batteryBody(el, { id: 'battery', type: 'battery' }));
    };
    const gap = body(noSale, 'Discharging');
    assert.ok(gap.includes(en('why_reason_battery_no_sale')), gap);
    assert.ok(!gap.includes(en('battery_mode_hint_force_discharge')), 'the hint still says it discharges to the grid');
    // twin: a sale that went out keeps the mode's own hint
    const sells = body(sale, 'Selling');
    assert.ok(sells.includes(en('battery_mode_hint_force_discharge')), sells);
    assert.ok(!sells.includes(en('why_reason_battery_no_sale')));
});

test('the built card carries the rule', () => {
    const bundle = readFileSync(new URL('../dist/sem-cards.js', import.meta.url), 'utf8');
    assert.ok(bundle.includes('why_reason_battery_no_sale') && bundle.includes('no_charge'));
});
