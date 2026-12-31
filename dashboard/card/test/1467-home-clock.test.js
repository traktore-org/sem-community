/**
 * (#1467) A time typed or read in the card is on the home's clock.
 *
 * "Now until 07:00" counted the minutes to 07:00 on the browser's clock, and
 * SEM ends the charge after that many minutes. A phone in another zone than
 * Home Assistant ended the charge at its own 07:00. Every time the card shows
 * is the home's (#1321), and the voice command reads a spoken time on the
 * home's clock too, so a typed time means the home's clock.
 *
 * The same browser clock decided "today" or "tomorrow" in the Today list,
 * tonight's start, the timeline's sun times and hour ticks, the peak slot's
 * label, the weather days, the sessions month and the Simulation's quick
 * periods. They now read the home's zone (hass.config.time_zone).
 *
 * The test runner's own zone is UTC on CI; every home zone below is another.
 * The oracle never asks the code under test: it steps a minute at a time
 * until Intl shows the wanted clock in the home's zone.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { mount, S, writes } from './card-harness.js';
import { minutesUntil } from '../src/util/charger-questions.js';
import { nextClock, laneModel } from '../src/util/next-timeline.js';
import { dayIndex, nightStart, todayRows } from '../src/util/next-today-rows.js';
import { slotStatus } from '../src/util/peak-slot.js';
import { periodOf } from '../src/util/simulation-rows.js';
import { zonedClock, zonedDayStart } from '../src/util/time-zone.js';

const { chargerBody } = await import('../src/util/next-devices-charger.js');

const FMT = new Map();
/** 'HH:MM' and 'YYYY-MM-DD' of `ms` in `tz`, straight from Intl. */
function wall(ms, tz) {
    if (!FMT.has(tz)) FMT.set(tz, new Intl.DateTimeFormat('en-CA', { timeZone: tz, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }));
    const p = Object.fromEntries(FMT.get(tz).formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
    return { hm: `${p.hour}:${p.minute}`, ymd: `${p.year}-${p.month}-${p.day}` };
}
/** The first whole minute after `fromMs` when the home's clock reads `hm`, or null within 26 h. */
function oracleNext(hm, fromMs, tz) {
    let t = Math.floor(fromMs / 60e3) * 60e3 + 60e3;
    for (let i = 0; i < 26 * 60; i++, t += 60e3) if (wall(t, tz).hm === hm) return t;
    return null;
}
const nextDay = (ymd) => new Date(Date.parse(ymd + 'T00:00:00Z') + 864e5).toISOString().slice(0, 10);

const NOW = Date.parse('2026-12-04T20:00:00Z');

// ── the reported fault: the charge end ───────────────────────────────────

test('Now until 07:00 counts to the home\'s 07:00, not the browser\'s', () => {
    // New York is 15:00: its next 07:00 is 16 h away; the browser (UTC) would say 11 h
    assert.equal(minutesUntil('07:00', NOW, 'America/New_York'), 16 * 60);
    // Kolkata is 01:30 the next day: 07:00 is 5.5 h away
    assert.equal(minutesUntil('07:00', NOW, 'Asia/Kolkata'), 5 * 60 + 30);
    // Kathmandu (+5:45) is 01:45: 07:00 is 5 h 15 min away
    assert.equal(minutesUntil('07:00', NOW, 'Asia/Kathmandu'), 5 * 60 + 15);
    assert.equal(minutesUntil('nonsense', NOW, 'Asia/Kolkata'), null);
});

test('the minutes round up: the end is never before the asked time', () => {
    // 21:30:40 in Zurich: 07:00 is 9 h 29 min 20 s away; 569 minutes would end at 06:59:40
    const now = Date.parse('2026-12-04T20:30:40Z');
    const mins = minutesUntil('07:00', now, 'Europe/Zurich');
    assert.equal(mins, 570);
    assert.equal(wall(now + mins * 60e3, 'Europe/Zurich').hm, '07:00');
});

test('across a clock change the minutes are real minutes', () => {
    // Zurich, 28 March 22:00: the clock jumps an hour that night, 07:00 is 8 h away, not 9
    assert.equal(minutesUntil('07:00', Date.parse('2026-03-28T21:00:00Z'), 'Europe/Zurich'), 8 * 60);
    // Zurich, 24 October 22:00: the clock goes back, 07:00 is 10 h away, not 9
    assert.equal(minutesUntil('07:00', Date.parse('2026-10-24T20:00:00Z'), 'Europe/Zurich'), 10 * 60);
});

test('the next clock time matches the oracle in zones far from the runner\'s', () => {
    const zones = ['America/New_York', 'America/Los_Angeles', 'Asia/Kolkata', 'Asia/Kathmandu', 'Australia/Adelaide',
        'Australia/Lord_Howe', 'Europe/Zurich', 'America/Santiago', 'Pacific/Chatham'];
    // a normal day and both clock-change nights of each hemisphere
    const starts = ['2026-12-04T20:00:00Z', '2026-03-28T13:10:00Z', '2026-10-24T13:10:00Z', '2026-04-04T09:25:00Z', '2026-10-03T09:25:00Z', '2026-09-05T15:40:00Z'];
    let checked = 0;
    for (const tz of zones) {
        for (const iso of starts) {
            const from = Date.parse(iso);
            for (let h = 0; h < 24; h++) {
                for (const mi of [0, 30, 45]) {
                    const hm = `${String(h).padStart(2, '0')}:${String(mi).padStart(2, '0')}`;
                    const want = oracleNext(hm, from, tz);
                    // a time a clock change skips has its own test below
                    const day = want === null ? null : wall(want, tz).ymd, today = wall(from, tz).ymd;
                    if (want === null || (day !== today && day !== nextDay(today))) continue;
                    const got = nextClock(hm, new Date(from), tz);
                    assert.equal(got && got.getTime(), want, `${tz} from ${iso} to ${hm}`);
                    const mins = minutesUntil(hm, from, tz);
                    assert.equal(mins, Math.max(1, Math.min(1440, Math.ceil((want - from) / 60e3))), `${tz} minutes ${hm}`);
                    checked++;
                }
            }
        }
    }
    assert.ok(checked > 3500, `the grid ran (${checked})`);
});

test('a time a clock change skips moves on; a time that comes twice is the first', () => {
    // Zurich, 29 March: 02:00 jumps to 03:00, so 02:30 is read as 03:30
    assert.equal(zonedClock(2026, 2, 29, 2, 30, 'Europe/Zurich'), Date.parse('2026-03-29T01:30:00Z'));
    assert.equal(wall(zonedClock(2026, 2, 29, 2, 30, 'Europe/Zurich'), 'Europe/Zurich').hm, '03:30');
    // Zurich, 25 October: 02:30 comes twice; the first is still summer time (+2)
    assert.equal(zonedClock(2026, 9, 25, 2, 30, 'Europe/Zurich'), Date.parse('2026-10-25T00:30:00Z'));
    // Lord Howe moves by half an hour: 02:15 on 4 October does not exist, 02:45 does
    assert.equal(wall(zonedClock(2026, 9, 4, 2, 15, 'Australia/Lord_Howe'), 'Australia/Lord_Howe').hm, '02:45');
    // midnight is the day start everywhere, also where it is skipped (Santiago) or comes twice (Havana)
    for (const [tz, y, m, d] of [['America/Santiago', 2026, 8, 6], ['America/Havana', 2026, 10, 1], ['Asia/Kathmandu', 2026, 11, 4], ['Europe/Zurich', 2026, 9, 25]]) {
        assert.equal(zonedClock(y, m, d, 0, 0, tz), zonedDayStart(y, m, d, tz), `${tz} ${y}-${m + 1}-${d}`);
    }
});

/**
 * The hour a clock change skips or repeats, from inside it. The voice test
 * (tests/test_1467_until_home_clock.py) holds the same table: the card and
 * the voice command give the same minutes.
 */
const CHANGE_HOUR = [
    // Zurich, 25 October, 02:10 on the second pass: the second 02:30 is 20 minutes on
    ['2026-10-25T01:10:00Z', '02:30', 20],
    // 02:50 on the first pass: the clock reads 02:30 again 40 minutes on
    ['2026-10-25T00:50:00Z', '02:30', 40],
    // 29 March, 03:10, after the jump: 02:30 was skipped today, so it is tomorrow's
    ['2026-03-29T01:10:00Z', '02:30', 23 * 60 + 20],
    // 01:00, before the jump: 02:30 is skipped, so the charge ends just after it, at 03:30
    ['2026-03-29T00:00:00Z', '02:30', 90],
];

test('inside the hour a clock change skips or repeats, the next time is the next one the clock shows', () => {
    for (const [iso, hm, mins] of CHANGE_HOUR) assert.equal(minutesUntil(hm, Date.parse(iso), 'Europe/Zurich'), mins, `${iso} → ${hm}`);
    // Lord Howe goes back half an hour at 02:00 on 5 April: at 01:50 (second pass) 01:45 is tomorrow's, 01:55 is 5 min on
    const lh = 'Australia/Lord_Howe', second = Date.parse('2026-04-04T15:20:00Z');
    assert.equal(wall(second, lh).hm, '01:50');
    assert.equal(minutesUntil('01:55', second, lh), 5);
    assert.equal(wall(nextClock('01:45', new Date(second), lh).getTime(), lh).ymd, '2026-04-06');
});

// ── the card: the shown time and the typed time are one clock ────────────

function chargerNowUntil(tz, nowUntilIso) {
    const st = { 'switch.sem_observer_mode': S('off'), 'sensor.sem_charging_state': S('idle'),
        'sensor.sem_charger_goe_power': S(0, { charger_name: 'Go-e' }),
        'select.sem_charger_goe_charge_mode': S('now', { options: ['sun', 'sun_tariff', 'now', 'off'], now_until: nowUntilIso }) };
    const el = mount('sem-next-devices-card', st);
    el._hass.config.time_zone = tz;
    el._chargers = ['goe'];
    el._freezeEntity = () => {};
    let pickEnd = null;
    const seg = el._seg.bind(el);
    el._seg = (items, key, onPick, opts) => {
        if (items.some((i) => i.key === 'time') && items.some((i) => i.key === 'full')) pickEnd = onPick;
        return seg(items, key, onPick, opts);
    };
    el._editDialog = (spec) => { el.__lastEdit = spec; return {}; };
    chargerBody(el, { cid: 'goe', type: 'charger' });
    assert.ok(pickEnd, 'the Now end choice is drawn');
    pickEnd('time');
    assert.ok(el.__lastEdit, 'the time dialog opened');
    return el;
}

function commitAt(el, nowMs, typed) {
    const real = Date.now;
    Date.now = () => nowMs;
    try {
        el.__calls = [];
        el.__lastEdit.onCommit(typed);
    } finally { Date.now = real; }
    const w = writes(el).filter((c) => c[1] === 'plan_override');
    assert.equal(w.length, 1, JSON.stringify(writes(el)));
    return w[0][2];
}

test('Devices: the time dialog shows the home\'s end and OK keeps that end', () => {
    // the charge ends at 12:00 UTC: 07:00 in New York, where the home is
    const end = '2026-12-05T12:00:00+00:00';
    const el = chargerNowUntil('America/New_York', end);
    assert.equal(el.__lastEdit.value, '07:00', 'the dialog shows the home\'s clock');
    const data = commitAt(el, NOW, el.__lastEdit.value);
    assert.equal(data.minutes, (Date.parse(end) - NOW) / 60e3, 'OK on the shown time keeps the end');
    assert.deepEqual([data.device_id, data.action, data.user_now, data.fixed_end], ['goe', 'force', true, true]);
});

test('Devices: a typed time is the home\'s time in a zone ahead of the browser too', () => {
    const el = chargerNowUntil('Asia/Kolkata', '2026-12-05T01:30:00+00:00');
    assert.equal(el.__lastEdit.value, '07:00');
    assert.equal(commitAt(el, NOW, '06:00').minutes, 4 * 60 + 30);
});

// ── today or tomorrow, tonight, the timeline ─────────────────────────────

test('a row\'s day is the home\'s: 00:30 in Zurich is tomorrow while UTC still says today', () => {
    const when = Date.parse('2026-12-04T23:30:00Z');
    assert.equal(dayIndex(when, NOW, 'Europe/Zurich'), 1);
    assert.equal(dayIndex(when, NOW, 'UTC'), 0);
    // Los Angeles is 12:00 on the 4th: 16:30 on the 4th is still today there
    assert.equal(dayIndex(Date.parse('2026-12-05T00:30:00Z'), NOW, 'America/Los_Angeles'), 0);
    assert.equal(dayIndex(Date.parse('2026-12-06T09:00:00Z'), NOW, 'America/Los_Angeles'), 2);
    const rows = todayRows({ today_plan: [{ kind: 'cheap_start', when: '2026-12-04T23:30:00Z', label: 'plan_cheap_start' }] }, { now: NOW, tz: 'Europe/Zurich' });
    assert.equal(rows.length, 1);
    assert.equal(rows[0].day, 1, 'the Today list says tomorrow');
});

test('tonight starts at the home\'s clock time', () => {
    const now = Date.parse('2026-12-04T15:00:00Z');   // 16:00 in Zurich
    const attrs = { today_plan: [{ kind: 'night_open', when: '2026-12-04T16:40:00Z' }, { kind: 'night_end', when: '2026-12-05T06:00:00Z' }] };
    assert.equal(nightStart(attrs, now, '17:00', 'Europe/Zurich'), Date.parse('2026-12-04T16:00:00Z'));
    // Kolkata is 20:30: 17:00 has passed, so tonight is the list's
    assert.equal(nightStart(attrs, now, '17:00', 'Asia/Kolkata'), Date.parse('2026-12-04T16:40:00Z'));
});

test('the timeline\'s sun and hour ticks are on the home\'s clock', () => {
    const tz = 'Asia/Kolkata';
    const m = laneModel({ now: new Date(NOW), plan: {}, chargers: [], loads: [], nightStart: '17:30', nightEnd: '07:00', tz });
    assert.equal(m.ticks.length, 8, 'eight ticks in 24 h');
    for (const t of m.ticks) {
        const at = m.start + t.x * (m.end - m.start);
        assert.equal(wall(at, tz).hm, t.label, 'a tick sits on its own label');
        assert.match(t.label, /^(00|03|06|09|12|15|18|21):00$/);
    }
    // 01:30 in Kolkata: the sun is up 07:00 to 17:30 there
    assert.ok(m.sun, 'the sun lane is drawn');
    const up = m.start + m.sun.x0 * (m.end - m.start), down = m.start + m.sun.x1 * (m.end - m.start);
    assert.equal(wall(up, tz).hm, '07:00');
    assert.equal(wall(down, tz).hm, '17:30');
});

test('the peak slot names its quarter hour on the home\'s clock', () => {
    const s = slotStatus({ targetKw: 5, usedKwh: 0.2, allowedW: 1000, now: new Date('2026-12-04T10:07:00Z'), tz: 'Asia/Kathmandu' });
    assert.equal(s.label, '15:45–16:00');
    assert.equal(slotStatus({ targetKw: 5, usedKwh: 0.2, allowedW: 1000, now: new Date('2026-12-04T10:07:00Z'), tz: 'UTC' }).label, '10:00–10:15');
});

test('the Simulation\'s quick periods count back from the home\'s date', () => {
    const days = [{ date: '2026-12-01' }, { date: '2026-12-02' }, { date: '2026-12-03' }, { date: '2026-12-04' }];
    // the home's 5 December: the last 30 days hold the 4th
    assert.deepEqual(periodOf(days, 'last30', '2026-12-05'), { from: '2026-12-01', to: '2026-12-04' });
    // the home's 4 December: today is not in it
    assert.deepEqual(periodOf(days, 'last30', '2026-12-04'), { from: '2026-12-01', to: '2026-12-03' });
});

test('Plan: the day of the fallback sun total turns at the home\'s noon', () => {
    const el = mount('sem-next-plan-card', { 'sensor.sem_forecast_today_kwh': S(5), 'sensor.sem_forecast_tomorrow_kwh': S(20) });
    el._range = 'next';
    // 11:30 UTC is 12:30 in Zurich (the harness's home): past noon, tomorrow's total
    assert.equal(el._sunFallbackKwh({ now: '2026-12-04T11:30:00Z' }), 20);
    assert.equal(el._sunFallbackKwh({ now: '2026-12-04T10:30:00Z' }), 5);
});

// ── the guard: no card reads the browser's clock or calendar ─────────────

// A clock or a day read with these is the browser's, not the home's: Date's
// local fields, a local Date built from parts, a clock text with no zone, the
// browser's offset.
const BROWSER_CLOCK = /\.(?:get|set)(?:Hours|Minutes|Date|Day|Month|FullYear)\(|\.to(?:Date|Time)String\(|new Date\([^()`'"]*,[^()]*\)|getTimezoneOffset\(|(?:Date\.parse|new Date)\(\s*[`'"][^`'"]*T\d{2}:\d{2}(?::\d{2})?[`'"]\s*\)/;
// These format in the browser's zone unless they are given one.
const LOCALE_DATE = /\.toLocale(?:Date|Time)?String\(|Intl\.DateTimeFormat\(/;
// Fallbacks that run only when Intl refuses the zone; each is the browser's zone on purpose.
const ALLOWED = new Set([
    "util/next-time.js:        hour = d.getHours();",
    "util/next-time.js:            f = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });",
    "util/time-zone.js:        return -new Date(ms).getTimezoneOffset();",
    "util/why-rows.js:    try { return d.toLocaleDateString('en-CA', { timeZone: tz || undefined }); } catch (_e) { return d.toDateString(); }",
    // `opts` carries timeZone on the line above
    "util/why-rows.js:    try { time = d.toLocaleTimeString(lang, opts); } catch (_e) { time = d.toLocaleTimeString([], opts); }",
]);

function sources(dir, base = dir) {
    const out = [];
    for (const f of readdirSync(dir)) {
        const p = new URL(f, dir);
        if (statSync(p).isDirectory()) out.push(...sources(new URL(f + '/', dir), base));
        else if (f.endsWith('.js')) out.push(p.href.slice(base.href.length));
    }
    return out;
}

test('no card reads the browser\'s clock or calendar', () => {
    const src = new URL('../src/', import.meta.url);
    const files = sources(src);
    assert.ok(files.length > 70 && files.includes('util/time-zone.js') && files.includes('base/sem-next-base.js'), 'the scan reads every source');
    const bad = [];
    for (const f of files) {
        const lines = readFileSync(new URL(f, src), 'utf8').split('\n');
        lines.forEach((line, i) => {
            const code = line.replace(/^\s*(\*|\/\/).*$/, '');
            const hit = BROWSER_CLOCK.test(code) || (LOCALE_DATE.test(code) && !code.includes('timeZone'));
            if (hit && !ALLOWED.has(`${f}:${line}`)) bad.push(`${f}:${i + 1}: ${line.trim()}`);
        });
    }
    assert.deepEqual(bad, []);
    // the scan sees the shapes it is for
    for (const s of ['at.setHours(7, 0, 0, 0);', 'd.getDate()', 'new Date().toDateString()', 'new Date(y, m, d)',
        'x.getMinutes()', 'd.setMonth(1)', 'new Date().getTimezoneOffset()', "Date.parse('2026-12-05T07:00')",
        'new Date(`${day}T07:00:00`)']) assert.ok(BROWSER_CLOCK.test(s), s);
    for (const s of ["d.toLocaleDateString(lang, { weekday: 'short' })", 'd.toLocaleString()', "new Intl.DateTimeFormat('en', { hour: '2-digit' })"]) assert.ok(LOCALE_DATE.test(s), s);
    for (const s of ['new Date(Date.UTC(y, m, d))', 'd.getUTCDate()', 'new Date(ms)', "new Date(`${m}-15T12:00:00Z`)", "Date.parse('2026-12-05T07:00:00+01:00')"]) assert.equal(BROWSER_CLOCK.test(s), false, s);
});
