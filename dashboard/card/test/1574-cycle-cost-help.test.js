// (#1574) The cycle cost row says in its dialog what the number means:
// the wear each way, counted twice for a stored kWh, and how to work it out.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { groups } from '../src/util/next-settings.js';

const tr = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8'));
const en = (k) => tr.en[k] ?? k;
const states = { 'sensor.sem_battery_soc': { state: '50', attributes: {} } };
const options = { battery_charge_scheduler_enabled: true, battery_cycle_cost: 0.02 };

test('the cycle cost row carries the help', () => {
    const battery = groups(states, en, { options }).find((g) => g.key === 'battery');
    const row = battery.rows.find((r) => r.slot.option === 'battery_cycle_cost');
    assert.ok(row, 'the row is there');
    assert.equal(row.help, tr.en.config_help_bs_cycle_cost);
    assert.match(row.help, /twice/);
    assert.match(row.help, /× 2 ×/);
});

test('no other row took the help', () => {
    const all = groups(states, en, { options }).flatMap((g) => g.rows || []);
    assert.equal(all.filter((r) => r.help === tr.en.config_help_bs_cycle_cost).length, 1);
});
