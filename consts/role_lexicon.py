"""#915 — what an integration's own vocabulary means, in SEM's terms.

This file is HAND-WRITTEN and is the judgement layer of the roster arc. The
crawler (``scripts/crawl_integration_roster.py``) supplies the corpus — every
``translation_key`` an integration declares in its own repository — and these
rules decide which of those keys is a role SEM can use.

**Why the rules match a translation key and never an entity_id.** A
``translation_key`` is the integration author's own semantic label for a
control: ``storage_maximum_discharging_power`` means that thing whatever the
user renamed the entity to, and in every language. An entity_id is the user's
rename. Matching the first is reading metadata Home Assistant already records;
matching the second is guessing — the distinction bug class 42 turns on
("does HA already record this as metadata?").

**What these rules may NOT decide.** A unit, a device class, or a sign
convention. Those are physical facts about one installation and are not
declared anywhere upstream; the crawl is structurally incapable of producing
them, which is what keeps the #530 door shut (web-research "support" is a
false-positive generator). A role proposed here is a candidate the local
entity registry must confirm and the user must accept — never a binding.

Adding a rule is a deliberate act: it widens what SEM will propose across
every mined brand at once. Prefer a ``not`` clause over a narrower ``any``
clause when excluding a near-miss, so the rule keeps reading as "this role,
except", which is the shape the next reader can extend.
"""

from __future__ import annotations

import re as _re
from typing import Any, Dict, Final

#: (#1141, #1144) The key of a number that limits a whole site's current:
#: Zaptec's installation ``available_current`` (and its per-phase twins).
#: Every charger on the site shares it, and the owner sets it to protect the
#: main fuse (#804). SEM never writes it — not as an offer, not from a save.
SITE_CURRENT_KEY: Final[str] = r"(^|_)available_current"


