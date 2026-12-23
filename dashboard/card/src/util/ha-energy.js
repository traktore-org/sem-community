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
 *   hourTable(data, states, now)  every hour: counters, house, flows, money
 *   periodView(table, period, …)  buckets, series and totals of one period
 *   lifetimeOf(data, states)      kWh since the counters began
 *   co2Factor(states)             the kg per kWh SEM shows today
 *
 * One fetch-and-cache helper: loadEnergy(hass, o), and the small holder a
 * card keeps, EnergyFeed. One load per screen open: the settings, the hour
 * rows of the counters, the hour means of the price. A period change is a
 * slice of the same rows, never a new fetch. A refresh asks only for the
 * hours since the last row.
 *
 * "Today" is live: an hour row is written when the hour ends, so the running
 * hour is the counter's state now less the state of its last row.
 */
import { bucketsFor, bucketIndex } from './next-history.js';
import { zonedDate, zonedDayStart, zonedYmd } from './time-zone.js';

export const HOUR = 3600e3;
const CACHE_MS = 5 * 60e3;
const LIFE_CACHE_MS = 60 * 60e3;
const YEAR_REST_MS = 30e3;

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
const SUMMED = [...KWH, 'house', ...FLOWS, 'batteryBought', 'cost', 'income', 'saved', 'battSaved', 'wouldCost'];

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

const ENERGY_UNITS = { wh: 0.001, kwh: 1, mwh: 1000, gwh: 1e6, j: 1 / 3.6e6, kj: 1 / 3600, mj: 1 / 3.6, gj: 1000 / 3.6 };

/** A counter's state in kWh, by its unit; NaN when it is no number. kWh when no unit is given. */
export function toKwh(value, unit) {
    const v = num(value);
    if (!Number.isFinite(v)) return NaN;
    const f = ENERGY_UNITS[String(unit || 'kwh').trim().toLowerCase()];
    return v * (f === undefined ? 1 : f);
}

/** What multiplies a price to make it per kWh: "EUR/MWh" → 0.001, "EUR/Wh" → 1000. */
export function priceFactor(unit) {
    const m = /\/\s*([a-z]+)\s*$/i.exec(String(unit || ''));
    const f = m ? ENERGY_UNITS[m[1].toLowerCase()] : undefined;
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
    const left = { solar: Math.max(0, h.solar || 0), battery: Math.max(0, h.battOut || 0), grid: Math.max(0, h.gridIn || 0) };
    const need = { home: Math.max(0, h.house || 0), ev: Math.max(0, h.car || 0), battery: Math.max(0, h.battIn || 0), grid: Math.max(0, h.gridOut || 0) };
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
    if (Number.isFinite(h.fromGrid)) take('grid', 'battery', Math.max(0, h.fromGrid));
    if (Number.isFinite(h.fromSolar)) take('solar', 'battery', Math.max(0, h.fromSolar));
    if (Number.isFinite(h.toGrid)) take('battery', 'grid', Math.max(0, h.toGrid));
    // flow_calculator.py:553-564, the allowed pairs in their order
    for (const [src, sink] of [['solar', 'home'], ['solar', 'ev'], ['solar', 'battery'], ['solar', 'grid'],
                               ['battery', 'home'], ['battery', 'ev'], ['battery', 'grid'],
                               ['grid', 'home'], ['grid', 'ev'], ['grid', 'battery']]) take(src, sink);
    return f;
}

/**
 * House use of an hour, without the car: coordinator/types.py:367-368
 * (`calculate_derived`: home = max(0, the balance)), the balance being
 * solar + import + discharge − car − export − charge.
 */
