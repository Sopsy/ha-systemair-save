"""Read what the main board reports about itself, as SAVE Connect 2 does."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from modbus_connection import IllegalDataAddressError, IllegalFunctionError

from homeassistant.helpers.device_registry import DeviceInfo

from .connection import SystemairUnit
from .http import SaveConnectUnit

# The `unit_version` keys SAVE Connect 2 fills from these undocumented input
# registers, 0-based, of the main board; its own "IAM SW version" has none.
SW_VERSION = "MB SW version"
HW_VERSION = "MB HW version"
MODEL = "MB Model"
ITEM_NUMBER = "System Item Number"
SERIAL_NUMBER = "System Serial Number"
# SAVE Connect 2's own version, which only its `unit_version` has.
IAM_VERSION = "IAM SW version"
# The running versions of the control panel, which `unit_version` lacks; named
# here after the firmware files, in the order they are assumed to follow.
HMI_VERSION = "HMI SW version"
HMI_STM_VERSION = "HMI STM SW version"
HMI_RESOURCES_VERSION = "HMI resources version"
# Major, minor and build number; the panel's three follow each other at +6..+14.
SW_VERSION_ADDRESS = 20000
PANEL_VERSIONS = (HMI_VERSION, HMI_STM_VERSION, HMI_RESOURCES_VERSION)
PANEL_VERSIONS_ADDRESS = 20006
PANEL_VERSIONS_COUNT = 3 * len(PANEL_VERSIONS)
HW_VERSION_ADDRESS = 22000
# How the firmware text names the other versions, after the main board's own.
VERSION_LABELS = {
    HMI_VERSION: "HMI",
    HMI_STM_VERSION: "HMI STM",
    HMI_RESOURCES_VERSION: "resources",
    IAM_VERSION: "SAVE Connect",
}
# Text, one ASCII character per register, ended by a zero or the last register.
MODEL_ADDRESS, MODEL_COUNT = 8020, 40
ITEM_NUMBER_ADDRESS, ITEM_NUMBER_COUNT = 8060, 20
SERIAL_NUMBER_ADDRESS, SERIAL_NUMBER_COUNT = 8900, 50
# What the unit reports for an item number nobody entered.
_UNSET = "-"
# The filter kits the unit offers, each in a slot of 100 registers at this address
# plus 100 times its number: a flag that the slot holds a kit, then text at these
# offsets. The first filter class is the supply air filter's.
FILTER_KITS = range(1, 10)
FILTER_KIT_ADDRESS = 7000
FILTER_KIT_SLOT = 100
FILTER_KIT_SLOTS = {
    number: FILTER_KIT_ADDRESS + FILTER_KIT_SLOT * number for number in FILTER_KITS
}
FILTER_KIT_TEXTS = {
    "item_number": (10, 10),
    "name": (20, 30),
    "supply_filter": (50, 20),
    "extract_filter": (70, 20),
}
_TEXT_START = min(offset for offset, _ in FILTER_KIT_TEXTS.values())
_TEXT_COUNT = (
    max(offset + length for offset, length in FILTER_KIT_TEXTS.values()) - _TEXT_START
)


@dataclass(frozen=True, kw_only=True, slots=True)
class FilterKit:
    """A filter kit the unit offers."""

    item_number: str
    name: str
    supply_filter: str
    extract_filter: str


@dataclass(frozen=True, slots=True)
class SetupInfo:
    """Unit metadata and filter kit availability read once at setup."""

    version: dict[str, Any]
    filter_kits: dict[int, FilterKit]
    has_filter_kits: bool


async def _read(unit: SystemairUnit, address: int, count: int) -> list[int]:
    """Read input registers, or none if the unit has no such registers."""
    try:
        return await unit.read_input_registers(address, count)
    except IllegalDataAddressError, IllegalFunctionError:
        return []


def _text(words: Sequence[int]) -> str:
    characters = []
    for word in words:
        if not 0x20 <= word < 0x7F:
            break
        characters.append(chr(word))
    return "".join(characters).strip()


def _version(words: Sequence[int]) -> str | None:
    """Return a version of major, minor and build, or none if it is unset."""
    return ".".join(map(str, words)) if any(words) else None


def _parse_panel_versions(words: Sequence[int]) -> dict[str, str]:
    """Decode the three panel version triplets from nine words."""
    return {
        key: version
        for index, key in enumerate(PANEL_VERSIONS)
        if (version := _version(words[3 * index : 3 * index + 3]))
    }


def _parse_kit(words: Sequence[int]) -> FilterKit:
    """Decode one filter kit's text block (starting at ``_TEXT_START``)."""
    return FilterKit(
        **{
            key: _text(words[offset - _TEXT_START : offset - _TEXT_START + length])
            for key, (offset, length) in FILTER_KIT_TEXTS.items()
        }
    )


