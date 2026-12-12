from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from services.pusher import send_compacting_session
from services.rmq.handlers.compact_bubble import CompactPlan, compact_rows, compacting_progress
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
