from typing import Optional
from httpx import Timeout
from apps.secret import ERP_EMAIL, ERP_PASSWORD, LOGIN_URL
from log import logging
from services.api_caller import APICaller


def send_slack_message(
    title: str, sections: list[str], context: Optional[list[str]] = None, section_limit: int = 500
) -> None:
    """Best-effort Slack message through the ERP backend. Pass the title, one markdown text per section block and
    optionally one per context line; nothing else is hard-coded here. Never raises (the caller's work must not depend
    on Slack).
    ponytail: the login and send flow mirrors `slack_notifier.notify_udin_upload_failed` on purpose, that function is
    left untouched; fold the two together when the uploader is next changed."""
    if not (LOGIN_URL and ERP_EMAIL and ERP_PASSWORD):
        logging.warning("slack message skipped, LOGIN_URL / ERP_EMAIL / ERP_PASSWORD not set")
        return
    try:
        caller = APICaller(base_url=LOGIN_URL, timeout=Timeout(10))  # type: ignore[arg-type]
        try:
            login = caller.call_sync(
                "POST",
                "/auth/login",
                json={"email": ERP_EMAIL, "password": ERP_PASSWORD, "remember_me": False},
                headers={"Accept": "application/json"},
                raise_for_status=False,
            )
            if login.is_error:
                logging.warning(f"slack message login failed {login.status_code}")
                return
            token = login.json()["data"]["access_token"]
            res = caller.call_sync(
                "POST",
                "/system-slack/send-message",
                json={
                    "messageTitle": title,
                    "title": title,
                    "sectionBlock": [{"message": text[:section_limit], "type": "mrkdwn"} for text in sections],
                    "contextBlock": [{"message": text, "type": "mrkdwn"} for text in context or []],
                },
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                raise_for_status=False,
            )
            if res.is_error:
                logging.warning(f"slack message failed {res.status_code}: {res.text[:200]}")
        finally:
            caller.sync_client.close()
    except Exception:
        logging.exception(f"slack message crashed title={title}")


def notify_compaction_locked(session_uid: str, project_name: str, user_id: int) -> None:
    """A chat used up its compaction retries and is locked until transfer knowledge or a new session."""
    send_slack_message(
        title="Chat locked - compaction failed 3 times",
        sections=[
            f"*Session:* {session_uid}\n*Project:* {project_name}\n*User:* {user_id}",
            "The chat summary could not be written 3 times in a row. The chat is locked for 3 hours; the user can "
            "transfer knowledge or start a new session.",
        ],
        context=["df-engine • chat compaction"],
    )
