import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, AsyncGenerator, Optional
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from log import logging
from schemas.format.openrouter import Message, TransferKnowledgeResponse
from services.chat_assistants import call_chat_completions, default_max_completion_tokens, max_token_model
from services.chat_transcript import build_transcript
from services.compacting import needs_compact, split_into_chunks
from services.mysql import get_usd_rate
from services.mysql.model import (
    DfEngineApiKeys,
    DfEngineBubbleCompacts,
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineModelOptions,
)
from services.pusher import send_compacting_session
from services.repository.bubble_compacts import BubbleCompactRepository
from services.repository.chat_assistants import ChatAssistantRepository
from services.repository.model_options import ModelOptionRepository
from services.token_estimate import estimate_completion_token
from static.variables.chat_assistant import (
    COMPACT_INSTRUCTION,
    COMPACT_PROGRESS_END,
    COMPACT_PROGRESS_START,
    PREVIOUS_SUMMARY_PREFIX,
)


@dataclass
class CompactPlan:
    summary: Optional[str]  # the latest summary, None while the chat has none
    chunks: list[list[dict[str, Any]]]  # rows to compact, in order; more than one chunk = the chat lagged behind
    model: dict[str, Any]  # the smallest-context model that writes the summaries
    max_completion_tokens: int


async def get_latest_compact(db: AsyncSession, session_id: int) -> Optional[dict[str, Any]]:
    return await BubbleCompactRepository(db).get_latest_bubble_compact(
        session_id,
        columns=(
            DfEngineBubbleCompacts.content,
            DfEngineBubbleCompacts.latest_row_id,
            DfEngineBubbleCompacts.estimated_completion_token,
            DfEngineBubbleCompacts.actual_completion_token,
        ),
    )


async def plan_compact(db: AsyncSession, session_id: int, up_to_row_id: int) -> Optional[CompactPlan]:
    """Rows after the latest summary, up to and including `up_to_row_id`. None when it is not time to compact yet."""
    latest = await get_latest_compact(db, session_id)
    rows = await ChatAssistantRepository(db).get_chat_assistant(
        columns=(
            DfEngineChatAssistants.id,
            DfEngineChatAssistants.role,
            DfEngineChatAssistants.content,
            DfEngineChatAssistants.status_code,
            DfEngineChatAssistants.actual_completion_token,
        ),
        filters=(
            DfEngineChatAssistants.session_id == session_id,
            DfEngineChatAssistants.id > (latest["latest_row_id"] if latest else 0),
            DfEngineChatAssistants.id <= up_to_row_id,
            DfEngineChatAssistants.role.in_(["user", "assistant"]),  # type: ignore
            func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,
        ),
        order_by=(DfEngineChatAssistants.id.asc(),),
        fetch_one=False,
        raise_if_null=False,
    )
    if not rows:
        return None

    model = await ModelOptionRepository(db).get_smallest_context_model(
        columns=(DfEngineModelOptions.id, DfEngineModelOptions.model_id, DfEngineModelOptions.top_provider)
    )
    context_length = int(model["top_provider"]["context_length"])
    model_max_completion = int(model["top_provider"].get("max_completion_tokens") or 0)
    budget = max_token_model(context_length, model_max_completion)
    cap = default_max_completion_tokens(context_length, model_max_completion)
    summary_tokens = (latest["actual_completion_token"] or latest["estimated_completion_token"]) if latest else 0
    if not needs_compact(summary_tokens, rows, budget):
        return None

    chunks = split_into_chunks(rows, summary_tokens, cap, budget)
    return CompactPlan(
        summary=latest["content"] if latest else None, chunks=chunks, model=model, max_completion_tokens=cap
    )


async def claim_compacting(db: AsyncSession, session_id: int) -> bool:
    """Takes the chat for compaction. SELECT ... FOR UPDATE makes the check and the set one atomic step: of two runs
    for the same chat only one gets True, the other sees the flag already set and must skip. The row lock lasts only
    for this step; the flag is what keeps the chat taken during the long model call."""
    is_compacting = (
        await db.execute(
            select(DfEngineChatSessions.is_compacting)  # type: ignore
            .where(DfEngineChatSessions.id == session_id)  # type: ignore
            .with_for_update()
        )
    ).scalar_one()
    if is_compacting:
        await db.rollback()  # lets go of the row lock
        return False
    await set_compacting(db, session_id, True)
    return True


