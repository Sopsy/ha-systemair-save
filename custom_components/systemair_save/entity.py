"""Shared base classes for Systemair SAVE entities."""

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any, override

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .catalog import TIMESTAMP_OFFSET, Platform, Register
from .const import DOMAIN
from .coordinator import (
    ACTIVE_ALARMS,
    SystemairConfigEntry,
    SystemairCoordinator,
    register_keys,
    unique_id,
)

# Manual fan levels by register value; manual mode has no minimum or maximum.
FAN_LEVELS = {2: "low", 3: "normal", 4: "high"}
MANUAL_LEVELS = {name: level for level, name in FAN_LEVELS.items()}
FAN_OFF = 0
AUTO_MODE = 0
MANUAL_MODE = 1
AUTO_REQUEST = 1
MANUAL_REQUEST = 2
# Only auto and manual mode are kept in EEPROM; the other user modes are temporary.
STORED_MODES = {AUTO_REQUEST: AUTO_MODE, MANUAL_REQUEST: MANUAL_MODE}


def unit_time(raw: int | None) -> datetime | None:
    """Return a SAVE timestamp, which counts wall clock time, in the local time zone."""
    if raw is None or raw <= TIMESTAMP_OFFSET:
        return None
    wall_clock = datetime.fromtimestamp(raw - TIMESTAMP_OFFSET, UTC)
    return wall_clock.replace(tzinfo=dt_util.get_default_time_zone())


class SystemairEntity(CoordinatorEntity[SystemairCoordinator]):
    """An entity of the ventilation unit, reading the registers in ``keys``."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SystemairCoordinator, key: str, keys: Iterable[str]
    ) -> None:
        """Listen to the registers the entity reads."""
        super().__init__(coordinator, context=tuple(keys))
        self._attr_unique_id = unique_id(coordinator.config_entry, key)
        self.device_entry = coordinator.device_entry

    def reading(self, key: str) -> Any:
        """Return the latest value of a register, if it was read."""
        return self.coordinator.data.get(key)

    async def write(self, key: str, value: Any, *, volatile: bool = False) -> None:
        """Write a register."""
        await self.coordinator.async_write(key, value, volatile=volatile)


class SystemairControlEntity(SystemairEntity):
    """Shared user mode and manual fan speed controls for climate and fan entities."""

    async def request_user_mode(self, request: int) -> None:
        """Request a user mode, without writes allowed unless it wears EEPROM.

        The unit stores only a switch between auto and manual mode. A temporary
        mode, and the return from one to auto or manual mode, are not stored.
        When writes are off, the current mode is read under the same I/O lock
        as the write, as it may have changed since the last poll.
        """
        volatile = request not in STORED_MODES
        if volatile or self.coordinator.writes_allowed:
            await self.write("user_mode_request", request, volatile=volatile)
            return
        async with self.coordinator.async_write_batch() as batch:
            current = await batch.read(("user_mode",))
            volatile = current.get("user_mode") not in (None, *STORED_MODES.values())
            await batch.write("user_mode_request", request, volatile=volatile)

    @property
    def manual(self) -> bool:
        """Return whether the unit is in manual mode."""
        return bool(self.reading("user_mode") == MANUAL_MODE)

    @property
    def fans_stopped(self) -> bool:
        """Return whether the fans were stopped manually."""
        return self.manual and self.reading("manual_fan_level") == FAN_OFF

    def fan_level_writes(self, level: int) -> list[tuple[str, Any]]:
        """Validate and return the writes to run the fans at ``level`` (or stop at 0)."""
        if level == FAN_OFF and not self.reading("manual_fan_stop_allowed"):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="fan_stop_not_allowed"
            )
        writes: list[tuple[str, Any]] = [("manual_fan_level", level)]
        if not self.manual:
            writes.append(("user_mode_request", MANUAL_REQUEST))
        return writes

    async def set_fan_level(self, level: int) -> None:
        """Switch to manual mode at a fan level, or stop the fans at 0."""
        await self.coordinator.async_write_many(self.fan_level_writes(level))


class RegisterEntity(SystemairEntity):
    """An entity presenting one catalog entry."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Apply the catalog's presentation."""
        super().__init__(coordinator, item.key, register_keys(item))
        self.item = item
        self._attr_translation_key = item.translation_key
        self._attr_translation_placeholders = item.placeholders
        if item.category:
            self._attr_entity_category = EntityCategory(item.category)
        self._attr_entity_registry_enabled_default = item.enabled

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the register was read."""
        return super().available and self.reading(self.item.key) is not None

    @property
    def raw(self) -> Any:
        """Return the entry's own register value."""
        return self.reading(self.item.key)

    def active_alarms(self, alarm_type: str | None = None) -> list[str]:
        """Return the raised alarms, optionally of one type, most serious first."""
        active: list[str] = self.reading(ACTIVE_ALARMS) or []
        if alarm_type is None:
            return active
        alarms = self.coordinator.catalog.alarms
        return [key for key in active if alarms[key].type == alarm_type]


def register_platform(
    platform: Platform, entity_type: Callable[[SystemairCoordinator, Register], Any]
) -> Callable[
    [HomeAssistant, SystemairConfigEntry, AddConfigEntryEntitiesCallback], Any
]:
    """Build the setup of a platform that presents catalog entries."""

    async def async_setup_entry(
        hass: HomeAssistant,
        entry: SystemairConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        coordinator = entry.runtime_data
        async_add_entities(
            entity_type(coordinator, item)
            for item in coordinator.visible_for_platform(platform)
        )

    return async_setup_entry
