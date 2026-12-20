"""Poll the registers that enabled entities present."""

import asyncio
from collections.abc import (
    AsyncIterator,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
import logging
from time import monotonic
from typing import Any, override

from modbus_connection import (
    GatewayPathUnavailableError,
    GatewayTargetError,
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusConnectionError,
    ModbusError,
    ModbusTimeoutError,
    ModbusUnit,
    ReadBlock,
)
from modbus_connection.model import ManualComponent, RegisterField

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .catalog import (
    EXHAUST_AIR,
    EXTRACT_AIR,
    OUTDOOR_AIR,
    SUPPLY_AIR,
    Catalog,
    Platform,
    Register,
    Space,
)
from .connection import SystemairUnit
from .const import CONF_ALLOW_WRITES, CONF_INSTALLER, DOMAIN, SCAN_INTERVAL
from .http import ReadBatch, SaveConnectUnit
from .identity import FilterKit, async_read_setup_info, describe

_LOGGER = logging.getLogger(__name__)

# Always read, so every poll checks the link.
PROBE = "user_mode"
ALARM_COUNT = "alarms"
# Ask for this key to also read which alarms are active while there are any.
ACTIVE_ALARMS = "active_alarms"
# Captured when a poll reads clock registers, so clock_offset stays stable between polls.
POLL_TIME = "poll_time"
# Alarm statuses that count as raised: active and acknowledged.
RAISED = {1, 3}
# Read only adjacent registers on fallback and one-shot reads.
MAX_GAP = 1
# Bridge moderate gaps on live Modbus polls (16 -> 12 requests on default config),
# falling back permanently to MAX_GAP on IllegalDataAddressError.
LIVE_MAX_GAP = 50
# Alarm history slots have 1-register gaps (+2 and +9); bridging cuts 40 reads to 2.
SLOW_MAX_GAP = 2
# Modbus reads at most 125 registers per request, over TCP and RTU alike.
# SAVE Connect 2 instead reads any registers, as many as its URL length allows.
MAX_SPAN = 125
# Poll this many seconds after a write, as writes change what sensors show.
# Further writes in the meantime share the poll.
REFRESH_DELAY = 1
# Slow-changing registers (alarm history, filter countdown) refresh on startup,
# on alarm or filter changes, and at this cadence.
SLOW_POLL_INTERVAL = 300.0
# Writing these resets the unit's filter countdown, so refresh slow registers next.
_FILTER_WRITE_KEYS = frozenset({"filter_period", "filter_replaced_confirm"})
_MISSING = object()
_UNREACHABLE_ERRORS = (
    ModbusConnectionError,
    ModbusTimeoutError,
    GatewayTargetError,
    GatewayPathUnavailableError,
)

# The temperature each temperature control mode regulates.
CONTROLLED_TEMPERATURES = {
    0: "supply_air_temperature",
    1: "room_air_temperature",
    2: "extract_air_temperature",
}
CLIMATE_KEYS = (
    "temperature_setpoint",
    "user_mode",
    "temperature_control_mode",
    *CONTROLLED_TEMPERATURES.values(),
    "manual_fan_level",
    "manual_fan_stop_allowed",
    "fans_running",
    "heating_active",
    "cooling_active",
)
FAN_KEYS = (
    "user_mode",
    "manual_fan_level",
    "fans_running",
    "manual_fan_stop_allowed",
)
# Entities that combine several registers, always created.
COMPOSITE_ENTITIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("climate", "climate", CLIMATE_KEYS),
    ("fan", "fan", FAN_KEYS),
)

type SystemairConfigEntry = ConfigEntry[SystemairCoordinator]
type _PollComponent = _BridgedModbusComponent | _HttpComponent


def unique_id(entry: ConfigEntry, key: str) -> str:
    """Return the unique ID of an entity of the entry."""
    return f"{entry.unique_id or entry.entry_id}_{key}"


def register_keys(item: Register) -> tuple[str, ...]:
    """Return the coordinator keys read by an entity presenting ``item``."""
    # Buttons are commands or read live on press; none need periodic polling.
    if item.platform == "button":
        return ()
    keys = [*item.field_keys()]
    if item.kind in ("alarms", "alarm_type"):
        keys += [ALARM_COUNT, ACTIVE_ALARMS]
    elif item.kind == "clock":
        keys.append(POLL_TIME)
    elif item.kind == "supply_efficiency":
        keys += [SUPPLY_AIR, OUTDOOR_AIR, EXTRACT_AIR, *item.idle]
    elif item.kind == "exhaust_efficiency":
        keys += [EXHAUST_AIR, OUTDOOR_AIR, EXTRACT_AIR, *item.idle]
    if item.unit_key:
        keys.append(item.unit_key)
    return tuple(keys)


