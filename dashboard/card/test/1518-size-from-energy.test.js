// (#1518) Nobody set SEM's own battery size and Home Assistant's Energy
// settings have one: the row says where the size in use comes from.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { batterySize, sizeFromEnergy } from '../src/util/battery-size.js';
import { groups } from '../src/util/next-settings.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const en = (k) => tr.en[k] ?? k;
const SIZE = 'sensor.sem_diag_battery_capacity';
const base = { 'sensor.sem_battery_soc': { state: '50', attributes: {} } };
const fromHa = { ...base, [SIZE]: { state: '10', attributes: { source: 'energy_settings' } } };
const own = { ...base, [SIZE]: { state: '12', attributes: {} } };
const options = { battery_charge_scheduler_enabled: true, battery_capacity_kwh: 15 };

const battery = (states) => groups(states, en, { options }).find((g) => g.key === 'battery');
const sizeRows = (states) => JSON.stringify(battery(states)).includes(tr.en.next_batt_from_ha);

test('the size row says in its dialog how a real 15 kWh battery keeps 15', () => {
    // a read-only row has no dialog, so the help is on the row where a size is typed
    const row = battery(fromHa).rows.find((r) => r.slot.option === 'battery_capacity_kwh');
    assert.ok(row, 'the row is there');
    assert.equal(row.help, tr.en.config_bs_capacity_in_use_help);
    assert.match(row.help, /15/);
    assert.ok(!battery(own).rows.some((r) => r.help === tr.en.config_bs_capacity_in_use_help));
});

test('the size sensor says when the size is Home Assistant\'s', () => {
    assert.equal(sizeFromEnergy(fromHa), true);
    assert.equal(sizeFromEnergy(own), false);
    assert.equal(sizeFromEnergy({}), false);
    assert.equal(batterySize(fromHa).nominal, 10);
});

test('the settings name the source only when it is Home Assistant\'s', () => {
    assert.equal(sizeRows(fromHa), true);
    assert.equal(sizeRows(own), false);
});

test('both texts exist in all 16 languages', () => {
    assert.equal(Object.keys(tr).length, 16);
    for (const lang of Object.keys(tr)) {
        for (const key of ['next_batt_from_ha', 'config_bs_capacity_in_use', 'config_bs_capacity_in_use_help']) assert.ok(tr[lang][key], lang + ' ' + key);
    }
});
