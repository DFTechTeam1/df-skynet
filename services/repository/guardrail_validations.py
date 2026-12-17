from typing import Any, Optional
from sqlalchemy import and_, func, or_
from services.mysql.model import (
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineGenerations,
    DfEngineGuardrailValidations,
)
from services.repository.base import BaseRepository


class GuardrailValidationRepository(BaseRepository):
    async def get_guardrail_validation(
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
            DfEngineGuardrailValidations,
            (DfEngineGuardrailValidations.cost,),
            "guardrail_validation_not_found",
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

    async def get_guardrail_spent(self, project_id: int) -> float:
        return float(
            await self.get_guardrail_validation(
                columns=(func.round(func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0), 2),),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                        True,
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id, True),
                    (
                        DfEngineGenerations,
                        and_(
                            DfEngineGenerations.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineGenerations.__name__,  # type: ignore
                        ),
                        True,
                    ),
                ),
                filters=(
                    or_(DfEngineChatSessions.project_id == project_id, DfEngineGenerations.project_id == project_id),
                ),  # type: ignore
                raise_if_null=False,
            )
            or 0
        )
