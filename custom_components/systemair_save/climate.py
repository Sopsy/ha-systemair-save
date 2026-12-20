"""Temperature and user mode control of the ventilation unit."""

from typing import Any, cast, override

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    PRECISION_HALVES,
    PRECISION_WHOLE,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import (
    CLIMATE_KEYS,
    CONTROLLED_TEMPERATURES,
    SystemairConfigEntry,
    SystemairCoordinator,
)
from .entity import FAN_LEVELS, FAN_OFF, MANUAL_LEVELS, SystemairControlEntity

PARALLEL_UPDATES = 1

# User modes that can be requested, by their request value.
PRESETS = {
    "auto": 1,
    "manual": 2,
    "crowded": 3,
    "refresh": 4,
    "fireplace": 5,
    "away": 6,
    "holiday": 7,
}
# Fan modes: the user mode sets the speed, or a manual level by name.
FAN_AUTO = "auto"


class SystemairClimate(SystemairControlEntity, ClimateEntity):
    """Set the temperature and the user mode."""

    _attr_name = None
    _attr_translation_key = "unit"
    _attr_preset_modes = list(PRESETS)
    _attr_fan_modes = [FAN_AUTO, *MANUAL_LEVELS]
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 12
    _attr_max_temp = 30

    def __init__(self, coordinator: SystemairCoordinator) -> None:
        """Listen to the setpoint, mode, temperatures and activity."""
        super().__init__(coordinator, "climate", CLIMATE_KEYS)
        self._user_modes = coordinator.catalog.entities["user_mode"].options or {}

    @property
    @override
    def target_temperature_step(self) -> float:
        """Step by 0.5 °C in Celsius and 1 °F in Fahrenheit to match display precision."""
        if self.hass.config.units.temperature_unit == UnitOfTemperature.CELSIUS:
            return PRECISION_HALVES
        return PRECISION_WHOLE

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the setpoint was read."""
        return super().available and self.reading("temperature_setpoint") is not None

    @property
    @override
    def supported_features(self) -> ClimateEntityFeature:
        """Offer turning off only while the unit allows a manual stop."""
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.TURN_ON
        )
        if self.reading("manual_fan_stop_allowed"):
            features |= ClimateEntityFeature.TURN_OFF
        return features

    @property
    @override
    def hvac_modes(self) -> list[HVACMode]:
        """Ventilate, or stop the fans while the unit allows a manual stop."""
        if self.reading("manual_fan_stop_allowed") or self.fans_stopped:
            return [HVACMode.FAN_ONLY, HVACMode.OFF]
        return [HVACMode.FAN_ONLY]

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return off while the fans are stopped manually."""
        return HVACMode.OFF if self.fans_stopped else HVACMode.FAN_ONLY

    @property
    @override
    def fan_mode(self) -> str | None:
        """Return the manual level, or auto while a user mode sets the speed."""
        if not self.manual:
            return FAN_AUTO
        return FAN_LEVELS.get(self.reading("manual_fan_level"))

    @property
    @override
    def native_current_temperature(self) -> float | None:
        """Return the temperature the unit regulates."""
        mode = self.reading("temperature_control_mode")
        key = CONTROLLED_TEMPERATURES.get(mode, "supply_air_temperature")
        return cast("float | None", self.reading(key))

    @property
    @override
    def native_target_temperature(self) -> float | None:
        """Return the temperature setpoint."""
        return cast("float | None", self.reading("temperature_setpoint"))

    @property
    @override
    def preset_mode(self) -> str | None:
        """Return the active user mode, if it can be requested."""
        preset = self._user_modes.get(self.reading("user_mode"))
        return preset if preset in PRESETS else None

    @property
    @override
    def hvac_action(self) -> HVACAction:
        """Return what the unit is doing."""
        if not self.reading("fans_running"):
            return HVACAction.OFF
        if self.reading("heating_active"):
            return HVACAction.HEATING
        if self.reading("cooling_active"):
            return HVACAction.COOLING
        return HVACAction.FAN

    def _hvac_mode_writes(self, hvac_mode: HVACMode) -> list[tuple[str, Any]]:
        if hvac_mode == HVACMode.OFF:
            return self.fan_level_writes(FAN_OFF)
        if self.fans_stopped:
            return self.fan_level_writes(MANUAL_LEVELS["normal"])
        return []

    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Change the temperature setpoint, and optionally the HVAC mode, atomically."""
        writes: list[tuple[str, Any]] = []
        if (hvac_mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            self._valid_mode_or_raise("hvac", hvac_mode, self.hvac_modes)
            writes.extend(self._hvac_mode_writes(hvac_mode))
        writes.append(("temperature_setpoint", kwargs[ATTR_TEMPERATURE]))
        await self.coordinator.async_write_many(writes)

    @override
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Request a user mode."""
        await self.request_user_mode(PRESETS[preset_mode])

    @override
    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Run the fans at a manual level, or leave the speed to the user mode."""
        if fan_mode in MANUAL_LEVELS:
            await self.set_fan_level(MANUAL_LEVELS[fan_mode])
        elif self.manual:
            await self.request_user_mode(PRESETS["auto"])

    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Stop the fans, or run them again at normal speed."""
        if writes := self._hvac_mode_writes(hvac_mode):
            await self.coordinator.async_write_many(writes)

    @override
    async def async_turn_on(self) -> None:
        """Run the fans again, if they were stopped."""
        await self.async_set_hvac_mode(HVACMode.FAN_ONLY)

    @override
    async def async_turn_off(self) -> None:
        """Stop the fans, if the unit allows a manual stop."""
        await self.async_set_hvac_mode(HVACMode.OFF)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SystemairConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the climate entity."""
    async_add_entities([SystemairClimate(entry.runtime_data)])
