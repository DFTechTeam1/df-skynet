"""add is_dead to df_engine_chat_sessions

- `is_dead`: the chat can no longer be continued. It is set when the last compaction retry fails (the chat was
  already at 3 failed compactions in a row). Only transfer knowledge or a new session are left. Never cleared.

Revision ID: 3a1b2c3d4e91
Revises: 3a1b2c3d4e90
Create Date: 2026-12-16 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e91"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_sessions"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("is_dead", sa.Boolean, nullable=False, server_default=sa.false()))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column(TABLE_NAME, "is_dead")
