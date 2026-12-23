"""(#1525) Homes for the sign tests: the real parser and the real read, with
counters that agree, disagree, stand still or are missing."""
from __future__ import annotations

import json
import math
import random
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

from custom_components.solar_energy_management.ha_energy_reader import _parse_prefs

MODES = ("agree", "disagree", "stuck", "missing")
SOLAR = {"type": "solar", "stat_energy_from": "sensor.pvk", "stat_rate": "sensor.pv"}


def bat(s="sensor.a", kind="standard", n=1):
    d = {"type": "battery", "stat_energy_from": f"sensor.out{n}",
         "stat_energy_to": f"sensor.in{n}"}
    if kind == "per_direction":
        return {"type": "battery", "stat_energy_to_home": f"sensor.out{n}",
                "stat_energy_from_solar": f"sensor.in{n}", "stat_rate": s,
                "power_config": {"stat_rate_to_home": "sensor.dis"}}
    if kind == "two":
        return {**d, "power_config": {"stat_rate_from": "sensor.dis",
                                      "stat_rate_to": "sensor.chg"}}
    if kind == "none":
        return {**d, "stat_rate": s}
    return {**d, "stat_rate": s + ("_inverted" if kind == "inverted" else ""),
            "power_config": {"stat_rate_inverted" if kind == "inverted"
                             else "stat_rate": s}}


def grid(s="sensor.meter", kind="standard", n=""):
    d = {"type": "grid", "stat_energy_from": "sensor.imp" + n,
         "stat_energy_to": "sensor.exp" + n}
    if kind == "two":
        return {**d, "power_config": {"stat_rate_from": "sensor.g_in",
                                      "stat_rate_to": "sensor.g_out"}}
    if kind == "none":
        return {**d, "stat_rate": s}
    return {**d, "power_config": {"stat_rate_inverted" if kind == "inverted"
                                  else "stat_rate": s}}


class Home:
    """``b`` and ``g``: the true watts in SEM's sign. ``way``: how a sensor
    shows them (+1 SEM's sign, -1 Home Assistant's)."""

    def __init__(self, reader, *src, way=None, cfg=None, store=None, basis=None,
                 brand=None, b=0.0, g=0.0, solar=None, fresh=False, warm=0):
        self.reader_cls, self.src = reader, src
        self.b, self.g, self.solar = b, g, solar
        self.way = {"sensor.a": 1, "sensor.b": -1, "sensor.meter": 1,
                    "sensor.meter2": 1, **(way or {})}
        self.kwh = dict.fromkeys(
            "sensor.in1 sensor.out1 sensor.in2 sensor.out2 sensor.imp sensor.exp "
            "sensor.imp2 sensor.exp2 sensor.pvk".split(), 100.0)
        self.mode, self.now, self.brand = "agree", 1_000_000.0, brand
        self.cfg, self.warm = dict(cfg or {}), warm
        self.registry = {}              # entity id → registry id
        self.start(store, basis, fresh)

    def start(self, store=None, basis=None, fresh=False):
        hass = MagicMock()
        hass.states.get = self._get
        hass.states.async_all = MagicMock(return_value=[])
        self.r = r = self.reader_cls(hass, dict(self.cfg))
        # an owner no brand table knows, unless a brand is given
        r._entity_owner = lambda e: (self.brand or "template", None)
        r._now_wall = lambda: self.now
        r._registry_id = lambda e: self.registry.get(e)
        r._entity_with_id = lambda i: next(
            (e for e, v in self.registry.items() if v == i), None)
        if fresh:
            r.restore_sign_state({}, None, fresh=True)
        elif store is not None:
            r.restore_sign_state(store, basis)
        r._sign_vote_warmup = self.warm
        self.settings(*self.src)

    def settings(self, *src):
        self.src = src
        self.r.set_energy_dashboard_config(_parse_prefs(MagicMock(), {
            "energy_sources": list(src), "device_consumption": []}, quiet=True))

    def save(self):
        """As the file holds it."""
        return json.loads(json.dumps(
            [self.r.export_sign_state(), self.r.export_battery_basis()]))

    def reload(self, *src, cfg=None):
        saved = self.save()
        self.src = src or self.src
        self.cfg = self.cfg if cfg is None else dict(cfg)
        self.start(*saved)

    def _get(self, e):
        def st(v, u):
            return NS(state=str(v), attributes={"unit_of_measurement": u},
                      last_updated=None, last_changed=None, last_reported=None,
                      entity_id=e)
        if e in self.kwh:
            return None if self.mode == "missing" else st(self.kwh[e], "kWh")
        if e in self.way:
            return st((self.g if "meter" in e else self.b) * self.way[e], "W")
        x = {"sensor.dis": max(0, -self.b), "sensor.chg": max(0, self.b),
             "sensor.g_in": max(0, -self.g), "sensor.g_out": max(0, self.g)}
        if self.solar is not None:
            x["sensor.pv"] = self.solar
        return st(x[e], "W") if e in x else None

    def cycle(self, n=1, dt=10.0):
        p = None
        for _ in range(n):
            p = self.r.read_power()
            self.now += dt
            if self.mode in ("agree", "disagree"):
                lie = self.mode == "disagree"
                if self.b:
                    for k in "12":
                        self.kwh[("sensor.in" if (self.b > 0) != lie
                                  else "sensor.out") + k] += 0.1
                if self.g:
                    for k in ("", "2"):
                        self.kwh[("sensor.exp" if (self.g > 0) != lie
                                  else "sensor.imp") + k] += 0.1
        return p