export function houseKwh(h) {
    return Math.max(0, (h.solar || 0) + (h.gridIn || 0) + (h.battOut || 0) - (h.car || 0) - (h.gridOut || 0) - (h.battIn || 0));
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
            const list = rows[id] || [];
            let last = null;
            for (const r of list) {
                const i = Math.round((r.t - t0) / HOUR);
                if (Number.isFinite(r.s)) last = r;
                if (i < 0 || i >= n || !Number.isFinite(r.c)) continue;
                // a counter of kWh never gives a negative hour; money may (a negative price)
                hours[i][kind] = (hours[i][kind] || 0) + (money.has(kind) ? r.c : Math.max(0, r.c));
            }
            // the running hour: the state now less the last row's
            if (!last) continue;
            let tail;
            if (money.has(kind)) {
                const live = stateNum(states, id);
                tail = Number.isFinite(live) ? live - last.s : 0;
                // a money counter that starts again reads what it added since
                if (tail < 0 && live >= 0 && live < last.s * 0.5) tail = live;
            } else {
                tail = liveTail(stateKwh(states, id), last.s);
            }
            if (tail) hours[n - 1][kind] = (hours[n - 1][kind] || 0) + tail;
        }
    };
    for (const [kind, ids] of Object.entries(kinds)) add(kind, ids);
    const devices = {};
    for (const d of src.devices) {
        if (!rows[d.stat]) continue;   // not asked for: no number, not 0
        devices[d.stat] = new Array(n).fill(0);
        const list = rows[d.stat] || [];
        let last = null;
        for (const r of list) {
            const i = Math.round((r.t - t0) / HOUR);
            if (Number.isFinite(r.s)) last = r;
            if (i >= 0 && i < n && Number.isFinite(r.c)) devices[d.stat][i] += Math.max(0, r.c);
        }
        devices[d.stat][n - 1] += last ? liveTail(stateKwh(states, d.stat), last.s) : 0;
    }
    // the price of each hour: the Energy settings' entity, SEM's own sensor, the fixed number; a gap keeps the hour before
    const priceOf = (slot, semId) => {
        const out = new Array(n).fill(null);
        for (const id of [slot.entity, semId]) {
            if (!id) continue;
            const list = (data.prices || {})[id] || [];
            const f = priceFactor(states?.[id]?.attributes?.unit_of_measurement);
            let any = false;
            for (const r of list) {
                const i = Math.round((r.t - t0) / HOUR);
                if (i >= 0 && i < n && Number.isFinite(r.m) && out[i] === null) { out[i] = r.m * f; any = true; }
            }
            const live = stateNum(states, id);
            if (Number.isFinite(live) && out[n - 1] === null && (any || id === semId)) { out[n - 1] = live * f; any = true; }
            if (any) {
                let prev = null;
                for (let i = 0; i < n; i++) { if (out[i] === null) out[i] = prev; else prev = out[i]; }
                return out;
            }
        }
        return slot.number === null ? out : out.fill(slot.number);
    };
    const pIn = priceOf(src.priceIn, SEM_PRICE), pOut = priceOf(src.priceOut, SEM_EXPORT_PRICE);
    const missing = missingOf(src, expect);
    const hasBattIn = src.battIn.length > 0, hasBattOut = src.battOut.length > 0;
    const hasCost = src.costIn.length > 0, hasIncome = src.incomeOut.length > 0;
    // the battery's stored energy by where it came from: bought, or its own
    // (coordinator/battery_provenance.py; energy SEM never saw arrive counts as its own)
    const pool = { own: 0, bought: 0 };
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
        h.house = houseKwh(h);
        Object.assign(h, splitHour(h));
        // the pool: what the hour stored, then what it gave, in the pool's proportion
        pool.own += h.solar_battery;
        pool.bought += h.grid_battery;
        const gave = h.battery_home + h.battery_ev + h.battery_grid;
        const held = pool.own + pool.bought;
        const share = held > 0 ? pool.bought / held : 0;
        h.batteryBought = (h.battery_home + h.battery_ev) * share;
        if (held > 0) { const keep = Math.max(0, 1 - gave / held); pool.own *= keep; pool.bought *= keep; }
        if (src.capacity && pool.own + pool.bought > src.capacity) { const k = src.capacity / (pool.own + pool.bought); pool.own *= k; pool.bought *= k; }
        const p = pIn[i], q = pOut[i];
        h.price = p; h.priceOut = q;
        if (p !== null) hasPrice = true;
        if (q !== null) hasPriceOut = true;
        // bought and earned: Home Assistant's own cost statistics, the hour's kWh at the hour's price without them
        h.cost = hasCost ? (h.costHa || 0) : (p === null ? null : h.gridIn * p);
        h.income = hasIncome ? (h.incomeHa || 0) : (q === null ? null : h.gridOut * q);
        // saved by the sun: energy_calculator.py:1786-1806 (solar→home + solar→car, at the import price);
        // saved by the battery: what it gave the house and the car at the hour's price, less what its
        // grid charge cost when it was bought (battery_provenance.py:105-122, `discharge_savings`)
        h.saved = p === null ? null : (h.solar_home + h.solar_ev) * p;
        h.battSaved = p === null ? null : (h.battery_home + h.battery_ev - h.grid_battery) * p;
        h.wouldCost = p === null ? null : (h.house + h.car) * p;
    }
    return { t0, hours, src, missing, devices, hasCost, hasIncome, hasPrice, hasPriceOut, hasCar: car.length > 0 };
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
    const solarOut = Math.max(0, (t.gridOut || 0) - Math.max(0, t.battery_grid || 0));
    const selfUse = t.solar > 0 ? clampPct(round1((t.solar - solarOut) / t.solar * 100)) : 0;
    const batt = (t.battery_home || 0) + (t.battery_ev || 0);
    const bought = Math.min(batt, Math.max(0, t.batteryBought || 0));
    const own = (t.solar_home || 0) + (t.solar_ev || 0) + (batt - bought);
    const grid = (t.grid_home || 0) + (t.grid_ev || 0) + bought;
    const ownSupply = own + grid > 0 ? clampPct(round1(own / (own + grid) * 100)) : 0;
    return { selfUse, ownSupply, solarUsed: Math.max(0, (t.solar || 0) - solarOut) };
}

