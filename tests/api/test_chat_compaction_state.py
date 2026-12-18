"""The compaction state of a chat (`df_engine_chat_sessions`) against the real database: claim, release, the
invariants between the four columns, and the compact reaper."""

from datetime import timedelta
import pytest
from sqlalchemy import select, update
from services.mysql import get_sync_db
from services.mysql.model import DfEngineChatSessions
from services.rmq.handlers import compact_bubble
from services.tasks import compact_reaper
from tests.helpers import make_chat_session
from utils import local_time


async def _row(db_session, session):
    await db_session.commit()
    db_session.expire_all()
    return (
        await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id))
    ).scalar_one()  # type: ignore


async def _set(db_session, session, **values):
    await db_session.execute(update(DfEngineChatSessions).where(DfEngineChatSessions.id == session.id).values(**values))  # type: ignore
    await db_session.commit()


@pytest.fixture
def new_chat(chat_ctx, user_id):
    return make_chat_session(chat_ctx, user_id, [("user", "hi")])[0]


# ---- claim -----------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_free_chat_is_claimed_and_gets_its_start_time(db_session, new_chat):
    started = await compact_bubble.claim_compacting(db_session, new_chat.id)
    row = await _row(db_session, new_chat)
    assert started is not None and row.is_compacting is True
    assert abs(row.compacting_started_at - started) <= timedelta(seconds=1)  # the column keeps whole seconds


@pytest.mark.asyncio
async def test_a_chat_that_is_compacting_cannot_be_claimed(db_session, new_chat):
    await _set(db_session, new_chat, is_compacting=True, compacting_started_at=local_time())
    assert await compact_bubble.claim_compacting(db_session, new_chat.id) is None


@pytest.mark.asyncio
async def test_a_chat_waiting_out_a_failure_is_claimed_again_only_once_the_wait_is_over(db_session, new_chat):
    await _set(
        db_session,
        new_chat,
        compact_fail_count=1,
        compacting_started_at=local_time(),
        compact_next_attempt_at=local_time() + timedelta(hours=1),
    )
    assert await compact_bubble.claim_compacting(db_session, new_chat.id) is None
    await _set(db_session, new_chat, compact_next_attempt_at=local_time() - timedelta(seconds=1))
    assert await compact_bubble.claim_compacting(db_session, new_chat.id) is not None  # the retry


@pytest.mark.asyncio
async def test_a_dead_chat_is_never_claimed_so_the_two_flags_are_never_both_true(db_session, new_chat):
    await _set(db_session, new_chat, is_dead=True)
    assert await compact_bubble.claim_compacting(db_session, new_chat.id) is None
    row = await _row(db_session, new_chat)
    assert (row.is_dead, row.is_compacting) == (True, False)


# ---- release and the invariants -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failures_fill_both_columns_and_the_third_locks_the_chat(db_session, new_chat):
    """count > 0 always means a start time and a next attempt; the wait is one hour per failure, 3 at most."""
    started = local_time().replace(microsecond=0)
    for failures, hours, locks_now in ((1, 1, False), (2, 2, False), (3, 3, True), (3, 3, False)):
        await _set(db_session, new_chat, is_compacting=True, compacting_started_at=started)
        locked_now = await compact_bubble.release_compacting(db_session, new_chat.id, False, started)
        row = await _row(db_session, new_chat)
        assert row.is_compacting is False and row.compact_fail_count == failures
        assert row.compacting_started_at == started and row.compact_next_attempt_at == started + timedelta(hours=hours)
        assert locked_now is locks_now  # the alert is for the failure that locks the chat, not for the ones after it


@pytest.mark.asyncio
async def test_a_success_clears_the_start_time_when_there_are_no_failures(db_session, new_chat):
    await _set(db_session, new_chat, is_compacting=True, compacting_started_at=local_time(), compact_fail_count=0)
    assert await compact_bubble.release_compacting(db_session, new_chat.id, True, None) is False
    row = await _row(db_session, new_chat)
    assert row.is_compacting is False and row.compacting_started_at is None and row.compact_fail_count == 0


@pytest.mark.asyncio
async def test_a_neutral_run_keeps_both_columns_of_a_chat_that_has_failures(db_session, new_chat):
    started, retry = local_time().replace(microsecond=0), local_time().replace(microsecond=0) - timedelta(minutes=1)
    await _set(
        db_session,
        new_chat,
        is_compacting=True,
        compacting_started_at=started,
        compact_fail_count=2,
        compact_next_attempt_at=retry,
    )
    await compact_bubble.release_compacting(db_session, new_chat.id, None, started)
    row = await _row(db_session, new_chat)
    assert row.is_compacting is False and row.compact_fail_count == 2
    assert row.compacting_started_at == started and row.compact_next_attempt_at == retry


# ---- compact reaper --------------------------------------------------------------------------------------------


class FakeRedis:
    def __init__(self, alive=()):
        self.alive = set(alive)

    def exists(self, key):
        return 1 if key in self.alive else 0


def _key(session):
    return f"chat:compacting:{session.id}"


