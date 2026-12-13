from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

from transect.db import Base

ALEMBIC_INI = Path(__file__).parent.parent / "alembic.ini"


class TestSettings(BaseSettings):
    """TRANSECT_TEST_DATABASE_URL, from the environment or .env like the app's settings."""
    __test__ = False  # not a test class, despite the name
    model_config = SettingsConfigDict(env_prefix="TRANSECT_", env_file=".env", extra="ignore")
    test_database_url: SecretStr


def test_database_url():
    """Return the test database's URL, from TRANSECT_TEST_DATABASE_URL.

    A separate database from development's; created on first use.

    Returns:
        The URL. Exits pytest if the variable isn't set.
    """
    try:
        return make_url(TestSettings().test_database_url.get_secret_value())
    except ValidationError:
        pytest.exit("set TRANSECT_TEST_DATABASE_URL in the environment or in .env; see .env.example")


def run_alembic(engine, action, revision):
    """Run an alembic command against 'engine' instead of DATABASE_URL.

    Args:
        engine: The test database's engine.
        action: upgrade or downgrade.
        revision: The revision to migrate to.
    """
    with engine.begin() as connection:
        config = Config(ALEMBIC_INI)
        config.attributes["connection"] = connection
        getattr(command, action)(config, revision)


@pytest.fixture(scope="session")
def engine():
    """The test database, emptied and migrated to head once per test run."""
    url = test_database_url()
    if not url.database.endswith("_test"):
        # every run drops the whole schema, so never point this at a real database
        pytest.exit(f"refusing to run: test database {url.database!r} must end in '_test'")

    server = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :name"),
                              {"name": url.database}).scalar()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    server.dispose()

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    run_alembic(engine, "upgrade", "head")
    yield engine
    engine.dispose()


@pytest.fixture
def migrate(engine):
    """A function that runs alembic against the test database, given an action and revision such as ("upgrade", "head")."""
    return lambda action, revision: run_alembic(engine, action, revision)


@pytest.fixture
def db(engine):
    """A session factory for the test database. Every table is emptied after the test."""
    yield sessionmaker(bind=engine, autoflush=False)
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL lock_timeout = '5s'"))  # fail, not hang, if a test left a transaction open
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
