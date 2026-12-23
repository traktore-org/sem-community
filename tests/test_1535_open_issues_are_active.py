"""A Repair of the last run is no open point (#1535, the setup list).

Home Assistant loads non-persistent Repairs of the last run as inactive
entries without a text. The setup list counted them and showed the raw
code, for example ``export_price_not_read``.
"""
from __future__ import annotations

from homeassistant.helpers import issue_registry as ir

from custom_components.solar_energy_management.const import DOMAIN
from custom_components.solar_energy_management.setup_status import (
    issue_titles, open_issues,
)


async def test_a_repair_of_the_last_run_is_not_listed(hass):
    for key in ("export_price_not_read", "import_price_no_sensor"):
        ir.async_create_issue(
            hass, DOMAIN, key, is_fixable=False, severity=ir.IssueSeverity.WARNING,
            translation_key=key, translation_placeholders={"entity": "sensor.x"})
    reg = ir.async_get(hass)
    import dataclasses
    old = reg.issues[(DOMAIN, "export_price_not_read")]
    # what the registry holds after a restart, before SEM raises it again
    reg.issues[(DOMAIN, "export_price_not_read")] = dataclasses.replace(
        old, active=False, translation_key=None, translation_placeholders=None)

    listed = open_issues(hass)
    assert [i.issue_id for i in listed] == ["import_price_no_sensor"]
    assert await issue_titles(hass, listed) != ["import_price_no_sensor"]
