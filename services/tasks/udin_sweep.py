from datetime import timedelta
from typing import Any
from log import logging
from services.celery_app import UDIN_SWEEP, celery_app
from services.mysql import get_sync_db
from services.redis import CacheKeys, sync_client
from services.mysql.model import DfEngineGenerationUploads
from services.mysql.model.df_engine_generation_uploads import UploadStatuses
from services.tasks.queries import find_orphan_generations, find_reupload_candidates
from services.tasks.udin_uploader import MAX_SWEEP_ATTEMPTS, udin_uploader  # noqa: F401
from utils import local_time

ORPHAN_MIN_AGE = timedelta(minutes=10)  # only spares brand-new generations; the lock below is the real guard
LOCK_TTL = 400  # same as the manual re-upload endpoint: > the uploader's 360s time limit


def flag_orphans() -> int:
    """`success` generations that lost their result rows: flag them so the sweep below re-uploads from `response`."""
    with get_sync_db() as db:
        orphans = find_orphan_generations(db, local_time() - ORPHAN_MIN_AGE)
        flagged = 0
        for generation_id, upload in orphans:
            if upload is None:
                upload = DfEngineGenerationUploads(generation_id=generation_id)
            elif upload.upload_status == UploadStatuses.failed or upload.sweep_attempts >= MAX_SWEEP_ATTEMPTS:
                continue  # retries exhausted: manual re-upload only
            upload.upload_status = UploadStatuses.pending  # the uploader skips rows already marked success
            upload.needs_reconciliation = True
            db.add(upload)
            flagged += 1
    return flagged


@celery_app.task(name=UDIN_SWEEP)
def udin_sweep() -> dict[str, Any]:
    flagged = flag_orphans()
    with get_sync_db() as db:
        candidates = find_reupload_candidates(db, MAX_SWEEP_ATTEMPTS)

    redis, key = sync_client(), CacheKeys()
    requeued = 0
    for generation_id, user_id in candidates:
        # shared with the manual re-upload endpoint and released by GenerationTask on success/failure
        lock = key.generation_reupload_lock(generation_id)
        if not redis.set(lock, "sweep", nx=True, ex=LOCK_TTL):
            continue  # an upload for this generation is already running
        try:
            udin_uploader.delay(generation_id, user_id)  # type: ignore
        except Exception:
            redis.delete(lock)
            raise
        requeued += 1

    logging.info(f"udin_sweep requeued {requeued}/{len(candidates)} stuck upload(s)")
    return {"requeued": requeued, "orphans_flagged": flagged}
