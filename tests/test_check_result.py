import asyncio
from datetime import datetime

import pytest
from pydantic import BaseModel, ValidationError

from transect.checks.base import Check, CheckResult
from transect.runner import (
    MAX_RESULT_BYTES,
    InvalidResult,
    _path,
    run_check,
    run_configured_check,
    validate_result,
)


def test_accepts_nested_json():
    """CheckResult accepts nested JSON values."""
    results = {"code": 200, "ratio": 0.5, "ok": True, "none": None, "list": [1, "x", {"a": [None]}]}
    assert CheckResult(results=results).results == results

@pytest.mark.parametrize("value", [
    datetime.now(),
    b"bytes",
    (1, 2),
    {1, 2},
    float("nan"),
    float("inf"),
    object(),
], ids=["datetime", "bytes", "tuple", "set", "nan", "inf", "object"])
def test_rejects_non_json_values(value):
    """CheckResult rejects values that aren't JSON, such as datetimes, bytes and NaN."""
    with pytest.raises(ValidationError):
        CheckResult(results={"value": value})

def test_rejects_non_string_keys():
    """CheckResult rejects keys that aren't strings."""
    with pytest.raises(ValidationError):
        CheckResult(results={1: "x"})

def test_validate_result_catches_mutation_after_construction():
    """validate_result catches a non-JSON value added after the CheckResult was built."""
    result = CheckResult(results={"ok": 1})
    result.results["when"] = datetime.now()
    with pytest.raises(ValueError):
        validate_result(result)

@pytest.mark.parametrize("value", [None, "oops", 42, {"results": {}}])
def test_validate_result_rejects_wrong_return_type(value):
    """validate_result rejects anything that isn't a CheckResult."""
    with pytest.raises(InvalidResult, match="expected CheckResult"):
        validate_result(value)

@pytest.mark.parametrize("results", [
    {"when": datetime.now()},
    {"a": [1, {"b": b"x"}]},
    {"n": float("nan")},
    {1: "x"},
], ids=["datetime", "nested", "nan", "int-key"])
def test_validate_result_rejects_invalid_json(results):
    """validate_result rejects non-JSON results that skipped validation when the CheckResult was built."""
    result = CheckResult()
    result.results.update(results)  # skip construction-time validation, as a buggy module might
    with pytest.raises(ValidationError):
        validate_result(result)

def test_path_skips_union_tags():
    """_path leaves out the union tags pydantic adds inside JsonValue."""
    assert _path(("results", "a", "list", 1, "dict", "b")) == "results.a[1].b"

def test_validate_result_enforces_size_limit():
    """validate_result rejects a result over MAX_RESULT_BYTES."""
    assert validate_result(CheckResult(results={"body": "x" * 100}))
    with pytest.raises(ValueError, match="limit"):
        validate_result(CheckResult(results={"body": "x" * MAX_RESULT_BYTES}))


class _EmptyConfig(BaseModel):
    """A config with no fields."""


class _BadCheck(Check):
    """A check whose result is changed to hold a datetime after it's built."""
    name = "bad_check"
    Config = _EmptyConfig

    async def run(self, url, config):
        """Return a result holding a datetime, skipping validation."""
        return CheckResult(results={"when": datetime.now().isoformat()}).model_copy(
            update={"results": {"when": datetime.now()}}  # model_copy skips validation
        )


class _NotADictCheck(Check):
    """A check that builds an invalid CheckResult inside run."""
    name = "not_a_dict_check"
    Config = _EmptyConfig

    async def run(self, url, config):
        """Build a CheckResult whose results aren't a dict, which raises ValidationError."""
        return CheckResult(results="hello world!")  # fails inside run(), not in validate_result

@pytest.mark.parametrize("check", [_BadCheck, _NotADictCheck], ids=["mutated", "built-in-run"])
def test_run_check_turns_invalid_result_into_error(check):
    """run_check reports an invalid result as the run's error instead of raising."""
    run = asyncio.run(run_check(1, "example.com", check, {}))  # must not raise
    assert run.error.startswith("ValidationError")

def test_run_configured_check_reports_a_removed_module():
    """run_configured_check reports a check whose module was removed as an error."""
    run = asyncio.run(run_configured_check(1, "example.com", "removed_check", {}))
    assert (run.check_name, run.duration_ms, run.results) == ("removed_check", 0, {})
    assert run.error == "no module in transect.checks provides this check"
