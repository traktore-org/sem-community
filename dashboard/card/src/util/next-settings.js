/**
 * (#1321) The System screen's settings as sentences, pure.
 *
 * `groups(states, t, ctx)` builds the seven group cards: each a sentence
 * (what Everyday shows) and a `more` list (All settings). Both are flat
 * arrays of text and value slots. A slot is bound to an entity
 * (`number.*` / `select.*` / `switch.*`, written directly) or to an
 * integration option (`set_option`, several keys in one call). Field ids,
 * option keys, ranges and defaults follow the options flow, the structural
 * keys mirror `__init__.py:_SET_OPTION_STRUCTURAL_KEYS`.
 *
 * A missing entity or an unloaded option leaves its slot out: the fragment
 * that needs it is dropped, the sentence is built from the fragments that
 * resolve. Nothing here invents an id or a value.
 *
 * `applyPlan(pending, states)` turns the pending map into entity writes
 * (one service call each), one options payload, and whether that payload
 * reloads the integration.
 *
 * An `entity` slot names an entity in an option (or a charger's option);
 * the card edits it with HA's own entity picker, filtered like the classic
 * setup card's picker for the same key (ENTITY_FIELDS).
 */

import { fmtPrice } from './next-format.js';
import { displayName, entityName } from './next-names.js';
import { priceAddOns } from './settings-applies.js';
import { PEAK_KW, PEAK_TEXT, peakQuestion, peakWrites } from './peak-questions.js';
import { BATTERY_QUESTIONS, batteryLevels } from './battery-questions.js';
import { fmtNum } from './next-number.js';
import { batterySize, sizeFromEnergy } from './battery-size.js';
import { capacityUnset } from './charger-questions.js';
import { readChecklist, sibling } from './setup-checklist.js';
import { hasCharger } from './next-battery-line.js';

// (#528) option keys that reload the entry when written — a subset of
// `__init__.py:_SET_OPTION_STRUCTURAL_KEYS` (tests/test_528).
export const STRUCTURAL_KEYS = new Set([
    'battery_soc_sensor', 'tariff_schedule_entity',
    'grid_power_sensor', 'solar_production_sensor', 'battery_power_sensor', 'house_power_sensor',
    'heat_pump_relay1_entity', 'heat_pump_relay2_entity',
    'heat_pump_relay1_on_value', 'heat_pump_relay1_off_value',
    'heat_pump_relay2_on_value', 'heat_pump_relay2_off_value',
    'heat_pump_climate_entity', 'heat_pump_power_sensor',
    'heat_pump_temperature_sensor', 'heat_pump_invert_sg_ready',
    'heat_pump_tariff_rate', 'heat_pump_tariff_entity', 'heat_pump_tariff_meter',
    'heat_pump_energy_sensor', 'hot_water_energy_sensor',
    'heat_pump_rated_power', 'hot_water_rated_power',
    'hot_water_entity', 'hot_water_power_sensor', 'hot_water_temperature_sensor',
    'battery_force_discharge_control_entity', 'battery_strategy_control_entity',
    // (#1346, #1362, #1358) read at adapter construction: the grid-charge select
    // pair, the charge switch and target, the inverter's end-of-discharge level
    'battery_charge_select_entity', 'battery_charge_select_option',
    'battery_force_charge_switch', 'battery_target_soc_entity', 'battery_discharge_end_soc_entity',
    // (#1362) the select that holds the battery, and its hold option
    'battery_hold_select_entity', 'battery_hold_select_option',
    'battery_discharge_control_entity', 'battery_charge_end_soc_entity',
    'battery_discharge_protection_enabled', 'battery_setpoint_bidirectional',
    'battery_setpoint_model', 'battery_power_direction_entity',
    'battery_direction_discharge_value', 'battery_direction_charge_value',
    'battery_cycles_sensor', 'ev_chargers',
]);

export const DIAGNOSE = {
    pay: 'tariff', may: 'load_management', battery: 'battery_zones', chargers: 'ev_chargers',
    heat: 'heat_pump', reads: 'all', misc: 'notifications',
};

// ── readers ──

function st(states, id) { return states ? states[id] : undefined; }
function alive(e) { return !!e && e.state !== 'unavailable' && e.state !== 'unknown' && e.state !== undefined; }
function num(x) { const n = parseFloat(x); return Number.isFinite(n) ? n : null; }

/** A number entity as a slot: its own min / max / step / unit. */
function numSlot(states, id, o = {}) {
    const e = st(states, id);
    if (!alive(e)) return null;
    const v = num(e.state);
    if (v === null) return null;
    const a = e.attributes || {};
    // (#1321) the server says the value is only the factory default: the row says "not set", as Devices does
    return { id, kind: 'number', value: v, unit: o.unit ?? (a.unit_of_measurement || ''), unset: !!o.unsetFlag && capacityUnset(a),
             min: num(a.min), max: num(a.max), step: num(a.step) ?? 1, zeroKey: o.zeroKey || null, clock: !!o.clock };
}

function switchSlot(states, id) {
    const e = st(states, id);
    if (!alive(e)) return null;
    return { id, kind: 'switch', value: e.state === 'on' };
}

/** The forecast-spending switch as a sentence part: its words say what on and off mean. */
function spendSentence(slot) {
    return slot ? [{ ...slot, words: { on: 'next_batt_spend_on', off: 'next_batt_spend_off' } }] : [];
}

/** `labelOf(value)` gives the option's label key. */
function selectSlot(states, id, labelOf) {
    const e = st(states, id);
    if (!alive(e)) return null;
    const opts = Array.isArray(e.attributes?.options) ? e.attributes.options : [];
    return { id, kind: 'select', value: String(e.state),
             options: opts.map((v) => ({ value: v, labelKey: labelOf ? labelOf(v) : null, label: labelOf ? null : v })) };
}

function optNum(opts, key, cfg) {
    if (!opts) return null;
    const v = num(opts[key] ?? cfg.default);
    if (v === null) return null;
    return { option: key, kind: 'number', value: v, unit: cfg.unit || '', min: cfg.min ?? null,
             max: cfg.max ?? null, step: cfg.step ?? 1, zeroKey: cfg.zeroKey || null };
}

function optSwitch(opts, key, def) {
    if (!opts) return null;
    return { option: key, kind: 'switch', value: opts[key] != null ? !!opts[key] : !!def };
}

/** options = [{value, labelKey}] or [{value, label}] */
function optSelect(opts, key, options, def) {
    if (!opts) return null;
    const v = opts[key] != null && opts[key] !== '' ? String(opts[key]) : String(def ?? '');
    return { option: key, kind: 'select', value: v, options };
}

function optText(opts, key) {
    if (!opts) return null;
    return { option: key, kind: 'text', value: opts[key] == null ? '' : String(opts[key]) };
}

function arr(d) { return d ? (Array.isArray(d) ? d : [d]) : null; }

/** An option that names an entity; `f` = ENTITY_FIELDS[key] (+ fallback / emptyKey). */
function optEntity(opts, key, f = ENTITY_FIELDS[key] || {}) {
    if (!opts) return null;
    return { option: key, kind: 'entity', value: opts[key] ? String(opts[key]) : '',
             domains: arr(f.domain), deviceClass: f.deviceClass || null,
             fallback: f.fallback || '', emptyKey: f.emptyKey || null };
}

/**
 * (#523, #1204) One battery's entry of a per-battery list option — the
 * classic card's "B1", "B2" rows. Slot N is battery bN's; the edit carries
 * the battery order this copy was read in (`battery_slot_units`), so SEM puts
 * the value on that battery's slot today and keeps every other slot.
 */
function batteryListSlot(o, listKey, idx, f) {
    if (!o) return null;
    const lst = Array.isArray(o[listKey]) ? o[listKey] : [];
    return { option: listKey, listIdx: idx, kind: 'entity', value: lst[idx] ? String(lst[idx]) : '',
             domains: arr(f.domain), deviceClass: null, fallback: '', emptyKey: null,
             units: Array.isArray(o.battery_slot_units) ? [...o.battery_slot_units] : null };
}

/** Batteries SEM reads one by one (sensor.sem_battery_bN_power), as the classic card counts them. */
export function batteryCount(states) {
    const s = new Set();
    for (const id of Object.keys(states || {})) {
        const m = /^sensor\.sem_battery_(b\d+)_power$/.exec(id);
        if (m) s.add(m[1]);
    }
    return s.size;
}

// The per-battery list options, each with the single option it stands in for.
export const BATTERY_LISTS = [
    ['battery_discharge_control_entities', { domain: 'number', labelKey: 'config_batt_discharge_entity' }],
    ['battery_charge_end_soc_entities', { domain: ['number', 'sensor', 'input_number'], labelKey: 'config_batt_charge_end_entity' }],
    ['battery_force_discharge_entities', { domain: ['number', 'input_number'], labelKey: 'config_force_discharge_entity' }],
    ['battery_strategy_entities', { domain: ['select', 'input_select'], labelKey: 'config_strategy_entity' }],
];

/** One row per battery and list, labelled "<field> — B1". */
function batteryListItems(o, n, t) {
    if (!o || n < 2) return [];
    const out = [];
    for (const [key, f] of BATTERY_LISTS) {
        for (let i = 0; i < n; i++) out.push([{ raw: `${t(f.labelKey)} — B${i + 1}` }, batteryListSlot(o, key, i, f)]);
    }
    return out;
}

