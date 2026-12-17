from typing import Any, Optional
from error import DataNotFoundError, DataValidationError
from services.dto.asynced.admin_settings import PROJECT_SETTING_LIMIT_FIELDS, SETTING_CODE
from services.mysql.model import (
    DfEngineProjectSettings,
    DfEngineSettings,
    EntertainmentTaskSongs,
    ProjectSongLists,
    Projects,
    ProjectTasks,
)
from services.repository.admin_settings import AdminSettingRepository
from services.repository.base import BaseRepository
from services.repository.project_settings import ProjectSettingRepository


class ProjectRepository(BaseRepository):
    """Lookups for projects and their tasks (production tasks and entertainment songs).

    Every `get_*` method takes the same arguments and returns the same thing:

    Args:
        filters: SQLAlchemy conditions that identify the row,
            e.g. `(Projects.uid == project_uid,)`.
        columns: Columns to return. Each method documents its own default.
        options: SQLAlchemy loader options, e.g. `(selectinload(Projects.project_tasks),)`.
        joins: Tables to join, each a join target (e.g. `Projects.project_tasks`) or an explicit
            `(target, onclause)` / `(target, onclause, is_outer)` tuple.
        raise_if_null: Raise an error when nothing matches (default `True`).
            Set to `False` to get `None` back instead.
        context: Values that fill `{placeholders}` in the not-found message,
            e.g. `{"uid": project_uid}` for "Project {uid} not found." Ignored if the message has none.

    Returns:
        A `Row` with the requested columns. Read values as attributes, e.g. `project.name`.
        If only one column is requested, that value is returned directly instead of a `Row`.
        `None` when nothing matches and `raise_if_null=False`.

    Example:
        >>> repo = ProjectRepository(db)
        >>> project = await repo.get_project((Projects.uid == project_uid,))
        >>> project.name, project.classification, project.status
        >>> task = await repo.get_production_task((ProjectTasks.uid == uid,), raise_if_null=False)  # None if missing
    """

    async def get_project(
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
        """Get a single project. Columns default to `name`, `classification` and `status`.

        Raises:
            DataValidationError: `project_not_found` (HTTP 422) when nothing matches
                and `raise_if_null=True`.
        """
        return await self._get(
            Projects,
            (Projects.name, Projects.classification, Projects.status),
            "project_not_found",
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

    async def get_production_task(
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
        """Get a single production task (`project_tasks` table).

        Columns default to `id`, `uid`, `project_id`, `name` and `status`.

        Raises:
            DataValidationError: `project_task_not_found` (HTTP 422) when nothing matches
                and `raise_if_null=True`.
        """
        return await self._get(
            ProjectTasks,
            (ProjectTasks.id, ProjectTasks.uid, ProjectTasks.project_id, ProjectTasks.name, ProjectTasks.status),
            "project_task_not_found",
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

    async def get_entertainment_task(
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
        """Get a single entertainment task, which is a song (`project_song_lists` table).

        Columns default to `id`, `uid`, `project_id`, `name` and `status`. A song has no status of
        its own: `status` comes from `entertainment_task_songs` (left-joined, so it is `None` when
        the song has no assignment yet). If a song has several assignments, the first one is used.

        Raises:
            DataValidationError: `project_song_not_found` (HTTP 422) when nothing matches
                and `raise_if_null=True`.
        """
        joins = (
            (EntertainmentTaskSongs, EntertainmentTaskSongs.project_song_list_id == ProjectSongLists.id, True),
            *(joins or ()),
        )
        return await self._get(
            ProjectSongLists,
            (
                ProjectSongLists.id,
                ProjectSongLists.uid,
                ProjectSongLists.project_id,
                ProjectSongLists.name,
                EntertainmentTaskSongs.status,
            ),
            "project_song_not_found",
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

    async def get_task(self, task_uid: str) -> dict[str, Any]:
        """Find which kind of task `task_uid` is, and its id.

        Returns:
            `{"type": "production" | "entertainment", "id": int}`.

        Raises:
            DataValidationError: `project_task_not_found` (HTTP 422) when it is neither.
        """
        task_id = await self.get_production_task(
            (ProjectTasks.uid == task_uid,), (ProjectTasks.id,), raise_if_null=False
        )
        if task_id:
            return {"type": "production", "id": task_id}
        task_id = await self.get_entertainment_task(
            (ProjectSongLists.uid == task_uid,), (ProjectSongLists.id,), raise_if_null=False
        )
        if task_id:
            return {"type": "entertainment", "id": task_id}
        raise DataValidationError(message="project_task_not_found")

    async def ceiling(self, project_id: int) -> dict[str, Any]:
        """Get the limits (token usage, prompt sizes, ...) a project must follow.

        Uses the project's own settings if it has them, otherwise the admin limits of its project class.

        Returns:
            `{field: value}` for every field in `PROJECT_SETTING_LIMIT_FIELDS`.

        Raises:
            DataValidationError: `project_class_not_assigned` / `global_project_setting_not_configured`.
            DataNotFoundError: `project_class_limitation_not_found` when the class has no limits.
        """
        own = await ProjectSettingRepository(self.db).get_project_setting(
            filters=(DfEngineProjectSettings.project_id == project_id,),
            columns=tuple(getattr(DfEngineProjectSettings, field) for field in PROJECT_SETTING_LIMIT_FIELDS),
            raise_if_null=False,
        )
        if own:
            return own

        class_id = await self.get_project(filters=(Projects.id == project_id,), columns=(Projects.project_class_id,))
        if class_id is None:
            raise DataValidationError(message="project_class_not_assigned")

        setting = await AdminSettingRepository(self.db).get_setting(
            filters=(DfEngineSettings.code == SETTING_CODE, DfEngineSettings.key == "project_class_limitations"),  # type: ignore
            raise_if_null=False,
        )
        if not setting or not setting["value"]:
            raise DataValidationError(message="global_project_setting_not_configured")

        limits = next((item for item in setting["value"] if item.get("id") == class_id), None)
        if not limits:
            raise DataNotFoundError(message="project_class_limitation_not_found")
        return {field: limits.get(field) for field in PROJECT_SETTING_LIMIT_FIELDS}
