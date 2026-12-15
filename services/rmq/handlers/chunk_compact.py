import asyncio
from typing import Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from services.pusher import send_compacting_session
from services.rmq.handlers.compact_bubble import (
    CompactPlan,
    compact_rows,
    compacting_heartbeat,
    compacting_progress,
    run_compact,
)
from static.variables.chat_assistant import COMPACT_PROGRESS_END


async def run_chunks(db: AsyncSession, payload: dict[str, Any], plan: CompactPlan, compact_type: str) -> bool:
    total = len(plan.chunks)
    summary = plan.summary
    async with compacting_progress(db, payload) as outcome:
        for done, rows in enumerate(plan.chunks, start=1):
            summary = await compact_rows(db, payload, plan, summary, rows, compact_type)
            if done < total:
                send_compacting_session("on_progress", payload["session_uid"], COMPACT_PROGRESS_END * done // total)
    return outcome.ok


async def run_plan(
    db: AsyncSession, payload: dict[str, Any], plan: CompactPlan, compact_type: str, limit: Optional[float] = None
) -> bool:
    """Runs a plan while proving the worker is alive: one call when there is one chunk, the chunk loop when there are
    several. `limit` (seconds) cancels the run when it takes longer, which the caller counts as a failed run."""
    run = run_chunks if len(plan.chunks) > 1 else run_compact
    async with compacting_heartbeat(payload["session_id"]):
        return await asyncio.wait_for(run(db, payload, plan, compact_type), limit)
