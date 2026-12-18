from typing import Any
from static.variables.chat_assistant import COMPACT_MAX_FAILS

"""The chat's size limit, counted in turns: one turn is a user message plus the assistant's reply. Only rows that
succeeded (status 200, or none yet) count: a failed message and its failed reply leave the count together, so the
user can resend it."""


def count_successful(rows: list[dict[str, Any]], role: str) -> int:
    return sum(1 for row in rows if row["role"] == role and (row["status_code"] or 200) == 200)


def max_turns(max_chat_messages: int) -> int:
    """`max_chat_messages` counts bubbles (two per turn); an odd number rounds up so every user message gets its reply."""
    return (max_chat_messages + 1) // 2


def has_reached_turn_limit(rows: list[dict[str, Any]], max_chat_messages: int) -> bool:
    """True once the last allowed reply exists: the chat holds `max_turns` successful assistant replies."""
    return count_successful(rows, "assistant") >= max_turns(max_chat_messages)


def is_dead_by_compaction(compact_fail_count: int) -> bool:
    """A dead chat is dead for one of two reasons: its compaction retries are used up, or it is full. Only the first
    leaves the failure count at `COMPACT_MAX_FAILS`."""
    return compact_fail_count >= COMPACT_MAX_FAILS
