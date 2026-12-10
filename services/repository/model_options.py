from typing import Literal, Optional
from pydantic import BaseModel, field_validator, Field
from apps.secret import BASE_URL
from schemas.format.action import ChatAssistantAction
from schemas.format.files import ICON_COLOR_MAP
from utils.formatter import format_datetime
from typing import Any, Optional
from datetime import date
from sqlalchemy import and_, cast, func
from sqlalchemy.dialects.mysql import INTEGER
from services.mysql.model import DfEngineModelOptions
from services.mysql.model.df_engine_model_options import ModelUsageTypes
from utils import local_time
from services.repository.base import BaseRepository


class ModelOptionRepository(BaseRepository):
    async def get_model(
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
        not_found_message: str = "model_option_not_found",
    ) -> Any:
        return await self._get(
            DfEngineModelOptions,
            (),
            not_found_message,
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

    async def get_smallest_context_model(
        self,
        columns: Optional[tuple[Any, ...]] = None,
        raise_if_null: bool = True,
        year_before: int = 1,
    ) -> Any:
        # year_before: 0 = knowledge cutoff in the current year, 1 = last year, 2 = two years ago, and so on
        raw_context_length = DfEngineModelOptions.top_provider["context_length"].as_string()
        context_length = cast(raw_context_length, INTEGER(unsigned=True))
        max_completion_tokens = func.coalesce(
            cast(DfEngineModelOptions.top_provider["max_completion_tokens"].as_string(), INTEGER(unsigned=True)), 0
        )
        year = local_time().year - year_before
        output_modalities = DfEngineModelOptions.architecture["output_modalities"]
        outputs_text_only = and_(
            func.json_contains(output_modalities, '"text"') == 1,
            func.json_length(output_modalities) == 1,
        )
        return await self.get_model(
            columns=columns
            or (
                DfEngineModelOptions.model_id,
                DfEngineModelOptions.name,
                DfEngineModelOptions.knowledge_cutoff,
                DfEngineModelOptions.top_provider,
            ),
            filters=(
                DfEngineModelOptions.is_available.is_(True),  # type: ignore
                DfEngineModelOptions.type == ModelUsageTypes.text,
                raw_context_length.is_not(None),
                DfEngineModelOptions.knowledge_cutoff >= date(year, 1, 1),  # type: ignore
                DfEngineModelOptions.knowledge_cutoff < date(year + 1, 1, 1),  # type: ignore
                context_length > max_completion_tokens,
                outputs_text_only,
                DfEngineModelOptions.name.ilike("%deepseek%"),  # type: ignore
                DfEngineModelOptions.name.not_ilike("%(batch)%"),  # type: ignore
                func.json_contains(DfEngineModelOptions.supported_parameters, '"response_format"') == 1,
            ),
            order_by=(context_length.asc(),),
            raise_if_null=raise_if_null,
            not_found_message="smallest_context_model_not_found",
        )

    async def upsert(self, rows: list[dict[str, Any]], keep_columns: tuple[str, ...]) -> None:
        await self._upsert(DfEngineModelOptions, rows, keep_columns)

    async def update(self, filters: tuple[Any, ...], values: dict[str, Any]) -> None:
        await self._update(DfEngineModelOptions, filters, values)
