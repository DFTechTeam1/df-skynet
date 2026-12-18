from datetime import datetime, timedelta
from utils import local_time
from services.compacting import needs_compact, split_into_chunks

TOKENS = [10, 122, 132, 278, 200, 280, 192, 230, 300, 30, 20, 20]  # ids 1..12 of the sample chat
ROWS = [{"id": i + 1, "actual_completion_token": t} for i, t in enumerate(TOKENS)]


def ids(chunks):
    return [[r["id"] for r in c] for c in chunks]


def test_needs_compact_counts_summary_and_rows():
    assert not needs_compact(0, ROWS[:4], 700)  # 542
    assert needs_compact(0, ROWS[:5], 700)  # 742
    assert needs_compact(300, ROWS[:4], 700)  # 300 + 542


def test_lagged_chat_is_split_at_the_budget_and_the_rest_goes_in_the_last_chunk():
    # 742 closes chunk 1; 300 carried + 280 + 192 = 772 closes chunk 2; the 600 left is under 700, so it is the last chunk
    assert ids(split_into_chunks(ROWS, 0, 300, 700)) == [[1, 2, 3, 4, 5], [6, 7], [8, 9, 10, 11, 12]]


def test_the_ordinary_trigger_is_one_chunk_when_the_last_row_crosses_the_budget():
    assert ids(split_into_chunks(ROWS[:5], 0, 300, 700)) == [[1, 2, 3, 4, 5]]  # 742
    assert ids(split_into_chunks(ROWS[:4], 300, 300, 700)) == [[1, 2, 3, 4]]  # 300 summary + 542 = 842


def test_a_row_that_reaches_the_budget_exactly_closes_the_chunk():
    rows = [{"id": 1, "actual_completion_token": 400}, {"id": 2, "actual_completion_token": 300}]
    assert ids(split_into_chunks(rows, 0, 300, 700)) == [[1, 2]]


def test_a_row_bigger_than_the_budget_closes_its_own_chunk():
    rows = [
        {"id": 1, "actual_completion_token": 400},
        {"id": 2, "actual_completion_token": 400},
        {"id": 3, "actual_completion_token": 900},
    ]
    assert ids(split_into_chunks(rows, 0, 300, 700)) == [[1, 2], [3]]


def test_small_delta_is_one_chunk():
    assert ids(split_into_chunks(ROWS[:3], 0, 300, 700)) == [[1, 2, 3]]


import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from error import DataValidationError
from services.compacting import check_transfer_allowed


@pytest.mark.parametrize(
    "args, message",
    [
        ((False, False), "chat_assistant_transfer_not_ready"),
        ((False, True), "chat_assistant_transfer_not_ready"),
        ((True, True), "chat_assistant_compacting_in_progress"),
    ],
)
def test_transfer_guard_blocks(args, message):
    with pytest.raises(DataValidationError) as exc:
        check_transfer_allowed(*args)
    assert exc.value.message == message


def test_transfer_guard_allows_only_a_dead_idle_chat():
    check_transfer_allowed(True, False)


import asyncio
from services.rmq.handlers import compact_bubble


class _Db:
    def __init__(self, rowcount=1, fail_count=0):
        self.rolled_back = False
        self.rowcount = rowcount
        self.fail_count = fail_count
        self.statements = []
        self.committed = 0

    async def rollback(self):
        self.rolled_back = True

    async def commit(self):
        self.committed += 1

    async def execute(self, statement):
        self.statements.append(statement)
        db = self

        class Result:
            rowcount = db.rowcount

            def scalar_one(self):
                return db.fail_count

        return Result()


def _run_progress(monkeypatch, body):
    pushes = []
    monkeypatch.setattr(compact_bubble, "send_compacting_session", lambda *args: pushes.append(args))

    async def go():
        db = _Db()
        async with compact_bubble.compacting_progress(db, {"session_id": 1, "session_uid": "u"}):
            body()
        return db

    return asyncio.run(go()), pushes


def test_progress_opens_and_closes_the_bar_on_success(monkeypatch):
    _, pushes = _run_progress(monkeypatch, lambda: None)
    assert pushes == [("on_progress", "u", 0), ("success", "u", 100)]


def test_progress_reports_failed_and_rolls_back_when_the_body_raises(monkeypatch):
    def boom():
        raise RuntimeError("llm down")

    db, pushes = _run_progress(monkeypatch, boom)
    assert db.rolled_back
    assert pushes == [("on_progress", "u", 0), ("failed", "u", 100)]


