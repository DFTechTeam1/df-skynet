import re
import time
from decimal import Decimal
from typing import Any, Optional
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from apps.secret import DB_ASYNC_URL
from log import logging
from middlewares.lang import resolve_message
from schemas.format.openrouter import ChatAssistantResponse
from services.chat_assistants import call_chat_completions, default_max_completion_tokens, provider_error_message
from services.mysql import get_usd_rate, make_session
from services.mysql.model import (
    DfEngineApiKeys,
    DfEngineAttachments,
    DfEngineChatAssistants,
    DfEngineChatReferences,
    DfEngineChatSessions,
    DfEngineGenerationResults,
    DfEngineUploadFiles,
)
from services.rmq.handlers.chat_context import build_chat_messages
from services.rmq.handlers.chat_failed import is_duplicate_reply, mark_chat_failed
from services.pusher import send_chat_assistant, send_chat_insertion
from utils import local_time


REFER_TAG = re.compile(r"<refer to ([0-9a-f-]{36})>", re.IGNORECASE)


def max_completion_tokens_of(top_provider: Optional[dict[str, Any]]) -> Optional[int]:
    """Output cap of the chat model: what is left of its context after the safety margin (None when it reports none)."""
    top_provider = top_provider or {}
    context_length = int(top_provider.get("context_length") or 0)
    if not context_length:
        return None
    return default_max_completion_tokens(context_length, int(top_provider.get("max_completion_tokens") or 0)) or None


async def find_referenced_files(db: AsyncSession, session_id: int, content: str) -> list[dict[str, Any]]:
    """The files a reply names with `<refer to uid>` that this chat already uses; a uid the model made up is ignored."""
    uids = {uid.lower() for uid in REFER_TAG.findall(content)}
    if not uids:
        return []
    found = []
    for model in (DfEngineUploadFiles, DfEngineGenerationResults):
        used_in_chat = (
            select(DfEngineAttachments.sourceable_id)
            .join(DfEngineChatReferences, DfEngineChatReferences.attachment_id == DfEngineAttachments.id)  # type: ignore
            .join(DfEngineChatAssistants, DfEngineChatAssistants.id == DfEngineChatReferences.chat_id)  # type: ignore
            .where(
                DfEngineChatAssistants.session_id == session_id,  # type: ignore
                DfEngineAttachments.sourceable_type == model.__name__,  # type: ignore
            )
        )
        rows = await db.execute(select(model.id, model.uid).where(model.uid.in_(uids), model.id.in_(used_in_chat)))  # type: ignore
        found += [{"id": row_id, "uid": uid, "sourceable_type": model.__name__} for row_id, uid in rows.all()]
    return found


async def already_answered(chat_id: int) -> bool:
    """A reply linked to this message exists: a redelivered message must not be sent to the model again."""
    async with make_session(DB_ASYNC_URL)() as db:
        found = await db.execute(
            select(DfEngineChatAssistants.id).where(DfEngineChatAssistants.reply_to_id == chat_id).limit(1)  # type: ignore
        )
        return found.first() is not None


async def claim_answer(db: AsyncSession, chat_id: int) -> bool:
    """Marks the message as sent to the model, once. True for the first run (rowcount 1); False when an earlier run
    already started it and left no reply, i.e. its worker died mid-call."""
    result = await db.execute(
        update(DfEngineChatAssistants)
        .where(DfEngineChatAssistants.id == chat_id, DfEngineChatAssistants.answer_started_at.is_(None))  # type: ignore
        .values(answer_started_at=local_time())
    )
    await db.commit()
    return result.rowcount == 1  # type: ignore


async def release_answer(chat_id: int) -> None:
    """The run failed while its process was alive, so the normal retry may send the message again."""
    async with make_session(DB_ASYNC_URL)() as db:
        await db.execute(
            update(DfEngineChatAssistants)
            .where(DfEngineChatAssistants.id == chat_id)  # type: ignore
            .values(answer_started_at=None)
        )
        await db.commit()


async def run_chat_assistant(payload: dict[str, Any]) -> Optional[int]:
    """Answers the user's message and returns the id of the saved assistant row (None when the answer failed)."""
    async with make_session(DB_ASYNC_URL)() as db:
        messages = await build_chat_messages(db, payload)
        claimed = await claim_answer(db, payload["chat_id"])
    if not claimed:
        # Sending it again would be paid twice and its first answer is lost: fail it, the user can resend
        logging.error("chat message was started before and never answered chat_id=%s", payload["chat_id"])
        await mark_chat_failed(payload, RuntimeError("the worker died while answering this message"))
        return None
    try:
        return await answer_chat(payload, messages)
    except Exception:
        await release_answer(payload["chat_id"])
        raise


