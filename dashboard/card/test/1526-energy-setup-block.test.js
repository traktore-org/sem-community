/**
 * (#1526) The Energy dashboard block of the Setup check: what SEM knows that
 * Home Assistant's Energy settings do not hold, one row each, and the add
 * behind a confirm. The texts are the English ones of translations.json.
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { S, text } from './card-harness.js';
import { sensorsOf, gapRow, energyModel, errorText, actionMissing } from '../src/util/energy-setup.js';

const EN = JSON.parse(readFileSync(new URL('../../translations.json', import.meta.url), 'utf8')).en;
globalThis.semLocalize = (key) => EN[key] ?? key;
globalThis.CustomEvent ??= class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } };

const SOC = { id: 'battery_soc:sensor.out=sensor.level', kind: 'battery_soc', status: 'ready', source: 'set',
    reason: 'BACKEND ENGLISH', writes: { stat_soc: 'sensor.level' },
    target: { list: 'energy_sources', type: 'battery', field: 'stat_energy_from', value: 'sensor.out' } };
const BOX = { id: 'device:sensor.box_kwh', kind: 'device', status: 'ready', source: 'found', reason: 'BACKEND ENGLISH',
    writes: { stat_consumption: 'sensor.box_kwh', stat_rate: 'sensor.box_w', name: 'Garage box' } };
const SOLAR = { id: 'solar:sensor.pv_w', kind: 'solar', status: 'needs_counter', source: 'set', reason: 'BACKEND ENGLISH',
    writes: { type: 'solar', stat_rate: 'sensor.pv_w', config_entry_solar_forecast: null },
    needs_counter: [{ field: 'stat_energy_from', sensor: 'sensor.pv_w', name: 'Solar energy (SEM)' }] };
const GRID = { id: 'grid:sensor.meter_w', kind: 'grid', status: 'not_possible', source: 'set', reason: 'BACKEND ENGLISH',
    writes: {}, sensor: 'sensor.meter_w' };

/** every native button a template draws: { label, click, disabled } */
function buttons(part, out = []) {
    if (Array.isArray(part)) part.forEach((x) => buttons(x, out));
    else if (part && part.values) {
        if (String(part.strings[0]).includes('<button type="button" class="btn')) {
            out.push({ label: text(part.values[part.values.length - 1]), click: part.values.find((v) => typeof v === 'function'),
                disabled: part.values.includes(true) });
        }
        part.values.forEach((x) => buttons(x, out));
    }
    return out;
}

/** The setup check with a backend that answers `gaps` (a list, or a function of the call number). */
function makePanel(gaps, o = {}) {
    const calls = [];
    const el = new (customElements.get('sem-next-setup-panel'))();
    el.kind = 'check';
    let checks = 0;
    el.hass = {
        states: { 'switch.sem_observer_mode': S(o.watching ? 'on' : 'off'), 'sensor.sem_solar_power': S(0),
            'sensor.sem_home_consumption_power': S(500) },
        language: 'en', config: { time_zone: 'Europe/Zurich' },
        user: { is_admin: o.admin !== false },
        callService: async (domain, service, data, target, notify, ret) => {
            calls.push({ domain, service, data, notify, ret });
            if (service === 'get_config') return { response: { config: {}, entry_id: 'E1' } };
            if (service !== 'energy_setup') return {};
            if (data.action === 'apply') {
                if (o.applyError) throw o.applyError;
                return { response: { applied: data.gaps } };
            }
            checks += 1;
            if (o.checkError) throw o.checkError;
            return { response: { gaps: typeof gaps === 'function' ? gaps(checks) : gaps } };
        },
        callWS: async () => ({}),
    };
    // the one dialog, recorded: what it shows and what its buttons do
    el.__dlg = [];
    el._dialog = (spec) => {
        const on = {};
        el.__dlg.push({ spec, html: spec.build(false), haHtml: spec.build(true), on });
        return { el: { querySelector: (sel) => ({ addEventListener: (_ev, fn) => { on[sel] = fn; } }) }, close: () => {} };
    };
    return { el, calls, energy: () => calls.filter((c) => c.service === 'energy_setup') };
}
const tick = () => new Promise((r) => setTimeout(r, 0));
/** the block's own rows (class "row erow"), not the list that holds them */
const rowCount = (out) => out.split('class="row erow').length - 1;
async function drawn(gaps, o) {
    const p = makePanel(gaps, o);
    await tick();
    p.el.render();          // the first draw asks
    await tick();
    return p;
}

