from datetime import timedelta
import pytest
from sqlalchemy import select, update
from services.mysql.factory.df_engine_bubble_compacts import DfEngineBubbleCompactsFactory
from services.mysql.model import DfEngineBubbleCompacts, DfEngineChatAssistants, DfEngineChatSessions
from tests.helpers import make_chat_session
from utils import local_time


def _url(session):
    return f"/api/chat-assistants/{session.uid}/transfer-knowledge"


@pytest.mark.asyncio
async def test_transfer_with_nothing_answered_is_422(authed_client, chat_ctx, chat_settings, user_id, chat_calls):
    """422; a chat with no answered message has nothing to carry over, whatever its size."""
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("system", "rules")])
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


@pytest.mark.asyncio
async def test_transfer_of_a_chat_that_is_not_full_yet_is_422(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    """Knowledge can only be transferred once the chat reached its message limit; nothing is published."""
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 422 and "not full yet" in resp.text
    assert chat_calls.insertions == [] and chat_calls.events == []


def _full_chat(chat_ctx, user_id, model, summary=True):
    """A chat holding 2 answered messages (the limit set by `chat_settings(max_chat_messages=2)`) behind 2 system rows."""
    session, rows = make_chat_session(
        chat_ctx, user_id, [("system", "rules"), ("system", "guidelines"), ("user", "hi"), ("assistant", "hello")]
    )
    if summary:
        DfEngineBubbleCompactsFactory.create(
            session_id=session.id,
            content="the summary",
            type="PRE",
            triggered_by=rows[-1].id,
            latest_row_id=rows[-1].id,
            apikeyable_id=1,
            apikeyable_type="DfEngineApiKeys",
            model_id=model.id,
            actual_completion_token=7,
        )
    return session, rows


@pytest.mark.asyncio
async def test_transfer_copies_the_system_prompts_and_the_latest_summary_without_publishing(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """200; the new session is ready at once: same system rows, params and a copy of the summary. Nothing is queued."""
    model = await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id, model)
    await db_session.execute(
        update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(params={"ratio": "16:9"})  # type: ignore
    )
    await db_session.commit()
    resp = await authed_client.call("POST", _url(session))
    assert chat_calls.insertions == [] and chat_calls.events == []

    new = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.uid == resp.json()["data"]))  # type: ignore
    ).scalar_one()
    assert (new.project_id, new.menu_id, new.params) == (session.project_id, session.menu_id, {"ratio": "16:9"})
    rows = (
        (
            await db_session.execute(
                select(DfEngineChatAssistants)
                .where(DfEngineChatAssistants.session_id == new.id)
                .order_by(DfEngineChatAssistants.id)  # type: ignore
            )
        )
        .scalars()
        .all()
    )
    assert [(r.role, r.content) for r in rows] == [("system", "rules"), ("system", "guidelines")]
    compact = (
        await db_session.execute(select(DfEngineBubbleCompacts).where(DfEngineBubbleCompacts.session_id == new.id))  # type: ignore
    ).scalar_one()
    assert compact.content == "the summary" and compact.type == "XFER" and compact.actual_completion_token == 7
    assert compact.latest_row_id == rows[-1].id  # the new chat's own rows come after the copied summary


@pytest.mark.asyncio
async def test_transfer_of_a_full_chat_without_a_summary_is_422(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    model = await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id, model, summary=False)
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


async def _set_compacting(db_session, session, started_at):
    await db_session.execute(
        update(DfEngineChatSessions)
        .where(DfEngineChatSessions.id == session.id)  # type: ignore
        .values(is_compacting=True, compacting_started_at=started_at)
    )
    await db_session.commit()


@pytest.mark.asyncio
async def test_transfer_while_the_chat_is_compacting_is_422(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    model = await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id, model)
    await _set_compacting(db_session, session, local_time())  # a fresh lease
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


@pytest.mark.asyncio
async def test_transfer_is_not_blocked_by_a_compaction_whose_worker_died(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    model = await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id, model)
    await _set_compacting(db_session, session, local_time() - timedelta(hours=1))  # the lease ran out
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_transfer_without_chat_limits_is_422(authed_client, chat_ctx, user_id, chat_calls, db_session):
    from tests.helpers import clear_setting_state

    await clear_setting_state(db_session)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 422 and chat_calls.events == []


@pytest.mark.asyncio
async def test_transfer_by_non_owner_is_403(authed_client, chat_ctx, chat_settings, other_user_id, chat_calls):
    await chat_settings()
    session, _ = make_chat_session(chat_ctx, other_user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await authed_client.call("POST", _url(session), raise_for_status=False)
    assert resp.status_code == 403 and chat_calls.events == []
