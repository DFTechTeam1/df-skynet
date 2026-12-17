"""create df_engine_bubble_compacts

The summary row (role is always system) that replaces the chat rows up to `latest_row_id`.
`model_id` is the text model that wrote the summary (many bubble compacts per model).

Revision ID: 3a1b2c3d4e81
Revises: 3a1b2c3d4e80
Create Date: 2026-12-05 10:01:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e81"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e80"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_bubble_compacts"
DOUBLE_COLUMNS = ("prompt_tokens", "estimated_completion_token", "actual_completion_token", "accuracy_completion_token")


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        TABLE_NAME,
        sa.Column("id", mysql.BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.CHAR(36), nullable=False, unique=True),
        sa.Column("session_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("role", sa.String(255), nullable=False),
        sa.Column("latest_row_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("apikeyable_id", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("apikeyable_type", sa.String(255), nullable=False),
        sa.Column("model_id", mysql.BIGINT(unsigned=True), nullable=False),
        *[sa.Column(name, mysql.DOUBLE, nullable=False, server_default="0") for name in DOUBLE_COLUMNS],
        sa.Column("cost", sa.DECIMAL(12, 6), nullable=False, server_default="0"),
        sa.Column("exchange_rate", sa.DECIMAL(20, 8), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["model_id"], ["df_engine_model_options.id"], name="fk_bubble_compacts_model_id"),
    )
    # Polymorphic: apikeyable_type is DfEngineApiKeys | DfEngineApiKeySnapshots, so no FK.
    op.create_index("idx_bubble_compacts_apikeyable", TABLE_NAME, ["apikeyable_type", "apikeyable_id"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table(TABLE_NAME)
