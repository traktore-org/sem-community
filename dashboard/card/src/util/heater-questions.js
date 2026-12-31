/**
 * (#1349) A heater's settings as four plain questions, and what it does now
 * and next — ONE model for the Load Priority card and the SEM Next Devices
 * card. Pure: no DOM, no hass.
 *
 * The stored settings do not change. The cards translate:
 *   keep it at            = comfort_target
 *   never colder than     = comfort_limit
 *   with spare sun, up to = comfort_target + comfort_offset   (an ABSOLUTE temperature)
 *   may SEM buy power     = top_up_policy / battery_eligible_overnight
 *   also in cheap-heat hours = preheat (#1081; off; needs the grid allowed)
 *
 * A COOLING band is the same model turned round: "never warmer than" is the
 * limit, the sun may cool DOWN to comfort_target − comfort_offset.
 *
 * The band's lines (keep_c, start_c, max_c, limit_c, may_buy) and the load's
 * intent ({on, source, code}) are published by the engine and never
 * re-derived here.
 */

export const num = (v) => (v === null || v === undefined || v === '' || !Number.isFinite(Number(v)) ? null : Number(v));

/** Why a load is off, as a text key, from the engine's reason code. '' = nothing worth saying. */
const BECAUSE = {
    peak_shed: 'hq_because_peak',
    phase_guard: 'hq_because_phase',
    phase_shed: 'hq_because_phase',
    vacation: 'hq_because_away',
    plan_wait: 'hq_because_plan_wait',
    no_source: 'hq_because_no_source',   // (#1321) the same words System gives for it
    surplus_short: 'hq_because_no_sun',
    target_met: 'hq_because_ran_enough',
    daily_max: 'hq_because_daily_max',
    stop_condition: 'hq_because_stop',
    at_target: 'hq_because_stop',
    load_override_stop: 'hq_because_paused',
    step_down_price: 'hq_because_held_back',
    step_down_peak: 'hq_because_held_back',
    no_season: 'hq_because_no_season',
    battery_reserve: 'hq_because_battery_reserve',
};
export function becauseKey(intent) {
    if (!intent || intent.on) return '';
    return BECAUSE[String(intent.code || '')] || '';
}

/** The next future block of any of `ids` (plan ids like load:<id>, comfort:<id>), or null. */
export function nextBlock(blocks, ids, nowMs) {
    const want = new Set((ids || []).map(String));
    return (Array.isArray(blocks) ? blocks : [])
        .filter((b) => b && want.has(String(b.id)) && Date.parse(b.start) > nowMs)
        .sort((a, b) => Date.parse(a.start) - Date.parse(b.start))[0] || null;
}

/**
 * What a heater with a Keep at band does and what comes next:
 * `{key, params, cls, why, next?, noBuy?}`, or null for a load without a
 * heating band (it keeps the plain texts).
 * `row` = {comfort, intent, mergedMode}; `live.fmtTemp` turns °C into the
 * user's unit; `live.plannedAt` is the next planned start (HH:MM), `live.plannedUntil`
 * the end of a planned run that is under way now (HH:MM).
 */
