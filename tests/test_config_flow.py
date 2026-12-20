"""Test the config, reconfigure and options flows."""

import asyncio
from collections.abc import Iterator
from typing import Any, NoReturn
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError
from modbus_connection import (
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusSerialParams,
    ModbusTcpParams,
)
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
from modbus_connection.model import uint32
import probatio
import pytest

from custom_components.systemair_save import async_setup_entry as real_setup_entry
from custom_components.systemair_save.config_flow import (
    CONNECTION_SCHEMAS,
    OPTIONS_SCHEMA,
    UNIT_SCHEMA,
    _async_read_optional,
)
from custom_components.systemair_save.const import (
    CONF_ALLOW_WRITES,
    CONF_BAUDRATE,
    CONF_EXCHANGER,
    CONF_EXTRA_CONTROLLER,
    CONF_FEATURES,
    CONF_INSTALLER,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DOMAIN,
    TRANSPORT_HTTP,
    TRANSPORT_SERIAL,
)
from custom_components.systemair_save.http import SaveConnectUnit
from homeassistant.components.modbus import (
    async_get_temporary_unit as real_get_temporary_unit,
    async_get_unit as real_get_unit,
)
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
    OperationNotAllowed,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from tests.conftest import (
    IDENTITY,
    REGISTERS,
    TCP_DATA,
    FakeResponse,
    FakeSaveConnectSession,
    ProbeRecorder,
    make_entry,
)

pytestmark = pytest.mark.asyncio

UNIT_INPUT = {
    CONF_EXCHANGER: "rotary",
    CONF_EXTRA_CONTROLLER: "preheater",
    CONF_FEATURES: ["heater", "cooler"],
}
TCP_INPUT = {CONF_HOST: "192.0.2.10", CONF_PORT: 502, CONF_UNIT_ID: 1}
SERIAL_INPUT = {
    CONF_DEVICE: "/dev/ttyUSB0",
    CONF_BAUDRATE: 115200,
    CONF_PARITY: "none",
    CONF_UNIT_ID: 1,
}
SERIAL_DATA = {CONF_TRANSPORT: TRANSPORT_SERIAL, **SERIAL_INPUT, **UNIT_INPUT}
HTTP_DATA = {CONF_TRANSPORT: TRANSPORT_HTTP, CONF_HOST: "192.0.2.20", **UNIT_INPUT}
MAC = "00:11:22:33:44:55"


@pytest.fixture(autouse=True)
def no_setup() -> Iterator[None]:
    """Create entries without setting them up."""
    with patch("custom_components.systemair_save.async_setup_entry", return_value=None):
        yield


@pytest.fixture
def save_connect() -> Iterator[FakeSaveConnectSession]:
    """Answer as a SAVE Connect 2 module on a VTC 300 with older firmware."""
    session = FakeSaveConnectSession(
        menu={"mac": MAC},
        unit_version={"MB Model": "SAVE VTC 300"},
        default_zero=False,
    )
    with patch(
        "custom_components.systemair_save.config_flow.http_unit",
        side_effect=lambda _hass, data: SaveConnectUnit(
            session,  # type: ignore[arg-type]
            data[CONF_HOST],
        ),
    ):
        yield session


async def _start(hass: HomeAssistant, transport: str) -> ConfigFlowResult:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": transport}
    )


async def _submit(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any]
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def _reconfigure(hass: HomeAssistant, entry: ConfigEntry) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


def _suggested(result: ConfigFlowResult, key: str) -> Any:
    schema = result["data_schema"]
    assert schema is not None
    for marker in schema.schema:
        if marker == key:
            return (marker.description or {}).get("suggested_value")
    raise KeyError(key)


def _entry_state(entry: ConfigEntry) -> ConfigEntryState:
    return entry.state


async def test_schemas_serialize() -> None:
    """Serialize every flow schema cleanly for the Home Assistant frontend."""
    for schema in (
        *CONNECTION_SCHEMAS.values(),
        *(schema.extend(UNIT_SCHEMA) for schema in CONNECTION_SCHEMAS.values()),
        probatio.Schema(UNIT_SCHEMA),
        OPTIONS_SCHEMA,
    ):
        assert probatio.to_field_list(schema, custom_serializer=cv.custom_serializer)


