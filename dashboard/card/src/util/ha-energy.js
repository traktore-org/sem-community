/**
 * (#1527) Energy numbers from Home Assistant's own data.
 *
 * Home Assistant measures, SEM decides. The counters in Home Assistant's
 * Energy settings and their long-term statistics are the source of every
 * counted number the screens show: kWh per source, the cost of the import,
 * the income of the export. What the screens show beside them (house use,
 * flows, the two shares, savings, CO2) is worked out here, per hour, with
 * the rules SEM's own books use. Each rule names the Python it was read from.
 *
 * Pure parts (tested in test/1527-ha-energy.test.js):
 *   sourcesOf(prefs, info)        the statistics the Energy settings name
 *   toKwh / priceFactor           units
 *   liveTail(now, last)           what a counter added since its last row
 *   splitHour(h)                  one hour's flows, SEM's priority order
 *   splitDay(hours)               a day's house use and flows, hour by hour
 *   hourTable(data, states, now)  every hour: counters, house, flows, money
 *   periodView(table, period, …)  buckets, series and totals of one period
 *   lifetimeOf(data, states)      kWh since the counters began
 *   co2Factor(states)             the kg per kWh SEM shows today
 *
 * Fetching, light enough for a phone (loadEnergy, and EnergyFeed for a card):
 *   first      the settings and the hours since the Monday seven days back or
 *              earlier; the screens draw from these
 *   then       the rest of this month, for the month's figures
 *   on demand  the rest of this year, only while a year figure is on screen:
 *              day rows for what a counter says alone, then hours in blocks
 *              of four weeks for what is worked out per hour
 * A closed day before that Monday is worked out once and kept in the browser
 * (util/energy-days.js). The last seven days are always read again.
 *
 * "Today" is live: an hour row is written when the hour ends, so the running
 * hour is the counter's state now less the state of its last row.
 */
import { bucketsFor, bucketIndex } from './next-history.js';
import { zonedDate, zonedDayStart, zonedYmd } from './time-zone.js';
import { MAX_AGE_MS, readDays, writeDays } from './energy-days.js';
import { ENERGY_TO_KWH, energyFactor } from './units.js';

export const HOUR = 3600e3;
const CACHE_MS = 5 * 60e3;
const LIFE_CACHE_MS = 60 * 60e3;
const DAY = 24 * HOUR;
/** Hours read before a block: the battery's store and a price that did not move are known from them. */
const LEAD_MS = 2 * DAY;
const BLOCK_WEEKS = 4;
/**
 * The most a counter can add in one hour, in kWh. 100 kWh an hour is 100 kW:
 * several times the biggest house connection (3 × 63 A is 43 kW) and any home
 * battery or roof. More is no reading: a counter that blinked to 0 and back
 * adds its whole reading, a hand correction whatever was typed. Such an hour
 * is left out: "not known", not 0. After an outage the first row holds the kWh
 * of all the hours since the row before, so the bound grows with them.
 */
export const HOUR_MAX_KWH = 100;
/** A counter that rounds may step back this much; that is 0, not a jump (utils/never_back.py `NEVER_BACK_MAX`). */
export const STEP_BACK_KWH = 0.1;

/** What a row says a counter added in `hours` hours: kWh, or null when no home can have that. */
export function plausibleKwh(change, hours = 1) {
    if (!Number.isFinite(change) || change > HOUR_MAX_KWH * hours || change < -STEP_BACK_KWH) return null;
    return Math.max(0, change);
}

/** SEM's own sensors the layer reads: what only SEM knows (docs/DASHBOARD_GUIDE.md, "Where the numbers come from"). */
export const SEM_PRICE = 'sensor.sem_tariff_current_import_rate';
export const SEM_EXPORT_PRICE = 'sensor.sem_tariff_current_export_rate';
export const SEM_CAR = 'sensor.sem_daily_ev_energy';
export const SEM_CO2 = 'sensor.sem_daily_co2_avoided';

/** coordinator/energy_calculator.py:713 `GRID_CO2_KG_PER_KWH`, :744 `CO2_KG_PER_TREE_PER_YEAR`. */
export const CO2_FALLBACK_KG = 0.128;
export const CO2_KG_PER_TREE = 22;

/** The ten flows, source_sink; the names of coordinator/flow_calculator.py:566-577 with the kind of the sink. */
export const FLOWS = ['solar_home', 'solar_ev', 'solar_battery', 'solar_grid', 'battery_home', 'battery_ev', 'battery_grid',
                      'grid_home', 'grid_ev', 'grid_battery'];
const KWH = ['solar', 'gridIn', 'gridOut', 'battIn', 'battOut', 'car'];
/** The two figures of the self-use rate, over the hours whose balance is known. */
const OK_KWH = ['solarOk', 'gridOutOk'];
/** `paidKwh`: what was bought in the hours whose cost counts (#1591), for the price paid per kWh. */
const SUMMED = [...KWH, ...OK_KWH, 'house', ...FLOWS, 'batteryBought', 'cost', 'income', 'saved', 'battSaved', 'wouldCost', 'paidKwh'];
/** A kept day: the sums in this order, then the hours' recorded prices added up, how many hours had one, how many hours were left out, how many had no price at all, and how many bought at an unknown cost. */
const PRICE_AT = SUMMED.length, PRICED_AT = PRICE_AT + 1, LEFT_AT = PRICE_AT + 2, UNPRICED_AT = PRICE_AT + 3, UNPAID_AT = PRICE_AT + 4;
export const DAY_SIZE = SUMMED.length + 5;

const num = (v) => (v === null || v === undefined || v === '' ? NaN : Number(v));
const str = (v) => (typeof v === 'string' && v ? v : '');
const uniq = (list) => [...new Set(list.filter(Boolean))];

// ── the Energy settings ──

/**
 * sourcesOf(prefs, info) → the statistic ids the Energy settings name.
 * `prefs` is the answer of energy/get_prefs, `info` of energy/info (its
 * `cost_sensors` map a counter to the cost sensor Home Assistant made).
 * Both grid shapes are read: one entry with both directions, and the older
 * `flow_from` / `flow_to` lists.
 */
export function sourcesOf(prefs, info) {
    const out = { solar: [], gridIn: [], gridOut: [], battIn: [], battOut: [],
                  battFromGrid: [], battFromSolar: [], battToGrid: [],
                  costIn: [], incomeOut: [], priceIn: { entity: '', number: null }, priceOut: { entity: '', number: null },
                  capacity: null, devices: [] };
    const made = (info && info.cost_sensors) || {};
    const price = (slot, entity, number) => {
        if (!slot.entity && str(entity)) slot.entity = entity;
        if (slot.number === null && Number.isFinite(num(number))) slot.number = num(number);
    };
    const imp = (g) => {
        const id = str(g.stat_energy_from);
        if (!id) return;
        out.gridIn.push(id);
        out.costIn.push(str(g.stat_cost) || str(made[id]));
        price(out.priceIn, g.entity_energy_price, g.number_energy_price);
    };
    const exp = (g, entity, number) => {
        const id = str(g.stat_energy_to);
        if (!id) return;
        out.gridOut.push(id);
        out.incomeOut.push(str(g.stat_compensation) || str(made[id]));
        price(out.priceOut, entity, number);
    };
    for (const s of (prefs && Array.isArray(prefs.energy_sources) ? prefs.energy_sources : [])) {
        if (!s || typeof s !== 'object') continue;
        if (s.type === 'solar' && str(s.stat_energy_from)) out.solar.push(s.stat_energy_from);
        if (s.type === 'grid') {
            imp(s);
            exp(s, s.entity_energy_price_export, s.number_energy_price_export);
            for (const f of (Array.isArray(s.flow_from) ? s.flow_from : [])) imp(f || {});
            for (const f of (Array.isArray(s.flow_to) ? s.flow_to : [])) exp(f || {}, (f || {}).entity_energy_price, (f || {}).number_energy_price);
        }
        if (s.type === 'battery') {
            // stat_energy_from is what the battery gave, stat_energy_to what it took
            if (str(s.stat_energy_from)) out.battOut.push(s.stat_energy_from);
            if (str(s.stat_energy_to)) out.battIn.push(s.stat_energy_to);
            if (str(s.stat_energy_from_grid)) out.battFromGrid.push(s.stat_energy_from_grid);
            if (str(s.stat_energy_from_solar)) out.battFromSolar.push(s.stat_energy_from_solar);
            if (str(s.stat_energy_to_grid)) out.battToGrid.push(s.stat_energy_to_grid);
            if (Number.isFinite(num(s.capacity)) && num(s.capacity) > 0) out.capacity = (out.capacity || 0) + num(s.capacity);
        }
    }
    for (const d of (prefs && Array.isArray(prefs.device_consumption) ? prefs.device_consumption : [])) {
        if (d && str(d.stat_consumption)) out.devices.push({ stat: d.stat_consumption, name: str(d.name), includedIn: str(d.included_in_stat) });
    }
    for (const k of ['solar', 'gridIn', 'gridOut', 'battIn', 'battOut', 'battFromGrid', 'battFromSolar', 'battToGrid']) out[k] = uniq(out[k]);
    // money from Home Assistant only when every counter of the direction has it
    out.costIn = out.gridIn.length && out.costIn.every(Boolean) ? uniq(out.costIn) : [];
    out.incomeOut = out.gridOut.length && out.incomeOut.every(Boolean) ? uniq(out.incomeOut) : [];
    return out;
}

/** Every statistic of a counter (kWh or money) the layer sums per hour; the devices only when asked for (no screen shows them yet). */
export function counterIds(src, car = [], devices = false) {
    if (!src) return uniq(car);
    return uniq([...src.solar, ...src.gridIn, ...src.gridOut, ...src.battIn, ...src.battOut, ...src.battFromGrid, ...src.battFromSolar,
                 ...src.battToGrid, ...src.costIn, ...src.incomeOut, ...(devices ? src.devices.map((d) => d.stat) : []), ...car]);
}

