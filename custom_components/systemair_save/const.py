"""Constants for the Systemair SAVE integration."""

from datetime import timedelta
from typing import Literal

DOMAIN = "systemair_save"

CONF_TRANSPORT = "transport"
CONF_UNIT_ID = "unit_id"
CONF_BAUDRATE = "baudrate"
CONF_PARITY = "parity"
CONF_EXCHANGER = "exchanger"
CONF_EXTRA_CONTROLLER = "extra_controller"
CONF_FEATURES = "features"
CONF_INSTALLER = "installer"
CONF_ALLOW_WRITES = "allow_writes"

TRANSPORT_HTTP = "http"
TRANSPORT_TCP = "modbus_tcp"
TRANSPORT_SERIAL = "modbus_serial"
TRANSPORTS = (TRANSPORT_HTTP, TRANSPORT_TCP, TRANSPORT_SERIAL)
# Parity as stored in the entry, and the letter the serial link takes.
PARITIES: dict[str, Literal["N", "E", "O"]] = {"none": "N", "even": "E", "odd": "O"}

EXCHANGERS = ("rotary", "counterflow")
# The extra controller's mode, as the unit numbers it; only one can be installed.
EXTRA_CONTROLLERS = ("none", "preheater", "heating", "cooling", "geo_exchanger")
FEATURES = (
    "heater",
    "water_heater",
    "cooler",
    "change_over",
    "co2_sensor",
    "rh_sensor",
    "room_sensor",
    "extract_sensor",
    "exhaust_sensor",
    "vav_cav",
    "cooker_hood",
    "vacuum_cleaner",
    "pressure_guard",
    "configurable_inputs",
    "week_schedule",
    "alarm_history",
)
DEFAULT_FEATURES = ("heater",)

SCAN_INTERVAL = timedelta(seconds=10)
