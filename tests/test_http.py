"""Test Modbus register access through SAVE Connect 2."""

from collections.abc import Iterator
import json
from typing import Any
from unittest.mock import patch

from aiohttp import ClientError
from modbus_connection import (
    GatewayTargetError,
    IllegalDataAddressError,
    ModbusConnectionError,
    ModbusProtocolError,
    ModbusTimeoutError,
)
import pytest
from yarl import URL

from custom_components.systemair_save.http import (
    MAX_TARGET,
    SaveConnectUnit,
    format_http_host,
    normalize_modbus_host,
)
from tests.conftest import FakeResponse

pytestmark = pytest.mark.asyncio


class FakeSession:
    """Answer requests in order and remember their URLs."""

    def __init__(self, *answers: str | bytes | FakeResponse | Exception) -> None:
        """Queue the answers."""
        self.answers = list(answers)
        self.urls: list[str] = []

    def get(self, url: Any, timeout: Any) -> FakeResponse:
        """Answer the next request, mirroring aiohttp's URL normalization."""
        self.urls.append(str(URL(url)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            return FakeResponse("", connect_error=answer)
        if isinstance(answer, FakeResponse):
            return answer
        return FakeResponse(answer)


@pytest.fixture(autouse=True)
def no_retry_delay() -> Iterator[None]:
    """Retry at once."""
    with patch("custom_components.systemair_save.http._RETRY_DELAY", 0):
        yield


def _unit(
    *answers: str | bytes | FakeResponse | Exception,
    host: str = "192.0.2.20",
) -> tuple[SaveConnectUnit, FakeSession]:
    session = FakeSession(*answers)
    return SaveConnectUnit(session, host), session  # type: ignore[arg-type]


async def test_reads_and_writes_by_address() -> None:
    """Send 0-based addresses as JSON in the query, masking negative ints to uint16."""
    unit, session = _unit('{"12101":-20,"12102":180}', "OK")
    assert unit.configuration_url == "http://192.0.2.20"
    assert await unit.read_input_registers(12101, 2) == [65516, 180]
    await unit.write_register(2000, 225)
    assert session.urls == [
        'http://192.0.2.20/mread?{"12101":1,"12102":1}',
        'http://192.0.2.20/mwrite?{"2000":225}',
    ]


async def test_formats_ipv6_and_trimmed_hosts() -> None:
    """Normalize IPv4, IPv6, IDN and hostnames and reject invalid hosts."""
    assert format_http_host(" 192.0.2.20 ") == "192.0.2.20"
    assert format_http_host("SAVE.local") == "save.local"
    assert format_http_host("lüftung.local") == "xn--lftung-3ya.local"
    assert format_http_host("192.0.2.20:8080") == "192.0.2.20:8080"
    assert format_http_host("2001:0db8::0020") == "[2001:db8::20]"
    assert format_http_host("[2001:0db8::0020]") == "[2001:db8::20]"
    assert format_http_host("[2001:0db8::0020]:8080") == "[2001:db8::20]:8080"
    assert format_http_host("fe80::1%eth0") == "[fe80::1%25eth0]"
    assert format_http_host("[fe80::1%25eth0]") == "[fe80::1%25eth0]"
    assert format_http_host("[fe80::1%eth0]:8080") == "[fe80::1%25eth0]:8080"
    assert format_http_host("[fe80::1%25eth0]:8080") == "[fe80::1%25eth0]:8080"

    assert normalize_modbus_host(" SAVE.local ") == "save.local"
    assert normalize_modbus_host("lüftung.local") == "xn--lftung-3ya.local"
    assert normalize_modbus_host("2001:0db8::0010") == "2001:db8::10"
    assert normalize_modbus_host("[2001:0db8::0010]") == "2001:db8::10"
    assert normalize_modbus_host("fe80::1%eth0") == "fe80::1%eth0"
    assert normalize_modbus_host("[fe80::1%25eth0]") == "fe80::1%eth0"

    for bad in (
        "",
        "   ",
        "http://192.0.2.20",
        "192.0.2.20/",
        "192.0.2.20\\",
        "192.0.2.20\x00",
        "192.0.2.20\u00a01",
        'save"unit',
        ":80",
        "192.0.2.20:",
        "192.0.2.20:0",
        "192.0.2.20:+80",
        "192.0.2.20:1_0",
        "192.0.2.20:abc",
        "192.0.2.20:99999",
        "192.0.2.20?x=1",
        "192.0.2.20#frag",
        "user@192.0.2.20",
        "[not-an-ip]",
        "[192.0.2.20]",
        "[2001:db8::1",
        "[2001:db8::1]foo",
        "[2001:db8::1]:",
        "[2001:db8::1]:0",
        "[2001:db8::1]:99999",
        "192.0.2.20%eth0",
        "fe80::1%",
        "fe80::1%eth0/evil",
        "fe80::1%eth\\0",
        "fe80::1%eth0\x00",
        "fe80::1%äöü",
        "fe80::1%eth0:8080",
        "fe80::1%a b",
    ):
        with pytest.raises(ValueError):
            format_http_host(bad)

    for bad_modbus in (
        "",
        "192.0.2.10:",
        "192.0.2.10:502",
        "[2001:db8::1]:502",
        "[192.0.2.10]",
        "http://192.0.2.10",
        "192.0.2.10/",
        "192.0.2.10%eth0",
        "fe80::1%eth0/evil",
    ):
        with pytest.raises(ValueError):
            normalize_modbus_host(bad_modbus)

    unit, session = _unit('{"1":7}', host="2001:db8::20")
    assert unit.configuration_url == "http://[2001:db8::20]"
    assert await unit.read_input_registers(1, 1) == [7]
    assert session.urls == ['http://[2001:db8::20]/mread?{"1":1}']


def _answer(url: str) -> str:
    """Answer a read with each register's address as its value."""
    keys = json.loads(url.partition("?")[2])
    return json.dumps({key: int(key) % 1000 for key in keys})


class EchoSession(FakeSession):
    """Answer reads, refusing targets longer than the unit's limit."""

    def __init__(self, limit: int = MAX_TARGET) -> None:
        """Refuse targets longer than ``limit``."""
        super().__init__()
        self.limit = limit

    def get(self, url: Any, timeout: Any) -> FakeResponse:
        """Answer a read."""
        url_str = str(URL(url))
        self.urls.append(url_str)
        if len(url_str.removeprefix("http://192.0.2.20")) > self.limit:
            return FakeResponse("URI is too long", 414)
        return FakeResponse(_answer(url_str))


async def test_reads_any_registers_in_as_few_requests_as_fit() -> None:
    """Fill each request up to the longest target the unit accepts."""
    session = EchoSession()
    unit = SaveConnectUnit(session, "192.0.2.20")  # type: ignore[arg-type]
    assert await unit.async_read_registers(()) == {}
    assert await unit.async_read_batches((), ()) == {}
    assert session.urls == []
    addresses = [*range(12000, 12300, 2), 1160, 1130]
    values = await unit.async_read_registers(reversed(addresses))
    assert values == {address: address % 1000 for address in addresses}
    targets = [url.removeprefix("http://192.0.2.20") for url in session.urls]
    # The 2 four-digit and 98 five-digit registers fit, then the other 52.
    assert [len(json.loads(t.partition("?")[2])) for t in targets] == [100, 52]
    # Another five-digit register would take 10 more characters.
    assert MAX_TARGET - 10 < len(targets[0]) <= MAX_TARGET


async def test_learns_a_shorter_limit() -> None:
    """Split a request the unit refuses as too long, and keep the shorter limit."""
    session = EchoSession(limit=500)
    unit = SaveConnectUnit(session, "192.0.2.20")  # type: ignore[arg-type]
    addresses = list(range(12000, 12100))
    assert await unit.read_input_registers(12000, 100) == [
        address % 1000 for address in addresses
    ]
    # Refused at 100 and at 50 registers, then read 25 at a time.
    assert len(session.urls) == 6
    assert await unit.async_read_registers(addresses) == {
        address: address % 1000 for address in addresses
    }
    assert len(session.urls) == 10

    unit, _ = _unit(FakeResponse("URI is too long", 414))
    with pytest.raises(ModbusProtocolError):
        await unit.read_input_registers(1, 1)


async def test_retries_while_the_main_board_is_away() -> None:
    """Retry a disconnected main board, then give up."""
    unit, _ = _unit("MB DISCONNECTED", '{"1":7}')
    assert await unit.read_input_registers(1, 1) == [7]
    unit, _ = _unit(*["MB DISCONNECTED"] * 3)
    with pytest.raises(GatewayTargetError):
        await unit.read_input_registers(1, 1)


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (TimeoutError(), ModbusTimeoutError),
        (ClientError("refused"), ModbusConnectionError),
        (FakeResponse("Server error", 500), ModbusConnectionError),
        (FakeResponse(b"\xff"), ModbusProtocolError),
        ("{}", IllegalDataAddressError),
        ("[]", ModbusProtocolError),
        ("<html>", ModbusProtocolError),
    ],
)
async def test_read_errors(
    answer: str | FakeResponse | Exception, error: type[Exception]
) -> None:
    """Raise the Modbus error that matches what went wrong."""
    unit, _ = _unit(answer)
    with pytest.raises(error):
        await unit.read_input_registers(1, 1)


async def test_write_errors() -> None:
    """Report refused writes (including NOK/NOT OK) and accept trimmed OK."""
    unit, _ = _unit("OK\r\n", "ERROR", "NOK", "NOT OK")
    await unit.write_register(1, 1)
    for _ in range(3):
        with pytest.raises(ModbusProtocolError):
            await unit.write_register(1, 1)


async def test_json_documents() -> None:
    """Return JSON objects and refuse anything else."""
    unit, _ = _unit('{"mac":"00:11:22:33:44:55"}', "[]", "nope")
    assert await unit.async_get_json("menu") == {"mac": "00:11:22:33:44:55"}
    with pytest.raises(ModbusProtocolError):
        await unit.async_get_json("menu")
    with pytest.raises(ModbusProtocolError):
        await unit.async_get_json("menu")