def test_claim_is_one_conditional_update_and_returns_the_start_time_it_wrote():
    from sqlalchemy.dialects import mysql

    db = _Db(rowcount=1)
    started_at = asyncio.run(compact_bubble.claim_compacting(db, 1))
    assert started_at is not None
    sql = str(db.statements[0].compile(dialect=mysql.dialect()))
    assert sql.startswith("UPDATE") and "FOR UPDATE" not in sql  # no row lock during the model call
    assert "is_compacting" in sql and "compact_next_attempt_at" in sql  # the flag and the wait in the same step
    assert "compact_fail_count" not in sql.split("WHERE")[1]  # a chat is retried once its wait is over, count or not
    assert "is_dead" in sql.split("WHERE")[1]  # a dead chat is never compacted automatically
    assert db.committed == 1


def test_claim_loses_when_another_run_holds_the_chat_or_it_is_waiting_out_a_failure():
    assert asyncio.run(compact_bubble.claim_compacting(_Db(rowcount=0), 1)) is None


def test_a_dead_chat_is_never_claimed_so_the_two_flags_are_never_both_true():
    from sqlalchemy.dialects import mysql

    db = _Db(rowcount=0)
    assert asyncio.run(compact_bubble.claim_compacting(db, 1)) is None
    where = str(db.statements[0].compile(dialect=mysql.dialect())).split("WHERE")[1]
    assert "is_dead" in where and "is_compacting" in where


def test_marking_dead_waits_while_a_compaction_holds_the_chat():
    from sqlalchemy.dialects import mysql

    db = _Db(rowcount=1)
    assert asyncio.run(compact_bubble.mark_session_dead(db, 1)) is True
    sql = str(db.statements[0].compile(dialect=mysql.dialect()))
    assert sql.startswith("UPDATE") and "is_dead" in sql.split("WHERE")[0] and "is_compacting" in sql.split("WHERE")[1]
    assert asyncio.run(compact_bubble.mark_session_dead(_Db(rowcount=0), 1)) is False


def _release(ok, fail_count=0, started_at=None):
    db = _Db(fail_count=fail_count)
    locked_now = asyncio.run(compact_bubble.release_compacting(db, 1, ok, started_at))
    return db, db.statements[-1].compile().params, locked_now


def test_a_successful_run_gives_the_chat_back_and_clears_the_start_time_only_without_failures():
    from sqlalchemy.dialects import mysql

    db, params, locked_now = _release(True, fail_count=3)
    sql = str(db.statements[-1].compile(dialect=mysql.dialect()))
    assert params["is_compacting"] is False and locked_now is False
    assert "CASE WHEN" in sql and "compact_fail_count" in sql.split("SET")[1]  # cleared only when the count is 0
    assert db.committed == 1


def test_a_failed_run_counts_the_failure_keeps_the_start_and_waits_one_hour_per_failure():
    started = local_time()
    _, params, locked_now = _release(False, fail_count=1, started_at=started)  # the 2nd failure in a row
    assert params["is_compacting"] is False and params["compact_fail_count"] == 2 and locked_now is False
    assert params["compacting_started_at"] == started  # kept, so the next attempt can always be explained
    assert params["compact_next_attempt_at"] == started + timedelta(hours=2)


def test_the_third_failure_locks_the_chat_and_says_so_once():
    started = local_time()
    _, params, locked_now = _release(False, fail_count=2, started_at=started)
    assert params["compact_fail_count"] == 3 and locked_now is True
    assert params["compact_next_attempt_at"] == started + timedelta(hours=3)
    assert "is_dead" not in params  # locked, not dead: it still has its last retry
    _, again, locked_again = _release(False, fail_count=3, started_at=started)  # a failed retry after the window
    assert again["compact_fail_count"] == 3 and locked_again is False  # capped at 3, no second alert
    assert again["compact_next_attempt_at"] == started + timedelta(hours=3)


def test_a_failed_last_retry_kills_the_chat_and_keeps_the_count_at_three():
    started = local_time()
    for count in (3, 5):  # 5: old data above the cap
        _, params, _ = _release(False, fail_count=count, started_at=started)
        assert params["is_dead"] is True and params["compact_fail_count"] == 3
        assert params["compacting_started_at"] == started  # both columns stay filled


def test_failures_before_the_last_retry_do_not_kill_the_chat():
    for count in (0, 1, 2):
        _, params, _ = _release(False, fail_count=count, started_at=local_time())
        assert "is_dead" not in params


def test_a_success_or_an_empty_run_never_touches_is_dead():
    for ok in (True, None):
        _, params, _ = _release(ok, fail_count=3)
        assert "is_dead" not in params


def test_a_failed_run_without_a_known_start_falls_back_to_now():
    before = local_time()
    _, params, _ = _release(False, fail_count=0)
    assert params["compacting_started_at"] >= before


