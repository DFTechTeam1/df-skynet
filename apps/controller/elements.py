import traceback
from typing import Any, Optional
from uuid import UUID
from fastapi import Form, Path, Query, Request, status
from fastapi_controller import controller
from sqlalchemy import func
from sqlalchemy.orm import load_only, selectinload
from apps.controller.core import CoreDependencies
from enums.elements import ELEMENT_TYPE_ICON_COLOR, ElementTypes
from error import AuthorizationError, BaseError, DataNotFoundError, DataValidationError, ServiceError
from log import logging
from middlewares.lang import current_lang, resolve_message
from schemas.format.elements import Element
from schemas.payload.elements import UpdateElementPayload
from schemas.response import PaginationResponse, Response
from services.elements import read_element_images, upload_element_images
from services.files import call_udin_folder
from services.mysql.model import (
    DfEngineElements,
    DfEngineElementUploads,
    Employees,
    EntertainmentTaskSongs,
    ProjectSongLists,
    Projects,
    ProjectTaskPics,
    ProjectTasks,
    Users,
)
from static.variables.statuses import (
    PROJECT_STATUS_ONGOING,
    SONG_STATUS_COMPLETED,
    SONG_STATUS_ON_PROGRESS,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_ONGOING,
)
from utils import local_time


class ElementsController(CoreDependencies):
    @controller.post(
        "/tasks/{task_uid}/elements",
        summary="Create element",
        description="Adds a new element to a production task or an entertainment song.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_task_uid_to_create_element(
        self,
        request: Request,
        task_uid: UUID = Path(..., description="Task UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
        name: str = Form(..., min_length=1, max_length=255, description="Element name.", examples=["Neon city"]),
        type: ElementTypes = Form(..., description="Element type.", examples=["environment"]),
        description: Optional[str] = Form(None, min_length=1, max_length=5000, description="Optional notes."),
    ) -> Response:
        response = Response()
        user_id = int(self.user["user_id"])
        try:
            files = await read_element_images(request, required=False)
            found = await self.project_repo.get_task(str(task_uid))
            source, task_id = found["type"], found["id"]
            is_overrider = bool(self.user["is_overrider"])

            employee_id = None
            if not is_overrider:
                user = await self.user_repo.get_user(
                    filters=(Users.id == int(self.user["user_id"]),),
                    columns=(Users,),
                    options=(
                        load_only(Users.id),  # type: ignore
                        selectinload(Users.employees).load_only(Employees.id),  # type: ignore
                    ),
                )
                if not user["employees"]:
                    raise DataValidationError(message="employee_not_found")
                employee_id = user["employees"]["id"]

            if source == "production":
                assignments = ProjectTasks.project_task_pics
                if employee_id:
                    assignments = assignments.and_(ProjectTaskPics.employee_id == employee_id)  # type: ignore
                task = await self.project_repo.get_production_task(
                    filters=(ProjectTasks.id == task_id,),
                    columns=(ProjectTasks,),
                    options=(
                        load_only(ProjectTasks.project_id, ProjectTasks.status),  # type: ignore
                        selectinload(assignments).load_only(ProjectTaskPics.employee_id),  # type: ignore
                    ),
                )
                if task["status"] == TASK_STATUS_COMPLETED:
                    raise DataValidationError(message="project_task_already_completed")
                is_assigned = bool(task["project_task_pics"])
            else:
                assignments = ProjectSongLists.entertainment_task_songs
                if employee_id:
                    assignments = assignments.and_(EntertainmentTaskSongs.employee_id == employee_id)  # type: ignore
                task = await self.project_repo.get_entertainment_task(
                    filters=(ProjectSongLists.id == task_id,),
                    columns=(ProjectSongLists,),
                    options=(
                        load_only(ProjectSongLists.project_id),  # type: ignore
                        selectinload(assignments).load_only(EntertainmentTaskSongs.status),  # type: ignore
                    ),
                )
                songs = task["entertainment_task_songs"]
                if songs and all(song["status"] == SONG_STATUS_COMPLETED for song in songs):
                    raise DataValidationError(message="song_task_already_completed")
                is_assigned = bool(songs)

            project_status = await self.project_repo.get_project(
                filters=(Projects.id == task["project_id"],), columns=(Projects.status,)
            )
            if project_status != PROJECT_STATUS_ONGOING:
                raise DataValidationError(message="project_not_ongoing")

            if not is_overrider and not is_assigned:
                raise DataNotFoundError(message="employee_not_assigned_task")

            element = DfEngineElements(
                name=name,
                type=type,
                description=description,
                project_id=task["project_id"],
                task_id=task_id if source == "production" else None,
                song_id=task_id if source == "entertainment" else None,
                created_by=int(self.user["user_id"]),
            )
            self.db.add(element)
            await self.db.flush()

            if files:
                project = await self.project_repo.get_project(
                    filters=(Projects.id == task["project_id"],), columns=(Projects.uid, Projects.name)
                )
                uploaded = await upload_element_images(
                    files, project["uid"], project["name"], user_id, "create-element"
                )
                await self.element_repo.add_uploads(
                    [
                        DfEngineElementUploads(
                            name=item["name"],
                            path=item["path"],
                            md5=item.get("md5"),
                            size=item["size"],
                            element_id=element.id,
                            created_by=user_id,
                        )
                        for item in uploaded
                    ]
                )

            created = await self.element_repo.get_element(
                filters=(DfEngineElements.id == element.id,),
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
            )
            response.data = Element.from_result(
                created, int(self.user["user_id"]), bool(self.user["is_overrider"])
            ).model_dump()
            response.message = resolve_message("element_created", current_lang.get())
            logging.info(
                f"[create-element] user={self.user['user_id']} task_uid={task_uid} source={source} element_uid={element.uid} created"
            )
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[create-element] user={self.user['user_id']} task_uid={task_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[create-element] user={self.user['user_id']} task_uid={task_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.get(
        "/tasks/{task_uid}/elements",
        summary="Get elements",
        description="Shows the elements that belong to a task, newest first. Results are split into pages and can be searched by name or filtered by type.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_task_uid_to_get_list_elements(
        self,
        task_uid: UUID = Path(..., description="Task UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
        search: Optional[str] = Query(None, description="Filter by element name (matches anywhere in the name)."),
        type: Optional[ElementTypes] = Query(None, description="Only return elements of this type."),
        page: int = Query(default=1, ge=1, description="1-indexed page number to fetch."),
        itemsPerPage: int = Query(default=50, ge=1, le=200, description="Number of records to return per page."),
    ) -> Response:
        response = Response()
        try:
            task = await self.project_repo.get_task(str(task_uid))
            column = DfEngineElements.task_id if task["type"] == "production" else DfEngineElements.song_id
            filters: tuple[Any, ...] = (column == task["id"],)
            if search:
                filters += (DfEngineElements.name.contains(search, autoescape=True),)  # type: ignore
            if type:
                filters += (DfEngineElements.type == type,)

            total = await self.element_repo.get_element(
                filters=filters,
                columns=(func.count(DfEngineElements.id),),
                raise_if_null=False,  # type: ignore
            )
            elements = await self.element_repo.get_element(
                filters=filters,
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
                fetch_one=False,
                raise_if_null=False,
                order_by=(DfEngineElements.id.desc(),),  # type: ignore
                limit=itemsPerPage,
                offset=(page - 1) * itemsPerPage,
            )
            paginated = [
                Element.from_result(row, int(self.user["user_id"]), bool(self.user["is_overrider"])).model_dump()
                for row in elements
            ]

            response.data = PaginationResponse(paginated=paginated, totalData=total)
            response.message = resolve_message("elements_fetched", current_lang.get())
            logging.info(
                f"[get-task-elements] user={self.user['user_id']} task_uid={task_uid} search={search!r} type={type} page={page} returned={len(paginated)} total={total}"
            )
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[get-task-elements] user={self.user['user_id']} task_uid={task_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[get-task-elements] user={self.user['user_id']} task_uid={task_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.get(
        "/elements/types",
        summary="Get types",
        description="Shows every type an element.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_to_get_element_types(self) -> Response:
        response = Response()
        response.data = [{"type": type, **ELEMENT_TYPE_ICON_COLOR[type]} for type in ElementTypes]
        response.message = resolve_message("element_types_fetched", current_lang.get())
        return response

    @controller.get(
        "/elements/{element_uid}",
        summary="Get element",
        description="Shows the details of element.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_element_uid_to_get_an_element_detail(
        self,
        element_uid: UUID = Path(..., description="Element UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
    ) -> Response:
        response = Response()
        try:
            element = await self.element_repo.get_element(
                filters=(DfEngineElements.uid == str(element_uid),),
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
            )
            response.data = Element.from_result(
                element, int(self.user["user_id"]), bool(self.user["is_overrider"])
            ).model_dump()
            response.message = resolve_message("element_fetched", current_lang.get())
            logging.info(f"[get-element] user={self.user['user_id']} element_uid={element_uid} fetched")
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[get-element] user={self.user['user_id']} element_uid={element_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[get-element] user={self.user['user_id']} element_uid={element_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.post(
        "/elements/{element_uid}/uploads",
        summary="Upload images to an element",
        description="Uploads one or more images (JPG, JPEG or PNG) from your device and adds them to the element. Send them as multipart form-data. Only the creator or an overrider can upload.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_element_uid_to_upload_images(
        self,
        request: Request,
        element_uid: UUID = Path(..., description="Element UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
    ) -> Response:
        response = Response()
        user_id = int(self.user["user_id"])
        try:
            element = await self.element_repo.get_element(
                filters=(DfEngineElements.uid == str(element_uid),),
                columns=(DfEngineElements.id, DfEngineElements.project_id, DfEngineElements.created_by),  # type: ignore
            )
            if element["created_by"] != user_id and not self.user["is_overrider"]:
                raise AuthorizationError(message="element_action_not_permitted")

            files = await read_element_images(request, required=True)

            project = await self.project_repo.get_project(
                filters=(Projects.id == element["project_id"],), columns=(Projects.uid, Projects.name)
            )
            uploaded = await upload_element_images(files, project["uid"], project["name"], user_id, "upload-element")

            await self.element_repo.add_uploads(
                [
                    DfEngineElementUploads(
                        name=item["name"],
                        path=item["path"],
                        md5=item.get("md5"),
                        size=item["size"],
                        element_id=element["id"],
                        created_by=user_id,
                    )
                    for item in uploaded
                ]
            )
            await self.element_repo.update_element(
                (DfEngineElements.id == element["id"],), {"updated_by": user_id, "updated_at": local_time()}
            )

            updated = await self.element_repo.get_element(
                filters=(DfEngineElements.id == element["id"],),
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
            )
            response.data = Element.from_result(updated, user_id, bool(self.user["is_overrider"])).model_dump()
            response.message = resolve_message("element_uploaded", current_lang.get())
            logging.info(f"[upload-element] user={user_id} element_uid={element_uid} uploaded={len(uploaded)}")
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[upload-element] user={user_id} element_uid={element_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[upload-element] user={user_id} element_uid={element_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.patch(
        "/elements/{element_uid}",
        summary="Update element",
        description="Changes the name, type or description of an element.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_element_uid_to_update_an_element(
        self,
        schema: UpdateElementPayload,
        element_uid: UUID = Path(..., description="Element UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
    ) -> Response:
        response = Response()
        try:
            created_by = await self.element_repo.get_element(
                filters=(DfEngineElements.uid == str(element_uid),),
                columns=(DfEngineElements.created_by,),  # type: ignore
            )
            if created_by != int(self.user["user_id"]) and not self.user["is_overrider"]:
                raise AuthorizationError(message="element_action_not_permitted")

            changes = schema.model_dump(exclude_unset=True, exclude_none=True)
            await self.element_repo.update_element(
                (DfEngineElements.uid == str(element_uid),),
                {**changes, "updated_by": int(self.user["user_id"]), "updated_at": local_time()},
            )

            updated = await self.element_repo.get_element(
                filters=(DfEngineElements.uid == str(element_uid),),
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
            )
            response.data = Element.from_result(
                updated, int(self.user["user_id"]), bool(self.user["is_overrider"])
            ).model_dump()
            response.message = resolve_message("element_updated", current_lang.get())
            logging.info(
                f"[update-element] user={self.user['user_id']} element_uid={element_uid} updated fields={list(changes)}"
            )
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[update-element] user={self.user['user_id']} element_uid={element_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[update-element] user={self.user['user_id']} element_uid={element_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.delete(
        "/elements/{element_uid}",
        summary="Delete element",
        description="Delete an element.",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_element_uid_to_delete_an_element(
        self,
        element_uid: UUID = Path(..., description="Element UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
    ) -> Response:
        response = Response()
        try:
            element = await self.element_repo.get_element(
                filters=(DfEngineElements.uid == str(element_uid),),
                columns=(DfEngineElements,),
                options=(*self.element_repo.with_creator_and_updater(), *self.element_repo.with_uploads()),
            )
            if element["created_by"] != int(self.user["user_id"]) and not self.user["is_overrider"]:
                raise AuthorizationError(message="element_action_not_permitted")

            if element["uploads"]:
                project = await self.project_repo.get_project(
                    filters=(Projects.id == element["project_id"],), columns=(Projects.uid, Projects.name)
                )
                await call_udin_folder(
                    "DELETE",
                    "delete-files",
                    project["uid"],
                    project["name"],
                    int(self.user["user_id"]),
                    {"sources": [upload["path"] for upload in element["uploads"]]},
                    "files_delete_failed",
                    "delete-element-files",
                )

            await self.element_repo.delete_element((DfEngineElements.uid == str(element_uid),))
            response.message = resolve_message("element_deleted", current_lang.get())
            logging.info(f"[delete-element] user={self.user['user_id']} element_uid={element_uid} deleted")
        except BaseError as e:
            reason = resolve_message(e.message)
            if e.context:
                reason = reason.format(**e.context)
            logging.warning(
                f"[delete-element] user={self.user['user_id']} element_uid={element_uid} rejected: {reason} ({e.status_code})"
            )
            raise
        except Exception:
            logging.error(
                f"[delete-element] user={self.user['user_id']} element_uid={element_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response

    @controller.post(
        "/elements/{element_uid}",
        summary="Generate main element",
        status_code=status.HTTP_200_OK,
        tags=["Elements"],
        response_model=Response,
    )
    async def elements_with_element_uid_to_generate_main_element(
        self,
        element_uid: UUID = Path(..., description="Element UID.", examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"]),
    ) -> Response:
        response = Response()
        try:
            element = await self.element_repo.get_element(
                columns=(
                    DfEngineElements.project_id,
                    DfEngineElements.created_by,
                    DfEngineElements.task_id,
                    DfEngineElements.song_id,
                    Projects.status.label("project_status"),  # type: ignore
                    ProjectTasks.status.label("task_status"),  # type: ignore
                    EntertainmentTaskSongs.status.label("song_status"),  # type: ignore
                ),
                joins=(
                    (Projects, Projects.id == DfEngineElements.project_id),
                    (ProjectTasks, ProjectTasks.id == DfEngineElements.task_id, True),
                    (
                        EntertainmentTaskSongs,
                        EntertainmentTaskSongs.project_song_list_id == DfEngineElements.song_id,
                        True,
                    ),
                ),
                filters=(DfEngineElements.uid == str(element_uid),),
            )

            if not self.user["is_overrider"] and element["created_by"] != int(self.user["user_id"]):
                raise DataValidationError(message="element_not_owner")

            if element["project_status"] != PROJECT_STATUS_ONGOING:
                raise DataValidationError(message="element_project_not_ongoing")

            if element["task_id"] is not None:
                if element["task_status"] == TASK_STATUS_COMPLETED:
                    raise DataValidationError(message="project_task_already_completed")
                if element["task_status"] != TASK_STATUS_ONGOING:
                    raise DataValidationError(message="project_task_not_ongoing")
            else:
                if element["song_status"] == SONG_STATUS_COMPLETED:
                    raise DataValidationError(message="song_task_already_completed")
                if element["song_status"] != SONG_STATUS_ON_PROGRESS:
                    raise DataValidationError(message="song_task_not_ongoing")

            project_id = element["project_id"]
            project_ceiling = await self.project_repo.ceiling(project_id)
            project_spent = await self.get_project_spent(project_id)

            threshold = project_ceiling["token_limit_threshold"]
            cost_limit = project_ceiling["token_usage_limit"] * (1.0 if threshold is None else threshold)
            if project_spent >= cost_limit:
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "generate element",
                        "spent": f"${project_spent:.2f}",
                        "limit": f"${cost_limit:.2f}",
                    },
                )

        except BaseError as e:
            raise
        except Exception:
            logging.error(
                f"[generate-main-element] user={self.user['user_id']} element_uid={element_uid} unexpected error\n{traceback.format_exc()}"
            )
            raise ServiceError()
        return response
