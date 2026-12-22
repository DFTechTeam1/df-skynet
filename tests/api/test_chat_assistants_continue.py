import pytest
from sqlalchemy import func, select, update
from middlewares.lang import resolve_message
from services.mysql.model import DfEngineChatAssistants, DfEngineChatSessions, DfEngineModelOptions, DfEngineUploadFiles
from utils import local_time
from tests.helpers import attach_upload, make_chat_session


def _url(session):
    return f"/api/chat-assistants/{session.uid}"


async def _count(db_session, session_id):
    await db_session.commit()
    stmt = (
        select(func.count()).select_from(DfEngineChatAssistants).where(DfEngineChatAssistants.session_id == session_id)
    )  # type: ignore
    return (await db_session.execute(stmt)).scalar()


@pytest.mark.asyncio
async def test_continue_by_non_owner_is_403(authed_client, chat_ctx, other_user_id, chat_calls):
    session, _ = make_chat_session(chat_ctx, other_user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 403 and chat_calls.events == []


@pytest.mark.asyncio
async def test_continue_archived_session_is_422(authed_client, chat_ctx, user_id, chat_calls):
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")], archieved=True)
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


@pytest.mark.asyncio
async def test_continue_when_message_limit_is_reached_is_422(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """422 and nothing is saved, pushed or published once the chat holds `max_chat_messages` messages."""
    await chat_settings(max_chat_messages=2)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 422
    assert chat_calls.events == [] and await _count(db_session, session.id) == 2


@pytest.mark.asyncio
async def test_continue_pushes_insertion_success_with_only_the_user_chat_uid(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """200; the push carries the new user message uid (the response data) and is sent before the RMQ publish."""
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text
    user_chat_uid = resp.json()["data"]
    assert chat_calls.insertions == [("success", str(session.uid), user_chat_uid)]
    assert chat_calls.events == ["insertion", "publish"]
    assert chat_calls.published[0]["session_uid"] == str(session.uid)
    row = (
        await db_session.execute(select(DfEngineChatAssistants).where(DfEngineChatAssistants.uid == user_chat_uid))  # type: ignore
    ).scalar_one()
    assert (row.role, row.content, row.session_id) == ("user", "and now?", session.id)


@pytest.mark.asyncio
async def test_continue_pushes_insertion_failed_and_errors_when_rows_cannot_be_saved(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, fail_chat_insert
):
    """500; a failing insert pushes `failed` (no chat uid), nothing is published and no row is left behind."""
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 500
    assert chat_calls.insertions == [("failed", str(session.uid), None)]
    assert chat_calls.events == ["insertion"] and await _count(db_session, session.id) == 2


def _media(message):
    return [p for p in message["content"] if p["type"] != "text"]


@pytest.mark.asyncio
async def test_continue_without_attachments_publishes_no_media(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    """Files of earlier messages are not sent as media again: only the new message is published."""
    await chat_settings()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "look"), ("assistant", "seen")])
    for row in rows:
        attach_upload(row, user_id, chat_ctx.project_id)
    await authed_client.call("POST", _url(session), json={"content": "go on"})
    assert [_media(m) for m in chat_calls.published[0]["chat_assistants"] if _media(m)] == []


@pytest.mark.asyncio
async def test_continue_with_video_the_model_cannot_read_is_422(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """422 and nothing is saved or published."""
    model = await chat_settings()
    await db_session.execute(
        update(DfEngineModelOptions)
        .where(DfEngineModelOptions.id == model.id)  # type: ignore
        .values(architecture={"input_modalities": ["text", "image"]})
    )
    await db_session.commit()
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    file = attach_upload(rows[0], user_id, chat_ctx.project_id)
    await db_session.execute(
        update(DfEngineUploadFiles)
        .where(DfEngineUploadFiles.id == file.id)  # type: ignore
        .values(path="a.mp4")
    )
    await db_session.commit()
    resp = await authed_client.call(
        "POST",
        _url(session),
        json={"content": "use it", "attachments": [{"file_uid": file.uid, "type": "upload"}]},
        raise_for_status=False,
    )
    assert resp.status_code == 422, resp.text
    assert resolve_message("chat_assistant_video_not_supported", "en").split(" It accepts")[0] in resp.json()["message"]
    assert chat_calls.events == [] and await _count(db_session, session.id) == 2


async def _compacting(db_session, session):
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)  # type: ignore
        .values(is_compacting=True, compacting_started_at=local_time())
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_continue_while_the_chat_is_compacting_is_422_and_nothing_is_saved(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _compacting(db_session, session)
    count = await _count(db_session, session.id)
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 422
    assert chat_calls.events == [] and await _count(db_session, session.id) == count


@pytest.mark.asyncio
async def test_continue_is_accepted_once_the_compaction_ended(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _compacting(db_session, session)
    await db_session.execute(
        update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(is_compacting=False)  # type: ignore
    )
    await db_session.commit()
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_an_old_start_time_does_not_unlock_a_chat_the_compact_reaper_frees_it(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """No lease any more: only the flag blocks, whatever the start time says."""
    from datetime import timedelta

    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)  # type: ignore
        .values(is_compacting=True, compacting_started_at=local_time() - timedelta(hours=1))
    )
    await db_session.commit()
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("chat_assistant_compacting_in_progress", "en")


async def _failed_compactions(db_session, session, count, next_attempt):
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)  # type: ignore
        .values(compact_fail_count=count, compact_next_attempt_at=next_attempt, compacting_started_at=local_time())
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_continue_while_the_chat_is_locked_is_422_and_nothing_is_saved(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """3 failed compactions and the wait after the last one still running: only transfer or a new chat."""
    from datetime import timedelta

    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _failed_compactions(db_session, session, 3, local_time() + timedelta(hours=2))
    count = await _count(db_session, session.id)
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("chat_assistant_compaction_locked", "en")
    assert chat_calls.events == [] and await _count(db_session, session.id) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("count, hours", [(2, 2), (3, -1), (5, -1)])
async def test_continue_is_accepted_with_retries_left_or_once_the_wait_is_over(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, count, hours
):
    from datetime import timedelta

    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _failed_compactions(db_session, session, count, local_time() + timedelta(hours=hours))
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_continue_while_the_last_message_has_no_reply_yet_is_accepted(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """No one-at-a-time rule any more: spam is handled by the rate limit."""
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello"), ("user", "and?")])
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text
    assert await _count(db_session, session.id) == 4


@pytest.mark.asyncio
async def test_continue_is_limited_to_10_messages_a_minute(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings(max_chat_messages=100)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    for _ in range(10):
        assert (await authed_client.call("POST", _url(session), json={"content": "x"})).status_code == 200
    before = await _count(db_session, session.id)
    resp = await authed_client.call("POST", _url(session), json={"content": "x"}, raise_for_status=False)
    assert resp.status_code == 429
    assert resp.json()["message"] == resolve_message("chat_message_rate_limit_exceeded", "en").format(
        times=10, seconds=60
    )
    assert await _count(db_session, session.id) == before


@pytest.mark.asyncio
async def test_continue_after_a_failed_message_is_accepted(authed_client, chat_ctx, chat_settings, user_id, chat_calls):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "sorry", {"status_code": 502})])
    resp = await authed_client.call("POST", _url(session), json={"content": "again"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{"content": "   "}, {"content": "x" * 20001}, {"content": "hi", "params": {"k": "v" * 4001}}],
)
async def test_continue_with_a_blank_or_oversized_message_is_422(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls, body
):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), json=body, raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


