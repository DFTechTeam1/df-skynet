import pytest
from tests.helpers import attach_upload, make_chat_session


def _failed_chat(ctx, user_id):
    return make_chat_session(
        ctx, user_id, [("user", "hi", {"status_code": 400}), ("assistant", "blocked", {"status_code": 400})]
    )


@pytest.mark.asyncio
async def test_resend_pushes_insertion_success(authed_client, chat_ctx, chat_settings, user_id, chat_calls):
    """200; resending a failed message saves a new copy and pushes its uid only, before the publish."""
    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    resp = await authed_client.call("PATCH", f"/api/chat-assistants/{session.uid}/resend/{rows[0].uid}")
    assert resp.status_code == 200
    assert chat_calls.insertions == [("success", str(session.uid), resp.json()["data"])]
    assert chat_calls.events == ["insertion", "publish"]


@pytest.mark.asyncio
async def test_resend_pushes_insertion_failed_and_errors_when_the_row_cannot_be_saved(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls, fail_chat_insert
):
    """500; `failed` is pushed without a chat uid and nothing is published."""
    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    resp = await authed_client.call(
        "PATCH", f"/api/chat-assistants/{session.uid}/resend/{rows[0].uid}", raise_for_status=False
    )
    assert resp.status_code == 500
    assert chat_calls.insertions == [("failed", str(session.uid), None)] and chat_calls.events == ["insertion"]


@pytest.mark.asyncio
async def test_resend_sends_the_failed_message_files_as_media(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    """200; the resent message is the current one, so its image is sent."""
    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    attach_upload(rows[0], user_id, chat_ctx.project_id)
    await authed_client.call("PATCH", f"/api/chat-assistants/{session.uid}/resend/{rows[0].uid}")
    parts = chat_calls.published[0]["chat_assistants"][-1]["content"]
    assert len([p for p in parts if p["type"] != "text"]) == 1


async def _resend_while(db_session, session, rows, authed_client, **state):
    from sqlalchemy import update
    from services.mysql.model import DfEngineChatSessions

    await db_session.execute(update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(**state))  # type: ignore
    await db_session.commit()
    return await authed_client.call(
        "PATCH", f"/api/chat-assistants/{session.uid}/resend/{rows[0].uid}", raise_for_status=False
    )


@pytest.mark.asyncio
async def test_resend_while_the_chat_is_compacting_is_422_and_nothing_is_published(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    from middlewares.lang import resolve_message
    from utils import local_time

    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    resp = await _resend_while(
        db_session, session, rows, authed_client, is_compacting=True, compacting_started_at=local_time()
    )
    assert resp.status_code == 422 and chat_calls.events == []
    assert resp.json()["message"] == resolve_message("chat_assistant_compacting_in_progress", "en")


@pytest.mark.asyncio
@pytest.mark.parametrize("hours, status_code", [(2, 422), (-1, 200)])
async def test_resend_is_refused_only_while_the_failed_compactions_lock_the_chat(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, hours, status_code
):
    """3 failed compactions: locked while the wait after the last one runs, open again once it is over."""
    from datetime import timedelta
    from middlewares.lang import resolve_message
    from utils import local_time

    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    resp = await _resend_while(
        db_session,
        session,
        rows,
        authed_client,
        compact_fail_count=3,
        compacting_started_at=local_time(),
        compact_next_attempt_at=local_time() + timedelta(hours=hours),
    )
    assert resp.status_code == status_code
    if status_code == 422:
        assert resp.json()["message"] == resolve_message("chat_assistant_compaction_locked", "en")
        assert chat_calls.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [2, -1])
async def test_resend_on_a_dead_chat_is_422_whatever_its_wait(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, hours
):
    from datetime import timedelta
    from middlewares.lang import resolve_message
    from utils import local_time

    await chat_settings()
    session, rows = _failed_chat(chat_ctx, user_id)
    resp = await _resend_while(
        db_session,
        session,
        rows,
        authed_client,
        is_dead=True,
        compact_fail_count=3,
        compacting_started_at=local_time(),
        compact_next_attempt_at=local_time() + timedelta(hours=hours),
    )
    assert resp.status_code == 422 and chat_calls.events == []
    assert resp.json()["message"] == resolve_message("chat_assistant_dead", "en")
