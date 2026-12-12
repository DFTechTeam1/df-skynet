import asyncio
from typing import Any, Optional
from log import logging
from services.mysql import make_session
from services.rmq.handlers.chunk_compact import run_chunks
from services.rmq.handlers.compact_bubble import claim_compacting, plan_compact, release_compacting, run_compact
from services.rmq.publisher import publish_message
from apps.secret import DB_ASYNC_URL
from static.variables.chat_assistant import (
    CHAT_QUEUE_NAME,
    COMPACT_POST,
    COMPACT_PRE,
    COMPACT_PRE_TIMEOUT_SECONDS,
    COMPACT_QUEUE_NAME,
)


async def compact_if_needed(payload: dict[str, Any], up_to_row_id: int, compact_type: str) -> None:
    """Compacts the chat up to `up_to_row_id` when it is time to. Never raises: a failed compaction backs the chat off
    (the next runs skip until `compact_next_attempt_at`), and the chat is answered either way.

    A chat is compacted by one run at a time. The chat is claimed first and planned after, so a run that waited on
    another one never plans from a summary that is already out of date. When the chat is taken or backing off, this
    run skips: the chat call sends the latest summary plus every row after it, so nothing is lost, and a later run
    folds them in. PRE runs before the answer, so it gets a time limit; POST does not."""
    try:
        async with make_session(DB_ASYNC_URL)() as db:
            if not await claim_compacting(db, payload["session_id"]):
                logging.info("compacting skipped, chat busy or backing off session_id=%s", payload["session_id"])
                return
            ok: Optional[bool] = False  # whatever raises below counts as a failed run
            try:
                plan = await plan_compact(db, payload["session_id"], up_to_row_id)
                if plan is None:
                    ok = None  # nothing to compact yet: neither a success nor a failure
                    return
                # More than one chunk means the chat lagged behind (an earlier compaction failed)
                run = run_chunks if len(plan.chunks) > 1 else run_compact
                limit = COMPACT_PRE_TIMEOUT_SECONDS if compact_type == COMPACT_PRE else None
                ok = await asyncio.wait_for(run(db, payload, plan, compact_type), limit)
            finally:
                await release_compacting(db, payload["session_id"], ok)
    except Exception:
        logging.exception("compacting skipped session_id=%s type=%s", payload["session_id"], compact_type)


async def handle_compact(payload: dict[str, Any]) -> None:
    compact_type = payload["compact_type"]
    if compact_type == COMPACT_PRE:
        await compact_if_needed(payload, payload["chat_id"] - 1, COMPACT_PRE)
        chat_payload = {key: value for key, value in payload.items() if key != "compact_type"}
        await publish_message(chat_payload, CHAT_QUEUE_NAME)
    else:
        await compact_if_needed(payload, payload["reply_id"], COMPACT_POST)


def build_post_compact_payload(payload: dict[str, Any], reply_id: int) -> dict[str, Any]:
    """Only what a compaction needs; the chat messages stay behind."""
    keys = ("lang", "user_id", "api_key", "model", "session_id", "session_uid", "chat_id")
    return {**{key: payload[key] for key in keys}, "compact_type": COMPACT_POST, "reply_id": reply_id}


async def queue_post_compact(payload: dict[str, Any], reply_id: int) -> None:
    """Never raises: the reply is already saved, and a retry of the chat message would answer it twice."""
    try:
        await publish_message(build_post_compact_payload(payload, reply_id), COMPACT_QUEUE_NAME)
    except Exception:
        logging.exception("could not queue POST compaction session_id=%s reply_id=%s", payload["session_id"], reply_id)
