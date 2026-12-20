"""Test the entities against a mock unit."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

from modbus_connection import IllegalDataAddressError, ModbusConnectionError
from modbus_connection.mock import MockModbusUnit, WriteEvent
import pytest

from custom_components.systemair_save.catalog import TIMESTAMP_OFFSET
from custom_components.systemair_save.const import (
    CONF_ALLOW_WRITES,
    CONF_INSTALLER,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_HTTP,
)
from custom_components.systemair_save.identity import FilterKit
from custom_components.systemair_save.number import (
    SystemairDynamicNumber,
    SystemairNumber,
)
from custom_components.systemair_save.select import kit_options
from custom_components.systemair_save.sensor import _scale_precision
from custom_components.systemair_save.time import SystemairTime
from homeassistant.components.climate import ClimateEntityFeature, HVACAction
from homeassistant.components.fan import FanEntityFeature
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceNotSupported,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from tests.conftest import (
    FILTER_KITS,
    REGISTERS,
    TCP_DATA,
    FakeSaveConnectSession,
    SetUp,
    entity_id,
)

pytestmark = pytest.mark.asyncio

WRITABLE = {CONF_ALLOW_WRITES: True}
INSTALLER = {CONF_ALLOW_WRITES: True, CONF_INSTALLER: True}
# 2026-12-21 01:41:32 on the unit's clock.
UNIT_CLOCK: dict[int | str, int | bool] = dict(
    enumerate((2026, 12, 21, 1, 41, 32), start=6000)
)


def _local(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(
        year, month, day, hour, minute, second, tzinfo=dt_util.get_default_time_zone()
    )


def _utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return _local(year, month, day, hour, minute, second).astimezone(UTC)


async def _call(
    hass: HomeAssistant, domain: str, service: str, target: str, **data: Any
) -> None:
    await hass.services.async_call(
        domain, service, {"entity_id": target, **data}, blocking=True
    )


def _state(hass: HomeAssistant, platform: str, entry: ConfigEntry, key: str) -> Any:
    state = hass.states.get(entity_id(hass, platform, entry, key))
    assert state is not None
    return state


async def test_readings(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Present readings with their units, options and times."""
    entry = await setup_entry(
        enable=(
            "sensor.filter_replaced",
            "binary_sensor.fans_running",
            "binary_sensor.alarm_type_a",
        )
    )
    assert _state(hass, "sensor", entry, "user_mode").state == "manual"
    assert _state(hass, "sensor", entry, "extract_air_humidity").state == "45"
    remaining = _state(hass, "sensor", entry, "filter_remaining_time")
    assert remaining.attributes["unit_of_measurement"] == "d"
    assert _state(hass, "binary_sensor", entry, "fans_running").state == STATE_ON
    assert _state(hass, "sensor", entry, "filter_replaced").state == STATE_UNKNOWN
    assert (
        _state(hass, "binary_sensor", entry, "alarm_type_a").attributes["active_alarms"]
        == []
    )

    # The example of Systemair's register list.
    unit.load_raw({"input": {7001: 28296, 7002: 37819}})
    await entry.runtime_data.async_refresh()
    replaced = _state(hass, "sensor", entry, "filter_replaced")
    assert datetime.fromisoformat(replaced.state) == datetime(
        2024, 6, 10, 11, 16, 24, tzinfo=UTC
    )