def _addresses(fields: Iterable[RegisterField[Any]]) -> Iterator[int]:
    """Return the registers that decoding the fields takes."""
    for field in fields:
        yield from range(field.address, field.address + field.count)


class _BridgedModbusComponent:
    """ManualComponent that bridges small gaps and falls back permanently on 0x02."""

    __slots__ = ("_component", "_fields", "_gap", "_unit")

    def __init__(self, unit: ModbusUnit, *, max_gap: int) -> None:
        self._unit = unit
        self._gap = max_gap
        self._fields: dict[str, tuple[RegisterField[Any], Space]] = {}
        self._component = ManualComponent(unit, max_gap=max_gap, max_span=MAX_SPAN)

    def add(
        self, key: str, field: RegisterField[Any], *, space: Space = "holding"
    ) -> None:
        self._fields[key] = (field, space)
        self._component.add(key, field, space=space)

    def remove(self, key: str) -> None:
        self._fields.pop(key, None)
        self._component.remove(key)

    def _has_gap(self, block: ReadBlock) -> bool:
        end = block.address + block.count
        covered = {
            address
            for field, space in self._fields.values()
            if space == block.space
            for address in range(field.address, field.address + field.count)
            if block.address <= address < end
        }
        return len(covered) < block.count

    async def async_update(self, *, notify: bool = False) -> dict[str, Any]:
        try:
            return await self._component.async_update(notify=notify)
        except IllegalDataAddressError as err:
            if self._gap <= MAX_GAP or (
                err.block is not None and not self._has_gap(err.block)
            ):
                raise
            rebuilt = ManualComponent(self._unit, max_gap=MAX_GAP, max_span=MAX_SPAN)
            for key, (field, space) in self._fields.items():
                rebuilt.add(key, field, space=space)
            result = await rebuilt.async_update(notify=notify)
            _LOGGER.debug(
                "Disabling Modbus gap bridging (max_gap=%s -> %s) after IllegalDataAddressError",
                self._gap,
                MAX_GAP,
            )
            self._gap = MAX_GAP
            self._component = rebuilt
            return result


class _HttpComponent:
    """Batch arbitrary register fields over SAVE Connect 2's `/mread` endpoint."""

    __slots__ = (
        "_addresses",
        "_batches",
        "_batches_limit",
        "_compiled",
        "_fields",
        "_unit",
        "version",
    )

    def __init__(self, unit: SaveConnectUnit) -> None:
        self._unit = unit
        self._fields: dict[str, RegisterField[Any]] = {}
        self._compiled: tuple[tuple[str, RegisterField[Any], int, int], ...] | None = (
            None
        )
        self._addresses: tuple[int, ...] | None = None
        self._batches: tuple[ReadBatch, ...] | None = None
        self._batches_limit = 0
        self.version = 0

    def add(
        self, key: str, field: RegisterField[Any], *, space: Space = "holding"
    ) -> None:
        self._fields[key] = field
        self._compiled = None
        self._addresses = None
        self._batches = None
        self.version += 1

    def remove(self, key: str) -> None:
        self._fields.pop(key, None)
        self._compiled = None
        self._addresses = None
        self._batches = None
        self.version += 1

    def addresses(self) -> tuple[int, ...]:
        if self._addresses is None:
            self._addresses = tuple(sorted(set(_addresses(self._fields.values()))))
        return self._addresses

    def decode(self, raw: Mapping[int, int]) -> dict[str, Any]:
        compiled = self._compiled
        if compiled is None:
            compiled = tuple(
                (key, field, field.address, field.count)
                for key, field in self._fields.items()
            )
            self._compiled = compiled
        return {
            key: field.decode(
                [raw[address]]
                if count == 1
                else [raw[address], raw[address + 1]]
                if count == 2
                else [raw[a] for a in range(address, address + count)]
            )
            for key, field, address, count in compiled
        }

    async def async_update(self, *, notify: bool = False) -> dict[str, Any]:
        addrs = self.addresses()
        limit = self._unit.max_target
        if self._batches is None or self._batches_limit != limit:
            self._batches = self._unit.plan_read_batches(addrs)
            self._batches_limit = limit
        return self.decode(await self._unit.async_read_batches(addrs, self._batches))


