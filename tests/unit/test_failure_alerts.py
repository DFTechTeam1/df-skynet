from contextlib import contextmanager
from unittest.mock import MagicMock
from services import slack_message


def _capture(monkeypatch, row):
    seen = {}
    monkeypatch.setattr(slack_message, "send_slack_message", lambda **kw: seen.update(kw))
    db = MagicMock()
    db.execute.return_value.mappings.return_value.first.return_value = row
    db.execute.return_value.mappings.return_value.one.return_value = row

    @contextmanager
    def fake_db():
        yield db

    monkeypatch.setattr(slack_message, "get_sync_db", fake_db)
    return seen


def test_generation_alert_names_area_kind_and_where(monkeypatch):
    seen = _capture(
        monkeypatch,
        dict(
            uid="g-uid",
            kind="image_edit",
            prompt="word " * 400,
            project="Paramount",
            task="Poster",
            song=None,
            user="Zola",
        ),
    )
    slack_message.notify_generation_failed(1, "boom", "openrouter", 502, "df_engine.image_generation")
    assert seen["title"] == "❌ Generation failed - Image edit"
    assert "Paramount" in seen["sections"][0] and "Poster" in seen["sections"][0]
    assert "Song" not in seen["sections"][0]  # empty values are left out
    assert seen["sections"][1].startswith("*Prompt:*") and seen["sections"][1].endswith("…")
    assert len(seen["sections"][1].split("> ")[1]) == 1501  # 1500 characters plus the ellipsis
    assert seen["section_limit"] >= 1600  # the prompt block is not cut by the sender
    assert "[openrouter 502] boom" in seen["sections"][2]


def test_generation_reason_is_cut(monkeypatch):
    seen = _capture(
        monkeypatch, dict(uid="g", kind="video", prompt="a prompt", project="P", task="T", song=None, user="U")
    )
    slack_message.notify_generation_failed(1, "x" * 900, "system", None)
    assert len(seen["sections"][-1]) < 420


def test_udin_failures_are_left_to_their_own_alert(monkeypatch):
    seen = _capture(
        monkeypatch, dict(uid="g", kind="image", prompt="a prompt", project="P", task="T", song=None, user="U")
    )
    slack_message.notify_generation_failed(1, "boom", "udin", 500)
    assert seen == {}


def test_chat_alert_has_its_own_area_and_session(monkeypatch):
    seen = _capture(monkeypatch, dict(project="Paramount", topic="My topic", user="Zola", prompt="hello there"))
    slack_message.notify_chat_failed(
        {"session_id": 1, "session_uid": "s-uid", "user_id": 2, "chat_id": 3}, RuntimeError("down")
    )
    assert seen["title"] == "❌ Chat Assistant failed - message"
    assert "*Session UID:* s-uid" in seen["sections"][0] and "*Session name:* My topic" in seen["sections"][0]
    assert seen["sections"][1] == "*Prompt:*\n> hello there" and "down" in seen["sections"][2]


def test_alerts_never_raise(monkeypatch):
    monkeypatch.setattr(slack_message, "get_sync_db", lambda: (_ for _ in ()).throw(RuntimeError("db")))
    slack_message.notify_generation_failed(1, "m", "system", None)
    slack_message.notify_chat_failed(
        {"session_id": 1, "session_uid": "s", "user_id": 2, "chat_id": 3}, RuntimeError("x")
    )