async def answer_chat(payload: dict[str, Any], messages: list[dict[str, Any]]) -> Optional[int]:
    max_completion_tokens = max_completion_tokens_of(payload["model"].get("top_provider"))

    # Call the chat assistant model through OpenRouter (errors come back as a response with an "error" body)
    started = time.perf_counter()
    response = await call_chat_completions(
        api_key=payload["api_key"]["key"],
        messages=messages,
        model=payload["model"]["model_id"],
        user_id=payload["user_id"],
        response_format=ChatAssistantResponse,
        max_completion_tokens=max_completion_tokens,
    )
    duration_ms = Decimal(str(round((time.perf_counter() - started) * 1000, 6)))
    body = response.json()
    usage = body.get("usage") or {}

    is_success = "error" not in body
    status_code = response.status_code if is_success else max(response.status_code, 400)
    content = ""
    reply: dict[str, Any] = {}

    if is_success:
        try:
            parsed = body["choices"][0]["message"]["content"]  # already parsed to a dict by call_chat_completions
            content = parsed["content"]
            reply = parsed  # only once it is readable: unparsed text must not reach `reply.get` below
        except (KeyError, IndexError, TypeError):
            logging.exception("chat assistant reply unreadable for chat_id=%s", payload["chat_id"])
            is_success = False
            status_code = 502

    if not is_success:
        content = provider_error_message(body) or resolve_message("chat_assistant_failed", payload["lang"])

    # A generation prompt is only allowed once the user said yes; otherwise ask first
    has_prompt = bool(reply.get("has_generation_prompt"))
    will_prompt = bool(reply.get("will_generate_prompt"))
    if has_prompt and not payload.get("generate_prompt"):
        logging.warning("prompt written without a yes for chat_id=%s, asking first", payload["chat_id"])
        content = resolve_message("chat_assistant_confirm_generate_prompt", payload["lang"])
        has_prompt = False
        will_prompt = True
    will_prompt = will_prompt and not has_prompt

    # The files of the user's message are linked to the reply
    refs = payload.get("attachments", [])

    async with make_session(DB_ASYNC_URL)() as db:
        # Save the reply (tokens and cost come from the response; accuracy is computed on insert)
        chat_assistant = DfEngineChatAssistants(
            session_id=payload["session_id"],
            role="assistant",
            model_id=payload["model"]["id"],
            apikeyable_id=payload["api_key"]["id"],
            apikeyable_type=DfEngineApiKeys.__name__,
            content=content,
            status_code=status_code,
            total_tokens=usage.get("total_tokens", 0),
            cached_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            prompt_tokens=usage.get("prompt_tokens", 0),
            actual_completion_token=usage.get("completion_tokens", 0),
            cost=Decimal(str(usage.get("cost", 0))),
            duration_ms=duration_ms,
            exchange_rate=await db.run_sync(get_usd_rate),
            has_generation_prompt=has_prompt,
            will_generate_prompt=will_prompt,
            reply_to_id=payload["chat_id"],
        )
        db.add(chat_assistant)
        try:
            await db.flush()
        except IntegrityError as error:
            if not is_duplicate_reply(error):
                raise
            # Another run answered (or failed) this message first; its reply stands
            logging.warning("chat message already answered chat_id=%s, dropping this reply", payload["chat_id"])
            await db.rollback()
            return None

        if is_success and payload.get("generate_prompt"):
            # The "yes" is used up only once it was answered; after any failure the user can send it again
            await db.execute(
                update(DfEngineChatAssistants)
                .where(
                    DfEngineChatAssistants.session_id == payload["session_id"],  # type: ignore
                    DfEngineChatAssistants.id < payload["chat_id"],  # type: ignore
                    DfEngineChatAssistants.will_generate_prompt.is_(True),  # type: ignore
                )
                .values(will_generate_prompt=False)
            )
        if not is_success:
            # Mark the user's own message as failed too, so the FE offers resend
            await db.execute(
                update(DfEngineChatAssistants)
                .where(DfEngineChatAssistants.id == payload["chat_id"])
                .values(status_code=status_code)
            )

        # Link the message's files to the reply, plus the files the reply itself names with <refer to uid>
        linked = {(r["id"], r["sourceable_type"]) for r in refs}
        refs = [
            *refs,
            *[
                f
                for f in await find_referenced_files(db, payload["session_id"], content)
                if (f["id"], f["sourceable_type"]) not in linked
            ],
        ]
        if refs:
            attachments = [
                DfEngineAttachments(sourceable_id=r["id"], sourceable_type=r["sourceable_type"]) for r in refs
            ]
            db.add_all(attachments)
            await db.flush()
            db.add_all([DfEngineChatReferences(chat_id=chat_assistant.id, attachment_id=a.id) for a in attachments])

        await db.execute(
            update(DfEngineChatSessions)
            .where(DfEngineChatSessions.id == payload["session_id"])  # type: ignore
            .values(total_cost=DfEngineChatSessions.total_cost + chat_assistant.cost)
        )
        await db.commit()

    # Tell the FE over Pusher only after the commit. The user's message needs its new status on a failure, and
    # after a "yes, generate it" the earlier question has lost its button, so the FE reloads the messages
    if not is_success or payload.get("generate_prompt"):
        send_chat_insertion("success", payload["session_uid"], payload.get("chat_uid"))
    send_chat_assistant("success" if is_success else "failed", payload["session_uid"], chat_assistant.uid)
    return chat_assistant.id if is_success else None
