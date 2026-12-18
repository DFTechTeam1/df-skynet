import asyncio
from typing import Any, Optional
from log import logging
from services.mysql import make_session
from services.rmq.handlers.chunk_compact import run_plan
from sqlalchemy import select
from services.mysql.model import DfEngineChatSessions, Projects
from services.rmq.handlers.compact_bubble import claim_compacting, mark_dead_if_full, plan_compact, release_compacting
from services.rmq.handlers.transfer_knowledge import compact_transfer
from services.slack_message import notify_compaction_locked
from services.rmq.publisher import publish_message
from apps.secret import DB_ASYNC_URL
from static.variables.chat_assistant import (
    CHAT_QUEUE_NAME,
    COMPACT_POST,
    COMPACT_PRE,
    COMPACT_QUEUE_NAME,
    COMPACT_TRANSFER,
)


async def alert_locked(db, payload: dict[str, Any]) -> None:
    """Tells Slack that this chat just used up its retries. Best effort: a lookup or Slack error is only logged."""
    try:
        project_name = (
            await db.execute(
                select(Projects.name)
                .join(DfEngineChatSessions, DfEngineChatSessions.project_id == Projects.id)  # type: ignore
                .where(DfEngineChatSessions.id == payload["session_id"])  # type: ignore
            )
        ).scalar_one_or_none() or "-"
        await asyncio.to_thread(notify_compaction_locked, payload["session_uid"], project_name, payload["user_id"])
    except Exception:
        logging.exception("compaction lock alert failed session_id=%s", payload["session_id"])


async def compact_if_needed(payload: dict[str, Any], up_to_row_id: int, compact_type: str) -> None:
    """Compacts the chat up to `up_to_row_id` when it is time to. Never raises: a failed compaction (a provider error, a
    failed chunk, or a model call that hits the caller's own timeout) backs the chat off by the hour, and the chat is
    answered either way.

    A chat is compacted by one run at a time. The chat is claimed first and planned after, so a run that waited on
    another one never plans from a summary that is already out of date. When the chat is taken or waiting out a failed
    compaction, this run skips: the chat call sends the latest summary plus every row after it, so nothing is lost, and
    a later run folds them in. PRE, POST and transfer run the same way: no time limit of their own, each model call
    stops at the caller's timeout."""
    try:
        async with make_session(DB_ASYNC_URL)() as db:
            started_at = await claim_compacting(db, payload["session_id"])
            if started_at is None:
                logging.info(
                    "compacting skipped, chat busy or waiting out a failure session_id=%s", payload["session_id"]
                )
                return
            ok: Optional[bool] = False  # whatever raises below counts as a failed run
            try:
                plan = await plan_compact(db, payload["session_id"], up_to_row_id)
                if plan is None:
                    ok = None  # nothing to compact yet: neither a success nor a failure
                    return
                ok = await run_plan(db, payload, plan, compact_type)
            finally:
                if await release_compacting(db, payload["session_id"], ok, started_at):
                    await alert_locked(db, payload)
                # The last reply may have landed while this run held the chat: it is marked dead now that it let go
                await mark_dead_if_full(db, payload["session_id"])
    except Exception:
        logging.exception("compacting skipped session_id=%s type=%s", payload["session_id"], compact_type)


async def handle_compact(payload: dict[str, Any]) -> None:
    compact_type = payload["compact_type"]
    if compact_type == COMPACT_TRANSFER:
        await compact_transfer(payload)
        return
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
