/**
 * (#1452) The Power-now panel's views: List by default, the illustrated Picture
 * when chosen, the choice kept, and a Now screen that gains no section.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { register } from 'node:module';

const FAKE_LIT = `
export class LitElement {
    constructor() { this.style = {}; this.classList = { toggle() {} }; this.renderRoot = { querySelector: () => null, querySelectorAll: () => [], getElementById: () => null, appendChild() {} }; }
    connectedCallback() {}
    disconnectedCallback() {}
    requestUpdate() { this.__updates = (this.__updates || 0) + 1; }
    updated() {}
    getRootNode() { return {}; }
    get updateComplete() { return Promise.resolve(true); }
}
export const html = (strings, ...values) => ({ tpl: true, strings: [...strings], values });
export const css = () => '', svg = html;
export const nothing = Symbol('nothing');
export const repeat = (items, key, fn) => Array.from(items).map((it, i) => fn(it, i));
`;
const LOADER = `
const FAKE = ${JSON.stringify('data:text/javascript,' + encodeURIComponent(FAKE_LIT))};
export async function resolve(specifier, context, next) {
    if (specifier === 'lit' || specifier.startsWith('lit/')) return { url: FAKE, shortCircuit: true };
    return next(specifier, context);
}`;
register('data:text/javascript,' + encodeURIComponent(LOADER));
globalThis.window ??= globalThis;
globalThis.document = { addEventListener() {}, removeEventListener() {}, documentElement: {}, head: { appendChild() {} }, createElement: () => ({}) };
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.requestAnimationFrame = () => 0;
const registry = new Map();
globalThis.customElements = { get: (t) => registry.get(t), define: (t, c) => registry.set(t, c) };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' });
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.navigator ??= {};
globalThis.semLocalize = (key) => key;
await import('../src/cards/sem-next-now-card.js');

function text(part) {
    if (part == null || typeof part === 'symbol' || part === false) return '';
    if (Array.isArray(part)) return part.map(text).join('');
    if (part && part.strings && part.values) {
        let out = '';
        part.strings.forEach((s, i) => { out += s; if (i < part.values.length) out += text(part.values[i]); });
        return out;
    }
    if (typeof part === 'function') return '';
    return String(part);
}
const S = (state, attributes = {}) => ({ state: String(state), attributes, last_updated: '2026-11-08T18:40:00+00:00' });


function states() {
    return {
        'switch.sem_observer_mode': S('off'),
        'sensor.sem_solar_power': S(3000, { unit_of_measurement: 'W' }),
        'sensor.sem_grid_power': S(1000, { unit_of_measurement: 'W' }),
        'sensor.sem_battery_power': S(800, { unit_of_measurement: 'W' }),
        'sensor.sem_home_consumption_power': S(1200, { unit_of_measurement: 'W' }),
        'sensor.sem_battery_soc': S(54),
    };
}
function makeCard(view) {
    const el = new (customElements.get('sem-next-now-card'))();
    el.setConfig({ type: 'custom:sem-next-now-card' });
    el.hass = { states: states(), language: 'en', config: { currency: 'CHF', time_zone: 'Europe/Zurich' }, callService: async () => {}, callWS: async () => ({}) };
    if (view) el._view = view;
    return el;
}
const bar = () => ({ sources: [], sinks: [], total: 0, inW: 0, outW: 0, idle: false });

test('a new card starts on the list', () => {
    assert.equal(makeCard()._view, 'list');
});

test('the panel opens on the list, with the choice on top', () => {
    const el = makeCard('list');
    const out = text(el._ioList(bar()));
    assert.match(out, /next_view_list/);
    assert.match(out, /next_view_picture/);
    assert.match(out, /next_in_title/, 'the list is what shows');
    assert.doesNotMatch(out, /class="fd"/);
});

test('in Picture view the panel shows the illustrated card and keeps the choice on top', () => {
    const el = makeCard('picture');
    const out = text(el._ioList(bar()));
    assert.match(out, /class="fd"/);
    assert.match(out, /next_view_list/);
    assert.doesNotMatch(out, /next_in_title/);
    assert.ok(el._picture, 'the picture card is made once');
    assert.equal(el._picture.hass, el._hass);
    assert.deepEqual(el._picture._config.entity_prefix, 'sensor.sem_');
});

test('the same picture element lives as long as the card, so its animation is not rebuilt', () => {
    const el = makeCard('picture');
    el._ioList(bar());
    const first = el._picture;
    el._ioList(bar());
    assert.equal(el._picture, first);
});

test('the Now screen gains no section of its own', () => {
    const el = makeCard('list');
    const page = text(el.render());
    assert.doesNotMatch(page, /next_flow/);
    assert.doesNotMatch(page, /class="fd"/);
});

test('the choice is kept: only a known view leaves the list', async () => {
    const { ioView, IO_VIEWS } = await import('../src/cards/sem-next-now-card.js');
    assert.deepEqual(IO_VIEWS, ['list', 'picture']);
    assert.equal(ioView('picture'), 'picture');
    assert.equal(ioView('list'), 'list');
    assert.equal(ioView(null), 'list');
    assert.equal(ioView('diagram'), 'list');
    assert.equal(ioView('anything else'), 'list');
});
