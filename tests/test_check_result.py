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
    with pytest.raises(ValidationError):
        CheckResult(results={"value": value})

def test_rejects_non_string_keys():
    with pytest.raises(ValidationError):
        CheckResult(results={1: "x"})

def test_validate_result_catches_mutation_after_construction():
    result = CheckResult(results={"ok": 1})
    result.results["when"] = datetime.now()
    with pytest.raises(ValueError):
        validate_result(result)

@pytest.mark.parametrize("value", [None, "oops", 42, {"results": {}}])
def test_validate_result_rejects_wrong_return_type(value):
    with pytest.raises(InvalidResult, match="expected CheckResult"):
        validate_result(value)

@pytest.mark.parametrize("results", [
    {"when": datetime.now()},
    {"a": [1, {"b": b"x"}]},
    {"n": float("nan")},
    {1: "x"},
], ids=["datetime", "nested", "nan", "int-key"])
def test_validate_result_rejects_invalid_json(results):
    result = CheckResult()
    result.results.update(results)  # skip construction-time validation, as a buggy module might
    with pytest.raises(ValidationError):
        validate_result(result)

def test_path_skips_union_tags():
    assert _path(("results", "a", "list", 1, "dict", "b")) == "results.a[1].b"

def test_validate_result_enforces_size_limit():
    assert validate_result(CheckResult(results={"body": "x" * 100}))
    with pytest.raises(ValueError, match="limit"):
        validate_result(CheckResult(results={"body": "x" * MAX_RESULT_BYTES}))


class _EmptyConfig(BaseModel):
    pass


class _BadCheck(Check):
    name = "bad_check"
    Config = _EmptyConfig

    async def run(self, url, config):
        return CheckResult(results={"when": datetime.now().isoformat()}).model_copy(
            update={"results": {"when": datetime.now()}}  # model_copy skips validation
        )


class _NotADictCheck(Check):
    name = "not_a_dict_check"
    Config = _EmptyConfig

    async def run(self, url, config):
        return CheckResult(results="hello world!")  # fails inside run(), not in validate_result

@pytest.mark.parametrize("check", [_BadCheck, _NotADictCheck], ids=["mutated", "built-in-run"])
def test_run_check_turns_invalid_result_into_error(check):
    run = asyncio.run(run_check(1, "example.com", check, {}))  # must not raise
    assert run.error.startswith("ValidationError")

def test_run_configured_check_reports_a_removed_module():
    run = asyncio.run(run_configured_check(1, "example.com", "removed_check", {}))
    assert (run.check_name, run.duration_ms, run.results) == ("removed_check", 0, {})
    assert run.error == "no module in transect.checks provides this check"
