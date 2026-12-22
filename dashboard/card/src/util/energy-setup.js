/**
 * (#1526) The Energy dashboard block of the Setup check: pure model (node-tested).
 *
 * The data is the answer of the energy_setup action with action "check": one
 * gap for each thing SEM knows that Home Assistant's Energy settings do not
 * hold. Every text is built here from a gap's kind and sensors with a
 * translated template; the backend's English reason is never shown.
 */

export const ENERGY_ACTION = 'energy_setup';

const ENTITY_ID = /^[a-z0-9_]+\.[a-z0-9_]+$/;
const KINDS = new Set(['solar', 'grid', 'battery', 'battery_soc', 'battery_capacity', 'power_sensor', 'device']);

/** Every sensor a written value names, in order, once. A name is no sensor. */
export function sensorsOf(value, out = []) {
    if (typeof value === 'string') {
        if (ENTITY_ID.test(value) && !out.includes(value)) out.push(value);
    } else if (Array.isArray(value)) {
        for (const v of value) sensorsOf(v, out);
    } else if (value && typeof value === 'object') {
        for (const [k, v] of Object.entries(value)) if (k !== 'name' && k !== 'type') sensorsOf(v, out);
    }
    return out;
}

/**
 * One gap as a row. `fmt` writes a number in the user's locale.
 * → { id, kind, status, canAdd, text, notes, write }: `text` and `write` are
 * { key, vars } or { text }; `notes` are the small lines ({ key } or { text });
 * `write` is the line the confirm dialog lists.
 */
export function gapRow(gap, fmt = (v) => String(v)) {
    const g = gap || {};
    const writes = g.writes && typeof g.writes === 'object' ? g.writes : {};
    const status = String(g.status || '');
    const kind = String(g.kind || '');
    const sensors = status === 'not_possible' && g.sensor ? [String(g.sensor)] : sensorsOf(writes);
    const list = sensors.join(', ');
    const notes = [];
    let text = { text: list };
    let write = null;
    if (kind === 'device') {
        const name = String(writes.name || '');
        text = { key: 'next_energy_row_device', vars: { name } };
        write = { text: name + ': ' + list };
        if (list) notes.push({ text: list });
    } else if (kind === 'battery_capacity') {
        text = { key: 'next_energy_row_battery_capacity', vars: { size: fmt(Number(writes.capacity)) } };
    } else if (kind === 'power_sensor') {
        text = { key: 'next_energy_row_power_sensor', vars: { entry: String(g.target?.value || ''), sensors: list } };
    } else if (KINDS.has(kind)) {
        text = { key: 'next_energy_row_' + kind, vars: { sensors: list } };
    }
    const extra = [];
    if (status === 'needs_counter') extra.push({ key: 'next_energy_makes_counter' });
    if (g.source === 'found') extra.push({ key: 'next_energy_found' });
    if (status === 'not_possible') extra.push({ key: 'next_energy_why_both_ways' });
    return {
        id: String(g.id || ''), kind, status,
        canAdd: (status === 'ready' || status === 'needs_counter') && !!g.id,
        text, notes: [...notes, ...extra],
        write: write || text, writeNotes: extra,
    };
}

/**
 * The block: its rows, the ones a press can add, and whether "Add all" shows.
 * A user who is no admin gets the rows and no button.
 */
export function energyModel(gaps, admin, fmt) {
    const rows = (Array.isArray(gaps) ? gaps : []).filter((g) => g && typeof g === 'object').map((g) => gapRow(g, fmt));
    const addable = admin ? rows.filter((r) => r.canAdd) : [];
    return { rows, addable, addAll: addable.length >= 2, needsAdmin: !admin && rows.some((r) => r.canAdd) };
}

/**
 * (#1535) The action is not there: an older backend. Home Assistant's own list
 * of SEM's actions lacks it, or the call was answered "not found". The block
 * is then not drawn at all.
 */
export function actionMissing(hass, domain, err = null) {
    const own = hass && hass.services ? hass.services[domain] : null;
    if (own && typeof own === 'object' && !(ENERGY_ACTION in own)) return true;
    return !!err && (err.code === 'not_found' || err.translation_key === 'service_not_found');
}

/**
 * The message of a refused call. Home Assistant sends the error's translation
 * key; its text in the user's language is read when Home Assistant has it,
 * the message it sent otherwise.
 */
export async function errorText(hass, err, fallback = '') {
    const key = err && err.translation_key, domain = err && err.translation_domain;
    if (key && domain && hass && typeof hass.localize === 'function') {
        try {
            if (typeof hass.loadBackendTranslation === 'function') await hass.loadBackendTranslation('exceptions', domain);
            const said = hass.localize('component.' + domain + '.exceptions.' + key + '.message', err.translation_placeholders || {});
            if (said) return String(said);
        } catch (e) { /* the message Home Assistant sent stands */ }
    }
    return (err && err.message) ? String(err.message) : String(fallback || err || '');
}
