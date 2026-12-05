// (#1424) A charge start is its own row in the decisions list, at its own time.
// The reporter's list read "Cupra · charge 27× changed (6–16 A) · SEM starts charging"
// at 14:07: the start (off → 6 A) had joined the start-up steps with the same reason,
// at the place of the newest, so when charging began could not be seen.
import test from 'node:test';
import assert from 'node:assert/strict';
import { mergeRepeats, mergePerDay } from '../src/util/why-rows.js';

const TZ = 'Europe/Zurich';
const at = (hm) => `2026-12-05T${hm}:00+01:00`;
const charger = (hm, old, nw, reason_code = 'charger_start', id = 'cupra') =>
    ({ time: at(hm), device_kind: 'charger', device_id: id, old, new: nw, reason_code });

// newest first, as the websocket hands the log
const DAY = [
    charger('14:07', 'charge 7 A', 'charge 8 A'),       // start-up step: car not drawing yet
    charger('14:06', 'charge 6 A', 'charge 7 A'),       // start-up step
    charger('14:05', 'off', 'charge 6 A'),              // the start
    charger('14:03', 'charge 16 A', 'charge 11 A', 'charger_sun'),
    charger('13:00', 'charge 6 A', 'off', 'charger_low_sun'),
    charger('12:41', 'charge 6 A', 'charge 7 A'),
    charger('12:40', 'off', 'charge 6 A'),              // an earlier start
];

test('each start keeps its own row and its own time', () => {
    const rows = mergeRepeats(DAY);
    const starts = rows.filter((r) => r.old === 'off' && r.new === 'charge 6 A');
    assert.deepEqual(starts.map((r) => r.time), [at('14:05'), at('12:40')]);
    assert.ok(starts.every((r) => !r.count), 'a start is never folded');
});

test('the start-up steps of a running charge still fold into one row', () => {
    const rows = mergeRepeats(DAY);
    const group = rows.find((r) => r.count);
    assert.equal(group.count, 3);
    assert.deepEqual([group.lo, group.hi, group.unit, group.verb], [7, 8, 'A', 'charge']);
    assert.equal(group.time, at('14:07'), 'at the place of the newest');
    assert.equal(rows.length, 5, '14:07 group, 14:05 start, 14:03, 13:00 stop, 12:40 start');
});

test('a first command with no old one is its own row (a charge taken up after a restart)', () => {
    const rows = mergeRepeats([charger('09:02', 'charge 6 A', 'charge 7 A'), charger('09:01', null, 'charge 6 A')]);
    assert.equal(rows.length, 2);
    assert.ok(rows.every((r) => !r.count));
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
    const cut = mergeRepeats([exp('11:02', 'limit_export 3000 W', 'limit_export 2500 W'), exp('11:01', 'release_export', 'limit_export 3000 W')]);
    assert.equal(cut.length, 2, 'the first cut stands alone');
    const load = (hm, old, nw) => ({ time: at(hm), device_kind: 'load', device_id: 'boiler', old, new: nw, reason_code: 'surplus' });
    const on = mergeRepeats([load('12:02', 'on 1800 W', 'on 1500 W'), load('12:01', 'off', 'on 1800 W')]);
    assert.equal(on.length, 2, 'a setpoint load switched on stands alone');
});

test('the day split keeps the start rows too', () => {
    const rows = mergePerDay(DAY, TZ);
    assert.equal(rows.filter((r) => r.old === 'off').length, 2);
});
