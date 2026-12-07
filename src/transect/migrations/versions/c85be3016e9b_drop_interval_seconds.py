"""drop host_checks.interval_seconds

Revision ID: c85be3016e9b
Revises: 050eb8a56735
Create Date: 2026-12-07 18:30:00.000000

Checks run only when the API is asked to run them, so a check's interval is set by whatever
calls the API, not stored here. Downgrading restores the column with every check at 60 seconds,
the old default; the intervals that were set are lost.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c85be3016e9b'
down_revision: Union[str, Sequence[str], None] = '050eb8a56735'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_column('host_checks', 'interval_seconds')


def downgrade() -> None:
    """Downgrade schema."""
    # the server default fills existing rows; then it's removed, as the baseline schema had none
    op.add_column('host_checks', sa.Column('interval_seconds', sa.Integer(), nullable=False, server_default='60'))
    op.alter_column('host_checks', 'interval_seconds', server_default=None)
