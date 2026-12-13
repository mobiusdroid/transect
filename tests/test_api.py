import json
import logging
import shlex
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.exc import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    ProgrammingError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from transect.api import (
    app,
    delete_host,
    find_active_host_id,
    get_active_host,
    get_db,
    load_checks,
)
from transect.auth import create_api_key, record_use
from transect.checks import REGISTRY
from transect.checks.base import Check, CheckResult
from transect.db import ApiKey, Host, HostCheck, SavedResult
from transect.docs import check_examples, curl_commands
from transect.logs import RESULTS_LOGGER
from transect.results import save_runs
from transect.runner import CheckRun, run_configured_check

HTTPS = {"config": {"scheme": "https"}}  # smallest valid status_code body

@pytest.fixture
def anon_client(db):
    """A client that sends no API key."""
    def override_get_db():
        """Give the request a session on the test database.

        Yields:
            The session.
        """
        with db() as session:
            yield session
    app.dependency_overrides[get_db] = override_get_db
    yield TestClient(app)
    app.dependency_overrides.clear()

@pytest.fixture
def token(db):
    """A valid API key's token."""
    with db() as session:
        return create_api_key(session, "tests")[1]

@pytest.fixture
def client(anon_client, token):
    """A client that sends a valid API key with every request."""
    anon_client.headers["Authorization"] = f"Bearer {token}"
    return anon_client

@pytest.fixture
def host_id(client):
    """The ID of a new host, example.com."""
    return client.post("/api/hosts", json={"host": "example.com"}).json()["id"]

@pytest.mark.parametrize("host, stored", [
    ("example.com", "example.com"),
    ("WWW.Example.COM.", "www.example.com"),  # case and trailing dot normalized
    ("localhost", "localhost"),
    ("bücher.example", "bücher.example"),
    ("192.0.2.1", "192.0.2.1"),
    ("2001:DB8:0:0::1", "2001:db8::1"),
    ("[::1]", "::1"),
])
def test_create_host_accepts_dns_names_and_ips(client, host, stored):
    """POST /api/hosts accepts DNS names and IP addresses, and stores them normalized."""
    r = client.post("/api/hosts", json={"host": host})
    assert r.status_code == 201
    assert r.json()["host"] == stored

@pytest.mark.parametrize("host, reason", [
    ("https://example.com", "not a URL"),
    ("example.com/health", "not a URL"),
    ("user@example.com", "not a URL"),
    ("example.com:443", "without a port"),
    ("-bad.example", "not a valid DNS name"),
    ("a..example", "not a valid DNS name"),
    ("under_score.example", "not a valid DNS name"),
    ("", "not a valid DNS name"),
])
def test_create_host_rejects_urls_and_invalid_names(client, host, reason):
    """POST /api/hosts rejects URLs, ports and invalid names with a 422."""
    r = client.post("/api/hosts", json={"host": host})
    assert r.status_code == 422
    assert reason in r.json()["detail"][0]["msg"]

def test_create_host_rejects_duplicate_until_deleted(client, host_id):
    """A host name can't be added twice until the host is deleted."""
    r = client.post("/api/hosts", json={"host": "EXAMPLE.com"})
    assert r.status_code == 409
    assert r.json()["detail"] == f"Host already exists with id {host_id}"
    client.delete(f"/api/hosts/{host_id}")
    assert client.post("/api/hosts", json={"host": "example.com"}).status_code == 201

def test_duplicate_added_at_the_same_time_names_the_existing_host(client, host_id, monkeypatch):
    """A duplicate caught by the unique index on insert still gets a 409 naming the existing host."""
    lookups = []

    def missed_the_first_time(db, name):  # as if the other request hadn't committed yet when we looked
        """Stand in for find_active_host_id, missing the host the first time it's called.

        Args:
            db: The request's session.
            name: The host name to look up.

        Returns:
            None the first time, as if the other request hadn't committed yet; after that, the real lookup.
        """
        lookups.append(name)
        return None if len(lookups) == 1 else find_active_host_id(db, name)

    monkeypatch.setattr("transect.api.find_active_host_id", missed_the_first_time)
    r = client.post("/api/hosts", json={"host": "example.com"})
    assert r.status_code == 409  # the unique index caught it on insert
    assert r.json()["detail"] == f"Host already exists with id {host_id}"
    assert len(lookups) == 2

def test_database_rejects_duplicate_active_hosts(db):
    """The database lets a deleted host's name be reused, but not shared by two active hosts."""
    with db() as session:
        session.add_all([Host(host="a.example", deleted_at=func.now()), Host(host="a.example")])
        session.commit()  # a deleted duplicate is fine
        session.add(Host(host="a.example"))
        with pytest.raises(IntegrityError):
            session.commit()

def test_hosts_are_listed_by_id(client, db):
    """GET /api/hosts lists hosts by ID, even after a row is updated."""
    ids = [client.post("/api/hosts", json={"host": host}).json()["id"] for host in ("a.example", "b.example")]
    with db() as session:  # Postgres writes an updated row at the end of the table, so unordered it comes last
        session.get(Host, ids[0]).host = "c.example"
        session.commit()
    assert [host["id"] for host in client.get("/api/hosts").json()] == ids

def test_list_available_checks(client):
    """GET /api/checks lists each check's config schema, which forbids unknown keys."""
    checks = {c["name"]: c for c in client.get("/api/checks").json()}
    status_code = checks["status_code"]
    assert set(status_code) == {"name", "config_schema"}
    assert {"scheme", "port", "path", "timeout"} <= set(status_code["config_schema"]["properties"])
    assert status_code["config_schema"]["anyOf"] == [{"required": ["scheme"]}, {"required": ["port"]}]
    assert status_code["config_schema"]["additionalProperties"] is False

