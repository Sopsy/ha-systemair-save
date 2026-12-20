"""On/off settings of the ventilation unit."""

from typing import Any, override

from homeassistant.components.switch import SwitchEntity

from .entity import RegisterEntity, register_platform

PARALLEL_UPDATES = 1


class SystemairSwitch(RegisterEntity, SwitchEntity):
    """A holding register that enables a function."""

    @property
    @override
    def is_on(self) -> bool:
        """Return whether the function is enabled."""
        return bool(self.raw)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable the function."""
        await self.write(self.item.key, 1)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disable the function."""
        await self.write(self.item.key, 0)


async_setup_entry = register_platform("switch", SystemairSwitch)