export function heaterSays(row, live = {}, running = false) {
    const c = row && row.comfort;
    if (!c) return null;
    const cool = c.hvac === 'cool';
    const keep = num(c.keep_c), start = num(c.start_c), max = num(c.max_c);
    if (keep === null) return null;
    const T = typeof live.fmtTemp === 'function' ? live.fmtTemp : (v) => (Math.round(v * 10) / 10) + ' °C';
    // a cooling band says the same things with its own words
    const K = (key) => (cool ? (COOL_KEY[key] || key) : key);
    const p = (key, params = {}, cls = '', why = '') => (cool
        ? { key: K(key), params, cls, why, cool: true }
        : { key, params, cls, why });
    const intent = row.intent || {};
    const code = String(intent.code || '');
    const reading = num(c.reading_c);
    // (#1369) a heater that does not warm says so first, running or not
    if (c.heating_fault === true) return p('hq_st_no_rise', {}, 'warn');
    // (#1369) the boiler's own thermostat stopped it below Keep at: say so,
    // running or not, until it heats again
    if (num(c.own_thermostat_c) !== null && !cool && reading !== null && reading < keep) {
        return p('hq_st_own_thermostat', { temp: T(num(c.own_thermostat_c)) }, 'warn');
    }
    if (running) {
        if (c.own_run_early === true || code === 'legionella_early') return p('hq_st_legionella_early', {}, 'ok');
        if (c.own_run || code === 'legionella') return p('hq_st_legionella', {}, 'ok');
        if (code === 'comfort_floor' || code === 'comfort_floor_away' || c.state === 'forced') {
            // (#1369) too cold only while it is: past the limit the same run
            // heats on to Keep at, and says that
            const lim = num(c.limit_c);
            const past = c.state !== 'forced' && lim !== null && reading !== null
                && (cool ? reading < lim : reading > lim);
            return past ? p('hq_st_heating_to', { keep: T(keep) }, 'ok') : p('hq_st_too_cold', {}, 'warn');
        }
        if (code === 'comfort_goal_battery' || (code !== 'comfort_goal' && intent.source === 'tier2_battery')) {
            return p('hq_st_heating_battery', { keep: T(keep) }, 'ok');
        }
        // (#1081) a planned run that goes on to the top says so
        if (code === 'comfort_goal' && preheatOn(c) && max !== null) return p('hq_st_preheating', { top: T(max) }, 'ok');
        if (code === 'comfort_goal') return p('hq_st_heating_to', { keep: T(keep) }, 'ok');
        // (#1321) the engine's own word wins: the decision log says the same
        if (code === 'min_run_hold') return p('hq_st_min_run', {}, 'ok');
        // (#1321) "on sun" only while the roof gives something: the minimum run time keeps it on otherwise
        if (intent.source === 'solar' && Number.isFinite(live.sunW) && live.sunW < 100) return p('hq_st_min_run', {}, 'ok');
        if (intent.source === 'solar' || intent.source === 'tier1_battery') {
            return p('hq_st_heating_sun', { max: T(max === null ? keep : max) }, 'ok');
        }
        // (#1369) still on for a moment after its stop or end: say so — warm
        // only when it is; otherwise its minimum run holds it on
        if (['stop_condition', 'at_target', 'legionella_end', 'overnight_end'].includes(code)) {
            if (reading !== null && (cool ? reading <= keep : reading >= keep)) return p('hq_st_warm', { reading: T(reading) });
            return p('hq_st_stopping');
        }
        return null;
    }
    // (#1536) SEM starts nothing in these two modes: no "heats at", no "waits for sun"
    if (row.mergedMode === 'off' || row.mergedMode === 'peak_only') return null;
    // idle: these say what comes NEXT
    const idle = (key, params = {}, cls = '', why = '') => ({ ...p(key, params, cls, why), next: true });
    // (#1369) a Legionella run due within a day rides along as the second
    // line — it never hides what the tank does now
    const withSoon = (said) => (c.own_run_soon === true && !cool && said && !said.why
        ? { ...said, why: 'hq_st_legionella_soon' } : said);
    // (#1369) a Legionella run (heater off in its hold, or a short gap in
    // the reading): it goes on — "no reading" shows once the run has ended
    if (c.own_run === true && !cool) return idle('hq_st_legionella', {}, 'ok');
    if (reading === null) return idle('hq_st_no_reading', {}, 'warn');
    // (#1369) the minimum pause holds a start the sun or the plan wants
    if (c.pause_until && (intent.on === true || intent.source === 'solar' || intent.source === 'tier1_battery')) {
        return withSoon(idle('hq_st_paused', { time: c.pause_until }));
    }
    // (#1369) the minimum pause holds a start while the tank wants heat
    // (#1369) sensor noise must not flip the sentence: a boundary is
    // crossed at the line itself, and left only 0.2 K beyond it
    const prev = live.prevKey || '';
    const stick = (keys) => (keys.includes(prev) ? 0.2 : 0);
    // past Keep at, on the comfortable side
    const kStick = stick(['hq_st_warm', 'hq_st_cool']);
    if (cool ? reading <= keep + kStick : reading >= keep - kStick) return withSoon(idle('hq_st_warm', { reading: T(reading) }));
    const line = start === null ? keep : start;
    const lStick = stick(['hq_st_warm_again', 'hq_st_warm', 'hq_st_cool_again', 'hq_st_cool']);
    if (cool ? reading < line + lStick : reading > line - lStick) {
        // (#1369) solar only: nothing "heats again" at a line — the sun does
        if (c.may_buy === false && c.may_use_battery !== true) return withSoon(idle('hq_st_warm', { reading: T(reading) }));
        return withSoon(idle('hq_st_warm_again', { start: T(line) }));
    }
    // (#1321) a planned run under way is not "at" a later time
    if (live.plannedUntil) return withSoon(idle(live.observer ? 'hq_st_would_heat_until' : 'hq_st_heats_until', { keep: T(keep), time: live.plannedUntil }));
    // (#1081) a planned hour that heats on to the top says so
    if (live.plannedAt && preheatOn(c) && max !== null) {
        return withSoon(idle('hq_st_preheats_at', { top: T(max), start: live.plannedAt }));
    }
    if (live.plannedAt) return withSoon(idle('hq_st_heats_at', { keep: T(keep), time: live.plannedAt }));
    // (#1349) the house battery reaches Keep at tonight — or is at its reserve
    if (c.may_use_battery === true) {
        if (code === 'battery_reserve') {
            return withSoon({ ...idle('hq_st_waits_battery', { keep: T(keep) }, 'warn'), battery: true });
        }
        return withSoon({ ...idle('hq_st_heats_tonight_battery', { keep: T(keep) }), battery: true });
    }
    // (#1102) Solar only buys nothing: no hour will ever be planned.
    if (c.may_buy === false) return withSoon({ ...idle('hq_st_waits_sun', { keep: T(keep) }), noBuy: true });
    const why = becauseKey(row.intent);
    return withSoon(idle('hq_st_below_none', { keep: T(keep) }, 'warn', (why === 'hq_because_no_sun' || why === 'hq_because_no_source') ? '' : why));
}

