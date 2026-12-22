import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from services import slack_message
from services.rmq.handlers import chunk_compact, compact_bubble, compact_queue
from utils import local_time

STARTED = datetime(2026, 12, 12, 10, 0, 0)


class FakeSession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return None


# ---- progress events -------------------------------------------------------------------------------------------


def _run_chunks(monkeypatch, outcomes):
    """Runs `outcomes` (True = the chunk's summary is written, False = it fails) and returns the pushes in order."""
    pushes, results = [], iter(outcomes)

    async def compact(db, payload, plan, summary, rows, kind):
        if not next(results):
            raise RuntimeError("model down")
        return "s"

    class Db:
        async def rollback(self):
            return None

    monkeypatch.setattr(compact_bubble, "send_compacting_session", lambda *args: pushes.append(args[:3]))
    monkeypatch.setattr(chunk_compact, "send_compacting_session", lambda *args: pushes.append(args[:3]))
    monkeypatch.setattr(chunk_compact, "compact_rows", compact)
    plan = SimpleNamespace(summary=None, chunks=[["r"]] * len(outcomes))
    ok = asyncio.run(chunk_compact.run_chunks(Db(), {"session_id": 1, "session_uid": "u"}, plan, "PRE"))
    return ok, pushes


def test_one_chunk_that_succeeds_pushes_start_then_success(monkeypatch):
    ok, pushes = _run_chunks(monkeypatch, [True])
    assert ok is True and pushes == [("on_progress", "u", 0), ("success", "u", 100)]


def test_one_chunk_that_fails_pushes_start_then_failed(monkeypatch):
    ok, pushes = _run_chunks(monkeypatch, [False])
    assert ok is False and pushes == [("on_progress", "u", 0), ("failed", "u", 100)]


def test_two_chunks_report_half_way_then_the_outcome(monkeypatch):
    _, done = _run_chunks(monkeypatch, [True, True])
    _, broke = _run_chunks(monkeypatch, [True, False])
    assert done == [("on_progress", "u", 0), ("on_progress", "u", 50), ("success", "u", 100)]
    assert broke == [("on_progress", "u", 0), ("on_progress", "u", 50), ("failed", "u", 100)]


def test_four_chunks_where_the_last_fails_report_every_quarter_then_failed(monkeypatch):
    ok, pushes = _run_chunks(monkeypatch, [True, True, True, False])
    assert ok is False
    assert pushes == [
        ("on_progress", "u", 0),
        ("on_progress", "u", 25),
        ("on_progress", "u", 50),
        ("on_progress", "u", 75),
        ("failed", "u", 100),
    ]


# ---- a summary ends the failure streak, in the same commit ------------------------------------------------------


def test_the_summary_commit_resets_the_failure_streak(monkeypatch):
    statements = []

    class Db:
        def add(self, row):
            return None

        async def execute(self, statement):
            statements.append(statement.compile().params)

        async def commit(self):
            return None

        async def run_sync(self, fn):
            return 1

    async def price(db, model):
        return 0

    async def call(**kwargs):
        body = {"choices": [{"message": {"content": {"summary": "s"}}}]}
        return SimpleNamespace(json=lambda: body)

    monkeypatch.setattr(compact_bubble, "prompt_price", price)
    monkeypatch.setattr(compact_bubble, "call_chat_completions", call)
    plan = compact_bubble.CompactPlan(
        summary=None, chunks=[], model={"id": 9, "model_id": "m"}, max_completion_tokens=1
    )
    payload = {"api_key": {"id": 1, "key": "k"}, "user_id": 1, "session_id": 2, "chat_id": 3}
    asyncio.run(
        compact_bubble.compact_rows(Db(), payload, plan, None, [{"id": 5, "role": "user", "content": "x"}], "PRE")
    )
    assert statements[0]["compact_fail_count"] == 0 and statements[0]["compact_next_attempt_at"] is None


# ---- the queue handler ------------------------------------------------------------------------------------------


def _beat(calls):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def beat(session_id):
        calls.append(("beat on", session_id))
        yield
        calls.append(("beat off", session_id))

    return beat


