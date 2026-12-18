"""The compact consumer's side of transfer knowledge, against the real database: the model call, the pusher and the
queue are replaced, the chat, its summaries and the new session are real rows."""

import asyncio
from types import SimpleNamespace
import pytest
from sqlalchemy import func, select
from middlewares.lang import resolve_message
from services.mysql.factory.df_engine_api_keys import DfEngineApiKeysFactory
from services.mysql.factory.df_engine_bubble_compacts import DfEngineBubbleCompactsFactory
from services.mysql.model import DfEngineBubbleCompacts, DfEngineChatAssistants, DfEngineChatSessions
from services.rmq.handlers import compact_bubble, transfer_knowledge
from services.rmq.handlers.compact_bubble import CompactPlan
from tests.helpers import make_chat_session


class Fakes:
    """What the worker would have sent: the new-session events and the compacting progress, and every model call."""

    def __init__(self):
        self.new, self.errors, self.progress, self.calls = [], [], [], []


@pytest.fixture
def fakes(monkeypatch):
    fakes = Fakes()
    monkeypatch.setattr(transfer_knowledge, "send_new_session", lambda uid, new: fakes.new.append((uid, new)))
    monkeypatch.setattr(
        transfer_knowledge, "send_new_session_error", lambda user, text: fakes.errors.append((user, text))
    )
    monkeypatch.setattr(compact_bubble, "send_compacting_session", lambda *args: fakes.progress.append(args[:3]))
    from services.rmq.handlers import chunk_compact

    monkeypatch.setattr(chunk_compact, "send_compacting_session", lambda *args: fakes.progress.append(args[:3]))

    async def price(db, model):
        return 0

    async def model_call(**kwargs):
        fakes.calls.append(kwargs)
        if fakes.fail_call:
            return SimpleNamespace(json=lambda: {"error": {"message": "down"}})
        body = {"choices": [{"message": {"content": {"summary": f"summary {len(fakes.calls)}"}}}]}
        return SimpleNamespace(json=lambda: body)

    fakes.fail_call = False
    monkeypatch.setattr(compact_bubble, "prompt_price", price)
    monkeypatch.setattr(compact_bubble, "call_chat_completions", model_call)
    return fakes


def _plan(monkeypatch, model, chunks, summary=None):
    async def plan(db, session_id, up_to, force=False):
        assert force is True  # transfer never waits for the token budget
        return (
            CompactPlan(
                summary=summary, chunks=chunks, model={"id": model.id, "model_id": "m"}, max_completion_tokens=100
            )
            if chunks
            else None
        )

    monkeypatch.setattr(transfer_knowledge, "plan_compact", plan)


def _rows(*ids):
    return [{"id": i, "role": "user", "content": f"message {i}", "status_code": 200} for i in ids]


def _payload(session, rows, user_id):
    return {
        "lang": "en",
        "user_id": int(user_id),
        "api_key": {"id": DfEngineApiKeysFactory.create(created_by=int(user_id)).id, "key": "k"},
        "model": None,
        "session_id": session.id,
        "session_uid": session.uid,
        "up_to_row_id": rows[-1].id,
        "chat_id": rows[-1].id,
    }


async def _state(db_session, session):
    await db_session.commit()
    db_session.expire_all()
    return (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id))
    ).scalar_one()  # type: ignore


async def _sessions_of(db_session, user_id):
    await db_session.commit()  # a fresh snapshot: the worker wrote through its own connection
    return (
        await db_session.execute(
            select(func.count())
            .select_from(DfEngineChatSessions)
            .where(DfEngineChatSessions.created_by == int(user_id))
        )
    ).scalar()  # type: ignore


async def _rows_of(db_session, session):
    await db_session.commit()
    return (
        (
            await db_session.execute(
                select(DfEngineChatAssistants)
                .where(DfEngineChatAssistants.session_id == session.id)
                .order_by(DfEngineChatAssistants.id)
            )
        )
        .scalars()
        .all()
    )  # type: ignore


async def _summaries_of(db_session, session):
    await db_session.commit()
    return (
        (
            await db_session.execute(
                select(DfEngineBubbleCompacts)
                .where(DfEngineBubbleCompacts.session_id == session.id)
                .order_by(DfEngineBubbleCompacts.id)
            )
        )
        .scalars()
        .all()
    )  # type: ignore