/** The statistics of the price per hour: the Energy settings' entity, SEM's own sensor behind it. */
export function priceIds(src) {
    return uniq([src && src.priceIn.entity, SEM_PRICE, src && src.priceOut.entity, SEM_EXPORT_PRICE]);
}

// ── units ──

// (#1584) one energy table for the cards, the backend's: util/units.js

/** A counter's state in kWh, by its unit; NaN when it is no number. kWh when no unit is given. */
export function toKwh(value, unit) {
    const v = num(value);
    if (!Number.isFinite(v)) return NaN;
    return v * energyFactor(unit);
}

/** What multiplies a price to make it per kWh: "EUR/MWh" → 0.001, "EUR/Wh" → 1000. */
export function priceFactor(unit) {
    const m = /\/\s*([a-z]+)\s*$/i.exec(String(unit || ''));
    const k = m ? m[1].toLowerCase() : '';
    const f = k && Object.prototype.hasOwnProperty.call(ENERGY_TO_KWH, k) ? ENERGY_TO_KWH[k] : undefined;
    return f ? 1 / f : 1;
}

/**
 * What a counter added since its last statistics row: its state now less the
 * row's last state. A fall below nine tenths is a reset (the rule Home
 * Assistant's recorder uses for a counter that only rises): what it reads
 * now is what it added since. A smaller fall is a correction and adds
 * nothing. No row or no state adds nothing.
 */
export function liveTail(now, last) {
    if (!Number.isFinite(now) || !Number.isFinite(last)) return 0;
    if (now >= last) return now - last;
    return now < last * 0.9 ? Math.max(0, now) : 0;
}

/** Rows with what each may count: { t, s, v } where v is kWh, null for a jump, undefined without a change. `step`: the length of a row. */
export function plausibleRows(list, fromMs, step = HOUR) {
    let prev = Number.isFinite(fromMs) ? fromMs - step : NaN;
    return (list || []).map((r) => {
        const since = Number.isFinite(prev) ? Math.max(step, r.t - prev) : step;
        prev = r.t;
        return { t: r.t, s: r.s, v: Number.isFinite(r.c) ? plausibleKwh(r.c, since / HOUR) : undefined };
    });
}

// ── one hour ──

/**
 * splitHour(h) → the hour's ten flows in kWh.
 *
 * SEM's priority order, coordinator/flow_calculator.py:536-584
 * (`calculate_power_flows`): the sun serves the house, the car, the battery,
 * then the grid; the battery serves the house, the car, then the grid; the
 * grid serves the house, the car, then the battery. Each pair takes the
 * smaller of what the source has left and what the sink still needs.
 *
 * `h` = { solar, battOut, gridIn } as sources and { house, car, battIn,
 * gridOut } as sinks. Where the Energy settings hold the battery's
 * per-direction counters (`fromGrid`, `fromSolar`, `toGrid`, in kWh, left
 * out when there is none) those flows are the measured ones and the order
 * splits only the rest.
 */
export function splitHour(h) {
    return share({ solar: Math.max(0, h.solar || 0), battery: Math.max(0, h.battOut || 0), grid: Math.max(0, h.gridIn || 0) },
        { home: Math.max(0, h.house || 0), ev: Math.max(0, h.car || 0), battery: Math.max(0, h.battIn || 0), grid: Math.max(0, h.gridOut || 0) }, h);
}

const SOURCES = ['solar', 'battery', 'grid'], SINKS = ['home', 'ev', 'battery', 'grid'];
/** The split itself. `left` and `need` are used up: what stays in them found no partner. */
function share(left, need, h) {
    const f = {};
    for (const k of FLOWS) f[k] = 0;
    const take = (src, sink, cap = Infinity) => {
        if (src === sink) return;
        const v = Math.min(left[src], need[sink], cap);
        if (!(v > 0)) return;
        f[src + '_' + sink] += v;
        left[src] -= v;
        need[sink] -= v;
    };
    // measured first: the battery's own counters
    const measured = new Set();
    for (const [key, src, sink] of [['fromGrid', 'grid', 'battery'], ['fromSolar', 'solar', 'battery'], ['toGrid', 'battery', 'grid']]) {
        if (!Number.isFinite(h[key])) continue;
        take(src, sink, Math.max(0, h[key]));
        measured.add(src + '_' + sink);
    }
    // flow_calculator.py:553-564, the allowed pairs in their order
    for (const src of SOURCES) for (const sink of SINKS) take(src, sink);
    // An hour can hold both grid import and export, or battery charge and discharge. The grid cannot feed the
    // grid nor the battery itself: another source served that sink then, and this one took its place.
    for (const same of ['grid', 'battery']) for (const src of SOURCES) for (const sink of SINKS) {
        if (src === same || sink === same) continue;
        const [was, now, gives] = [src + '_' + sink, same + '_' + sink, src + '_' + same];
        if (!(was in f) || !(now in f) || !(gives in f) || [was, now, gives].some((k) => measured.has(k))) continue;
        const v = Math.min(left[same], need[same], f[was]);
        if (!(v > 0)) continue;
        f[was] -= v; f[now] += v; f[gives] += v;
        left[same] -= v; need[same] -= v;
    }
    return f;
}

/** solar + import + discharge − car − export − charge: what is left for the house, below 0 when counters disagree. */
export function balanceKwh(h) {
    return (h.solar || 0) + (h.gridIn || 0) + (h.battOut || 0) - (h.car || 0) - (h.gridOut || 0) - (h.battIn || 0);
}

/**
 * The house and the flows of one day's hours (those whose balance is known).
 *
 * House use without the car is the balance, never below 0: coordinator/types.py:367-368
 * (`calculate_derived`). SEM reads all powers at one moment. Counters report
 * minutes apart: a kWh the panels made at 11:58 may be in the export's 11
 * o'clock and in the sun's 12 o'clock. Cutting each hour at 0 lost the first
 * and kept the second as house use, up to 5 kWh a day in summer. So the cut
 * belongs to the day: what an hour is short goes off the next hours, and what
 * is still open at the end of the day off the hours before. The day's house is
 * then the day's balance, and no hour is below 0.
 *
 * The flows follow in the same way: a source or a sink without a partner in
 * its hour meets it in the next. Each source and each sink adds up over the day.
 */
export function splitDay(hours) {
    let open = 0;
    for (const h of hours) {
        const v = balanceKwh(h) + open;
        h.house = Math.max(0, v);
        open = Math.min(0, v);
    }
    for (let i = hours.length - 1; i >= 0 && open < 0; i--) {
        const v = Math.min(hours[i].house, -open);
        hours[i].house -= v;
        open += v;
    }
    const left = { solar: 0, battery: 0, grid: 0 }, need = { home: 0, ev: 0, battery: 0, grid: 0 };
    for (const h of hours) {
        left.solar += Math.max(0, h.solar || 0); left.battery += Math.max(0, h.battOut || 0); left.grid += Math.max(0, h.gridIn || 0);
        need.home += h.house; need.ev += Math.max(0, h.car || 0); need.battery += Math.max(0, h.battIn || 0); need.grid += Math.max(0, h.gridOut || 0);
        Object.assign(h, share(left, need, h));
    }
}

// ── the car ──

/**
 * The car's hours from its counter's own reading (`s`), not from the
 * statistic's change. SEM's car counter starts again at the Charge-by time.
 * Until SEM told Home Assistant so (sensor.py `last_reset`, #1176) the
 * recorder took midnight for the start: it added the night's kWh a second time
 * at 00:00 and took them off again in the morning. Counting only the additions
 * gave the car up to twice its kWh, and a correction of the statistic counted
 * as charging. The reading knows neither: an hour is what it rose by, and after
 * a fall what it reads since. A small fall is a correction and adds nothing. A
 * reading that went to 0 and came back in the next hour (a restart) is the same
 * charge, not a new one.
 */
export function carRows(list) {
    let prev = null, before = null;
    return (list || []).map((r) => {
        if (!Number.isFinite(r.s)) return r;
        let c;
        if (prev === null) c = r.c;
        else if (r.s >= prev) {
            c = r.s - prev;
            if (before !== null && r.s >= before - STEP_BACK_KWH) c = Math.max(0, r.s - before);
            before = null;
        } else if (r.s >= prev * 0.9) return { ...r, c: 0 };
        else { c = r.s; before = r.c < 0 && r.s < STEP_BACK_KWH ? prev : null; }
        prev = r.s;
        return { ...r, c };
    });
}

// ── every hour ──

const stateKwh = (states, id) => { const s = states && states[id]; return s ? toKwh(s.state, s.attributes && s.attributes.unit_of_measurement) : NaN; };
const stateNum = (states, id) => { const s = states && states[id]; return s ? num(s.state) : NaN; };

/** Which of the house's sources the Energy settings lack. `expect` = { solar, battery } says what the home has. */
export function missingOf(src, expect = {}) {
    const out = [];
    if (!src || !src.gridIn.length) out.push('grid');
    if (expect.solar && !(src && src.solar.length)) out.push('solar');
    if (expect.battery && !(src && (src.battIn.length || src.battFromGrid.length || src.battFromSolar.length) && src.battOut.length)) out.push('battery');
    return out;
}

/** What a bought kWh cost, or null: too little bought to tell, or no cost booked. A cost of 0 is a price of 0. */
export function paidPrice(cost, kwh) {
    return Number.isFinite(cost) && kwh > 0.05 ? cost / kwh : null;
}

