"""Logging setup: JSON or text formatting, API key redaction, and switching check result logging on or off."""
import atexit
import copy
import json
import logging
import logging.handlers
import pkgutil
import queue
import re
from datetime import UTC, datetime
from typing import override

from transect.settings import Settings

# the logger every check run is logged to when TRANSECT_LOG_RESULTS is on. Documented, since log shippers
# such as Loki filter on it, so don't rename it. Not transect.results, which is transect.results' own logger.
RESULTS_LOGGER = "transect.check_results"

# an API key token, tsk_<key_id>_<secret>; see transect.auth
_TOKEN = re.compile(r"\b(tsk_\d+_)[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    """Mask the secret in any API key token in 'text', keeping the key ID so the key can still be identified.

    Args:
        text: Formatted log output.

    Returns:
        'text' with each token's secret replaced by [REDACTED].
    """
    return _TOKEN.sub(r"\1[REDACTED]", text)


class RedactingFormatter(logging.Formatter):
    """Wrap another formatter and redact API key tokens from its output.

    A backstop: keys are only accepted in the Authorization header, which nothing logs, but a client may still put one in a URL, which uvicorn's access log records.

    Args:
        inner: The formatter whose output to redact.
    """

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Format the record with the inner formatter, then redact it.

        Args:
            record: The record to format.

        Returns:
            The formatted record, with API key secrets masked.
        """
        return redact(self.inner.format(record))


def redacting_formatter(inner: dict) -> RedactingFormatter:
    """Build a RedactingFormatter from a logging.config formatter spec.

    logging.config calls this factory, through "()". It builds the formatter that 'inner' describes, the
    same way logging.config would, and wraps it.

    Args:
        inner: The spec of the formatter to wrap: "()" names its factory, as a dotted name or a callable,
            and the other keys are the factory's arguments.

    Returns:
        The wrapping formatter.
    """
    inner = dict(inner)
    factory = inner.pop("()")
    if isinstance(factory, str):
        factory = pkgutil.resolve_name(factory)
    return RedactingFormatter(factory(**inner))


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for Loki and other log shippers. Anything in extra={"fields": {...}} becomes a top-level key."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Format a record as one line of JSON.

        Args:
            record: The record to format.

        Returns:
            A JSON object with ts, level, logger and msg, plus each key in the record's 'fields'.
        """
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
        """Format a record as one line of text.

        Args:
            record: The record to format.

        Returns:
            The local time, level and message, then each field that isn't None as key=value.
        """
        line = f"{datetime.fromtimestamp(record.created):%H:%M:%S}  {record.levelname:<7}  {record.getMessage()}"
        fields = {k: v for k, v in getattr(record, "fields", {}).items() if v is not None}
        if fields:
            line += "  " + " ".join(f"{k}={v if isinstance(v, str) else json.dumps(v)}" for k, v in fields.items())
        return line


class ResultsAsJsonFormatter(logging.Formatter):
    """Format check results (the RESULTS_LOGGER logger) as JSON, and everything else with 'inner'.

    Results are data for log shippers to parse, so they stay JSON even when the other logs are text.

    Args:
        inner: The formatter for everything other than check results.
    """

    def __init__(self, inner: logging.Formatter):
        super().__init__()
        self.inner = inner
        self.json = JsonFormatter()

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Format a check result as JSON, and any other record with the inner formatter.

        Args:
            record: The record to format.

        Returns:
            The formatted record.
        """
        return (self.json if record.name == RESULTS_LOGGER else self.inner).format(record)


def setup_logging(level: str = "info", file: str | None = None, fmt: str = "json", results: bool = False) -> None:
    """Send transect.* logs to stderr or 'file'. Other libraries' warnings go to stderr, never to 'file'.

    Check results (the RESULTS_LOGGER logger) are logged only if 'results' is set, and then go wherever
    the other transect.* logs go, whatever 'level' is: they're data, not diagnostics. They're always
    JSON, whatever 'fmt' is.

    transect.* logs are written through a background thread so writes never block the event loop.

    Args:
        level: The lowest level of transect.* logs to write, such as info.
        file: Write transect.* logs to this file, or None for stderr.
        fmt: json or text.
        results: Log check results.
    """
    handler = logging.handlers.WatchedFileHandler(file) if file else logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(JsonFormatter() if fmt == "json"
                                            else ResultsAsJsonFormatter(TextFormatter())))
    q: queue.SimpleQueue = queue.SimpleQueue()
    listener = logging.handlers.QueueListener(q, handler)
    listener.start()
    atexit.register(listener.stop)

    app_log = logging.getLogger("transect")
    app_log.setLevel(level.upper())
    app_log.handlers[:] = [logging.handlers.QueueHandler(q)]
    app_log.propagate = False  # keep transect.* out of the root handler below
    # a level above CRITICAL turns results off; callers check isEnabledFor, so they don't build records for nothing
    logging.getLogger(RESULTS_LOGGER).setLevel(logging.INFO if results else logging.CRITICAL + 1)

    other = logging.StreamHandler()
    other.setFormatter(RedactingFormatter(JsonFormatter() if fmt == "json"
                       else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")))
    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    root.handlers[:] = [other]


def setup_logging_from_settings(settings: Settings) -> None:
    """Configure logging from TRANSECT_LOG_LEVEL, TRANSECT_LOG_FILE, TRANSECT_LOG_FORMAT and TRANSECT_LOG_RESULTS.

    Args:
        settings: The settings to read them from.
    """
    setup_logging(settings.log_level, settings.log_file, settings.log_format, settings.log_results)


def uvicorn_log_config(fmt: str = "json") -> dict:
    """Return uvicorn's default logging config, using JsonFormatter unless 'fmt' is text.

    Every formatter is wrapped in RedactingFormatter, since the access log records request URLs.

    Args:
        fmt: json or text.

    Returns:
        A logging.config dict, for uvicorn.run's log_config.
    """
    from uvicorn.config import LOGGING_CONFIG
    config = copy.deepcopy(LOGGING_CONFIG)
    if fmt == "json":
        config["formatters"] = {name: {"()": "transect.logs.JsonFormatter"} for name in config["formatters"]}
    config["formatters"] = {name: {"()": "transect.logs.redacting_formatter", "inner": spec}
                            for name, spec in config["formatters"].items()}
    return config