def test_a_run_that_had_nothing_to_compact_releases_the_same_way():
    _, params, locked_now = _release(None, fail_count=2)
    assert params["is_compacting"] is False and locked_now is False and "compact_fail_count" not in params


from services.rmq import consumer
from services.rmq.handlers import compact_queue


def test_the_two_consumers_have_their_own_queue_and_prefetch():
    assert consumer.CONSUMERS["chat"][0] == "chat_assistant_queue"
    assert consumer.CONSUMERS["chat"][2] == 7
    assert consumer.CONSUMERS["compact"][0] == "chat_compact_queue"
    assert consumer.CONSUMERS["compact"][2] == 3


def test_post_compact_payload_carries_only_what_a_compaction_needs():
    payload = {
        "lang": "en",
        "user_id": 1,
        "api_key": {"id": 1, "key": "k"},
        "session_id": 7,
        "session_uid": "u",
        "chat_id": 10,
        "chat_assistants": ["big"],
        "prompt_validations": ["big"],
        "model": {"id": 1},
    }
    out = compact_queue.build_post_compact_payload(payload, reply_id=11)
    assert out == {
        "lang": "en",
        "user_id": 1,
        "api_key": {"id": 1, "key": "k"},
        "session_id": 7,
        "session_uid": "u",
        "chat_id": 10,
        "model": {"id": 1},
        "compact_type": "POST",
        "reply_id": 11,
    }


def _run_handle(monkeypatch, payload):
    calls = []
    published = []

    async def fake_compact(p, up_to, kind):
        calls.append((up_to, kind))

    async def fake_publish(p, queue):
        published.append((p, queue))

    monkeypatch.setattr(compact_queue, "compact_if_needed", fake_compact)
    monkeypatch.setattr(compact_queue, "publish_message", fake_publish)
    asyncio.run(compact_queue.handle_compact(payload))
    return calls, published


def test_pre_compacts_before_the_new_message_then_hands_over_to_the_chat_queue(monkeypatch):
    payload = {"compact_type": "PRE", "session_id": 7, "chat_id": 10, "chat_assistants": ["m"]}
    calls, published = _run_handle(monkeypatch, payload)
    assert calls == [(9, "PRE")]
    assert published == [({"session_id": 7, "chat_id": 10, "chat_assistants": ["m"]}, "chat_assistant_queue")]


def test_post_compacts_up_to_the_reply_and_hands_nothing_over(monkeypatch):
    payload = {"compact_type": "POST", "session_id": 7, "chat_id": 10, "reply_id": 11}
    calls, published = _run_handle(monkeypatch, payload)
    assert calls == [(11, "POST")]
    assert published == []


STARTED = datetime(2026, 12, 12, 10, 0, 0)


def test_a_taken_chat_skips_planning_and_never_touches_the_flag(monkeypatch):
    async def taken(db, session_id):
        return None

    must_not_run = AsyncMock()

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(compact_queue, "claim_compacting", taken)
    monkeypatch.setattr(compact_queue, "plan_compact", must_not_run)
    monkeypatch.setattr(compact_queue, "release_compacting", must_not_run)
    monkeypatch.setattr(compact_queue, "make_session", lambda url: lambda: FakeSession())
    asyncio.run(compact_queue.compact_if_needed({"session_id": 1}, 5, "POST"))
    must_not_run.assert_not_awaited()


def test_the_chat_is_released_even_when_the_run_fails(monkeypatch):
    calls = []

    async def taken(db, session_id):
        return STARTED

    async def plan(*args):
        raise RuntimeError("db down")

    async def release(db, session_id, ok, started_at):
        calls.append(("release", ok, started_at))
        return False

    class FakeSession:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *args):
            return None

    monkeypatch.setattr(compact_queue, "claim_compacting", taken)
    monkeypatch.setattr(compact_queue, "plan_compact", plan)
    monkeypatch.setattr(compact_queue, "release_compacting", release)
    monkeypatch.setattr(compact_queue, "mark_dead_if_full", AsyncMock(return_value=False))
    monkeypatch.setattr(compact_queue, "make_session", lambda url: lambda: FakeSession())
    asyncio.run(compact_queue.compact_if_needed({"session_id": 1}, 5, "POST"))
    assert calls == [("release", False, STARTED)]  # a run that raises counts as a failed compaction


from services.rmq.handlers.chat_context import unique_messages
from services.rmq.handlers import chat_assistant


def _system(text):
    return {"role": "system", "content": [{"type": "text", "text": text}]}


def test_a_repeated_system_message_is_sent_once_in_first_seen_order():
    params = _system("params A")
    duration = _system("params B")
    rules = _system("rules")
    assert unique_messages([rules, params, params, duration, params, duration]) == [rules, params, duration]


