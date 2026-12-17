from typing import Any, Optional
from sqlalchemy import func
from services.mysql.model import DfEngineChatAssistants, DfEngineChatSessions
from services.repository.base import BaseRepository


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

    async def get_session_spent(self, project_id: int) -> float:
        # project_id is selected so the query starts FROM chat sessions, not from the assistants being summed.
        row = await self.get_chat_session(
            columns=(
                DfEngineChatSessions.project_id,
                func.round(func.coalesce(func.sum(DfEngineChatAssistants.cost), 0), 2).label("spent"),
            ),
            filters=(DfEngineChatSessions.project_id == project_id,),
            joins=((DfEngineChatAssistants, DfEngineChatAssistants.session_id == DfEngineChatSessions.id, True),),
            group_by=(DfEngineChatSessions.project_id,),
            raise_if_null=False,
        )
        return float(row["spent"]) if row else 0.0
