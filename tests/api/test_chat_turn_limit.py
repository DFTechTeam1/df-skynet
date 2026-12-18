"""The chat's turn limit against the real database: marking a full chat dead, the bulk sync when the admin changes the
limit, and the rule that `is_dead` and `is_compacting` are never both true."""

import pytest
from sqlalchemy import select, update
from services.mysql.model import DfEngineChatSessions
from services.repository.chat_sessions import ChatSessionRepository
from services.rmq.handlers import compact_bubble
from tests.helpers import make_chat_session
from utils import local_time


def _turns(count, failed=0):
    return [("user", "u"), ("assistant", "a")] * count + [
        ("user", "u", {"status_code": 502}),
        ("assistant", "a", {"status_code": 502}),
    ] * failed


async def _flags(db_session, session):
    await db_session.commit()
    db_session.expire_all()
    row = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id))
    ).scalar_one()  # type: ignore
    return row.is_dead, row.is_compacting


async def _set(db_session, session, **values):
    await db_session.execute(update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(**values))  # type: ignore
    await db_session.commit()


# ---- mark_dead_if_full: the last reply of a chat ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_last_allowed_reply_marks_the_chat_dead(db_session, chat_ctx, chat_settings, user_id):
    await chat_settings(max_chat_messages=10)
    full, _ = make_chat_session(chat_ctx, user_id, _turns(5))
    room, _ = make_chat_session(chat_ctx, user_id, _turns(4))
    failed_last, _ = make_chat_session(
        chat_ctx, user_id, _turns(4, failed=1)
    )  # the 5th reply failed: it is not counted

    assert await compact_bubble.mark_dead_if_full(db_session, full.id) is True
    assert await compact_bubble.mark_dead_if_full(db_session, room.id) is False
    assert await compact_bubble.mark_dead_if_full(db_session, failed_last.id) is False
    assert await _flags(db_session, full) == (True, False)
    assert await _flags(db_session, room) == (False, False)
    assert await _flags(db_session, failed_last) == (False, False)


@pytest.mark.asyncio
async def test_a_full_chat_that_is_compacting_is_marked_dead_only_after_the_run_lets_go(
    db_session, chat_ctx, chat_settings, user_id
):
    await chat_settings(max_chat_messages=2)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(1))
    await _set(db_session, session, is_compacting=True, compacting_started_at=local_time())

    assert await compact_bubble.mark_dead_if_full(db_session, session.id) is True  # full: no POST compaction either
    assert await _flags(db_session, session) == (False, True)  # but never both true

    await compact_bubble.release_compacting(db_session, session.id, True, None)
    await compact_bubble.mark_dead_if_full(db_session, session.id)  # what compact_if_needed does after the release
    assert await _flags(db_session, session) == (True, False)


@pytest.mark.asyncio
async def test_without_a_configured_limit_nothing_is_marked(db_session, chat_ctx, user_id, monkeypatch):
    async def no_settings(repo, keys, raise_if_null=True):
        return {}

    monkeypatch.setattr(compact_bubble, "load_admin_settings", no_settings)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(3))
    assert await compact_bubble.mark_dead_if_full(db_session, session.id) is False
    assert await _flags(db_session, session) == (False, False)


# ---- sync_dead_sessions: the admin changes the limit -----------------------------------------------------------


@pytest.mark.asyncio
async def test_raising_the_limit_revives_only_chats_that_were_dead_because_they_were_full(
    db_session, chat_ctx, user_id
):
    full_dead, _ = make_chat_session(chat_ctx, user_id, _turns(5), is_dead=True)
    still_full, _ = make_chat_session(chat_ctx, user_id, _turns(5), is_dead=True)
    by_compaction, _ = make_chat_session(chat_ctx, user_id, _turns(1), is_dead=True, compact_fail_count=3)

    await ChatSessionRepository(db_session).sync_dead_sessions(11)  # 6 turns: room for the 5-turn chats
    assert await _flags(db_session, full_dead) == (False, False)
    assert await _flags(db_session, by_compaction) == (True, False)  # its summary kept failing: only a transfer helps

    await ChatSessionRepository(db_session).sync_dead_sessions(10)  # 5 turns again
    assert await _flags(db_session, still_full) == (True, False)
    assert await _flags(db_session, full_dead) == (True, False)


