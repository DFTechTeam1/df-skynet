"""add duration_ms to df_engine_chat_assistants

- `duration_ms`: how long the answer took.
- User rows get `actual_completion_token` = their estimate (assistant rows already hold the real count).
  The downgrade does not revert this backfill.

Revision ID: 3a1b2c3d4e83
Revises: 3a1b2c3d4e82
Create Date: 2026-12-09 10:01:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e83"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e82"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_assistants"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("duration_ms", sa.DECIMAL(12, 6), nullable=False, server_default="0"))
    op.execute(
        f"UPDATE {TABLE_NAME} SET actual_completion_token = estimated_completion_token "
        "WHERE role = 'user' AND actual_completion_token = 0"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column(TABLE_NAME, "duration_ms")