def _queue(monkeypatch, plan=None, run=None, release_returns=False, claim=STARTED):
    """The queue handler with its claim, plan, release and heartbeat replaced; `run` replaces the model run."""
    calls = []

    async def claim_(db, session_id):
        return claim

    async def plan_(db, session_id, up_to, force=False):
        return plan

    async def release(db, session_id, ok, started_at):
        calls.append(("release", ok, started_at))
        return release_returns

    async def alert(db, payload):
        calls.append(("alert", payload["session_id"]))

    monkeypatch.setattr(compact_queue, "claim_compacting", claim_)
    monkeypatch.setattr(compact_queue, "plan_compact", plan_)
    monkeypatch.setattr(compact_queue, "release_compacting", release)

    async def mark_dead(db, session_id):
        calls.append(("dead check", session_id))
        return False

    monkeypatch.setattr(compact_queue, "alert_locked", alert)
    monkeypatch.setattr(compact_queue, "mark_dead_if_full", mark_dead)
    monkeypatch.setattr(compact_queue, "make_session", lambda url: lambda: FakeSession())
    monkeypatch.setattr(chunk_compact, "compacting_heartbeat", _beat(calls))
    if run is not None:
        monkeypatch.setattr(chunk_compact, "run_compact", run)
        monkeypatch.setattr(chunk_compact, "run_chunks", run)
    return calls


def test_a_run_is_covered_by_the_heartbeat_and_released_with_its_start_time(monkeypatch):
    async def run(db, payload, plan, kind):
        return True

    calls = _queue(monkeypatch, plan=SimpleNamespace(chunks=[["r"]]), run=run)
    asyncio.run(compact_queue.compact_if_needed({"session_id": 4, "session_uid": "u", "user_id": 1}, 9, "POST"))
    assert calls == [("beat on", 4), ("beat off", 4), ("release", True, STARTED), ("dead check", 4)]


def test_nothing_to_compact_releases_neutrally_without_a_heartbeat(monkeypatch):
    calls = _queue(monkeypatch, plan=None)
    asyncio.run(compact_queue.compact_if_needed({"session_id": 4, "session_uid": "u", "user_id": 1}, 9, "POST"))
    assert calls == [("release", None, STARTED), ("dead check", 4)]  # the last reply may have landed meanwhile


def test_a_slow_run_is_never_cancelled_whatever_its_type(monkeypatch):
    """PRE, POST and transfer have no time limit of their own: each model call stops at the HTTP caller's timeout."""

    async def slow(db, payload, plan, kind):
        await asyncio.sleep(0.05)
        return True

    for kind in ("PRE", "POST"):
        calls = _queue(monkeypatch, plan=SimpleNamespace(chunks=[["r"]]), run=slow)
        asyncio.run(compact_queue.compact_if_needed({"session_id": 4, "session_uid": "u", "user_id": 1}, 9, kind))
        assert calls[-2] == ("release", True, STARTED)


def test_a_call_that_hits_the_caller_timeout_counts_as_a_failed_run(monkeypatch):
    import httpx

    async def times_out(db, payload, plan, kind):
        raise httpx.ReadTimeout("no answer in 120 seconds")

    calls = _queue(monkeypatch, plan=SimpleNamespace(chunks=[["r"]]), run=times_out)
    asyncio.run(compact_queue.compact_if_needed({"session_id": 4, "session_uid": "u", "user_id": 1}, 9, "PRE"))
    assert calls[-2] == ("release", False, STARTED)  # the run failed: +1 and a wait, or dead on the last retry


def test_run_plan_has_no_time_limit_parameter():
    import inspect

    assert list(inspect.signature(chunk_compact.run_plan).parameters) == ["db", "payload", "plan", "compact_type"]


def test_a_failure_that_uses_up_the_last_retry_raises_the_lock_alert(monkeypatch):
    async def run(db, payload, plan, kind):
        return False

    calls = _queue(monkeypatch, plan=SimpleNamespace(chunks=[["r"]]), run=run, release_returns=True)
    asyncio.run(compact_queue.compact_if_needed({"session_id": 4, "session_uid": "u", "user_id": 1}, 9, "POST"))
    assert calls[-3:] == [("release", False, STARTED), ("alert", 4), ("dead check", 4)]


def test_several_chunks_run_as_a_loop_and_one_chunk_as_a_single_call(monkeypatch):
    ran = []

    async def single(db, payload, plan, kind):
        ran.append("single")
        return True

    async def loop(db, payload, plan, kind):
        ran.append("loop")
        return True

    monkeypatch.setattr(chunk_compact, "run_compact", single)
    monkeypatch.setattr(chunk_compact, "run_chunks", loop)
    monkeypatch.setattr(chunk_compact, "compacting_heartbeat", _beat([]))
    payload = {"session_id": 1}
    asyncio.run(chunk_compact.run_plan(object(), payload, SimpleNamespace(chunks=[1]), "POST"))
    asyncio.run(chunk_compact.run_plan(object(), payload, SimpleNamespace(chunks=[1, 2]), "POST"))
    assert ran == ["single", "loop"]