def test_the_output_cap_is_read_from_the_model_top_provider(monkeypatch):
    monkeypatch.setattr(chat_assistant, "default_max_completion_tokens", lambda context, maximum: 64000)
    assert chat_assistant.max_completion_tokens_of({"context_length": 1000000, "max_completion_tokens": 64000}) == 64000


def test_no_output_cap_when_the_model_reports_no_context():
    assert chat_assistant.max_completion_tokens_of(None) is None
    assert chat_assistant.max_completion_tokens_of({}) is None


from services.compacting import build_params_prompt
from services.rmq.handlers import chat_context
from static.variables.chat_assistant import PARAMS_INSTRUCTION


def test_params_prompt_carries_the_values_as_json():
    text = build_params_prompt({"resolution": "2K", "aspect_ratio": "16:9"})
    assert text.startswith("The user supplied the following parameters as JSON.")
    assert '"resolution": "2K"' in text and '"aspect_ratio": "16:9"' in text


def _build(monkeypatch, params, rows, chat=(), enhance=(), prompt_mode=False, inherited=()):
    seen = {}

    class FakeChatRepo:
        def __init__(self, db):
            pass

        async def get_chat_assistant(self, **kwargs):
            seen.update(kwargs)
            return rows

    class FakeSessionRepo:
        def __init__(self, db):
            pass

        async def get_chat_session(self, **kwargs):
            return params

    class FakeFeatureRepo:
        def __init__(self, db):
            pass

        async def get_active_prompts(self, feature_type):
            return list({"chat_assistant": chat, "enhance_prompt": enhance}[str(feature_type)])

    async def no_summary(db, session_id):
        return None

    async def mode(db, payload):
        return prompt_mode

    async def inherited_summaries(db, payload):
        return [{"role": "system", "content": text} for text in inherited]

    monkeypatch.setattr(chat_context, "transferred_summaries", inherited_summaries)
    monkeypatch.setattr(chat_context, "ChatAssistantRepository", FakeChatRepo)
    monkeypatch.setattr(chat_context, "ChatSessionRepository", FakeSessionRepo)
    monkeypatch.setattr(chat_context, "FeatureRepository", FakeFeatureRepo)
    monkeypatch.setattr(chat_context, "get_latest_compact", no_summary)
    monkeypatch.setattr(chat_context, "in_prompt_mode", mode)
    payload = {"session_id": 1, "chat_id": 9, "chat_assistants": [{"role": "user", "content": "new"}]}
    messages = asyncio.run(chat_context.build_chat_messages(object(), payload))
    return messages, seen


def _system_texts(messages):
    return [m["content"][0]["text"] for m in messages if m["role"] == "system"]


def test_saved_system_rows_are_not_loaded_so_old_and_new_copies_are_never_both_sent(monkeypatch):
    from sqlalchemy.dialects import mysql

    _, seen = _build(monkeypatch, {}, [])
    sql = " ".join(str(f.compile(dialect=mysql.dialect())) for f in seen["filters"])
    assert "`role` !=" in sql and "`role` =" not in sql  # system rows are excluded, never requested


def test_the_chat_input_starts_with_the_live_instruction_and_chat_assistant_templates(monkeypatch):
    messages, _ = _build(monkeypatch, {}, [], chat=["template A", "template B"])
    texts = _system_texts(messages)
    assert texts[1:] == ["template A", "template B"] and texts[0].startswith("You are")  # the static instruction first
    assert messages[-1]["content"] == "new"


def test_what_a_transferred_chat_inherited_comes_after_the_templates_and_before_the_turns(monkeypatch):
    messages, _ = _build(
        monkeypatch,
        {"ratio": "16:9"},
        [],
        chat=["template A"],
        inherited=["Summary of the earlier conversation:\nthe old chat"],
    )
    roles = [m["role"] for m in messages]
    contents = [m["content"] if isinstance(m["content"], str) else m["content"][0]["text"] for m in messages]
    inherited_at = contents.index("Summary of the earlier conversation:\nthe old chat")
    assert contents.index("template A") < inherited_at < len(messages) - 1  # after the templates, before the new turn
    assert "parameters" in contents[inherited_at - 1] and roles[inherited_at] == "system"  # right after the params


def test_an_edited_template_shows_only_its_current_text(monkeypatch):
    first, _ = _build(monkeypatch, {}, [], chat=["old text"])
    second, _ = _build(monkeypatch, {}, [], chat=["new text"])
    assert "old text" in _system_texts(first) and "new text" not in _system_texts(first)
    assert "new text" in _system_texts(second) and "old text" not in _system_texts(second)