@pytest.mark.asyncio
async def test_lowering_the_limit_marks_over_limit_chats_dead_but_leaves_compacting_ones(db_session, chat_ctx, user_id):
    over, _ = make_chat_session(chat_ctx, user_id, _turns(5))
    under, _ = make_chat_session(chat_ctx, user_id, _turns(1))
    compacting, _ = make_chat_session(chat_ctx, user_id, _turns(5))
    await _set(db_session, compacting, is_compacting=True, compacting_started_at=local_time())

    newly_dead, revived = await ChatSessionRepository(db_session).sync_dead_sessions(4)  # 2 turns

    assert over.uid in newly_dead and under.uid not in newly_dead and compacting.uid not in newly_dead
    assert over.uid not in revived
    assert await _flags(db_session, over) == (True, False)
    assert await _flags(db_session, under) == (False, False)
    assert await _flags(db_session, compacting) == (False, True)  # never both; its run marks it when it lets go

    await ChatSessionRepository(db_session).sync_dead_sessions(500)  # put the dev database back


@pytest.mark.asyncio
async def test_the_admin_changing_the_limit_updates_the_chats_right_away(
    authed_client, db_session, chat_ctx, chat_settings, user_id
):
    await chat_settings(max_chat_messages=500)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(5), is_dead=True)  # full under a limit of 10

    await chat_settings(max_chat_messages=500)  # same limit: its sync revives nothing it should not touch
    assert (await _flags(db_session, session))[0] is False  # 5 turns are not full under 500

    await chat_settings(max_chat_messages=10)
    assert await _flags(db_session, session) == (True, False)


@pytest.mark.asyncio
async def test_saving_the_same_limit_again_does_not_touch_the_chats(
    authed_client, db_session, chat_ctx, chat_settings, user_id, monkeypatch
):
    await chat_settings(max_chat_messages=500)
    calls = []

    async def spy(self, max_chat_messages):
        calls.append(max_chat_messages)
        return [], []

    monkeypatch.setattr(ChatSessionRepository, "sync_dead_sessions", spy)
    payload = (await authed_client.call("GET", "/api/setting")).json()["data"]
    body = {
        "assistant_model": payload["assistant_model"]["uid"],
        "project_class_limitations": [
            {"id": item["id"], "token_usage_limit": item["token_usage_limit"]}
            for item in payload["project_class_limitations"]
            if item.get("token_usage_limit") is not None
        ],
        "chat_assistant_settings": {"max_chat_messages": 500, "max_unique_attachments": 50},
    }
    assert (await authed_client.call("POST", "/api/setting", json=body)).status_code == 200
    assert calls == []
    body["chat_assistant_settings"]["max_chat_messages"] = 400
    assert (await authed_client.call("POST", "/api/setting", json=body)).status_code == 200
    assert calls == [400]


@pytest.mark.asyncio
async def test_the_admin_changing_the_limit_announces_only_the_chats_whose_state_flipped(
    authed_client, db_session, chat_ctx, chat_settings, user_id, monkeypatch
):
    """Pusher `max-conversation-reached`: reached=True for chats flipping alive -> dead (lower limit), reached=False for
    chats flipping dead -> alive (higher limit); chats that do not flip, and a repeated limit, announce nothing."""
    await chat_settings(max_chat_messages=500)
    pushed = []
    monkeypatch.setattr(
        "apps.controller.admin_settings.send_max_conversation_reached",
        lambda uid, reached: pushed.append((uid, reached)),
    )
    flipping, _ = make_chat_session(chat_ctx, user_id, _turns(5))
    already_dead, _ = make_chat_session(chat_ctx, user_id, _turns(5), is_dead=True)
    roomy, _ = make_chat_session(chat_ctx, user_id, _turns(1))

    await chat_settings(max_chat_messages=10)  # 5 turns: flipping is full now
    assert (flipping.uid, True) in pushed
    assert not any(uid in (already_dead.uid, roomy.uid) for uid, _ in pushed)

    pushed.clear()
    await chat_settings(max_chat_messages=10)  # same limit: nothing is synced
    assert pushed == []

    await chat_settings(max_chat_messages=500)  # room again: both full chats come back, nothing turns dead
    assert (flipping.uid, False) in pushed and (already_dead.uid, False) in pushed
    assert all(reached is False for _, reached in pushed) and roomy.uid not in [uid for uid, _ in pushed]
