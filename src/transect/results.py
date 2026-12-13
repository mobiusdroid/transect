"""Saving check results to check_results, and pruning old ones."""
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from transect.db import SavedResult, new_session
from transect.runner import CheckRun

PRUNE_BATCH_SIZE = 5_000

log = logging.getLogger(__name__)


def describe(e: Exception) -> str:
    """Describe a database error without the SQL and parameters SQLAlchemy adds, which would include result data.

    Only the first line of the driver's message is kept; later lines are hints and per-address retries
    that repeat the first.

    Args:
        e: The error, usually one of SQLAlchemy's DBAPIError wrappers.

    Returns:
        The driver's exception type and the first line of its message.
    """
    cause = e.orig if isinstance(e, DBAPIError) else e
    message = str(cause).strip().splitlines()
    return f"{type(cause).__name__}: {message[0] if message else ''}"


def save_runs(db: Session, runs: list[CheckRun]) -> None:
    """Save runs in one transaction. If a row's data is rejected, save the others one at a time and drop just the bad ones.

    Args:
        db: The session to save with. Each insert is committed.
        runs: The runs to save.

    Raises:
        sqlalchemy.exc.DBAPIError: For any other database error, such as the database being unreachable;
            nothing is saved.
    """
    if not runs:
        return
    try:
        _insert(db, runs)
    except (DataError, IntegrityError):
        db.rollback()
        for run in runs:
            try:
                _insert(db, [run])
            except (DataError, IntegrityError) as e:
                db.rollback()
                # saving again can't fix bad data (e.g. a \u0000 in a string, which Postgres rejects)
                log.error("result rejected by the database; not saved", extra={"fields": {
                    "host_id": run.host_id, "check_name": run.check_name, "error": describe(e)}})


def _insert(db: Session, runs: list[CheckRun]) -> None:
    """Insert runs into check_results and commit.

    Args:
        db: The session to insert with.
        runs: The runs to insert.
    """
    rows = [{"host_id": r.host_id, "check_name": r.check_name, "started_at": r.started_at,
             "duration_ms": r.duration_ms, "results": r.results, "error": r.error} for r in runs]
    # two runs of one check on one host that start in the same microsecond: keep the first, don't fail
    db.execute(insert(SavedResult).on_conflict_do_nothing(), rows)
    db.commit()


def prune(days: int, session_factory=new_session, batch_size: int = PRUNE_BATCH_SIZE) -> int:
    """Delete results older than 'days', one short transaction per batch.

    Args:
        days: Keep results from this many days back.
        session_factory: Opens a session for each batch; tests pass their own.
        batch_size: Rows to delete per transaction.

    Returns:
        How many results were deleted.
    """
    cutoff = datetime.now(UTC) - timedelta(days=days)
    key = tuple_(SavedResult.host_id, SavedResult.check_name, SavedResult.started_at)
    expired = (select(SavedResult.host_id, SavedResult.check_name, SavedResult.started_at)
               .where(SavedResult.started_at < cutoff).limit(batch_size))
    total = 0
    while True:
        with session_factory() as db, db.begin():
            deleted = db.execute(delete(SavedResult).where(key.in_(expired))).rowcount
        total += deleted
        if deleted < batch_size:
            return total
