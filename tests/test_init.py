"""Test setup, polling, writes and unloading."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from typing import Any, Literal
from unittest.mock import patch

from aiohttp import ClientError
from modbus_connection import (
    GatewayTargetError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusSerialParams,
    ModbusTcpParams,
    ModbusTimeoutError,
)
from modbus_connection.mock import MockModbusUnit, ReadEvent
import pytest

from custom_components.systemair_save.connection import modbus_params
from custom_components.systemair_save.const import (
    CONF_ALLOW_WRITES,
    CONF_BAUDRATE,
    CONF_EXCHANGER,
    CONF_EXTRA_CONTROLLER,
    CONF_FEATURES,
    CONF_PARITY,
    CONF_TRANSPORT,
    CONF_UNIT_ID,
    DOMAIN,
    TRANSPORT_HTTP,
    TRANSPORT_SERIAL,
)
from custom_components.systemair_save.coordinator import POLL_TIME, _update_failed
from custom_components.systemair_save.diagnostics import (
    async_get_config_entry_diagnostics,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_DEVICE, EVENT_STATE_REPORTED, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util
from tests.conftest import (
    IDENTITY,
    REGISTERS,
    TCP_DATA,
    FakeSaveConnectSession,
    SetUp,
    entity_id,
    make_entry,
)

pytestmark = pytest.mark.asyncio


def _covers(events: list[ReadEvent], register_type: str, address: int) -> bool:
    """Return whether any Modbus read event covered ``(register_type, address)``."""
    return any(
        e.register_type == register_type and e.address <= address < e.address + e.count
        for e in events
    )


async def test_setup_reads_enabled_registers_only(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Poll enabled registers once during setup, bridging gaps without reading disabled blocks."""
    entry = await setup_entry()
    assert entry.state is ConfigEntryState.LOADED

    temperature = hass.states.get(
        entity_id(hass, "sensor", entry, "outdoor_air_temperature")
    )
    assert temperature is not None
    assert float(temperature.state) == -2.0
    assert _covers(unit.read_events, "input", 12101)
    # Single startup poll: user_mode is read once, not twice.
    assert (
        sum(
            1
            for event in unit.read_events
            if event.register_type == "input"
            and event.address <= 1160 < event.address + event.count
        )
        == 1
    )
    # Live poll bridges moderate gaps (12 requests instead of 16 on default config).
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert len(unit.read_events) == 12
    assert "exhaust_air_temperature" not in entry.runtime_data.data
    # Unbridged disabled blocks and on-press buttons are never polled.
    assert not _covers(unit.read_events, "input", 15001)
    assert not _covers(unit.read_events, "input", 6020)
    assert not _covers(unit.read_events, "holding", 15904)
    assert not _covers(unit.read_events, "holding", 7000)
    assert not _covers(unit.read_events, "input", 7001)

    # A genuinely missing register in an unbridged block fails immediately without
    # retrying or disabling gap bridging (e.g. sensor.uptime on older firmware).
    unit.fail_read(
        12543, IllegalDataAddressError(message="missing"), register_type="input"
    )
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert type(entry.runtime_data.last_exception) is UpdateFailed
    # Stopped at the failing unbridged block without running a 16-read unbridged retry.
    assert len(unit.read_events) <= 12
    unit.fail_read(12543, None, register_type="input")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    # Recovery poll reads 12 bridged live blocks + 1 slow block (filter_remaining_time).
    assert _covers(unit.read_events, "input", 12110)
    assert len([e for e in unit.read_events if e.address != 7004]) == 12

    # A genuinely missing subscribed register inside a bridged block retries once,
    # propagates the error, and does NOT permanently disable gap bridging.
    unit.fail_read(
        12135, IllegalDataAddressError(message="missing"), register_type="input"
    )
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert type(entry.runtime_data.last_exception) is UpdateFailed
    unit.fail_read(12135, None, register_type="input")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert _covers(unit.read_events, "input", 12110)
    assert len([e for e in unit.read_events if e.address != 7004]) == 12

    # Gap-bridging fallback on live polls drops permanently to max_gap=1 on 0x02.
    unit.fail_read(12110, IllegalDataAddressError(message="gap"), register_type="input")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert not _covers(unit.read_events, "input", 12110)
    assert len(unit.read_events) == 16
    unit.fail_read(12110, None, register_type="input")

    # Disabling composite entities prevents polling their registers on startup.
    registry = er.async_get(hass)
    for platform in ("climate", "fan"):
        registry.async_update_entity(
            entity_id(hass, platform, entry, platform),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    unit.read_events.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not _covers(unit.read_events, "holding", 1130)
    assert not _covers(unit.read_events, "holding", 2000)

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    assert device.manufacturer == "Systemair"
    assert device.model == "SAVE"

    # When new entities are disabled by preference, startup polls only the probe
    # while still reading initial_units so flow sensors preserve the unit's airflow unit.
    unit.load_raw({"input": {12202: 50}, "holding": {9000: 0}})
    disabled_entry = make_entry(
        {**TCP_DATA, CONF_UNIT_ID: 2, CONF_FEATURES: ["heater", "vav_cav"]},
        pref_disable_new_entities=True,
    )
    unit.read_events.clear()
    await hass.config_entries.async_add(disabled_entry)
    await hass.async_block_till_done()
    assert not _covers(unit.read_events, "input", 12101)
    assert _covers(unit.read_events, "input", 1160)
    assert disabled_entry.runtime_data.initial_units == {"airflow_unit": 0}
    # A poll whose only changed key has zero listeners exits cleanly without dispatching.
    unit.load_raw({"input": {1160: 0}})
    await disabled_entry.runtime_data.async_refresh()
    unit.load_raw({"input": {1160: 1}})
    # Enabling supply_air_flow later keeps the L/s unit captured on initial registration.
    registry.async_update_entity(
        entity_id(hass, "sensor", disabled_entry, "supply_air_flow"), disabled_by=None
    )
    await hass.config_entries.async_reload(disabled_entry.entry_id)
    await hass.async_block_till_done()
    flow = hass.states.get(entity_id(hass, "sensor", disabled_entry, "supply_air_flow"))
    assert flow is not None
    assert flow.attributes["unit_of_measurement"] == "L/s"
    assert float(flow.state) == pytest.approx(50.0)


async def test_modbus_describes_the_unit(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Read the model, serial number and versions over Modbus."""
    unit.load_raw(IDENTITY)
    entry = await setup_entry()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, entry.entry_id), entry.entry_id
    )
    assert device is not None
    assert (device.model, device.model_id) == ("SAVE VTR 500", None)
    assert device.serial_number == "488831/1009511491-023/20250717"
    assert device.sw_version == "1.24.0 (HMI 1.24.0, HMI STM 1.24.0, resources 1.12.0)"
    assert device.hw_version == "8705"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["unit_version"]["MB Model"] == "SAVE VTR 500"
    assert diagnostics["unit_version"]["System Serial Number"] == "**REDACTED**"


async def test_features_select_entities(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Skip hardware that is not installed, and installer settings unless shown."""
    entry = await setup_entry()
    registry = er.async_get(hass)
    unique_ids = {
        item.unique_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    prefix = f"{entry.entry_id}_"
    assert f"{prefix}heater_demand" in unique_ids
    assert f"{prefix}cooler_demand" not in unique_ids
    assert f"{prefix}extra_controller_temperature" not in unique_ids
    assert f"{prefix}defrosting_mode" not in unique_ids
    assert f"{prefix}fan_regulation_type" not in unique_ids
    # What the unit's panel lets users change, against its Service menu.
    assert f"{prefix}eco_mode" in unique_ids
    assert f"{prefix}filter_period" in unique_ids
    assert f"{prefix}daylight_saving_time" in unique_ids
    assert f"{prefix}moisture_transfer" not in unique_ids
    assert f"{prefix}eco_offset" not in unique_ids
    assert f"{prefix}away_duration" not in unique_ids
    assert f"{prefix}refresh_supply_level" not in unique_ids
    assert f"{prefix}analog_input_1_correction" not in unique_ids

    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_EXTRA_CONTROLLER: "preheater"},
        options={"installer": True},
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get_entity_id(
        "select", DOMAIN, f"{prefix}fan_regulation_type"
    )
    assert registry.async_get_entity_id("switch", DOMAIN, f"{prefix}moisture_transfer")
    assert registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}extra_controller_temperature"
    )
    assert registry.async_get_entity_id(
        "switch", DOMAIN, f"{prefix}preheater_high_outdoor_cutoff"
    )

    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_EXTRA_CONTROLLER: "none"},
        options={},
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not registry.async_get_entity_id(
        "select", DOMAIN, f"{prefix}fan_regulation_type"
    )
    assert not registry.async_get_entity_id(
        "sensor", DOMAIN, f"{prefix}extra_controller_temperature"
    )


