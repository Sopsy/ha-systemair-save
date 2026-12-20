"""Modbus register access through the SAVE Connect 2 web interface."""

import asyncio
from collections.abc import Iterable, Mapping, Sequence
import ipaddress
import logging
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from modbus_connection import (
    GatewayTargetError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusProtocolError,
    ModbusTimeoutError,
)
from yarl import URL

from homeassistant.helpers.json import json_dumps
from homeassistant.util.json import JsonObjectType, json_loads_object

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = ClientTimeout(total=10)
_ATTEMPTS = 3
_RETRY_DELAY = 1
_DISCONNECTED = b"MB DISCONNECTED"
# The longest request target, path and query, that SAVE Connect 2 accepts. A
# longer one is refused with HTTP 414 "URI is too long"; headers do not count.
MAX_TARGET = 1009
_URI_TOO_LONG = 414
# What a read request adds around its registers: "/mread?{}", less one comma.
_READ_OVERHEAD = len("/mread?{}") - 1

type ReadBatch = tuple[tuple[tuple[int, str], ...], URL]


class _TooLongError(ModbusProtocolError):
    """The web interface refused a request target as too long."""


def _port(text: str, original: str) -> int:
    """Parse a strict TCP port number."""
    if (
        not text.isascii()
        or not text.isdigit()
        or not 1 <= (port := int(text)) <= 65535
    ):
        raise ValueError(f"Invalid port: {original!r}")
    return port


def _ipv6(text: str, original: str) -> str:
    """Return a canonical IPv6 literal (with optional validated ASCII scope)."""
    address, sep, scope = text.partition("%")
    ip = ipaddress.IPv6Address(address)
    if sep and (
        not scope
        or not scope.isascii()
        or any(
            not char.isprintable() or char.isspace() or char in "/?#@[]%:\\"
            for char in scope
        )
    ):
        raise ValueError(f"Invalid IPv6 scope: {original!r}")
    return f"{ip}%{scope}" if sep else str(ip)


def _normalize_host(host: str, *, allow_port: bool) -> tuple[str, int | None, bool]:
    """Validate ``host`` and return ``(canonical_host, port, is_ipv6)``."""
    raw = host.strip()
    if not raw or any(
        not char.isprintable() or char.isspace() or char in "/?#@\\" for char in raw
    ):
        raise ValueError(f"Invalid host: {host!r}")
    if raw.startswith("["):
        if "]" not in raw:
            raise ValueError(f"Invalid host: {host!r}")
        end = raw.index("]")
        addr = _ipv6(raw[1:end].replace("%25", "%", 1), host)
        rest = raw[end + 1 :]
        if not rest:
            return addr, None, True
        if not allow_port or not rest.startswith(":"):
            raise ValueError(f"Invalid host: {host!r}")
        return addr, _port(rest[1:], host), True
    if raw.count(":") > 1:
        return _ipv6(raw, host), None, True
    host_part, sep, port_part = raw.partition(":")
    if not host_part or "%" in host_part or (sep and not allow_port):
        raise ValueError(f"Invalid host: {host!r}")
    port = _port(port_part, host) if sep else None
    parsed = URL.build(scheme="http", host=host_part)
    assert parsed.raw_host is not None
    return parsed.raw_host, port, False


def normalize_modbus_host(host: str) -> str:
    """Validate and normalize a Modbus TCP host (no port, no brackets)."""
    return _normalize_host(host, allow_port=False)[0]


def format_http_host(host: str) -> str:
    """Validate and format ``host`` (optional ``:port``) for an HTTP URL."""
    addr, port, is_v6 = _normalize_host(host, allow_port=True)
    formatted = f"[{addr.replace('%', '%25')}]" if is_v6 else addr
    return f"{formatted}:{port}" if port is not None else formatted


def _target(path: str, query: Mapping[int, int] | None = None) -> str:
    """Return the request target, with the JSON query left unencoded.

    The web interface takes the braces and quotes as they are, and encoding
    them would cost two characters each of the limited target length.
    """
    if query is None:
        return f"/{path}"
    return f"/{path}?{json_dumps(query)}"


def _fill(addresses: Sequence[int], limit: int) -> int:
    """Count the leading addresses that one read request of ``limit`` fits."""
    length = _READ_OVERHEAD
    for count, address in enumerate(addresses):
        # '"<address>":1' and the comma that separates it from the next one.
        length += len(str(address)) + 5
        if length > limit:
            return max(count, 1)
    return len(addresses)


def _build_read_batches(
    host: str, addresses: Sequence[int], limit: int
) -> tuple[ReadBatch, ...]:
    """Pack sorted addresses into pre-built ``/mread`` URLs up to ``limit``."""
    batches: list[ReadBatch] = []
    index = 0
    total = len(addresses)
    while index < total:
        count = _fill(addresses[index:], limit)
        batch = addresses[index : index + count]
        url = URL(
            f"http://{host}{_target('mread', dict.fromkeys(batch, 1))}", encoded=True
        )
        batches.append((tuple((address, str(address)) for address in batch), url))
        index += count
    return tuple(batches)


