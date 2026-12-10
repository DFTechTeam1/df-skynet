"""The cost of the summaries counts toward the project's usage limit, like chat, generation and guardrail cost."""

import pytest
from sqlalchemy import delete
from middlewares.lang import resolve_message
from services.mysql.factory.df_engine_bubble_compacts import DfEngineBubbleCompactsFactory
from services.mysql.model import DfEngineBubbleCompacts
from tests.helpers import make_chat_session

NEW_URL = "/api/projects/{project_uid}/chat-assistants/new"


def _compaction_of(session, model, cost):
    return DfEngineBubbleCompactsFactory.create(
        session_id=session.id,
        content="summary",
        type="PRE",
        triggered_by=1,
        latest_row_id=1,
        apikeyable_id=1,
        apikeyable_type="DfEngineApiKeys",
        model_id=model.id,
        cost=cost,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["continue", "new", "resend"])
async def test_a_project_over_its_limit_only_because_of_summaries_is_refused(
    authed_client, db_session, chat_ctx, chat_settings, chat_features, user_id, chat_calls, endpoint
):
    model = await chat_settings()
    session, rows = make_chat_session(
        chat_ctx, user_id, [("user", "hi", {"status_code": 400}), ("assistant", "blocked", {"status_code": 400})]
    )
    # `chat_settings` gives the project's class a limit of 1_000_000 USD at 80%: one summary above that is enough.
    # The row is committed to the real database, so it is deleted again whatever the outcome.
    compact = _compaction_of(session, model, cost=999_999)
    try:
        calls = {
            "continue": ("POST", f"/api/chat-assistants/{session.uid}", {"content": "more"}),
            "new": (
                "POST",
                NEW_URL.format(project_uid=chat_ctx.project_uid),
                {"menu_uid": chat_ctx.menu_uid, "content": "x"},
            ),
            "resend": ("PATCH", f"/api/chat-assistants/{session.uid}/resend/{rows[0].uid}", None),
        }
        method, url, body = calls[endpoint]
        resp = await authed_client.call(method, url, json=body, raise_for_status=False)
        assert resp.status_code == 422, resp.text
        assert resolve_message("project_cost_limit_exceeded", "en").split("{")[0] in resp.json()["message"]
        assert chat_calls.events == []
    finally:
        await db_session.execute(delete(DfEngineBubbleCompacts).where(DfEngineBubbleCompacts.id == compact.id))  # type: ignore
        await db_session.commit()