#: role -> matching rule. ``platform`` is the HA entity domain the role must
#: live in; ``any`` is a tuple of regexes of which one must match the declared
#: key; ``not`` disqualifies. Regexes are matched case-insensitively with
#: ``re.search`` against the translation key alone. (#1222) ``brand_any`` maps
#: an integration domain to more ``any`` regexes that count for that one
#: integration only: words that are the role in one brand and something else
#: in the rest. Each one is a whole key, ``^…$``.
ROLE_RULES: Final[Dict[str, Dict[str, Any]]] = {
    # ── battery control ────────────────────────────────────────────────
    "battery_discharge_limit": {
        "platform": "number",
        # (#1158) ``battery_discharging_power`` as a NUMBER is the limit an
        # inverter without watt registers offers, in percent of its rating
        # (a reading of that name is a sensor, and never matches here).
        "any": (r"max.*discharg.*power", r"discharg.*power.*(limit|max)",
                r"storage_maximum_discharging", r"discharge_power_limit",
                r"^battery_discharging_power$"),
        # a current register is amperes: writing watts into it is the #749
        # bug this project already shipped once
        "not": (r"current", r"soc", r"percent", r"cutoff", r"voltage"),
    },
    "battery_charge_limit": {
        "platform": "number",
        "any": (r"max.*charg.*power", r"charg.*power.*(limit|max)",
                r"storage_maximum_charging", r"ac_charge_power"),
        "not": (r"discharg", r"current", r"soc", r"percent", r"voltage"),
    },
    # (#1166) The level at which the inverter itself stops charging the pack
    # (an end-of-charge or charge cut-off SOC, an "upper limit"). SEM only
    # READS it: Force charge ends on a pack that takes no more at its own
    # level, which may sit below 90 %. It stands BEFORE the target rule on
    # purpose — the rules are first-match, and these names are the user's
    # standing limit, never a target SEM may write.
    "battery_charge_end_soc": {
        "platform": "number",
        "any": (r"(?:^|_)soc_upper_limit",
                r"(?:^|_)(max|maximum|upper)_(\w+_)?charg\w*_soc(?:_|$)",
                r"charg\w*_cut_?off_(soc|capacity)",
                r"end_of_charge", r"(?:^|_)charge_end_soc"),
        "not": (r"power", r"current", r"voltage", r"^system_", r"global",
                r"discharg", r"(?:^|_)(min|minimum|lower)", r"couple",
                r"backup", r"off_?grid", r"eps", r"peak_shaving",
                r"smart_load", r"generator", r"grid_peak", r"^charge_state_"),
    },
    # (#1358) The twin of the end-of-charge level: where the inverter
    # itself STOPS DISCHARGING the pack on grid (Huawei "End-of-discharge
    # SOC"). SEM only READS it — the night plan never counts the battery
    # below it. A backup / EPS / off-grid reserve is a different level (it
    # holds energy for a grid outage), so it is not this role.
    "battery_discharge_end_soc": {
        "platform": "number",
        "any": (r"(?:^|_)soc_lower_limit",
                r"(?:^|_)(min|minimum|lower)_(\w+_)?discharg\w*_soc(?:_|$)",
                r"discharg\w*_cut_?off_(soc|capacity)",
                r"end_of_discharge", r"(?:^|_)discharge_end_soc"),
        "not": (r"power", r"current", r"voltage", r"^system_", r"global",
                r"(?:^|_)(max|maximum|upper)", r"couple",
                r"backup", r"off_?grid", r"eps", r"peak_shaving",
                r"smart_load", r"generator", r"grid_peak", r"^charge_state_"),
    },
    "battery_target_soc": {
        "platform": "number",
        # ``soc`` must be a whole SEGMENT. Unanchored, it matched SENEC's
        # ``sockets_1_upper_limit`` and ``sockets_1_time_limit`` — the
        # letters s-o-c inside "sockets" — and offered a switchable wall
        # socket's schedule as the battery's charge target.
        # (#950) ``capacity_control`` used to be an alternative here, and on
        # a live Huawei it matched ``storage_capacity_control_soc_peak_shaving``
        # — the PEAK SHAVING threshold, offered to the user as their battery's
        # charge target with a one-click accept. Huawei's capacity-control
        # family is a peak-shaving feature, not a target; there is no brand
        # whose target SOC is named only by those two words.
        # (#1158) ``grid_max_charge`` is the level a grid charge stops at on
        # an inverter that has a grid-charge switch and no program groups:
        # the target of exactly the charge that switch starts.
        "any": (r"(target|charge|end).*(?:^|_)soc(?:_|$)",
                r"(?:^|_)soc(?:_|$).*(limit|target)",
                r"(?:^|_)grid_max_charge$"),
        # (#810, @Azlinon on real EG4 hardware) A declared key is not
        # automatically a key SEM may WRITE. He named three that look like a
        # target SOC and are not: ``system_charge_soc_limit`` is the global
        # ceiling for the battery bank ("recommended 101 for EG4 batteries",
        # not a per-cycle target), ``soc_cutoff`` belongs to the on/off-grid
        # transition, and ``ac_couple_end_soc`` configures an AC-coupled
        # grid-tie inverter. Proposing any of them behind a one-click button
        # would hand a user a register the vendor says to leave alone.
        "not": (r"power", r"current", r"voltage", r"^system_", r"cutoff",
                # (#950) a peak-shaving floor answers "how deep may the grid
                # peak push me", never "how full should I get"
                r"peak_shaving",
                r"couple", r"backup", r"global", r"off_?grid", r"eps",
                # a smart-load threshold decides when a SECOND load runs,
                # not how full the pack should be
                r"smart_load", r"generator", r"grid_peak",
                # (#810) a START threshold says when AC charging begins, not
                # how full the pack may get
                r"(?:^|_)start(?:_|$)",
                # A protection FLOOR is not a target, and confusing the two
                # is not a near miss — it inverts the knob. Write "charge to
                # 80" into "never discharge below" and the pack stops
                # discharging at 80 %, which is the opposite of the request.
                # Growatt, Sigen, Solis, Sungrow and Sunsynk each declare
                # both halves under names one word apart.
                r"(?:^|_)(min|minimum|lower)", r"discharg",
                # `charge_state_*` is Tesla's VEHICLE API namespace: the
                # Fleet/Tessie/Teslemetry integrations speak for the car AND
                # the Powerwall through one vocabulary, and
                # `charge_state_charge_limit_soc` is how full the CAR should
                # be (bug class 68 wearing a house's clothes).
                r"^charge_state_"),
    },
    # Two roles that used to be one, and the difference is whether SEM may
    # WRITE. Sessy's "power strategy" is a control-mode select: the setpoint
    # is ignored unless the strategy is the API value, so the generic adapter
    # switches it every cycle (`_set_strategy`). Huawei's working mode,
    # Victron's ESS mode, Deye's work mode are POLICY selectors — #845 drew
    # the line: "nothing in SEM may ever WRITE a policy selector, that
    # boundary is the user's". One role for both would have offered to bind
    # Victron's `system_ess_mode` to the key the adapter writes.
    # (#941/#809) a signed power SETPOINT: the number SEM writes its
    # requested watts to (Victron's ESS grid setpoint; Sessy's power
    # setpoint). A limit caps, a setpoint commands — different roles, and
    # the per-phase, reactive and microgrid variants are none of SEM's.
    "battery_power_setpoint": {
        "platform": "number",
        "any": (r"acpowersetpoint$", r"^power_setpoint$", r"grid_setpoint$"),
        "not": (r"reactive", r"frequency", r"voltage", r"microgrid",
                r"_l[123]_", r"setpoint2", r"limit", r"max", r"min"),
    },
    "battery_power_strategy": {
        "platform": "select",
        "any": (r"^battery_strategy$", r"^power_strategy$"),
    },
    "battery_strategy": {
        "platform": "select",
        "any": (r"working_mode", r"work_mode", r"operating_mode",
                r"operation_mode", r"energy_pattern", r"ess_mode"),
        # Viessmann's ``dhw_operating_mode`` is domestic hot water: a heat
        # pump's operating mode reads exactly like a battery's and drives
        # something else entirely.
        "not": (r"grid_code", r"phase", r"dhw", r"water", r"heating",
                r"room", r"circuit", r"holiday", r"comfort", r"ventilat"),
    },
    "battery_force_charge": {
        "platform": "switch",
        "any": (r"force.*charg", r"forcible.*charg", r"quick_charge",
                r"ac_charge(_enable)?$"),
        # (#1158) A ``grid_charging`` switch is two different things. In
        # the stick-logger profiles it charges the pack from the grid while
        # it is on, up to ``grid_max_charge``. Elsewhere the same words are
        # a permission ("the battery MAY charge from the grid"), which
        # starts nothing — so the word counts for that one integration.
        "brand_any": {"solarman": (r"^battery_grid_charging$",)},
        "not": (r"discharg",),
    },
    # ── EV charger control ────────────────────────────────────────────
    "ev_current_control": {
        "platform": "number",
        # A CHARGER's current control, and nothing else that happens to be a
        # current. Written as known control names plus an EV/charger context
        # rather than as "anything with current in it", because the loose
        # form matched an INVERTER's AC input limits — Victron's
        # ``ac1_input_current_limit`` and ``remote_panel_current_limit`` were
        # being offered as an EV charger control (found sweeping the open
        # hardware requests, #809). A battery's ``charge_current`` is the
        # same trap from the other side.
        "any": (r"^charger_(max_)?current$", r"^charge_current_limit$",
                r"^charging_current_(set|limit|max)$", r"ac_charger_.*current",
                r"^(ev|evse)_.*current", r"ev.?charg.*current",
                r"^maximum_current$",
                r"^current_set$", r"^set_current$", r"^current_setpoint$",
                # Wallbox (core) — the key SEM's own discovery has driven
                # since v1.4; `maximum_icp_current` is the installation's
                # contracted limit and is NOT matched. Learned by challenging
                # the roster against the hardware matrix (#915).
                r"^maximum_charging_current$"),
        # Names that mean "the charger's current" ONLY on a charger: go-e's
        # `amp` (its API's own word since v1) and OpenEVSE's `charge_rate`.
        # On an inverter a `charge_rate` is watts into a pack. The crawler
        # applies these for kind=charger and nowhere else.
        # (#1096) A plain ``charging_current`` number is the same: on a
        # charger it is the current it offers the car; on an inverter it is
        # the battery's charge limit — the #809 trap — so it is never in
        # the general list above.
        # (#915) The same holds for the bare ``current_limit`` (GARO),
        # ``virtual_current`` (Heidelberg) and ``current_intensity`` (V2C):
        # nothing else names its current without saying what it limits.
        "charger_only_any": (r"^amp$", r"^charge_rate$",
                             r"^charging_current$", r"^current_limit$",
                             r"^virtual_current$", r"^current_intensity$"),
        # (#1141) ``available_current`` is a whole site's limit: Zaptec's
        # installation current, which every charger on the site shares and
        # the owner sets as a grid guard (#804, 3x25 A). It is never one
        # charger's control, whatever else matches it.
        "not": (r"phase", r"offline", r"failsafe", r"voltage", r"power",
                r"\bmin\b", r"_min_", r"minimum", r"energy",
                r"input", r"^ac\d", r"aes", r"remote_panel", r"bulk",
                r"absorption", r"grid", SITE_CURRENT_KEY),
    },
    "ev_charge_mode": {
        "platform": "select",
        "any": (r"^ev_charg(e|ing)_mode", r"charger_mode",
                r"^charg(e|ing)_mode$"),
        # (#941) ``charger_mode`` also sits inside ``evcharger_model`` (a
        # model number) and ``solarcharger_mode`` (the MPPT) — Victron's
        # register table declares both beside the real ``evcharger_mode``.
        "not": (r"battery", r"ctrl", r"inverter", r"output", r"^ac_", r"^dc_",
                r"model", r"solarcharger", r"mppt"),
    },
    # ── read-side specs (they widen _SPEC_REGISTRY_KEYS, nothing else) ─
    "battery_capacity_spec": {
        "platform": "sensor",
        "any": (r"(rated|usable|nominal|total).*capacity",
                r"capacity.*(rated|nominal)", r"^battery_capacity$"),
        "not": (r"remaining", r"percent", r"today", r"state_of"),
    },
    "system_size_spec": {
        "platform": "sensor",
        # ``rated_power`` unanchored is inside "solar_gene|rated_power" —
        # SENEC's live production sensor was being offered as the system's
        # nameplate size. Same class as the "sockets"/"soc" collision above.
        "any": (r"^(rated|nominal|maximum)_(active_)?power$",
                r"(?:^|_)rated_power"),
        # Huawei declares ``charger_rated_power`` beside
        # ``inverter_rated_power``: the optional EV charger's nameplate, not
        # the system's. Picked first by sort order, it would have reported a
        # 7 kW house on a 10 kW inverter.
        "not": (r"battery", r"today", r"generated", r"charger"),
    },
}

