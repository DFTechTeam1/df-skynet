"""POST /chat-assistants/{session_uid}/transfer-knowledge: the request side. It checks, queues one job and returns no
data; the compact consumer does the rest (see test_transfer_knowledge_worker.py)."""

from datetime import timedelta
import pytest
from sqlalchemy import delete, func, select, update
from middlewares.lang import resolve_message
from services.mysql.factory.df_engine_bubble_compacts import DfEngineBubbleCompactsFactory
from services.mysql.model import DfEngineBubbleCompacts, DfEngineChatSessions
from tests.helpers import make_chat_session
from utils import local_time


def _url(session):
    return f"/api/chat-assistants/{session.uid}/transfer-knowledge"


def _full_chat(chat_ctx, user_id, **extra):
    """A chat that took its last reply (limit `chat_settings(max_chat_messages=2)` = 1 turn) behind 2 system rows: it was
    marked dead when that reply was saved."""
    return make_chat_session(
        chat_ctx,
        user_id,
        [("system", "rules"), ("system", "guidelines"), ("user", "hi"), ("assistant", "hello")],
        **{"is_dead": True, **extra},
    )


async def _post(authed_client, session):
    return await authed_client.call("POST", _url(session), raise_for_status=False)


async def _set(db_session, session, **values):
    await db_session.execute(update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(**values))  # type: ignore
    await db_session.commit()


async def _sessions(db_session):
    await db_session.commit()
    return (await db_session.execute(select(func.count()).select_from(DfEngineChatSessions))).scalar()  # type: ignore


# ---- who may transfer, and when -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_by_non_owner_is_403(authed_client, chat_ctx, chat_settings, other_user_id, chat_calls):
    await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, other_user_id)
    resp = await _post(authed_client, session)
    assert resp.status_code == 403 and chat_calls.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("messages", [[("system", "rules")], [("user", "hi"), ("assistant", "hello")]])
async def test_transfer_of_a_chat_that_is_not_full_and_not_locked_is_422(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls, messages
):
    """Nothing answered, or answered but under the limit: there is nothing to carry over yet."""
    await chat_settings(max_chat_messages=5)
    session, _ = make_chat_session(chat_ctx, user_id, messages)
    resp = await _post(authed_client, session)
    assert resp.status_code == 422 and chat_calls.published == []
    assert resp.json()["message"].startswith("This chat can't be transferred yet")


@pytest.mark.asyncio
async def test_transfer_without_chat_limits_is_422(authed_client, chat_ctx, user_id, chat_calls, db_session):
    from tests.helpers import clear_setting_state

    await clear_setting_state(db_session)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    resp = await _post(authed_client, session)
    assert resp.status_code == 422 and chat_calls.published == []
    assert resp.json()["message"] == resolve_message("chat_assistant_settings_not_configured", "en")


@pytest.mark.asyncio
async def test_transfer_of_a_full_chat_queues_one_job_and_returns_no_data(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """200 with no data; nothing is created and the chat is not touched: the worker claims it and does everything."""
    await chat_settings(max_chat_messages=2)
    session, rows = _full_chat(chat_ctx, user_id)
    before = await _sessions(db_session)

    resp = await _post(authed_client, session)

    assert resp.status_code == 200 and resp.json()["data"] is None
    [message] = chat_calls.published
    assert message["compact_type"] == "XFER" and message["lang"] == "en" and message["user_id"] == int(user_id)
    assert message["session_id"] == session.id and message["session_uid"] == str(session.uid)
    assert message["up_to_row_id"] == message["chat_id"] == rows[-1].id  # everything written so far
    assert message["api_key"]["id"] and message["api_key"]["key"] and message["model"] is None
    assert await _sessions(db_session) == before  # no session yet
    db_session.expire_all()
    chat = (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id))
    ).scalar_one()  # type: ignore
    assert chat.is_compacting is False  # the worker claims it, so its heartbeat exists from the first moment


