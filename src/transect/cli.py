"""The transect command line: runs the API, and manages migrations, API keys and saved results."""
import argparse
import os
import sys

from transect.logs import uvicorn_log_config
from transect.settings import ConfigError, get_settings


def cmd_api(args: argparse.Namespace) -> None:
    """Serve the HTTP API with uvicorn.

    Args:
        args: The parsed command line; uses host, port and reload.
    """
    import uvicorn
    settings = get_settings()  # fail now with a clear message, not on the first request
    uvicorn.run("transect.api:app", host=args.host, port=args.port, reload=args.reload,
                log_config=uvicorn_log_config(settings.log_format))

def cmd_results_prune(args: argparse.Namespace) -> None:
    """Delete saved results older than the retention period.

    Args:
        args: The parsed command line; uses days, or TRANSECT_RESULTS_RETENTION_DAYS if it's None.
    """
    from transect.results import prune
    days = args.days or get_settings().results_retention_days
    print(f"deleted {prune(days)} results older than {days} days")

def cmd_migrate(args: argparse.Namespace) -> None:
    """Upgrade the database to the given Alembic revision.

    Args:
        args: The parsed command line; uses revision.
    """
    from pathlib import Path
    
    from alembic import command
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    command.upgrade(cfg, args.revision)
    print(f"database migrated to {args.revision}")

def cmd_checks(args: argparse.Namespace) -> None:
    """Print each discovered check with its module.

    Args:
        args: The parsed command line. Unused.
    """
    from transect.checks import REGISTRY
    for name, cls in sorted(REGISTRY.items()):
        print(f"{name:<10} ({cls.__module__})")

def positive_int(value: str) -> int:
    """Argparse type for a whole number above zero.

    Args:
        value: The option's value as typed.

    Returns:
        The number.

    Raises:
        argparse.ArgumentTypeError: If 'value' isn't a whole number, or is below 1.
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number

def key_name(value: str) -> str:
    """Argparse type for a key name: non-empty and fits api_keys.name.

    Args:
        value: The name as typed.

    Returns:
        The name, without surrounding whitespace.

    Raises:
        argparse.ArgumentTypeError: If the name is empty or longer than 64 characters.
    """
    value = value.strip()
    if not 1 <= len(value) <= 64:
        raise argparse.ArgumentTypeError("must be 1 to 64 characters")
    return value

def cmd_keys_create(args: argparse.Namespace) -> None:
    """Create an API key and print its token, which can't be shown again.

    Args:
        args: The parsed command line; uses name.
    """
    from transect.auth import create_api_key
    from transect.db import new_session
    with new_session() as db:
        key, token = create_api_key(db, args.name)
        print(f"created key {key.id} ({key.name}); store this token now, it can't be shown again:", file=sys.stderr)
    print(token)  # alone on stdout, so it can be piped or captured

def cmd_keys_list(args: argparse.Namespace) -> None:
    """Print API keys with their creation and last-use times (UTC). Revoked keys only with --all.

    Args:
        args: The parsed command line; uses all.
    """
    from transect.db import ApiKey, new_session
    with new_session() as db:
        query = db.query(ApiKey).order_by(ApiKey.id)
        if not args.all:
            query = query.filter(ApiKey.revoked_at.is_(None))
        keys = query.all()
    print(f"{'ID':<5} {'NAME':<20} {'CREATED (UTC)':<20} {'LAST USED (UTC)':<20} REVOKED (UTC)")
    for key in keys:
        print(f"{key.id:<5} {key.name:<20} {key.created_at:%Y-%m-%d %H:%M:%S}  "
              f"{f'{key.last_used_at:%Y-%m-%d %H:%M:%S}' if key.last_used_at else 'never':<20} "
              f"{f'{key.revoked_at:%Y-%m-%d %H:%M:%S}' if key.revoked_at else '-'}")

def cmd_keys_revoke(args: argparse.Namespace) -> None:
    """Revoke an API key. The row is kept so its ID is never reused.

    Args:
        args: The parsed command line; uses id.

    Raises:
        SystemExit: If there's no active key with that ID.
    """
    from sqlalchemy import func

    from transect.db import ApiKey, new_session
    with new_session() as db:
        key = db.get(ApiKey, args.id)
        if key is None or key.revoked_at is not None:
            sys.exit(f"no active key with id {args.id}")
        key.revoked_at = func.now()
        db.commit()
    print(f"revoked key {args.id}")

def main() -> None:
    """Parse the command line and run the chosen subcommand.

    Raises:
        SystemExit: If the command line is invalid, or required settings are missing or invalid.
    """
    parser = argparse.ArgumentParser(prog="transect", description="host monitoring service")
    # no defaults here, so an option left out doesn't override TRANSECT_LOG_* from the environment or .env
    parser.add_argument("--log-level", choices=["debug", "info", "warning", "error"], help="default: info")
    parser.add_argument("--log-file", help="write logs to this file instead of stderr")
    parser.add_argument("--log-format", choices=["text", "json"], help="default: json")
    sub = parser.add_subparsers(dest="command", required=True)

    api = sub.add_parser("api", help="run the HTTP API")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8000)
    api.add_argument("--reload", action="store_true", help="restart on code changes (dev only)")
    api.add_argument("--log-results", action="store_true",
                     help="log every check run (or set TRANSECT_LOG_RESULTS=true)")
    api.set_defaults(func=cmd_api)

    results = sub.add_parser("results", help="manage saved check results")
    results_sub = results.add_subparsers(dest="results_command", required=True)
    prune = results_sub.add_parser("prune", help="delete results older than the retention period")
    prune.add_argument("--days", type=positive_int,
                       help="keep this many days (default: TRANSECT_RESULTS_RETENTION_DAYS, or 30)")
    prune.set_defaults(func=cmd_results_prune)

    migrate = sub.add_parser("migrate", help="create or upgrade the database schema")
    migrate.add_argument("revision", nargs="?", default="head", help="target revision (default: head)")
    migrate.set_defaults(func=cmd_migrate)

    checks = sub.add_parser("checks", help="list discovered check modules")
    checks.set_defaults(func=cmd_checks)

    keys = sub.add_parser("keys", help="manage API keys")
    keys_sub = keys.add_subparsers(dest="keys_command", required=True)
    create = keys_sub.add_parser("create", help="create a key and print its token")
    create.add_argument("name", type=key_name, help="what the key is for, e.g. grafana or ci")
    create.set_defaults(func=cmd_keys_create)
    list_ = keys_sub.add_parser("list", help="list keys and when they were last used")
    list_.add_argument("--all", action="store_true", help="include revoked keys")
    list_.set_defaults(func=cmd_keys_list)
    revoke = keys_sub.add_parser("revoke", help="revoke a key")
    revoke.add_argument("id", type=int)
    revoke.set_defaults(func=cmd_keys_revoke)

    args = parser.parse_args()
    # through the environment, which overrides .env and reaches the API's workers, where logging is set up;
    # before anything calls get_settings, which caches what it reads
    for name in ("level", "file", "format"):
        if (value := getattr(args, f"log_{name}")) is not None:
            os.environ[f"TRANSECT_LOG_{name.upper()}"] = value
    if getattr(args, "log_results", False):
        os.environ["TRANSECT_LOG_RESULTS"] = "true"
    try:
        args.func(args)
    except ConfigError as e:
        sys.exit(f"transect: {e}")