def test_put_creates_then_replaces(client, host_id):
    """PUT creates a check with its defaults filled in (201), then replaces its config (200)."""
    r = client.put(f"/api/hosts/{host_id}/checks/status_code", json=HTTPS)
    assert r.status_code == 201
    body = r.json()
    assert body["check_name"] == "status_code"
    assert set(body) == {"check_name", "config", "created_at", "updated_at", "available"}
    assert body["config"] == {  # stored with defaults filled in
        "scheme": "https", "port": None, "path": "/", "timeout": 10.0, "follow_redirects": True,
    }
    assert body["available"] is True

    r = client.put(f"/api/hosts/{host_id}/checks/status_code",
                   json={"config": {"port": 80, "path": "/health", "timeout": 2}})
    assert r.status_code == 200
    assert r.json()["config"] == {
        "scheme": "http", "port": 80, "path": "/health", "timeout": 2.0, "follow_redirects": True,
    }

def test_get_lists_checks(client, host_id):
    """GET /api/hosts/{host_id}/checks lists the host's checks."""
    assert client.get(f"/api/hosts/{host_id}/checks").json() == []
    client.put(f"/api/hosts/{host_id}/checks/status_code", json=HTTPS)
    assert [c["check_name"] for c in client.get(f"/api/hosts/{host_id}/checks").json()] == ["status_code"]

def test_get_one_check(client, host_id):
    """GET of one check returns it as PUT saved it."""
    put = client.put(f"/api/hosts/{host_id}/checks/status_code", json=HTTPS).json()
    r = client.get(f"/api/hosts/{host_id}/checks/status_code")
    assert r.status_code == 200
    assert r.json() == put

def test_get_one_check_not_configured_or_deleted(client, host_id):
    """GET of a check that isn't configured, or was deleted, is a 404."""
    url = f"/api/hosts/{host_id}/checks/status_code"
    assert client.get(url).status_code == 404
    client.put(url, json=HTTPS)
    client.delete(url)
    r = client.get(url)
    assert r.status_code == 404
    assert r.json()["detail"] == "Check not found for this host"

def test_ports_check_is_configured_through_the_generic_route(client, host_id):
    """The ports check is configured and validated through the same route as any check."""
    url = f"/api/hosts/{host_id}/checks/ports"
    assert client.put(url, json={"config": {"ports": [443, 22, 443]}}).status_code == 201
    assert client.get(url).json()["config"] == {"ports": [22, 443], "timeout": 3.0}
    assert client.put(url, json={"config": {"ports": []}}).status_code == 422

def test_delete_then_put_restores(client, host_id):
    """PUT after DELETE restores the check, with only the new config, as a creation."""
    client.put(f"/api/hosts/{host_id}/checks/status_code", json={"config": {"scheme": "https", "path": "/old"}})
    assert client.delete(f"/api/hosts/{host_id}/checks/status_code").status_code == 204
    assert client.get(f"/api/hosts/{host_id}/checks").json() == []
    assert client.delete(f"/api/hosts/{host_id}/checks/status_code").status_code == 404

    r = client.put(f"/api/hosts/{host_id}/checks/status_code", json=HTTPS)
    assert r.status_code == 201  # restoring a deleted check counts as creating it
    assert r.json()["config"]["path"] == "/"  # replaced, not merged with the old settings

@pytest.mark.parametrize("body, loc", [
    ({"config": {"scheme": "https", "timeout": "soon"}}, ["body", "config", "timeout"]),
    ({"config": {"scheme": "https", "timout": 2}}, ["body", "config", "timout"]),  # typo in a key
    ({"interval_seconds": 60, **HTTPS}, ["body", "interval_seconds"]),  # removed; rejected, not ignored
    ({}, ["body", "config"]),  # status_code needs a scheme or a port
    ({"config": {"port": 8080}}, ["body", "config"]),  # port 8080 doesn't imply a scheme
], ids=["wrong-type", "unknown-key", "removed-interval", "no-scheme-or-port", "port-without-scheme"])
def test_put_rejects_invalid_body(client, host_id, body, loc):
    """An invalid PUT body is a 422 that locates the problem in the body."""
    r = client.put(f"/api/hosts/{host_id}/checks/status_code", json=body)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == loc

def test_put_unknown_check(client, host_id):
    """PUT of a check that isn't installed is a 404."""
    r = client.put(f"/api/hosts/{host_id}/checks/nope", json={})
    assert r.status_code == 404
    assert r.json()["detail"] == "Unknown check: nope"

@pytest.mark.parametrize("method", ["get", "get_one", "put", "delete"])
def test_missing_or_deleted_host(client, host_id, method):
    """The check routes return 404 for a host that doesn't exist or was deleted."""
    paths = {"get": "/api/hosts/{}/checks", "get_one": "/api/hosts/{}/checks/status_code",
             "put": "/api/hosts/{}/checks/status_code", "delete": "/api/hosts/{}/checks/status_code"}
    kwargs = {"json": HTTPS} if method == "put" else {}
    call = getattr(client, method.removesuffix("_one"))
    assert call(paths[method].format(999), **kwargs).status_code == 404
    client.delete(f"/api/hosts/{host_id}")
    assert call(paths[method].format(host_id), **kwargs).status_code == 404

def test_check_whose_module_was_removed(client, db, host_id):
    """A check whose module was removed is listed as unavailable, can't be PUT, and can still be deleted."""
    with db() as session:
        session.add(HostCheck(host_id=host_id, check_name="removed_check", config={}))
        session.commit()
    [check] = client.get(f"/api/hosts/{host_id}/checks").json()
    assert check["available"] is False
    assert client.get(f"/api/hosts/{host_id}/checks/removed_check").json()["available"] is False
    assert client.put(f"/api/hosts/{host_id}/checks/removed_check", json={}).status_code == 404
    assert client.delete(f"/api/hosts/{host_id}/checks/removed_check").status_code == 204  # can still clean it up

def test_deleting_a_host_deletes_its_checks(client, db, host_id):
    """Deleting a host soft-deletes all its checks."""
    client.put(f"/api/hosts/{host_id}/checks/status_code", json=HTTPS)
    client.put(f"/api/hosts/{host_id}/checks/ports", json={"config": {"ports": [443]}})
    assert client.delete(f"/api/hosts/{host_id}").status_code == 204
    with db() as session:
        checks = session.scalars(select(HostCheck).where(HostCheck.host_id == host_id)).all()
    assert len(checks) == 2
    assert all(check.deleted_at is not None for check in checks)  # soft-deleted, not removed