async def test_unit_times(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Read the unit's clock and start time in the local time zone."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    # 2026-12-11 13:33:10 on the unit's clock, and 823817 seconds since it started.
    unit.load_raw(
        {
            "holding": UNIT_CLOCK,
            "input": {6020: 35222, 6021: 39024, 30064: 37385, 30065: 12},
        }
    )
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 1, 40)):
        entry = await setup_entry(enable=("sensor.clock_offset", "sensor.started"))
        # Enable sensor.uptime after real initial registration so HA applies suggested_unit="d".
        er.async_get(hass).async_update_entity(
            entity_id(hass, "sensor", entry, "uptime"), disabled_by=None
        )
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    offset = _state(hass, "sensor", entry, "clock_offset")
    assert offset.state == "92"
    assert offset.attributes["unit_of_measurement"] == "s"
    assert offset.attributes["state_class"] == "measurement"
    # Shown in whole seconds, as the unit's clock counts them.
    registry_entry = er.async_get(hass).async_get(offset.entity_id)
    assert registry_entry is not None
    assert registry_entry.options["sensor"]["suggested_display_precision"] == 0
    started = _state(hass, "sensor", entry, "started")
    assert started.attributes["device_class"] == "uptime"
    assert datetime.fromisoformat(started.state) == datetime(
        2026, 12, 11, 11, 33, 10, tzinfo=UTC
    )
    uptime = _state(hass, "sensor", entry, "uptime")
    assert uptime.attributes["device_class"] == "duration"
    assert uptime.attributes["unit_of_measurement"] == "d"
    assert float(uptime.state) * 86400 == pytest.approx(823817, abs=1)

    # Clock offset recomputes against poll time even when unit registers stay identical,
    # and does not spike on unrelated optimistic writes between polls.
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 1, 41)):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "32"
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 1, 41, 25)):
        await entry.runtime_data.async_write("user_mode_request", 6, volatile=True)
    assert _state(hass, "sensor", entry, "clock_offset").state == "32"

    # Across spring-forward and autumn fall-back transitions, offset uses UTC arithmetic.
    tz = dt_util.get_default_time_zone()
    # Spring-forward: polled at 04:00:05+03:00 while unit clock is 10 s slow (02:59:55).
    unit.load_raw({"holding": dict(enumerate((2026, 3, 29, 2, 59, 55), start=6000))})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 3, 29, 4, 0, 5, tzinfo=tz)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-10"
    # Unit missed spring-forward (non-existent gap 03:30:00 while HA is 04:30:00+03:00).
    unit.load_raw({"holding": dict(enumerate((2026, 3, 29, 3, 30, 0), start=6000))})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 3, 29, 4, 30, 0, tzinfo=tz)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-3600"
    # Autumn fall-back: exact clock during fold=1, 10 s slow across transition, 10 s fast.
    unit.load_raw({"holding": dict(enumerate((2026, 10, 25, 3, 30, 0), start=6000))})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 10, 25, 3, 30, 0, tzinfo=tz, fold=1)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "0"
    unit.load_raw({"holding": dict(enumerate((2026, 10, 25, 3, 59, 55), start=6000))})
    with patch.object(
        dt_util, "now", return_value=datetime(2026, 10, 25, 3, 0, 5, tzinfo=tz, fold=1)
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "-10"
    unit.load_raw({"holding": dict(enumerate((2026, 10, 25, 3, 0, 5), start=6000))})
    with patch.object(
        dt_util,
        "now",
        return_value=datetime(2026, 10, 25, 3, 59, 55, tzinfo=tz, fold=0),
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "10"

    # Missing field transitions a known offset to unknown (before testing invalid date).
    entry.runtime_data.async_set_updated_data(
        {k: v for k, v in entry.runtime_data.data.items() if k != "clock_offset.month"}
    )
    assert _state(hass, "sensor", entry, "clock_offset").state == STATE_UNKNOWN
    # Restore a known offset, then verify an invalid date (month 0) also reports unknown.
    with patch.object(
        dt_util,
        "now",
        return_value=datetime(2026, 10, 25, 3, 59, 55, tzinfo=tz, fold=0),
    ):
        await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == "10"
    unit.load_raw({"holding": {6001: 0}})
    await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "clock_offset").state == STATE_UNKNOWN


async def test_memory_wear(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Count the writes to permanent memory and their share of the rated 200 000."""
    unit.load_raw({"input": {30050: 770, 30051: 0}})
    entry = await setup_entry(enable=("sensor.memory_writes", "sensor.memory_wear"))
    writes = _state(hass, "sensor", entry, "memory_writes")
    assert writes.state == "770"
    assert writes.attributes["state_class"] == "total_increasing"
    wear = _state(hass, "sensor", entry, "memory_wear")
    assert float(wear.state) == pytest.approx(0.385)
    assert wear.attributes["unit_of_measurement"] == "%"
    # Shown to a tenth of a percent at most.
    registry_entry = er.async_get(hass).async_get(wear.entity_id)
    assert registry_entry is not None
    assert registry_entry.options["sensor"]["suggested_display_precision"] == 1

    # The low word comes first; 3392 + 3 * 65536 is the rated 200 000 writes.
    unit.load_raw({"input": {30050: 3392, 30051: 3}})
    await entry.runtime_data.async_refresh()
    assert _state(hass, "sensor", entry, "memory_writes").state == "200000"
    assert float(_state(hass, "sensor", entry, "memory_wear").state) == 100
    assert _scale_precision(5e-5) == 5


async def test_set_clock(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Set the clock atomically with FC16 on Modbus without polling clock registers."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    unit.load_raw({"holding": UNIT_CLOCK})
    entry = await setup_entry(enable=("button.set_clock",))
    # Enabling set_clock alone does not poll registers 6000..6005.
    assert not any(
        event.register_type == "holding" and event.address == 6000
        for event in unit.read_events
    )
    button = entity_id(hass, "button", entry, "set_clock")
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)

    def clock() -> list[object]:
        return [unit.holding[address] for address in range(6000, 6006)]

    # Single atomic FC16 write rounds to the nearest second.
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 30)):
        await _call(hass, "button", "press", button)
    assert clock() == [2026, 12, 21, 2, 15, 30]
    assert [(e.function_code, e.address, e.values) for e in writes] == [
        (0x10, 6000, [2026, 12, 21, 2, 15, 30])
    ]

    # Half a second or more rounds up into the next second / minute / DST boundary.
    with patch.object(
        dt_util,
        "utcnow",
        return_value=_utc(2026, 12, 21, 2, 59, 59).replace(microsecond=600_000),
    ):
        await _call(hass, "button", "press", button)
    assert clock() == [2026, 12, 21, 3, 0, 0]
    # Europe/Tallinn springs forward 2026-03-29 03:00 -> 04:00 (UTC 00:59:59.6 + 0.5s).
    with patch.object(
        dt_util,
        "utcnow",
        return_value=datetime(2026, 3, 29, 0, 59, 59, 600_000, tzinfo=UTC),
    ):
        await _call(hass, "button", "press", button)
    assert clock() == [2026, 3, 29, 4, 0, 0]
    # Europe/Tallinn falls back 2026-10-25 04:00 -> 03:00 (UTC 00:59:59.6 + 0.5s).
    with patch.object(
        dt_util,
        "utcnow",
        return_value=datetime(2026, 10, 25, 0, 59, 59, 600_000, tzinfo=UTC),
    ):
        await _call(hass, "button", "press", button)
    assert clock() == [2026, 10, 25, 3, 0, 0]

    # FC16 write error wraps as HomeAssistantError and does not schedule a refresh.
    unit.fail_write(6000, ModbusConnectionError("gone"))
    with (
        patch.object(entry.runtime_data, "async_request_refresh") as refresh,
        patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 30)),
        pytest.raises(HomeAssistantError) as err,
    ):
        await _call(hass, "button", "press", button)
    assert err.value.translation_key == "write_failed"
    unit.fail_write(6000, None)
    refresh.assert_not_awaited()

    # With sensor.clock_offset enabled, pressing set_clock and refreshing zeros the offset.
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 2, 15, 30)):
        with_offset = await setup_entry(
            data={**TCP_DATA, "unit_id": 2},
            enable=("button.set_clock", "sensor.clock_offset"),
        )
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 30)):
        await _call(
            hass, "button", "press", entity_id(hass, "button", with_offset, "set_clock")
        )
    with patch.object(dt_util, "now", return_value=_local(2026, 12, 21, 2, 15, 30)):
        await with_offset.runtime_data.async_refresh()
    assert _state(hass, "sensor", with_offset, "clock_offset").state == "0"


async def test_set_clock_save_connect(hass: HomeAssistant, setup_entry: SetUp) -> None:
    """Use the 7-write sequence over SAVE Connect 2 HTTP, clamping rollover seconds."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    session = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=REGISTERS["input"] | REGISTERS["holding"] | UNIT_CLOCK,
    )
    with patch(
        "custom_components.systemair_save.connection.async_get_clientsession",
        return_value=session,
    ):
        entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            unique_id="00:11:22:33:44:77",
            enable=("button.set_clock",),
        )
        button = entity_id(hass, "button", entry, "set_clock")
        with patch.object(
            dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 30)
        ):
            await _call(hass, "button", "press", button)
        assert session.writes == [
            {"6005": 0},
            {"6000": 2026},
            {"6001": 12},
            {"6002": 21},
            {"6003": 2},
            {"6004": 15},
            {"6005": 31},
        ]

        # Minute rollover mid-sequence clamps final seconds to 59.
        session.writes.clear()
        with patch.object(
            dt_util,
            "utcnow",
            side_effect=lambda: (
                _utc(2026, 12, 21, 2, 16, 1)
                if session.registers[6004] == 15 and len(session.writes) >= 6
                else _utc(2026, 12, 21, 2, 15, 58)
            ),
        ):
            await _call(hass, "button", "press", button)
        assert [session.registers[a] for a in range(6000, 6006)] == [
            2026,
            12,
            21,
            2,
            15,
            59,
        ]

        # Failure on the final seconds write still triggers a coordinator refresh.
        session.writes.clear()
        orig_get = session.get
        mwrites = 0

        def fail_final_mwrite(url: Any, timeout: Any) -> Any:
            nonlocal mwrites
            if "/mwrite?" in str(url):
                mwrites += 1
                if mwrites == 7:
                    return orig_get("http://192.0.2.10/menu", timeout)
            return orig_get(url, timeout)

        with (
            patch.object(session, "get", side_effect=fail_final_mwrite),
            patch.object(entry.runtime_data, "async_request_refresh") as refresh,
            patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 2, 15, 30)),
            pytest.raises(HomeAssistantError),
        ):
            await _call(hass, "button", "press", button)
        refresh.assert_awaited_once()


