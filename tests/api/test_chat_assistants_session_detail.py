import pytest
from uuid import uuid4
from tests.helpers import make_chat_session

PROMPT = "Here you go\n```\nSCENE: neon city\n```"


@pytest.mark.asyncio
async def test_detail_hides_system_rows_and_has_no_generation_prompt(authed_client, chat_ctx, user_id):
    """200; only user/assistant messages, oldest first; `has_generation_prompt` stays, `generation_prompt` is gone."""
    session, rows = make_chat_session(
        chat_ctx,
        user_id,
        [("system", "rules"), ("user", "make a prompt"), ("assistant", PROMPT, {"has_generation_prompt": True})],
    )
    resp = await authed_client.call("GET", f"/api/chat-assistants/{session.uid}")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert [m["uid"] for m in data] == [rows[1].uid, rows[2].uid]
    assert all("generation_prompt" not in m for m in data)
    assert data[1]["has_generation_prompt"] is True and "```" in data[1]["content"]


@pytest.mark.asyncio
async def test_detail_of_another_users_session_is_403(authed_client, chat_ctx, other_user_id, as_roles):
    session, _ = make_chat_session(chat_ctx, other_user_id, [("user", "hi")])
    as_roles([])  # the real test login may carry `root`, which is allowed in
    resp = await authed_client.call("GET", f"/api/chat-assistants/{session.uid}", raise_for_status=False)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_root_can_read_another_users_session(authed_client, chat_ctx, other_user_id, as_roles):
    session, _ = make_chat_session(chat_ctx, other_user_id, [("user", "hi")])
    as_roles(["root"])
    resp = await authed_client.call("GET", f"/api/chat-assistants/{session.uid}")
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_detail_of_unknown_session_is_404(authed_client):
    """404 chat_session_not_found: the session repository reports a missing session as not found."""
    resp = await authed_client.call("GET", f"/api/chat-assistants/{uuid4()}", raise_for_status=False)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_detail_announces_the_latest_message_nobody_answered(authed_client, chat_ctx, user_id, monkeypatch):
    """200; a user message with no linked reply is announced over Pusher (`chat-insertion`) with its uid."""
    from services.mysql.factory import DfEngineChatAssistantsFactory
    from tests.helpers import make_chat_session

    sent = []
    monkeypatch.setattr("apps.controller.chat_assistants.send_chat_insertion", lambda *args: sent.append(args))
    session, rows = make_chat_session(chat_ctx, user_id, [("user", "q1"), ("assistant", "a1"), ("user", "q2")])
    DfEngineChatAssistantsFactory.create(session_id=session.id, role="assistant", content="a0", reply_to_id=rows[0].id)

    resp = await authed_client.call("GET", f"/api/chat-assistants/{session.uid}")
    assert resp.status_code == 200
    assert sent == [("success", session.uid, rows[2].uid)]


@pytest.mark.asyncio
async def test_latest_unanswered_message_skips_answered_failed_and_older_than_the_first_link(
    chat_ctx, user_id, db_session
):
    """The repository returns the newest user message without a linked reply; answered or failed ones are skipped."""
    from services.mysql.factory import DfEngineChatAssistantsFactory
    from services.repository.chat_assistants import ChatAssistantRepository
    from tests.helpers import make_chat_session

    session, rows = make_chat_session(
        chat_ctx, user_id, [("user", "q1"), ("user", "q2"), ("user", "q3", {"status_code": 500})]
    )
    DfEngineChatAssistantsFactory.create(session_id=session.id, role="assistant", content="a", reply_to_id=rows[0].id)
    await db_session.commit()  # end the read snapshot so the new rows are visible
    repo = ChatAssistantRepository(db_session)

    assert await repo.get_latest_unanswered_message_uid(session.id) == rows[1].uid  # q1 answered, q3 failed

    DfEngineChatAssistantsFactory.create(session_id=session.id, role="assistant", content="b", reply_to_id=rows[1].id)
    await db_session.commit()
    assert await repo.get_latest_unanswered_message_uid(session.id) is None