async def set_compacting(db: AsyncSession, session_id: int, value: bool) -> None:
    await db.execute(
        update(DfEngineChatSessions).where(DfEngineChatSessions.id == session_id).values(is_compacting=value)  # type: ignore
    )
    await db.commit()


@asynccontextmanager
async def compacting_progress(db: AsyncSession, payload: dict[str, Any]) -> AsyncGenerator[None, None]:
    """Drives the FE loading bar around one compaction run: START on entry, END on exit.
    A failure is logged and swallowed (status failed): chat answering goes on, and the next run compacts again.
    The chat itself is already claimed by the caller (claim_compacting)."""
    session_uid = payload["session_uid"]
    send_compacting_session("on_progress", session_uid, COMPACT_PROGRESS_START)
    status = "failed"
    try:
        yield
        status = "success"
    except Exception:
        logging.exception("compacting failed session_id=%s", payload["session_id"])
        await db.rollback()  # chunks already committed stay
    finally:
        send_compacting_session(status, session_uid, COMPACT_PROGRESS_END)  # type: ignore


async def prompt_price(db: AsyncSession, model: Optional[dict[str, Any]]) -> Decimal:
    """USD per input token of the chat model, 0 when it has no usable price (the estimate is then 0, nothing fails)."""
    pricing = (
        await ModelOptionRepository(db).get_model(
            columns=(DfEngineModelOptions.pricing,),
            filters=(DfEngineModelOptions.id == (model or {}).get("id"),),
            raise_if_null=False,
        )
        or {}
    )
    try:
        return Decimal(str(pricing["prompt"]))
    except (KeyError, TypeError, ArithmeticError):
        logging.warning("compacting: no usable prompt price for chat model=%s", (model or {}).get("id"))
        return Decimal("0")


async def compact_rows(
    db: AsyncSession,
    payload: dict[str, Any],
    plan: CompactPlan,
    summary: Optional[str],
    rows: list[dict[str, Any]],
    compact_type: str,
) -> str:
    """One call: `summary` (the one so far) + `rows` -> a new summary, stored and committed. Returns the new summary."""
    started = time.perf_counter()
    price = await prompt_price(db, payload.get("model"))
    messages = [Message.build("system", COMPACT_INSTRUCTION.format(prompt_price=f"{price:f}").strip()).to_payload()]
    if summary:
        messages.append(Message.build("system", PREVIOUS_SUMMARY_PREFIX + summary).to_payload())
    messages.append(Message.build("user", "\n\n".join(build_transcript(rows))).to_payload())

    response = await call_chat_completions(
        api_key=payload["api_key"]["key"],
        messages=messages,
        model=plan.model["model_id"],
        user_id=payload["user_id"],
        response_format=TransferKnowledgeResponse,
        max_completion_tokens=plan.max_completion_tokens,
    )
    body = response.json()
    if "error" in body:
        raise RuntimeError(f"compact call failed: {body['error']}")
    reply = TransferKnowledgeResponse.model_validate(body["choices"][0]["message"]["content"])
    new_summary = reply.summary
    usage = body.get("usage") or {}

    compact = DfEngineBubbleCompacts(
        session_id=payload["session_id"],
        role="system",
        content=new_summary,
        type=compact_type,
        triggered_by=payload["chat_id"],
        latest_row_id=rows[-1]["id"],
        apikeyable_id=payload["api_key"]["id"],
        apikeyable_type=DfEngineApiKeys.__name__,
        model_id=plan.model["id"],
        prompt_tokens=usage.get("prompt_tokens", 0),
        estimated_completion_token=estimate_completion_token(new_summary),
        actual_completion_token=usage.get("completion_tokens", 0),
        cost=Decimal(str(usage.get("cost", 0))),
        estimated_full_history_cost=Decimal(str(reply.estimated_full_history_cost)),
        exchange_rate=await db.run_sync(get_usd_rate),
        duration_ms=Decimal(str(round((time.perf_counter() - started) * 1000, 6))),
    )
    db.add(compact)
    await db.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == payload["session_id"])  # type: ignore
        .values(total_cost=DfEngineChatSessions.total_cost + compact.cost, latest_counted_row=compact.latest_row_id)
    )
    await db.commit()
    return new_summary


async def run_compact(db: AsyncSession, payload: dict[str, Any], plan: CompactPlan, compact_type: str) -> None:
    """The normal case: one call for everything after the latest summary."""
    async with compacting_progress(db, payload):
        await compact_rows(db, payload, plan, plan.summary, plan.chunks[0], compact_type)