/**
 * (#1591) Money that its kWh cannot have cost is no reading either. Home
 * Assistant's cost sensor adds each step of the counter at the price of that
 * moment. A counter that dips and comes back inside one hour leaves the dip
 * times the change of price, and a cost counter that starts again from 0
 * without saying so books its whole sum as a minus. Its kWh look normal, so
 * HOUR_MAX_KWH cannot see it: one July read −1,806 PLN on about 190 kWh.
 * Prices differ by currency, so the bound is the statistic's own usual price:
 * an hour may cost up to MONEY_MAX_TIMES that price for each kWh it moved, and
 * at least for one kWh. A price spike stays far below that.
 */
export const MONEY_MAX_TIMES = 100;
/** The usual price is taken only from rows that moved at least this many kWh, */
const USUAL_MIN_KWH = 0.1;
/** and only from this many rows or more. With fewer, no money is judged. */
const USUAL_MIN_ROWS = 3;

/** Whether `money` can be what `kwh` cost at up to MONEY_MAX_TIMES the usual price, counting at least one kWh. True without a usual price. */
export function moneyFits(money, kwh, usual) {
    if (!Number.isFinite(money) || !(usual > 0)) return true;
    return Math.abs(money) <= Math.max(Number.isFinite(kwh) ? kwh : 0, 1) * MONEY_MAX_TIMES * usual;
}

/** A row priced more than this many times the middle row's price per kWh does not count toward the first usual price. */
const USUAL_FENCE = 1000;

/**
 * The usual price per kWh of a money statistic, from its rows (`[money, kWh]`
 * pairs) that moved money and at least 0.1 kWh: what their money comes to per
 * kWh. It starts without the rows priced over USUAL_FENCE times the middle
 * row's price per kWh, so broken steps do not lift the price they are judged
 * by, however many. Then every row that fits at that price counts, and the
 * price is worked out again until the rows that count stay the same: the dear
 * hours of a spot tariff lift it. A row that moved no money says nothing about
 * the price (a cost sensor that books once a day has many). null with fewer
 * than three rows.
 */
export function usualPrice(pairs) {
    const rows = [];
    for (const [money, kwh] of pairs || []) if (Number.isFinite(money) && money !== 0 && Number.isFinite(kwh) && kwh >= USUAL_MIN_KWH) rows.push([money, kwh]);
    if (rows.length < USUAL_MIN_ROWS) return null;
    const per = (list) => { let money = 0, kwh = 0; for (const [m, k] of list) { money += Math.abs(m); kwh += k; } return money / kwh; };
    const prices = rows.map(([m, k]) => Math.abs(m) / k).sort((a, b) => a - b);
    const middle = prices[prices.length >> 1];
    let fit = rows.filter(([m, k]) => Math.abs(m) / k <= USUAL_FENCE * middle);
    let usual = per(fit);
    for (let i = 0; i < 20; i++) {
        const next = rows.filter(([m, k]) => moneyFits(m, k, usual));
        if (next.length < USUAL_MIN_ROWS) return usual;
        usual = per(next);
        if (next.length === fit.length) return usual;
        fit = next;
    }
    return usual;
}

/**
 * Whether a day row's money can be believed without reading its hours: it is
 * within one hour's bound of what its kWh cost at the usual price. A step the
 * hour rule leaves out is more than that bound, so it cannot hide in the day.
 * True without a usual price.
 */
export function dayMoneyFits(money, kwh, usual) {
    if (!Number.isFinite(money) || !(usual > 0)) return true;
    return Math.abs(money - (Number.isFinite(kwh) ? kwh : 0) * usual) <= MONEY_MAX_TIMES * usual;
}

/** The price of a day ('YYYY-MM-DD'), else of the nearest day of its month, the earlier one first; null without one. */
export function nearestPrice(prices, ymd) {
    const day = Number(ymd.slice(8)), name = (d) => ymd.slice(0, 8) + String(d).padStart(2, '0');
    for (let k = 0; k < 31; k++) for (const d of [day - k, day + k]) if (prices.has(name(d))) return prices.get(name(d));
    return null;
}

/**
 * hourTable(data, states, nowMs, expect) → { t0, hours, src, missing, hasCost, hasIncome, hasPrice }
 *
 * `data` is what loadEnergy gave: { sources, car, rows: { id: [{ t, c, s }] },
 * prices: { id: [{ t, m }] } }. `states` is hass.states, for the running hour.
 * One object per hour from the first row to now: the counters' kWh, the house,
 * the flows, the money. The running hour is the live part of every counter.
 */
