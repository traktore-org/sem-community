/**
 * SEM Next · Plan (#1321)
 *
 * Sun, price and plan on one clock (Today / Next 24 h / Tomorrow): the sun
 * as measured and as forecast, the price as a step line, the plan as one
 * row per device. Hover or tap for the moment's numbers; tap a block for its
 * reason. Below: one row per device with the one-night overrides, the
 * expected numbers, and today's decisions from the log.
 *
 * Config:
 *   type: custom:sem-next-plan-card
 */

import { codeText } from '../util/code-text.js';
import { SEMNextBase, html, css, svg, nothing, nextCss, NEXT_COLORS as C } from '../base/sem-next-base.js';
import { planIdName } from '../util/plan-ids.js';
import { noAskKey } from '../util/plan-no-ask.js';
import { batteryFacts, batteryNeedText } from '../util/next-battery-line.js';
import { reviewRows } from '../util/next-review.js';
import { planNoteText } from '../util/plan-notes.js';
import { whyLines, batteryEnd, arbReason, keptNowReason } from '../util/plan-why.js';
import { effectivePlan, planRuns, runsText, shortfalls, dayOffset, kwhAhead, battHouseRuns } from '../util/plan-facts.js';
import { trustPct } from '../util/forecast-evidence.js';
import { keptForDear, savedForDearer, tariffKind } from '../util/price-level.js';
import { OPEN_CHARGE_PLAN_KEY, runningNow, switchStateOf } from '../util/next-devices.js';
import { semDefineCard } from '../base/sem-shared.js';
import { planLead, coldHeaters, planGridKwh, fill } from '../util/next-lead.js';
import { planWhenKey } from '../util/next-time.js';

let _measureCtx = null;
/** (#1321) the drawn width of a chart label; a generous guess when no canvas exists (tests). */
export function textWidth(text, font) {
    try {
        if (!_measureCtx && typeof document !== 'undefined' && document.createElement) {
            const c = document.createElement('canvas');
            _measureCtx = c && c.getContext ? c.getContext('2d') : null;
        }
        if (_measureCtx) { _measureCtx.font = font; const w = _measureCtx.measureText(text).width; if (w > 0) return w; }
    } catch (_) { /* fall through to the guess */ }
    return text.length * 7.2;
}
/** The font the chart text inherits from the card (HA's theme font). */
function chartFont(el) {
    try { return (globalThis.getComputedStyle && el ? getComputedStyle(el).fontFamily : '') || 'Roboto, sans-serif'; } catch (_) { return 'Roboto, sans-serif'; }
}
/** (#1458) The inner margin the two sun-row chips keep from the plot's left and right edges. */
export const SUN_CHIP_MARGIN = 8;
/** A chart chip's width: its bold text and the padding. */
function chipWidth(text, el) { return textWidth(String(text), '700 10.5px ' + chartFont(el)) + 16; }

/** null / '' is unknown, never 0 (Number(null) is 0). */
export function knownNum(v) {
    if (v === null || v === undefined || v === '') return NaN;
    const n = Number(v);
    return Number.isFinite(n) ? n : NaN;
}
import { laneModel } from '../util/next-timeline.js';
import { minutesToPlanEnd, planEndMs } from '../util/next-strip.js';
import { chartWindow, chartTicks, sunModel, sunRuns, priceModel, priceAt, planRows, focusBlock, runningAt, RANGES, measuredHours, withMeasured, measuredAt } from '../util/next-plan-chart.js';
import {
    WHY_KINDS, actionWords, changeLabel, deviceName, mergePerDay, earlierKey, filterRecords, isToday, plainReason, offStartReason, rowTime, whyChips,
} from '../util/why-rows.js';

export const WS_DECISION_LOG = 'solar_energy_management/decision_log';
/** The decisions list reads the log again this often while the screen is open. */
export const LOG_REFRESH_MS = 60000;
const DOMAIN = 'solar_energy_management';
const IDS = ['sensor.sem_energy_plan', 'sensor.sem_forecast_tomorrow_kwh', 'sensor.sem_forecast_today_kwh',
             'sensor.sem_tariff_price_level', 'sensor.sem_controllable_devices_count', 'switch.sem_energy_plan_actuation',
             'sensor.sem_charging_state', 'number.sem_expensive_price_threshold', 'select.sem_battery_mode',
             'sensor.sem_battery_dynamic_floor_pct', 'sensor.sem_battery_spendable_kwh', 'switch.sem_battery_may_export', 'sensor.sem_forecast_trust_d1',
             'sensor.sem_battery_power', 'sensor.sem_solar_power',
             'sensor.sem_forecast_remaining_today_kwh'];
const SHOWN_ROWS = 6;
const KIND_COLOR = { ev: C.ev, battery_in: C.battery_in, battery_out: C.battery_out, grid: C.grid, load: C.home };
const KIND_ICON = { ev: 'mdi:car-electric', battery_in: 'mdi:battery-charging', battery_out: 'mdi:home-battery', grid: 'mdi:transmission-tower', load: 'mdi:power-plug' };
export const WS_SOLAR_FORECAST = 'solar_energy_management/solar_forecast';
const SUN_REFRESH_MS = 30 * 60e3, STATS_REFRESH_MS = 15 * 60e3;
const RANGE_KEY = 'sem-next-plan-range';
function readRange() {
    try { const v = window.localStorage.getItem(RANGE_KEY); return RANGES.includes(v) ? v : 'next'; } catch (e) { return 'next'; }
}
function writeRange(v) {
    try { window.localStorage.setItem(RANGE_KEY, v); } catch (e) { /* private window: nothing kept */ }
}

/** A smooth line through points (Catmull-Rom as cubic Béziers), never below the first/last y. */
function smoothPath(pts) {
    if (pts.length < 2) return '';
    let d = `M${pts[0][0]} ${pts[0][1]}`;
    for (let i = 0; i < pts.length - 1; i++) {
        const p0 = pts[i - 1] || pts[i], p1 = pts[i], p2 = pts[i + 1], p3 = pts[i + 2] || p2;
        const c1x = p1[0] + (p2[0] - p0[0]) / 6, c1y = Math.min(Math.max(p1[1] + (p2[1] - p0[1]) / 6, Math.min(p1[1], p2[1]) - 6), Math.max(p1[1], p2[1]));
        const c2x = p2[0] - (p3[0] - p1[0]) / 6, c2y = Math.min(Math.max(p2[1] - (p3[1] - p1[1]) / 6, Math.min(p1[1], p2[1]) - 6), Math.max(p1[1], p2[1]));
        d += ` C${c1x} ${c1y} ${c2x} ${c2y} ${p2[0]} ${p2[1]}`;
    }
    return d;
}

class SEMNextPlanCard extends SEMNextBase {
    static get properties() {
        return {
            _picked: { state: true }, _range: { state: true }, _hover: { state: true }, _fc: { state: true }, _stats: { state: true },
            _w: { state: true }, _records: { state: true }, _chip: { state: true }, _fold: { state: true },
            _logError: { state: true },
        };
    }
    // A 24 h axis in 380 px is unreadable: the per-device lanes keep their
    // width and scroll sideways inside their own box instead of shrinking.
    static get styles() {
        return [nextCss, css`
            .tm { width: 42px; flex: 0 0 auto; }
            .reason .t { min-width: 0; }
            .pc { position: relative; margin-top: 4px; touch-action: pan-y; }
            .pc svg { display: block; overflow: visible; }
            .pc .lab { position: absolute; left: 0; display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--n-fg2);
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis; transform: translateY(-50%); line-height: 1.1; }
            .pc .lab ha-icon { --mdc-icon-size: 15px; flex: 0 0 auto; }
            .pc .lab small { display: block; font-size: 9.5px; color: var(--n-fg3); }
            .pc .lab span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
            .pc .lab ha-icon { color: var(--c); }
            .pc .tip { position: absolute; z-index: 2; pointer-events: none; background: var(--n-card); border: 1px solid var(--n-line);
                border-radius: 8px; padding: 8px 12px; font-size: var(--ha-font-size-s, 12px); line-height: 1.4; box-shadow: var(--ha-card-box-shadow, none);
                min-width: 120px; max-width: 220px; }
            .pc .tip b { font-variant-numeric: tabular-nums; }
            .pc .tip i { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 5px; }
            .pc .blk { cursor: pointer; }
        `];
    }

    constructor() {
        super();
        this._picked = null;       // block key in the plan lane
        this._hover = null;        // ms under the pointer, or null
        this._fc = null;           // the hourly sun forecast { iso: Wh }; null = not read yet
        this._stats = null;        // measured sun, [{ t, w }] per hour
        this._priceStats = null;   // what the tariff read, [{ t, p }] per hour
        this._flowStats = null;    // (#1478) what was measured per hour: { battery_in, battery_out, grid, ev: { cid } }
        this._sunTimer = null;
        this._statTimer = null;
        this._range = readRange();
        this._w = 720;
        this._hostW = 0;
        this._ro = null;
        this._m = null;
        this._records = null;      // null = not loaded yet
        this._chip = '';           // '' = all devices
        this._fold = false;
        this._logError = false;
        this._loading = false;
        this._logTimer = null;
        this._local = {};          // device id → {action, until}, until the next plan
        this._localStamp = '';
    }

    connectedCallback() {
        super.connectedCallback();
        if (typeof ResizeObserver !== 'undefined' && !this._ro) {
            this._ro = new ResizeObserver((entries) => {
                const w = Math.floor(entries[0]?.contentRect?.width || 0);
                if (w > 0 && w !== this._hostW) {
                    this._hostW = w;
                    // the app frame pads 8 px, the card 16 px, each side
                    this._w = Math.max(240, Math.min(w, 1180) - 48);
                }
            });
            this._ro.observe(this);
        }
        this._stopLog();
        this._loadLog();
        this._logTimer = setInterval(() => this._loadLog(), LOG_REFRESH_MS);
        this._loadSun();
        this._loadStats();
        this._sunTimer = setInterval(() => this._loadSun(), SUN_REFRESH_MS);
        this._statTimer = setInterval(() => this._loadStats(), STATS_REFRESH_MS);
    }

    disconnectedCallback() {
        if (this._ro) { this._ro.disconnect(); this._ro = null; }
        this._stopLog();
        clearInterval(this._sunTimer); clearInterval(this._statTimer);
        this._sunTimer = null; this._statTimer = null;
        super.disconnectedCallback();
    }

    set hass(hass) {
        super.hass = hass;
        if (hass && this._records === null) this._loadLog();
        if (hass && this._fc === null) this._loadSun();
        if (hass && this._stats === null) this._loadStats();
    }
    get hass() { return this._hass; }

