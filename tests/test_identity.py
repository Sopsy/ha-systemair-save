"""Test reading what the main board reports about itself."""

from modbus_connection import IllegalDataAddressError, ModbusConnectionError
from modbus_connection.mock import MockModbusUnit
import pytest

from custom_components.systemair_save.http import SaveConnectUnit
from custom_components.systemair_save.identity import (
    FilterKit,
    async_read_model,
    async_read_setup_info,
    async_read_unit_version,
    describe,
)
from homeassistant.helpers.device_registry import DeviceInfo
from tests.conftest import FILTER_KITS, IDENTITY, FakeSaveConnectSession, text_registers

pytestmark = pytest.mark.asyncio


async def test_reads_unit_version(unit: MockModbusUnit) -> None:
    """Word the registers like SAVE Connect 2's `unit_version` in 4 packed reads."""
    unit.load_raw(IDENTITY)
    unit.read_events.clear()
    version = await async_read_unit_version(unit)
    assert [(e.address, e.count) for e in unit.read_events] == [
        (20000, 15),
        (22000, 1),
        (8020, 60),
        (8900, 50),
    ]
    assert version == {
        "MB SW version": "1.24.0",
        "MB HW version": "8705",
        "MB Model": "SAVE VTR 500",
        "System Item Number": "-",
        "System Serial Number": "488831/1009511491-023/20250717",
        "HMI SW version": "1.24.0",
        "HMI STM SW version": "1.24.0",
        "HMI resources version": "1.12.0",
    }
    device_info = describe(DeviceInfo(manufacturer="Systemair"), version)
    assert device_info.manufacturer == "Systemair"
    assert (device_info.model, device_info.model_id) == ("SAVE VTR 500", None)
    assert device_info.serial_number == "488831/1009511491-023/20250717"
    assert device_info.sw_version == (
        "1.24.0 (HMI 1.24.0, HMI STM 1.24.0, resources 1.12.0)"
    )
    assert device_info.hw_version == "8705"


async def test_reads_model_only(unit: MockModbusUnit) -> None:
    """Read only the model register during Modbus config flow setup."""
    assert await async_read_model(unit) == {}
    unit.load_raw(IDENTITY)
    unit.read_events.clear()
    assert await async_read_model(unit) == {"MB Model": "SAVE VTR 500"}
    assert [(e.register_type, e.address, e.count) for e in unit.read_events] == [
        ("input", 8020, 40)
    ]


async def test_skips_missing_registers(unit: MockModbusUnit) -> None:
    """Leave out what the unit has no registers for, or leaves empty."""
    unit.load_raw(IDENTITY)
    unit.fail_read(
        22000, IllegalDataAddressError(message="No register"), register_type="input"
    )
    # No serial number, and the panel's second version an empty 0.0.0.
    unit.load_raw({"input": {8900: 0, 20009: 0, 20010: 0}})
    version = await async_read_unit_version(unit)
    assert version == {
        "MB SW version": "1.24.0",
        "MB Model": "SAVE VTR 500",
        "System Item Number": "-",
        "HMI SW version": "1.24.0",
        "HMI resources version": "1.12.0",
    }
    unit.fail_read(
        20006, IllegalDataAddressError(message="No register"), register_type="input"
    )
    unit.fail_read(
        8060, IllegalDataAddressError(message="No register"), register_type="input"
    )
    version = await async_read_unit_version(unit)
    assert "HMI SW version" not in version
    assert "System Item Number" not in version
    assert version["MB Model"] == "SAVE VTR 500"
    assert describe(DeviceInfo(), version).sw_version == "1.24.0"


async def test_lost_link_is_an_error(unit: MockModbusUnit) -> None:
    """Fail rather than describe a unit that does not answer."""
    unit.fail_requests(ModbusConnectionError("gone"))
    with pytest.raises(ModbusConnectionError):
        await async_read_unit_version(unit)


