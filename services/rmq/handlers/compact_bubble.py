import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, AsyncGenerator, Optional
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from log import logging
from schemas.format.openrouter import Message, TransferKnowledgeResponse
from services.chat_assistants import call_chat_completions, default_max_completion_tokens, max_token_model
from services.chat_limits import has_reached_turn_limit
from services.chat_project_access import load_admin_settings
from services.chat_transcript import build_transcript
from services.compacting import needs_compact, next_attempt_at, split_into_chunks
from services.mysql import get_usd_rate
from services.mysql.model import (
    DfEngineApiKeys,
    DfEngineBubbleCompacts,
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineModelOptions,
)
from services.pusher import send_compacting_session
from services.redis import client as redis_client
from services.repository.admin_settings import AdminSettingRepository
from services.repository.bubble_compacts import BubbleCompactRepository
from services.repository.chat_assistants import ChatAssistantRepository
from services.repository.model_options import ModelOptionRepository
from services.token_estimate import estimate_completion_token
from utils import local_time
from static.variables.chat_assistant import (
    COMPACT_INSTRUCTION,
    COMPACT_HEARTBEAT_INTERVAL_SECONDS,
    COMPACT_HEARTBEAT_KEY,
    COMPACT_HEARTBEAT_TTL_SECONDS,
    COMPACT_MAX_FAILS,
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


async def plan_compact(
    db: AsyncSession, session_id: int, up_to_row_id: int, force: bool = False
) -> Optional[CompactPlan]:
    """Rows after the latest summary, up to and including `up_to_row_id`. None when it is not time to compact yet.
    `force` skips the token-budget check (transfer knowledge compacts whatever is there, however small)."""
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
    if not force and not needs_compact(summary_tokens, rows, budget):
        return None

    chunks = split_into_chunks(rows, summary_tokens, cap, budget)
    return CompactPlan(
        summary=latest["content"] if latest else None, chunks=chunks, model=model, max_completion_tokens=cap
    )


async def claim_compacting(db: AsyncSession, session_id: int) -> Optional[datetime]:
    """Takes the chat for compaction in one conditional UPDATE: of two runs for the same chat only one changes the
    row, the other must skip. No row lock is held during the long model call. Returns the start time written (the run
    keeps it in memory, see `release_compacting`), or None when the chat was not free.

    A chat is free when no run holds it, it is not dead, and it is not waiting out a failed compaction
    (`compact_next_attempt_at` is empty or past, which is also what lets a retry happen once the wait is over). A dead
    chat is never claimed, so `is_dead` and `is_compacting` are never both true: the transfer of a dead chat is guarded
    by `transfer_lock` instead."""
    now = local_time()
    conditions = [
        DfEngineChatSessions.id == session_id,  # type: ignore
        DfEngineChatSessions.is_compacting.is_(False),  # type: ignore
        DfEngineChatSessions.is_dead.is_(False),  # type: ignore
        or_(
            DfEngineChatSessions.compact_next_attempt_at.is_(None),  # type: ignore
            DfEngineChatSessions.compact_next_attempt_at <= now,  # type: ignore
        ),
    ]
    result = await db.execute(
        update(DfEngineChatSessions).where(*conditions).values(is_compacting=True, compacting_started_at=now)
    )
    await db.commit()
    return now if result.rowcount == 1 else None  # type: ignore


async def mark_session_dead(db: AsyncSession, session_id: int) -> bool:
    """Marks the chat dead (it holds its last reply: only transfer knowledge is left). Does nothing while a compaction
    holds the chat, so the two flags are never both true; the compaction run marks it once it lets go. Returns whether
    the chat was marked."""
    result = await db.execute(
        update(DfEngineChatSessions)
        .where(
            DfEngineChatSessions.id == session_id,  # type: ignore
            DfEngineChatSessions.is_compacting.is_(False),  # type: ignore
        )
        .values(is_dead=True)
    )
    await db.commit()
    return result.rowcount == 1  # type: ignore


async def mark_dead_if_full(db: AsyncSession, session_id: int) -> bool:
    """True when the chat holds its last allowed reply (see `has_reached_turn_limit`); it is then marked dead, as soon as
    no compaction holds it (`mark_session_dead`). False when it still has room, or no limit is configured."""
    settings = await load_admin_settings(AdminSettingRepository(db), ["chat_assistant_settings"], raise_if_null=False)
    max_chat_messages = (settings.get("chat_assistant_settings") or {}).get("max_chat_messages")
    if max_chat_messages is None:
        return False
    rows = await ChatAssistantRepository(db).get_chat_assistant(
        columns=(DfEngineChatAssistants.role, DfEngineChatAssistants.status_code),
        filters=(
            DfEngineChatAssistants.session_id == session_id,
            DfEngineChatAssistants.role == "assistant",
        ),
        fetch_one=False,
        raise_if_null=False,
    )
    if not has_reached_turn_limit(rows, max_chat_messages):
        return False
    await mark_session_dead(db, session_id)
    return True


async def release_compacting(
    db: AsyncSession, session_id: int, ok: Optional[bool] = None, started_at: Optional[datetime] = None
) -> bool:
    """Gives the chat back; returns True when this failure used up the last retry (the count went from 2 to 3).

    `ok` False: the run failed (a provider error, a failed chunk, or a model call that hit the caller's timeout). The
    count goes up by one (3 at most) and the next attempt is `started_at` plus that many hours; `compacting_started_at`
    is kept, so a chat with failures always has both columns filled. A failure of a chat that already had 3 failures in
    a row was its last retry: the chat is marked `is_dead` (for good, nothing clears it) and the count stays 3. Anything else (a success, or nothing to compact): the flag is released and
    the start time is cleared only when there are no failures. A successful chunk has already reset the count, in the
    same commit as its summary (`compact_rows`). `started_at` is the value `claim_compacting` returned."""
    if ok is not False:
        await db.execute(
            update(DfEngineChatSessions)
            .where(DfEngineChatSessions.id == session_id)  # type: ignore
            .values(
                is_compacting=False,
                compacting_started_at=case(
                    (DfEngineChatSessions.compact_fail_count == 0, None),  # type: ignore
                    else_=DfEngineChatSessions.compacting_started_at,
                ),
            )
        )
        await db.commit()
        return False

    # Only the run that holds the chat writes the counter, so reading it first is safe
    old_count = (
        await db.execute(select(DfEngineChatSessions.compact_fail_count).where(DfEngineChatSessions.id == session_id))  # type: ignore
    ).scalar_one()
    fail_count = min(old_count + 1, COMPACT_MAX_FAILS)
    started_at = started_at or local_time()
    retry_at = next_attempt_at(started_at, fail_count)
    is_dead = old_count >= COMPACT_MAX_FAILS
    await db.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session_id)  # type: ignore
        .values(
            is_compacting=False,
            compacting_started_at=started_at,
            compact_fail_count=fail_count,
            compact_next_attempt_at=retry_at,
            **({"is_dead": True} if is_dead else {}),
        )
    )
    await db.commit()
    logging.warning(
        "compacting failed session_id=%s failures_in_a_row=%s next_try_at=%s is_dead=%s",
        session_id,
        fail_count,
        retry_at,
        is_dead,
    )
    return old_count == COMPACT_MAX_FAILS - 1