#: READ roles — the three sensors SEM cannot run without, and the SOC.
#: These identify WHICH entity plays a role, never which way it counts: a sign
#: convention is a fact about one installation and SEM already auto-detects it
#: (``sensor_reader``). A read guess the user confirms costs a wrong number on
#: a screen; that is the side of bug class 42 where guessing is allowed.
READ_ROLE_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "solar_power": {
        "platform": "sensor",
        "any": (r"^(pv|solar|input)_power$", r"^power_pv", r"pv_active_power",
                r"^solar_generation", r"^inverter_input_power$",
                # the sum of all strings, named "total" (#810, EG4)
                r"^(pv|solar)_total_power$", r"^total_(pv|solar)_power$",
                # (#915) word order and the "instant" family of real
                # integrations: Fronius ``power_photovoltaics``, Powerwall
                # ``solar_instant_power``, Enphase ``current_power_production``
                # (NOT the bare ``power_production``: a smart meter's export),
                # Growatt ``mix_wattage_pv_all`` (the sum of all strings).
                r"^power_photovoltaics?$", r"^(pv|solar)_instant_power$",
                r"^current_power_production$", r"(^|_)wattage_pv_all$"),
        "not": (r"^(?!(pv|solar)_total_power$|total_(pv|solar)_power$).*total",
                r"today", r"daily", r"yesterday", r"month",
                r"forecast", r"string", r"pv\d", r"mppt"),
    },
    "grid_power": {
        "platform": "sensor",
        # (#947 audit) The spellings below were found by scanning every CACHED
        # vocabulary for grid-meter-shaped keys the lexicon did not match — 98
        # across 46 domains. Word order is the recurring miss: Fronius declares
        # ``power_grid``, not ``grid_power``, and SEM ships support for it.
        # Every addition is ANCHORED to a whole key. A loose ``power_consumption``
        # was deliberately NOT added: it would take lambda_heat_pumps,
        # idm_heatpump and kia_uvo as grid meters, which is #947's own bug class
        # committed a second time.
        "any": (r"^grid_(active_)?power$", r"^power_meter_active_power$",
                r"grid_exchange", r"^meter_active_power$", r"^grid_net_power$",
                r"^power_grid$",              # fronius
                r"^grid_power_signed$",       # anker_solix
                r"^site_grid_power$",         # enphase_ev
                r"^input_grid_power$",        # silla_prism
                r"^power_flow_grid$",         # tibber
                r"^site_instant_power$"),     # powerwall (the site meter)
        "not": (r"today", r"daily", r"total", r"phase", r"l1", r"l2", r"l3",
                r"import_energy", r"export_energy"),
    },
    # Some brands never publish a combined grid sensor — they publish the
    # two directions as separate positive magnitudes, which is why SEM
    # carries IMPORT_PATTERNS / EXPORT_PATTERNS and a split-pair reader at
    # all (pattern E, Growatt). Those lists are entity-id guesses; these are
    # the same question asked of the integration's own declared names.
    # Anker's official integration is the case in hand (#869): it declares
    # ``grid_import_power`` and ``grid_export_power`` and no combined one.
    "grid_import_power": {
        "platform": "sensor",
        "any": (r"^grid_import_power$", r"^import_from_grid", r"^import_power$",
                r"^grid_imported_power$", r"^from_grid_power$",
                r"^consumption_from_grid", r"^pac_to_user",
                # (#947 audit) declared by real meters, previously unmatched
                r"^current_power_usage$",     # dsmr_reader
                # (#1189) core dsmr, the Dutch/Belgian smart meter. Its names
                # follow the user's language (EN "Power consumption", NL
                # "Energieverbruik", DE "Stromverbrauch"); this key does not.
                r"^current_electricity_usage$",
                r"^power_grid_import$",       # fronius
                r"^power_from_grid$",         # mypv (AC-THOR)
                r"^power_flow_from_grid$",    # tibber
                r"^gridconsumedpower$"),      # senec
        # (#1222) P1 Monitor calls its meter's pair ``power_consumption`` /
        # ``power_production``, and a Tibber Pulse ``power`` /
        # ``power_production``. Their names follow the user's language (NL
        # "Stroomverbruik", DE "Stromverbrauch"; Tibber DE "Energie"). The
        # keys do not, but a heat pump, a car and a solar inverter use the
        # same words for their own power (lambda_heat_pumps, kia_uvo,
        # enphase_envoy). So the words count in these brands only.
        "brand_any": {"p1_monitor": (r"^power_consumption$",),
                      "tibber": (r"^power$",)},
        "not": (r"energy", r"today", r"daily", r"total", r"month", r"year",
                r"cumulative", r"phase", r"l1", r"l2", r"l3"),
    },
    "grid_export_power": {
        "platform": "sensor",
        "any": (r"^grid_export_power$", r"^export_to_grid", r"^export_power$",
                r"^grid_exported_power$", r"^to_grid_power$", r"^pac_to_grid",
                # (#947 audit) declared by real meters, previously unmatched
                r"^current_power_return$",    # dsmr_reader
                r"^current_electricity_delivery$",  # (#1189) core dsmr
                r"^power_grid_export$",       # fronius
                r"^power_to_grid$",           # growatt_modbus
                r"^power_flow_to_grid$",      # tibber
                r"^feed_in_power$",           # huawei_solar
                r"^feedinpower$"),            # solax_cloud_api
        # (#1222) see grid_import_power: forecast_solar and enphase_envoy
        # use these words for SOLAR power
        "brand_any": {"p1_monitor": (r"^power_production$",),
                      "tibber": (r"^power_production$",)},
        "not": (r"energy", r"today", r"daily", r"total", r"month", r"year",
                r"cumulative", r"phase", r"l1", r"l2", r"l3", r"limit"),
    },
    # (#1168) The price a kWh costs to BUY right now. Discovery only: the
    # tariff code still finds its price sensor by brand name. Only the keys
    # the integrations themselves declare are listed. Amber declares
    # ``current`` and ``forecasts`` for import, feed-in and controlled load
    # alike, so no key tells its directions apart: it gets no price role.
    # Octopus, aWATTar and the Nord Pool the roster lists declare no
    # translation keys. ``current_price`` is a common word: it counts in
    # ENTSO-e only.
    "import_price": {
        "platform": "sensor",
        "any": (r"^electricity_price$",       # tibber
                r"^current_interval_price$"),  # tibber_prices
        "brand_any": {"entsoe": (r"^current_price$",)},
        "not": (r"average", r"level", r"rank", r"rating", r"base", r"trend",
                r"phase", r"next", r"last", r"min", r"max", r"percent"),
    },
    # (#1081) The heat a heat pump has DELIVERED, as a rising kWh counter —
    # its own heat meter. With the electricity it used, SEM learns the
    # pump's real COP at each outdoor temperature. Only a lifetime total
    # counts: a daily/monthly one resets, and hot water, cooling or defrost
    # heat is not the space heat the curve is for. SEM only reads it.
    "heat_pump_heat_energy": {
        "platform": "sensor",
        "any": (r"thermal_energy", r"(?:^|_)heat_energy",
                r"produced_heat(ing)?", r"heat_meter", r"heat_quantity",
                r"heat_output_energy", r"thermal_energy_output"),
        "not": (r"daily", r"today", r"month", r"year", r"hour", r"week",
                r"consum", r"electric", r"input", r"cool", r"defrost",
                r"drinking", r"hot_water", r"dhw", r"tapping", r"water_heat",
                r"circulation", r"flow", r"current_yield", r"power", r"cop",
                r"temp", r"pool",
                # a counter that is not the lifetime one, or not the pump's
                r"yesterday", r"last", r"since", r"reset", r"session",
                r"cycle", r"solar", r"boiler", r"biomass", r"^bb_",
                r"pellet", r"wood", r"gas"),
    },
    "battery_power": {
        "platform": "sensor",
        "any": (r"^battery_(active_)?power$", r"^storage_.*charge_discharge_power$",
                r"^battery_charge_discharge_power$"),
        "not": (r"today", r"daily", r"total", r"soc", r"percent"),
    },
    "battery_soc": {
        "platform": "sensor",
        "any": (r"^(battery_)?state_of_(capacity|charge)$", r"^battery_soc$",
                r"^storage_state_of_capacity$"),
        "not": (r"target", r"limit", r"min", r"max", r"12v"),
    },
}