async def async_read_model(unit: SystemairUnit) -> dict[str, str]:
    """Return only the unit model register, for fast Modbus setup probing."""
    if text := _text(await _read(unit, MODEL_ADDRESS, MODEL_COUNT)):
        return {MODEL: text}
    return {}


async def async_read_unit_version(unit: SystemairUnit) -> dict[str, Any]:
    """Return the `unit_version` document of a Modbus unit, including panel versions."""
    version: dict[str, Any] = {}
    if combined := await _read(unit, SW_VERSION_ADDRESS, 6 + PANEL_VERSIONS_COUNT):
        sw_words, panel_words = combined[:3], combined[6:]
    else:
        sw_words = await _read(unit, SW_VERSION_ADDRESS, 3)
        panel_words = await _read(unit, PANEL_VERSIONS_ADDRESS, PANEL_VERSIONS_COUNT)
    if software := _version(sw_words):
        version[SW_VERSION] = software
    version |= _parse_panel_versions(panel_words)
    if any(hardware := await _read(unit, HW_VERSION_ADDRESS, 1)):
        version[HW_VERSION] = str(hardware[0])
    if header := await _read(unit, MODEL_ADDRESS, MODEL_COUNT + ITEM_NUMBER_COUNT):
        model_words, item_words = header[:MODEL_COUNT], header[MODEL_COUNT:]
    else:
        model_words = await _read(unit, MODEL_ADDRESS, MODEL_COUNT)
        item_words = await _read(unit, ITEM_NUMBER_ADDRESS, ITEM_NUMBER_COUNT)
    for key, words in (
        (MODEL, model_words),
        (ITEM_NUMBER, item_words),
        (SERIAL_NUMBER, await _read(unit, SERIAL_NUMBER_ADDRESS, SERIAL_NUMBER_COUNT)),
    ):
        if text := _text(words):
            version[key] = text
    return version


async def _read_kit(unit: SystemairUnit, slot: int) -> FilterKit | None:
    """Read and decode one filter kit's text block, or none if unavailable."""
    words = await _read(unit, slot + _TEXT_START, _TEXT_COUNT)
    return _parse_kit(words) if len(words) >= _TEXT_COUNT else None


async def _async_read_http_kit_texts(
    unit: SaveConnectUnit, active: Sequence[int]
) -> dict[int, FilterKit]:
    """Read active filter kit text blocks packed over SAVE Connect 2."""
    offsets = range(_TEXT_START, _TEXT_START + _TEXT_COUNT)
    try:
        values = await unit.async_read_registers(
            FILTER_KIT_SLOTS[number] + offset for number in active for offset in offsets
        )
    except IllegalDataAddressError, IllegalFunctionError:
        return {
            number: kit
            for number in active
            if (kit := await _read_kit(unit, FILTER_KIT_SLOTS[number]))
        }
    return {
        number: _parse_kit(
            [values[FILTER_KIT_SLOTS[number] + offset] for offset in offsets]
        )
        for number in active
    }


async def _async_read_http_flags(
    unit: SaveConnectUnit, *, try_packed: bool = True
) -> dict[int, int]:
    """Read filter kit slot flags over SAVE Connect 2, falling back per slot."""
    if try_packed:
        try:
            return await unit.async_read_registers(FILTER_KIT_SLOTS.values())
        except IllegalDataAddressError, IllegalFunctionError:
            pass
    flags: dict[int, int] = {}
    for number, slot in FILTER_KIT_SLOTS.items():
        if flag := await _read(unit, slot, 1):
            flags[slot] = flag[0]
        elif number == FILTER_KITS[0]:
            break
    return flags


