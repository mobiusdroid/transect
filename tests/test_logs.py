import json
import logging
import subprocess
import sys

from transect.logs import (
    JsonFormatter,
    RedactingFormatter,
    TextFormatter,
    redact,
    redacting_formatter,
    uvicorn_log_config,
)


def record(msg="check finished", fields=None):
    r = logging.LogRecord("transect.daemon", logging.INFO, __file__, 1, msg, None, None)
    if fields is not None:
        r.fields = fields
    return r

def test_json_formatter_writes_one_parseable_line_with_fields():
    line = JsonFormatter().format(record(fields={"host_id": 1, "results": {"status_code": 200}}))
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["level"] == "info"
    assert entry["logger"] == "transect.daemon"
    assert entry["msg"] == "check finished"
    assert entry["ts"].endswith("+00:00")  # UTC, so Loki can use it as the entry's timestamp
    assert entry["host_id"] == 1
    assert entry["results"] == {"status_code": 200}

def test_json_formatter_keeps_multiline_messages_on_one_line():
    line = JsonFormatter().format(record(msg="Traceback:\n  boom"))
    assert "\n" not in line
    assert json.loads(line)["msg"] == "Traceback:\n  boom"

def test_json_formatter_includes_tracebacks():
    r = record(msg="request failed")
    try:
        raise ValueError("boom")
    except ValueError:
        r.exc_info = sys.exc_info()
    msg = json.loads(JsonFormatter().format(r))["msg"]
    assert msg.startswith("request failed\n")
    assert "ValueError: boom" in msg

def test_text_formatter_appends_fields_and_skips_none():
    line = TextFormatter().format(record(fields={"host": "example.com", "results": {"a": 1}, "error": None}))
    assert line.endswith('check finished  host=example.com results={"a": 1}')

def test_stderr_logs_are_json_by_default():
    # a subprocess, because setup_logging changes global state and only flushes its queue at exit
    script = """
import logging
from transect.logs import setup_logging
setup_logging()
logging.getLogger("transect.daemon").info("check finished", extra={"fields": {"host_id": 1}})
logging.getLogger("somelib").warning("careful")
"""
    stderr = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stderr
    entries = [json.loads(line) for line in stderr.splitlines()]
    assert {(e["logger"], e["msg"]) for e in entries} == {("transect.daemon", "check finished"), ("somelib", "careful")}

def log_in_subprocess(tmp_path, **setup_kwargs) -> tuple[list[dict], list[dict]]:
    """Call setup_logging(**setup_kwargs), log one result and one ordinary record, and return the
    (stderr, file) entries. A file is written only if setup_kwargs has file=True."""
    path = tmp_path / "transect.log"
    if setup_kwargs.pop("file", False):
        setup_kwargs["file"] = str(path)
    script = f"""
import logging
from transect.logs import RESULTS_LOGGER, setup_logging
setup_logging(**{setup_kwargs!r})
logging.getLogger(RESULTS_LOGGER).info("check finished", extra={{"fields": {{"host_id": 1}}}})
logging.getLogger("transect.daemon").info("daemon started")
"""
    stderr = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stderr
    in_file = path.read_text().splitlines() if path.exists() else []
    return [json.loads(line)["msg"] for line in stderr.splitlines()], [json.loads(line)["msg"] for line in in_file]

def test_results_are_not_printed_by_default(tmp_path):
    assert log_in_subprocess(tmp_path) == (["daemon started"], [])

def test_console_results_prints_results_to_stderr(tmp_path):
    assert log_in_subprocess(tmp_path, console_results=True) == (["check finished", "daemon started"], [])

def test_log_file_gets_results_without_printing_them(tmp_path):
    assert log_in_subprocess(tmp_path, file=True) == ([], ["check finished", "daemon started"])

def test_console_results_with_log_file_prints_only_results(tmp_path):
    assert log_in_subprocess(tmp_path, file=True, console_results=True) == (
        ["check finished"], ["check finished", "daemon started"])

def test_uvicorn_log_config_uses_json_by_default(monkeypatch):
    monkeypatch.delenv("TRANSECT_LOG_FORMAT", raising=False)
    config = uvicorn_log_config()
    assert all(f["inner"] == {"()": "transect.logs.JsonFormatter"} for f in config["formatters"].values())

def test_uvicorn_log_config_keeps_uvicorn_formatters_for_text(monkeypatch):
    monkeypatch.setenv("TRANSECT_LOG_FORMAT", "text")
    assert all(f["inner"]["()"].startswith("uvicorn.") for f in uvicorn_log_config()["formatters"].values())

def test_uvicorn_log_config_redacts_every_formatter(monkeypatch):
    for fmt in ("json", "text"):
        monkeypatch.setenv("TRANSECT_LOG_FORMAT", fmt)
        assert all(f["()"] == "transect.logs.redacting_formatter" for f in uvicorn_log_config()["formatters"].values())

def test_redact_masks_the_secret_but_keeps_the_key_id():
    assert redact("GET /api/hosts?key=tsk_12_aB3-x_Y9 HTTP/1.1") == "GET /api/hosts?key=tsk_12_[REDACTED] HTTP/1.1"
    assert redact("nothing to see, task_1_x") == "nothing to see, task_1_x"

def test_redacting_formatter_covers_messages_fields_and_tracebacks():
    r = record(msg="saw tsk_1_secretA", fields={"header": "Bearer tsk_2_secretB"})
    try:
        raise ValueError("tsk_3_secretC")
    except ValueError:
        r.exc_info = sys.exc_info()
    for inner in (JsonFormatter(), TextFormatter()):
        line = RedactingFormatter(inner).format(r)
        assert "secret" not in line

def test_redacting_formatter_factory_builds_uvicorn_formatters():
    formatter = redacting_formatter({"()": "uvicorn.logging.DefaultFormatter", "fmt": "%(message)s", "use_colors": False})
    assert formatter.format(record(msg="tsk_1_secret")) == "tsk_1_[REDACTED]"
