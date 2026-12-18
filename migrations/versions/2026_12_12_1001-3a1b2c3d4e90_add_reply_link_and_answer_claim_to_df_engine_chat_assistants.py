"""add reply link and answer claim to df_engine_chat_assistants

- `reply_to_id`: on a reply, the user row it answers. UNIQUE, so a message is answered at most once (a redelivered
  message, or the reaper racing a late real reply, cannot add a second reply). NULL on user/system rows and old replies.
- `answer_started_at`: on a user row, set just before the model call. A redelivered message that has it and no reply
  died mid-call, so it is failed instead of being sent (and paid) a second time.
- index (`role`, `sent_at`): the chat reaper looks for old user rows.

Revision ID: 3a1b2c3d4e90
Revises: 3a1b2c3d4e89
Create Date: 2026-12-12 10:01:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e90"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e89"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_chat_assistants"
FK_NAME = "fk_chat_assistants_reply_to_id"
UNIQUE_NAME = "uq_chat_assistants_reply_to_id"
INDEX_NAME = "ix_chat_assistants_role_sent_at"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(TABLE_NAME, sa.Column("reply_to_id", mysql.BIGINT(unsigned=True), nullable=True))
    op.add_column(TABLE_NAME, sa.Column("answer_started_at", sa.DateTime, nullable=True))
    op.create_foreign_key(FK_NAME, TABLE_NAME, TABLE_NAME, ["reply_to_id"], ["id"])
    op.create_unique_constraint(UNIQUE_NAME, TABLE_NAME, ["reply_to_id"])
    op.create_index(INDEX_NAME, TABLE_NAME, ["role", "sent_at"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(INDEX_NAME, table_name=TABLE_NAME)
    op.drop_constraint(FK_NAME, TABLE_NAME, type_="foreignkey")  # before the unique: MySQL's FK needs an index
    op.drop_constraint(UNIQUE_NAME, TABLE_NAME, type_="unique")
    op.drop_column(TABLE_NAME, "answer_started_at")
    op.drop_column(TABLE_NAME, "reply_to_id")
