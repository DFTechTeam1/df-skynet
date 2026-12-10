"""add token tracking columns to df_engine_chat_assistants and drop its message_id

- `prompt_tokens`, `actual_completion_token`: from the completion response usage, assistant rows only.
- `estimated_completion_token`: ceil(len(content) / chars-per-token), for user/assistant rows.
- `accuracy_completion_token`: decimal(12, 6), max(0, 1 - abs(estimated - actual) / actual): 1 = exact, 0 = big gap or no actual.
- `message_id` (and its unique constraint) is dropped.

Existing user/assistant rows get `estimated_completion_token` backfilled; their actual/prompt tokens were never stored,
so those and the accuracy stay 0.

Revision ID: 3a1b2c3d4e79
Revises: 3a1b2c3d4e78
Create Date: 2026-12-04 10:01:00.000000

"""

import math
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e79"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e78"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


TABLE_NAME = "df_engine_chat_assistants"
DOUBLE_COLUMNS = ("prompt_tokens", "estimated_completion_token", "actual_completion_token")
MESSAGE_ID_CONSTRAINT = f"uq_{TABLE_NAME}_message_id"
BATCH_SIZE = 1000
CHARS_PER_TOKEN = 1.5  # frozen copy of static.variables.chat_assistant.PER_CHAR_RATIO at the time of this migration


def upgrade() -> None:
    """Upgrade schema."""
    for name in DOUBLE_COLUMNS:
        op.add_column(TABLE_NAME, sa.Column(name, mysql.DOUBLE, nullable=False, server_default="0"))
    op.add_column(
        TABLE_NAME, sa.Column("accuracy_completion_token", sa.DECIMAL(12, 6), nullable=False, server_default="0")
    )

    bind = op.get_bind()
    select = sa.text(
        f"SELECT id, content FROM {TABLE_NAME} "
        "WHERE role IN ('user', 'assistant') AND id > :last_id ORDER BY id LIMIT :limit"
    )
    update = sa.text(f"UPDATE {TABLE_NAME} SET estimated_completion_token = :estimate WHERE id = :id")
    last_id = 0
    while True:
        rows = bind.execute(select, {"last_id": last_id, "limit": BATCH_SIZE}).fetchall()
        if not rows:
            break
        bind.execute(
            update, [{"id": row.id, "estimate": math.ceil(len(row.content or "") / CHARS_PER_TOKEN)} for row in rows]
        )
        last_id = rows[-1].id

    op.drop_constraint(MESSAGE_ID_CONSTRAINT, TABLE_NAME, type_="unique")
    op.drop_column(TABLE_NAME, "message_id")


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("message_id", sa.CHAR(36), nullable=True))
    op.create_unique_constraint(MESSAGE_ID_CONSTRAINT, TABLE_NAME, ["message_id"])
    for name in (*DOUBLE_COLUMNS, "accuracy_completion_token"):
        op.drop_column(TABLE_NAME, name)
