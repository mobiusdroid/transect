"""Running one check on one host: config validation, the time limit, and checking what the module returns."""
import asyncio
import time
from datetime import UTC, datetime

from pydantic import BaseModel, JsonValue, ValidationError

from transect.checks import REGISTRY
from transect.checks.base import Check, CheckResult

CHECK_TIMEOUT = 15
MAX_RESULT_BYTES = 64 * 1024

# Pydantic adds these to error locations inside JsonValue; they aren't part of the data
_UNION_TAGS = {"list", "dict", "str", "int", "float", "bool", "[key]"}


class InvalidResult(ValueError):
    """A check module returned something that can't be recorded."""


class CheckRun(BaseModel):
    """One execution of one check on one host: what the API returns, logs and saves."""
    host_id: int
    host: str
    check_name: str
    started_at: datetime
    duration_ms: float
    results: dict[str, JsonValue] = {}
    error: str | None = None


def _path(loc: tuple) -> str:
    """Turn a pydantic error location into a path like results.a[1].b.

    Args:
        loc: The location from one of pydantic's errors.

    Returns:
        The path, without the union tags pydantic adds inside JsonValue.
    """
    path = ""
    for part in loc:
        if part in _UNION_TAGS:
            continue
        if isinstance(part, int):
            path += f"[{part}]"
        elif path:
            path += f".{part}"
        else:
            path = str(part)
    return path

def describe(e: ValidationError) -> str:
    """Describe all of a validation error's problems on one line.

    Args:
        e: The validation error.

    Returns:
        The model's name and each problem, e.g. 'CheckResult: results.a[1].b: <pydantic's message>, got bytes'.
    """
    problems = "; ".join(
        f"{_path(err['loc'])}: {err['msg'].lower()}, got {type(err['input']).__name__}"
        for err in e.errors()
    )
    return f"{e.title}: {problems}"

def validate_result(result: object) -> CheckResult:
    """Ensure a check returned a JSON-safe CheckResult of a sane size.

    Args:
        result: What the check's run method returned.

    Returns:
        The result, validated again in case it was changed after it was built.

    Raises:
        InvalidResult: If 'result' isn't a CheckResult, or its JSON is over MAX_RESULT_BYTES.
        ValidationError: If 'results' holds something that isn't JSON.
    """
    if not isinstance(result, CheckResult):
        raise InvalidResult(f"check returned {type(result).__name__}, expected CheckResult")
    result = CheckResult.model_validate(result)
    size = len(result.model_dump_json().encode())
    if size > MAX_RESULT_BYTES:
        raise InvalidResult(f"result is {size} bytes, limit is {MAX_RESULT_BYTES}")
    return result

async def run_check(host_id: int, host: str, cls: type[Check], config: dict) -> CheckRun:
    """Run one check once. Never raises: any failure is returned as a CheckRun with 'error' set.

    Args:
        host_id: The host's ID.
        host: The host's name.
        cls: The check to run.
        config: The check's stored config, validated against cls.Config before the run.

    Returns:
        The run, with the check's results or why it failed.
    """
    started_at = datetime.now(UTC)
    started = time.perf_counter()
    try:
        config = cls.Config.model_validate(config)
        result = await asyncio.wait_for(cls().run(host, config), timeout=CHECK_TIMEOUT)
        result = validate_result(result)
    except TimeoutError:
        result = CheckResult(error=f"timed out after {CHECK_TIMEOUT}s")
    except ValidationError as e:  # bad stored config, or a bad CheckResult built inside or after run()
        result = CheckResult(error=f"ValidationError: {describe(e)}")
    except Exception as e: # noqa: BLE001 - a check module can raise anything; report it as a failed run
        result = CheckResult(error=f"{type(e).__name__}: {e}")
    duration_ms = (time.perf_counter() - started) * 1000
    return CheckRun(host_id=host_id, host=host, check_name=cls.name, started_at=started_at,
                    duration_ms=duration_ms, results=result.results, error=result.error)

async def run_configured_check(host_id: int, host: str, check_name: str, config: dict) -> CheckRun:
    """Run a check configured on a host. Never raises: a check whose module was removed is returned as an error.

    Args:
        host_id: The host's ID.
        host: The host's name.
        check_name: The check's name, looked up in REGISTRY.
        config: The check's stored config.

    Returns:
        The run, with the check's results or why it failed.
    """
    cls = REGISTRY.get(check_name)
    if cls is None:
        return CheckRun(host_id=host_id, host=host, check_name=check_name, started_at=datetime.now(UTC),
                        duration_ms=0, error="no module in transect.checks provides this check")
    return await run_check(host_id, host, cls, config)