def test_guidelines_are_added_only_in_prompt_mode(monkeypatch):
    off, _ = _build(monkeypatch, {}, [], chat=["rule"], enhance=["guideline"], prompt_mode=False)
    on, _ = _build(monkeypatch, {}, [], chat=["rule"], enhance=["guideline"], prompt_mode=True)
    assert "guideline" not in _system_texts(off)
    assert _system_texts(on)[-2:] == ["rule", "guideline"]


def test_a_template_wired_to_both_features_is_sent_once(monkeypatch):
    messages, _ = _build(monkeypatch, {}, [], chat=["shared"], enhance=["shared", "extra"], prompt_mode=True)
    assert _system_texts(messages).count("shared") == 1


def test_a_chat_with_no_active_template_still_gets_the_instruction(monkeypatch):
    messages, _ = _build(monkeypatch, {}, [], chat=[])
    assert len(_system_texts(messages)) == 1


def test_the_chat_input_has_exactly_one_params_message_from_the_session(monkeypatch):
    messages, _ = _build(monkeypatch, {"resolution": "4K"}, [])
    params_texts = [t for t in _system_texts(messages) if t.startswith("The user supplied")]
    assert len(params_texts) == 1 and '"resolution": "4K"' in params_texts[0]


def test_no_params_message_when_the_session_has_none(monkeypatch):
    messages, _ = _build(monkeypatch, {}, [])
    assert not [t for t in _system_texts(messages) if t.startswith("The user supplied")]


def _prompt_mode_db(found):
    class Result:
        def first(self):
            return (1,) if found else None

    class Db:
        statements = []

        async def execute(self, statement):
            Db.statements.append(statement)
            return Result()

    return Db()


def test_prompt_mode_follows_the_flag_without_asking_the_database():
    db = _prompt_mode_db(False)
    assert asyncio.run(chat_context.in_prompt_mode(db, {"generate_prompt": True, "session_id": 1, "chat_id": 9}))
    assert db.statements == []


def test_prompt_mode_also_holds_when_an_earlier_reply_asked_or_wrote_a_prompt():
    payload = {"session_id": 1, "chat_id": 9}  # a resend carries no generate_prompt
    assert asyncio.run(chat_context.in_prompt_mode(_prompt_mode_db(True), payload))
    assert not asyncio.run(chat_context.in_prompt_mode(_prompt_mode_db(False), payload))


from services.rmq.handlers import chat_failed


class _FailDb:
    def __init__(self):
        self.added = []
        self.statements = []
        self.committed = False

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        return None

    async def execute(self, statement):
        self.statements.append(statement.compile().params)

    async def commit(self):
        self.committed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


def _give_up(monkeypatch, payload):
    db = _FailDb()
    pushes = []
    monkeypatch.setattr(chat_failed, "make_session", lambda url: lambda: db)
    monkeypatch.setattr(chat_failed, "resolve_message", lambda key, lang: "failed text")
    monkeypatch.setattr(chat_failed, "send_chat_insertion", lambda *args: pushes.append(("insertion", *args)))
    monkeypatch.setattr(chat_failed, "send_chat_assistant", lambda *args: pushes.append(("assistant", *args)))
    asyncio.run(chat_failed.mark_chat_failed(payload, RuntimeError("queue down")))
    return db, pushes


PRE_PAYLOAD = {
    "chat_id": 10,
    "chat_uid": "c10",
    "session_id": 7,
    "session_uid": "s7",
    "lang": "en",
    "model": {"id": 1},
    "api_key": {"id": 2},
    "compact_type": "PRE",
}


def test_a_message_that_gave_up_marks_the_user_row_and_pushes_like_a_failed_answer(monkeypatch):
    db, pushes = _give_up(monkeypatch, PRE_PAYLOAD)
    assert db.committed
    assert db.added[0].role == "assistant" and db.added[0].status_code == 502
    assert db.statements[0]["status_code"] == 502 and db.statements[0]["id_1"] == 10  # the user's row
    assert pushes[0] == ("insertion", "success", "s7", "c10")
    assert pushes[1][:3] == ("assistant", "failed", "s7")


def test_a_post_compaction_that_gave_up_touches_nothing(monkeypatch):
    db, pushes = _give_up(monkeypatch, {**PRE_PAYLOAD, "compact_type": "POST", "reply_id": 11})
    assert not db.added and not db.committed and pushes == []


def test_every_consumer_reports_a_message_that_gave_up():
    assert consumer.CONSUMERS["chat"][3] is chat_failed.mark_chat_failed
    assert consumer.CONSUMERS["compact"][3] is chat_failed.mark_chat_failed