#: Vehicle roles. SEM never controls a car — it charges *towards* the car's
#: state (``vehicle_soc_entity`` / ``vehicle_range_entity``), so a car
#: integration's vocabulary is worth reading even though nothing is written.
VEHICLE_ROLE_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "vehicle_soc": {
        "platform": "sensor",
        # NOT bare ``battery_level``: every phone, sensor and pet feeder
        # declares one. A car says state-of-charge or ev-battery.
        "any": (r"state_of_charge", r"^soc$", r"^ev_battery_level$",
                r"^ev_soc", r"charge_state_of"),
        "not": (r"target", r"limit", r"12v", r"aux", r"minimum", r"profile"),
    },
    "vehicle_range": {
        "platform": "sensor",
        "any": (r"(ev_)?range$", r"remaining_range", r"electric_range",
                r"range_(electric|total)"),
        # ``added_range`` is what THIS session put in, not what the car has
        # left — a charger's odometer, not its fuel gauge. SEM asks the
        # second question and would read the first as an almost-empty car.
        "not": (r"fuel", r"gas", r"added", r"session", r"charged"),
    },
}

#: An integration earns the right to contribute ANY role only if its declared
#: vocabulary contains at least one of these. It is the two-signal rule from
#: ``_census_energy_shaped()`` applied to a repository instead of a registry:
#: a lone ``battery_level`` is a laptop, a pet feeder or a door sensor — the
#: first pass of this crawler put all three in the roster. An energy anchor is
#: a key no non-energy device declares.
ENERGY_ANCHORS: Final[tuple[Any, ...]] = (
    "solar", "pv_", "_pv", "photovolt", "inverter", "grid_", "_grid",
    "battery_power", "battery_charge", "battery_discharge", "charge_power",
    "discharge_power", "state_of_charge", "_soc", "soc_", "import_energy",
    "export_energy", "feed_in", "self_consumption", "wallbox", "charging_power",
    "battery_system", "battery_strategy", "p1_", "modbus_state",
)

#: A CAR, identified only by vocabulary no house has. Weak markers (``door``,
#: ``gear``, ``trip``, ``window``) put a Bosch smart-home controller and a pet
#: feeder in the vehicle bucket, so they are deliberately absent.
VEHICLE_MARKERS: Final[tuple[Any, ...]] = (
    "odometer", "mileage", "vin_", "ignition", "parking_brake", "combustion",
    "adblue", "engine_", "tyre_pressure", "tire_pressure", "fuel_level",
)

#: Not an energy system, whatever else it declares.
#: What says "this box charges a CAR" rather than "this box runs a house".
#: The distinction matters because both declare ``state_of_charge`` and
#: ``battery_power``, and on a charger those belong to the vehicle — feeding
#: them into SEM's house reads would corrupt the energy balance every cycle.
CHARGER_MARKERS: Final[tuple[Any, ...]] = (
    "evse", "charge_point", "chargepoint", "charging_cable", "cable_",
    "connector_", "charging_session", "session_energy", "rfid", "authoriz",
    "charger_max_current", "available_current", "charge_current_limit",
)

#: …and what says the same box ALSO runs the house, so it is not merely a
#: charger. Anker Solix declares ``max_evcharge_current`` next to a real PV
#: input and a real pack: it is a generator with a socket, not a wallbox.
GENERATOR_MARKERS: Final[tuple[Any, ...]] = (
    "pv_power", "solar_power", "input_power", "inverter", "photovolt",
    "storage_", "grid_active_power", "meter_active_power",
)

APPLIANCE_MARKERS: Final[tuple[Any, ...]] = (
    "feeder", "litter", "vacuum", "mower", "washer", "dryer", "dishwasher",
    "oven", "kettle", "humidifier", "purifier", "camera", "cadence",
    "pedal", "ebike", "printer", "cpu_", "ram_", "disk_", "toothbrush",
    # A fitness watch charges from the SUN and reports a battery — two
    # genuine energy anchors on a device that is not energy hardware
    # (Garmin declares `solar` and `battery_charge` beside `avg_spo2` and
    # `bedtime`). The health vocabulary is what tells them apart.
    # NOT a bare "sleep_": Ohme's `sleep_when_inactive` and Enphase's
    # `ac_battery_sleep_mode` are power states, not sleep tracking.
    "spo2", "heart_rate", "calories", "bedtime", "stress",
    "steps", "fitness", "badges", "workout",
    # …and a lighting/media cloud: `hdmi`, scenes, light zones
    "hdmi", "light_zone", "dreamview", "scene_select", "lightbar",
    # A UPS is a battery that is not a HOME battery: its `input_power` is
    # the mains feed, and reading it as solar would have told SEM the sun
    # shines out of a wall socket (Network UPS Tools, 23568 installs).
    # …and NOT "ups_": Victron's VE.Bus declares `ups_function`, which is a
    # real inverter's real setting.
    "battery_runtime",
    # (#1223) A marker ending in `_` must BEGIN a segment (see `says`):
    # `ram_` is in `telegram_timestamp` and `switching_program_enabled`.
    # NOTHING ELSE GOES IN THIS TUPLE WITHOUT BEING RUN AGAINST THE ROSTER
    # FIRST. Every marker here is a substring of a real vocabulary, and the
    # obvious ones are wrong: `brightness` matched the LED on Zaptec, Peblar,
    # SMA's EV charger and Anker; `load_percent` matched Growatt's
    # `storage_load_percentage`; `cloud_cover` and `precip` matched Sunsynk's
    # own solar FORECAST sensors. Each of those silently deleted a working
    # brand's roles. A marker must be a word only a non-energy device says.
)


