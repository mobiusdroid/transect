"""The HTTP API: manage hosts and their checks, run checks and save their results, and read saved results."""
import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, ValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from transect.auth import require_api_key
from transect.checks import REGISTRY
from transect.db import (
    CheckInfo,
    CheckPut,
    Host,
    HostCheck,
    HostCheckResponse,
    HostCreate,
    HostResponse,
    SavedResult,
    get_db,
    get_engine,
)
from transect.docs import add_curl_examples, check_examples
from transect.logs import RESULTS_LOGGER, setup_logging_from_settings
from transect.results import describe, save_runs
from transect.runner import CheckRun, run_configured_check
from transect.settings import get_settings

log = logging.getLogger(__name__)
result_log = logging.getLogger(RESULTS_LOGGER)  # its own logger, so results can be switched on and routed apart


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Check settings, configure logging and create the database engine at startup.

    Args:
        app: The application starting up. Unused; FastAPI passes it.

    Yields:
        Nothing; the app serves requests while this is suspended.
    """
    # runs in each worker, whichever server started it. Refuses to start with missing or invalid settings,
    # rather than failing each request.
    setup_logging_from_settings(get_settings())
    # create the engine (it doesn't connect yet) before requests arrive: get_db runs in a thread pool, and
    # threads racing the first call to get_engine's @cache could each build an engine with its own pool
    get_engine()
    yield

app = FastAPI(lifespan=lifespan)

# the database can't be reached: the server is down or refusing connections (OperationalError), the
# connection broke (InterfaceError), or no pooled connection came free within the pool timeout
# (SQLAlchemy's own TimeoutError). Other database errors, such as a constraint or a missing table, are
# bugs, and stay 500s.
DATABASE_UNAVAILABLE = (OperationalError, InterfaceError, PoolTimeoutError)

# the 503 in the API docs: on every /api route (through the router) and /health. The run routes replace it
# with their own, which adds a failed save, so it has to repeat the first case.
DATABASE_UNAVAILABLE_RESPONSES = {503: {"description": "The database can't be reached"}}
RUN_RESPONSES = {503: {"description": "The database can't be reached, or (only with save=true) the checks ran "
                                      "but their results couldn't be saved"}}

async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """Answer any request that couldn't reach the database with a 503, so clients know to retry.

    Covers every route and dependency, including the API key check, which is the first to use the database.

    Args:
        request: The request that failed.
        exc: The database error, one of DATABASE_UNAVAILABLE.

    Returns:
        A 503 response with the detail "Database unavailable".
    """
    log.error("database unavailable", extra={"fields": {
        "method": request.method, "path": request.url.path, "error": describe(exc)}})
    return JSONResponse(status_code=503, content={"detail": "Database unavailable"})

for exc_class in DATABASE_UNAVAILABLE:
    app.add_exception_handler(exc_class, database_unavailable)

api = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)], responses=DATABASE_UNAVAILABLE_RESPONSES)


# FastAPI gives every parameter of a request the same session
DB = Annotated[Session, Depends(get_db)]

# off by default, so trying a check doesn't add to its history; a scheduler recording results passes save=true
Save = Annotated[bool, Query(
    description="Save the results to the database, so the results endpoints return them. "
                "Off by default; results are returned either way, and logged if TRANSECT_LOG_RESULTS is on.",
)]

def as_utc(value: datetime) -> datetime:
    """Treat a time given without a timezone as UTC.

    Args:
        value: A time from a query parameter, with or without a timezone.

    Returns:
        'value' unchanged if it has a timezone, otherwise 'value' in UTC.
    """
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value

Timestamp = Annotated[datetime, AfterValidator(as_utc)]

TIME_FORMAT = (
    "A date (`2026-11-10`) or date and time (`2026-11-10T04:05`, `2026-11-10T04:05:40Z`). "
    "Times without a timezone are UTC. For another timezone add an offset such as `-05:00` or `+02:00`; "
    "write `+` as `%2B` in a URL, or it's read as a space."
)

# a page of results ends at a (started_at, check_name) position, which is unique within a host. Paging by
# started_at alone would repeat or skip results from checks that started at the same moment.
def encode_cursor(run: CheckRun) -> str:
    """Return the cursor for the page after the one ending with 'run'.

    Args:
        run: The last result on the current page.

    Returns:
        An opaque, URL-safe cursor for the next page.
    """
    return base64.urlsafe_b64encode(json.dumps([run.started_at.isoformat(), run.check_name]).encode()).decode()

def decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Return the position a cursor points at.

    Args:
        cursor: A cursor from encode_cursor, as a client sent it back.

    Returns:
        The (started_at, check_name) of the last result on the previous page.

    Raises:
        ValueError: If 'cursor' isn't a cursor from encode_cursor.
    """
    try:
        started_at, check_name = json.loads(base64.urlsafe_b64decode(cursor))
        started_at = datetime.fromisoformat(started_at)
    except (ValueError, TypeError):
        raise ValueError("not a cursor from this API") from None
    if started_at.tzinfo is None or not isinstance(check_name, str):
        raise ValueError("not a cursor from this API")
    return started_at, check_name