async def _async_has_http_kits(unit: SaveConnectUnit, flags: Mapping[int, int]) -> bool:
    """Tell whether at least one active HTTP filter kit slot has readable text."""
    active = [number for number, slot in FILTER_KIT_SLOTS.items() if flags.get(slot)]
    if not active:
        return False
    probes = [FILTER_KIT_SLOTS[number] + _TEXT_START for number in active]
    try:
        await unit.async_read_registers(probes)
    except IllegalDataAddressError, IllegalFunctionError:
        for probe in probes:
            if await _read(unit, probe, 1):
                return True
        return False
    return True


async def _async_has_modbus_kits(unit: SystemairUnit) -> bool:
    """Tell whether at least one active Modbus filter kit slot has readable text."""
    for number, slot in FILTER_KIT_SLOTS.items():
        flag = await _read(unit, slot, 1)
        if not flag:
            if number == FILTER_KITS[0]:
                return False
            continue
        if flag[0] and await _read(unit, slot + _TEXT_START, 1):
            return True
    return False


async def _async_read_modbus_kits(unit: SystemairUnit) -> dict[int, FilterKit]:
    """Return the filter kits a Modbus unit offers, by number."""
    kits: dict[int, FilterKit] = {}
    for number, slot in FILTER_KIT_SLOTS.items():
        flag = await _read(unit, slot, 1)
        if not flag:
            if number == FILTER_KITS[0]:
                break
            continue
        if flag[0] and (kit := await _read_kit(unit, slot)):
            kits[number] = kit
    return kits


async def async_read_setup_info(
    unit: SystemairUnit, *, read_kit_texts: bool = True
) -> SetupInfo:
    """Read unit version and filter kits, packing HTTP panel + flag reads together."""
    if not isinstance(unit, SaveConnectUnit):
        version = await async_read_unit_version(unit)
        if read_kit_texts:
            kits = await _async_read_modbus_kits(unit)
            return SetupInfo(version, kits, bool(kits))
        return SetupInfo(version, {}, await _async_has_modbus_kits(unit))
    version = dict(await unit.async_get_json("unit_version"))
    panel_addrs = range(
        PANEL_VERSIONS_ADDRESS, PANEL_VERSIONS_ADDRESS + PANEL_VERSIONS_COUNT
    )
    try:
        combined = await unit.async_read_registers(
            (*panel_addrs, *FILTER_KIT_SLOTS.values())
        )
    except IllegalDataAddressError, IllegalFunctionError:
        panel_words = await _read(unit, PANEL_VERSIONS_ADDRESS, PANEL_VERSIONS_COUNT)
        version |= _parse_panel_versions(panel_words)
        # If panel reads succeeded, a flag slot failed the combined read — skip retrying all 9.
        flags = await _async_read_http_flags(unit, try_packed=not panel_words)
    else:
        version |= _parse_panel_versions([combined[addr] for addr in panel_addrs])
        flags = combined
    if read_kit_texts:
        active = [
            number for number, slot in FILTER_KIT_SLOTS.items() if flags.get(slot)
        ]
        kits = await _async_read_http_kit_texts(unit, active) if active else {}
        return SetupInfo(version, kits, bool(kits))
    return SetupInfo(version, {}, await _async_has_http_kits(unit, flags))


def _firmware(version: Mapping[str, Any]) -> str | None:
    """Return the main board version, followed by the others in parentheses."""
    others = ", ".join(
        f"{label} {text}"
        for key, label in VERSION_LABELS.items()
        if (text := optional_str(version.get(key)))
    )
    if not (main := optional_str(version.get(SW_VERSION))):
        return others or None
    return f"{main} ({others})" if others else main


def optional_str(value: Any) -> str | None:
    """Return ``value`` as a non-empty trimmed string, or None."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def describe(device_info: DeviceInfo, version: Mapping[str, Any]) -> DeviceInfo:
    """Return the device info with what a `unit_version` document tells."""
    item_number = optional_str(version.get(ITEM_NUMBER))
    return replace(
        device_info,
        model=optional_str(version.get(MODEL)) or "SAVE",
        model_id=item_number if item_number != _UNSET else None,
        serial_number=optional_str(version.get(SERIAL_NUMBER)),
        sw_version=_firmware(version),
        hw_version=optional_str(version.get(HW_VERSION)),
    )