def says(words: str, marker: str) -> bool:
    """(#1223, class 67) Does this vocabulary say ``marker``? EVERY test of a
    marker list goes through here, in the crawler and at runtime.

    A marker that ENDS in ``_`` names a whole segment, so it must also BEGIN
    one. ``ram_`` is computer memory in ``ram_usage``; in DSMR Reader's
    ``telegram_timestamp`` and a Stiebel Eltron heat pump's
    ``switching_program_enabled`` it is four letters of another word, and as
    a substring it called both of them appliances. A marker without that
    ``_`` is a stem and may sit inside a compound — ``dehumidifier`` and
    ``pvinverter`` are the words those brands really use. A leading ``_``
    (``_grid``) already says where the segment starts. So ``grid_`` no
    longer finds ``offgrid_`` or ``microgrid_``; measured, no brand's kind
    or roles moved for it."""
    if marker.endswith("_") and marker[:1].isalnum():
        return _re.search(r"(?<![a-z0-9])" + _re.escape(marker), words,
                          _re.I) is not None
    return marker in words


def says_any(words: str, markers: tuple[Any, ...]) -> bool:
    return any(says(words, m) for m in markers)


def count_said(words: str, markers: Any) -> int:
    return sum(1 for m in markers if says(words, m))

#: A battery role needs a BATTERY in the vocabulary. Midea's air conditioners
#: are "inverter" units and declare `work_mode`; Qvantum's heat pump declares
#: `operation_mode`. Read as a battery strategy those are nonsense, and no
#: key-level pattern can tell them apart — `work_mode` is `work_mode`. The
#: context is what differs: neither integration mentions a battery anywhere.
BATTERY_CONTEXT: Final[tuple[Any, ...]] = (
    "battery", "state_of_charge", "_soc", "soc_", "storage_", "ess_",
    "_ess", "accu", "pack_",
)

#: What only a BUILDING says. No car declares a grid connection, a PV input,
#: an MPPT tracker or an AC input — so a vocabulary carrying these is energy
#: hardware however much it also knows about a vehicle. Victron's GX declares
#: `ev_odometer` for the car plugged into it, one key out of 465, and that
#: single word reclassified the whole system controller as "a vehicle" —
#: throwing away 464 keys of inverter and battery vocabulary.
HOUSE_MARKERS: Final[tuple[Any, ...]] = (
    # NOT "ac_input"/"ac_output": to an air conditioner, AC is the appliance
    # (Midea's cloud integration claimed the house on it).
    "grid_", "pv_", "photovolt", "inverter", "mppt", "_grid_", "solar_yield",
)

#: The anchors strong enough to admit a NAME-ONLY row — one that mined a
#: vocabulary, passed the anchor test, but matched no SEM role. Deliberately
#: narrower than ENERGY_ANCHORS and written as prefixes: the loose `_grid`
#: matched a Formula 1 integration's starting grid, and `_soc` matched a
#: lighting cloud. Bug class 67 from the other side.
STRONG_ENERGY_ANCHORS: Final[tuple[Any, ...]] = (
    "solar", "photovolt", "pv_power", "inverter", "grid_", "evse",
    "wallbox", "charging_power", "state_of_charge", "battery_power",
    "battery_charge_", "battery_discharge", "session_energy",
    "charge_current", "export_power", "import_power", "feed_in",
)

#: …and the shape of an ELECTRICAL measurement. A brand that declares two of
#: these alongside a strong anchor is reporting watts, amps or kilowatt-hours,
#: which no watch and no light strip does.
UNIT_SHAPED_KEY: Final = _re.compile(
    r"(^|_)(w|kw|kwh|wh|a|v|hz)$|_(power|current|voltage|energy)(_|$)"
    r"|^(power|current|voltage|energy)_", _re.I)

#: role -> the TOP-LEVEL SEM option key it fills. A role listed here can be
#: accepted with one click: the Config card writes this key through
#: ``set_option``, which is the same path its own pickers use. A role absent
#: from this map cannot be written that way and must say so instead of
#: showing a button that would put an entity in the wrong place.
SEM_CONFIG_KEY_FOR_ROLE: Final[Dict[str, str]] = {
    "battery_discharge_limit": "battery_discharge_control_entity",
    "battery_target_soc": "battery_target_soc_entity",
    # (#1166) read only — see READ_ONLY_CONTROL_ROLES
    "battery_charge_end_soc": "battery_charge_end_soc_entity",
    # (#1358) read only — see READ_ONLY_CONTROL_ROLES
    "battery_discharge_end_soc": "battery_discharge_end_soc_entity",
    "battery_power_strategy": "battery_strategy_control_entity",
    "battery_force_charge": "battery_force_charge_switch",
    "battery_power_setpoint": "battery_force_discharge_control_entity",
    # the read side — SensorReader's own key names (#915: writing the
    # dashboard-shaped names instead read 0 W from a live inverter)
    "solar_power": "solar_production_sensor",
    "grid_power": "grid_power_sensor",
    "battery_power": "battery_power_sensor",
    "battery_soc": "battery_soc_sensor",
    # the split pair — SEM's own manual override keys, treated as explicit
    # intent by the reader (no sign autocorrect), which is exactly what a
    # confirmed proposal is
    "grid_import_power": "grid_import_power_entity",
    "grid_export_power": "grid_export_power_entity",
    # (#1081) the primary heat pump's heat meter — read only
    "heat_pump_heat_energy": "heat_pump_heat_energy_sensor",
}

#: Roles that only mean anything TOGETHER. A brand that declares one half of
#: the split grid pair and not the other is describing something else — a
#: single-direction meter reading, a load. SEM's own split reader audits the
#: pair for exclusivity (#661); the roster refuses to propose half of it.
PAIRED_ROLES: Final[tuple[Any, ...]] = (("grid_import_power", "grid_export_power"),)

#: (#956) Roles a brand may offer as a SERVICE instead of an entity. Keyed
#: like ROLE_RULES; matched against ``<domain>.<service>`` keys the crawler
#: mines from services.yaml. Whether a capability arrives as an entity or a
#: service is the integration author's choice — KEBA declares no current
#: entity and offers ``keba.set_current``; ABL offers both. An entity wins
#: when both exist (SEM's number-entity path), the service is the fallback.
SERVICE_ROLE_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "ev_current_control": {
        "platform": "service",
        "any": (r"\.set_current$", r"\.set_charging_current$",
                r"\.set_max_current$", r"\.set_charge_current$",
                r"\.set_amps?$"),
        "not": (r"failsafe", r"limit", r"phase"),
    },
}

#: (#956) the PER-CHARGER config key a service proposal lands in — the same
#: key the KEBA path has always used.
SERVICE_CONFIG_KEY_FOR_ROLE: Final[Dict[str, str]] = {
    "ev_current_control": "ev_charger_service",
}

#: Roles that live INSIDE a charger's own config, not at the top level.
#: Offering a one-click accept for these would write a charger's entity into
#: an install-wide key, so they are reported with a pointer to the EV
#: chargers section instead of a button.
PER_CHARGER_ROLES: Final[frozenset[str]] = frozenset({
    "ev_current_control", "ev_charge_mode",
})