/**
 * (#1081) Is the pre-heat tick in force for this band? Ticked, a heating band
 * the engine says can do it (a unit on its own setpoint cannot), and the
 * engine's own published answer. Pure: reads the live comfort block only.
 */
export function preheatOn(c) {
    return !!c && c.preheat === true && c.preheat_ok === true && c.anchored !== true && c.hvac !== 'cool';
}

/** The cooling words of each heating text. */
const COOL_KEY = {
    hq_st_too_cold: 'hq_st_too_warm',
    hq_st_heating_to: 'hq_st_cooling_to',
    hq_st_heating_battery: 'hq_st_cooling_battery',
    hq_st_heating_sun: 'hq_st_cooling_sun',
    hq_st_min_run: 'hq_st_min_run',
    hq_st_heats_at: 'hq_st_cools_at',
    hq_st_heats_tonight_battery: 'hq_st_cools_tonight_battery',
    hq_st_waits_battery: 'hq_st_waits_battery_cool',
    hq_st_below_none: 'hq_st_above_none',
    hq_st_warm_again: 'hq_st_cool_again',
    hq_st_warm: 'hq_st_cool',
    hq_st_waits_sun: 'hq_st_waits_sun_cool',
};

/**
 * The line under the top sentence: `{key, params}` or null.
 * A planned hour ahead: sun before then is free. Solar only: SEM buys nothing.
 */
export function heaterSub(says, row, live = {}) {
    if (!says) return null;
    const T = typeof live.fmtTemp === 'function' ? live.fmtTemp : (v) => (Math.round(v * 10) / 10) + ' °C';
    const cool = says.cool === true;
    if (says.key === 'hq_st_heats_at' || says.key === 'hq_st_cools_at' || says.key === 'hq_st_preheats_at') {
        return { key: cool ? 'hq_sub_sun_free_cool' : 'hq_sub_sun_free', params: {} };
    }
    if (says.noBuy) {
        const limit = num(row && row.comfort && row.comfort.limit_c);
        return { key: cool ? 'hq_sub_no_buy_cool' : 'hq_sub_no_buy', params: { limit: limit === null ? '' : T(limit) } };
    }
    return null;
}

/**
 * Heaters below (coolers above) their start line, buying allowed, with no
 * hour in the plan. `cool` marks a cooling band, for the words.
 */
export function coldHeaters(devices, blocks, nowMs) {
    const list = Array.isArray(blocks) ? blocks : [];
    const out = [];
    for (const [id, info] of Object.entries(devices || {})) {
        const c = info && info.comfort;
        if (!c || c.keep_c == null || c.reading_c == null) continue;
        const cool = c.hvac === 'cool';
        const keep = Number(c.keep_c), start = Number(c.start_c ?? c.keep_c), reading = Number(c.reading_c);
        if (![keep, start, reading].every(Number.isFinite)) continue;
        if (cool ? reading < start : reading > start) continue;
        if (info.is_on || (info.intent && info.intent.on)) continue;
        if (info.control_mode === 'off' || info.user_hands_off === true) continue;
        // (#1102) solar only buys nothing: it is not in the plan, it waits for sun
        if (c.may_buy === false) continue;
        const has = list.some((b) => b && (String(b.id) === 'comfort:' + id || String(b.id) === 'load:' + id) && Date.parse(b.end) > nowMs);
        if (!has) out.push(cool ? { id, name: info.name || id, keepC: keep, cool: true } : { id, name: info.name || id, keepC: keep });
    }
    return out;
}