class SaveConnectUnit:
    """Access Modbus registers over the SAVE Connect 2 `/mread` and `/mwrite` endpoints.

    The web interface addresses registers 0-based, like Modbus requests do, and
    serves input and holding registers from one address space.
    """

    def __init__(self, session: ClientSession, host: str) -> None:
        """Talk to the web interface at ``host``."""
        self._session = session
        self._host = format_http_host(host)
        self._lock = asyncio.Lock()
        self._max_target = MAX_TARGET

    @property
    def configuration_url(self) -> str:
        """Return the URL of the module's local web interface."""
        return f"http://{self._host}"

    @property
    def max_target(self) -> int:
        """Return the current maximum `/mread` request target length."""
        return self._max_target

    def plan_read_batches(self, addresses: Sequence[int]) -> tuple[ReadBatch, ...]:
        """Pack sorted, deduplicated addresses into pre-built `/mread` URLs."""
        return _build_read_batches(self._host, addresses, self._max_target)

    async def _get_url(self, url: URL, path: str) -> bytes:
        """Fetch ``url``, retrying while the main board is away."""
        async with self._lock:
            for attempt in range(_ATTEMPTS):
                if attempt:
                    await asyncio.sleep(_RETRY_DELAY)
                try:
                    async with self._session.get(url, timeout=_TIMEOUT) as response:
                        if response.status == _URI_TOO_LONG:
                            raise _TooLongError(f"{self._host} refused a long {path}")
                        response.raise_for_status()
                        body = await response.read()
                except TimeoutError as err:
                    raise ModbusTimeoutError(f"{self._host} did not answer") from err
                except ClientError as err:
                    raise ModbusConnectionError(f"{self._host}: {err}") from err
                if _DISCONNECTED not in body:
                    return body
        raise GatewayTargetError(message=f"{self._host} lost its main board")

    async def _get(self, path: str, query: Mapping[int, int] | None = None) -> bytes:
        """Return the body of a request, retrying while the main board is away."""
        url = URL(f"http://{self._host}{_target(path, query)}", encoded=True)
        return await self._get_url(url, path)

    async def async_get_json(self, path: str) -> JsonObjectType:
        """Return a JSON object such as `menu` or `unit_version`."""
        try:
            return json_loads_object(await self._get(path))
        except ValueError as err:
            raise ModbusProtocolError(f"{path} is not a JSON object") from err

    def _shrink_target(self, batch: tuple[tuple[int, str], ...]) -> None:
        """Record a shorter `/mread` target limit after HTTP 414."""
        shorter = [address for address, _ in batch[: len(batch) // 2]]
        self._max_target = min(
            self._max_target,
            len(_target("mread", dict.fromkeys(shorter, 1))),
        )
        _LOGGER.debug(
            "%s: limiting requests to %s characters",
            self._host,
            self._max_target,
        )

    async def async_read_batches(
        self, addresses: tuple[int, ...], batches: tuple[ReadBatch, ...]
    ) -> dict[int, int]:
        """Execute pre-built `/mread` batches, adapting on HTTP 414."""
        if not batches:
            return {}
        pending = addresses
        current = batches
        values: dict[int, int] | None = None
        while pending:
            consumed = 0
            for batch, url in current:
                try:
                    chunk = await self._read_url(batch, url)
                except _TooLongError:
                    if len(batch) == 1:
                        raise
                    self._shrink_target(batch)
                    break
                if values is None:
                    if len(current) == 1:
                        return chunk
                    values = chunk
                else:
                    values.update(chunk)
                consumed += len(batch)
            pending = pending[consumed:]
            if pending:
                current = self.plan_read_batches(pending)
        return values or {}

    async def async_read_registers(self, addresses: Iterable[int]) -> dict[int, int]:
        """Read registers from anywhere, in as few requests as the target fits.

        A request may name any registers, not only neighbouring ones. Should
        the unit refuse one as too long, it is split, and the shorter target
        becomes the limit.
        """
        pending = tuple(sorted(set(addresses)))
        if not pending:
            return {}
        return await self.async_read_batches(pending, self.plan_read_batches(pending))

    async def _read_url(
        self, addresses: tuple[tuple[int, str], ...], url: URL
    ) -> dict[int, int]:
        """Read registers from a pre-built ``/mread`` URL."""
        try:
            values: dict[str, Any] = json_loads_object(
                await self._get_url(url, "mread")
            )
            return {address: int(values[key]) & 0xFFFF for address, key in addresses}
        except KeyError as err:
            raise IllegalDataAddressError(message=f"No register {err}") from err
        except (TypeError, ValueError) as err:
            raise ModbusProtocolError(f"Unexpected mread response: {err}") from err

    async def read_input_registers(self, address: int, count: int) -> list[int]:
        """Read ``count`` consecutive registers starting at ``address``."""
        values = await self.async_read_registers(range(address, address + count))
        return [values[register] for register in range(address, address + count)]

    async def write_register(self, address: int, value: int) -> None:
        """Write one register."""
        if (await self._get("mwrite", {address: value})).strip() != b"OK":
            raise ModbusProtocolError(f"Register {address} write was refused")