#: (#1158) The key of a PROGRAM GROUP: the numbered charge programs some
#: inverters are driven through. Integrations and profiles name them
#: ``program_1_soc``, ``prog2_time``, ``slice_1_time``, ``time_point_1``
#: or ``timeslot_1``. On such an inverter the grid-charge switch is a
#: permission the programs use, not a command, and SEM drives it through
#: the program-group adapter. So a role read from a device profile is
#: offered only to an install that has no entity of this shape: what the
#: install has decides, never the name of a brand or a profile. A numbered
#: timed-charge WINDOW (``timed_charge_1_start``) is not a program group.
PROGRAM_GROUP_KEY: Final[str] = (
    r"(?:^|_)(?:prog(?:ram)?|slice|time_?point|time_?slot)_?\d+(?:_|$)")

#: Roles SEM names and WATCHES but must never write (#845). A proposal here
#: carries no button, and says so — the name is the value: the Config card
#: can tell a Victron owner "this is your ESS mode; SEM reads it, you set it".
OBSERVE_ONLY_ROLES: Final[frozenset[str]] = frozenset({"battery_strategy"})

#: (#1166) Roles bound with the same one-click accept as a control, whose
#: entity SEM only READS. Not observe-only: the user picks it, so it has a
#: config key. Nothing in SEM may write it; a test walks every service call.
READ_ONLY_CONTROL_ROLES: Final[frozenset[str]] = frozenset({
    "battery_charge_end_soc", "battery_discharge_end_soc"})

#: What the entity behind a role has to MEASURE for SEM to write or read it
#: correctly. Checked against the live state at proposal time: a key can be
#: named exactly like a power limit and be in amps, and the button used to
#: be offered anyway — discovery's explicit-unit gate never ran, because the
#: button writes the option directly. ``None`` = no unit expectation
#: (switches, selects).
UNIT_CLASSES: Final[Dict[str, frozenset[str]]] = {
    "power": frozenset({"W", "kW"}),
    # (#1158) a limit in percent of the pack's rating: SEM converts its
    # watts with the maximum discharge power the user has set
    "power_or_percent": frozenset({"W", "kW", "%"}),
    "percent": frozenset({"%"}),
    "current": frozenset({"A"}),
    # (#1081) a counter of energy, any size
    "energy": frozenset({"Wh", "kWh", "MWh"}),
}
ROLE_EXPECTED_UNIT: Final[Dict[str, str]] = {
    "battery_charge_limit": "power",
    "battery_discharge_limit": "power_or_percent",
    "battery_target_soc": "percent",
    "battery_charge_end_soc": "percent",       # (#1166)
    "battery_discharge_end_soc": "percent",    # (#1358)
    "battery_power": "power",
    "battery_soc": "percent",
    "solar_power": "power",
    "grid_power": "power",
    "grid_import_power": "power",
    "grid_export_power": "power",
    "heat_pump_heat_energy": "energy",       # (#1081)
    "ev_current_control": "current",
    "vehicle_soc": "percent",
}

#: The four option VALUES the generic adapter writes to a power-strategy
#: select, and their Sessy defaults. A proposal for that role is offered only
#: when every configured value is an option the select actually has — SEM
#: writes nothing it has not seen listed. (#751 was this mismatch, silent.)
STRATEGY_VALUE_KEYS: Final[tuple[Any, ...]] = (
    ("battery_strategy_active_value", "api"),
    ("battery_strategy_idle_value", "eco"),
    ("battery_strategy_self_consume_value", "nom"),
    ("battery_strategy_off_value", "idle"),
)

#: Roles SEM already resolves by itself every time it looks
#: (``config_flow._spec_from_registry`` reads these by translation key).
#: Nothing to confirm — showing them as proposals would invent a chore.
AUTO_RESOLVED_ROLES: Final[frozenset[str]] = frozenset({
    "battery_capacity_spec", "system_size_spec",
})

#: Platforms whose entity names are chosen by the USER, not the integration
#: author. A declared-key match is meaningless there — the official ``modbus``
#: integration names entities from the user's own YAML (#869 Anker), and
#: everything on ``mqtt`` is one transport carrying many brands (#887 OnStar).
#: The shape prober is their path; the roster must never carry them.
OPAQUE_PLATFORMS: Final[frozenset[str]] = frozenset({
    "modbus", "mqtt", "esphome", "template", "sql", "rest", "command_line",
    "knx", "tasmota", "shell_command", "input_number", "input_select",
    # (#915) A TRANSPORT, like the rest of this list: what a HomeKit device
    # is called is the accessory's business, so a key match under it would
    # be pure guessing. 79831 installs, and every one of them a different
    # vocabulary.
    "homekit_controller", "homekit",
    # Tuya is a MARKETPLACE, not a device: one vocabulary covering inverters,
    # IP cameras, kettles and cat litter boxes. Its `work_mode` keys were
    # offered as a battery strategy — `cat_litter_box_work_mode` among them.
    "tuya", "xtend_tuya", "localtuya",
})


#: (#1032, hardware wave) What a CHARGER exposes beside a current number —
#: the roles the crawler reads from any integration, never a brand. Matched
#: like ``ROLE_RULES`` (``re.search``, case-insensitive) against the entity's
#: ``translation_key`` AND the key part of its ``unique_id``: a translation
#: key is not always the integration's whole word (Tesla's charge switch
#: carries ``charge_state_charging_state`` as its translation key and
#: ``…-charge_state_user_charge_enable_request`` as its unique id).
#:
#: R2 — a start and a stop BUTTON together are a charger's start/stop
#: control (Zaptec ``resume_charging`` / ``stop_charging``, Blue Current
#: ``stop_charge_session``). Both are needed: a stop alone can stop a car
#: SEM could never start again. ``deauthorize`` is not a stop — it ends the
#: user's RFID session, which SEM must never touch (the #848 boundary).
CHARGER_BUTTON_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "ev_start_button": {
        "platform": "button",
        "any": (r"(?:^|_)(resume|start)_charg", r"^charge_start$",
                r"start_charge_session$"),
        "not": (r"schedul", r"boost", r"timer", r"authori", r"firmware"),
    },
    "ev_stop_button": {
        "platform": "button",
        "any": (r"(?:^|_)(stop|pause)_charg", r"stop_charge_session$",
                r"^charge_stop$"),
        "not": (r"schedul", r"boost", r"timer", r"authori", r"firmware"),
    },
}

#: A charger's own on/off for charging: a switch that says it enables
#: charging (NRGkick ``charging_enabled``, Peblar ``charge``). Not a lock,
#: a schedule, a boost or a phase mode.
CHARGER_SWITCH_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "ev_charge_switch": {
        "platform": "switch",
        "any": (r"(?:^|_)charg(e|ing)_enabled?$", r"(?:^|_)charge_enable$",
                r"(?:^|_)charg(e|ing)$"),
        "not": (r"phase", r"lock", r"schedul", r"boost", r"solar", r"price",
                r"precondition", r"from_grid", r"smart", r"approv"),
    },
}