/**
 * periodView(table, period, nowMs, o) → { buckets, series, total, shares, missing, … }
 *
 * `period`: 'day' | 'yesterday' | 'week' | 'month' | 'year' (the buckets of
 * util/next-history.js `bucketsFor`), or { start, end } in ms for any span.
 * `series[name]` holds one number per bucket (null where no hour was written),
 * `total[name]` their sum. A number whose source the Energy settings lack is
 * null: kWh of that source, and everything worked out from the balance.
 * o = { tz, lang, co2 } — `co2` the kg per kWh (co2Factor).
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
    const i0 = Math.max(0, Math.ceil((startMs - HOUR / 2 - table.t0) / HOUR));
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
    }
    const total = {};
    for (const k of SUMMED) {
        const s = series[k];
        total[k] = s.some((v) => v !== null) ? s.reduce((a, v) => a + (v || 0), 0) : 0;
    }
    const src = table.src, miss = new Set(table.missing);
    const none = (...names) => { for (const k of names) { total[k] = null; series[k] = null; } };
    // a source the Energy settings do not hold has no kWh; without one of the house's sources the balance says nothing
    if (!src.solar.length) none('solar');
    if (!src.gridIn.length) none('gridIn');
    if (!src.gridOut.length) none('gridOut');
    if (!src.battIn.length && !src.battFromGrid.length && !src.battFromSolar.length) none('battIn');
    if (!src.battOut.length) none('battOut');
    if (!table.hasCar) none('car');
    const balance = !miss.size;
    if (!balance) none('house', ...FLOWS, 'batteryBought', 'saved', 'battSaved', 'wouldCost');
    if (!table.hasPrice) none('saved', 'battSaved', 'wouldCost');
    if (!table.hasCost && !table.hasPrice) none('cost');
    if (!table.hasIncome && !table.hasPriceOut) none('income');
    if (!src.gridIn.length) none('cost');
    if (!src.gridOut.length) none('income');
    // the battery's savings of a period never read below nothing (energy_calculator.py:5217-5219)
    if (total.battSaved !== null) total.battSaved = Math.max(0, total.battSaved);
    if (total.saved !== null) total.saved = Math.max(0, total.saved);
    const shares = balance ? sharesOf(total) : null;
    const factor = Number.isFinite(o.co2) ? o.co2 : CO2_FALLBACK_KG;
    // CO2 avoided: the solar used on site × the kg per kWh (energy_calculator.py:5264-5273)
    const co2 = balance && total.solar !== null ? shares.solarUsed * factor : null;
    // what a bought kWh cost against the hours' own average (energy_calculator.py:5249-5262)
    const avgPaid = total.cost !== null && total.gridIn > 0.05 ? total.cost / total.gridIn : null;
    return { buckets: b, series, total, shares, co2, devices: dev, missing: table.missing,
             avgPaid, avgHours: priceHours ? priceSum / priceHours : null,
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
export function co2Factor(states) {
    const a = states?.[SEM_CO2]?.attributes || {};
    for (const k of ['co2_kg_per_kwh_today', 'co2_kg_per_kwh', 'co2_fallback_kg_per_kwh']) {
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

// ── the one fetch ──

const _cache = new Map();   // types|ids → { startMs, rows, maxT, at }
let _prefs = null;          // { at, sources } | { at, promise }
let _life = null;           // { key, at, sums }

/** A test starts clean. */
export function clearEnergyCache() { _cache.clear(); _prefs = null; _life = null; }

