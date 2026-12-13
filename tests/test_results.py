from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from transect.db import Host, SavedResult
from transect.results import prune, save_runs
from transect.runner import CheckRun

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def host_id(db):
    """The ID of a new host, example.com."""
    with db() as session:
        host = Host(host="example.com")
        session.add(host)
        session.commit()
        return host.id

def check_run(host_id, seconds=0, check_name="echo_check", results=None, error=None):
    """Build a run of a check on example.com.

    Args:
        host_id: The host's ID.
        seconds: When the run started, in seconds after T0.
        check_name: The check's name.
        results: The run's results, or None for {"n": seconds}.
        error: The run's error.

    Returns:
        The run.
    """
    return CheckRun(host_id=host_id, host="example.com", check_name=check_name,
                    started_at=T0 + timedelta(seconds=seconds), duration_ms=1.5,
                    results=results if results is not None else {"n": seconds}, error=error)

def saved(db):
    """Return every saved result, oldest first.

    Args:
        db: The session factory.

    Returns:
        The saved rows.
    """
    with db() as session:
        return session.scalars(select(SavedResult).order_by(SavedResult.started_at)).all()

def failing_execute(*args, **kwargs):
    """Stand in for Session.execute, failing as an unreachable database would.

    Raises:
        OperationalError: Always.
    """
    raise OperationalError("insert", {}, ConnectionRefusedError("server down"))


def test_save_runs_saves_every_field(db, host_id):
    """save_runs saves every field of every run."""
    with db() as session:
        save_runs(session, [check_run(host_id, results={"status": 200, "nested": [1, {"a": None}]}),
                            check_run(host_id, seconds=1, error="TimeoutError: timed out")])
    rows = saved(db)
    assert [(r.host_id, r.check_name, r.started_at, r.duration_ms, r.results, r.error) for r in rows] == [
        (host_id, "echo_check", T0, 1.5, {"status": 200, "nested": [1, {"a": None}]}, None),
        (host_id, "echo_check", T0 + timedelta(seconds=1), 1.5, {"n": 1}, "TimeoutError: timed out"),
    ]

def test_save_runs_with_nothing_to_save(db):
    """save_runs with no runs saves nothing and doesn't fail."""
    with db() as session:
        save_runs(session, [])
    assert saved(db) == []

def test_rejected_rows_are_dropped_and_the_rest_saved(db, host_id, caplog):
    """Rows the database rejects are logged and dropped, and the rest are saved."""
    with db() as session:
        save_runs(session, [
            check_run(host_id, 0),
            check_run(host_id, 1, results={"banner": "a\x00b"}),  # Postgres can't store \u0000
            check_run(999, 2),  # no such host: the foreign key rejects it
            check_run(host_id, 3),
        ])
    assert [r.started_at for r in saved(db)] == [T0, T0 + timedelta(seconds=3)]
    rejected = [r.fields for r in caplog.records if r.getMessage().startswith("result rejected")]
    assert [(f["host_id"], f["error"].split(":")[0]) for f in rejected] == [
        (host_id, "UntranslatableCharacter"), (999, "ForeignKeyViolation")]

def test_saving_the_same_result_twice_keeps_one_row(db, host_id):
    """Saving the same result twice keeps one row and doesn't fail."""
    for _ in range(2):  # as two runs starting in the same microsecond would
        with db() as session:
            save_runs(session, [check_run(host_id)])
    assert len(saved(db)) == 1

def test_database_errors_other_than_bad_data_are_raised(host_id):
    """Database errors other than rejected data are raised."""
    session = SimpleNamespace(execute=failing_execute, rollback=lambda: None)
    with pytest.raises(OperationalError):
        save_runs(session, [check_run(host_id)])


def test_prune_deletes_only_expired_results_in_batches(db, host_id):
    """Pruning deletes only results older than the retention period, in batches, and counts them."""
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
