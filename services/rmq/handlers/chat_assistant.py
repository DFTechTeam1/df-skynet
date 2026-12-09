import time
from decimal import Decimal
from typing import Any, Optional
from sqlalchemy import update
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
    DfEngineModelOptions,
)
from sqlalchemy.ext.asyncio import AsyncSession
from services.repository.model_options import ModelOptionRepository
from services.rmq.handlers.chat_context import build_chat_messages
from services.pusher import send_chat_assistant, send_chat_insertion


async def max_completion_tokens_of(db: AsyncSession, model_id: int) -> Optional[int]:
    """Output cap of the chat model: what is left of its context after the safety margin (None when it reports none)."""
    # One column: the repository returns that value (the top_provider dict) itself, not a row
    top_provider = (
        await ModelOptionRepository(db).get_model(
            columns=(DfEngineModelOptions.top_provider,),
            filters=(DfEngineModelOptions.id == model_id,),
            raise_if_null=False,
        )
        or {}
    )
    context_length = int(top_provider.get("context_length") or 0)
    if not context_length:
        return None
    return default_max_completion_tokens(context_length, int(top_provider.get("max_completion_tokens") or 0)) or None


async def run_chat_assistant(payload: dict[str, Any]) -> Optional[int]:
    """Answers the user's message and returns the id of the saved assistant row (None when the answer failed)."""
    async with make_session(DB_ASYNC_URL)() as db:
        messages = await build_chat_messages(db, payload)
        max_completion_tokens = await max_completion_tokens_of(db, payload["model"]["id"])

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
            reply = body["choices"][0]["message"]["content"]  # already parsed to a dict by call_chat_completions
            content = reply["content"]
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
        )
        db.add(chat_assistant)
        await db.flush()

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

        # Link the message's files to the reply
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

    # Tell the FE over Pusher only after the commit. On failure the user's message needs its new status too
    if not is_success:
        send_chat_insertion("success", payload["session_uid"], payload.get("chat_uid"))
    send_chat_assistant("success" if is_success else "failed", payload["session_uid"], chat_assistant.uid)
    return chat_assistant.id if is_success else None
