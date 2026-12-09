"""The HTTP API: manage hosts and their checks, run checks and save their results, and read saved results."""
import asyncio
import json
import logging
from collections.abc import Sequence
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
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import AfterValidator, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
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
from transect.logs import RESULTS_LOGGER, setup_logging_from_settings
from transect.results import describe, save_runs
from transect.runner import CheckRun, run_configured_check
from transect.settings import get_settings

log = logging.getLogger(__name__)
result_log = logging.getLogger(RESULTS_LOGGER)  # its own logger, so results can be switched on and routed apart


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Check settings, configure logging and create the database engine at startup."""
    # runs in each worker, whichever server started it. Refuses to start with missing or invalid settings,
    # rather than failing each request.
    setup_logging_from_settings(get_settings())
    # create the engine (it doesn't connect yet) before requests arrive: get_db runs in a thread pool, and
    # threads racing the first call to get_engine's @cache could each build an engine with its own pool
    get_engine()
    yield

app = FastAPI(lifespan=lifespan)

# every /api route needs an API key; routes outside it (just /health for now) are public
api = APIRouter(prefix="/api", dependencies=[Depends(require_api_key)])

# the request's database session; FastAPI gives every parameter of a request the same one
DB = Annotated[Session, Depends(get_db)]

# the database can't be reached: a driver error, or no pooled connection free within the pool timeout
# (SQLAlchemy's own TimeoutError, which isn't a DBAPIError)
DATABASE_UNAVAILABLE = (DBAPIError, PoolTimeoutError)

def first_example(schema: dict) -> dict:
    """Return a JSON schema's first example, or {} if it has none (missing or an empty list)."""
    return (schema.get("examples") or [{}])[0]

def check_examples() -> dict:
    """Build one request body example per installed check for the API docs, from each Config's schema.

    A Config with no examples, or an empty list, gets an empty config rather than stopping the app loading.
    """
    return {
        name: {"summary": name, "value": {
            "config": first_example(cls.Config.model_json_schema()),
        }}
        for name, cls in sorted(REGISTRY.items())
    }

def get_active_host(db: Session, host_id: int, lock: bool = False) -> Host:
    """Return the host, or 404 if it doesn't exist or was deleted.

    With 'lock', the host's row stays locked until the transaction ends (FOR NO KEY UPDATE), so requests
    that change a host or its checks run one at a time per host, and the host can't be deleted while one
    is in progress. A request that was waiting for a delete gets a 404. Saving results only takes
    FOR KEY SHARE on the host (for the foreign key), so it isn't blocked.
    """
    query = select(Host).where(Host.id == host_id, Host.deleted_at.is_(None))
    if lock:
        query = query.with_for_update(key_share=True)
    host = db.scalar(query)
    if host is None:
        raise HTTPException(status_code=404, detail="Host not found")
    return host

def active_host_id(db: Session, name: str) -> int | None:
    """Return the ID of the active host with this name, or None if there isn't one."""
    return db.scalar(select(Host.id).where(Host.host == name, Host.deleted_at.is_(None)))

def host_exists(host_id: int | None) -> HTTPException:
    """The 409 for a host name that's taken, naming the host that has it.

    The ID is None only if that host was deleted between the conflict and looking it up.
    """
    return HTTPException(status_code=409, detail="Host already exists" if host_id is None
                         else f"Host already exists with id {host_id}")

def get_active_check(db: Session, host_id: int, check_name: str) -> HostCheck:
    """Return the host's check, or 404 if it isn't configured or was deleted."""
    check = db.get(HostCheck, (host_id, check_name))
    if check is None or check.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Check not found for this host")
    return check

def get_active_checks(db: Session, host_id: int) -> Sequence[HostCheck]:
    """Return the host's checks that haven't been deleted, by name."""
    return db.scalars(select(HostCheck)
                      .where(HostCheck.host_id == host_id, HostCheck.deleted_at.is_(None))
                      .order_by(HostCheck.check_name)).all()

def load_checks(db: Session, host_id: int, *, check_name: str | None = None) -> tuple[str, list[tuple[str, dict]]]:
    """Return the host's name and (name, config) for one of its checks, or all if 'check_name' is None.

    404 if the host or check isn't there. Blocking: run_checks calls it in a worker thread.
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
    """Run one of a host's checks, or all at once if 'check_name' is None, and return the runs.

    Logs each result if TRANSECT_LOG_RESULTS is on, then saves them all if 'save'.

    The database calls are blocking, so they run in FastAPI's thread pool, as sync routes do; on the event
    loop they would hold up every other request, for up to the pool timeout when no connection is free.
    The session is only ever used by one thread at a time.

    Results are logged before saving, so the log still has them if the save fails. A failed save is a 503.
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

