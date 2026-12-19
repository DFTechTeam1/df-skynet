"""A chat message that failed all its retries: tell the user the same way a failed answer does, so the FE can show
the resend action (can_resend is true for a user row whose status_code is not 200)."""

import asyncio
from typing import Any
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from apps.secret import DB_ASYNC_URL
from log import logging
from middlewares.lang import resolve_message
from services.image_compress import remove_temp_files
from services.mysql import make_session
from services.mysql.model import DfEngineApiKeys, DfEngineChatAssistants
from services.slack_message import notify_chat_failed
from services.pusher import send_chat_assistant, send_chat_insertion
from static.variables.chat_assistant import COMPACT_POST, COMPACT_TRANSFER

FAILED_STATUS_CODE = 502


def is_duplicate_reply(exc: Exception) -> bool:
    """The UNIQUE `reply_to_id` refused a second reply: the message was already answered."""
    return isinstance(exc, IntegrityError) and "reply_to_id" in str(exc.orig)


async def mark_chat_failed(payload: dict[str, Any], exc: Exception) -> None:
    remove_temp_files(payload.get("temp_files"))  # gave up: no retry will need the smaller image copies
    # A POST or transfer compaction has no user message waiting
    if payload.get("compact_type") in (COMPACT_POST, COMPACT_TRANSFER) or "chat_id" not in payload:
        return
    logging.error("chat message gave up chat_id=%s: %s", payload["chat_id"], exc)
    async with make_session(DB_ASYNC_URL)() as db:
        reply = DfEngineChatAssistants(
            session_id=payload["session_id"],
            role="assistant",
            model_id=payload["model"]["id"],
            apikeyable_id=payload["api_key"]["id"],
            apikeyable_type=DfEngineApiKeys.__name__,
            content=resolve_message("chat_assistant_failed", payload["lang"]),
            status_code=FAILED_STATUS_CODE,
            reply_to_id=payload["chat_id"],
        )
        db.add(reply)
        try:
            await db.flush()
        except IntegrityError as error:
            if not is_duplicate_reply(error):
                raise
            logging.info("chat message already answered chat_id=%s, nothing to fail", payload["chat_id"])
            return
        await db.execute(
            update(DfEngineChatAssistants)
            .where(DfEngineChatAssistants.id == payload["chat_id"])  # type: ignore
            .values(status_code=FAILED_STATUS_CODE)
        )
        await db.commit()
    await asyncio.to_thread(notify_chat_failed, payload, exc)
    send_chat_insertion("success", payload["session_uid"], payload.get("chat_uid"))
    send_chat_assistant("failed", payload["session_uid"], reply.uid)
