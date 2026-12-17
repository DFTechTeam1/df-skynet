import json
from typing import Any
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from schemas.format.chat_assistants import build_history
from log import logging
from schemas.format.openrouter import Message
from schemas.payload.feature_management import FeatureTypes
from services.compacting import build_params_prompt
from services.mysql.model import (
    DfEngineAttachments,
    DfEngineChatAssistants,
    DfEngineChatReferences,
    DfEngineChatSessions,
)
from services.repository.chat_sessions import ChatSessionRepository
from services.repository.features import FeatureRepository
from services.rmq.handlers.compact_bubble import get_latest_compact
from static.variables.chat_assistant import CHAT_ASSISTANT_INSTRUCTION, PREVIOUS_SUMMARY_PREFIX
from services.repository.chat_assistants import ChatAssistantRepository


def unique_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each distinct message once, in the order it first appears. A params message saved again with the same values
    would otherwise be sent every turn."""
    seen = set()
    unique = []
    for message in messages:
        key = json.dumps(message, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append(message)
    return unique


async def in_prompt_mode(db: AsyncSession, payload: dict[str, Any]) -> bool:
    """The prompt-writing guidelines apply to this message: the user just said yes (`generate_prompt`), or the chat
    already asked to write a prompt or wrote one. Rows folded into the summary are not loaded, so the earlier replies
    are asked of the database (one row at most). A resend carries no `generate_prompt`, but the question its "yes"
    answered is still a successful reply with `will_generate_prompt`."""
    if payload.get("generate_prompt"):
        return True
    found = await db.execute(
        select(DfEngineChatAssistants.id)  # type: ignore
        .where(
            DfEngineChatAssistants.session_id == payload["session_id"],
            DfEngineChatAssistants.id < payload["chat_id"],
            DfEngineChatAssistants.role == "assistant",
            func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,
            or_(
                DfEngineChatAssistants.has_generation_prompt.is_(True),  # type: ignore
                DfEngineChatAssistants.will_generate_prompt.is_(True),  # type: ignore
            ),
        )
        .limit(1)
    )
    return found.first() is not None


async def live_system_messages(db: AsyncSession, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The system prompts as they are now: the instruction, the active `chat_assistant` templates and, in prompt mode,
    the active `enhance_prompt` templates. Read on every message, so an edited template reaches every chat on its
    next message. The copies saved in the chat (system rows) are only a record of what the chat started with."""
    features = FeatureRepository(db)
    texts = [CHAT_ASSISTANT_INSTRUCTION.strip(), *await features.get_active_prompts(FeatureTypes.chat_assistant)]
    if len(texts) == 1:
        logging.warning("no active chat_assistant template, answering with the instruction only")
    if await in_prompt_mode(db, payload):
        texts += await features.get_active_prompts(FeatureTypes.enhance_prompt)
    # A template wired to both features would reach the model twice
    return unique_messages([Message.build("system", text).to_payload() for text in texts])


async def transferred_summaries(db: AsyncSession, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """What a chat inherited from the chat it was transferred from: the system rows that start with the summary prefix
    (transfer knowledge writes exactly one). The other system rows of a chat are only a record and are not sent."""
    found = await db.execute(
        select(DfEngineChatAssistants.content)  # type: ignore
        .where(
            DfEngineChatAssistants.session_id == payload["session_id"],
            DfEngineChatAssistants.role == "system",
            DfEngineChatAssistants.content.startswith(PREVIOUS_SUMMARY_PREFIX, autoescape=True),  # type: ignore
        )
        .order_by(DfEngineChatAssistants.id)  # type: ignore
    )
    return [Message.build("system", content).to_payload() for content in found.scalars()]


async def build_chat_messages(db: AsyncSession, payload: dict[str, Any]) -> list[dict[str, Any]]:
    latest = await get_latest_compact(db, payload["session_id"])
    params = await ChatSessionRepository(db).get_chat_session(
        columns=(DfEngineChatSessions.params,), filters=(DfEngineChatSessions.id == payload["session_id"],)
    )
    rows = await ChatAssistantRepository(db).get_chat_assistant(
        columns=(DfEngineChatAssistants,),
        options=(
            load_only(
                DfEngineChatAssistants.id,  # type: ignore
                DfEngineChatAssistants.role,  # type: ignore
                DfEngineChatAssistants.content,  # type: ignore
                DfEngineChatAssistants.status_code,  # type: ignore
            ),
            selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
            .selectinload(DfEngineChatReferences.attachment)  # type: ignore
            .options(
                selectinload(DfEngineAttachments.upload_file),  # type: ignore
                selectinload(DfEngineAttachments.generation_result),  # type: ignore
            ),
        ),
        filters=(
            DfEngineChatAssistants.session_id == payload["session_id"],
            DfEngineChatAssistants.id < payload["chat_id"],
            DfEngineChatAssistants.role != "system",
            DfEngineChatAssistants.id > (latest["latest_row_id"] if latest else 0),
        ),
        order_by=(DfEngineChatAssistants.id.asc(),),
        fetch_one=False,
        raise_if_null=False,
    )
    system = await live_system_messages(db, payload)
    turns = build_history(rows)
    summary = [Message.build("system", PREVIOUS_SUMMARY_PREFIX + latest["content"]).to_payload()] if latest else []
    params_message = [Message.build("system", build_params_prompt(params)).to_payload()] if params else []
    return [
        *system,
        *params_message,
        *await transferred_summaries(db, payload),
        *summary,
        *turns,
        *payload["chat_assistants"],
    ]
