from typing import Any, Optional
from services.mysql.model import DfEngineFeaturePromptMappings, DfEngineFeatures, DfEnginePromptTemplates
from services.repository.base import BaseRepository


class FeatureRepository(BaseRepository):
    async def get_feature(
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
            DfEngineFeatures,
            (DfEngineFeatures.id,),
            "feature_not_found",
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

    async def get_active_prompts(self, feature_type: str) -> list[str]:
        prompts = await self._get(
            DfEnginePromptTemplates,
            (DfEnginePromptTemplates.prompt,),
            "prompt_template_not_found",
            columns=(DfEnginePromptTemplates.prompt,),
            joins=(
                (
                    DfEngineFeaturePromptMappings,
                    DfEngineFeaturePromptMappings.template_id == DfEnginePromptTemplates.id,
                ),
                (DfEngineFeatures, DfEngineFeatures.id == DfEngineFeaturePromptMappings.feature_id),
            ),
            filters=(
                DfEngineFeatures.type == str(feature_type),  # type: ignore
                DfEngineFeatures.is_active.is_(True),  # type: ignore
                DfEnginePromptTemplates.is_active.is_(True),  # type: ignore
            ),
            order_by=(DfEngineFeaturePromptMappings.id.asc(),),
            fetch_one=False,
            raise_if_null=False,
        )
        return list(prompts or [])