RESULTS_RESPONSES = {200: {"headers": {"Link": {
    "description": 'The next page, as `<url>; rel="next"`. Only sent when the page is full (limit results).',
    "schema": {"type": "string"},
}}}}

class ResultsQuery:
    """The query parameters shared by the results endpoints.

    FastAPI reads the arguments from the query string; their descriptions are in the API docs.

    Args:
        limit: The most results to return.
        start_at: Return results from this time on (inclusive), oldest first.
        end_at: Return results before this time (exclusive).
        cursor: The cursor from the previous page's Link header.

    Attributes:
        limit: As given.
        start_at: As given.
        end_at: As given.
        after: The decoded cursor, (started_at, check_name), or None for the first page.

    Raises:
        RequestValidationError: If end_at isn't after start_at, or the cursor isn't valid (a 422).
    """

    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=1000, description="Most results to return.")] = 100,
        start_at: Annotated[Timestamp | None, Query(
            description=f"Return results from this time on (inclusive), oldest first. {TIME_FORMAT}",
            examples=["2026-11-10"],
        )] = None,
        end_at: Annotated[Timestamp | None, Query(
            description=f"Return results before this time (exclusive), newest first unless start_at is set. "
                        f"{TIME_FORMAT}",
            examples=["2026-11-11"],
        )] = None,
        cursor: Annotated[str | None, Query(
            description='Continue from the previous page. Use the URL in its `Link` header (`rel="next"`), '
                        "which keeps the other parameters.",
        )] = None,
    ):
        if start_at is not None and end_at is not None and start_at >= end_at:
            raise RequestValidationError([{
                "type": "value_error", "loc": ("query", "end_at"), "input": end_at.isoformat(),
                "msg": "end_at must be after start_at (end_at is exclusive)",
            }])
        try:
            after = None if cursor is None else decode_cursor(cursor)
        except ValueError as e:
            raise RequestValidationError([{
                "type": "value_error", "loc": ("query", "cursor"), "input": cursor, "msg": str(e),
            }]) from None
        self.limit, self.start_at, self.end_at, self.after = limit, start_at, end_at, after


def get_active_host(db: Session, host_id: int, *, lock: bool = False) -> Host:
    """Return an active host by ID.

    With 'lock', the host's row stays locked until the transaction ends (FOR NO KEY UPDATE), so requests
    that change a host or its checks run one at a time per host, and the host can't be deleted while one
    is in progress. A request that was waiting for a delete gets a 404. Saving results only takes
    FOR KEY SHARE on the host (for the foreign key), so it isn't blocked.

    Args:
        db: The request's session.
        host_id: The host's ID.
        lock: Lock the host's row until the transaction ends.

    Returns:
        The host.

    Raises:
        HTTPException: 404 if the host doesn't exist or was deleted.
    """
    query = select(Host).where(Host.id == host_id, Host.deleted_at.is_(None))
    if lock:
        query = query.with_for_update(key_share=True)
    host = db.scalar(query)
    if host is None:
        raise HTTPException(status_code=404, detail="Host not found")
    return host

