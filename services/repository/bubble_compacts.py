from typing import Any, Optional
from sqlalchemy import func
from services.mysql.model import DfEngineBubbleCompacts, DfEngineChatSessions
from services.repository.base import BaseRepository


class BubbleCompactRepository(BaseRepository):
    async def get_bubble_compact(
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
            DfEngineBubbleCompacts,
            (DfEngineBubbleCompacts.content,),
            "bubble_compact_not_found",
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

    async def get_latest_bubble_compact(self, session_id: int, columns: Optional[tuple[Any, ...]] = None) -> Any:
        """The newest summary of a chat (None when it has none)."""
        return await self.get_bubble_compact(
            columns=columns,
            filters=(DfEngineBubbleCompacts.session_id == session_id,),  # type: ignore
            order_by=(DfEngineBubbleCompacts.id.desc(),),  # type: ignore
            raise_if_null=False,
        )

    def create(self, rows: list[dict[str, Any]]) -> None:
        """Queue new summary rows. Doesn't commit."""
        self.db.add_all([DfEngineBubbleCompacts(**row) for row in rows])

    async def get_project_compact_cost(self, project_id: int) -> Any:
        """What the summaries of every chat of a project cost so far (0 when it has none)."""
        total = await self.get_bubble_compact(
            columns=(func.coalesce(func.sum(DfEngineBubbleCompacts.cost), 0),),
            joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineBubbleCompacts.session_id),),
            filters=(DfEngineChatSessions.project_id == project_id,),  # type: ignore
            raise_if_null=False,
        )
        return total or 0

    async def get_compacting_spent(self, project_id: int) -> float:
        return float(
            await self.get_bubble_compact(
                columns=(func.round(func.coalesce(func.sum(DfEngineBubbleCompacts.cost), 0), 2),),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineBubbleCompacts.session_id),),
                filters=(DfEngineChatSessions.project_id == project_id,),  # type: ignore
                raise_if_null=False,
            )
            or 0
        )
