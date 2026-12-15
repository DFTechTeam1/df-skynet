from typing import Any
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from error import AuthorizationError, DataValidationError
from log import logging
from middlewares.lang import current_lang
from services.chat_project_access import ProjectChatAccess, load_admin_settings
from services.compacting import check_transfer_allowed, is_locked
from services.mysql.model import DfEngineChatAssistants, DfEngineChatSessions
from services.repository.admin_settings import AdminSettingRepository
from services.repository.chat_sessions import ChatSessionRepository
from services.rmq.publisher import publish_message
from static.variables.chat_assistant import COMPACT_QUEUE_NAME, COMPACT_TRANSFER
from utils import local_time


class TransferKnowledgeService:
    """The request side of transfer knowledge: checks that the chat may be transferred and that its project may still
    spend, then queues the work. Nothing is created here; the compact consumer summarises the chat, creates the new
    session and tells the FE (see `services/rmq/handlers/transfer_knowledge.py`)."""

    def __init__(self, db: AsyncSession, user_id: int, session_uid: UUID) -> None:
        self.db = db
        self.user_id = user_id
        self.session_uid = session_uid
        self.log_prefix = f"[chat-assistant:transfer] user={user_id} session={session_uid}"
        self.chat_session_repo = ChatSessionRepository(db)
        self.admin_repo = AdminSettingRepository(db)

    async def run(self) -> None:
        session = await self._load_session()
        settings = await self._load_settings()
        self._check_transferable(session, settings["chat_assistant_settings"])
        access = await ProjectChatAccess(self.db, self.user_id, self.log_prefix).resolve(
            session["project_id"], settings.get("project_class_limitations")
        )
        await publish_message(
            {
                "compact_type": COMPACT_TRANSFER,
                "lang": current_lang.get(),
                "user_id": self.user_id,
                "api_key": {"id": access.api_key["id"], "key": access.api_key["key"]},
                "model": None,  # the compaction picks its own model
                "session_id": session["id"],
                "session_uid": str(self.session_uid),
                "up_to_row_id": max(row["id"] for row in session["chat_assistants"]),
                "chat_id": max(row["id"] for row in session["chat_assistants"]),  # what a summary row says triggered it
            },
            COMPACT_QUEUE_NAME,
        )

    async def _load_session(self) -> dict[str, Any]:
        """The chat with the ids and statuses of its rows, once it is known to belong to the caller. An archived chat can
        still be transferred."""
        session = await self.chat_session_repo.get_chat_session(
            columns=(DfEngineChatSessions,),
            options=(
                load_only(
                    DfEngineChatSessions.id,  # type: ignore
                    DfEngineChatSessions.created_by,  # type: ignore
                    DfEngineChatSessions.project_id,  # type: ignore
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                ),
                selectinload(DfEngineChatSessions.chat_assistants).options(  # type: ignore
                    load_only(
                        DfEngineChatAssistants.id,  # type: ignore
                        DfEngineChatAssistants.role,  # type: ignore
                        DfEngineChatAssistants.status_code,  # type: ignore
                    ),
                ),
            ),
            filters=(DfEngineChatSessions.uid == str(self.session_uid),),
            context={"uid": str(self.session_uid)},
        )
        if session["created_by"] != self.user_id:  # type: ignore
            logging.warning(f"{self.log_prefix} not the creator (owner={session['created_by']})")
            raise AuthorizationError(message="chat_assistant_not_owner")
        return session

    async def _load_settings(self) -> dict[str, Any]:
        settings = await load_admin_settings(
            self.admin_repo, ["chat_assistant_settings", "project_class_limitations"], raise_if_null=False
        )
        if not settings.get("chat_assistant_settings"):
            logging.warning(f"{self.log_prefix} chat_assistant_settings is not configured in admin settings")
            raise DataValidationError(message="chat_assistant_settings_not_configured")
        return settings

    def _check_transferable(self, session: dict[str, Any], chat_assistant_settings: dict[str, Any]) -> None:
        """Only a chat that cannot go on can be transferred: full, or locked by failed compactions; and not while a
        compaction is running."""
        total_success = sum(
            1
            for row in session["chat_assistants"]
            if row["role"] in ("user", "assistant") and (row["status_code"] or 200) == 200
        )
        check_transfer_allowed(
            total_success=total_success,
            max_messages=chat_assistant_settings["max_chat_messages"],
            locked=is_locked(session["compact_fail_count"], session["compact_next_attempt_at"], local_time()),
            is_compacting=bool(session["is_compacting"]),
        )
