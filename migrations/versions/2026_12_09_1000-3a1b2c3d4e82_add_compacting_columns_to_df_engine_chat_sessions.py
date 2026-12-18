"""add compacting columns to df_engine_chat_sessions

- `total_cost`: running cost of the session (chat answers + compactions).
- `latest_counted_row`: id of the last chat row folded into a summary.
- `is_compacting`: true while the session is being compacted; the chat is locked meanwhile.

Revision ID: 3a1b2c3d4e82
Revises: 3a1b2c3d4e81
Create Date: 2026-12-09 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e82"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e81"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_sessions"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("total_cost", sa.DECIMAL(12, 6), nullable=False, server_default="0"))
    op.add_column(TABLE_NAME, sa.Column("latest_counted_row", mysql.BIGINT(unsigned=True), nullable=True))
    op.add_column(TABLE_NAME, sa.Column("is_compacting", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """Downgrade schema."""
    for column in ("is_compacting", "latest_counted_row", "total_cost"):
        op.drop_column(TABLE_NAME, column)
