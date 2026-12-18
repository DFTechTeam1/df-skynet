from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from apps.secret import DB_ASYNC_URL
from log import logging
from middlewares.lang import resolve_message
from services.mysql import make_session
from services.mysql.model import DfEngineApiKeys, DfEngineChatAssistants, DfEngineChatSessions
from services.pusher import send_new_session, send_new_session_error
from services.rmq.handlers.chunk_compact import run_plan
from services.redis import client as redis_client
from services.rmq.handlers.compact_bubble import get_latest_compact, plan_compact
from static.variables.chat_assistant import (
    COMPACT_TRANSFER,
    PREVIOUS_SUMMARY_PREFIX,
    TRANSFER_LOCK_KEY,
    TRANSFER_LOCK_TTL_SECONDS,
)


class TransferFailed(Exception):
    """The transfer cannot go on; `message` is the key of the text the user is shown."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@asynccontextmanager
async def transfer_lock(session_id: int) -> AsyncGenerator[None, None]:
    """One transfer per chat at a time. Only a dead chat is transferred and a dead chat is never `is_compacting`, so the
    guard is a Redis key, not the flag. A second run fails fast; the key is freed when the run ends."""
    key = TRANSFER_LOCK_KEY.format(session_id=session_id)
    if not await redis_client().set(key, "1", nx=True, ex=TRANSFER_LOCK_TTL_SECONDS):
        raise TransferFailed("chat_assistant_compacting_in_progress")
    try:
        yield
    finally:
        await redis_client().delete(
            key
        )  # ponytail: a run longer than the TTL loses its lock; add a refresh if chats get that big


async def summarise_chat(db: AsyncSession, payload: dict[str, Any]) -> str:
    """Brings the chat's own summaries up to its last message and returns the newest one. The latest summary plus
    every row after it are compacted whatever the token budget (`force`): one call when they fit the model, in chunks
    when they do not. Chunks are saved on the chat as they succeed, so a retry never repeats them. When the latest
    summary already covers every row nothing is called and it is used as it is."""
    plan = await plan_compact(db, payload["session_id"], payload["up_to_row_id"], force=True)
    if plan is not None and not await run_plan(db, payload, plan, COMPACT_TRANSFER):
        raise TransferFailed("chat_assistant_transfer_failed")
    latest = await get_latest_compact(db, payload["session_id"])
    if latest is None:
        raise TransferFailed("chat_assistant_nothing_to_transfer")
    return latest["content"]


async def create_session_with_summary(db: AsyncSession, payload: dict[str, Any], summary: str) -> str:
    """The new session (same project, menu, topic and params, owned by the user) and its only row: a system row with
    the summary. Both are written in one transaction, so a failure leaves nothing behind. The compacted bubbles stay
    with the chat they were written for. The templates are not copied: a chat reads the live ones when it answers."""
    old = (
        await db.execute(
            select(
                DfEngineChatSessions.topic,
                DfEngineChatSessions.menu_id,
                DfEngineChatSessions.project_id,
                DfEngineChatSessions.params,
            ).where(DfEngineChatSessions.id == payload["session_id"])  # type: ignore
        )
    ).one()
    new_session = DfEngineChatSessions(
        topic=old.topic,
        menu_id=old.menu_id,
        project_id=old.project_id,
        created_by=payload["user_id"],
        params=old.params,
    )
    db.add(new_session)
    await db.flush()
    db.add(
        DfEngineChatAssistants(
            session_id=new_session.id,
            role="system",
            apikeyable_id=payload["api_key"]["id"],
            apikeyable_type=DfEngineApiKeys.__name__,
            content=PREVIOUS_SUMMARY_PREFIX + summary,
        )
    )
    await db.commit()
    return new_session.uid


async def compact_transfer(payload: dict[str, Any]) -> None:
    """Transfer knowledge, on the compact queue: takes the chat's transfer lock, summarises all of it, then creates the
    new session and tells the FE (`new-session` with its uid, on the chat's channel). Any failure tells the FE why
    (`new-session` with an error, on the user's channel) and creates nothing. Never raises. The chat's own flags
    (`is_dead`, `is_compacting`) are not touched; chunks that did succeed still ended the failure streak."""
    try:
        async with make_session(DB_ASYNC_URL)() as db:
            async with transfer_lock(payload["session_id"]):  # a second click, or a transfer still running
                summary = await summarise_chat(db, payload)
                new_session_uid = await create_session_with_summary(db, payload, summary)
    except TransferFailed as exc:
        send_new_session_error(payload["user_id"], resolve_message(exc.message, payload["lang"]))
    except Exception:
        logging.exception("transfer knowledge failed session_id=%s", payload["session_id"])
        send_new_session_error(payload["user_id"], resolve_message("chat_assistant_transfer_failed", payload["lang"]))
    else:
        send_new_session(payload["session_uid"], new_session_uid)
