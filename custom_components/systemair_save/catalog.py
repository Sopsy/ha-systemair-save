"""Load the register catalog and describe its Modbus fields."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from modbus_connection.model import RegisterField, gauge, int32, integer, uint32
import yaml

from homeassistant.core import HomeAssistant

type Platform = Literal[
    "sensor",
    "binary_sensor",
    "number",
    "select",
    "switch",
    "button",
    "time",
    "none",
]
type Kind = Literal[
    "value",
    "time",
    "timestamp",
    "clock",
    "rewrite",
    "filter_kit",
    "alarm_log",
    "alarms",
    "alarm_type",
    "supply_efficiency",
    "exhaust_efficiency",
]
type Space = Literal["holding", "input"]

# SAVE timestamps count seconds from this many seconds before the Unix epoch.
TIMESTAMP_OFFSET = 760516096
# The temperatures heat recovery efficiency is calculated between.
OUTDOOR_AIR = "outdoor_air_temperature"
SUPPLY_AIR = "supply_air_temperature"
EXTRACT_AIR = "extract_air_temperature"
EXHAUST_AIR = "exhaust_air_temperature"
# Alarm log entries: alarm id, then status and the time it occurred.
ALARM_LOG_FIELDS = {
    "state": 1,
    "year": 3,
    "month": 4,
    "day": 5,
    "hour": 6,
    "minute": 7,
    "second": 8,
}
# Clock registers that follow the year register.
CLOCK_FIELDS = {
    "month": 1,
    "day": 2,
    "hour": 3,
    "minute": 4,
    "second": 5,
}
_EMPTY_MAP: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True, kw_only=True, slots=True)
class Register:
    """One catalog entry: a register and the entity that presents it."""

    key: str
    register: int | None = None
    input: bool = False
    platform: Platform = "sensor"
    kind: Kind = "value"
    name: str | None = None
    placeholders: Mapping[str, str] = _EMPTY_MAP
    scale: int | float = 1
    signed: bool = False
    words: Literal[1, 2] = 1
    minute: int | None = None
    options: Mapping[int, str] | None = None
    unit: str | None = None
    unit_key: str | None = None
    units: Mapping[int, str] | None = None
    suggested_unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    category: Literal["config", "diagnostic"] | None = None
    min: int | float | None = None
    max: int | float | None = None
    ranges: Mapping[int, Sequence[int | float]] | None = None
    step: int | float = 1
    press: int = 1
    enabled: bool = False
    slow: bool = False
    installer: bool = False
    volatile: bool = False
    occasional: bool = False
    since: str | None = None
    feature: str | Sequence[str] | None = None
    exchanger: Literal["rotary", "counterflow"] | None = None
    idle: Sequence[str] = ()

    @property
    def translation_key(self) -> str:
        """Return the translation key that names the entity."""
        return self.name or self.key

    def field_keys(self) -> tuple[str, ...]:
        """Return the coordinator keys this entry reads without building fields."""
        match self.kind:
            case "supply_efficiency" | "exhaust_efficiency":
                return ()
            case "time":
                return (self.key, f"{self.key}.minute")
            case "alarm_log":
                return (self.key, *(f"{self.key}.{part}" for part in ALARM_LOG_FIELDS))
            case "clock":
                return (self.key, *(f"{self.key}.{part}" for part in CLOCK_FIELDS))
        return (self.key,)

    def fields(self) -> dict[str, tuple[RegisterField[Any], Space]]:
        """Return the Modbus fields this entry reads, keyed for the coordinator."""
        if self.kind in ("supply_efficiency", "exhaust_efficiency"):
            return {}
        assert self.register is not None
        space: Space = "input" if self.input else "holding"
        writable = not self.input
        address = self.register - 1  # Modbus addresses count from zero

        def word(offset: int = 0) -> RegisterField[Any]:
            return integer(address + offset, signed=self.signed, writable=writable)

        match self.kind:
            case "time":
                assert self.minute is not None
                minute = integer(self.minute - 1, signed=False, writable=writable)
                return {
                    self.key: (word(), space),
                    f"{self.key}.minute": (minute, space),
                }
            case "alarm_log":
                return {self.key: (word(), space)} | {
                    f"{self.key}.{part}": (word(offset), space)
                    for part, offset in ALARM_LOG_FIELDS.items()
                }
            case "clock":
                return {self.key: (word(), space)} | {
                    f"{self.key}.{part}": (word(offset), space)
                    for part, offset in CLOCK_FIELDS.items()
                }
        value: RegisterField[Any]
        if self.words == 2 or self.kind == "timestamp":
            builder = int32 if self.signed else uint32
            value = builder(
                address, scale=self.scale, word_order="little", writable=writable
            )
        elif self.scale != 1:
            value = gauge(address, self.scale, signed=self.signed, writable=writable)
        else:
            value = word()
        return {self.key: (value, space)}


@dataclass(frozen=True, kw_only=True, slots=True)
class Alarm:
    """An alarm status register, read to tell the active alarms.

    The key doubles as a state of the alarms sensor, translated there.
    """

    key: str
    register: int
    type: Literal["a", "b", "c"]
    feature: str | Sequence[str] | None = None
    exchanger: Literal["rotary", "counterflow"] | None = None

    def field(self) -> RegisterField[Any]:
        """Return the alarm status field."""
        return integer(self.register - 1, signed=False)


@dataclass(frozen=True, kw_only=True, slots=True)
class Detection:
    """Registers that tell an optional feature is installed."""

    registers: Sequence[int]
    input: bool = True
    values: Sequence[int] | None = None

    def fields(self, feature: str) -> dict[str, tuple[RegisterField[Any], Space]]:
        """Return the fields to read, keyed by feature and register."""
        space: Space = "input" if self.input else "holding"
        return {
            f"{feature}.{register}": (integer(register - 1, signed=False), space)
            for register in self.registers
        }

    def found(self, feature: str, values: Mapping[str, Any]) -> bool:
        """Tell whether the values read from ``fields`` show the feature."""
        return any(
            values[key] in self.values if self.values is not None else values[key] != 0
            for register in self.registers
            if (key := f"{feature}.{register}") in values
        )


@dataclass(frozen=True, slots=True)
class Catalog:
    """The registers and alarms that apply to one unit."""

    entities: dict[str, Register]
    alarms: dict[str, Alarm]
    detect: Mapping[str, Detection] = MappingProxyType({})

    def for_unit(self, exchanger: str, features: Collection[str]) -> Catalog:
        """Keep the entries that the unit's exchanger and installed features have."""
        installed = set(features)

        def applies(item: Register | Alarm) -> bool:
            needs = (item.feature,) if isinstance(item.feature, str) else item.feature
            return item.exchanger in (None, exchanger) and (
                not needs or any(feature in installed for feature in needs)
            )

        return Catalog(
            {key: item for key, item in self.entities.items() if applies(item)},
            {key: item for key, item in self.alarms.items() if applies(item)},
        )


def _register(key: str, row: dict[str, Any]) -> Register:
    platform: Platform = row.get("platform") or (
        "sensor" if row.get("input") else "select" if row.get("options") else "number"
    )
    return Register(**{**row, "key": key, "platform": platform})


_YAML_LOADER: type[yaml.SafeLoader | yaml.CSafeLoader] = getattr(
    yaml, "CSafeLoader", yaml.SafeLoader
)


@cache
def load_catalog() -> Catalog:
    """Load the bundled register catalog."""
    with Path(__file__).with_name("registers.yaml").open(encoding="utf-8") as file:
        document = yaml.load(file, Loader=_YAML_LOADER)
    return Catalog(
        {key: _register(key, row) for key, row in document["entities"].items()},
        {key: Alarm(key=key, **row) for key, row in document["alarms"].items()},
        {key: Detection(**row) for key, row in document["detect"].items()},
    )


async def async_load_catalog(hass: HomeAssistant) -> Catalog:
    """Return the bundled register catalog, loading off the event loop once."""
    if load_catalog.cache_info().currsize:
        return load_catalog()
    return await hass.async_add_executor_job(load_catalog)