def find_active_host_id(db: Session, name: str) -> int | None:
    """Look up an active host by name.

    Args:
        db: The request's session.
        name: The host's normalized name.

    Returns:
        The host's ID, or None if no active host has this name.
    """
    return db.scalar(select(Host.id).where(Host.host == name, Host.deleted_at.is_(None)))

def host_conflict(host_id: int | None) -> HTTPException:
    """Build the 409 for a host name that's taken, naming the host that has it.

    Args:
        host_id: The ID of the host that has the name. None only if that host was deleted between the
            conflict and looking it up.

    Returns:
        The exception, for the caller to raise.
    """
    return HTTPException(status_code=409, detail="Host already exists" if host_id is None
                         else f"Host already exists with id {host_id}")


def get_active_check(db: Session, host_id: int, check_name: str) -> HostCheck:
    """Return one of a host's active checks.

    Args:
        db: The request's session.
        host_id: The host's ID.
        check_name: The check's name.

    Returns:
        The check's row.

    Raises:
        HTTPException: 404 if the check isn't configured on the host or was deleted.
    """
    check = db.get(HostCheck, (host_id, check_name))
    if check is None or check.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Check not found for this host")
    return check

def get_active_checks(db: Session, host_id: int) -> Sequence[HostCheck]:
    """Return a host's active checks.

    Args:
        db: The request's session.
        host_id: The host's ID.

    Returns:
        The checks that haven't been deleted, by name.
    """
    return db.scalars(select(HostCheck)
                      .where(HostCheck.host_id == host_id, HostCheck.deleted_at.is_(None))
                      .order_by(HostCheck.check_name)).all()


def load_checks(db: Session, host_id: int, *, check_name: str | None = None) -> tuple[str, list[tuple[str, dict]]]:
    """Load the configs of one of a host's checks, or all of them, then end the transaction.

    Blocking: run_checks calls it in a worker thread.

    Args:
        db: The request's session.
        host_id: The host's ID.
        check_name: The check to load, or None for all the host's active checks.

    Returns:
        The host's name, and a (check_name, config) pair for each check.

    Raises:
        HTTPException: 404 if the host or check isn't there.
    """
    host = get_active_host(db, host_id)
    checks = get_active_checks(db, host_id) if check_name is None else [get_active_check(db, host_id, check_name)]
    configured = [(check.check_name, check.config) for check in checks]
    host_name = host.host
    # end the transaction, returning its connection to the pool while checks run (up to CHECK_TIMEOUT);
    # this expires 'host' and 'checks', so only the plain copies above are returned
    db.rollback()
    return host_name, configured

async def run_checks(db: Session, host_id: int, *, check_name: str | None = None, save: bool) -> list[CheckRun]:
    """Run one of a host's checks, or all of them at once.

    Logs each result if TRANSECT_LOG_RESULTS is on, then saves them all if 'save'.

    The database calls are blocking, so they run in FastAPI's thread pool, as sync routes do; on the event
    loop they would hold up every other request, for up to the pool timeout when no connection is free.
    The session is only ever used by one thread at a time.

    Results are logged before saving, so the log still has them if the save fails.

    Args:
        db: The request's session.
        host_id: The host's ID.
        check_name: The check to run, or None to run all the host's checks.
        save: Save the results to check_results.

    Returns:
        One run per check, in the order load_checks returned them.

    Raises:
        HTTPException: 404 if the host or check isn't there; 503 if 'save' and the results couldn't be saved.
    """
    host_name, configured = await run_in_threadpool(load_checks, db, host_id, check_name=check_name)
    runs = await asyncio.gather(*(run_configured_check(host_id, host_name, name, config)
                                  for name, config in configured))
    if result_log.isEnabledFor(logging.INFO):
        for run in runs:
            result_log.info("check failed" if run.error else "check finished",
                            extra={"fields": run.model_dump(mode="json")})
    if not save:
        return runs
    try:
        await run_in_threadpool(save_runs, db, runs)
    except DATABASE_UNAVAILABLE as e:
        log.error("saving results failed", extra={"fields": {
            "host_id": host_id, "results": len(runs), "error": describe(e)}})
        raise HTTPException(status_code=503, detail="Checks ran, but their results couldn't be saved") from None
    return runs


