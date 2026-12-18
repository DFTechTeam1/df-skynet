"""Enqueue a thumbnail task for every image/video that has none yet. Safe to rerun: the task skips rows that already
have one, and files it gave up on (`thumbnail_failed_at`) are not enqueued again."""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))  # lets `python seeder/<name>.py` find project packages

from sqlalchemy import select

from log import logging
from services.mysql import get_sync_db
from services.mysql.model import DfEngineGenerationResults, DfEngineUploadFiles
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.tasks.thumbnail import generate_thumbnail

BATCH_SIZE = 500
IMAGE_AND_VIDEO = [UploadFileTypes.image, UploadFileTypes.video]


def pending_query(model, extra_filters=()):
    """Next batch of rows with no thumbnail yet, skipping files the task already gave up on."""
    return (
        select(model.id, model.uid)
        .where(
            model.thumbnail.is_(None),
            model.thumbnail_failed_at.is_(None),
            model.path != "",
            *extra_filters,
        )
        .order_by(model.id)
        .limit(BATCH_SIZE)
    )


def seed() -> None:
    # (model, task kind, extra filters)
    targets = (
        (DfEngineGenerationResults, "generation", ()),
        (DfEngineUploadFiles, "upload", (DfEngineUploadFiles.type.in_(IMAGE_AND_VIDEO),)),
    )
    for model, kind, extra_filters in targets:
        last_id, enqueued = 0, 0
        while True:
            with get_sync_db() as session:
                rows = session.execute(pending_query(model, extra_filters).where(model.id > last_id)).all()
            if not rows:
                break
            for _, uid in rows:
                generate_thumbnail.delay(kind, uid)  # type: ignore
            last_id, enqueued = rows[-1][0], enqueued + len(rows)
        logging.info(f"seeder=thumbnail_backfill kind={kind} enqueued={enqueued}")


if __name__ == "__main__":
    seed()