/** A per-charger key inside `ev_chargers`, merged by id on the backend. */
function chargerSlot(opts, cid, key, kind, extra = {}) {
    if (!opts) return null;
    const c = (opts.ev_chargers || []).find((x) => x && x.id === cid) || null;
    if (!c) return null;
    const base = { option: 'ev_chargers', charger: cid, key, kind };
    if (kind === 'switch') return { ...base, value: !!c[key] };
    if (kind === 'select') return { ...base, value: String(c[key] ?? extra.def ?? ''), options: extra.options || [] };
    if (kind === 'entity') {
        const f = CHARGER_ENTITY_FIELDS[key] || {};
        return { ...base, value: c[key] ? String(c[key]) : '', domains: arr(f.domain), deviceClass: f.deviceClass || null };
    }
    if (kind === 'text') return { ...base, value: c[key] == null ? '' : String(c[key]), placeholder: extra.placeholder || '' };
    return null;
}

/** One PV string's name inside the `pv_string_names` dict (blank = the default "PVn"). */
function pvNameSlot(opts, pv, placeholder) {
    if (!opts) return null;
    const names = opts.pv_string_names && typeof opts.pv_string_names === 'object' ? opts.pv_string_names : {};
    return { option: 'pv_string_names', pv, kind: 'text', value: names[pv] ? String(names[pv]) : '', placeholder, base: names };
}

/** Read-only text in the sentence (a name, an entity id). */
function text(v) { return v ? { kind: 'text', ro: true, value: String(v) } : null; }

function action(name, labelKey) { return { kind: 'action', action: name, labelKey }; }

// ── sentence building ──

/** (#1354) Where a navigation link goes: the screen beside this one that
 *  asks the setting (SEM Next's views share one dashboard path). */
export function navTarget(pathname, action) {
    const screen = { open_battery: 'devices' }[action];
    if (!screen) return pathname || '';
    return sibling(pathname, screen);
}

export function pendingKey(slot) {
    if (!slot) return '';
    if (slot.id) return slot.id;
    if (slot.option === 'ev_chargers' && slot.charger) return `opt:ev_chargers:${slot.charger}:${slot.key}`;
    if (slot.option === 'pv_string_names' && slot.pv) return `opt:pv_string_names:${slot.pv}`;
    if (slot.option && Number.isInteger(slot.listIdx)) return `opt:${slot.option}:${slot.listIdx}`;
    if (slot.option) return `opt:${slot.option}`;
    if (slot.action) return `act:${slot.action}`;
    return '';
}

/** Decimals a number shows, from its step. */
export function decimalsOf(step) {
    const s = Number(step);
    if (!Number.isFinite(s) || s <= 0 || s >= 1) return 0;
    if (s >= 0.1) return 1;
    if (s >= 0.01) return 2;
    return 3;
}

function nameOf(hass, id) {
    // the full hass names the HA device (Inverter, Power meter); a bare states map names the entity
    return entityName(hass && hass.states ? hass : { states: hass }, id);
}

/** (#1321) A per-month demand price in words: "4.3 CHF/kW/Mt" is not read as a unit by anyone. */
function unitWords(unit, t) {
    // the entity's own unit "kWh/100km" reads "kWh/100 km", as every other screen says it
    if (/\/100km$/.test(unit)) return unit.replace(/100km$/, '100 km');
    const m = /^(.+?)\/kW\/(?:Mt|mo|month|mois|mes|Monat)$/i.exec(unit);
    return m ? t('next_per_kw_month').replace('{cur}', m[1]) : unit;
}

/** The words a slot shows when it is not being edited; `states` names an entity slot. */
export function slotText(slot, t, value = slot.value, states = null, plain = false) {
    if (!slot) return '';
    if (slot.kind === 'entity') {
        if (value) return nameOf(states, value);
        // (#1321) what SEM found reads as its name, with no "(found)" after it
        if (slot.fallback) return nameOf(states, slot.fallback);
        return t(slot.emptyKey || 'config_notif_none');
    }
    if (slot.kind === 'text' && (value === '' || value == null)) return slot.placeholder || '—';
    if (slot.kind === 'number') {
        if (slot.unset && value === slot.value) return t('next_not_set');
        if (slot.zeroKey && Number(value) === 0) return t(slot.zeroKey);
        const v = Number(value);
        if (!Number.isFinite(v)) return '—';
        if (slot.clock) {
            const h = Math.floor(v), m = Math.round((v - h) * 60);
            return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;
        }
        // (#1321) a power of 1 kW or more reads in kW, as every other screen shows it
        if (slot.unit === 'W' && Math.abs(v) >= 1000) return `${fmtNum(v / 1000, v % 100 ? 2 : 1)}\u00a0kW`;
        // (#1321) a price per kWh reads the same here as on Now and Plan
        const s = /\/kWh$/.test(slot.unit || '') ? fmtPrice(v) : fmtNum(v, decimalsOf(slot.step));
        // (#1321) a no-break space keeps "2.0 °C" on one line
        return slot.unit ? `${s}\u00a0${unitWords(slot.unit, t)}` : s;
    }
    if (slot.kind === 'switch') return slot.words ? t(value ? slot.words.on : slot.words.off) : (value ? t('next_on') : t('next_off'));
    if (slot.kind === 'select') {
        const o = (slot.options || []).find((x) => String(x.value) === String(value));
        if (!o) return String(value ?? '');
        return optionLabel(o, t);
    }
    if (slot.kind === 'action') return t(slot.labelKey);
    return String(value ?? '');
}

/** Split `t(key)` on its {placeholders}; null when a slot is missing. */
function frag(t, key, slots) {
    for (const v of Object.values(slots || {})) if (!v) return null;
    const txt = String(t(key) || '');
    const out = [];
    const re = /\{(\w+)\}/g;
    let last = 0, m;
    while ((m = re.exec(txt))) {
        if (m.index > last) out.push(txt.slice(last, m.index));
        const s = slots[m[1]];
        if (!s) return null;
        out.push(s);
        last = re.lastIndex;
    }
    if (last < txt.length) out.push(txt.slice(last));
    return out;
}

/** Capitalise the sentence when it opens with text; a name or value may open it as is. */
/** Sentence case for a row label that is stored in lower case for sentences. */
const upFirst = (s) => String(s).charAt(0).toUpperCase() + String(s).slice(1);

function capFirst(parts) {
    const s = parts[0];
    if (typeof s !== 'string') return parts;
    const j = s.search(/\S/);
    if (j < 0) return parts;
    parts[0] = s.slice(0, j) + s.charAt(j).toUpperCase() + s.slice(j + 1);
    return parts;
}

/** Join the fragments that resolved: "a, b, c." — one sentence. */
function clause(frags, sep = ', ', end = '.') {
    const ok = frags.filter(Boolean);
    if (!ok.length) return [];
    const out = [];
    ok.forEach((f, i) => { if (i) out.push(sep); out.push(...f); });
    if (end) out.push(end);
    return capFirst(out);
}

/** Sentences one after the other, a space between. */
function join(...sentences) {
    const out = [];
    for (const s of sentences) {
        if (!s || !s.length) continue;
        if (out.length) out.push(' ');
        out.push(...s);
    }
    return out;
}

/** The All-settings list: "label value · label value". */
function more(t, items) {
    const out = [];
    const kept = [];
    let n = 0;
    for (const it of items) {
        const [labelKey, slot] = it;
        if (!slot) continue;
        if (n) out.push(' · ');
        out.push((typeof labelKey === 'object' ? labelKey.raw : t(labelKey)) + ' ', slot);
        kept.push({ labelKey, slot });
        n += 1;
    }
    return { parts: out, count: n, items: kept };
}

// ── settings rows (#1321) ──
// The same slots, as Home Assistant settings rows: a label, the value, a tap
// to edit. The model above stays the one source; nothing here adds a key.

/** The row label of a slot that the sentence asks without naming it. */
const ROW_LABEL = {
    tariff_mode: 'config_tariff_mode',
    tariff_classification_mode: 'config_tariff_class_mode',
    electricity_import_rate: 'config_import_rate',
    'number.sem_electricity_import_rate': 'config_import_rate',
    electricity_off_peak_rate: 'config_off_peak_rate',
    electricity_export_rate: 'next_row_export_rate',
    'number.sem_electricity_export_rate': 'next_row_export_rate',
    import_vat_percent: 'next_more_vat',
    import_markup: 'next_more_markup',
    import_energy_tax: 'next_more_energy_tax',
    grid_import_surcharge: 'next_more_grid_fee',
    'number.sem_cheap_price_threshold': 'next_row_cheap_below',
    'number.sem_expensive_price_threshold': 'next_row_expensive_above',
    peak_limit_unlimited: 'next_peak_limit',
    target_peak_limit: 'next_row_peak_level',
    inverter_ac_limit_w: 'next_more_ac_limit',
    'switch.sem_forecast_spending_enabled': 'next_row_spend_sun',
    heat_pump_rated_power: 'config_hp_rated_power',
    hot_water_rated_power: 'config_hw_rated_power',
    heat_pump_boost_offset: 'next_row_boost',
    'number.sem_heat_pump_boost_offset': 'next_row_boost',
    heat_pump_tariff_rate: 'next_more_own_tariff',
    'number.sem_hot_water_solar_target': 'next_row_hw_target',
    'number.sem_legionella_target_temp': 'next_row_legionella_temp',
    'number.sem_legionella_interval_hours': 'next_row_legionella_interval',
    mobile_notification_service: 'next_row_notify_to',
    'number.sem_update_interval': 'next_row_update_every',
    'switch.sem_ev_morning_window_enabled': 'next_row_morning',
    'number.sem_ev_morning_window_hours': 'next_row_morning_hours',
    'number.sem_night_start_offset_min': 'next_night_offset',
    'number.sem_night_latest_end': 'next_night_end',
    'switch.sem_vacation_mode': 'next_row_vacation',
    status_retention_days: 'next_row_keep_history',
};
const ACTION_LABEL = {
    flip_grid_sign: 'next_row_flip_grid', flip_battery_sign: 'next_row_flip_battery',
    open_battery: 'next_bq_levels_open',
};
const CHARGER_ID_LABEL = [
    [/^number\.sem_charger_.+_ev_phases$/, 'config_ev_phases'],
    [/^number\.sem_charger_.+_minimum_current$/, 'next_row_min_current'],
    [/^number\.sem_charger_.+_maximum_current$/, 'next_row_max_current'],
];
// One line of help under a row: the setting's own help text, where it has one.
const ROW_HELP = {
    heat_pump_rated_power: 'config_help_hp_rated_power',
    hot_water_rated_power: 'config_help_hw_rated_power',
    heat_pump_tariff_rate: 'config_help_hp_tariff_rate',
    // (#1574) the value is the wear each way; a stored kWh counts it twice
    battery_cycle_cost: 'config_help_bs_cycle_cost',
};