async def test_modbus_tcp(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Create a Modbus TCP entry after reading the unit."""
    # Older firmware without undocumented setup registers still detects documented sensors.
    for address in (2132, 3001, 3013, 3014):
        unit.fail_read(
            address,
            IllegalDataAddressError(message="No register"),
            register_type="holding",
        )
    # One missing documented register falls back per field without losing others.
    unit.fail_read(
        1001, IllegalDataAddressError(message="No register"), register_type="input"
    )
    # An overheat sensor reading, besides the exhaust air one, and pressure control.
    unit.load_raw({"input": {12107: 189}, "holding": {1273: 2}})
    result = await _start(hass, "modbus_tcp")
    assert result["step_id"] == "modbus_tcp"
    # Invalid host syntax is rejected cleanly on the form.
    bad = await _submit(hass, result, {**TCP_INPUT, CONF_HOST: "http://192.0.2.10"})
    assert bad["errors"] == {"base": "cannot_connect"}
    result = await _submit(hass, bad, {**TCP_INPUT, CONF_HOST: " 192.0.2.10 "})
    assert result["step_id"] == "unit"
    assert modbus_probes.calls[-1] == (ModbusTcpParams(host="192.0.2.10", port=502), 1)
    assert _suggested(result, CONF_EXCHANGER) is None
    assert _suggested(result, CONF_EXTRA_CONTROLLER) == "none"
    assert _suggested(result, CONF_FEATURES) == ["heater", "exhaust_sensor", "vav_cav"]
    # Fallback deduplicates register 12101 (0-based 12100) shared by heater and water_heater.
    assert [
        (e.register_type, e.address) for e in unit.read_events if e.address == 12100
    ] == [("input", 12100)]
    # A concurrent flow for the same Modbus unit aborts at the unit step too.
    raced = await _start(hass, "modbus_tcp")
    raced = await _submit(hass, raced, TCP_INPUT)
    assert raced["step_id"] == "unit"
    result = await _submit(hass, result, UNIT_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Systemair SAVE"
    assert result["data"] == {**TCP_DATA, **UNIT_INPUT}

    raced = await _submit(hass, raced, UNIT_INPUT)
    assert raced["type"] is FlowResultType.ABORT
    assert raced["reason"] == "already_configured"

    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"

    # Hostname case and IPv6 formatting normalize before duplicate matching.
    named = await _start(hass, "modbus_tcp")
    named = await _submit(hass, named, {**TCP_INPUT, CONF_HOST: "SAVE.local"})
    named = await _submit(hass, named, UNIT_INPUT)
    assert named["data"][CONF_HOST] == "save.local"
    dup_case = await _start(hass, "modbus_tcp")
    dup_case = await _submit(hass, dup_case, {**TCP_INPUT, CONF_HOST: "save.local"})
    assert dup_case["type"] is FlowResultType.ABORT
    assert dup_case["reason"] == "already_configured"

    # A connection drop mid-fallback stops immediately while keeping earlier non-default reads.
    unit.load_raw({"input": {12103: 210}})
    unit.fail_read(12106, ModbusConnectionError("gone"), register_type="input")
    unit.read_events.clear()
    dropped = await _start(hass, "modbus_tcp")
    dropped = await _submit(
        hass, dropped, {**TCP_INPUT, CONF_HOST: "[2001:0db8::0010]"}
    )
    assert dropped["step_id"] == "unit"
    assert ("holding", 1273) not in {
        (e.register_type, e.address) for e in unit.read_events
    }
    assert _suggested(dropped, CONF_FEATURES) == ["heater", "room_sensor"]
    dropped = await _submit(hass, dropped, UNIT_INPUT)
    assert dropped["data"][CONF_HOST] == "2001:db8::10"


@pytest.mark.parametrize(
    ("mode", "extra_controller"),
    [
        (0, "none"),
        (1, "preheater"),
        (2, "heating"),
        (3, "cooling"),
        (4, "geo_exchanger"),
        (9, "none"),  # a mode the integration does not know
    ],
)
async def test_extra_controller_mode(
    hass: HomeAssistant, unit: MockModbusUnit, mode: int, extra_controller: str
) -> None:
    """Preselect the extra controller's mode and exchanger from setup registers."""
    unit.load_raw({"holding": {2132: 1, 3001: 2, 3013: 2, 3014: mode}})
    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert _suggested(result, CONF_EXCHANGER) == "counterflow"
    assert _suggested(result, CONF_EXTRA_CONTROLLER) == extra_controller
    assert _suggested(result, CONF_FEATURES) == [
        "heater",
        "water_heater",
        "cooler",
        "change_over",
        "exhaust_sensor",
    ]


async def test_setup_registers_override_sensor_heuristics(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Trust authoritative heater/cooler setup registers over sensor readings."""
    # Change-over coil (3001=3) with FPT sensor (12100!=0) does not tick water_heater.
    unit.load_raw({"input": {12100: 150}, "holding": {3001: 3, 3013: 2, 3014: 0}})
    unit.fail_read(
        2132, IllegalDataAddressError(message="No register"), register_type="holding"
    )
    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert _suggested(result, CONF_EXCHANGER) is None
    assert _suggested(result, CONF_FEATURES) == [
        "heater",
        "cooler",
        "change_over",
        "exhaust_sensor",
    ]

    # Disabled heater (3001=0) with wired OHT sensor (12107!=0) does not tick heater;
    # missing cooler/extra_controller setup registers are skipped cleanly.
    unit.load_raw({"input": {12107: 189}, "holding": {3001: 0}})
    for addr in (3013, 3014):
        unit.fail_read(
            addr,
            IllegalDataAddressError(message="No register"),
            register_type="holding",
        )
    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert _suggested(result, CONF_FEATURES) == ["exhaust_sensor"]

    # Missing heater setup register leaves other setup registers and sensor heuristics working.
    unit.fail_read(3013, None, register_type="holding")
    unit.load_raw({"holding": {3013: 1}})
    unit.fail_read(
        3001, IllegalDataAddressError(message="No register"), register_type="holding"
    )
    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert _suggested(result, CONF_FEATURES) == [
        "heater",
        "water_heater",
        "cooler",
        "exhaust_sensor",
    ]

    # Connection failure during detection falls back cleanly to default features.
    unit.fail_read(12100, ModbusConnectionError("gone"), register_type="input")
    unit.fail_read(3013, ModbusConnectionError("gone"), register_type="holding")
    result = await _start(hass, "modbus_tcp")
    result = await _submit(hass, result, TCP_INPUT)
    assert _suggested(result, CONF_FEATURES) == ["heater"]


async def test_modbus_serial(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Create a Modbus RTU entry named by the model the unit reports."""
    unit.load_raw(IDENTITY)
    unit.read_events.clear()
    result = await _start(hass, "modbus_serial")
    serial = {**SERIAL_INPUT, CONF_BAUDRATE: 4800}
    result = await _submit(hass, result, serial)
    assert modbus_probes.calls == [
        (ModbusSerialParams(device="/dev/ttyUSB0", baudrate=4800, parity="N"), 1)
    ]
    assert _suggested(result, CONF_EXCHANGER) == "rotary"
    # Setup reads only the model register (8020), not versions, serial, or exchanger register.
    addresses = {(e.register_type, e.address) for e in unit.read_events}
    assert ("input", 8020) in addresses
    assert ("input", 20000) not in addresses
    assert ("input", 8900) not in addresses
    assert ("holding", 2132) not in addresses
    result = await _submit(hass, result, UNIT_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SAVE VTR 500"
    assert result["data"] == {CONF_TRANSPORT: TRANSPORT_SERIAL, **serial, **UNIT_INPUT}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ModbusConnectionError("gone"), "cannot_connect"),
        (HomeAssistantError("in use"), "device_in_use"),
    ],
)
async def test_modbus_errors(
    hass: HomeAssistant, unit: MockModbusUnit, error: Exception, reason: str
) -> None:
    """Show why the unit could not be reached, then recover."""
    result = await _start(hass, "modbus_tcp")
    with patch(
        "custom_components.systemair_save.config_flow.async_get_temporary_unit",
        side_effect=error,
    ):
        result = await _submit(hass, result, TCP_INPUT)
    assert result["errors"] == {"base": reason}
    result = await _submit(hass, result, TCP_INPUT)
    assert result["step_id"] == "unit"

    # A failed probe after reading a model does not leak title or exchanger into a retry.
    unit.load_raw(IDENTITY)
    result = await _start(hass, "modbus_tcp")
    with patch(
        "custom_components.systemair_save.config_flow.SystemairConfigFlow._async_detect",
        side_effect=ValueError("bad frame"),
    ):
        result = await _submit(hass, result, TCP_INPUT)
    assert result["errors"] == {"base": "cannot_connect"}
    unit.load_raw({"input": {8020: 0}})
    unit.fail_read(
        2132, IllegalDataAddressError(message="No register"), register_type="holding"
    )
    result = await _submit(hass, result, TCP_INPUT)
    assert result["step_id"] == "unit"
    assert _suggested(result, CONF_EXCHANGER) is None
    created = await _submit(hass, result, UNIT_INPUT)
    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == "Systemair SAVE"


