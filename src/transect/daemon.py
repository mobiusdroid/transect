"""The daemon: reloads checks from the config DB every tick and runs each on its own interval."""
import asyncio
import logging
import signal
import time
from functools import partial

from sqlalchemy import Row, select
from sqlalchemy.exc import DBAPIError

from transect.checks import REGISTRY
from transect.checks.base import Check
from transect.db import Host, HostCheck, new_session
from transect.logs import RESULTS_LOGGER
from transect.results import ResultWriter, describe
from transect.runner import run_check

TICK_SECONDS = 5  # how often to look for due checks; also the smallest effective interval
# on stop, how long running checks get to finish (and be saved); with the final save, it stays
# under the 10s that `docker stop` waits before killing the process
SHUTDOWN_GRACE_SECONDS = 5
# while the database is down, loads still retry every tick, but the error is logged at most this often
OUTAGE_LOG_SECONDS = 60

log = logging.getLogger(__name__)
result_log = logging.getLogger(RESULTS_LOGGER)  # its own logger, so results can be routed apart from other logs


def load_checks(session_factory=new_session) -> list[Row]:
    """Read every active check on an active host from the config DB."""
    with session_factory() as db:
        return db.execute(
            select(HostCheck.host_id, Host.host, HostCheck.check_name, HostCheck.config, HostCheck.interval_seconds)
            .join(Host, Host.id == HostCheck.host_id)
            .where(Host.deleted_at.is_(None), HostCheck.deleted_at.is_(None))
        ).all()

async def run_one(host_id: int, host: str, cls: type[Check], config: dict,
                  writer: ResultWriter | None = None) -> None:
    """Run one check, log its result or error, and queue it for saving if saving is on."""
    run = await run_check(host_id, host, cls, config)
    result_log.info("check failed" if run.error else "check finished", extra={"fields": run.model_dump(mode="json")})
    if writer is not None:
        writer.add(run)


class Scheduler:
    """Starts each check on its own interval. State lives in memory; the config DB is only read."""

    def __init__(self, writer: ResultWriter | None = None) -> None:
        self.writer = writer
        self.last_started: dict[tuple[int, str], float] = {}
        self.running: dict[tuple[int, str], asyncio.Task] = {}
        self.warned_unavailable: set[str] = set()

    def due(self, rows: list[Row], now: float) -> list[tuple[Row, type[Check]]]:
        """Pick the checks to start now: interval elapsed, module installed, previous run finished."""
        due = []
        for row in rows:
            cls = REGISTRY.get(row.check_name)
            if cls is None:
                if row.check_name not in self.warned_unavailable:
                    log.warning("skipping check %r: no module in transect.checks provides it", row.check_name,
                                extra={"fields": {"check_name": row.check_name}})
                    self.warned_unavailable.add(row.check_name)
                continue
            key = (row.host_id, row.check_name)
            if key in self.running:
                continue
            last = self.last_started.get(key)
            if last is None or now - last >= row.interval_seconds:
                due.append((row, cls))
        active = {(row.host_id, row.check_name) for row in rows}
        self.last_started = {key: t for key, t in self.last_started.items() if key in active}
        return due

    def start(self, row: Row, cls: type[Check], now: float) -> None:
        """Start a check as a background task and record when it started."""
        key = (row.host_id, row.check_name)
        self.last_started[key] = now
        task = asyncio.create_task(run_one(row.host_id, row.host, cls, row.config, self.writer))
        self.running[key] = task
        task.add_done_callback(partial(self._finished, key))

    def _finished(self, key: tuple[int, str], task: asyncio.Task) -> None:
        """Forget a finished task, logging any exception it raised."""
        del self.running[key]
        # run_one turns check failures into results, so an exception here is a daemon bug
        if not task.cancelled() and task.exception() is not None:
            log.error("check task raised", exc_info=task.exception(),
                      extra={"fields": {"check_name": key[1], "host_id": key[0]}})


class OutageLog:
    """Logs database errors from loading checks without flooding the log while the database is down.

    The first failure is logged at once, then at most every 'interval' seconds while loads keep failing, with how many have failed and for how long. Recovery is logged once.
    """

    def __init__(self, interval: float = OUTAGE_LOG_SECONDS) -> None:
        self.interval = interval
        self.started: float | None = None  # when the current outage began; None while loads succeed
        self.last_logged = 0.0
        self.failures = 0

    def failed(self, e: DBAPIError, now: float) -> None:
        """Record a failed load, logging it if it's the first or 'interval' has passed since the last log."""
        if self.started is None:
            self.started = now
        self.failures += 1
        if self.failures == 1 or now - self.last_logged >= self.interval:
            self.last_logged = now
            log.error("loading checks failed; retrying every %gs, will log again in %gs if still failing",
                      TICK_SECONDS, self.interval, extra={"fields": {
                "error": describe(e), "failures": self.failures, "failing_seconds": round(now - self.started)}})

    def recovered(self, now: float) -> None:
        """Record a successful load, logging the end of an outage if there was one."""
        if self.started is not None:
            log.info("loading checks recovered", extra={"fields": {
                "failures": self.failures, "failing_seconds": round(now - self.started)}})
            self.started = None
            self.failures = 0


async def run(stop: asyncio.Event, save_results: bool = False,
              grace_seconds: float = SHUTDOWN_GRACE_SECONDS) -> None:
    """Every TICK_SECONDS, reload checks from the config DB and start the due ones, until 'stop' is set.

    A failed load is retried next tick. On stop, running checks get 'grace_seconds' to finish before they're cancelled, then any results not yet saved are saved.
    """
    writer = ResultWriter() if save_results else None
    if writer is not None:
        writer.start()
    scheduler = Scheduler(writer)
    outage = OutageLog()
    while not stop.is_set():
        try:
            rows = load_checks()
        except DBAPIError as e:
            outage.failed(e, time.monotonic())
        except Exception:
            log.exception("loading checks failed")  # anything else is a bug, so keep the traceback
        else:
            now = time.monotonic()
            outage.recovered(now)
            for row, cls in scheduler.due(rows, now):
                scheduler.start(row, cls, now)
        try:
            await asyncio.wait_for(stop.wait(), TICK_SECONDS)  # sleeps a tick, but wakes as soon as stop is set
        except TimeoutError:
            pass

    running = list(scheduler.running.values())
    log.info("daemon stopping", extra={"fields": {"running_checks": len(running), "grace_seconds": grace_seconds}})
    if running:
        _, pending = await asyncio.wait(running, timeout=grace_seconds)
        if pending:
            log.warning("cancelled checks still running after the grace period",
                        extra={"fields": {"cancelled_checks": len(pending)}})
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    if writer is not None:
        await writer.close()

async def serve(save_results: bool = False) -> None:
    """Run until SIGTERM (docker stop, systemd) or SIGINT (Ctrl+C), then stop cleanly."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("daemon started", extra={"fields": {"save_results": save_results}})
    await run(stop, save_results)

def main(save_results: bool = False) -> None:
    """Run the daemon until it's signalled to stop.

    Returning normally, rather than being killed by the signal, lets the atexit handler in
    transect.logs write out log records still queued for the background thread.
    """
    asyncio.run(serve(save_results))