@pytest.mark.asyncio
async def test_a_chat_without_summaries_is_compacted_then_moved_into_a_new_session(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    _plan(monkeypatch, model, [_rows(rows[0].id, rows[1].id)])
    before = await _sessions_of(db_session, user_id)

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.errors == [] and len(fakes.calls) == 1
    [(old_uid, new_uid)] = fakes.new
    assert old_uid == session.uid  # the event goes out on the chat the user is looking at
    assert fakes.progress == [("on_progress", session.uid, 0), ("success", session.uid, 100)]
    assert await _sessions_of(db_session, user_id) == before + 1

    old = await _state(db_session, session)
    new = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.uid == new_uid))
    ).scalar_one()  # type: ignore
    copied = (new.project_id, new.menu_id, new.topic, new.params, new.created_by, new.is_compacting)
    original = (old.project_id, old.menu_id, old.topic, old.params, int(user_id), False)
    old_state = (old.is_compacting, old.compact_fail_count, old.compacting_started_at)
    assert copied == original  # same project, menu, topic and params, owned by the user, not compacting
    new_rows = await _rows_of(db_session, new)
    assert [(r.role, r.content) for r in new_rows] == [("system", "Summary of the earlier conversation:\nsummary 1")]
    assert await _summaries_of(db_session, new) == []  # the compacted bubbles stay with the chat they belong to
    assert [s.content for s in await _summaries_of(db_session, session)] == ["summary 1"]
    assert old_state == (False, 0, None)


@pytest.mark.asyncio
async def test_several_chunks_report_their_progress_and_the_newest_summary_moves(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "a"), ("assistant", "b"), ("user", "c")])
    _plan(monkeypatch, model, [_rows(rows[0].id), _rows(rows[1].id, rows[2].id)])

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.progress == [
        ("on_progress", session.uid, 0),
        ("on_progress", session.uid, 50),
        ("success", session.uid, 100),
    ]
    [(_, new_uid)] = fakes.new
    await db_session.commit()
    new = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.uid == new_uid))
    ).scalar_one()  # type: ignore
    assert (await _rows_of(db_session, new))[0].content.endswith("summary 2")  # the last chunk's summary, not the first


@pytest.mark.asyncio
async def test_a_summary_that_already_covers_every_row_is_used_without_a_model_call(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    DfEngineBubbleCompactsFactory.create(
        session_id=session.id,
        content="covers it all",
        type="PRE",
        triggered_by=rows[-1].id,
        latest_row_id=rows[-1].id,
        apikeyable_id=1,
        apikeyable_type="DfEngineApiKeys",
        model_id=model.id,
    )
    _plan(monkeypatch, model, [])  # nothing after the summary

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.calls == [] and fakes.progress == [] and fakes.errors == []
    [(_, new_uid)] = fakes.new
    await db_session.commit()
    new = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.uid == new_uid))
    ).scalar_one()  # type: ignore
    assert (await _rows_of(db_session, new))[0].content == "Summary of the earlier conversation:\ncovers it all"


@pytest.mark.asyncio
async def test_a_failed_model_call_creates_nothing_and_tells_the_user_why(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    _plan(monkeypatch, model, [_rows(rows[0].id, rows[1].id)])
    fakes.fail_call = True
    before = await _sessions_of(db_session, user_id)

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.new == [] and await _sessions_of(db_session, user_id) == before
    [(user, text)] = fakes.errors
    assert user == int(user_id) and text == resolve_message("chat_assistant_transfer_failed", "en")
    assert fakes.progress == [("on_progress", session.uid, 0), ("failed", session.uid, 100)]
    old = await _state(db_session, session)
    assert old.is_compacting is False and old.compact_fail_count == 0  # a failed transfer is not a failed compaction
    assert old.is_dead is False  # and it never changes the chat's flags


@pytest.mark.asyncio
async def test_a_chat_with_nothing_to_transfer_says_so(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("system", "rules")])
    _plan(monkeypatch, model, [])  # no rows to compact and no summary either

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.new == [] and fakes.errors[0][1] == resolve_message("chat_assistant_nothing_to_transfer", "en")