async def test_save_connect(
    hass: HomeAssistant, save_connect: FakeSaveConnectSession
) -> None:
    """Name the entry by model, pack HTTP detection into 1 read, and abort duplicates early."""
    save_connect.menu = {"mac": f" {MAC.upper()} "}
    save_connect.default_zero = True
    save_connect.registers = {3001: 1, 3013: 1, 3014: 2, 12106: 75}
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert _suggested(result, CONF_EXCHANGER) == "counterflow"
    assert _suggested(result, CONF_EXTRA_CONTROLLER) == "heating"
    assert _suggested(result, CONF_FEATURES) == ["heater", "cooler", "exhaust_sensor"]
    # Setup + doc detection fields pack into 1 single /mread request (excluding 2132).
    assert len(save_connect.reads) == 1
    assert "2132" not in save_connect.reads[0]
    result = await _submit(hass, result, UNIT_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "SAVE VTC 300"
    assert result["result"].unique_id == MAC

    # Already-configured MAC aborts right after /menu without calling /unit_version or /mread.
    save_connect.urls.clear()
    save_connect.reads.clear()
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: " 192.0.2.21 "})
    assert result["type"] is FlowResultType.ABORT
    assert save_connect.urls == ["http://192.0.2.21/menu"]
    assert save_connect.reads == []
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.data[CONF_HOST] == "192.0.2.21"