import inspect
from apps.controller.chat_assistants import ChatAssistantsController
from middlewares.lang.en.chat_assistants import ChatAssistantsMessage as EnMessages
from middlewares.lang.id.chat_assistants import ChatAssistantsMessage as IdMessages


def test_a_failed_insert_raises_a_proper_error_in_all_three_endpoints():
    from services.chat_continue import ContinueChatService

    source = inspect.getsource(ChatAssistantsController)
    assert source.count('message="chat_session_create_failed"') == 1  # the session row of create
    # create and resend keep their own code: the chat rows and the attachments, each; continue lives in its service
    assert source.count('message="chat_message_save_failed"') == 4
    assert inspect.getsource(ContinueChatService).count('message="chat_message_save_failed"') == 2
    assert "raise ServiceError()\n            user_chat_uid" not in source


def test_the_new_error_messages_exist_in_both_languages():
    for messages in (EnMessages, IdMessages):
        source = inspect.getsource(messages)
        assert '"chat_session_create_failed"' in source and '"chat_message_save_failed"' in source


# --- full history cost estimate -------------------------------------------------------------------------------------
import json
from decimal import Decimal
from pydantic import ValidationError
from schemas.format.openrouter import TransferKnowledgeResponse
from static.variables.chat_assistant import COMPACT_INSTRUCTION


def test_the_cost_estimate_defaults_to_zero_and_the_summary_stays_required():
    assert TransferKnowledgeResponse.model_validate({"summary": "s"}).estimated_full_history_cost == 0
    assert (
        TransferKnowledgeResponse.model_validate(
            {"summary": "s", "estimated_full_history_cost": 0.5}
        ).estimated_full_history_cost
        == 0.5
    )
    with pytest.raises(ValidationError):
        TransferKnowledgeResponse.model_validate({"estimated_full_history_cost": 1})
    with pytest.raises(ValidationError):
        TransferKnowledgeResponse.model_validate({"summary": "s", "estimated_full_history_cost": -1})


def test_the_instruction_has_the_one_price_placeholder_and_nothing_else_to_fill():
    assert "0.0000003" in COMPACT_INSTRUCTION.format(prompt_price="0.0000003")


@pytest.mark.parametrize(
    "pricing, expected",
    [
        ({"prompt": "0.0000003", "completion": "0.000001"}, Decimal("0.0000003")),
        ({}, 0),
        (None, 0),
        ({"prompt": "x"}, 0),
    ],
)
def test_the_prompt_price_comes_from_the_model_and_is_zero_when_unusable(monkeypatch, pricing, expected):
    class FakeRepo:
        def __init__(self, db):
            pass

        async def get_model(self, **kwargs):
            return pricing

    monkeypatch.setattr(compact_bubble, "ModelOptionRepository", FakeRepo)
    assert asyncio.run(compact_bubble.prompt_price(object(), {"id": 1})) == expected
    assert asyncio.run(compact_bubble.prompt_price(object(), None)) == expected


class _SaveDb:
    def __init__(self):
        self.added = []

    def add(self, row):
        self.added.append(row)

    async def execute(self, statement):
        return None

    async def commit(self):
        return None

    async def run_sync(self, fn):
        return 1


def _compact(monkeypatch, content):
    seen = {}

    async def price(db, model):
        return Decimal("0.5")

    async def call(**kwargs):
        seen["messages"] = kwargs["messages"]
        body = {"choices": [{"message": {"content": content}}], "usage": {"cost": 0.25, "completion_tokens": 3}}
        return type("R", (), {"json": lambda self: body})()

    monkeypatch.setattr(compact_bubble, "prompt_price", price)
    monkeypatch.setattr(compact_bubble, "call_chat_completions", call)
    db = _SaveDb()
    plan = compact_bubble.CompactPlan(
        summary=None, chunks=[], model={"id": 9, "model_id": "m"}, max_completion_tokens=10
    )
    payload = {"api_key": {"id": 1, "key": "k"}, "user_id": 1, "session_id": 2, "chat_id": 3, "model": {"id": 4}}
    rows = [{"id": 5, "role": "user", "content": "hi", "status_code": 200}]
    summary = asyncio.run(compact_bubble.compact_rows(db, payload, plan, None, rows, "PRE"))
    return summary, db.added[0], seen["messages"]


def test_a_compaction_saves_the_estimated_full_history_cost_and_tells_the_model_the_price(monkeypatch):
    summary, row, messages = _compact(monkeypatch, {"summary": "short", "estimated_full_history_cost": 1.5})
    assert summary == "short" and row.estimated_full_history_cost == Decimal("1.5")
    assert row.cost == Decimal("0.25")  # the real cost of the summary call is a separate column
    assert "0.5 USD per input token" in messages[0]["content"][0]["text"]


