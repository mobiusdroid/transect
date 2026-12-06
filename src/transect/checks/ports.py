"""The ports check: whether a host accepts TCP connections on each configured port."""
import asyncio
import contextlib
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
        """Store each port once, in order, however the client listed them."""
        return sorted(set(ports))

async def probe(host: str, port: int, timeout: float) -> dict:
    """Try one TCP connection and describe the outcome. A failed DNS lookup is raised, since it isn't about this port."""
    started = time.perf_counter()
    try:
        # all_errors keeps the reason for each address; otherwise a dual-stack host hides "refused" in a generic OSError
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port, all_errors=True), timeout)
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
        """Probe every port at once, so the run takes about one timeout however many ports are listed."""
        ports = await asyncio.gather(*(probe(host, port, config.timeout) for port in config.ports))
        return CheckResult(results={"ports": ports})
