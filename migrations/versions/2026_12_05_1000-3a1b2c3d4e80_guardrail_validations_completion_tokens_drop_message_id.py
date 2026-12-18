"""add completion_tokens to and drop message_id from df_engine_guardrail_validations

Existing rows keep completion_tokens 0 (backfilled from response.usage.completion_tokens where present).

Revision ID: 3a1b2c3d4e80
Revises: 3a1b2c3d4e79
Create Date: 2026-12-05 10:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e80"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e79"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_guardrail_validations"
CONSTRAINT = f"uq_{TABLE_NAME}_message_id"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        TABLE_NAME, sa.Column("completion_tokens", mysql.BIGINT(unsigned=True), nullable=False, server_default="0")
    )
    op.execute(
        f"UPDATE {TABLE_NAME} SET completion_tokens = "
        "COALESCE(CAST(JSON_UNQUOTE(JSON_EXTRACT(response, '$.usage.completion_tokens')) AS UNSIGNED), 0) "
        "WHERE JSON_EXTRACT(response, '$.usage.completion_tokens') IS NOT NULL"
    )
    op.drop_constraint(CONSTRAINT, TABLE_NAME, type_="unique")
    op.drop_column(TABLE_NAME, "message_id")


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("message_id", sa.CHAR(36), nullable=True))
    op.create_unique_constraint(CONSTRAINT, TABLE_NAME, ["message_id"])
    op.drop_column(TABLE_NAME, "completion_tokens")