const rowTime = (r) => (typeof r.start === 'number' ? r.start : Date.parse(r.start));

/**
 * Hour rows of `ids` from `startMs` to now, kept in memory. The first call
 * asks for the whole span; a later one only for the hours since the last row
 * it holds (a written hour does not change).
 */
async function hourRows(hass, ids, startMs, nowMs, types) {
    const list = uniq(ids).sort();
    if (!list.length) return {};
    const key = types.join(',') + '|' + list.join(',');
    const hit = _cache.get(key);
    const usable = hit && hit.startMs <= startMs;
    if (usable && nowMs - hit.at < CACHE_MS && nowMs >= hit.at) return hit.rows;
    const from = usable && Number.isFinite(hit.maxT) ? hit.maxT : startMs - HOUR;
    const res = await hass.callWS({
        type: 'recorder/statistics_during_period', start_time: new Date(from).toISOString(), end_time: new Date(nowMs).toISOString(),
        statistic_ids: list, period: 'hour', types, units: { energy: 'kWh' },
    });
    const rows = {};
    let maxT = usable ? hit.maxT : NaN;
    for (const id of list) {
        const fresh = (Array.isArray(res && res[id]) ? res[id] : [])
            .map((r) => ({ t: rowTime(r), c: num(r.change), s: num(r.state), m: num(r.mean) }))
            .filter((r) => Number.isFinite(r.t)).sort((a, b) => a.t - b.t);
        const old = usable ? (hit.rows[id] || []).filter((r) => r.t < from) : [];
        rows[id] = old.concat(fresh);
        for (const r of fresh) if (!Number.isFinite(maxT) || r.t > maxT) maxT = r.t;
    }
    _cache.set(key, { startMs: usable ? hit.startMs : startMs - HOUR, rows, maxT, at: nowMs });
    return rows;
}

/** The Energy settings, read once per five minutes. No settings is an empty answer, not a failure. */
async function readSources(hass, nowMs) {
    if (_prefs && nowMs - _prefs.at < CACHE_MS && nowMs >= _prefs.at) return _prefs.sources;
    let prefs = null, info = null;
    try { prefs = await hass.callWS({ type: 'energy/get_prefs' }); }
    catch (e) { if (!(e && (e.code === 'not_found' || e.code === 'unknown_command'))) throw e; }
    if (prefs) { try { info = await hass.callWS({ type: 'energy/info' }); } catch (_e) { info = null; } }
    const sources = sourcesOf(prefs, info);
    _prefs = { at: nowMs, sources };
    return sources;
}

async function lifeSums(hass, src, nowMs) {
    const ids = uniq([...src.solar, ...src.gridOut, ...src.battToGrid]).sort();
    if (!src.solar.length) return null;
    const key = ids.join(',');
    if (_life && _life.key === key && nowMs - _life.at < LIFE_CACHE_MS && nowMs >= _life.at) return _life.sums;
    const res = await hass.callWS({
        type: 'recorder/statistics_during_period', start_time: new Date(0).toISOString(), end_time: new Date(nowMs).toISOString(),
        statistic_ids: ids, period: 'month', types: ['change'], units: { energy: 'kWh' },
    });
    const sums = {};
    for (const id of ids) sums[id] = (Array.isArray(res && res[id]) ? res[id] : []).reduce((a, r) => a + Math.max(0, num(r.change) || 0), 0);
    _life = { key, at: nowMs, sums };
    return sums;
}

/** Where a span starts, on the home's calendar: 'day' today, 'month' the 1st, 'year' the 1st of January — never later than Monday or yesterday. */
export function spanStart(span, nowMs, tz) {
    const t = zonedDate(nowMs, tz);
    if (span === 'year') return Math.min(zonedDayStart(t.y, 0, 1, tz), zonedDayStart(t.y, t.m, t.d - 7, tz));
    if (span === 'month') return zonedDayStart(t.y, t.m, 1, tz);
    return zonedDayStart(t.y, t.m, t.d, tz);
}

