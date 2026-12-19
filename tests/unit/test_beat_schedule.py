from services.celery_app import BEAT_SCHEDULE, TASK_ROUTES, celery_app


def test_every_beat_task_is_registered_and_routed():
    import services.tasks.chat_reaper, services.tasks.generation_reaper, services.tasks.search_sync  # noqa: F401, E401
    import services.tasks.compact_reaper, services.tasks.udin_sweep, services.tasks.token_heartbeat  # noqa: F401, E401

    for entry in BEAT_SCHEDULE.values():
        assert entry["task"] in celery_app.tasks
        assert entry["task"] in TASK_ROUTES


def test_the_token_heartbeat_broadcasts_every_30_minutes(monkeypatch):
    from services.tasks import token_heartbeat

    calls = []
    monkeypatch.setattr(token_heartbeat, "broadcast_token", lambda: calls.append(1))
    token_heartbeat.token_heartbeat()
    assert calls == [1]
    assert BEAT_SCHEDULE["token-heartbeat-every-30-minutes"]["schedule"] == 1800.0
