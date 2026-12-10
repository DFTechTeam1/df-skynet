"""Enqueue a thumbnail task for every image/video that has none yet. Safe to rerun: the task skips rows that already
have one, and files it gave up on (`thumbnail_failed_at`) are not enqueued again."""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select
from log import logging
from services.mysql import get_sync_db
from services.mysql.model import DfEngineGenerationResults, DfEngineUploadFiles
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.tasks.thumbnail import generate_thumbnail

BATCH = 500


def pending(model, kind: str, extra=()):
    return (
        select(model.id, model.uid)
        .where(model.thumbnail.is_(None), model.thumbnail_failed_at.is_(None), model.path != "", *extra)
        .order_by(model.id)
        .limit(BATCH)
    )


def seed() -> None:
    targets = (
        (DfEngineGenerationResults, "generation", ()),
        (
            DfEngineUploadFiles,
            "upload",
            (DfEngineUploadFiles.type.in_([UploadFileTypes.image, UploadFileTypes.video]),),
        ),
    )
    for model, kind, extra in targets:
        last_id, total = 0, 0
        while True:
            with get_sync_db() as db:
                rows = db.execute(pending(model, kind, extra).where(model.id > last_id)).all()
            if not rows:
                break
            for row_id, uid in rows:
                generate_thumbnail.delay(kind, uid)  # type: ignore
            last_id, total = rows[-1][0], total + len(rows)
        logging.info(f"seeder=thumbnail_backfill kind={kind} enqueued={total}")


if __name__ == "__main__":
    seed()
