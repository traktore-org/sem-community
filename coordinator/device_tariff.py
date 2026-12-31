"""(#812) A tariff per device — a heat pump on its own meter and price.

Some houses buy a device's kWh on a second contract: in Germany a heat pump
behind its own meter ("Messkonzept 8", about a third cheaper), in the US a
geothermal meter at a discount. SEM assumed one import price for the house.
Here a device may name its OWN tariff:

* a fixed rate (per kWh), or a price entity (a spot or time-of-use sensor),
  and optionally
* its own energy meter — a kWh counter of what that tariff bills.

None set (the default) = the house tariff, exactly as before: the device's
price level is the house level, nothing is booked, no sensor exists.

What reads it:

* the device's cheap/expensive gate. A fixed rate has nothing to compare
  against, so its level is ``normal`` — never cheap (#994: a level needs a
  reference; a flat tariff is not cheap). A price entity is classified by
  the SAME classifier the house price uses: a ``DynamicTariffProvider`` over
  that entity, read through ``price_signal.comparative_level``.
* the decision log: the inputs of a load's record carry its own price.
* a daily cost per device: its grid kWh × its price. Grid kWh are the
  device's use — the own meter's step when one is named, else its draw —
  × the share of the house load the grid supplied this cycle (SEM's own
  flow split). (#1228) A meter step over more time than a cycle (SEM down,
  a skipped cycle) is booked against the house rows over the same time.
  (#1230) A step of a meter that moves in whole ticks, or shows a new value
  every few minutes, is spread over the time since the meter last moved.

Pure apart from reading entity states through ``hass``.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, Optional, cast

from ..tariff.tariff_provider import (
    DynamicTariffProvider, PriceLevel, StaticTariffProvider,
)
from ..utils.log_gate import log_on_change
from .price_signal import absence_word
from .price_view import PriceView

_LOGGER = logging.getLogger(__name__)

#: The three per-device fields — device attributes and device-goal keys.
TARIFF_KEYS = ("tariff_rate", "tariff_entity", "tariff_meter")

#: The heat pump's config keys (flat keys = the primary unit, the same
#: names in each ``heat_pumps`` row) → the device attribute they set.
HEAT_PUMP_TARIFF_KEYS = {
    "heat_pump_tariff_rate": "tariff_rate",
    "heat_pump_tariff_entity": "tariff_entity",
    "heat_pump_tariff_meter": "tariff_meter",
}

#: A fixed rate compares with nothing: neither cheap nor expensive.
# PRICE-ASK: the one word a fixed rate is given; nothing is judged here
LEVEL_FIXED = PriceLevel.NORMAL.value

#: A meter ticks in whole steps (often 0.01 or 0.1 kWh): one tick on top of
#: what the device could draw is still a plausible reading.
METER_RESOLUTION_KWH = 0.1

#: The device's top power when it states none (W): the plausibility bound
#: of a meter step.
FALLBACK_TOP_POWER_W = 3000.0

#: (#1230) A value that stood while SEM read it is judged by at most this
#: much time more than SEM did not read: a jump after days of standing is a
#: swapped meter, not use.
METER_STAND_MAX_H = 24.0

_UNREADABLE = ("unavailable", "unknown", "none", "")


def shared_meter_id(meter: str) -> str:
    """(#1417) The booking id of a meter several devices share."""
    return f"meter:{meter}"


def parse_rate(value: Any) -> float:
    """A stored rate → a finite, positive float; anything else 0 (none)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return 0.0
    return rate if math.isfinite(rate) and rate > 0 else 0.0


@dataclass(frozen=True)
class DeviceTariff:
    """One device's own tariff. All empty = the house tariff."""
    rate: float = 0.0
    entity: str = ""
    meter: str = ""

    @property
    def configured(self) -> bool:
        return self.rate > 0 or bool(self.entity)


def tariff_of(device: Any) -> DeviceTariff:
    """The tariff a device carries (attributes set by ``apply_tariff``)."""
    return DeviceTariff(
        rate=parse_rate(getattr(device, "tariff_rate", 0.0)),
        entity=_text(getattr(device, "tariff_entity", "")),
        meter=_text(getattr(device, "tariff_meter", "")),
    )


def _text(value: Any) -> str:
    """An entity id as stored; anything not a string is none."""
    return value.strip() if isinstance(value, str) else ""


def apply_tariff(device: Any, values: Dict[str, Any]) -> None:
    """Set the tariff fields PRESENT in ``values`` on a device.

    Key-present only (the #688 pattern): a heat pump's config row seeds its
    tariff at construction, and a device goal stored later overrides only
    the fields it names.
    """
    if "tariff_rate" in values:
        device.tariff_rate = parse_rate(values.get("tariff_rate"))
    for key in ("tariff_entity", "tariff_meter"):
        if key in values:
            setattr(device, key, str(values.get(key) or "").strip())


def heat_pump_tariff(row: Dict[str, Any]) -> Dict[str, Any]:
    """A heat pump config row → the tariff fields it sets."""
    return {attr: row.get(key) for key, attr in HEAT_PUMP_TARIFF_KEYS.items()
            if key in row}


def _number(value: Any) -> Optional[float]:
    """A real finite number, else None (a test double is not a reading)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def power_now_w(device: Any) -> float:
    """The device's draw now, W — what it reads, else what SEM believes."""
    for name in ("observed_power_w", "get_current_consumption"):
        fn = getattr(device, name, None)
        if callable(fn):
            try:
                value = _number(fn())
            except Exception:  # noqa: BLE001 — an unreadable draw is none
                value = None
            if value is not None:
                return max(0.0, value)
    return 0.0


def top_power_w(device: Any) -> float:
    """The most the device can draw, W: its rating or what it draws now."""
    rated = _number(getattr(device, "rated_power", None)) or 0.0
    return max(rated, power_now_w(device)) or FALLBACK_TOP_POWER_W


@dataclass(frozen=True)
class DeviceCycle:
    """One own-tariff device for ONE cycle's import booking.

    ``meter``: it has its own meter; ``meter_kwh`` is the accepted step this
    cycle (0 when none), and ``baseline`` the reading the booking writes
    back. Else ``power_w`` × the cycle time is its use. Either way × the
    grid's share of the house is its grid kWh. ``price`` None = the house
    rate.
    """
    device_id: str
    power_w: float = 0.0
    meter: bool = False
    meter_kwh: float = 0.0
    price: Optional[float] = None
    baseline: Optional[Dict[str, Any]] = None
    #: (#1417) A meter several devices share: this entry IS the meter
    #: (``device_id`` = ``meter:<entity>``), booked through the same path as
    #: one device's own meter (#1228 hold, #1230 spread); ``members`` = each
    #: device's id and draw now (W), what its booked kWh are split by.
    members: tuple[Any, ...] = ()
    #: (#1449) ``(device id, charger id)`` of each device here that is a
    #: charger: its use came from its own slice of the EV flows, not from
    #: the house's (``use_sources``).
    chargers: tuple[Any, ...] = ()


def _charger_pairs(device: Any) -> tuple[Any, ...]:
    """(#1449) ``((device id, charger id),)`` when the device is a charger."""
    cid = getattr(device, "charger_id", "")
    if not isinstance(cid, str) or not cid:
        return ()
    return ((str(getattr(device, "device_id", "") or ""), cid),)


#: (#1449) The flows each source sends to the house, and to a car.
_HOUSE_FLOWS = {"grid": "grid_to_home", "solar": "solar_to_home",
                "battery": "battery_to_home"}
_CAR_FLOWS = {"grid": "grid_to_ev", "solar": "solar_to_ev",
              "battery": "battery_to_ev"}


def use_sources(power: Any, flows: Any, charger_id: str = ""
                ) -> "tuple[float, Dict[str, float]]":
    """(#1449) Where one load's use came from this cycle, by SEM's own flow
    split: the watts the split covers, and the grid, solar and battery
    share of them (0…1 each).

    A load in the house shares the house's sources: ``*_to_home`` over the
    house's use (the share ``grid_share`` has always given). A charger has
    its own: its ``per_charger`` slice, or — when the flows have no slice
    per charger — the EV flows. A charger id with no slice in a split that
    has them is 0 W here; the caller decides where it drew (the booking
    reads it inside the house). No flows = no split (0 W).

    The import booking reads the grid share; the savings read the solar
    and the battery share. So each kWh the load used is in one of the
    three, at the load's own price.
    """
    none = dict.fromkeys(_HOUSE_FLOWS, 0.0)
    if flows is None:
        return 0.0, none
    if charger_id:
        per = getattr(flows, "per_charger", None) or {}
        src = per.get(charger_id) if per else flows
        if src is None:
            return 0.0, none
        watts = {k: max(0.0, _number(getattr(src, f, 0.0)) or 0.0)
                 for k, f in _CAR_FLOWS.items()}
        draw = sum(watts.values())
    else:
        watts = {k: max(0.0, _number(getattr(flows, f, 0.0)) or 0.0)
                 for k, f in _HOUSE_FLOWS.items()}
        draw = max(0.0, _number(getattr(power, "home_consumption_power", 0.0)) or 0.0)
    if draw <= 0.0:
        return 0.0, none
    return draw, {k: min(1.0, w / draw) for k, w in watts.items()}


def device_price_level(device: Any, house_level: Optional[str]) -> Optional[str]:
    """The level this device's gate reads: its own when it has a tariff,
    else the house level. ``DeviceTariffs.stamp`` sets ``_tariff_level``."""
    own = getattr(device, "_tariff_level", None)
    return own if isinstance(own, str) else house_level


def grid_share(grid_to_home_w: Any, home_w: Any) -> float:
    """The share of the house load the grid supplied, 0…1. Unknown = 0."""
    try:
        grid, home = float(grid_to_home_w or 0.0), float(home_w or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not (math.isfinite(grid) and math.isfinite(home)) or home <= 0:
        return 0.0
    return max(0.0, min(1.0, grid / home))


class PlanTariff:
    """(#812) A device's own tariff as the planner reads it, slot by slot.

    The same provider and the same rule as the live gate: ``cheap_at`` is
    ``price_signal.is_cheap`` at that hour (a fixed rate is never cheap),
    ``price_at`` the provider's price there, the fixed rate when it cannot
    say, else None (the planner then reads the house price).
    """

    def __init__(self, provider: Any, rate: float = 0.0) -> None:
        self.provider = provider
        self.rate = rate

    def price_at(self, when: datetime) -> Optional[float]:
        from .day_ledger import tariff_price_at
        price = tariff_price_at(self.provider, when)
        if price is not None:
            return price
        return self.rate or None

    def cheap_at(self, when: datetime) -> bool:
        # (#1372) the live rule asked about a later hour, as it always was
        return PriceView(self.provider).cheap_seen_from_now(when)


class DeviceTariffs:
    """The per-device tariffs of one install: providers, prices, levels."""

    def __init__(self, hass: Any = None) -> None:
        self.hass = hass
        #: The house import rate, the noise floor of a device curve's
        #: classifier (see ``DynamicTariffProvider.fallback_price``).
        self.house_rate: Optional[float] = None
        self._providers: Dict[str, tuple[Any, ...]] = {}

    # ── price and level ───────────────────────────────────────────────

    def provider_for(self, device: Any) -> Any | None:
        """The tariff provider over a device's own tariff, or None."""
        tariff = tariff_of(device)
        did = str(getattr(device, "device_id", "") or "")
        if not tariff.configured:
            self._providers.pop(did, None)
            return None
        key = (tariff.rate, tariff.entity)
        cached = self._providers.get(did)
        if cached is not None and cached[0] == key:
            provider = cached[1]
        elif tariff.entity:
            provider = DynamicTariffProvider(
                self.hass, price_entity=tariff.entity, export_rate=0.0,
                classification_mode="percentile")
            self._providers[did] = (key, provider)
        else:
            provider = StaticTariffProvider(
                peak_rate=tariff.rate, off_peak_rate=tariff.rate,
                export_rate=0.0)
            self._providers[did] = (key, provider)
        if tariff.entity:
            floor = tariff.rate or self.house_rate
            if floor:
                provider.fallback_price = float(floor)
        return provider

    def _entity_price(self, entity: str) -> Optional[float]:
        states = getattr(self.hass, "states", None)
        if states is None:
            return None
        state = states.get(entity)
        raw = str(getattr(state, "state", "") or "").strip().lower()
        if state is None or raw in _UNREADABLE:
            return None
        try:
            value = float(raw)
        except ValueError:
            return None
        return value if math.isfinite(value) else None

    def price_now(self, device: Any) -> Optional[float]:
        """The device's price per kWh now; None = no own tariff, or its
        entity cannot be read and there is no fixed rate to fall back on."""
        tariff = tariff_of(device)
        if not tariff.configured:
            return None
        if tariff.entity:
            if self._entity_price(tariff.entity) is None:
                return tariff.rate or None
            try:
                return float(self.provider_for(device).get_current_import_rate())  # type: ignore[union-attr]  # any failure is caught below
            except Exception:  # noqa: BLE001 — a provider that cannot answer
                return tariff.rate or None
        return tariff.rate

    def _readable(self, device: Any) -> bool:
        """Can the device's own price be read now? A fixed rate always can;
        a price entity when its state is a number, or a fixed rate stands
        behind it."""
        tariff = tariff_of(device)
        return bool(tariff.rate) or self._entity_price(tariff.entity) is not None

    def level(self, device: Any) -> Optional[str]:
        """The device's own price level, or None = it reads the house level
        (no own tariff, or an own price that cannot be read — the same
        fallback the cost takes)."""
        provider = self.provider_for(device)
        if provider is None or not self._readable(device):
            return None
        # The house rule, unchanged: a level only where a comparison stands
        # behind it. A fixed rate is one flat price, so this is None for it.
        lvl = PriceView(provider).compared_level()  # (#1372)
        if lvl is not None:
            return cast("Optional[str]", lvl.value)
        if not tariff_of(device).entity:
            return LEVEL_FIXED
        return absence_word(provider)

    def plan_tariff(self, device: Any) -> Optional[PlanTariff]:
        """(#812) What the energy plan reads for this device; None = the
        house tariff (no own tariff set)."""
        provider = self.provider_for(device)
        if provider is None or not self._readable(device):
            return None
        return PlanTariff(provider, tariff_of(device).rate)

    def cycle(self, devices: Iterable[Any], store: Dict[str, Any],
              now: datetime) -> list[Any]:
        """(#812) This cycle's own-tariff devices for the import booking.

        (#1417) A meter named by more than one device (the heat pump and the
        car behind one cascade meter, Messkonzept 12) is ONE own-meter entry
        (``_shared_cycle``), booked like any own meter and split between
        those devices by what each used over the step's span. What none of
        them used stays on the meter (the ``meter:<entity>`` row) — that
        tariff's kWh, never the house's.
        """
        devices = list(devices)
        configured = [d for d in devices if tariff_of(d).configured]
        shared = self.shared_groups(configured)
        out = []
        for meter, group in sorted(shared.items()):
            out.extend(self._shared_cycle(meter, group, store, now))
        for device in configured:
            tariff = tariff_of(device)
            if tariff.meter in shared:
                continue
            did = str(getattr(device, "device_id", "") or "")
            step, baseline = (self.meter_step(device, store, now)
                              if tariff.meter else (None, None))
            out.append(DeviceCycle(
                device_id=did, power_w=power_now_w(device),
                meter=bool(tariff.meter), meter_kwh=step or 0.0,
                price=self.booked_price(device, configured), baseline=baseline,
                chargers=_charger_pairs(device)))
        return out

    def _shared_cycle(self, meter: str, group: list[Any], store: Dict[str, Any],
                      now: datetime) -> list[Any]:
        """(#1417) A meter several devices share, as ONE own-meter entry.

        The meter is read once (its baseline under ``meter:<entity>``) and
        goes through the same booking as one device's own meter — the #1228
        hold and the #1230 spread. Its booked kWh are split between the
        devices by what each used over the same span (``members``: their
        draw now, which the booking integrates). One meter, one price: the
        first device's (``group_price``)."""
        from types import SimpleNamespace
        key = shared_meter_id(meter)
        reader = SimpleNamespace(
            device_id=key, name=key, tariff_rate=0.0, tariff_entity="",
            tariff_meter=meter,
            rated_power=sum(top_power_w(d) for d in group))
        step, baseline = self.meter_step(reader, store, now)
        members = tuple((str(getattr(d, "device_id", "") or ""), power_now_w(d))
                        for d in group)
        return [DeviceCycle(
            device_id=key, power_w=sum(w for _did, w in members), meter=True,
            meter_kwh=step or 0.0, price=self.group_price(group),
            baseline=baseline, members=members,
            chargers=tuple(p for d in group for p in _charger_pairs(d)))]

    def group_price(self, group: list[Any]) -> Optional[float]:
        """(#1417) A shared meter's one price: its first device's."""
        return self.price_now(group[0]) if group else None

    def booked_price(self, device: Any, devices: Iterable[Any]) -> Optional[float]:
        """(#1417) The price the import booking gives this device's grid
        kWh now: its own price, or — on a meter it shares — that meter's one
        price. None = the house rate (no own tariff, or none readable).

        Every reader of what a device's kWh cost reads it here — the car's
        session cost too — so no reader picks the house rate on its own.
        """
        tariff = tariff_of(device)
        if not tariff.configured:
            return None
        if tariff.meter:
            group = self.shared_groups(devices).get(tariff.meter)
            if group:
                return self.group_price(group)
        return self.price_now(device)

    @staticmethod
    def mixed_prices(group: list[Any]) -> bool:
        """(#1417) Do the devices that name one meter carry different
        tariffs? One meter has one price: the first device's is used."""
        return len({(tariff_of(d).rate, tariff_of(d).entity) for d in group}) > 1

    def shared_groups(self, devices: Iterable[Any]) -> Dict[str, list[Any]]:
        """(#1417) meter entity → the configured devices that name it, for
        every meter named more than once (in device order)."""
        by_meter: Dict[str, list[Any]] = {}
        for device in devices:
            t = tariff_of(device)
            if t.configured and t.meter:
                by_meter.setdefault(t.meter, []).append(device)
        return {m: ds for m, ds in by_meter.items() if len(ds) > 1}

    def stamp(self, devices: Iterable[Any]) -> None:
        """Once per cycle: each device's gate level and log inputs.

        A device without its own tariff gets ``None`` for both — it reads
        the house level and the house inputs, exactly as before.
        """
        for device in devices:
            try:
                lvl = self.level(device)
            except Exception:  # noqa: BLE001 — a bad tariff never costs a cycle
                lvl = None
            device._tariff_level = lvl
            if lvl is None:
                device.tariff_inputs = None
                continue
            inputs: Dict[str, Any] = {"price_level": lvl}
            price = self.price_now(device)
            if price is not None:
                inputs["import_price"] = price
            device.tariff_inputs = inputs

    # ── grid kWh ──────────────────────────────────────────────────────

    def meter_step(self, device: Any, store: Dict[str, Any], now: datetime
                   ) -> "tuple[Optional[float], Optional[Dict[str, Any]]]":
        """The own meter's kWh since its baseline, and the baseline to keep.

        Returns ``(step, baseline)``. Reads only: the caller writes the
        baseline back in the path that BOOKS the step, so a cycle that books
        nothing (an early return) leaves the step for the next one.

        The baseline is stamped with the meter's entity id and the time it
        was read. A step counts only when it is plausible for the time that
        passed: at most the device's top power × the elapsed time (plus one
        meter tick). (#1230) The time since the value last moved (``moved``),
        not since the last read: a meter that shows a new value every few
        minutes moves by minutes of use at once. At most
        ``METER_STAND_MAX_H`` more than the time since the last read. A different entity, a fall
        or an implausible jump re-baselines with no step — said once, not
        every cycle. Midnight is no boundary: a step across it is booked in
        its own cycle.
        """
        tariff = tariff_of(device)
        did = str(getattr(device, "device_id", "") or "")
        value = self._entity_price(tariff.meter)   # a number, like a price
        if not tariff.meter or value is None:
            return None, None
        last = store.get(did) if isinstance(store.get(did), dict) else None
        baseline = {"entity": tariff.meter, "date": now.date().isoformat(),
                    "value": value, "at": now.isoformat()}
        why = None
        if last is None:
            why = "first reading"
        elif last.get("entity") != tariff.meter:
            why = "a different meter"
        else:
            try:
                read_h = (now - datetime.fromisoformat(
                    str(last.get("at")))).total_seconds() / 3600.0
                try:
                    moved_h = (now - datetime.fromisoformat(
                        str(last.get("moved")))).total_seconds() / 3600.0
                except (TypeError, ValueError):
                    moved_h = read_h   # no time of its own (an older store)
                elapsed_h = max(0.0, read_h, min(moved_h, read_h + METER_STAND_MAX_H))
                step = value - float(last.get("value"))
            except (TypeError, ValueError):
                elapsed_h, step = 0.0, -1.0
            limit = top_power_w(device) / 1000.0 * elapsed_h
            if step < 0 or step > limit + METER_RESOLUTION_KWH:
                why = (f"a step of {step:.3f} kWh in {elapsed_h * 60:.1f} min "
                       "is not possible for this device")
            else:
                return step, baseline
        log_on_change(_LOGGER, f"device_meter:{did}", logging.INFO,
                      "%s: own meter %s re-baselined (%s) — nothing booked "
                      "this cycle (#812)", getattr(device, "name", did),
                      tariff.meter, why)
        return None, baseline