# The race tests hold a host's lock in one session, as a request in progress would, and send requests from
# other threads. Without the lock those requests finish at once; with it they wait until it's released.

WAIT = 0.5  # seconds; ample for an unblocked request to finish, so one still running is waiting for the lock

def blocked(future) -> bool:
    """Wait WAIT seconds for a background request to finish.

    Args:
        future: The background request.

    Returns:
        True if it's still running, so it's waiting for a lock.
    """
    return not wait([future], timeout=WAIT).done

@pytest.fixture
def background():
    """A thread pool for requests that will wait on a lock. Shut down (waiting for them) after host_lock."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        yield pool

@pytest.fixture
def host_lock(db, host_id, background):
    """A session holding host_id's row lock; commit() releases it.

    Depends on 'background' so it's released before the pool waits for its threads, which would otherwise
    wait forever.
    """
    session = db()
    get_active_host(session, host_id, lock=True)
    yield session
    session.rollback()
    session.close()

def test_concurrent_puts_of_a_new_check_take_turns(client, host_id, host_lock, background):
    """Two PUTs of a new check wait for the host lock; then one creates the check and the other replaces it."""
    url = f"/api/hosts/{host_id}/checks/status_code"
    puts = [background.submit(client.put, url, json=HTTPS) for _ in range(2)]
    assert all(blocked(put) for put in puts)
    host_lock.commit()
    # one creates the check and the other replaces it; without the lock, both insert and one is a 500
    assert sorted(put.result(timeout=10).status_code for put in puts) == [200, 201]

def test_put_waiting_on_a_host_being_deleted_is_a_404(client, db, host_id, host_lock, background):
    """A PUT waiting on a host being deleted is a 404, and the deleted host isn't given the check."""
    put = background.submit(client.put, f"/api/hosts/{host_id}/checks/status_code", json=HTTPS)
    assert blocked(put)
    delete_host(host_id, host_lock)  # what DELETE /api/hosts/{host_id} runs, in the session holding the lock
    assert put.result(timeout=10).status_code == 404
    with db() as session:  # the deleted host wasn't given a check
        assert session.scalars(select(HostCheck).where(HostCheck.host_id == host_id)).all() == []

def test_delete_waiting_on_a_put_deletes_the_new_check(client, db, host_id, host_lock, background):
    """A host delete waiting on a PUT also deletes the check it added."""
    # a check inserted but not yet committed, as by a PUT in progress
    host_lock.add(HostCheck(host_id=host_id, check_name="status_code", config={"scheme": "https"}))
    host_lock.flush()
    delete = background.submit(client.delete, f"/api/hosts/{host_id}")
    assert blocked(delete)
    host_lock.commit()
    assert delete.result(timeout=10).status_code == 204
    with db() as session:  # without the lock, the delete wouldn't see the new check and would leave it active
        assert session.get(HostCheck, (host_id, "status_code")).deleted_at is not None

def test_deleting_a_check_waits_for_the_host_lock(client, db, host_id, host_lock, background):
    """Deleting a check waits for the host lock."""
    host_lock.add(HostCheck(host_id=host_id, check_name="status_code", config={"scheme": "https"}))
    host_lock.commit()
    get_active_host(host_lock, host_id, lock=True)  # locked again, as by a PUT or host delete in progress
    delete = background.submit(client.delete, f"/api/hosts/{host_id}/checks/status_code")
    assert blocked(delete)
    host_lock.commit()
    assert delete.result(timeout=10).status_code == 204

@pytest.mark.parametrize("check_name, body, status_code", [
    ("nope", HTTPS, 404),
    ("status_code", {"config": {"scheme": "https", "timeout": "soon"}}, 422),
], ids=["unknown-check", "invalid-config"])
def test_invalid_puts_do_not_wait_for_the_host_lock(client, host_id, host_lock, background,
                                                    check_name, body, status_code):
    """PUTs rejected before taking the host lock don't wait for it."""
    put = background.submit(client.put, f"/api/hosts/{host_id}/checks/{check_name}", json=body)
    assert not blocked(put)  # rejected before taking the lock
    assert put.result().status_code == status_code

def test_saving_results_is_not_blocked_by_the_host_lock(db, host_id, host_lock):
    """Saving results doesn't wait for the host lock."""
    run = CheckRun(host_id=host_id, host="example.com", check_name="status_code",
                   started_at=datetime.now(UTC), duration_ms=1.0)
    with db() as session:
        session.execute(text("SET LOCAL lock_timeout = '1s'"))  # raise OperationalError, rather than wait
        save_runs(session, [run])
        assert session.scalar(select(func.count()).select_from(SavedResult)) == 1

class _EchoConfig(BaseModel):
    """Config for _EchoCheck and _FailingCheck."""
    greeting: str = "hi"

class _EchoCheck(Check):
    """A check that returns the host and its configured greeting."""
    name = "api_echo_check"
    Config = _EchoConfig

    async def run(self, host, config):
        """Return the host and the greeting."""
        return CheckResult(results={"host": host, "greeting": config.greeting})

class _FailingCheck(Check):
    """A check that always raises."""
    name = "api_failing_check"
    Config = _EchoConfig

    async def run(self, host, config):
        """Raise ConnectionError."""
        raise ConnectionError("refused")

def test_run_host_checks(client, db, host_id, monkeypatch):
    """Running a host's checks returns and saves every run, including failures and removed modules."""
    monkeypatch.setitem(REGISTRY, _EchoCheck.name, _EchoCheck)
    monkeypatch.setitem(REGISTRY, _FailingCheck.name, _FailingCheck)
    with db() as session:
        session.add_all([
            HostCheck(host_id=host_id, check_name=_EchoCheck.name, config={"greeting": "hello"}),
            HostCheck(host_id=host_id, check_name=_FailingCheck.name, config={}),
            HostCheck(host_id=host_id, check_name="removed_check", config={}),
        ])
        session.commit()
    r = client.post(f"/api/hosts/{host_id}/run?save=true")
    assert r.status_code == 200
    runs = {run["check_name"]: run for run in r.json()}
    assert set(runs) == {_EchoCheck.name, _FailingCheck.name, "removed_check"}
    assert runs[_EchoCheck.name]["results"] == {"host": "example.com", "greeting": "hello"}
    assert runs[_EchoCheck.name]["error"] is None
    assert runs[_FailingCheck.name]["error"]
    assert runs["removed_check"]["error"]
    assert all(run["host_id"] == host_id and run["host"] == "example.com" for run in runs.values())
    # with save=true every run is saved, failures included, and reads back as it was returned
    assert sorted(client.get(f"/api/hosts/{host_id}/results").json(), key=lambda run: run["check_name"]) == [
        runs[name] for name in sorted(runs)]

