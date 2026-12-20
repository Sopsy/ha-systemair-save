"""The Systemair SAVE integration."""

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .catalog import async_load_catalog
from .connection import async_create_unit
from .const import (
    CONF_EXCHANGER,
    CONF_EXTRA_CONTROLLER,
    CONF_FEATURES,
    DOMAIN,
)
from .coordinator import SystemairConfigEntry, SystemairCoordinator

PLATFORMS = (
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.FAN,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TIME,
)


async def async_setup_entry(hass: HomeAssistant, entry: SystemairConfigEntry) -> None:
    """Connect to the unit and add its entities."""
    catalog = await async_load_catalog(hass)
    try:
        unit = async_create_unit(hass, entry)
    except HomeAssistantError as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="device_in_use",
            translation_placeholders={"error": str(err)},
        ) from err
    # The extra controller's mode is one more installed option to the catalog.
    features = [*entry.data[CONF_FEATURES], entry.data[CONF_EXTRA_CONTROLLER]]
    coordinator = SystemairCoordinator(
        hass, entry, unit, catalog.for_unit(entry.data[CONF_EXCHANGER], features)
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    # Drop entities of features, or installer settings, that were deselected.
    registry = er.async_get(hass)
    keep = coordinator.entity_unique_ids()
    for registry_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registry_entry.unique_id not in keep:
            registry.async_remove(registry_entry.entity_id)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)


async def async_unload_entry(hass: HomeAssistant, entry: SystemairConfigEntry) -> None:
    """Unload the entities; the Modbus link closes with the entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
