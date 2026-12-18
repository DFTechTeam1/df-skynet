from datetime import timedelta
import pytest
from services.mysql import get_sync_db
from services.mysql.factory.df_engine_chat_assistants import DfEngineChatAssistantsFactory
from services.tasks.queries import find_unanswered_chats
from tests.helpers import make_chat_session
from utils import local_time


@pytest.mark.asyncio
async def test_only_old_unanswered_messages_that_still_look_fine_are_picked(chat_ctx, user_id):
    now = local_time()
    session, _ = make_chat_session(chat_ctx, user_id, [])

    def user_row(minutes_ago, **extra):
        return DfEngineChatAssistantsFactory.create(
            session_id=session.id,
            role="user",
            content="hi",
            created_by=int(user_id),
            sent_at=now - timedelta(minutes=minutes_ago),
            **extra,
        )

    answered = user_row(60)
    DfEngineChatAssistantsFactory.create(session_id=session.id, role="assistant", content="ok", reply_to_id=answered.id)
    lost = user_row(30)  # no reply, 30 minutes old
    too_new = user_row(2)  # still being answered
    failed = user_row(30, status_code=502)  # the user already sees it failed
    too_old = user_row(60 * 30)  # beyond the 24 h window

    with get_sync_db() as db:
        found = {
            row[0] for row in find_unanswered_chats(db, now - timedelta(minutes=10), now - timedelta(hours=24), 500)
        }
    assert lost.id in found
    assert not found & {answered.id, too_new.id, failed.id, too_old.id}