def query_results(db: Session, host: Host, params: ResultsQuery, *,
                  check_name: str | None = None) -> list[CheckRun]:
    """Read a page of a host's saved results.

    Oldest first from start_at if it's set, otherwise newest first.

    Args:
        db: The request's session.
        host: The host whose results to read.
        params: The time range, limit and cursor from the query string.
        check_name: Only this check's results, or None for all of them.

    Returns:
        Up to params.limit results, in order.
    """
    query = select(SavedResult).where(SavedResult.host_id == host.id)
    if check_name is not None:
        query = query.where(SavedResult.check_name == check_name)
    if params.start_at is not None:
        query = query.where(SavedResult.started_at >= params.start_at)
    if params.end_at is not None:
        query = query.where(SavedResult.started_at < params.end_at)
    forward = params.start_at is not None
    if params.after is not None:
        started_at, check_name = params.after
        tie = SavedResult.check_name > check_name if forward else SavedResult.check_name < check_name
        past = SavedResult.started_at > started_at if forward else SavedResult.started_at < started_at
        query = query.where(or_(past, and_(SavedResult.started_at == started_at, tie)))
    # check_name breaks ties between checks that started at the same moment, so the order is stable
    if forward:
        query = query.order_by(SavedResult.started_at.asc(), SavedResult.check_name.asc())
    else:
        query = query.order_by(SavedResult.started_at.desc(), SavedResult.check_name.desc())
    return [
        CheckRun(host_id=host.id, host=host.host, check_name=row.check_name,
                 started_at=row.started_at.astimezone(UTC),  # whatever the database session's timezone
                 duration_ms=row.duration_ms, results=row.results, error=row.error)
        for row in db.scalars(query.limit(params.limit))
    ]

def link_next_page(request: Request, response: Response, page: list[CheckRun], limit: int) -> None:
    """Send the next page's URL in a Link header if this page is full, so there may be more.

    Args:
        request: The request for this page; the next page's URL keeps its query parameters.
        response: The response to add the header to.
        page: The results on this page.
        limit: The most results a page holds.
    """
    if len(page) == limit:
        url = request.url.include_query_params(cursor=encode_cursor(page[-1]))
        response.headers["Link"] = f'<{url.path}?{url.query}>; rel="next"'  # relative, so it's right behind a proxy


@app.get("/health", responses=DATABASE_UNAVAILABLE_RESPONSES)
def health(db: DB):
    """Report whether the API is up and can reach its database. Public, for load balancers and container health checks.

    \f

    Args:
        db: The request's session.

    Returns:
        {"status": "ok"}. If the database can't be reached, database_unavailable answers 503 instead.
    """
    db.execute(select(1))  # if the database can't be reached, database_unavailable makes this a 503
    return {"status": "ok"}


@api.get("/checks", response_model=list[CheckInfo])
def get_checks():
    """List the installed check modules and the config each one accepts.

    \f

    Returns:
        One CheckInfo per installed check, by name. Each schema forbids unknown keys, as PUT does.
    """
    return [
        CheckInfo(name=name, config_schema={**cls.Config.model_json_schema(), "additionalProperties": False})
        for name, cls in sorted(REGISTRY.items())
    ]


@api.get("/hosts", response_model=list[HostResponse])
def get_hosts(db: DB):
    """List all active (not deleted) hosts, by ID.

    \f

    Args:
        db: The request's session.

    Returns:
        The active hosts.
    """
    # without an ORDER BY, Postgres returns rows in whatever order it finds them, which changes as rows are updated
    return db.scalars(select(Host).where(Host.deleted_at.is_(None)).order_by(Host.id)).all()

@api.post("/hosts", response_model=HostResponse, status_code=201)
def create_host(body: HostCreate, db: DB):
    """Create a new host (a DNS name or IP address). URLs and host:port are rejected with 422.

    \f

    Args:
        body: The host to add, already normalized by HostCreate.
        db: The request's session.

    Returns:
        The new host.

    Raises:
        HTTPException: 409 if an active host already has this name.
    """
    existing_id = find_active_host_id(db, body.host)
    if existing_id is not None:
        raise host_conflict(existing_id)
    host = Host(host=body.host)
    db.add(host)
    try:
        db.commit()
    except IntegrityError:  # another request added the same host after the check above
        db.rollback()
        raise host_conflict(find_active_host_id(db, body.host)) from None
    db.refresh(host)
    return host