def test_a_tiny_price_is_written_as_a_plain_decimal_not_as_scientific_notation(monkeypatch):
    async def price(db, model):
        return Decimal("0.0000003")

    async def call(**kwargs):
        call.text = kwargs["messages"][0]["content"][0]["text"]
        return type("R", (), {"json": lambda self: {"choices": [{"message": {"content": {"summary": "s"}}}]}})()

    monkeypatch.setattr(compact_bubble, "prompt_price", price)
    monkeypatch.setattr(compact_bubble, "call_chat_completions", call)
    plan = compact_bubble.CompactPlan(
        summary=None, chunks=[], model={"id": 9, "model_id": "m"}, max_completion_tokens=10
    )
    payload = {"api_key": {"id": 1, "key": "k"}, "user_id": 1, "session_id": 2, "chat_id": 3}
    rows = [{"id": 5, "role": "user", "content": "hi"}]
    asyncio.run(compact_bubble.compact_rows(_SaveDb(), payload, plan, None, rows, "PRE"))
    assert "0.0000003 USD per input token" in call.text and "E-7" not in call.text


def test_a_compaction_without_an_estimate_saves_zero(monkeypatch):
    _, row, _ = _compact(monkeypatch, {"summary": "short"})
    assert row.estimated_full_history_cost == 0


from services.compacting import is_locked, next_attempt_at

NOW = datetime(2026, 12, 12, 12, 0, 0)


def test_a_chat_is_locked_only_with_the_retries_used_up_and_the_wait_still_running():
    ahead, past = NOW + timedelta(hours=1), NOW - timedelta(seconds=1)
    assert is_locked(3, ahead, NOW)
    assert is_locked(5, ahead, NOW)  # old data with a count above 3
    assert not is_locked(2, ahead, NOW)  # still has a retry
    assert not is_locked(3, past, NOW)  # the wait is over: the next message retries
    assert not is_locked(3, NOW, NOW)  # the wait ends the moment the retry is allowed
    assert not is_locked(3, None, NOW)  # no wait recorded: never locked
    assert not is_locked(0, None, NOW)


def test_the_next_attempt_is_the_start_plus_one_hour_per_failure_three_at_most():
    assert [next_attempt_at(NOW, n) - NOW for n in (1, 2, 3, 4, 9)] == [timedelta(hours=h) for h in (1, 2, 3, 3, 3)]


def test_a_redelivered_message_that_already_has_a_reply_is_skipped(monkeypatch):
    guardrail, answer = AsyncMock(), AsyncMock()

    async def answered(chat_id):
        return True

    monkeypatch.setattr(consumer, "already_answered", answered)
    monkeypatch.setattr(consumer, "run_prompt_guardrail", guardrail)
    monkeypatch.setattr(consumer, "run_chat_assistant", answer)
    asyncio.run(consumer.dispatch_chat({"chat_id": 5, "prompt_validations": ["x"], "chat_assistants": ["y"]}))
    guardrail.assert_not_awaited()
    answer.assert_not_awaited()


def test_the_reaper_fails_each_lost_message_and_keeps_going_when_one_fails(monkeypatch):
    from services.tasks import chat_reaper

    failed = []

    async def mark(payload, exc):
        if payload["chat_id"] == 1:
            raise RuntimeError("db down")
        failed.append(payload)

    monkeypatch.setattr(chat_reaper, "mark_chat_failed", mark)
    stale = [(1, "c1", 7, 2, 3, "s7"), (2, "c2", 7, 2, 3, "s7")]
    assert asyncio.run(chat_reaper.fail_chats(stale)) == 1
    assert failed[0]["chat_id"] == 2 and failed[0]["session_uid"] == "s7" and failed[0]["model"] == {"id": 2}


def test_a_second_reply_for_a_message_is_recognised_as_a_duplicate():
    from sqlalchemy.exc import IntegrityError

    dup = IntegrityError("INSERT", {}, Exception("Duplicate entry '5' for key 'uq_chat_assistants_reply_to_id'"))
    other = IntegrityError("INSERT", {}, Exception("Cannot add a foreign key constraint"))
    assert chat_failed.is_duplicate_reply(dup) and not chat_failed.is_duplicate_reply(other)


def test_datetimes_that_arrive_as_text_from_the_repositories_work_too():
    assert is_locked(3, (NOW + timedelta(hours=1)).isoformat(sep=" "), NOW)
    assert not is_locked(3, (NOW - timedelta(hours=1)).isoformat(sep=" "), NOW)