    /** (#1527) the kWh the panels made today: Home Assistant's solar counter, the figure Now and Insights show. */
    _energyNeeds() { return { span: 'day' }; }

    _watchIds() {
        const per = this._chargers.flatMap((cid) => [`select.sem_charger_${cid}_charge_mode`, `time.sem_charger_${cid}_target_time`]);
        return [...super._watchIds(), ...IDS, ...per];
    }

    // ── the decision log ──
    _stopLog() {
        if (this._logTimer) { clearInterval(this._logTimer); this._logTimer = null; }
    }

    async _loadLog() {
        if (this._loading || !this._hass?.callWS) return;
        this._loading = true;
        try {
            const res = await this._hass.callWS({ type: WS_DECISION_LOG });
            this._records = Array.isArray(res?.records) ? res.records : [];
            this._logError = false;
        } catch (_err) {
            if (this._records === null) this._records = [];
            this._logError = true;
        } finally {
            this._loading = false;
        }
    }

    // ── the sun: forecast by the hour, and what it made ──
    async _loadSun() {
        if (this._sunBusy || !this._hass?.callWS) return;
        this._sunBusy = true;
        try {
            const r = await this._hass.callWS({ type: WS_SOLAR_FORECAST });
            this._fc = r && typeof r.wh_hours === 'object' && r.wh_hours ? r.wh_hours : {};
        } catch (_err) {
            this._fc = {};
        } finally {
            this._sunBusy = false;
        }
    }

    async _loadStats() {
        if (this._statBusy || !this._hass?.callWS) return;
        this._statBusy = true;
        try {
            const tz = this._hass.config?.time_zone;
            const now = Date.now();
            const from = Math.min(chartWindow(now, 'today', tz).start, chartWindow(now, 'next', tz).start);
            // (#1478) the past hours of the plan rows: battery in and out, grid import, each charger
            const flow = { battery_in: 'sensor.sem_battery_charge_power', battery_out: 'sensor.sem_battery_discharge_power', grid: 'sensor.sem_grid_import_power' };
            const evIds = Object.fromEntries(this._chargers.map((cid) => [cid, `sensor.sem_charger_${cid}_power`]));
            const r = await this._hass.callWS({ type: 'recorder/statistics_during_period', start_time: new Date(from).toISOString(),
                statistic_ids: ['sensor.sem_solar_power', 'sensor.sem_tariff_current_import_rate', ...Object.values(flow), ...Object.values(evIds)],
                period: 'hour', types: ['mean', 'min', 'max'], units: { power: 'W' } });
            const at = (x) => (typeof x.start === 'number' ? x.start : Date.parse(x.start));
            // min and max tell a measured hour from one HA filled while it was off (heldHour)
            const means = (id) => (Array.isArray(r?.[id]) ? r[id] : []).map((x) => ({ t: at(x), w: x.mean, min: x.min, max: x.max }));
            this._stats = means('sensor.sem_solar_power');
            const prices = Array.isArray(r?.['sensor.sem_tariff_current_import_rate']) ? r['sensor.sem_tariff_current_import_rate'] : [];
            this._priceStats = prices.map((x) => ({ t: at(x), p: x.mean }));
            this._flowStats = { ...Object.fromEntries(Object.entries(flow).map(([k, id]) => [k, means(id)])),
                ev: Object.fromEntries(Object.entries(evIds).map(([cid, id]) => [cid, means(id)])) };
        } catch (_err) {
            this._stats = [];
        } finally {
            this._statBusy = false;
        }
    }

    // ── models ──
    /** (#1321) the plan with a block for every demand that names hours: one list for every part of the screen */
    _plan() { return effectivePlan(this._attrs('sensor.sem_energy_plan')); }

    _devices() { return this._attrs('sensor.sem_controllable_devices_count').devices || {}; }

    /** A plan note in words; "no price" notes say from when (the last hour the tariff prices). */
    _noteText(d) {
        const up = this._attrs('sensor.sem_tariff_current_import_rate').upcoming;
        const ts = (Array.isArray(up) ? up : []).map((u) => Date.parse(u?.t)).filter(Number.isFinite).sort((a, b) => a - b);
        const step = ts.length > 1 ? Math.min(...ts.slice(1).map((x, i) => x - ts[i]).filter((g) => g > 0), 36e5) : 36e5;
        const until = ts.length ? this._clockDay(ts[ts.length - 1] + step) : '';
        return planNoteText(d, (k) => this._t(k), { until });
    }

    _loads() {
        return Object.entries(this._devices()).map(([id, info]) => ({ id, name: this._loadName(id, info) }));
    }

    _model() {
        return laneModel({
            now: new Date(), plan: this._plan(),
            chargers: this._chargers.map((cid) => ({ id: cid, name: this._chargerName(cid) })),
            loads: this._loads(),
            nightStart: this._str('sensor.sem_night_start_time'), nightEnd: this._str('sensor.sem_night_end_time'),
            forecastTomorrowKwh: this._num('sensor.sem_forecast_tomorrow_kwh'),
            forecastTodayKwh: this._num('sensor.sem_forecast_today_kwh'),
            noteText: (d) => this._noteText(d),
            tz: this._hass?.config?.time_zone,
        });
    }

    /** The earliest charger Charge-by time, 'HH:MM', or ''. */
    _departure() {
        const times = this._chargers.map((cid) => (this._str(`time.sem_charger_${cid}_target_time`) || '').slice(0, 5)).filter((t) => /^\d{2}:\d{2}$/.test(t)).sort();
        return times[0] || '';
    }

    _rowLabel(r, lane = false) {
        if (r.kind === 'ev' && !r.label) {
            // two unnamed cars must not read the same: number them in row order
            const evs = (this._lastRows || []).filter((x) => x.kind === 'ev');
            const i = evs.indexOf(r);
            return evs.length > 1 && i >= 0 ? `${this._t('next_src_car')} ${i + 1}` : this._t('next_src_car');
        }
        // a lane label is narrow: the Keep at target stays in the tooltip and the rows
        if (r.kind === 'ev' || r.kind === 'load') return (r.label || this._t('next_lane_load')) + (lane ? '' : this._toKeep(r.keepOf));
        return this._t({ battery_in: 'next_src_battery', battery_out: 'next_row_to_house', grid: 'next_row_from_grid' }[r.kind]);
    }

    /** (#1321) " · to 52 °C" for a heater's Keep at run, '' otherwise. */
    _toKeep(deviceId) {
        const keep = deviceId ? this._devices()[deviceId]?.comfort?.keep_c : null;
        return keep == null || !Number.isFinite(Number(keep)) ? '' : ' · ' + this._tf('next_plan_to_keep', { keep: this._temp(keep) });
    }

    /** (#1321) Heaters below their start line with no hour in the plan. */
    _cold(plan) {
        // (#1406) the plan's end, also when the sensor dropped the slots; one
        // that has passed names no time. Plain HH:MM: the sentence has its own
        // word before {time}, so "before tomorrow 07:00" breaks in some languages.
        const now = Date.now();
        const end = planEndMs(plan);
        const time = end > now ? this._hhmm(new Date(end)) : '';
        return coldHeaters(this._devices(), plan.blocks, now)
            .map((h) => ({ ...h, keep: this._temp(h.keepC), time }));
    }

    /** (#1321) The battery is charging this minute (SEM: + is charging); true when nothing is read. */
    _chargingNow() {
        const w = this._powerW('sensor.sem_battery_power');
        return w === null || w > 50;   // no reading: claim nothing
    }

    /** (#1321) A battery charge that should be running now, while the battery is not charging: say "planned". */
    _chargeIsLate(s, e) {
        const now = Date.now();
        return Number.isFinite(s) && s <= now && now < e && !this._chargingNow();
    }

    _rowName(r, s, e) {
        if (r.kind === 'ev' || r.kind === 'load') return this._rowLabel(r);
        if (r.kind === 'battery_in' && this._chargeIsLate(s, e)) return this._t('next_battery_charge_planned');
        return this._t({ battery_in: 'next_battery_charging', battery_out: 'next_battery_to_house', grid: 'next_house_from_grid' }[r.kind]);
    }

    /** (#1478) A measured hour in words: "Battery charged 1.3 kWh", "Bought from the grid 2.6 kWh". */
    _measuredText(r, kwh) {
        const key = { battery_in: 'next_meas_battery_in', battery_out: 'next_meas_battery_out', grid: 'next_meas_grid', ev: 'next_meas_ev' }[r.kind];
        return this._tf(key, { kwh: this._fmt(kwh, 1), name: r.kind === 'ev' ? this._rowLabel(r) : '' });
    }

    /** The plan's why codes as sentences; the raw log text never shows. */
    _whyCodes(plan) {
        return (Array.isArray(plan?.why_codes) ? plan.why_codes : [])
            .map((c) => { const k = 'energy_plan_whyc_' + c; const v = this._t(k); return v && v !== k ? v : ''; })
            .filter(Boolean).join(' · ');
    }

    /** The not_scheduled entry's machine why, as a sentence. */
    _whyText(n) {
        const code = n?.why || n?.reason || '';
        const key = 'energy_plan_why_' + code;
        const said = this._t(key);
        // (#1354) never a bare engine code on screen
        return said && said !== key ? said : (this._noteText(n) || '');
    }

    /** (#1321) The planner's own why for the tapped block, in words; '' when none. */
    _blockWhy(fb, plan) {
        const blocks = Array.isArray(plan?.blocks) ? plan.blocks : [];
        const b = blocks.filter((x) => x && x.reason && Date.parse(x.start) < fb.e && Date.parse(x.end) > fb.s
            && (x.id === fb.row.key || (fb.row.kind === 'battery_in' && String(x.id || '').includes('battery'))))
            .sort((p, q) => Date.parse(p.start) - Date.parse(q.start))[0];
        if (!b) return '';
        const late = fb.row.kind === 'battery_in' && b.reason === 'solar' && this._chargeIsLate(fb.s, fb.e);
        return late ? this._t('next_reason_solar_later') : this._reasonText(b.reason, b.reason_params);
    }

    /** (#1321) One reason per block: with several, each says which hours it covers. */
    _blockReasons(reasons) {
        const many = reasons.length > 1;
        return reasons.map((r) => {
            const late = r.reason === 'solar' && (r.runs || []).some((x) => this._chargeIsLate(x.s, x.e));
            const text = late ? this._t('next_reason_solar_later') : this._reasonText(r.reason, r.params);
            const when = many && r.runs && r.runs.length ? runsText(r.runs, (a, b) => this._winText(a, b)) : '';
            return text ? (when ? `${when}: ${text}` : text) : '';
        }).filter(Boolean).join(' · ');
    }

