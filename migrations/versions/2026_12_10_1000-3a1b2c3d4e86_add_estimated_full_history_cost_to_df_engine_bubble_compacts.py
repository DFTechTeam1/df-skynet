"""add estimated_full_history_cost to df_engine_bubble_compacts

- `estimated_full_history_cost`: the model's rough estimate, in USD, of the input cost of the next chat request if it
  carried the whole chat with no summary. Compare it with the real cost saved on the chat replies.

Revision ID: 3a1b2c3d4e86
Revises: 3a1b2c3d4e85
Create Date: 2026-12-10 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e86"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e85"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_bubble_compacts"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        TABLE_NAME, sa.Column("estimated_full_history_cost", sa.DECIMAL(12, 6), nullable=False, server_default="0")
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column(TABLE_NAME, "estimated_full_history_cost")
