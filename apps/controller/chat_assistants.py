import asyncio
import json
import re
import traceback
from pprint import pprint
from typing import Any, Optional
from uuid import UUID, uuid4
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import load_only, selectinload
from fastapi import BackgroundTasks, Depends, Form, Path, Query, Request, status
from fastapi_controller import controller
from error import ServiceError, BaseError, DataNotFoundError, DataValidationError
from apps.controller.core import CoreDependencies
from apps.dependency.rate_limitter import rate_limit
from error import AuthorizationError, BaseError, ServiceError
from log import logging
from schemas.payload.feature_management import FeatureTypes
from schemas.format.openrouter import ChatAssistantResponse, PromptGuardrailResponse
from schemas.payload.chat_assistants import (
    ChatReportPayload,
    ContinueSessionPayload,
    CreateNewSessionPayload,
    UpdateSessionPayload,
)
from middlewares.lang import current_lang
from services.chat_continue import ContinueChatService
from services.chat_report import ChatReportService, build_report, send_report_email, summarize
from apps.secret import TARGET_CHAT_ASSISTANT_EMAILS
from middlewares.lang import resolve_message
from services.chat_transfer import TransferKnowledgeService
from services.slack_message import notify_chat_failed
from services.pusher import send_chat_insertion, send_max_conversation_reached
from services.chat_limits import count_successful, is_dead_by_compaction, max_turns
from services.rmq.handlers.chat_failed import FAILED_STATUS_CODE
from services.rmq.handlers.compact_bubble import mark_session_dead
from services.rmq.publisher import publish_message
from static.variables.chat_assistant import (
    PROMPT_VALIDATION_INSTRUCTION,
    CHAT_ASSISTANT_INSTRUCTION,
    COMPACT_PRE,
    COMPACT_QUEUE_NAME,
)
from schemas.response import PaginationResponse, Response
from schemas.format.chat_assistants import (
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ProjectChatSession,
)
from schemas.format.openrouter import Attachment, Message, is_audio, is_image, is_video, unsupported_media
from schemas.payload.admin_settings import ChatAssistantSettings
from services.compacting import (
    build_params_prompt,
    is_locked,
)
from utils import local_time
from services.image_compress import media_url, remove_temp_files
from utils.formatter import format_user_employees
from services.mysql import query
from services.mysql.model.df_engine_generations import GenerationKinds
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.mysql.model import (
    DfEngineModelOptions,
    PROJECT_STATUS_ONGOING,
    Projects,
    DfEngineMenus,
    DfEngineFeatures,
    DfEngineFeaturePromptMappings,
    DfEnginePromptTemplates,
    DfEngineProjectSettings,
    DfEngineSettings,
    ProjectPersonInCharges,
    Employees,
    DfEngineApiKeys,
    DfEngineChatAssistants,
    DfEngineAttachments,
    DfEngineChatReferences,
    DfEngineChatSessions,
    DfEngineGenerations,
    DfEngineGuardrailValidations,
    TransferTeamMembers,
    Users,
    DfEngineUploadFiles,
    DfEngineGenerationResults,
)


CHAT_GUARDRAIL_TYPES = ["prompt_injection", "nfsw", "chat_assistant"]


