import json
import logging
import subprocess
import sys

from transect.logs import (
    RESULTS_LOGGER,
    JsonFormatter,
    RedactingFormatter,
    TextFormatter,
    redact,
    redacting_formatter,
    uvicorn_log_config,
)


def record(msg="check finished", fields=None):
    """Build an INFO log record from the transect.api logger.

    Args:
        msg: The record's message.
        fields: The record's 'fields', or None to leave the attribute unset.

    Returns:
        The record.
    """
    r = logging.LogRecord("transect.api", logging.INFO, __file__, 1, msg, None, None)
    if fields is not None:
        r.fields = fields
    return r

def test_json_formatter_writes_one_parseable_line_with_fields():
    """JsonFormatter writes one line of JSON, with the record's fields as top-level keys."""
    line = JsonFormatter().format(record(fields={"host_id": 1, "results": {"status_code": 200}}))
    assert "\n" not in line
    entry = json.loads(line)
    assert entry["level"] == "info"
    assert entry["logger"] == "transect.api"
    assert entry["msg"] == "check finished"
    assert entry["ts"].endswith("+00:00")  # UTC, so Loki can use it as the entry's timestamp
    assert entry["host_id"] == 1
    assert entry["results"] == {"status_code": 200}

def test_json_formatter_keeps_multiline_messages_on_one_line():
    """JsonFormatter escapes newlines in a message, keeping the entry on one line."""
    line = JsonFormatter().format(record(msg="Traceback:\n  boom"))
    assert "\n" not in line
    assert json.loads(line)["msg"] == "Traceback:\n  boom"

def test_json_formatter_includes_tracebacks():
    """JsonFormatter includes a record's traceback in msg."""
    r = record(msg="request failed")
    try:
        raise ValueError("boom")
    except ValueError:
        r.exc_info = sys.exc_info()
    msg = json.loads(JsonFormatter().format(r))["msg"]
    assert msg.startswith("request failed\n")
    assert "ValueError: boom" in msg

def test_text_formatter_appends_fields_and_skips_none():
    """TextFormatter appends fields as key=value and leaves out those that are None."""
    line = TextFormatter().format(record(fields={"host": "example.com", "results": {"a": 1}, "error": None}))
    assert line.endswith('check finished  host=example.com results={"a": 1}')

def test_stderr_logs_are_json_by_default():
    """By default, transect.* logs and other libraries' warnings go to stderr as JSON."""
    # a subprocess, because setup_logging changes global state and only flushes its queue at exit
    script = """
import logging
from transect.logs import setup_logging
setup_logging()
logging.getLogger("transect.api").info("check finished", extra={"fields": {"host_id": 1}})
logging.getLogger("somelib").warning("careful")
"""
    stderr = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stderr
    entries = [json.loads(line) for line in stderr.splitlines()]
    assert {(e["logger"], e["msg"]) for e in entries} == {("transect.api", "check finished"), ("somelib", "careful")}

def log_in_subprocess(tmp_path, **setup_kwargs) -> tuple[list[dict], list[dict]]:
    """Set up logging in a subprocess, then log one check result and one ordinary record.

    Args:
        tmp_path: The directory for the log file.
        **setup_kwargs: Passed to setup_logging, except file=True, which logs to a file in 'tmp_path'.

    Returns:
        The messages logged to stderr, and those logged to the file (empty if there's no file).
    """
    path = tmp_path / "transect.log"
    if setup_kwargs.pop("file", False):
        setup_kwargs["file"] = str(path)
    script = f"""
import logging
from transect.logs import RESULTS_LOGGER, setup_logging
setup_logging(**{setup_kwargs!r})
logging.getLogger(RESULTS_LOGGER).info("check finished", extra={{"fields": {{"host_id": 1}}}})
logging.getLogger("transect.api").info("api started")
"""
    stderr = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True).stderr
    in_file = path.read_text().splitlines() if path.exists() else []
    return [json.loads(line)["msg"] for line in stderr.splitlines()], [json.loads(line)["msg"] for line in in_file]

