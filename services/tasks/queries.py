"""Queries behind the beat-scheduled tasks. Each takes an open sync session and returns plain rows."""

from datetime import datetime
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session
from services.mysql.model import (
    DfEngineGenerationResults,
    DfEngineGenerations,
    DfEngineGenerationUploads,
    DfEngineQueues,
    DfEngineUploadFiles,
)
from services.mysql.model.df_engine_generation_uploads import UploadStatuses
from services.mysql.model.df_engine_generations import GenerationStatuses
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.search.docs import GENERATION_KINDS

FILE_KINDS = GENERATION_KINDS  # kinds that produce files


def find_orphan_generations(
    db: Session, created_before: datetime
) -> list[tuple[int, DfEngineGenerationUploads | None]]:
    """`success` file generations with a stored response but no result rows, with their upload row (if any)."""
    return (
        db.query(DfEngineGenerations.id, DfEngineGenerationUploads)
        .outerjoin(DfEngineGenerationUploads, DfEngineGenerationUploads.generation_id == DfEngineGenerations.id)
        .filter(
            DfEngineGenerations.status == GenerationStatuses.success,
            DfEngineGenerations.kind.in_(FILE_KINDS),  # type: ignore
            DfEngineGenerations.status_code == 200,
            DfEngineGenerations.response.isnot(None),  # type: ignore
            DfEngineGenerations.created_at < created_before,
            ~exists().where(DfEngineGenerationResults.generation_id == DfEngineGenerations.id),
        )
        .all()
    )


def find_reupload_candidates(db: Session, max_attempts: int) -> list[tuple[int, int]]:
    """`(generation_id, created_by)` of uploads flagged for reconciliation that still have attempts left."""
    return (
        db.query(DfEngineGenerationUploads.generation_id, DfEngineGenerations.created_by)
        .join(DfEngineGenerations, DfEngineGenerations.id == DfEngineGenerationUploads.generation_id)
        .filter(
            DfEngineGenerationUploads.needs_reconciliation.is_(True),
            DfEngineGenerationUploads.upload_status != UploadStatuses.success,
            DfEngineGenerationUploads.sweep_attempts < max_attempts,
            DfEngineGenerations.created_by.isnot(None),
        )
        .all()
    )


def find_stale_generations(db: Session, cutoff: datetime) -> list[tuple[int, int | None]]:
    """`(generation_id, created_by)` still queued/processing with no queue event since `cutoff`."""
    last_event = (
        select(func.max(DfEngineQueues.created_at))
        .where(DfEngineQueues.generation_id == DfEngineGenerations.id)
        .scalar_subquery()
    )
    return (
        db.query(DfEngineGenerations.id, DfEngineGenerations.created_by)
        .filter(
            DfEngineGenerations.status.in_([GenerationStatuses.queued, GenerationStatuses.processing]),  # type: ignore
            DfEngineGenerations.created_at < cutoff,
            func.coalesce(last_event, DfEngineGenerations.created_at) < cutoff,
        )
        .all()
    )


def find_unindexed_generation_uids(db: Session, limit: int) -> list[str]:
    rows = (
        db.query(DfEngineGenerationResults.uid)
        .join(DfEngineGenerations, DfEngineGenerations.id == DfEngineGenerationResults.generation_id)
        .filter(
            DfEngineGenerationResults.is_main.is_(True),
            DfEngineGenerations.kind.in_(GENERATION_KINDS),
            DfEngineGenerations.status == GenerationStatuses.success,
            or_(
                DfEngineGenerationResults.indexed_at.is_(None),
                DfEngineGenerationResults.indexed_at < DfEngineGenerationResults.updated_at,
            ),
        )
        .limit(limit)
        .all()
    )
    return [uid for (uid,) in rows]


def find_unindexed_upload_uids(db: Session, limit: int) -> list[str]:
    rows = (
        db.query(DfEngineUploadFiles.uid)
        .filter(
            DfEngineUploadFiles.type.in_((UploadFileTypes.image, UploadFileTypes.video)),
            or_(
                DfEngineUploadFiles.indexed_at.is_(None),
                DfEngineUploadFiles.indexed_at < DfEngineUploadFiles.updated_at,
            ),
        )
        .limit(limit)
        .all()
    )
    return [uid for (uid,) in rows]
