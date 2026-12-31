"""Sensor-contradiction audits (#589, #661).

Two observe-only detectors live here. Both are five-vote, warn-once, and both
return the same ``"warn"``/``"clear"``/``None`` sentinel so the adapter methods
on ``SensorReader`` own the logging and the SEM-specific entity names.

``CounterCorrelationAudit`` is the single extracted implementation of the
five-vote, warn-once pattern shared across:

- ``SensorReader._audit_manual_grid_sign``
- ``SensorReader._audit_autodetect_grid_sign``
- ``SensorReader._audit_battery_sign_lock``

Each instance owns its own baseline pair, vote counter, flagged state, and
warned guard — exactly replacing the 15 scattered ``_*_baseline /
_*_votes / _*_contradiction / _*_warned`` fields that previously lived
directly on ``SensorReader``.

Return value design
-------------------
``update()`` returns a string sentinel so the thin adapter methods can
handle context-rich logging without coupling this class to ``_LOGGER`` or
to SEM-specific entity names:

- ``"warn"``  — threshold just crossed; adapter must log WARNING once.
- ``"clear"`` — flag just cleared; adapter must log INFO.
- ``None``    — no notable transition this cycle.
"""
from __future__ import annotations

from typing import Callable, Optional, Any, cast
from collections.abc import Iterable


class HeldDirection:
    """(#1525) Which way did the energy of a counter's step run?

    A counter moves in steps, so a step may hold energy that flowed long
    before the power read now: a night of 40 W export, then a 10 s import.
    So the power is added up between two steps of the same counter, and a
    step counts in one of three cases:

    * the power was strong and ran one way in every cycle of it;
    * at least ``SHARE`` of the energy ran one way, and what is left of it
      after the other way fits the step. Between two steps a counter's own
      flow is the step. Had it been the smaller part, the net energy would
      be three steps or more: a wrong way round cannot fit;
    * the energy of one way is the step (``MATCH``) and that of the other
      clearly is not (``OFF``): a small battery that fills and empties once
      per step of a 1 kWh counter has no clear way, but only one match.

    The first step after a start also holds what flowed before it, which is
    not known. It counts by the second case only, and weighs ``STRONG_W`` at
    most, so it never outweighs the whole steps after it.

    (#1578) ``weakest_w``: a step counts only when at least ``SHARE`` of
    its energy flowed at that many watts or more. A grid meter counts the
    flow its power sensor shows, so the grid keeps 0 (a night of 40 W
    export counts). A battery's counters also count its own standby use
    while its power reads near 0, either way: a pack at rest read +15 W
    while its discharge counter climbed 20 W. So a battery takes
    ``for_battery``: the 100 W every sign check skipped before #1525. A
    strong read that lands on a standby step then says nothing either. All
    the energy still goes into the fit, as the counter counts it all, so a
    small battery on a 1 kWh counter learns as fast as before.
    """

    STRONG_W = 100.0
    SHARE = 0.8
    FIT = (0.5, 2.0)            # net energy as a share of the step
    MATCH, OFF = 0.15, 0.4      # how far a way's energy is from the step
    GAP_S = 900.0               # no reading for longer: nothing is known

    @classmethod
    def for_battery(cls) -> "HeldDirection":
        """(#1578) A battery's: a step mostly under ``STRONG_W`` says nothing."""
        return cls(cls.STRONG_W)

    def __init__(self, weakest_w: float = 0.0) -> None:
        self.weakest_w = float(weakest_w)
        # per counter: one strong way (None nothing seen yet, 0 mixed), and
        # [kWh +, kWh -, hours, a whole step?, kWh at ``weakest_w`` or more]
        # since its last step, or None: not known
        self._since: list[Any] = [None, None]
        self._kwh: list[Any] = [[0.0, 0.0, 0.0, False, 0.0],
                                [0.0, 0.0, 0.0, False, 0.0]]
        self._last: Optional[tuple[float, float]] = None

    def step(self, deltas: Optional[Iterable[float]], power: float, now: float = 0.0) -> float:
        """One cycle. The watts, signed, that the counters' move stands for;
        0.0 when it says nothing. ``deltas`` None: a counter was reset."""
        hours = watts = 0.0
        if self._last is not None:
            hours = (now - self._last[0]) / 3600.0
            watts = (power + self._last[1]) / 2.0
        self._last = (now, power)
        if deltas is None or not 0 <= hours * 3600.0 <= self.GAP_S:
            self._since, self._kwh = [0, 0], [None, None]
            if deltas is None:
                return 0.0
        way = 0 if abs(power) < self.STRONG_W else (1 if power > 0 else -1)
        said: list[float] = []
        for i, delta in enumerate(deltas):
            sums = self._kwh[i]
            if sums is not None:
                kwh = abs(watts) * hours / 1000.0
                sums[0 if watts > 0 else 1] += kwh
                sums[2] += hours
                if abs(watts) >= self.weakest_w:
                    sums[4] += kwh
            if delta > 0.001:
                held = way != 0 and self._since[i] in (None, way)
                said.append(power if held else self._fits(sums, delta))
                self._since[i], self._kwh[i] = way, [0.0, 0.0, 0.0, True, 0.0]
            elif self._since[i] is None:
                self._since[i] = way
            elif self._since[i] != way:
                self._since[i] = 0
        return said[0] if len(said) == 1 else 0.0

    def _fits(self, sums: Optional[list[Any]], delta: float) -> float:
        if sums is None or sums[2] <= 0:
            return 0.0
        one, other, hours, whole, strong = sums
        # (#1578) mostly rest: the standby use, not the power, ran the step
        if strong < self.SHARE * (one + other):
            return 0.0
        net = one - other
        if (max(one, other) >= self.SHARE * (one + other)
                and self.FIT[0] <= abs(net) / delta <= self.FIT[1]):
            watts = net * 1000.0 / hours
            return cast(float, watts if whole else max(-self.STRONG_W, min(self.STRONG_W, watts)))
        off = [abs(kwh / delta - 1.0) for kwh in (one, other)]
        if whole and min(off) <= self.MATCH and max(off) >= self.OFF:
            return cast(float, (one if off[0] < off[1] else -other) * 1000.0 / hours)
        return 0.0