@pytest.mark.asyncio
async def test_a_second_transfer_for_a_chat_that_is_busy_only_reports_the_error(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    from services.redis import client as redis_client
    from static.variables.chat_assistant import TRANSFER_LOCK_KEY

    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")], is_dead=True)
    _plan(monkeypatch, model, [_rows(rows[0].id)])
    key = TRANSFER_LOCK_KEY.format(session_id=session.id)
    await redis_client().set(key, "1", ex=60)  # a transfer of this chat is running
    before = await _sessions_of(db_session, user_id)
    try:
        await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

        assert fakes.new == [] and fakes.calls == [] and await _sessions_of(db_session, user_id) == before
        assert fakes.errors[0][1] == resolve_message("chat_assistant_compacting_in_progress", "en")
        assert await redis_client().exists(key)  # the running transfer's lock is untouched
    finally:
        await redis_client().delete(key)


@pytest.mark.asyncio
async def test_the_transfer_lock_is_freed_when_the_transfer_ends_either_way(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    from services.redis import client as redis_client
    from static.variables.chat_assistant import TRANSFER_LOCK_KEY

    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")], is_dead=True)
    key = TRANSFER_LOCK_KEY.format(session_id=session.id)
    _plan(monkeypatch, model, [_rows(rows[0].id, rows[1].id)])
    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))
    assert len(fakes.new) == 1 and not await redis_client().exists(key)

    fakes.fail_call = True
    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))
    assert len(fakes.errors) == 1 and not await redis_client().exists(key)


@pytest.mark.asyncio
async def test_a_transfer_works_on_a_locked_chat_and_a_success_unlocks_it(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    from datetime import timedelta
    from sqlalchemy import update
    from utils import local_time

    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    _plan(monkeypatch, model, [_rows(rows[0].id, rows[1].id)])
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)
        .values(
            compact_fail_count=3,
            compacting_started_at=local_time(),
            compact_next_attempt_at=local_time() + timedelta(hours=3),
        )
    )  # type: ignore
    await db_session.commit()

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert len(fakes.new) == 1
    old = await _state(db_session, session)
    assert old.compact_fail_count == 0 and old.compact_next_attempt_at is None  # the summary ended the failure streak


@pytest.mark.asyncio
async def test_an_unexpected_error_is_reported_and_the_chat_is_released(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])

    async def boom(db, session_id, up_to, force=False):
        raise RuntimeError("db down")

    monkeypatch.setattr(transfer_knowledge, "plan_compact", boom)
    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert fakes.new == [] and len(fakes.errors) == 1
    assert (await _state(db_session, session)).is_compacting is False


@pytest.mark.asyncio
async def test_losing_the_database_before_the_claim_is_reported_too(monkeypatch, user_id, fakes):
    def down(url):
        raise RuntimeError("db down")

    monkeypatch.setattr(transfer_knowledge, "make_session", down)
    await transfer_knowledge.compact_transfer(
        {"lang": "en", "user_id": int(user_id), "session_id": 1, "session_uid": "u"}
    )
    assert fakes.new == [] and len(fakes.errors) == 1


@pytest.mark.asyncio
async def test_transferring_a_dead_chat_creates_the_new_session_but_the_old_chat_stays_dead(
    monkeypatch, db_session, chat_ctx, chat_settings, user_id, fakes
):
    from datetime import timedelta
    from sqlalchemy import update
    from utils import local_time

    model = await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    _plan(monkeypatch, model, [_rows(rows[0].id, rows[1].id)])
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)
        .values(
            is_dead=True,
            compact_fail_count=3,
            compacting_started_at=local_time(),
            compact_next_attempt_at=local_time() + timedelta(hours=3),
        )
    )  # type: ignore
    await db_session.commit()

    await transfer_knowledge.compact_transfer(_payload(session, rows, user_id))

    assert len(fakes.new) == 1 and fakes.errors == []
    old = await _state(db_session, session)
    assert old.compact_fail_count == 0 and old.compact_next_attempt_at is None  # the summary ended the failure streak
    assert old.is_dead is True  # but a dead chat never comes back
    assert old.is_compacting is False
