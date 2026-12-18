"""add summary columns to df_engine_bubble_compacts

- `content`: the summary text.
- `type`: PRE (compacted after a user row) or POST (after the assistant's reply).
- `triggered_by`: id of the chat row whose insertion fired the run.
- `duration_ms`: how long the compaction took.

Revision ID: 3a1b2c3d4e84
Revises: 3a1b2c3d4e83
Create Date: 2026-12-09 10:02:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e84"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e83"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_bubble_compacts"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("content", mysql.LONGTEXT, nullable=False))
    op.add_column(TABLE_NAME, sa.Column("type", sa.String(4), nullable=False, server_default="POST"))
    op.add_column(
        TABLE_NAME, sa.Column("triggered_by", mysql.BIGINT(unsigned=True), nullable=False, server_default="0")
    )
    op.add_column(TABLE_NAME, sa.Column("duration_ms", sa.DECIMAL(12, 6), nullable=False, server_default="0"))


def downgrade() -> None:
    """Downgrade schema."""
    for column in ("duration_ms", "triggered_by", "type", "content"):
        op.drop_column(TABLE_NAME, column)
