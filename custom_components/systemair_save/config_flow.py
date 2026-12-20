"""Config flow for Systemair SAVE ventilation units."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, override

from modbus_connection import (
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusError,
)
from modbus_connection.model import RegisterField
import probatio

from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OperationNotAllowed,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    SerialPortSelector,
    TextSelector,
)

from .catalog import Space, async_load_catalog
from .connection import PROBE_ADDRESS, SystemairUnit, http_unit, modbus_params
from .const import (
    CONF_ALLOW_WRITES,
    CONF_BAUDRATE,
    CONF_EXCHANGER,
    CONF_EXTRA_CONTROLLER,
    CONF_FEATURES,
    CONF_INSTALLER,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DEFAULT_FEATURES,
    DOMAIN,
    EXCHANGERS,
    EXTRA_CONTROLLERS,
    FEATURES,
    PARITIES,
    TRANSPORT_HTTP,
    TRANSPORT_SERIAL,
    TRANSPORT_TCP,
    TRANSPORTS,
)
from .coordinator import async_read_fields
from .http import SaveConnectUnit, format_http_host, normalize_modbus_host
from .identity import MODEL, async_read_model, optional_str

DEFAULT_TITLE = "Systemair SAVE"
# VTR 500, VSR 300: the third letter names the heat exchanger, R rotary, C counterflow.
_EXCHANGER_IN_MODEL = re.compile(r"\bV\w([RC])\b")
# Undocumented setup registers used to preselect hardware on modern firmware.
HEAT_EXCHANGER_TYPE = "heat_exchanger_type"
HEATER_TYPE = "heater_type"
COOLER_TYPE = "cooler_type"
EXTRA_CONTROLLER_MODE = "extra_controller_mode"
_SETUP_KEYS = (
    HEAT_EXCHANGER_TYPE,
    HEATER_TYPE,
    COOLER_TYPE,
    EXTRA_CONTROLLER_MODE,
)
_EXCHANGER_BY_CODE = dict(enumerate(EXCHANGERS))
_EXTRA_BY_CODE = dict(enumerate(EXTRA_CONTROLLERS))
_HEATER_FEATURES = {
    1: ("heater",),
    2: ("heater", "water_heater"),
    3: ("heater", "change_over"),
}
_COOLER_FEATURES = {1: ("cooler",), 2: ("cooler", "change_over")}


@dataclass(frozen=True, slots=True)
class _ProbeResult:
    """Unit identity and hardware preselection read while probing a connection."""

    title: str = DEFAULT_TITLE
    mac: str = ""
    exchanger: str | None = None
    extra_controller: str = EXTRA_CONTROLLERS[0]
    features: tuple[str, ...] = DEFAULT_FEATURES


def _describe_model(version: Mapping[str, Any]) -> tuple[str, str | None]:
    """Return the entry title and heat exchanger implied by the unit's model name."""
    model = optional_str(version.get(MODEL)) or DEFAULT_TITLE
    if match := _EXCHANGER_IN_MODEL.search(model.upper()):
        return model, EXCHANGERS[match[1] == "C"]
    return model, None


def _integer(minimum: int, maximum: int) -> probatio.All[int]:
    return probatio.All(
        NumberSelector(
            NumberSelectorConfig(min=minimum, max=maximum, mode=NumberSelectorMode.BOX)
        ),
        probatio.Coerce(int),
    )


def _select(
    options: list[str],
    key: str,
    *,
    mode: SelectSelectorMode = SelectSelectorMode.DROPDOWN,
    multiple: bool = False,
) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=options, translation_key=key, mode=mode, multiple=multiple
        )
    )


