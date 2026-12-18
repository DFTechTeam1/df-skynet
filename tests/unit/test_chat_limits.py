import pytest
from services.chat_limits import count_successful, has_reached_turn_limit, is_dead_by_compaction, max_turns

pytestmark = pytest.mark.unit


def row(role: str, status_code=200) -> dict:
    return {"role": role, "status_code": status_code}


@pytest.mark.parametrize("max_chat_messages, expected", [(1, 1), (2, 1), (5, 3), (10, 5)])
def test_max_turns_rounds_up_to_whole_turns(max_chat_messages, expected):
    assert max_turns(max_chat_messages) == expected


def test_count_successful_ignores_failed_rows_other_roles_and_counts_missing_status_as_success():
    rows = [row("user"), row("user", None), row("user", 500), row("assistant"), row("assistant", 422), row("system")]
    assert count_successful(rows, "user") == 2
    assert count_successful(rows, "assistant") == 1


def test_has_reached_turn_limit_needs_the_last_reply_to_exist_and_succeed():
    rows = [row("user"), row("assistant")] * 4 + [row("user"), row("assistant", 500)]
    assert not has_reached_turn_limit(rows, 10)  # 4 good turns of 5, the 5th reply failed
    assert has_reached_turn_limit(rows[:-1] + [row("assistant")], 10)
    assert has_reached_turn_limit([row("assistant")] * 3, 5)  # odd max: 3 turns


@pytest.mark.parametrize("fail_count, expected", [(0, False), (2, False), (3, True)])
def test_is_dead_by_compaction(fail_count, expected):
    assert is_dead_by_compaction(fail_count) is expected
