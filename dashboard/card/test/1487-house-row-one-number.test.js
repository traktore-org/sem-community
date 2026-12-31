// (#1487) The Insights Energy tab showed the house twice: the house's own
// total in "House by source", and the sum of the per-source records in
// "Where the energy went". After the year was raised to its months the two
// stood side by side with different numbers.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fitPairs } from '../src/util/next-split.js';

const sum = (pairs) => pairs.reduce((a, [, v]) => a + v, 0);

test('parts near the total are fitted to it', () => {
    const out = fitPairs([['solar', 3317], ['battery', 1667], ['grid', 2043]], 7460, 1);
    assert.equal(Math.round(sum(out) * 10) / 10, 7460);
    assert.deepEqual(out.map(([s]) => s), ['solar', 'battery', 'grid']);
    assert.ok(out[0][1] > 3317, 'each part grows with the total');
});

test('parts far from the total stay as recorded', () => {
    const pairs = [['solar', 2940], ['battery', 1753], ['grid', 2012]];
    assert.deepEqual(fitPairs(pairs, 2520, 1), pairs);
});

test('no total, or nothing to split, changes nothing', () => {
    const pairs = [['solar', 1.2], ['grid', 0.4]];
    assert.deepEqual(fitPairs(pairs, null, 1), pairs);
    assert.deepEqual(fitPairs(pairs, 0, 1), pairs);
    assert.deepEqual(fitPairs([['solar', 0], ['grid', 0]], 5, 1), [['solar', 0], ['grid', 0]]);
    assert.deepEqual(fitPairs([], 5, 1), []);
});

test('the house and the car row of the flows card use their own totals', () => {
    const src = readFileSync(new URL('../src/cards/sem-next-insights-card.js', import.meta.url), 'utf8');
    assert.match(src, /const whole = \{ home: 'house', ev: 'car' \}\[sink\];/);
    assert.match(src, /whole \? fitPairs\(raw, this\._pt\(whole\), 1\) : raw/);
});

test('(#1527) a car split that misses hours shows the car total', () => {
    const out = fitPairs([['solar', 820], ['battery', 320], ['grid', 912]], 2189, 1);
    assert.equal(Math.round(sum(out)), 2189);
});
