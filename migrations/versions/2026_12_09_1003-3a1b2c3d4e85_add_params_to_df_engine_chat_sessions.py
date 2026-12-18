"""add params to df_engine_chat_sessions

- `params`: the latest parameters the user sent for this chat (e.g. resolution, aspect_ratio, duration), default {}.
  It replaces the params system message that was saved as a new chat row on every turn; the chat input now sends
  one params message built from this column.
- Existing chats start with {} (no backfill from the old params rows, which stay in df_engine_chat_assistants but are
  no longer sent).

Revision ID: 3a1b2c3d4e85
Revises: 3a1b2c3d4e84
Create Date: 2026-12-09 10:03:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e85"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e84"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_sessions"


def upgrade() -> None:
    """Upgrade schema."""
    # MySQL 8 has no plain literal default for JSON, an expression default is needed
    op.add_column(TABLE_NAME, sa.Column("params", sa.JSON, nullable=False, server_default=sa.text("(JSON_OBJECT())")))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column(TABLE_NAME, "params")