def test_session_reports_the_flags_and_the_actions_that_follow_them():
    from schemas.format.chat_assistants import ChatSession

    base = {"uid": "u", "topic": "t", "created_at": local_time()}
    ahead = local_time() + timedelta(hours=2)
    running = ChatSession.format({**base, "is_compacting": True})
    only_locked = ChatSession.format({**base, "compact_fail_count": 3, "compact_next_attempt_at": ahead})
    dead = ChatSession.format({**base, "is_dead": True})
    busy_and_dead = ChatSession.format({**base, "is_dead": True, "is_compacting": True})
    assert "is_locked" not in running.model_dump()
    assert running.is_compacting is True and running.is_dead is False
    assert only_locked.is_dead is False and only_locked.action.can_transfer_knowledge is False  # it waits for its retry
    assert only_locked.action.can_send_attachment is True
    assert dead.is_dead is True and dead.action.can_transfer_knowledge is True  # not full, but dead
    assert dead.action.can_send_attachment is False  # a dead chat takes no message, so no file either
    assert busy_and_dead.action.can_transfer_knowledge is False  # never while a run is going


def test_a_dead_chat_can_be_transferred_and_a_full_attachment_list_only_blocks_files():
    from schemas.format.chat_assistants import ChatSession
    from schemas.payload.admin_settings import ChatAssistantSettings

    base = {"uid": "u", "topic": "t", "created_at": local_time()}
    settings = ChatAssistantSettings(max_chat_messages=2, max_unique_attachments=1)
    full = ChatSession.format({**base, "total_messages": 2, "is_dead": True}, settings)  # a full chat is marked dead
    files_full = ChatSession.format({**base, "total_unique_attachments": 1, "total_messages": 1}, settings)
    assert full.action.can_transfer_knowledge is True and full.action.can_send_attachment is False
    assert ChatSession.format({**base, "total_messages": 2}, settings).action.can_transfer_knowledge is False
    assert files_full.action.can_send_attachment is False and files_full.action.can_transfer_knowledge is False


def _dispatch(monkeypatch, reply_id, full):
    pushes, queued = [], []

    async def not_answered(chat_id):
        return False

    async def answer(payload):
        return reply_id

    async def is_full(session_id):
        return full

    async def queue(payload, reply):
        queued.append(reply)

    monkeypatch.setattr(consumer, "already_answered", not_answered)
    monkeypatch.setattr(consumer, "run_chat_assistant", answer)
    monkeypatch.setattr(consumer, "is_chat_full", is_full)
    monkeypatch.setattr(consumer, "queue_post_compact", queue)
    monkeypatch.setattr(consumer, "send_max_conversation_reached", lambda uid: pushes.append(uid))
    asyncio.run(consumer.dispatch_chat({"chat_id": 5, "session_id": 1, "session_uid": "s", "chat_assistants": ["y"]}))
    return pushes, queued


def test_the_last_allowed_reply_tells_the_fe_and_queues_no_post_compaction(monkeypatch):
    assert _dispatch(monkeypatch, reply_id=9, full=True) == (["s"], [])


def test_a_reply_with_room_left_queues_its_post_compaction(monkeypatch):
    assert _dispatch(monkeypatch, reply_id=9, full=False) == ([], [9])


def test_a_failed_answer_checks_nothing_and_queues_nothing(monkeypatch):
    assert _dispatch(monkeypatch, reply_id=None, full=True) == ([], [])


def test_is_chat_full_marks_through_its_own_session(monkeypatch):
    class FakeSession:
        async def __aenter__(self):
            return "db"

        async def __aexit__(self, *args):
            return None

    seen = []

    async def mark(db, session_id):
        seen.append((db, session_id))
        return True

    monkeypatch.setattr(consumer, "make_session", lambda url: lambda: FakeSession())
    monkeypatch.setattr(consumer, "mark_dead_if_full", mark)
    assert asyncio.run(consumer.is_chat_full(3)) is True and seen == [("db", 3)]


def test_the_transfer_lock_is_taken_once_and_freed(monkeypatch):
    from services.rmq.handlers import transfer_knowledge

    held, freed = set(), []

    class FakeRedis:
        async def set(self, key, value, nx, ex):
            if key in held:
                return None
            held.add(key)
            return True

        async def delete(self, key):
            held.discard(key)
            freed.append(key)

    monkeypatch.setattr(transfer_knowledge, "redis_client", lambda: FakeRedis())

    async def go():
        async with transfer_knowledge.transfer_lock(7):
            with pytest.raises(transfer_knowledge.TransferFailed) as busy:
                async with transfer_knowledge.transfer_lock(7):
                    pass  # pragma: no cover
            assert busy.value.message == "chat_assistant_compacting_in_progress"
            assert held == {"chat:transfer:7"}
        assert held == set() and freed == ["chat:transfer:7"]

    asyncio.run(go())
