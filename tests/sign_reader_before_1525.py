"""(#1525) How SEM signed the grid and the batteries before #1525.

The functions of ``SensorReader`` that decide a sign, word for word from
develop at 3775c6f7, on top of today's reader (the read around them is the
same). Two promises are checked against them: an update reads as this code
read, and this code reads a store written since the same way (a rollback).
Frozen on purpose: never fix or tidy this file.
"""
# ruff: noqa
from __future__ import annotations

from typing import Optional

from custom_components.solar_energy_management.coordinator import sensor_reader as _sr
from custom_components.solar_energy_management.coordinator.sensor_reader import *  # noqa: F403

globals().update({k: v for k, v in vars(_sr).items() if not k.startswith("__")})


class ReaderBefore1525(_sr.SensorReader):
    """Today's read with the old sign decisions; the new hooks do nothing."""

    def _follow_battery_declarations(self, ed, per_battery):
        pass

    def _follow_grid_declaration(self):
        pass

    def _sync_sign_repairs(self, ed, readings=None):
        pass

    def _battery_flip_on(self, n_batteries: int, ed=None) -> bool:
        """(#1375) Is a user flip set for this home's batteries?

        The tap names a battery on a home with several, saved as a list of
        its power sensors. Only names still in the dashboard count: a renamed
        sensor flips nothing and must not hold the counter check. On a home
        of one battery the old single flag applies, and so does a named
        battery that is the one left (the other was removed). An old flag on
        a home of several names none (``_migrate_legacy_battery_flip``).
        """
        raw = getattr(self, "_raw_config", None) or {}
        named = raw.get(self.BATTERY_FLIP_SENSORS_KEY)
        named = list(named) if isinstance(named, (list, tuple)) else []
        if ed is not None:
            own = getattr(ed, "battery_power_list", None) or []
            named = [e for e in named if e in own]
        if n_batteries < 2:
            return bool(raw.get("battery_sign_user_flip", False)) or (
                ed is not None and bool(named))
        return bool(named)

    def export_sign_state(self) -> dict:
        """Snapshot the LOCKED sign-detection state for persistence."""
        return {
            "grid_detected": self._grid_sign_detected,
            "grid_inverted": self._grid_sign_inverted,
            # (#1103) which source the lock is about — see restore. Before
            # this run's first source is known, keep the one restored.
            "grid_source": (self._lock_source()
                            if self._lock_source() is not None
                            or self._restored_grid_source is _UNSET
                            else self._restored_grid_source),
            "battery_detected": dict(self._battery_sign_detected),
            "battery_inverted": dict(self._battery_sign_inverted),
            # (#1194) the battery locks judge each sensor as it reads. Left
            # out while a lock from an older store waits to be moved, so a
            # restart before the first read still moves it.
            **({} if getattr(self, "_battery_lock_on_flipped", False)
               else {"battery_basis": "sensor"}),
            # (#1193) each lock judged by its own battery's counters, but for
            # the restored ones not checked yet (a restart keeps them waiting).
            "battery_counters": "own",
            **({"battery_counters_pending": sorted(self._battery_locks_to_check)}
               if getattr(self, "_battery_locks_to_check", None) else {}),
            **({"battery_sign_kept": kept} if (kept := {
                b: self._battery_sign_inverted.get(b, False)
                for b in sorted(getattr(self, "_battery_sign_kept", ()))
                if not self._battery_sign_detected.get(b)}) else {}),
            # (#1375) the old one-for-all flag was already turned into these
            # signs: saved WITH them, so a restart before the options write
            # landed cannot turn them over a second time
            **({"legacy_flip_migrated": True}
               if getattr(self, "_legacy_flip_migrated", False) else {}),
            # (#1205) the sensor each saved sign was learned on
            "battery_learned_on": {
                b: s for b, s in sorted(
                    (getattr(self, "_battery_lock_sensors", None) or {}).items())
                if self._battery_sign_detected.get(b)
                or b in (getattr(self, "_battery_sign_kept", None) or ())},
        }

    def restore_sign_state(self, state, basis=None) -> None:
        """Re-seed locked sign state from storage (setup time).

        Only LOCKED entries restore (detected must be True with a bool
        inversion) — votes, warmup counters and unlocked guesses never
        persist, so a half-learned state can't be resurrected. Garbage
        / legacy shapes are ignored wholesale. ``basis`` is the record
        saved beside it (``export_battery_basis``).
        """
        if not isinstance(state, dict):
            return
        if state.get("grid_detected") is True and isinstance(
            state.get("grid_inverted"), bool
        ):
            self._grid_sign_detected = True
            self._grid_sign_inverted = state["grid_inverted"]
            if "grid_source" in state:
                self._restored_grid_source = state["grid_source"]
            _LOGGER.info(
                "Restored grid sign from storage: %s",
                "negating (HA convention)" if self._grid_sign_inverted
                else "no correction (SEM convention)",
            )
        if state.get("legacy_flip_migrated") is True:        # (#1375)
            self._legacy_flip_migrated = True
        bd = state.get("battery_detected")
        bi = state.get("battery_inverted")
        if isinstance(bd, dict) and isinstance(bi, dict):
            for bid, det in bd.items():
                if det is True and isinstance(bi.get(bid), bool):
                    self._battery_sign_detected[bid] = True
                    self._battery_sign_inverted[bid] = bi[bid]
                    _LOGGER.info(
                        "Restored battery '%s' sign from storage: %s",
                        bid,
                        "negating" if bi[bid] else "no correction",
                    )
        # (#1194) A store without ``battery_basis`` was written while the
        # one-battery read still flipped an "Inverted" sensor, so its fleet
        # lock, or the user's flip, may judge the flipped value
        # (``_move_lock_learned_on_flip``). ``{}`` is no store (or a reset).
        # (#1208) An older build run after this one writes the store again
        # without the mark. If the fleet lock and the flip are still what
        # this build saved beside it, that build changed nothing to move.
        now = self._battery_basis_now()
        self._battery_lock_on_flipped = (
            bool(state) and "battery_basis" not in state
            and not (isinstance(basis, dict)
                     and {k: basis.get(k) for k in now} == now))
        # (#1193) A store without ``battery_counters`` judged each battery by
        # entry N of the counter lists: every lock it holds is checked
        # (``_drop_locks_on_other_counters``). A newer store names the ones
        # still waiting for their check.
        locked = {b for b, det in self._battery_sign_detected.items() if det}
        if "battery_counters" not in state:
            self._battery_locks_to_check = locked
        else:
            pending = state.get("battery_counters_pending")
            self._battery_locks_to_check = locked & {
                b for b in (pending if isinstance(pending, list) else [])
                if isinstance(b, str)}
        # (#1193) a lock judged again keeps its sign as the start value
        kept = state.get("battery_sign_kept")
        for bid, inverted in (kept.items() if isinstance(kept, dict) else ()):
            if (isinstance(bid, str) and isinstance(inverted, bool)
                    and not self._battery_sign_detected.get(bid)):
                self._battery_sign_inverted[bid] = inverted
                self._battery_brand_seed_done[bid] = True
                self._battery_sign_kept.add(bid)
        # (#1205) which sensor each was learned on. None from an older build:
        # each sign is then taken where it stands, as before.
        sensors = state.get("battery_learned_on")
        self._battery_lock_sensors = {
            b: s for b, s in sensors.items()
            if isinstance(b, str) and isinstance(s, str) and s
        } if isinstance(sensors, dict) else {}

    _BID_STATE = (
        "_battery_sign_detected", "_battery_sign_inverted",
        "_battery_sign_evidence", "_battery_sign_total_mag",
        "_battery_sign_samples", "_battery_sign_votes",
        "_battery_charge_baseline", "_battery_discharge_baseline",
        "_battery_brand_seed_done", "_battery_sign_audits",
        "_battery_locks_to_check", "_battery_sign_kept",
        "_seed_first_miss",                     # (#1300) a seed's first miss
    )

    def _signs_follow_their_battery(self, ed, alone_from: Optional[str]) -> None:
        """(#1205) Keep each battery's sign with the battery it was learned on.

        A combined battery's sign is kept by its id ``b<N>``, which is its
        place in ``battery_power_list``, not the battery. When a battery is
        removed from the Energy Dashboard, or one is added in front, the
        batteries after it move. Each read moves every sign to the place of
        the sensor it was learned on (``_battery_lock_sensors``), and drops
        the sign of a sensor that is gone. A sign with no sensor saved (a
        store from an older build) is taken where it stands, as before. A
        read with no combined battery, or with a gap, is no answer.

        The one-battery sign is about the sensor the one battery is read
        from (``alone_from``). Read from another sensor now, the sign is
        learned again, as the grid's is (#1103). While no sensor is read
        alone (each battery on its own, a two-sensor battery) it waits.
        """
        record = getattr(self, "_battery_lock_sensors", None) or {}
        fleet = self._FLEET_BID
        stores = [s for s in (getattr(self, n, None) for n in self._BID_STATE)
                  if s is not None]
        detected = getattr(self, "_battery_sign_detected", None) or {}
        kept = getattr(self, "_battery_sign_kept", None) or set()
        # "Fix battery sign" was set against what the saved signs read, and it
        # is not bound to a sensor: a sign learned again under it would be
        # turned over. While it is on, a saved sign whose sensor SEM no longer
        # finds stays where it stands, as the #1193 check waits.
        flip = self._battery_flip_on(
            len(battery_units(ed)) if ed is not None else 1, ed)
        waiting = {}
        combined = getattr(ed, "battery_power_list", None)
        units = list(combined) if isinstance(combined, (list, tuple)) else []
        if units and all(isinstance(u, str) and u for u in units):
            place = _bid_place
            olds = sorted({b for s in stores for b in s
                           if place(b) is not None}, key=place)
            free = list(range(len(units)))
            new_place = {}
            for old in olds:                 # a saved sensor claims its place
                if old in record:
                    j = next((k for k in free if units[k] == record[old]), None)
                    if j is not None:
                        free.remove(j)
                    new_place[old] = j
            for old in olds:                 # none saved: where it stands
                wait = (flip and old in record and new_place[old] is None
                        and (detected.get(old) or old in kept))
                if old not in record or wait:
                    j = place(old)
                    new_place[old] = j if j in free else None
                    if j in free:
                        free.remove(j)
                        if wait:
                            waiting[old] = record[old]
            moves = {old: (f"b{j + 1}" if j is not None else None)
                     for old, j in new_place.items()}
            if any(new != old for old, new in moves.items()):
                for old, new in moves.items():
                    if new != old and (detected.get(old) or old in kept):
                        _LOGGER.info(
                            "Battery sign: the batteries in the Energy "
                            "Dashboard changed. The saved sign of %s %s. "
                            "(#1205)", record.get(old, old),
                            f"moves from {old} to {new}" if new
                            else f"({old}) is dropped: the battery is gone")
                for s in stores:
                    if isinstance(s, dict):
                        held = {b: s.pop(b) for b in moves if b in s}
                        s.update({moves[b]: v for b, v in held.items()
                                  if moves[b]})
                    else:
                        held = {b for b in moves if b in s}
                        s.difference_update(held)
                        s.update(moves[b] for b in held if moves[b])
            record = {b: s for b, s in record.items() if place(b) is None}
            record.update({f"b{k + 1}": u for k, u in enumerate(units)})
            # a waiting sign keeps its sensor: with the flip off it is learned
            # again on the next read
            record.update(waiting)
        self._battery_lock_sensors = record
        was = record.get(fleet) if alone_from else None
        if (was is not None and was != alone_from and flip
                and (detected.get(fleet) or fleet in kept)):
            waiting[fleet] = was
        if waiting and not getattr(self, "_sign_wait_said", False):
            self._sign_wait_said = True
            _LOGGER.info(
                "Battery sign: the saved sign of %s was learned on a sensor "
                "SEM no longer reads (%s). Fix battery sign is on, so SEM "
                "keeps it until that is turned off (#1205)",
                ", ".join(sorted(waiting)), ", ".join(
                    waiting[b] for b in sorted(waiting)))
        if not alone_from or fleet in waiting:
            return
        record[fleet] = alone_from
        if was is None or was == alone_from:
            return
        if detected.get(fleet) or fleet in kept:
            _LOGGER.info(
                "Battery sign: the saved sign was learned on %s, the battery "
                "is now read from %s — learning the sign again (#1205)",
                was, alone_from)
        for s in stores:
            if isinstance(s, dict):
                s.pop(fleet, None)
            else:
                s.discard(fleet)

    def _check_restored_grid_lock(self) -> None:
        """(#1103) A restored grid sign lock is about ONE source. If the grid
        is now read from another — the Grid power pick that the reload just
        applied, a pair removed, a new dashboard sensor — the lock says
        nothing about it, and kept, it skipped every detector: a pick in HA
        convention read import as export. Drop it then, once, so the new
        source is judged. Same binding as the one-tap flip (#971)."""
        recorded = self._restored_grid_source
        if recorded is _UNSET or self._lock_source() is None:
            # nothing to check, or nothing read yet
            return
        self._restored_grid_source = _UNSET
        if recorded == self._grid_source_key:
            return
        if recorded is None and not self._energy_dashboard_config:
            # (#1246) a store from before the read without a dashboard named
            # its meter: nothing says which one it was, so keep the lock
            # and name the meter from now on
            return
        if self.grid_read_is_pair():
            # A pair (manual, dashboard pair, discovered) has its sign BY
            # DECLARATION: export minus import, and its read path sets the
            # lock itself. Unlocking it would let the brand seed negate a
            # pair (review N1). (#1215) The read never applies a lock to a
            # pair, so the lock is left as it is: it is about the meter it
            # was learned on, and a move back to that meter needs it.
            self._brand_seed_done = True
            return
        _LOGGER.info(
            "grid sign: the saved lock was learned on %s, the grid is now "
            "read from %s — learning the sign again (#1103)",
            recorded, self._grid_source_key)
        self._grid_sign_detected = False
        self._grid_sign_inverted = False
        self._grid_sign_evidence = 0.0
        self._grid_sign_total_mag = 0.0
        self._brand_seed_done = False
        self._seed_first_miss.pop("grid", None)

    def reset_sign_state(self) -> None:
        """Forget all sign-detection locks and re-learn from scratch.

        #476 item 5 escape hatch: with persistence a WRONG lock would
        otherwise survive restarts forever (pre-persistence, a restart
        cleared it). Exposed via the ``reset_sign_detection`` service.
        Re-arms the startup warmup so the re-learn doesn't vote on the
        first ambiguous samples either.
        """
        self._legacy_flip_migrated = False      # (#1375) the signs are gone
        self._grid_sign_inverted = False
        self._grid_sign_detected = False
        self._grid_sign_evidence = 0.0
        self._grid_sign_total_mag = 0.0
        self._grid_sign_samples = 0
        self._grid_sign_seen_import = False
        self._grid_sign_seen_export = False
        self._grid_sign_solar_evidence = 0.0
        self._grid_sign_solar_mag = 0.0
        self._grid_sign_solar_samples = 0
        self._prev_solar_w = None
        self._prev_grid_raw_w = None
        self._prev_batt_w = None
        # Re-arm the brand seed so a known-brand install re-locks its
        # deterministic sign on the next cycle after a reset.
        self._brand_seed_done = False
        self._seed_first_miss.clear()
        self._grid_import_baseline = None
        self._grid_export_baseline = None
        self._battery_sign_inverted.clear()
        self._battery_sign_detected.clear()
        self._battery_lock_on_flipped = False   # (#1194) nothing left to move
        self._battery_locks_to_check = set()   # (#1193) nothing left to check
        self._battery_sign_kept = set()
        self._battery_lock_sensors = {}         # (#1205) learned again
        self._battery_sign_evidence.clear()
        self._battery_sign_total_mag.clear()
        self._battery_sign_samples.clear()
        self._battery_sign_votes.clear()
        self._battery_charge_baseline.clear()
        self._battery_discharge_baseline.clear()
        self._battery_brand_seed_done.clear()
        # #647 — drop the audits too. The user pressing "Reset sign detection"
        # is usually acting ON the contradiction warning; leaving the flag
        # raised would keep the perception fault lit through the re-learn,
        # since the audit can only clear itself once a lock exists again.
        self._battery_sign_audits.clear()
        self._sign_vote_warmup = 12
        _LOGGER.info(
            "Sign-detection state reset — grid and battery signs will be "
            "re-learned from Energy Dashboard counters"
        )

    def _flip_bound_here(self) -> bool:
        """(#971/#1192) Is the saved flip bound to the source read now?"""
        if not bool(self._raw_config.get("grid_sign_user_flip", False)):
            return False
        recorded = self._user_flip_source()
        current = self._grid_source_key
        if recorded is None:
            # (#1192) …on the dashboard read only: the read without one named
            # no source, so it has not applied such a flip since #971, and a
            # flip off for weeks must not come back on its own.
            kind = (current or "").split(":", 1)[0]
            applies = (bool(self._energy_dashboard_config)
                       and kind in self._AUTO_GRID_SOURCES)
        else:
            applies = current is not None and current == recorded
        if not applies and current is not None and not self._flip_ignored_logged:
            self._flip_ignored_logged = True
            _LOGGER.warning(
                "grid sign: the one-tap user flip is bound to %s and the grid is "
                "now read from %s — not applying it (#971). Tap 'Fix grid sign' "
                "again on the new source if it is inverted, or reset_sign_detection.",
                ("no grid sensor" if recorded == NO_GRID_SOURCE
                 else recorded or "an auto-detected source"),
                current,
            )
        return applies

    def _detect_grid_sign(self, readings: PowerReadings) -> bool:
        """Detect if grid power needs negation using Energy Dashboard counters.

        Compares the power sensor's sign against which energy counter
        (import or export) is increasing. This is reliable because the
        Energy Dashboard's flow_from/flow_to are always correct.

        Returns True if grid_power should be negated.
        """
        # (#1215) A pair has its sign by setup: nothing to detect, and a lock
        # is never applied to it. Kept here, at the read, because several
        # paths write the lock; the restore check alone (#1103) let the
        # balance self-heal negate a pair and save it. The lock is not
        # written (review): it is about another source.
        if self.grid_read_is_pair():
            if self._grid_sign_inverted and not self._pair_lock_said:
                self._pair_lock_said = True
                _LOGGER.info(
                    "grid sign: %s is a pair (export minus import) — the "
                    "learned negation does not apply to it (#1215)",
                    self._grid_source_key)
            return self._lock_base_negate()

        # (#1294) A meter whose model fixes its sign (a P1 meter) takes it on
        # every read. The seed below ran only while nothing was locked, so a
        # saved lock that read its import as export kept it out for good. The
        # lock is this meter's, so it is set to the meter's sign.
        fixed = self.grid_sign_fixed()
        if fixed is not None:
            if not self._fixed_sign_said:
                self._fixed_sign_said = True
                replaced = (self._grid_sign_detected
                            and self._grid_sign_inverted != fixed)
                (_LOGGER.warning if replaced else _LOGGER.info)(
                    "grid sign: %s is a meter whose model sets the sign: %s%s "
                    "(#1294)",
                    self._grid_source_key,
                    "negating (HA convention)" if fixed
                    else "no correction (SEM convention)",
                    " — the saved lock said the opposite and is replaced"
                    if replaced else "",
                )
            self._grid_sign_inverted = fixed
            self._grid_sign_detected = True
            return self._lock_base_negate()

        # Deterministic brand seed first (#461): a known meter integration
        # locks the sign immediately. Solar can still override it below.
        self._seed_grid_sign_from_platform()

        # Solar-anchored detection runs next and independently of the
        # Energy-Dashboard counters (#461). It is authoritative for solar
        # installs — it can set/override the lock here, and the counter
        # path below is gated on ``not self._grid_sign_detected``.
        self._accumulate_solar_sign(readings)

        ed = self._energy_dashboard_config
        if not ed:
            # No Energy Dashboard → trust the sensor. #476 item 5: a
            # restored/locked sign still applies (constructor default
            # False keeps the no-lock behaviour unchanged).
            return self._lock_base_negate()

        # Sum across the counter LISTS when present (#485 H4): Dutch
        # dual-tariff DSMR meters split each direction into tarief 1 +
        # tarief 2 counters that move in different hours. Reading only
        # the first counter left the auto sign vote blind whenever the
        # untracked tariff was the active one — the beta.8 fix gave
        # only the manual-audit path this treatment.
        import_list = getattr(ed, "grid_import_energy_list", None)
        export_list = getattr(ed, "grid_export_energy_list", None)
        import_entities = (
            list(import_list) if isinstance(import_list, (list, tuple)) and import_list
            else ([ed.grid_import_energy] if ed.grid_import_energy else [])
        )
        export_entities = (
            list(export_list) if isinstance(export_list, (list, tuple)) and export_list
            else ([ed.grid_export_energy] if ed.grid_export_energy else [])
        )

        if not import_entities or not export_entities:
            # #476 item 5: a restored/locked sign must survive the
            # counters disappearing (e.g. Energy Dashboard reconfigured
            # after the lock was learned). Constructor default is False,
            # so the no-lock behaviour is unchanged.
            return self._lock_base_negate()

        # Startup warm-up (#487 follow-up): no votes while HA's
        # recorder is still replaying counter states — keep baselines
        # fresh but cast nothing.
        if self._sign_vote_warmup > 0:
            iv = self._sum_counter_states(import_entities)
            ev = self._sum_counter_states(export_entities)
            if iv is not None and ev is not None:
                self._grid_import_baseline = iv
                self._grid_export_baseline = ev
            return self._lock_base_negate()

        # Need meaningful power to detect (ignore noise)
        power = readings.grid_power
        if abs(power) < 100:
            return self._lock_base_negate()  # Keep last known state

        import_val = self._sum_counter_states(import_entities)
        export_val = self._sum_counter_states(export_entities)
        if import_val is None or export_val is None:
            return self._lock_base_negate()

        # First call: store baselines, don't correct yet
        if self._grid_import_baseline is None:
            self._grid_import_baseline = import_val
            self._grid_export_baseline = export_val
            # #476 item 5: honour a restored lock even on the very
            # first baseline call (counters can sit unknown for the
            # whole warmup). Default False = pre-#476 behaviour.
            return self._lock_base_negate()

        deltas = self._counter_deltas(
            self._grid_import_baseline, self._grid_export_baseline,
            import_val, export_val,
        )

        # Update baselines for next cycle
        self._grid_import_baseline = import_val
        self._grid_export_baseline = export_val

        if deltas is None:
            # Counter reset (#476) — re-baselined above, sit this cycle out.
            _LOGGER.debug(
                "Grid energy counter reset detected — re-baselined, "
                "skipping sign vote",
            )
            return self._lock_base_negate()
        import_delta, export_delta = deltas

        # Determine convention from correlation:
        # power > 0 + import growing → HA convention (+ = import) → negate
        # power > 0 + export growing → SEM convention (+ = export) → no negate
        # power < 0 + import growing → SEM convention (- = import) → no negate
        # power < 0 + export growing → HA convention (- = export) → negate
        detected = None
        if import_delta > 0.001 and export_delta < 0.001:
            # Import counter increasing
            detected = power > 0  # If power positive during import → negate
        elif export_delta > 0.001 and import_delta < 0.001:
            # Export counter increasing
            detected = power < 0  # If power negative during export → negate

        if detected is None:
            return self._lock_base_negate()

        # Accumulate magnitude-weighted sign-of-correlation evidence
        # (#461). Each clear single-direction cycle adds |power| toward
        # SEM (+) or HA (−). Lock only when enough directional cycles have
        # contributed AND the dominant direction holds a strong majority of
        # ALL accumulated magnitude (confidence) — so a mixed/transient
        # burst that the old 3-consecutive vote could lock through now
        # stays diluted and never locks.
        if not self._grid_sign_detected:
            weight = abs(power)
            self._grid_sign_evidence += -weight if detected else weight
            self._grid_sign_total_mag += weight
            self._grid_sign_samples += 1
            if import_delta > 0.001:
                self._grid_sign_seen_import = True
            if export_delta > 0.001:
                self._grid_sign_seen_export = True

            confidence = (
                abs(self._grid_sign_evidence) / self._grid_sign_total_mag
                if self._grid_sign_total_mag > 0 else 0.0
            )
            if (
                self._grid_sign_samples >= self._GRID_SIGN_MIN_SAMPLES
                and confidence >= self._GRID_SIGN_MIN_CONFIDENCE
            ):
                self._grid_sign_inverted = self._grid_sign_evidence < 0
                self._grid_sign_detected = True
                # Name the evidence (#487 follow-up): a wrong lock is
                # otherwise undiagnosable after the fact — the 2026-06-11
                # PROD flip left only 'diag_grid_sign: negated' with no
                # trail of WHICH counters voted.
                _LOGGER.info(
                    "Grid sign detected from Energy Dashboard counters: %s "
                    "(confidence=%.2f, evidence=%.0f, total_mag=%.0f, "
                    "samples=%d, seen_import=%s, seen_export=%s, "
                    "last power=%.0fW, import_delta=%.3f, export_delta=%.3f, "
                    "import_counters=%s, export_counters=%s)",
                    "negating (HA convention)" if self._grid_sign_inverted
                    else "no correction (SEM convention)",
                    confidence, self._grid_sign_evidence,
                    self._grid_sign_total_mag, self._grid_sign_samples,
                    self._grid_sign_seen_import, self._grid_sign_seen_export,
                    power, import_delta, export_delta,
                    import_entities, export_entities,
                )

        return self._lock_base_negate()

    def _detect_battery_sign(self, readings: PowerReadings) -> bool:
        """Detect if battery power needs negation using Energy Dashboard counters.

        Compares the power sensor's sign against which energy counter
        (charge or discharge) is increasing. SEM convention: positive = charge,
        negative = discharge.

        This enables automatic support for inverters with opposite battery
        sign conventions (Enphase, GoodWe, Tesla Powerwall, Sunsynk/DEYE).

        Returns True if battery_power should be negated.
        """
        # (#1215) One battery read as a two-sensor pair: charge minus
        # discharge, its sign set by the pair, as for each pair of a fleet
        # (#553) and the grid's pairs. A lock (a saved one, the brand seed on
        # its counter's integration) is never applied to it, nor written: a
        # saved lock is about the one-sensor battery it was learned on.
        if self._battery_read_is_pair:
            if (self._battery_sign_inverted.get(self._FLEET_BID)
                    and not self._battery_pair_lock_said):
                self._battery_pair_lock_said = True
                _LOGGER.info(
                    "battery sign: the battery is a two-sensor pair (charge "
                    "minus discharge) — the learned negation does not apply "
                    "to it (#1215)")
            return False
        ed = self._energy_dashboard_config
        if not ed:
            # #476 item 5: honour a restored fleet lock when the Energy
            # Dashboard disappears after the lock was learned — mirrors
            # the grid-path fix. Default False = pre-#476 behaviour.
            return self._battery_sign_inverted.get(self._FLEET_BID, False)

        charge_entity, discharge_entity = (
            self._one_battery_own_counters(ed)
            or (ed.battery_charge_energy, ed.battery_discharge_energy))
        return self._detect_battery_sign_for(
            self._FLEET_BID,
            readings.battery_power,
            charge_entity,
            discharge_entity,
            power_entity=getattr(ed, "battery_power", None),
        )

    def _detect_battery_sign_for(
        self,
        bid: str,
        power: float,
        charge_entity: Optional[str],
        discharge_entity: Optional[str],
        power_entity: Optional[str] = None,
        **_newer,                           # what the read passes since
    ) -> bool:
        """Run the sign-autodetect correlation against one (battery_id,
        power, charge_counter, discharge_counter) tuple.

        Used both by the legacy fleet path (``bid = _FLEET_BID``) and by
        the per-battery loop introduced in #404. Each ``bid`` gets its
        own voting accumulator + baselines, so dual-brand multi-battery
        installs end up with each battery independently corrected.

        #588 — voter upgraded to magnitude-weighted accumulator (mirrors
        the grid path from #461): old ±1 consecutive-run voter could lock
        the wrong sign on any 3-in-a-row run (jitter / come-up burst).
        New accumulator locks only when ALL of:
          * samples >= BATTERY_SIGN_MIN_SAMPLES (3)
          * confidence (|evidence| / total_mag) >= BATTERY_SIGN_MIN_CONFIDENCE (0.75)

        Returns True if ``power`` should be negated for this ``bid``.
        """
        # ``setdefault`` keeps the existing per-bid state stable across
        # cycles while letting new bids appear lazily (e.g., a second
        # battery added mid-session).
        self._battery_sign_inverted.setdefault(bid, False)
        self._battery_sign_detected.setdefault(bid, False)
        self._battery_sign_evidence.setdefault(bid, 0.0)
        self._battery_sign_total_mag.setdefault(bid, 0.0)
        self._battery_sign_samples.setdefault(bid, 0)
        self._battery_charge_baseline.setdefault(bid, None)
        self._battery_discharge_baseline.setdefault(bid, None)

        if not charge_entity or not discharge_entity:
            return self._battery_sign_inverted[bid]

        # #588 H2/B-1 — brand seed: attempt once per bid before the
        # statistical inference; seeds the pre-lock default for known brands.
        # Prefer the battery POWER sensor for the platform lookup (mirrors the
        # grid seed's use of ``grid_power_sensor``): its integration is always
        # the inverter brand, whereas the Energy-Dashboard charge/discharge
        # counters are frequently helper-derived (utility_meter / Riemann sum)
        # and would resolve to the wrong platform. Fall back to the charge
        # counter only when no power entity is known.
        self._seed_battery_sign_from_platform(bid, power_entity or charge_entity)

        # Startup warm-up (#487 follow-up / #588 H1) — same restart-window
        # protection as the grid voter; also REFRESH the baselines here so
        # the first post-warmup delta is fresh (mirror grid warmup ~line 921).
        if self._sign_vote_warmup > 0:
            charge_state = self.hass.states.get(charge_entity)
            discharge_state = self.hass.states.get(discharge_entity)
            if charge_state and charge_state.state not in ("unknown", "unavailable"):
                try:
                    self._battery_charge_baseline[bid] = finite_float(charge_state.state)
                except (ValueError, TypeError):
                    pass
            if discharge_state and discharge_state.state not in ("unknown", "unavailable"):
                try:
                    self._battery_discharge_baseline[bid] = finite_float(discharge_state.state)
                except (ValueError, TypeError):
                    pass
            return self._battery_sign_inverted[bid]

        # Need meaningful power to detect (ignore noise)
        if abs(power) < 100:
            return self._battery_sign_inverted[bid]  # Keep last known state

        # Read energy counter values
        charge_state = self.hass.states.get(charge_entity)
        discharge_state = self.hass.states.get(discharge_entity)

        if not charge_state or charge_state.state in ("unknown", "unavailable"):
            return self._battery_sign_inverted[bid]
        if not discharge_state or discharge_state.state in ("unknown", "unavailable"):
            return self._battery_sign_inverted[bid]

        try:
            charge_val = finite_float(charge_state.state)
            discharge_val = finite_float(discharge_state.state)
        except (ValueError, TypeError):
            return self._battery_sign_inverted[bid]

        # First call: store baselines, don't correct yet.
        # #476 item 5: honour a restored lock even here (counters can
        # sit unknown for the whole warmup). Default False unchanged.
        if self._battery_charge_baseline[bid] is None:
            self._battery_charge_baseline[bid] = charge_val
            self._battery_discharge_baseline[bid] = discharge_val
            return self._battery_sign_inverted[bid]

        deltas = self._counter_deltas(
            self._battery_charge_baseline[bid],
            self._battery_discharge_baseline[bid],
            charge_val, discharge_val,
        )

        # Update baselines for next cycle
        self._battery_charge_baseline[bid] = charge_val
        self._battery_discharge_baseline[bid] = discharge_val

        if deltas is None:
            # Counter reset (#476) — re-baselined above, sit this cycle out.
            _LOGGER.debug(
                "Battery '%s' energy counter reset detected — re-baselined, "
                "skipping sign vote",
                bid,
            )
            return self._battery_sign_inverted[bid]
        charge_delta, discharge_delta = deltas

        # Determine convention from correlation:
        # power > 0 + charge growing → SEM convention (+ = charge) → no negate
        # power > 0 + discharge growing → opposite convention (+ = discharge) → negate
        # power < 0 + charge growing → opposite convention (- = charge) → negate
        # power < 0 + discharge growing → SEM convention (- = discharge) → no negate
        detected = None
        if charge_delta > 0.001 and discharge_delta < 0.001:
            # Charge counter increasing
            detected = power < 0  # If power negative during charge → negate
        elif discharge_delta > 0.001 and charge_delta < 0.001:
            # Discharge counter increasing
            detected = power > 0  # If power positive during discharge → negate

        if detected is None:
            return self._battery_sign_inverted[bid]

        # #588 B2 — magnitude-weighted accumulator (mirrors grid path from #461).
        # Each clear single-direction cycle adds |power| toward SEM (+) or
        # opposite (−). Lock only when enough directional cycles have contributed
        # AND the dominant direction holds a strong majority of ALL accumulated
        # magnitude — so a mixed/transient burst that the old 3-consecutive vote
        # could lock through now stays diluted and never locks.
        if not self._battery_sign_detected[bid]:
            # Sign encoding (M-3): evidence accumulates NEGATIVE when the cycle
            # says "needs negate" (detected=True) and POSITIVE for SEM
            # convention. So a net-negative evidence → lock inverted=True below.
            weight = abs(power)
            self._battery_sign_evidence[bid] += -weight if detected else weight
            self._battery_sign_total_mag[bid] += weight
            self._battery_sign_samples[bid] += 1

            confidence = (
                abs(self._battery_sign_evidence[bid]) / self._battery_sign_total_mag[bid]
                if self._battery_sign_total_mag[bid] > 0 else 0.0
            )
            if (
                self._battery_sign_samples[bid] >= self._BATTERY_SIGN_MIN_SAMPLES
                and confidence >= self._BATTERY_SIGN_MIN_CONFIDENCE
            ):
                self._battery_sign_inverted[bid] = self._battery_sign_evidence[bid] < 0
                self._battery_sign_detected[bid] = True
                # #N1 — include counter entity IDs in the lock log so a wrong
                # lock is diagnosable from the log alone (mirrors grid lock log).
                _LOGGER.info(
                    "Battery sign detected for '%s' from Energy Dashboard counters: %s "
                    "(confidence=%.2f, evidence=%.0f, total_mag=%.0f, samples=%d, "
                    "power=%.0fW, charge_delta=%.3f, discharge_delta=%.3f, "
                    "charge_counter=%s, discharge_counter=%s)",
                    bid,
                    "negating (opposite convention)"
                    if self._battery_sign_inverted[bid]
                    else "no correction (SEM convention)",
                    confidence,
                    self._battery_sign_evidence[bid],
                    self._battery_sign_total_mag[bid],
                    self._battery_sign_samples[bid],
                    power, charge_delta, discharge_delta,
                    charge_entity, discharge_entity,
                )

        return self._battery_sign_inverted[bid]
