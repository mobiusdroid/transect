"""Logging setup: JSON or text formatting, API key redaction, and routing check results apart from other logs."""
import atexit
import copy
import json
import logging
import logging.handlers
import os
import pkgutil
import queue
import re
from datetime import UTC, datetime
from typing import override

# the logger the daemon logs check results to; not transect.results, which is transect.results' own logger
RESULTS_LOGGER = "transect.daemon.results"

# an API key token, tsk_<key_id>_<secret>; see transect.auth
_TOKEN = re.compile(r"\b(tsk_\d+_)[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    """Mask the secret in any API key token in 'text', keeping the key ID so the key can still be identified."""
    return _TOKEN.sub(r"\1[REDACTED]", text)


class RedactingFormatter(logging.Formatter):
    """Wrap another formatter and redact API key tokens from its output.

    A backstop: keys are only accepted in the Authorization header, which nothing logs, but a client may still put one in a URL, which uvicorn's access log records.
    """

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    @override
    def format(self, record: logging.LogRecord) -> str:
        return redact(self.inner.format(record))


def redacting_formatter(inner: dict) -> RedactingFormatter:
    """logging.config factory: build the formatter that 'inner' describes, the same way, and wrap it."""
    inner = dict(inner)
    factory = inner.pop("()")
    if isinstance(factory, str):
        factory = pkgutil.resolve_name(factory)
    return RedactingFormatter(factory(**inner))


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for Loki and other log shippers. Anything in extra={"fields": {...}} becomes a top-level key."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": super().format(record),  # the message, plus any traceback
            **getattr(record, "fields", {}),
        }
        return json.dumps(entry, default=str)


class TextFormatter(logging.Formatter):
    """Console format: local time, level, message, then any fields as key=value."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        line = f"{datetime.fromtimestamp(record.created):%H:%M:%S}  {record.levelname:<7}  {record.getMessage()}"
        fields = {k: v for k, v in getattr(record, "fields", {}).items() if v is not None}
        if fields:
            line += "  " + " ".join(f"{k}={v if isinstance(v, str) else json.dumps(v)}" for k, v in fields.items())
        return line


def is_result(record: logging.LogRecord) -> bool:
    """Whether 'record' is a check result logged by the daemon."""
    return record.name == RESULTS_LOGGER or record.name.startswith(RESULTS_LOGGER + ".")


def setup_logging(level: str = "info", file: str | None = None, fmt: str | None = None,
                  console_results: bool = False) -> None:
    """Send transect.* logs to stderr or 'file'. Other libraries' warnings go to stderr, never to 'file'.

    Check results (the RESULTS_LOGGER logger) go to 'file' if it's given, and to stderr only if
    'console_results' is set; with neither, they're discarded.

    transect.* logs are written through a background thread so writes never block the event loop.
    """
    fmt = fmt or "json"
    handlers: list[logging.Handler] = []
    if file:
        handlers.append(logging.handlers.WatchedFileHandler(file))  # everything, results included
    if not file or console_results:
        console = logging.StreamHandler()
        # without a file, stderr is the main log and takes everything but results, unless asked;
        # with a file, stderr is only there for results
        console.addFilter(lambda record: console_results if is_result(record) else not file)
        handlers.append(console)
    for handler in handlers:
        handler.setFormatter(RedactingFormatter(JsonFormatter() if fmt == "json" else TextFormatter()))
    q: queue.SimpleQueue = queue.SimpleQueue()
    listener = logging.handlers.QueueListener(q, *handlers)
    listener.start()
    atexit.register(listener.stop)

    app_log = logging.getLogger("transect")
    app_log.setLevel(level.upper())
    app_log.handlers[:] = [logging.handlers.QueueHandler(q)]
    app_log.propagate = False  # keep transect.* out of the root handler below

    other = logging.StreamHandler()
    other.setFormatter(RedactingFormatter(JsonFormatter() if fmt == "json"
                       else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")))
    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    root.handlers[:] = [other]


def setup_logging_from_env(console_results: bool = False) -> None:
    """Configure logging from TRANSECT_LOG_LEVEL, TRANSECT_LOG_FILE and TRANSECT_LOG_FORMAT."""
    setup_logging(os.environ.get("TRANSECT_LOG_LEVEL", "info"),
                  os.environ.get("TRANSECT_LOG_FILE"), os.environ.get("TRANSECT_LOG_FORMAT"),
                  console_results)


def uvicorn_log_config() -> dict:
    """Return uvicorn's default logging config, using JsonFormatter unless TRANSECT_LOG_FORMAT is text.

    Every formatter is wrapped in RedactingFormatter, since the access log records request URLs.
    """
    from uvicorn.config import LOGGING_CONFIG
    config = copy.deepcopy(LOGGING_CONFIG)
    if (os.environ.get("TRANSECT_LOG_FORMAT") or "json") == "json":
        config["formatters"] = {name: {"()": "transect.logs.JsonFormatter"} for name in config["formatters"]}
    config["formatters"] = {name: {"()": "transect.logs.redacting_formatter", "inner": spec}
                            for name, spec in config["formatters"].items()}
    return config