class LastingVerdict:
    """(#1525) What the counters say over hours, for a Repair.

    Each half hour with evidence gives one answer: at least three quarters
    of its power agreed, or disagreed. Four in a row the same way (two hours
    or more) make the verdict; it changes only by four the other way, so a
    Repair does not come and go. It is never made by a sample that says the
    opposite: that is the moment the cause has gone.

    What a restart brings back is old. ``said`` stays None until two of the
    first ``FRESH`` samples of this run say the same; if two say the
    opposite, the saved evidence is dropped."""

    SLOT_S = 1800.0
    SLOTS = 4
    SHARE = 0.75
    FRESH = 3

    def __init__(self) -> None:
        self.verdict: Optional[str] = None      # "agrees" / "contradicts"
        self._slot: Optional[int] = None
        self._sum = [0.0, 0.0]                  # agreed, disagreed
        self._way: Optional[str] = None
        self._run = 0
        self._fresh: Optional[list[Any]] = None      # samples to come, None: enough

    @property
    def said(self) -> Optional[str]:
        return self.verdict if self._fresh is None else None

    def add(self, now: float, against: bool, weight: float) -> None:
        says = "contradicts" if against else "agrees"
        if self._fresh is not None:
            self._fresh.append(says)
            if len(self._fresh) >= self.FRESH:
                most = max(set(self._fresh), key=self._fresh.count)
                if most != (self.verdict or self._way):
                    self.verdict = self._way = None
                    self._run, self._sum = 0, [0.0, 0.0]
                self._fresh = None
        slot = int(now // self.SLOT_S)
        if slot != self._slot:
            self._close()
            self._slot, self._sum = slot, [0.0, 0.0]
        self._sum[1 if against else 0] += weight
        if self._way == says and self._run >= self.SLOTS:
            self.verdict = says

    def _close(self) -> None:
        total = sum(self._sum)
        if total <= 0:
            return
        share = self._sum[1] / total
        way = ("contradicts" if share >= self.SHARE
               else "agrees" if share <= 1 - self.SHARE else None)
        self._run = self._run + 1 if way == self._way else 1
        self._way = way

    def save(self) -> list[Any]:
        """The evidence too, so a restart every hour still ends in an answer."""
        return [self.verdict, self._way, self._run, self._slot, *self._sum]

    @classmethod
    def load(cls, saved: Any) -> "LastingVerdict":
        """From ``save``; anything else is a fresh one."""
        new = cls()
        if (isinstance(saved, (list, tuple)) and len(saved) == 6
                and all(v in (None, "agrees", "contradicts") for v in saved[:2])
                and isinstance(saved[2], int)
                and isinstance(saved[3], (int, type(None)))
                and all(isinstance(v, (int, float)) for v in saved[4:])):
            new.verdict, new._way, new._run, new._slot = saved[:4]
            new._sum = [float(saved[4]), float(saved[5])]
            new._fresh = []
        return new


class CounterCorrelationAudit:
    """Five-vote, warn-once counter-vs-power contradiction detector.

    Parameters
    ----------
    threshold:
        Number of consecutive contradictions required before the flag
        is raised (default 5).
    """

    def __init__(self, threshold: int = 5, held: Optional[HeldDirection] = None) -> None:
        self._threshold = threshold

        # Mutable state — mirrors the old scattered fields.
        self.baseline_a: Optional[float] = None
        self.baseline_b: Optional[float] = None
        self.votes: int = 0
        self.flagged: bool = False
        self.warned: bool = False
        # (#1525) only trusted samples, and what they say over hours;
        # (#1578) a battery's skips its rest (``HeldDirection.for_battery``)
        self.held = held if held is not None else HeldDirection()
        self.lasting = LastingVerdict()

    # ------------------------------------------------------------------
    # Core update — called once per coordinator cycle
    # ------------------------------------------------------------------

    def update(
        self,
        val_a: float,
        val_b: float,
        *,
        positive_power_means_a: bool,
        power_positive: bool,
        counter_deltas_fn: Callable[
            [Optional[float], Optional[float], float, float],
            Optional[tuple[float, float]],
        ],
        power: Optional[float] = None,
        now: float = 0.0,
    ) -> Optional[str]:
        """Run one cycle of the correlation check.

        Parameters
        ----------
        val_a:
            Current reading of counter A (e.g. grid-import or batt-charge).
        val_b:
            Current reading of counter B (e.g. grid-export or batt-discharge).
        positive_power_means_a:
            True  → power > 0 means counter-A should be the rising side.
            False → power > 0 means counter-B should be the rising side.
        power_positive:
            ``power > 0`` for this cycle (pre-computed by the caller to
            keep the predicate outside the class).
        counter_deltas_fn:
            The shared ``_counter_deltas`` helper (passed in to avoid
            coupling the class to ``SensorReader``).
        power, now:
            (#1525) The watts of this cycle, weak ones too, and the wall
            clock. With them a sample counts only when the energy of the
            counter's step ran clearly one way (``HeldDirection``), and that
            way is the one compared.

        Returns
        -------
        ``"warn"`` when the flag was just raised (adapter should log WARNING);
        ``"clear"`` when the flag was just cleared (adapter should log INFO);
        ``None`` otherwise.
        """
        # Step 1 — prime baselines on first call.
        if self.baseline_a is None:
            self.baseline_a = val_a
            self.baseline_b = val_b
            return None

        # Step 2 — compute deltas; ``None`` means counter reset → skip.
        deltas = counter_deltas_fn(self.baseline_a, self.baseline_b, val_a, val_b)
        self.baseline_a = val_a
        self.baseline_b = val_b

        if power is not None:
            power = self.held.step(deltas, power, now)
            power_positive = power > 0
        if deltas is None or power == 0.0:
            return None

        delta_a, delta_b = deltas

        # Step 3 — classify which side is rising (must be unambiguous).
        if delta_a > 0.001 and delta_b < 0.001:
            counter_says_a_rising = True
        elif delta_b > 0.001 and delta_a < 0.001:
            counter_says_a_rising = False
        else:
            return None  # ambiguous — sit out

        # Step 4 — compare counter reading against power sign.
        power_says_a_rising = (
            power_positive if positive_power_means_a else not power_positive
        )
        if power is not None:
            self.lasting.add(
                now, power_says_a_rising != counter_says_a_rising, abs(power))
        if power_says_a_rising != counter_says_a_rising:
            # Step 5 — contradiction: increment votes.
            self.votes += 1
        else:
            # Step 6 — agreement: reset votes; optionally clear flag.
            self.votes = 0
            if self.flagged:
                self.flagged = False
                return "clear"
            return None

        # Step 7 — raise flag after threshold votes, warn once.
        if self.votes >= self._threshold and not self.flagged:
            self.flagged = True
            if not self.warned:
                self.warned = True
                return "warn"

        return None


class SplitSensorExclusivityAudit:
    """Five-vote, warn-once detector for a split sensor pair that contradicts
    itself — both sides reporting real power at the same instant (#661).

    Why this can't live downstream of the netting
    ---------------------------------------------
    Every split pair in SEM is immediately netted into ONE signed scalar
    (``grid_power = export − import``, ``battery_power = charge − discharge``),
    and ``PowerReadings.calculate_derived`` re-derives the two directional
    fields from that scalar with ``max(0, ±x)``. That derivation makes "both
    sides above zero" *unrepresentable*: whichever side is smaller becomes
    exactly 0.0 W.

    ``health_check`` nonetheless carried a mutual-exclusivity check on those
    derived fields. It could never fire in production — the netting had already
    destroyed the evidence — and its unit test passed only because it built a
    ``PowerReadings`` by hand, bypassing ``calculate_derived``. A check that
    cannot fail is worse than no check: it reads as coverage. (Bug class 8.)

    So the audit has to run at the netting site, on the RAW pair, which is the
    only moment both readings still exist. A real 3 kW import together with a
    real 3 kW export is not a physical state for one meter — it means swapped
    roles, a stale sensor, or two sensors pointed at different meters — and the
    netted 0 W it produces looks exactly like a balanced house.

    Vote semantics
    --------------
    * both sides genuinely active → contradiction, vote
    * exactly one side active     → agreement, reset votes (and clear)
    * neither side active         → sit out; a quiet house is not evidence
      either way, and must not reset an accumulating vote count.

    "Genuinely active" is deliberately stricter than ``> threshold_w`` on BOTH
    sides. Real meters bleed: an export sensor idling at 15 W while the house
    imports 3 kW is standby noise, not a meter claiming to do both at once. So
    the smaller side must additionally be worth ``min_ratio`` of the larger.
    Without that floor this warns at the *first* install with a slightly noisy
    idle sensor — which is how #461 ended up with 69 spurious "violations" in
    one dump. A detector nobody trusts is not a detector.

    Repeat episodes
    ---------------
    The WARNING fires once per lifetime, as everywhere else in this module —
    a genuinely miswired pair contradicts continuously and does not need the
    log every cycle. But a pair that contradicts, recovers, and contradicts
    again must not go permanently dark, or this becomes the very thing #661 is
    about: a detector that reads as coverage while saying nothing. Each later
    episode therefore returns ``"reflag"``, which the adapter logs at INFO with
    the episode number. That is bounded by construction — an episode costs five
    contradicting cycles plus an exclusive one.
    """

    def __init__(
        self, threshold: int = 5, threshold_w: float = 10.0,
        min_ratio: float = 0.05,
    ) -> None:
        self._threshold = threshold
        self._threshold_w = threshold_w
        self._min_ratio = min_ratio

        self.votes: int = 0
        self.flagged: bool = False
        self.warned: bool = False
        self.episodes: int = 0
        # Kept for the diagnostic line the adapter logs / the trace surfaces.
        self.last_a: float = 0.0
        self.last_b: float = 0.0

    def update(self, val_a: float, val_b: float) -> Optional[str]:
        """Run one cycle against the raw, pre-netting pair.

        Parameters
        ----------
        val_a, val_b:
            The two always-positive sides of the pair, in watts
            (import/export, or charge/discharge).

        Returns
        -------
        ``"warn"`` when the flag was raised for the first time, ``"reflag"``
        when a later episode raised it again, ``"clear"`` when it was just
        cleared, ``None`` otherwise.
        """
        self.last_a = val_a
        self.last_b = val_b

        a_active = val_a > self._threshold_w
        b_active = val_b > self._threshold_w

        both = a_active and b_active
        if both:
            # The smaller side must be a real share of the larger, not bleed.
            larger = max(val_a, val_b)
            both = min(val_a, val_b) >= larger * self._min_ratio

        if both:
            self.votes += 1
        elif a_active or b_active:
            self.votes = 0
            if self.flagged:
                self.flagged = False
                return "clear"
            return None
        else:
            # Both quiet — no information. Deliberately NOT a reset.
            return None

        if self.votes >= self._threshold and not self.flagged:
            self.flagged = True
            self.episodes += 1
            if not self.warned:
                self.warned = True
                return "warn"
            return "reflag"

        return None
