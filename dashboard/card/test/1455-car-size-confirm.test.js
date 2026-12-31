/**
 * (#1455) A car size that reads "not set" can be confirmed: OK with the
 * shown number saves it. Before, OK with an unchanged number saved nothing,
 * so a 40 kWh car could never leave "not set" (and @Schariez's 81 kWh row
 * could not be fixed from the card).
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { mount, S, writes } from './card-harness.js';
import { groups, applyPlan } from '../src/util/next-settings.js';

const { chargerBody } = await import('../src/util/next-devices-charger.js');
const CAP = 'number.sem_charger_goe_ev_battery_capacity_kwh';
const capState = (setByUser, v = 40) => S(v, { min: 10, max: 120, step: 1, unit_of_measurement: 'kWh', set_by_user: setByUser });

test('the edit dialog: saveSame commits the shown number; a plain row still does not', () => {
    const el = mount('sem-next-devices-card', {});
    const got = [];
    const spec = { kind: 'number', value: 40, min: 10, max: 120, onCommit: (v) => got.push(v) };
    el._editOk(spec, [{ get: () => 40 }], () => {});
    assert.deepEqual(got, [], 'unchanged on a set row: nothing');
    el._editOk({ ...spec, saveSame: true }, [{ get: () => 40 }], () => {});
    assert.deepEqual(got, [40], 'unchanged on a not-set row: saved');
    el._editOk({ ...spec, saveSame: true }, [{ get: () => NaN }], () => {});
    assert.deepEqual(got, [40], 'a blank box still saves nothing');
});

function capRow(setByUser) {
    const st = { 'switch.sem_observer_mode': S('off'), 'sensor.sem_charging_state': S('idle'),
        'sensor.sem_charger_goe_power': S(0, { charger_name: 'Go-e' }), [CAP]: capState(setByUser) };
    const el = mount('sem-next-devices-card', st);
    el._chargers = ['goe'];
    el._freezeEntity = () => {};
    // the one edit dialog, recorded: its spec is what OK commits
    el._editDialog = (spec) => { el.__lastEdit = spec; el.__dlg.opened.push(spec); return {}; };
    const rows = [];
    const real = el._setRow.bind(el);
    el._setRow = (o) => { rows.push(o); return real(o); };
    chargerBody(el, { cid: 'goe', type: 'charger' });
    const row = rows.find((o) => o.label === el._lbl('next_more_capacity'));
    assert.ok(row, 'the car size row is drawn');
    return { el, row };
}

test('Devices: OK on a "not set" car size writes the number, so the size becomes the owner\'s', () => {
    const { el, row } = capRow(false);
    assert.equal(row.value, 'next_not_set');
    row.onTap();
    assert.equal(el.__dlg.opened.length, 1, 'the dialog opened');
    // the dialog's OK, with the number it showed
    const spec = el.__lastEdit;
    assert.ok(spec, 'the dialog spec was kept');
    el.__calls = [];
    el._editOk(spec, [{ get: () => 40 }], () => {});
    const w = writes(el);
    assert.equal(w.length, 1, JSON.stringify(w));
    assert.deepEqual([w[0][0], w[0][1], w[0][2].entity_id, w[0][2].value], ['number', 'set_value', CAP, 40]);
});

test('Devices: a set car size still writes nothing on an unchanged OK', () => {
    const { el, row } = capRow(true);
    assert.match(String(row.value), /40/);
    row.onTap();
    el.__calls = [];
    el._editOk(el.__lastEdit, [{ get: () => 40 }], () => {});
    assert.equal(writes(el).length, 0);
});

test('All settings: an unset car size stages the shown number, shows it, and saves it', () => {
    const chargers = [{ cid: 'goe', name: 'Go-e', id: 'goe' }];
    const states = { 'switch.sem_observer_mode': S('off'), [CAP]: capState(false) };
    const slot = groups(states, (k) => k, { options: { ev_chargers: chargers }, currency: 'CHF', chargers, labels: {} })
        .find((x) => x.key === 'chargers').more.find((p) => p && p.id === CAP);
    assert.ok(slot && slot.unset, 'the slot knows it is unset');
    const el = mount('sem-next-system-card', states);
    el._pending = {};
    const spec = el._editSpec(slot, 'Car battery size', slot.value);
    assert.equal(spec.saveSame, true);
    el._editOk(spec, [{ get: () => 40 }], () => {});
    const staged = Object.values(el._pending);
    assert.equal(staged.length, 1, 'staged');
    assert.equal(staged[0].value, 40);
    // the row shows the staged number, not "not set"
    const shown = [];
    el._setRow = (o) => { shown.push(o); return null; };
    el._slotRow({ slot, label: 'Car battery size' });
    assert.match(String(shown[0].value), /^40/, JSON.stringify(shown[0].value));
    assert.equal(shown[0].dirty, true);
    const plan = applyPlan(el._pending, states);
    assert.deepEqual(plan.entityWrites, [{ domain: 'number', service: 'set_value', data: { entity_id: CAP, value: 40 } }]);
    // a set slot: the same number is no change
    const setSlot = { ...slot, unset: false };
    el._pending = {};
    el._stage(setSlot, 40);
    assert.equal(Object.keys(el._pending).length, 0);
});
