import asyncio
from datetime import timedelta
from typing import Any
from log import logging
from middlewares.lang import DEFAULT_LANG
from services.celery_app import CHAT_REAPER, celery_app
from services.mysql import get_sync_db
from services.rmq.handlers.chat_failed import mark_chat_failed
from services.tasks.queries import find_unanswered_chats
from static.variables.chat_assistant import CHAT_REAPER_BATCH, CHAT_REAPER_MAX_AGE_HOURS, CHAT_REAPER_MIN_AGE_MINUTES
from utils import local_time


async def fail_chats(stale: list[tuple[Any, ...]]) -> int:
    """Fails each message the way a message that ran out of retries is failed (failed reply, then the pushes). The
    UNIQUE `reply_to_id` makes this safe against a late real reply: whichever reply is saved first stands."""
    failed = 0
    for chat_id, chat_uid, session_id, model_id, api_key_id, session_uid in stale:
        payload = {
            "lang": DEFAULT_LANG,  # the user's language is not stored with the message
            "session_id": session_id,
            "session_uid": session_uid,
            "chat_id": chat_id,
            "chat_uid": chat_uid,
            "model": {"id": model_id},
            "api_key": {"id": api_key_id},
        }
        try:
            await mark_chat_failed(payload, RuntimeError("no reply: the chat message was lost"))
            failed += 1
        except Exception:
            logging.exception(f"chat reaper could not fail chat_id={chat_id}")
    return failed


@celery_app.task(name=CHAT_REAPER)
def chat_reaper() -> dict[str, Any]:
    """Fails user messages that got no reply for CHAT_REAPER_MIN_AGE_MINUTES (the message was lost, e.g. the queue was
    wiped, or its worker died). Never sends the message again: that would be paid twice, the user resends."""
    now = local_time()
    with get_sync_db() as db:
        stale = find_unanswered_chats(
            db,
            older_than=now - timedelta(minutes=CHAT_REAPER_MIN_AGE_MINUTES),
            newer_than=now - timedelta(hours=CHAT_REAPER_MAX_AGE_HOURS),
            limit=CHAT_REAPER_BATCH,
        )
    failed = asyncio.run(fail_chats(stale)) if stale else 0
    logging.info(f"chat_reaper failed {failed}/{len(stale)} unanswered message(s)")
    return {"reaped": failed}