/** Sentence case, and the unit in brackets dropped: the value carries it. */
export function rowText(s) {
    const x = String(s || '').replace(/\s*\([^)]*\)\s*$/, '').trim();
    return x ? x.charAt(0).toUpperCase() + x.slice(1) : x;
}

/** The label key a slot has as a row, or null. */
export function rowLabelKey(slot) {
    if (!slot) return null;
    if (slot.action) return ACTION_LABEL[slot.action] || slot.labelKey || null;
    if (slot.id) {
        const hit = CHARGER_ID_LABEL.find(([re]) => re.test(slot.id));
        if (hit) return hit[1];
        if (ROW_LABEL[slot.id]) return ROW_LABEL[slot.id];
    }
    if (slot.option === 'ev_chargers' && slot.key === 'ev_target_type') return 'next_goal_unit';
    if (slot.option && ROW_LABEL[slot.option]) return ROW_LABEL[slot.option];
    if (slot.option && ENTITY_FIELDS[slot.option]) return ENTITY_FIELDS[slot.option].labelKey;
    if (slot.option === 'ev_chargers' && CHARGER_ENTITY_FIELDS[slot.key]) return CHARGER_ENTITY_FIELDS[slot.key].labelKey;
    return null;
}

/**
 * The rows of one group: the slots its sentence asks (everyday, `more: false`)
 * then the All-settings list (`more: true`). `prefix` names a charger.
 * A row is { label, help, slot, more }; a slot shows once.
 */
export function rowsFor(sentence, items, t, prefix = '') {
    const out = [];
    const seen = new Set();
    const add = (label, slot, more) => {
        if (!slot) return;
        const id = pendingKey(slot) || label;
        if (seen.has(id)) return;
        seen.add(id);
        const hk = slot.helpKey || (slot.option && ROW_HELP[slot.option]);
        out.push({ label: prefix ? `${prefix} · ${label}` : label, help: hk ? t(hk) : '', slot, more });
    };
    for (const p of sentence || []) {
        if (!p || typeof p !== 'object' || p.ro) continue;
        if (!(p.id || p.option || p.action)) continue;
        const key = rowLabelKey(p);
        // (#1321) a slot with no label key reads "Setting", never its raw id (a test holds every slot to a key)
        add(key ? rowText(t(key)) : rowText(t('next_row_setting')), p, false);
    }
    for (const it of items || []) {
        const l = it.labelKey;
        add(typeof l === 'object' ? rowText(l.raw) : rowText(t(l)), it.slot, true);
    }
    return out;
}

/** The sentence as plain text (no editing): slots read as their value. */
export function sentenceText(parts, t, states, valueOf = (s) => s.value) {
    const txt = (parts || []).map((p) => {
        if (typeof p === 'string') return p;
        if (!p || typeof p !== 'object' || p.kind === 'action' || p.silent) return '';
        return slotText(p, t, valueOf(p), states, true);
    }).join('');
    // a dropped action leaves its brackets and spaces behind
    return txt.replace(/,\s*\)/g, ')').replace(/\(\s*,\s*/g, '(').replace(/\s*\(\s*\)/g, '').replace(/\s+([.,])/g, '$1').replace(/\s{2,}/g, ' ').trim();
}

// ── option vocabularies (labels are translation keys) ──

const TARIFF_MODES = [
    { value: 'static', labelKey: 'next_tariff_static' },
    { value: 'dynamic', labelKey: 'next_tariff_dynamic' },
    { value: 'calendar', labelKey: 'next_tariff_calendar' },
];
const CLASS_MODES = [
    { value: 'percentile', labelKey: 'next_class_percentile' },
    { value: 'static', labelKey: 'next_class_static' },
];
const FEE_MODELS = ['none', 'per_kwh', 'tiered'].map((v) => ({ value: v, labelKey: 'config_fee_model_' + v }));
const PRICE_BASIS = ['all_in', 'spot_incl_vat', 'spot'].map((v) => ({ value: v, labelKey: 'config_price_basis_' + v }));
const PRESETS = ['none', 'nl_2027', 'custom'].map((v) => ({ value: v, labelKey: 'config_value_preset_' + v }));
const EXT_MODES = ['none', 'yield', 'observe'].map((v) => ({ value: v, labelKey: 'config_ext_ctrl_mode_' + v }));
const TARGET_TYPES = [{ value: 'kwh', labelKey: 'next_target_kwh' }, { value: 'soc', labelKey: 'next_target_soc' }];
const FORECAST_SOURCES = [
    { value: 'auto', labelKey: 'config_forecast_source_auto' },
    { value: 'solcast', label: 'Solcast' }, { value: 'forecast_solar', label: 'Forecast.Solar' },
    { value: 'open_meteo', label: 'Open-Meteo' }, { value: 'helios', label: 'Helios' },
];
const HP_STEP_DOWN = ['off', 'setpoint', 'block'].map((v) => ({ value: v, labelKey: 'config_hp_step_down_' + v }));
const SETPOINT_MODELS = ['signed', 'inverted', 'direction_select'].map((v) => ({ value: v, labelKey: 'config_setpoint_model_' + v }));

// Entity fields: the option key, the domains and the device class an entity
// picker is filtered by. 'power', 'co2_intensity' and
// 'outdoor_temperature' are filters (util/detect-rows.js), not device classes.
const CONTACT_DOMAINS = ['switch', 'input_boolean', 'text', 'input_text', 'number', 'input_number', 'select', 'input_select'];
const VALUE_CONTACT_DOMAINS = new Set(['text', 'input_text', 'number', 'input_number', 'select', 'input_select']);
const EXT_INDICATOR_DOMAINS = ['binary_sensor', 'switch', 'input_boolean', 'select', 'input_select'];
export const ENTITY_FIELDS = {
    grid_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_grid_power_sensor' },
    solar_production_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_solar_production_sensor' },
    battery_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_battery_power_sensor' },
    house_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_house_power_sensor' },
    battery_soc_sensor: { domain: 'sensor', labelKey: 'config_battery_soc_sensor' },
    battery_cycles_sensor: { domain: 'sensor', labelKey: 'config_battery_cycles_sensor' },
    battery_discharge_control_entity: { domain: 'number', labelKey: 'config_batt_discharge_entity' },
    battery_external_control_indicator: { domain: EXT_INDICATOR_DOMAINS, labelKey: 'config_ext_ctrl_entity' },
    battery_charge_end_soc_entity: { domain: ['number', 'sensor', 'input_number'], labelKey: 'config_batt_charge_end_entity' },
    battery_discharge_end_soc_entity: { domain: ['number', 'sensor', 'input_number'], labelKey: 'config_batt_discharge_end_entity' },
    battery_charge_select_entity: { domain: ['select', 'input_select'], labelKey: 'config_charge_select_entity' },
    battery_hold_select_entity: { domain: ['select', 'input_select'], labelKey: 'config_hold_select_entity' },
    battery_force_charge_switch: { domain: ['switch', 'input_boolean'], labelKey: 'config_charge_switch_entity' },
    battery_target_soc_entity: { domain: ['number', 'input_number'], labelKey: 'config_charge_target_entity' },
    battery_force_discharge_control_entity: { domain: 'number', labelKey: 'config_force_discharge_entity' },
    battery_strategy_control_entity: { domain: 'select', labelKey: 'config_strategy_entity' },
    battery_power_direction_entity: { domain: 'select', labelKey: 'config_direction_entity' },
    deye_system_work_mode_entity: { domain: 'select', labelKey: 'config_deye_system_work_mode_entity' },
    dynamic_tariff_entity: { domain: 'sensor', labelKey: 'config_dynamic_tariff_entity' },
    dynamic_forecast_entity: { domain: 'sensor', labelKey: 'config_dynamic_forecast_entity' },
    dynamic_feedin_entity: { domain: 'sensor', labelKey: 'config_dynamic_feedin_entity' },
    tariff_schedule_entity: { domain: 'schedule', labelKey: 'config_tariff_schedule_entity' },
    grid_co2_entity: { domain: 'sensor', deviceClass: 'co2_intensity', labelKey: 'config_grid_co2_entity' },
    outdoor_temperature_entity: { domain: ['sensor', 'weather'], deviceClass: 'outdoor_temperature', labelKey: 'config_outdoor_temperature_entity' },
    grid_import_power_entity: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_grid_import_entity' },
    grid_export_power_entity: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_grid_export_entity' },
    heat_pump_relay1_entity: { domain: CONTACT_DOMAINS, labelKey: 'config_hp_relay1' },
    heat_pump_relay2_entity: { domain: CONTACT_DOMAINS, labelKey: 'config_hp_relay2' },
    heat_pump_climate_entity: { domain: 'climate', labelKey: 'config_hp_climate' },
    heat_pump_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_hp_power_sensor' },
    heat_pump_energy_sensor: { domain: 'sensor', deviceClass: 'energy', labelKey: 'config_hp_energy_sensor' },
    heat_pump_temperature_sensor: { domain: 'sensor', deviceClass: 'temperature', labelKey: 'config_hp_temperature_sensor' },
    vacation_mode_entity: { domain: ['binary_sensor', 'input_boolean', 'switch', 'calendar'], labelKey: 'config_vacation_entity' },
    heat_pump_tariff_entity: { domain: ['sensor', 'input_number'], labelKey: 'device_tariff_entity' },
    heat_pump_tariff_meter: { domain: 'sensor', deviceClass: 'energy', labelKey: 'device_tariff_meter' },
    hot_water_entity: { domain: ['switch', 'input_boolean', 'water_heater', 'climate'], labelKey: 'config_hw_entity' },
    hot_water_temperature_sensor: { domain: 'sensor', deviceClass: 'temperature', labelKey: 'config_hw_temp_sensor' },
    hot_water_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_hw_power_sensor' },
    hot_water_energy_sensor: { domain: 'sensor', deviceClass: 'energy', labelKey: 'config_hw_energy_sensor' },
    shed_signal_entity: { domain: ['binary_sensor', 'input_boolean'], labelKey: 'config_shed_signal_entity' },
};
export const CHARGER_ENTITY_FIELDS = {
    ev_connected_sensor: { domain: ['binary_sensor', 'sensor'], labelKey: 'config_ev_connected_sensor' },
    ev_charging_power_sensor: { domain: 'sensor', deviceClass: 'power', labelKey: 'config_ev_charging_power' },
    ev_current_control_entity: { domain: 'number', labelKey: 'config_ev_current_control' },
    ev_start_stop_entity: { domain: ['switch', 'button'], labelKey: 'config_ev_start_stop' },
    ev_phase_switch_entity: { domain: ['select', 'number', 'switch', 'input_select', 'input_number', 'input_boolean'], labelKey: 'config_ev_phase_switch' },
    ev_charge_mode_entity: { domain: ['select', 'input_select'], labelKey: 'config_ev_charge_mode' },
    vehicle_soc_entity: { domain: 'sensor', labelKey: 'config_ev_vehicle_soc' },
    external_control_indicator: { domain: EXT_INDICATOR_DOMAINS, labelKey: 'config_ext_ctrl_entity' },
};