class _AlertDb:
    def __init__(self, name):
        self.name = name

    async def execute(self, statement):
        name = self.name
        return SimpleNamespace(scalar_one_or_none=lambda: name)


def test_the_lock_alert_names_the_project_and_never_raises(monkeypatch):
    sent = []
    monkeypatch.setattr(compact_queue, "notify_compaction_locked", lambda *args: sent.append(args))
    payload = {"session_id": 4, "session_uid": "u4", "user_id": 7}
    asyncio.run(compact_queue.alert_locked(_AlertDb("Paramount"), payload))
    asyncio.run(compact_queue.alert_locked(_AlertDb(None), payload))  # a project that cannot be found
    assert sent == [("u4", "Paramount", 7), ("u4", "-", 7)]

    class Broken:
        async def execute(self, statement):
            raise RuntimeError("db down")

    asyncio.run(compact_queue.alert_locked(Broken(), payload))  # logged, not raised
    assert len(sent) == 2


def test_a_failing_run_is_logged_and_the_handler_never_raises(monkeypatch):
    def boom(url):
        raise RuntimeError("db down")

    monkeypatch.setattr(compact_queue, "make_session", boom)
    asyncio.run(compact_queue.compact_if_needed({"session_id": 4}, 9, "POST"))


# ---- heartbeat ---------------------------------------------------------------------------------------------------


class FakeRedis:
    def __init__(self, fail_set=False, fail_delete=False):
        self.keys, self.sets, self.fail_set, self.fail_delete = {}, [], fail_set, fail_delete

    async def set(self, key, value, ex=None):
        if self.fail_set:
            raise RuntimeError("redis down")
        self.keys[key] = ex
        self.sets.append(key)

    async def delete(self, key):
        if self.fail_delete:
            raise RuntimeError("redis down")
        self.keys.pop(key, None)


def _heartbeat(monkeypatch, redis, wait=0.05):
    monkeypatch.setattr(compact_bubble, "redis_client", lambda: redis)
    monkeypatch.setattr(compact_bubble, "COMPACT_HEARTBEAT_INTERVAL_SECONDS", 0.01)

    async def go():
        async with compact_bubble.compacting_heartbeat(7):
            await asyncio.sleep(wait)
            seen.append(dict(redis.keys))

    seen = []
    asyncio.run(go())
    return seen


def test_the_heartbeat_keeps_a_key_alive_while_the_run_goes_and_removes_it_after(monkeypatch):
    redis = FakeRedis()
    seen = _heartbeat(monkeypatch, redis)
    assert seen == [{"chat:compacting:7": 30}]  # present during the run, with the 30s lifetime
    assert redis.keys == {} and len(redis.sets) > 1  # removed after, and refreshed more than once


def test_a_redis_error_never_stops_the_run(monkeypatch):
    redis = FakeRedis(fail_set=True, fail_delete=True)
    assert _heartbeat(monkeypatch, redis) == [{}]  # the run completed; nothing could be written or removed


# ---- slack -------------------------------------------------------------------------------------------------------


def _slack(monkeypatch, login_error=False, send_error=False, crash=False, configured=True):
    monkeypatch.setattr(slack_message, "LOGIN_URL", "http://x/api" if configured else "")
    monkeypatch.setattr(slack_message, "ERP_EMAIL", "a@b.c")
    monkeypatch.setattr(slack_message, "ERP_PASSWORD", "pw")
    login = MagicMock(is_error=login_error, status_code=401)
    login.json.return_value = {"data": {"access_token": "tok"}}
    sent = MagicMock(is_error=send_error, status_code=500, text="nope")
    caller = MagicMock()
    caller.call_sync.side_effect = [login, sent]
    if crash:
        monkeypatch.setattr(slack_message, "APICaller", lambda **_: (_ for _ in ()).throw(RuntimeError("x")))
    else:
        monkeypatch.setattr(slack_message, "APICaller", lambda **_: caller)
    return caller