async def test_filter_replaced(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Confirm a filter change by reading the live period and writing it back."""
    unit.load_raw({"holding": {7000: 12}})
    entry = await setup_entry()
    button = entity_id(hass, "button", entry, "filter_replaced_confirm")
    state = _state(hass, "button", entry, "filter_replaced_confirm")
    assert state.attributes["friendly_name"] == "Systemair SAVE Filter replaced"

    # Reads the live period (even if changed on the panel since the last poll).
    writes: list[WriteEvent] = []
    unit.on_write(writes.append)
    unit.holding[7000] = 9
    await _call(hass, "button", "press", button)
    assert [(e.address, e.values) for e in writes] == [(7000, [9])]

    # Replaced on 2026-12-18 at 12:00 on the unit's clock.
    await hass.config.async_set_time_zone("Europe/Tallinn")
    replaced = int(datetime(2026, 12, 18, 12, tzinfo=UTC).timestamp())
    replaced += TIMESTAMP_OFFSET
    unit.load_raw({"input": {7001: replaced & 0xFFFF, 7002: replaced >> 16}})
    writes.clear()
    with (
        patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 21, 12)),
        pytest.raises(ServiceValidationError, match="2026-12-25 12:00"),
    ):
        await _call(hass, "button", "press", button)
    assert not writes
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 25, 12, 1)):
        await _call(hass, "button", "press", button)
    assert [(e.address, e.values) for e in writes] == [(7000, [9])]

    # A day is enough once changing settings is allowed, including across DST spring-forward.
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    writes.clear()
    with (
        patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 19, 11)),
        pytest.raises(ServiceValidationError, match="2026-12-19 12:00"),
    ):
        await _call(hass, "button", "press", button)
    assert not writes
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 12, 19, 12, 1)):
        await _call(hass, "button", "press", button)
    assert [(e.address, e.values) for e in writes] == [(7000, [9])]

    # Spring-forward: 2026-03-28 03:30+02:00 + 24h is 2026-03-29 04:30+03:00 (not 03:30).
    dst_replaced = int(datetime(2026, 3, 28, 3, 30, tzinfo=UTC).timestamp())
    dst_replaced += TIMESTAMP_OFFSET
    unit.load_raw({"input": {7001: dst_replaced & 0xFFFF, 7002: dst_replaced >> 16}})
    with (
        patch.object(dt_util, "utcnow", return_value=_utc(2026, 3, 29, 4, 0)),
        pytest.raises(ServiceValidationError, match="2026-03-29 04:30"),
    ):
        await _call(hass, "button", "press", button)

    # A future timestamp (unit clock was previously ahead) does not lock out confirmation.
    writes.clear()
    with patch.object(dt_util, "utcnow", return_value=_utc(2026, 3, 27, 12, 0)):
        await _call(hass, "button", "press", button)
    assert [(e.address, e.values) for e in writes] == [(7000, [9])]

    unit.load_raw({"holding": {7000: 0}})
    with (
        patch.object(dt_util, "utcnow", return_value=_utc(2027, 1, 1)),
        pytest.raises(ServiceValidationError) as err,
    ):
        await _call(hass, "button", "press", button)
    assert err.value.translation_key == "rewrite_out_of_range"


async def test_flow_unit(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Keep sensor airflow units stable across changes/reloads while numbers adapt."""
    unit.load_raw({"input": {12202: 120}, "holding": {9000: 1, 12601: 15}})
    entry = await setup_entry(
        features=["vav_cav"],
        options=INSTALLER,
        enable=("sensor.supply_air_flow", "number.supply_flow_alarm"),
    )

    def flow() -> Any:
        return _state(hass, "sensor", entry, "supply_air_flow")

    def alarm() -> Any:
        return _state(hass, "number", entry, "supply_flow_alarm")

    # Initial registration already knows the flow unit and device class, and HR 9001
    # is read only once during startup (not duplicated by _async_read_initial_units).
    assert (
        sum(
            1
            for e in unit.read_events
            if e.register_type == "holding" and e.address <= 9000 < e.address + e.count
        )
        == 1
    )
    reg = er.async_get(hass).async_get(flow().entity_id)
    assert reg is not None
    assert reg.original_device_class == "volume_flow_rate"

    assert flow().state == "120"
    assert flow().attributes["unit_of_measurement"] == "m³/h"
    assert flow().attributes["device_class"] == "volume_flow_rate"
    assert alarm().attributes["unit_of_measurement"] == "m³/h"
    assert alarm().attributes["device_class"] == "volume_flow_rate"

    # Changing airflow_unit to L/s converts sensor readings into its stable m³/h unit
    # (preventing Recorder mismatch and reload unit flipping), while number adapts to L/s.
    unit.load_raw({"input": {12202: 50}, "holding": {9000: 0}})
    await entry.runtime_data.async_refresh()
    assert float(flow().state) == pytest.approx(180.0)
    assert flow().attributes["unit_of_measurement"] == "m³/h"
    assert alarm().attributes["unit_of_measurement"] == "L/s"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert float(flow().state) == pytest.approx(180.0)
    assert flow().attributes["unit_of_measurement"] == "m³/h"
    assert alarm().attributes["unit_of_measurement"] == "L/s"

    # A fresh entry whose unit starts in L/s registers suggested_unit="L/s" on first setup
    # and displays L/s once enabled and across reloads.
    ls_entry = await setup_entry(
        data={**TCP_DATA, "unit_id": 2},
        features=["vav_cav"],
        options=INSTALLER,
    )
    er.async_get(hass).async_update_entity(
        entity_id(hass, "sensor", ls_entry, "supply_air_flow"), disabled_by=None
    )
    await hass.config_entries.async_reload(ls_entry.entry_id)
    await hass.async_block_till_done()
    ls_flow = _state(hass, "sensor", ls_entry, "supply_air_flow")
    assert ls_flow.attributes["unit_of_measurement"] == "L/s"
    assert float(ls_flow.state) == pytest.approx(50.0)
    await hass.config_entries.async_reload(ls_entry.entry_id)
    await hass.async_block_till_done()
    ls_flow = _state(hass, "sensor", ls_entry, "supply_air_flow")
    assert ls_flow.attributes["unit_of_measurement"] == "L/s"
    assert float(ls_flow.state) == pytest.approx(50.0)

    # Older VAV/CAV firmware without undocumented register 9000 still sets up cleanly.
    unit.fail_read(
        9000, IllegalDataAddressError(message="No register"), register_type="holding"
    )
    legacy_entry = await setup_entry(
        data={**TCP_DATA, "unit_id": 3},
        features=["vav_cav"],
    )
    assert legacy_entry.runtime_data.initial_units == {}
    # A transport failure while reading register 9000 retries setup cleanly.
    unit.fail_read(9000, ModbusConnectionError("gone"), register_type="holding")
    retry_entry = await setup_entry(
        data={**TCP_DATA, "unit_id": 4},
        features=["vav_cav"],
    )
    assert retry_entry.state is ConfigEntryState.SETUP_RETRY
    unit.fail_read(9000, None, register_type="holding")

    # An unknown airflow_unit reports sensor as unknown without losing device class,
    # while number drops unit/device_class and restores user overrides when known again.
    unit.load_raw({"input": {12202: 120}, "holding": {9000: 7}})
    await entry.runtime_data.async_refresh()
    assert flow().state == STATE_UNKNOWN
    assert flow().attributes["unit_of_measurement"] == "m³/h"
    assert flow().attributes["device_class"] == "volume_flow_rate"
    assert "unit_of_measurement" not in alarm().attributes
    assert "device_class" not in alarm().attributes

    registry = er.async_get(hass)
    unit.load_raw({"holding": {9000: 1}})
    await entry.runtime_data.async_refresh()
    registry.async_update_entity_options(
        flow().entity_id, "sensor", {"unit_of_measurement": "ft³/min"}
    )
    registry.async_update_entity_options(
        alarm().entity_id, "number", {"unit_of_measurement": "ft³/min"}
    )
    await hass.async_block_till_done()
    assert flow().attributes["unit_of_measurement"] == "ft³/min"
    assert alarm().attributes["unit_of_measurement"] == "ft³/min"
    unit.load_raw({"holding": {9000: 7}})
    await entry.runtime_data.async_refresh()
    assert flow().state == STATE_UNKNOWN
    assert flow().attributes["unit_of_measurement"] == "ft³/min"
    assert "unit_of_measurement" not in alarm().attributes
    unit.load_raw({"holding": {9000: 1}})
    await entry.runtime_data.async_refresh()
    assert flow().attributes["unit_of_measurement"] == "ft³/min"
    assert alarm().attributes["unit_of_measurement"] == "ft³/min"

    # A standalone dynamic number without a registry entry handles unit changes safely.
    standalone = SystemairDynamicNumber(
        entry.runtime_data, entry.runtime_data.catalog.entities["supply_flow_alarm"]
    )
    entry.runtime_data.data["airflow_unit"] = 0
    with patch.object(standalone, "async_write_ha_state"):
        standalone._handle_coordinator_update()
    assert standalone.native_unit_of_measurement == "L/s"


async def test_unit_setup(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Set the unit up as its web interface does, with installer settings shown."""
    unit.load_raw(
        {
            "holding": {3001: 1, 11000: 7, 9020: 1, 17001: 10},
            "input": {23000: 65526},
        }
    )
    selects = {
        "heater_type": "electrical",
        "analog_input_1_function": "extra_controller",
        "modbus_baud_rate": "115200",
    }
    entry = await setup_entry(
        options=INSTALLER,
        enable=(
            *(f"select.{key}" for key in selects),
            "sensor.pressure_card_1_supply",
            "switch.modbus_termination",
        ),
    )
    for key, value in selects.items():
        assert _state(hass, "select", entry, key).state == value, key
    assert _state(hass, "sensor", entry, "pressure_card_1_supply").state == "-10"
    assert _state(hass, "switch", entry, "modbus_termination").state == STATE_ON
    assert (
        _state(hass, "select", entry, "analog_input_1_function").attributes[
            "friendly_name"
        ]
        == "Systemair SAVE Analog input 1 function"
    )
    heater = entity_id(hass, "select", entry, "heater_type")
    await _call(hass, "select", "select_option", heater, option="water")
    assert unit.holding[3001] == 2
    termination = entity_id(hass, "switch", entry, "modbus_termination")
    await _call(hass, "switch", "turn_off", termination)
    assert unit.holding[9020] == 0


async def test_web_interface_settings(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Change the settings otherwise only the web interface changes."""
    unit.load_raw({"holding": {9000: 1}})
    keys = {
        "number": (
            "configurable_input_1_off_delay",
            "outdoor_compensation_winter_start",
            "supply_fan_minimum_flow",
            "analog_output_1_manual_value",
        ),
        "switch": ("analog_output_1_manual",),
    }
    entry = await setup_entry(
        features=["configurable_inputs", "vav_cav"],
        options=INSTALLER,
        enable=tuple(
            f"{platform}.{key}" for platform, group in keys.items() for key in group
        ),
    )

    async def set_number(key: str, value: float) -> None:
        target = entity_id(hass, "number", entry, key)
        await _call(hass, "number", "set_value", target, value=value)

    # The web interface's register, not the one Systemair's register list gives.
    await set_number("configurable_input_1_off_delay", 30)
    assert unit.holding[1187] == 30
    await set_number("outdoor_compensation_winter_start", -12)
    assert unit.holding[1255] == 65416
    # Flow levels are set in the airflow unit, up to what it allows.
    flow = _state(hass, "number", entry, "supply_fan_minimum_flow")
    assert flow.attributes["unit_of_measurement"] == "m³/h"
    assert flow.attributes["max"] == 22360
    await set_number("supply_fan_minimum_flow", 150)
    assert unit.holding[1430] == 150
    unit.load_raw({"holding": {9000: 0}})
    await entry.runtime_data.async_refresh()
    flow = _state(hass, "number", entry, "supply_fan_minimum_flow")
    assert flow.attributes["unit_of_measurement"] == "L/s"
    assert flow.attributes["max"] == 6211
    # Forcing an output by hand.
    manual = entity_id(hass, "switch", entry, "analog_output_1_manual")
    await _call(hass, "switch", "turn_on", manual)
    assert unit.holding[13500] == 1
    await set_number("analog_output_1_manual_value", 4.5)
    assert unit.holding[13700] == 45


async def test_sensor_corrections(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Correct sensors within the web interface's limits."""
    # Analog input 1 reads 0.5 °C low; universal input 1 starts inactive (factory 0).
    unit.load_raw({"holding": {11020: 65531, 11200: 0, 11220: 65534}})
    entry = await setup_entry(
        options=INSTALLER,
        enable=(
            "number.analog_input_1_correction",
            "number.internal_humidity_correction",
            "number.universal_analog_input_1_correction",
            "number.free_cooling_outdoor_high_limit",
        ),
    )

    def universal() -> Any:
        return _state(hass, "number", entry, "universal_analog_input_1_correction")

    # Factory default function 0 starts unavailable with no unit or device class.
    assert universal().state == STATE_UNAVAILABLE
    assert "unit_of_measurement" not in universal().attributes
    assert "device_class" not in universal().attributes

    analog = _state(hass, "number", entry, "analog_input_1_correction")
    assert analog.state == "-0.5"
    assert analog.attributes["unit_of_measurement"] == "°C"
    assert analog.attributes["device_class"] == "temperature_delta"
    assert (analog.attributes["min"], analog.attributes["max"]) == (-10, 10)
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "analog_input_1_correction"),
        value=-1.2,
    )
    assert unit.holding[11020] == 65524

    # Temperature auto-converts under US Customary (°F); temperature_delta converts on unit option.
    hass.config.units = US_CUSTOMARY_SYSTEM
    analog_id = entity_id(hass, "number", entry, "analog_input_1_correction")
    er.async_get(hass).async_update_entity_options(
        analog_id, "number", {"unit_of_measurement": "°F"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    high_limit = _state(hass, "number", entry, "free_cooling_outdoor_high_limit")
    assert high_limit.attributes["unit_of_measurement"] == "°F"
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "free_cooling_outdoor_high_limit"),
        value=68.0,
    )
    assert unit.holding[4102] == 200
    analog_f = _state(hass, "number", entry, "analog_input_1_correction")
    assert analog_f.attributes["unit_of_measurement"] == "°F"
    await _call(hass, "number", "set_value", analog_id, value=-1.8)
    assert unit.holding[11020] == 65526

    humidity = entity_id(hass, "number", entry, "internal_humidity_correction")
    await _call(hass, "number", "set_value", humidity, value=-3)
    assert unit.holding[11502] == 65533
    with pytest.raises(ServiceValidationError):
        await _call(hass, "number", "set_value", humidity, value=10)

    # Switch universal input 1 to humidity, then CO2, then another function.
    unit.load_raw({"holding": {11200: 1}})
    await entry.runtime_data.async_refresh()
    assert universal().state == "-2.0"
    assert universal().attributes["unit_of_measurement"] == "%"
    assert (universal().attributes["min"], universal().attributes["max"]) == (-9, 9)
    # A CO2 sensor is corrected in ppm, over a wider range.
    unit.load_raw({"holding": {11200: 2}})
    await entry.runtime_data.async_refresh()
    assert universal().attributes["unit_of_measurement"] == "ppm"
    assert universal().attributes["max"] == 99
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "universal_analog_input_1_correction"),
        value=-50,
    )
    assert unit.holding[11220] == 65486
    # Other functions have no correction.
    unit.load_raw({"holding": {11200: 3}})
    await entry.runtime_data.async_refresh()
    assert universal().state == STATE_UNAVAILABLE


