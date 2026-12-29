/**
 * (#1571) A Solplanet sale went out as 0 W: "Plus charges, minus discharges"
 * made it a minus number, and Schedule Output Power takes 0 to 10000 W. The
 * row's own reason names the setting to change; the mode hint shows it too.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { plainReason } from '../src/util/why-rows.js';
import { modeCannotKey } from '../src/util/battery-questions.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const en = (k) => tr.en[k] || k;

const row = (verb, code) => ({ device_kind: 'battery', device_id: 'b1', old: 'normal', new: verb, reason_code: code });
const sale = row('force_discharge 5000 W', 'battery_manual_sell');

test('the mode hint gives the row its own reason', () => {
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_sale_no_minus') }), 'why_reason_battery_sale_no_minus');
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_sale_no_plus') }), 'why_reason_battery_sale_no_plus');
    assert.equal(modeCannotKey('force_charge', { b1: row('no_charge', 'battery_charge_sign') }), 'why_reason_battery_charge_sign');
    // a second battery with no control at all: the sign row still names the setting
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_no_sale'), b2: row('no_sale', 'battery_sale_no_minus') }),
        'why_reason_battery_sale_no_minus');
});

test('twins: the #1569 reason, another code, a battery that sells', () => {
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_no_sale') }), 'why_reason_battery_no_sale');
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_manual_sell') }), 'why_reason_battery_no_sale', 'only the sign codes are taken');
    assert.equal(modeCannotKey('force_charge', { b1: row('no_charge', 'battery_sale_no_minus') }), 'why_reason_battery_no_charge', 'a sale code is not a charge reason');
    assert.equal(modeCannotKey('force_discharge', { b1: row('no_sale', 'battery_sale_no_minus'), b2: sale }), '', 'one battery sells');
});

test('the Why? row names the setting to pick', () => {
    const text = plainReason(row('no_sale', 'battery_sale_no_minus'), en);
    assert.equal(text, en('why_reason_battery_sale_no_minus'));
    assert.ok(text.includes(en('config_setpoint_model')) && text.includes(en('config_setpoint_model_signed')));
    assert.ok(plainReason(row('no_sale', 'battery_sale_no_plus'), en).includes(en('config_setpoint_model_inverted')));
    assert.ok(plainReason(row('no_charge', 'battery_charge_sign'), en).includes(en('config_battery_bidirectional')));
});
