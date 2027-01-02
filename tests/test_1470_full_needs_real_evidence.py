"""#1470 — a car is "full" only on real evidence.

PROD, 04.–05.12.2026. The car charged at 3.2 kW until SEM stopped it itself
("target reached", 00:32). SEM's own session record says
``taper_detected: false``. At the 10:03 restart the history scan called that
stop a "full charge" (peak > 3 kW, one 30 % dip from SEM's own 10 A → 8 A
step, then 0) and wrote SOC 100 %. The car was driven to 15 % and plugged in
again; the anchor survived the unplug, the plan skipped the car as full, and
nothing was offered — so the meter could never prove it wrong.

Three rules, each pinned here:
1. The restart scan sets ONLY the shown estimate. A power curve cannot tell
   a car's taper from SEM stepping the current down without a car SOC, so
   no decision reads what it anchors (pinned in TestASeededAnchorNeverDecides).
2. Without a real SOC reading this plug-in, only the car's own taper this
   plug-in makes it "full"; an unplug ends that. The carried-over estimate
   stays for the display and the daily decay. With a sensor nothing changes.
3. A car that is not full is planned (no deadlock): the plan asks for it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.solar_energy_management.coordinator.ev_availability import (
    plan_car_left_out_why,
)
from custom_components.solar_energy_management.coordinator.ev_taper_detector import (
    EVTaperDetector,
)

CAP = 40.0
T0 = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)


def _det() -> EVTaperDetector:
    return EVTaperDetector({"ev_battery_capacity_kwh": CAP})


def _rows(points):
    """(minutes after T0, kW) → recorder-like states."""
    return [SimpleNamespace(state=str(kw), last_changed=T0 + timedelta(minutes=m))
            for m, kw in points]


def _hass():
    h = MagicMock()
    h.states.get.return_value = SimpleNamespace(
        state="0", attributes={"unit_of_measurement": "kW"})
    return h


def _prod_0412_shape():
    """10 A (5.07 kW) for a while, SEM steps to 8 A (3.2 kW), holds flat,
    then SEM stops the charge: no curve, a step and a flat line."""
    pts = [(0, 0.0), (1, 3.12), (2, 4.7)]
    pts += [(2 + i, 4.7 + (0.01 if i % 2 else 0.0)) for i in range(1, 140)]
    pts += [(143, 5.07), (145, 3.2)]
    pts += [(145 + i * 0.33, 3.2 if i % 2 else 3.19) for i in range(1, 20)]
    pts += [(152, 0.0)]
    return pts


def _real_taper_shape():
    """7 kW, then the car's BMS brings it down by itself over minutes."""
    pts = [(0, 0.0), (1, 7.0)]
    pts += [(1 + i, 7.0) for i in range(1, 60)]
    curve = [6.5, 6.0, 5.4, 4.8, 4.1, 3.5, 2.9, 2.2, 1.6, 1.0, 0.6]
    pts += [(61 + i * 0.5, kw) for i, kw in enumerate(curve)]
    pts += [(67, 0.0)]
    return pts


async def _seed(det, points, records=None):
    with patch(
        "custom_components.solar_energy_management.coordinator."
        "recorder_history.read_states",
        AsyncMock(return_value=_rows(points)),
    ):
        return await det.async_seed_from_history(
            _hass(), "sensor.keba_p30_charging_power", days=60,
            session_records=records)


class TestTheTaperCurve:
    def test_a_step_and_a_flat_line_is_not_a_taper(self) -> None:
        flat = [(-4.0 + i * 0.33, 3200.0 if i % 2 else 3190.0) for i in range(13)]
        assert EVTaperDetector.taper_curve(flat, 5070.0) is False

    def test_power_falling_by_itself_is_a_taper(self) -> None:
        curve = [(-5.0 + i * 0.5, 6500.0 - i * 550.0) for i in range(11)]
        assert EVTaperDetector.taper_curve(curve, 7000.0) is True

    def test_a_step_sem_commanded_is_not_a_taper(self) -> None:
        """The review's trace: 11 kW, SEM steps to 3.3 kW, flat."""
        pts = [(float(i), w) for i, w in
               enumerate([11000, 11000, 3300, 3300, 3300, 3300])]
        assert EVTaperDetector.taper_curve(pts, 11000.0) is False

    def test_a_car_tapering_in_amp_steps_is_a_taper(self) -> None:
        """A KEBA lowers in amp steps as the BMS asks for less."""
        levels = [11000, 11000, 9600, 9600, 8300, 6900, 6900, 5500, 4100]
        pts = [(float(i), w) for i, w in enumerate(levels)]
        assert EVTaperDetector.taper_curve(pts, 11000.0) is True

    def test_a_taper_with_a_long_flat_tail_still_counts(self) -> None:
        levels = [7000, 6000, 5000, 4000, 3000] + [3000] * 10
        pts = [(float(i), w) for i, w in enumerate(levels)]
        assert EVTaperDetector.taper_curve(pts, 7000.0) is True

    def test_power_that_rises_again_is_not_a_taper(self) -> None:
        levels = [7000, 6000, 5000, 4000, 6500, 3000]
        pts = [(float(i), w) for i, w in enumerate(levels)]
        assert EVTaperDetector.taper_curve(pts, 7000.0) is False

    def test_too_few_points_has_no_opinion(self) -> None:
        assert EVTaperDetector.taper_curve([(0.0, 3000.0), (1.0, 1000.0)],
                                           7000.0) is False


