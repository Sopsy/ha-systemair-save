"""Sensors of the ventilation unit."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfVolumeFlowRate
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeFlowRateConverter

from .catalog import (
    EXHAUST_AIR,
    EXTRACT_AIR,
    OUTDOOR_AIR,
    SUPPLY_AIR,
    Register,
)
from .coordinator import POLL_TIME, SystemairCoordinator
from .entity import RegisterEntity, register_platform, unit_time

PARALLEL_UPDATES = 0

ALARM_STATUSES = {0: "inactive", 1: "active", 2: "pending", 3: "acknowledged"}
NO_ALARM = "none"
# Raised alarms that the unit counts, but none the catalog lists for it.
OTHER_ALARM = "other"
# Below this extract to outdoor air difference, in °C, the efficiency is mostly noise.
MIN_TEMPERATURE_DIFFERENCE = 3
# The most decimals a percentage is shown with.
PERCENTAGE_PRECISION = 1
_FLOW_NATIVE_UNIT = UnitOfVolumeFlowRate.CUBIC_METERS_PER_HOUR


def _scale_precision(scale: float) -> int:
    """Return the decimal places implied by a scale factor < 1."""
    exponent = Decimal(str(scale)).normalize().as_tuple().exponent
    assert isinstance(exponent, int)
    return max(0, -exponent)


def _clock_offset(values: Mapping[str, Any], key: str) -> int | None:
    """Return how many seconds the unit's clock is ahead of the poll time."""
    year = values.get(key)
    polled: datetime | None = values.get(POLL_TIME)
    month = values.get(f"{key}.month")
    day = values.get(f"{key}.day")
    hour = values.get(f"{key}.hour")
    minute = values.get(f"{key}.minute")
    second = values.get(f"{key}.second")
    if (
        year is None
        or polled is None
        or month is None
        or day is None
        or hour is None
        or minute is None
        or second is None
    ):
        return None
    try:
        clock = datetime(
            year,
            month,
            day,
            hour,
            minute,
            second,
            tzinfo=dt_util.get_default_time_zone(),
        )
    except ValueError:
        return None
    polled_utc = polled.astimezone(UTC)
    alt = clock.replace(fold=1)
    off0, off1 = clock.utcoffset(), alt.utcoffset()
    if off0 != off1 and off0 is not None and off1 is not None:
        if off0 < off1:
            # Non-existent spring-forward gap: align to polled's side of the jump
            # so a unit that missed spring-forward reports -3600 s, not 0 s.
            clock = clock if polled.utcoffset() == off0 else alt
        elif abs(alt.astimezone(UTC) - polled_utc) < abs(
            clock.astimezone(UTC) - polled_utc
        ):
            clock = alt
    return round((clock.astimezone(UTC) - polled_utc).total_seconds())


class SystemairSensor(RegisterEntity, SensorEntity):
    """A register reading."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Apply the reading's unit and classes."""
        super().__init__(coordinator, item)
        self._attr_native_unit_of_measurement = item.unit
        self._attr_suggested_unit_of_measurement = item.suggested_unit
        if item.state_class:
            self._attr_state_class = SensorStateClass(item.state_class)
        if item.device_class:
            self._attr_device_class = SensorDeviceClass(item.device_class)
        if item.scale < 1:
            precision = _scale_precision(item.scale)
            # A tenth of a percent is fine enough to show.
            self._attr_suggested_display_precision = (
                min(precision, PERCENTAGE_PRECISION) if item.unit == "%" else precision
            )
        if item.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = list(item.options.values())
        if item.kind == "timestamp" and not item.device_class:
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        # The unit's clock counts whole seconds.
        if item.kind == "clock":
            self._attr_suggested_display_precision = 0
        if item.kind == "alarms":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [NO_ALARM, *coordinator.catalog.alarms, OTHER_ALARM]

    @property
    @override
    def native_value(self) -> Any:
        """Return the reading, its option or its time."""
        if self.item.kind == "alarm_log" and not self.reading(f"{self.item.key}.year"):
            return None
        if self.item.options is not None:
            return self.item.options.get(self.raw)
        if self.item.kind == "timestamp":
            return unit_time(self.raw)
        if self.item.kind == "clock":
            return _clock_offset(self.coordinator.data, self.item.key)
        if self.item.kind == "alarms":
            return self._alarm()
        return self.raw

    def _alarm(self) -> str:
        """Return the most serious active alarm, or none."""
        if not self.raw:
            return NO_ALARM
        active = self.active_alarms()
        return active[0] if active else OTHER_ALARM

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """List and count the active alarms, or describe a logged alarm."""
        if self.item.kind == "alarms":
            return {"active_alarms": self.active_alarms(), "count": self.raw}
        if self.item.kind != "alarm_log":
            return None
        key = self.item.key
        state = self.reading(f"{key}.state")
        year = self.reading(f"{key}.year")
        month = self.reading(f"{key}.month")
        day = self.reading(f"{key}.day")
        hour = self.reading(f"{key}.hour")
        minute = self.reading(f"{key}.minute")
        second = self.reading(f"{key}.second")
        if (
            state is None
            or not year
            or month is None
            or day is None
            or hour is None
            or minute is None
            or second is None
        ):
            return None
        status = ALARM_STATUSES.get(state)
        try:
            occurred: str | None = datetime(
                year,
                month,
                day,
                hour,
                minute,
                second,
                tzinfo=dt_util.get_default_time_zone(),
            ).isoformat()
        except ValueError:
            occurred = None
        return {"status": status, "occurred": occurred}