async def test_save_connect_unknown_model_and_missing_mac(
    hass: HomeAssistant, save_connect: FakeSaveConnectSession
) -> None:
    """Fall back to register 2132 without model, trim whitespace, reject missing MAC."""
    save_connect.unit_version = {"MB Model": "   "}
    save_connect.registers = {2132: 1}
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert _suggested(result, CONF_EXCHANGER) == "counterflow"
    created = await _submit(hass, result, UNIT_INPUT)
    assert created["title"] == "Systemair SAVE"
    await hass.config_entries.async_remove(created["result"].entry_id)

    save_connect.unit_version = {}
    save_connect.registers = {}
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert _suggested(result, CONF_EXCHANGER) is None
    hass.config_entries.flow.async_abort(result["flow_id"])

    save_connect.menu = {}
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_save_connect_unreachable(
    hass: HomeAssistant, save_connect: FakeSaveConnectSession
) -> None:
    """Ask again when `/menu` or `/unit_version` fails."""
    save_connect.menu = ClientError("gone")
    result = await _start(hass, "http")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert result["errors"] == {"base": "cannot_connect"}

    save_connect.menu = {"mac": MAC}
    save_connect.unit_version = ClientError("gone")
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert result["errors"] == {"base": "cannot_connect"}

    # Failed /unit_version clears unique_id so another flow for the same MAC is not blocked.
    save_connect.unit_version = {"MB Model": "SAVE VTC 300"}
    second = await _start(hass, "http")
    second = await _submit(hass, second, {CONF_HOST: "192.0.2.20"})
    assert second["step_id"] == "unit"
    hass.config_entries.flow.async_abort(second["flow_id"])

    # Older SAVE Connect 2 firmware lacking undocumented setup registers keeps
    # all documented detection fields packed in 1 request (not 16 individual reads).
    save_connect.unit_version = {"MB Model": "SAVE VTC 300"}
    save_connect.default_zero = True
    save_connect.missing = {3001, 3013, 3014}
    save_connect.registers = {12106: 75, 1273: 2}
    save_connect.reads.clear()
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert result["step_id"] == "unit"
    assert _suggested(result, CONF_FEATURES) == ["exhaust_sensor", "vav_cav"]
    # 1 combined fail + 1 setup fail + 3 setup checks + 1 packed doc read = 6 (vs 16).
    assert len(save_connect.reads) == 6
    hass.config_entries.flow.async_abort(result["flow_id"])

    # Transport error during HTTP /mread detection falls back cleanly to defaults.
    save_connect.missing = set()
    orig_get = save_connect.get

    def fail_mread(url: Any, timeout: Any) -> FakeResponse:
        if "/mread?" in str(url):
            return FakeResponse("", connect_error=ClientError("dropped"))
        return orig_get(url, timeout)

    result = await _start(hass, "http")
    with patch.object(save_connect, "get", side_effect=fail_mread):
        result = await _submit(hass, result, {CONF_HOST: "192.0.2.20"})
    assert result["step_id"] == "unit"
    assert _suggested(result, CONF_FEATURES) == ["heater"]
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_read_optional_multiword_fallback(unit: MockModbusUnit) -> None:
    """Read multi-word fields with their full register count on per-field fallback."""
    unit.load_raw({"input": {7004: 3600, 7005: 1}})
    unit.fail_read(
        9999, IllegalDataAddressError(message="missing"), register_type="input"
    )
    values = await _async_read_optional(
        unit,
        {
            "missing": (uint32(9999, word_order="little"), "input"),
            "present": (uint32(7004, word_order="little"), "input"),
        },
    )
    assert values == {"present": 3600 + 65536}