/** Device classes the picker filters with a function, not includeDeviceClasses. */
export const FILTER_CLASSES = new Set(['power', 'co2_intensity', 'outdoor_temperature']);

/** A heat-pump contact that takes ON/OFF values (text / number / select), not a switch. */
export function isValueContact(entityId) {
    const d = String(entityId || '').split('.')[0];
    return VALUE_CONTACT_DOMAINS.has(d);
}

/** Classic _addCharger: the first free `ev_charger[_n]` id and its skeleton.
 *  (#1421) `runtimeIds` holds every id a charger ever had (`get_config`'s
 *  `charger_ids_used`): SEM keeps a removed charger's sessions under its id,
 *  so a new charger never takes it. The rule is `unit_ids.next_unit_id`'s. */
export function chargerSkeleton(existing, runtimeIds, name) {
    const list = Array.isArray(existing) ? existing : [];
    const ids = new Set([...list.map((c) => c && c.id).filter(Boolean), ...(runtimeIds || [])]);
    let id = 'ev_charger', n = 1;
    while (ids.has(id)) { id = `ev_charger_${n++}`; }
    return { id, name: `${name} ${list.length + 1}`, ev_min_current: 6, ev_surplus_priority: list.length + 3 };
}

// ── discovery helpers the card reuses ──

export function hasBattery(states) {
    if (!states) return false;
    if (st(states, 'sensor.sem_battery_soc') || st(states, 'sensor.sem_battery_power')) return true;
    return Object.keys(states).some((id) => /^sensor\.sem_battery_b\d+_power$/.test(id));
}

/** `number.sem_battery_reserve_soc` (one battery) or `..._b<n>_reserve_soc` (several). */
export function reserveIds(states) {
    return Object.keys(states || {}).filter((id) => /^number\.sem_battery_(b\d+_)?reserve_soc$/.test(id)).sort();
}

/** PV strings from their power sensors (a restored, removed string is not one). */
export function pvStrings(states) {
    const out = [];
    for (const id of Object.keys(states || {})) {
        const m = id.match(/^sensor\.sem_pv_string_(pv\d+)_power$/);
        if (!m) continue;
        const e = states[id];
        if (e?.attributes?.restored === true) continue;
        out.push({ slot: m[1], name: e?.attributes?.string_name || m[1].toUpperCase() });
    }
    out.sort((a, b) => a.slot.localeCompare(b.slot, undefined, { numeric: true }));
    return out;
}

/** The Setup check rows. */
export function setupItems(states, options) {
    const o = options || {};
    const chargers = Object.keys(states || {}).some((id) => /^number\.sem_charger_.+_minimum_current$/.test(id));
    const on = (id) => st(states, id)?.state === 'on';
    const tariffDone = o.tariff_mode === 'dynamic' ? !!o.dynamic_tariff_entity
        : o.tariff_mode === 'calendar' ? !!o.tariff_schedule_entity : !!o.electricity_import_rate;
    // (#1371) only what every house needs counts; the rest is optional
    return [
        { key: 'energy', labelKey: 'config_overview_energy_dashboard', done: !!st(states, 'sensor.sem_charging_state') },
        { key: 'ev', labelKey: 'config_overview_chargers', done: chargers, optional: true },
        { key: 'hp', labelKey: 'heat_pump_title', done: on('binary_sensor.sem_heat_pump_registered'), optional: true },
        { key: 'hw', labelKey: 'config_section_hot_water', done: !!o.hot_water_entity, optional: true },
        { key: 'tariff', labelKey: 'config_section_tariff', done: tariffDone },
        { key: 'battery', labelKey: 'config_section_battery_zones', done: hasBattery(states), optional: true },
        { key: 'loads', labelKey: 'config_section_load_management', done: !!o.load_management_enabled, optional: true },
    ];
}

/** Loads with a power entity, for the freshness tiles (chargers and the battery have their own). */
export function loadSources(states, hass = { states }) {
    const devs = st(states, 'sensor.sem_controllable_devices_count')?.attributes?.devices;
    const out = [];
    const list = devs && typeof devs === 'object' ? Object.entries(devs) : [];
    for (const [id, d] of list) {
        if (!d || typeof d !== 'object') continue;
        if (d.device_type === 'ev_charger' || d.device_type === 'battery') continue;
        if (!d.power_entity) continue;
        out.push({ id, name: displayName(hass, { name: d.name, entity: d.power_entity, id }), entity: d.power_entity });
    }
    return out;
}

/** Unavailable: SEM's own count, of every sem_ entity HA knows. */
export function unavailableCount(states) {
    const e = st(states, 'sensor.sem_diag_sensors_unavailable');
    const n = alive(e) ? num(e.state) : null;
    const m = Object.keys(states || {}).filter((id) => /^[a-z_]+\.sem_/.test(id)).length;
    return { n, m };
}

/** How SEM reaches the battery (classic Battery zones + Tariff "battery control"). */
function batteryWiring(o, cur, n = 0, states = null, t = (k) => k) {
    if (!o) return [];
    const e = (k) => [ENTITY_FIELDS[k].labelKey, optEntity(o, k)];
    const ext = optSelect(o, 'battery_external_control_mode', EXT_MODES, 'none');
    const items = [
        e('battery_soc_sensor'),
        e('battery_cycles_sensor'),
        e('battery_discharge_control_entity'),
        e('battery_charge_end_soc_entity'),
        e('battery_discharge_end_soc_entity'),
        ['config_ext_ctrl_mode', ext],
    ];
    items.push(...chargeFields(o, n, states, t));
    items.push(...holdFields(o, states, t));
    if (ext && ext.value !== 'none') items.push(e('battery_external_control_indicator'));
    if (n < 2) items.push(e('battery_force_discharge_control_entity'), e('battery_strategy_control_entity'));
    if (o.battery_strategy_control_entity) {
        const sel = o.battery_strategy_control_entity;
        items.push(
            ['config_strategy_val_active', optionSlot(o, 'battery_strategy_active_value', sel, states, 'api', 'absent')],
            ['config_strategy_val_idle', optionSlot(o, 'battery_strategy_idle_value', sel, states, 'eco', 'absent')],
            ['config_strategy_val_selfc', optionSlot(o, 'battery_strategy_self_consume_value', sel, states, 'nom', 'absent')],
            ['config_strategy_val_off', optionSlot(o, 'battery_strategy_off_value', sel, states, 'idle', 'absent')],
        );
    }
    items.push(
        ['config_battery_bidirectional', optSwitch(o, 'battery_setpoint_bidirectional', false)],
        ['config_setpoint_model', optSelect(o, 'battery_setpoint_model', withCurrent(SETPOINT_MODELS, o.battery_setpoint_model), 'signed')],
    );
    if (o.battery_setpoint_model === 'direction_select') {
        items.push(
            e('battery_power_direction_entity'),
            ['config_direction_val_discharge', optionSlot(o, 'battery_direction_discharge_value', o.battery_power_direction_entity, states, 'discharge', 'default')],
            ['config_direction_val_charge', optionSlot(o, 'battery_direction_charge_value', o.battery_power_direction_entity, states, 'charge', 'default')],
        );
    }
    if (o.battery_charge_platform === 'deye') {
        items.push(
            ['config_deye_system_work_mode', optSwitch(o, 'deye_system_work_mode_control', false)],
            e('deye_system_work_mode_entity'),
        );
    }
    return items;
}