/**
 * loadEnergy(hass, { span, car, lifetime, devices, now }) → the data hourTable reads.
 * `car`: SEM's own car counters (their statistics give the car's hours).
 * Throws when Home Assistant refuses a call; the caller shows "not available".
 */
export async function loadEnergy(hass, o = {}) {
    const nowMs = o.now || Date.now();
    const sources = await readSources(hass, nowMs);
    const startMs = spanStart(o.span || 'day', nowMs, hass.config && hass.config.time_zone);
    const car = uniq(o.car || []);
    const [rows, prices, life] = await Promise.all([
        hourRows(hass, counterIds(sources, car, o.devices), startMs, nowMs, ['change', 'state']),
        hourRows(hass, priceIds(sources), startMs, nowMs, ['mean']),
        o.lifetime ? lifeSums(hass, sources, nowMs).catch(() => null) : Promise.resolve(null),
    ]);
    return { sources, car, rows, prices, life, startMs, at: nowMs };
}

/**
 * What a card keeps: one load per screen open, a refresh every five minutes
 * and on a new day, the views worked out once per change of a counter.
 *
 *   feed.want(hass, { span, lifetime, expect })   on every hass; cheap when fresh
 *   feed.view('day')                              null while loading or after a refused call
 *   feed.status                                   'loading' | 'ok' | 'failed'
 *   feed.ids()                                    the counters to watch for the running hour
 */
export class EnergyFeed {
    constructor(onChange) {
        this._on = typeof onChange === 'function' ? onChange : () => {};
        this.status = 'loading';
        this.data = null;
        this._at = 0; this._key = ''; this._busy = false; this._memo = null; this._hass = null; this._o = {};
    }

    want(hass, o = {}) {
        if (!hass || typeof hass.callWS !== 'function') return;
        this._hass = hass;
        this._o = o;
        const now = o.now || Date.now();
        const tz = hass.config && hass.config.time_zone;
        const car = hass.states && hass.states[SEM_CAR] ? [SEM_CAR] : [];
        // a new hour's row is written a moment after the hour: ask again then
        const key = [o.span || 'day', zonedYmd(now, tz), Math.floor((now - 90e3) / HOUR), car.join(','), o.lifetime ? 1 : 0].join('|');
        if (this._busy || (key === this._key && now - this._at < CACHE_MS && now >= this._at)) return;
        this._busy = true;
        this._key = key;
        this._at = now;
        loadEnergy(hass, { span: o.span, car, lifetime: o.lifetime, now })
            .then((data) => { this.data = data; this.status = 'ok'; })
            .catch(() => { this.data = null; this.status = 'failed'; })
            .then(() => { this._busy = false; this._memo = null; this._on(); });
    }

    /** Entity ids whose state moves the running hour. */
    ids() {
        if (!this.data) return [];
        return [...counterIds(this.data.sources, this.data.car), ...priceIds(this.data.sources), SEM_CO2];
    }

    _table(now) {
        const states = (this._hass && this._hass.states) || {};
        const sig = this.data.at + '|' + Math.floor(now / HOUR) + '|' + this.ids().map((id) => states[id]?.state ?? '').join('§')
            + '|' + JSON.stringify(this._o.expect || {});
        // a year is up to 8,784 hours: worked out again at most every 30 s, not on every counter step
        const rest = this._o.span === 'year' && this._memo && this._memo.at === this.data.at && now >= this._memo.made && now - this._memo.made < YEAR_REST_MS;
        if (!this._memo || (this._memo.sig !== sig && !rest)) this._memo = { sig, at: this.data.at, made: now, table: hourTable(this.data, states, now, this._o.expect || {}), views: new Map() };
        return this._memo;
    }

    /** One period's numbers, or null while loading and after a refused call. */
    view(period, now = this._o.now || Date.now()) {
        if (!this.data || !this._hass) return null;
        const memo = this._table(now);
        const key = typeof period === 'string' ? period : period.start + '-' + period.end;
        if (!memo.views.has(key)) {
            memo.views.set(key, periodView(memo.table, period, now, { tz: this._hass.config && this._hass.config.time_zone,
                lang: this._hass.language, co2: co2Factor(this._hass.states) }));
        }
        return memo.views.get(key);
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
