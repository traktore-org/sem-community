"""#820 (01.10.2026) — another integration's refusal reaches the Diagnose file.

A write an inverter refuses is logged by the inverter's integration, not by
SEM, so it never reached SEM's log buffer. The buffer keeps WARNING lines of
other loggers that name an entity SEM writes to. (The charge-pacing payload
this came with was removed with charge pacing, #1529.)
"""
from __future__ import annotations

import logging

from custom_components.solar_energy_management.utils.log_buffer import (
    SEMLogBuffer,
    attach_foreign_tap,
    written_entities,
)

ENTITY = "number.battery_max_charge_power_inv_1"


class TestForeignWarningsReachTheBuffer:
    def _setup(self, watched):
        buffer = SEMLogBuffer()
        buffer.watch(watched)
        root = logging.getLogger("test_820_root")
        root.setLevel(logging.DEBUG)
        root.propagate = False
        tap = attach_foreign_tap(buffer, logger=root)
        return buffer, root, tap

    def test_a_refusal_naming_the_limit_entity_is_kept(self):
        buffer, root, tap = self._setup({ENTITY})
        try:
            logging.getLogger("test_820_root.homeassistant.core").error(
                "Error executing service: <ServiceCall number.set_value: "
                "entity_id=['%s'], value=2443.0>", ENTITY)
            lines = buffer.get_foreign_lines()
            assert len(lines) == 1
            assert ENTITY in lines[0]
            assert "FOREIGN" in lines[0]
        finally:
            root.removeHandler(tap)

    def test_a_script_warning_carrying_the_entity_in_its_logger_name_is_kept(self):
        """(02.10, mkaiser #654) A template number's set_value is a script
        in mode single; Home Assistant DROPS a second call while one runs and
        logs "Already running" under a logger NAMED after the entity — the
        message never carries the entity id. Arne's foreign log was empty
        while his writes were being dropped."""
        buffer, root, tap = self._setup({"number.battery_max_charge_power_inv_1"})
        try:
            logging.getLogger(
                "test_820_root.homeassistant.helpers.script."
                "battery_max_charge_power_inv_1_set_value").warning(
                "Battery max charge power set_value: Already running")
            lines = buffer.get_foreign_lines()
            assert len(lines) == 1
            assert "FOREIGN" in lines[0] and "Already running" in lines[0]
        finally:
            root.removeHandler(tap)

    def test_another_scripts_already_running_is_not_kept(self):
        buffer, root, tap = self._setup({"number.battery_max_charge_power_inv_1"})
        try:
            logging.getLogger(
                "test_820_root.homeassistant.helpers.script.other_set_value"
            ).warning("Other set_value: Already running")
            assert buffer.get_foreign_lines() == []
        finally:
            root.removeHandler(tap)

    def test_the_logger_match_is_anchored_on_a_segment(self):
        """A watched ``number.inv_1`` must not keep ``other_inv_10_set_value``;
        a segment that IS the object id, or starts with it and ``_``, does."""
        buffer, root, tap = self._setup({"number.inv_1"})
        try:
            logging.getLogger(
                "test_820_root.homeassistant.helpers.script.other_inv_10_set_value"
            ).warning("Other set_value: Already running")
            assert buffer.get_foreign_lines() == []
            logging.getLogger(
                "test_820_root.homeassistant.helpers.script.inv_1_set_value"
            ).warning("Inv 1 set_value: Already running")
            logging.getLogger(
                "test_820_root.homeassistant.helpers.script.inv_1"
            ).warning("Inv 1: Already running")
            assert len(buffer.get_foreign_lines()) == 2
        finally:
            root.removeHandler(tap)

    def test_an_unrelated_warning_is_not_kept(self):
        buffer, root, tap = self._setup({ENTITY})
        try:
            logging.getLogger("test_820_root.other").warning(
                "sensor.kitchen_temp is unavailable")
            assert buffer.get_foreign_lines() == []
        finally:
            root.removeHandler(tap)

    def test_info_is_not_kept(self):
        buffer, root, tap = self._setup({ENTITY})
        try:
            logging.getLogger("test_820_root.other").info(
                "set %s to 2443", ENTITY)
            assert buffer.get_foreign_lines() == []
        finally:
            root.removeHandler(tap)

    def test_sems_own_lines_are_not_doubled(self):
        buffer, root, tap = self._setup({ENTITY})
        try:
            logging.getLogger(
                "test_820_root.custom_components.solar_energy_management.x"
            ).warning("charge pacing: %s refused", ENTITY)
            assert buffer.get_foreign_lines() == []
        finally:
            root.removeHandler(tap)

    def test_the_foreign_lines_are_bounded(self):
        buffer, root, tap = self._setup({ENTITY})
        try:
            log = logging.getLogger("test_820_root.flood")
            for i in range(500):
                log.warning("%s refused %d", ENTITY, i)
            assert len(buffer.get_foreign_lines(1000)) <= 50
        finally:
            root.removeHandler(tap)


class TestWrittenEntities:
    def test_the_writable_entities_come_from_the_config(self):
        config = {
            "battery_charge_power_limit_entity": ENTITY,
            "battery_discharge_control_entity": "number.batteries_max_discharge",
            "grid_power_sensor": "sensor.grid",
            "ev_chargers": [{"current_entity": "number.keba_current",
                             "power_sensor": "sensor.keba_power",
                             "start_stop_entity": "switch.keba_enable"}],
            "batteries": [{"strategy_entity": "select.sessy_strategy"}],
            "empty_entity": "",
        }
        assert written_entities(config) == frozenset({
            ENTITY, "number.batteries_max_discharge", "number.keba_current",
            "switch.keba_enable", "select.sessy_strategy"})

    def test_a_bad_config_is_empty_not_an_error(self):
        assert written_entities(None) == frozenset()