async def test_alarms_name_the_raised_alarms(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Read the alarm statuses only while the unit counts active alarms."""
    unit.load_raw({"input": {15905: 2, 15900: 1, 15141: 1, 15543: 3, 15001: 2}})
    entry = await setup_entry(enable=("binary_sensor.alarm_type_c",))

    alarms = hass.states.get(entity_id(hass, "sensor", entry, "alarms"))
    assert alarms is not None
    assert alarms.state == "filter"
    assert alarms.attributes["active_alarms"] == ["filter", "filter_warning"]
    assert alarms.attributes["count"] == 2
    assert {"none", "filter", "supply_fan_control", "other"} <= set(
        alarms.attributes["options"]
    )
    type_c = hass.states.get(entity_id(hass, "binary_sensor", entry, "alarm_type_c"))
    assert type_c is not None
    assert type_c.attributes["active_alarms"] == ["filter", "filter_warning"]

    # A type A alarm is more serious than type C ones, whatever the catalog order.
    unit.load_raw({"input": {15905: 3, 15001: 1}})
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(entity_id(hass, "sensor", entry, "alarms"))
    assert alarms is not None
    assert alarms.state == "supply_fan_control"
    assert alarms.attributes["active_alarms"] == [
        "supply_fan_control",
        "filter",
        "filter_warning",
    ]
    assert alarms.attributes["count"] == 3

    # Counted alarms that no listed status raises.
    unit.load_raw({"input": {15905: 1, 15001: 0, 15141: 0, 15543: 0}})
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(entity_id(hass, "sensor", entry, "alarms"))
    assert alarms is not None
    assert alarms.state == "other"
    assert alarms.attributes["active_alarms"] == []
    assert alarms.attributes["count"] == 1

    unit.load_raw({"input": {15905: 0}})
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(entity_id(hass, "sensor", entry, "alarms"))
    assert alarms is not None
    assert alarms.state == "none"
    assert alarms.attributes["active_alarms"] == []
    assert alarms.attributes["count"] == 0

    # alarm_type_* entities alone still read active alarms when sensor.alarms is disabled.
    unit.load_raw({"input": {15905: 1, 15900: 1, 15001: 1}})
    er.async_get(hass).async_update_entity(
        entity_id(hass, "sensor", entry, "alarms"),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    er.async_get(hass).async_update_entity(
        entity_id(hass, "binary_sensor", entry, "alarm_type_a"),
        disabled_by=None,
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    type_a = hass.states.get(entity_id(hass, "binary_sensor", entry, "alarm_type_a"))
    assert type_a is not None
    assert type_a.attributes["active_alarms"] == ["supply_fan_control"]


async def test_writes_need_permission(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Refuse EEPROM writes until allowed, but always feed volatile inputs."""
    entry = await setup_entry(
        features=["heater", "co2_sensor"], enable=("number.co2_input",)
    )
    coordinator = entry.runtime_data

    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_write("eco_mode", 0)
    assert err.value.translation_key == "writes_disabled"
    assert unit.holding[2504] == 1

    # Mixed volatile + EEPROM multi-write rejects upfront without sending the volatile write.
    with pytest.raises(ServiceValidationError) as err:
        await coordinator.async_write_many([("co2_input", 900), ("eco_mode", 0)])
    assert err.value.translation_key == "writes_disabled"
    assert 12112 not in unit.holding

    # Volatile live inputs and commands work while changing settings is off.
    await coordinator.async_write("co2_input", 850)
    assert unit.holding[12112] == 850
    assert coordinator.data["co2_input"] == 850

    await coordinator.async_write("clear_alarms", 1)
    assert unit.holding[15904] == 1
    assert "clear_alarms" not in coordinator.data

    hass.config_entries.async_update_entry(entry, options={CONF_ALLOW_WRITES: True})
    await coordinator.async_write("eco_mode", 0)
    assert unit.holding[2504] == 0
    assert coordinator.data["eco_mode"] == 0
    # No-op optimistic write (same value already in coordinator.data) skips notifying listeners.
    reported: list[str] = []
    unsub = coordinator.async_add_listener(lambda: reported.append("hit"))
    await coordinator.async_write("eco_mode", 0)
    unsub()
    assert not reported
    # Overlapping poll + optimistic write: if the unit overrides the write back to D0,
    # the waiting poll still reverts entities instead of stranding on optimistic D1.
    mode_sensor = entity_id(hass, "sensor", entry, "user_mode")
    assert hass.states.get(mode_sensor) is not None
    write_started = asyncio.Event()
    finish_write = asyncio.Event()
    orig_write = unit.write_register

    async def slow_write(address: int, value: int) -> None:
        write_started.set()
        await finish_write.wait()
        await orig_write(address, value)

    seen_modes: list[str] = []
    unsub = coordinator.async_add_listener(
        lambda: seen_modes.append(hass.states.get(mode_sensor).state)  # type: ignore[union-attr]
    )
    with patch.object(unit, "write_register", side_effect=slow_write):
        write_task = asyncio.create_task(
            coordinator.async_write("user_mode_request", 6, volatile=True)
        )
        await write_started.wait()
        poll_task = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        finish_write.set()
        await asyncio.gather(write_task, poll_task)
    unsub()
    # Optimistic "away" broadcast first, then overlapping poll reverted back to "manual".
    assert seen_modes == ["away", "manual"]
    assert hass.states.get(mode_sensor).state == "manual"  # type: ignore[union-attr]
    # Scaled optimistic writes quantize to the register resolution.
    await coordinator.async_write("temperature_setpoint", 21.1111111)
    assert coordinator.data["temperature_setpoint"] == 21.1

    # Partial failure in a multi-write does not publish half-written data or
    # clear an unavailable state, and still schedules a refresh.
    unit.fail_write(2000, ModbusConnectionError("gone"))
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as write_err,
    ):
        await coordinator.async_write_many(
            [("eco_mode", 1), ("temperature_setpoint", 22.0)]
        )
    assert write_err.value.translation_key == "write_failed"
    assert unit.holding[2504] == 1
    assert coordinator.data["eco_mode"] == 0
    refresh.assert_awaited_once()
    unit.fail_write(2000, None)

    # Writing while unavailable neither mutates stale data nor broadcasts listeners.
    unit.fail_requests(ModbusConnectionError("gone"))
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    unit.fail_requests(None)
    with patch.object(coordinator, "async_update_listeners") as notify:
        await coordinator.async_write("eco_mode", 1)
    assert not coordinator.last_update_success
    assert coordinator.data["eco_mode"] == 0
    notify.assert_not_called()

    unit.fail_write(2504, ModbusConnectionError("gone"))
    with (
        patch.object(coordinator, "async_request_refresh") as refresh,
        pytest.raises(HomeAssistantError) as write_err,
    ):
        await coordinator.async_write("eco_mode", 1)
    assert write_err.value.translation_key == "write_failed"
    refresh.assert_not_awaited()
    with patch.object(coordinator, "async_request_refresh") as refresh:
        await coordinator.async_write_many([])
    refresh.assert_not_awaited()


