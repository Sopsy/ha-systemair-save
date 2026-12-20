"""Diagnostics for Systemair SAVE."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import HomeAssistant

from .coordinator import SystemairConfigEntry
from .identity import SERIAL_NUMBER

TO_REDACT = {CONF_DEVICE, CONF_HOST, SERIAL_NUMBER}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SystemairConfigEntry
) -> dict[str, Any]:
    """Return the configuration and the latest register values."""
    coordinator = entry.runtime_data
    return {
        "data": async_redact_data(entry.data, TO_REDACT),
        "options": dict(entry.options),
        "unit_version": async_redact_data(coordinator.unit_version, TO_REDACT),
        "registers": coordinator.data,
    }