async def test_reads_filter_kits(unit: MockModbusUnit) -> None:
    """Read the flags first, then only the active slots' text blocks."""
    unit.load_raw(FILTER_KITS)
    # Full-width 10-character item number without NUL terminator.
    unit.load_raw({"input": text_registers(7110, "1234567890")})
    # An active slot whose text registers are unreadable is skipped.
    unit.load_raw({"input": {7200: 1}})
    unit.fail_read(
        7210, IllegalDataAddressError(message="No register"), register_type="input"
    )
    unit.fail_read(
        7900, IllegalDataAddressError(message="No register"), register_type="input"
    )
    info = await async_read_setup_info(unit, read_kit_texts=True)
    assert info.has_filter_kits is True
    assert list(info.filter_kits) == [1, 4, 5]
    assert info.filter_kits[1].item_number == "1234567890"
    assert info.filter_kits[5] == FilterKit(
        item_number="317697",
        name="BF VTR 500 OPT kit 1",
        supply_filter="F8/ePM1 70%",
        extract_filter="M5/ePM10 60%",
    )
    # Empty slots only read their 1-word flag, not their 80-word text block.
    assert not any(
        event.address == 7310 and event.count == 80 for event in unit.read_events
    )

    # read_kit_texts=False probes 1 word of the first active slot's text block (not 80).
    unit.read_events.clear()
    probe_info = await async_read_setup_info(unit, read_kit_texts=False)
    assert probe_info.has_filter_kits is True
    assert probe_info.filter_kits == {}
    assert [
        (e.address, e.count) for e in unit.read_events if 7000 <= e.address < 8000
    ] == [(7100, 1), (7110, 1)]

    # If the only active slot's text block is unreadable, has_filter_kits returns False.
    unit.load_raw({"input": {7100: 0, 7400: 0, 7500: 0}})
    assert (
        await async_read_setup_info(unit, read_kit_texts=False)
    ).has_filter_kits is False

    # Missing slot 1 stops immediately after 1 kit read on older firmware without filter kits.
    unit.fail_read(
        7100, IllegalDataAddressError(message="No register"), register_type="input"
    )
    unit.read_events.clear()
    no_kits_full = await async_read_setup_info(unit, read_kit_texts=True)
    assert no_kits_full.filter_kits == {}
    assert no_kits_full.has_filter_kits is False
    assert [
        (e.address, e.count) for e in unit.read_events if 7000 <= e.address < 8000
    ] == [(7100, 1)]
    unit.read_events.clear()
    assert (
        await async_read_setup_info(unit, read_kit_texts=False)
    ).has_filter_kits is False
    assert [
        (e.address, e.count) for e in unit.read_events if 7000 <= e.address < 8000
    ] == [(7100, 1)]


