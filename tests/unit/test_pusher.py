from uuid import uuid4
from pusher.util import validate_channel
import services.pusher as pusher

CHANNEL = "user-generation-project-proj-uid-task-task-uid"


def _stub(monkeypatch):
    calls = []
    monkeypatch.setattr(pusher, "get_pusher", lambda: type("Stub", (), {"trigger": lambda self, *a: calls.append(a)})())
    return calls


def test_failed_status_sends_task_channel_payload_and_token_update(monkeypatch):
    calls = _stub(monkeypatch)
    monkeypatch.setattr(pusher, "_remain", lambda: 6.52)
    pusher.broadcast_generation_status("proj-uid", "task-uid", 7, "abc-uid", "failed", error="boom")
    assert calls == [
        (CHANNEL, "generation-status", {"s": "failed", "e": "boom", "gid": "abc-uid", "u": 7}),
        ("remaining-token", "token-update", {"remain": 6.52}),
    ]


def test_non_final_status_skips_token_update(monkeypatch):
    calls = _stub(monkeypatch)
    pusher.broadcast_generation_status("proj-uid", "task-uid", 7, "abc-uid", "processing")
    assert [c[1] for c in calls] == ["generation-status"]


def test_broadcast_swallows_errors(monkeypatch):
    def boom():
        raise RuntimeError("pusher down")

    monkeypatch.setattr(pusher, "get_pusher", boom)
    pusher.broadcast_generation_status("proj-uid", "task-uid", 7, "uid", "success")  # must not raise


class _Db:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _patch_db(monkeypatch, live, stored):
    monkeypatch.setattr(pusher, "get_sync_db", lambda: _Db())

    def refresh(_db):
        if isinstance(live, Exception):
            raise live
        return live

    monkeypatch.setattr(pusher, "refresh_credits_sync", refresh)
    monkeypatch.setattr(pusher, "get_stored_credits_sync", lambda _db: stored)


def test_remain_rounds_and_falls_back(monkeypatch):
    _patch_db(monkeypatch, {"total_credits": 10, "total_usage": 3.4812}, None)
    assert pusher._remain() == 6.52
    _patch_db(monkeypatch, RuntimeError("down"), {"total_credits": 50, "total_usage": 20})
    assert pusher._remain() == 30
    _patch_db(monkeypatch, None, None)
    assert pusher._remain() == 0


def test_send_chat_assistant_uses_session_channel_and_chat_uid(monkeypatch):
    calls = _stub(monkeypatch)
    monkeypatch.setattr(pusher, "_remain", lambda: 1)
    pusher.send_chat_assistant("success", "sess-uid", "chat-uid")
    assert calls[0] == ("chat-sessions-sess-uid", "chat-response", {"s": "success", "cid": "chat-uid"})
    validate_channel(calls[0][0])  # the real Pusher client rejects names with characters like ":"
    validate_channel(f"chat-sessions-{uuid4()}")
    assert len(calls) == 1  # the token update is left to the 30-minute token heartbeat


def test_send_chat_assistant_swallows_errors(monkeypatch):
    def boom():
        raise RuntimeError("pusher down")

    monkeypatch.setattr(pusher, "get_pusher", boom)
    monkeypatch.setattr(pusher, "broadcast_token", lambda: None)
    pusher.send_chat_assistant("failed", "sess-uid", "chat-uid")  # must not raise


def test_chat_insertion_sends_its_own_event_with_only_the_user_chat_uid(monkeypatch):
    calls = _stub(monkeypatch)
    pusher.send_chat_insertion("success", "sess-uid", "user-chat-uid")
    pusher.send_chat_insertion("failed", "sess-uid")
    assert calls == [
        ("chat-sessions-sess-uid", "chat-insertion", {"s": "success", "cid": "user-chat-uid"}),
        ("chat-sessions-sess-uid", "chat-insertion", {"s": "failed", "cid": None}),
    ]  # no token update: nothing was spent yet


def test_chat_insertion_swallows_errors(monkeypatch):
    def boom():
        raise RuntimeError("pusher down")

    monkeypatch.setattr(pusher, "get_pusher", boom)
    pusher.send_chat_insertion("failed", "sess-uid")  # must not raise


def test_new_session_goes_out_on_the_channel_of_the_chat_the_user_is_looking_at(monkeypatch):
    calls = _stub(monkeypatch)
    pusher.send_new_session("old-uid", "new-uid")
    assert calls == [("chat-sessions-old-uid", "new-session", {"uid": "new-uid"})]
    validate_channel(calls[0][0])


def test_a_failed_transfer_goes_out_on_the_users_own_channel_with_the_reason(monkeypatch):
    calls = _stub(monkeypatch)
    pusher.send_new_session_error(68, "Please try again")
    assert calls == [("chat-assistant-68", "new-session", {"error": "Please try again"})]
    validate_channel(calls[0][0])


def test_the_new_session_events_swallow_errors(monkeypatch):
    def boom():
        raise RuntimeError("pusher down")

    monkeypatch.setattr(pusher, "get_pusher", boom)
    pusher.send_new_session("old-uid", "new-uid")  # must not raise
    pusher.send_new_session_error(68, "x")  # must not raise