class TestTheRestartScan:
    @pytest.mark.asyncio
    async def test_prod_0412_sems_own_stop_is_not_a_full_charge(self) -> None:
        det = _det()
        await _seed(det, _prod_0412_shape())
        assert det._last_full_timestamp is None
        assert det.still_full is False
        assert plan_car_left_out_why(det) is None   # the plan books the car

    @pytest.mark.asyncio
    async def test_a_real_taper_still_anchors_full(self) -> None:
        det = _det()
        await _seed(det, _real_taper_shape())
        assert det._last_full_timestamp is not None
        assert det._soc_anchored is True

    @pytest.mark.asyncio
    async def test_sems_own_no_taper_record_overrules_the_scan(self) -> None:
        det = _det()
        record = {"timestamp": (T0 - timedelta(minutes=5)).isoformat(),
                  "end": (T0 + timedelta(hours=10)).isoformat(),
                  "taper_detected": False}
        await _seed(det, _real_taper_shape(), records=[record])
        assert det._last_full_timestamp is None
        assert det.still_full is False

    @pytest.mark.asyncio
    async def test_a_record_that_saw_the_taper_does_not_block_it(self) -> None:
        det = _det()
        record = {"timestamp": (T0 - timedelta(minutes=5)).isoformat(),
                  "end": (T0 + timedelta(hours=10)).isoformat(),
                  "taper_detected": True}
        await _seed(det, _real_taper_shape(), records=[record])
        assert det._last_full_timestamp is not None


def _tapered_full(det: EVTaperDetector) -> EVTaperDetector:
    """Where tonight's real taper leaves a sensorless car: still plugged in."""
    det._soc_anchored = True
    det._energy_since_full = 0.0
    det._estimated_soc = 100.0
    det._full_detected = True
    return det


class TestOnlyThisPlugInsEvidenceIsFull:
    def test_no_sensor_unplug_replug_is_not_full(self) -> None:
        det = _tapered_full(_det())
        assert det.still_full is True          # still on the plug: full
        det.reset_session()                    # unplug, drive, replug
        assert det.still_full is False
        assert plan_car_left_out_why(det) is None  # planned again
        assert det._soc_anchored is True       # the estimate stays for display

    def test_a_restored_full_estimate_is_not_full(self) -> None:
        """The PROD shape after a restart: storage says 100 %, no taper and
        no reading in this plug-in."""
        det = _det()
        det.restore_state({"estimated_soc": 100.0, "energy_since_full": 0.0,
                           "soc_anchored": True, "anchor_kind": "taper"})
        assert det.still_full is False
        assert plan_car_left_out_why(det) is None

    def test_with_a_real_sensor_full_is_full_as_before(self) -> None:
        det = _det()
        det.get_virtual_soc(100.0)             # a real reading this plug-in
        assert det.still_full is True
        det.get_virtual_soc(15.0)
        assert det.still_full is False

    def test_the_daily_decay_still_runs_on_the_kept_estimate(self) -> None:
        det = _tapered_full(_det())
        det.reset_session()
        det.apply_daily_decay(8.0, 10.0)
        assert det._estimated_soc == pytest.approx(80.0, abs=0.5)


class TestNoDeadlock:
    def test_a_car_not_full_gets_a_reference_from_its_own_charge(self) -> None:
        """Unanchored after the unplug, the car is offered energy; the
        session that follows re-anchors it (bootstrap), never as full."""
        det = _tapered_full(_det())
        det.reset_session()
        assert plan_car_left_out_why(det) is None   # offered energy
        for _ in range(20):                     # the meter refutes the 100 %
            det.update_energy(0.1)
        assert det._soc_anchored is False       # #774: reference dropped
        assert det.still_full is False


