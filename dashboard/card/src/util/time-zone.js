/**
 * Time-zone aware "start of day" helper (#450).
 *
 * Compute the absolute Date pointing at the SAME moment as
 * "today's midnight in a given timezone" — used by the dashboard
 * chart cards to query history APIs with HA-server-local midnight
 * rather than browser-local midnight.
 *
 * Pre-#450 the chart card used ``new Date(now.getFullYear(),
 * now.getMonth(), now.getDate())`` which builds the date in browser
 * tz. When the browser TZ differs from HA's server TZ (Companion
 * app roaming, desktop on a different DST schedule) the "Today"
 * window queries the wrong hour range, shifting the visible chart
 * by 1+ hours.
 *
 * Returns a Date object whose ``.getTime()`` (Unix ms) is the
 * moment HA's local midnight occurred (or will next occur,
 * if we're past midnight today in haTz). Falls back to browser-
 * local midnight when ``haTz`` is missing or malformed.
 */
export function startOfDayInHaTz(now, haTz) {
    // (#1464) one rule for a day's start: the offset AT midnight, not at a
    // probe hours later (on a clock-change day that was an hour off).
    // (#1467) No zone reads the browser's zone through the same rule.
    const { y, m, d } = zonedDate(now.getTime(), haTz);
    return new Date(zonedDayStart(y, m, d, haTz));
}

const _offsetFmt = new Map();   // one formatter per zone ('' = the browser's)

/** Minutes the zone is ahead of UTC at `ms` (DST-aware via Intl); the browser's zone when `tz` is unset or unknown. */
export function zoneOffsetMin(ms, tz) {
    try {
        const key = tz || '';
        let f = _offsetFmt.get(key);
        if (!f) {
            f = new Intl.DateTimeFormat('en-US', { timeZone: tz || undefined, hourCycle: 'h23',
                year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
            _offsetFmt.set(key, f);
        }
        const p = Object.fromEntries(f.formatToParts(new Date(ms)).map((x) => [x.type, x.value]));
        const asUtc = Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour % 24, +p.minute, +p.second);
        return Math.round((asUtc - Math.floor(ms / 1000) * 1000) / 60e3);
    } catch (e) {
        return -new Date(ms).getTimezoneOffset();
    }
}

/** (#1464) The home's calendar date at `ms`: { y, m (0–11), d, dow (0 = Sunday) }. */
export function zonedDate(ms, tz) {
    const l = new Date(ms + zoneOffsetMin(ms, tz) * 60e3);
    return { y: l.getUTCFullYear(), m: l.getUTCMonth(), d: l.getUTCDate(), dow: l.getUTCDay() };
}

/** (#1464) 'YYYY-MM-DD' of the home's day at `ms`. */
export function zonedYmd(ms, tz) {
    const { y, m, d } = zonedDate(ms, tz);
    return `${y}-${String(m + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
}

/**
 * (#1464) The first moment of the home's day y-m-d, as ms. `m` counts from 0,
 * and a day or month past the end rolls on as in Date.UTC (day 0 is the last
 * day of the month before). Where a clock change skips midnight, the day
 * starts at its first hour.
 */
export function zonedDayStart(y, m, d, tz) {
    const utc = Date.UTC(y, m, d);
    const guess = utc - zoneOffsetMin(utc, tz) * 60e3;
    const t = utc - zoneOffsetMin(guess, tz) * 60e3;
    return zonedDate(t, tz).d === new Date(utc).getUTCDate() ? t : guess;
}

/**
 * (#1467) The moment the home's clock reads y-m-d hh:mm, as ms (`m` from 0;
 * overflow rolls as in Date.UTC). A time that comes twice on a clock-change
 * day is the first one. A time the change skips moves on by the skipped span:
 * 02:30 on the day the clock jumps from 02:00 to 03:00 is 03:30.
 */
export function zonedClock(y, m, d, hh, mm, tz) {
    const wall = Date.UTC(y, m, d, hh, mm);
    // the offsets a day either side: one of them is the one in force at that wall time
    const before = zoneOffsetMin(wall - 864e5, tz), after = zoneOffsetMin(wall + 864e5, tz);
    const hits = [before, after].map((o) => wall - o * 60e3)
        .filter((t) => t + zoneOffsetMin(t, tz) * 60e3 === wall);
    return hits.length ? Math.min(...hits) : wall - before * 60e3;
}

/**
 * (#1467) The next moment after `refMs` when the home's clock reads 'HH:MM':
 * on the home's day of `refMs`, else on its next day. Null when `hhmm` is not
 * a clock time. A time typed in the card means the home's clock, as every
 * time the card shows does (#1321) and as the voice command reads one.
 */
export function nextZonedClock(hhmm, refMs, tz) {
    const c = /^(\d{1,2}):(\d{2})/.exec(String(hhmm || ''));
    if (!c) return null;
    const h = Number(c[1]), mi = Number(c[2]);
    const { y, m, d } = zonedDate(refMs, tz);
    const today = zonedClock(y, m, d, h, mi, tz);
    return today > refMs ? today : zonedClock(y, m, d + 1, h, mi, tz);
}
