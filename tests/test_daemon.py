import asyncio
import logging
import signal
import subprocess
import sys
from types import SimpleNamespace
from typing import ClassVar

from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.exc import OperationalError

from transect.checks import REGISTRY
from transect.checks.base import Check, CheckResult
from transect.daemon import OutageLog, Scheduler, load_checks, run, run_one
from transect.db import Host, HostCheck


def row(host_id=1, check_name="status_code", interval_seconds=60, config=None):
    return SimpleNamespace(host_id=host_id, host="example.com", check_name=check_name,
                           config=config or {}, interval_seconds=interval_seconds)

def test_load_checks_skips_deleted_hosts_and_checks(db):
    with db() as session:
        session.add_all([Host(id=1, host="a.example"), Host(id=2, host="b.example", deleted_at=func.now())])
        session.add_all([
            HostCheck(host_id=1, check_name="status_code", config={"scheme": "https"}, interval_seconds=60),
            HostCheck(host_id=1, check_name="old_check", config={}, interval_seconds=60, deleted_at=func.now()),
            HostCheck(host_id=2, check_name="status_code", config={}, interval_seconds=60),  # host deleted
        ])
        session.commit()
    rows = load_checks(db)
    assert [(r.host_id, r.host, r.check_name, r.config, r.interval_seconds) for r in rows] == [
        (1, "a.example", "status_code", {"scheme": "https"}, 60),
    ]

def test_due_respects_interval():
    s = Scheduler()
    rows = [row(interval_seconds=60)]
    assert len(s.due(rows, now=1000)) == 1  # never run: due immediately
    s.last_started[(1, "status_code")] = 1000
    assert s.due(rows, now=1059) == []
    assert len(s.due(rows, now=1060)) == 1

def test_due_skips_check_still_running():
    s = Scheduler()
    s.running[(1, "status_code")] = object()
    assert s.due([row()], now=1000) == []

def test_due_warns_once_about_unavailable_module(caplog):
    s = Scheduler()
    rows = [row(check_name="removed_check"), row(host_id=2, check_name="removed_check")]
    assert s.due(rows, now=1000) == []
    assert s.due(rows, now=2000) == []
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.fields["check_name"] for r in warnings] == ["removed_check"]

def test_due_forgets_deleted_checks():
    s = Scheduler()
    s.last_started = {(1, "status_code"): 1000, (2, "status_code"): 1000}
    s.due([row(host_id=1)], now=1001)
    assert set(s.last_started) == {(1, "status_code")}

def test_config_fills_defaults_and_ignores_removed_fields():
    config = REGISTRY["status_code"].Config.model_validate({"scheme": "https", "timeout": 2, "field_the_module_dropped": 1})
    assert config.model_dump() == {"scheme": "https", "port": None, "path": "/", "timeout": 2.0, "follow_redirects": True}

def test_run_one_turns_invalid_config_into_error(caplog):
    caplog.set_level(logging.INFO)  # caplog only captures WARNING and above by default
    asyncio.run(run_one(1, "example.com", REGISTRY["status_code"], {"scheme": "https", "timeout": "soon"}))  # must not raise
    assert caplog.records[-1].getMessage() == "check failed"
    assert caplog.records[-1].fields["error"].startswith("ValidationError")

class _EchoConfig(BaseModel):
    greeting: str = "hi"

class _EchoCheck(Check):
    name = "echo_check"
    Config = _EchoConfig

    hosts_seen: ClassVar[list[str]] = []

    async def run(self, host, config):
        self.hosts_seen.append(host)
        return CheckResult(results={"greeting": config.greeting})

def test_run_one_passes_host_and_stored_config_to_module(caplog):
    caplog.set_level(logging.INFO)
    _EchoCheck.hosts_seen.clear()
    asyncio.run(run_one(1, "example.com", _EchoCheck, {"greeting": "hello"}))
    assert _EchoCheck.hosts_seen == ["example.com"]
    assert caplog.records[-1].fields["results"] == {"greeting": "hello"}