@pytest.mark.asyncio
async def test_an_archived_full_chat_can_still_be_transferred(
    authed_client, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id, archieved=True)
    assert (await _post(authed_client, session)).status_code == 200 and len(chat_calls.published) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [3, -1, None])
async def test_a_dead_chat_can_be_transferred_before_it_is_full_whatever_its_wait(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, hours
):
    """Dead = its last compaction retry failed. Only the flag counts, not `compact_next_attempt_at`."""
    await chat_settings(max_chat_messages=500)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _set(
        db_session,
        session,
        is_dead=True,
        compact_fail_count=3,
        compacting_started_at=local_time(),
        compact_next_attempt_at=local_time() + timedelta(hours=hours) if hours else None,
    )
    resp = await _post(authed_client, session)
    assert resp.status_code == 200 and len(chat_calls.published) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("count, hours", [(3, 3), (5, 3), (3, -1), (2, 3), (0, 0)])
async def test_a_chat_that_is_only_locked_or_failing_cannot_be_transferred_before_it_is_dead(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, count, hours
):
    """Not dead: a locked chat waits for its retry (or a new session), whatever its failure streak."""
    await chat_settings(max_chat_messages=500)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    if count:
        await _set(
            db_session,
            session,
            compact_fail_count=count,
            compacting_started_at=local_time(),
            compact_next_attempt_at=local_time() + timedelta(hours=hours),
        )
    resp = await _post(authed_client, session)
    assert resp.status_code == 422 and chat_calls.published == []
    assert resp.json()["message"].startswith("This chat can't be transferred yet")


@pytest.mark.asyncio
async def test_transfer_while_the_chat_is_compacting_is_422(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id)
    await _set(db_session, session, is_compacting=True, compacting_started_at=local_time())
    resp = await _post(authed_client, session)
    assert resp.status_code == 422 and chat_calls.published == []
    assert resp.json()["message"] == resolve_message("chat_assistant_compacting_in_progress", "en")


@pytest.mark.asyncio
async def test_a_dead_chat_that_is_compacting_cannot_be_transferred_yet(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    await chat_settings(max_chat_messages=500)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "hello")])
    await _set(db_session, session, is_dead=True, is_compacting=True, compacting_started_at=local_time())
    resp = await _post(authed_client, session)
    assert resp.status_code == 422 and chat_calls.published == []
    assert resp.json()["message"] == resolve_message("chat_assistant_compacting_in_progress", "en")


# ---- the project must still be able to pay ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_project_over_its_cost_limit_cannot_transfer(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls
):
    """The same cost check as continue: the summaries of the chat itself count too."""
    model = await chat_settings(max_chat_messages=2)
    session, rows = _full_chat(chat_ctx, user_id)
    compact = DfEngineBubbleCompactsFactory.create(
        session_id=session.id,
        content="summary",
        type="PRE",
        triggered_by=1,
        latest_row_id=1,
        apikeyable_id=1,
        apikeyable_type="DfEngineApiKeys",
        model_id=model.id,
        cost=999_999,
    )
    try:
        resp = await _post(authed_client, session)
        assert resp.status_code == 422 and chat_calls.published == []
        assert resolve_message("project_cost_limit_exceeded", "en").split("{")[0] in resp.json()["message"]
    finally:
        await db_session.execute(delete(DfEngineBubbleCompacts).where(DfEngineBubbleCompacts.id == compact.id))  # type: ignore
        await db_session.commit()


# ---- the queue ----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_when_the_queue_is_down_answers_503_and_creates_nothing(
    authed_client, db_session, chat_ctx, chat_settings, user_id, chat_calls, monkeypatch
):
    from error import ServiceError

    await chat_settings(max_chat_messages=2)
    session, _ = _full_chat(chat_ctx, user_id)

    async def down(message, queue_name=None):
        raise ServiceError(status_code=503, message="chat_queue_unavailable")

    monkeypatch.setattr("services.chat_transfer.publish_message", down)
    before = await _sessions(db_session)
    resp = await _post(authed_client, session)
    assert resp.status_code == 503 and await _sessions(db_session) == before