def as_utc(value: datetime) -> datetime:
    """Treat a time given without a timezone as UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value

Timestamp = Annotated[datetime, AfterValidator(as_utc)]

TIME_FORMAT = (
    "A date (`2026-11-10`) or date and time (`2026-11-10T04:05`, `2026-11-10T04:05:40Z`). "
    "Times without a timezone are UTC. For another timezone add an offset such as `-05:00` or `+02:00`; "
    "write `+` as `%2B` in a URL, or it's read as a space."
)

class ResultsQuery:
    """The query parameters shared by the results endpoints."""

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
    ):
        if start_at is not None and end_at is not None and start_at >= end_at:
            raise RequestValidationError([{
                "type": "value_error", "loc": ("query", "end_at"), "input": end_at.isoformat(),
                "msg": "end_at must be after start_at (end_at is exclusive)",
            }])
        self.limit, self.start_at, self.end_at = limit, start_at, end_at

def query_results(db: Session, host: Host, params: ResultsQuery, check_name: str | None = None) -> list[CheckRun]:
    """Read a host's saved results, oldest first from start_at if it's set, otherwise newest first."""
    query = select(SavedResult).where(SavedResult.host_id == host.id)
    if check_name is not None:
        query = query.where(SavedResult.check_name == check_name)
    if params.start_at is not None:
        query = query.where(SavedResult.started_at >= params.start_at)
    if params.end_at is not None:
        query = query.where(SavedResult.started_at < params.end_at)
    # check_name breaks ties between checks that started at the same moment, so the order is stable
    if params.start_at is not None:
        query = query.order_by(SavedResult.started_at.asc(), SavedResult.check_name.asc())
    else:
        query = query.order_by(SavedResult.started_at.desc(), SavedResult.check_name.desc())
    return [
        CheckRun(host_id=host.id, host=host.host, check_name=row.check_name,
                 started_at=row.started_at.astimezone(UTC),  # whatever the database session's timezone
                 duration_ms=row.duration_ms, results=row.results, error=row.error)
        for row in db.scalars(query.limit(params.limit))
    ]

@app.get("/health", responses={503: {"description": "The database can't be reached"}})
def health(db: DB):
    """Report whether the API is up and can reach its database. Public, for load balancers and container health checks."""
    try:
        db.execute(select(1))
    except DATABASE_UNAVAILABLE as e:
        log.warning("health check failed", extra={"fields": {"error": describe(e)}})
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    return {"status": "ok"}

@api.get("/checks", response_model=list[CheckInfo])
def get_checks():
    """List the installed check modules and the config each one accepts."""
    checks = []
    for name, cls in sorted(REGISTRY.items()):
        schema = cls.Config.model_json_schema()
        schema["additionalProperties"] = False
        checks.append(CheckInfo(name=name, config_schema=schema))
    return checks

@api.get("/hosts", response_model=list[HostResponse])
def get_hosts(db: DB):
    """List all active (not deleted) hosts, by ID."""
    # without an ORDER BY, Postgres returns rows in whatever order it finds them, which changes as rows are updated
    return db.scalars(select(Host).where(Host.deleted_at.is_(None)).order_by(Host.id)).all()

@api.post("/hosts", response_model=HostResponse, status_code=201)
def create_host(body: HostCreate, db: DB):
    """Create a new host (a DNS name or IP address). URLs and host:port are rejected with 422."""
    existing_id = active_host_id(db, body.host)
    if existing_id is not None:
        raise host_exists(existing_id)
    host = Host(host=body.host)
    db.add(host)
    try:
        db.commit()
    except IntegrityError:  # another request added the same host after the check above
        db.rollback()
        raise host_exists(active_host_id(db, body.host)) from None
    db.refresh(host)
    return host

@api.delete("/hosts/{host_id}", status_code=204)
def delete_host(host_id: int, db: DB):
    """Soft-delete a host and its checks by the host's ID. The rows are kept so IDs are never reused."""
    host = get_active_host(db, host_id, lock=True)  # waits for any PUT on its checks to finish
    host.deleted_at = func.now()
    # in the same transaction, so nothing that reads host_checks sees active checks on a deleted host
    db.execute(update(HostCheck)
               .where(HostCheck.host_id == host_id, HostCheck.deleted_at.is_(None))
               .values(deleted_at=func.now()))
    db.commit()

# TODO: endpoints to add a check to every host, and to remove a check from every host

@api.get("/hosts/{host_id}/results", response_model=list[CheckRun])
def get_host_results(host_id: int, params: Annotated[ResultsQuery, Depends()], db: DB):
    """List a host's saved results for all its checks, including checks since deleted.

    With no times given, returns the newest results, newest first. With start_at, returns results from that time on, oldest first; with end_at, results before that time, newest first. With both, returns results in that range, oldest first. limit caps the count either way.

    Results are saved by the run endpoints when called with save=true.
    """
    host = get_active_host(db, host_id)
    return query_results(db, host, params)