export function hourTable(data, states, nowMs, expect = {}) {
    const src = data.sources;
    const rows = data.rows || {};
    const nowHour = Math.floor(nowMs / HOUR) * HOUR;
    let t0 = nowHour;
    for (const id of Object.keys(rows)) if (rows[id].length && rows[id][0].t < t0) t0 = rows[id][0].t;
    t0 = Math.max(Math.floor((data.startMs || t0) / HOUR) * HOUR, Math.floor(t0 / HOUR) * HOUR);
    const n = Math.max(1, Math.round((nowHour - t0) / HOUR) + 1);
    const hours = new Array(n);
    for (let i = 0; i < n; i++) hours[i] = { t: t0 + i * HOUR };
    const car = data.car || [];
    const kinds = { solar: src.solar, gridIn: src.gridIn, gridOut: src.gridOut, battIn: src.battIn, battOut: src.battOut, car,
                    fromGrid: src.battFromGrid, fromSolar: src.battFromSolar, toGrid: src.battToGrid,
                    costHa: src.costIn, incomeHa: src.incomeOut };
    const money = new Set(['costHa', 'incomeHa']);
    const add = (kind, ids) => {
        for (const id of ids) {
            const list = plausibleRows(kind === 'car' ? carRows(rows[id]) : rows[id], data.startMs);
            let last = null;
            for (const [k, r] of list.entries()) {
                const i = Math.round((r.t - t0) / HOUR);
                if (Number.isFinite(r.s)) last = r;
                if (i < 0 || i >= n || r.v === undefined) continue;
                // money may fall (a negative price); a counter that jumps or falls says nothing about its hour
                const v = money.has(kind) ? rows[id][k].c : r.v;
                if (v === null) { (hours[i].out = hours[i].out || new Set()).add(kind); continue; }
                hours[i][kind] = (hours[i][kind] || 0) + v;
            }
            // the running hour: the state now less the last row's
            if (!last || data.closed) continue;
            let tail;
            if (money.has(kind)) {
                const live = stateNum(states, id);
                tail = Number.isFinite(live) ? live - last.s : 0;
                // a money counter that starts again reads what it added since
                if (tail < 0 && live >= 0 && live < last.s * 0.5) tail = live;
            } else {
                tail = plausibleKwh(liveTail(stateKwh(states, id), last.s), Math.max(1, (nowMs - last.t) / HOUR));
                if (tail === null) { (hours[n - 1].out = hours[n - 1].out || new Set()).add(kind); continue; }
            }
            if (tail) hours[n - 1][kind] = (hours[n - 1][kind] || 0) + tail;
        }
    };
    for (const [kind, ids] of Object.entries(kinds)) add(kind, ids);
    // (#1591) money its hour's kWh cannot have cost is left out of the hour, as a jump of a counter is
    const judge = (money, kwh, mark) => {
        const ok = (h) => !(h.out && h.out.has(kwh));
        const usual = usualPrice(hours.filter(ok).map((h) => [h[money], h[kwh] || 0]));
        for (const h of hours) if (ok(h) && !moneyFits(h[money], h[kwh] || 0, usual)) (h.jump = h.jump || new Set()).add(mark);
    };
    if (src.costIn.length) judge('costHa', 'gridIn', 'cost');
    if (src.incomeOut.length) judge('incomeHa', 'gridOut', 'income');
    const devices = {};
    for (const d of src.devices) {
        if (!rows[d.stat]) continue;   // not asked for: no number, not 0
        devices[d.stat] = new Array(n).fill(0);
        const list = plausibleRows(rows[d.stat], data.startMs);
        let last = null;
        for (const r of list) {
            const i = Math.round((r.t - t0) / HOUR);
            if (Number.isFinite(r.s)) last = r;
            if (i >= 0 && i < n) devices[d.stat][i] += r.v || 0;
        }
        devices[d.stat][n - 1] += last ? liveTail(stateKwh(states, d.stat), last.s) : 0;
    }
    // the price of each hour: the Energy settings' entity, SEM's own sensor, the fixed number; a gap keeps
    // the price before it for up to two days, so an hour's price does not depend on how much was read
    const priceOf = (slot, semId) => {
        const out = new Array(n).fill(null);
        for (const id of [slot.entity, semId]) {
            if (!id) continue;
            const list = (data.prices || {})[id] || [];
            const f = priceFactor(states?.[id]?.attributes?.unit_of_measurement);
            const own = new Array(n).fill(null);
            let any = false;
            for (const r of list) {
                const i = Math.round((r.t - t0) / HOUR);
                if (i >= 0 && i < n && Number.isFinite(r.m)) { own[i] = r.m * f; any = true; }
            }
            const live = data.closed ? NaN : stateNum(states, id);
            if (Number.isFinite(live) && own[n - 1] === null && (any || id === semId)) own[n - 1] = live * f;
            let prev = null, age = 0;
            for (let i = 0; i < n; i++) {
                if (own[i] !== null) { prev = own[i]; age = 0; } else if (++age > LEAD_MS / HOUR) prev = null;
                if (out[i] === null) out[i] = prev;
            }
        }
        return out;
    };
    const recorded = priceOf(src.priceIn, SEM_PRICE);
    const pOut = priceOf(src.priceOut, SEM_EXPORT_PRICE).map((v) => (v === null ? src.priceOut.number : v));
    // An hour without a recorded price (they begin when the price sensor did) takes the price Home Assistant
    // booked: the hour's cost per bought kWh, else that of its day or of the nearest day of the month
    // (`data.dayPrices`, dayPrices), else the fixed price of the Energy settings.
    let wantsDays = false;
    const pIn = recorded.map((v, i) => {
        if (v !== null) return v;
        const h = hours[i];
        const own = (h.out && h.out.has('gridIn')) || (h.jump && h.jump.has('cost')) ? null : paidPrice(h.costHa, h.gridIn);
        if (own !== null) return own;
        wantsDays = wantsDays || src.costIn.length > 0;
        const day = data.dayPrices ? nearestPrice(data.dayPrices, zonedYmd(h.t + HOUR / 2, data.tz)) : null;
        return day === null ? src.priceIn.number : day;
    });
    const missing = missingOf(src, expect);
    const hasBattIn = src.battIn.length > 0, hasBattOut = src.battOut.length > 0;
    const hasCost = src.costIn.length > 0, hasIncome = src.incomeOut.length > 0;
    // the battery's stored energy by where it came from: bought, or its own
    // (coordinator/battery_provenance.py; energy SEM never saw arrive counts as its own)
    let pool = { own: 0, bought: 0 };
    // one hour through the pool, in its proportion: what it stored, then what it gave; → the bought share of that
    const through = (p, h) => {
        p.own += h.solar_battery;
        p.bought += h.grid_battery;
        const gave = h.battery_home + h.battery_ev + h.battery_grid;
        const held = p.own + p.bought;
        const share = held > 0 ? p.bought / held : 0;
        if (held > 0) { const keep = Math.max(0, 1 - gave / held); p.own *= keep; p.bought *= keep; }
        if (src.capacity && p.own + p.bought > src.capacity) { const k = src.capacity / (p.own + p.bought); p.own *= k; p.bought *= k; }
        return share;
    };
    // every Monday the pool is what the two days before it left: the figures are then the same
    // however much of the past was read
    const mondays = new Set();
    if (data.tz !== undefined) {
        const d = zonedDate(t0, data.tz);
        for (let k = (8 - (d.dow || 7)) % 7; ; k += 7) {
            const at = Math.ceil((zonedDayStart(d.y, d.m, d.d + k, data.tz) - HOUR / 2 - t0) / HOUR);
            if (at >= n) break;
            if (at > 0) mondays.add(at);
        }
    }
    let hasPrice = false, hasPriceOut = false;
    for (let i = 0; i < n; i++) {
        const h = hours[i];
        for (const k of KWH) h[k] = h[k] || 0;
        // a per-direction counter with no row in the hour measured nothing, which is 0
        if (src.battFromGrid.length) h.fromGrid = h.fromGrid || 0;
        if (src.battFromSolar.length) h.fromSolar = h.fromSolar || 0;
        if (src.battToGrid.length) h.toGrid = h.toGrid || 0;
        // a battery with only per-direction counters: the two parts are the whole
        if (!hasBattIn && (Number.isFinite(h.fromGrid) || Number.isFinite(h.fromSolar))) h.battIn = (h.fromGrid || 0) + (h.fromSolar || 0);
        if (!hasBattOut && Number.isFinite(h.toGrid)) h.battOut = Math.max(h.battOut, h.toGrid);
        if (h.out) {
            // nothing moves through the battery's store in an hour that says nothing
            h.house = 0;
            for (const k of FLOWS) h[k] = 0;
        }
    }
    // the house and the flows, day by day
    const dayEnds = daysBetween(t0 - DAY, nowMs + 1, data.tz).map((d) => Math.ceil((d.end - HOUR / 2 - t0) / HOUR));
    for (let k = 0, from = 0; from < n; k++) {
        const to = k < dayEnds.length ? Math.min(n, dayEnds[k]) : n;
        if (to > from) { splitDay(hours.slice(from, to).filter((h) => !h.out)); from = to; }
    }
    for (let i = 0; i < n; i++) {
        const h = hours[i];
        if (mondays.has(i)) {
            pool = { own: 0, bought: 0 };
            for (let k = Math.max(0, i - LEAD_MS / HOUR); k < i; k++) through(pool, hours[k]);
        }
        const share = through(pool, h);
        h.batteryBought = (h.battery_home + h.battery_ev) * share;
        h.solarOk = h.solar;
        h.gridOutOk = h.gridOut;
        const p = pIn[i], q = pOut[i];
        h.price = recorded[i] === null ? src.priceIn.number : recorded[i]; h.priceOut = q;
        if (p !== null) hasPrice = true;
        if (q !== null) hasPriceOut = true;
        // bought and earned: Home Assistant's own cost statistics, the hour's kWh at the hour's price without them
        // an hour before the cost statistic began has no cost, not 0
        h.cost = hasCost ? (h.costHa ?? null) : (p === null ? null : h.gridIn * p);
        h.income = hasIncome ? (h.incomeHa || 0) : (q === null ? null : h.gridOut * q);
        // (#1591) money no kWh explains says nothing about its hour
        if (h.jump && h.jump.has('cost')) h.cost = null;
        if (h.jump && h.jump.has('income')) h.income = null;
        // saved by the sun: energy_calculator.py:1786-1806 (solar→home + solar→car, at the import price);
        // saved by the battery: what it gave the house and the car at the hour's price, less what its
        // grid charge cost when it was bought (battery_provenance.py:105-122, `discharge_savings`)
        h.saved = p === null ? null : (h.solar_home + h.solar_ev) * p;
        h.battSaved = p === null ? null : (h.battery_home + h.battery_ev - h.grid_battery) * p;
        h.wouldCost = p === null ? null : (h.house + h.car) * p;
        h.unpriced = p === null && !h.out && h.house + h.car > 0;
        h.unpaid = h.cost === null && !h.out && !(h.jump && h.jump.has('cost')) && h.gridIn > 0.005;
        if (h.out) {
            // the counter that jumped has no number for this hour, nor has anything worked out from the balance
            for (const k of [...OK_KWH, 'house', ...FLOWS, 'batteryBought', 'saved', 'battSaved', 'wouldCost']) h[k] = null;
            for (const k of KWH) if (h.out.has(k)) h[k] = null;
            if (!hasBattIn && (h.out.has('fromGrid') || h.out.has('fromSolar'))) h.battIn = null;
            // Home Assistant's money of that hour counted the jump too
            if (h.out.has('gridIn')) h.cost = null;
            if (h.out.has('gridOut')) h.income = null;
        }
        h.paidKwh = h.gridIn === null || (h.jump && h.jump.has('cost')) ? null : h.gridIn;
    }
    return { t0, hours, src, missing, devices, hasCost, hasIncome, hasPrice, hasPriceOut, hasCar: car.length > 0, solidMs: data.solidMs, wantsDays };
}

// ── days ──

const _dayLists = new Map();
/** The home's days that start in [fromMs, toMs): [{ ymd, start, end }]. */
export function daysBetween(fromMs, toMs, tz) {
    const id = [fromMs, toMs, tz].join('|');
    let list = _dayLists.get(id);
    if (!list) {
        list = [];
        const { y, m, d } = zonedDate(fromMs, tz);
        for (let k = 0, start = zonedDayStart(y, m, d, tz); start < toMs; k++) {
            const end = zonedDayStart(y, m, d + k + 1, tz);
            if (start >= fromMs) list.push({ ymd: zonedYmd(start + HOUR, tz), start, end });
            start = end;
        }
        if (_dayLists.size > 20) _dayLists.clear();
        _dayLists.set(id, list);
    }
    return list;
}

/** One day of an hour table as the short list that is kept; null when no hour of it was read. */
export function dayRecord(table, start, end) {
    const out = new Array(DAY_SIZE).fill(null);
    let seen = false, price = 0, hours = 0, left = 0, bare = 0, unpaid = 0;
    for (let i = Math.max(0, Math.ceil((start - HOUR / 2 - table.t0) / HOUR)); i < table.hours.length; i++) {
        const h = table.hours[i];
        if (h.t + HOUR / 2 >= end) break;
        seen = true;
        SUMMED.forEach((k, n) => { if (h[k] !== null && h[k] !== undefined) out[n] = (out[n] || 0) + h[k]; });
        if (h.price !== null && h.price !== undefined) { price += h.price; hours += 1; }
        if (h.out || h.jump) left += 1;
        if (h.unpriced) bare += 1;
        if (h.unpaid) unpaid += 1;
    }
    out[LEFT_AT] = left;
    out[UNPRICED_AT] = bare;
    out[UNPAID_AT] = unpaid;
    out[PRICE_AT] = price;
    out[PRICED_AT] = hours;
    return seen ? out : null;
}

const round1 = (v) => Math.round(v * 10) / 10;
const clampPct = (v) => Math.max(0, Math.min(100, v));

/**
 * The two shares of a set of totals, as SEM's `calculate_performance` works
 * them out (coordinator/energy_calculator.py:5385-5456), one decimal, 0–100:
 *
 *   self-use   = (solar − the sun's part of the export) / solar
 *                (utils/helpers.py:141 `solar_export`: the export less what the battery sold)
 *   own supply = own / (own + bought): own = sun→house + sun→car + the
 *                battery's supply that was not bought; bought = grid→house +
 *                grid→car + the battery's supply that was bought
 */
export function sharesOf(t) {
    const solar = t.solarOk ?? t.solar ?? 0;
    const solarOut = Math.max(0, (t.gridOutOk ?? t.gridOut ?? 0) - Math.max(0, t.battery_grid || 0));
    const selfUse = solar > 0 ? clampPct(round1((solar - solarOut) / solar * 100)) : 0;
    const batt = (t.battery_home || 0) + (t.battery_ev || 0);
    const bought = Math.min(batt, Math.max(0, t.batteryBought || 0));
    const own = (t.solar_home || 0) + (t.solar_ev || 0) + (batt - bought);
    const grid = (t.grid_home || 0) + (t.grid_ev || 0) + bought;
    const ownSupply = own + grid > 0 ? clampPct(round1(own / (own + grid) * 100)) : 0;
    return { selfUse, ownSupply, solarUsed: Math.max(0, solar - solarOut) };
}

