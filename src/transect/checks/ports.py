"""The ports check: whether a host accepts TCP connections on each configured port."""
import asyncio
import contextlib
import socket
import time
from typing import Annotated

from pydantic import BaseModel, Field, field_validator

from transect.checks.base import Check, CheckResult


class PortsConfig(BaseModel):
    """The TCP ports to try. 'timeout' applies to each port and stays below the runner's limit for a whole check."""
    ports: list[Annotated[int, Field(ge=1, le=65535)]] = Field(min_length=1, max_length=100)
    timeout: float = Field(default=3.0, gt=0, le=10)
    model_config = {"json_schema_extra": {"examples": [{"ports": [22, 443, 3306]}]}}

    @field_validator("ports")
    @classmethod
    def _sorted_and_unique(cls, ports: list[int]) -> list[int]:
        """Store each port once, in order, however the client listed them.

        Args:
            ports: The ports as the client listed them.

        Returns:
            The ports, sorted, without duplicates.
        """
        return sorted(set(ports))

async def connect(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the first of the host's addresses that accepts, trying them in order.

    If none does, raise an ExceptionGroup with each address's error, as open_connection(all_errors=True)
    does on the standard event loop. That keeps the reason for each address; otherwise a dual-stack
    host hides "refused" in a generic OSError. all_errors itself can't be used: uvloop, which uvicorn
    runs the API on when it's installed, rejects it with a TypeError.

    Args:
        host: A DNS name or IP address.
        port: The TCP port.

    Returns:
        The open connection's reader and writer.

    Raises:
        socket.gaierror: If the host's name can't be resolved.
        ExceptionGroup: If no address accepted the connection, with each address's OSError.
        OSError: If the lookup returned no addresses.
    """
    loop = asyncio.get_running_loop()
    addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)  # a failed lookup raises gaierror
    errors = []
    for family, _, proto, _, sockaddr in addresses:
        try:
            return await asyncio.open_connection(sockaddr[0], port, family=family, proto=proto,
                                                 flags=socket.AI_NUMERICHOST)  # already resolved
        except OSError as e:
            errors.append(e)
    if not errors:  # getaddrinfo normally raises rather than return nothing
        raise OSError(f"no addresses for {host}")
    raise ExceptionGroup("create_connection failed", errors)

async def probe(host: str, port: int, timeout: float) -> dict:
    """Try one TCP connection and describe the outcome.

    Args:
        host: A DNS name or IP address.
        port: The TCP port.
        timeout: Seconds to wait for the connection.

    Returns:
        {"port": port, "open": True, "connect_ms": ...} if the connection was accepted, otherwise
        {"port": port, "open": False, "reason": ...}.

    Raises:
        socket.gaierror: If the host's name can't be resolved, since that isn't about this port.
    """
    started = time.perf_counter()
    try:
        _, writer = await asyncio.wait_for(connect(host, port), timeout)
    except TimeoutError:
        return {"port": port, "open": False, "reason": "timeout"}
    except ExceptionGroup as group:
        refused = all(isinstance(e, ConnectionRefusedError) for e in group.exceptions)
        return {"port": port, "open": False, "reason": "refused" if refused else str(group.exceptions[-1])}
    connect_ms = (time.perf_counter() - started) * 1000
    writer.close()
    with contextlib.suppress(OSError):  # the port was open; a failed close doesn't change that
        await writer.wait_closed()
    return {"port": port, "open": True, "connect_ms": round(connect_ms, 3)}

class PortsCheck(Check):
    """Try a TCP connection to each configured port and record which ones accepted it."""
    name = "ports"
    Config = PortsConfig

    async def run(self, host, config):
        """Probe every port at once, so the run takes about one timeout however many ports are listed.

        Args:
            host: A DNS name or IP address.
            config: The ports to try and the timeout for each.

        Returns:
            {"ports": [...]}, with one probe result per port, in port order.
        """
        ports = await asyncio.gather(*(probe(host, port, config.timeout) for port in config.ports))
        return CheckResult(results={"ports": ports})
