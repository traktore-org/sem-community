// (#1424) A charge start is its own row in the decisions list, at its own time.
// The reporter's list read "Cupra · charge 27× changed (6–16 A) · SEM starts charging"
// at 14:07: the start (stop → 6 A) had joined the start-up steps with the same reason,
// at the place of the newest, so when charging began could not be seen.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mergeRepeats, mergePerDay } from '../src/util/why-rows.js';

const TZ = 'Europe/Zurich';
const at = (hm, day = '05') => `2026-12-${day}T${hm}:00+01:00`;
const charger = (hm, old, nw, reason_code = 'charger_start', day = '05') =>
    ({ time: at(hm, day), device_kind: 'charger', device_id: 'cupra', old, new: nw, reason_code });

// newest first, as the websocket hands the log; the charger verbs the reconciler writes
const DAY = [
    charger('14:07', 'charge 7 A', 'charge 8 A'),       // start-up step: car not drawing yet
    charger('14:06', 'charge 6 A', 'charge 7 A'),       // start-up step
    charger('14:05', 'stop', 'charge 6 A'),             // the start
    charger('14:03', 'charge 16 A', 'charge 11 A', 'charger_sun'),
    charger('13:00', 'charge 6 A', 'stop', 'charger_low_sun'),
    charger('09:03', 'charge 15 A', 'charge 16 A'),     // the morning charge's steps
    charger('09:02', 'charge 6 A', 'charge 15 A'),
    charger('09:01', 'disable', 'charge 6 A'),          // the morning start
];

test('each start keeps its own row and its own time', () => {
    const rows = mergeRepeats(DAY);
    const starts = rows.filter((r) => r.new === 'charge 6 A' && ['stop', 'disable'].includes(r.old));
    assert.deepEqual(starts.map((r) => r.time), [at('14:05'), at('09:01')]);
    assert.ok(starts.every((r) => !r.count), 'a start is never folded');
});

test('the start-up steps of one charge fold; the steps of two charges never join', () => {
    const rows = mergeRepeats(DAY);
    const groups = rows.filter((r) => r.count);
    assert.equal(groups.length, 2);
    assert.deepEqual([groups[0].time, groups[0].count, groups[0].lo, groups[0].hi, groups[0].unit, groups[0].verb],
        [at('14:07'), 2, 7, 8, 'A', 'charge'], 'the afternoon charge never reached 16 A');
    assert.deepEqual([groups[1].time, groups[1].count, groups[1].lo, groups[1].hi], [at('09:03'), 2, 15, 16]);
    assert.deepEqual(rows.map((r) => r.time), [at('14:07'), at('14:05'), at('14:03'), at('13:00'), at('09:03'), at('09:01')]);
});

test('a first command with no old one is its own row (a charge taken up after a restart)', () => {
    const rows = mergeRepeats([charger('09:02', 'charge 6 A', 'charge 7 A'), charger('09:01', null, 'charge 6 A')]);
    assert.equal(rows.length, 2);
    assert.ok(rows.every((r) => !r.count));
});

test('another device in between does not end a run', () => {
    const bat = { time: at('14:06'), device_kind: 'battery', device_id: 'b1', old: 'normal', new: 'limit_discharge 2000 W', reason_code: 'battery_feeds_car' };
    const rows = mergeRepeats([DAY[0], bat, DAY[1], DAY[2]]);
    assert.equal(rows[0].count, 2);
    assert.equal(rows.length, 3);
});

test('every kind: a change of command word is its own row, the nudges after it fold', () => {
    const bat = (hm, old, nw) => ({ time: at(hm), device_kind: 'battery', device_id: 'b1', old, new: nw, reason_code: 'battery_feeds_car' });
    const rows = mergeRepeats([bat('10:03', 'limit_discharge 1750 W', 'limit_discharge 1500 W'),
        bat('10:02', 'limit_discharge 2000 W', 'limit_discharge 1750 W'), bat('10:01', 'normal', 'limit_discharge 2000 W')]);
    assert.equal(rows.length, 2);
    assert.equal(rows[0].count, 2);
    assert.equal(rows[1].time, at('10:01'));
    assert.equal(rows[1].count, undefined);
    const exp = (hm, old, nw) => ({ time: at(hm), device_kind: 'export', device_id: 'export', old, new: nw, reason_code: 'export_cap' });
    const cut = mergeRepeats([exp('11:03', 'limit_export 2500 W', 'limit_export 2000 W'),
        exp('11:02', 'limit_export 3000 W', 'limit_export 2500 W'), exp('11:01', 'release_export', 'limit_export 3000 W')]);
    assert.deepEqual(cut.map((r) => r.count), [2, undefined], 'the first cut stands alone');
    const load = (hm, old, nw) => ({ time: at(hm), device_kind: 'load', device_id: 'boiler', old, new: nw, reason_code: 'surplus' });
    const on = mergeRepeats([load('12:03', 'on 1500 W', 'on 1200 W'), load('12:02', 'on 1800 W', 'on 1500 W'), load('12:01', 'off', 'on 1800 W')]);
    assert.deepEqual(on.map((r) => r.count), [2, undefined], 'a setpoint load switched on stands alone');
});

test('across midnight: each day keeps its start rows', () => {
    const rows = mergePerDay([
        charger('00:11', 'charge 6 A', 'charge 7 A', 'charger_start', '06'),
        charger('00:10', 'stop', 'charge 6 A', 'charger_start', '06'),
        charger('23:51', 'charge 7 A', 'charge 8 A'),
        charger('23:50', 'charge 6 A', 'charge 7 A'),
        charger('23:49', 'stop', 'charge 6 A'),
    ], TZ);
    assert.deepEqual(rows.map((r) => [r.time, r.count]),
        [[at('00:11', '06'), undefined], [at('00:10', '06'), undefined], [at('23:51'), 2], [at('23:49'), undefined]]);
});

test('a watch-only row and a sent row never join, so the mark is true for the whole row', () => {
    const rows = mergeRepeats([{ ...DAY[0], observer: true }, { ...DAY[1], observer: true }, { ...DAY[1], time: at('14:04'), old: 'charge 7 A', new: 'charge 7 A' }]);
    assert.deepEqual(rows.map((r) => [r.count, !!r.observer]), [[2, true], [undefined, false]]);
});
