/**
 * #1564 — the arrow by a figure points the way that node's dots move.
 *
 * The flow picture runs dots from the inverter down into the battery while it
 * charges. The figure beside it said "↑ 1.1 kW": the arrow was a fixed glyph
 * per sign, not the direction the dots take on screen. The grid had the same
 * fault on the phone layout, where it sits below the inverter: import dots
 * ran up beside "↓". Each arrow now reads the same path and the same
 * direction its dots get, so the two cannot disagree in any layout. The
 * expected way is read here from where the nodes sit, not from the path.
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

function hassWith(batteryW, gridW = 0, both = null) {
    const states = {
        'sensor.sem_solar_power': { state: '1500', attributes: {} },
        'sensor.sem_battery_power': { state: String(batteryW), attributes: {} },
        'sensor.sem_battery_soc': { state: '97', attributes: {} },
        'sensor.sem_grid_import_power': { state: String(Math.max(0, gridW)), attributes: {} },
        'sensor.sem_grid_export_power': { state: String(Math.max(0, -gridW)), attributes: {} },
        'sensor.sem_home_consumption_power': { state: '400', attributes: {} },
    };
    if (both) {   // separate import and export sensors that both read
        states['sensor.sem_grid_import_power'].state = String(both.import);
        states['sensor.sem_grid_export_power'].state = String(both.export);
    }
    return {
        states, language: 'en', locale: { language: 'en' },
        config: { unit_system: { temperature: '°C' }, time_zone: 'UTC' },
        callWS: async () => ({}), callService: async () => ({}),
        connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
    };
}

// Draws the card (gridW > 0 imports, < 0 exports). Returns the arrows by the
// battery's and the grid's figures, the grid's kWh line arrows and the dots.
function draw(batteryW, { compact = false, layout, gridW = 0, both = null } = {}) {
    const el = new (customElements.get('sem-system-diagram-card'))();
    el.setConfig({ entity_prefix: 'sensor.sem_' });
    el._scheduleUpdate = () => {};
    el._compact = compact;
    if (layout) el._getLayout = layout;
    el.hass = hassWith(batteryW, gridW, both);
    el._gridDispMode = el._targets?.gridMode;   // the eased tick, done
    const L = el._getLayout();
    const flows = [];
    const realFlow = el._renderFlow.bind(el);
    el._renderFlow = (reverse, color, dur, pathD, count) => {
        flows.push({ reverse, pathD });
        return realFlow(reverse, color, dur, pathD, count);
    };
    const raw = text(el.render());
    const out = words(raw);
    // A figure carries "↓ " or "↑ "; the grid's kWh line has no space.
    const figures = [...out.matchAll(/([↑↓]) /g)].map((m) => m[1]);
    const kwh = out.match(/([↑↓]?)[\d.—]+ \/ ([↑↓]?)[\d.—]+ kWh/);
    return {
        L, out, raw, figures,
        kwh: kwh ? { import: kwh[1], export: kwh[2] } : null,
        battDots: flows.find((f) => f.pathD === L.paths.battery),
        gridDots: flows.find((f) => f.pathD === L.paths.grid),
    };
}

// Which way energy moves on screen, read from the node centres (not from the
// path): from the inverter into the node (charge, export) or back out of it.
function way(L, node, intoNode) {
    return (L[node].cy > L.I.cy) === intoNode ? '↓' : '↑';
}

const EXPECT = {
    wide: { charge: '↓', discharge: '↑', import: '↓', export: '↑' },
    phone: { charge: '↓', discharge: '↑', import: '↑', export: '↓' },
};

for (const compact of [false, true]) {
    const name = compact ? 'phone' : 'wide';
    const want = EXPECT[name];

    test(`${name} layout: charging shows ${want.charge}, the way the dots run into the battery`, () => {
        const { L, figures, battDots, out } = draw(1100, { compact });
        assert.deepEqual(figures, [want.charge], out);
        assert.equal(way(L, 'B', true), want.charge);
        assert.equal(battDots.reverse, false, 'charging runs the path forwards, inverter to battery');
    });

    test(`${name} layout: discharging shows ${want.discharge}, the way the dots run out of the battery`, () => {
        const { L, figures, battDots, out } = draw(-1100, { compact });
        assert.deepEqual(figures, [want.discharge], out);
        assert.equal(way(L, 'B', false), want.discharge);
        assert.equal(battDots.reverse, true);
    });

    test(`${name} layout: an idle battery shows no arrow`, () => {
        for (const w of [0, 5, -5]) {
            const { figures, out } = draw(w, { compact });
            assert.deepEqual(figures, [], `${w} W: ${out}`);
        }
    });

    test(`${name} layout: importing shows ${want.import}, the way the grid's dots run`, () => {
        const { L, figures, gridDots, kwh, out } = draw(0, { compact, gridW: 500 });
        assert.deepEqual(figures, [want.import], out);
        assert.equal(way(L, 'G', false), want.import);
        assert.equal(gridDots.reverse, true, 'import runs the path backwards, grid to inverter');
        assert.deepEqual(kwh, { import: want.import, export: want.export }, out);
    });

    test(`${name} layout: exporting shows ${want.export}, the way the grid's dots run`, () => {
        const { L, figures, gridDots, kwh, out } = draw(0, { compact, gridW: -500 });
        assert.deepEqual(figures, [want.export], out);
        assert.equal(way(L, 'G', true), want.export);
        assert.equal(gridDots.reverse, false);
        assert.deepEqual(kwh, { import: want.import, export: want.export }, out);
    });

    test(`${name} layout: battery and grid together, each by its own path`, () => {
        const { figures, out } = draw(1100, { compact, gridW: -500 });
        assert.deepEqual(figures, [want.charge, want.export], out);
    });
}

test('the grid figure keeps its colours: export purple, import blue', () => {
    // The colour was keyed on the glyph '↑'; it now keys on export itself.
    const fillOf = (raw) => raw.match(/fill="(#[0-9a-f]+)">([↑↓]) /)?.[1];
    for (const compact of [false, true]) {
        assert.equal(fillOf(draw(0, { compact, gridW: -500 }).raw), '#8353d1');
        assert.equal(fillOf(draw(0, { compact, gridW: 500 }).raw), '#488fc2');
    }
});

test('import and export both reading: figure, number, word and dots agree', () => {
    for (const compact of [false, true]) {
        const want = EXPECT[compact ? 'phone' : 'wide'];
        const imp = draw(0, { compact, both: { import: 500, export: 20 } });
        assert.deepEqual(imp.figures, [want.import], imp.out);
        assert.equal(imp.gridDots.reverse, true);
        assert.match(imp.out, /importing/i);
        const el = new (customElements.get('sem-system-diagram-card'))();
        el.setConfig({ entity_prefix: 'sensor.sem_' });
        el.hass = hassWith(0, 0, { import: 500, export: 20 });
        assert.equal(el._targets.grid, 500, 'the figure shows the import, not the 20 W');
        const exp = draw(0, { compact, both: { import: 20, export: 500 } });
        assert.deepEqual(exp.figures, [want.export], exp.out);
        assert.equal(exp.gridDots.reverse, false);
        assert.match(exp.out, /exporting/i);
    }
});

test('the arrow follows the drawing: a battery drawn above the inverter flips it', () => {
    const el = new (customElements.get('sem-system-diagram-card'))();
    const real = el._getLayout.call({ _compact: false });
    const above = () => ({
        ...real,
        B: { ...real.B, cy: 80 },
        paths: { ...real.paths, battery: 'M228,215 C260,150 320,90 338,80' },
    });
    const charge = draw(1100, { layout: above });
    assert.deepEqual(charge.figures, ['↑'], charge.out);
    assert.equal(way(charge.L, 'B', true), '↑');
    const discharge = draw(-1100, { layout: above });
    assert.deepEqual(discharge.figures, ['↓'], discharge.out);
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