async def test_alarm_history(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Name a logged alarm and when it happened, tolerating invalid dates."""
    await hass.config.async_set_time_zone("Europe/Tallinn")
    unit.load_raw(
        {
            "input": {
                15700: 20,
                15701: 3,
                15703: 2026,
                15704: 12,
                15705: 1,
                15706: 8,
                # Slot 3 has a non-zero year but invalid month 0.
                15720: 20,
                15721: 1,
                15723: 2026,
                15724: 0,
            }
        }
    )
    entry = await setup_entry(features=["alarm_history"])
    log = _state(hass, "sensor", entry, "alarm_log_1")
    assert log.state == "filter"
    assert log.attributes["status"] == "acknowledged"
    assert log.attributes["occurred"] == "2026-12-01T08:00:00+02:00"
    empty = _state(hass, "sensor", entry, "alarm_log_2")
    assert empty.state == STATE_UNKNOWN
    assert "status" not in empty.attributes
    invalid = _state(hass, "sensor", entry, "alarm_log_3")
    assert invalid.attributes["status"] == "active"
    assert invalid.attributes["occurred"] is None


async def test_heat_recovery_efficiency(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Calculate the efficiency while it is meaningful."""
    # Full heater demand, but ECO mode keeps the heater off.
    unit.load_raw({"input": {2113: 100, 3102: 0}})
    entry = await setup_entry(
        features=["heater", "cooler", "change_over", "exhaust_sensor"]
    )

    def efficiency() -> tuple[str, str]:
        return (
            _state(hass, "sensor", entry, "heat_recovery_efficiency_supply").state,
            _state(hass, "sensor", entry, "heat_recovery_efficiency_exhaust").state,
        )

    # Outdoor -2.0 °C, supply 18.0 °C, extract 21.5 °C, exhaust 6.0 °C.
    assert efficiency() == ("85.1", "66.0")
    # The heater, cooler, or change-over coil suppresses supply efficiency only.
    unit.load_raw({"input": {3102: 1}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == (STATE_UNKNOWN, "66.0")
    unit.load_raw({"input": {3102: 0, 3100: 1}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == (STATE_UNKNOWN, "66.0")
    unit.load_raw({"input": {3100: 0, 14305: 25}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == (STATE_UNKNOWN, "66.0")
    # Exhaust air colder than outdoor air clamps to 100%; supply colder clamps to 0%.
    unit.load_raw({"input": {14305: 0, 12106: 65506, 12102: 65506}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == ("0.0", "100.0")
    # Summer cooling recovery: outdoor 30.0 °C, extract 22.0 °C, supply 24.0 °C, exhaust 28.0 °C.
    unit.load_raw({"input": {12101: 300, 12543: 220, 12102: 240, 12106: 280}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == ("75.0", "75.0")
    # Extract and outdoor air too close to tell.
    unit.load_raw({"input": {12101: 200, 12543: 210}})
    await entry.runtime_data.async_refresh()
    assert efficiency() == (STATE_UNKNOWN, STATE_UNKNOWN)


async def test_climate(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Set the temperature and the user mode."""
    entry = await setup_entry(options=WRITABLE)
    climate = entity_id(hass, "climate", entry, "climate")
    state = hass.states.get(climate)
    assert state is not None
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["target_temp_step"] == 0.5
    assert state.attributes["current_temperature"] == 18.0
    assert state.attributes["preset_mode"] == "manual"
    assert state.attributes["hvac_action"] == HVACAction.HEATING

    await _call(hass, "climate", "set_temperature", climate, temperature=22.5)
    assert unit.holding[2000] == 225
    # Under Fahrenheit, climate steps by 1 °F and quantizes the optimistic °C setpoint.
    hass.config.units = US_CUSTOMARY_SYSTEM
    await entry.runtime_data.async_refresh()
    await _call(hass, "climate", "set_temperature", climate, temperature=70)
    assert unit.holding[2000] == 211
    assert entry.runtime_data.data["temperature_setpoint"] == 21.1
    f_state = hass.states.get(climate)
    assert f_state is not None
    assert f_state.attributes["target_temp_step"] == 1.0
    await _call(
        hass, "climate", "set_temperature", climate, temperature=68, hvac_mode="off"
    )
    assert unit.holding[2000] == 200
    assert unit.holding[1130] == 0

    # Combined set_temperature + hvac_mode fails atomically without partial writes.
    hass.config_entries.async_update_entry(entry, options={})
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            "climate",
            "set_temperature",
            climate,
            temperature=70,
            hvac_mode="fan_only",
        )
    assert err.value.translation_key == "writes_disabled"
    assert unit.holding[1130] == 0
    assert unit.holding[2000] == 200
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    unit.load_raw({"holding": {1130: 3, 1352: 0}})
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError):
        await _call(
            hass, "climate", "set_temperature", climate, temperature=70, hvac_mode="off"
        )
    assert unit.holding[2000] == 200
    unit.load_raw({"holding": {1352: 1}})
    await entry.runtime_data.async_refresh()
    # When writes are already allowed, requesting auto skips an extra user_mode read.
    unit.read_events.clear()
    await _call(hass, "climate", "set_preset_mode", climate, preset_mode="auto")
    assert unit.holding[1161] == 1
    assert not unit.read_events
    await _call(hass, "climate", "set_preset_mode", climate, preset_mode="away")
    assert unit.holding[1161] == 6
    # Rapid follow-up without polling sees optimistic user_mode=away and switches back to manual.
    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="high")
    assert unit.holding[1161] == 2
    assert unit.holding[1130] == 4
    # Rapid Auto -> turn_off -> turn_on works immediately without waiting for a poll.
    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="auto")
    assert unit.holding[1161] == 1
    await _call(hass, "climate", "turn_off", climate)
    assert unit.holding[1130] == 0
    await _call(hass, "climate", "set_hvac_mode", climate, hvac_mode="fan_only")
    assert unit.holding[1130] == 3

    unit.load_raw({"input": {1160: 7, 1350: 0}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(climate)
    assert state is not None
    assert state.attributes["preset_mode"] is None
    assert state.attributes["hvac_action"] == HVACAction.OFF


async def test_presets_without_writes(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Request temporary modes, and leave them, without changing settings allowed."""
    entry = await setup_entry()
    climate = entity_id(hass, "climate", entry, "climate")

    async def preset(mode: str) -> None:
        await _call(hass, "climate", "set_preset_mode", climate, preset_mode=mode)

    # From manual mode, a temporary mode is not stored.
    await preset("away")
    assert unit.holding[1161] == 6
    # Back to auto or manual mode from a temporary mode is not stored either; the
    # current mode is read anew, not taken from the last poll.
    unit.load_raw({"input": {1160: 5}})
    await preset("auto")
    assert unit.holding[1161] == 1
    unit.load_raw({"input": {1160: 2}})
    await preset("manual")
    assert unit.holding[1161] == 2

    # Switching between auto and manual mode is stored.
    unit.load_raw({"holding": {1161: 0}, "input": {1160: 1}})
    for mode in ("auto", "manual"):
        with pytest.raises(ServiceValidationError) as err:
            await preset(mode)
        assert err.value.translation_key == "writes_disabled"
    unit.load_raw({"input": {1160: 0}})
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError):
        await preset("manual")
    assert unit.holding[1161] == 0
    # A temporary mode is still fine from auto mode.
    await preset("crowded")
    assert unit.holding[1161] == 3

    # Choosing fan mode auto in manual mode switches to auto mode.
    unit.load_raw({"input": {1160: 1}})
    await entry.runtime_data.async_refresh()
    with pytest.raises(ServiceValidationError):
        await _call(hass, "climate", "set_fan_mode", climate, fan_mode="auto")
    assert unit.holding[1161] == 3

    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    await preset("auto")
    assert unit.holding[1161] == 1


async def test_climate_fan(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Set the fan speed and stop the fans from the climate entity."""
    entry = await setup_entry(options=WRITABLE)
    climate = entity_id(hass, "climate", entry, "climate")

    def state() -> Any:
        current = hass.states.get(climate)
        assert current is not None
        return current

    assert state().state == "fan_only"
    assert state().attributes["fan_mode"] == "normal"
    assert state().attributes["fan_modes"] == ["auto", "low", "normal", "high"]
    assert state().attributes["hvac_modes"] == ["fan_only", "off"]
    assert state().attributes["supported_features"] & ClimateEntityFeature.TURN_OFF

    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="high")
    assert unit.holding[1130] == 4
    await _call(hass, "climate", "turn_off", climate)
    assert unit.holding[1130] == 0
    await entry.runtime_data.async_refresh()
    assert state().state == "off"
    assert state().attributes["fan_mode"] is None
    await _call(hass, "climate", "turn_on", climate)
    assert unit.holding[1130] == 3
    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="auto")
    assert unit.holding[1161] == 1

    # Without a manual stop the climate cannot be turned off, but keeps OFF while already stopped.
    unit.load_raw({"holding": {1130: 0, 1352: 0}, "input": {1160: 1}})
    await entry.runtime_data.async_refresh()
    assert state().state == "off"
    assert state().attributes["hvac_modes"] == ["fan_only", "off"]
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "climate", "set_hvac_mode", climate, hvac_mode="off")
    assert err.value.translation_key == "fan_stop_not_allowed"
    unit.load_raw({"holding": {1130: 3, 1352: 0}})
    await entry.runtime_data.async_refresh()
    assert state().state == "fan_only"
    assert state().attributes["hvac_modes"] == ["fan_only"]
    assert not (
        state().attributes["supported_features"] & ClimateEntityFeature.TURN_OFF
    )
    with pytest.raises(ServiceValidationError):
        await _call(hass, "climate", "set_hvac_mode", climate, hvac_mode="off")
    with pytest.raises(ServiceNotSupported):
        await _call(hass, "climate", "turn_off", climate)
    assert unit.holding[1130] == 3

    # Turning on when already running leaves the manual fan speed alone.
    unit.holding[1130] = 4
    await _call(hass, "climate", "set_hvac_mode", climate, hvac_mode="fan_only")
    assert unit.holding[1130] == 4

    # Another user mode sets the speed, writing manual_fan_level before user_mode_request.
    unit.load_raw({"input": {1160: 0}, "holding": {1161: 0}})
    await entry.runtime_data.async_refresh()
    assert state().attributes["fan_mode"] == "auto"
    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="auto")
    assert unit.holding[1161] == 0
    writes: list[WriteEvent] = []
    unsub_writes = unit.on_write(writes.append)
    await _call(hass, "climate", "set_fan_mode", climate, fan_mode="low")
    unsub_writes()
    assert [(e.address, e.values) for e in writes] == [(1130, [2]), (1161, [2])]
    assert unit.holding[1161] == 2
    assert unit.holding[1130] == 2


async def test_climate_activity(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Report cooling, plain ventilation and the controlled temperature."""
    unit.load_raw({"input": {3102: 0}, "holding": {2030: 2}})
    entry = await setup_entry(options={"installer": True})
    climate = entity_id(hass, "climate", entry, "climate")
    state = hass.states.get(climate)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.FAN
    assert state.attributes["current_temperature"] == 21.5
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "features": ["cooler"]}
    )
    unit.load_raw({"input": {3100: 1}})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(climate)
    assert state is not None
    assert state.attributes["hvac_action"] == HVACAction.COOLING


async def test_fan(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Run the fans at a manual speed and stop them when allowed."""
    entry = await setup_entry(options=WRITABLE)
    fan = entity_id(hass, "fan", entry, "fan")
    state = hass.states.get(fan)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes["percentage"] == 66
    assert state.attributes["supported_features"] & FanEntityFeature.TURN_OFF

    await _call(hass, "fan", "set_percentage", fan, percentage=100)
    assert unit.holding[1130] == 4
    # turn_on() without percentage leaves already-running fans alone.
    await _call(hass, "fan", "turn_on", fan)
    assert unit.holding[1130] == 4
    # turn_on(percentage=0) stops the fans; immediate turn_on() restarts them at normal.
    await _call(hass, "fan", "turn_on", fan, percentage=0)
    assert unit.holding[1130] == 0
    await _call(hass, "fan", "turn_on", fan)
    assert unit.holding[1130] == 3
    await _call(hass, "fan", "turn_off", fan)
    assert unit.holding[1130] == 0
    await entry.runtime_data.async_refresh()
    state = hass.states.get(fan)
    assert state is not None
    assert state.attributes["percentage"] == 0

    unit.load_raw({"input": {1160: 0, 1350: 1}, "holding": {1161: 0, 1352: 0}})
    await entry.runtime_data.async_refresh()
    state = hass.states.get(fan)
    assert state is not None
    assert state.attributes["percentage"] is None
    assert not (state.attributes["supported_features"] & FanEntityFeature.TURN_OFF)
    # Already running in Auto: turn_on() is a no-op even when writes are disabled.
    hass.config_entries.async_update_entry(entry, options={})
    await _call(hass, "fan", "turn_on", fan)
    assert unit.holding[1161] == 0
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    # Stopped while in Auto (fans_running == 0): turn_on() starts at manual normal.
    unit.load_raw({"input": {1350: 0}})
    await entry.runtime_data.async_refresh()
    await _call(hass, "fan", "turn_on", fan)
    assert unit.holding[1161] == 2
    assert unit.holding[1130] == 3
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "fan", "set_percentage", fan, percentage=0)
    assert err.value.translation_key == "fan_stop_not_allowed"
    unit.load_raw({"input": {1160: 0}, "holding": {1161: 0}})
    await entry.runtime_data.async_refresh()
    fan_writes: list[WriteEvent] = []
    unsub_fan = unit.on_write(fan_writes.append)
    await _call(hass, "fan", "set_percentage", fan, percentage=30)
    unsub_fan()
    assert [(e.address, e.values) for e in fan_writes] == [(1130, [2]), (1161, [2])]
    assert unit.holding[1161] == 2
    assert unit.holding[1130] == 2


async def test_settings(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Change numbers, selects, switches, times and send commands."""
    entry = await setup_entry(
        options=INSTALLER,
        enable=(
            "number.eco_offset",
            "number.away_duration",
            "select.refresh_supply_level",
            "time.free_cooling_start",
        ),
    )
    number = entity_id(hass, "number", entry, "eco_offset")
    eco_state = _state(hass, "number", entry, "eco_offset")
    assert eco_state.attributes["mode"] == "box"
    assert eco_state.attributes["device_class"] == "temperature_delta"
    await _call(hass, "number", "set_value", number, value=2.5)
    assert unit.holding[2503] == 25
    # Whole-unit numbers round converted floats instead of truncating them.
    await _call(
        hass,
        "number",
        "set_value",
        entity_id(hass, "number", entry, "away_duration"),
        value=11.999999999999998,
    )
    assert unit.holding[1101] == 12

    select = entity_id(hass, "select", entry, "refresh_supply_level")
    assert _state(hass, "select", entry, "refresh_supply_level").state == "high"
    await _call(hass, "select", "select_option", select, option="maximum")
    assert unit.holding[1136] == 5

    switch = entity_id(hass, "switch", entry, "eco_mode")
    assert _state(hass, "switch", entry, "eco_mode").state == STATE_ON
    await _call(hass, "switch", "turn_off", switch)
    assert unit.holding[2504] == 0
    await _call(hass, "switch", "turn_on", switch)
    assert unit.holding[2504] == 1

    time = entity_id(hass, "time", entry, "free_cooling_start")
    assert _state(hass, "time", entry, "free_cooling_start").state == "00:00:00"
    time_writes: list[WriteEvent] = []
    unsub_time = unit.on_write(time_writes.append)
    await _call(hass, "time", "set_value", time, time="22:30:00")
    unsub_time()
    assert [(e.function_code, e.address, e.values) for e in time_writes] == [
        (0x10, 4105, [22, 30])
    ]
    assert _state(hass, "time", entry, "free_cooling_start").state == "22:30:00"
    assert (unit.holding[4105], unit.holding[4106]) == (22, 30)
    # Missing minute transitions a known time to unknown; invalid hour does the same.
    await entry.runtime_data.async_refresh()
    assert _state(hass, "time", entry, "free_cooling_start").state == "22:30:00"
    entry.runtime_data.async_set_updated_data(
        {
            **entry.runtime_data.data,
            "free_cooling_start": 22,
            "free_cooling_start.minute": None,
        }
    )
    assert _state(hass, "time", entry, "free_cooling_start").state == STATE_UNKNOWN
    await entry.runtime_data.async_refresh()
    assert _state(hass, "time", entry, "free_cooling_start").state == "22:30:00"
    unit.load_raw({"holding": {4105: 25}})
    await entry.runtime_data.async_refresh()
    assert _state(hass, "time", entry, "free_cooling_start").state == STATE_UNKNOWN

    await _call(
        hass, "button", "press", entity_id(hass, "button", entry, "clear_alarms")
    )
    assert unit.holding[15904] == 1

    # Direct native_value access when raw register is missing returns None safely.
    coordinator = entry.runtime_data
    num_entity = SystemairNumber(
        coordinator, coordinator.catalog.entities["eco_offset"]
    )
    time_entity = SystemairTime(
        coordinator, coordinator.catalog.entities["free_cooling_start"]
    )
    coordinator.data = {}
    assert num_entity.native_value is None
    assert time_entity.native_value is None

    # Over SAVE Connect 2 HTTP, time.set_value writes hour and minute via /mwrite.
    session = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=REGISTERS["input"] | REGISTERS["holding"] | {4105: 0, 4106: 0},
    )
    with patch(
        "custom_components.systemair_save.connection.async_get_clientsession",
        return_value=session,
    ):
        http_entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            options=INSTALLER,
            unique_id="00:11:22:33:44:88",
            enable=("time.free_cooling_start",),
        )
        http_time = entity_id(hass, "time", http_entry, "free_cooling_start")
        await _call(hass, "time", "set_value", http_time, time="21:45:00")
        assert session.writes == [{"4105": 21}, {"4106": 45}]
        assert _state(hass, "time", http_entry, "free_cooling_start").state == (
            "21:45:00"
        )


async def test_filter_kit(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Offer the filter kits the unit describes, and describe the selected one."""
    unit.load_raw(FILTER_KITS)
    entry = await setup_entry(enable=("select.filter_kit",))
    kit = _state(hass, "select", entry, "filter_kit")
    assert kit.state == "BF VTR 500 STD kit (25315)"
    assert kit.attributes["options"] == [
        "BF VTR 500 STD kit (25315)",
        "BF VTR 500 OPT kit 2 (317698)",
        "BF VTR 500 OPT kit 1 (317697)",
    ]
    assert (
        kit.attributes["item_number"],
        kit.attributes["supply_filter"],
        kit.attributes["extract_filter"],
    ) == ("25315", "F7/ePM1 60%", "M5/ePM10 60%")

    # A setting in the unit's memory, changed only once allowed (without reload).
    select = entity_id(hass, "select", entry, "filter_kit")
    option = "BF VTR 500 OPT kit 1 (317697)"
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, "select", "select_option", select, option=option)
    assert err.value.translation_key == "writes_disabled"
    assert unit.holding[7007] == 1
    hass.config_entries.async_update_entry(entry, options=WRITABLE)
    await _call(hass, "select", "select_option", select, option=option)
    assert unit.holding[7007] == 5
    await entry.runtime_data.async_refresh()
    kit = _state(hass, "select", entry, "filter_kit")
    assert kit.state == option
    assert kit.attributes["supply_filter"] == "F8/ePM1 70%"

    # A kit the unit does not describe.
    unit.load_raw({"holding": {7007: 0}})
    await entry.runtime_data.async_refresh()
    kit = _state(hass, "select", entry, "filter_kit")
    assert kit.state == STATE_UNKNOWN
    assert kit.attributes["item_number"] is None


async def test_kit_options_disambiguation() -> None:
    """Fall back cleanly for nameless or duplicate filter kits."""
    assert kit_options(
        {
            1: FilterKit(
                item_number="", name="Std", supply_filter="", extract_filter=""
            ),
            2: FilterKit(
                item_number="", name="Std", supply_filter="", extract_filter=""
            ),
            3: FilterKit(
                item_number="99", name="", supply_filter="", extract_filter=""
            ),
            4: FilterKit(item_number="", name="", supply_filter="", extract_filter=""),
        }
    ) == {1: "Std", 2: "Std (2)", 3: "99", 4: "Kit 4"}


async def test_no_filter_kits(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Leave out filter_kit without kits, and skip kit texts while it stays disabled."""
    entry = await setup_entry()
    assert not er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{entry.entry_id}_filter_kit"
    )

    # With kits present but select.filter_kit disabled, setup registers it without
    # reading 80-word text blocks or persisting placeholder options.
    unit.load_raw(FILTER_KITS)
    unit.read_events.clear()
    with_kits = await setup_entry()
    kit_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{with_kits.entry_id}_filter_kit"
    )
    assert kit_id is not None
    reg_entry = er.async_get(hass).async_get(kit_id)
    assert reg_entry is not None
    assert reg_entry.capabilities == {"options": []}
    assert not any(event.count == 80 for event in unit.read_events)

    # Enabling select.filter_kit and reloading loads the full kit options cleanly.
    er.async_get(hass).async_update_entity(kit_id, disabled_by=None)
    await hass.config_entries.async_reload(with_kits.entry_id)
    await hass.async_block_till_done()
    kit_state = hass.states.get(kit_id)
    assert kit_state is not None
    assert kit_state.state == "BF VTR 500 STD kit (25315)"
    assert len(kit_state.attributes["options"]) == 3

    # An active slot flag with unreadable text registers does not create select.filter_kit.
    unit.load_raw({"input": {7100: 1, 7400: 0, 7500: 0}})
    unit.fail_read(
        7110, IllegalDataAddressError(message="No register"), register_type="input"
    )
    broken_kits = await setup_entry(data={**TCP_DATA, "unit_id": 2})
    assert not er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{broken_kits.entry_id}_filter_kit"
    )


async def test_names(hass: HomeAssistant, setup_entry: SetUp) -> None:
    """Name entities after the device and their translated names."""
    entry = await setup_entry(enable=("sensor.universal_analog_input_2",))
    names = {
        ("climate", "climate"): "Systemair SAVE",
        ("fan", "fan"): "Systemair SAVE Ventilation",
        ("sensor", "outdoor_air_temperature"): "Systemair SAVE Outdoor air temperature",
        ("sensor", "universal_analog_input_2"): (
            "Systemair SAVE Universal analog input 2"
        ),
    }
    for (platform, key), name in names.items():
        assert _state(hass, platform, entry, key).attributes["friendly_name"] == name
