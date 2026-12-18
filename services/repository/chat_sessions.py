from typing import Any, Optional
from sqlalchemy import func, select, update
from services.chat_limits import max_turns
from services.mysql.model import DfEngineChatAssistants, DfEngineChatSessions
from services.repository.base import BaseRepository
from static.variables.chat_assistant import COMPACT_MAX_FAILS


class ChatSessionRepository(BaseRepository):
    async def get_chat_session(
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
            DfEngineChatSessions,
            (DfEngineChatSessions.id,),
            "chat_session_not_found",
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

    async def sync_dead_sessions(self, max_chat_messages: int) -> None:
        """Brings every chat's `is_dead` in line with a new `max_chat_messages`, in two conditional UPDATEs. A chat is
        full when it holds `max_turns` successful assistant replies. A full chat becomes dead; a chat that is dead only
        because it was full (its compaction retries are not used up) is alive again once it has room. A chat that is
        compacting is skipped (the compaction marks it dead when it lets go), and `is_dead` is never set while
        `is_compacting` is true."""
        replies = (
            select(func.count(DfEngineChatAssistants.id))  # type: ignore
            .where(
                DfEngineChatAssistants.session_id == DfEngineChatSessions.id,  # type: ignore
                DfEngineChatAssistants.role == "assistant",  # type: ignore
                func.coalesce(DfEngineChatAssistants.status_code, 200) == 200,  # type: ignore
            )
            .scalar_subquery()
        )
        idle = DfEngineChatSessions.is_compacting.is_(False)  # type: ignore
        await self.db.execute(
            update(DfEngineChatSessions)
            .where(
                idle,
                DfEngineChatSessions.is_dead.is_(True),  # type: ignore
                DfEngineChatSessions.compact_fail_count < COMPACT_MAX_FAILS,  # type: ignore
                replies < max_turns(max_chat_messages),
            )
            .values(is_dead=False)
        )
        await self.db.execute(
            update(DfEngineChatSessions)
            .where(idle, DfEngineChatSessions.is_dead.is_(False), replies >= max_turns(max_chat_messages))  # type: ignore
            .values(is_dead=True)
        )
        await self.db.commit()