    _oneRate() { return tariffKind(this._hass?.states) === 'flat'; }

    /** A block's reason code in words, '' when the code has no text. */
    _reasonText(reason, params) {
        // (#1321) one rate all day: no hour is cheaper, so "Cheapest hours" would
        // contradict the header's "One rate, so no waiting for cheap hours"
        if (reason === 'cheapest_hours' && this._oneRate()) reason = 'one_rate';
        const key = 'next_reason_' + reason;
        const text = this._t(key);
        if (!reason || !text || text === key) return '';
        const p = params || {};
        const time = p.deadline ? this._hhmm(p.deadline) : '';
        if (text.includes('{time}') && !time) return '';
        const said = this._tf(key, { time });
        const price = Number(p.price);
        return p.price !== undefined && p.price !== null && Number.isFinite(price)
            ? `${said} · ${this._tf('next_tip_price', { price: this._price(price), cur: this._currency() })}` : said;
    }

    // ── why this plan ──
    /** (#1321) One visible line per planned device: what, when, why. */
    _whySec(plan) {
        const t = (k) => this._t(k);
        const lines = whyLines(plan, Date.now(), undefined, this._attrs('sensor.sem_tariff_current_import_rate').upcoming);
        if (!lines.length) return nothing;
        const devices = this._devices();
        const rows = lines.map((l) => {
            const name = planIdName(l.id, {
                charger: (cid) => this._chargerName(cid), load: (k) => (devices[k] ? this._loadName(k, devices[k]) : undefined),
                battery: () => t('next_src_battery'), label: () => l.label,
            });
            const kind = l.id.startsWith('ev:') ? 'ev' : l.id.includes('battery') ? 'battery_in' : 'load';
            const win = !l.start ? '' : (l.runs && l.runs.length ? runsText(l.runs, (a, b) => this._winText(a, b)) : this._winText(Date.parse(l.start), Date.parse(l.end)));
            const when = l.start ? `${win}${l.kwh > 0.05 ? ' · ' + this._kwh(l.kwh) : ''}` : t('next_not_scheduled');
            const why = l.reasons && l.reasons.length ? this._blockReasons(l.reasons)
                : l.code ? this._planWhyText(l.code, l.params, l.runs)
                : l.why ? this._whyText({ why: l.why }) : this._reasonText(l.reason, l.params);
            return html`<div class="row" style="--c:${KIND_COLOR[kind] || C.home}"><div class="k">${this._icon(KIND_ICON[kind] || 'mdi:power-plug')}
                <span class="t"><b>${name}</b> · ${when}${why ? html`<br><span class="sm muted">${why}</span>` : nothing}</span></div></div>`;
        });
        return this._sec(t('next_why_plan'), html`<div class="rows">${rows}</div>`);
    }

    /** (#755, #800) What last night's record shows: one sentence per demand, the battery, the sun. */
    _reviewSec() {
        const t = (k) => this._t(k);
        const say = (key, params) => { const v = this._tf(key, params); return v && v !== key ? v : ''; };
        const clock = (ms) => this._hhmm(new Date(ms));
        const rows = reviewRows(this._plan().review, say, clock);
        if (!rows.length) return nothing;
        const devices = this._devices();
        const look = { ev: [KIND_ICON.ev, KIND_COLOR.ev], load: [KIND_ICON.load, KIND_COLOR.load],
                       battery: ['mdi:battery-arrow-down', C.battery_out], sun: ['mdi:solar-power-variant', C.solar],
                       batteryplan: ['mdi:battery-charging', C.battery_in], heater: ['mdi:water-boiler', C.home] };
        const name = (r) => (r.kind === 'sun' ? '' : (r.kind === 'battery' || r.kind === 'batteryplan') ? t('next_src_battery') : planIdName(r.id || '', {
            charger: (cid) => this._chargerName(cid), load: (k) => (devices[k] ? this._loadName(k, devices[k]) : undefined), label: () => r.label }));
        return this._sec(t('energy_plan_review_title'), html`<div class="rows">${rows.map((r) => html`<div class="row" style="--c:${look[r.kind][1]}"><div class="k">${this._icon(look[r.kind][0])}
            <span class="t">${name(r) ? html`<b>${name(r)}</b> · ` : nothing}${r.text}</span></div></div>`)}</div>`);
    }

    /** (#1321) The engine's `why` code in words: `plan_why_<code>`, times as HH:MM. */
    _planWhyText(code, params = {}, runs = null) {
        const key = `plan_why_${code}`;
        const p = params || {};
        // (#1321) the window starts at the first run still ahead: a past run is not part of it
        const first = runs && runs.length ? runs[0].s : null, last = runs && runs.length ? runs[runs.length - 1].e : null;
        const vars = {
            from: first !== null ? this._hhmm(new Date(first)) : p.from ? this._hhmm(p.from) : '',
            to: last !== null ? this._hhmm(new Date(last)) : p.to ? this._hhmm(p.to) : '',
            price: Number.isFinite(Number(p.price)) && p.price !== null && p.price !== ''
                ? `${this._price(p.price)} ${this._currency()}/kWh` : '',
            // (#1081) a heat pump planned on the price of heat: its mean COP
            cop: Number.isFinite(Number(p.cop)) && p.cop !== null && p.cop !== ''
                ? this._fmt(Number(p.cop), 1) : '',
        };
        // (#1321) one rate: no price was ever a reason to wait, so the short-window text must not claim time ran out
        const flatKey = code === 'short_window' && tariffKind(this._hass?.states) === 'flat' ? 'plan_why_one_rate' : key;
        // (#1321) two runs: name both, never the span between them
        const spanned = runs && runs.length > 1 ? this._t(flatKey).replace(/\{from\}\s*[–-]\s*\{to\}/, runsText(runs, (a, b) => `${this._hhmm(new Date(a))}–${this._hhmm(new Date(b))}`)) : null;
        const text = spanned && spanned !== this._t(flatKey) ? fill(spanned, vars, (k) => this._t(k)) : this._tf(flatKey, vars);
        return text && text !== flatKey ? text : '';
    }

    _focusReason(fb, plan) {
        if (fb.provisional) return this._t('next_provisional_reason');
        const hours = (fb.e - fb.s) / 3.6e6;
        const kw = this._fmt(hours > 0 ? fb.kwh / hours : 0, 1);
        const kind = fb.row.kind;
        const why = kind === 'ev' || kind === 'load' || kind === 'battery_in' ? this._blockWhy(fb, plan) : '';
        if (why) return why;
        if (kind === 'battery_in') return this._whyCodes(plan) || this._tf('next_reason_battery_charge', { kw });
        if (kind === 'battery_out') return this._t('next_reason_battery_house');
        // (#1566) the running block names why the battery is kept: a kept battery still helps under the peak limit
        if (kind === 'grid') return (fb.run && keptNowReason(this._hass?.states, (k) => this._t(k))) || this._t('next_reason_house_grid');
        const demands = Array.isArray(plan.demands) ? plan.demands : [];
        const d = demands.find((x) => x.id === fb.row.key);
        if (d?.note || d?.notes) return this._noteText(d) || '';
        if (d?.status) return this._tCode('next_status_', d.status);
        return this._tf(kind === 'ev' ? 'next_reason_ev_block' : 'next_reason_load_block', { kw, status: '', note: '' }).replace(/\s+/g, ' ').trim();
    }

    _chartData(plan) {
        const tz = this._hass?.config?.time_zone;
        const now = Date.now();
        const win = chartWindow(now, this._range, tz);
        const sun = sunModel({ win, nowMs: now, actual: this._stats || [], forecast: this._fc || {}, liveW: this._powerW('sensor.sem_solar_power') });
        const tar = this._attrs('sensor.sem_tariff_current_import_rate');
        const price = priceModel({ win, tz, nowMs: now, upcoming: tar.upcoming, slots: plan.slots, rates: tar.rate_steps, schedule: tar.schedule_today, past: this._priceStats || [],
            isDynamic: tar.is_dynamic, level: tar.price_level || this._str('sensor.sem_tariff_price_level'), todayAvg: tar.today_avg });
        const names = {
            charger: (cid) => (this._chargers.includes(cid) ? this._chargerName(cid) : ''),
            load: (id) => this._devices()[id] ? this._loadName(id, this._devices()[id]) : undefined,
            battery: () => this._t('next_src_battery'),
            label: (pid) => [...(plan.demands || []), ...(plan.not_scheduled || [])].find((x) => x && x.id === pid)?.label,
        };
        // (#1478) past hours show what was measured, next to what was planned
        const rows = withMeasured(planRows({ win, nowMs: now, plan, names }),
            measuredHours({ win, nowMs: now, stats: this._flowStats }), names);
        this._lastRows = rows;
        return { tz, now, win, sun, price, rows };
    }

    /**
     * (#1321) The peak's bubble says whose day it is, so one number carries one label on every screen.
     * (#1458) "kWh today" is what the panels made, as on Now and Insights: the forecast has its
     * own word. It said today's forecast as "kWh today", 10.0 where Now said 11.4. Tomorrow
     * has only a forecast, and its day says so. The made figure uses Now's own words
     * (next_kwh_today). A chip wider than `maxW` keeps the made half: a phone's lane is narrow.
     */
    _sunChip(d, pk, maxW = Infinity) {
        const off = dayOffset((pk.s + pk.e) / 2, +new Date(d.now), this._hass?.config?.time_zone);
        const some = (v) => v !== null && v > 0.05;
        if (off === 0) {
            const made = this._et('solar'), fc = this._num('sensor.sem_forecast_today_kwh');
            const said = [made !== null ? this._tf('next_kwh_today', { kwh: this._fmt(made, 1) }) : '',
                some(fc) ? this._tf('next_chip_forecast_kwh', { kwh: this._fmt(fc, 1) }) : ''].filter(Boolean);
            const both = said.join(' · ');
            if (said.length > 1 && chipWidth(both, this) > maxW) return said[0];
            if (said.length) return both;
        }
        const sensor = off === 1 ? this._num('sensor.sem_forecast_tomorrow_kwh') : null;
        const kwh = some(sensor) ? sensor : d.sun.totalKwh;
        if (!(kwh > 0.05)) return '';
        // the lane's own sum holds measured hours and forecast ones: only tomorrow's is one kind
        return off === 1 ? this._tf('next_chip_sun_day', { kwh: this._fmt(kwh, 1), day: this._t('next_when_tomorrow') }) : `${this._fmt(kwh, 1)} kWh`;
    }