@asynccontextmanager
async def compacting_heartbeat(session_id: int) -> AsyncGenerator[None, None]:
    """Proves a compaction is alive: while it runs, a Redis key lives for `COMPACT_HEARTBEAT_TTL_SECONDS` and is
    refreshed every `COMPACT_HEARTBEAT_INTERVAL_SECONDS`. The compact reaper frees `is_compacting` for a chat whose key
    is gone. A Redis error is only logged: the run itself must not depend on it."""
    key = COMPACT_HEARTBEAT_KEY.format(session_id=session_id)

    async def beat() -> None:
        while True:
            try:
                await redis_client().set(key, "1", ex=COMPACT_HEARTBEAT_TTL_SECONDS)
            except Exception:
                logging.exception("compacting heartbeat failed session_id=%s", session_id)
            await asyncio.sleep(COMPACT_HEARTBEAT_INTERVAL_SECONDS)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        try:
            await redis_client().delete(key)
        except Exception:
            logging.exception("compacting heartbeat cleanup failed session_id=%s", session_id)


@dataclass
class Outcome:
    ok: bool = False


@asynccontextmanager
async def compacting_progress(db: AsyncSession, payload: dict[str, Any]) -> AsyncGenerator[Outcome, None]:
    """Drives the FE loading bar around one compaction run: START on entry, END on exit.
    A failure is logged and swallowed (status failed, `outcome.ok` stays False): chat answering goes on, and the
    caller backs the chat off. The chat itself is already claimed by the caller (claim_compacting)."""
    outcome = Outcome()
    session_uid = payload["session_uid"]
    send_compacting_session("on_progress", session_uid, COMPACT_PROGRESS_START)
    status = "failed"
    try:
        yield outcome
        outcome.ok = True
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
        .values(
            total_cost=DfEngineChatSessions.total_cost + compact.cost,
            latest_counted_row=compact.latest_row_id,
            compact_fail_count=0,  # a summary was written: the failure streak ends, in the same commit
            compact_next_attempt_at=None,
        )
    )
    await db.commit()
    return new_summary


async def run_compact(db: AsyncSession, payload: dict[str, Any], plan: CompactPlan, compact_type: str) -> bool:
    """The normal case: one call for everything after the latest summary. True when the summary was written."""
    async with compacting_progress(db, payload) as outcome:
        await compact_rows(db, payload, plan, plan.summary, plan.chunks[0], compact_type)
    return outcome.ok
