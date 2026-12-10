"""add thumbnail_failed_at to df_engine_generation_results

Set when the thumbnail task gave up on a broken source file, so the backfill seeder skips it.

Revision ID: 3a1b2c3d4e88
Revises: 3a1b2c3d4e87
Create Date: 2026-12-10 11:01:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e88"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e87"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_generation_results"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("thumbnail_failed_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column(TABLE_NAME, "thumbnail_failed_at")