/**
 * periodView(table, period, nowMs, o) → { buckets, series, total, shares, missing, … }
 *
 * `period`: 'day' | 'yesterday' | 'week' | 'month' | 'year' (the buckets of
 * util/next-history.js `bucketsFor`), or { start, end } in ms for any span.
 * `series[name]` holds one number per bucket (null where no hour was written),
 * `total[name]` their sum. A number whose source the Energy settings lack is
 * null: kWh of that source, and everything worked out from the balance.
 * o = { tz, lang, co2, days, empty, months } — `co2` the kg per kWh (co2Factor),
 * `days` the kept days (Map ymd → list) for what lies before the table's own
 * days, `empty` the days Home Assistant has nothing of, `months` what
 * the counters alone say per month (loadMonths). While a day of the period is not read yet the view
 * is `pending`: only what those rows say is a number then. `leftOut` names the
 * days ('YYYY-MM-DD') of the period with an hour that was left out. `savedFrom` is
 * the day the savings count from when the period's first days have no price,
 * `costFrom` the same for what was bought.
 */
export function periodView(table, period, nowMs, o = {}) {
    const b = typeof period === 'string'
        ? bucketsFor(period, new Date(nowMs), { tz: o.tz, lang: o.lang })
        : { period: 'span', start: new Date(period.start), end: new Date(Math.min(period.end, nowMs)), spanEnd: new Date(period.end),
            starts: [period.start], labels: [''], highlightIndex: -1, n: 1 };
    const endMs = b.spanEnd.getTime(), startMs = b.starts[0];
    const series = {};
    for (const k of SUMMED) series[k] = new Array(b.n).fill(null);
    const dev = {};
    for (const id of Object.keys(table.devices)) dev[id] = 0;
    let priceSum = 0, priceHours = 0;
    let pending = false, keptPrice = false;
    const leftOut = [];
    // from which day a sum counts: its first day with a number, when a day before it lacks one
    const since = () => {
        let lacks = '', has = '';
        return { day(ymd, lacking, v) { if (v !== null && v !== undefined) has = has || ymd; else if (lacking) lacks = lacks || ymd; },
                 get from() { return lacks && has > lacks ? has : ''; }, get open() { return !has; } };
    };
    const savedSince = since(), costSince = since();
    const unread = new Set();   // buckets with a day that is not read yet
    const solid = Number.isFinite(table.solidMs) ? table.solidMs : -Infinity;
    if (startMs < solid) {
        for (const d of daysBetween(startMs, Math.min(solid, endMs), o.tz)) {
            const day = o.days && o.days.get(d.ymd);
            const idx = bucketIndex(d.start, b.starts, endMs);
            if (!day) { if (!(o.empty && o.empty.has(d.ymd))) { pending = true; unread.add(idx); } continue; }
            SUMMED.forEach((k, n) => { if (day[n] !== null) series[k][idx] = (series[k][idx] || 0) + day[n]; });
            priceSum += day[PRICE_AT];
            priceHours += day[PRICED_AT];
            const saved = day[SUMMED.indexOf('saved')];
            if (saved !== null) keptPrice = true;
            savedSince.day(d.ymd, day[UNPRICED_AT] > 0, saved);
            costSince.day(d.ymd, day[UNPAID_AT] > 0, day[SUMMED.indexOf('cost')]);
            if (day[LEFT_AT] > 0) leftOut.push(d.ymd);
        }
    }
    const i0 = Math.max(0, Math.ceil((Math.max(startMs, solid) - HOUR / 2 - table.t0) / HOUR));
    for (let i = i0; i < table.hours.length; i++) {
        const h = table.hours[i];
        // an hour counts where its middle is (a :30 zone's day starts inside an hour)
        const mid = h.t + HOUR / 2;
        if (mid >= endMs) break;
        const idx = bucketIndex(Math.max(mid, startMs), b.starts, endMs);
        if (idx < 0) continue;
        for (const k of SUMMED) {
            const v = h[k];
            if (v === null || v === undefined) continue;
            series[k][idx] = (series[k][idx] || 0) + v;
        }
        for (const id of Object.keys(dev)) dev[id] += table.devices[id][i];
        if (h.price !== null && h.price !== undefined) { priceSum += h.price; priceHours += 1; }
        if (savedSince.open || costSince.open) {
            const ymd = zonedYmd(mid, o.tz);
            savedSince.day(ymd, h.unpriced, h.saved);
            costSince.day(ymd, h.unpaid, h.cost);
        }
        if (h.out || h.jump) { const ymd = zonedYmd(mid, o.tz); if (!leftOut.includes(ymd)) leftOut.push(ymd); }
    }
    // the year before its days are read: a month that is not read yet takes what its day rows say of a counter alone
    const known = new Set();
    if (pending && period === 'year' && o.months) {
        for (const k of [...KWH, 'cost', 'income']) {
            const rows = o.months.rows[k];
            if (!rows || [...unread].some((m) => rows[m] === undefined)) continue;
            for (const m of unread) series[k][m] = rows[m];
            known.add(k);
        }
        if (known.size) for (const ymd of o.months.leftOut || []) if (unread.has(Number(ymd.slice(5, 7)) - 1) && !leftOut.includes(ymd)) leftOut.push(ymd);
        leftOut.sort();
    }
    const total = {};
    for (const k of SUMMED) {
        const s = series[k];
        total[k] = s.some((v) => v !== null) ? s.reduce((a, v) => a + (v || 0), 0) : (leftOut.length ? null : 0);
    }
    const src = table.src, miss = new Set(table.missing);
    const none = (...names) => { for (const k of names) { total[k] = null; series[k] = null; } };
    // a source the Energy settings do not hold has no kWh; without one of the house's sources the balance says nothing
    if (!src.solar.length) none('solar');
    if (!src.gridIn.length) none('gridIn', 'paidKwh');
    if (!src.gridOut.length) none('gridOut');
    if (!src.battIn.length && !src.battFromGrid.length && !src.battFromSolar.length) none('battIn');
    if (!src.battOut.length) none('battOut');
    if (!table.hasCar) none('car');
    const balance = !miss.size;
    if (!balance) none('house', ...FLOWS, 'batteryBought', 'saved', 'battSaved', 'wouldCost');
    if (pending) none(...SUMMED.filter((k) => !known.has(k)));
    const hasPrice = table.hasPrice || keptPrice;
    if (!hasPrice) none('saved', 'battSaved', 'wouldCost');
    if (!table.hasCost && !hasPrice) none('cost');
    if (!table.hasIncome && !table.hasPriceOut) none('income');
    if (!src.gridIn.length) none('cost');
    if (!src.gridOut.length) none('income');
    // the battery's savings of a period never read below nothing (energy_calculator.py:5217-5219)
    if (total.battSaved !== null) total.battSaved = Math.max(0, total.battSaved);
    if (total.saved !== null) total.saved = Math.max(0, total.saved);
    const shares = balance && !pending ? sharesOf(total) : null;
    const factor = Number.isFinite(o.co2) ? o.co2 : CO2_FALLBACK_KG;
    // CO2 avoided: the solar used on site × the kg per kWh (energy_calculator.py:5264-5273)
    const co2 = shares && total.solar !== null ? shares.solarUsed * factor : null;
    // what a bought kWh cost against the hours' own average (energy_calculator.py:5249-5262)
    const costFrom = total.cost === null ? '' : (pending ? (o.months && o.months.costFrom) || '' : costSince.from);
    // (#1591) over the hours whose cost counts: an hour whose money was left out keeps its kWh
    const paidKwh = total.paidKwh ?? total.gridIn;
    const avgPaid = total.cost !== null && !costFrom && paidKwh > 0.05 ? total.cost / paidKwh : null;
    return { buckets: b, series, total, shares, co2, devices: dev, missing: table.missing,
             avgPaid, avgHours: priceHours && !pending ? priceSum / priceHours : null, pending, leftOut,
             savedFrom: !pending && total.saved !== null ? savedSince.from : '', costFrom,
             moneyFromHa: { cost: table.hasCost, income: table.hasIncome } };
}

// ── since the counters began ──

/**
 * lifetimeOf(data, states) → { solar, gridOut, batteryGrid, solarUsed } in kWh, or null without a solar counter.
 * A counter's lifetime is what Home Assistant's statistics hold for it; a
 * counter that only rises may read more than that (it counted before Home
 * Assistant did), and then its own reading stands.
 */
export function lifetimeOf(data, states) {
    const src = data.sources;
    if (!src.solar.length || !data.life) return null;
    const of = (ids) => ids.reduce((a, id) => {
        const s = states && states[id];
        const rises = s && s.attributes && s.attributes.state_class === 'total_increasing';
        const own = rises ? stateKwh(states, id) : NaN;
        return a + Math.max(data.life[id] || 0, Number.isFinite(own) ? own : 0);
    }, 0);
    const solar = of(src.solar), gridOut = of(src.gridOut), batteryGrid = of(src.battToGrid);
    return { solar, gridOut, batteryGrid, solarUsed: Math.max(0, solar - Math.max(0, gridOut - batteryGrid)) };
}

/**
 * The kg of CO2 a kWh of grid power stands for, as SEM shows it today: the
 * day's own average when SEM follows a live source, the value in force
 * otherwise (sensor.py: the attributes of the daily CO2 sensor), the fixed
 * average without the sensor.
 */
