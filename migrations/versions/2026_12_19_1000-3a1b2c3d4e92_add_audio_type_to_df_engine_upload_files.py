"""add audio to df_engine_upload_files.type

- widen the type enum so files in upload/others are flagged as audio
- backfill rows already stored under upload/others (they were saved as image)

Revision ID: 3a1b2c3d4e92
Revises: 3a1b2c3d4e91
Create Date: 2026-12-19 10:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "3a1b2c3d4e92"
down_revision: Union[str, Sequence[str], None] = "3a1b2c3d4e91"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "df_engine_upload_files"
OLD_ENUM = sa.Enum("video", "image", "folder", name="upload_file_types")
NEW_ENUM = sa.Enum("video", "image", "folder", "audio", name="upload_file_types")


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(TABLE, "type", existing_type=OLD_ENUM, type_=NEW_ENUM, existing_nullable=False)
    op.execute(f"UPDATE {TABLE} SET type = 'audio' WHERE type = 'image' AND path LIKE '%/upload/others/%'")


def downgrade() -> None:
    """Downgrade schema."""
    # Audio rows can't be represented in the narrower enum - drop them before shrinking it.
    op.execute(f"DELETE FROM {TABLE} WHERE type = 'audio'")
    op.alter_column(TABLE, "type", existing_type=NEW_ENUM, type_=OLD_ENUM, existing_nullable=False)