#: R3 — the charge control a CAR integration exposes: its charging-amps
#: number and its charge switch. Read only on a device the vocabulary says is
#: a vehicle (``VEHICLE_MARKERS``) — the same words on a house battery are a
#: different machine. A car's charge limit in percent is NOT a current
#: (``charge_limit_soc``), and neither is its maximum (``…_request_max``).
VEHICLE_CONTROL_RULES: Final[Dict[str, Dict[str, Any]]] = {
    "vehicle_charge_current": {
        "platform": "number",
        "any": (r"charge_current_request$", r"(?:^|_)charging_amps$",
                r"(?:^|_)charge_amps$", r"(?:^|_)charging_current(_limit)?$",
                r"(?:^|_)charge_current(_limit)?$"),
        "not": (r"max$", r"_max_", r"soc", r"percent", r"limit_soc"),
    },
    "vehicle_charge_switch": {
        "platform": "switch",
        "any": (r"charge_enable_request$", r"(?:^|_)charging$",
                r"(?:^|_)charge$", r"charge_switch$", r"(?:^|_)charging_enabled$"),
        "not": (r"port", r"door", r"flap", r"schedul", r"precondition",
                r"from_grid", r"climate", r"heater"),
    },
}

#: R5 — a SELECT read by what it OFFERS, not by its key. myenergi gives both
#: of a Zappi's selects the translation key ``phase_setting``; the options
#: are what tell the charge mode (``Fast``/``Eco``/``Eco+``/``Stopped``) from
#: the phase setting (``1``/``3``/``auto``). A charge-mode select must offer a
#: way to stop AND a way to charge; a phase select must offer 1 and 3.
# The stop words live with the status vocabulary (status_enum.SELECT_STOP_WORDS,
# #1038: one copy); the reader imports them from there.
SELECT_CHARGE_OPTIONS: Final[tuple[Any, ...]] = ("fast", "eco", "eco+", "pv", "solar",
                                       "now", "boost", "max charge",
                                       "minpv", "smart charge")
# NOT "normal": a myenergi Eddi (a water-heater diverter) offers
# Stopped / Normal, and read as a charge mode it became a car charger.
SELECT_PHASE_OPTIONS: Final[tuple[Any, ...]] = ("1", "3")

#: R6 — a SERVICE read by its FIELDS. A service taking ``current_p1`` /
#: ``current_p2`` / ``current_p3`` limits each phase on its own and can run
#: a charger on one phase (``p1`` only) or three (Easee's
#: ``set_circuit_dynamic_limit``). A service whose only current field is
#: ``available_current`` (or a per-phase twin, ``SITE_CURRENT_KEY``) sets the
#: current an installation may use (Zaptec's ``limit_current``). The rule set
#: never names a service.
SERVICE_PHASE_FIELDS: Final[tuple[Any, ...]] = ("current_p1", "current_p2", "current_p3")
#: (#1015) A per-phase service SEM may WRITE in the control loop is the one
#: whose limit is temporary. One that sets a stored maximum or the limit a
#: box falls back to offline is a setting that outlives the session — the
#: #976 lesson (a kept 0 A is a lockout, not a pause). Read off the name.
SERVICE_PHASE_NOT: Final[tuple[Any, ...]] = (r"(?:^|_)max(?:_|$)", r"offline", r"fallback",
                                   r"failsafe")
#: (#1015) The read-back of that service: a sensor of the same device that
#: reports the limit it took, one value per phase in its ATTRIBUTES (keys
#: ending p1 / p2 / p3). 0 on a phase means that phase is off.
PHASE_READBACK_RULE: Final[dict[str, Any]] = {
    "platform": "sensor",
    "any": (r"(?:^|_)dynamic_circuit_limit$", r"(?:^|_)circuit_dynamic_limit$",
            r"(?:^|_)phase_currents?_limit$"),
    "not": (r"max", r"offline"),
}
PHASE_READBACK_ATTR_ENDINGS: Final[tuple[Any, ...]] = ("p1", "p2", "p3")

#: (#1407) The charger's own measured current on one phase: one sensor per
#: phase, the phase number in its key — Zaptec ``current_phase1``, Peblar
#: ``current_phase_1``, go-e ``i_l1``, NRGkick ``l1_current``. Read from the
#: translation key and unique id, which keep these English words in every
#: language. A reading only: it shows the current and the phases a charge
#: uses, whoever started it. Never a control.
PHASE_CURRENT_LEG: Final[str] = (
    r"(?:^|[-_.:])(?:l|phase[-_]?)([123])(?:[-_.:]|$)")
#: (#1407) A current that is a limit, an offer, a request or a setting, not
#: what flows — Zaptec's installation ``available_current_phase1``, Easee's
#: ``dynamic_circuit_limit`` — or the current of another circuit the box
#: meters (the house, the grid, the solar array). Unique ids are often
#: ``{serial}-{key}``, so a dash or a dot ends a word too.
PHASE_CURRENT_LEG_NOT: Final[tuple[Any, ...]] = (
    r"(?:^|[-_.:])(?:available|max|maximum|min|minimum|limits?|offered|offer|"
    r"set|setpoint|target|requested|request|allocated|assigned|pilot|margin|"
    r"rated|nominal|capacity|allowed|dynamic|circuit|fallback|offline|"
    r"failsafe|house|household|grid|mains|utility|site|installation|"
    r"solar|pv|photovoltaic|battery|inverter|shaper|equalizer)(?:[-_.:]|$)",
)


#: Every rule set the crawler may apply, by kind.
ALL_RULE_SETS: Final[tuple[Any, ...]] = ("ROLE_RULES", "READ_ROLE_RULES",
                               "VEHICLE_ROLE_RULES")


def rule_any(rule: Dict[str, Any], domain: str = "") -> tuple[Any, ...]:
    """(#1222) A rule's ``any`` regexes, plus the ones that count for
    ``domain`` only (``brand_any``). Every reader of a rule asks here."""
    return (tuple(rule["any"])
            + tuple((rule.get("brand_any") or {}).get(domain, ())))


def role_for(platform: str, key: str, domain: str = "") -> str | None:
    """The SEM role a declared ``translation_key`` on ``platform`` plays, or
    ``None``. First matching rule wins; rules are ordered by specificity in
    ``ROLE_RULES`` above. ``domain`` is the integration that declares the
    key; without it a ``brand_any`` word matches nothing."""
    import re
    for role, rule in {**ROLE_RULES, **READ_ROLE_RULES}.items():
        if rule["platform"] != platform:
            continue
        if any(re.search(p, key, re.I) for p in rule.get("not", ())):
            continue
        if any(re.search(p, key, re.I) for p in rule_any(rule, domain)):
            return role
    return None


#: (#1054) A service field that names WHICH box the call is for — go-e's
#: ``set_max_current(charger_name, max_current)``. SEM fills it with the
#: device's own identifier in that integration (the registry identifier
#: ``(domain, <name>)``), never with a guess; without one the service stays
#: a proposal to wire by hand.
DEVICE_NAME_FIELDS: Final[tuple[Any, ...]] = ("charger_name", "charger", "device_name")


# ── (#1362) roles read from a select's OPTIONS ─────────────────────────────
# A select has no declared meaning beyond its option words. The roles below
# are decided by those words (never by integration domain), on the device of
# a battery / solar / grid power reading. Matching is on whole word tokens.

