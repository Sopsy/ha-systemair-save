"""Commands of the ventilation unit."""

from datetime import timedelta
from typing import override

from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .entity import RegisterEntity, register_platform, unit_time
from .http import SaveConnectUnit

PARALLEL_UPDATES = 1

# Refuse to repeat a rewrite this soon, which is more likely a slip than a second
# filter change; a day is enough once changing settings is allowed.
REWRITE_INTERVAL = timedelta(weeks=1)
REWRITE_INTERVAL_ALLOWED = timedelta(days=1)

# Writing the clock in 7 HTTP calls takes a while, so set it ahead; FC16 rounds to nearest second.
CLOCK_LEAD = timedelta(seconds=1)
CLOCK_ROUND = timedelta(milliseconds=500)


class SystemairButton(RegisterEntity, ButtonEntity):
    """A command register, or an action on registers read on press."""

    @property
    @override
    def available(self) -> bool:
        """Report available while the unit answers; buttons are not polled."""
        return self.coordinator.last_update_success

    @override
    async def async_press(self) -> None:
        """Send the command."""
        match self.item.kind:
            case "clock":
                await self._set_clock()
            case "rewrite":
                await self._rewrite()
            case _:
                await self.write(self.item.key, self.item.press)

    async def _rewrite(self) -> None:
        """Read the register's live value and write it back under one I/O lock."""
        assert self.item.min is not None and self.item.max is not None
        keys = (self.item.key, self.item.since) if self.item.since else (self.item.key,)
        async with self.coordinator.async_write_batch() as batch:
            values = await batch.read(keys)
            value = values.get(self.item.key)
            if value is None or not self.item.min <= value <= self.item.max:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="rewrite_out_of_range",
                    translation_placeholders={
                        "value": str(value),
                        "min": str(self.item.min),
                        "max": str(self.item.max),
                    },
                )
            last = unit_time(values.get(self.item.since)) if self.item.since else None
            if last is not None:
                interval = (
                    REWRITE_INTERVAL_ALLOWED
                    if self.coordinator.writes_allowed
                    else REWRITE_INTERVAL
                )
                last_utc = dt_util.as_utc(last)
                now_utc = dt_util.utcnow()
                next_allowed = last_utc + interval
                if last_utc <= now_utc < next_allowed:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="rewrite_too_soon",
                        translation_placeholders={
                            "last": last.strftime("%Y-%m-%d %H:%M"),
                            "next": dt_util.as_local(next_allowed).strftime(
                                "%Y-%m-%d %H:%M"
                            ),
                        },
                    )
            await batch.write(self.item.key, value)

    async def _set_clock(self) -> None:
        """Set the unit's clock to Home Assistant's time."""
        # Setting the clock does not count as a write to the unit's permanent
        # memory, so it is not limited. On Modbus, write all 6 contiguous registers
        # atomically with FC16; on SAVE Connect 2 HTTP, hold the lock across 7 writes
        # so polls cannot observe zeroed seconds mid-update.
        async with self.coordinator.async_write_batch() as batch:
            if not isinstance(self.coordinator.unit, SaveConnectUnit):
                local = dt_util.as_local(dt_util.utcnow() + CLOCK_ROUND)
                await batch.write_registers(
                    self.item.key,
                    [
                        local.year,
                        local.month,
                        local.day,
                        local.hour,
                        local.minute,
                        local.second,
                    ],
                )
                return
            second = f"{self.item.key}.second"
            local = dt_util.as_local(dt_util.utcnow() + CLOCK_LEAD)
            await batch.write(second, 0)
            await batch.write(self.item.key, local.year)
            for part in ("month", "day", "hour", "minute"):
                await batch.write(f"{self.item.key}.{part}", getattr(local, part))
            # The HTTP writes take a while, so set the seconds as they are now,
            # unless the minute just written has passed meanwhile.
            now = dt_util.as_local(dt_util.utcnow() + CLOCK_LEAD)
            await batch.write(second, now.second if now.minute == local.minute else 59)


async_setup_entry = register_platform("button", SystemairButton)