@api.delete("/hosts/{host_id}", status_code=204)
def delete_host(host_id: int, db: DB):
    """Soft-delete a host and its checks by the host's ID. The rows are kept so IDs are never reused.

    \f

    Args:
        host_id: The host's ID.
        db: The request's session.

    Raises:
        HTTPException: 404 if the host doesn't exist or was already deleted.
    """
    host = get_active_host(db, host_id, lock=True)  # waits for any PUT on its checks to finish
    host.deleted_at = func.now()
    # in the same transaction, so nothing that reads host_checks sees active checks on a deleted host
    db.execute(update(HostCheck)
               .where(HostCheck.host_id == host_id, HostCheck.deleted_at.is_(None))
               .values(deleted_at=func.now()))
    db.commit()


# TODO: endpoints to add a check to every host, and to remove a check from every host

@api.get("/hosts/{host_id}/checks", response_model=list[HostCheckResponse])
def get_host_checks(host_id: int, db: DB):
    """List a host's checks. Checks whose module was removed are included with available=false.

    \f

    Args:
        host_id: The host's ID.
        db: The request's session.

    Returns:
        The host's active checks, by name.

    Raises:
        HTTPException: 404 if the host doesn't exist or was deleted.
    """
    get_active_host(db, host_id)
    return get_active_checks(db, host_id)

@api.get("/hosts/{host_id}/checks/{check_name}", response_model=HostCheckResponse)
def get_host_check(host_id: int, check_name: str, db: DB):
    """Return one of a host's checks. A check whose module was removed is returned with available=false.

    \f

    Args:
        host_id: The host's ID.
        check_name: The check's name.
        db: The request's session.

    Returns:
        The check.

    Raises:
        HTTPException: 404 if the host or the check isn't there.
    """
    get_active_host(db, host_id)
    return get_active_check(db, host_id, check_name)

@api.put("/hosts/{host_id}/checks/{check_name}", response_model=HostCheckResponse)
def put_host_check(host_id: int, check_name: str, body: Annotated[CheckPut, Body(openapi_examples=check_examples())],
                   db: DB, response: Response):
    """Add a check to a host, or replace its settings. Returns 201 if created, 200 if replaced.

    \f

    Args:
        host_id: The host's ID.
        check_name: The check to add or replace; it must be installed.
        body: The check's config, validated here against the check's Config.
        db: The request's session.
        response: The response, whose status code is set to 201 or 200.

    Returns:
        The check as saved.

    Raises:
        HTTPException: 404 if the check isn't installed, or the host doesn't exist or was deleted.
        RequestValidationError: If the config isn't valid for the check (a 422).
    """
    # validate before taking the lock, so a bad request never holds it
    cls = REGISTRY.get(check_name)
    if cls is None:
        raise HTTPException(status_code=404, detail=f"Unknown check: {check_name}")
    try:
        config = cls.Config.model_validate(body.config, extra="forbid")
    except ValidationError as e:
        errors = e.errors(include_url=False, include_context=False)
        # located under the request body, as FastAPI does for errors it finds itself
        raise RequestValidationError([{**err, "loc": ("body", "config", *err["loc"])} for err in errors]) from None

    # locked, so two PUTs to this host can't both see no row and both insert one, and a host deleted
    # meanwhile can't be left with an active check
    get_active_host(db, host_id, lock=True)
    check = db.get(HostCheck, (host_id, check_name))
    created = check is None or check.deleted_at is not None
    if check is None:
        check = HostCheck(host_id=host_id, check_name=check_name)
        db.add(check)
    check.config = config.model_dump(mode="json")
    check.deleted_at = None
    db.commit()
    db.refresh(check)
    response.status_code = 201 if created else 200
    return check

