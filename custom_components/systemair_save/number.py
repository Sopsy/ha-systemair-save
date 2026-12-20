"""Numeric settings of the ventilation unit."""

from collections.abc import Sequence
from typing import Any, override

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
)
from homeassistant.core import callback

from .catalog import Register
from .coordinator import SystemairCoordinator
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 1


class _BaseSystemairNumber(RegisterEntity, NumberEntity):
    """Shared base for static and dynamic numeric holding registers."""

    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Apply the setting's step."""
        super().__init__(coordinator, item)
        if item.step != 1:
            self._attr_native_step = item.step

    @property
    @override
    def native_value(self) -> float | None:
        """Return the setting."""
        return None if (raw := self.raw) is None else float(raw)

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Change the setting."""
        await self.write(self.item.key, value if self.item.scale < 1 else round(value))


class SystemairNumber(_BaseSystemairNumber):
    """A numeric holding register with static bounds and unit."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Apply the setting's static unit, bounds and device class."""
        super().__init__(coordinator, item)
        assert item.min is not None and item.max is not None
        self._attr_native_unit_of_measurement = item.unit
        self._attr_native_min_value = float(item.min)
        self._attr_native_max_value = float(item.max)
        if item.device_class:
            self._attr_device_class = NumberDeviceClass(item.device_class)


class SystemairDynamicNumber(_BaseSystemairNumber):
    """A numeric holding register whose unit or bounds depend on another register."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Bind to the unit selector register and optional dynamic ranges."""
        super().__init__(coordinator, item)
        assert item.unit_key is not None and item.units is not None
        self._unit_key = item.unit_key
        self._units = item.units
        self._ranges = item.ranges
        self._fixed_range: tuple[float, float] | None = (
            (float(item.min), float(item.max))
            if item.min is not None and item.max is not None
            else None
        )
        self._base_device_class = (
            NumberDeviceClass(item.device_class) if item.device_class else None
        )
        self._last_unit_raw: Any = coordinator.data.get(item.unit_key)

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Refresh HA's cached unit option only when the selector register changed."""
        unit_raw = self.reading(self._unit_key)
        if unit_raw != self._last_unit_raw:
            self._last_unit_raw = unit_raw
            if self.registry_entry is not None:
                self.async_registry_entry_updated()
        super()._handle_coordinator_update()

    def _current_range(self) -> Sequence[int | float] | None:
        if self._ranges is None:
            return self._fixed_range
        return self._ranges.get(self.reading(self._unit_key))

    @property
    @override
    def available(self) -> bool:
        """Report unavailable while the selector register picks no range."""
        return super().available and self._current_range() is not None

    @property
    @override
    def native_min_value(self) -> float:
        """Return the lowest value the unit accepts."""
        limits = self._current_range()
        return float(limits[0]) if limits is not None else 0.0

    @property
    @override
    def native_max_value(self) -> float:
        """Return the highest value the unit accepts."""
        limits = self._current_range()
        return float(limits[1]) if limits is not None else 0.0

    @property
    @override
    def native_unit_of_measurement(self) -> str | None:
        """Return the unit selected by the selector register."""
        return self._units.get(self.reading(self._unit_key))

    @property
    @override
    def device_class(self) -> NumberDeviceClass | None:
        """Return the device class only while the unit is known."""
        if self.native_unit_of_measurement is None:
            return None
        return self._base_device_class


def _make_number(
    coordinator: SystemairCoordinator, item: Register
) -> _BaseSystemairNumber:
    if item.unit_key is not None:
        return SystemairDynamicNumber(coordinator, item)
    return SystemairNumber(coordinator, item)


async_setup_entry = register_platform("number", _make_number)
