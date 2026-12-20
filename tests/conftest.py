"""Run the integration against a real Home Assistant and a mock Modbus unit."""

from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
import inspect
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Self
from unittest.mock import patch

from aiohttp import ClientResponseError, RequestInfo
from modbus_connection import ModbusSerialParams, ModbusTcpParams
from modbus_connection.mock import MockModbusConnection, MockModbusUnit
from multidict import CIMultiDict, CIMultiDictProxy
import pytest
import pytest_asyncio
from yarl import URL

from custom_components.systemair_save.const import (
    CONF_EXCHANGER,
    CONF_EXTRA_CONTROLLER,
    CONF_FEATURES,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DOMAIN,
    TRANSPORT_TCP,
)
from custom_components.systemair_save.http import MAX_TARGET
from homeassistant import loader
from homeassistant.config_entries import SOURCE_USER, ConfigEntries, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    deprecation,
    device_registry as dr,
    entity_registry as er,
    frame,
    restore_state,
)
from homeassistant.util import dt as dt_util

TCP_DATA = {
    CONF_TRANSPORT: TRANSPORT_TCP,
    CONF_HOST: "192.0.2.10",
    CONF_PORT: 502,
    CONF_UNIT_ID: 1,
    CONF_EXCHANGER: "rotary",
    CONF_EXTRA_CONTROLLER: "none",
    CONF_FEATURES: ["heater"],
}
# Raw words of a running VTR unit, by 0-based address.
REGISTERS: dict[str, dict[int | str, int | bool]] = {
    "input": {
        1160: 1,  # user mode: manual
        1350: 1,  # fans running
        3102: 1,  # heating
        12101: 65516,  # outdoor air -2.0 °C
        12102: 180,  # supply air 18.0 °C
        12543: 215,  # extract air 21.5 °C
        12106: 60,  # exhaust air 6.0 °C
        12135: 45,  # extract air humidity
        7004: 3600,  # filter time left, low word
        7005: 1,
        15905: 0,  # active alarms
    },
    "holding": {
        2000: 210,  # setpoint 21.0 °C
        1130: 3,  # manual fan level: normal
        1352: 1,  # manual fan stop allowed
        2504: 1,  # ECO mode
        1136: 4,  # refresh supply level: high
    },
}


def text_registers(address: int, text: str) -> dict[int | str, int | bool]:
    """Encode an ASCII string as one character per register starting at ``address``."""
    return {address + offset: ord(character) for offset, character in enumerate(text)}


# What a VTR 500 reports about itself, as read through SAVE Connect 2.
IDENTITY: dict[str, dict[int | str, int | bool]] = {
    "input": {
        20000: 1,  # main board software 1.24.0
        20001: 24,
        20002: 0,
        20006: 1,  # HMI software 1.24.0
        20007: 24,
        20009: 1,  # HMI STM software 1.24.0
        20010: 24,
        20012: 1,  # HMI resources 1.12.0
        20013: 12,
        22000: 8705,  # main board hardware
        **text_registers(8020, "SAVE VTR 500"),
        **text_registers(8060, "-"),  # no item number
        **text_registers(8900, "488831/1009511491-023/20250717"),
    }
}


def _filter_kit(
    number: int, item: str, name: str, supply: str, extract: str
) -> dict[int | str, int | bool]:
    slot = 7000 + 100 * number
    return {
        slot: 1,
        **text_registers(slot + 10, item),
        **text_registers(slot + 20, name),
        **text_registers(slot + 50, supply),
        **text_registers(slot + 70, extract),
    }


# The filter kits a VTR 500 offers, with the standard kit selected.
FILTER_KITS: dict[str, dict[int | str, int | bool]] = {
    "input": {
        **_filter_kit(1, "25315", "BF VTR 500 STD kit", "F7/ePM1 60%", "M5/ePM10 60%"),
        **_filter_kit(
            4, "317698", "BF VTR 500 OPT kit 2", "F7/ePM1 60%", "F7/ePM1 60%"
        ),
        **_filter_kit(
            5, "317697", "BF VTR 500 OPT kit 1", "F8/ePM1 70%", "M5/ePM10 60%"
        ),
    },
    "holding": {7007: 1},
}


