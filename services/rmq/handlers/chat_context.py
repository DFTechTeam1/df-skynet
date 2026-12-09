import json
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from schemas.format.chat_assistants import build_history
from schemas.format.openrouter import Message
from services.compacting import build_params_prompt
from services.mysql.model import (
    DfEngineAttachments,
    DfEngineChatAssistants,
    DfEngineChatReferences,
    DfEngineChatSessions,
)
from services.repository.chat_sessions import ChatSessionRepository
from services.rmq.handlers.compact_bubble import get_latest_compact
from static.variables.chat_assistant import PARAMS_INSTRUCTION, PREVIOUS_SUMMARY_PREFIX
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


def is_params_row(row: dict[str, Any]) -> bool:
    """Old chats saved their params as a system row on every turn. The params now live on the session."""
    return row["role"] == "system" and row["content"].startswith(PARAMS_INSTRUCTION.strip().split("\n")[0])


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
            (DfEngineChatAssistants.role == "system")
            | (DfEngineChatAssistants.id > (latest["latest_row_id"] if latest else 0)),
        ),
        order_by=(DfEngineChatAssistants.id.asc(),),
        fetch_one=False,
        raise_if_null=False,
    )
    history = build_history([row for row in rows if not is_params_row(row)])
    system = unique_messages([m for m in history if m["role"] == "system"])
    turns = [m for m in history if m["role"] != "system"]
    summary = [Message.build("system", PREVIOUS_SUMMARY_PREFIX + latest["content"]).to_payload()] if latest else []
    params_message = [Message.build("system", build_params_prompt(params)).to_payload()] if params else []
    return [*system, *params_message, *summary, *turns, *payload["chat_assistants"]]