/** off · grid · battery, as stored (the two flags "Finish overnight from" writes). */
export function buySource(goals) {
    const g = goals || {};
    if (g.battery_eligible_overnight === true || g.battery_eligible_overnight === 'true') return 'battery';
    if (g.top_up_policy === 'cheap_hours') return 'grid';
    return 'off';
}

/** The write of the pre-heat tick: the stored goal, as a bool string. */
export function preheatWrites(on) {
    return [{ property: 'preheat', value: String(on === true) }];
}

/** The two writes of the buy question — exactly what the old picker wrote. */
export function buyWrites(source) {
    return [
        { property: 'battery_eligible_overnight', value: String(source === 'battery') },
        { property: 'top_up_policy', value: source === 'grid' ? 'cheap_hours' : 'solar_only' },
    ];
}

/**
 * The four questions of one load:
 *   view 'band'  a heater or cooler whose thermometer leads: keep · limit · sunMax · buy
 *   view 'time'  a load without an engaged band: its daily run time · buy
 * `cooling` turns the band round: the limit is "never warmer than", the sun
 * may cool DOWN to sunMax. `keys` are the words of each line. `season` is
 * set for a unit that picks heat or cool from the outdoor forecast.
 * Temperatures are in the user's unit, as typed and stored.
 * `goals` = the row's goals; `comfort` = the row's live comfort block.
 *
 * (#705) A unit that rides its OWN setpoint (`comfort.anchored`): Keep at IS
 * that setpoint and the typed limit only gives its distance. The questions
 * then show what SEM uses — the published lines, turned into the user's
 * unit by `toUnit` — and `keepReadOnly` says Keep at is changed on the unit.
 * `storedKeep` is the typed target the limit's distance is measured from.
 */
export function heaterQuestions({ goals, comfort }, { hasBattery = false, toUnit = (c) => c } = {}) {
    const g = goals || {};
    const storedKeep = num(g.comfort_target), storedFloor = num(g.comfort_limit);
    const offset = num(g.comfort_offset) || 0;
    const engaged = storedKeep !== null && storedKeep > 0 && storedFloor !== null && storedFloor > 0;
    const r1 = (v) => Math.round(Number(toUnit(v)) * 10) / 10;
    const anchored = engaged && !!comfort && comfort.anchored === true
        && num(comfort.keep_c) !== null && num(comfort.limit_c) !== null;
    const keep = anchored ? r1(comfort.keep_c) : storedKeep;
    const floor = anchored ? r1(comfort.limit_c) : storedFloor;
    const cooling = (comfort && comfort.hvac === 'cool')
        || (engaged && !(comfort && comfort.hvac) && storedFloor > storedKeep)
        || (!(comfort && comfort.hvac) && g.hvac_mode === 'cool');
    const src = buySource(g);
    const buy = src === 'battery' && !hasBattery ? 'off' : src;
    const buyChoices = hasBattery ? ['off', 'grid', 'battery'] : ['off', 'grid'];
    if (engaged) {
        // (#1081) "Also in the cheapest-heat hours": offered for a heating band
        // the engine says can pre-heat (not a unit on its own setpoint); it
        // counts only with the grid allowed, so it is disabled without
        const preheat = {
            offered: !cooling && !!comfort && comfort.preheat_ok === true && !anchored,
            on: g.preheat === true || g.preheat === 'true' || g.preheat === 'True',
            enabled: buy === 'grid',
        };
        return {
            view: 'band', cooling, keep, floor, offset, preheat,
            sunMax: anchored && num(comfort.max_c) !== null ? r1(comfort.max_c)
                : Math.round((cooling ? keep - offset : keep + offset) * 10) / 10,
            anchored, keepReadOnly: anchored, storedKeep,
            keepNoteKey: anchored ? 'hq_keep_anchored' : null,
            buy, buyChoices,
            buySubKey: cooling ? 'hq_buy_sub_band_cool' : 'hq_buy_sub_band',
            // (#1349) the battery reaches Keep at at night, above its reserve
            buySubBatteryKey: hasBattery ? 'hq_buy_sub_band_battery' : null,
            season: g.hvac_mode === 'by_forecast' ? (cooling ? 'hq_season_cooling' : 'hq_season_heating') : null,
            keys: cooling
                ? { keepSub: 'hq_keep_sub_cool', floor: 'hq_ceiling', floorSub: 'hq_ceiling_sub',
                    sunMax: 'hq_sun_min', sunMaxSub: 'hq_sun_min_sub' }
                : { keepSub: 'hq_keep_sub', floor: 'hq_floor', floorSub: 'hq_floor_sub',
                    sunMax: 'hq_sun_max', sunMaxSub: 'hq_sun_max_sub' },
        };
    }
    return {
        view: 'time',
        buy, buyChoices,
        buySubKey: 'hq_buy_sub_time',
    };
}

