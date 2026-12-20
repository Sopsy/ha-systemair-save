"""Choice settings of the ventilation unit."""

from collections.abc import Mapping
from typing import Any, override

from homeassistant.components.select import SelectEntity

from .catalog import Register
from .coordinator import SystemairCoordinator
from .entity import RegisterEntity, register_platform
from .identity import FilterKit

PARALLEL_UPDATES = 1


def kit_options(kits: dict[int, FilterKit]) -> dict[int, str]:
    """Name the filter kits with their item numbers, telling apart ones named alike."""
    options: dict[int, str] = {}
    for number, kit in kits.items():
        if kit.name and kit.item_number:
            name = f"{kit.name} ({kit.item_number})"
        else:
            name = kit.name or kit.item_number or f"Kit {number}"
        if name in options.values():
            name = f"{name} ({number})"
        options[number] = name
    return options


class SystemairSelect(RegisterEntity, SelectEntity):
    """A holding register with named values."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Offer the named values, or the filter kits the unit offers."""
        super().__init__(coordinator, item)
        self._options: Mapping[int, str]
        if item.kind == "filter_kit":
            self._options = kit_options(coordinator.filter_kits)
        else:
            assert item.options is not None
            self._options = item.options
        self._values = {name: raw for raw, name in self._options.items()}
        self._attr_options = list(self._values)

    @property
    @override
    def current_option(self) -> str | None:
        """Return the selected value."""
        return self._options.get(self.raw)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Describe the selected filter kit."""
        if self.item.kind != "filter_kit":
            return None
        kit = self.coordinator.filter_kits.get(self.raw)
        return {
            "item_number": kit.item_number if kit else None,
            "supply_filter": kit.supply_filter if kit else None,
            "extract_filter": kit.extract_filter if kit else None,
        }

    @override
    async def async_select_option(self, option: str) -> None:
        """Select a value."""
        await self.write(self.item.key, self._values[option])


async_setup_entry = register_platform("select", SystemairSelect)
