/**
 * #1564 — the arrow by the battery's figure points the way its dots move.
 *
 * The flow picture runs dots from the inverter down into the battery while it
 * charges. The figure beside it said "↑ 1.1 kW": the arrow was a fixed glyph
 * per sign, not the direction the dots take on screen. The arrow now reads
 * the same path and the same direction the dots get, so the two cannot
 * disagree in any layout.
 *
 * The real card code runs here; lit is replaced by a stub that keeps the
 * template parts (CI runs `node --test` with no node_modules).
 *
 * Run: `npm test` (from dashboard/card).
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { register } from 'node:module';

const FAKE_LIT = `
export class LitElement {
    constructor() { this.style = {}; this.renderRoot = { querySelector: () => null, querySelectorAll: () => [], getElementById: () => null }; }
    connectedCallback() {}
    disconnectedCallback() {}
    requestUpdate() {}
    updated() {}
    getRootNode() { return {}; }
    get updateComplete() { return Promise.resolve(true); }
}
export const html = (strings, ...values) => ({ tpl: true, strings: [...strings], values });
export const css = () => '', svg = html;
export const nothing = Symbol('nothing');
export const unsafeSVG = (s) => s;
export const repeat = (items, k, f) => (items || []).map((x, i) => (f || k)(x, i));
`;
const LOADER = `
const FAKE = ${JSON.stringify('data:text/javascript,' + encodeURIComponent(FAKE_LIT))};
export async function resolve(specifier, context, next) {
    if (specifier === 'lit' || specifier.startsWith('lit/')) return { url: FAKE, shortCircuit: true };
    return next(specifier, context);
}`;
register('data:text/javascript,' + encodeURIComponent(LOADER));

const registry = new Map();
globalThis.window = globalThis;
globalThis.document = {
    addEventListener() {}, removeEventListener() {}, querySelector: () => null,
    documentElement: {}, head: { appendChild() {} },
    createElement: () => ({ style: {}, setAttribute() {}, appendChild() {} }),
    hidden: false, visibilityState: 'visible',
};
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.dispatchEvent = () => true;
globalThis.customElements = { get: (t) => registry.get(t), define: (t, c) => registry.set(t, c) };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.navigator ??= {};
globalThis.requestAnimationFrame = () => 1;
globalThis.cancelAnimationFrame = () => {};

await import('../src/cards/sem-system-diagram-card.js');

// Template parts → the text a person reads.
function text(part) {
    if (part == null || typeof part === 'symbol' || part === false) return '';
    if (Array.isArray(part)) return part.map(text).join('');
    if (part && part.tpl) {
        let out = '';
        part.strings.forEach((s, i) => {
            out += s;
            if (i < part.values.length) out += text(part.values[i]);
        });
        return out;
    }
    if (typeof part === 'function') return '';
    return String(part);
}
const words = (s) => s
    .replace(/<style[\s\S]*?<\/style>/g, ' ')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<[^>]*>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();

function hassWith(batteryW) {
    const states = {
        'sensor.sem_solar_power': { state: '1500', attributes: {} },
        'sensor.sem_battery_power': { state: String(batteryW), attributes: {} },
        'sensor.sem_battery_soc': { state: '97', attributes: {} },
        'sensor.sem_grid_import_power': { state: '0', attributes: {} },
        'sensor.sem_grid_export_power': { state: '0', attributes: {} },
        'sensor.sem_home_consumption_power': { state: '400', attributes: {} },
    };
    return { states, language: 'en', locale: { language: 'en' }, config: { unit_system: { temperature: '°C' }, time_zone: 'UTC' } };
}

// Draws the card; returns the arrows by a node's figure and the battery dots.
function draw(batteryW, { compact = false, layout } = {}) {
    const el = new (customElements.get('sem-system-diagram-card'))();
    el.setConfig({ entity_prefix: 'sensor.sem_' });
    el._scheduleUpdate = () => {};
    el._compact = compact;
    if (layout) el._getLayout = layout;
    el._hass = hassWith(batteryW);
    const L = el._getLayout();
    const flows = [];
    const realFlow = el._renderFlow.bind(el);
    el._renderFlow = (reverse, color, dur, pathD, count) => {
        flows.push({ reverse, pathD });
        return realFlow(reverse, color, dur, pathD, count);
    };
    const out = words(text(el.render()));
    // A node's figure carries "↓ " or "↑ " (the grid's kWh line has no space).
    const arrows = [...out.matchAll(/([↑↓]) /g)].map((m) => m[1]);
    const dots = flows.find((f) => f.pathD === L.paths.battery);
    return { arrows, dots, out };
}

// Which way the dots run on screen, read here from the path's two ends.
function dotsWay({ reverse, pathD }) {
    const nums = pathD.match(/-?\d+(?:\.\d+)?/g).map(Number);
    const down = nums[nums.length - 1] > nums[1];
    return down !== reverse ? '↓' : '↑';
}

for (const compact of [false, true]) {
    const name = compact ? 'phone layout' : 'wide layout';

    test(`${name}: charging shows ↓, the way the dots run into the battery`, () => {
        const { arrows, dots, out } = draw(1100, { compact });
        assert.deepEqual(arrows, ['↓'], out);
        assert.equal(dotsWay(dots), '↓');
    });

    test(`${name}: discharging shows ↑, the way the dots run out of the battery`, () => {
        const { arrows, dots, out } = draw(-1100, { compact });
        assert.deepEqual(arrows, ['↑'], out);
        assert.equal(dotsWay(dots), '↑');
    });

    test(`${name}: an idle battery shows no arrow`, () => {
        for (const w of [0, 5, -5]) {
            const { arrows, out } = draw(w, { compact });
            assert.deepEqual(arrows, [], `${w} W: ${out}`);
        }
    });
}

test('the arrow follows the path: a battery drawn above the inverter flips it', () => {
    const el = new (customElements.get('sem-system-diagram-card'))();
    const real = el._getLayout.call({ _compact: false });
    const above = () => ({ ...real, paths: { ...real.paths, battery: 'M228,215 C260,150 320,90 338,80' } });
    for (const w of [1100, -1100]) {
        const { arrows, dots, out } = draw(w, { layout: above });
        assert.equal(dots.pathD, above().paths.battery);
        assert.deepEqual(arrows, [dotsWay(dots)], out);
    }
    assert.deepEqual(draw(1100, { layout: above }).arrows, ['↑']);
});

test('_flowArrow: down a path is ↓, back up it is ↑, a flat path has none', () => {
    const el = new (customElements.get('sem-system-diagram-card'))();
    assert.equal(el._flowArrow('M0,0 C1,1 2,2 3,10', false), '↓');
    assert.equal(el._flowArrow('M0,0 C1,1 2,2 3,10', true), '↑');
    assert.equal(el._flowArrow('M0,10 L3,0', false), '↑');
    assert.equal(el._flowArrow('M0,10 L3,0', true), '↓');
    assert.equal(el._flowArrow('M0,5 L3,5', false), '');
    assert.equal(el._flowArrow('', false), '');
    assert.equal(el._flowArrow(undefined, true), '');
});
