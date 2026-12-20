"""Binary sensors of the ventilation unit."""

from typing import Any, override

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)

from .catalog import Register
from .coordinator import SystemairCoordinator
from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 0


class SystemairBinarySensor(RegisterEntity, BinarySensorEntity):
    """A register that is on when nonzero."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Apply the device class."""
        super().__init__(coordinator, item)
        if item.device_class:
            self._attr_device_class = BinarySensorDeviceClass(item.device_class)

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the register is set."""
        return bool(self.raw)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Name the raised alarms of an alarm type."""
        if self.item.kind != "alarm_type":
            return None
        return {"active_alarms": self.active_alarms(self.item.key[-1])}


async_setup_entry = register_platform("binary_sensor", SystemairBinarySensor)
