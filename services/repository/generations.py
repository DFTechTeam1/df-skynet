from typing import Any, Optional
from sqlalchemy import func
from services.mysql.model import DfEngineGenerations
from services.repository.base import BaseRepository


class GenerationRepository(BaseRepository):
    async def get_generation(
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
    ) -> Any:
        return await self._get(
            DfEngineGenerations,
            (DfEngineGenerations.cost,),
            "generation_not_found",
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
        )

    async def get_generation_spent(self, project_id: int) -> float:
        return float(
            await self.get_generation(
                columns=(func.round(func.coalesce(func.sum(DfEngineGenerations.cost), 0), 2),),
                filters=(DfEngineGenerations.project_id == project_id,),
                raise_if_null=False,
            )
            or 0
        )