export function co2Factor(states, today = true) {
    const a = states?.[SEM_CO2]?.attributes || {};
    // today's grid mix says nothing about another day: a longer period takes the fixed factor
    for (const k of today ? ['co2_kg_per_kwh_today', 'co2_kg_per_kwh', 'co2_fallback_kg_per_kwh'] : ['co2_fallback_kg_per_kwh']) {
        const v = num(a[k]);
        if (Number.isFinite(v) && v > 0) return v;
    }
    return CO2_FALLBACK_KG;
}

/** kg in the unit the CO2 sensor shows (a user may pick g, lb or t). */
export function co2InUnit(kg, unit) {
    const f = { kg: 1, g: 1000, lb: 2.20462, lbs: 2.20462, t: 0.001, oz: 35.274 }[String(unit || 'kg').toLowerCase()];
    return kg === null || kg === undefined ? null : kg * (f === undefined ? 1 : f);
}

// ── fetching ──

const _recent = new Map();  // 'day' | 'full' → { key, at, hour, maxT, data }
let _prefs = null;          // { at, sources }
let _life = null;           // { key, at, sums }
let _months = null;         // { key, at, got }
let _paid = null;           // { key, at, prices }
let _days = null;           // { key, made, days: Map, empty: Set, rev }
let _queue = Promise.resolve();   // one block at a time, for every card on the page

/** A test starts clean (the browser's store is the test's own). */
export function clearEnergyCache() { _recent.clear(); _prefs = null; _life = null; _months = null; _paid = null; _days = null; _queue = Promise.resolve(); }

/** Home Assistant answers in seconds; a call that has not after this long is given up, and the normal retry asks again. */
export const CALL_TIMEOUT_MS = 60e3;
function ask(hass, msg) {
    let timer;
    const late = new Promise((_ok, no) => { timer = setTimeout(() => no(new Error('no answer: ' + msg.type)), CALL_TIMEOUT_MS); });
    return Promise.race([hass.callWS(msg), late]).finally(() => clearTimeout(timer));
}

const rowTime = (r) => (typeof r.start === 'number' ? r.start : Date.parse(r.start));

/** One statistics call → { id: [{ t, c?, s?, m? }] }, each list in time order. */
async function statRows(hass, ids, fromMs, toMs, types, period = 'hour') {
    const list = uniq(ids).sort();
    const out = {};
    if (!list.length || !(toMs > fromMs)) return out;
    const res = await ask(hass, {
        type: 'recorder/statistics_during_period', start_time: new Date(fromMs).toISOString(), end_time: new Date(toMs).toISOString(),
        statistic_ids: list, period, types, units: { energy: 'kWh' },
    });
    for (const id of list) {
        out[id] = (Array.isArray(res && res[id]) ? res[id] : [])
            .map((r) => ({ t: rowTime(r), c: num(r.change), s: num(r.state), m: num(r.mean) }))
            .filter((r) => Number.isFinite(r.t) && r.t < toMs).sort((a, b) => a.t - b.t);
    }
    return out;
}

/** The hours of the counters; the car's with its reading (carRows). */
async function counterRows(hass, ids, car, fromMs, toMs) {
    const [counters, cars] = await Promise.all([
        statRows(hass, ids.filter((id) => !car.includes(id)), fromMs, toMs, ['change']),
        statRows(hass, car, fromMs, toMs, ['change', 'state']),
    ]);
    return { ...counters, ...cars };
}

const joinRows = (a, b, from) => Object.fromEntries(uniq([...Object.keys(a), ...Object.keys(b)])
    .map((id) => [id, (a[id] || []).filter((r) => r.t < from).concat(b[id] || [])]));
const lastRow = (rows) => Object.values(rows).reduce((m, l) => (l.length ? Math.max(m, l[l.length - 1].t) : m), -Infinity);
const firstRow = (rows) => Object.values(rows).reduce((m, l) => (l.length ? Math.min(m, l[0].t) : m), Infinity);

/** The Energy settings, read once per five minutes. No settings is an empty answer, not a failure. */
async function readSources(hass, nowMs) {
    if (_prefs && nowMs - _prefs.at < CACHE_MS && nowMs >= _prefs.at) return _prefs.sources;
    let prefs = null, info = null;
    try { prefs = await ask(hass, { type: 'energy/get_prefs' }); }
    catch (e) { if (!(e && (e.code === 'not_found' || e.code === 'unknown_command'))) throw e; }
    if (prefs) { try { info = await ask(hass, { type: 'energy/info' }); } catch (_e) { info = null; } }
    const sources = sourcesOf(prefs, info);
    _prefs = { at: nowMs, sources };
    return sources;
}

async function lifeSums(hass, src, nowMs) {
    const ids = uniq([...src.solar, ...src.gridOut, ...src.battToGrid]).sort();
    if (!src.solar.length) return null;
    const key = ids.join(',');
    if (_life && _life.key === key && nowMs - _life.at < LIFE_CACHE_MS && nowMs >= _life.at) return _life.sums;
    const rows = await statRows(hass, ids, 0, nowMs, ['change'], 'month');
    const sums = {};
    for (const id of ids) {
        // a jump is far above the counter's other months: such a month is added up from its hours
        const usual = rows[id].map((r) => r.c).filter((c) => c > 0).sort((a, b) => a - b);
        const high = Math.max(500, 3 * (usual[Math.floor(usual.length / 2)] || 0));
        sums[id] = 0;
        for (let i = 0; i < rows[id].length; i++) {
            const { t, c } = rows[id][i];
            if (Number.isFinite(c) && c >= 0 && c <= high) { sums[id] += c; continue; }
            const next = rows[id][i + 1] ? rows[id][i + 1].t : nowMs;
            const hours = (await statRows(hass, [id], t, Math.min(next, t + 31.1 * DAY), ['change']))[id];
            for (const h of plausibleRows(hours, t)) sums[id] += h.v || 0;
        }
    }
    _life = { key, at: nowMs, sums };
    return sums;
}

/** The first of the days that are always read again: the Monday seven days back, or the one before it. */
export function recentStart(nowMs, tz) {
    const t = zonedDate(nowMs, tz);
    const back = zonedDate(zonedDayStart(t.y, t.m, t.d - 7, tz) + HOUR, tz);
    return zonedDayStart(back.y, back.m, back.d - ((back.dow || 7) - 1), tz);
}

/** A new hour's row is written a moment after the hour. */
const rowHour = (nowMs) => Math.floor((nowMs - 90e3) / HOUR);

/**
 * loadEnergy(hass, { span, car, lifetime, devices, now }) → the data hourTable reads.
 * span 'day' reads yesterday's and today's hours; anything else the hours
 * since recentStart. A later call asks only for the hours since the last row;
 * a new day reads all of them again. `car`: SEM's own car counters.
 * Throws when Home Assistant refuses a call; the caller shows "not available".
 */
export async function loadEnergy(hass, o = {}) {
    const nowMs = o.now || Date.now();
    const tz = hass.config && hass.config.time_zone;
    const sources = await readSources(hass, nowMs);
    const car = uniq(o.car || []);
    const ids = counterIds(sources, car, o.devices), priced = priceIds(sources);
    const t = zonedDate(nowMs, tz);
    const today = zonedDayStart(t.y, t.m, t.d, tz), yesterday = zonedDayStart(t.y, t.m, t.d - 1, tz);
    const key = [today, tz, ids.join(','), priced.join(',')].join('|');
    const usable = (h) => h && h.key === key && nowMs >= h.at;
    // a screen that shows only today takes the longer load when another screen has it
    const kind = (o.span || 'day') === 'day' && !usable(_recent.get('full')) ? 'day' : 'full';
    const life = o.lifetime ? lifeSums(hass, sources, nowMs).catch(() => null) : Promise.resolve(null);
    let hit = _recent.get(kind);
    if (!usable(hit) || nowMs - hit.at >= CACHE_MS || hit.hour !== rowHour(nowMs)) {
        const solidMs = kind === 'full' ? recentStart(nowMs, tz) : today;
        const fromMs = kind === 'full' ? solidMs - LEAD_MS : yesterday;
        const again = usable(hit) && Number.isFinite(hit.maxT) ? hit : null;
        const since = again ? again.maxT : yesterday;
        // a counter's state is only needed for the running hour: the last row's, of yesterday or today
        const [closed, open, prices] = await Promise.all([
            again ? again.data.rows : counterRows(hass, ids, car, fromMs, yesterday),
            statRows(hass, ids, since, nowMs, ['change', 'state']),
            statRows(hass, priced, again ? since : fromMs, nowMs, ['mean']),
        ]);
        const rows = joinRows(closed, open, since);
        const data = { sources, car, rows, prices: again ? joinRows(again.data.prices, prices, since) : prices, startMs: fromMs, solidMs, tz };
        await withDayPrices(hass, data, nowMs);
        hit = { key, at: nowMs, hour: rowHour(nowMs), maxT: lastRow(rows), data };
        _recent.set(kind, hit);
        if (kind === 'full' && !again) keepClosed(hass, data, nowMs);
    }
    return { ...hit.data, life: await life, at: hit.at };
}

// ── the closed days ──

/**
 * Which home this is: the id Home Assistant gave SEM's device when it was
 * made, a random one that stays. The page has it for every user (hass.entities,
 * the registry's list for display). '' when it is not there.
 */
export function homeId(hass) {
    for (const id of [SEM_PRICE, SEM_CO2, SEM_CAR]) {
        const device = hass && hass.entities && hass.entities[id] && hass.entities[id].device_id;
        if (device) return String(device);
    }
    return '';
}

/** Everything a kept day depends on. The devices are not in it. */
function daysKey(hass, data) {
    const units = priceIds(data.sources).map((id) => hass.states?.[id]?.attributes?.unit_of_measurement || '');
    return JSON.stringify([homeId(hass), { ...data.sources, devices: undefined }, data.car, units, data.tz || '']);
}