export const BUY_LABEL = { off: 'hq_buy_no', grid: 'hq_buy_cheap', battery: 'hq_buy_battery' };

/**
 * "With spare sun, heat up to X" (cooling: "cool down to X") → the writes,
 * or `{error, params}`. X is absolute; stored is the offset from Keep at —
 * above it for a heater, below it for a cooler. (#1369) The band decides
 * the top alone now, so the Configuration tab's Solar target is no longer
 * copied (`option` is always null). `solarTarget` = {min, max} of that
 * option's number entity, when known: still the highest a tank may be set.
 */
export function sunMaxWrites({ id, keep, cooling = false }, x, solarTarget = null, legionellaC = null) {
    const k = num(keep), v = num(x);
    const wrong = cooling ? 'hq_err_above_keep' : 'hq_err_below_keep';
    if (k === null || v === null) return { error: wrong, params: { keep: k === null ? '' : String(k) } };
    if (cooling ? v > k : v < k) return { error: wrong, params: { keep: String(k) } };
    const isHotWater = !cooling && /^hot_water/.test(String(id || ''));
    if (isHotWater && solarTarget && num(solarTarget.max) !== null && v > Number(solarTarget.max)) {
        return { error: 'hq_err_above_max', params: { max: String(solarTarget.max) } };
    }
    // (#1371) the engine never heats a tank past its Legionella target on
    // sun: a higher value was saved and then silently not used
    if (isHotWater && num(legionellaC) !== null && v > Number(legionellaC)) {
        return { error: 'hq_err_above_max', params: { max: String(Number(legionellaC)) } };
    }
    const offset = Math.round(Math.abs(v - k) * 2) / 2;
    return {
        writes: [{ property: 'comfort_offset', value: String(offset) }],
        option: null,
    };
}

/**
 * "Never colder than X" (cooling: "never warmer than X") → the write.
 * On a unit that rides its own setpoint the stored limit is only a distance
 * from the stored target, so X is turned back into that distance: after
 * saving, the limit SEM uses equals what the user typed.
 */
export function limitWrites(q, x) {
    const v = num(x);
    if (v === null) return { writes: [] };
    const stored = q && q.anchored && num(q.storedKeep) !== null && num(q.keep) !== null
        ? Math.round((Number(q.storedKeep) + (v - Number(q.keep))) * 10) / 10 : v;
    return { writes: [{ property: 'comfort_limit', value: String(stored) }] };
}

/** A sentence from a short status text: first letter up, a full stop at the end. */
export function asSentence(text) {
    const s = String(text || '').trim();
    if (!s) return '';
    const up = s.charAt(0).toUpperCase() + s.slice(1);
    return /[.!?]$/.test(up) ? up : up + '.';
}

/**
 * (#1353) The crawler's thermometer proposal for a heater, or null. Shown
 * only while the heater has NO thermometer set (`goals.comfort_entity`
 * empty) and the engine published one. The confirm writes the SAME setting
 * the manual picker writes (`comfort_entity`); nothing is written before.
 */
export function thermometerProposal(device) {
    const p = device && device.thermometerProposal;
    const g = (device && device.goals) || {};
    if (!p || typeof p !== 'object' || !p.entity_id || g.comfort_entity) return null;
    // a name that ends with a full stop would print "Name.. Use it?"
    return { entity: String(p.entity_id), name: String(p.name || p.entity_id).replace(/[.\s]+$/, ''), why: String(p.why || '') };
}

/** The one write the confirm sends: `{property, value}` — the picker's own. */
export function useThermometerWrite(proposal) {
    return { property: 'comfort_entity', value: proposal.entity };
}