_UNIT_ID = {probatio.Required(CONF_UNIT_ID, default=1): _integer(1, 247)}
CONNECTION_SCHEMAS = {
    TRANSPORT_HTTP: probatio.Schema({probatio.Required(CONF_HOST): TextSelector()}),
    TRANSPORT_TCP: probatio.Schema(
        {
            probatio.Required(CONF_HOST): TextSelector(),
            probatio.Required(CONF_PORT, default=502): _integer(1, 65535),
            **_UNIT_ID,
        }
    ),
    TRANSPORT_SERIAL: probatio.Schema(
        {
            probatio.Required(CONF_DEVICE): SerialPortSelector(),
            probatio.Required(CONF_BAUDRATE, default=115200): _integer(1200, 115200),
            probatio.Required(CONF_PARITY, default="none"): _select(
                list(PARITIES), CONF_PARITY
            ),
            **_UNIT_ID,
        }
    ),
}
UNIT_SCHEMA = {
    probatio.Required(CONF_EXCHANGER): _select(
        list(EXCHANGERS), CONF_EXCHANGER, mode=SelectSelectorMode.LIST
    ),
    probatio.Required(CONF_EXTRA_CONTROLLER, default=EXTRA_CONTROLLERS[0]): _select(
        list(EXTRA_CONTROLLERS), CONF_EXTRA_CONTROLLER, mode=SelectSelectorMode.LIST
    ),
    probatio.Required(CONF_FEATURES, default=[]): _select(
        list(FEATURES), CONF_FEATURES, mode=SelectSelectorMode.LIST, multiple=True
    ),
}
# Fields that identify a Modbus unit; its serial number may be missing or unset.
MODBUS_IDENTITY = {
    TRANSPORT_TCP: (CONF_HOST, CONF_PORT, CONF_UNIT_ID),
    TRANSPORT_SERIAL: (CONF_DEVICE, CONF_UNIT_ID),
}
CONNECTION_KEYS = {
    TRANSPORT_HTTP: (CONF_HOST,),
    TRANSPORT_TCP: (CONF_HOST, CONF_PORT, CONF_UNIT_ID),
    TRANSPORT_SERIAL: (CONF_DEVICE, CONF_BAUDRATE, CONF_PARITY, CONF_UNIT_ID),
}
OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_INSTALLER, default=False): BooleanSelector(),
        probatio.Required(CONF_ALLOW_WRITES, default=False): BooleanSelector(),
    }
)


def _clean_input(transport: str, user_input: dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize host input before matching, probing and storing."""
    if CONF_HOST not in user_input:
        return user_input
    normalize = (
        format_http_host if transport == TRANSPORT_HTTP else normalize_modbus_host
    )
    return {**user_input, CONF_HOST: normalize(user_input[CONF_HOST])}


async def _async_read_optional(
    unit: SystemairUnit, fields: Mapping[str, tuple[RegisterField[Any], Space]]
) -> dict[str, Any]:
    """Read optional detection fields, falling back per unique register span on misses."""
    try:
        return await async_read_fields(unit, fields)
    except IllegalDataAddressError, IllegalFunctionError:
        values: dict[str, Any] = {}
        cache: dict[tuple[int, int, Space], list[int] | None] = {}
        for key, (field, space) in fields.items():
            slot = (field.address, field.count, space)
            if slot not in cache:
                try:
                    if space == "input" or isinstance(unit, SaveConnectUnit):
                        words = await unit.read_input_registers(
                            field.address, field.count
                        )
                    else:
                        words = await unit.read_holding_registers(
                            field.address, field.count
                        )
                except IllegalDataAddressError, IllegalFunctionError:
                    cache[slot] = None
                except ModbusError:
                    return values
                else:
                    cache[slot] = words
            if (raw := cache[slot]) is not None:
                values[key] = field.decode(raw)
        return values
    except ModbusError:
        return {}


class SystemairOptionsFlow(OptionsFlowWithReload):
    """Show installer settings and allow writes."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save device options, reloading only when installer visibility changes."""
        if user_input is not None:
            self.automatic_reload = user_input[
                CONF_INSTALLER
            ] != self.config_entry.options.get(CONF_INSTALLER, False)
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )


class SystemairConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a ventilation unit over Modbus or SAVE Connect 2."""

    VERSION = 1

    def __init__(self) -> None:
        """Start without a connection."""
        self._data: dict[str, Any] = {}
        self._probe = _ProbeResult()

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Show installer settings and allow writes."""
        return SystemairOptionsFlow()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how Home Assistant reaches the unit."""
        return self.async_show_menu(step_id="user", menu_options=list(TRANSPORTS))

    async def async_step_http(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect through the SAVE Connect 2 web interface."""
        return await self._async_step_connection(TRANSPORT_HTTP, user_input)

    async def async_step_modbus_tcp(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect through SAVE Connect 1 or a Modbus TCP gateway."""
        return await self._async_step_connection(TRANSPORT_TCP, user_input)

    async def async_step_modbus_serial(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect through an RS-485 adapter."""
        return await self._async_step_connection(TRANSPORT_SERIAL, user_input)

    def _abort_if_modbus_configured(self, data: Mapping[str, Any]) -> None:
        """Abort when another entry already uses this Modbus unit."""
        transport = data[CONF_TRANSPORT]
        if transport != TRANSPORT_HTTP:
            self._async_abort_entries_match(
                {key: data[key] for key in MODBUS_IDENTITY[transport]}
            )

    async def _async_step_connection(
        self, transport: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = {
                    CONF_TRANSPORT: transport,
                    **_clean_input(transport, user_input),
                }
            except ValueError:
                errors["base"] = "cannot_connect"
            else:
                self._abort_if_modbus_configured(data)
                error, probe = await self._async_probe(data, detect=True)
                if probe is not None:
                    self._data = data
                    self._probe = probe
                    return await self.async_step_unit()
                assert error is not None
                errors["base"] = error
        return self.async_show_form(
            step_id=transport,
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMAS[transport], user_input
            ),
            errors=errors,
        )

    async def async_step_unit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Describe the heat exchanger and the installed options."""
        if user_input is not None:
            self._abort_if_modbus_configured(self._data)
            return self.async_create_entry(
                title=self._probe.title, data=self._data | user_input
            )
        return self.async_show_form(
            step_id="unit",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(UNIT_SCHEMA),
                {
                    CONF_EXCHANGER: self._probe.exchanger,
                    CONF_EXTRA_CONTROLLER: self._probe.extra_controller,
                    CONF_FEATURES: list(self._probe.features),
                },
            ),
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection, the heat exchanger or the installed options."""
        entry = self._get_reconfigure_entry()
        transport = entry.data[CONF_TRANSPORT]
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                data = entry.data | _clean_input(transport, user_input)
            except ValueError:
                errors["base"] = "cannot_connect"
            else:
                if all(
                    data[key] == entry.data[key] for key in CONNECTION_KEYS[transport]
                ):
                    return self.async_update_reload_and_abort(
                        entry,
                        data=data,
                        reload_even_if_entry_is_unchanged=False,
                    )
                if transport == TRANSPORT_HTTP:
                    error, probe = await self._async_probe(data, detect=False)
                    if probe is not None:
                        if (
                            self.hass.config_entries.async_get_entry(entry.entry_id)
                            is not entry
                        ):
                            return self.async_abort(reason="entry_removed")
                        await self.async_set_unique_id(probe.mac)
                        self._abort_if_unique_id_mismatch()
                        return self.async_update_reload_and_abort(entry, data=data)
                else:
                    error = await self._async_reconfigure_modbus(entry, data)
                    if not error:
                        return self.async_update_reload_and_abort(entry, data=data)
                assert error is not None
                errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                CONNECTION_SCHEMAS[transport].extend(UNIT_SCHEMA),
                user_input or entry.data,
            ),
            errors=errors,
        )

    async def _async_reconfigure_modbus(
        self, entry: ConfigEntry, data: dict[str, Any]
    ) -> str | None:
        """Probe new Modbus settings, releasing the port if serial link settings changed."""
        self._abort_if_modbus_configured(data)
        unload: asyncio.Task[bool] | None = None
        was_retry = False
        if entry.data[CONF_TRANSPORT] == TRANSPORT_SERIAL and modbus_params(
            data
        ) != modbus_params(entry.data):
            if entry.state in (
                ConfigEntryState.SETUP_IN_PROGRESS,
                ConfigEntryState.UNLOAD_IN_PROGRESS,
            ):
                async with entry.setup_lock:
                    pass
            was_retry = entry.state is ConfigEntryState.SETUP_RETRY
            if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
                unload = self.hass.async_create_task(
                    self.hass.config_entries.async_unload(entry.entry_id)
                )
        restore = unload is not None
        try:
            try:
                if unload is not None:
                    try:
                        unloaded = await asyncio.shield(unload)
                    except OperationNotAllowed as err:
                        restore = False
                        raise AbortFlow("unload_failed") from err
                    if not unloaded:
                        restore = False
                        raise AbortFlow("unload_failed")
                error, _ = await self._async_probe(data, detect=False)
            except asyncio.CancelledError:
                if unload is not None:
                    self._async_schedule_restore(entry, unload, schedule=was_retry)
                restore = False
                raise
            if not error:
                self._abort_if_modbus_configured(data)
                self.hass.config_entries.flow.async_get(self.flow_id)
                if (
                    self.hass.config_entries.async_get_entry(entry.entry_id)
                    is not entry
                ):
                    restore = False
                    raise AbortFlow("entry_removed")
                restore = False
            return error
        finally:
            if restore and unload is not None:
                await asyncio.shield(
                    self._async_schedule_restore(entry, unload, schedule=was_retry)
                )

    @callback
    def _async_schedule_restore(
        self, entry: ConfigEntry, unload: asyncio.Task[bool], *, schedule: bool
    ) -> asyncio.Task[None]:
        """Start restoring an entry unloaded for a serial probe."""
        return self.hass.async_create_task(
            self._async_restore(entry, unload, schedule=schedule)
        )

    async def _async_restore(
        self, entry: ConfigEntry, unload: asyncio.Task[bool], *, schedule: bool
    ) -> None:
        """Reload an entry that was unloaded to probe new serial settings."""
        try:
            unloaded = await unload
        except OperationNotAllowed:
            return
        if (
            not unloaded
            or self.hass.is_stopping
            or self.hass.config_entries.async_get_entry(entry.entry_id) is not entry
        ):
            return
        if schedule:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        else:
            await self.hass.config_entries.async_reload(entry.entry_id)

    async def _async_probe(
        self, data: Mapping[str, Any], *, detect: bool
    ) -> tuple[str | None, _ProbeResult | None]:
        """Check the unit answers; return a form error or the probe result."""
        if data[CONF_TRANSPORT] == TRANSPORT_HTTP:
            return await self._async_probe_http(data, detect=detect)
        return await self._async_probe_modbus(data, detect=detect)

    async def _async_probe_modbus(
        self, data: Mapping[str, Any], *, detect: bool
    ) -> tuple[str | None, _ProbeResult | None]:
        """Probe a Modbus TCP or RTU unit and optionally detect its options."""
        try:
            async with async_get_temporary_unit(
                self.hass, modbus_params(data), data[CONF_UNIT_ID]
            ) as unit:
                await unit.read_input_registers(PROBE_ADDRESS, 1)
                if not detect:
                    return None, _ProbeResult()
                title, exchanger = _describe_model(await async_read_model(unit))
                exchanger, extra, features = await self._async_detect(
                    unit, exchanger=exchanger
                )
        except ModbusError, OSError, ValueError:
            return "cannot_connect", None
        except HomeAssistantError:
            return "device_in_use", None
        return None, _ProbeResult(
            title=title,
            exchanger=exchanger,
            extra_controller=extra,
            features=features,
        )

    async def _async_probe_http(
        self, data: Mapping[str, Any], *, detect: bool
    ) -> tuple[str | None, _ProbeResult | None]:
        """Identify a SAVE Connect 2 module by its MAC address and model."""
        unit = http_unit(self.hass, data)
        try:
            menu = await unit.async_get_json("menu")
        except ModbusError:
            return "cannot_connect", None
        mac = menu.get("mac")
        if not isinstance(mac, str) or not (stripped := mac.strip()):
            return "cannot_connect", None
        formatted_mac = format_mac(stripped)
        if not detect:
            return None, _ProbeResult(mac=formatted_mac)
        await self.async_set_unique_id(formatted_mac)
        self._abort_if_unique_id_configured(updates={CONF_HOST: data[CONF_HOST]})
        try:
            title, exchanger = _describe_model(
                await unit.async_get_json("unit_version")
            )
            exchanger, extra, features = await self._async_detect(
                unit, exchanger=exchanger
            )
        except ModbusError:
            await self.async_set_unique_id(None)
            return "cannot_connect", None
        return None, _ProbeResult(
            title=title,
            mac=formatted_mac,
            exchanger=exchanger,
            extra_controller=extra,
            features=features,
        )

    async def _async_detect(
        self, unit: SystemairUnit, *, exchanger: str | None
    ) -> tuple[str | None, str, tuple[str, ...]]:
        """Preselect the options whose sensors or settings the unit reports."""
        catalog = await async_load_catalog(self.hass)
        setup_keys = (
            name
            for name in _SETUP_KEYS
            if name != HEAT_EXCHANGER_TYPE or exchanger is None
        )
        setup_fields = {
            key: spec
            for name in setup_keys
            for key, spec in catalog.entities[name].fields().items()
        }
        setup: dict[str, Any] | None = None
        if isinstance(unit, SaveConnectUnit):
            doc_fields = {
                key: spec
                for feature, detection in catalog.detect.items()
                for key, spec in detection.fields(feature).items()
            }
            try:
                setup = values = await async_read_fields(
                    unit, {**setup_fields, **doc_fields}
                )
            except IllegalDataAddressError, IllegalFunctionError:
                pass
            except ModbusError:
                return exchanger, EXTRA_CONTROLLERS[0], DEFAULT_FEATURES
        if setup is None:
            setup = await _async_read_optional(unit, setup_fields)
            skip = {"heater", "water_heater"} if HEATER_TYPE in setup else ()
            values = await _async_read_optional(
                unit,
                {
                    key: spec
                    for feature, detection in catalog.detect.items()
                    if feature not in skip
                    for key, spec in detection.fields(feature).items()
                },
            )
        else:
            skip = {"heater", "water_heater"} if HEATER_TYPE in setup else ()
        if not values and not setup:
            return exchanger, EXTRA_CONTROLLERS[0], DEFAULT_FEATURES
        found = {
            feature
            for feature, detection in catalog.detect.items()
            if feature not in skip and detection.found(feature, values)
        }
        if exchanger is None and HEAT_EXCHANGER_TYPE in setup:
            exchanger = _EXCHANGER_BY_CODE.get(setup[HEAT_EXCHANGER_TYPE])
        extra = (
            _EXTRA_BY_CODE.get(setup[EXTRA_CONTROLLER_MODE], EXTRA_CONTROLLERS[0])
            if EXTRA_CONTROLLER_MODE in setup
            else EXTRA_CONTROLLERS[0]
        )
        if HEATER_TYPE in setup:
            found.update(_HEATER_FEATURES.get(setup[HEATER_TYPE], ()))
        if COOLER_TYPE in setup:
            found.update(_COOLER_FEATURES.get(setup[COOLER_TYPE], ()))
        return (
            exchanger,
            extra,
            tuple(feature for feature in FEATURES if feature in found),
        )
