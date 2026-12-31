// (#1472) The start row says why the car starts, and says a new car day began.
// PROD 06.12 07:00 read "SEM starts charging the car." though the decision said
// "no later hour is cheaper" and the car day had just rolled over at 07:00.
import test from 'node:test';
import assert from 'node:assert/strict';
import { plainReason } from '../src/util/why-rows.js';

const T = {
    why_reason_charger_sun: 'There is spare sun, so the car charges.',
    why_reason_charger_start: 'SEM starts charging the car.',
    why_new_car_day: 'New car day: {kwh} kWh to go.',
    why_new_car_day_plain: 'New car day.',
};
const t = (k) => T[k] || k;

test('a start after the rollover says new car day and the kWh to go, then the reason', () => {
    const rec = { reason_code: 'charger_sun', params: { new_car_day: true, need_kwh: 20 } };
    assert.equal(plainReason(rec, t), 'New car day: 20 kWh to go. There is spare sun, so the car charges.');
});

test('without a known need it says only "New car day."', () => {
    const rec = { reason_code: 'charger_sun', params: { new_car_day: true } };
    assert.equal(plainReason(rec, t), 'New car day. There is spare sun, so the car charges.');
});

test('a start without the flag reads the reason alone', () => {
    assert.equal(plainReason({ reason_code: 'charger_sun', params: {} }, t), 'There is spare sun, so the car charges.');
});

test('the kWh are shown rounded to one decimal', () => {
    const rec = { reason_code: 'charger_sun', params: { new_car_day: true, need_kwh: 19.43 } };
    assert.equal(plainReason(rec, t), 'New car day: 19.4 kWh to go. There is spare sun, so the car charges.');
});
