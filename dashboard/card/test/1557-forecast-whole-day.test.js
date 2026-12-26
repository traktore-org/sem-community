/**
 * (#1557) Insights → Forecast, Today: the dotted "expected" line runs over
 * the whole day.
 *
 * It was drawn from the recorded history of the forecast power sensor, and
 * that history ends at the current hour. Today it now takes the hours of
 * the forecast itself, the ones the Plan screen draws. An hour the forecast
 * does not name keeps what was recorded. Yesterday stays recorded history.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bucketsFor } from '../src/util/next-history.js';
import { mount, S, TZ, text } from './card-harness.js';

// after the harness: it stands in for lit
const { WS_SOLAR_FORECAST } = await import('../src/cards/sem-next-plan-card.js');

const ID = 'sensor.sem_';
const states = () => ({ [ID + 'solar_power']: S(0), [ID + 'forecast_power_now_w']: S(0), [ID + 'forecast_today_kwh']: S(6) });

/** The card on the Forecast tab with recorded hours 0 to 5 only, and a forecast that names 13:00 and 23:00. */
async function card(period, whHours) {
    const el = mount('sem-next-insights-card', states());
    const b = bucketsFor(period, new Date(), { tz: TZ });
    el.__ws = [];
    el._hass.callWS = async (m) => { el.__ws.push(m.type); return m.type === WS_SOLAR_FORECAST ? { wh_hours: whHours(b) } : {}; };
    el._tab = 'forecast';
    el._period = period;
    await el._load();
    await Promise.resolve();
    const recorded = Array.from({ length: 24 }, (_, i) => (i < 6 ? 400 : null));
    el._hist = { key: 'k', buckets: b, series: { [ID + 'solar_power']: new Array(24).fill(null), [ID + 'forecast_power_now_w']: recorded } };
    return el;
}
const named = (b) => ({ [new Date(b.starts[13]).toISOString()]: 1500, [new Date(b.starts[23]).toISOString()]: 700 });
const at = (el, hour) => { el._hover = hour; return text(el._forecastTab()); };

test('today: the expected line has the forecast hours to the end of the day', async () => {
    const el = await card('day', named);
    assert.equal(el.__ws.filter((t) => t === WS_SOLAR_FORECAST).length, 1);
    assert.match(at(el, 13), /1\.5 kW/);
    assert.match(at(el, 23), /0\.7 kW/);         // the last hour, with no recorded value
    assert.match(at(el, 3), /0\.4 kW/);          // not named by the forecast: what was recorded
});

test('today: a forecast with no hours leaves the recorded line as it was', async () => {
    const el = await card('day', () => ({}));
    assert.match(at(el, 3), /0\.4 kW/);
    assert.doesNotMatch(at(el, 13), /1\.5 kW/);
});

test('yesterday: recorded history only, and the forecast is not asked', async () => {
    const el = await card('yesterday', named);
    assert.equal(el.__ws.filter((t) => t === WS_SOLAR_FORECAST).length, 0);
    assert.match(at(el, 3), /0\.4 kW/);
    assert.doesNotMatch(at(el, 13), /1\.5 kW/);
});

test('the forecast is read again only after half an hour', async () => {
    const el = await card('day', named);
    el._histKey = ''; await el._load();
    assert.equal(el.__ws.filter((t) => t === WS_SOLAR_FORECAST).length, 1);
    el._fcAt -= 31 * 60e3;
    el._histKey = ''; await el._load();
    assert.equal(el.__ws.filter((t) => t === WS_SOLAR_FORECAST).length, 2);
});

test('a failed read keeps the hours of the last good one', async () => {
    const el = await card('day', named);
    el._hass.callWS = async () => { throw new Error('gone'); };
    el._fcAt -= 31 * 60e3;
    el._histKey = ''; await el._load();
    await Promise.resolve();
    assert.match(at(el, 13), /1\.5 kW/);
});