def test_run_host_checks_with_no_checks(client, db, host_id):
    """Running a host with no checks returns and saves nothing."""
    assert client.post(f"/api/hosts/{host_id}/run?save=true").json() == []
    assert saved_count(db) == 0

def test_run_missing_or_deleted_host(client, host_id):
    """Running the checks of a host that doesn't exist or was deleted is a 404."""
    assert client.post("/api/hosts/999/run").status_code == 404
    client.delete(f"/api/hosts/{host_id}")
    assert client.post(f"/api/hosts/{host_id}/run").status_code == 404

def saved_count(db):
    """Count the saved results.

    Args:
        db: The session factory.

    Returns:
        How many results are saved.
    """
    with db() as session:
        return session.scalar(select(func.count()).select_from(SavedResult))

@pytest.fixture
def echo_host(client, db, host_id, monkeypatch):
    """A host with _EchoCheck and _FailingCheck configured."""
    monkeypatch.setitem(REGISTRY, _EchoCheck.name, _EchoCheck)
    monkeypatch.setitem(REGISTRY, _FailingCheck.name, _FailingCheck)
    with db() as session:
        session.add_all([
            HostCheck(host_id=host_id, check_name=_EchoCheck.name, config={"greeting": "hello"}),
            HostCheck(host_id=host_id, check_name=_FailingCheck.name, config={}),
        ])
        session.commit()
    return host_id

def test_run_one_check(client, echo_host):
    """Running one check returns and saves only that check's run."""
    r = client.post(f"/api/hosts/{echo_host}/checks/{_EchoCheck.name}/run?save=true")
    assert r.status_code == 200
    run = r.json()
    assert (run["host_id"], run["host"], run["check_name"]) == (echo_host, "example.com", _EchoCheck.name)
    assert (run["results"], run["error"]) == ({"host": "example.com", "greeting": "hello"}, None)
    assert client.get(f"/api/hosts/{echo_host}/results").json() == [run]  # only this check ran

def test_run_one_failing_check_is_saved(client, echo_host):
    """A failed run of one check is returned and saved with its error."""
    run = client.post(f"/api/hosts/{echo_host}/checks/{_FailingCheck.name}/run?save=true").json()
    assert run["error"] == "ConnectionError: refused"
    assert client.get(f"/api/hosts/{echo_host}/checks/{_FailingCheck.name}/results").json() == [run]

def test_run_one_check_whose_module_was_removed(client, db, host_id):
    """Running a check whose module was removed returns and saves an error."""
    with db() as session:
        session.add(HostCheck(host_id=host_id, check_name="removed_check", config={}))
        session.commit()
    r = client.post(f"/api/hosts/{host_id}/checks/removed_check/run?save=true")
    assert r.status_code == 200
    assert r.json()["error"] == "no module in transect.checks provides this check"
    assert saved_count(db) == 1

def test_run_one_check_not_configured_or_deleted(client, db, echo_host):
    """Running a check that isn't configured, or was deleted, is a 404 and saves nothing."""
    assert client.post(f"/api/hosts/{echo_host}/checks/status_code/run").status_code == 404
    client.delete(f"/api/hosts/{echo_host}/checks/{_EchoCheck.name}")
    r = client.post(f"/api/hosts/{echo_host}/checks/{_EchoCheck.name}/run")
    assert r.status_code == 404
    assert r.json()["detail"] == "Check not found for this host"
    assert saved_count(db) == 0

def test_run_one_check_on_missing_or_deleted_host(client, echo_host):
    """Running a check on a host that doesn't exist or was deleted is a 404."""
    assert client.post(f"/api/hosts/999/checks/{_EchoCheck.name}/run").status_code == 404
    client.delete(f"/api/hosts/{echo_host}")
    assert client.post(f"/api/hosts/{echo_host}/checks/{_EchoCheck.name}/run").status_code == 404

def unreachable_database(db, runs):
    """Stand in for save_runs, failing as an unreachable database would.

    Raises:
        OperationalError: Always.
    """
    raise OperationalError("insert", {}, ConnectionRefusedError("server down"))

# what the database being unavailable raises, and how describe() logs it
DATABASE_DOWN = [
    pytest.param(OperationalError("SQL", {}, ConnectionRefusedError("server down")),
                 "ConnectionRefusedError: server down", id="driver-error"),
    pytest.param(InterfaceError("SQL", {}, ConnectionResetError("connection closed")),
                 "ConnectionResetError: connection closed", id="connection-lost"),
    # no pooled connection free within the pool timeout; not a DBAPIError
    pytest.param(PoolTimeoutError("QueuePool limit of size 5 overflow 10 reached"),
                 "TimeoutError: QueuePool limit of size 5 overflow 10 reached", id="pool-timeout"),
]