/**
 * (#1362) The grid-charge fields. The select pair is one shared setting, so it
 * shows for one battery and for several. The switch and the target are shared
 * too, but one pack's stop would undo another's charge: with several batteries
 * a line says so instead (#1377).
 */
function chargeFields(o, n, states, t) {
    const e = (k) => [ENTITY_FIELDS[k].labelKey, optEntity(o, k)];
    const items = [e('battery_charge_select_entity')];
    if (o.battery_charge_select_entity) {
        items.push(['config_charge_select_option',
            optionSlot(o, 'battery_charge_select_option', o.battery_charge_select_entity, states)]);
    }
    const hasSel = !!o.battery_charge_select_entity, hasOpt = !!o.battery_charge_select_option;
    if (hasSel !== hasOpt) {
        items.push([hasSel ? 'config_charge_select_option' : 'config_charge_select_entity',
            text(t(hasSel ? 'config_charge_select_need_option' : 'config_charge_select_need_select'))]);
    }
    if (n > 1) items.push(['config_charge_switch_entity', text(t('config_charge_switch_one_battery'))]);
    else items.push(e('battery_force_charge_switch'), e('battery_target_soc_entity'));
    return items;
}

/**
 * (#1362) The hold select: one shared setting, for one battery and for
 * several. For an inverter with no discharge-limit number, SEM sets the
 * option to keep the battery for a dearer hour, and for a grid charge.
 */
function holdFields(o, states, t) {
    const items = [[ENTITY_FIELDS.battery_hold_select_entity.labelKey, optEntity(o, 'battery_hold_select_entity')]];
    if (o.battery_hold_select_entity) {
        items.push(['config_hold_select_option',
            optionSlot(o, 'battery_hold_select_option', o.battery_hold_select_entity, states)]);
    }
    const hasSel = !!o.battery_hold_select_entity, hasOpt = !!o.battery_hold_select_option;
    if (hasSel !== hasOpt) {
        items.push([hasSel ? 'config_hold_select_option' : 'config_hold_select_entity',
            text(t(hasSel ? 'config_hold_select_need_option' : 'config_hold_select_need_select'))]);
    } else if (hasOpt && readChecklist(states)?.hold_option_refused === o.battery_hold_select_option) {
        // (#1544) SEM's own answer: its words order a discharge or a charge
        items.push(['config_hold_select_option',
            text(t('config_hold_select_orders').replace('{option}', o.battery_hold_select_option))]);
    }
    return items;
}

/** The night charge scheduler's tuning (classic _renderBatteryScheduler). */
function batteryScheduler(o, cur, states, t) {
    // (#1518) nobody set SEM's own size and Home Assistant has one: that one is in use
    const inUse = sizeFromEnergy(states) ? batterySize(states).nominal : null;
    const size = optNum(o, 'battery_capacity_kwh', { min: 1, max: 100, step: 0.5, unit: 'kWh', default: 10 });
    return [
        // the help sits in the row's dialog, where a size is typed
        ['config_bs_capacity', inUse !== null && size ? { ...size, helpKey: 'config_bs_capacity_in_use_help' } : size],
        ...(inUse !== null ? [['config_bs_capacity_in_use', text(fmtNum(inUse, 1) + ' kWh, ' + t('next_batt_from_ha'))]] : []),
        ['config_bs_max_charge', optNum(o, 'battery_max_charge_power_w', { min: 500, max: 25000, step: 100, unit: 'W', default: 5000 })],
        ['config_bs_efficiency', optNum(o, 'battery_roundtrip_efficiency', { min: 0.7, max: 0.99, step: 0.01, unit: '', default: 0.92 })],
        ['config_bs_cycle_cost', optNum(o, 'battery_cycle_cost', { min: 0, max: 0.5, step: 0.001, unit: `${cur}/kWh`, default: 0.02 })],
        ['config_bs_trigger_hour', optNum(o, 'battery_precharge_trigger_hour', { min: 18, max: 23, step: 1, unit: 'h', default: 21 })],
        ['config_bs_replan_interval', optNum(o, 'battery_replan_interval_min', { min: 5, max: 120, step: 5, unit: 'min', default: 30 })],
        ['config_bs_block_mode', optSwitch(o, 'battery_prefer_consecutive_window', true)],
        ['config_bs_max_target_soc', optNum(o, 'battery_max_target_soc', { min: 50, max: 100, step: 5, unit: '%', default: 95 })],
        ['config_bs_min_deficit', optNum(o, 'battery_min_deficit_kwh', { min: 0.5, max: 10, step: 0.5, unit: 'kWh', default: 2 })],
        ['config_bs_pessimism', optNum(o, 'battery_pessimism_weight', { min: 0, max: 1, step: 0.1, unit: '', default: 0.3 })],
        ['config_bs_force_neg', optSwitch(o, 'battery_force_charge_negative_price', true)],
    ];
}

/** A select whose stored value is outside the list keeps that value as an option. */
function withCurrent(options, value) {
    if (value == null || value === '' || options.some((x) => String(x.value) === String(value))) return options;
    return [...options, { value: String(value), label: String(value) }];
}

/**
 * (#1572) The options a select entity lists now, as text; null when it lists
 * none (not loaded, unavailable): the field then stays a free text.
 */
export function listedOptionsOf(states, entityId) {
    const l = entityId && states ? states[entityId]?.attributes?.options : null;
    return Array.isArray(l) && l.length ? l.map((v) => String(v)) : null;
}

/**
 * (#1572) The list for a field that holds one option of a select: an empty
 * entry, the entity's options, and a saved value the entity does not list,
 * kept and marked (goneKey), never dropped.
 */
export function optionChoices(listed, current, placeholder = '') {
    const out = [{ value: '', label: placeholder ? `- (${placeholder})` : '-' },
        ...listed.map((v) => ({ value: v, label: v }))];
    const cur = current == null ? '' : String(current);
    // blank or only spaces: nothing to keep or mark (the Configure pages agree)
    if (cur.trim() !== '' && !listed.includes(cur)) out.push({ value: cur, label: cur, goneKey: 'config_option_gone' });
    return out;
}

/** (#1572) The entries of a select row as the dropdown shows them: each with its label, a lost one marked. */
export function selectChoices(slot, t) {
    return (slot.options || []).map((o) => ({ value: o.value, label: optionLabel(o, t) }));
}

/** (#1572) What a list entry reads: its label, with the mark when the entity lacks it. */
export function optionLabel(o, t) {
    if (o.labelKey) return t(o.labelKey);
    const label = String(o.label ?? o.value);
    return o.goneKey ? `${label} (${t(o.goneKey)})` : label;
}

/**
 * (#1572) A setting that holds one option of a select entity: a list of that
 * entity's own options, or the free text it was when the entity lists none.
 * What an empty value means differs by setting, and the list says it:
 *   empty 'default': empty and never set both make SEM use the placeholder,
 *                    so the empty entry names it;
 *   empty 'absent':  only a setting never set uses the placeholder (the row
 *                    then shows it); an empty one means SEM has no value;
 *   otherwise:       the placeholder is only an example for the text field.
 * In the last two the empty entry is a plain dash.
 */
function optionSlot(opts, key, entityId, states, placeholder = '', empty = '') {
    const listed = listedOptionsOf(states, entityId);
    if (!listed) return optTextPh(opts, key, placeholder);
    if (!opts) return null;
    const stored = opts[key] == null ? (empty === 'absent' ? placeholder : '') : String(opts[key]);
    return { option: key, kind: 'select', value: stored,
        options: optionChoices(listed, stored, empty === 'default' ? placeholder : '') };
}

/** (#1572) The same for a value in one charger's entry. */
function chargerOptionSlot(opts, cid, key, entityId, states, placeholder = '') {
    const listed = listedOptionsOf(states, entityId);
    if (!listed) return chargerSlot(opts, cid, key, 'text', { placeholder });
    const c = opts ? (opts.ev_chargers || []).find((x) => x && x.id === cid) : null;
    // the placeholder is an example here (empty: SEM writes no value), so the empty entry is a plain dash
    return chargerSlot(opts, cid, key, 'select', { options: optionChoices(listed, c ? c[key] : ''), def: '' });
}

function optTextPh(opts, key, placeholder) {
    const s0 = optText(opts, key);
    return s0 ? { ...s0, placeholder } : null;
}

// ── the groups ──

/**
 * ctx = { options, currency, chargers: [{cid, name}], labels: {control, provider,
 *         gridSign, battSign}, notifyServices: [{value, label}] }
 */