def signs(home, p) -> tuple:
    """Per battery and for the grid: +1 read right, -1 the wrong way round."""
    def one(got, true):
        return 0 if not got else (1 if got * true > 0 else -1)
    units = [b.power_w for b in p.batteries.values()] or [p.battery_power]
    return (*(one(w, home.b) for w in units), one(p.grid_power, home.g))


SEM_WAY = {"sensor.a": 1, "sensor.meter": 1}
HA_WAY = {"sensor.a": -1, "sensor.meter": -1, "sensor.meter2": -1}
FLIP = {"battery_sign_user_flip": True, "grid_sign_user_flip": True,
        "grid_sign_user_flip_source": "combined:sensor.meter"}


def _no_record(saved):
    saved[0].pop("battery_learned_on", None)
    saved[0].pop("grid_source", None)
    return saved


#: name → (sources, way, brand, flip options, how the counters ran before
#: the update, a change to the store)
ROWS = {
    "known brand, standard, learned": ((bat(), grid()), SEM_WAY, "huawei_solar", {}, "agree", None),
    "standard, learned negate": ((bat(), grid()), HA_WAY, None, {}, "agree", None),
    "standard, learned as-is": ((bat(), grid()), SEM_WAY, None, {}, "agree", None),
    "standard, unlearned, SEM way": ((bat(), grid()), SEM_WAY, None, {}, "stuck", None),
    "standard, unlearned, HA way": ((bat(), grid()), HA_WAY, None, {}, "stuck", None),
    "no direction asked, unlearned": ((bat(kind="none"), grid(kind="none")), SEM_WAY, None, {}, "stuck", None),
    "inverted right, learned": ((bat(kind="inverted"), grid(kind="inverted")), SEM_WAY, None, {}, "agree", None),
    "inverted wrong, learned": ((bat(kind="inverted"), grid(kind="inverted")), HA_WAY, None, {}, "agree", None),
    "inverted wrong, brand default": ((bat(kind="inverted"),), HA_WAY, "goodwe", {}, "stuck", None),
    "inverted right, brand default against it": ((bat(kind="inverted"),), SEM_WAY, "goodwe", {}, "stuck", None),
    "two sensors": ((bat(kind="two"), grid(kind="two")), {}, None, {}, "agree", None),
    "per direction, learned": ((bat(kind="per_direction"),), HA_WAY, None, {}, "agree", None),
    "per direction, unlearned": ((bat(kind="per_direction"),), HA_WAY, None, {}, "stuck", None),
    "two batteries, learned": ((bat("sensor.a"), bat("sensor.b", "inverted", 2), grid()), {}, None, {}, "agree", None),
    "two batteries, unlearned": ((bat("sensor.a"), bat("sensor.b", "standard", 2)), {}, None, {}, "stuck", None),
    "flip over a wrong learned sign": ((bat(), grid()), SEM_WAY, None, FLIP, "disagree", None),
    "flip, standard, unlearned": ((bat(), grid()), HA_WAY, None, FLIP, "stuck", None),
    "flip, inverted right, wrong learned sign": ((bat(kind="inverted"), grid(kind="inverted")), SEM_WAY, None, FLIP, "disagree", None),
    "flip, inverted wrong, unlearned": ((bat(kind="inverted"), grid(kind="inverted")), HA_WAY, None, FLIP, "stuck", None),
    "flip over a brand default": ((bat(),), SEM_WAY, "goodwe", FLIP, "stuck", None),
    "no sensor on record": ((bat(), grid()), HA_WAY, None, {}, "agree", _no_record),
    "swapped counters, known brand": ((grid(),), SEM_WAY, "huawei_solar", {}, "disagree", None),
    "several meters, learned": ((grid(), grid("sensor.meter2", "standard", "2")), HA_WAY, None, {}, "agree", None),
    "several meters, unlearned": ((grid(), grid("sensor.meter2", "standard", "2")), HA_WAY, None, {}, "stuck", None),
}


