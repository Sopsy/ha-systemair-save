"""Manual fan speed of the ventilation unit."""

from typing import Any, override

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.percentage import (
    ordered_list_item_to_percentage,
    percentage_to_ordered_list_item,
)

from .coordinator import FAN_KEYS, SystemairConfigEntry, SystemairCoordinator
from .entity import FAN_LEVELS, FAN_OFF, MANUAL_LEVELS, SystemairControlEntity

PARALLEL_UPDATES = 1

_FAN_SPEEDS = list(MANUAL_LEVELS)


class SystemairFan(SystemairControlEntity, FanEntity):
    """Run the fans at a manual speed."""

    _attr_translation_key = "ventilation"
    _attr_speed_count = len(FAN_LEVELS)

    def __init__(self, coordinator: SystemairCoordinator) -> None:
        """Listen to the user mode and the manual speed."""
        super().__init__(coordinator, "fan", FAN_KEYS)

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the manual speed was read."""
        return super().available and self.reading("manual_fan_level") is not None

    @property
    @override
    def supported_features(self) -> FanEntityFeature:
        """Offer turning off only while the unit allows a manual stop."""
        features = FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON
        if self.reading("manual_fan_stop_allowed"):
            features |= FanEntityFeature.TURN_OFF
        return features

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the fans run."""
        return bool(self.reading("fans_running"))

    @property
    @override
    def percentage(self) -> int | None:
        """Return the manual speed while in manual mode."""
        if not self.manual:
            return None
        level = self.reading("manual_fan_level")
        if level not in FAN_LEVELS:
            return 0
        return ordered_list_item_to_percentage(_FAN_SPEEDS, FAN_LEVELS[level])

    @override
    async def async_set_percentage(self, percentage: int) -> None:
        """Run the fans at a manual speed, or stop them at 0."""
        if not percentage:
            await self.async_turn_off()
            return
        speed = percentage_to_ordered_list_item(_FAN_SPEEDS, percentage)
        await self.set_fan_level(MANUAL_LEVELS[speed])

    @override
    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Run the fans, at normal speed unless a speed is given."""
        if percentage is not None:
            await self.async_set_percentage(percentage)
        elif not self.is_on or self.fans_stopped:
            await self.set_fan_level(MANUAL_LEVELS["normal"])

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Stop the fans, if the unit allows a manual stop."""
        await self.set_fan_level(FAN_OFF)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SystemairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the fan entity."""
    async_add_entities([SystemairFan(entry.runtime_data)])