@pytest.mark.parametrize("path", ["/run", f"/checks/{_EchoCheck.name}/run"])
def test_run_endpoints_keep_database_calls_off_the_event_loop(client, echo_host, monkeypatch, path):
    """The run routes load checks and save results in worker threads, not on the event loop."""
    threads = {}  # what ran -> the thread it ran on

    def on_thread(name, function):
        """Wrap 'function' to record the thread it runs on.

        Args:
            name: The key to record the thread under.
            function: The function to wrap.

        Returns:
            The wrapper.
        """
        def wrapper(*args, **kwargs):
            """Record the current thread, then call the wrapped function."""
            threads[name] = threading.get_ident()
            return function(*args, **kwargs)
        return wrapper

    async def on_loop(*args):  # checks run on the event loop
        """Record the current thread, then run the check."""
        threads["check"] = threading.get_ident()
        return await run_configured_check(*args)

    monkeypatch.setattr("transect.api.load_checks", on_thread("load", load_checks))
    monkeypatch.setattr("transect.api.save_runs", on_thread("save", save_runs))
    monkeypatch.setattr("transect.api.run_configured_check", on_loop)
    assert client.post(f"/api/hosts/{echo_host}{path}?save=true").status_code == 200
    assert set(threads) == {"load", "check", "save"}
    assert threads["load"] != threads["check"] and threads["save"] != threads["check"]

@pytest.mark.parametrize("path", ["/run", f"/checks/{_EchoCheck.name}/run"])
@pytest.mark.parametrize("error, logged", DATABASE_DOWN)
def test_failed_save_is_a_503(client, db, echo_host, monkeypatch, caplog, path, error, logged):
    """A save that fails because the database is unavailable is a 503, and is logged."""
    def unavailable(db, runs):
        """Stand in for save_runs, raising the test's error."""
        raise error

    monkeypatch.setattr("transect.api.save_runs", unavailable)
    r = client.post(f"/api/hosts/{echo_host}{path}?save=true")
    assert r.status_code == 503
    assert r.json() == {"detail": "Checks ran, but their results couldn't be saved"}
    failure = next(rec for rec in caplog.records if rec.getMessage() == "saving results failed")
    assert failure.fields["error"] == logged

@pytest.mark.parametrize("path", ["/run", f"/checks/{_EchoCheck.name}/run"])
@pytest.mark.parametrize("query", ["", "?save=false", "?save=0"])
def test_results_are_not_saved_unless_asked(client, db, echo_host, path, query):
    """Runs are returned but not saved without save=true."""
    r = client.post(f"/api/hosts/{echo_host}{path}{query}")
    assert r.status_code == 200
    assert r.json()  # returned, though not saved
    assert saved_count(db) == 0

@pytest.mark.parametrize("path", ["/run", f"/checks/{_EchoCheck.name}/run"])
def test_unreachable_database_does_not_matter_without_save(client, echo_host, monkeypatch, path):
    """Without save=true, running checks succeeds even if saving would fail."""
    monkeypatch.setattr("transect.api.save_runs", unreachable_database)
    assert client.post(f"/api/hosts/{echo_host}{path}").status_code == 200

def test_save_rejects_values_that_are_not_booleans(client, echo_host):
    """A save value that isn't a boolean is a 422."""
    r = client.post(f"/api/hosts/{echo_host}/run?save=maybe")
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["query", "save"]

def result_records(caplog):
    """Return the records logged to RESULTS_LOGGER.

    Args:
        caplog: pytest's log capture.

    Returns:
        The records, in the order they were logged.
    """
    return [rec for rec in caplog.records if rec.name == RESULTS_LOGGER]

def test_results_are_not_logged_by_default(client, echo_host, caplog):
    """Check results aren't logged while results logging is off."""
    caplog.set_level(logging.CRITICAL + 1, logger=RESULTS_LOGGER)  # as setup_logging leaves it with results off
    assert client.post(f"/api/hosts/{echo_host}/run").status_code == 200
    assert result_records(caplog) == []

def test_results_are_logged_when_on(client, echo_host, caplog):
    """With results logging on, each run is logged whole, whether or not it's saved."""
    # logging doesn't depend on saving: these runs aren't saved (no save=true) but are still logged
    caplog.set_level(logging.INFO, logger=RESULTS_LOGGER)
    runs = client.post(f"/api/hosts/{echo_host}/run").json()
    records = result_records(caplog)
    assert [rec.getMessage() for rec in records] == ["check finished", "check failed"]
    assert [rec.fields for rec in records] == runs  # the whole run, as returned

def test_results_are_logged_even_when_saving_fails(client, echo_host, monkeypatch, caplog):
    """Check results are logged even when saving them fails."""
    caplog.set_level(logging.INFO, logger=RESULTS_LOGGER)
    monkeypatch.setattr("transect.api.save_runs", unreachable_database)
    assert client.post(f"/api/hosts/{echo_host}/checks/{_EchoCheck.name}/run?save=true").status_code == 503
    assert [rec.fields["check_name"] for rec in result_records(caplog)] == [_EchoCheck.name]

T0 = datetime(2026, 11, 10, 4, 0, tzinfo=UTC)

def save_results(db, host_id, *rows):
    """Save results directly, without running checks.

    Args:
        db: The session factory.
        host_id: The host the results belong to.
        *rows: (check_name, minutes after T0) for each result. Its results are {"n": minutes}.
    """
    with db() as session:
        session.add_all([SavedResult(host_id=host_id, check_name=name, started_at=T0 + timedelta(minutes=m),
                                     duration_ms=1.5, results={"n": m}) for name, m in rows])
        session.commit()

def minutes(response):
    """Return when each result in a response started.

    Args:
        response: A response from a results endpoint.

    Returns:
        Each result's minutes after T0, in the response's order.
    """
    return [run["results"]["n"] for run in response.json()]

@pytest.fixture
def results_host(client, db, host_id):
    """A host with 'a' results at minutes 0-4 and 'b' results at minutes 0 and 2."""
    save_results(db, host_id, *[("a", m) for m in range(5)], ("b", 0), ("b", 2))
    return host_id

def test_host_results_newest_first(client, results_host):
    """A host's results come newest first, as saved."""
    r = client.get(f"/api/hosts/{results_host}/results")
    assert r.status_code == 200
    assert [(run["check_name"], run["results"]["n"]) for run in r.json()] == [
        ("a", 4), ("a", 3), ("b", 2), ("a", 2), ("a", 1), ("b", 0), ("a", 0)]
    run = r.json()[0]
    assert run == {"host_id": results_host, "host": "example.com", "check_name": "a",
                   "started_at": "2026-11-10T04:04:00Z", "duration_ms": 1.5, "results": {"n": 4}, "error": None}

