"""Time settings of the ventilation unit."""

from datetime import time
from typing import override

from homeassistant.components.time import TimeEntity

from .entity import RegisterEntity, register_platform
from .http import SaveConnectUnit

PARALLEL_UPDATES = 1


class SystemairTime(RegisterEntity, TimeEntity):
    """An hour and a minute register."""

    @property
    @override
    def native_value(self) -> time | None:
        """Return the time of day."""
        hour = self.raw
        minute = self.reading(f"{self.item.key}.minute")
        if hour is None or minute is None:
            return None
        try:
            return time(hour, minute)
        except ValueError:
            return None

    @override
    async def async_set_value(self, value: time) -> None:
        """Change the time of day, using one atomic FC16 write on Modbus."""
        minute_key = f"{self.item.key}.minute"
        if (
            not isinstance(self.coordinator.unit, SaveConnectUnit)
            and self.item.register is not None
            and self.item.minute == self.item.register + 1
        ):
            async with self.coordinator.async_write_batch() as batch:
                await batch.write_registers(
                    self.item.key,
                    [value.hour, value.minute],
                    keys=(self.item.key, minute_key),
                )
            return
        await self.coordinator.async_write_many(
            [(self.item.key, value.hour), (minute_key, value.minute)]
        )


async_setup_entry = register_platform("time", SystemairTime)