class TestThePlanBooksTheCar:
    def test_the_plan_layer_does_not_skip_a_restored_full_car(self) -> None:
        """The plan's ONE fullness accessor — PROD's daily-target charger."""
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        det = _det()
        det.restore_state({"estimated_soc": 100.0, "energy_since_full": 0.0,
                           "soc_anchored": True, "anchor_kind": "taper"})
        c = SimpleNamespace(
            config={"ev_chargers": [{"id": "ev_charger", "daily_ev_target": 15.0}]},
            _ev_taper_detectors={"ev_charger": det},
            _charger_adapters={},
            _charger_power_w=lambda cid, power: None,
        )
        assert SEMCoordinator._plan_car_left_out(c, "ev_charger", None) is None


class TestTheSocResolverIgnoresAGuess:
    def _coord(self, det):
        return SimpleNamespace(
            hass=SimpleNamespace(states=SimpleNamespace(
                get=lambda eid: SimpleNamespace(state="unavailable"))),
            _ev_taper_detectors={"car": det})

    def test_a_dark_sensor_does_not_lean_on_a_restored_100(self) -> None:
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        det = _det()
        det.restore_state({"estimated_soc": 100.0, "energy_since_full": 0.0,
                           "soc_anchored": True, "anchor_kind": "taper"})
        cfg = {"vehicle_soc_entity": "sensor.car_soc"}
        assert SEMCoordinator._resolve_charger_soc(self._coord(det), "car", cfg) is None

    def test_a_dark_sensor_leans_on_this_plug_ins_reading(self) -> None:
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        det = _det()
        det.get_virtual_soc(62.0)      # a real reading earlier this plug-in
        cfg = {"vehicle_soc_entity": "sensor.car_soc"}
        assert SEMCoordinator._resolve_charger_soc(self._coord(det), "car", cfg) == 62.0


class TestARestartKeepsThisPlugInsEvidence:
    def test_a_short_restart_keeps_full_and_declined(self) -> None:
        det = _det()
        det._full_detected = True
        det.note_declined_start("2026-12-05T01:00:00+00:00")
        det2 = _det()
        det2.restore_state(det.get_state())
        assert det2.still_full is True
        assert det2.declined_start is True

    def test_a_long_outage_drops_them(self) -> None:
        det = _det()
        det._full_detected = True
        state = det.get_state()
        state["plugin_saved_at"] = "2026-01-01T00:00:00+00:00"
        det2 = _det()
        det2.restore_state(state)
        assert det2.still_full is False
        assert det2.declined_start is False


class TestASeededAnchorNeverDecides:
    """(#1470, second review) Whatever curve or text the restart scan saw,
    its anchor is display only: the plan books the car and no reader of a
    decision calls it full. Only a live taper in THIS plug-in is full."""

    @pytest.mark.asyncio
    async def test_a_seeded_100_never_makes_the_car_full(self) -> None:
        from custom_components.solar_energy_management.coordinator.coordinator import (
            SEMCoordinator,
        )
        det = _det()
        await _seed(det, _real_taper_shape())   # the scan anchors 100 %
        assert det._soc_anchored is True and det.estimated_soc == 100.0
        assert det.still_full is False
        assert plan_car_left_out_why(det) is None
        kwh = SimpleNamespace(
            config={"ev_chargers": [{"id": "car", "daily_ev_target": 15.0}]},
            _ev_taper_detectors={"car": det}, _charger_adapters={},
            _charger_power_w=lambda cid, power: None)
        assert SEMCoordinator._plan_car_left_out(kwh, "car", None) is None
        dark = SimpleNamespace(
            hass=SimpleNamespace(states=SimpleNamespace(
                get=lambda eid: SimpleNamespace(state="unavailable"))),
            _ev_taper_detectors={"car": det})
        for cfg in ({}, {"vehicle_soc_entity": "sensor.car_soc"}):
            assert SEMCoordinator._resolve_charger_soc(dark, "car", cfg) is None

    @pytest.mark.asyncio
    async def test_a_sem_ramp_seeded_as_full_still_decides_nothing(self) -> None:
        """A 16→12→8→6 A surplus ramp passes the curve rule — and still
        changes no decision."""
        ramp = [(0, 0.0), (1, 11.0)] + [(1 + i, 11.0) for i in range(1, 30)]
        ramp += [(31, 8.3), (33, 5.5), (35, 4.1), (37, 4.1), (39, 0.0)]
        det = _det()
        await _seed(det, ramp)
        assert det.still_full is False
        assert plan_car_left_out_why(det) is None

    def test_a_live_taper_this_plug_in_is_full(self) -> None:
        det = _det()
        det._full_detected = True
        assert det.still_full is True
        assert plan_car_left_out_why(det) == "car_full"