@pytest.mark.parametrize("query, expected", [
    ("", [4, 3, 2, 1, 0]),
    ("?limit=2", [4, 3]),
    ("?start_at=2026-11-10T04:02:00Z", [2, 3, 4]),  # start_at is inclusive, and returns oldest first
    ("?start_at=2026-11-10T04:01:00Z&limit=2", [1, 2]),
    ("?end_at=2026-11-10T04:02:00Z", [1, 0]),  # end_at is exclusive
    ("?start_at=2026-11-10T04:01:00Z&end_at=2026-11-10T04:04:00Z", [1, 2, 3]),
    ("?start_at=2026-11-10T04:01:00Z&end_at=2026-11-10T04:04:00Z&limit=2", [1, 2]),
    ("?start_at=2026-11-10&end_at=2026-11-11", [0, 1, 2, 3, 4]),  # a whole day
    ("?start_at=2026-11-11", []),
])
def test_check_results_filtering(client, results_host, query, expected):
    """start_at, end_at and limit select and order a check's results."""
    r = client.get(f"/api/hosts/{results_host}/checks/a/results{query}")
    assert r.status_code == 200
    assert minutes(r) == expected

@pytest.mark.parametrize("start_at", [
    "2026-11-10T04:02",  # no timezone: UTC
    "2026-11-10 04:02:00",
    "2026-11-10T04:02:00Z",
    "2026-11-10T04:02:00.000000Z",
    "2026-11-10T06:02:00%2B02:00",
    "2026-11-09T23:02:00-05:00",
])
def test_time_formats_mean_the_same_instant(client, results_host, start_at):
    """Every accepted time format, with or without a timezone, means the same instant."""
    r = client.get(f"/api/hosts/{results_host}/checks/a/results?start_at={start_at}")
    assert r.status_code == 200
    assert minutes(r) == [2, 3, 4]

@pytest.mark.parametrize("query, loc", [
    ("start_at=2026-11-10T06:02:00+02:00", ["query", "start_at"]),  # an unencoded + arrives as a space
    ("start_at=yesterday", ["query", "start_at"]),
    ("end_at=2026-11-10T04", ["query", "end_at"]),
    ("limit=0", ["query", "limit"]),
    ("limit=1001", ["query", "limit"]),
    ("start_at=2026-11-11&end_at=2026-11-10", ["query", "end_at"]),
    ("start_at=2026-11-10&end_at=2026-11-10", ["query", "end_at"]),  # an empty range
    ("cursor=nope", ["query", "cursor"]),
    ("cursor=WyIyMDI2LTExLTEwVDA0OjAwOjAwIiwgImEiXQ==", ["query", "cursor"]),  # ["2026-11-10T04:00:00", "a"]: no timezone
    ("cursor=WzEsICJhIl0=", ["query", "cursor"]),  # [1, "a"]
])
def test_results_reject_invalid_query(client, results_host, query, loc):
    """Invalid times, limits, ranges and cursors are a 422 naming the parameter."""
    r = client.get(f"/api/hosts/{results_host}/results?{query}")
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == loc

def all_pages(client, url):
    """Follow the Link headers from 'url' to the last page.

    Args:
        client: The client to send the requests with.
        url: The first page's URL.

    Returns:
        Each page's (check_name, minute) results.
    """
    pages = []
    while url:
        r = client.get(url)
        assert r.status_code == 200
        pages.append([(run["check_name"], run["results"]["n"]) for run in r.json()])
        url = r.links.get("next", {}).get("url")
        assert len(pages) <= 10, "the cursor didn't move on"
    return pages

HOST_RESULTS = [("a", 4), ("a", 3), ("b", 2), ("a", 2), ("a", 1), ("b", 0), ("a", 0)]  # newest first

@pytest.mark.parametrize("limit", [1, 2, 3, 7])
@pytest.mark.parametrize("start_at, expected", [
    (None, HOST_RESULTS),
    ("2026-11-10", HOST_RESULTS[::-1]),
], ids=["back", "forward"])
def test_paging_returns_every_result_once(client, results_host, limit, start_at, expected):
    """Following the Link headers returns every result once, in order, whatever the page size."""
    # a and b both ran at minutes 0 and 2, so with small limits pages end between two results at the same time
    query = f"limit={limit}" + (f"&start_at={start_at}" if start_at else "")
    pages = all_pages(client, f"/api/hosts/{results_host}/results?{query}")
    assert [run for page in pages for run in page] == expected
    assert all(len(page) == limit for page in pages[:-1])

def test_next_page_keeps_the_query(client, results_host):
    """The next page's URL keeps the query, so end_at still applies."""
    r = client.get(f"/api/hosts/{results_host}/checks/a/results?start_at=2026-11-10T04:01:00Z"
                   "&end_at=2026-11-10T04:04:00Z&limit=2")
    assert minutes(r) == [1, 2]
    url = r.links["next"]["url"]
    assert url.startswith(f"/api/hosts/{results_host}/checks/a/results?")
    assert minutes(client.get(url)) == [3]  # end_at still applies

def test_no_next_page_when_the_page_is_not_full(client, results_host):
    """A page that isn't full has no Link header."""
    assert "Link" not in client.get(f"/api/hosts/{results_host}/results?limit=8").headers

def test_results_at_the_same_time_are_ordered_by_check_name(client, results_host):
    """Results that started at the same time are ordered by check name."""
    page = client.get(f"/api/hosts/{results_host}/results?start_at=2026-11-10T04:02:00Z&limit=1").json()
    assert [run["check_name"] for run in page] == ["a"]  # a and b both ran at minute 2; a sorts first

def test_results_of_a_deleted_or_unknown_check(client, db, results_host):
    """A deleted check's results are still returned; an unknown check has none."""
    with db() as session:
        session.add(HostCheck(host_id=results_host, check_name="a", config={}))
        session.commit()
    assert client.delete(f"/api/hosts/{results_host}/checks/a").status_code == 204
    assert minutes(client.get(f"/api/hosts/{results_host}/checks/a/results")) == [4, 3, 2, 1, 0]
    assert client.get(f"/api/hosts/{results_host}/checks/nope/results").json() == []

