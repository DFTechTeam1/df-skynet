from typing import Any, Optional
from sqlalchemy import and_, case, distinct, exists, func, select
from services.mysql.model import DfEngineAttachments, DfEngineChatAssistants, DfEngineChatReferences
from services.repository.base import BaseRepository
from sqlalchemy.orm import aliased


class ChatAssistantRepository(BaseRepository):
    async def get_chat_assistant(
        self,
        filters: Optional[tuple[Any, ...]] = None,
        columns: Optional[tuple[Any, ...]] = None,
        options: Optional[tuple[Any, ...]] = None,
        joins: Optional[tuple[Any, ...]] = None,
        raise_if_null: bool = True,
        context: Optional[dict[str, Any]] = None,
        fetch_one: bool = True,
        limit: Optional[int] = None,
        group_by: Optional[tuple[Any, ...]] = None,
        having: Optional[tuple[Any, ...]] = None,
        order_by: Optional[tuple[Any, ...]] = None,
        offset: Optional[int] = None,
    ) -> Any:
        return await self._get(
            DfEngineChatAssistants,
            (DfEngineChatAssistants.cost,),
            "chat_assistant_not_found",
            filters,
            columns,
            options,
            joins,
            raise_if_null,
            context,
            fetch_one,
            limit,
            group_by,
            having,
            order_by,
            offset,
        )

    async def get_session_stats(self, session_ids: list[int]) -> dict[int, dict[str, int]]:
        if not session_ids:
            return {}

        is_counted = and_(
            DfEngineChatAssistants.role.in_(["user", "assistant"]),  # type: ignore
            func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,
        )
        message_id = case((is_counted, DfEngineChatAssistants.id))
        file_key = func.concat(DfEngineAttachments.sourceable_type, ":", DfEngineAttachments.sourceable_id)
        rows = await self.get_chat_assistant(
            columns=(
                DfEngineChatAssistants.session_id,
                func.count(distinct(message_id)).label("total_messages"),
                func.count(distinct(file_key)).label("total_unique_attachments"),
            ),
            joins=(
                (DfEngineChatReferences, DfEngineChatReferences.chat_id == DfEngineChatAssistants.id, True),
                (DfEngineAttachments, DfEngineAttachments.id == DfEngineChatReferences.attachment_id, True),
            ),
            filters=(DfEngineChatAssistants.session_id.in_(session_ids),),  # type: ignore
            group_by=(DfEngineChatAssistants.session_id,),
            fetch_one=False,
            raise_if_null=False,
        )
        return {row["session_id"]: row for row in rows}

    async def get_latest_unanswered_message_uid(self, session_id: int) -> Optional[str]:
        """Uid of the newest user message of the chat (status 200) that no reply links to (`reply_to_id`), or None.
        Messages older than the first linked reply in the table were answered before the link existed, so they are
        not judged (the same rule as the chat reaper)."""
        reply = aliased(DfEngineChatAssistants)
        first_linked = select(func.min(DfEngineChatAssistants.reply_to_id)).scalar_subquery()
        return await self.db.scalar(
            select(DfEngineChatAssistants.uid)
            .where(
                DfEngineChatAssistants.session_id == session_id,  # type: ignore
                DfEngineChatAssistants.role == "user",  # type: ignore
                func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,  # type: ignore
                DfEngineChatAssistants.id >= first_linked,  # type: ignore
                ~exists().where(reply.reply_to_id == DfEngineChatAssistants.id),  # type: ignore
            )
            .order_by(DfEngineChatAssistants.id.desc())  # type: ignore
            .limit(1)
        )
