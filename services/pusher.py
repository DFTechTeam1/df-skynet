from functools import lru_cache
from typing import Optional, Literal
from pusher import Pusher
from apps.secret import PUSHER_APP_CLUSTER, PUSHER_APP_ID, PUSHER_APP_KEY, PUSHER_APP_SECRET
from log import logging
from services.mysql import get_sync_db
from services.openrouter_credits import get_stored_credits_sync, refresh_credits_sync
from utils.formatter import format_credit_amount


@lru_cache
def get_pusher() -> Pusher:
    return Pusher(
        app_id=PUSHER_APP_ID,
        key=PUSHER_APP_KEY,
        secret=PUSHER_APP_SECRET,
        cluster=PUSHER_APP_CLUSTER,
        ssl=True,
    )


def _remain() -> int | float:
    """Remaining OpenRouter credit (total_credits - total_usage): live fetch, stored row as fallback, else 0."""
    try:
        with get_sync_db() as db:
            credits = None
            try:
                credits = refresh_credits_sync(db)
            except Exception:
                logging.exception("pusher: live openrouter credits fetch failed, using stored")
            credits = credits or get_stored_credits_sync(db) or {}
        return format_credit_amount(credits.get("total_credits", 0) - credits.get("total_usage", 0))
    except Exception:
        logging.exception("pusher: failed to resolve remaining credits")
        return 0


def broadcast_token() -> None:
    try:
        get_pusher().trigger("remaining-token", "token-update", {"remain": _remain()})
    except Exception:
        logging.exception("pusher token broadcast failed")


def broadcast_generation_status(
    project_uid: str, task_uid: str, user_id: int, gid: str, status: str, error: Optional[str] = None
) -> None:
    try:
        get_pusher().trigger(
            f"user-generation-project-{project_uid}-task-{task_uid}",
            "generation-status",
            {"s": status, "e": error, "gid": gid, "u": user_id},
        )
    except Exception:
        logging.exception(f"pusher broadcast failed user_id={user_id} gid={gid} status={status}")
    if status in ("success", "failed"):
        broadcast_token()


def send_chat_assistant(status: Literal["success", "failed"], session_uid: str, chat_uid: Optional[str] = None) -> None:
    try:
        get_pusher().trigger(f"chat-sessions-{session_uid}", "chat-response", {"s": status, "cid": chat_uid})
    except Exception:
        logging.exception(f"pusher chat broadcast failed session_uid={session_uid} chat_uid={chat_uid}")


def send_max_conversation_reached(session_uid: str, reached: bool = True) -> None:
    """Tells the FE whether the chat holds `max_chat_messages` messages: `reached` true means it can only continue via
    transfer knowledge, false (the admin raised the limit) means it can be continued again."""
    try:
        get_pusher().trigger(f"chat-sessions-{session_uid}", "max-conversation-reached", {"reached": reached})
    except Exception:
        logging.exception(f"pusher max conversation failed session_uid={session_uid}")


def send_compacting_session(
    status: Literal["on_progress", "success", "failed"], session_uid: str, progress: int = 0
) -> None:
    try:
        get_pusher().trigger(
            f"chat-sessions-{session_uid}", "compacting-session", {"status": status, "progress": progress}
        )
    except Exception:
        logging.exception(f"pusher compacting session failed session_uid={session_uid} progress={progress}")

    if status in ("success", "failed"):
        broadcast_token()


def send_chat_insertion(status: Literal["success", "failed"], session_uid: str, chat_uid: Optional[str] = None) -> None:
    try:
        get_pusher().trigger(f"chat-sessions-{session_uid}", "chat-insertion", {"s": status, "cid": chat_uid})
    except Exception:
        logging.exception(f"pusher chat insertion failed session_uid={session_uid} chat_uid={chat_uid}")


def send_new_session(session_uid: str, new_session_uid: str) -> None:
    """Transfer knowledge is done: tells the FE, on the channel of the chat it came from, which new session to open."""
    try:
        get_pusher().trigger(f"chat-sessions-{session_uid}", "new-session", {"uid": new_session_uid})
    except Exception:
        logging.exception(f"pusher new session failed session_uid={session_uid} new_session_uid={new_session_uid}")


def send_new_session_error(user_id: int, message: str) -> None:
    """Transfer knowledge failed: tells the FE why, on the user's own channel (no new session exists to point at)."""
    try:
        get_pusher().trigger(f"chat-assistant-{user_id}", "new-session", {"error": message})
    except Exception:
        logging.exception(f"pusher new session error failed user_id={user_id}")
