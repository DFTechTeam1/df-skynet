"""allow prompt_validation generations: nullable menu_id/feature_id, new kind

Revision ID: a1b2c3d4e5f7
Revises: f8d0b2e4a6c7
Create Date: 2026-10-22 10:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import BIGINT

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f7"
down_revision: Union[str, Sequence[str], None] = "f8d0b2e4a6c7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "df_engine_generations"

OLD_KINDS = ("image", "video", "element", "storyboard", "keyframe", "motion", "chat", "enhancer", "image_edit")
NEW_KINDS = OLD_KINDS + ("prompt_validation",)


def upgrade() -> None:
    """Upgrade schema."""
    for column in ("menu_id", "feature_id"):
        op.alter_column(TABLE_NAME, column, existing_type=BIGINT(unsigned=True), nullable=True, server_default=None)
    op.alter_column(
        TABLE_NAME,
        "kind",
        existing_type=sa.Enum(*OLD_KINDS, name="generation_kinds"),
        type_=sa.Enum(*NEW_KINDS, name="generation_kinds"),
        existing_nullable=False,
    )


def _delete_unrepresentable_generations() -> None:
    """The foreign keys onto generations don't cascade, so dependent rows are removed (or unlinked) first."""
    doomed = "(g.kind = 'prompt_validation' OR g.menu_id IS NULL OR g.feature_id IS NULL)"
    join = f"JOIN {TABLE_NAME} g ON g.id ="
    results = "df_engine_generation_results"

    # grandchildren: rows pointing at a child of a doomed generation
    op.execute(
        "DELETE t FROM df_engine_scene_shots t JOIN df_engine_storyboard_scenes s ON s.id = t.scene_id "
        f"{join} s.story_id WHERE {doomed}"
    )
    op.execute(
        "DELETE t FROM df_engine_generation_reconciliation_issues t "
        f"JOIN df_engine_generation_uploads u ON u.id = t.upload_id {join} u.generation_id WHERE {doomed}"
    )
    op.execute(
        f"DELETE t FROM df_engine_generation_references t JOIN {results} r ON r.id = t.result_id "
        f"{join} r.generation_id WHERE {doomed}"
    )
    op.execute(
        f"UPDATE {results} t JOIN {results} r ON r.id = t.parent_id {join} r.generation_id "
        f"SET t.parent_id = NULL WHERE {doomed}"
    )

    # optional links from rows that may survive
    for table, column in (("df_engine_video_generation_details", "enhancer_id"), (TABLE_NAME, "enhance_id")):
        op.execute(f"UPDATE {table} t {join} t.{column} SET t.{column} = NULL WHERE {doomed}")

    # direct children
    for table, column in (
        ("df_engine_generation_reconciliation_issues", "generation_id"),
        ("df_engine_generation_references", "generation_id"),
        (results, "generation_id"),
        ("df_engine_generation_uploads", "generation_id"),
        ("df_engine_storyboard_scenes", "story_id"),
        ("df_engine_storyboard_details", "generation_id"),
        ("df_engine_keyframe_details", "generation_id"),
        ("df_engine_motion_details", "generation_id"),
        ("df_engine_video_generation_details", "generation_id"),
        ("df_engine_upload_file_references", "generation_id"),
        ("df_engine_queues", "generation_id"),
    ):
        op.execute(f"DELETE t FROM {table} t {join} t.{column} WHERE {doomed}")

    op.execute(f"DELETE g FROM {TABLE_NAME} g WHERE {doomed}")


def downgrade() -> None:
    """Downgrade schema. Rows with no menu/feature (prompt_validation and any other kind written
    after the upgrade) can't exist under the old NOT NULL schema, so they are deleted first."""
    _delete_unrepresentable_generations()
    op.alter_column(
        TABLE_NAME,
        "kind",
        existing_type=sa.Enum(*NEW_KINDS, name="generation_kinds"),
        type_=sa.Enum(*OLD_KINDS, name="generation_kinds"),
        existing_nullable=False,
    )
    for column in ("menu_id", "feature_id"):
        op.alter_column(TABLE_NAME, column, existing_type=BIGINT(unsigned=True), nullable=False)
