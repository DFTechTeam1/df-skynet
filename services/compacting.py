import json
from datetime import datetime, timedelta
from typing import Any, Optional, Union
from error import DataValidationError
from static.variables.chat_assistant import (
    COMPACT_MAX_FAILS,
    COMPACT_RETRY_HOURS_PER_FAIL,
    PARAMS_INSTRUCTION,
)


def build_params_prompt(params: dict[str, Any]) -> str:
    """The system message that carries the chat's params."""
    return PARAMS_INSTRUCTION.format(params=json.dumps(params, ensure_ascii=False, indent=2)).strip()


def row_tokens(row: dict[str, Any]) -> float:
    return row["actual_completion_token"] or 0


def is_over_budget(summary_tokens: float, rows_tokens: float, budget: int) -> bool:
    return summary_tokens + rows_tokens >= budget


def needs_compact(summary_tokens: float, rows: list[dict[str, Any]], budget: int) -> bool:
    """The latest summary plus the rows after it reached the budget."""
    return is_over_budget(summary_tokens, sum(row_tokens(r) for r in rows), budget)


def as_datetime(value: Union[datetime, str, None]) -> Optional[datetime]:
    """Rows read through the repositories carry their datetimes as text."""
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def is_locked(fail_count: int, next_attempt: Union[datetime, str, None], now: datetime) -> bool:
    """A chat is locked while its last failed compaction used up the retries (`COMPACT_MAX_FAILS` in a row) and the
    wait that followed is still running. Once that window has passed the chat takes messages again and the next one
    retries the compaction; a NULL next attempt means no wait (old data), so it is never locked."""
    next_attempt = as_datetime(next_attempt)
    return bool(fail_count >= COMPACT_MAX_FAILS and next_attempt and next_attempt > now)


def next_attempt_at(started_at: datetime, fail_count: int) -> datetime:
    """When a failed run may be tried again: its start plus one hour per failure in a row, 3 at most."""
    return started_at + timedelta(hours=COMPACT_RETRY_HOURS_PER_FAIL * min(fail_count, COMPACT_MAX_FAILS))


def split_into_chunks(
    rows: list[dict[str, Any]], summary_tokens: float, summary_cap: int, budget: int
) -> list[list[dict[str, Any]]]:
    """Group the rows waiting to be compacted, in order. One chunk is one compact call.

    A chunk closes as soon as its carried summary + rows reach `budget` (the row that crosses it stays in). The first
    chunk carries the summary that already exists, every later one the summary just written (at most `summary_cap`).
    After a chunk closes, when the rows still waiting add up to less than `budget` on their own, they all go into
    the last chunk. Normally the latest row is the one that crosses the budget, which gives a single chunk; several
    chunks only happen when the chat lagged behind (an earlier compaction failed).
    """
    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    total = summary_tokens
    remaining = sum(row_tokens(r) for r in rows)
    for index, row in enumerate(rows):
        current.append(row)
        total += row_tokens(row)
        remaining -= row_tokens(row)
        if total < budget:
            continue
        chunks.append(current)
        current = []
        total = summary_cap
        if remaining < budget:
            current = rows[index + 1 :]
            break
    if current:
        chunks.append(current)
    return chunks


def check_transfer_allowed(total_success: int, max_messages: int, is_dead: bool, is_compacting: bool) -> None:
    """Transfer knowledge is for a chat that cannot go on: it holds the maximum number of successful messages (user and
    assistant rows) or it is dead, and it is not being compacted right now. A chat that is only locked by failed
    compactions waits for its retry. No summary is needed: the transfer compacts the chat itself."""
    if total_success < max_messages and not is_dead:
        raise DataValidationError(
            message="chat_assistant_transfer_not_ready", context={"current": total_success, "max": max_messages}
        )
    if is_compacting:
        raise DataValidationError(message="chat_assistant_compacting_in_progress")
