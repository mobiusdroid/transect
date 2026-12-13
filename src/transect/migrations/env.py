from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from transect.db import Base
from transect.settings import get_settings

config = context.config

if config.config_file_name is not None:
    # keep loggers configured before migrations ran (transect.*, in tests) working
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# the models autogenerate compares the database against
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Write the migrations' SQL to stdout instead of running it, for `alembic upgrade --sql`."""
    context.configure(
        url=get_settings().database_url.get_secret_value(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run the migrations against the database.

    Uses the connection tests pass in config.attributes, or otherwise connects to TRANSECT_DATABASE_URL.
    """
    connection = config.attributes.get("connection")  # tests pass their own database
    if connection is not None:
        _run_with(connection)
        return

    connectable = create_engine(get_settings().database_url.get_secret_value(), poolclass=pool.NullPool)
    with connectable.connect() as connection:
        _run_with(connection)


def _run_with(connection) -> None:
    """Run the pending migrations on 'connection' in one transaction.

    Args:
        connection: An open connection to the database to migrate.
    """
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
    )

    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
