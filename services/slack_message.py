import hashlib
import hmac
import json
import time
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from httpx import Timeout
from sqlalchemy import select
from apps.secret import ERP_EMAIL, ERP_PASSWORD, INTERNAL_SERVICE_SECRET, LOGIN_URL
from log import logging
from services.api_caller import APICaller
from services.mysql import get_sync_db
from services.mysql.model import (
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineGenerations,
    Employees,
    ProjectSongLists,
    ProjectTasks,
    Projects,
)

Area = Literal["Generation", "Chat Assistant"]

PROMPT_SAMPLE = 200  # characters of the user's text shown in a chat alert
GENERATION_PROMPT_LIMIT = 200  # characters of a generation's prompt shown in an alert, then "..."
GENERATION_KIND_LABELS = {"image": "Image", "image_edit": "Image edit", "video": "Video"}


SLACK_PATH = "/system-slack/send-message"


def signed_headers(body: str) -> dict[str, str]:
    """HMAC headers the backend's `internal.service` middleware wants ("{METHOD}\\n{PATH}\\n{BODY}\\n{TIMESTAMP}").
    It signs PHP-minified JSON, which escapes "/" as "\\/", so the body is signed that way. Empty without a secret,
    which is fine for a backend that still takes the bearer token alone (staging)."""
    if not INTERNAL_SERVICE_SECRET:
        return {}
    timestamp = str(int(time.time()))
    path = urlparse(f"{LOGIN_URL.rstrip('/')}{SLACK_PATH}").path.lstrip("/")
    signing = "\n".join(["POST", path, body.replace("/", "\\/"), timestamp])
    signature = hmac.new(INTERNAL_SERVICE_SECRET.encode(), signing.encode(), hashlib.sha256).hexdigest()
    return {"X-Service-Name": "df-engine", "X-Timestamp": timestamp, "X-Signature": signature}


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
            body = json.dumps(
                {
                    "messageTitle": title,
                    "title": title,
                    "sectionBlock": [{"message": text[:section_limit], "type": "mrkdwn"} for text in sections],
                    "contextBlock": [{"message": text, "type": "mrkdwn"} for text in context or []],
                },
                separators=(",", ":"),
            )
            res = caller.call_sync(
                "POST",
                SLACK_PATH,
                content=body,  # the exact bytes that were signed
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    **signed_headers(body),
                },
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


def _failure_alert(
    area: Area,
    subtitle: str,
    where: dict[str, Any],
    reason: str,
    footer: str,
    prompt: str,
    prompt_limit: int = PROMPT_SAMPLE,
) -> None:
    """One failure alert shape for every area: the title names the area, `where` lists the places it happened in
    (empty values are left out), `prompt` is the user's text (the generation's prompt, or the chat message), shown in
    its own block cut at `prompt_limit` characters. `reason` says why."""
    place = "\n".join(f"*{label}:* {value}" for label, value in where.items() if value)
    sample = " ".join(prompt.split())
    sections = [
        place,
        f"*Prompt:*\n> {sample[:prompt_limit]}{'...' if len(sample) > prompt_limit else ''}",
        f"*Reason:* {reason[:400]}",
    ]
    send_slack_message(
        title=f"❌ {area} failed - {subtitle}",
        sections=sections,
        context=[f"df-engine • {footer}"],
        section_limit=2000,  # the default 500 would cut the prompt block
    )


def notify_generation_failed(
    generation_id: int, message: str, source: str, status_code: Optional[int], task_name: str = ""
) -> None:
    """A generation (image, image edit or video) ran out of retries. Where = project -> task (or song).
    Never raises. Udin upload failures have their own alert, so they are skipped here."""
    if source == "udin":
        return
    try:
        with get_sync_db() as db:
            row = (
                db.execute(
                    select(
                        DfEngineGenerations.uid.label("uid"),
                        DfEngineGenerations.kind.label("kind"),
                        DfEngineGenerations.raw_prompt.label("prompt"),
                        Projects.name.label("project"),
                        ProjectTasks.name.label("task"),
                        ProjectSongLists.name.label("song"),
                        Employees.nickname.label("user"),
                    )
                    .outerjoin(Projects, Projects.id == DfEngineGenerations.project_id)  # type: ignore
                    .outerjoin(ProjectTasks, ProjectTasks.id == DfEngineGenerations.task_id)  # type: ignore
                    .outerjoin(ProjectSongLists, ProjectSongLists.id == DfEngineGenerations.song_id)  # type: ignore
                    .outerjoin(Employees, Employees.user_id == DfEngineGenerations.created_by)  # type: ignore
                    .where(DfEngineGenerations.id == generation_id)  # type: ignore
                )
                .mappings()
                .first()
            )
        if row is None:
            return
        _failure_alert(
            "Generation",
            GENERATION_KIND_LABELS.get(str(row["kind"]), str(row["kind"])),
            {
                "Project": row["project"],
                "Task": row["task"],
                "Song": row["song"],
                "User": row["user"],
                "Generation": row["uid"],
            },
            f"[{source}{f' {status_code}' if status_code else ''}] {message}",
            f"generation {task_name}".strip(),
            row["prompt"],
            prompt_limit=GENERATION_PROMPT_LIMIT,
        )
    except Exception:
        logging.exception(f"generation failure alert crashed generation_id={generation_id}")


def notify_chat_failed(payload: dict[str, Any], reason: "str | BaseException", subtitle: str = "message") -> None:
    """A chat message failed: out of retries, could not be queued, blocked by the guardrail, or the model returned an
    error. Where = project -> session. Never raises. `payload` is the chat queue message: it needs `session_id`,
    `session_uid` and `user_id`. `subtitle` says which kind of failure it was."""
    try:
        with get_sync_db() as db:
            row = (
                db.execute(
                    select(
                        Projects.name.label("project"),
                        DfEngineChatSessions.topic.label("topic"),
                        select(DfEngineChatAssistants.content)
                        .where(DfEngineChatAssistants.id == payload["chat_id"])  # type: ignore
                        .scalar_subquery()
                        .label("prompt"),
                        select(Employees.nickname)
                        .where(Employees.user_id == payload["user_id"])
                        .scalar_subquery()
                        .label("user"),  # type: ignore
                    )
                    .join(Projects, Projects.id == DfEngineChatSessions.project_id)  # type: ignore
                    .where(DfEngineChatSessions.id == payload["session_id"])  # type: ignore
                )
                .mappings()
                .one()
            )
        _failure_alert(
            "Chat Assistant",
            subtitle,
            {
                "Project": row["project"],
                "Session UID": payload["session_uid"],
                "Session name": row["topic"],
                "User": row["user"],
            },
            reason if isinstance(reason, str) else str(reason) or type(reason).__name__,
            "chat assistant",
            row["prompt"],
        )
    except Exception:
        logging.exception(f"chat failure alert crashed session_id={payload.get('session_id')}")
