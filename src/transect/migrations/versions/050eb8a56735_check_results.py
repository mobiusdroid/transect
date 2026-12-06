"""check_results

Revision ID: 050eb8a56735
Revises: 64178d99812e
Create Date: 2026-11-09 18:00:00.000000

Adds the table the daemon saves check results to when TRANSECT_SAVE_RESULTS is on. It's
created whether or not saving is on, so turning saving on later needs no migration.

host_id references hosts with the default NO ACTION, so hard-deleting a host that has results
fails instead of cascading one huge delete; delete its results in batches first.
started_at has a B-tree index for `transect results prune`. Not BRIN: pruning frees old pages
that new rows then reuse, which widens BRIN ranges until the index no longer narrows anything.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '050eb8a56735'
down_revision: Union[str, Sequence[str], None] = '64178d99812e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('check_results',
    sa.Column('host_id', sa.Integer(), nullable=False),
    sa.Column('check_name', sa.String(length=64), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('duration_ms', sa.Double(), nullable=False),
    sa.Column('results', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['host_id'], ['hosts.id'], ),
    sa.PrimaryKeyConstraint('host_id', 'check_name', 'started_at')
    )
    op.create_index('ix_check_results_started_at', 'check_results', ['started_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_check_results_started_at', table_name='check_results')
    op.drop_table('check_results')
