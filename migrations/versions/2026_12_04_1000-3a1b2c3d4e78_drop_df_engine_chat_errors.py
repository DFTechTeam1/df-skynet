"""drop df_engine_chat_errors

The table is no longer used. Downgrade recreates the empty table; the dropped error rows are not restored.

Revision ID: 3a1b2c3d4e78
Revises: 3a1b2c3d4e77
Create Date: 2026-12-04 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e78"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e77"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_NAME = "df_engine_chat_errors"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_table(TABLE_NAME)


def downgrade() -> None:
    """Downgrade schema."""
    op.create_table(
        TABLE_NAME,
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column(
            "chat_id", mysql.BIGINT(unsigned=True), sa.ForeignKey("df_engine_chat_assistants.id"), nullable=False
        ),
        sa.Column("message", sa.Text, nullable=False),
    )
    op.create_index("idx_chat_errors_chat_id", TABLE_NAME, ["chat_id"])