def test_a_slack_message_logs_in_then_sends_the_title_sections_and_context(monkeypatch):
    caller = _slack(monkeypatch)
    slack_message.send_slack_message("Title", ["one", "x" * 600], ["ctx"])
    (_, login_path, *_), _ = caller.call_sync.call_args_list[0]
    (_, send_path, *_), kw = caller.call_sync.call_args_list[1]
    assert (login_path, send_path) == ("/auth/login", "/system-slack/send-message")
    assert kw["headers"]["Authorization"] == "Bearer tok"
    body = json.loads(kw["content"])
    assert body["title"] == body["messageTitle"] == "Title"
    assert [b["message"] for b in body["sectionBlock"]] == ["one", "x" * 500]  # a section is cut at 500 characters
    assert body["contextBlock"] == [{"message": "ctx", "type": "mrkdwn"}]
    caller.sync_client.close.assert_called_once()


def test_a_slack_message_without_context_sends_an_empty_context(monkeypatch):
    caller = _slack(monkeypatch)
    slack_message.send_slack_message("T", ["s"])
    assert json.loads(caller.call_sync.call_args_list[1][1]["content"])["contextBlock"] == []


def test_slack_failures_are_only_logged(monkeypatch):
    for kwargs in ({"configured": False}, {"login_error": True}, {"send_error": True}, {"crash": True}):
        _slack(monkeypatch, **kwargs)
        slack_message.send_slack_message("T", ["s"])  # never raises


def test_the_lock_alert_says_which_chat_project_and_user(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        slack_message,
        "send_slack_message",
        lambda title, sections, context: seen.update(title=title, sections=sections, context=context),
    )
    slack_message.notify_compaction_locked("s-uid", "Paramount", 68)
    assert "locked" in seen["title"].lower()
    assert "s-uid" in seen["sections"][0] and "Paramount" in seen["sections"][0] and "68" in seen["sections"][0]
    assert seen["context"]


# ---- an external call that gets no answer is logged too ---------------------------------------------------------


def _unanswered(monkeypatch, exc, log_fails=False):
    """Runs a logged OpenRouter call whose request raises `exc`; returns the rows that were saved."""
    import httpx
    from services import api_caller

    saved = []

    class Db:
        def add(self, row):
            saved.append(row)

    async def get_db():
        if log_fails:
            raise RuntimeError("db down")
        yield Db()

    async def employee(**kwargs):
        return SimpleNamespace(nickname="Dina")

    async def request(*args, **kwargs):
        raise exc

    caller = api_caller.APICaller(base_url="https://openrouter.test/api")
    monkeypatch.setattr(api_caller, "get_db", get_db)
    monkeypatch.setattr(api_caller, "query", employee)
    monkeypatch.setattr(caller, "call", request)
    with __import__("pytest").raises(type(exc)):
        asyncio.run(
            caller.openrouter(
                "POST", "/chat/completions", user_id=1, headers={"Authorization": "Bearer k"}, json={"a": 1}
            )
        )
    return saved


def test_a_call_that_times_out_is_logged_with_its_error_and_still_raises(monkeypatch):
    import httpx

    [row] = _unanswered(monkeypatch, httpx.ReadTimeout("slow"))
    assert (
        row.response_status_code == 504
        and row.response_headers == {}
        and row.name == "Dina"
        and row.type == "openrouter"
    )
    assert row.response_body == {"error": {"message": row.error_message, "code": 504, "synthetic": True}}
    assert (
        row.error_message.startswith("ReadTimeout") and row.endpoint == "https://openrouter.test/api/chat/completions"
    )
    assert row.request_headers["Authorization"] == "Bearer ***" and row.request_payload == {"a": 1}


def test_a_cancelled_call_is_logged_as_cancelled_and_stays_cancelled(monkeypatch):
    [row] = _unanswered(monkeypatch, asyncio.CancelledError())
    assert row.error_message == "cancelled" and row.response_status_code == 499
    assert row.response_body["error"] == {"message": "cancelled", "code": 499, "synthetic": True}


def test_a_failing_log_never_hides_the_original_error(monkeypatch):
    import httpx

    assert _unanswered(monkeypatch, httpx.ConnectError("refused"), log_fails=True) == []


def test_any_other_transport_error_is_logged_as_502(monkeypatch):
    import httpx

    [row] = _unanswered(monkeypatch, httpx.ConnectError("refused"))
    assert row.response_status_code == 502 and row.response_body["error"]["synthetic"] is True
