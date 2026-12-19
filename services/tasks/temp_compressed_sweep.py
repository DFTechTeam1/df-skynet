import os
import time
from typing import Any
from log import logging
from services.celery_app import TEMP_COMPRESSED_SWEEP, celery_app
from services.image_compress import TEMP_COMPRESSED_DIR, remove_temp_files
from static.variables.image_compress import SWEEP_BATCH_SIZE, SWEEP_MIN_AGE_SECONDS, SWEEP_NEXT_BATCH_DELAY


def expired_files(limit: int) -> list[str]:
    """Up to `limit` names of files old enough to be leftovers. The folder is read lazily, never listed whole."""
    cutoff = time.time() - SWEEP_MIN_AGE_SECONDS
    found: list[str] = []
    try:
        with os.scandir(TEMP_COMPRESSED_DIR) as entries:
            for entry in entries:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    found.append(entry.name)
                    if len(found) >= limit:
                        break
    except FileNotFoundError:
        pass
    return found


@celery_app.task(bind=True, name=TEMP_COMPRESSED_SWEEP, soft_time_limit=120, time_limit=150)
def temp_compressed_sweep(self) -> dict[str, Any]:
    """Safety net for files a crashed worker left behind (a normal request deletes its own). Works one batch at a
    time and queues itself again while a batch came back full, so a big folder never makes one long task."""
    names = expired_files(SWEEP_BATCH_SIZE)
    remove_temp_files(names)
    more = len(names) >= SWEEP_BATCH_SIZE
    logging.info(f"temp compressed sweep deleted={len(names)} more={more}")
    if more:
        self.apply_async(countdown=SWEEP_NEXT_BATCH_DELAY)
    return {"deleted": len(names), "more": more}