class ChatAssistantsController(CoreDependencies):
    @controller.get(
        "/projects/{project_uid}/chat-assistants/{menu_uid}",
        summary="List chat sessions.",
        description=(
            "Returns the current user's own chat sessions for a project and menu, newest activity first. Paginated via `page` and `itemsPerPage`. Use `topic` to search by topic (case-insensitive, matches anywhere). Use `archieved` to filter: omit for all sessions, `true` for archived only, `false` for non-archived only. Each item carries an `action` object telling the client what it can do (e.g. `can_set_archieve`)."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_project_uid_and_menu_uid_to_get_list_sessions(
        self,
        project_uid: UUID = Path(...),
        menu_uid: UUID = Path(...),
        archieved: Optional[bool] = Query(
            default=None,
            description="Omit for all sessions, true for archived only, false for non-archived only.",
        ),
        page: int = Query(default=1, ge=1, description="1-indexed page number to fetch."),
        itemsPerPage: int = Query(default=20, ge=1, le=100, description="Number of records to return per page."),
        topic: Optional[str] = Query(
            default=None,
            description="Search by topic: case-insensitive, matches anywhere in the topic. Omit or leave blank for all.",
        ),
    ) -> Response:
        response = Response()
        try:
            filters = [
                DfEngineChatSessions.project_id
                == select(Projects.id).where(Projects.uid == str(project_uid)).scalar_subquery(),  # type: ignore
                DfEngineChatSessions.menu_id
                == select(DfEngineMenus.id).where(DfEngineMenus.uid == str(menu_uid)).scalar_subquery(),  # type: ignore
                DfEngineChatSessions.created_by == self.user["user_id"],
            ]
            if archieved is not None:
                filters.append(
                    DfEngineChatSessions.archieved_at.is_not(None)  # type: ignore
                    if archieved
                    else DfEngineChatSessions.archieved_at.is_(None)  # type: ignore
                )
            if topic and topic.strip():
                filters.append(DfEngineChatSessions.topic.icontains(topic.strip(), autoescape=True))  # type: ignore

            total_data = (
                await self.chat_session_repo.get_chat_session(
                    columns=(func.count(DfEngineChatSessions.id),),  # type: ignore
                    filters=tuple(filters),
                )
                or 0
            )

            sessions = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                    DfEngineChatSessions.is_dead,  # type: ignore
                ),
                filters=tuple(filters),
                order_by=(DfEngineChatSessions.updated_at.desc(), DfEngineChatSessions.id.desc()),  # type: ignore
                limit=itemsPerPage,
                offset=(page - 1) * itemsPerPage,
                fetch_one=False,
                raise_if_null=False,
            )
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([row["id"] for row in sessions])
            response.data = PaginationResponse(
                paginated=[
                    ChatSession.format({**row, **stats.get(row["id"], {})}, chat_assistant_settings).model_dump()
                    for row in sessions
                ],
                totalData=total_data,
            )
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistant-sessions/{project_uid}",
        summary="Get everyone chat sessions.",
        description=(
            "Only for users with the `root` role; anyone else gets 403. Returns every user's chat sessions in the "
            "project, across all menus and archived ones included, newest first. Paginated via `page` and "
            "`itemsPerPage`. Use `nickname` to search by the creator's employee nickname: "
            "case-insensitive, matches anywhere. Omit or leave blank for all. An unknown project returns an empty "
            "list. Open a session with the chat session detail endpoint."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_project_uid_to_get_list_all_user_sessions(
        self,
        project_uid: UUID = Path(...),
        nickname: Optional[str] = Query(default=None, description="Search by the session creator's nickname."),
        page: int = Query(default=1, ge=1, description="1-indexed page number to fetch."),
        itemsPerPage: int = Query(default=20, ge=1, le=100, description="Number of records to return per page."),
    ) -> Response:
        response = Response()
        try:
            if "root" not in self.user["roles"]:
                raise AuthorizationError()

            filters = [
                DfEngineChatSessions.project_id
                == select(Projects.id).where(Projects.uid == str(project_uid)).scalar_subquery()  # type: ignore
            ]
            if nickname and nickname.strip():
                keyword = nickname.strip()
                filters.append(
                    DfEngineChatSessions.created_by.in_(  # type: ignore
                        select(Employees.user_id).where(  # type: ignore
                            Employees.nickname.icontains(keyword, autoescape=True)  # type: ignore
                        )
                    )
                )

            total_data = (
                await self.chat_session_repo.get_chat_session(
                    columns=(func.count(DfEngineChatSessions.id),),  # type: ignore
                    filters=tuple(filters),
                )
                or 0
            )
            sessions = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                    DfEngineChatSessions.is_dead,  # type: ignore
                    DfEngineChatSessions.created_by,
                    Users.image,
                    Employees.nickname,
                ),
                joins=(
                    (Users, Users.id == DfEngineChatSessions.created_by),
                    (Employees, Employees.user_id == Users.id, True),
                ),
                filters=tuple(filters),
                order_by=(DfEngineChatSessions.created_at.desc(), DfEngineChatSessions.id.desc()),  # type: ignore
                limit=itemsPerPage,
                offset=(page - 1) * itemsPerPage,
                fetch_one=False,
                raise_if_null=False,
            )

            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([row["id"] for row in sessions])

            paginated = []
            for row in sessions:
                creator = format_user_employees(
                    {"id": row["created_by"], "image": row["image"], "employees": {"nickname": row["nickname"]}}
                )
                session = ProjectChatSession.format(
                    {**row, **stats.get(row["id"], {}), "creator": creator}, chat_assistant_settings
                )
                is_owner = row["created_by"] == self.user["user_id"]
                session.action.can_update = is_owner
                session.action.can_set_archieve = session.action.can_set_archieve and is_owner
                session.action.can_transfer_knowledge = session.action.can_transfer_knowledge and is_owner
                session.action.can_send_attachment = session.action.can_send_attachment and is_owner
                paginated.append(session.model_dump())

            response.data = PaginationResponse(paginated=paginated, totalData=total_data)
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/projects/{project_uid}/chat-assistants/new",
        summary="Create a new chat session.",
        description=(
            "Starts a chat session from the first user message, for a menu of the project. The system prompt comes from the `chat_assistant` feature. The project must be ongoing with a lead PIC and an available API key, and still within its cost limit. Optional image or video attachments (uploaded or generated) are linked to the message, and the message is queued for prompt guardrail checks. Returns the new session `uid`. Rate limited per user and IP; beyond the limit it answers 429."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
        dependencies=[
            Depends(
                rate_limit(
                    times=5, seconds=60, message="chat_session_rate_limit_exceeded", context={"times": 5, "seconds": 60}
                )
            )
        ],
    )
    async def chat_assistants_with_project_uid_and_menu_uid_to_create_new_session(
        self,
        schema: CreateNewSessionPayload,
        project_uid: UUID = Path(...),
    ) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        prompt_guardrails = None
        global_project_settings = None
        project_setting = None
        project_api_key = None
        prompt_validations = []
        uploaded_files = None
        generated_results = None
        attachment_errors = None
        chat_assistant_settings = None
        temp_files: list[str] = []  # smaller copies of big images, deleted when the answer is done
        log_prefix = f"[chat-assistant:new] user={self.user['user_id']} project={project_uid} menu={schema.menu_uid}"

        try:
            logging.info(f"{log_prefix} creating new chat session")

            # Load admin settings (assistant model, guardrails, global class limits, chat limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "prompt_guardrails":
                    prompt_guardrails = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]
                if setting["key"] == "chat_assistant_settings":
                    chat_assistant_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.uid == str(project_uid),),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # Get Menu (sessions belong to a menu; the system prompt is static, from the chat_assistant feature)
            menu = await self.menu_repo.get_menu(
                filters=(DfEngineMenus.uid == str(schema.menu_uid),),
                columns=(DfEngineMenus,),
                options=(load_only(DfEngineMenus.id),),  # type: ignore
            )
            feature = await query(
                db=self.db,
                table=DfEngineFeatures,
                filters=(
                    DfEngineFeatures.type == FeatureTypes.chat_assistant,
                    DfEngineFeatures.is_active.is_(True),  # type: ignore
                ),
                options=(
                    selectinload(DfEngineFeatures.df_engine_feature_prompt_mappings).selectinload(  # type: ignore
                        DfEngineFeaturePromptMappings.df_engine_prompt_templates  # type: ignore
                    ),
                ),
                fetch_one=True,
            )
            if feature is None:
                logging.warning(f"{log_prefix} no active feature of type chat_assistant")
                raise DataNotFoundError(message="chat_assistant_feature_not_configured")
            prompts = [
                mapping.df_engine_prompt_templates.prompt
                for mapping in sorted(feature.df_engine_feature_prompt_mappings, key=lambda m: m.id)
                if mapping.df_engine_prompt_templates.is_active
            ]

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            # Summaries (compaction) cost money too
            compact_spent = await self.bubble_compact_repo.get_project_compact_cost(project["id"])

            total_spent = chat_spent + generation_spent + guardrail_spent + compact_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} compact={compact_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Keep only the guardrail types this chat should validate against
            if prompt_guardrails:
                for prompt in prompt_guardrails:
                    if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                        prompt_validations.append(prompt)

            logging.info(f"{log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")

            # Get attachment uid
            if schema.attachments:
                uploaded_files = [str(a.file_uid) for a in schema.attachments if a.type == "upload"]
                generated_results = [str(a.file_uid) for a in schema.attachments if a.type == "generated"]

            #  Get uploaded files
            if uploaded_files:
                uploaded_files = await self.uploaded_file_repo.get_uploaded_file(
                    filters=(
                        DfEngineUploadFiles.uid.in_(uploaded_files),  # type: ignore
                        DfEngineUploadFiles.type.in_(
                            [UploadFileTypes.image, UploadFileTypes.video, UploadFileTypes.audio]
                        ),  # type: ignore
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Get generated results
            if generated_results:
                generated_results = await self.generation_result_repo.get_generation_file(
                    joins=(DfEngineGenerationResults.generation,),  # type: ignore
                    filters=(
                        DfEngineGenerationResults.uid.in_(generated_results),  # type: ignore
                        DfEngineGenerations.kind.in_(  # type: ignore
                            [GenerationKinds.image, GenerationKinds.image_edit, GenerationKinds.video]
                        ),
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Every attachment the client sent must exist; report each missing one by its own index.
            found = {
                "upload": {f["uid"] for f in uploaded_files or []},  # type: ignore
                "generated": {f["uid"] for f in generated_results or []},  # type: ignore
            }
            attachment_errors = {
                f"attachments.{idx}": [
                    "uploaded_file_not_found" if a.type == "upload" else "generation_result_not_found"
                ]
                for idx, a in enumerate(schema.attachments)
                if str(a.file_uid) not in found[a.type]
            }
            if attachment_errors:
                logging.warning(f"{log_prefix} attachments not found: {list(attachment_errors)}")
                raise DataNotFoundError(message="file_not_found", error=attachment_errors)

            # Merge both sources into one list; `type` keeps them distinguishable.
            user_attachments = [
                {**f, "type": attachment_type, "path": await media_url(f, temp_files)}  # type: ignore
                for attachment_type, files in (("upload", uploaded_files), ("generated", generated_results))
                for f in files or []
            ]

            # A video or audio file needs a model that reads it; a model that doesn't list its modalities is let through
            if any(is_video(a["path"]) or is_audio(a["path"]) or is_image(a["path"]) for a in user_attachments):
                model_option = await self.model_option_repo.get_model(
                    columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                    filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                    raise_if_null=False,
                )
                modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
                missing = unsupported_media([a["path"] for a in user_attachments], modalities)
                if missing:
                    logging.warning(f"{log_prefix} assistant model can't read {missing}: modalities={modalities}")
                    raise DataValidationError(
                        message=f"chat_assistant_{missing}_not_supported", context={"accepts": ", ".join(modalities)}
                    )

            # The first message is held to the chat's file limit too (the payload already drops repeated files)
            max_unique_attachments = ChatAssistantSettings(**(chat_assistant_settings or {})).max_unique_attachments
            if len(user_attachments) > max_unique_attachments:
                logging.warning(
                    f"{log_prefix} attachment limit reached: {len(user_attachments)}/{max_unique_attachments}"
                )
                raise DataValidationError(
                    message="chat_assistant_attachment_limit_reached",
                    context={"max": max_unique_attachments, "used": 0, "remaining": max_unique_attachments},
                )

            # Insert New Session
            # The title is plain text: file tags are left out of it (unless nothing else is written)
            content = " ".join(re.sub(r"<refer to [^>]*>", "", schema.content).split()) or " ".join(
                schema.content.split()
            )
            new_session = DfEngineChatSessions(
                topic=content[:50] + ("..." if len(content) > 50 else ""),
                menu_id=menu["id"],
                project_id=project["id"],
                created_by=self.user["user_id"],
                params=schema.params,
            )
            try:
                self.db.add(new_session)
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert the session\n{traceback.format_exc()}")
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_session_create_failed"
                )
            session_uid = new_session.uid
            logging.info(f"{log_prefix} session created: uid={session_uid}")

            # Insert Chat Messages
            # One ordered list of system prompts, saved as a record of what the chat started with.
            # ponytail: the worker no longer reads these rows, it sends the live templates (chat_context.py); drop this
            # insert (and the guideline and transfer copies below) once nothing needs the record.
            system_texts = [CHAT_ASSISTANT_INSTRUCTION.strip(), *prompts]

            system_chats = [
                DfEngineChatAssistants(
                    session_id=new_session.id,
                    role="system",
                    model_id=assistant_model["id"],
                    apikeyable_id=project_api_key["id"],
                    apikeyable_type=DfEngineApiKeys.__name__,
                    content=text,
                )
                for text in system_texts
            ]

            user_chat = DfEngineChatAssistants(
                session_id=new_session.id,
                role="user",
                model_id=assistant_model["id"],
                apikeyable_id=project_api_key["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                created_by=self.user["user_id"],
                content=schema.content,
            )
            try:
                self.db.add_all([*system_chats, user_chat])
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert chat rows\n{traceback.format_exc()}")
                send_chat_insertion("failed", str(new_session.uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )

            # Insert User Attachments
            if user_attachments:
                try:
                    attachments = [
                        DfEngineAttachments(
                            sourceable_id=attachment["id"],
                            sourceable_type=(
                                DfEngineUploadFiles.__name__
                                if attachment["type"] == "upload"
                                else DfEngineGenerationResults.__name__
                            ),
                        )
                        for attachment in user_attachments
                    ]
                    self.db.add_all(attachments)
                    await self.db.flush()
                    self.db.add_all(
                        [DfEngineChatReferences(chat_id=user_chat.id, attachment_id=att.id) for att in attachments]
                    )
                    await self.db.flush()
                except Exception:
                    logging.error(f"{log_prefix} could not save attachments\n{traceback.format_exc()}")
                    send_chat_insertion("failed", str(new_session.uid))
                    raise ServiceError(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                    )

            logging.info(
                f"{log_prefix} chat saved: system={len(system_chats)} user_chat_id={user_chat.id} "
                f"attachments={len(user_attachments)}"
            )

            user_message = Message.build(
                "user",
                schema.content,
                [Attachment(uid=a["uid"], url=a["path"], source=a["type"]) for a in user_attachments],
            ).to_payload()
            guardrail_messages = []
            if prompt_validations:
                guardrail_messages = [
                    Message.build("system", text).to_payload()
                    for text in (PROMPT_VALIDATION_INSTRUCTION.strip(), *(v["instruction"] for v in prompt_validations))
                ]
                guardrail_messages.append(user_message)

            content_messages = [Message.build("system", text).to_payload() for text in system_texts]
            if schema.params:
                content_messages.append(Message.build("system", build_params_prompt(schema.params)).to_payload())
            content_messages.append(user_message)

            consumer_payload = {
                "lang": current_lang.get(),
                "prompt_validations": guardrail_messages,
                "chat_assistants": content_messages,
                "model": assistant_model,
                "api_key": project_api_key,
                "project_id": project["id"],
                "menu_id": menu["id"],
                "session_id": new_session.id,
                "session_uid": session_uid,
                "sourceable": DfEngineChatSessions.__name__,
                "chat_id": user_chat.id,
                "chat_uid": user_chat.uid,
                "user_id": self.user["user_id"],
                "temp_files": temp_files,
                "attachments": [
                    {
                        "uid": a["uid"],
                        "id": a["id"],
                        "sourceable_type": (
                            DfEngineUploadFiles if a["type"] == "upload" else DfEngineGenerationResults
                        ).__name__,
                    }
                    for a in user_attachments
                ],
            }

            await self.db.commit()
            send_chat_insertion("success", str(new_session.uid), user_chat.uid)
            try:
                await publish_message(consumer_payload)
            except ServiceError as exc:
                # The row is saved but never queued: fail it now so the user can resend, not wait for the reaper
                await asyncio.to_thread(notify_chat_failed, consumer_payload, exc)
                await self.db.execute(
                    update(DfEngineChatAssistants)
                    .where(DfEngineChatAssistants.id == user_chat.id)  # type: ignore
                    .values(status_code=FAILED_STATUS_CODE)
                )
                await self.db.commit()
                send_chat_insertion("success", str(new_session.uid), user_chat.uid)
                raise
            response.data = new_session.uid
        except BaseError:
            remove_temp_files(temp_files)  # never queued: nobody else will delete them
            raise
        except Exception:
            remove_temp_files(temp_files)
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistants/{session_uid}",
        summary="Get chat session detail.",
        description=(
            "Returns a chat session together with its conversation: only messages whose role is `user` or "
            "`assistant` (system prompts are hidden), oldest first. Each message carries its `attachments` "
            "(uploaded files or generated results referenced by that message). Archived sessions can still be "
            "read. Only the session's creator or a user with the `root` role can access it: an unknown session "
            "returns not found, and anyone else gets 403."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_get_session_detail(
        self, background_tasks: BackgroundTasks, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(DfEngineChatSessions.created_by),  # type: ignore
                    selectinload(
                        DfEngineChatSessions.chat_assistants.and_(  # type: ignore
                            DfEngineChatAssistants.role.in_(["user", "assistant"])  # type: ignore
                        )
                    ).options(
                        load_only(
                            DfEngineChatAssistants.uid,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.created_by,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.has_generation_prompt,  # type: ignore
                            DfEngineChatAssistants.sent_at,  # type: ignore
                            DfEngineChatAssistants.will_generate_prompt,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                        ),
                        selectinload(DfEngineChatAssistants.created_by_user)  # type: ignore
                        .load_only(Users.image)  # type: ignore
                        .selectinload(Users.employees)  # type: ignore
                        .load_only(Employees.nickname),  # type: ignore
                        selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                        .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                        .options(
                            selectinload(DfEngineAttachments.upload_file),  # type: ignore
                            selectinload(DfEngineAttachments.generation_result),  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"] and "root" not in self.user["roles"]:  # type: ignore
                raise AuthorizationError(message="chat_assistant_not_owner")

            # A message nobody answered yet: tell the FE about the latest one (its answer may still be on its way)
            pending_uid = await self.chat_assistant_repo.get_latest_unanswered_message_uid(session["id"])
            if pending_uid:
                background_tasks.add_task(send_chat_insertion, "success", str(session_uid), pending_uid)
            response.data = [ChatMessage.format(message).model_dump() for message in session["chat_assistants"]]
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistants/{session_uid}/messages/{chat_uid}",
        summary="Get one chat message.",
        description=(
            "Returns a single message of a chat session, for example the assistant reply a `chat-response` push announced with its `cid`. The reply can be a normal answer or a refusal / failure text, so the push tells whether it succeeded. Only the session's creator can read it: an unknown session or message returns not found, and another user's session returns 403."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_and_chat_uid_to_get_message(
        self, session_uid: UUID = Path(...), chat_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions.id, DfEngineChatSessions.created_by),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(
                    f"[chat-assistant:message] user={self.user['user_id']} tried to read "
                    f"session={session_uid} owned by user={session['created_by']}"
                )
                raise AuthorizationError(message="chat_assistant_not_owner")

            message = await self.chat_assistant_repo.get_chat_assistant(
                columns=(DfEngineChatAssistants,),
                options=(
                    load_only(
                        DfEngineChatAssistants.uid,  # type: ignore
                        DfEngineChatAssistants.role,  # type: ignore
                        DfEngineChatAssistants.created_by,  # type: ignore
                        DfEngineChatAssistants.content,  # type: ignore
                        DfEngineChatAssistants.has_generation_prompt,  # type: ignore
                        DfEngineChatAssistants.sent_at,  # type: ignore
                        DfEngineChatAssistants.will_generate_prompt,  # type: ignore
                        DfEngineChatAssistants.status_code,  # type: ignore
                    ),
                    selectinload(DfEngineChatAssistants.created_by_user)  # type: ignore
                    .load_only(Users.image)  # type: ignore
                    .selectinload(Users.employees)  # type: ignore
                    .load_only(Employees.nickname),  # type: ignore
                    selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                    .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                    .options(
                        selectinload(DfEngineAttachments.upload_file),  # type: ignore
                        selectinload(DfEngineAttachments.generation_result),  # type: ignore
                    ),
                ),
                filters=(
                    DfEngineChatAssistants.uid == str(chat_uid),  # type: ignore
                    DfEngineChatAssistants.session_id == session["id"],  # type: ignore
                    DfEngineChatAssistants.role.in_(["user", "assistant"]),  # type: ignore
                ),
                context={"uid": str(chat_uid)},
            )
            response.data = ChatMessage.format(message).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}",
        summary="Update chat session topic.",
        description=(
            "Renames the session topic. Allowed whether or not the session is archived. Only the session's creator can update it: an unknown session returns not found, and another user's session returns 403. Newlines and repeated spaces in the topic are collapsed into one line. Returns the updated session."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_update_topic(
        self, schema: UpdateSessionPayload, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.created_by,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.archieved_at,
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                    DfEngineChatSessions.is_dead,  # type: ignore
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                raise AuthorizationError(message="chat_session_update_not_owner")

            # allowed whether archived or not
            updated_at = local_time()
            await self.db.execute(
                update(DfEngineChatSessions)
                .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                .values(topic=schema.topic, updated_at=updated_at)
            )
            await self.db.flush()
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([session["id"]])
            response.data = ChatSession.format(
                {**session, **stats.get(session["id"], {}), "topic": schema.topic, "updated_at": updated_at},
                chat_assistant_settings,
            ).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/chat-assistants/reports",
        summary="Email the monthly chat assistant report.",
        description=(
            "Collects every chat session created in the given `year` and `month`, grouped per project and per person, with the active chat assistant and enhance prompt templates. When there is data, an Excel file (sheets: Summary, Sessions, Messages, Templates) and an HTML summary are emailed in the background to the recipients listed in `TARGET_CHAT_ASSISTANT_EMAILS` env variable (comma separated), using the mail credentials stored in the `settings` table. Always answers 200 with the same `data` (`projects`, `people`, `sessions`; all 0 when there is nothing to report); the message says whether the email was queued and, if not, why. Rate limited per user and IP; beyond the limit it answers 429."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
        dependencies=[
            Depends(
                rate_limit(
                    times=2, seconds=60, message="chat_message_rate_limit_exceeded", context={"times": 2, "seconds": 60}
                )
            )
        ],
    )
    async def chat_assistants_to_email_monthly_report(
        self, schema: ChatReportPayload, background_tasks: BackgroundTasks
    ) -> Response:
        response = Response()
        try:
            report = ChatReportService(self.db)
            data = await report.collect(schema.year, schema.month)
            lang = current_lang.get()
            fmt = {"year": schema.year, "month": schema.month, "count": len(TARGET_CHAT_ASSISTANT_EMAILS)}
            rows = summarize(data["sessions"])
            # same shape whether or not anything is emailed; the message says what happened
            response.data = {
                "projects": len({r["project"] for r in rows}),
                "people": len({r["person"] for r in rows}),
                "sessions": len(data["sessions"]),
            }
            if not data["sessions"]:
                response.message = resolve_message("chat_report_no_data", lang).format(**fmt)
                return response
            mail = await report.mail_settings()
            if not (mail and TARGET_CHAT_ASSISTANT_EMAILS):
                logging.warning("chat report not sent: mail settings or TARGET_CHAT_ASSISTANT_EMAILS missing")
                response.message = resolve_message("chat_report_not_configured", lang)
                return response
            background_tasks.add_task(
                send_report_email,
                schema.year,
                schema.month,
                list(TARGET_CHAT_ASSISTANT_EMAILS),
                mail,
                *build_report(schema.year, schema.month, data),
            )
            response.message = resolve_message("chat_report_queued", lang).format(**fmt)
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/chat-assistants/{session_uid}",
        summary="Continue chat session.",
        description=(
            "Sends a new message into an existing chat session. The assistant sees the whole conversation so far (earlier replies and images included), so the user can build on the earlier context. When the assistant has asked whether to write the prompt now and the user says yes, send that answer with `generate_prompt` set to true: the assistant then writes the final prompt from the whole chat, including the attached images. This only works while such a question is waiting; otherwise the request is refused. The message is queued like in a new session: prompt guardrails run first when they are active, then the assistant answers, and a `chat-response` push announces the reply. Only the session's creator can do this; an archived session, or one that already holds the maximum number of messages, is rejected. It is also refused (422) while the chat is being compacted, once the chat is dead (`chat_assistant_dead`: its last compaction retry failed, only transfer knowledge or a new chat are left), and while the chat is locked: its summary failed 3 times in a row and the wait after the last failure is still running (`chat_assistant_compaction_locked`); the user can then use transfer knowledge or start a new chat, and the chat takes messages again once the wait is over. Returns the uid of the message that was stored. Rate limited per user and IP; beyond the limit it answers 429."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
        dependencies=[
            Depends(
                rate_limit(
                    times=10,
                    seconds=60,
                    message="chat_message_rate_limit_exceeded",
                    context={"times": 10, "seconds": 60},
                )
            )
        ],
    )
    async def chat_assistants_with_session_uid_to_continue_chat_session(
        self, schema: ContinueSessionPayload, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            response.data = await ContinueChatService(self.db, self.user["user_id"], session_uid).run(schema)
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}/set-archieve",
        summary="Archieve or unarchieve chat session.",
        description=(
            "Toggles the session archive state: sets `archieved_at` to now when it is empty, and clears it when it is already filled. Only the session's creator can do this: an unknown session returns not found, and another user's session returns 403. Returns the updated session, where `action.can_set_archieve` reflects the new state."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_archieve_chat_session(
        self, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_by,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                    DfEngineChatSessions.is_dead,  # type: ignore
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                raise AuthorizationError(message="chat_session_archieve_not_owner")

            new_archieved_at = None if session["archieved_at"] else local_time()
            await self.db.execute(
                update(DfEngineChatSessions)
                .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                .values(archieved_at=new_archieved_at)
            )
            await self.db.flush()
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([session["id"]])
            response.data = ChatSession.format(
                {**session, **stats.get(session["id"], {}), "archieved_at": new_archieved_at}, chat_assistant_settings
            ).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}/resend/{chat_uid}",
        summary="Resend a chat message.",
        description=(
            "Sends a user message that did not get an answer again. `chat_uid` is the user message whose `action.can_resend` is true (its status code is not 200: blocked by the guardrail, or the assistant failed). The failed message and its error reply stay in the chat; a new copy of the message (same text and files) is stored and queued like in a new session, and the assistant sees the conversation as it was right before the failed message. Prompt guardrails run first when they are active, then the assistant answers, and a `chat-response` push announces the reply. Only the session's creator can do this; an archived session, or one that already holds the maximum number of messages, is rejected. Like continue, it is refused (422) while the chat is being compacted, dead or locked by failed compactions. Returns the uid of the new message."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_resend_chat_inside_chat_session(
        self, session_uid: UUID = Path(...), chat_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        prompt_guardrails = None
        global_project_settings = None
        chat_assistant_settings = None
        project_setting = None
        project_api_key = None
        prompt_validations = []
        temp_files: list[str] = []  # smaller copies of big images, deleted when the answer is done
        log_prefix = f"[chat-assistant:resend] user={self.user['user_id']} session={session_uid} chat={chat_uid}"
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(
                        DfEngineChatSessions.id,  # type: ignore
                        DfEngineChatSessions.uid,  # type: ignore
                        DfEngineChatSessions.created_by,  # type: ignore
                        DfEngineChatSessions.archieved_at,  # type: ignore
                        DfEngineChatSessions.is_compacting,  # type: ignore
                        DfEngineChatSessions.compact_fail_count,  # type: ignore
                        DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                        DfEngineChatSessions.is_dead,  # type: ignore
                        DfEngineChatSessions.project_id,  # type: ignore
                        DfEngineChatSessions.menu_id,  # type: ignore
                    ),
                    selectinload(DfEngineChatSessions.chat_assistants).options(  # type: ignore
                        load_only(
                            DfEngineChatAssistants.id,  # type: ignore
                            DfEngineChatAssistants.uid,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                        ),
                        selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                        .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                        .options(
                            selectinload(DfEngineAttachments.upload_file),  # type: ignore
                            selectinload(DfEngineAttachments.generation_result),  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(f"{log_prefix} not the creator (owner={session['created_by']})")
                raise AuthorizationError(message="chat_assistant_not_owner")
            if session["archieved_at"]:
                raise DataValidationError(message="chat_assistant_archived")
            # Compacting blocks the chat while a run is going; a dead worker's flag is freed by the compact reaper
            if session["is_compacting"]:
                logging.warning(f"{log_prefix} chat is being compacted")
                raise DataValidationError(message="chat_assistant_compacting_in_progress")
            # Dead: the last compaction retry failed, the chat can no longer be continued (a chat that is dead because
            # it is full gets the limit message below)
            if session["is_dead"] and is_dead_by_compaction(session["compact_fail_count"]):
                logging.warning(f"{log_prefix} chat is dead after failed compactions")
                raise DataValidationError(message="chat_assistant_dead")
            # Locked: the compaction retries are used up and the wait after the last one is still running
            if is_locked(session["compact_fail_count"], session["compact_next_attempt_at"], local_time()):
                logging.warning(f"{log_prefix} chat is locked after failed compactions")
                raise DataValidationError(message="chat_assistant_compaction_locked")

            history_rows = session["chat_assistants"]

            # The message to resend: a user message of this chat that did not get an answer
            target = next((row for row in history_rows if row["uid"] == str(chat_uid)), None)
            if target is None:
                raise DataNotFoundError(message="chat_assistant_not_found")
            if target["role"] != "user" or (target["status_code"] or 200) == 200:
                logging.warning(
                    f"{log_prefix} not resendable: role={target['role']} status_code={target['status_code']}"
                )
                raise DataValidationError(message="chat_assistant_not_resendable")

            # Same project / key / cost checks as a new session, on every message
            # Load admin settings (assistant model, guardrails, global class limits, chat limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "prompt_guardrails":
                    prompt_guardrails = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]
                if setting["key"] == "chat_assistant_settings":
                    chat_assistant_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Chat limits must be configured (admin settings: max messages and max distinct files per chat)
            if not chat_assistant_settings:
                logging.warning(f"{log_prefix} chat_assistant_settings is not configured in admin settings")
                raise DataValidationError(message="chat_assistant_settings_not_configured")

            # A chat holds `max_turns` successful user messages, each with its reply (failed ones and system prompts
            # are not counted). A chat that is full but was never marked dead is marked now, so it can be transferred.
            max_chat_messages = chat_assistant_settings["max_chat_messages"]
            if session["is_dead"] or count_successful(history_rows, "user") >= max_turns(max_chat_messages):
                logging.warning(f"{log_prefix} message limit reached: max_chat_messages={max_chat_messages}")
                await mark_session_dead(self.db, session["id"])
                send_max_conversation_reached(str(session_uid))
                raise DataValidationError(message="chat_assistant_limit_reached", context={"max": max_chat_messages})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.id == session["project_id"],),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            # Summaries (compaction) cost money too
            compact_spent = await self.bubble_compact_repo.get_project_compact_cost(project["id"])

            total_spent = chat_spent + generation_spent + guardrail_spent + compact_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} compact={compact_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Keep only the guardrail types this chat should validate against
            if prompt_guardrails:
                for prompt in prompt_guardrails:
                    if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                        prompt_validations.append(prompt)

            logging.info(f"{log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")

            # The files of the failed message are already part of this chat, so the file limit does not change.
            # The model sees the conversation as it was right before the failed message (later messages are left out).
            rows_before = [row for row in history_rows if row["id"] < target["id"]]
            target_files = [ChatAttachment.format(ref["attachment"]) for ref in target["chat_references"]]
            # What the provider downloads: the file itself, or a smaller copy of a big image
            target_urls = [
                await media_url(ref["attachment"]["upload_file"] or ref["attachment"]["generation_result"], temp_files)
                for ref in target["chat_references"]
            ]

            # A video needs a model that reads video; a model that doesn't list its modalities is let through
            if any(is_video(file.path) or is_audio(file.path) or is_image(file.path) for file in target_files):
                model_option = await self.model_option_repo.get_model(
                    columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                    filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                    raise_if_null=False,
                )
                modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
                missing = unsupported_media([file.path for file in target_files], modalities)
                if missing:
                    logging.warning(f"{log_prefix} assistant model can't read {missing}: modalities={modalities}")
                    raise DataValidationError(
                        message=f"chat_assistant_{missing}_not_supported", context={"accepts": ", ".join(modalities)}
                    )

            # A new copy of the message goes at the end of the chat; the failed one and its error reply stay as they are
            user_chat = DfEngineChatAssistants(
                session_id=session["id"],
                role="user",
                model_id=assistant_model["id"],
                apikeyable_id=project_api_key["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                created_by=self.user["user_id"],
                content=target["content"],
            )
            try:
                self.db.add_all([user_chat])
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert chat rows\n{traceback.format_exc()}")
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )
            user_chat_uid = user_chat.uid

            try:
                if target["chat_references"]:
                    attachments = [
                        DfEngineAttachments(
                            sourceable_id=ref["attachment"]["sourceable_id"],
                            sourceable_type=ref["attachment"]["sourceable_type"],
                        )
                        for ref in target["chat_references"]
                    ]
                    self.db.add_all(attachments)
                    await self.db.flush()
                    self.db.add_all(
                        [DfEngineChatReferences(chat_id=user_chat.id, attachment_id=att.id) for att in attachments]
                    )
                await self.db.execute(
                    update(DfEngineChatSessions)
                    .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                    .values(updated_at=local_time())
                )
                await self.db.flush()
            except Exception:
                logging.error(
                    f"{log_prefix} could not save attachments or update the session\n{traceback.format_exc()}"
                )
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )

            logging.info(
                f"{log_prefix} message saved: chat_id={user_chat.id} resent_chat_id={target['id']} "
                f"history_rows={len(rows_before)} attachments={len(target_files)}"
            )

            user_message = Message.build(
                "user",
                target["content"],
                [Attachment(uid=a.uid, url=url, source=a.type) for a, url in zip(target_files, target_urls)],  # type: ignore
            ).to_payload()
            guardrail_messages = []
            if prompt_validations:
                guardrail_messages = [
                    Message.build("system", text).to_payload()
                    for text in (PROMPT_VALIDATION_INSTRUCTION.strip(), *(v["instruction"] for v in prompt_validations))
                ]
                guardrail_messages.append(user_message)

            content_messages = [user_message]

            rmq_message = {
                "lang": current_lang.get(),
                "user_id": self.user["user_id"],
                "prompt_validations": guardrail_messages,
                "chat_assistants": content_messages,
                "api_key": project_api_key,
                "model": assistant_model,
                "project_id": project["id"],
                "menu_id": session["menu_id"],
                "session_id": session["id"],
                "session_uid": str(session_uid),
                "chat_id": user_chat.id,
                "chat_uid": user_chat.uid,
                "temp_files": temp_files,
                "attachments": [
                    {
                        "uid": ((ref["attachment"]["upload_file"] or ref["attachment"]["generation_result"])["uid"]),
                        "id": ref["attachment"]["sourceable_id"],
                        "sourceable_type": ref["attachment"]["sourceable_type"],
                    }
                    for ref in target["chat_references"]
                ],
            }
            await self.db.commit()
            send_chat_insertion("success", str(session_uid), user_chat_uid)
            # PRE compaction first; the compact consumer hands the message over to the chat queue afterwards
            try:
                await publish_message({**rmq_message, "compact_type": COMPACT_PRE}, COMPACT_QUEUE_NAME)
            except ServiceError as exc:
                # The row is saved but never queued: fail it now so the user can resend, not wait for the reaper
                await asyncio.to_thread(notify_chat_failed, rmq_message, exc)
                await self.db.execute(
                    update(DfEngineChatAssistants)
                    .where(DfEngineChatAssistants.id == user_chat.id)  # type: ignore
                    .values(status_code=FAILED_STATUS_CODE)
                )
                await self.db.commit()
                send_chat_insertion("success", str(session_uid), user_chat_uid)
                raise
            response.data = user_chat_uid
        except BaseError:
            remove_temp_files(temp_files)  # never queued: nobody else will delete them
            raise
        except Exception:
            remove_temp_files(temp_files)
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/chat-assistants/{session_uid}/transfer-knowledge",
        summary="Transfer a chat's knowledge into a new session.",
        description=(
            "Carries a chat on in a new session. It only opens for a chat that cannot go on: one that holds the "
            "maximum number of successful messages, or one that is dead (`is_dead`: its last compaction retry failed); "
            "a chat that is only locked, waiting for its retry, is not enough. Otherwise it answers 422. It also answers 422 while "
            "the chat is being compacted, and with the same project, API key and cost-limit errors as continue. The "
            "response carries no data: everything runs in the background. The chat is summarised up to its last "
            "message (its latest summary plus every message after it, in chunks when that is too much for the model), "
            "with `compacting-session` progress events on the chat's channel. Only when all of it succeeded is the new "
            "session created, holding one system message with that summary, and a `new-session` event with its `uid` "
            "is sent on the chat's channel. Any failure sends a `new-session` event with an `error` text on the "
            "`chat-assistant-{user_id}` channel and creates nothing. Only the session's creator can do this."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_transfer_knowledge(self, session_uid: UUID = Path(...)) -> Response:
        response = Response()
        try:
            await TransferKnowledgeService(self.db, self.user["user_id"], session_uid).run()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response
