"""Open the configured link to the unit."""

from collections.abc import Mapping
from typing import Any

from modbus_connection import ModbusSerialParams, ModbusTcpParams, ModbusUnit

from homeassistant.components.modbus import async_get_unit
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_BAUDRATE,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    PARITIES,
    TRANSPORT_HTTP,
    TRANSPORT_TCP,
)
from .http import SaveConnectUnit

# Read to check the link: the active user mode input register.
PROBE_ADDRESS = 1160

type SystemairUnit = ModbusUnit | SaveConnectUnit


def modbus_params(data: Mapping[str, Any]) -> ModbusTcpParams | ModbusSerialParams:
    """Return the Modbus link parameters of a Modbus TCP or RTU entry."""
    if data[CONF_TRANSPORT] == TRANSPORT_TCP:
        return ModbusTcpParams(host=data[CONF_HOST], port=data[CONF_PORT])
    return ModbusSerialParams(
        device=data[CONF_DEVICE],
        baudrate=data[CONF_BAUDRATE],
        parity=PARITIES[data[CONF_PARITY]],
    )


def http_unit(hass: HomeAssistant, data: Mapping[str, Any]) -> SaveConnectUnit:
    """Return the SAVE Connect 2 unit of an HTTP entry."""
    return SaveConnectUnit(async_get_clientsession(hass), data[CONF_HOST])


@callback
def async_create_unit(hass: HomeAssistant, entry: ConfigEntry) -> SystemairUnit:
    """Return the unit of a config entry, held until the entry unloads."""
    if entry.data[CONF_TRANSPORT] == TRANSPORT_HTTP:
        return http_unit(hass, entry.data)
    return async_get_unit(
        hass, entry, modbus_params(entry.data), entry.data[CONF_UNIT_ID]
    )