test('the model: every sensor a gap writes, once, never a name', () => {
    assert.deepEqual(sensorsOf({ type: 'grid', stat_energy_from: 'sensor.a', stat_cost: null,
        power_config: { stat_rate_from: 'sensor.b', stat_rate_to: 'sensor.a' }, name: 'my.name' }), ['sensor.a', 'sensor.b']);
    assert.deepEqual(sensorsOf({ capacity: 12.5 }), []);
});

test('the model: each kind has its own text, built from the kind and the sensors', () => {
    const say = (o) => (o.text !== undefined ? o.text : Object.entries(o.vars || {}).reduce((s, [k, v]) => s.split('{' + k + '}').join(v), EN[o.key]));
    assert.equal(say(gapRow(SOC).text), 'Battery charge level: sensor.level');
    assert.equal(say(gapRow(BOX).text), 'Garage box: not in the device list');
    assert.equal(say(gapRow(BOX).write), 'Garage box: sensor.box_kwh, sensor.box_w');
    assert.equal(say(gapRow(SOLAR).text), 'Solar: sensor.pv_w');
    assert.equal(say(gapRow(GRID).text), 'Grid: sensor.meter_w');
    assert.equal(say(gapRow({ kind: 'battery', status: 'ready', id: 'b', writes: { type: 'battery', stat_energy_from: 'sensor.out', stat_energy_to: 'sensor.in' } }).text),
        'Battery: sensor.out, sensor.in');
    assert.equal(say(gapRow({ kind: 'battery_capacity', status: 'ready', id: 'c', writes: { capacity: 12.5 } }, (v) => v.toFixed(1)).text), 'Battery size: 12.5 kWh');
    assert.equal(say(gapRow({ kind: 'power_sensor', status: 'ready', id: 'p', writes: { stat_rate: 'sensor.pv_w' }, target: { value: 'sensor.pv_kwh' } }).text),
        'Power sensor for sensor.pv_kwh: sensor.pv_w');
    // the small lines
    assert.deepEqual(gapRow(SOLAR).notes, [{ key: 'next_energy_makes_counter' }]);
    assert.deepEqual(gapRow(BOX).notes, [{ text: 'sensor.box_kwh, sensor.box_w' }, { key: 'next_energy_found' }]);
    assert.deepEqual(gapRow(GRID).notes, [{ key: 'next_energy_why_both_ways' }]);
    assert.deepEqual(gapRow(SOC).notes, []);
    assert.equal(gapRow(GRID).canAdd, false);
    assert.equal(gapRow(SOLAR).canAdd, true);
});

test('the model: Add all from two, and no button for a user who is no admin', () => {
    assert.equal(energyModel([SOC, GRID], true).addAll, false);
    assert.equal(energyModel([SOC, BOX, GRID], true).addAll, true);
    const reader = energyModel([SOC, BOX], false);
    assert.deepEqual([reader.addable.length, reader.addAll, reader.needsAdmin, reader.rows.length], [0, false, true, 2]);
    assert.equal(energyModel([GRID], false).needsAdmin, false, 'nothing to add: no admin line');
    assert.deepEqual(energyModel(null, true).rows, []);
});