    /** The visible day's forecast total, when no hourly forecast exists. */
    _sunFallbackKwh(d) {
        // (#1467) the home's hour, not the browser's
        const tomorrow = this._range === 'tomorrow' || (this._range === 'next' && Number(this._hhmm(new Date(d.now)).slice(0, 2)) >= 12);
        return this._num(tomorrow ? 'sensor.sem_forecast_tomorrow_kwh' : 'sensor.sem_forecast_today_kwh');
    }

    /**
     * (#1458) Today's sun row, as the reporter asked: what was made so far at the left of today's sun,
     * in Now's own words ("kWh today"), and the day's total (made + the forecast for the rest of
     * today) at its end. The same two sensors
     * as Now's "made today" and "still to come today". No forecast for the rest of today: only
     * the made half, never a total that guesses. The sun done for today, or nothing made known:
     * null, and the peak chip says what it said before (the made figure, the forecast by its word).
     * → { left, right, leftX, rightX } (right may be null) or null
     */
    _sunTodayChips(d, X) {
        const made = this._et('solar');
        if (made === null) return null;
        const tz = this._hass?.config?.time_zone, now = +new Date(d.now);
        const today = d.sun.points.filter((p) => p.kw > 0 && dayOffset((p.s + p.e) / 2, now, tz) === 0);
        if (!today.length) return null;
        const rem = this._num('sensor.sem_forecast_remaining_today_kwh');
        const madeTxt = this._fmt(made, 1);
        // the sun is done for today: the made figure is the day's, and the peak chip says it
        if ((rem !== null && rem < 0.05) || now >= today[today.length - 1].e) return null;
        return {
            left: this._tf('next_kwh_today', { kwh: madeTxt }),
            right: rem === null ? null : this._tf('next_sun_by_evening', { kwh: this._fmt(made + rem, 1) }),
            leftX: X(today[0].s), rightX: X(today[today.length - 1].e),
        };
    }

    _svgChip(x, y, text, fill, fg, minX, maxX, avoidX = null) {
        // (#1321) the chip's width from the real text width: a per-letter guess
        // was too narrow for bold digits and ran a chip into the card's edge
        const w = chipWidth(text, this);
        const right = maxX - w - 2;
        let cx = Math.max(minX, Math.min(right, x - w / 2));
        // (#1321) never across the now line: the label moves to its right
        if (avoidX !== null && cx - 2 <= avoidX && avoidX <= cx + w + 2) cx = Math.min(right, avoidX + 6);
        return svg`<rect x="${cx}" y="${y}" width="${w}" height="18" rx="9" fill="${fill}"></rect>
            <text x="${cx + w / 2}" y="${y + 12.5}" text-anchor="middle" font-size="10.5" font-weight="700" fill="${fg}">${text}</text>`;
    }

    _chartLayout(d) {
        const narrow = (this._w || 720) < 520;
        const LBL = narrow ? 26 : 112;
        const W = Math.max(160, (this._w || 720) - LBL);
        // room on top for the now label (y 4–18) and the sun total chip (y 22–40)
        // (#1321) the price lane is 74 px tall: a 15-minute tariff moves in
        // small steps that a 50 px lane flattened into one line
        const sun = [46, 94], price = [116, 190];
        const planY = 212, rowH = 26;
        const planEnd = planY + Math.max(1, d.rows.length) * rowH;
        const axisY = planEnd + 16;
        return { narrow, LBL, W, sun, price, planY, rowH, planEnd, axisY, H: axisY + 22 };
    }

