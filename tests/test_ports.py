import asyncio
import contextlib
import re
import socket
import time

import pytest
from pydantic import ValidationError

from transect.checks import REGISTRY
from transect.checks.ports import PortsCheck, PortsConfig
from transect.runner import run_check


def closed_port() -> int:
    """Return a local port that nothing is listening on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def run(host, ports, timeout=1.0, runner=asyncio.run):
    return runner(PortsCheck().run(host, PortsConfig(ports=ports, timeout=timeout))).results["ports"]

# the standard loop, and uvloop, which uvicorn runs the API on when it's installed (it is, through fastapi[standard])
RUNNERS = [pytest.param(asyncio.run, id="asyncio")]
with contextlib.suppress(ImportError):
    import uvloop
    RUNNERS.append(pytest.param(uvloop.run, id="uvloop"))

def test_is_registered():
    assert REGISTRY["ports"] is PortsCheck

def test_config_sorts_and_removes_duplicate_ports():
    assert PortsConfig(ports=[443, 22, 443]).ports == [22, 443]

@pytest.mark.parametrize("config, message", [
    ({}, "Field required"),
    ({"ports": []}, "at least 1 item"),
    ({"ports": [0]}, "greater than or equal to 1"),
    ({"ports": [65536]}, "less than or equal to 65535"),
    ({"ports": list(range(1, 102))}, "at most 100 items"),
    ({"ports": [22], "timeout": 0}, "greater than 0"),
    ({"ports": [22], "timeout": 11}, "less than or equal to 10"),
])
def test_rejects_invalid_config(config, message):
    with pytest.raises(ValidationError, match=re.escape(message)):
        PortsConfig(**config)

@pytest.mark.parametrize("runner", RUNNERS)
def test_reports_open_and_closed_ports_in_one_run(runner):
    async def scenario():
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            return port, await PortsCheck().run("127.0.0.1", PortsConfig(ports=[port, closed]))

    closed = closed_port()
    port, result = runner(scenario())
    entries = {entry["port"]: entry for entry in result.results["ports"]}
    assert entries[port]["open"] is True
    assert entries[port]["connect_ms"] >= 0
    assert entries[closed] == {"port": closed, "open": False, "reason": "refused"}

@pytest.mark.parametrize("runner", RUNNERS)
def test_refused_on_a_name_with_several_addresses(runner):
    # localhost may resolve to both ::1 and 127.0.0.1; every address must refuse for the port to count as refused
    port = closed_port()
    assert run("localhost", [port], runner=runner) == [{"port": port, "open": False, "reason": "refused"}]

async def hang(*args, **kwargs):
    await asyncio.sleep(60)

def test_ports_are_probed_concurrently_and_time_out_individually(monkeypatch):
    monkeypatch.setattr("transect.checks.ports.connect", hang)
    started = time.perf_counter()
    result = run("example.com", list(range(1, 21)), timeout=0.05)
    assert time.perf_counter() - started < 0.5  # one at a time would take at least 1s
    assert all(entry["reason"] == "timeout" for entry in result)

def test_failed_dns_lookup_is_one_error_for_the_run(monkeypatch):
    async def no_such_host(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    monkeypatch.setattr("transect.checks.ports.connect", no_such_host)
    run_result = asyncio.run(run_check(1, "nope.example", PortsCheck, {"ports": [22, 80]}))
    assert run_result.results == {}
    assert run_result.error.startswith("gaierror:")

@pytest.mark.parametrize("runner", RUNNERS)
def test_results_pass_the_runner_validation(runner):
    port = closed_port()
    run_result = runner(run_check(1, "127.0.0.1", PortsCheck, {"ports": [port]}))
    assert run_result.error is None
    assert run_result.results == {"ports": [{"port": port, "open": False, "reason": "refused"}]}