def _make_component(unit: SystemairUnit, *, max_gap: int) -> _PollComponent:
    if isinstance(unit, SaveConnectUnit):
        return _HttpComponent(unit)
    return _BridgedModbusComponent(unit, max_gap=max_gap)


async def async_read_fields(
    unit: SystemairUnit, fields: Mapping[str, tuple[RegisterField[Any], Space]]
) -> dict[str, Any]:
    """Read fields once, packing them over SAVE Connect 2."""
    component: ManualComponent | _HttpComponent = (
        _HttpComponent(unit)
        if isinstance(unit, SaveConnectUnit)
        else ManualComponent(unit, max_gap=MAX_GAP, max_span=MAX_SPAN)
    )
    for key, (field, space) in fields.items():
        component.add(key, field, space=space)
    return await component.async_update(notify=False)


def _update_failed(err: ModbusError) -> UpdateFailed:
    exc_type = (
        UpdateFailedUnreachable
        if isinstance(err, _UNREACHABLE_ERRORS)
        else UpdateFailed
    )
    return exc_type(
        translation_domain=DOMAIN,
        translation_key="update_failed",
        translation_placeholders={"error": str(err)},
    )


class WriteBatch:
    """Read and write registers under one coordinator I/O lock."""

    __slots__ = ("_coordinator", "updates", "wrote")

    def __init__(self, coordinator: SystemairCoordinator) -> None:
        """Bind the batch to ``coordinator``."""
        self._coordinator = coordinator
        self.updates: dict[str, Any] = {}
        self.wrote = False

    async def read(self, keys: Iterable[str]) -> dict[str, Any]:
        """Read registers while holding the coordinator's I/O lock."""
        coord = self._coordinator
        try:
            return await async_read_fields(
                coord.unit, {key: coord.field(key) for key in keys}
            )
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    async def write(self, key: str, value: Any, *, volatile: bool = False) -> None:
        """Write one holding register."""
        coord = self._coordinator
        coord.check_writable(key, volatile=volatile)
        field = coord.field(key)[0]
        words = field.encode(value)
        try:
            await coord.unit.write_register(field.address, words[0])
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.wrote = True
        coord.record_write(key, field, words, self.updates)

    async def write_registers(
        self,
        start_key: str,
        values: Sequence[int],
        *,
        keys: Sequence[str] = (),
    ) -> None:
        """Write contiguous holding registers in one FC16 Modbus request."""
        coord = self._coordinator
        assert not isinstance(coord.unit, SaveConnectUnit)
        coord.check_writable(start_key, volatile=False)
        field = coord.field(start_key)[0]
        words = [int(value) & 0xFFFF for value in values]
        try:
            await coord.unit.write_registers(field.address, words)
        except ModbusError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.wrote = True
        if keys:
            for key, word in zip(keys, words, strict=True):
                coord.record_write(key, coord.field(key)[0], [word], self.updates)


class SystemairCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Read the registers entities listen to and write their settings."""

    config_entry: SystemairConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: SystemairConfigEntry,
        unit: SystemairUnit,
        catalog: Catalog,
    ) -> None:
        """Prepare lazy register polling for the ventilation unit."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=SCAN_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_DELAY, immediate=False
            ),
        )
        self.catalog = catalog
        self.unit = unit
        # What the unit reports about itself, as SAVE Connect 2 words it.
        self.unit_version: dict[str, Any] = {}
        # The filter kits the unit offers, by number (populated only when enabled).
        self.filter_kits: dict[int, FilterKit] = {}
        self.has_filter_kits = False
        # Optional unit-selector values read once for unregistered dynamic-unit sensors.
        self.initial_units: dict[str, Any] = {}
        self.device_entry: dr.AnyDeviceEntry | None = None
        self._visible_by_platform: dict[Platform, tuple[Register, ...]] = {}
        self._fields: dict[str, tuple[RegisterField[Any], Space]] = {}
        self._poll = _make_component(unit, max_gap=LIVE_MAX_GAP)
        self._alarms: _PollComponent | None = None
        self._slow: _PollComponent | None = None
        self._http_combined_plans: dict[
            tuple[tuple[str, int], ...],
            tuple[int, tuple[int, ...], tuple[ReadBatch, ...]],
        ] = {}
        self._io_lock = asyncio.Lock()
        self._polled: set[str] = set()
        self._polled_slow: set[str] = set()
        self._slow_data: dict[str, Any] = {}
        self._slow_polled: float | None = None
        self._needs_alarms = False
        self._needs_poll_time = False
        self._has_alarm_logs = False
        self._initial_keys: set[str] | None = None
        self._subscriptions_dirty = False
        self._listener_seq = 0
        self._key_listeners: dict[str, dict[int, CALLBACK_TYPE]] = {}
        self._all_listeners: dict[int, CALLBACK_TYPE] = {}
        self._previous_data: dict[str, Any] | None = None
        self._previous_success = False

    def _owner(self, key: str) -> Register | None:
        """Return the catalog entry owning ``key`` (or ``None`` for synthetic keys)."""
        return self.catalog.entities.get(key.partition(".")[0])

    def field(self, key: str) -> tuple[RegisterField[Any], Space]:
        """Materialize and return the Modbus field specification for ``key``."""
        if key not in self._fields:
            owner = self._owner(key)
            assert owner is not None
            self._fields.update(owner.fields())
        return self._fields[key]

    def _ensure_alarms(self) -> _PollComponent:
        """Create the alarm status component on first active alarm."""
        if self._alarms is None:
            component = _make_component(self.unit, max_gap=MAX_SPAN)
            for key, alarm in self.catalog.alarms.items():
                component.add(key, alarm.field(), space="input")
            self._alarms = component
        return self._alarms

    def _sync_component(
        self,
        component: _PollComponent,
        current: set[str],
        target: set[str],
    ) -> set[str]:
        """Keep ``component`` subscribed to exactly ``target`` keys."""
        if target != current:
            for key in current - target:
                component.remove(key)
            for key in target - current:
                field, space = self.field(key)
                component.add(key, field, space=space)
        return target

    @property
    def writes_allowed(self) -> bool:
        """Return whether changing settings in EEPROM is allowed."""
        return bool(self.config_entry.options.get(CONF_ALLOW_WRITES, False))

    def _build_visible_by_platform(self) -> dict[Platform, tuple[Register, ...]]:
        """Group visible catalog entries by platform once per setup."""
        installer = self.config_entry.options.get(CONF_INSTALLER, False)
        grouped: dict[Platform, list[Register]] = {}
        for item in self.catalog.entities.values():
            if (
                item.platform != "none"
                and (installer or not item.installer)
                and (self.has_filter_kits or item.kind != "filter_kit")
            ):
                grouped.setdefault(item.platform, []).append(item)
        return {platform: tuple(items) for platform, items in grouped.items()}

    def visible_for_platform(self, platform: Platform) -> tuple[Register, ...]:
        """Return visible catalog entries for ``platform``."""
        return self._visible_by_platform.get(platform, ())

    def entity_unique_ids(self) -> set[str]:
        """Return the unique IDs of every entity the entry creates."""
        entry = self.config_entry
        ids = {
            unique_id(entry, item.key)
            for items in self._visible_by_platform.values()
            for item in items
        }
        for _, key, _ in COMPOSITE_ENTITIES:
            ids.add(unique_id(entry, key))
        return ids

    def _compute_initial_keys(self) -> set[str]:
        """Return the keys of entities that will be enabled on platform setup."""
        registry = er.async_get(self.hass)
        entry = self.config_entry
        wanted: set[str] = {PROBE}

        def is_enabled(platform: str, key: str, default: bool) -> bool:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, unique_id(entry, key)
            )
            if entity_id is None:
                return default and not entry.pref_disable_new_entities
            reg_entry = registry.async_get(entity_id)
            return reg_entry is None or not reg_entry.disabled

        for platform, key, keys in COMPOSITE_ENTITIES:
            if is_enabled(platform, key, True):
                wanted.update(keys)
        for platform, items in self._visible_by_platform.items():
            for item in items:
                if is_enabled(platform, item.key, item.enabled):
                    wanted.update(register_keys(item))
        return wanted

    async def _async_read_initial_units(
        self, registry: er.EntityRegistry, scheduled: set[str]
    ) -> None:
        """Optionally read unit selectors for unregistered dynamic-unit sensors."""
        entry = self.config_entry
        keys = {
            item.unit_key
            for item in self._visible_by_platform.get("sensor", ())
            if item.unit_key
            and item.unit_key not in scheduled
            and registry.async_get_entity_id(
                "sensor", DOMAIN, unique_id(entry, item.key)
            )
            is None
        }
        for key in keys:
            try:
                self.initial_units |= await async_read_fields(
                    self.unit, {key: self.field(key)}
                )
            except IllegalDataAddressError, IllegalFunctionError:
                continue
            except ModbusError as err:
                raise _update_failed(err) from err

    @override
    async def _async_setup(self) -> None:
        """Describe the unit, register its device once, and plan the initial poll."""
        registry = er.async_get(self.hass)
        kit_entity = registry.async_get_entity_id(
            "select", DOMAIN, unique_id(self.config_entry, "filter_kit")
        )
        kit_entry = registry.async_get(kit_entity) if kit_entity else None
        read_kit_texts = kit_entry is not None and not kit_entry.disabled
        try:
            setup_info = await async_read_setup_info(
                self.unit, read_kit_texts=read_kit_texts
            )
        except ModbusError as err:
            raise _update_failed(err) from err
        self.unit_version = setup_info.version
        self.filter_kits = setup_info.filter_kits
        self.has_filter_kits = setup_info.has_filter_kits
        self._visible_by_platform = self._build_visible_by_platform()
        self._initial_keys = self._compute_initial_keys()
        await self._async_read_initial_units(registry, self._initial_keys)
        entry = self.config_entry
        http_url = (
            self.unit.configuration_url
            if isinstance(self.unit, SaveConnectUnit)
            else None
        )
        device_info = describe(
            DeviceInfo(
                identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
                manufacturer="Systemair",
                name=entry.title,
                connections=(
                    {(CONNECTION_NETWORK_MAC, entry.unique_id)}
                    if http_url and entry.unique_id
                    else set()
                ),
                configuration_url=http_url,
            ),
            setup_info.version,
        )
        self.device_entry = dr.async_get(self.hass).async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            device_info=device_info,
        )

    @callback
    @override
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Index listeners by subscribed register keys for O(changed) dispatch."""
        unsub = super().async_add_listener(update_callback, context)
        self._listener_seq += 1
        lid = self._listener_seq
        if isinstance(context, tuple):
            if context:
                for key in context:
                    self._key_listeners.setdefault(key, {})[lid] = update_callback
                self._subscriptions_dirty = True
        else:
            self._all_listeners[lid] = update_callback

        @callback
        def _remove() -> None:
            unsub()
            if isinstance(context, tuple):
                if context:
                    for key in context:
                        if bucket := self._key_listeners.get(key):
                            bucket.pop(lid, None)
                            if not bucket:
                                del self._key_listeners[key]
                    self._subscriptions_dirty = True
            else:
                self._all_listeners.pop(lid, None)

        return _remove

    def _sync_subscriptions(self) -> None:
        """Sync polling components when subscribed entity keys changed."""
        if self._initial_keys is not None:
            wanted: Iterable[str] = self._initial_keys
            self._initial_keys = None
        elif self._subscriptions_dirty:
            wanted = (PROBE, *self._key_listeners)
            self._subscriptions_dirty = False
        else:
            return
        live: set[str] = set()
        slow: set[str] = set()
        needs_alarms = False
        needs_poll_time = False
        has_alarm_logs = False
        for key in wanted:
            if key == ACTIVE_ALARMS:
                needs_alarms = True
            elif key == POLL_TIME:
                needs_poll_time = True
            elif (owner := self._owner(key)) is not None:
                if owner.slow:
                    slow.add(key)
                    if owner.kind == "alarm_log":
                        has_alarm_logs = True
                else:
                    live.add(key)
        self._needs_alarms = needs_alarms
        self._needs_poll_time = needs_poll_time
        self._has_alarm_logs = has_alarm_logs
        if live != self._polled or slow != self._polled_slow:
            self._http_combined_plans.clear()
        self._polled = self._sync_component(self._poll, self._polled, live)
        if slow:
            if self._slow is None:
                self._slow = _make_component(self.unit, max_gap=SLOW_MAX_GAP)
            if slow != self._polled_slow:
                if slow - self._polled_slow:
                    self._slow_polled = None
                self._slow_data = {
                    key: value for key, value in self._slow_data.items() if key in slow
                }
            self._polled_slow = self._sync_component(
                self._slow, self._polled_slow, slow
            )
        else:
            self._slow = None
            self._polled_slow = set()
            self._slow_data = {}
            self._slow_polled = None

    @callback
    @override
    def async_update_listeners(self) -> None:
        """Notify only listeners whose subscribed keys changed."""
        prev = self._previous_data
        curr = self.data
        success = self.last_update_success
        prev_success = self._previous_success
        self._previous_data = curr
        self._previous_success = success
        if prev is None or not success or not prev_success:
            super().async_update_listeners()
            return
        if prev == curr:
            return
        changed = [
            key for key, value in curr.items() if prev.get(key, _MISSING) != value
        ]
        if prev.keys() != curr.keys():
            changed.extend(prev.keys() - curr.keys())
        targets: dict[int, CALLBACK_TYPE] = {}
        key_listeners = self._key_listeners
        for key in changed:
            if bucket := key_listeners.get(key):
                targets.update(bucket)
        if self._all_listeners:
            targets.update(self._all_listeners)
        if not targets:
            return
        ordered = (
            targets.values()
            if len(targets) == 1
            else (cb for _, cb in sorted(targets.items()))
        )
        for update_callback in ordered:
            try:
                update_callback()
            except Exception:
                self.logger.exception(
                    "Unexpected error updating listener %s for %s",
                    id(update_callback),
                    self.name,
                )

    async def _async_read_http_components(
        self, targets: Mapping[str, _HttpComponent]
    ) -> dict[str, dict[str, Any]]:
        """Pack multiple HTTP components into one cached `/mread` batch sequence."""
        assert isinstance(self.unit, SaveConnectUnit)
        plan_key = tuple((name, comp.version) for name, comp in targets.items())
        limit = self.unit.max_target
        cached = self._http_combined_plans.get(plan_key)
        if cached is not None and cached[0] == limit:
            addrs, batches = cached[1], cached[2]
        else:
            addrs = tuple(
                sorted({addr for comp in targets.values() for addr in comp.addresses()})
            )
            batches = self.unit.plan_read_batches(addrs)
            self._http_combined_plans[plan_key] = (limit, addrs, batches)
        raw = await self.unit.async_read_batches(addrs, batches)
        return {name: comp.decode(raw) for name, comp in targets.items()}

    async def _async_poll_http(
        self, prev: Mapping[str, Any] | None, now: float, slow_due: bool
    ) -> tuple[dict[str, Any], Mapping[str, Any] | None, bool]:
        """Run one SAVE Connect 2 HTTP poll, packing live, alarms, and slow reads."""
        assert isinstance(self._poll, _HttpComponent)
        targets: dict[str, _HttpComponent] = {"live": self._poll}
        if self._needs_alarms and prev is not None and prev.get(ALARM_COUNT):
            alarms_comp = self._ensure_alarms()
            assert isinstance(alarms_comp, _HttpComponent)
            targets["alarms"] = alarms_comp
        if slow_due:
            assert isinstance(self._slow, _HttpComponent)
            targets["slow"] = self._slow
        results = (
            {"live": await self._poll.async_update(notify=False)}
            if len(targets) == 1
            else await self._async_read_http_components(targets)
        )
        data = results["live"]
        if self._needs_poll_time:
            data[POLL_TIME] = dt_util.now()
        if "slow" in results:
            self._slow_data = results["slow"]
            self._slow_polled = now
        if "alarms" in results:
            statuses: Mapping[str, Any] | None = (
                results["alarms"] if data.get(ALARM_COUNT) else None
            )
        elif self._needs_alarms and data.get(ALARM_COUNT):
            alarms_comp = self._ensure_alarms()
            assert isinstance(alarms_comp, _HttpComponent)
            if (
                self._has_alarm_logs
                and not slow_due
                and prev is not None
                and data.get(ALARM_COUNT) != prev.get(ALARM_COUNT)
            ):
                assert isinstance(self._slow, _HttpComponent)
                follow_up = await self._async_read_http_components(
                    {"alarms": alarms_comp, "slow": self._slow}
                )
                statuses = follow_up["alarms"]
                self._slow_data = follow_up["slow"]
                self._slow_polled = now
                slow_due = True
            else:
                statuses = await alarms_comp.async_update(notify=False)
        else:
            statuses = None
        return data, statuses, slow_due

    def _active_alarms_from(self, statuses: Mapping[str, Any] | None) -> list[str]:
        if statuses is None:
            return []
        alarms = self.catalog.alarms
        # Python's sort is stable, preserving catalog order within each type.
        return sorted(
            (key for key, status in statuses.items() if status in RAISED),
            key=lambda key: alarms[key].type,
        )

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        """Read the polled registers, active alarms, and due slow registers."""
        async with self._io_lock:
            self._sync_subscriptions()
            prev = self._previous_data
            now = monotonic()
            has_slow = self._slow is not None
            slow_due = has_slow and (
                not self._previous_success
                or prev is None
                or self._slow_polled is None
                or now - self._slow_polled >= SLOW_POLL_INTERVAL
            )
            try:
                if isinstance(self._poll, _HttpComponent):
                    data, statuses, slow_due = await self._async_poll_http(
                        prev, now, slow_due
                    )
                else:
                    data = await self._poll.async_update(notify=False)
                    if self._needs_poll_time:
                        data[POLL_TIME] = dt_util.now()
                    statuses = (
                        await self._ensure_alarms().async_update(notify=False)
                        if self._needs_alarms and data.get(ALARM_COUNT)
                        else None
                    )
                if self._needs_alarms:
                    data[ACTIVE_ALARMS] = self._active_alarms_from(statuses)
                if has_slow:
                    alarm_changed = (
                        self._has_alarm_logs
                        and prev is not None
                        and (
                            data.get(ALARM_COUNT) != prev.get(ALARM_COUNT)
                            or data.get(ACTIVE_ALARMS) != prev.get(ACTIVE_ALARMS)
                        )
                    )
                    if (not isinstance(self._poll, _HttpComponent) and slow_due) or (
                        not slow_due and alarm_changed
                    ):
                        assert self._slow is not None
                        self._slow_data = await self._slow.async_update(notify=False)
                        self._slow_polled = now
                    data |= self._slow_data
            except ModbusError as err:
                raise _update_failed(err) from err
            return data

    def check_writable(self, key: str, *, volatile: bool) -> None:
        """Raise ServiceValidationError if writing ``key`` wears EEPROM while off."""
        owner = self._owner(key)
        assert owner is not None
        if not (volatile or owner.volatile or owner.occasional or self.writes_allowed):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="writes_disabled"
            )

    def record_write(
        self,
        key: str,
        field: RegisterField[Any],
        words: list[int],
        updates: dict[str, Any],
    ) -> None:
        """Record optimistic state updates and slow-poll invalidation after a write."""
        if key in _FILTER_WRITE_KEYS:
            self._slow_polled = None
        if key in self._polled:
            updates[key] = field.decode(words)
        elif key == "user_mode_request":
            updates[PROBE] = words[0] - 1

    async def async_write(
        self,
        key: str,
        value: Any,
        *,
        volatile: bool = False,
    ) -> None:
        """Write one setting, unless it lives in EEPROM and writes are off."""
        await self.async_write_many([(key, value)], volatile=volatile)

    async def async_write_many(
        self,
        writes: Sequence[tuple[str, Any]],
        *,
        volatile: bool = False,
    ) -> None:
        """Write settings in order, checking permissions upfront.

        Rare actions, such as confirming a filter change, write anyway, as does
        a ``volatile`` write, one the caller knows the unit keeps out of EEPROM.
        Then poll shortly, for the sensors the setting changes.
        """
        for key, _ in writes:
            self.check_writable(key, volatile=volatile)
        async with self.async_write_batch() as batch:
            for key, value in writes:
                await batch.write(key, value, volatile=volatile)

    @asynccontextmanager
    async def async_write_batch(self) -> AsyncIterator[WriteBatch]:
        """Serialize reads and writes under one I/O lock and refresh after."""
        batch = WriteBatch(self)
        try:
            async with self._io_lock:
                yield batch
                if batch.updates and self.last_update_success:
                    self.data = self.data | batch.updates
                    self.async_update_listeners()
        finally:
            if batch.wrote:
                await self.async_request_refresh()
