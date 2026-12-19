"""Fires every failure alert once so you can see them in Slack. Nothing is changed in the database: it only reads the
newest chat session and the newest generation of each kind, and calls the same notify_* functions the workers call.
Run:  docker exec erp_dev-engine-worker-chat-1 python script/trigger_failure_alerts.py
To add a case, add one line to CHAT_CASES or GENERATION_CASES."""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))
from sqlalchemy import select
from services.mysql import get_sync_db
from services.mysql.model import DfEngineChatAssistants, DfEngineChatSessions, DfEngineGenerations
from services.slack_message import notify_chat_failed, notify_generation_failed

# (subtitle, reason): the same subtitles the workers use
CHAT_CASES = [
    (
        "blocked by guardrail",
        "[TEST] Your message was blocked because it appears to try to override the system's instructions.",
    ),
    ("model error", "[TEST] Cannot fetch content from the provided URL. The URL could not be found."),
    ("message", "[TEST] chat message gave up after all retries: ConnectionError"),
    ("message", "[TEST] could not queue the message: RabbitMQ is down"),
]

# (generation kind, source, status code, celery task name, message)
GENERATION_CASES = [
    ("image", "openrouter", 502, "df_engine.image_generation", "[TEST] openrouter returned no images"),
    ("image_edit", "openrouter", 524, "df_engine.image_generation", "[TEST] HTTP 524 (non-JSON error page)"),
    ("video", "openrouter", 500, "df_engine.video_generation", "[TEST] video job failed upstream"),
    ("image", "system", 504, "", "[TEST] Generation timed out: no queue activity for 0:15:00"),
    (
        "image",
        "udin",
        500,
        "df_engine.udin_uploader",
        "[TEST] udin upload failed (expected: NO alert here, it has its own)",
    ),
]


def main() -> None:
    with get_sync_db() as db:
        session = db.execute(
            select(DfEngineChatSessions.id, DfEngineChatSessions.uid, DfEngineChatSessions.created_by)
            .order_by(DfEngineChatSessions.id.desc())
            .limit(1)
        ).first()
        generation_ids = {
            kind: db.execute(
                select(DfEngineGenerations.id)
                .where(DfEngineGenerations.kind == kind)  # type: ignore
                .order_by(DfEngineGenerations.id.desc())
                .limit(1)
            ).scalar()
            for kind in {case[0] for case in GENERATION_CASES}
        }
        chat_id = (
            db.execute(
                select(DfEngineChatAssistants.id)
                .where(DfEngineChatAssistants.session_id == session.id, DfEngineChatAssistants.role == "user")  # type: ignore
                .order_by(DfEngineChatAssistants.id.desc())
                .limit(1)
            ).scalar()
            if session
            else None
        )

    if session:
        payload = {
            "session_id": session.id,
            "session_uid": session.uid,
            "user_id": session.created_by,
            "chat_id": chat_id,
        }
        for subtitle, reason in CHAT_CASES:
            print(f"chat       | {subtitle}")
            notify_chat_failed(payload, reason, subtitle)
    else:
        print("no chat session found, chat cases skipped")

    for kind, source, status_code, task_name, message in GENERATION_CASES:
        if generation_ids[kind] is None:
            print(f"generation | {kind}: no generation of this kind found, skipped")
            continue
        print(f"generation | {kind} | {source} {status_code}")
        notify_generation_failed(generation_ids[kind], message, source, status_code, task_name)


if __name__ == "__main__":
    main()