def test_scheduler_runs_due_checks_and_clears_running(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setitem(REGISTRY, "echo_check", _EchoCheck)
    async def scenario():
        s = Scheduler()
        for r, cls in s.due([row(check_name="echo_check")], now=1000):
            s.start(r, cls, now=1000)
        assert (1, "echo_check") in s.running
        await asyncio.sleep(0.01)
        return s
    s = asyncio.run(scenario())
    assert s.running == {}
    assert s.last_started == {(1, "echo_check"): 1000}
    assert caplog.records[-1].fields["results"] == {"greeting": "hi"}

class _SlowCheck(Check):
    name = "slow_check"
    Config = _EchoConfig

    async def run(self, host, config):
        await asyncio.sleep(60)
        return CheckResult(results={})

def test_run_cancels_checks_still_running_after_the_grace_period(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setitem(REGISTRY, "slow_check", _SlowCheck)
    monkeypatch.setattr("transect.daemon.load_checks", lambda: [row(check_name="slow_check")])
    async def scenario():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, stop.set)
        # returns long before the check's 60s or a 5s tick
        await asyncio.wait_for(run(stop, grace_seconds=0.1), timeout=5)
    asyncio.run(scenario())
    messages = {r.getMessage(): r.fields for r in caplog.records if hasattr(r, "fields")}
    assert messages["daemon stopping"] == {"running_checks": 1, "grace_seconds": 0.1}
    assert messages["cancelled checks still running after the grace period"] == {"cancelled_checks": 1}

def run_briefly_with_load(monkeypatch, load):
    """Run the daemon with 'load' as load_checks until its first tick is over."""
    monkeypatch.setattr("transect.daemon.load_checks", load)
    async def scenario():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.05, stop.set)
        await asyncio.wait_for(run(stop), timeout=5)
    asyncio.run(scenario())

def refused():
    return OperationalError("SELECT ...", {}, ConnectionRefusedError("connection refused"))

def test_database_outage_is_logged_in_one_line(monkeypatch, caplog):
    def load():
        raise refused()
    run_briefly_with_load(monkeypatch, load)
    (failure,) = [r for r in caplog.records if r.getMessage().startswith("loading checks failed")]
    assert failure.exc_info is None  # no traceback
    assert failure.fields["error"] == "ConnectionRefusedError: connection refused"

FAILED = "loading checks failed; retrying every 5s, will log again in 60s if still failing"

def outage_messages(caplog):
    return [(r.getMessage(), r.fields["failures"], r.fields["failing_seconds"])
            for r in caplog.records if r.name == "transect.daemon"]

def test_outage_log_repeats_at_most_every_interval(caplog):
    caplog.set_level(logging.INFO)
    outage = OutageLog(interval=60)
    for now in range(1000, 1130, 5):  # failing every 5s tick for 2 minutes
        outage.failed(refused(), now)
    assert outage_messages(caplog) == [
        (FAILED, 1, 0),
        (FAILED, 13, 60),
        (FAILED, 25, 120),
    ]

def test_outage_log_reports_recovery_once_and_starts_over(caplog):
    caplog.set_level(logging.INFO)
    outage = OutageLog(interval=60)
    outage.recovered(990)  # no outage yet: nothing to report
    outage.failed(refused(), 1000)
    outage.failed(refused(), 1005)
    outage.recovered(1010)
    outage.recovered(1015)
    outage.failed(refused(), 1020)  # a new outage is logged at once, not 60s after the last one
    assert outage_messages(caplog) == [
        (FAILED, 1, 0),
        ("loading checks recovered", 2, 10),
        (FAILED, 1, 0),
    ]

def test_unexpected_load_error_keeps_its_traceback(monkeypatch, caplog):
    def load():
        raise KeyError("bug")
    run_briefly_with_load(monkeypatch, load)
    (failure,) = [r for r in caplog.records if r.getMessage().startswith("loading checks failed")]
    assert failure.exc_info is not None

def test_sigterm_stops_the_daemon_and_flushes_its_logs():
    # a subprocess, because the fix is about what happens to a real process when it's signalled
    script = """
from transect import daemon
from transect.logs import setup_logging
setup_logging()
daemon.load_checks = lambda: []
daemon.main()
"""
    proc = subprocess.Popen([sys.executable, "-c", script], stderr=subprocess.PIPE, text=True)
    try:
        assert "daemon started" in proc.stderr.readline()
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0  # a normal exit, not killed by the signal
        assert "daemon stopping" in proc.stderr.read()  # written by the log thread before exit
    finally:
        proc.kill()
