import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain, repeat
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from transect.checks import REGISTRY
from transect.checks.base import Check, CheckResult
from transect.daemon import run
from transect.db import Host, SavedResult
from transect.results import ResultWriter, prune
from transect.runner import CheckRun

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def host_id(db):
    with db() as session:
        host = Host(host="example.com")
        session.add(host)
        session.commit()
        return host.id

def check_run(host_id, seconds=0, check_name="echo_check", results=None, error=None):
    return CheckRun(host_id=host_id, host="example.com", check_name=check_name,
                    started_at=T0 + timedelta(seconds=seconds), duration_ms=1.5,
                    results=results if results is not None else {"n": seconds}, error=error)

def saved(db):
    with db() as session:
        return session.scalars(select(SavedResult).order_by(SavedResult.started_at)).all()

async def until(condition, timeout=2.0):
    """Wait for condition() to become true, failing after 'timeout' seconds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)

def failing_session():
    raise OperationalError("connect", {}, ConnectionRefusedError("server down"))


def test_flush_saves_every_field(db, host_id):
    writer = ResultWriter(db)
    writer.add(check_run(host_id, results={"status": 200, "nested": [1, {"a": None}]}))
    writer.add(check_run(host_id, seconds=1, error="TimeoutError: timed out"))
    asyncio.run(writer.flush())
    rows = saved(db)
    assert [(r.host_id, r.check_name, r.started_at, r.duration_ms, r.results, r.error) for r in rows] == [
        (host_id, "echo_check", T0, 1.5, {"status": 200, "nested": [1, {"a": None}]}, None),
        (host_id, "echo_check", T0 + timedelta(seconds=1), 1.5, {"n": 1}, "TimeoutError: timed out"),
    ]
    assert writer.buffer == []

def test_full_batch_is_saved_without_waiting_for_the_timer(db, host_id):
    async def scenario():
        writer = ResultWriter(db, flush_seconds=60, batch_size=2)
        writer.start()
        writer.add(check_run(host_id, 0))
        writer.add(check_run(host_id, 1))
        await until(lambda: len(saved(db)) == 2)
        await writer.close()
    asyncio.run(scenario())

def test_timer_saves_a_partial_batch(db, host_id):
    async def scenario():
        writer = ResultWriter(db, flush_seconds=0.05)
        writer.start()
        writer.add(check_run(host_id))
        await until(lambda: len(saved(db)) == 1)
        await writer.close()
    asyncio.run(scenario())

def test_close_saves_what_is_buffered(db, host_id):
    async def scenario():
        writer = ResultWriter(db, flush_seconds=60)
        writer.start()
        writer.add(check_run(host_id))
        await writer.close()
    asyncio.run(scenario())
    assert len(saved(db)) == 1

def test_failed_save_keeps_results_for_the_next_flush(db, host_id, caplog):
    sessions = iter([failing_session, db, db])
    writer = ResultWriter(lambda: next(sessions)())
    writer.add(check_run(host_id))
    asyncio.run(writer.flush())
    assert len(writer.buffer) == 1
    assert saved(db) == []
    failure = next(r for r in caplog.records if r.getMessage().startswith("saving results failed"))
    assert failure.fields == {"error": "ConnectionRefusedError: server down", "buffered": 1}
    asyncio.run(writer.flush())
    assert writer.buffer == []
    assert len(saved(db)) == 1

def test_failing_writer_waits_for_the_timer_instead_of_retrying_every_batch(db, host_id):
    sessions = chain([failing_session], repeat(db))
    writer = ResultWriter(lambda: next(sessions)(), batch_size=1)
    writer.add(check_run(host_id))
    assert writer._wake.is_set()  # a full batch wakes the flush loop
    asyncio.run(writer.flush())  # fails
    writer._wake.clear()
    writer.add(check_run(host_id, 1))
    assert not writer._wake.is_set()  # so the database isn't retried in a tight loop
    asyncio.run(writer.flush())  # succeeds
    writer.add(check_run(host_id, 2))
    assert writer._wake.is_set()

def test_full_buffer_drops_the_oldest_results(host_id, caplog):
    writer = ResultWriter(failing_session, max_buffered=3)
    for seconds in range(5):
        writer.add(check_run(host_id, seconds))
    asyncio.run(writer.flush())
    assert [r.started_at for r in writer.buffer] == [T0 + timedelta(seconds=s) for s in (2, 3, 4)]
    dropped = next(r for r in caplog.records if r.getMessage().startswith("result buffer full"))
    assert dropped.fields == {"dropped": 2}

def test_rejected_rows_are_dropped_and_the_rest_saved(db, host_id, caplog):
    writer = ResultWriter(db)
    writer.add(check_run(host_id, 0))
    writer.add(check_run(host_id, 1, results={"banner": "a\x00b"}))  # Postgres can't store \u0000
    writer.add(check_run(999, 2))  # no such host: the foreign key rejects it
    writer.add(check_run(host_id, 3))
    asyncio.run(writer.flush())
    assert [r.started_at for r in saved(db)] == [T0, T0 + timedelta(seconds=3)]
    assert writer.buffer == []
    rejected = [r.fields for r in caplog.records if r.getMessage().startswith("result rejected")]
    assert [(f["host_id"], f["error"].split(":")[0]) for f in rejected] == [
        (host_id, "UntranslatableCharacter"), (999, "ForeignKeyViolation")]

def test_saving_the_same_result_twice_keeps_one_row(db, host_id):
    writer = ResultWriter(db)
    for _ in range(2):  # as a retry would, after a commit whose reply was lost
        writer.add(check_run(host_id))
        asyncio.run(writer.flush())
    assert len(saved(db)) == 1


class _EchoConfig(BaseModel):
    pass

class _QuickCheck(Check):
    name = "quick_check"
    Config = _EchoConfig

    async def run(self, host, config):
        await asyncio.sleep(0.1)  # still running when the daemon is stopped
        return CheckResult(results={"ok": True})

def run_daemon(db, monkeypatch, host_id, **kwargs):
    """Run the daemon with one quick_check, stopping it as soon as the check has started."""
    monkeypatch.setitem(REGISTRY, _QuickCheck.name, _QuickCheck)
    row = SimpleNamespace(host_id=host_id, host="example.com", check_name=_QuickCheck.name,
                          config={}, interval_seconds=60)
    monkeypatch.setattr("transect.daemon.load_checks", lambda: [row])
    monkeypatch.setattr("transect.daemon.ResultWriter", partial(ResultWriter, db))
    async def scenario():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, stop.set)
        await asyncio.wait_for(run(stop, **kwargs), timeout=5)
    asyncio.run(scenario())

def test_daemon_saves_results_when_saving_is_on(db, monkeypatch, host_id):
    # the check is still running at stop; the grace period lets it finish, and the final flush saves it
    run_daemon(db, monkeypatch, host_id, save_results=True, grace_seconds=2)
    assert [(r.host_id, r.check_name, r.results) for r in saved(db)] == [(host_id, "quick_check", {"ok": True})]

def test_daemon_saves_nothing_when_saving_is_off(db, monkeypatch, host_id):
    run_daemon(db, monkeypatch, host_id, grace_seconds=2)
    assert saved(db) == []

def test_checks_cancelled_after_the_grace_period_are_not_saved(db, monkeypatch, host_id):
    run_daemon(db, monkeypatch, host_id, save_results=True, grace_seconds=0)
    assert saved(db) == []


def test_prune_deletes_only_expired_results_in_batches(db, host_id):
    now = datetime.now(UTC)
    with db() as session:
        session.add_all(
            SavedResult(host_id=host_id, check_name="echo_check", started_at=now - timedelta(days=days, minutes=m),
                        duration_ms=1, results={})
            for days, m in [(31, 1), (31, 2), (31, 3), (40, 0), (365, 0), (29, 0), (0, 1)]
        )
        session.commit()
    assert prune(30, db, batch_size=2) == 5
    with db() as session:
        assert session.scalar(select(func.count()).select_from(SavedResult)) == 2
    assert prune(30, db, batch_size=2) == 0
