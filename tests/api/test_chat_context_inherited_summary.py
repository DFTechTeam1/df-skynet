"""What a chat inherited from a transfer reaches the model: system rows that start with the summary prefix, nothing else."""

import pytest
from services.rmq.handlers import chat_context
from static.variables.chat_assistant import PREVIOUS_SUMMARY_PREFIX
from tests.helpers import make_chat_session


def _texts(messages):
    return [m["content"][0]["text"] for m in messages]


@pytest.mark.asyncio
async def test_only_the_summary_rows_of_this_chat_are_sent_in_order(db_session, chat_ctx, user_id):
    inherited = PREVIOUS_SUMMARY_PREFIX + "what the earlier chat decided"
    session, _ = make_chat_session(
        chat_ctx,
        user_id,
        [
            ("system", "rules"),  # a template copy: only a record, never sent
            ("system", inherited),
            ("user", PREVIOUS_SUMMARY_PREFIX + "typed by a user"),  # not a system row
            ("system", "Summary of the earlier conversation: no line break, so not ours"),
            ("system", inherited + " (second)"),
        ],
    )
    other, _ = make_chat_session(chat_ctx, user_id, [("system", PREVIOUS_SUMMARY_PREFIX + "another chat")])
    await db_session.commit()

    sent = await chat_context.transferred_summaries(db_session, {"session_id": session.id})

    assert _texts(sent) == [inherited, inherited + " (second)"]
    assert all(m["role"] == "system" for m in sent)
    assert await chat_context.transferred_summaries(db_session, {"session_id": other.id}) != sent


@pytest.mark.asyncio
async def test_a_chat_that_inherited_nothing_sends_nothing(db_session, chat_ctx, user_id):
    session, _ = make_chat_session(chat_ctx, user_id, [("system", "rules"), ("user", "hi")])
    await db_session.commit()
    assert await chat_context.transferred_summaries(db_session, {"session_id": session.id}) == []
