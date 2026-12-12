"""add compact lease and backoff columns to df_engine_chat_sessions

- `compacting_started_at`: when the running compaction took the chat; `is_compacting` only counts while it is fresh.
- `compact_fail_count`: failed compactions in a row, back to 0 on success.
- `compact_next_attempt_at`: no compaction before this moment (exponential backoff after a failure).

Revision ID: 3a1b2c3d4e89
Revises: 3a1b2c3d4e88
Create Date: 2026-12-12 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e89"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e88"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_sessions"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("compacting_started_at", sa.DateTime, nullable=True))
    op.add_column(
        TABLE_NAME, sa.Column("compact_fail_count", mysql.SMALLINT(unsigned=True), nullable=False, server_default="0")
    )
    op.add_column(TABLE_NAME, sa.Column("compact_next_attempt_at", sa.DateTime, nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    for column in ("compact_next_attempt_at", "compact_fail_count", "compacting_started_at"):
        op.drop_column(TABLE_NAME, column)
