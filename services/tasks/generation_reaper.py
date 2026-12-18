from datetime import timedelta
from typing import Any
from log import logging
from services.celery_app import GENERATION_REAPER, celery_app
from services.mysql import get_sync_db
from services.mysql.model.df_engine_queues import QueueEventTypes
from services.pusher import broadcast_generation_status
from services.tasks.base import _generation_broadcast_context, _mark_generation_failed, log_queue
from services.tasks.queries import find_stale_generations
from utils import local_time

# Longest legit gap between two queue events is a video poll (30s) or a retry backoff (60s); the longest single task
# is the uploader's 360s hard limit. Anything silent for longer died without running `on_failure` (e.g. OOM kill).
STALE_AFTER = timedelta(minutes=15)


def _fail_stale(generation_id: int, user_id: int | None) -> None:
    _mark_generation_failed(
        generation_id, f"Generation timed out: no queue activity for {STALE_AFTER}", status_code=504
    )
    log_queue(
        generation_id=generation_id,
        queue_name=GENERATION_REAPER,
        event_type=QueueEventTypes.failed,
        attempt=1,
        task_id="reaper",
        detail={"message": f"no queue activity for {STALE_AFTER}; worker likely killed (OOM)"},
    )
    context = _generation_broadcast_context(generation_id, user_id) if user_id else None
    if context:
        gid, project_uid, task_uid, owner_id = context
        try:
            broadcast_generation_status(project_uid, task_uid, owner_id, gid, "failed", error="generation timed out")
        except Exception:
            logging.exception(f"reaper pusher failed generation_id={generation_id}")


@celery_app.task(name=GENERATION_REAPER)
def generation_reaper() -> dict[str, Any]:
    """Force-fail generations stuck in queued/processing with no queue event for STALE_AFTER. Never requeues: a
    requeue could bill OpenRouter twice, so the user retries manually from the failed state."""
    with get_sync_db() as db:
        stale = find_stale_generations(db, local_time() - STALE_AFTER)

    for generation_id, user_id in stale:
        _fail_stale(generation_id, user_id)

    logging.info(f"generation_reaper failed {len(stale)} stuck generation(s)")
    return {"reaped": len(stale)}