def test_results_are_per_host(client, db, results_host):
    """A host's results don't include another host's."""
    other = client.post("/api/hosts", json={"host": "other.example"}).json()["id"]
    save_results(db, other, ("a", 9))
    assert minutes(client.get(f"/api/hosts/{other}/results")) == [9]
    assert 9 not in minutes(client.get(f"/api/hosts/{results_host}/results"))

@pytest.mark.parametrize("path", ["/api/hosts/{}/results", "/api/hosts/{}/checks/a/results"])
def test_results_of_missing_or_deleted_host(client, results_host, path):
    """The results of a host that doesn't exist or was deleted are a 404."""
    assert client.get(path.format(999)).status_code == 404
    client.delete(f"/api/hosts/{results_host}")
    assert client.get(path.format(results_host)).status_code == 404

@pytest.mark.parametrize("cls", REGISTRY.values(), ids=REGISTRY.keys())
def test_check_has_a_valid_example(cls):
    """Every installed check's Config has an example that it accepts."""
    examples = cls.Config.model_json_schema().get("examples")
    assert examples, f"{cls.__name__}.Config needs json_schema_extra={{'examples': [...]}}"
    cls.Config.model_validate(examples[0], extra="forbid")

class _NoExamples(BaseModel):
    """A config with no examples."""

class _EmptyExamples(BaseModel):
    """A config with an empty list of examples."""
    model_config = ConfigDict(json_schema_extra={"examples": []})

@pytest.mark.parametrize("config", [_NoExamples, _EmptyExamples])
def test_check_without_an_example_gets_an_empty_one_in_the_docs(monkeypatch, config):
    """A check without an example gets an empty config in the docs, rather than stopping the app loading."""
    class _NoExampleCheck(Check):  # the test above fails for it, but it mustn't stop the app loading
        """A check whose Config has no example."""
        name = "api_no_example_check"
        Config = config

        async def run(self, host, config):
            """Return an empty result."""
            return CheckResult()

    monkeypatch.setitem(REGISTRY, _NoExampleCheck.name, _NoExampleCheck)
    assert check_examples()[_NoExampleCheck.name]["value"] == {"config": {}}

@pytest.mark.parametrize("schema", [{}, {"examples": []}])
def test_curl_command_for_a_model_without_an_example_sends_an_empty_body(schema):
    """The curl command for a body model without an example sends {}."""
    operation = {"requestBody": {"content": {"application/json": {
        "schema": {"$ref": "#/components/schemas/Body"}}}}}
    assert curl_commands("post", "/api/things", operation, {"Body": schema}) == [
        """curl -X POST "$TRANSECT_URL/api/things" -H "Content-Type: application/json" -d '{}'"""]

def test_curl_command_sends_path_parameters_as_shell_variables():
    """The curl commands send path parameters as shell variables."""
    # left as {host_id}, curl reads it as a glob and requests /api/hosts/host_id
    assert curl_commands("get", "/api/hosts/{host_id}/results", {}, {}) == [
        'curl -X GET "$TRANSECT_URL/api/hosts/$HOST_ID/results"']

def test_curl_command_quotes_a_body_containing_an_apostrophe():
    """A body containing an apostrophe is quoted so the shell passes it intact."""
    operation = {"requestBody": {"content": {"application/json": {
        "schema": {"$ref": "#/components/schemas/Body"}}}}}
    [command] = curl_commands("post", "/api/things", operation, {"Body": {"examples": [{"name": "it's"}]}})
    body = shlex.split(command)[-1]
    assert json.loads(body) == {"name": "it's"}

def test_docs_show_a_curl_command_for_every_endpoint(client):
    """The docs show a curl command for every endpoint."""
    for path, operations in client.get("/openapi.json").json()["paths"].items():
        for method, operation in operations.items():
            assert f'curl -X {method.upper()} "$TRANSECT_URL/' in operation["description"], path

def test_docs_show_the_example_body_for_creating_a_host(client):
    """The docs' curl command for creating a host sends its example."""
    operation = client.get("/openapi.json").json()["paths"]["/api/hosts"]["post"]
    assert """-d '{"host": "example.com"}'""" in operation["description"]

def test_docs_show_a_put_example_for_every_installed_check(client):
    """The docs show a PUT example and curl command for every installed check."""
    path = "/api/hosts/{host_id}/checks/{check_name}"
    operation = client.get("/openapi.json").json()["paths"][path]["put"]
    examples = operation["requestBody"]["content"]["application/json"]["examples"]
    assert set(examples) == set(REGISTRY)
    for name, example in examples.items():
        assert f'/api/hosts/$HOST_ID/checks/{name}" ' in operation["description"]
        assert set(example["value"]) == {"config"}

def test_put_examples_are_accepted_by_the_api(client, host_id):
    """Every PUT example in the docs is accepted by the API."""
    examples = client.get("/openapi.json").json()["paths"]["/api/hosts/{host_id}/checks/{check_name}"]["put"]
    for name, example in examples["requestBody"]["content"]["application/json"]["examples"].items():
        assert client.put(f"/api/hosts/{host_id}/checks/{name}", json=example["value"]).status_code == 201

def api_routes():
    """List the routes under /api/.

    Returns:
        (method, path) for each route.
    """
    return [(method.upper(), path) for path, operations in app.openapi()["paths"].items()
            if path.startswith("/api/") for method in operations]

@pytest.mark.parametrize("method, path", api_routes())
def test_every_api_route_requires_a_key(anon_client, method, path):
    """Every /api route answers 401 without an API key."""
    url = path.replace("{host_id}", "1").replace("{check_name}", "ports")
    r = anon_client.request(method, url)
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"

def test_health_is_public_and_checks_the_database(anon_client):
    """GET /health needs no key, and answers ok when the database can be reached."""
    r = anon_client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}

def failing_session(error):
    """Build a get_db override whose session raises 'error' on any use.

    anon_client clears the overrides afterwards.

    Args:
        error: The exception to raise.

    Returns:
        The override.
    """
    class FailingSession:
        """A session that raises 'error' from every method."""
        def __getattr__(self, name):
            """Return a method that raises 'error'."""
            def fail(*args, **kwargs):
                """Raise 'error'."""
                raise error
            return fail
    return FailingSession

