"""Queries behind the beat-scheduled tasks. Each takes an open sync session and returns plain rows."""

from datetime import datetime
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session, aliased
from services.mysql.model import (
    DfEngineChatAssistants,
    DfEngineChatSessions,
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


def find_unanswered_chats(
    db: Session, older_than: datetime, newer_than: datetime, limit: int
) -> list[tuple[int, str, int, int | None, int | None, str]]:
    """User messages still marked fine (status 200) that nobody answered: (id, uid, session_id, model_id,
    apikeyable_id, session uid). Only columns the failed reply needs. A message is answered when a reply links to it
    (`reply_to_id`); messages older than the first linked reply were answered before the link existed and cannot be
    judged, so they are left alone."""
    reply = aliased(DfEngineChatAssistants)
    first_linked = select(func.min(DfEngineChatAssistants.reply_to_id)).scalar_subquery()
    return (
        db.query(
            DfEngineChatAssistants.id,
            DfEngineChatAssistants.uid,
            DfEngineChatAssistants.session_id,
            DfEngineChatAssistants.model_id,
            DfEngineChatAssistants.apikeyable_id,
            DfEngineChatSessions.uid,
        )
        .join(DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id)
        .filter(
            DfEngineChatAssistants.role == "user",
            func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,
            DfEngineChatAssistants.sent_at < older_than,
            DfEngineChatAssistants.sent_at > newer_than,
            DfEngineChatAssistants.id >= first_linked,
            ~exists().where(reply.reply_to_id == DfEngineChatAssistants.id),
        )
        .order_by(DfEngineChatAssistants.id)
        .limit(limit)
        .all()
    )  # type: ignore