export function groups(states, t, ctx = {}) {
    const o = ctx.options || null;
    const cur = ctx.currency || 'EUR';
    const perKwh = `${cur}/kWh`;
    const labels = ctx.labels || {};
    const out = [];

    // 1 · How I pay
    {
        const mode = optSelect(o, 'tariff_mode', TARIFF_MODES, 'static');
        const modeV = mode ? mode.value : '';
        const rate = numSlot(states, 'number.sem_electricity_import_rate')
            || optNum(o, 'electricity_import_rate', { min: 0, max: 10000, step: 0.001, unit: perKwh, default: 0.3387 });
        const offPeak = optNum(o, 'electricity_off_peak_rate', { min: 0, max: 10000, step: 0.001, unit: perKwh,
            default: o ? (o.electricity_nt_rate ?? o.electricity_import_rate ?? 0.3387) : 0.3387 });
        const exportRate = numSlot(states, 'number.sem_electricity_export_rate')
            || optNum(o, 'electricity_export_rate', { min: 0, max: 10000, step: 0.001, unit: perKwh, default: 0.075 });
        const vat = optNum(o, 'import_vat_percent', { min: 0, max: 100, step: 0.1, unit: '%', default: 0 });
        const fee = optNum(o, 'grid_import_surcharge', { min: 0, max: 10, step: 0.001, unit: perKwh, default: 0 });
        const cheap = numSlot(states, 'number.sem_cheap_price_threshold');
        const expensive = numSlot(states, 'number.sem_expensive_price_threshold');
        const basis = modeV === 'dynamic' ? optSelect(o, 'tariff_classification_mode', CLASS_MODES, 'percentile') : null;
        const provider = text(labels.provider);
        const feeModel = optSelect(o, 'feed_in_fee_model', FEE_MODELS, 'none');
        // (#1529) a saved choice that is gone (the fixed monthly fee) is no fee
        if (feeModel && !FEE_MODELS.some((m) => m.value === feeModel.value)) feeModel.value = 'none';
        const feeV = feeModel ? feeModel.value : 'none';
        // (#1354) only what changes the price: an all-in price takes no VAT,
        // markup or tax; the grid fee is added by the dynamic tariff only
        const basisSel = optSelect(o, 'import_price_basis', PRICE_BASIS, 'all_in');
        const adds = priceAddOns(basisSel ? basisSel.value : 'all_in', modeV);
        const markup = optNum(o, 'import_markup', { min: 0, max: 10000, step: 0.0001, unit: perKwh, default: 0 });
        const tax = optNum(o, 'import_energy_tax', { min: 0, max: 10000, step: 0.0001, unit: perKwh, default: 0 });
        const isSet = (slot) => !!slot && Number(slot.value) > 0;
        const byRange = modeV === 'dynamic' && !!basis && basis.value !== 'static';
        const first = modeV === 'dynamic'
            ? (frag(t, 'next_pay_dynamic', { mode, provider }) || frag(t, 'next_pay_mode', { mode }))
            : modeV === 'calendar'
                ? (frag(t, 'next_pay_calendar', { mode, rate, offpeak: offPeak }) || frag(t, 'next_pay_mode', { mode }))
                : (frag(t, 'next_pay_static', { mode, rate }) || frag(t, 'next_pay_rate', { rate }) || frag(t, 'next_pay_mode', { mode }));
        const sentence = join(
            first ? capFirst(first) : [],
            clause([
                adds.vat && isSet(vat) ? frag(t, 'next_pay_plus_vat', { vat }) : null,
                adds.markup && isSet(markup) ? frag(t, 'next_pay_plus_markup', { markup }) : null,
                adds.tax && isSet(tax) ? frag(t, 'next_pay_plus_tax', { tax }) : null,
                adds.fee && isSet(fee) ? frag(t, 'next_pay_plus_fee', { fee }) : null,
            ]),
            clause([frag(t, 'next_pay_export', { export: exportRate })]),
            // (#1321) by price range the fixed thresholds are not used: naming them contradicts the hours SEM calls cheap
            clause([byRange ? frag(t, 'next_pay_by_range', { basis })
                : (frag(t, 'next_pay_thresholds', { cheap, expensive, basis }) || frag(t, 'next_pay_thresholds_plain', { cheap, expensive }))]),
        );
        const m = more(t, [
            ['next_more_demand_charge', numSlot(states, 'number.sem_demand_charge_rate')
                || optNum(o, 'demand_charge_rate', { min: 0, max: 100000, step: 0.01, unit: `${cur}/kW`, default: 4.32 })],
            ['next_more_off_peak', modeV === 'calendar' || modeV === 'dynamic' ? null : offPeak],
            ['next_more_fee_model', feeModel],
            ['next_more_fee_amount', feeV === 'per_kwh'
                ? optNum(o, 'feed_in_fee', { min: 0, max: 100000, step: 0.0001, unit: perKwh, default: 0 }) : null],
            ['next_more_fee_tiers', feeV === 'tiered' ? optText(o, 'feed_in_fee_tiers') : null],
            ['next_more_price_basis', basisSel],
            ['next_more_markup', adds.markup ? markup : null],
            ['next_more_energy_tax', adds.tax ? tax : null],
            ['next_more_vat', adds.vat ? vat : null],
            ['next_more_grid_fee', adds.fee ? fee : null],
            ['next_more_export_floor', optNum(o, 'export_value_threshold', { min: -10000, max: 10000, step: 0.0001, unit: perKwh, default: 0 })],
            ['next_more_preset', optSelect(o, 'tariff_value_preset', PRESETS, 'none')],
            ...(modeV === 'dynamic' ? ['dynamic_tariff_entity', 'dynamic_forecast_entity', 'dynamic_feedin_entity']
                .map((k) => [ENTITY_FIELDS[k].labelKey, optEntity(o, k)]) : []),
            [ENTITY_FIELDS.tariff_schedule_entity.labelKey, modeV === 'calendar' ? optEntity(o, 'tariff_schedule_entity') : null],
        ]);
        out.push({ key: 'pay', titleKey: 'next_g_pay', diagnoseSection: DIAGNOSE.pay, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    // 2 · What SEM may do
    {
        // (#1354) the peak limit is ONE question, the same model as the classic card
        const pq = o ? peakQuestion({ unlimited: !!o.peak_limit_unlimited, limitKw: o.target_peak_limit }) : null;
        const answer = pq ? { option: 'peak_limit_unlimited', kind: 'select', peak: true,
            value: pq.limited ? 'limit' : 'none',
            options: [{ value: 'limit', labelKey: PEAK_TEXT.limit }, { value: 'none', labelKey: PEAK_TEXT.none }] } : null;
        const kwRange = { min: PEAK_KW.min, max: PEAK_KW.max, step: PEAK_KW.step, unit: 'kW' };
        const limit = pq ? { ...optNum(o, 'target_peak_limit', { ...kwRange, default: PEAK_KW.fallback }), value: pq.kw } : null;
        const warn = optNum(o, 'warning_peak_level', { ...kwRange, default: 4.5 });
        const shed = optNum(o, 'emergency_peak_level', { ...kwRange, default: 6 });
        const ac = optNum(o, 'inverter_ac_limit_w', { min: 0, max: 100000, step: 100, unit: 'W', default: 0, zeroKey: 'next_none' });
        const acSet = ac && ac.value > 0 ? ac : null;
        const relay = o && o.shed_signal_entity ? o.shed_signal_entity : null;
        const sentence = join(
            // (#1321) the switch is the first row and says nothing in the prose: "Use a limit." is gone
            !pq ? [] : pq.limited
                ? [{ ...answer, silent: true }, t(PEAK_TEXT.label) + ' ', limit, '. ', t(PEAK_TEXT.sub)]
                : [{ ...answer, silent: true }, t(PEAK_TEXT.none), '. ', t(PEAK_TEXT.subNone)],
            clause([frag(t, 'next_may_ac', { ac: acSet })]),
        );
        const m = more(t, [
            ['next_more_load_mgmt', optSwitch(o, 'load_management_enabled', false)],
            ['config_lm_warning_peak', pq && pq.limited ? warn : null],
            ['config_lm_emergency_peak', pq && pq.limited ? shed : null],
            ['next_more_shed_signal', optEntity(o, 'shed_signal_entity')],
            ['next_more_operator_limit', relay ? optNum(o, 'shed_signal_limit', { min: 1, max: 80, step: 0.1, unit: 'kW', default: 4.2 }) : null],
            ['next_more_ac_limit', acSet ? null : ac],
            ['next_more_export_guard', switchSlot(states, 'switch.sem_export_guard_enabled')],
            ['next_more_engage', numSlot(states, 'number.sem_export_guard_engage_s')],
            ['next_more_release', numSlot(states, 'number.sem_export_guard_release_s')],
            ['next_more_override_external', switchSlot(states, 'switch.sem_export_guard_override_external')],
        ]);
        out.push({ key: 'may', titleKey: 'next_g_may', diagnoseSection: DIAGNOSE.may, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    // 3 · Battery rules (only with a battery)
    if (hasBattery(states)) {
        // (#1354) The levels, help, selling and reserves are asked in ONE
        // place: the battery on the Devices screen (as the classic card asks
        // them on its Battery tab). Here they are read back, with a link there.
        const lv = batteryLevels(states);
        const ro = (x) => (x === null ? null : { ro: true, value: Math.round(x) + ' %' });
        const lvSlots = { priority: ro(lv.priority), buffer: ro(lv.buffer), autostart: ro(lv.autostart) };
        // (#1510) a home with no charger has no car to help: the buffer still paces the
        // battery's help for loads (and ends the peak hold), so it stays, named for the
        // devices; auto-start is the car's alone, so it goes
        const anyCharger = Array.isArray(ctx.chargers) ? ctx.chargers.length > 0 : hasCharger(states);
        const zones = anyCharger
            ? (frag(t, 'next_batt_zones', lvSlots)
                || frag(t, 'next_batt_zones_two', { priority: lvSlots.priority, buffer: lvSlots.buffer }))
            : frag(t, 'next_batt_zones_plain', { priority: lvSlots.priority, buffer: lvSlots.buffer });
        const sentence = join(
            clause([zones], ', ', '. '),
            [{ kind: 'action', action: 'open_battery', labelKey: 'next_bq_levels_open', nav: true }],
            // (#1321) the switch reads as a full sentence, never "...will refill: on."
            spendSentence(switchSlot(states, 'switch.sem_forecast_spending_enabled')),
        );
        const m = more(t, [
            ['next_more_max_discharge', numSlot(states, BATTERY_QUESTIONS.discharge_max.entity)],
            ['next_more_drain_floor', numSlot(states, 'number.sem_battery_morning_drain_floor_soc')],
            ['next_more_house_sink', switchSlot(states, 'switch.sem_battery_house_sink_enabled')],
            ['battery_peak_hold', switchSlot(states, 'switch.sem_battery_peak_hold_enabled')],
            // (#1439) keep it full until the cheap hours end, on a low-sun night
            ['battery_keep_full', switchSlot(states, 'switch.sem_battery_keep_full_to_cheap_end')],
            // (#1362) grid-charge in the cheap day hours (a G12w 13:00-15:00)
            ['battery_day_charge', switchSlot(states, 'switch.sem_battery_day_cheap_charge')],
            ['next_more_protection', optSwitch(o, 'battery_discharge_protection_enabled', true)],
            ...batteryWiring(o, cur, batteryCount(states), states, t),
            ...batteryListItems(o, batteryCount(states), t),
            ['next_more_scheduler', optSwitch(o, 'battery_charge_scheduler_enabled', false)],
            ...(o && o.battery_charge_scheduler_enabled ? batteryScheduler(o, cur, states, t) : []),
        ]);
        out.push({ key: 'battery', titleKey: 'next_g_battery', diagnoseSection: DIAGNOSE.battery, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    // 4 · Chargers
    {
        const chargers = ctx.chargers || [];
        const control = text(labels.control);
        const sentences = [];
        const evRows = [];
        const moreItems = [];
        for (const c of chargers) {
            const cid = c.cid;
            const name = text(c.name || cid);
            const phases = numSlot(states, `number.sem_charger_${cid}_ev_phases`);
            const min = numSlot(states, `number.sem_charger_${cid}_minimum_current`);
            const max = numSlot(states, `number.sem_charger_${cid}_maximum_current`);
            const entry = o ? (o.ev_chargers || []).find((x) => x && x.id === cid) : null;
            const types = entry && entry.vehicle_soc_entity ? TARGET_TYPES : TARGET_TYPES.slice(0, 1);
            const type = chargerSlot(o, cid, 'ev_target_type', 'select', { options: types, def: 'kwh' });
            sentences.push(clause([
                // (#1321) current control reads as what it does: SEM sets the current
                (labels.controlRaw === 'number' ? frag(t, 'next_ch_name_sets', { name }) : frag(t, 'next_ch_name_control', { name, control })) || frag(t, 'next_ch_name', { name }),
                frag(t, 'next_ch_phases', { phases }),
                frag(t, 'next_ch_amps', { min, max }),
            ]));
            sentences.push(clause([frag(t, 'next_ch_targets', { type })]));
            // (#1321) the rows say which charger when there are several
            evRows.push(...rowsFor(sentences.slice(-2).flat(), [], t, chargers.length > 1 ? (c.name || cid) : ''));
            const lab = (key) => (chargers.length > 1 ? { raw: `${c.name || cid} · ${key.startsWith('next_more_') ? upFirst(t(key)) : t(key)}` } : key);
            const ce = (key) => [lab(CHARGER_ENTITY_FIELDS[key].labelKey), chargerSlot(o, cid, key, 'entity')];
            const ext = chargerSlot(o, cid, 'external_control_mode', 'select', { options: EXT_MODES, def: 'none' });
            moreItems.push(
                ce('ev_current_control_entity'),
                ce('ev_start_stop_entity'),
                ce('ev_connected_sensor'),
                ce('ev_charging_power_sensor'),
                ce('vehicle_soc_entity'),
                [lab('next_more_ext_control'), ext],
                ...(ext && ext.value !== 'none' ? [ce('external_control_indicator')] : []),
                // (#1420) a charger another app runs: the phase guard may lower its current first
                ...(ext && ext.value === 'yield' ? [[lab('next_more_lower_first'), chargerSlot(o, cid, 'phase_guard_lower_first', 'switch')]] : []),
                [lab('next_more_finish_by_departure'), chargerSlot(o, cid, 'finish_by_departure', 'switch')],
                [lab('next_more_capacity'), numSlot(states, `number.sem_charger_${cid}_ev_battery_capacity_kwh`, { unsetFlag: true })],
                [lab('next_more_use'), numSlot(states, `number.sem_charger_${cid}_ev_kwh_per_100km`)],
                [lab('next_more_phase_switching'), chargerSlot(o, cid, 'ev_phase_switching_enabled', 'switch')],
                ce('ev_phase_switch_entity'),
                ...(entry && entry.ev_phase_switch_entity ? [
                    [lab('config_ev_phase_1p'), chargerOptionSlot(o, cid, 'ev_phase_switch_value_1p', entry.ev_phase_switch_entity, states, '1 / off')],
                    [lab('config_ev_phase_3p'), chargerOptionSlot(o, cid, 'ev_phase_switch_value_3p', entry.ev_phase_switch_entity, states, '3 / on')],
                ] : []),
                ce('ev_charge_mode_entity'),
                ...(entry && entry.ev_charge_mode_entity ? [
                    [lab('config_ev_charge_mode_start'), chargerOptionSlot(o, cid, 'ev_charge_mode_start', entry.ev_charge_mode_entity, states, 'On / 2')],
                    [lab('config_ev_charge_mode_stop'), chargerOptionSlot(o, cid, 'ev_charge_mode_stop', entry.ev_charge_mode_entity, states, 'Off / 1')],
                ] : []),
            );
        }
        moreItems.push(
            ['next_more_enable_delay', numSlot(states, 'number.sem_ev_enable_delay_seconds')],
            ['next_more_disable_delay', numSlot(states, 'number.sem_ev_disable_delay_seconds')],
        );
        const sentence = chargers.length ? join(...sentences) : [t('next_ch_none')];
        const m = more(t, moreItems);
        out.push({ key: 'chargers', titleKey: 'next_g_chargers', diagnoseSection: DIAGNOSE.chargers, sentence, more: m.parts, count: m.count, rows: [...evRows, ...rowsFor([], m.items, t)] });
    }

    // 5 · Heat pump and hot water (the pickers set one up from scratch)
    {
        const hpOn = st(states, 'binary_sensor.sem_heat_pump_registered')?.state === 'on';
        const hpSet = hpOn || !!(o && (o.heat_pump_relay1_entity || o.heat_pump_climate_entity));
        const hwSet = !!(o && o.hot_water_entity);
        const e = (k) => [ENTITY_FIELDS[k].labelKey, optEntity(o, k)];
        const hpRate = optNum(o, 'heat_pump_tariff_rate', { min: 0, max: 10000, step: 0.001, unit: perKwh, default: 0 });
        const hpRateSet = hpRate && hpRate.value > 0 ? hpRate : null;
        const boost = hpOn ? numSlot(states, 'number.sem_heat_pump_boost_offset')
            : optNum(o, 'heat_pump_boost_offset', { min: 0, max: 10, step: 0.5, unit: '°C', default: 2 });
        const hp = hpSet ? clause([
            frag(t, 'next_hp_rated', { rated: optNum(o, 'heat_pump_rated_power', { min: 100, max: 30000, step: 50, unit: 'W', default: 2000 }) }),
            o && o.heat_pump_climate_entity
                ? frag(t, 'next_hp_climate', { climate: optEntity(o, 'heat_pump_climate_entity') })
                : (o && o.heat_pump_relay2_entity
                    ? frag(t, 'next_hp_contacts', { relay1: optEntity(o, 'heat_pump_relay1_entity'), relay2: optEntity(o, 'heat_pump_relay2_entity') })
                    : frag(t, 'next_hp_contact', { relay1: optEntity(o, 'heat_pump_relay1_entity') })),
            frag(t, 'next_hp_boost', { boost }),
            frag(t, 'next_hp_tariff', { rate: hpRateSet }),
        ]) : [];
        // (#1369) a tank with a thermometer band heats to its own Keep at +
        // Extra: the Solar target caps only a tank without one, so it is
        // not offered as "heats to" there
        const hwBand = states?.['sensor.sem_controllable_devices_count']?.attributes
            ?.devices?.hot_water?.comfort?.keep_c != null;
        const hw = hwSet ? clause([
            frag(t, 'next_hw_rated', { rated: optNum(o, 'hot_water_rated_power', { min: 100, max: 30000, step: 50, unit: 'W', default: 2500 }) }),
            ...(hwBand ? [] : [frag(t, 'next_hw_target', { target: numSlot(states, 'number.sem_hot_water_solar_target') })]),
            frag(t, 'next_hw_legionella', { temp: numSlot(states, 'number.sem_legionella_target_temp'),
                                           hours: numSlot(states, 'number.sem_legionella_interval_hours') }),
        ]) : [];
        const sentence = hpSet || hwSet ? join(hp, hw) : [t('next_heat_none')];
        const climateIn = hpSet && !!(o && o.heat_pump_climate_entity);
        const relay1In = hpSet && !climateIn;
        const relay2In = relay1In && !!(o && o.heat_pump_relay2_entity);
        const contactValues = (n) => (o && isValueContact(o[`heat_pump_relay${n}_entity`]) ? [
            [`config_hp_relay${n}_on`, optionSlot(o, `heat_pump_relay${n}_on_value`, o[`heat_pump_relay${n}_entity`], states, '100000000000')],
            [`config_hp_relay${n}_off`, optionSlot(o, `heat_pump_relay${n}_off_value`, o[`heat_pump_relay${n}_entity`], states, '000000000000')],
        ] : []);
        const m = more(t, [
            relay1In ? null : e('heat_pump_relay1_entity'),
            ...contactValues(1),
            relay2In ? null : e('heat_pump_relay2_entity'),
            ...contactValues(2),
            climateIn ? null : e('heat_pump_climate_entity'),
            e('heat_pump_power_sensor'),
            e('heat_pump_energy_sensor'),
            e('heat_pump_temperature_sensor'),
            ['next_more_max_setpoint', hpSet ? optNum(o, 'heat_pump_max_setpoint', { min: 30, max: 80, step: 1, unit: '°C', default: 55 }) : null],
            ['next_more_invert_contacts', hpSet ? optSwitch(o, 'heat_pump_invert_sg_ready', false) : null],
            // (#1323) step down in a shortfall: off unless picked, read each cycle
            ['config_hp_step_down', hpSet ? optSelect(o, 'heat_pump_step_down', HP_STEP_DOWN, 'off') : null],
            ['next_more_own_tariff', hpSet && !hpRateSet ? hpRate : null],
            hpSet ? e('heat_pump_tariff_entity') : null,
            hpSet ? e('heat_pump_tariff_meter') : null,
            ['next_more_vacation_signal', optEntity(o, 'vacation_mode_entity')],
            e('hot_water_entity'),
            e('hot_water_temperature_sensor'),
            e('hot_water_power_sensor'),
            e('hot_water_energy_sensor'),
        ].filter(Boolean));
        out.push({ key: 'heat', titleKey: 'next_g_heat', diagnoseSection: DIAGNOSE.heat, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    // 6 · What SEM reads (an empty override shows what SEM found on its own)
    {
        const ed = st(states, 'sensor.sem_diag_ed_config')?.attributes?.energy_dashboard || {};
        const src = (key, found, extra = {}) => optEntity(o, key, { ...ENTITY_FIELDS[key], fallback: found || '', ...extra });
        const solar = src('solar_production_sensor', ed.solar?.power);
        const grid = src('grid_power_sensor', ed.grid?.power);
        const battery = hasBattery(states) ? src('battery_power_sensor', ed.battery?.power) : null;
        // (#1321) it follows a comma in the sentence: "Grid Power (HA Convention), flipped"
        const gridSign = text(labels.gridSign ? String(labels.gridSign).replace(/^./, (c) => c.toLowerCase()) : '');
        const flipGrid = action('flip_grid_sign', 'next_flip_sign');
        const flipBatt = action('flip_battery_sign', 'next_flip_sign');
        const house = src('house_power_sensor', '', { emptyKey: 'next_computed' });
        const sentence = clause([
            frag(t, 'next_reads_solar', { solar }),
            frag(t, 'next_reads_grid_sign', { grid, sign: gridSign, flip: flipGrid }) || frag(t, 'next_reads_grid', { grid, flip: flipGrid }),
            frag(t, 'next_reads_battery', { battery, flip: flipBatt }),
            frag(t, 'next_reads_house', { house }),
        ]);
        const strings = pvStrings(states);
        const e = (k) => [ENTITY_FIELDS[k].labelKey, optEntity(o, k)];
        const m = more(t, [
            ['next_more_reset_signs', action('reset_sign_detection', 'next_run')],
            e('grid_import_power_entity'),
            e('grid_export_power_entity'),
            e('grid_co2_entity'),
            e('outdoor_temperature_entity'),
            ...strings.map((x) => [{ raw: `${t('next_more_strings')} ${x.slot.toUpperCase()}` }, pvNameSlot(o, x.slot, x.slot.toUpperCase())]),
            ['next_more_system_size', numSlot(states, 'number.sem_system_size_kwp')],
            ['next_more_forecast', optSelect(o, 'solar_forecast_source', FORECAST_SOURCES, 'auto')],
        ]);
        out.push({ key: 'reads', titleKey: 'next_g_reads', diagnoseSection: DIAGNOSE.reads, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    // 7 · Notifications and more
    {
        const services = ctx.notifyServices || [];
        const service = services.length
            ? optSelect(o, 'mobile_notification_service', [{ value: '', labelKey: 'config_notif_none' }, ...services], '')
            : (o && o.mobile_notification_service ? text(o.mobile_notification_service) : null);
        const sentence = join(
            // no service picked: no clause, never "sent to None"
            clause([o && o.mobile_notification_service ? frag(t, 'next_misc_notify_to', { service }) : null]),
            clause([frag(t, 'next_misc_interval', { interval: numSlot(states, 'number.sem_update_interval') })]),
            clause([frag(t, 'next_misc_morning', { on: switchSlot(states, 'switch.sem_ev_morning_window_enabled'),
                                                   hours: numSlot(states, 'number.sem_ev_morning_window_hours') })]),
            clause([frag(t, 'next_misc_night', { offset: numSlot(states, 'number.sem_night_start_offset_min'),
                                                 end: numSlot(states, 'number.sem_night_latest_end', { clock: true }) })
                || frag(t, 'next_misc_night_offset', { offset: numSlot(states, 'number.sem_night_start_offset_min') })]),
            clause([frag(t, 'next_misc_vacation', { v: switchSlot(states, 'switch.sem_vacation_mode') })]),
            clause([frag(t, 'next_misc_keep', { days: optNum(o, 'status_retention_days',
                { min: 0, max: 14, step: 1, unit: t('config_retention_unit_days'), default: 0, zeroKey: 'config_retention_off' }) })]),
        );
        const m = more(t, [
            ['next_more_simulation_tab', switchSlot(states, 'switch.sem_simulation_tab')],
            ['next_more_min_solar', numSlot(states, 'number.sem_minimum_solar_power')],
            ['next_more_regulation_offset', numSlot(states, 'number.sem_regulation_offset')],
            ['next_more_charger_notes', optSwitch(o, 'enable_charger_notifications', true)],
            ['next_more_mobile_notes', optSwitch(o, 'enable_mobile_notifications', false)],
            ['next_more_clean_up', action('purge_status_history', 'next_run')],
        ]);
        out.push({ key: 'misc', titleKey: 'next_g_misc', diagnoseSection: DIAGNOSE.misc, sentence, more: m.parts, count: m.count, rows: rowsFor(sentence, m.items, t) });
    }

    return out;
}

/** Every slot in a group list, sentence and more together. */
export function slotsOf(groupList) {
    const out = [];
    for (const g of groupList || []) {
        for (const p of [...(g.sentence || []), ...(g.more || [])]) {
            if (p && typeof p === 'object' && (p.id || p.option || p.action)) out.push(p);
        }
    }
    return out;
}

/**
 * pending = { [pendingKey]: { slot, value } }.
 * → { entityWrites: [{domain, service, data}], options: {...}, reload }.
 * A number written to an entity is clamped to the entity's own min / max.
 */
/** (#1371) A typed number, held inside the slot's own range: the input's
 *  min/max do not stop typing, and the engine stored whatever came. */
function inRange(slot, value) {
    let v = Number(value);
    if (!Number.isFinite(v)) return v;
    const mn = num(slot.min), mx = num(slot.max);
    if (mn !== null) v = Math.max(mn, v);
    if (mx !== null) v = Math.min(mx, v);
    return v;
}

export function applyPlan(pending, states) {
    const entityWrites = [];
    const options = {};
    const chargers = {};
    let pvNames = null;
    let reload = false;
    const listEdits = [];
    for (const item of Object.values(pending || {})) {
        const slot = item && item.slot;
        if (!slot) continue;
        const value = item.value;
        if (slot.id) {
            if (slot.kind === 'number') {
                const a = st(states, slot.id)?.attributes || {};
                let v = Number(value);
                const mn = num(a.min), mx = num(a.max);
                if (mn !== null) v = Math.max(mn, v);
                if (mx !== null) v = Math.min(mx, v);
                entityWrites.push({ domain: 'number', service: 'set_value', data: { entity_id: slot.id, value: v } });
            } else if (slot.kind === 'select') {
                entityWrites.push({ domain: 'select', service: 'select_option', data: { entity_id: slot.id, option: String(value) } });
            } else if (slot.kind === 'switch') {
                entityWrites.push({ domain: 'switch', service: value ? 'turn_on' : 'turn_off', data: { entity_id: slot.id } });
            } else if (slot.kind === 'text') {
                entityWrites.push({ domain: 'text', service: 'set_value', data: { entity_id: slot.id, value: String(value) } });
            }
        } else if (slot.option === 'pv_string_names' && slot.pv) {
            if (!pvNames) pvNames = { ...(slot.base || {}) };
            const v = String(value ?? '').trim();
            if (v) pvNames[slot.pv] = v; else delete pvNames[slot.pv];
            reload = true;
        } else if (slot.option && Number.isInteger(slot.listIdx)) {
            // One set_option call per slot: the backend takes one slot of a list at a time.
            listEdits.push({ [slot.option]: { slot: slot.listIdx, value: value ? String(value) : null,
                                              battery_slot_units: slot.units || null } });
            reload = true;
        } else if (slot.option === 'ev_chargers' && slot.charger) {
            if (!chargers[slot.charger]) chargers[slot.charger] = { id: slot.charger };
            chargers[slot.charger][slot.key] = slot.kind === 'number' ? inRange(slot, value) : value;
            reload = true;
        } else if (slot.peak) {
            Object.assign(options, peakWrites(value === 'limit', null));
        } else if (slot.option) {
            options[slot.option] = slot.kind === 'number' ? inRange(slot, value) : value;
            if (STRUCTURAL_KEYS.has(slot.option)) reload = true;
        }
    }
    // (#1346) a cleared grid-charge select takes its option with it
    if (options.battery_charge_select_entity === '') options.battery_charge_select_option = '';
    if (options.battery_hold_select_entity === '') options.battery_hold_select_option = '';   // (#1362)
    if (Object.keys(chargers).length) options.ev_chargers = Object.values(chargers);
    if (pvNames) options.pv_string_names = pvNames;
    return { entityWrites, options, listEdits, reload };
}