test('no gaps: one quiet line, no row and no button', async () => {
    const { el, energy } = await drawn([]);
    const out = text(el._energyBlock());
    assert.match(out, /Energy dashboard/);
    assert.match(out, /Home Assistant's Energy settings have everything SEM knows\./);
    assert.equal(buttons(el._energyBlock()).length, 0);
    assert.equal(rowCount(out), 0);
    assert.deepEqual(energy().map((c) => [c.data, c.ret, c.notify]), [[{ action: 'check', entry_id: 'E1' }, true, false]]);
});

test('before the answer the block says it is loading, never that all is there', async () => {
    const { el } = makePanel([]);
    const out = text(el._energyBlock());
    assert.match(out, /Loading…/);
    assert.doesNotMatch(out, /have everything/);
});

test('three gaps of three kinds: three rows, their texts, an Add each and Add all', async () => {
    const { el } = await drawn([SOC, BOX, SOLAR]);
    const tpl = el._energyBlock();
    const out = text(tpl);
    assert.equal(rowCount(out), 3);
    assert.match(out, /Battery charge level: sensor\.level/);
    assert.match(out, /Garage box: not in the device list/);
    assert.match(out, /sensor\.box_kwh, sensor\.box_w · found on the device — check it/);
    assert.match(out, /Solar: sensor\.pv_w/);
    assert.match(out, /SEM creates a kWh counter for it in Home Assistant/);
    assert.deepEqual(buttons(tpl).map((b) => b.label), ['Add all', 'Add', 'Add', 'Add']);
    assert.doesNotMatch(out, /BACKEND ENGLISH|undefined|NaN|next_energy_/);
    assert.doesNotMatch(out, /have everything|An admin can add/);
    // and the whole check still draws with the block in it
    assert.match(text(el.render()), /Garage box: not in the device list/);
});

test('a gap that is not possible says why and has no button', async () => {
    const { el } = await drawn([GRID, SOC]);
    const tpl = el._energyBlock();
    const out = text(tpl);
    assert.match(out, /Grid: sensor\.meter_w/);
    assert.match(out, /It reads both directions in one number\. Home Assistant needs one kWh counter for each direction\./);
    assert.deepEqual(buttons(tpl).map((b) => b.label), ['Add'], 'one Add, for the charge level; no Add all with one');
    const alone = await drawn([GRID]);
    assert.equal(buttons(alone.el._energyBlock()).length, 0);
});

test('a user who is no admin sees the rows, no button, and who can add them', async () => {
    const { el } = await drawn([SOC, BOX], { admin: false });
    const tpl = el._energyBlock();
    const out = text(tpl);
    assert.equal(rowCount(out), 2);
    assert.equal(buttons(tpl).length, 0);
    assert.match(out, /An admin can add these\./);
});

test('a check Home Assistant refuses to a user who is no admin: one line, no error', async () => {
    const { el } = await drawn([], { admin: false, checkError: { code: 'unauthorized', message: 'Unauthorized' } });
    const out = text(el._energyBlock());
    assert.match(out, /Only an admin can check this\./);
    assert.doesNotMatch(out, /Unauthorized|role="alert"|have everything/);
});

test('Add opens the confirm with what is written; its Add button applies exactly that id', async () => {
    const { el, energy } = await drawn([SOC, BOX, SOLAR]);
    const add = buttons(el._energyBlock()).filter((b) => b.label === 'Add');
    add[1].click();                                    // the charger's row
    assert.equal(energy().length, 1, 'a press only asks');
    const dlg = el.__dlg[0];
    assert.equal(dlg.spec.title, 'Add to the Energy settings?');
    for (const h of [dlg.html, dlg.haHtml]) {
        assert.match(h, /<li>Garage box: sensor\.box_kwh, sensor\.box_w · found on the device — check it<\/li>/);
        assert.equal(h.split('<li>').length - 1, 1, 'only the row that was pressed');
        assert.match(h, /SEM only adds\. It never changes or removes what is there\./);
        assert.match(h, />Add</);
        assert.match(h, />Cancel</);
    }
    dlg.on['#cf-cancel']();
    await tick();
    assert.equal(energy().length, 1, 'Cancel writes nothing');
    dlg.on['#cf-ok']();
    await tick();
    const sent = energy();
    assert.deepEqual(sent[1].data, { action: 'apply', gaps: ['device:sensor.box_kwh'], entry_id: 'E1' });
    assert.equal(sent[1].ret, true);
    assert.equal(sent[2].data.action, 'check', 'the check runs again after the add');
    assert.match(text(el._energyBlock()), /role="status">Added</);
});

test('Add all lists every row that can be added and sends exactly those ids', async () => {
    const { el, energy } = await drawn([SOC, GRID, BOX, SOLAR]);
    buttons(el._energyBlock()).find((b) => b.label === 'Add all').click();
    const dlg = el.__dlg[0];
    assert.equal(dlg.html.split('<li>').length - 1, 3);
    assert.match(dlg.html, /<li>Battery charge level: sensor\.level<\/li>/);
    assert.match(dlg.html, /<li>Solar: sensor\.pv_w · SEM creates a kWh counter for it in Home Assistant<\/li>/);
    assert.doesNotMatch(dlg.html, /sensor\.meter_w/, 'what is not possible is not in the list');
    dlg.on['#cf-ok']();
    await tick();
    assert.deepEqual(energy()[1].data.gaps, [SOC.id, BOX.id, SOLAR.id]);
});

test('after an add the rows are the ones the new check returns', async () => {
    const { el } = await drawn((n) => (n === 1 ? [SOC, BOX] : [BOX]));
    await el._energyAdd([SOC.id]);
    const out = text(el._energyBlock());
    assert.doesNotMatch(out, /Battery charge level/);
    assert.match(out, /Garage box/);
    assert.match(out, /Added/);
});

test('a refused add shows the message and the check runs again', async () => {
    const { el, energy } = await drawn([SOC, BOX], { applyError: { code: 'home_assistant_error', message: 'The Energy settings changed.' } });
    await el._energyAdd([SOC.id]);
    const out = text(el._energyBlock());
    assert.match(out, /role="alert">The Energy settings changed\.</);
    assert.doesNotMatch(out, /role="status">Added/);
    assert.deepEqual(energy().map((c) => c.data.action), ['check', 'apply', 'check']);
    assert.equal(rowCount(out), 2, 'the rows of the new check');
    assert.equal(buttons(el._energyBlock()).some((b) => b.disabled), false, 'the buttons work again');
});

test('a check that fails for an admin shows the message, never "everything is there"', async () => {
    const { el } = await drawn([], { checkError: new Error('no such action') });
    const out = text(el._energyBlock());
    assert.match(out, /role="alert">no such action</);
    assert.doesNotMatch(out, /have everything/);
    const odd = makePanel('not a list');
    await tick();
    odd.el.render();
    await tick();
    assert.match(text(odd.el._energyBlock()), /role="alert">Could not load the list\.</);
});

test('the error text: the translation Home Assistant has, else the message it sent', async () => {
    const err = { message: 'English', translation_domain: 'solar_energy_management', translation_key: 'energy_setup_changed', translation_placeholders: { helpers: '–' } };
    const asked = [];
    const hass = { loadBackendTranslation: async (...a) => { asked.push(a); },
        localize: (key, vars) => (key === 'component.solar_energy_management.exceptions.energy_setup_changed.message' ? 'Deutsch ' + vars.helpers : '') };
    assert.equal(await errorText(hass, err), 'Deutsch –');
    assert.deepEqual(asked, [['exceptions', 'solar_energy_management']]);
    assert.equal(await errorText({ localize: () => '' }, err), 'English');
    assert.equal(await errorText({ localize: () => { throw new Error('x'); } }, err), 'English');
    assert.equal(await errorText(null, null, 'fallback'), 'fallback');
});

test('the check runs when the setup check is drawn and after an add, not on a state update', async () => {
    const { el, energy } = await drawn([SOC]);
    for (let i = 0; i < 3; i++) {
        el.hass = { ...el.hass, states: { ...el.hass.states, 'sensor.sem_solar_power': S(100 + i) } };
        el.render();
    }
    await tick();
    assert.equal(energy().length, 1);
    // the hardware review never asks
    const hw = makePanel([SOC]);
    hw.el.kind = 'hardware';
    await tick();
    hw.el.render();
    await tick();
    assert.equal(hw.energy().length, 0);
});

test('watch-only mode does not block it: it writes Home Assistant settings, no device', async () => {
    const { el, energy } = await drawn([SOC], { watching: true });
    assert.match(text(el._energyBlock()), /Battery charge level: sensor\.level/);
    assert.deepEqual(buttons(el._energyBlock()).map((b) => b.label), ['Add']);
    await el._energyAdd([SOC.id]);
    assert.deepEqual(energy().map((c) => c.data.action), ['check', 'apply', 'check']);
    assert.match(text(el._energyBlock()), /Added/);
});

test('the confirm dialog escapes what it lists', async () => {
    const { el } = await drawn([{ ...BOX, writes: { ...BOX.writes, name: '<b>Box</b>' } }]);
    buttons(el._energyBlock())[0].click();
    assert.match(el.__dlg[0].html, /<li>&lt;b&gt;Box&lt;\/b&gt;: sensor\.box_kwh/);
    assert.doesNotMatch(el.__dlg[0].html, /<b>Box/);
});

// ── (#1535) an older backend: no such action, no block ──

test('the action is missing when Home Assistant lists SEM without it, or answers "not found"', () => {
    const D = 'solar_energy_management';
    assert.equal(actionMissing({ services: { [D]: { set_option: {} } } }, D), true);
    assert.equal(actionMissing({ services: { [D]: { energy_setup: {} } } }, D), false);
    assert.equal(actionMissing({ services: {} }, D), false);      // not listed yet: ask
    assert.equal(actionMissing({}, D), false);
    assert.equal(actionMissing({}, D, { code: 'not_found', message: 'Service not found.' }), true);
    assert.equal(actionMissing({}, D, { translation_key: 'service_not_found' }), true);
    assert.equal(actionMissing({}, D, new Error('boom')), false);
});

test('an answer "not found" draws no block: no title, no error, also for an admin', async () => {
    const { el } = await drawn([], { checkError: { code: 'not_found', message: 'Service solar_energy_management.energy_setup not found.' } });
    const out = text(el._energyBlock());
    assert.equal(out, '');
    assert.doesNotMatch(text(el.render()), /Energy dashboard|not found|role="alert"/);
});

test('a backend that lists no such action is not asked, and no block is drawn', async () => {
    const p = makePanel([]);
    p.el.hass = { ...p.el.hass, services: { solar_energy_management: { get_config: {}, set_option: {} } } };
    await tick();
    p.el.render();
    await tick();
    assert.equal(text(p.el._energyBlock()), '');
    assert.equal(p.energy().length, 0);
});