    _chartSvg(d, plan) {
        const lay = this._chartLayout(d);
        const { W, sun: [sy0, sy1], price: [py0, py1], planY, rowH, planEnd, axisY, H } = lay;
        const span = d.win.end - d.win.start;
        const X = (ms) => Math.max(0, Math.min(W, (ms - d.win.start) / span * W));
        const cur = this._currency();
        const parts = [];
        const gid = 'pc' + Math.round(W);
        parts.push(svg`<defs>
            <linearGradient id="${gid}s" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${C.solar}" stop-opacity=".55"></stop><stop offset="1" stop-color="${C.solar}" stop-opacity=".04"></stop></linearGradient>
            <linearGradient id="${gid}f" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${C.solar}" stop-opacity=".28"></stop><stop offset="1" stop-color="${C.solar}" stop-opacity=".02"></stop></linearGradient>
            <linearGradient id="${gid}p" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${C.grid}" stop-opacity=".35"></stop><stop offset="1" stop-color="${C.grid}" stop-opacity="0"></stop></linearGradient>
            <pattern id="${gid}h" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="6" stroke="var(--n-line)" stroke-width="3"></line></pattern>
        </defs>`);
        // sun lane
        parts.push(svg`<line x1="0" x2="${W}" y1="${sy1}" y2="${sy1}" stroke="var(--n-line)"></line>`);
        if (d.sun.points.length) {
            const max = Math.max(...d.sun.points.map((p) => p.kw), 0.1) * 1.15;
            const SY = (kw) => sy1 - (sy1 - sy0) * kw / max;
            for (const actual of [true, false]) {
                let line = '', area = '';
                for (const run of sunRuns(d.sun.points, X, SY).filter((r) => r.actual === actual)) {
                    const curve = smoothPath(run.xy);
                    line += (line ? ' ' : '') + curve;
                    area += (area ? ' ' : '') + curve + ` L${run.xy[run.xy.length - 1][0]} ${sy1} L${run.xy[0][0]} ${sy1} Z`;
                }
                if (!line) continue;
                parts.push(svg`<path d="${area}" fill="url(#${gid}${actual ? 's' : 'f'})"></path>
                    <path d="${line}" fill="none" stroke="${C.solar}" stroke-width="2" stroke-linejoin="round" stroke-dasharray="${actual ? nothing : '4 3'}"></path>`);
            }
            const pk = d.sun.peak;
            // (#1458) the chip may take 60 % of the lane, so it can still move off the now line
            const nowX = Number.isFinite(d.now) ? X(d.now) : null;
            const onSun = 'var(--sem-on-energy, #10161c)';
            const peakToday = pk && dayOffset((pk.s + pk.e) / 2, +new Date(d.now), this._hass?.config?.time_zone) === 0;
            const two = peakToday ? this._sunTodayChips(d, X) : null;
            // (#1458) made so far ends where today's sun starts, the day's total starts where it ends:
            // the sun hump between them. Two chips that would touch become one at the peak.
            const lw = two?.left ? chipWidth(two.left, this) : 0, rw = two?.right ? chipWidth(two.right, this) : 0;
            // both chips keep the same inner margin from the plot's edges (a phone's plot ends at the card)
            const M = SUN_CHIP_MARGIN;
            const leftAt = two?.left ? Math.max(M, two.leftX - lw - 4) : 0;
            const rightAt = two?.right ? Math.min(W - rw - M, two.rightX + 4) : 0;
            const apart = two?.left && (!two.right || leftAt + lw + 8 <= rightAt);
            if (apart) {
                parts.push(this._svgChip(leftAt + lw / 2, sy0 - 24, two.left, C.solar, onSun, 0, W));
                if (two.right) parts.push(this._svgChip(rightAt + rw / 2, sy0 - 24, two.right, C.solar, onSun, 0, W));
            } else {
                const chip = two ? [two.left, two.right].filter(Boolean).join(' · ') : (pk && this._sunChip(d, pk, 0.6 * W));
                const fit = two && chipWidth(chip, this) > 0.9 * W ? two.left : chip;
                // the made-and-total chip keeps the same margin; the old peak chip keeps its own place
                if (fit) parts.push(two ? this._svgChip(X((pk.s + pk.e) / 2), sy0 - 24, fit, C.solar, onSun, M, W - M + 2, nowX)
                    : this._svgChip(X((pk.s + pk.e) / 2), sy0 - 24, fit, C.solar, onSun, 0, W, nowX));
            }
        } else {
            const kwh = this._sunFallbackKwh(d);
            const text = kwh !== null ? this._tf('next_chip_forecast_kwh', { kwh: this._fmt(kwh, 1) }) : this._t('next_sun_none');
            parts.push(svg`<text x="${W / 2}" y="${(sy0 + sy1) / 2 + 4}" text-anchor="middle" font-size="11" fill="${C.fg3}">${text}</text>`);
        }
        // price lane
        parts.push(svg`<line x1="0" x2="${W}" y1="${py1}" y2="${py1}" stroke="var(--n-line)"></line>`);
        const pm = d.price;
        if (pm.flat && pm.price !== null) {
            const y = (py0 + py1) / 2 + 6;
            parts.push(svg`<rect x="0" y="${y}" width="${W}" height="${py1 - y}" fill="url(#${gid}p)"></rect>
                <line x1="0" x2="${W}" y1="${y}" y2="${y}" stroke="${C.grid}" stroke-width="2"></line>`);
            parts.push(this._svgChip(W / 2, y - 26, this._tf('next_price_flat', { price: this._price(pm.price), cur }), 'var(--n-fg)', 'var(--n-card)', 0, W));
        } else if (pm.steps.length) {
            // (#1390) Scaled from the lower of 0 and the cheapest price, filled
            // to the zero line: a price below zero is drawn below it, not
            // upside down (and a top price of 0 does not divide by 0).
            // (#1321) With every price above zero the scale starts a little
            // below the cheapest one, not at 0: 0.15 against 0.25 is the
            // difference that matters, and from 0 it was a flat line. The
            // labels and the tooltip still give the real prices.
            const rise = pm.max - pm.min;
            const bottom = pm.min < 0 ? pm.min : (rise > 0 ? Math.max(0, pm.min - rise * 0.6) : 0);
            const span = (Math.max(0, pm.max) - bottom) * 1.12 || 1;
            const PY = (v) => py1 - (py1 - py0 - 4) * (v - bottom) / span;
            const base = PY(Math.max(0, bottom));
            let line = '', area = '';
            let prev = null;
            for (const st of pm.steps) {
                const x0 = X(st.s), x1 = X(st.e), y = PY(st.p);
                if (!prev || prev.e !== st.s) { line += `${line ? ' ' : ''}M${x0} ${y}`; if (prev) area += ` L${X(prev.e)} ${base} Z`; area += `${area ? ' ' : ''}M${x0} ${base} L${x0} ${y}`; }
                else line += ` L${x0} ${y}`;
                line += ` L${x1} ${y}`; area += ` L${x0} ${y} L${x1} ${y}`;
                prev = st;
            }
            area += ` L${X(prev.e)} ${base} Z`;
            parts.push(svg`<path d="${area}" fill="url(#${gid}p)"></path><path d="${line}" fill="none" stroke="${C.grid}" stroke-width="2" stroke-linejoin="round"></path>`);
            const knownW = X(pm.steps[pm.steps.length - 1].e) - X(pm.steps[0].s);
            const lo = pm.steps.find((st) => st.p === pm.min), hi = pm.steps.find((st) => st.p === pm.max);
            if (pm.avg !== null && knownW > 140) {
                const ay = PY(pm.avg);
                const ax0 = X(pm.steps[0].s), ax1 = X(pm.steps[pm.steps.length - 1].e);
                // (#1321) the label goes to the end further from the min and max
                // labels, on a card-coloured halo so the price line never runs
                // through it
                const chipX = [hi, lo].filter(Boolean).map((st) => X((st.s + st.e) / 2));
                const far = (x) => Math.min(...chipX.map((c) => Math.abs(c - x)), Infinity);
                const atStart = far(ax0) > far(ax1);
                parts.push(svg`<line x1="${ax0}" x2="${ax1}" y1="${ay}" y2="${ay}" stroke="${C.fg3}" stroke-dasharray="3 4"></line>
                    <text class="avg" x="${atStart ? ax0 + 4 : ax1 - 4}" y="${ay - 5}" text-anchor="${atStart ? 'start' : 'end'}" font-size="10" fill="${C.fg3}" stroke="var(--n-card)" stroke-width="3" stroke-linejoin="round" paint-order="stroke">${this._tf('next_price_avg', { price: this._price(pm.avg) })}</text>`);
            }
            if (hi && knownW > 60) parts.push(this._svgChip(X((hi.s + hi.e) / 2), PY(hi.p) - 22, this._fmt(hi.p, 2), 'var(--n-fg)', 'var(--n-card)', 0, W));
            if (lo && lo !== hi && knownW > 140) parts.push(this._svgChip(X((lo.s + lo.e) / 2), Math.min(py1 - 18, PY(lo.p) + 5), this._fmt(lo.p, 2), 'var(--n-fg)', 'var(--n-card)', 0, W));
            for (const g of pm.gaps) {
                const gx0 = X(g.s), gw = X(g.e) - gx0;
                if (gw < 2) continue;
                parts.push(svg`<rect x="${gx0}" y="${py0}" width="${gw}" height="${py1 - py0}" rx="6" fill="url(#${gid}h)"></rect>`);
                if (gw > 96 && g.e > d.now) {
                    // (#1321) the label stays inside the chart: centred in the gap, but
                    // never past the right edge (a phone cut it by a few pixels)
                    const label = this._t('next_prices_later');
                    const half = label.length * 10.5 * 0.29;
                    const cx = Math.min(gx0 + gw / 2, W - half - 4);
                    parts.push(svg`<text x="${cx}" y="${py1 - 10}" text-anchor="middle" font-size="10.5" fill="${C.fg3}">${label}</text>`);
                }
            }
        } else {
            parts.push(svg`<text x="${W / 2}" y="${(py0 + py1) / 2 + 4}" text-anchor="middle" font-size="11" fill="${C.fg3}">${this._t('next_prices_none')}</text>`);
        }
        // plan lane
        if (!d.rows.length) {
            parts.push(svg`<text x="${W / 2}" y="${planY + rowH / 2 + 4}" text-anchor="middle" font-size="11" fill="${C.fg3}">${this._t('next_plan_nothing_window')}</text>`);
        }
        d.rows.forEach((r, i) => {
            const y = planY + i * rowH;
            const color = KIND_COLOR[r.kind] || C.home;
            parts.push(svg`<line x1="0" x2="${W}" y1="${y + rowH / 2}" y2="${y + rowH / 2}" stroke="var(--n-line)"></line>`);
            for (const b of r.blocks) {
                const x0 = X(b.s), x1 = X(b.e), w = Math.max(3, x1 - x0 - 1.5);
                const key = r.key + ':' + b.s;
                const on = this._picked === key;
                const title = `${this._rowName(r, b.s, b.e)} · ${this._hhmm(new Date(b.s))} – ${this._hhmm(new Date(b.e))}${b.kwh > 0.05 ? ' · ' + this._kwh(b.kwh) : ''}`;
                const go = (e) => { e.stopPropagation(); this._picked = on ? null : key; };
                parts.push(svg`<g class="blk" tabindex="0" role="button" aria-label="${title}" @click=${go}
                        @keydown=${(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(e); } }}>
                    <rect x="${x0 + 0.75}" y="${y + 4}" width="${w}" height="${rowH - 8}" rx="${Math.min(7, w / 4)}" fill="${b.past ? 'none' : color}"
                        fill-opacity="${b.provisional ? 0.45 : 1}" stroke="${on ? 'var(--n-fg)' : (b.provisional || b.past ? color : 'none')}"
                        stroke-width="${on ? 2 : 1}" stroke-dasharray="${b.provisional || b.past ? '3 2' : nothing}"><title>${title}</title></rect>
                    ${b.kwh > 0.05 && w > 48 && !b.past ? svg`<text x="${x0 + 0.75 + w / 2}" y="${y + rowH / 2 + 4}" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--sem-on-energy, #10161c)" pointer-events="none">${this._fmt(b.kwh, 1)} kWh</text>` : nothing}
                </g>`);
            }
        });
        // past mask, now line, axis
        const nowIn = d.now >= d.win.start && d.now < d.win.end;
        if (nowIn) {
            const nx = X(d.now);
            parts.push(svg`<rect x="0" y="${sy0 - 4}" width="${nx}" height="${planEnd - sy0 + 4}" fill="var(--n-card)" opacity=".42" pointer-events="none"></rect>`);
            const right = nx > W - 70;
            parts.push(svg`<line x1="${nx}" x2="${nx}" y1="10" y2="${planEnd}" stroke="${C.accent}" stroke-width="2" stroke-linecap="round" pointer-events="none"></line>
                <circle cx="${nx}" cy="10" r="3.5" fill="${C.accent}"></circle>
                <text x="${right ? nx - 6 : nx + 6}" y="13.5" text-anchor="${right ? 'end' : 'start'}" font-size="10.5" font-weight="700" fill="${C.accent}">${this._t('next_now_marker')} ${this._hhmm(new Date(d.now))}</text>`);
        }
        // (#1478) what was measured, hour by hour, over the past mask: a bar as tall as the hour's
        // share of the row's biggest hour, so a 1.3 kWh charge stands out from 0.3 kWh of standby
        d.rows.forEach((r, i) => {
            if (!r.measured?.length) return;
            const y = planY + i * rowH, top = y + 4, full = rowH - 8;
            const most = Math.max(...r.measured.map((h) => h.kwh));
            const color = KIND_COLOR[r.kind] || C.home;
            for (const h of r.measured) {
                const x0 = X(h.s), w = Math.max(2, X(h.e) - x0 - 1.5), hh = Math.max(3, full * h.kwh / most);
                parts.push(svg`<rect x="${x0 + 0.75}" y="${top + full - hh}" width="${w}" height="${hh}" rx="2" fill="${color}" fill-opacity=".9"><title>${this._measuredText(r, h.kwh)} · ${this._hhmm(new Date(h.s))} – ${this._hhmm(new Date(h.e))}</title></rect>`);
            }
        });
        for (const tk of chartTicks(d.win, d.tz, lay.narrow ? 6 : 3)) {
            const tx = X(tk.t);
            const anchor = tx < 10 ? 'start' : tx > W - 10 ? 'end' : 'middle';
            parts.push(svg`<line x1="${tx}" x2="${tx}" y1="${planEnd}" y2="${planEnd + 4}" stroke="var(--n-line)"></line>
                <text x="${tx}" y="${axisY}" text-anchor="${anchor}" font-size="10" fill="${C.fg3}">${tk.label}</text>
                ${tk.midnight ? svg`<text x="${tx}" y="${axisY + 13}" text-anchor="${anchor}" font-size="9.5" fill="${C.fg3}">${this._t(this._range === 'today' ? 'next_today' : 'next_tomorrow').toLowerCase()}</text>` : nothing}`);
        }
        // hover layer and crosshair
        if (this._hover !== null && this._hover >= d.win.start && this._hover < d.win.end) {
            const hx = X(this._hover);
            parts.push(svg`<line x1="${hx}" x2="${hx}" y1="${sy0 - 6}" y2="${planEnd}" stroke="var(--n-fg)" stroke-width="1" opacity=".55" pointer-events="none"></line>`);
        }
        const pick = (e) => {
            const r = e.currentTarget.getBoundingClientRect();
            const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
            return d.win.start + f * span;
        };
        parts.push(svg`<rect x="0" y="0" width="${W}" height="${planY - 4}" fill="transparent"
            @pointermove=${(e) => { if (e.pointerType === 'mouse') this._hover = pick(e); }}
            @pointerleave=${(e) => { if (e.pointerType === 'mouse') this._hover = null; }}
            @click=${(e) => { const t = pick(e); this._hover = this._hover !== null && Math.abs(this._hover - t) < span / 48 ? null : t; }}></rect>`);
        return { lay, svg: svg`<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${this._t('next_price_and_plan')}">${parts}</svg>` };
    }

    _tooltip(d, lay) {
        if (this._hover === null || this._hover < d.win.start || this._hover >= d.win.end) return nothing;
        const t = this._hover;
        const p = priceAt(d.price, t);
        const sp = d.sun.points.find((x) => x.s <= t && t < x.e);
        // (#1478) a past hour says what was measured; its plan block would say the same twice
        const was = measuredAt(d.rows, t);
        const runs = runningAt(d.rows, t).filter((r) => !was.some((m) => m.row === r));
        const x = lay.LBL + (t - d.win.start) / (d.win.end - d.win.start) * lay.W;
        const left = Math.max(0, Math.min(lay.LBL + lay.W - 200, x + 10));
        return html`<div class="tip" style="left:${left}px;top:${lay.price[1] - 30}px">
            <div><b>${this._hhmm(new Date(t))}</b></div>
            <div>${p !== null ? this._tf('next_tip_price', { price: this._price(p), cur: this._currency() }) : this._t('next_tip_price_unknown')}</div>
            <div>${sp && sp.kwh > 0.005 ? this._tf(sp.actual ? 'next_tip_sun_made' : 'next_tip_sun_fc', { kwh: this._fmt(sp.kwh, 2) }) : this._t('next_tip_no_sun')}</div>
            ${was.map((m) => html`<div><i style="background:${KIND_COLOR[m.row.kind]}"></i>${this._measuredText(m.row, m.kwh)}</div>`)}
            ${runs.length ? runs.map((r) => html`<div><i style="background:${KIND_COLOR[r.kind]}"></i>${this._rowName(r)}</div>`) : (was.length ? nothing : html`<div class="dim">${this._t('next_tip_nothing_runs')}</div>`)}
        </div>`;
    }

    _labels(d, lay) {
        const lab = (y, icon, color, text, sub = '') => html`<div class="lab" style="top:${y}px;width:${lay.LBL - 6}px;--c:${color}" title="${text}">
            ${this._icon(icon)}${lay.narrow ? nothing : html`<span>${text}${sub ? html`<small>${sub}</small>` : nothing}</span>`}</div>`;
        return html`
            ${lab((lay.sun[0] + lay.sun[1]) / 2, 'mdi:white-balance-sunny', C.solar, this._t('next_lane_sun'))}
            ${lab((lay.price[0] + lay.price[1]) / 2, 'mdi:cash', C.fg3, this._t('next_lane_price'), `${this._currency()}/kWh`)}
            ${d.rows.map((r, i) => lab(lay.planY + i * lay.rowH + lay.rowH / 2, KIND_ICON[r.kind] || 'mdi:power-plug', KIND_COLOR[r.kind], this._rowLabel(r, true)))}`;
    }

    /** (#1321) "not everything fits" names who is short: "Sim Charger 2 gets 8.0 of 10.0 kWh". */
    _fitsNo(plan) {
        const low = shortfalls(plan, Date.now());
        if (!low.length) return this._t('next_fits_no');
        return low.map((x) => {
            const d = (plan.demands || []).find((y) => y.id === x.id);
            const name = x.id.startsWith('ev:') ? this._chargerName(x.id.slice(3)) : (d?.label || this._t('next_fits_no'));
            return this._tf('next_fits_short', { name, planned: this._fmt(x.planned, 1), needed: this._fmt(x.needed, 1) });
        }).join(', ');
    }

    /**
     * (#1377) Does SEM act on this plan? Two switches decide it: 'watch' (watch-only
     * on), 'acts' (watch-only off, plan switch on), 'off' (both off), or '' while
     * either reads neither on nor off — then no line says a state.
     */
    _actsState() {
        const watch = this._str('switch.sem_observer_mode');
        if (watch === 'on') return 'watch';
        if (watch !== 'off') return '';
        const plan = this._str('switch.sem_energy_plan_actuation');
        return plan === 'on' ? 'acts' : plan === 'off' ? 'off' : '';
    }

    _stripPills(plan) {
        const t = (k) => this._t(k);
        const out = [];
        if (plan.fits === true) out.push(this._pill(t('next_fits_yes'), 'ok', { icon: 'mdi:check' }));
        else if (plan.fits === false) out.push(this._pill(this._fitsNo(plan), 'warn'));
        if (plan.computed_at) out.push(this._pill(this._tf('next_made_at', { time: this._hhmm(plan.computed_at) })));
        const noSun = plan?.tomorrow?.provisional?.not_enough_sun;
        if (Array.isArray(noSun) && noSun.length) out.push(this._pill(t('next_tmrw_no_sun_car'), 'warn', { icon: 'mdi:weather-cloudy' }));
        if (this._range === 'tomorrow') {
            const tmw = plan.tomorrow;
            const prices = tmw ? ' · ' + t(tmw.prices === 'final' ? 'next_prices_final' : 'next_prices_pending') : '';
            out.push(this._pill(t('next_pill_provisional') + prices));
        } else if (plan.computed_at) {
            // (#1377) not applied is not "shadow": watch-only is off, so say it and offer the switch
            const off = !plan.actuation && !this._obs() && this._str('switch.sem_energy_plan_actuation') === 'off';
            if (off) {
                out.push(this._pill(t('energy_plan_off'), 'warn'));
                out.push(this._btn(t('energy_plan_turn_on'), () => this._toggleSwitch('switch.sem_energy_plan_actuation'), { small: true, primary: true }));
            } else if (this._obs()) {
                // (#1377) ``actuation`` follows the plan switch alone: watch-only
                // holds every write, so the pill says that, never "Live"
                out.push(this._pill(t('next_pill_observing')));
            } else {
                // (#1377) "Live" only while watch-only reads off, not while it is out
                const live = !!plan.actuation && this._str('switch.sem_observer_mode') === 'off';
                out.push(this._pill(live ? t('next_pill_live') : t('next_pill_shadow'), live ? 'ok' : ''));
            }
        }
        return out;
    }

    _stripSec(plan) {
        const t = (k) => this._t(k);
        const d = this._chartData(plan);
        const seg0 = () => this._seg([{ key: 'today', label: t('next_today') }, { key: 'next', label: t('next_range_next') }, { key: 'tomorrow', label: t('next_tomorrow') }],
            this._range, (k) => { this._range = k; this._picked = null; this._hover = null; writeRange(k); }, { small: true });
        // nothing to draw at all: say so, no empty clock
        if (!d.sun.points.length && !d.price.steps.length && d.price.price === null && !d.rows.length && this._sunFallbackKwh(d) === null) {
            return this._sec(t('next_price_and_plan'), html`<p class="help">${t('next_plan_none')}</p>`, { cls: 'span2', extra: seg0() });
        }
        const { lay, svg: chart } = this._chartSvg(d, plan);
        const fb = focusBlock(d.rows, d.now, this._picked);
        const seg = seg0();
        const body = html`
            <div class="pc" style="padding-left:${lay.LBL}px;height:${lay.H}px">${this._labels(d, lay)}${chart}${this._tooltip(d, lay)}</div>
            ${fb ? html`<div class="reason" style="--c:${KIND_COLOR[fb.row.kind] || C.home}">${this._icon(fb.run ? 'mdi:play-circle' : 'mdi:clock-outline')}
                    <div class="t"><b>${this._rowName(fb.row, fb.s, fb.e)}</b> · ${this._hhmm(new Date(fb.s))} – ${this._hhmm(new Date(fb.e))}${fb.kwh > 0.05 ? ' · ' + this._kwh(fb.kwh) : ''}
                    <div class="sm muted">${this._focusReason(fb, plan)}</div></div></div>` : nothing}
            <div class="btns" style="margin-top:10px">${this._stripPills(plan)}</div>`;
        return this._sec(t('next_price_and_plan'), body, { cls: 'span2', extra: seg });
    }

    // ── per device ──
    _windowOf(blocks, id) {
        // (#1321) a window that has ended is history, not a plan; two runs read as two windows
        const now = Date.now();
        return runsText(planRuns({ blocks }, (x) => x === id, now), (a, b) => this._winText(a, b, now));
    }

    _devRow(icon, color, name, rest, sub, btns, tip = '') {
        return html`<div class="row" style="--c:${color}" title=${tip || nothing}><div class="k">${this._icon(icon)}<span class="t"><b>${name}</b>${rest ? html` · ${rest}` : nothing}${sub ? html`<br><span class="sm muted">${sub}</span>` : nothing}</span></div>${btns.length ? html`<div class="btns">${btns}</div>` : nothing}</div>`;
    }

    _overrideOf(deviceId) {
        const ov = this._attrs('sensor.sem_charging_state').per_charger_plan_override || {};
        const rec = ov[deviceId] || this._local[deviceId] || null;
        return rec && rec.action ? { action: String(rec.action), until: String(rec.until || '') } : null;
    }

    _overrideText(ov) {
        const word = this._tCode('next_override_', ov.action);
        return ov.until ? this._tf('next_override_until', { action: word, time: ov.until }) : word;
    }

    _chargerRow(cid, plan, blocks, demands, notSched) {
        const t = (k) => this._t(k);
        const obs = this._obs();
        const id = `ev:${cid}`;
        const sel = `select.sem_charger_${cid}_charge_mode`;
        const mode = this._str(sel);
        const win = this._windowOf(blocks, id);
        const kwh = kwhAhead({ blocks }, (x) => x === id, Date.now());
        const d = demands.find((x) => x.id === id);
        const ns = notSched.find((x) => x.id === id);
        const bits = [];
        if (d?.note || d?.notes) bits.push(this._noteText(d) || '');
        else if (d?.status) bits.push(this._tCode('next_status_', d.status));
        else if (ns) bits.push(this._whyText(ns));
        else if (!win) bits.push(t('next_nothing_planned'));
        const ov = this._overrideOf(cid);
        if (ov) bits.push(this._overrideText(ov));
        const btns = [];
        const full = (ns?.why || ns?.reason) === 'car_full';
        // (#1321) no car plugged in: nothing to skip, start or push (a standing override can still be cleared)
        const noCar = this._str('binary_sensor.sem_charger_' + cid + '_connected') === 'off';
        if ((full || noCar) && !ov) {
            // a full car or an empty plug has nothing to skip or start
        } else if (ov) {
            btns.push(this._btn(t('next_back_to_plan'), () => this._overrideClear(cid), { small: true, disabled: obs }));
        } else {
            btns.push(this._btn(t('next_skip_tonight'), () => this._override(cid, 'skip', minutesToPlanEnd(plan, new Date(), 720, this._nightEnd()), plan), { small: true, disabled: obs }));
            // (#1381) one control: Now, until the plan's next block (the charger card sets another end)
            if (mode) btns.push(this._btn(t('next_charge_now'), () => this._selectOption(sel, 'now'), { small: true, primary: true, disabled: obs || mode === 'now' }));
        }
        // (#1321) the charge plan lives on the charger's Devices card: one tap there
        btns.push(this._btn(t('next_charge_plan'), () => this._openChargePlan(cid), { small: true, ghost: true, icon: 'mdi:pencil' }));
        const rest = win ? `${win}${kwh > 0.05 ? ' · ' + this._kwh(kwh) : ''}` : '';
        return this._devRow('mdi:car-electric', C.ev, this._chargerName(cid), rest, bits.join(' · '), btns);
    }

    _batteryRow(plan, blocks, demands, notSched = []) {
        const t = (k) => this._t(k);
        const obs = this._obs();
        // (#1408) by time: from the slots, or from the times the size trim keeps
        const runs = battHouseRuns(plan);
        const parts = [];
        const soc = this._num('sensor.sem_battery_soc');
        const line = soc === null ? '' : batteryNeedText((k, p) => this._tf(k, p), (k) => this._t(k), batteryFacts(this));
        if (line) parts.push(`${this._tf('next_batt_now_pct', { soc: Math.round(soc) })} ${line}`);
        const inWin = this._windowOf(blocks.filter((b) => /battery/.test(String(b.id)) && !String(b.id).startsWith('battery_out')).map((b) => ({ ...b, id: 'battery' })), 'battery');
        const late = blocks.some((b) => /battery/.test(String(b.id)) && !String(b.id).startsWith('battery_out') && this._chargeIsLate(Date.parse(b.start), Date.parse(b.end)));
        if (inWin) parts.push(`${t(late ? 'next_battery_charge_planned' : 'next_battery_charging')} ${inWin}`);
        if (runs.length) parts.push(`${t('next_to_house')} ${this._hhmm(new Date(runs[0].s))} – ${this._hhmm(new Date(runs[runs.length - 1].e))}`);
        const d = demands.find((x) => /battery/.test(String(x.id)));
        const arb = plan.arbitrage;
        // (#1367) a battery SEM cannot charge says so, instead of nothing
        const left = notSched.filter((n) => n && String(n.id).startsWith('battery'));
        const sub = left.length ? this._whyText(left[0])
            : d?.note || d?.notes ? (this._noteText(d) || '') : (this._whyCodes(plan) || (arb && arb.enabled ? arbReason(arb, t) : ''));
        const mode = this._str('select.sem_battery_mode');
        const options = this._attrs('select.sem_battery_mode').options || [];
        const btns = [];
        // A one-off force is an override to undo; any other mode is the user's standing choice.
        if (mode === 'force_charge' || mode === 'force_discharge') {
            if (options.includes('auto')) btns.push(this._btn(t('next_back_to_plan'), () => this._selectOption('select.sem_battery_mode', 'auto'), { small: true, disabled: obs }));
        } else if (mode && options.includes('force_discharge') && this._str('switch.sem_battery_may_export') !== 'off') {
            // (#1321) no Sell button while selling is off
            btns.push(this._btn(t('next_sell'), () => this._askFirst(t('next_sell'), () => this._selectOption('select.sem_battery_mode', 'force_discharge'), { body: t('next_confirm_sell') }), { small: true, disabled: obs }));
        }
        const modeText = mode && mode !== 'auto' ? this._tf('next_mode_now', { mode: codeText(t, 'battery_mode_', mode) }) : '';
        return this._devRow('mdi:home-battery', C.battery_out, t('next_src_battery'), parts.join(' · '), [sub, modeText].filter(Boolean).join(' · '), btns, plan.why ? String(plan.why) : '');
    }

    _loadRow(id, plan, blocks, demands, notSched) {
        const t = (k) => this._t(k);
        const obs = this._obs();
        const keepRun = id.startsWith('comfort:');
        const key = id.replace(/^(load|comfort):/, '');
        const d = demands.find((x) => x.id === id);
        const ns = notSched.find((x) => x.id === id);
        const name = planIdName(id, { load: (k) => this._devices()[k] ? this._loadName(k, this._devices()[k]) : undefined, label: () => d?.label || ns?.label }) + (keepRun ? this._toKeep(key) : '');
        const win = this._windowOf(blocks, id);
        const kwh = win ? kwhAhead({ blocks }, (x) => x === id, Date.now()) : Number(d?.planned_kwh) || 0;
        const bits = [];
        // (#1081) a device with no ask says why: the plan's own reason code
        const noAsk = win ? null : noAskKey(this._attrs('sensor.sem_energy_plan'), id, 'comfort:' + key, 'load:' + key);
        if (noAsk) bits.push(t(noAsk));
        else if (d?.note || d?.notes) bits.push(this._noteText(d) || '');
        else if (d?.status) bits.push(this._tCode('next_status_', d.status));
        else if (ns) bits.push(this._whyText(ns));
        const ov = this._overrideOf(key);
        if (ov) bits.push(this._overrideText(ov));
        const btns = [];
        // A load takes no one-off override: SEM acts on one only for a
        // charger or the battery (the service refuses any other id). A
        // stored one from before can still be cleared.
        if (ov) btns.push(this._btn(t('next_back_to_plan'), () => this._overrideClear(key), { small: true, disabled: obs }));
        const rest = win ? `${win}${kwh > 0.05 ? ' · ' + this._kwh(kwh) : ''}` : t('next_not_scheduled');
        return this._devRow('mdi:power-plug', C.home, name, rest, bits.join(' · '), btns);
    }

    _deviceSec(plan) {
        const t = (k) => this._t(k);
        const blocks = Array.isArray(plan.blocks) ? plan.blocks : [];
        const demands = Array.isArray(plan.demands) ? plan.demands : [];
        const notSched = Array.isArray(plan.not_scheduled) ? plan.not_scheduled : [];
        const rows = this._chargers.map((cid) => this._chargerRow(cid, plan, blocks, demands, notSched));
        const hasBattery = plan.has_battery !== false
            && (this._has('select.sem_battery_mode') || blocks.some((b) => String(b.id).startsWith('battery')) || battHouseRuns(plan).length > 0);
        if (hasBattery) rows.push(this._batteryRow(plan, blocks, demands, notSched));
        const loadIds = new Set();
        // (#1321) a heater's Keep at run (comfort:<id>) is listed like its run time
        const isLoad = (x) => String(x.id).startsWith('load:') || String(x.id).startsWith('comfort:');
        for (const d of demands) if (isLoad(d)) loadIds.add(String(d.id));
        for (const b of blocks) if (isLoad(b)) loadIds.add(String(b.id));
        for (const n of notSched) if (isLoad(n)) loadIds.add(String(n.id));
        // one row per heater: its Keep at run speaks for it, so a run-time
        // entry that only says "not scheduled" is dropped beside it
        const hasBlock = (id) => blocks.some((b) => String(b.id) === id);
        for (const id of [...loadIds]) {
            if (id.startsWith('load:') && !hasBlock(id) && loadIds.has('comfort:' + id.slice(5))) loadIds.delete(id);
        }
        for (const id of loadIds) rows.push(this._loadRow(id, plan, blocks, demands, notSched));
        // …and a heater that is below its line with no hour says so, not nothing
        for (const h of this._cold(plan)) {
            if (loadIds.has('comfort:' + h.id) || loadIds.has('load:' + h.id)) continue;
            rows.push(this._devRow('mdi:thermometer-alert', C.home, h.name,
                t('next_not_scheduled'),
                this._tf((h.cool ? 'hq_plan_above_no_hour' : 'hq_plan_below_no_hour') + (h.time ? '' : '_plain'), { name: h.name, keep: h.keep, time: h.time }), []));
        }
        if (!rows.length) return nothing;
        return this._sec(t('next_per_device'), html`<div class="rows">${rows}</div>
            <p class="help">${this._obs() ? t('next_observing_hint') : t('next_override_help')}</p>`);
    }

    /** (#1406) The night end the planner ends a new plan at, for an override pressed before a plan stands. */
    _nightEnd() { return { end: this._str('sensor.sem_night_end_time'), tz: this._hass?.config?.time_zone }; }

    async _override(deviceId, action, minutes, plan) {
        const mins = Math.max(1, Math.min(1440, Math.round(Number(minutes) || 60)));
        if (!await this._callService(DOMAIN, 'plan_override', { device_id: deviceId, action, minutes: mins })) return;
        this._local = { ...this._local, [deviceId]: { action, until: this._hhmm(new Date(Date.now() + mins * 60e3)) } };
        this._localStamp = String(plan?.computed_at || '');
        this.requestUpdate();
    }

    /** Open the charger's charge plan on the Devices screen. */
    _openChargePlan(cid) {
        try { window.sessionStorage.setItem(OPEN_CHARGE_PLAN_KEY, String(cid)); } catch (e) { /* private window: the screen still opens */ }
        this._go(this._screen('devices'));
    }

    async _overrideClear(deviceId) {
        if (!await this._callService(DOMAIN, 'plan_override_clear', { device_id: deviceId })) return false;
        const { [deviceId]: _gone, ...rest } = this._local;
        this._local = rest;
        this.requestUpdate();
        return true;
    }

    // ── expected ──
    _expectedSec(plan, m) {
        const t = (k) => this._t(k);
        const obs = this._obs();
        const tiles = [];
        const cost = knownNum(plan.total_cost);
        if (Array.isArray(plan.blocks) && Number.isFinite(cost)) {
            const gridKwh = planGridKwh(plan);
            tiles.push({ label: t('next_grid_cost'), value: this._fmt(cost, 2), unit: this._currency(), sub: `${this._kwh(gridKwh)} · ${this._planWhen(plan)}` });
        }
        // (#1321) what waiting for the planned hours saves; no field, no tile
        const saved = knownNum(plan.saved);
        if (Number.isFinite(saved)) {
            tiles.push({ label: t('next_saved_by_plan'), value: this._fmt(saved, 2), unit: this._currency(), sub: t('next_vs_now'), valueColor: C.good });
        }
        // (#1321) the battery level the plan expects at its end; no field, no tile
        const bEnd = batteryEnd(plan);
        if (bEnd) {
            const end = bEnd.at;
            tiles.push({ label: t('next_batt_end'), value: Math.round(bEnd.pct), unit: '%',
                sub: end && Number.isFinite(Date.parse(end)) ? this._atWhen(Date.parse(end)) : '' });
        }
        const sun = this._num('sensor.sem_forecast_tomorrow_kwh');
        if (sun !== null) {
            // (#1321) tomorrow's sun is the one-day trust, as on Insights
            const trust = trustPct(this._num('sensor.sem_forecast_trust_d1'));
            const sub = trust !== null && trust > 0
                ? `${t('next_forecast')} · ${this._tf('next_trusted', { pct: Math.round(trust) })}` : t('next_forecast');
            tiles.push({ label: t('next_sun_tomorrow'), value: this._fmt(sun, 1), unit: 'kWh', sub });
        }
        const rows = [];
        const arb = plan.arbitrage;
        if (arb && arb.enabled) {
            const profit = Number(arb.est_profit);
            rows.push(this._row('mdi:swap-vertical', t('next_arbitrage'), arb.opportunity ? (Number.isFinite(profit) ? this._money(profit) : t('next_yes')) : t('next_off'), arbReason(arb, t)));
        }
        if (this._has('switch.sem_energy_plan_actuation')) {
            const on = this._str('switch.sem_energy_plan_actuation') === 'on';
            const acts = this._actsState();
            const line = acts === 'watch' ? 'next_actuation_watch' : acts === 'acts' ? 'next_actuation_sub'
                : acts === 'off' ? 'next_actuation_off' : '';
            rows.push(this._row('mdi:toggle-switch-outline', t('next_plan_acts'),
                this._switch(on, () => this._askFirst(t('next_plan_acts'), () => this._toggleSwitch('switch.sem_energy_plan_actuation'), { body: t('next_confirm_plan_acts') }), { label: t('next_plan_acts') }),
                // (#1321) watch-only holds every device write: say the plan is paused, not that it controls
                // (#1377) …and with its own switch off the plan does not act either
                line ? t(line) : ''));
        }
        rows.push(this._row('mdi:sync', t('next_replan'),
            this._btn(t('next_now_btn'), () => this._askFirst(t('next_replan'), () => this._callService(DOMAIN, 'replan', {}), { body: t('next_confirm_replan') }), { small: true }),
            m.computedAt ? this._tf('next_replan_last', { time: this._hhmm(m.computedAt) }) : ''));
        return this._sec(t('next_expected'), html`${tiles.length ? this._tiles(tiles, { three: tiles.length % 3 === 0 }) : nothing}
            <div class="rows" style="margin-top:8px">${rows}</div>`);
    }

    // ── decisions today ──
    /** (#1321) A load by the name Devices shows; the log keeps the name it had when it wrote the row. */
    _decName(rec, many) {
        const info = rec.device_kind === 'load' ? this._devices()[String(rec.device_id || '')] : null;
        return info ? this._loadName(String(rec.device_id), info) : deviceName(rec, (k) => this._t(k), many);
    }

    /** (#1321) A load that is off now says it would start, not "so it runs": one line from the shared helper. */
    _offStart(rec) {
        const info = rec.device_kind === 'load' ? this._devices()[String(rec.device_id || '')] : null;
        if (!info) return '';
        const w = info.power_entity ? this._powerW(info.power_entity) : null;
        return offStartReason(rec, runningNow(info, w, switchStateOf(info, this._hass?.states)), this._obs(), (k) => this._t(k));
    }

    _logRow(rec, many, standing = false) {
        const t = (k) => this._t(k);
        const tz = this._hass?.config?.time_zone;
        const lang = this._hass?.language || 'en';
        const kind = WHY_KINDS[rec.device_kind] || WHY_KINDS.load;
        const plain = standing ? (this._offStart(rec) || this._plainNow(rec, t)) : plainReason(rec, t, { past: true });
        const why = plain || rec.text || '';
        const plainRepeat = rec.count > 1 && rec.verb === 'limit_discharge';
        const change = plainRepeat ? this._tf('next_log_repeats_plain', { what: actionWords(rec.verb, t), n: rec.count })
            : rec.count > 1 ? this._tf('next_log_repeats', { what: actionWords(rec.verb, t), n: rec.count,
            range: `${this._fmt(rec.lo, 0)}–${this._fmt(rec.hi, 0)}${rec.unit ? ' ' + rec.unit : ''}` }) : changeLabel(rec, t);
        return html`<div class="row" style="--c:${kind.color}"><div class="k"><span class="dim num sm tm">${rowTime(rec.time, lang, new Date(), tz)}</span>
            <span class="t"><b>${this._decName(rec, many[rec.device_kind] > 1)}</b> · ${change}${rec.observer ? html` ${this._pill(t('why_observer'), 'warn')}` : nothing}
            ${why ? html`<br><span class="sm muted" title="${plain ? rec.text || '' : ''}">${why}</span>` : nothing}</span></div></div>`;
    }

    _decisionsSec() {
        const t = (k) => this._t(k);
        const all = this._records || [];
        const chips = whyChips(all, t).map((c) => {
            const info = c.kind === 'load' ? this._devices()[String(c.key).split(':').slice(1).join(':')] : null;
            return info ? { ...c, name: this._loadName(String(c.key).split(':').slice(1).join(':'), info) } : c;
        });
        const chip = chips.some((c) => c.key === this._chip) ? this._chip : '';
        const many = {};
        for (const c of chips) many[c.kind] = (many[c.kind] || 0) + 1;
        const tz = this._hass?.config?.time_zone;
        const rows = mergePerDay(filterRecords(all, chip), tz);
        // the standing row is a device's newest, and only when it is from today
        const standing = new Set();
        const seen = new Set();
        for (const r of rows) {
            const k = r.device_kind + '|' + r.device_id;
            if (!seen.has(k)) { seen.add(k); if (isToday(r.time, new Date(), tz)) standing.add(r); }
        }
        const todays = rows.filter((r) => isToday(r.time, new Date(), tz));
        const shown = (todays.length ? todays : rows).slice(0, SHOWN_ROWS);
        const earlier = rows.slice(shown.length);
        const body = html`
            ${chips.length ? this._seg([{ key: '', label: t('why_all') }, ...chips.map((c) => ({ key: c.key, label: c.name }))], chip, (k) => { this._chip = k; }, { small: true }) : nothing}
            ${this._logError ? html`<p class="help">${t('why_load_error')}</p>` : nothing}
            ${this._records !== null && !rows.length && !this._logError ? html`<p class="help">${t('why_empty')}</p>` : nothing}
            <div class="rows" style="margin-top:8px">${shown.map((r) => this._logRow(r, many, standing.has(r)))}${this._fold ? earlier.map((r) => this._logRow(r, many, standing.has(r))) : nothing}</div>
            ${earlier.length ? this._link(this._fold ? t('next_less') : this._tf(earlierKey(earlier, new Date(), tz), { n: earlier.length }) + ' ›', () => { this._fold = !this._fold; }) : nothing}`;
        return this._sec(t('next_decisions_today'), body);
    }

    // ── lead ──
    /** (#1321) "tonight", "this morning", "today" or "tomorrow": the plan's first hour against now. */
    _planWhen(plan) {
        const now = Date.now();
        const starts = (Array.isArray(plan.blocks) ? plan.blocks : []).filter((b) => Date.parse(b.end) > now)
            .map((b) => Math.max(Date.parse(b.start), now)).filter(Number.isFinite);
        const ends = (Array.isArray(plan.blocks) ? plan.blocks : []).map((b) => Date.parse(b.end)).filter(Number.isFinite);
        // a plan that spans the day is not "this morning": say today
        if (starts.length && ends.length && Math.max(...ends) - Math.min(...starts) > 14 * 36e5) return this._t('next_when_today');
        return this._t(planWhenKey(starts.length ? Math.min(...starts) : now, new Date(now), this._hass?.config?.time_zone));
    }

    /** (#1321) Who is planned with no price yet: their names, '' when none or when the plan has a total. */
    _costUnknownFor(plan) {
        const devices = this._devices();
        const ids = (Array.isArray(plan.demands) ? plan.demands : [])
            .filter((d) => d && d.id && (d.est_cost === null || d.est_cost === undefined) && (plan.blocks || []).some((b) => b && b.id === d.id))
            .map((d) => planIdName(d.id, { charger: (cid) => this._chargerName(cid), load: (k) => (devices[k] ? this._loadName(k, devices[k]) : undefined),
                battery: () => this._t('next_src_battery'), label: () => d.label }));
        return ids.length && ids.length <= 2 ? ids.join(' and ') : '';
    }

    /** (#1321) True when a planned run has no price yet: only then does the lead say the cost is unknown. */
    _costMissing(plan) {
        return (Array.isArray(plan.demands) ? plan.demands : [])
            .some((d) => d && d.id && (d.est_cost === null || d.est_cost === undefined) && (plan.blocks || []).some((b) => b && b.id === d.id));
    }

    _lead(plan, m) {
        if (this._range === 'tomorrow') {
            const sun = this._num('sensor.sem_forecast_tomorrow_kwh');
            const sunLine = sun !== null ? this._tf('next_plan_tmw_main', { sun: this._fmt(sun, 1) }) : '';
            const tmw = plan.tomorrow;
            if (!tmw) return { main: this._t('next_plan_tmw_none'), sub: sunLine };
            return { main: sunLine || this._t('next_plan_tmw_plain'), sub: this._t(tmw.prices === 'final' ? 'next_plan_tmw_sub_final' : 'next_plan_tmw_sub_prelim') };
        }
        const lead = planLead(plan, {
            computedAt: m.computedAt ? this._hhmm(m.computedAt) : '',
            cost: Number.isFinite(knownNum(m.cost)) ? this._money(knownNum(m.cost)) : '',
            fitsKey: m.fits === undefined ? '' : (m.fits ? this._t('next_fits_yes') : this._fitsNo(plan)),
            sunTomorrowKwh: this._num('sensor.sem_forecast_tomorrow_kwh'),
            cold: this._cold(plan)[0] || null,
            costUnknownFor: this._costUnknownFor(plan), costMissing: this._costMissing(plan),
            when: this._planWhen(plan),
            nowMs: Date.now(), win: chartWindow(Date.now(), this._range, this._hass?.config?.time_zone),
        });
        const kind = tariffKind(this._hass?.states);
        const main = this._tf(lead.main.key, lead.main.params);
        // (#1362) a one-price day whose battery waits for the next dear hour says so, with the hour
        const dear = keptForDear(this._hass?.states);
        const flat = !dear.kept ? this._t('next_one_rate_sub')
            : Number.isFinite(dear.until) ? this._tf('next_kept_for_dear', { until: this._clockDay(dear.until) })
            : this._t('next_kept_for_dear_open');
        // (#1506) a battery too small for every hour until the sun refills it waits for the dearer ones
        const save = savedForDearer(this._hass?.states);
        const saved = !save.saved ? ''
            : ' ' + (Number.isFinite(save.until) ? this._tf('next_saved_for_dearer', { until: this._clockDay(save.until) }) : this._t('next_saved_for_dearer_open'));
        const sub = lead.sub ? this._tf(lead.sub.key, lead.sub.params) + (kind === 'flat' ? ' ' + flat : kind === 'none' ? ' ' + this._t('next_no_prices_yet') + '.' : '') + saved : saved.trim();
        return { main, sub };
    }

    render() {
        if (!this._hass) return nothing;
        const plan = this._plan();
        const stamp = String(plan.computed_at || '');
        if (stamp !== this._localStamp) { this._local = {}; this._localStamp = stamp; }
        const m = this._model();
        return this._frame(this._lead(plan, m), html`<div class="grid">
            ${this._stripSec(plan)}
            ${this._whySec(plan)}
            ${this._reviewSec()}
            ${this._deviceSec(plan)}
            ${this._expectedSec(plan, m)}
            ${this._decisionsSec()}
        </div>`);
    }
}

semDefineCard('sem-next-plan-card', SEMNextPlanCard, {
    type: 'sem-next-plan-card',
    name: 'SEM · Plan',
    description: 'Sun, price and plan on one clock, the plan per device, the one-night overrides and today\'s decisions',
    documentationURL:
        'https://github.com/traktore-org/sem-community/blob/develop/docs/DASHBOARD_GUIDE.md#sem-next-plan-card',
    preview: true,
});
