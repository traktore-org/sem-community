"""#1584 — every power and energy unit Home Assistant offers reads at HA's ratio.

Found while fixing #1584 (a kW load read as W on the flow picture). The unit
table matched units lower-cased, so ``mW`` (milliwatt) read as ``MW``
(megawatt) and ``mWh`` as ``MWh``: 10^9 times too high. Its comment said HA
has no milliwatt; HA 2026.12 lists both, and a user may pick either as the
display unit of a power or energy sensor. ``TW``, ``BTU/h``, ``TWh``, joules,
calories and therms had no entry and read as W or kWh.

The guard walks HA's own unit lists (``UnitOfPower``, ``UnitOfEnergy``) and
compares each with HA's converter, so a unit HA adds later fails here until
the table knows it.
"""
from __future__ import annotations

import pytest
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from custom_components.solar_energy_management.coordinator.units import (
    energy_state_to_kwh,
    is_energy_unit,
    is_power_unit,
    power_state_to_watts,
    power_unit_scale,
)


class _S:
    """Minimal HA State stand-in."""

    def __init__(self, state, unit=None):
        self.state = state
        self.attributes = {} if unit is None else {"unit_of_measurement": unit}


@pytest.mark.unit
@pytest.mark.parametrize("unit", list(UnitOfPower))
def test_every_ha_power_unit_reads_at_has_ratio(unit):
    want = PowerConverter.convert(7.0, unit, UnitOfPower.WATT)
    assert power_state_to_watts(_S("7", str(unit))) == pytest.approx(want, rel=1e-9)
    assert power_unit_scale(_S("7", str(unit))) == pytest.approx(want / 7.0, rel=1e-9)
    assert is_power_unit(str(unit))


@pytest.mark.unit
@pytest.mark.parametrize("unit", list(UnitOfEnergy))
def test_every_ha_energy_unit_reads_at_has_ratio(unit):
    want = EnergyConverter.convert(7.0, unit, UnitOfEnergy.KILO_WATT_HOUR)
    assert energy_state_to_kwh(_S("7", str(unit))) == pytest.approx(want, rel=1e-9)
    assert is_energy_unit(str(unit))


@pytest.mark.unit
def test_milli_is_not_mega():
    """The reporter-class case: 5000 mW is 5 W, not 5 GW."""
    assert power_state_to_watts(_S("5000", "mW")) == pytest.approx(5.0)
    assert power_state_to_watts(_S("5000", " mW ")) == pytest.approx(5.0)
    assert power_state_to_watts(_S("1.5", "MW")) == 1_500_000.0
    assert energy_state_to_kwh(_S("2000000", "mWh")) == pytest.approx(2.0)
    assert energy_state_to_kwh(_S("2", "MWh")) == 2000.0


@pytest.mark.unit
def test_a_template_lower_case_mega_stays_mega():
    """Only HA's own spelling is milli; "mw"/"MWH" written by hand keep the
    old reading, so no working install changes."""
    assert power_state_to_watts(_S("1.5", "mw")) == 1_500_000.0
    assert power_state_to_watts(_S("1.5", "MW ")) == 1_500_000.0
    assert energy_state_to_kwh(_S("2", "mwh")) == 2000.0
    assert energy_state_to_kwh(_S("2", "MWH")) == 2000.0


@pytest.mark.unit
def test_old_readings_unchanged():
    assert power_state_to_watts(_S("11", "kw")) == 11000.0
    assert power_state_to_watts(_S("11", None)) == 11.0
    assert power_state_to_watts(_S("11", "VA")) == 11.0
    assert energy_state_to_kwh(_S("11", None)) == 11.0
    assert energy_state_to_kwh(_S("11000", "Wh")) == 11.0
    assert power_state_to_watts(_S("unavailable", "mW"), default=0.0) == 0.0