@pytest.mark.parametrize("path", ["/health", "/api/hosts"])  # public, and behind the API key check
@pytest.mark.parametrize("error, logged", DATABASE_DOWN)
def test_unreachable_database_is_a_503(anon_client, token, caplog, path, error, logged):
    """A database that can't be reached is a 503 on public and authenticated routes, and is logged."""
    app.dependency_overrides[get_db] = failing_session(error)
    r = anon_client.get(path, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 503
    assert r.json() == {"detail": "Database unavailable"}
    failure = next(rec for rec in caplog.records if rec.getMessage() == "database unavailable")
    assert failure.fields == {"method": "GET", "path": path, "error": logged}

def test_other_database_errors_are_not_reported_as_unavailable(anon_client):
    """Other database errors, which are bugs, aren't turned into 503s."""
    error = ProgrammingError("SELECT", {}, Exception('relation "hosts" does not exist'))  # e.g. not migrated
    app.dependency_overrides[get_db] = failing_session(error)
    with pytest.raises(ProgrammingError):  # a bug, so a 500; TestClient raises it instead
        anon_client.get("/health")

def test_docs_list_the_503_on_every_route(client):
    """The docs list the 503 on every route, and the failed save on the run routes."""
    for path, operations in client.get("/openapi.json").json()["paths"].items():
        for method, operation in operations.items():
            description = operation["responses"]["503"]["description"]
            assert "The database can't be reached" in description, f"{method.upper()} {path}"
            if path.endswith("/run"):  # can also fail to save after the checks ran
                assert "couldn't be saved" in description, path

def test_valid_key_is_accepted(anon_client, token):
    """A valid API key is accepted."""
    r = anon_client.get("/api/hosts", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200

@pytest.mark.parametrize("header", [
    "Basic dXNlcjpwYXNz",          # wrong scheme
    "Bearer not-a-transect-key",   # malformed
    "Bearer tsk_x_secret",         # non-numeric key ID
    "Bearer tsk_1_",               # no secret
    "Bearer tsk_99_secret",        # unknown key ID
])
def test_bad_credentials_are_rejected(anon_client, token, header):
    """Credentials with the wrong scheme, a malformed token or an unknown key are a 401."""
    r = anon_client.get("/api/hosts", headers={"Authorization": header})
    assert r.status_code == 401

def test_wrong_secret_is_rejected(anon_client, token):
    """A token with the right key ID but the wrong secret is a 401."""
    key_id = token.split("_")[1]
    r = anon_client.get("/api/hosts", headers={"Authorization": f"Bearer tsk_{key_id}_wrong"})
    assert r.status_code == 401

def test_revoked_key_is_rejected(client, db):
    """A revoked key is a 401."""
    with db() as session:
        session.query(ApiKey).update({ApiKey.revoked_at: func.now()})
        session.commit()
    assert client.get("/api/hosts").status_code == 401

def test_tokens_are_not_stored(db, token):
    """Only a hash of the secret is stored, and the token starts with the key's ID."""
    with db() as session:
        key = session.query(ApiKey).one()
    secret = token.split("_", 2)[2]
    assert secret not in key.secret_hash
    assert token.startswith(f"tsk_{key.id}_")

def last_used_at(db):
    """Return when the only API key was last used.

    Args:
        db: The session factory.

    Returns:
        The key's last_used_at.
    """
    with db() as session:
        return session.query(ApiKey).one().last_used_at

def set_last_used_at(db, value):
    """Set when the only API key was last used.

    Args:
        db: The session factory.
        value: The time to set.
    """
    with db() as session:
        session.query(ApiKey).update({ApiKey.last_used_at: value})
        session.commit()

def test_first_request_records_when_the_key_was_used(client, db):
    """A key's first request records when it was used."""
    assert last_used_at(db) is None
    client.get("/api/hosts")
    assert last_used_at(db) is not None

def test_last_used_at_is_not_rewritten_within_a_minute(client, db):
    """last_used_at isn't rewritten when it's under a minute old."""
    recent = datetime.now(UTC) - timedelta(seconds=30)
    set_last_used_at(db, recent)
    client.get("/api/hosts")
    assert last_used_at(db) == recent

def test_last_used_at_is_updated_once_a_minute_old(client, db):
    """last_used_at is updated once it's over a minute old."""
    old = datetime.now(UTC) - timedelta(seconds=61)
    set_last_used_at(db, old)
    client.get("/api/hosts")
    assert last_used_at(db) > old + timedelta(seconds=60)

def test_last_used_at_update_skips_a_row_another_request_already_updated(db, token):
    """record_use doesn't overwrite a time another request recorded after the key was loaded."""
    with db() as session:
        key = session.query(ApiKey).one()  # loaded while last_used_at is still NULL
        fresh = datetime.now(UTC) - timedelta(seconds=5)
        set_last_used_at(db, fresh)  # another request records its use in the meantime
        record_use(session, key)
    assert last_used_at(db) == fresh

def test_rejection_logs_the_key_id_but_not_the_secret(anon_client, token, caplog):
    """A rejected token's key ID is logged, but not its secret."""
    key_id = token.split("_")[1]
    with caplog.at_level("WARNING", logger="transect.auth"):
        anon_client.get("/api/hosts", headers={"Authorization": f"Bearer tsk_{key_id}_wrongsecret"})
    (record,) = caplog.records
    assert record.fields["key_id"] == int(key_id)
    assert record.fields["reason"] == "wrong secret"
    assert "wrongsecret" not in caplog.text and "wrongsecret" not in str(record.fields)

def test_docs_send_the_key_only_where_needed(client):
    """The docs' curl commands send the API key to /api routes, not to /health."""
    paths = client.get("/openapi.json").json()["paths"]
    assert "Authorization" not in paths["/health"]["get"]["description"]
    for path, operations in paths.items():
        if path.startswith("/api/"):
            for operation in operations.values():
                assert 'Authorization: Bearer $TRANSECT_API_KEY' in operation["description"], path