@pytest.mark.asyncio
async def test_continue_when_the_queue_is_down_fails_the_saved_message_so_it_can_be_resent(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, monkeypatch
):
    from error import ServiceError

    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])

    async def down(message, queue_name=None):
        raise ServiceError(status_code=503, message="chat_queue_unavailable")

    monkeypatch.setattr("services.chat_continue.publish_message", down)
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 503
    await db_session.commit()
    row = (
        await db_session.execute(
            select(DfEngineChatAssistants).where(  # type: ignore
                DfEngineChatAssistants.session_id == session.id, DfEngineChatAssistants.content == "more"
            )
        )
    ).scalar_one()
    assert row.status_code == 502  # the FE offers resend at once
    assert chat_calls.insertions[-1] == ("success", str(session.uid), row.uid)


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [2, -1, None])
async def test_continue_on_a_dead_chat_is_422_and_nothing_is_saved_whatever_its_wait(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, hours
):
    """The last compaction retry failed: dead for good, even when the wait after the last failure is over or empty."""
    from datetime import timedelta

    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _failed_compactions(db_session, session, 3, local_time() + timedelta(hours=hours) if hours else None)
    await db_session.execute(
        update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(is_dead=True)  # type: ignore
    )
    await db_session.commit()
    count = await _count(db_session, session.id)
    resp = await authed_client.call("POST", _url(session), json={"content": "and now?"}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("chat_assistant_dead", "en")
    assert chat_calls.events == [] and await _count(db_session, session.id) == count


@pytest.mark.asyncio
async def test_a_chat_that_is_compacting_answers_compacting_before_dead(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)
        .values(is_dead=True, is_compacting=True)  # type: ignore
    )
    await db_session.commit()
    resp = await authed_client.call("POST", _url(session), json={"content": "x"}, raise_for_status=False)
    assert resp.json()["message"] == resolve_message("chat_assistant_compacting_in_progress", "en")


