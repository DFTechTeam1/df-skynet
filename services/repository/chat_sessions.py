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

    async def _set_dead(self, is_dead: bool, *conditions: Any) -> list[str]:
        """Sets `is_dead` on the chats matching `conditions`, by id so exactly the chats returned are the ones changed.
        Returns their uids."""
        rows = (
            await self.db.execute(select(DfEngineChatSessions.id, DfEngineChatSessions.uid).where(*conditions))  # type: ignore
        ).all()
        if rows:
            await self.db.execute(
                update(DfEngineChatSessions)
                .where(DfEngineChatSessions.id.in_([row_id for row_id, _ in rows]))  # type: ignore
                .values(is_dead=is_dead)
            )
        return [uid for _, uid in rows]

    async def sync_dead_sessions(self, max_chat_messages: int) -> tuple[list[str], list[str]]:
        """Brings every chat's `is_dead` in line with a new `max_chat_messages`. A chat is full when it holds
        `max_turns` successful assistant replies. A full chat becomes dead; a chat that is dead only because it was full
        (its compaction retries are not used up) is alive again once it has room. A chat that is compacting is skipped
        (the compaction marks it dead when it lets go), and `is_dead` is never set while `is_compacting` is true.

        Returns `(turned_dead, turned_alive)`: the uids of the chats whose flag just changed each way."""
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
        turned_alive = await self._set_dead(
            False,
            idle,
            DfEngineChatSessions.is_dead.is_(True),  # type: ignore
            DfEngineChatSessions.compact_fail_count < COMPACT_MAX_FAILS,  # type: ignore
            replies < max_turns(max_chat_messages),
        )
        turned_dead = await self._set_dead(
            True,
            idle,
            DfEngineChatSessions.is_dead.is_(False),  # type: ignore
            replies >= max_turns(max_chat_messages),
        )
        await self.db.commit()
        return turned_dead, turned_alive