async def test_reads_filter_kits_packed_over_http() -> None:
    """Pack setup and filter kit reads over SAVE Connect 2 with clean fallbacks."""
    # Pack panel versions + kit flags into 1 HTTP read and probe active text starts.
    packed = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers={20006: 1, 20007: 24, **FILTER_KITS["input"]},
    )
    setup_info = await async_read_setup_info(
        SaveConnectUnit(packed, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=False,
    )
    assert setup_info.version == {
        "MB Model": "SAVE VTR 500",
        "HMI SW version": "1.24.0",
    }
    assert setup_info.has_filter_kits is True
    assert setup_info.filter_kits == {}
    assert len(packed.reads) == 2  # 1 packed panel+flags + 1 text-start probe

    # read_kit_texts=True packs 1 panel+flags read + 3 text batches (240 regs) instead of 9.
    full_http = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers={20006: 1, 20007: 24, **FILTER_KITS["input"]},
    )
    full_info = await async_read_setup_info(
        SaveConnectUnit(full_http, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=True,
    )
    assert full_info.has_filter_kits is True
    assert list(full_info.filter_kits) == [1, 4, 5]
    assert full_info.filter_kits[1].item_number == "25315"
    assert len(full_http.reads) == 4

    # Empty unit: 1 single request for panel versions + all 9 flags.
    empty = FakeSaveConnectSession()
    empty_info = await async_read_setup_info(
        SaveConnectUnit(empty, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=True,
    )
    assert empty_info.filter_kits == {}
    assert empty_info.has_filter_kits is False
    assert len(empty.reads) == 1
    empty_probe = FakeSaveConnectSession()
    assert (
        await async_read_setup_info(
            SaveConnectUnit(empty_probe, "192.0.2.20"),  # type: ignore[arg-type]
            read_kit_texts=False,
        )
    ).has_filter_kits is False

    # Unreadable text probes on active HTTP slots return False cleanly.
    unreadable_texts = FakeSaveConnectSession(registers={7100: 1}, missing={7110})
    assert (
        await async_read_setup_info(
            SaveConnectUnit(unreadable_texts, "192.0.2.20"),  # type: ignore[arg-type]
            read_kit_texts=False,
        )
    ).has_filter_kits is False

    # Partial text availability on HTTP falls back per active slot and returns True.
    partial_texts = FakeSaveConnectSession(
        registers={7100: 1, 7400: 1, 7410: 65}, missing={7110}
    )
    assert (
        await async_read_setup_info(
            SaveConnectUnit(partial_texts, "192.0.2.20"),  # type: ignore[arg-type]
            read_kit_texts=False,
        )
    ).has_filter_kits is True

    # Missing panel versions still pack all 9 kit flags into 1 request on fallback.
    no_panel = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=FILTER_KITS["input"],
        missing={20006},
    )
    no_panel_info = await async_read_setup_info(
        SaveConnectUnit(no_panel, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=False,
    )
    assert no_panel_info.has_filter_kits is True
    # 1 combined fail + 1 panel fail + 1 packed 9-flag ok + 1 text probe = 4.
    assert len(no_panel.reads) == 4

    # Missing flag slot and missing text register fall back per slot cleanly.
    partial = FakeSaveConnectSession(
        registers=FILTER_KITS["input"], missing={7900, 7450}
    )
    partial_info = await async_read_setup_info(
        SaveConnectUnit(partial, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=True,
    )
    assert list(partial_info.filter_kits) == [1, 5]

    # Missing slot 1 over HTTP stops fallback after 1 single-slot read.
    no_kits = FakeSaveConnectSession(missing={20006, 7100})
    no_kits_info = await async_read_setup_info(
        SaveConnectUnit(no_kits, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=True,
    )
    assert no_kits_info.filter_kits == {}
    # 1 combined fail + 1 panel fail + 1 packed flags fail + 1 slot-1 check = 4.
    assert len(no_kits.reads) == 4

    # When panel read succeeds after combined failure, skips redundant packed 9-flag retry.
    fallback = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers={20006: 1, 20007: 24, **FILTER_KITS["input"]},
        missing={7900},
    )
    setup_info = await async_read_setup_info(
        SaveConnectUnit(fallback, "192.0.2.20"),  # type: ignore[arg-type]
        read_kit_texts=False,
    )
    assert setup_info.version == {
        "MB Model": "SAVE VTR 500",
        "HMI SW version": "1.24.0",
    }
    assert setup_info.has_filter_kits is True
    # 1 combined fail + 1 panel ok + 9 single-slot flags + 1 text probe = 12 (not 13).
    assert len(fallback.reads) == 12


async def test_details_without_a_report_and_numeric_json() -> None:
    """Name a unit that reports nothing just SAVE, trim whitespace, and coerce JSON fields."""
    device_info = describe(
        DeviceInfo(),
        {
            "MB Model": "   ",
            "System Item Number": 123456,
            "MB HW version": 8705,
            "System Serial Number": "  ",
            "MB SW version": "  ",
            "IAM SW version": " 1.4.0 ",
        },
    )
    assert (device_info.model, device_info.model_id) == ("SAVE", "123456")
    assert device_info.serial_number is None
    assert (device_info.sw_version, device_info.hw_version) == (
        "SAVE Connect 1.4.0",
        "8705",
    )
