"""Saving check results to check_results, and pruning old ones.

Only the daemon saves results. Runs from POST /api/hosts/{id}/run are never saved, so nothing
in transect.api imports this module.
"""
import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError

from transect.db import SavedResult, new_session
from transect.runner import CheckRun

FLUSH_SECONDS = 5  # save buffered results at least this often
BATCH_SIZE = 500  # rows per insert transaction; a full batch is saved without waiting for the timer
MAX_BUFFERED = 10_000  # while the database is unreachable, keep at most this many results, dropping the oldest
PRUNE_BATCH_SIZE = 5_000  # rows per delete transaction

log = logging.getLogger(__name__)


def describe(e: Exception) -> str:
    """The first line of the driver's message, without the SQL and parameters SQLAlchemy adds, which would include result data. Later lines are hints and per-address retries that repeat the first."""    
    cause = e.orig if isinstance(e, DBAPIError) else e
    message = str(cause).strip().splitlines()
    return f"{type(cause).__name__}: {message[0] if message else ''}"


class ResultWriter:
    """Buffers results in memory and saves them in batches, so checks never wait on the database.

    A failed save is retried at the next flush; until then results are kept, up to MAX_BUFFERED.
    """

    def __init__(self, session_factory=new_session, flush_seconds: float = FLUSH_SECONDS,
                 batch_size: int = BATCH_SIZE, max_buffered: int = MAX_BUFFERED) -> None:
        self.session_factory = session_factory
        self.flush_seconds = flush_seconds
        self.batch_size = batch_size
        self.max_buffered = max_buffered
        self.buffer: list[CheckRun] = []
        self._wake = asyncio.Event()
        self._stopping = False
        self._failing = False  # after a failed save, wait for the timer instead of retrying on every full batch
        self._task: asyncio.Task | None = None

    def add(self, run: CheckRun) -> None:
        """Queue one result. Never blocks or raises."""
        self.buffer.append(run)
        if len(self.buffer) >= self.batch_size and not self._failing:
            self._wake.set()

    def start(self) -> None:
        """Start flushing in the background."""
        self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        """Stop the background flushing and save what's left. Call after every check has finished."""
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            await self._task
        await self.flush()  # anything added while the loop's last flush was running
        if self.buffer:
            log.error("results not saved at shutdown", extra={"fields": {"lost": len(self.buffer)}})

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.wait_for(self._wake.wait(), self.flush_seconds)
            except TimeoutError:
                pass
            self._wake.clear()
            await self.flush()

    async def flush(self) -> None:
        """Save everything buffered, one transaction per batch. On failure, keep the rest for the next flush."""
        while self.buffer:
            batch = self.buffer[:self.batch_size]
            del self.buffer[:len(batch)]
            try:
                # in a thread, so the event loop keeps starting checks while the database works
                await asyncio.to_thread(self._save, batch)
            except Exception as e:  # noqa: BLE001 - any failure is retried; the daemon must keep running
                self.buffer[:0] = batch
                self._drop_oldest()
                self._failing = True
                log.error("saving results failed; retrying at the next flush",
                          extra={"fields": {"error": describe(e), "buffered": len(self.buffer)}})
                return
            self._failing = False

    def _drop_oldest(self) -> None:
        overflow = len(self.buffer) - self.max_buffered
        if overflow > 0:
            del self.buffer[:overflow]
            log.error("result buffer full; dropped the oldest results", extra={"fields": {"dropped": overflow}})

    def _save(self, batch: list[CheckRun]) -> None:
        """Insert a batch. If a row's data is rejected, save the others one at a time and drop just the bad ones."""
        try:
            self._insert(batch)
        except (DataError, IntegrityError):
            for run in batch:
                try:
                    self._insert([run])
                except (DataError, IntegrityError) as e:
                    # retrying can't fix bad data (e.g. a \u0000 in a string, which Postgres rejects)
                    log.error("result rejected by the database; not saved", extra={"fields": {
                        "host_id": run.host_id, "check_name": run.check_name, "error": describe(e)}})

    def _insert(self, runs: list[CheckRun]) -> None:
        rows = [{"host_id": r.host_id, "check_name": r.check_name, "started_at": r.started_at,
                 "duration_ms": r.duration_ms, "results": r.results, "error": r.error} for r in runs]
        with self.session_factory() as db, db.begin():
            # a retry after a commit whose reply was lost would repeat rows; skip them instead of failing
            db.execute(insert(SavedResult).on_conflict_do_nothing(), rows)


def prune(days: int, session_factory=new_session, batch_size: int = PRUNE_BATCH_SIZE) -> int:
    """Delete results older than 'days', one short transaction per batch. Returns how many were deleted."""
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
