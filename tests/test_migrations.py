from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from transect.db import Base

TABLES = {table.name for table in Base.metadata.sorted_tables}

def test_migrated_schema_matches_the_models(engine):
    """The schema the migrations build matches the models."""
    # the same comparison as `alembic check`; the test schema was built by the migrations, see conftest.py
    with engine.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn), Base.metadata) == []

def test_migrations_downgrade_and_upgrade_again(engine, migrate):
    """Every migration can be downgraded to base and upgraded again."""
    migrate("downgrade", "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    migrate("upgrade", "head")
    assert set(inspect(engine).get_table_names()) == TABLES | {"alembic_version"}