async def test_reconfigure(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Change the connection and installed options, rejecting duplicates."""
    entry = make_entry()
    other = make_entry({**TCP_DATA, CONF_UNIT_ID: 2})
    await hass.config_entries.async_add(entry)
    await hass.config_entries.async_add(other)
    result = await _reconfigure(hass, entry)
    assert _suggested(result, CONF_HOST) == "192.0.2.10"

    # Colliding with another Modbus entry aborts.
    dup = await _submit(hass, result, {**TCP_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT})
    assert dup["type"] is FlowResultType.ABORT
    assert dup["reason"] == "already_configured"

    # Changing only installed options skips probing even when the unit is offline.
    result = await _reconfigure(hass, entry)
    unit.fail_requests(ModbusConnectionError("gone"))
    unit.read_events.clear()
    opts_only = await _submit(hass, result, {**TCP_INPUT, **UNIT_INPUT})
    assert opts_only["type"] is FlowResultType.ABORT
    assert opts_only["reason"] == "reconfigure_successful"
    assert not unit.read_events
    assert entry.data[CONF_EXTRA_CONTROLLER] == "preheater"

    # Submitting reconfigure with no changes skips both probing and reloading.
    result = await _reconfigure(hass, entry)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload_mock:
        unchanged = await _submit(hass, result, {**TCP_INPUT, **UNIT_INPUT})
    assert unchanged["type"] is FlowResultType.ABORT
    assert unchanged["reason"] == "reconfigure_successful"
    reload_mock.assert_not_called()

    result = await _reconfigure(hass, entry)
    # Invalid host syntax is rejected cleanly on reconfigure.
    result = await _submit(
        hass, result, {**TCP_INPUT, CONF_HOST: "192.0.2.11/", **UNIT_INPUT}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    result = await _submit(
        hass, result, {**TCP_INPUT, CONF_HOST: "192.0.2.11", **UNIT_INPUT}
    )
    assert result["errors"] == {"base": "cannot_connect"}

    unit.fail_requests(None)
    unit.read_events.clear()
    result = await _submit(
        hass, result, {**TCP_INPUT, CONF_HOST: "192.0.2.11", **UNIT_INPUT}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.0.2.11"
    assert entry.data[CONF_FEATURES] == ["heater", "cooler"]
    assert modbus_probes.calls[-1] == (ModbusTcpParams(host="192.0.2.11", port=502), 1)
    # Reconfigure probes connectivity only and skips identity/feature reads.
    assert [(e.register_type, e.address) for e in unit.read_events] == [("input", 1160)]


async def test_reconfigure_serial_line_settings(
    hass: HomeAssistant, unit: MockModbusUnit, modbus_probes: ProbeRecorder
) -> None:
    """Temporarily unload a serial entry when changing port or line settings."""
    entry = make_entry(SERIAL_DATA)
    await hass.config_entries.async_add(entry)
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Changing only unit_id shares the live port without unloading.
    result = await _reconfigure(hass, entry)
    with patch.object(
        hass.config_entries, "async_unload", wraps=hass.config_entries.async_unload
    ) as no_unload:
        unit.fail_requests(ModbusConnectionError("gone"))
        result = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT}
        )
    no_unload.assert_not_called()
    assert result["errors"] == {"base": "cannot_connect"}
    assert modbus_probes.calls[-1] == (
        ModbusSerialParams(device="/dev/ttyUSB0", baudrate=115200, parity="N"),
        2,
    )

    # Failed probe after unloading observes NOT_LOADED during probe and restores entry.
    states_during_probe: list[ConfigEntryState] = []
    modbus_probes.on_probe = lambda _params, _uid: states_during_probe.append(
        entry.state
    )
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload_spy:
        result = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
        )
    assert states_during_probe == [ConfigEntryState.NOT_LOADED]
    assert modbus_probes.calls[-1] == (
        ModbusSerialParams(device="/dev/ttyUSB0", baudrate=19200, parity="N"),
        1,
    )
    reload_spy.assert_awaited_once_with(entry.entry_id)
    assert result["errors"] == {"base": "cannot_connect"}
    await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Switching to a symlink alias (/dev/serial/by-id/...) also unloads before probing.
    states_during_probe.clear()
    result = await _submit(
        hass,
        result,
        {**SERIAL_INPUT, CONF_DEVICE: "/dev/serial/by-id/usb-save", **UNIT_INPUT},
    )
    assert states_during_probe == [ConfigEntryState.NOT_LOADED]
    assert result["errors"] == {"base": "cannot_connect"}
    await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Post-probe race abort after unloading still restores the entry.
    unit.fail_requests(None)

    other = make_entry({**SERIAL_DATA, CONF_BAUDRATE: 19200, CONF_UNIT_ID: 5})

    async def race_conflict(_params: object, _uid: int) -> None:
        await hass.config_entries.async_add(other)

    modbus_probes.on_probe = race_conflict
    abort_race = await _submit(
        hass,
        result,
        {**SERIAL_INPUT, CONF_BAUDRATE: 19200, CONF_UNIT_ID: 5, **UNIT_INPUT},
    )
    modbus_probes.on_probe = None
    assert abort_race["type"] is FlowResultType.ABORT
    assert abort_race["reason"] == "already_configured"
    await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED
    await hass.config_entries.async_remove(other.entry_id)

    # Removing the entry mid-probe when the probe succeeds aborts cleanly without reload.
    unit.fail_requests(None)
    removed_ok = make_entry({**SERIAL_DATA, CONF_UNIT_ID: 10})
    await hass.config_entries.async_add(removed_ok)
    result = await _reconfigure(hass, removed_ok)
    modbus_probes.on_probe = lambda _p, _u: hass.config_entries.async_remove(
        removed_ok.entry_id
    )
    with patch.object(hass.config_entries, "async_reload") as skipped_reload:
        aborted = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_UNIT_ID: 10, CONF_BAUDRATE: 19200, **UNIT_INPUT},
        )
    modbus_probes.on_probe = None
    skipped_reload.assert_not_called()
    assert aborted["type"] is FlowResultType.ABORT
    assert aborted["reason"] == "entry_removed"

    # Aborting the reconfigure flow mid-probe when the probe succeeds restores the entry.
    result = await _reconfigure(hass, entry)
    modbus_probes.on_probe = lambda _p, _u: hass.config_entries.flow.async_abort(
        result["flow_id"]
    )
    with pytest.raises(UnknownFlow):
        await _submit(
            hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
        )
    modbus_probes.on_probe = None
    await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Removing the entry mid-probe skips restore cleanly instead of raising UnknownEntry.
    unit.fail_requests(ModbusConnectionError("gone"))
    removed_entry = make_entry({**SERIAL_DATA, CONF_UNIT_ID: 9})
    await hass.config_entries.async_add(removed_entry)
    result = await _reconfigure(hass, removed_entry)
    modbus_probes.on_probe = lambda _p, _u: hass.config_entries.async_remove(
        removed_entry.entry_id
    )
    with patch.object(hass.config_entries, "async_reload") as skipped_reload:
        result = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_UNIT_ID: 9, CONF_BAUDRATE: 19200, **UNIT_INPUT},
        )
    modbus_probes.on_probe = None
    skipped_reload.assert_not_called()
    assert result["errors"] == {"base": "cannot_connect"}

    # Unload failure or OperationNotAllowed aborts cleanly without probing, restoring,
    # or cancelling an existing SETUP_RETRY timer prematurely.
    retry_entry = make_entry({**SERIAL_DATA, CONF_UNIT_ID: 11})
    with patch(
        "custom_components.systemair_save.async_setup_entry",
        side_effect=ConfigEntryNotReady("offline"),
    ):
        await hass.config_entries.async_add(retry_entry)
    assert _entry_state(retry_entry) is ConfigEntryState.SETUP_RETRY
    result = await _reconfigure(hass, retry_entry)
    probes_before = len(modbus_probes.calls)
    with (
        patch.object(
            hass.config_entries, "async_unload", AsyncMock(return_value=False)
        ),
        patch.object(retry_entry, "async_cancel_retry_setup") as cancel_retry,
        patch(
            "custom_components.systemair_save.config_flow.SystemairConfigFlow._async_restore"
        ) as restore_spy,
    ):
        abort = await _submit(
            hass,
            result,
            {**SERIAL_INPUT, CONF_UNIT_ID: 11, CONF_BAUDRATE: 19200, **UNIT_INPUT},
        )
    assert abort["type"] is FlowResultType.ABORT
    assert abort["reason"] == "unload_failed"
    assert len(modbus_probes.calls) == probes_before
    cancel_retry.assert_not_called()
    restore_spy.assert_not_called()
    await hass.config_entries.async_remove(retry_entry.entry_id)

    result = await _reconfigure(hass, entry)
    with (
        patch.object(
            hass.config_entries,
            "async_unload",
            AsyncMock(side_effect=OperationNotAllowed("busy")),
        ),
        patch(
            "custom_components.systemair_save.config_flow.SystemairConfigFlow._async_restore"
        ) as restore_spy,
    ):
        abort = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
        )
    assert abort["type"] is FlowResultType.ABORT
    assert abort["reason"] == "unload_failed"
    assert len(modbus_probes.calls) == probes_before
    restore_spy.assert_not_called()

    # Cancelling mid-unload when unload fails or raises OperationNotAllowed skips reload cleanly.
    for unload_outcome in (False, OperationNotAllowed("busy")):
        unload_entered = asyncio.Event()
        release_unload = asyncio.Event()

        async def delayed_unload(
            _entry_id: str,
            *,
            outcome: bool | Exception = unload_outcome,
            entered: asyncio.Event = unload_entered,
            release: asyncio.Event = release_unload,
        ) -> bool:
            entered.set()
            await release.wait()
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        result = await _reconfigure(hass, entry)
        with (
            patch.object(
                hass.config_entries, "async_unload", side_effect=delayed_unload
            ),
            patch.object(hass.config_entries, "async_reload") as skipped_reload,
        ):
            task = asyncio.create_task(
                _submit(
                    hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
                )
            )
            await unload_entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            release_unload.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        await hass.async_block_till_done()
        skipped_reload.assert_not_called()

    # Cancelling mid-probe after unload propagates CancelledError immediately while
    # restoring the unloaded entry in the background.
    probe_entered = asyncio.Event()
    reload_entered = asyncio.Event()
    release_reload = asyncio.Event()
    orig_reload = hass.config_entries.async_reload

    async def slow_probe(*_args: object, **_kwargs: object) -> NoReturn:
        probe_entered.set()
        await asyncio.Future[None]()
        raise AssertionError  # pragma: no cover

    async def gated_reload(entry_id: str) -> bool:
        reload_entered.set()
        await release_reload.wait()
        return await orig_reload(entry_id)

    result = await _reconfigure(hass, entry)
    with (
        patch(
            "custom_components.systemair_save.config_flow.SystemairConfigFlow._async_probe",
            side_effect=slow_probe,
        ),
        patch.object(hass.config_entries, "async_reload", side_effect=gated_reload),
    ):
        task = asyncio.create_task(
            _submit(hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT})
        )
        await probe_entered.wait()
        assert _entry_state(entry) is ConfigEntryState.NOT_LOADED
        task.cancel()
        # Cancellation finishes without waiting for gated_reload to complete.
        with pytest.raises(asyncio.CancelledError):
            await task
        await reload_entered.wait()
        assert _entry_state(entry) is ConfigEntryState.NOT_LOADED
        release_reload.set()
        await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Cancelling mid-probe when no unload was needed propagates cleanly without reload.
    probe_entered.clear()
    result = await _reconfigure(hass, entry)
    with (
        patch(
            "custom_components.systemair_save.config_flow.SystemairConfigFlow._async_probe",
            side_effect=slow_probe,
        ),
        patch.object(hass.config_entries, "async_reload") as skipped_reload,
    ):
        task = asyncio.create_task(
            _submit(hass, result, {**SERIAL_INPUT, CONF_UNIT_ID: 2, **UNIT_INPUT})
        )
        await probe_entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await hass.async_block_till_done()
    skipped_reload.assert_not_called()

    # If Home Assistant is stopping during a failed probe, restore skips reloading.
    result = await _reconfigure(hass, entry)
    hass.set_state(CoreState.stopping)
    try:
        with patch.object(hass.config_entries, "async_reload") as skipped_reload:
            result = await _submit(
                hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
            )
    finally:
        hass.set_state(CoreState.running)
    assert result["errors"] == {"base": "cannot_connect"}
    skipped_reload.assert_not_called()
    await hass.config_entries.async_reload(entry.entry_id)
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # SETUP_IN_PROGRESS waits for setup_lock; if setup ends in SETUP_RETRY, restore schedules reload.
    setup_started = asyncio.Event()
    finish_setup = asyncio.Event()

    async def slow_retry_setup(_hass: HomeAssistant, _entry: ConfigEntry) -> None:
        setup_started.set()
        await finish_setup.wait()
        raise ConfigEntryNotReady("busy")

    with patch(
        "custom_components.systemair_save.async_setup_entry",
        side_effect=slow_retry_setup,
    ):
        reload_task = asyncio.create_task(
            hass.config_entries.async_reload(entry.entry_id)
        )
        await setup_started.wait()
        assert _entry_state(entry) is ConfigEntryState.SETUP_IN_PROGRESS
        result = await _reconfigure(hass, entry)
        with patch.object(
            hass.config_entries, "async_schedule_reload"
        ) as schedule_reload:
            submit_task = asyncio.create_task(
                _submit(
                    hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
                )
            )
            await asyncio.sleep(0)
            finish_setup.set()
            await reload_task
            result = await submit_task
        assert result["errors"] == {"base": "cannot_connect"}
        schedule_reload.assert_called_once_with(entry.entry_id)

    await hass.config_entries.async_reload(entry.entry_id)
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # UNLOAD_IN_PROGRESS waits for setup_lock before checking state and probing.
    unload_started = asyncio.Event()
    finish_unload = asyncio.Event()

    async def slow_unload_entry(_hass: HomeAssistant, _entry: ConfigEntry) -> None:
        unload_started.set()
        await finish_unload.wait()

    with patch(
        "custom_components.systemair_save.async_unload_entry",
        side_effect=slow_unload_entry,
    ):
        unload_task = asyncio.create_task(
            hass.config_entries.async_unload(entry.entry_id)
        )
        await unload_started.wait()
        assert _entry_state(entry) is ConfigEntryState.UNLOAD_IN_PROGRESS
        result = await _reconfigure(hass, entry)
        submit_task = asyncio.create_task(
            _submit(hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT})
        )
        await asyncio.sleep(0)
        finish_unload.set()
        await unload_task
        result = await submit_task
    assert result["errors"] == {"base": "cannot_connect"}
    assert _entry_state(entry) is ConfigEntryState.NOT_LOADED
    await hass.config_entries.async_reload(entry.entry_id)
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # Successful baud rate change unloads, probes, updates and reloads.
    unit.fail_requests(None)
    result = await _reconfigure(hass, entry)
    result = await _submit(
        hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_BAUDRATE] == 19200
    await hass.async_block_till_done()
    assert _entry_state(entry) is ConfigEntryState.LOADED

    # A non-loaded entry probes directly without unloading or restoring.
    await hass.config_entries.async_unload(entry.entry_id)
    assert _entry_state(entry) is ConfigEntryState.NOT_LOADED
    unit.fail_requests(ModbusConnectionError("gone"))
    result = await _reconfigure(hass, entry)
    with patch.object(
        hass.config_entries, "async_unload", wraps=hass.config_entries.async_unload
    ) as no_unload:
        result = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_PARITY: "even", **UNIT_INPUT}
        )
    no_unload.assert_not_called()
    assert result["errors"] == {"base": "cannot_connect"}
    assert _entry_state(entry) is ConfigEntryState.NOT_LOADED
    unit.fail_requests(None)
    result = await _submit(
        hass, result, {**SERIAL_INPUT, CONF_PARITY: "even", **UNIT_INPUT}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PARITY] == "even"


async def test_reconfigure_save_connect(
    hass: HomeAssistant, save_connect: FakeSaveConnectSession
) -> None:
    """Refuse an address that belongs to another module, skipping detection."""
    entry = make_entry(HTTP_DATA, unique_id="00:11:22:33:44:66")
    await hass.config_entries.async_add(entry)
    # Invalid host syntax is rejected cleanly on HTTP reconfigure.
    result = await _reconfigure(hass, entry)
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.21/", **UNIT_INPUT})
    assert result["errors"] == {"base": "cannot_connect"}
    assert save_connect.urls == []
    # Unchanged host skips probing and updates unit options.
    unchanged_host = await _submit(
        hass,
        result,
        {CONF_HOST: HTTP_DATA[CONF_HOST], **UNIT_INPUT, CONF_FEATURES: ["heater"]},
    )
    assert unchanged_host["reason"] == "reconfigure_successful"
    assert save_connect.urls == []
    assert entry.data[CONF_FEATURES] == ["heater"]

    result = await _reconfigure(hass, entry)
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.21", **UNIT_INPUT})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert save_connect.urls == ["http://192.0.2.21/menu"]

    save_connect.menu = ClientError("gone")
    result = await _reconfigure(hass, entry)
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.21", **UNIT_INPUT})
    assert result["errors"] == {"base": "cannot_connect"}

    save_connect.menu = {"mac": MAC}
    save_connect.urls.clear()
    entry = make_entry(HTTP_DATA, unique_id=MAC)
    await hass.config_entries.async_add(entry)
    result = await _reconfigure(hass, entry)
    result = await _submit(hass, result, {CONF_HOST: "192.0.2.22", **UNIT_INPUT})
    assert result["reason"] == "reconfigure_successful"
    assert save_connect.urls == ["http://192.0.2.22/menu"]
    assert entry.data == {**HTTP_DATA, CONF_HOST: "192.0.2.22"}

    # Removing the HTTP entry mid-probe aborts cleanly with entry_removed.
    result = await _reconfigure(hass, entry)

    async def remove_during_menu(_self: SaveConnectUnit, _path: str) -> dict[str, str]:
        await hass.config_entries.async_remove(entry.entry_id)
        return {"mac": MAC}

    with patch.object(
        SaveConnectUnit, "async_get_json", autospec=True, side_effect=remove_during_menu
    ):
        aborted = await _submit(hass, result, {CONF_HOST: "192.0.2.23", **UNIT_INPUT})
    assert aborted["type"] is FlowResultType.ABORT
    assert aborted["reason"] == "entry_removed"


async def test_options(hass: HomeAssistant) -> None:
    """Reload only when installer visibility changes, not when toggling allow_writes."""
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload_mock:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_INSTALLER: False, CONF_ALLOW_WRITES: True}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {CONF_INSTALLER: False, CONF_ALLOW_WRITES: True}
        reload_mock.assert_not_called()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_INSTALLER: True, CONF_ALLOW_WRITES: True}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {CONF_INSTALLER: True, CONF_ALLOW_WRITES: True}
        reload_mock.assert_called_once_with(entry.entry_id)


async def test_reconfigure_serial_real_modbus_connection(hass: HomeAssistant) -> None:
    """Exercise real HA modbus shared-connection hold/release across serial reconfigure."""
    connections: list[tuple[ModbusSerialParams, MockModbusConnection]] = []

    def make_connection(params: ModbusSerialParams) -> MockModbusConnection:
        conn = MockModbusConnection()
        conn.for_unit(1).load_raw(REGISTERS)
        if params.baudrate == 9600:
            conn.for_unit(1).fail_requests(ModbusConnectionError("wrong baud"))
        connections.append((params, conn))
        return conn

    entry = make_entry(SERIAL_DATA)
    with (
        patch(
            "custom_components.systemair_save.async_setup_entry",
            side_effect=real_setup_entry,
        ),
        patch(
            "custom_components.systemair_save.connection.async_get_unit",
            side_effect=real_get_unit,
        ),
        patch(
            "custom_components.systemair_save.config_flow.async_get_temporary_unit",
            side_effect=real_get_temporary_unit,
        ),
        patch(
            "homeassistant.components.modbus.connection.ModbusConnection",
            side_effect=make_connection,
        ),
    ):
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        # Failed probe at 9600 releases 115200 first (no device_in_use), then restores 115200.
        result = await _reconfigure(hass, entry)
        result = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 9600, **UNIT_INPUT}
        )
        assert result["errors"] == {"base": "cannot_connect"}
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        # Succeeding probe at 19200 releases 115200, probes 19200, updates and reloads at 19200.
        result = await _submit(
            hass, result, {**SERIAL_INPUT, CONF_BAUDRATE: 19200, **UNIT_INPUT}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_BAUDRATE] == 19200
        assert [p.baudrate for p, _ in connections] == [
            115200,
            9600,
            115200,
            19200,
            19200,
        ]