@api.get("/hosts/{host_id}/checks/{check_name}/results", response_model=list[CheckRun])
def get_host_check_results(host_id: int, check_name: str, params: Annotated[ResultsQuery, Depends()], db: DB):
    """List a host's saved results for one check. History is kept after the check is deleted.

    Times and ordering work as for all of a host's results. An unknown check name returns an empty list.
    """
    host = get_active_host(db, host_id)
    return query_results(db, host, params, check_name)

@api.get("/hosts/{host_id}/checks", response_model=list[HostCheckResponse])
def get_host_checks(host_id: int, db: DB):
    """List a host's checks. Checks whose module was removed are included with available=false."""
    get_active_host(db, host_id)
    return get_active_checks(db, host_id)

@api.get("/hosts/{host_id}/checks/{check_name}", response_model=HostCheckResponse)
def get_host_check(host_id: int, check_name: str, db: DB):
    """Return one of a host's checks. A check whose module was removed is returned with available=false."""
    get_active_host(db, host_id)
    return get_active_check(db, host_id, check_name)

RUN_RESPONSES = {503: {"description": "The checks ran, but their results couldn't be saved (only with save=true)"}}

# off by default, so trying a check doesn't add to its history; a scheduler recording results passes save=true
Save = Annotated[bool, Query(
    description="Save the results to the database, so the results endpoints return them. "
                "Off by default; results are returned either way, and logged if TRANSECT_LOG_RESULTS is on.",
)]

@api.post("/hosts/{host_id}/run", response_model=list[CheckRun], responses=RUN_RESPONSES)
async def run_host_checks(host_id: int, db: DB, save: Save = False):
    """Run every check on a host once, right now, at the same time. With save=true, the results are saved.

    Failed checks still return 200, with 'error' set, and are saved too. Checks whose module was removed are included as errors. With save=true, returns 503 if the results couldn't be saved.
    """
    return await run_checks(db, host_id, save=save)

@api.post("/hosts/{host_id}/checks/{check_name}/run", response_model=CheckRun, responses=RUN_RESPONSES)
async def run_host_check(host_id: int, check_name: str, db: DB, save: Save = False):
    """Run one of a host's checks once, right now. With save=true, the result is saved.

    A failed check still returns 200, with 'error' set, and is saved too, as is a check whose module was removed. With save=true, returns 503 if the result couldn't be saved.
    """
    [run] = await run_checks(db, host_id, check_name=check_name, save=save)
    return run

@api.put("/hosts/{host_id}/checks/{check_name}", response_model=HostCheckResponse)
def put_host_check(host_id: int, check_name: str, body: Annotated[CheckPut, Body(openapi_examples=check_examples())],
                   db: DB, response: Response):
    """Add a check to a host, or replace its settings. Returns 201 if created, 200 if replaced."""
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
    """Stop running a check on a host. Works even if the check's module was removed; results history is kept."""
    get_active_host(db, host_id, lock=True)  # every change to a host's checks holds its lock, see get_active_host
    check = get_active_check(db, host_id, check_name)
    check.deleted_at = func.now()
    db.commit()

app.include_router(api)

def curl_command(method: str, url: str, body: dict | None = None, auth: bool = False) -> str:
    """Return the curl command for one request, sending $TRANSECT_API_KEY if 'auth'."""
    command = f"curl -X {method.upper()} {url}"
    if auth:
        command += ' -H "Authorization: Bearer $TRANSECT_API_KEY"'
    if body is not None:
        command += f""" -H "Content-Type: application/json" -d '{json.dumps(body)}'"""
    return command

def curl_commands(method: str, url: str, operation: dict, models: dict) -> list[str]:
    """Return example curl commands for an endpoint: one per named body example, otherwise just one."""
    auth = "security" in operation  # FastAPI lists the bearer scheme on routes that require a key
    content = operation.get("requestBody", {}).get("content", {}).get("application/json")
    if content is None:
        return [curl_command(method, url, auth=auth)]
    if "examples" in content:  # named after the check they configure, see check_examples
        return [curl_command(method, url.replace("{check_name}", name), example["value"], auth)
                for name, example in content["examples"].items()]
    model = models.get(content["schema"].get("$ref", "").rsplit("/", 1)[-1], {})
    return [curl_command(method, url, first_example(model), auth)]

def add_curl_examples(app: FastAPI, base_url: str = "http://127.0.0.1:8000") -> None:
    """Append example curl commands to every endpoint's description in the API docs."""
    generate = app.openapi

    def openapi() -> dict:
        """Generate the schema once, adding the commands, and reuse it after that."""
        if app.openapi_schema:
            return app.openapi_schema
        schema = generate()
        models = schema.get("components", {}).get("schemas", {})
        for path, operations in schema["paths"].items():
            for method, operation in operations.items():
                commands = "\n".join(curl_commands(method, f"{base_url}{path}", operation, models))
                operation["description"] = f"{operation.get('description', '')}\n\n```bash\n{commands}\n```"
        return schema

    app.openapi = openapi

add_curl_examples(app)
