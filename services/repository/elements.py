from typing import Any, Optional
from sqlalchemy import delete
from sqlalchemy.orm import load_only, selectinload
from services.mysql.model import DfEngineElements, DfEngineElementUploads, Employees, Users
from services.repository.base import BaseRepository


class ElementRepository(BaseRepository):
    def with_creator_and_updater(self) -> tuple[Any, ...]:
        return tuple(
            selectinload(getattr(DfEngineElements, relation))
            .load_only(Users.image)  # type: ignore
            .selectinload(Users.employees)  # type: ignore
            .load_only(Employees.nickname)  # type: ignore
            for relation in ("created_by_user", "updated_by_user")
        )

    def with_uploads(self) -> tuple[Any, ...]:
        return (
            selectinload(DfEngineElements.uploads)  # type: ignore
            .load_only(
                DfEngineElementUploads.uid,  # type: ignore
                DfEngineElementUploads.name,  # type: ignore
                DfEngineElementUploads.path,  # type: ignore
                DfEngineElementUploads.size,  # type: ignore
                DfEngineElementUploads.created_at,  # type: ignore
                DfEngineElementUploads.updated_at,  # type: ignore
                DfEngineElementUploads.element_id,  # type: ignore
                DfEngineElementUploads.created_by,  # type: ignore
                DfEngineElementUploads.updated_by,  # type: ignore
            )
            .options(
                *(
                    selectinload(getattr(DfEngineElementUploads, relation))
                    .load_only(Users.image)  # type: ignore
                    .selectinload(Users.employees)  # type: ignore
                    .load_only(Employees.nickname)  # type: ignore
                    for relation in ("created_by_user", "updated_by_user")
                )
            ),
        )

    async def get_element(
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
            DfEngineElements,
            (DfEngineElements.id,),
            "element_not_found",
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

    async def update_element(self, filters: tuple[Any, ...], values: dict[str, Any]) -> None:
        """Set `values` on the elements that match `filters`. Doesn't commit."""
        await self._update(DfEngineElements, filters, values)

    async def delete_element(self, filters: tuple[Any, ...]) -> None:
        """Delete the elements that match `filters`. Doesn't commit."""
        await self.db.execute(delete(DfEngineElements).where(*filters))

    async def add_uploads(self, uploads: list[DfEngineElementUploads]) -> None:
        """Insert uploaded images. Doesn't commit."""
        self.db.add_all(uploads)
        await self.db.flush()