def old_store(old_reader, row):
    """What the version before this one saved on this home: learned with no
    flip, then the tap, then two more cycles."""
    src, way, brand, flip, learn, edit = ROWS[row]
    home = Home(old_reader, *src, way=way, brand=brand, b=1500.0, g=1000.0)
    home.mode = learn
    home.cycle(12)
    home.reload(cfg=flip)
    home.cycle(2)
    return (edit or (lambda s: s))(home.save())


def home_from(reader, row, saved, cfg=None):
    src, way, brand, flip, _, _ = ROWS[row]
    return Home(reader, *src, way=way, brand=brand, b=1500.0, g=1000.0,
                cfg=flip if cfg is None else cfg, store=saved[0], basis=saved[1])


def reads(reader, row, saved, mode):
    """The signs on the first read, and after 50 cycles."""
    home = home_from(reader, row, saved)
    home.mode = mode
    first = signs(home, home.cycle())
    return first, signs(home, home.cycle(49))


#: The reviewer's real-life homes: counter step kWh, seconds between counter
#: updates, battery kW, battery kWh, solar kW, load W, and the hours the
#: version before needed to learn the grid and the battery.
LIVES = {
    "10 Wh steps": (0.01, 10, 5, 10, 10, 350, 3.32, 0.12),
    "1 kWh steps": (1, 10, 5, 10, 8, 350, 10.32, 14.37),
    "1 kWh steps, no battery": (1, 10, 0, 0, 8, 350, 5.11, None),
    "0.1 kWh steps": (0.1, 10, 5, 10, 8, 350, 3.8, 0.51),
    "every 5 min": (0.01, 300, 5, 10, 8, 350, 3.32, 0.25),
    "every 15 min": (0.01, 900, 5, 10, 8, 350, 3.32, 0.75),
    "every hour": (0.001, 3600, 5, 10, 8, 350, 7.0, 3.0),
    "small battery": (0.01, 10, 0.8, 1.6, 0.8, 150, 1.2, 0.18),
    "small battery, 0.1 kWh": (0.1, 10, 0.8, 1.6, 0.8, 150, 2.32, 1.11),
    "small battery, 1 kWh": (1, 10, 0.8, 1.6, 0.8, 150, 13.89, 26.92),
    "low load, 1 kWh": (1, 10, 0, 0, 0, 130, 13.87, None),
    "winter, 1 kWh": (1, 10, 5, 10, 1.5, 350, 10.32, 17.7),
}


def live(name, seed=1, days=3):
    """Yields ``(seconds, battery W, grid W, counters)`` every 10 s from six
    in the evening: solar with clouds, a load that switches, a battery."""
    step, every, bat_kw, bat_kwh, pv, load, *_ = LIVES[name]
    rnd = random.Random(seed)
    raw = dict.fromkeys(("in", "out", "imp", "exp"), 100.0)
    shown, soc, spike, extra, clouds = {}, 0.3, 0, 0, 1.0
    for i in range(int(days * 8640)):
        hour = (i * 10 / 3600 + 18) % 24
        if i % 6 == 0:
            clouds = min(1, max(0.1, clouds + rnd.uniform(-0.2, 0.2)))
        sun = (pv * 1000 * max(0, math.sin((hour - 7) / 11 * math.pi)) * clouds
               if 7 < hour < 18 else 0)
        if spike > 0:
            spike -= 1
        elif rnd.random() < 1 / 120:
            spike, extra = rnd.choice([1, 6, 18]), rnd.choice([800, 1500, 2000])
        use = (load * rnd.uniform(0.8, 1.2) * (1.6 if 17 < hour < 23 else 0.7)
               + (extra if spike > 0 else 0))
        bat_w = max(-bat_kw * 1000, min(bat_kw * 1000, sun - use - 30)) if bat_kw else 0
        if spike > 0 and rnd.random() < 0.2:
            bat_w *= 0.5
        if (bat_w > 0 and soc >= 1) or (bat_w < 0 and soc <= 0.1):
            bat_w = 0
        if bat_kw:
            soc += bat_w * 10 / 3.6e6 / bat_kwh
        grid_w = sun - use - bat_w
        raw["in" if bat_w > 0 else "out"] += abs(bat_w) * 10 / 3.6e6
        raw["exp" if grid_w > 0 else "imp"] += abs(grid_w) * 10 / 3.6e6
        if i * 10 % every == 0:
            shown = {k: round(int(v / step + 1e-6) * step, 4) for k, v in raw.items()}
        yield i * 10.0, bat_w, grid_w, shown
