/**
 * (#1572) A setting that holds one option of a select shows that entity's own
 * options as a list. A saved value the entity lacks stays and is marked; an
 * entity with no options yet leaves the field free text.
 *
 * Run: `node --test test/next-option-lists.test.js` (from dashboard/card).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { groups, slotsOf, slotText, applyPlan, listedOptionsOf, optionChoices, optionLabel, selectChoices } from '../src/util/next-settings.js';

const t = (k) => (k === 'config_option_gone' ? 'not an option of this entity' : k);
const CTX = { currency: 'CHF', chargers: [{ cid: 'wb2', name: 'Box 2' }], labels: {} };
const sel = (options) => ({ state: options[0], attributes: { options } });
const slots = (opts, st) => slotsOf(groups({ 'sensor.sem_battery_soc': { state: '55', attributes: {} }, ...st }, t, { ...CTX, options: opts }));
const pick = (list, key) => list.find((s) => s.option === key || s.key === key);

test('listedOptionsOf: the entity list as text, null when it lists none', () => {
    assert.deepEqual(listedOptionsOf({ 'select.a': sel(['x', 2]) }, 'select.a'), ['x', '2']);
    assert.equal(listedOptionsOf({ 'select.a': { state: 'unavailable', attributes: {} } }, 'select.a'), null);
    assert.equal(listedOptionsOf({ 'select.a': sel([]) }, 'select.a'), null);
    assert.equal(listedOptionsOf({}, 'select.a'), null);
    assert.equal(listedOptionsOf({}, ''), null);
});

test('optionChoices keeps a saved value the entity lacks and marks it', () => {
    const c = optionChoices(['api', 'eco'], 'old');
    assert.deepEqual(c.map((o) => o.value), ['', 'api', 'eco', 'old']);
    assert.equal(c[3].goneKey, 'config_option_gone');
    assert.equal(optionLabel(c[3], t), 'old (not an option of this entity)');
    assert.equal(optionLabel(c[1], t), 'api');
    assert.equal(optionChoices(['api'], 'api').length, 2, 'a listed value is not added twice');
    assert.equal(optionChoices(['api'], '').length, 2, 'empty is never marked');
});

test('battery strategy values: a list from the strategy entity', () => {
    const st = { 'select.mode': sel(['api', 'eco', 'nom', 'idle']) };
    const o = { battery_strategy_control_entity: 'select.mode', battery_strategy_idle_value: 'eco' };
    const s = pick(slots(o, st), 'battery_strategy_idle_value');
    assert.equal(s.kind, 'select');
    assert.deepEqual(s.options.map((x) => x.value), ['', 'api', 'eco', 'nom', 'idle']);
    assert.equal(s.value, 'eco');
});

test('battery strategy values: a saved value that is gone stays selected and marked', () => {
    const st = { 'select.mode': sel(['api', 'eco']) };
    const o = { battery_strategy_control_entity: 'select.mode', battery_strategy_off_value: 'Idle' };
    const s = pick(slots(o, st), 'battery_strategy_off_value');
    assert.equal(s.value, 'Idle');
    assert.equal(slotText(s, t), 'Idle (not an option of this entity)');
});

test('an entity with no options yet leaves the field free text with its value', () => {
    const st = { 'select.mode': { state: 'unavailable', attributes: {} } };
    const o = { battery_strategy_control_entity: 'select.mode', battery_strategy_active_value: 'Force' };
    const s = pick(slots(o, st), 'battery_strategy_active_value');
    assert.equal(s.kind, 'text');
    assert.equal(s.value, 'Force');
    assert.equal(s.placeholder, 'api');
});

test('direction values come from the direction entity', () => {
    const st = { 'select.dir': sel(['charge', 'discharge']) };
    const o = { battery_setpoint_model: 'direction_select', battery_power_direction_entity: 'select.dir' };
    const s = pick(slots(o, st), 'battery_direction_charge_value');
    assert.equal(s.kind, 'select');
    assert.deepEqual(s.options.map((x) => x.value), ['', 'charge', 'discharge']);
});

test('grid-charge and hold options: the same list, gone value marked, free text without a list', () => {
    const st = { 'select.c': sel(['a', 'grid']) };
    let s = pick(slots({ battery_charge_select_entity: 'select.c', battery_charge_select_option: 'zz' }, st), 'battery_charge_select_option');
    assert.deepEqual(s.options.map((x) => x.value), ['', 'a', 'grid', 'zz']);
    assert.equal(slotText(s, t), 'zz (not an option of this entity)');
    s = pick(slots({ battery_hold_select_entity: 'select.h', battery_hold_select_option: 'stop' }, {}), 'battery_hold_select_option');
    assert.equal(s.kind, 'text');
    assert.equal(s.value, 'stop');
});

test('heat pump contact values: a list when the contact is a select, text for a text entity', () => {
    const st = { 'select.sg': sel(['0', '1', '2']), 'text.sg': { state: '0', attributes: {} } };
    let s = pick(slots({ heat_pump_enabled: true, heat_pump_relay1_entity: 'select.sg', heat_pump_relay1_on_value: '1' }, st), 'heat_pump_relay1_on_value');
    assert.equal(s.kind, 'select');
    assert.equal(s.value, '1');
    s = pick(slots({ heat_pump_enabled: true, heat_pump_relay1_entity: 'text.sg', heat_pump_relay1_on_value: '1000' }, st), 'heat_pump_relay1_on_value');
    assert.equal(s.kind, 'text');
});

test('charger mode and phase values: a list from the charger own entity, saved in the charger entry', () => {
    const st = { 'select.mode': sel(['Eco', 'Instant']), 'select.ph': sel(['1', '3']) };
    const o = { ev_chargers: [{ id: 'wb2', ev_charge_mode_entity: 'select.mode', ev_charge_mode_start: 'Fast',
                                ev_charge_mode_stop: 'Eco', ev_phase_switch_entity: 'select.ph', ev_phase_switch_value_1p: '1' }] };
    const list = slots(o, st);
    const start = pick(list, 'ev_charge_mode_start');
    assert.equal(start.kind, 'select');
    assert.deepEqual(start.options.map((x) => x.value), ['', 'Eco', 'Instant', 'Fast']);
    assert.equal(slotText(start, t), 'Fast (not an option of this entity)');
    assert.equal(pick(list, 'ev_charge_mode_stop').value, 'Eco');
    assert.deepEqual(pick(list, 'ev_phase_switch_value_1p').options.map((x) => x.value), ['', '1', '3']);
    const plan = applyPlan({ k: { slot: pick(list, 'ev_charge_mode_stop'), value: 'Instant' } }, st);
    assert.equal(plan.options.ev_chargers.find((c) => c.id === 'wb2').ev_charge_mode_stop, 'Instant');
});

test('a phase switch that is a number has no options: the values stay text', () => {
    const st = { 'number.ph': { state: '1', attributes: {} } };
    const o = { ev_chargers: [{ id: 'wb2', ev_phase_switch_entity: 'number.ph', ev_phase_switch_value_3p: '3' }] };
    assert.equal(pick(slots(o, st), 'ev_phase_switch_value_3p').kind, 'text');
});

// ── review round 1 ──────────────────────────────────────────────────────

test('the dropdown shows the mark too, not only the closed row', () => {
    const st = { 'select.mode': sel(['api', 'eco']) };
    const o = { battery_strategy_control_entity: 'select.mode', battery_strategy_off_value: 'Idle' };
    const s = pick(slots(o, st), 'battery_strategy_off_value');
    const shown = selectChoices(s, t);
    assert.deepEqual(shown.map((x) => x.value), ['', 'api', 'eco', 'Idle']);
    assert.equal(shown[3].label, 'Idle (not an option of this entity)');
    assert.equal(shown[1].label, 'api');
    assert.deepEqual(selectChoices({ options: [{ value: 'a', labelKey: 'k_a' }] }, t), [{ value: 'a', label: 'k_a' }]);
    assert.deepEqual(selectChoices({}, t), []);
});

test('the empty entry names a value only where empty means that value', () => {
    // a direction value: empty and never set both make SEM use its own word
    let st = { 'select.dir': sel(['charge', 'discharge']) };
    const dir = { battery_setpoint_model: 'direction_select', battery_power_direction_entity: 'select.dir' };
    for (const [key, word] of [['battery_direction_charge_value', 'charge'], ['battery_direction_discharge_value', 'discharge']]) {
        const s = pick(slots(dir, st), key);
        assert.equal(selectChoices(s, t)[0].label, `- (${word})`, key);
        assert.equal(s.value, '', key);
    }
    // charger: empty means SEM writes no mode; "On / 2" was only an example
    st = { 'select.mode': sel(['Eco', 'Instant']), 'select.ph': sel(['1', '3']) };
    const list = slots({ ev_chargers: [{ id: 'wb2', ev_charge_mode_entity: 'select.mode', ev_phase_switch_entity: 'select.ph' }] }, st);
    assert.equal(selectChoices(pick(list, 'ev_charge_mode_start'), t)[0].label, '-');
    assert.equal(selectChoices(pick(list, 'ev_phase_switch_value_1p'), t)[0].label, '-');
    // heat pump: an empty contact value is no default either
    st = { 'select.sg': sel(['0', '1', '2']) };
    const s = pick(slots({ heat_pump_enabled: true, heat_pump_relay1_entity: 'select.sg' }, st), 'heat_pump_relay1_on_value');
    assert.equal(selectChoices(s, t)[0].label, '-');
    // the text fallback keeps the example as its hint
    const txt = pick(slots({ ev_chargers: [{ id: 'wb2', ev_charge_mode_entity: 'select.none' }] }, {}), 'ev_charge_mode_start');
    assert.equal(txt.kind, 'text');
    assert.equal(txt.placeholder, 'On / 2');
});

// ── review round 2 ──────────────────────────────────────────────────────

const STRATEGY = [['battery_strategy_active_value', 'api'], ['battery_strategy_idle_value', 'eco'],
    ['battery_strategy_self_consume_value', 'nom'], ['battery_strategy_off_value', 'idle']];

test('a strategy value never set shows the name SEM uses; an empty one is no value', () => {
    // SEM reads a strategy value never set as its own name, and an EMPTY one as
    // "no value" (it then sends nothing). The list must not call the two the same.
    const st = { 'select.mode': sel(['api', 'eco', 'nom', 'idle']) };
    for (const [key, word] of STRATEGY) {
        let s = pick(slots({ battery_strategy_control_entity: 'select.mode' }, st), key);
        assert.equal(s.value, word, `${key}: never set reads as SEM's own name`);
        assert.equal(selectChoices(s, t)[0].label, '-', `${key}: the empty entry promises no name`);
        assert.equal(slotText(s, t), word, key);
        s = pick(slots({ battery_strategy_control_entity: 'select.mode', [key]: '' }, st), key);
        assert.equal(s.value, '', `${key}: an empty value stays empty`);
    }
});

test('a strategy value never set whose name the select lacks is marked', () => {
    const st = { 'select.mode': sel(['Auto', 'Manual']) };
    const s = pick(slots({ battery_strategy_control_entity: 'select.mode' }, st), 'battery_strategy_idle_value');
    assert.deepEqual(s.options.map((x) => x.value), ['', 'Auto', 'Manual', 'eco']);
    assert.equal(slotText(s, t), 'eco (not an option of this entity)');
});

test('a value of only spaces is not marked, as on the Configure pages', () => {
    for (const blank of [' ', '\t', '  ']) {
        assert.deepEqual(optionChoices(['Eco'], blank).map((o) => o.value), ['', 'Eco'], JSON.stringify(blank));
    }
});

const { mount } = await import('./card-harness.js');

test('the System card dialog gets the marked list, and an unchanged OK stages nothing', () => {
    const el = mount('sem-next-system-card', {});
    const st = { 'select.mode': sel(['api', 'eco']) };
    const slot = pick(slots({ battery_strategy_control_entity: 'select.mode', battery_strategy_off_value: 'Idle' }, st), 'battery_strategy_off_value');
    const spec = el._editSpec(slot, 'Off value', slot.value);
    assert.equal(spec.kind, 'select');
    assert.deepEqual(spec.options.map((o) => o.value), ['', 'api', 'eco', 'Idle']);
    assert.equal(spec.options[3].label, 'Idle (config_option_gone)', 'the harness gives the key as the text');
    assert.equal(spec.options[1].label, 'api');
    el._pending = {};
    spec.onCommit('Idle');
    assert.deepEqual(el._pending, {}, 'the stored value again: nothing to save');
    spec.onCommit('eco');
    assert.equal(Object.values(el._pending)[0].value, 'eco');
});

test('a value with spaces around it is not the option without them', () => {
    const c = optionChoices(['Eco', 'Instant'], ' Instant ');
    assert.deepEqual(c.map((o) => o.value), ['', 'Eco', 'Instant', ' Instant ']);
    assert.equal(c[3].goneKey, 'config_option_gone');
});
