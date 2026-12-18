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

// ── (#1510) the battery sentence on Now and Plan: a home with no charger has no car to help ──
import { batteryFactsFrom, batterySentence, hasCharger } from '../src/util/next-battery-line.js';
import { mount, S, text } from './card-harness.js';
import { groups } from '../src/util/next-settings.js';

const en = tOf('en');
const battStates = (phase, charger, soc = 30) => ({
    'sensor.sem_battery_soc': S(soc),
    'sensor.sem_battery_dynamic_floor_pct': S(50),
    'sensor.sem_battery_spendable_kwh': S(2, { phase, overnight_need_kwh: phase === 'spending' ? 4 : undefined }),
    ...(charger ? { 'sensor.sem_charger_keba_power': S(0, { unit_of_measurement: 'W' }) } : {}),
    // a flow sensor is no charger
    'sensor.sem_charger_flow_power': S(0),
});

test('hasCharger reads the charger power sensors, not the flow ones', () => {
    assert.equal(hasCharger(battStates('spending', false)), false);
    assert.equal(hasCharger(battStates('spending', true)), true);
    assert.equal(hasCharger({}), false);
});

test('no charger: the battery sentence names no car; with one it still does', () => {
    // 60 % is above tonight's 50 % floor: the car could use what is above it
    for (const phase of ['spending', 'holding']) {
        const none = batterySentence(battStates(phase, false, 60), en);
        const one = batterySentence(battStates(phase, true, 60), en);
        assert.ok(none, phase);
        assert.doesNotMatch(none, CAR.en, `${phase}: ${none}`);
        assert.equal(batteryFactsFrom(battStates(phase, false)).car, false);
        if (phase === 'spending') {
            assert.equal(none, 'Tonight needs 4.0 kWh.');
            assert.match(one, CAR.en, 'twin: a home with a charger keeps the car');
        }
    }
    // holding with no need: the house keeps the charge, and only the house
    const held = { ...battStates('holding', false) };
    held['sensor.sem_battery_spendable_kwh'] = S(2, { phase: 'holding' });
    assert.equal(batterySentence(held, en), en('next_batt_holds_house_plain'));
    held['sensor.sem_charger_keba_power'] = S(0);
    assert.equal(batterySentence(held, en), en('next_batt_holds_house'));
});

test('Now card: under tonight\'s floor with no charger says no "car assist"', () => {
    // the harness prints keys, not texts
    const whyOf = (charger) => text(mount('sem-next-now-card', battStates('spending', charger))._why());
    assert.match(whyOf(false), /next_why_batt_floor_plain/);
    assert.match(whyOf(true), /next_why_batt_floor(?!_plain)/, 'twin: with a charger the line keeps the car');
    assert.doesNotMatch(whyOf(true), /next_why_batt_floor_plain/);
    assert.doesNotMatch(en('next_why_batt_floor_plain'), CAR.en);
});

test('every language has the car-free battery words, none English copies', () => {
    for (const key of ['next_batt_holds_house_plain', 'next_batt_need_plain', 'next_why_batt_floor_plain', 'next_batt_zones_plain']) {
        for (const [lang, table] of Object.entries(tr)) {
            assert.ok(table[key], `${lang} ${key}`);
            if (lang !== 'en') assert.notEqual(table[key], tr.en[key], `${lang} ${key} is English`);
        }
    }
});

test('Settings: the battery levels name the car help only where a charger is', () => {
    const states = {
        'sensor.sem_battery_soc': S(55),
        'number.sem_battery_priority_soc': S(50, { min: 0, max: 100, step: 1 }),
        'number.sem_battery_buffer_soc': S(20, { min: 0, max: 100, step: 1 }),
        'number.sem_battery_auto_start_soc': S(30, { min: 0, max: 100, step: 1 }),
    };
    const words = (chargers) => {
        const batt = groups(states, en, { chargers }).find((g) => g.key === 'battery');
        return batt.sentence.map((p) => (typeof p === 'string' ? p : (p && p.value) || '')).join('');
    };
    const none = words([]);
    assert.match(none, /^fill the battery first below 50 %\.\s*$/i);
    assert.doesNotMatch(none, CAR.en, none);
    assert.doesNotMatch(none, /20 %|30 %/, 'the car-help levels are not read back');
    assert.match(words([{ cid: 'keba', name: 'Keba' }]), CAR.en, 'twin: with a charger the car help stays');
    // no list handed in: the states decide
    const fromStates = groups({ ...states, 'sensor.sem_charger_keba_power': S(0) }, en).find((g) => g.key === 'battery');
    assert.match(fromStates.sentence.filter((p) => typeof p === 'string').join(''), CAR.en);
});