function keptDays(hass, data, nowMs) {
    const key = daysKey(hass, data);
    if (!_days || _days.key !== key || nowMs - _days.made > MAX_AGE_MS) {
        // without the home's identity nothing is read from the browser or kept in it: another home may share the address
        const home = homeId(hass);
        _days = { key, home, ...(home ? readDays(key, nowMs, DAY_SIZE) : { made: nowMs, days: new Map() }), empty: new Set(), rev: (_days ? _days.rev : 0) + 1 };
    }
    return _days;
}

/**
 * What a bought kWh cost per day, from the day rows of the cost and the import
 * since a month before this year. Asked for only when an hour has neither a
 * recorded price nor a cost of its own. → Map 'YYYY-MM-DD' → price
 */
async function dayPrices(hass, data, nowMs) {
    const { costIn, gridIn } = data.sources, y = zonedDate(nowMs, data.tz).y;
    const key = [y, data.tz, ...costIn, ...gridIn].join('|');
    if (_paid && _paid.key === key && nowMs - _paid.at < LIFE_CACHE_MS && nowMs >= _paid.at) return _paid.prices;
    const from = zonedDayStart(y - 1, 11, 1, data.tz);
    const got = await statRows(hass, [...costIn, ...gridIn], from, nowMs, ['change'], 'day');
    const cost = new Map(), kwh = new Map(), prices = new Map();
    const add = (map, r, v) => { const d = zonedYmd(r.t + DAY / 2, data.tz); map.set(d, (map.get(d) || 0) + v); };
    for (const id of costIn) for (const r of got[id] || []) if (Number.isFinite(r.c)) add(cost, r, r.c);
    // a day whose import jumped has no price
    for (const id of gridIn) for (const r of plausibleRows(got[id], from, DAY)) if (r.v !== undefined) add(kwh, r, r.v === null ? NaN : r.v);
    // (#1591) nor has a day whose cost its kWh cannot explain
    const usual = usualPrice([...cost].map(([d, c]) => [c, kwh.get(d)]));
    for (const [d, c] of cost) {
        if (!dayMoneyFits(c, kwh.get(d), usual)) continue;
        const p = paidPrice(c, kwh.get(d));
        if (p !== null) prices.set(d, p);
    }
    _paid = { key, at: nowMs, prices };
    return prices;
}

/** Give `data` the day prices when one of its hours needs them. */
async function withDayPrices(hass, data, nowMs) {
    if (!data.sources.costIn.length) return;
    if (hourTable({ ...data, closed: true }, hass.states, data.endMs || nowMs, {}).wantsDays) data.dayPrices = await dayPrices(hass, data, nowMs);
}

/** Keep the closed days of a table: closed is a day whose last hour has its statistic. */
function keepClosed(hass, data, nowMs) {
    const kept = keptDays(hass, data, nowMs);
    const table = hourTable({ ...data, closed: true }, hass.states, nowMs, {});
    const last = lastRow(data.rows), first = firstRow(data.rows);
    for (const d of daysBetween(data.solidMs, nowMs, data.tz)) {
        if (d.end > nowMs || last < d.end - HOUR || first >= d.end) continue;
        const day = dayRecord(table, d.start, d.end);
        if (day) kept.days.set(d.ymd, day);
    }
    kept.rev += 1;
    if (kept.home) writeDays(kept.key, kept.made, kept.days);
}

const missingDays = (kept, fromMs, toMs, tz) => daysBetween(fromMs, toMs, tz).filter((d) => !kept.days.has(d.ymd) && !kept.empty.has(d.ymd));

/**
 * Read the days in [fromMs, the recent days) that are not kept, the newest
 * first, four weeks a call. Each block is kept as soon as it is there: a page
 * that is closed goes on from there the next time.
 */
async function loadDays(hass, data, fromMs, nowMs) {
    const run = async () => {
        const kept = keptDays(hass, data, nowMs);
        let miss = missingDays(kept, fromMs, data.solidMs, data.tz);
        while (miss.length) {
            const end = miss[miss.length - 1].end;
            const e = zonedDate(end - HOUR, data.tz);
            // the block starts on a Monday, as the battery's pool does
            const monday = zonedDayStart(e.y, e.m, e.d - ((e.dow || 7) - 1) - 7 * (BLOCK_WEEKS - 1), data.tz);
            const block = miss.filter((d) => d.start >= monday);
            const b0 = zonedDate(block[0].start + HOUR, data.tz);
            const startMs = zonedDayStart(b0.y, b0.m, b0.d - ((b0.dow || 7) - 1), data.tz) - LEAD_MS;
            const [rows, prices] = await Promise.all([
                counterRows(hass, counterIds(data.sources, data.car), data.car, startMs, end),
                statRows(hass, priceIds(data.sources), startMs, end, ['mean']),
            ]);
            const first = firstRow(rows);
            const part = { sources: data.sources, car: data.car, rows, prices, startMs, endMs: end - 1, tz: data.tz, closed: true };
            if (Number.isFinite(first)) await withDayPrices(hass, part, nowMs);
            const table = Number.isFinite(first) ? hourTable(part, hass.states, end - 1, {}) : null;
            for (const d of block) {
                const day = table && first < d.end ? dayRecord(table, d.start, d.end) : null;
                if (day) kept.days.set(d.ymd, day); else kept.empty.add(d.ymd);
            }
            kept.rev += 1;
            if (kept.home) writeDays(kept.key, kept.made, kept.days);
            miss = miss.slice(0, miss.length - block.length);
        }
    };
    const job = _queue.then(run);
    _queue = job.catch(() => {});
    return job;
}

/** Each money statistic: its name in the sums, the kWh it is paid for, its statistics in `sources`. */
const MONEY_SIDES = [['cost', 'gridIn', 'costIn'], ['income', 'gridOut', 'incomeOut']];

/**
 * This year's closed months for what a counter says alone, from day rows. A
 * day row hides a jump that is small beside a day, so a day above what one
 * hour can hold is not believed: its month has no number until checkMonths has
 * read that day's hours. So has a day's money when its kWh have, or when they
 * cannot have cost it (#1591). The car is not here: its counter starts again every
 * day (carRows). → { rows: { name: [per month, undefined = not known yet] },
 * leftOut: [days], costFrom, checks: the days to read }
 */
async function loadMonths(hass, data, nowMs) {
    const src = data.sources, t = zonedDate(nowMs, data.tz);
    const ids = { solar: src.solar, gridIn: src.gridIn, gridOut: src.gridOut, battOut: src.battOut, cost: src.costIn, income: src.incomeOut,
                  battIn: src.battIn.length ? src.battIn : [...src.battFromGrid, ...src.battFromSolar] };
    const all = uniq(Object.values(ids).flat());
    const key = [t.y, t.m, all.join(',')].join('|');
    if (_months && _months.key === key && nowMs - _months.at < LIFE_CACHE_MS && nowMs >= _months.at) return _months.got;
    const from = zonedDayStart(t.y, 0, 1, data.tz), to = zonedDayStart(t.y, t.m, 1, data.tz);
    const got = await statRows(hass, all, from, to, ['change'], 'day');
    const sums = {}, checks = [];
    const monthOf = (dayStart) => zonedDate(dayStart + DAY / 2, data.tz).m;
    // the grid's days: their kWh (null when a counter jumped) and each counter's row before them
    const days = { gridIn: new Map(), gridOut: new Map() };
    for (const [name, list] of Object.entries(ids)) {
        if (!list.length || MONEY_SIDES.some(([money]) => money === name)) continue;
        sums[name] = new Array(12).fill(null);
        for (const id of list) {
            let before = NaN;
            for (const r of got[id] || []) {
                if (!Number.isFinite(r.c)) continue;
                const m = monthOf(r.t), v = r.c > HOUR_MAX_KWH ? null : plausibleKwh(r.c);
                if (v === null) checks.push({ name, id, t: r.t, m, before }); else sums[name][m] = (sums[name][m] || 0) + v;
                if (days[name]) {
                    const d = days[name].get(r.t) || { kwh: 0, before: {} };
                    d.kwh = v === null || d.kwh === null ? null : d.kwh + v;
                    d.before[id] = before;
                    days[name].set(r.t, d);
                }
                before = r.t;
            }
        }
    }
    // (#1591) a day's money counts from its day row only when its kWh do and can have cost it; else its hours are read
    for (const [name, side, key] of MONEY_SIDES) {
        if (!src[key].length) continue;
        sums[name] = new Array(12).fill(null);
        const money = new Map();
        for (const id of src[key]) for (const r of got[id] || []) if (Number.isFinite(r.c)) money.set(r.t, (money.get(r.t) || 0) + r.c);
        const day = (dayStart) => days[side].get(dayStart) || { kwh: 0, before: {} };
        const usual = usualPrice([...money].map(([dayStart, c]) => [c, day(dayStart).kwh]));
        for (const [dayStart, c] of money) {
            const { kwh, before } = day(dayStart), m = monthOf(dayStart);
            if (kwh !== null && dayMoneyFits(c, kwh, usual)) sums[name][m] = (sums[name][m] || 0) + c;
            else checks.push({ name, side, t: dayStart, m, usual, before });
        }
    }
    const first = (list, over) => Math.min(...list.flatMap((id) => (got[id] || []).filter((r) => (over === undefined ? Number.isFinite(r.c) : r.c > over)).slice(0, 1).map((r) => r.t)));
    const paid = first(src.costIn), bought = first(src.gridIn, 0.05);
    _months = { key, at: nowMs, got: { rows: {}, sums, checks, leftOut: [], costFrom: Number.isFinite(paid) && paid > bought + DAY / 2 ? zonedYmd(paid + DAY / 2, data.tz) : '' } };
    openMonths(_months.got);
    return _months.got;
}