@pytest_asyncio.fixture
async def hass(tmp_path: Path) -> AsyncIterator[HomeAssistant]:
    """Run Home Assistant with registries, finding the custom integration."""
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    # SerialPortSelector declares a usb dependency whose HTTP/websocket stack
    # is not started in this lightweight test harness.
    instance.config.components.add("usb")
    frame.async_setup(instance)
    loader.async_setup(instance)
    instance.config_entries = ConfigEntries(instance, {})
    await instance.config_entries.async_initialize()
    dr.async_setup(instance)
    await dr.async_load(instance, load_empty=True)
    await er.async_load(instance, load_empty=True)
    await restore_state.async_load(instance, load_empty=True)
    await instance.async_start()
    try:
        yield instance
    finally:
        await instance.async_stop(force=True)
        frame._hass.hass = None
        dt_util.set_default_time_zone(dt_util.UTC)


@pytest.fixture(autouse=True)
def no_deprecated_usage(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fail when Home Assistant reports deprecated API use or unit warnings."""
    frame._REPORTED_INTEGRATIONS.clear()
    deprecation._REPORTED_DEPRECATED_CONSTANTS.clear()
    deprecation._REPORTED_DEPRECATED_ENTITY_USAGE.clear()
    yield
    markers = (
        f"integration '{DOMAIN}'",
        f"from {DOMAIN}.",
        f"custom_components.{DOMAIN}.",
        "This will stop working in Home Assistant",
    )
    reports = [
        message
        for record in caplog.records
        if any(marker in (message := record.getMessage()) for marker in markers)
    ]
    assert not reports


class ProbeRecorder:
    """Record ``async_get_temporary_unit`` calls and run an optional probe hook."""

    def __init__(self) -> None:
        """Start with no recorded probes."""
        self.calls: list[tuple[ModbusTcpParams | ModbusSerialParams, int]] = []
        self.on_probe: (
            Callable[[ModbusTcpParams | ModbusSerialParams, int], Any] | None
        ) = None


@pytest.fixture
def modbus_probes() -> ProbeRecorder:
    """Track temporary Modbus unit probes during config flows."""
    return ProbeRecorder()


@pytest.fixture
def unit(modbus_probes: ProbeRecorder) -> Iterator[MockModbusUnit]:
    """Serve a running unit wherever the integration asks for a Modbus unit."""
    mock = MockModbusConnection().for_unit(1)
    mock.load_raw(REGISTERS)

    @asynccontextmanager
    async def temporary_unit(
        _hass: HomeAssistant,
        params: ModbusTcpParams | ModbusSerialParams,
        unit_id: int,
    ) -> AsyncIterator[MockModbusUnit]:
        modbus_probes.calls.append((params, unit_id))
        if modbus_probes.on_probe is not None:
            result = modbus_probes.on_probe(params, unit_id)
            if inspect.isawaitable(result):
                await result
        yield mock

    with (
        patch(
            "custom_components.systemair_save.connection.async_get_unit",
            return_value=mock,
        ),
        patch(
            "custom_components.systemair_save.config_flow.async_get_temporary_unit",
            temporary_unit,
        ),
    ):
        yield mock


def make_entry(
    data: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    unique_id: str | None = None,
    *,
    pref_disable_new_entities: bool = False,
) -> ConfigEntry:
    """Build a Modbus TCP entry, or one with other data."""
    return ConfigEntry(
        data=data or TCP_DATA,
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options=options or {},
        pref_disable_new_entities=pref_disable_new_entities,
        source=SOURCE_USER,
        subentries_data=None,
        title="Systemair SAVE",
        unique_id=unique_id,
        version=1,
    )


type SetUp = Callable[..., Any]


@pytest.fixture
def setup_entry(hass: HomeAssistant, unit: MockModbusUnit) -> SetUp:
    """Add and set up an entry, enabling the given entity keys first."""

    async def setup(
        *,
        data: dict[str, Any] | None = None,
        features: list[str] | None = None,
        options: dict[str, Any] | None = None,
        unique_id: str | None = None,
        enable: tuple[str, ...] = (),
    ) -> ConfigEntry:
        entry_data = dict(data or TCP_DATA)
        if features is not None:
            entry_data[CONF_FEATURES] = features
        entry = make_entry(data=entry_data, options=options, unique_id=unique_id)
        prefix = entry.unique_id or entry.entry_id
        for platform_key in enable:
            platform, key = platform_key.split(".")
            er.async_get(hass).async_get_or_create(platform, DOMAIN, f"{prefix}_{key}")
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        return entry

    return setup


def entity_id(hass: HomeAssistant, platform: str, entry: ConfigEntry, key: str) -> str:
    """Look up an entity by its catalog key."""
    found = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{entry.unique_id or entry.entry_id}_{key}"
    )
    assert found is not None, key
    return found


class FakeResponse:
    """Answer one HTTP request with a body, read error, or connection error."""

    def __init__(
        self,
        body: str | bytes | Exception,
        status: int = 200,
        *,
        connect_error: Exception | None = None,
    ) -> None:
        """Hold the body, read error, or request-open error."""
        self.body = body
        self.status = status
        self.connect_error = connect_error

    async def __aenter__(self) -> Self:
        """Open the response, raising connection/timeout errors asynchronously."""
        if self.connect_error is not None:
            raise self.connect_error
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close the response."""

    def raise_for_status(self) -> None:
        """Raise on HTTP 4xx/5xx just like aiohttp.ClientResponse."""
        if self.status >= 400:
            info = RequestInfo(
                URL("http://192.0.2.20/"),
                "GET",
                CIMultiDictProxy(CIMultiDict()),
            )
            raise ClientResponseError(info, (), status=self.status)

    async def read(self) -> bytes:
        """Return the body as bytes."""
        if isinstance(self.body, Exception):
            raise self.body
        return self.body if isinstance(self.body, bytes) else self.body.encode("utf-8")


class FakeSaveConnectSession:
    """Serve SAVE Connect 2 HTTP endpoints against an in-memory register map."""

    def __init__(
        self,
        *,
        menu: dict[str, Any] | Exception | None = None,
        unit_version: dict[str, Any] | Exception | None = None,
        registers: Mapping[int | str, int | bool] | None = None,
        missing: set[int] | None = None,
        default_zero: bool = True,
        max_target: int = MAX_TARGET,
    ) -> None:
        """Configure endpoint documents and register values."""
        self.menu: dict[str, Any] | Exception = {} if menu is None else menu
        self.unit_version: dict[str, Any] | Exception = (
            {} if unit_version is None else unit_version
        )
        self.registers: dict[int, int] = {
            int(key): int(value) for key, value in (registers or {}).items()
        }
        self.missing: set[int] = set(missing or ())
        self.default_zero = default_zero
        self.max_target = max_target
        self.urls: list[str] = []
        self.reads: list[str] = []
        self.writes: list[dict[str, int]] = []

    def get(self, url: Any, timeout: Any) -> FakeResponse:
        """Serve `/menu`, `/unit_version`, `/mread`, and `/mwrite`."""
        # Mirror aiohttp.ClientSession._build_url: plain str gets percent-encoded,
        # while a pre-encoded yarl.URL keeps raw JSON intact.
        parsed = URL(url)
        url_str = str(parsed)
        self.urls.append(url_str)
        target = parsed.raw_path_qs
        if len(target) > self.max_target:
            return FakeResponse("URI is too long", 414)
        path, _, query = url_str.partition("?")
        endpoint = path.rsplit("/", 1)[-1]
        if endpoint == "menu":
            if isinstance(self.menu, Exception):
                return FakeResponse("", connect_error=self.menu)
            return FakeResponse(json.dumps(self.menu))
        if endpoint == "unit_version":
            if isinstance(self.unit_version, Exception):
                return FakeResponse("", connect_error=self.unit_version)
            return FakeResponse(json.dumps(self.unit_version))
        if endpoint == "mread":
            self.reads.append(query)
            keys = json.loads(query)
            return FakeResponse(
                json.dumps(
                    {
                        key: self.registers.get(int(key), 0)
                        for key in keys
                        if int(key) not in self.missing
                        and (self.default_zero or int(key) in self.registers)
                    }
                )
            )
        if endpoint == "mwrite":
            writes: dict[str, int] = json.loads(query)
            self.writes.append(writes)
            for key, value in writes.items():
                self.registers[int(key)] = int(value) & 0xFFFF
            return FakeResponse("OK")
        raise AssertionError(f"Unexpected SAVE Connect endpoint: {endpoint!r}")