# ---- the limit counts turns: one user message and its reply ----------------------------------------------------


def _turns(count, failed=0):
    """`count` answered turns, then `failed` turns whose message and reply both failed (status 502)."""
    return [("user", "u"), ("assistant", "a")] * count + [
        ("user", "u", {"status_code": 502}),
        ("assistant", "a", {"status_code": 502}),
    ] * failed


async def _is_dead(db_session, session):
    await db_session.commit()
    db_session.expire_all()
    return (
        await db_session.execute(select(DfEngineChatSessions.is_dead).where(DfEngineChatSessions.id == session.id))
    ).scalar_one()  # type: ignore


@pytest.mark.asyncio
@pytest.mark.parametrize("max_messages, turns, accepted", [(10, 4, True), (10, 5, False), (5, 2, True), (5, 3, False)])
async def test_a_chat_takes_user_messages_up_to_its_turns_and_an_odd_max_rounds_up(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls, max_messages, turns, accepted
):
    await chat_settings(max_chat_messages=max_messages)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(turns))
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == (200 if accepted else 422), resp.text
    if not accepted:
        assert resp.json()["message"].startswith("This chat is full") and chat_calls.events == []


@pytest.mark.asyncio
async def test_failed_turns_do_not_count_so_the_user_can_resend(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings(max_chat_messages=10)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(4, failed=3))  # 8 good bubbles, 6 failed ones
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_chat_that_is_full_but_never_marked_dead_is_marked_when_it_refuses(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, monkeypatch
):
    reached = []
    monkeypatch.setattr("services.chat_continue.send_max_conversation_reached", reached.append)
    await chat_settings(max_chat_messages=4)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(2))
    assert await _is_dead(db_session, session) is False
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 422 and await _is_dead(db_session, session) is True
    assert reached == [session.uid]  # only this chat is told it is full, at the moment it refuses


@pytest.mark.asyncio
async def test_a_chat_that_is_dead_because_it_is_full_says_so_not_that_its_summary_failed(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls, monkeypatch
):
    reached = []
    monkeypatch.setattr("services.chat_continue.send_max_conversation_reached", reached.append)
    await chat_settings(max_chat_messages=4)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(2), is_dead=True)
    resp = await authed_client.call("POST", _url(session), json={"content": "more"}, raise_for_status=False)
    assert resp.status_code == 422 and reached == [session.uid]
    assert resp.json()["message"] == resolve_message("chat_assistant_limit_reached", "en").format(max=4)


@pytest.mark.asyncio
async def test_two_messages_sent_at_once_into_the_last_slot_are_taken_one_after_the_other(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    import asyncio

    await chat_settings(max_chat_messages=4)
    session, _ = make_chat_session(chat_ctx, user_id, _turns(1))  # 1 of 2 turns used
    responses = await asyncio.gather(
        *(
            authed_client.call("POST", _url(session), json={"content": f"m{i}"}, raise_for_status=False)
            for i in range(2)
        )
    )
    assert sorted(r.status_code for r in responses) == [200, 422]
