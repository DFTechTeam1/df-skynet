import json
from datetime import datetime, timedelta
from typing import Any, Optional, Union
from error import DataValidationError
from static.variables.chat_assistant import (
    COMPACT_BACKOFF_BASE_SECONDS,
    COMPACT_BACKOFF_MAX_SECONDS,
    COMPACT_LEASE_SECONDS,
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


def lease_held(is_compacting: bool, started_at: Union[datetime, str, None], now: datetime) -> bool:
    """A compaction holds the chat only while its lease is fresh: a worker that died leaves `is_compacting` behind
    (a flag with no start time, set before leases existed, counts as stale too)."""
    started_at = as_datetime(started_at)
    return bool(is_compacting and started_at and now - started_at < timedelta(seconds=COMPACT_LEASE_SECONDS))


def next_attempt_delay(fail_count: int) -> int:
    """Seconds to leave the chat alone after `fail_count` failed compactions in a row: 60, 120, 240 ... up to the cap."""
    return min(COMPACT_BACKOFF_BASE_SECONDS * 2**fail_count, COMPACT_BACKOFF_MAX_SECONDS)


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


def check_transfer_allowed(total_success: int, max_messages: int, is_compacting: bool, has_summary: bool) -> None:
    """Transfer knowledge needs a full chat (successful user + assistant rows) and a finished summary."""
    if total_success < max_messages:
        raise DataValidationError(
            message="chat_assistant_transfer_not_ready", context={"current": total_success, "max": max_messages}
        )
    if is_compacting:
        raise DataValidationError(message="chat_assistant_compacting_in_progress")
    if not has_summary:
        raise DataValidationError(message="chat_assistant_transfer_no_summary")