class SystemairEfficiencySensor(SystemairSensor):
    """Heat recovery temperature efficiency derived from temperature sensors."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Bind to the measured supply or exhaust temperature key."""
        super().__init__(coordinator, item)
        self._measured_key = (
            SUPPLY_AIR if item.kind == "supply_efficiency" else EXHAUST_AIR
        )
        self._is_supply = item.kind == "supply_efficiency"
        self._attr_suggested_display_precision = PERCENTAGE_PRECISION

    @property
    @override
    def available(self) -> bool:
        """Report unavailable until the measured temperature was read."""
        return (
            self.coordinator.last_update_success
            and self.reading(self._measured_key) is not None
        )

    @property
    @override
    def native_value(self) -> float | None:
        """Return the share of the extract to outdoor difference that is recovered."""
        measured: float | None = self.reading(self._measured_key)
        outdoor: float | None = self.reading(OUTDOOR_AIR)
        extract: float | None = self.reading(EXTRACT_AIR)
        if (
            measured is None
            or outdoor is None
            or extract is None
            or abs(extract - outdoor) < MIN_TEMPERATURE_DIFFERENCE
            or any(self.reading(key) for key in self.item.idle)
        ):
            return None
        recovered = measured - outdoor if self._is_supply else extract - measured
        return round(min(max(100 * recovered / (extract - outdoor), 0.0), 100.0), 1)


class SystemairFlowSensor(SystemairSensor):
    """Airflow sensor normalized to m³/h so unit changes never break statistics."""

    def __init__(self, coordinator: SystemairCoordinator, item: Register) -> None:
        """Keep a stable native unit while suggesting the unit's configured unit."""
        super().__init__(coordinator, item)
        assert item.unit_key is not None and item.units is not None
        self._unit_key = item.unit_key
        self._units = item.units
        self._attr_native_unit_of_measurement = _FLOW_NATIVE_UNIT
        unit_raw = coordinator.data.get(
            item.unit_key, coordinator.initial_units.get(item.unit_key)
        )
        self._attr_suggested_unit_of_measurement = (
            item.units.get(unit_raw) if isinstance(unit_raw, int) else None
        )

    @property
    @override
    def native_value(self) -> float | int | None:
        """Return the airflow converted to m³/h, or None if the unit code is unknown."""
        source_unit = self._units.get(self.reading(self._unit_key))
        raw: float | int | None = self.raw
        if source_unit is None or raw is None:
            return None
        if source_unit == _FLOW_NATIVE_UNIT:
            return raw
        return VolumeFlowRateConverter.convert(raw, source_unit, _FLOW_NATIVE_UNIT)


def _make_sensor(coordinator: SystemairCoordinator, item: Register) -> SystemairSensor:
    if item.unit_key is not None:
        return SystemairFlowSensor(coordinator, item)
    if item.kind in ("supply_efficiency", "exhaust_efficiency"):
        return SystemairEfficiencySensor(coordinator, item)
    return SystemairSensor(coordinator, item)


async_setup_entry = register_platform("sensor", _make_sensor)