async def test_batch_read_error(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Wrap Modbus errors from on-demand batch reads as HomeAssistantError."""
    entry = await setup_entry()
    unit.fail_requests(ModbusConnectionError("gone"))
    with pytest.raises(HomeAssistantError) as err:
        async with entry.runtime_data.async_write_batch() as batch:
            await batch.read(["user_mode"])
    assert err.value.translation_key == "update_failed"


async def test_lost_unit_makes_entities_unavailable(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Report entities unavailable while the unit does not answer, and skip unchanged polls."""
    entry = await setup_entry()
    outdoor = entity_id(hass, "sensor", entry, "outdoor_air_temperature")
    clear_btn = entity_id(hass, "button", entry, "clear_alarms")
    reported: list[str] = []

    def _on_report(event: Event[Any]) -> None:
        reported.append(event.data["entity_id"])

    unsub = hass.bus.async_listen(
        EVENT_STATE_REPORTED, _on_report, event_filter=callback(lambda _: True)
    )
    # Only extract_air_humidity changed: unchanged sensors and buttons skip state writes.
    unit.load_raw({"input": {12135: 50}})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert outdoor not in reported
    assert clear_btn not in reported
    unsub()

    # A failing listener logs and does not prevent other listeners from updating.
    def _boom() -> None:
        raise RuntimeError("broken listener")

    unsub_boom = entry.runtime_data.async_add_listener(_boom)
    unit.load_raw({"input": {12101: 100}})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    unsub_boom()
    updated = hass.states.get(outdoor)
    assert updated is not None
    assert float(updated.state) == 10.0
    unit.load_raw({"input": {12101: 65516}})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    unit.fail_requests(ModbusConnectionError("gone"))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    for eid in (outdoor, clear_btn):
        state = hass.states.get(eid)
        assert state is not None
        assert state.state == STATE_UNAVAILABLE

    unit.fail_requests(None)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(outdoor)
    assert state is not None
    assert float(state.state) == -2.0


async def test_setup_retries_when_the_unit_does_not_answer(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Retry setup later instead of failing it."""
    unit.fail_requests(ModbusConnectionError("gone"))
    entry = make_entry()
    await hass.config_entries.async_add(entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_fails_when_the_device_is_in_use(hass: HomeAssistant) -> None:
    """Fail setup when another integration uses the device differently."""
    entry = make_entry()
    with patch(
        "custom_components.systemair_save.connection.async_get_unit",
        side_effect=HomeAssistantError("in use"),
    ):
        await hass.config_entries.async_add(entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_unload_and_diagnostics(hass: HomeAssistant, setup_entry: SetUp) -> None:
    """Unload cleanly, and describe the entry without its address."""
    entry = await setup_entry()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["data"]["host"] == "**REDACTED**"
    assert diagnostics["registers"]["outdoor_air_temperature"] == -2.0

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_polling_follows_enabled_entities(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Start reading a register once its entity is enabled."""
    entry = await setup_entry()
    registry = er.async_get(hass)
    started = entity_id(hass, "sensor", entry, "started")
    registry.async_update_entity(started, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert ("input", 6020) in {(e.register_type, e.address) for e in unit.read_events}
    assert entry.runtime_data.update_interval == timedelta(seconds=10)

    registry.async_remove(started)
    await hass.async_block_till_done()
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    assert ("input", 6020) not in {
        (e.register_type, e.address) for e in unit.read_events
    }


async def test_modbus_params_and_serial_setup(
    hass: HomeAssistant, unit: MockModbusUnit
) -> None:
    """Map TCP and serial entry settings to ModbusParams and load serial entries."""
    assert modbus_params(TCP_DATA) == ModbusTcpParams(host="192.0.2.10", port=502)
    parities: tuple[tuple[str, Literal["N", "E", "O"]], ...] = (
        ("none", "N"),
        ("even", "E"),
        ("odd", "O"),
    )
    for parity, code in parities:
        serial = {
            CONF_TRANSPORT: TRANSPORT_SERIAL,
            CONF_DEVICE: "/dev/ttyUSB0",
            CONF_BAUDRATE: 19200,
            CONF_PARITY: parity,
            CONF_UNIT_ID: 3,
            CONF_EXCHANGER: "rotary",
            CONF_EXTRA_CONTROLLER: "none",
            CONF_FEATURES: ["heater"],
        }
        assert modbus_params(serial) == ModbusSerialParams(
            device="/dev/ttyUSB0", baudrate=19200, parity=code
        )
    entry = make_entry(serial)
    with patch(
        "custom_components.systemair_save.connection.async_get_unit",
        return_value=unit,
    ) as get_unit:
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    get_unit.assert_called_once_with(
        hass,
        entry,
        ModbusSerialParams(device="/dev/ttyUSB0", baudrate=19200, parity="O"),
        3,
    )
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["data"][CONF_DEVICE] == "**REDACTED**"


async def test_unreachable_vs_protocol_update_errors() -> None:
    """Use UpdateFailedUnreachable for transport outages and UpdateFailed for protocol errors."""
    for err in (
        ModbusConnectionError("gone"),
        ModbusTimeoutError("timeout"),
        GatewayTargetError(message="disconnected"),
    ):
        assert isinstance(_update_failed(err), UpdateFailedUnreachable)
    proto = _update_failed(IllegalDataAddressError(message="bad addr"))
    assert type(proto) is UpdateFailed


async def test_modbus_bridged_alarms_and_fallback(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Bridge active alarm status reads into 3 Modbus requests and fall back on 0x02."""
    unit.load_raw({"input": {15905: 2, 15141: 1, 15543: 3}})
    entry = await setup_entry()
    alarm_reads = [
        (e.address, e.count)
        for e in unit.read_events
        if e.register_type == "input" and 15000 <= e.address < 15600
    ]
    # 15001..15176 (2 reads <= 125) + 15508..15543 (1 read) = 3 reads instead of ~20+.
    assert len(alarm_reads) == 3

    # If a gap address fails with IllegalDataAddressError, permanently fall back to max_gap=1.
    unit.fail_read(15002, IllegalDataAddressError(message="gap"), register_type="input")
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    alarms = hass.states.get(entity_id(hass, "sensor", entry, "alarms"))
    assert alarms is not None
    assert alarms.attributes["active_alarms"] == ["filter", "filter_warning"]
    unit.read_events.clear()
    await entry.runtime_data.async_refresh()
    unbridged = [
        e.count
        for e in unit.read_events
        if e.register_type == "input" and 15000 <= e.address < 15600
    ]
    assert unbridged and all(count == 1 for count in unbridged)

    # Once unbridged, an actual missing alarm register propagates as UpdateFailed.
    unit.fail_read(
        15001, IllegalDataAddressError(message="missing"), register_type="input"
    )
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert type(entry.runtime_data.last_exception) is UpdateFailed


async def test_save_connect_setup_and_polling(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Set up SAVE Connect 2, describe device, and pack reads cleanly."""
    session = FakeSaveConnectSession(
        unit_version={
            "MB Model": "SAVE VTR 500",
            "MB SW version": "1.22",
            "MB HW version": "8705",
            "System Item Number": "-",
            "IAM SW version": "1.4.0",
        },
        registers=REGISTERS["input"]
        | REGISTERS["holding"]
        | {20006: 1, 20007: 22, 7000: 12, 1255: 0},
    )
    with patch(
        "custom_components.systemair_save.connection.async_get_clientsession",
        return_value=session,
    ):
        entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            options={CONF_ALLOW_WRITES: True, "installer": True},
            unique_id="00:11:22:33:44:55",
            enable=("number.outdoor_compensation_winter_start",),
        )
        # Setup packs panel+kit flags (1) + single initial poll packing live+slow (1).
        assert len(session.reads) == 2
        session.reads.clear()
        await entry.runtime_data.async_refresh()
        # On-demand multi-key read packs into one HTTP request.
        async with entry.runtime_data.async_write_batch() as batch:
            values = await batch.read(["filter_replaced_confirm", "filter_replaced"])
        assert values["filter_replaced_confirm"] == 12
        assert len(session.reads) == 2
        assert {"12101", "12543", "2000", "1160"} <= json.loads(session.reads[0]).keys()
        assert set(json.loads(session.reads[1])) == {"7000", "7001", "7002"}

    assert entry.state is ConfigEntryState.LOADED
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "00:11:22:33:44:55"), entry.entry_id
    )
    assert device is not None
    assert device.model == "SAVE VTR 500"
    assert device.sw_version == "1.22 (HMI 1.22.0, SAVE Connect 1.4.0)"
    assert (device.hw_version, device.model_id) == ("8705", None)
    assert device.configuration_url == "http://192.0.2.10"
    assert entry.runtime_data.update_interval == timedelta(seconds=10)


async def test_save_connect_alarms_and_writes(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Pack ongoing alarms, encode signed negative writes, and shrink disabled reads."""
    session = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=REGISTERS["input"] | REGISTERS["holding"] | {1255: 0},
    )
    with patch(
        "custom_components.systemair_save.connection.async_get_clientsession",
        return_value=session,
    ):
        entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            options={CONF_ALLOW_WRITES: True, "installer": True},
            unique_id="00:11:22:33:44:55",
            enable=("number.outdoor_compensation_winter_start",),
        )
        # Initial 0 -> 1 alarm transition polls alarms in a second packed request.
        session.reads.clear()
        session.registers[15905] = 1
        session.registers[15141] = 1
        await entry.runtime_data.async_refresh()
        assert len(session.reads) == 2
        assert "15141" in json.loads(session.reads[1])
        # While an alarm remains active, the next HTTP poll packs live + alarms into 1 read.
        session.reads.clear()
        await entry.runtime_data.async_refresh()
        assert len(session.reads) == 1
        assert {"12101", "15141"} <= json.loads(session.reads[0]).keys()
        # Clearing the alarm sees alarms=0 in that packed read, then drops alarm regs next poll.
        session.registers[15905] = 0
        session.registers[15141] = 0
        session.reads.clear()
        await entry.runtime_data.async_refresh()
        assert len(session.reads) == 1
        assert entry.runtime_data.data["active_alarms"] == []
        session.reads.clear()
        await entry.runtime_data.async_refresh()
        assert len(session.reads) == 1
        assert "15141" not in json.loads(session.reads[0])

        # Writing a signed negative setting encodes uint16 over /mwrite and updates state.
        winter = entity_id(hass, "number", entry, "outdoor_compensation_winter_start")
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": winter, "value": -12.0},
            blocking=True,
        )
        assert session.writes == [{"1255": 65416}]
        winter_state = hass.states.get(winter)
        assert winter_state is not None
        assert float(winter_state.state) == -12.0
        await entry.runtime_data.async_refresh()
        winter_state = hass.states.get(winter)
        assert winter_state is not None
        assert float(winter_state.state) == -12.0
        # Disabling an entity shrinks the packed /mread address set on the next poll.
        er.async_get(hass).async_update_entity(
            winter,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        await hass.async_block_till_done()
        session.reads.clear()
        await entry.runtime_data.async_refresh()
        assert "1255" not in json.loads(session.reads[0])


async def test_save_connect_alarm_history_multibatch(
    hass: HomeAssistant, setup_entry: SetUp
) -> None:
    """Pack live + 160 alarm-log registers over HTTP within MAX_TARGET (2 reads vs 3)."""
    session = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=REGISTERS["input"]
        | REGISTERS["holding"]
        | {15700: 20, 15701: 1, 15703: 2026, 15704: 12, 15705: 1, 15706: 8},
    )
    now = 1000.0
    with (
        patch(
            "custom_components.systemair_save.connection.async_get_clientsession",
            return_value=session,
        ),
        patch(
            "custom_components.systemair_save.coordinator.monotonic",
            side_effect=lambda: now,
        ),
    ):
        entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            features=["heater", "alarm_history"],
            unique_id="00:11:22:33:44:58",
        )
        # 1 setup panel+flags + 2 packed live+slow batches (180 regs fit in 2 <=1009 targets).
        assert len(session.reads) == 3
        log_id = entity_id(hass, "sensor", entry, "alarm_log_1")
        assert hass.states.get(log_id) is not None
        assert hass.states.get(log_id).state == "filter"  # type: ignore[union-attr]

        # Ordinary 10 s poll reads live only in 1 request.
        session.reads.clear()
        now += 10.0
        await entry.runtime_data.async_refresh()
        assert len(session.reads) == 1
        assert "15700" not in json.loads(session.reads[0])

        # Alarm 0 -> 1 transition packs alarms + slow together on the follow-up read.
        session.registers[15905] = 1
        session.registers[15141] = 1
        session.registers[15700] = 30
        session.reads.clear()
        now += 10.0
        await entry.runtime_data.async_refresh()
        assert hass.states.get(log_id).state == "filter_warning"  # type: ignore[union-attr]
        # 1 live + 2 packed (alarms + slow) batches = 3 requests.
        assert len(session.reads) == 3


async def test_save_connect_setup_retry(hass: HomeAssistant) -> None:
    """HTTP setup error retries cleanly instead of failing."""
    offline = make_entry(
        {**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP}, unique_id="00:11:22:33:44:66"
    )
    broken = FakeSaveConnectSession(unit_version=ClientError("gone"))
    with patch(
        "custom_components.systemair_save.connection.async_get_clientsession",
        return_value=broken,
    ):
        await hass.config_entries.async_add(offline)
    assert offline.state is ConfigEntryState.SETUP_RETRY


async def test_writes_queue_a_poll(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Poll shortly after writes, coalescing a burst into one refresh."""
    with patch("custom_components.systemair_save.coordinator.REFRESH_DELAY", 0):
        entry = await setup_entry()
    coordinator = entry.runtime_data
    unit.read_events.clear()
    await coordinator.async_write("clear_alarms", 1)
    unit.load_raw({"input": {12101: 50}})
    await coordinator.async_write("clear_alarms", 1)
    # Neither write triggered an immediate synchronous poll before the event loop ticks.
    assert not unit.read_events
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    assert _covers(unit.read_events, "input", 12101)
    state = hass.states.get(entity_id(hass, "sensor", entry, "outdoor_air_temperature"))
    assert state is not None
    assert float(state.state) == 5.0
    # Coalesced burst resulted in exactly one refresh cycle (1 probe read).
    assert (
        sum(
            1
            for e in unit.read_events
            if e.register_type == "input" and e.address <= 1160 < e.address + e.count
        )
        == 1
    )


async def test_alarm_history_polls_on_changes_and_interval(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Bridge alarm_log into 2 Modbus reads and refresh slow keys on changes/interval/writes."""
    unit.load_raw(
        {
            "input": {
                15700: 20,
                15701: 1,
                15703: 2026,
                15704: 12,
                15705: 1,
                15706: 8,
            },
            "holding": {7000: 12},
        }
    )
    now = 1000.0
    with patch(
        "custom_components.systemair_save.coordinator.monotonic",
        side_effect=lambda: now,
    ):
        entry = await setup_entry(features=["alarm_history"])
        coordinator = entry.runtime_data
        log_id = entity_id(hass, "sensor", entry, "alarm_log_1")
        assert hass.states.get(log_id) is not None
        assert hass.states.get(log_id).state == "filter"  # type: ignore[union-attr]
        # 20 alarm_log slots bridge across +2/+9 gaps into 2 Modbus reads (not 40).
        log_reads = [e for e in unit.read_events if 15700 <= e.address < 15900]
        assert len(log_reads) == 2

        # Ordinary 10 s poll skips alarm_log and filter_remaining_time registers.
        unit.read_events.clear()
        now += 10.0
        await coordinator.async_refresh()
        assert not any(15700 <= e.address < 15900 for e in unit.read_events)
        assert not any(e.address == 7004 for e in unit.read_events)
        assert hass.states.get(log_id).state == "filter"  # type: ignore[union-attr]

        # Confirming filter replacement invalidates slow poll so filter_remaining_time refreshes.
        unit.load_raw({"input": {7004: 7200}})
        unit.read_events.clear()
        await coordinator.async_write("filter_replaced_confirm", 12)
        await coordinator.async_refresh()
        assert any(e.address == 7004 for e in unit.read_events)

        # An alarm count change immediately re-reads alarm_log registers.
        unit.load_raw({"input": {15905: 1, 15141: 1, 15700: 30}})
        unit.read_events.clear()
        now += 10.0
        await coordinator.async_refresh()
        assert any(e.address == 15700 for e in unit.read_events)
        assert hass.states.get(log_id).state == "filter_warning"  # type: ignore[union-attr]

        # Bridging gap failure permanently falls back to max_gap=1 cleanly.
        unit.fail_read(
            15702, IllegalDataAddressError(message="gap"), register_type="input"
        )
        unit.load_raw({"input": {15700: 20}})
        unit.read_events.clear()
        now += 300.0
        await coordinator.async_refresh()
        assert hass.states.get(log_id).state == "filter"  # type: ignore[union-attr]

        # Disabling a subset of slow entities removes only their keys without forcing a slow poll.
        registry = er.async_get(hass)
        registry.async_update_entity(
            entity_id(hass, "sensor", entry, "alarm_log_20"),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        await hass.async_block_till_done()
        unit.read_events.clear()
        now += 10.0
        await coordinator.async_refresh()
        assert not any(15700 <= e.address < 15900 for e in unit.read_events)
        assert "alarm_log_20" not in coordinator.data

        # Disabling all remaining slow entities stops slow polling and clears the slow component.
        for index in range(1, 20):
            registry.async_update_entity(
                entity_id(hass, "sensor", entry, f"alarm_log_{index}"),
                disabled_by=er.RegistryEntryDisabler.USER,
            )
        registry.async_update_entity(
            entity_id(hass, "sensor", entry, "filter_remaining_time"),
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        await hass.async_block_till_done()
        unit.read_events.clear()
        now += 300.0
        await coordinator.async_refresh()
        assert not any(15700 <= e.address < 15900 for e in unit.read_events)
        assert not any(e.address == 7004 for e in unit.read_events)
        assert coordinator._slow is None


async def test_poll_time_captured_before_followup_reads(
    hass: HomeAssistant, unit: MockModbusUnit, setup_entry: SetUp
) -> None:
    """Capture POLL_TIME immediately after the live poll, before alarm/slow follow-ups."""
    t_live = datetime(2026, 12, 21, 1, 40, 0, tzinfo=UTC)
    t_after = datetime(2026, 12, 21, 1, 40, 5, tzinfo=UTC)
    clock_words: dict[int | str, int | bool] = dict(
        enumerate((2026, 12, 21, 1, 40, 0), start=6000)
    )

    # Modbus: follow-up alarm read advances the wall clock, but POLL_TIME stays at t_live.
    unit.load_raw({"holding": clock_words, "input": {15905: 1, 15141: 1}})
    current_now = t_live
    orig_read_input = unit.read_input_registers

    async def advancing_modbus_read(address: int, count: int) -> list[int]:
        nonlocal current_now
        if 15000 <= address < 15600:
            current_now = t_after
        return await orig_read_input(address, count)

    with (
        patch.object(unit, "read_input_registers", side_effect=advancing_modbus_read),
        patch.object(dt_util, "now", side_effect=lambda: current_now),
    ):
        modbus_entry = await setup_entry(enable=("sensor.clock_offset",))
    assert current_now == t_after
    assert modbus_entry.runtime_data.data[POLL_TIME] == t_live

    # SAVE Connect 2 HTTP: 0 -> 1 alarm follow-up advances wall clock, POLL_TIME stays t_live.
    session = FakeSaveConnectSession(
        unit_version={"MB Model": "SAVE VTR 500"},
        registers=REGISTERS["input"] | REGISTERS["holding"] | clock_words,
    )
    current_now = t_live
    orig_get = session.get

    def advancing_http_get(url: Any, timeout: Any) -> Any:
        nonlocal current_now
        if "15141" in str(url):
            current_now = t_after
        return orig_get(url, timeout)

    with (
        patch(
            "custom_components.systemair_save.connection.async_get_clientsession",
            return_value=session,
        ),
        patch.object(session, "get", side_effect=advancing_http_get),
        patch.object(dt_util, "now", side_effect=lambda: current_now),
    ):
        http_entry = await setup_entry(
            data={**TCP_DATA, CONF_TRANSPORT: TRANSPORT_HTTP},
            unique_id="00:11:22:33:44:99",
            enable=("sensor.clock_offset",),
        )
        session.registers[15905] = 1
        session.registers[15141] = 1
        await http_entry.runtime_data.async_refresh()
    assert current_now == t_after
    assert http_entry.runtime_data.data[POLL_TIME] == t_live