@api.delete("/hosts/{host_id}/checks/{check_name}", status_code=204)
def delete_host_check(host_id: int, check_name: str, db: DB):
    """Stop running a check on a host. Works even if the check's module was removed; results history is kept.

    \f

    Args:
        host_id: The host's ID.
        check_name: The check's name.
        db: The request's session.

    Raises:
        HTTPException: 404 if the host or the check isn't there.
    """
    get_active_host(db, host_id, lock=True)  # every change to a host's checks holds its lock, see get_active_host
    check = get_active_check(db, host_id, check_name)
    check.deleted_at = func.now()
    db.commit()


@api.post("/hosts/{host_id}/run", response_model=list[CheckRun], responses=RUN_RESPONSES)
async def run_host_checks(host_id: int, db: DB, save: Save = False):
    """Run every check on a host once, right now, at the same time. With save=true, the results are saved.

    Failed checks still return 200, with 'error' set, and are saved too. Checks whose module was removed are included as errors. With save=true, returns 503 if the results couldn't be saved.

    \f

    Args:
        host_id: The host's ID.
        db: The request's session.
        save: Save the results to the database.

    Returns:
        One run per check on the host.

    Raises:
        HTTPException: 404 if the host isn't there; 503 if 'save' and the results couldn't be saved.
    """
    return await run_checks(db, host_id, save=save)

@api.post("/hosts/{host_id}/checks/{check_name}/run", response_model=CheckRun, responses=RUN_RESPONSES)
async def run_host_check(host_id: int, check_name: str, db: DB, save: Save = False):
    """Run one of a host's checks once, right now. With save=true, the result is saved.

    A failed check still returns 200, with 'error' set, and is saved too, as is a check whose module was removed. With save=true, returns 503 if the result couldn't be saved.

    \f

    Args:
        host_id: The host's ID.
        check_name: The check to run.
        db: The request's session.
        save: Save the result to the database.

    Returns:
        The run.

    Raises:
        HTTPException: 404 if the host or the check isn't there; 503 if 'save' and the result couldn't be saved.
    """
    [run] = await run_checks(db, host_id, check_name=check_name, save=save)
    return run


@api.get("/hosts/{host_id}/results", response_model=list[CheckRun], responses=RESULTS_RESPONSES)
def get_host_results(host_id: int, params: Annotated[ResultsQuery, Depends()], db: DB,
                     request: Request, response: Response):
    """List a host's saved results for all its checks, including checks since deleted.

    With no times given, returns the newest results, newest first. With start_at, returns results from that time on, oldest first; with end_at, results before that time, newest first. With both, returns results in that range, oldest first. limit caps the count either way; for more, follow the `Link` header to the next page.

    Results are saved by the run endpoints when called with save=true.

    \f

    Args:
        host_id: The host's ID.
        params: The time range, limit and cursor.
        db: The request's session.
        request: The request, used to build the next page's URL.
        response: The response the Link header is added to.

    Returns:
        A page of results.

    Raises:
        HTTPException: 404 if the host doesn't exist or was deleted.
    """
    host = get_active_host(db, host_id)
    page = query_results(db, host, params)
    link_next_page(request, response, page, params.limit)
    return page

@api.get("/hosts/{host_id}/checks/{check_name}/results", response_model=list[CheckRun], responses=RESULTS_RESPONSES)
def get_host_check_results(host_id: int, check_name: str, params: Annotated[ResultsQuery, Depends()], db: DB,
                           request: Request, response: Response):
    """List a host's saved results for one check. History is kept after the check is deleted.

    Times and ordering work as for all of a host's results. An unknown check name returns an empty list.

    \f

    Args:
        host_id: The host's ID.
        check_name: The check whose results to return. Any name is accepted.
        params: The time range, limit and cursor.
        db: The request's session.
        request: The request, used to build the next page's URL.
        response: The response the Link header is added to.

    Returns:
        A page of results.

    Raises:
        HTTPException: 404 if the host doesn't exist or was deleted.
    """
    host = get_active_host(db, host_id)
    page = query_results(db, host, params, check_name=check_name)
    link_next_page(request, response, page, params.limit)
    return page


app.include_router(api)
add_curl_examples(app)