def test_results_are_off_by_default(tmp_path):
    """Check results aren't logged unless results=True, whether logs go to stderr or a file."""
    assert log_in_subprocess(tmp_path) == (["api started"], [])
    assert log_in_subprocess(tmp_path, file=True) == ([], ["api started"])

def test_results_go_to_stderr_with_the_other_logs(tmp_path):
    """Check results go to stderr when the other logs do."""
    assert log_in_subprocess(tmp_path, results=True) == (["check finished", "api started"], [])

def test_results_go_to_the_log_file_with_the_other_logs(tmp_path):
    """Check results go to the log file when the other logs do."""
    assert log_in_subprocess(tmp_path, file=True, results=True) == ([], ["check finished", "api started"])

def test_results_are_logged_whatever_the_level(tmp_path):
    """Check results are logged even when the level filters out INFO."""
    assert log_in_subprocess(tmp_path, level="warning", results=True) == (["check finished"], [])

def test_results_are_json_when_other_logs_are_text(tmp_path):
    """Check results are written as JSON even when other logs are text."""
    path = tmp_path / "transect.log"
    script = f"""
import logging
from transect.logs import RESULTS_LOGGER, setup_logging
setup_logging(file={str(path)!r}, fmt="text", results=True)
logging.getLogger(RESULTS_LOGGER).info("check finished", extra={{"fields": {{"host_id": 1, "results": {{"a": 1}}}}}})
logging.getLogger("transect.api").info("api started", extra={{"fields": {{"port": 8000}}}})
"""
    subprocess.run([sys.executable, "-c", script], check=True)
    result, other = path.read_text().splitlines()
    assert json.loads(result) | {"ts": None} == {"ts": None, "level": "info", "logger": RESULTS_LOGGER,
                                                 "msg": "check finished", "host_id": 1, "results": {"a": 1}}
    assert other.endswith("  INFO     api started  port=8000")

def test_results_logger_name_is_stable():
    """The results logger keeps the name log shippers filter on."""
    assert RESULTS_LOGGER == "transect.check_results"  # documented; Loki queries filter on it

def test_uvicorn_log_config_uses_json_by_default():
    """Uvicorn's formatters are replaced by JsonFormatter by default."""
    config = uvicorn_log_config()
    assert all(f["inner"] == {"()": "transect.logs.JsonFormatter"} for f in config["formatters"].values())

def test_uvicorn_log_config_keeps_uvicorn_formatters_for_text():
    """Uvicorn's own formatters are kept for text logs."""
    assert all(f["inner"]["()"].startswith("uvicorn.") for f in uvicorn_log_config("text")["formatters"].values())

def test_uvicorn_log_config_redacts_every_formatter():
    """Every uvicorn formatter is wrapped for redaction, in both formats."""
    for fmt in ("json", "text"):
        assert all(f["()"] == "transect.logs.redacting_formatter" for f in uvicorn_log_config(fmt)["formatters"].values())

def test_redact_masks_the_secret_but_keeps_the_key_id():
    """Redacting masks a token's secret, keeps its key ID, and leaves other text alone."""
    assert redact("GET /api/hosts?key=tsk_12_aB3-x_Y9 HTTP/1.1") == "GET /api/hosts?key=tsk_12_[REDACTED] HTTP/1.1"
    assert redact("nothing to see, task_1_x") == "nothing to see, task_1_x"

def test_redacting_formatter_covers_messages_fields_and_tracebacks():
    """RedactingFormatter masks secrets in messages, fields and tracebacks, with either inner formatter."""
    r = record(msg="saw tsk_1_secretA", fields={"header": "Bearer tsk_2_secretB"})
    try:
        raise ValueError("tsk_3_secretC")
    except ValueError:
        r.exc_info = sys.exc_info()
    for inner in (JsonFormatter(), TextFormatter()):
        line = RedactingFormatter(inner).format(r)
        assert "secret" not in line

def test_redacting_formatter_factory_builds_uvicorn_formatters():
    """redacting_formatter builds a uvicorn formatter from its spec and redacts its output."""
    formatter = redacting_formatter({"()": "uvicorn.logging.DefaultFormatter", "fmt": "%(message)s", "use_colors": False})
    assert formatter.format(record(msg="tsk_1_secret")) == "tsk_1_[REDACTED]"
