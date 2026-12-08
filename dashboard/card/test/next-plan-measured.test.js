/**
 * (#1478) Past hours on the Plan chart show what was measured: battery in and
 * out, power bought from the grid, each car. Hourly means from the recorder.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { chartWindow, planRows, measuredHours, withMeasured, measuredAt, sunModel, heldHour } from '../src/util/next-plan-chart.js';

const TZ = 'Europe/Warsaw';
const NOW = Date.parse('2026-12-07T21:36:00+01:00');
const at = (h) => Date.parse(`2026-12-07T${String(h).padStart(2, '0')}:00:00+01:00`);
const hrs = (pairs) => pairs.map(([h, w]) => ({ t: at(h), w }));

test('past whole hours only, in the window, kWh from the mean W; tiny hours dropped', () => {
    const win = chartWindow(NOW, 'today', TZ);
    const m = measuredHours({ win, nowMs: NOW, stats: {
        battery_in: hrs([[13, 1300], [14, 1250], [15, 20]]),
        battery_out: hrs([[16, 450], [21, 400]]),          // 21:00-22:00 is not over yet
        grid: hrs([[8, 300], [13, 2600]]),
        ev: { keba: hrs([[10, 4100]]) },
    } });
    const by = Object.fromEntries(m.map((r) => [r.key, r]));
    assert.deepEqual(by.battery_in.hours.map((x) => [x.s, x.kwh]), [[at(13), 1.3], [at(14), 1.25]]);
    assert.deepEqual(by.battery_out.hours.map((x) => x.s), [at(16)]);
    assert.equal(by.grid.hours.length, 2);
    assert.equal(by['ev:keba'].kind, 'ev');
    assert.equal(by['ev:keba'].hours[0].kwh, 4.1);
});

test('the next 24 h tab shows its two past hours; tomorrow shows none', () => {
    const stats = { battery_in: hrs([[13, 1300], [19, 900], [20, 800]]) };
    const next = measuredHours({ win: chartWindow(NOW, 'next', TZ), nowMs: NOW, stats });
    assert.deepEqual(next[0].hours.map((x) => x.s), [at(19), at(20)]);
    assert.deepEqual(measuredHours({ win: chartWindow(NOW, 'tomorrow', TZ), nowMs: NOW, stats }), []);
});

test('unknown readings are no hour; nothing read gives no rows', () => {
    const win = chartWindow(NOW, 'today', TZ);
    assert.deepEqual(measuredHours({ win, nowMs: NOW, stats: {} }), []);
    assert.deepEqual(measuredHours({ win, nowMs: NOW, stats: null }), []);
    const m = measuredHours({ win, nowMs: NOW, stats: { grid: [{ t: at(9), w: null }, { t: 'x', w: 500 }, { t: at(10), w: -200 }] } });
    assert.deepEqual(m, []);
});

test('measured hours join the plan rows; a kind with no plan gets its own row, in the plan order', () => {
    const win = chartWindow(NOW, 'today', TZ);
    const plan = { blocks: [{ id: 'ev:keba', start: new Date(at(22)).toISOString(), end: new Date(at(23)).toISOString(), power_w: 4000 }] };
    const rows = planRows({ win, nowMs: NOW, plan });
    const m = measuredHours({ win, nowMs: NOW, stats: { battery_in: hrs([[13, 1300]]), grid: hrs([[13, 2600]]), ev: { keba: hrs([[10, 4100]]) } } });
    const out = withMeasured(rows, m, { charger: (c) => 'Car ' + c });
    assert.deepEqual(out.map((r) => [r.key, r.blocks.length, r.measured.length]), [['ev:keba', 1, 1], ['battery_in', 0, 1], ['grid', 0, 1]]);
    assert.equal(out[0].label, rows[0].label);    // the plan row keeps its label
    assert.equal(rows[0].measured, undefined);    // and the input is left as it was
    // a car that only charged earlier gets a row named like a plan row
    const only = withMeasured([], m, { charger: (c) => 'Car ' + c });
    assert.equal(only.find((r) => r.kind === 'ev').label, 'Car keba');
    assert.deepEqual(withMeasured(rows, [], {}).map((r) => r.measured), [[]]);
});

test('measuredAt names what ran in the hour under the pointer', () => {
    const win = chartWindow(NOW, 'today', TZ);
    const m = measuredHours({ win, nowMs: NOW, stats: { battery_in: hrs([[13, 1300]]), grid: hrs([[13, 2600], [14, 300]]) } });
    const rows = withMeasured([], m, {});
    assert.deepEqual(measuredAt(rows, at(13) + 20 * 60e3).map((x) => [x.row.kind, x.kwh]), [['battery_in', 1.3], ['grid', 2.6]]);
    assert.deepEqual(measuredAt(rows, at(15)), []);
});

test('an hour that never moved is HA filling a gap (it was off), not a measurement', () => {
    // .175, 08.12: off overnight; HA wrote the last reading, 825 W, into every missing hour
    const win = chartWindow(NOW, 'today', TZ);
    const m = measuredHours({ win, nowMs: NOW, stats: { grid: [
        { t: at(3), w: 825, min: 825, max: 825 },        // held: dropped
        { t: at(14), w: 683, min: 0, max: 1387 },        // moved: kept
        { t: at(15), w: 500 },                           // no min/max sent: kept
    ] } });
    assert.deepEqual(m[0].hours.map((x) => x.s), [at(14), at(15)]);
});

test('the sun row drops a held hour too, but keeps a night at 0', () => {
    const win = chartWindow(NOW, 'today', TZ);
    const sun = sunModel({ win, nowMs: NOW, actual: [
        { t: at(2), w: 0, min: 0, max: 0 },
        { t: at(10), w: 2400, min: 2400, max: 2400 },
        { t: at(11), w: 2100, min: 900, max: 3000 },
    ] });
    assert.deepEqual(sun.points.filter((p) => p.actual).map((p) => p.s), [at(2), at(11)]);
    assert.equal(heldHour({ w: 0, min: 0, max: 0 }), false);
    assert.equal(heldHour({ w: 825, min: 825, max: 825 }), true);
    assert.equal(heldHour({ w: 825 }), false);
});
