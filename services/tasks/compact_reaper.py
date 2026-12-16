from datetime import datetime, timedelta
from typing import Any
from redis import Redis
from sqlalchemy import case, or_, select, update
from sqlalchemy.orm import Session
from log import logging
from services.celery_app import COMPACT_REAPER, celery_app
from services.mysql import get_sync_db
from services.mysql.model import DfEngineChatSessions
from services.redis import sync_client
from static.variables.chat_assistant import COMPACT_HEARTBEAT_KEY, COMPACT_REAPER_GRACE_SECONDS
from utils import local_time


def free_dead_flags(db: Session, redis: Redis, now: datetime) -> int:
    """Frees `is_compacting` for chats whose compaction is not alive: the flag is set, the run is older than the grace
    and its Redis heartbeat key is gone (the worker was killed, e.g. a deploy or an OOM). The rows are locked while
    they are looked at (`FOR UPDATE`), so this cannot race a run that is claiming or releasing the chat. A freed run is
    not a failed compaction: the count is not touched, and the start time is cleared only when there are no failures,
    like any release. Returns how many chats were freed."""
    stuck = (
        db.execute(
            select(DfEngineChatSessions.id)  # type: ignore
            .where(
                DfEngineChatSessions.is_compacting.is_(True),  # type: ignore
                or_(
                    DfEngineChatSessions.compacting_started_at.is_(None),  # type: ignore
                    DfEngineChatSessions.compacting_started_at < now - timedelta(seconds=COMPACT_REAPER_GRACE_SECONDS),  # type: ignore
                ),
            )
            .with_for_update()
        )
        .scalars()
        .all()
    )
    freed = 0
    for session_id in stuck:
        if redis.exists(COMPACT_HEARTBEAT_KEY.format(session_id=session_id)):
            continue
        db.execute(
            update(DfEngineChatSessions)
            .where(DfEngineChatSessions.id == session_id)  # type: ignore
            .values(
                is_compacting=False,
                compacting_started_at=case(
                    (DfEngineChatSessions.compact_fail_count == 0, None),  # type: ignore
                    else_=DfEngineChatSessions.compacting_started_at,
                ),
            )
        )
        freed += 1
    return freed


@celery_app.task(name=COMPACT_REAPER)
def compact_reaper() -> dict[str, Any]:
    """Every 30 seconds: frees chats stuck in `is_compacting` because their worker died. If Redis cannot be reached
    nothing is freed (a missing key would then mean nothing), the next run tries again."""
    try:
        with get_sync_db() as db:
            freed = free_dead_flags(db, sync_client(), local_time())
    except Exception:
        logging.exception("compact reaper skipped, could not check the heartbeats")
        return {"freed": 0, "skipped": True}
    if freed:
        logging.warning(f"compact_reaper freed {freed} chat(s) whose compaction worker died")
    return {"freed": freed}
