"""create df_engine_elements (start of the feat_element branch)

Revision ID: e48c6b76e175
Revises: f9a0b1c2d3e4
Create Date: 2026-12-02 17:18:40.424713

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import BIGINT, LONGTEXT

from enums.elements import ElementTypes

# revision identifiers, used by Alembic.
revision: str = "e48c6b76e175"
down_revision: Union[str, Sequence[str], None] = "f9a0b1c2d3e4"
branch_labels: Union[str, Sequence[str], None] = ("feat_element",)
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_elements"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        TABLE_NAME,
        sa.Column("id", BIGINT(unsigned=True), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.CHAR(36), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime, nullable=True),
        sa.Column("type", sa.Enum(*[e.value for e in ElementTypes], name="element_types"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", LONGTEXT, nullable=True),
        sa.Column(
            "task_id", BIGINT(unsigned=True), sa.ForeignKey("project_tasks.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column(
            "song_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("project_song_lists.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("project_id", BIGINT(unsigned=True), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("created_by", BIGINT(unsigned=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_by", BIGINT(unsigned=True), sa.ForeignKey("users.id"), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table(TABLE_NAME)