#: role -> (select setting, option setting) it fills
OPTION_ROLE_KEYS: Final[Dict[str, tuple[Any, ...]]] = {
    "battery_charge_select": ("battery_charge_select_entity",
                              "battery_charge_select_option"),
    "battery_hold_select": ("battery_hold_select_entity",
                            "battery_hold_select_option"),
}

#: roles whose settings exist in this build; the rest are found and shown
#: with no button until their settings land (the hold select, #1362)
OPTION_ROLES_WIRED: Final = frozenset({"battery_charge_select"})

_SOLAR_WORDS: Final = frozenset({"solar", "pv", "photovoltaic"})
_GRID_WORDS: Final = frozenset({"grid", "mains", "utility", "ac", "line"})
_BATTERY_WORDS: Final = frozenset({"battery", "bat"})
#: a select that drives something else: never a battery select
_SELECT_VETO: Final = frozenset({"ev", "wallbox", "loadpoint", "vehicle",
                                 "heat", "pump", "boiler", "thermostat"})


def option_tokens(text: str) -> list[Any]:
    """Lower-case word tokens of an option or a name."""
    return _re.findall(r"[a-z0-9]+", str(text).lower())


#: words that may sit in a mode option beside the source words; any other
#: word (``import``, ``power``, ``to``) means it is not a mode name
_FILLER: Final = frozenset({"and", "plus", "with", "or", "then", "only",
                            "first", "priority", "mode", "charging", "charge"})
_WORDS: Final = _SOLAR_WORDS | _GRID_WORDS | _BATTERY_WORDS | _FILLER


def _modeish(tokens: list[Any]) -> bool:
    return bool(tokens) and len(tokens) <= 5 and set(tokens) <= _WORDS


def _charge_options(options: list[str]) -> tuple[Any, ...]:
    """``(grid option, has a solar-only option)`` of a charge-source select."""
    grid, solar_only = None, False
    for opt in options:
        t = option_tokens(opt)
        s, g = bool(_SOLAR_WORDS & set(t)), bool(_GRID_WORDS & set(t))
        if t == ["snu"] or (s and g and _modeish(t)):
            grid = grid or opt
        elif t == ["oso"] or (s and "only" in t and _modeish(t)):
            solar_only = True
    return grid, solar_only


def _grid_first(tokens: list[Any]) -> bool:
    if tokens == ["usb"]:
        return True
    if not _modeish(tokens):
        return False
    first = next((w for w in tokens
                  if w in _GRID_WORDS | _SOLAR_WORDS | _BATTERY_WORDS), None)
    return first in _GRID_WORDS


def _battery_mode(tokens: list[Any]) -> bool:
    if tokens == ["sbu"]:
        return True
    hit = [i for i, w in enumerate(tokens) if w in _BATTERY_WORDS]
    gi = [i for i, w in enumerate(tokens) if w in _GRID_WORDS]
    return (bool(hit) and _modeish(tokens)
            and not (gi and gi[0] < hit[0]))


def _hold_option(options: list[str]) -> str | None:
    """The grid-first option of a select that also has a battery mode."""
    if not any(_battery_mode(option_tokens(o)) for o in options):
        return None
    return next((o for o in options if _grid_first(option_tokens(o))
                 and not _battery_mode(option_tokens(o))), None)


# (#1544) A hold option is refused only when EVERY word of it is one of these
# and one of them is the order. A word SEM does not know ("no discharge",
# "discharge off", "charge from PV") may turn the meaning round, so it is
# accepted, as is an option that names both directions.
_DISCHARGE_ORDER: Final = frozenset({
    "discharge", "discharging", "entladen", "entladung", "ontladen",
    "decharge", "décharge", "decharger", "décharger", "descarga", "descargar",
    "scarica", "scaricare"})
_CHARGE_ORDER: Final = frozenset({
    "charge", "charging", "laden", "ladung", "aufladen", "opladen",
    "recharge", "recharger", "carga", "cargar", "carica", "caricare"})
_ORDER_FILLER: Final = _BATTERY_WORDS | _GRID_WORDS | frozenset({
    "force", "forced", "forcible", "forcibly", "manual", "manually", "mode",
    "fast", "quick", "rapid", "max", "maximum", "full", "now", "start", "on",
    "to", "from", "the", "batterie", "netz", "modus"})


def hold_option_order(option: Any) -> str | None:
    """(#1544) What a hold option orders by its own words: ``"discharge"``,
    ``"charge"``, or None when it orders neither or SEM is not sure."""
    # the words of any script: "[a-z0-9]" would drop a "no" it cannot read
    text = _re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(option))
    text = _re.sub(r"\bdis[\s_-]+(?=charg)", "dis", text.lower())
    if _re.search(r"[^\w\s\-/.()]", text):
        return None                     # "!discharge", "discharge = 0"
    words = set(_re.findall(r"[^\W_]+", text))
    out, into = bool(words & _DISCHARGE_ORDER), bool(words & _CHARGE_ORDER)
    if out == into or words - _DISCHARGE_ORDER - _CHARGE_ORDER - _ORDER_FILLER:
        return None
    return "discharge" if out else "charge"


def hold_charge_source(options: Any, state: str, charge_option: str) -> tuple[Any, ...]:
    """(#1362) What a charge-source select should show while SEM holds the
    battery through a mode select. The hold mode runs the house from the
    grid, and many inverters then also charge the battery from the grid when
    the charge source allows it — a hold that became a grid charge
    (26.11.2026: "Utility" + "Solar and mains" charged 13:00–15:00).

    ``("keep", None)``: the option shown takes no grid. ``("set", option)``:
    show this one during the hold — the one solar-only option. ``("none",
    None)``: no option is surely without the grid, so SEM must not hold.
    """
    opts = [str(o) for o in (options or ()) if str(o).strip()]

    def _no_grid_only(opt: str) -> bool:
        t = option_tokens(opt)
        return (t == ["oso"]
                or ("only" in t and bool(_SOLAR_WORDS & set(t))
                    and not _GRID_WORDS & set(t)))

    only = [o for o in opts if o != charge_option and _no_grid_only(o)]
    if len(only) == 1:
        return ("keep", None) if state == only[0] else ("set", only[0])
    t = option_tokens(state)
    if (state != charge_option and t and not (_GRID_WORDS & set(t))
            and t not in (["snu"], ["usb"], ["sub"])):
        return ("keep", None)
    return ("none", None)


def option_roles(options: list[Any], name: str = "") -> Dict[str, str]:
    """(#1362) The option roles a select plays, ``{role: option SEM would
    write}``. Empty for a select that is not one of them. A select that fits
    both is split by its name (``charg``), else it is ambiguous: empty."""
    opts = [str(o) for o in (options or ()) if str(o).strip()]
    if len(opts) < 2 or _SELECT_VETO & set(option_tokens(name)):
        return {}
    out: Dict[str, str] = {}
    grid, solar_only = _charge_options(opts)
    if grid and solar_only:
        out["battery_charge_select"] = grid
    hold = _hold_option(opts)
    if hold:
        out["battery_hold_select"] = hold
    if len(out) == 2:
        keep = ("battery_charge_select" if "charg" in str(name).lower()
                else "battery_hold_select")
        return {keep: out[keep]}
    return out