@pytest.mark.asyncio
async def test_the_reaper_frees_only_flags_whose_worker_is_gone(db_session, chat_ctx, user_id):
    old = local_time() - timedelta(minutes=2)
    dead, alive, young, no_start, failing, idle = (
        make_chat_session(chat_ctx, user_id, [("user", "x")])[0] for _ in range(6)
    )
    await _set(db_session, dead, is_compacting=True, compacting_started_at=old)
    await _set(db_session, alive, is_compacting=True, compacting_started_at=old)
    await _set(db_session, young, is_compacting=True, compacting_started_at=local_time() - timedelta(seconds=5))
    await _set(db_session, no_start, is_compacting=True, compacting_started_at=None)
    await _set(
        db_session,
        failing,
        is_compacting=True,
        compacting_started_at=old,
        compact_fail_count=2,
        compact_next_attempt_at=local_time() - timedelta(minutes=1),
    )
    mine = [dead.id, alive.id, young.id, no_start.id, failing.id, idle.id]

    with get_sync_db() as db:
        freed = compact_reaper.free_dead_flags(db, FakeRedis([_key(alive)]), local_time())
    assert freed >= 3  # other chats of the dev database may be stuck too; ours are checked one by one below

    await db_session.commit()
    db_session.expire_all()
    rows = {
        r.id: r
        for r in (
            await db_session.execute(select(DfEngineChatSessions).where(DfEngineChatSessions.id.in_(mine)))
        ).scalars()
    }  # type: ignore
    assert rows[dead.id].is_compacting is False and rows[dead.id].compacting_started_at is None  # no failures: cleared
    assert rows[alive.id].is_compacting is True  # its heartbeat key exists
    assert rows[young.id].is_compacting is True  # inside the grace: it may not have set its key yet
    assert rows[no_start.id].is_compacting is False  # a flag without a start time is freed too
    assert rows[failing.id].is_compacting is False and rows[failing.id].compact_fail_count == 2  # not a failure
    assert rows[failing.id].compacting_started_at is not None  # kept: the chat has failures
    assert rows[idle.id].is_compacting is False


def test_the_reaper_task_reports_what_it_freed(monkeypatch):
    monkeypatch.setattr(compact_reaper, "free_dead_flags", lambda db, redis, now: 2)
    monkeypatch.setattr(compact_reaper, "sync_client", lambda: FakeRedis())
    assert compact_reaper.compact_reaper() == {"freed": 2}
    monkeypatch.setattr(compact_reaper, "free_dead_flags", lambda db, redis, now: 0)
    assert compact_reaper.compact_reaper() == {"freed": 0}


def test_the_reaper_task_frees_nothing_when_redis_cannot_be_checked(monkeypatch):
    def down(db, redis, now):
        raise ConnectionError("redis down")

    monkeypatch.setattr(compact_reaper, "free_dead_flags", down)
    monkeypatch.setattr(compact_reaper, "sync_client", lambda: FakeRedis())
    assert compact_reaper.compact_reaper() == {"freed": 0, "skipped": True}


# ---- dead --------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_last_retry_failing_kills_the_chat_for_good(db_session, new_chat):
    """3 failures lock it, a 4th failed run (the last retry) marks it dead; the count stays 3."""
    started = local_time().replace(microsecond=0)
    for failures, dead in ((1, False), (2, False), (3, False), (3, True)):
        await _set(db_session, new_chat, is_compacting=True, compacting_started_at=started)
        await compact_bubble.release_compacting(db_session, new_chat.id, False, started)
        row = await _row(db_session, new_chat)
        assert (row.compact_fail_count, row.is_dead) == (failures, dead)
        assert row.compacting_started_at == started and row.compact_next_attempt_at == started + timedelta(
            hours=min(failures, 3)
        )


@pytest.mark.asyncio
async def test_a_successful_last_retry_keeps_the_chat_alive(db_session, new_chat):
    await _set(db_session, new_chat, is_compacting=True, compacting_started_at=local_time(), compact_fail_count=0)
    await compact_bubble.release_compacting(db_session, new_chat.id, True, None)
    assert (await _row(db_session, new_chat)).is_dead is False


@pytest.mark.asyncio
async def test_nothing_clears_is_dead_and_a_dead_chat_is_never_claimed(db_session, new_chat):
    await _set(
        db_session,
        new_chat,
        is_dead=True,
        compact_fail_count=3,
        compacting_started_at=local_time(),
        compact_next_attempt_at=local_time() - timedelta(hours=1),
    )  # even with the wait over
    assert (
        await compact_bubble.claim_compacting(db_session, new_chat.id) is None
    )  # PRE, POST and transfer never claim it
    await _set(db_session, new_chat, compact_fail_count=0, compact_next_attempt_at=None)  # a transfer reset the streak
    await compact_bubble.release_compacting(db_session, new_chat.id, None, None)
    assert (await _row(db_session, new_chat)).is_dead is True


@pytest.mark.asyncio
async def test_a_chat_is_marked_dead_only_while_no_compaction_holds_it(db_session, new_chat):
    await _set(db_session, new_chat, is_compacting=True, compacting_started_at=local_time())
    assert await compact_bubble.mark_session_dead(db_session, new_chat.id) is False
    row = await _row(db_session, new_chat)
    assert (row.is_dead, row.is_compacting) == (False, True)
    await compact_bubble.release_compacting(db_session, new_chat.id, True, None)
    assert await compact_bubble.mark_session_dead(db_session, new_chat.id) is True
    row = await _row(db_session, new_chat)
    assert (row.is_dead, row.is_compacting) == (True, False)


@pytest.mark.asyncio
async def test_the_failed_last_retry_marks_dead_and_frees_the_flag_in_one_step(db_session, new_chat):
    await _set(db_session, new_chat, is_compacting=True, compact_fail_count=3, compacting_started_at=local_time())
    await compact_bubble.release_compacting(db_session, new_chat.id, False, local_time())
    row = await _row(db_session, new_chat)
    assert (row.is_dead, row.is_compacting) == (True, False)