/** The months as they may be shown: one with a day still to check has no number, nor has its money. */
function openMonths(got) {
    got.rows = Object.fromEntries(Object.entries(got.sums).map(([k, list]) => [k, list.slice()]));
    const money = { gridIn: 'cost', gridOut: 'income' };
    for (const { name, m } of got.checks) for (const k of [name, money[name]]) if (got.rows[k]) got.rows[k][m] = undefined;
}

/**
 * One counter's hour rows in [t, end), judged as the hour views judge them
 * (plausibleRows). The day's first row may catch up on hours of the days
 * before: how many, the rows back to `before` (its row before that day) tell.
 */
async function judgedHours(hass, id, list, from, t, end, before) {
    const of = (rows) => rows.filter((r) => r.t >= t && r.t < end);
    let rows = of(plausibleRows(list, from));
    if (rows.length && rows[0].v === null && Number.isFinite(before)) {
        const earlier = (await statRows(hass, [id], before, t, ['change']))[id];
        rows = of(plausibleRows([...earlier, ...list.filter((r) => r.t >= t)], before));
    }
    return rows;
}

/**
 * Read the hours of the days loadMonths did not believe, and only those: each
 * hour is judged as the hour views do it (plausibleRows). A real big day adds
 * up; an hour with a jump is left out, and its day is named. (#1591) A day's
 * money is added up once, from the hours whose kWh are known and can have
 * cost it: taking the money of each counter's jump off the day row took an
 * hour twice when two counters jumped in it.
 */
async function checkMonths(hass, data, got) {
    const src = data.sources;
    const moneyIds = (c) => src[MONEY_SIDES.find(([name]) => name === c.name)[2]];
    const dayEnd = (t) => { const d = zonedDate(t + DAY / 2, data.tz); return zonedDayStart(d.y, d.m, d.d + 1, data.tz); };
    const queue = got.checks.slice().sort((a, b) => a.t - b.t);
    while (queue.length) {
        // days in a row are one call
        const run = [queue.shift()];
        while (queue.length && queue[0].t <= dayEnd(run[run.length - 1].t)) run.push(queue.shift());
        const from = run[0].t, to = dayEnd(run[run.length - 1].t);
        const hours = await statRows(hass, run.flatMap((c) => (c.side ? [...src[c.side], ...moneyIds(c)] : [c.id])), from, to, ['change']);
        // what the run adds is kept only once all of it was read: a refused call reads the run again later
        const adds = [], named = [];
        for (const c of run) {
            const end = dayEnd(c.t);
            const add = (name, v) => { adds.push([name, c.m, v]); };
            let bad = false;
            if (c.side) {
                // each hour's kWh of the side, null when one of its counters jumped
                const kwh = new Map();
                for (const id of src[c.side]) {
                    for (const r of await judgedHours(hass, id, hours[id] || [], from, c.t, end, c.before[id])) {
                        if (r.v !== undefined) kwh.set(r.t, r.v === null || kwh.get(r.t) === null ? null : (kwh.get(r.t) || 0) + r.v);
                    }
                }
                const money = new Map();
                for (const id of moneyIds(c)) for (const r of hours[id] || []) if (r.t >= c.t && r.t < end && Number.isFinite(r.c)) money.set(r.t, (money.get(r.t) || 0) + r.c);
                for (const [t, v] of money) {
                    const k = kwh.has(t) ? kwh.get(t) : 0;
                    if (k !== null && moneyFits(v, k, c.usual)) add(c.name, v); else bad = true;
                }
            } else {
                const rows = await judgedHours(hass, c.id, hours[c.id] || [], from, c.t, end, c.before);
                add(c.name, rows.reduce((a, r) => a + (r.v || 0), 0));
                bad = rows.some((r) => r.v === null);
            }
            if (bad) named.push(zonedYmd(c.t + DAY / 2, data.tz));
        }
        for (const [name, m, v] of adds) got.sums[name][m] = (got.sums[name][m] || 0) + v;
        for (const ymd of named) if (!got.leftOut.includes(ymd)) got.leftOut.push(ymd);
        got.checks = got.checks.filter((c) => !run.includes(c));
        openMonths(got);
    }
}

const paint = () => new Promise((done) => { setTimeout(done, 0); });

/**
 * What a card keeps: one load per screen open, a refresh every five minutes,
 * on a new hour and on a new day, the views worked out once per change of a counter.
 *
 *   feed.want(hass, { span, year, lifetime, expect })  on every hass; cheap when fresh
 *       span 'day' | 'month'; year 'sources' (what counters say alone) or 'all',
 *       only while a figure of the year is on screen
 *   feed.view('day')                              null while loading or after a refused call
 *   feed.loading('year')                          its days are still on the way
 *   feed.status                                   'loading' | 'ok' | 'failed'
 *   feed.ids()                                    the counters to watch for the running hour
 */
export class EnergyFeed {
    constructor(onChange) {
        this._on = typeof onChange === 'function' ? onChange : () => {};
        this.status = 'loading';
        this.data = null;
        this._at = 0; this._key = ''; this._busy = false; this._memo = null; this._hass = null; this._o = {};
        this._more = false; this._done = ''; this._failAt = 0; this._months = null;
    }

    want(hass, o = {}) {
        if (!hass || typeof hass.callWS !== 'function') return;
        this._hass = hass;
        this._o = o;
        const now = o.now || Date.now();
        const tz = hass.config && hass.config.time_zone;
        const car = hass.states && hass.states[SEM_CAR] ? [SEM_CAR] : [];
        const key = [o.span || 'day', zonedYmd(now, tz), rowHour(now), car.join(','), o.lifetime ? 1 : 0].join('|');
        if (this._busy) return;
        if (key === this._key && now - this._at < CACHE_MS && now >= this._at) { this._older(now); return; }
        this._busy = true;
        this._key = key;
        this._at = now;
        loadEnergy(hass, { span: o.span, car, lifetime: o.lifetime, now })
            .then((data) => { this.data = data; this.status = 'ok'; })
            .catch(() => { this.data = null; this.status = 'failed'; })
            .then(() => { this._busy = false; this._memo = null; this._on(); this._older(now); });
    }

    /** What is not needed for the first picture: the rest of the month, then the year when a figure of it shows. */
    async _older(now) {
        const { span, year } = this._o;
        const data = this.data;
        if (this._more || !data || (span || 'day') === 'day') return;
        const kept = keptDays(this._hass, data, now);
        const goal = [kept.key, kept.made, data.solidMs, zonedYmd(now, data.tz), year || ''].join('|');
        if (goal === this._done || (now - this._failAt < CACHE_MS && now >= this._failAt)) return;
        this._more = true;
        const step = async (work) => { await work(); this._memo = null; this._on(); await paint(); };
        try {
            await paint();
            const t = zonedDate(now, data.tz), hass = this._hass;
            const month = zonedDayStart(t.y, t.m, 1, data.tz), jan = zonedDayStart(t.y, 0, 1, data.tz);
            const lacks = (from) => missingDays(keptDays(hass, data, now), from, data.solidMs, data.tz).length > 0;
            if (lacks(month)) await step(() => loadDays(hass, data, month, now));
            if (year && lacks(jan)) {
                await step(async () => { this._months = await loadMonths(hass, data, now); });
                if (year === 'all') await step(() => loadDays(hass, data, jan, now));
                else if (this._months.checks.length) await step(() => checkMonths(hass, data, this._months));
            }
            this._done = goal;
            this._failAt = 0;
        } catch (_e) {
            this._failAt = now;
            this._on();
        }
        this._more = false;
        // the screen may show something else by now
        if (!this._failAt && this._o.year !== year) this._older(now);
    }

    /** Entity ids whose state moves the running hour. */
    ids() {
        if (!this.data) return [];
        return [...counterIds(this.data.sources, this.data.car), ...priceIds(this.data.sources), SEM_CO2];
    }

    _table(now) {
        const states = (this._hass && this._hass.states) || {};
        const sig = this.data.at + '|' + Math.floor(now / HOUR) + '|' + this.ids().map((id) => states[id]?.state ?? '').join('§')
            + '|' + JSON.stringify(this._o.expect || {}) + '|' + (_days ? _days.rev : 0);
        if (!this._memo || this._memo.sig !== sig) this._memo = { sig, table: hourTable(this.data, states, now, this._o.expect || {}), views: new Map() };
        return this._memo;
    }

    /** One period's numbers, or null while loading and after a refused call. */
    view(period, now = this._o.now || Date.now()) {
        if (!this.data || !this._hass) return null;
        const kept = keptDays(this._hass, this.data, now);
        const memo = this._table(now);
        const key = typeof period === 'string' ? period : period.start + '-' + period.end;
        if (!memo.views.has(key)) {
            memo.views.set(key, periodView(memo.table, period, now, { tz: this._hass.config && this._hass.config.time_zone,
                lang: this._hass.language, co2: co2Factor(this._hass.states, period === 'day'), days: kept.days, empty: kept.empty, months: this._months }));
        }
        return memo.views.get(key);
    }

    /** A period's days are still on the way; false once they are there, or when Home Assistant refused them. */
    loading(period) {
        if (this.status !== 'ok') return this.status === 'loading';
        const v = this.view(period);
        // a tab that asks for counters alone has all it asked for once the day rows are there and checked
        if (period === 'year' && this._o.year === 'sources' && this._months && !this._months.checks.length && v && v.total.gridIn !== null) return false;
        return !!(v && v.pending) && !this._failAt;
    }

    /** kWh since the counters began, or null. */
    lifetime() {
        return this.data && this._hass ? lifetimeOf(this.data, this._hass.states) : null;
    }

    /** What the Energy settings lack for this home; [] while loading. */
    missing() {
        return this.data ? missingOf(this.data.sources, this._o.expect || {}) : [];
    }
}
